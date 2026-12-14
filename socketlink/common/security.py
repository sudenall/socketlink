"""Authentication and the secure channel (docs/PROTOCOL.md section 8).

OWNER: Yiğit
USES:  hashlib / hmac / secrets (standard library), cryptography (AES only)
USED BY: server/server.py, client/client.py, server/accounts.py

The four goals of Kurose & Ross 8.1 and where they are met:

    authentication     login with a nonce (protocol ap4.0, slide 8-39): the server sends a fresh
                       nonce R, the client answers with HMAC(K, R ...), where K is derived from
                       the password. The password never crosses the network and a recorded
                       answer is useless later (no playback attack, slide 8-36).
    confidentiality    every packet after the login is AES-256 encrypted in CTR mode with a
                       session key (slides 8-16 and 8-29).
    message integrity  every packet after the login carries an HMAC-SHA256 tag (8.3). CRC32
                       only catches noise: anyone can recompute it after changing a packet
                       (slide 8-48), but nobody can recompute the HMAC without the key.
    access control     each account has a Role; the server checks it for every request.

Keys:
    K       = PBKDF2-HMAC-SHA256(password, salt, iterations)       stored by the server
    proof   = HMAC(K, "auth" | username | R | R_client)            sent by the client
    session = HMAC(K, label | R | R_client) for 4 labels: one AES key and one MAC key for
              each direction, so a packet can never be reflected back to its sender.

Protected payload (PacketFlag.ENCRYPTED set in the header):

    | counter 8B | AES-CTR ciphertext | tag 16B |    tag = HMAC(mac_key, type | counter | ct)

The counter starts at 1 and must grow with every packet; a repeated or older counter is a
replay and the packet is dropped.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
import threading
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from socketlink.common.constants import (
    LOCKOUT_SECONDS,
    MAC_SIZE,
    MAX_LOGIN_FAILURES,
    NONCE_SIZE,
    SECURE_COUNTER_SIZE,
    MessageType,
    PacketFlag,
)
from socketlink.common.events import Event, EventType
from socketlink.common.exceptions import IntegrityError, TransportTimeoutError
from socketlink.common.protocol import Packet
from socketlink.common.transport import Address, Transport

_COUNTER_FORMAT = "!Q"
_OVERHEAD = SECURE_COUNTER_SIZE + MAC_SIZE


# ---------------------------------------------------------------------- #
# Key derivation and the login proof
# ---------------------------------------------------------------------- #
def derive_password_key(password: str, salt: bytes, iterations: int) -> bytes:
    """K = PBKDF2-HMAC-SHA256(password, salt, iterations), 32 bytes.

    The salt makes equal passwords give different keys; the iterations make guessing slow.
    """
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def compute_proof(key: bytes, username: str, nonce: bytes, client_nonce: bytes) -> bytes:
    """The client's answer to the challenge: HMAC(K, "auth" | username | R | R_client)."""
    message = b"socketlink-auth|" + username.lower().encode("utf-8") + nonce + client_nonce
    return hmac.new(key, message, hashlib.sha256).digest()


def verify_proof(key: bytes, username: str, nonce: bytes, client_nonce: bytes,
                 proof: bytes) -> bool:
    """Constant-time check of a login proof (no timing side channel)."""
    return hmac.compare_digest(compute_proof(key, username, nonce, client_nonce), proof)


def new_nonce() -> bytes:
    """A random NONCE_SIZE-byte number used once (slide 8-39)."""
    return secrets.token_bytes(NONCE_SIZE)


class SessionKeys:
    """The four session keys of one login, derived from K and both nonces."""

    def __init__(self, key: bytes, nonce: bytes, client_nonce: bytes) -> None:
        def derive(label: bytes) -> bytes:
            return hmac.new(key, label + nonce + client_nonce, hashlib.sha256).digest()

        self.c2s_enc = derive(b"c2s-enc")
        self.c2s_mac = derive(b"c2s-mac")
        self.s2c_enc = derive(b"s2c-enc")
        self.s2c_mac = derive(b"s2c-mac")

    def channel(self, is_server: bool) -> SecureChannel:
        """The channel for one end: the server sends with the s2c keys, the client with c2s."""
        if is_server:
            return SecureChannel(self.s2c_enc, self.s2c_mac, self.c2s_enc, self.c2s_mac)
        return SecureChannel(self.c2s_enc, self.c2s_mac, self.s2c_enc, self.s2c_mac)


# ---------------------------------------------------------------------- #
# Secure channel: encrypt-then-MAC with a replay counter
# ---------------------------------------------------------------------- #
def _aes_ctr(key: bytes, counter: int, data: bytes) -> bytes:
    """AES-256-CTR; the 16-byte initial block is the message counter followed by 8 zero bytes,
    so every packet uses its own key stream. CTR encryption and decryption are the same."""
    initial_block = struct.pack(_COUNTER_FORMAT, counter) + bytes(8)
    cryptor = Cipher(algorithms.AES(key), modes.CTR(initial_block)).encryptor()
    return cryptor.update(data) + cryptor.finalize()


class SecureChannel:
    """Seals outgoing and opens incoming packets of ONE connection.

    Not thread-safe on its own: SecureTransport serialises seal+send and open.
    """

    def __init__(self, send_enc: bytes, send_mac: bytes, recv_enc: bytes,
                 recv_mac: bytes) -> None:
        self._send_enc, self._send_mac = send_enc, send_mac
        self._recv_enc, self._recv_mac = recv_enc, recv_mac
        self._send_counter = 0
        self._recv_counter = 0

    def seal(self, packet: Packet) -> Packet:
        """Encrypt the payload, add counter and tag, set PacketFlag.ENCRYPTED."""
        self._send_counter += 1
        counter = struct.pack(_COUNTER_FORMAT, self._send_counter)
        ciphertext = _aes_ctr(self._send_enc, self._send_counter, packet.payload)
        tag = self._tag(self._send_mac, packet.type, counter, ciphertext)
        return Packet(type=packet.type, payload=counter + ciphertext + tag, seq=packet.seq,
                      ack=packet.ack, flags=int(packet.flags) | PacketFlag.ENCRYPTED)

    def open(self, packet: Packet) -> Packet:
        """Check the tag and the counter, then decrypt. Raises IntegrityError."""
        if not packet.flags & PacketFlag.ENCRYPTED:
            raise IntegrityError(f"{packet.type.name} arrived without protection.")
        if len(packet.payload) < _OVERHEAD:
            raise IntegrityError("A protected payload is shorter than counter + tag.")
        counter = packet.payload[:SECURE_COUNTER_SIZE]
        ciphertext = packet.payload[SECURE_COUNTER_SIZE:-MAC_SIZE]
        tag = packet.payload[-MAC_SIZE:]
        expected = self._tag(self._recv_mac, packet.type, counter, ciphertext)
        if not hmac.compare_digest(expected, tag):
            raise IntegrityError(f"{packet.type.name} failed the HMAC check.")
        (number,) = struct.unpack(_COUNTER_FORMAT, counter)
        if number <= self._recv_counter:
            raise IntegrityError(f"{packet.type.name} #{number} is a replay.")
        self._recv_counter = number
        plaintext = _aes_ctr(self._recv_enc, number, ciphertext)
        return Packet(type=packet.type, payload=plaintext, seq=packet.seq, ack=packet.ack,
                      flags=int(packet.flags) & ~PacketFlag.ENCRYPTED)

    @staticmethod
    def _tag(mac_key: bytes, message_type: MessageType, counter: bytes,
             ciphertext: bytes) -> bytes:
        """HMAC-SHA256 over type, counter and ciphertext, cut to MAC_SIZE bytes.

        The type is covered so an attacker cannot turn a CHAT into a BYE."""
        data = bytes([int(message_type)]) + counter + ciphertext
        return hmac.new(mac_key, data, hashlib.sha256).digest()[:MAC_SIZE]


class SecureTransport(Transport):
    """A Transport that protects every packet with a SecureChannel (Decorator pattern).

    It wraps the TCP or reliable-UDP transport, so reliability and framing stay below it and
    ChatServer / ChatClient keep calling send() and receive() as before. A packet that fails
    the HMAC or replay check is counted, published as PACKET_CORRUPTED and dropped, like a
    packet with a bad CRC32.
    """

    def __init__(self, inner: Transport, channel: SecureChannel) -> None:
        super().__init__(inner.event_bus)
        self.inner = inner
        self.stats = inner.stats  # one set of counters per connection
        self.channel = channel
        self._send_lock = threading.Lock()  # counters must reach the wire in order
        self._recv_lock = threading.Lock()

    def send(self, packet: Packet) -> None:
        with self._send_lock:
            self.inner.send(self.channel.seal(packet))

    def receive(self, timeout: float | None = None) -> Packet:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._recv_lock:
            while True:
                remaining = None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TransportTimeoutError("No complete packet within the timeout.")
                packet = self.inner.receive(timeout=remaining)
                try:
                    return self.channel.open(packet)
                except IntegrityError as exc:
                    self.stats.add(security_errors=1)
                    self._publish(EventType.PACKET_CORRUPTED, {"reason": "integrity",
                                                               "message": str(exc)})

    def close(self) -> None:
        self.inner.close()

    @property
    def peer_address(self) -> Address:
        return self.inner.peer_address

    @property
    def is_open(self) -> bool:
        return self.inner.is_open

    def set_network_conditions(self, loss_rate: float = 0.0, delay_ms: int = 0) -> None:
        self.inner.set_network_conditions(loss_rate, delay_ms)

    def set_window_size(self, window_size: int) -> None:
        self.inner.set_window_size(window_size)

    def _publish(self, event_type: EventType, data: dict[str, Any]) -> None:
        if self.event_bus is not None:
            self.event_bus.publish(Event(event_type, data, source="security"))


# ---------------------------------------------------------------------- #
# Brute-force defence
# ---------------------------------------------------------------------- #
class LoginThrottle:
    """Locks a username for LOCKOUT_SECONDS after MAX_LOGIN_FAILURES wrong passwords."""

    def __init__(self, max_failures: int = MAX_LOGIN_FAILURES,
                 lockout_seconds: float = LOCKOUT_SECONDS) -> None:
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def locked_for(self, username: str) -> float:
        """Seconds the account is still locked, 0 when it is not."""
        key = username.lower()
        with self._lock:
            remaining = self._locked_until.get(key, 0.0) - time.monotonic()
            if remaining <= 0:
                self._locked_until.pop(key, None)
                return 0.0
            return remaining

    def record_failure(self, username: str) -> bool:
        """Count a wrong password. Returns True when this failure locked the account."""
        key = username.lower()
        with self._lock:
            failures = self._failures.get(key, 0) + 1
            if failures < self.max_failures:
                self._failures[key] = failures
                return False
            self._failures.pop(key, None)
            self._locked_until[key] = time.monotonic() + self.lockout_seconds
            return True

    def record_success(self, username: str) -> None:
        with self._lock:
            self._failures.pop(username.lower(), None)
