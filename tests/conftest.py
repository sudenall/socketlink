"""Shared pytest fixtures and helpers.

OWNER: Meryem

Fixtures:
    event_bus       -> a fresh EventBus
    event_queue     -> a queue.Queue subscribed to every event of `event_bus`
    running_server  -> a started ChatServer on 127.0.0.1 with an OS-assigned port (port 0),
                       stopped automatically after the test

Helper:
    wait_for_event(q, EventType, timeout) -> first matching Event, or TimeoutError
    AnyUserAccounts / TEST_PASSWORD -> every valid username can log in with TEST_PASSWORD
    login(transport, username)      -> raw handshake for tests that speak the protocol by hand
"""

from __future__ import annotations

import queue
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest

from socketlink.common import protocol as p
from socketlink.common.config import ServerConfig
from socketlink.common.constants import USERNAME_PATTERN, MessageType, Role, TransportMode
from socketlink.common.events import Event, EventBus, EventType
from socketlink.common.security import (
    SecureTransport,
    SessionKeys,
    compute_proof,
    derive_password_key,
    new_nonce,
)
from socketlink.common.transport import Transport
from socketlink.server.accounts import Account, AccountStore
from socketlink.server.server import ChatServer

DEFAULT_EVENT_TIMEOUT = 5.0
TEST_PASSWORD = "test-password"
TEST_ITERATIONS = 1000  # PBKDF2 rounds for test accounts: fast, the real default is 200 000


class AnyUserAccounts(AccountStore):
    """In-memory accounts where every valid username exists with TEST_PASSWORD.

    `roles` gives some users another role (lower-case name -> Role); the rest are USER.
    """

    def __init__(self, roles: dict[str, Role] | None = None) -> None:
        super().__init__(None, iterations=TEST_ITERATIONS)
        self.roles = roles or {}

    def get(self, username: str) -> Account | None:
        account = super().get(username)
        if account is None and re.fullmatch(USERNAME_PATTERN, username):
            account = self.add(username, TEST_PASSWORD, self.roles.get(username.lower(), Role.USER))
        return account


def login(transport: Transport, username: str, password: str = TEST_PASSWORD,
          timeout: float = DEFAULT_EVENT_TIMEOUT) -> tuple[SecureTransport, p.Packet]:
    """Log in by hand: HELLO, answer the challenge, return (secure transport, WELCOME or ERROR).

    An ERROR may come back plain (refused login) or protected (e.g. USERNAME_TAKEN).
    """
    transport.send(p.make_hello(username))
    challenge = transport.receive(timeout=timeout)
    if challenge.type is MessageType.ERROR:
        raise AssertionError(f"HELLO refused: {challenge.json_payload()}")
    fields = challenge.json_payload()
    nonce, salt = bytes.fromhex(fields["nonce"]), bytes.fromhex(fields["salt"])
    key = derive_password_key(password, salt, fields["iterations"])
    client_nonce = new_nonce()
    transport.send(p.make_auth_response(client_nonce,
                                        compute_proof(key, username, nonce, client_nonce)))
    secure = SecureTransport(transport, SessionKeys(key, nonce, client_nonce).channel(False))
    reply = transport.receive(timeout=timeout)
    if reply.flags & p.PacketFlag.ENCRYPTED:
        reply = secure.channel.open(reply)
    return secure, reply


def wait_for_event(
    q: queue.Queue[Event],
    event_type: EventType,
    timeout: float = DEFAULT_EVENT_TIMEOUT,
    predicate: Callable[[Event], bool] | None = None,
) -> Event:
    """Return the first event of `event_type` (and passing `predicate`, if given) from `q`.

    Events of other types are discarded while waiting. Raises TimeoutError, naming the
    expected type, if nothing matches within `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"no {event_type.name} event within {timeout} s")
        try:
            event = q.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError(f"no {event_type.name} event within {timeout} s") from None
        if event.type == event_type and (predicate is None or predicate(event)):
            return event


@dataclass(frozen=True)
class RunningServer:
    """A started server plus the address clients should connect to."""

    server: ChatServer
    host: str
    port: int
    mode: TransportMode
    events: queue.Queue[Event]


@pytest.fixture
def event_bus() -> EventBus:
    return EventBus()


@pytest.fixture
def event_queue(event_bus: EventBus) -> queue.Queue[Event]:
    return event_bus.subscribe_queue()


@pytest.fixture(params=[TransportMode.TCP], ids=lambda m: m.name)
def running_server(request: pytest.FixtureRequest, event_bus: EventBus) -> Iterator[RunningServer]:
    """Start a ChatServer on localhost with port 0 and yield it.

    Parametrized by transport mode: TCP by default; a test can run it in UDP mode too with
    `@pytest.mark.parametrize("running_server", [...], indirect=True)`. The real port is
    read from SERVER_STARTED.
    """
    mode: TransportMode = request.param
    events = event_bus.subscribe_queue()
    config = ServerConfig(host="127.0.0.1", port=0, mode=mode)
    server = ChatServer(event_bus, config, accounts=AnyUserAccounts())
    server.start()
    try:
        started = wait_for_event(events, EventType.SERVER_STARTED)
        yield RunningServer(
            server=server,
            host=started.data["host"],
            port=started.data["port"],
            mode=mode,
            events=events,
        )
    finally:
        server.stop()
