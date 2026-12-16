"""Tests for the security layer (docs/PROTOCOL.md section 8).

OWNER: Yiğit
Unit tests: key derivation, login proof, secure channel (AES + HMAC + replay counter),
login throttle, account store and its command line.
Integration tests against the real ChatServer: wrong password, unknown user, lockout,
viewer and admin rights, what an eavesdropper sees, injected packets, and ChatClient
end to end over TCP and reliable UDP.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from socketlink.client.client import ChatClient
from socketlink.common import protocol as p
from socketlink.common.config import ClientConfig, ServerConfig
from socketlink.common.constants import (
    ByeReason,
    DisconnectReason,
    ErrorCode,
    FileFailReason,
    MessageType,
    PacketFlag,
    Role,
    TransportMode,
)
from socketlink.common.events import Event, EventBus, EventType
from socketlink.common.exceptions import (
    ConnectionClosedError,
    IntegrityError,
    TransportTimeoutError,
    ValidationError,
)
from socketlink.common.security import (
    LoginThrottle,
    SecureChannel,
    SessionKeys,
    compute_proof,
    derive_password_key,
    new_nonce,
    verify_proof,
)
from socketlink.common.transport import TcpListener, TcpTransport, Transport
from socketlink.server import accounts as accounts_module
from socketlink.server.accounts import AccountStore
from socketlink.server.server import ChatServer
from tests.conftest import TEST_ITERATIONS, login, wait_for_event

HOST = "127.0.0.1"
WAIT = 5.0
PASSWORDS = {"yigit": "admin-pass", "sude": "user-pass", "tina": "viewer-pass"}


# --------------------------------------------------------------------------- #
# Unit tests
# --------------------------------------------------------------------------- #
def test_password_key_depends_on_password_and_salt() -> None:
    salt = b"s" * 16
    key = derive_password_key("secret1", salt, TEST_ITERATIONS)
    assert key == derive_password_key("secret1", salt, TEST_ITERATIONS)
    assert len(key) == 32
    assert key != derive_password_key("secret2", salt, TEST_ITERATIONS)
    assert key != derive_password_key("secret1", b"t" * 16, TEST_ITERATIONS)


def test_proof_only_matches_the_same_key_and_nonces() -> None:
    key = derive_password_key("secret1", b"s" * 16, TEST_ITERATIONS)
    nonce, client_nonce = new_nonce(), new_nonce()
    proof = compute_proof(key, "Sude", nonce, client_nonce)
    assert verify_proof(key, "sude", nonce, client_nonce, proof)  # usernames ignore case
    wrong_key = derive_password_key("secret2", b"s" * 16, TEST_ITERATIONS)
    assert not verify_proof(wrong_key, "sude", nonce, client_nonce, proof)
    # Playback attack (slide 8-36): a recorded proof is useless for a fresh nonce.
    assert not verify_proof(key, "sude", new_nonce(), client_nonce, proof)
    assert not verify_proof(key, "yigit", nonce, client_nonce, proof)


def test_nonces_are_random() -> None:
    assert len({new_nonce() for _ in range(100)}) == 100


def channel_pair() -> tuple[SecureChannel, SecureChannel]:
    keys = SessionKeys(b"k" * 32, new_nonce(), new_nonce())
    return keys.channel(is_server=False), keys.channel(is_server=True)


def test_channel_roundtrip_hides_the_payload() -> None:
    client, server = channel_pair()
    original = p.make_chat("meet at 10, room B-204")
    sealed = client.seal(original)
    assert sealed.flags & PacketFlag.ENCRYPTED
    assert b"B-204" not in sealed.payload  # confidentiality
    # The sealed packet still goes through the normal encoder (CRC32, framing).
    opened = server.open(p.Packet.decode(sealed.encode()))
    assert opened.payload == original.payload and opened.type is MessageType.CHAT
    assert not opened.flags & PacketFlag.ENCRYPTED


def test_same_plaintext_gives_different_ciphertext() -> None:
    client, _ = channel_pair()
    first, second = client.seal(p.make_ping()), client.seal(p.make_ping())
    chat_a, chat_b = client.seal(p.make_chat("same")), client.seal(p.make_chat("same"))
    assert first.payload != second.payload
    assert chat_a.payload[8:-16] != chat_b.payload[8:-16]


@pytest.mark.parametrize("index", [0, 9, -1])  # counter, ciphertext, tag
def test_any_changed_byte_is_detected(index: int) -> None:
    client, server = channel_pair()
    sealed = client.seal(p.make_chat("transfer 100 TL"))
    payload = bytearray(sealed.payload)
    payload[index] ^= 0x01
    sealed.payload = bytes(payload)
    with pytest.raises(IntegrityError):
        server.open(sealed)


def test_changed_message_type_is_detected() -> None:
    """The type byte is covered by the tag: a CHAT cannot be turned into a BYE."""
    client, server = channel_pair()
    sealed = client.seal(p.make_chat("hello"))
    sealed.type = MessageType.BYE
    with pytest.raises(IntegrityError):
        server.open(sealed)


def test_replayed_and_reordered_packets_are_rejected() -> None:
    client, server = channel_pair()
    first, second = client.seal(p.make_chat("1")), client.seal(p.make_chat("2"))
    server.open(second)
    with pytest.raises(IntegrityError, match="replay"):
        server.open(first)
    with pytest.raises(IntegrityError, match="replay"):
        server.open(second)


def test_reflected_packet_is_rejected() -> None:
    """Each direction has its own keys, so a packet cannot be sent back to its sender."""
    client, _ = channel_pair()
    with pytest.raises(IntegrityError):
        client.open(client.seal(p.make_chat("echo")))


def test_unprotected_and_short_packets_are_rejected() -> None:
    _, server = channel_pair()
    with pytest.raises(IntegrityError, match="without protection"):
        server.open(p.make_chat("plain"))
    with pytest.raises(IntegrityError, match="shorter"):
        server.open(p.Packet(MessageType.CHAT, payload=b"x", flags=PacketFlag.ENCRYPTED))


def test_throttle_locks_after_the_limit_and_unlocks_later() -> None:
    throttle = LoginThrottle(max_failures=3, lockout_seconds=0.2)
    assert not throttle.record_failure("Sude")
    assert not throttle.record_failure("sude")
    assert throttle.record_failure("SUDE")
    assert throttle.locked_for("sude") > 0
    assert throttle.locked_for("yigit") == 0
    time.sleep(0.25)
    assert throttle.locked_for("sude") == 0


def test_throttle_success_resets_the_count() -> None:
    throttle = LoginThrottle(max_failures=2, lockout_seconds=60)
    throttle.record_failure("sude")
    throttle.record_success("sude")
    assert not throttle.record_failure("sude")


# --------------------------------------------------------------------------- #
# Account store
# --------------------------------------------------------------------------- #
def test_store_saves_keys_never_passwords(tmp_path: Path) -> None:
    path = tmp_path / "accounts.json"
    store = AccountStore(path, iterations=TEST_ITERATIONS)
    store.add("sude", "user-pass", Role.USER)
    store.add("Yigit", "admin-pass", "admin")
    store.save()
    text = path.read_text(encoding="utf-8")
    assert "user-pass" not in text and "admin-pass" not in text
    entry = json.loads(text)["accounts"]["Yigit"]
    assert set(entry) == {"role", "salt", "iterations", "key"}
    reloaded = AccountStore(path)
    reloaded.load()
    account = reloaded.get("yigit")
    assert account is not None and account.role is Role.ADMIN
    assert account.key == derive_password_key("admin-pass", account.salt, account.iterations)
    assert store.get("sude").salt != store.get("yigit").salt  # type: ignore[union-attr]


def test_store_rejects_bad_input(tmp_path: Path) -> None:
    store = AccountStore(None, iterations=TEST_ITERATIONS)
    for username, password, role in (("a!", "secret1", "user"), ("sude", "12345", "user"),
                                     ("sude", "secret1", "root")):
        with pytest.raises(ValidationError):
            store.add(username, password, role)
    with pytest.raises(ValidationError):
        store.set_role("nobody", Role.ADMIN)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValidationError):
        AccountStore(broken).load()


def test_unknown_users_get_a_stable_decoy_salt() -> None:
    store = AccountStore(None, iterations=TEST_ITERATIONS)
    store.add("sude", "user-pass")
    real_salt, _ = store.challenge_params("sude")
    decoy, iterations = store.challenge_params("ghost")
    assert decoy == store.challenge_params("GHOST")[0] != real_salt
    assert len(decoy) == len(real_salt) and iterations == TEST_ITERATIONS


def test_command_line_manages_accounts(tmp_path: Path,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    path = str(tmp_path / "accounts.json")
    main = accounts_module.main
    assert main(["--file", path, "add", "yigit", "--role", "admin",
                 "--password", "admin-pass"]) == 0
    assert main(["--file", path, "add", "tina", "--password", "viewer-pass"]) == 0
    assert main(["--file", path, "role", "tina", "viewer"]) == 0
    assert main(["--file", path, "list"]) == 0
    listing = capsys.readouterr().out
    assert "yigit" in listing and "admin" in listing and "viewer" in listing
    assert main(["--file", path, "remove", "tina"]) == 0
    assert main(["--file", path, "remove", "tina"]) == 1
    assert main(["--file", path, "add", "x", "--password", "admin-pass"]) == 1


# --------------------------------------------------------------------------- #
# Real server
# --------------------------------------------------------------------------- #
class SecureEnv:
    """A ChatServer with three real accounts: yigit (admin), sude (user), tina (viewer)."""

    def __init__(self, mode: TransportMode = TransportMode.TCP) -> None:
        self.store = AccountStore(None, iterations=TEST_ITERATIONS)
        for (name, password), role in zip(PASSWORDS.items(), Role, strict=True):
            self.store.add(name, password, role)
        self.bus = EventBus()
        self.events = self.bus.subscribe_queue()
        self.server = ChatServer(self.bus, ServerConfig(host=HOST, port=0, mode=mode),
                                 accounts=self.store)
        self.server.start()
        self.port = wait_for_event(self.events, EventType.SERVER_STARTED).data["port"]
        self.mode = mode
        self.opened: list[Transport] = []

    def connect(self) -> TcpTransport:
        transport = TcpTransport.connect(HOST, self.port)
        self.opened.append(transport)
        return transport

    def join(self, username: str) -> Transport:
        transport, welcome = login(self.connect(), username, PASSWORDS[username])
        assert welcome.type is MessageType.WELCOME, welcome.json_payload()
        return transport

    def close(self) -> None:
        for transport in self.opened:
            transport.close()
        self.server.stop()


@pytest.fixture
def secure_env() -> Iterator[SecureEnv]:
    env = SecureEnv()
    yield env
    env.close()


def next_of(transport: Transport, wanted: MessageType, timeout: float = WAIT) -> p.Packet:
    deadline = time.monotonic() + timeout
    while True:
        packet = transport.receive(timeout=max(deadline - time.monotonic(), 0.01))
        if packet.type is wanted:
            return packet


def nothing_of(transport: Transport, unwanted: MessageType, quiet: float = 0.5) -> None:
    deadline = time.monotonic() + quiet
    while True:
        try:
            packet = transport.receive(timeout=max(deadline - time.monotonic(), 0.01))
        except TransportTimeoutError:
            return
        assert packet.type is not unwanted


def test_welcome_carries_the_role_and_everyones_roles(secure_env: SecureEnv) -> None:
    yigit = secure_env.join("yigit")
    secure_env.join("tina")
    roles = {}
    while roles.get("tina") != "viewer":
        roles = next_of(yigit, MessageType.USER_LIST).json_payload()["roles"]
    assert roles == {"tina": "viewer", "yigit": "admin"}
    assert {c.username: c.role for c in secure_env.server.get_clients()} == {
        "yigit": "admin", "tina": "viewer"}


def test_wrong_password_is_refused_closed_and_reported(secure_env: SecureEnv) -> None:
    client, reply = login(secure_env.connect(), "sude", "not-her-password")
    assert reply.type is MessageType.ERROR
    assert reply.json_payload()["code"] == ErrorCode.AUTH_FAILED.value
    with pytest.raises(ConnectionClosedError):
        client.receive(timeout=WAIT)
    report = wait_for_event(secure_env.events, EventType.ERROR)
    assert report.data["code"] == ErrorCode.AUTH_FAILED.value and "sude" in report.data["message"]
    assert secure_env.server.get_clients() == []


def test_unknown_user_gets_a_challenge_then_the_same_error(secure_env: SecureEnv) -> None:
    """No user enumeration: the answers do not reveal whether 'ghost' exists."""
    transport = secure_env.connect()
    transport.send(p.make_hello("ghost"))
    challenge = transport.receive(timeout=WAIT)
    assert challenge.type is MessageType.AUTH_CHALLENGE
    assert set(challenge.json_payload()) == {"nonce", "salt", "iterations"}
    _, reply = login(secure_env.connect(), "ghost", "whatever1")
    assert reply.json_payload()["code"] == ErrorCode.AUTH_FAILED.value


def test_password_never_crosses_the_network(secure_env: SecureEnv) -> None:
    raw = secure_env.connect()
    sent: list[bytes] = []
    original_send = raw.send

    def recording_send(packet: p.Packet) -> None:
        sent.append(packet.encode())
        original_send(packet)

    raw.send = recording_send  # type: ignore[method-assign]
    secure, welcome = login(raw, "sude", PASSWORDS["sude"])
    assert welcome.type is MessageType.WELCOME
    secure.send(p.make_chat("the exam is on friday"))
    next_of(secure, MessageType.CHAT)
    wire = b"".join(sent)
    assert PASSWORDS["sude"].encode() not in wire
    assert b"friday" not in wire  # the chat itself is encrypted
    assert len(sent) == 3  # HELLO, AUTH_RESPONSE, CHAT


def test_lockout_after_five_wrong_passwords(secure_env: SecureEnv) -> None:
    for _ in range(5):
        _, reply = login(secure_env.connect(), "sude", "wrong-pass")
        assert reply.json_payload()["code"] == ErrorCode.AUTH_FAILED.value
    transport = secure_env.connect()
    transport.send(p.make_hello("sude"))  # even the right password is refused now
    reply = transport.receive(timeout=WAIT)
    assert reply.json_payload()["code"] == ErrorCode.ACCOUNT_LOCKED.value
    secure_env.join("yigit")  # other accounts are not affected


def test_lockout_also_stops_connections_that_already_have_a_challenge(
        secure_env: SecureEnv) -> None:
    """Six connections get their challenge first; five wrong answers lock the account, so the
    sixth is refused even with the right password (the lock is checked at AUTH_RESPONSE too)."""
    pending = []
    for _ in range(6):
        transport = secure_env.connect()
        transport.send(p.make_hello("sude"))
        challenge = transport.receive(timeout=WAIT)
        assert challenge.type is MessageType.AUTH_CHALLENGE
        pending.append((transport, challenge.json_payload()))

    def answer(transport: Transport, fields: dict, password: str) -> p.Packet:
        nonce, salt = bytes.fromhex(fields["nonce"]), bytes.fromhex(fields["salt"])
        key = derive_password_key(password, salt, fields["iterations"])
        client_nonce = new_nonce()
        transport.send(p.make_auth_response(client_nonce,
                                            compute_proof(key, "sude", nonce, client_nonce)))
        return transport.receive(timeout=WAIT)

    for transport, fields in pending[:5]:
        assert answer(transport, fields, "wrong-pass").json_payload()["code"] == \
            ErrorCode.AUTH_FAILED.value
    last, fields = pending[5]
    reply = answer(last, fields, PASSWORDS["sude"])
    assert reply.type is MessageType.ERROR
    assert reply.json_payload()["code"] == ErrorCode.ACCOUNT_LOCKED.value
    with pytest.raises(ConnectionClosedError):
        last.receive(timeout=WAIT)
    assert secure_env.server.get_clients() == []


def test_auth_response_without_hello_is_rejected(secure_env: SecureEnv) -> None:
    transport = secure_env.connect()
    transport.send(p.make_auth_response(new_nonce(), bytes(32)))
    reply = transport.receive(timeout=WAIT)
    assert reply.json_payload()["code"] == ErrorCode.NOT_AUTHENTICATED.value


def test_viewer_cannot_chat_or_send_files_but_can_read(secure_env: SecureEnv) -> None:
    sude, tina = secure_env.join("sude"), secure_env.join("tina")
    tina.send(p.make_chat("can I talk?"))
    denied = next_of(tina, MessageType.ERROR).json_payload()
    assert denied["code"] == ErrorCode.PERMISSION_DENIED.value
    nothing_of(sude, MessageType.CHAT)
    tina.send(p.make_file_start(p.make_transfer_id(2, 1), "a.txt", 3, 1, 0, to="sude"))
    denied = next_of(tina, MessageType.ERROR).json_payload()
    assert denied["code"] == ErrorCode.PERMISSION_DENIED.value
    assert denied["transfer_id"] == p.make_transfer_id(2, 1)
    nothing_of(sude, MessageType.FILE_START)
    sude.send(p.make_chat("viewers can still read this"))
    assert next_of(tina, MessageType.CHAT).json_payload()["text"] == "viewers can still read this"


def test_admin_can_kick_and_others_cannot(secure_env: SecureEnv) -> None:
    yigit, sude, tina = (secure_env.join(name) for name in ("yigit", "sude", "tina"))
    sude.send(p.make_admin("kick", "tina"))
    assert next_of(sude, MessageType.ERROR).json_payload()["code"] == \
        ErrorCode.PERMISSION_DENIED.value
    yigit.send(p.make_admin("kick", "yigit"))
    assert next_of(yigit, MessageType.ERROR).json_payload()["code"] == \
        ErrorCode.PERMISSION_DENIED.value
    yigit.send(p.make_admin("kick", "nobody"))
    assert next_of(yigit, MessageType.ERROR).json_payload()["code"] == \
        ErrorCode.UNKNOWN_USER.value
    yigit.send(p.make_admin("kick", "tina"))
    bye = next_of(tina, MessageType.BYE).json_payload()
    assert bye["reason"] == ByeReason.KICKED_BY_ADMIN.value
    left = wait_for_event(secure_env.events, EventType.CLIENT_LEFT)
    assert left.data == {"username": "tina", "reason": DisconnectReason.KICKED_BY_ADMIN.value}


def test_injected_plain_packet_is_dropped_by_the_server(secure_env: SecureEnv) -> None:
    """An attacker on the path sends a plain CHAT into Sude's session: it is not relayed."""
    sude, yigit = secure_env.join("sude"), secure_env.join("yigit")
    sude.inner.send(p.make_chat("fake message from sude"))  # type: ignore[attr-defined]
    corrupted = wait_for_event(secure_env.events, EventType.PACKET_CORRUPTED)
    assert corrupted.data["reason"] == "integrity"
    nothing_of(yigit, MessageType.CHAT)
    assert secure_env.server.get_stats()["security_errors"] == 1
    sude.send(p.make_chat("real message"))  # the session itself still works
    assert next_of(yigit, MessageType.CHAT).json_payload()["text"] == "real message"


# --------------------------------------------------------------------------- #
# ChatClient end to end
# --------------------------------------------------------------------------- #
def make_client(env: SecureEnv, username: str, password: str,
                **extra: object) -> tuple[ChatClient, queue.Queue[Event]]:
    bus = EventBus()
    events = bus.subscribe_queue()
    client = ChatClient(bus, ClientConfig(host=HOST, port=env.port, mode=env.mode,
                                          username=username, password=password,
                                          auto_reconnect=False, **extra))  # type: ignore[arg-type]
    client.connect()
    return client, events


@pytest.mark.parametrize("mode", [TransportMode.TCP, TransportMode.UDP], ids=lambda m: m.name)
def test_client_logs_in_and_learns_its_role(mode: TransportMode) -> None:
    env = SecureEnv(mode)
    clients: list[ChatClient] = []
    try:
        yigit, events = make_client(env, "yigit", PASSWORDS["yigit"])
        clients.append(yigit)
        connected = wait_for_event(events, EventType.CONNECTED)
        assert connected.data["role"] == "admin" and yigit.role is Role.ADMIN
        yigit.send_chat("hello over a secure channel")
        received = wait_for_event(events, EventType.MESSAGE_RECEIVED)
        assert received.data["text"] == "hello over a secure channel"
    finally:
        for client in clients:
            client.disconnect()
        env.close()


def test_client_with_wrong_password_is_rejected(secure_env: SecureEnv) -> None:
    client, events = make_client(secure_env, "sude", "wrong-pass")
    error = wait_for_event(events, EventType.ERROR)
    assert error.data["code"] == ErrorCode.AUTH_FAILED.value
    gone = wait_for_event(events, EventType.DISCONNECTED)
    assert gone.data["reason"] == DisconnectReason.REJECTED.value


def test_viewer_client_gets_permission_denied(secure_env: SecureEnv, tmp_path: Path) -> None:
    sude, _ = make_client(secure_env, "sude", PASSWORDS["sude"])
    tina, events = make_client(secure_env, "tina", PASSWORDS["tina"])
    try:
        assert wait_for_event(events, EventType.CONNECTED).data["role"] == "viewer"
        wait_for_event(events, EventType.USER_LIST_UPDATED,
                       predicate=lambda e: "sude" in e.data["users"])
        tina.send_chat("let me in")
        error = wait_for_event(events, EventType.ERROR)
        assert error.data["code"] == ErrorCode.PERMISSION_DENIED.value
        upload = tmp_path / "notes.txt"
        upload.write_bytes(b"x" * 5000)
        with pytest.raises(ValidationError, match="viewer"):  # refused before anything is sent
            tina.send_file(str(upload), to="sude")
    finally:
        tina.disconnect()
        sude.disconnect()


def test_server_stops_an_upload_of_a_client_that_ignores_its_role(
        secure_env: SecureEnv, tmp_path: Path) -> None:
    """A modified client that pretends to be a user is still stopped by the server."""
    sude, _ = make_client(secure_env, "sude", PASSWORDS["sude"])
    tina, events = make_client(secure_env, "tina", PASSWORDS["tina"])
    try:
        wait_for_event(events, EventType.CONNECTED)
        wait_for_event(events, EventType.USER_LIST_UPDATED,
                       predicate=lambda e: "sude" in e.data["users"])
        tina._role = Role.USER  # the client-side check is bypassed
        upload = tmp_path / "big.bin"
        upload.write_bytes(b"x" * (2 * 1024 * 1024))  # still running when the refusal arrives
        transfer_id = tina.send_file(str(upload), to="sude")
        failed = wait_for_event(events, EventType.FILE_FAILED, timeout=20,
                                predicate=lambda e: e.data["transfer_id"] == transfer_id)
        assert failed.data["reason"] == FileFailReason.PERMISSION_DENIED.value
    finally:
        tina.disconnect()
        sude.disconnect()


def test_admin_client_kicks_a_user(secure_env: SecureEnv) -> None:
    yigit, admin_events = make_client(secure_env, "yigit", PASSWORDS["yigit"])
    sude, events = make_client(secure_env, "sude", PASSWORDS["sude"])
    try:
        wait_for_event(admin_events, EventType.USER_LIST_UPDATED,
                       predicate=lambda e: "sude" in e.data["users"])
        yigit.kick_user("sude")
        gone = wait_for_event(events, EventType.DISCONNECTED)
        assert gone.data["reason"] == DisconnectReason.KICKED_BY_ADMIN.value
    finally:
        yigit.disconnect()
        sude.disconnect()


def test_client_refuses_a_server_that_does_not_know_the_password() -> None:
    """Mutual authentication: an impostor server cannot produce a valid WELCOME."""
    listener = TcpListener()
    listener.start(HOST, 0)

    def impostor() -> None:
        server_side = listener.accept(timeout=WAIT)
        hello = server_side.receive(timeout=WAIT)
        assert hello.type is MessageType.HELLO
        nonce = new_nonce()
        server_side.send(p.make_auth_challenge(nonce, b"s" * 16, TEST_ITERATIONS))
        response = server_side.receive(timeout=WAIT).json_payload()
        guessed = derive_password_key("a-guess", b"s" * 16, TEST_ITERATIONS)
        keys = SessionKeys(guessed, nonce, bytes.fromhex(response["client_nonce"]))
        server_side.send(keys.channel(is_server=True).seal(p.make_welcome(1, "evil", [])))
        time.sleep(0.5)
        server_side.close()

    thread = threading.Thread(target=impostor, daemon=True)
    thread.start()
    try:
        bus = EventBus()
        events = bus.subscribe_queue()
        client = ChatClient(bus, ClientConfig(host=HOST, port=listener.bound_address[1],
                                              username="sude", password=PASSWORDS["sude"],
                                              auto_reconnect=False))
        client.connect()
        error = wait_for_event(events, EventType.ERROR)
        assert "HMAC" in error.data["message"]
        assert wait_for_event(events, EventType.DISCONNECTED).data["reason"] == \
            DisconnectReason.CONNECT_FAILED.value
    finally:
        thread.join(timeout=WAIT)
        listener.close()
