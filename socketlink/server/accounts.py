"""Server-side account database: username -> salted password key + role.

OWNER: Yiğit
USES:  common/security.py (derive_password_key)
USED BY: server/server.py, gui/server_gui.py

The file is JSON (ACCOUNTS_FILE, git-ignored). Passwords are never stored: only
K = PBKDF2-HMAC-SHA256(password, salt, iterations), with a random salt per account.

Command line (run from the repository root):

    python -m socketlink.server.accounts add yigit --role admin
    python -m socketlink.server.accounts list
    python -m socketlink.server.accounts role ilayda viewer
    python -m socketlink.server.accounts remove tina
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from socketlink.common.constants import (
    ACCOUNTS_FILE,
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    PBKDF2_ITERATIONS,
    SALT_SIZE,
    USERNAME_PATTERN,
    Role,
)
from socketlink.common.exceptions import ValidationError
from socketlink.common.security import derive_password_key

_USERNAME_RE = re.compile(USERNAME_PATTERN)


@dataclass(frozen=True)
class Account:
    username: str
    role: Role
    salt: bytes
    iterations: int
    key: bytes  # PBKDF2 output, never the password


def validate_password(password: str) -> None:
    """Raise ValidationError unless PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH."""
    if not isinstance(password, str) or not (
        PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH
    ):
        raise ValidationError(
            f"A password needs {PASSWORD_MIN_LENGTH} to {PASSWORD_MAX_LENGTH} characters."
        )


class AccountStore:
    """Thread-safe set of accounts. `path=None` keeps them in memory only (tests)."""

    def __init__(self, path: str | os.PathLike[str] | None = None,
                 iterations: int = PBKDF2_ITERATIONS) -> None:
        self.path = Path(path) if path is not None else None
        self.iterations = iterations
        self._accounts: dict[str, Account] = {}
        self._lock = threading.Lock()
        # Unknown usernames get a challenge with a fake but stable salt, so a stranger cannot
        # tell from the answer which usernames exist.
        self._decoy_secret = secrets.token_bytes(32)

    # ---- persistence -------------------------------------------------------
    def load(self) -> None:
        """Read the file. A missing file means no accounts yet. Raises ValidationError."""
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            accounts = {
                name.lower(): Account(
                    username=name,
                    role=Role(entry["role"]),
                    salt=bytes.fromhex(entry["salt"]),
                    iterations=int(entry["iterations"]),
                    key=bytes.fromhex(entry["key"]),
                )
                for name, entry in data["accounts"].items()
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValidationError(f"Cannot read {self.path}: {exc}") from exc
        with self._lock:
            self._accounts = accounts

    def save(self) -> None:
        """Write the file atomically (temporary file + rename)."""
        if self.path is None:
            return
        with self._lock:
            data = {
                "accounts": {
                    a.username: {
                        "role": a.role.value,
                        "salt": a.salt.hex(),
                        "iterations": a.iterations,
                        "key": a.key.hex(),
                    }
                    for a in sorted(self._accounts.values(), key=lambda a: a.username.lower())
                }
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)

    # ---- queries -----------------------------------------------------------
    def get(self, username: str) -> Account | None:
        with self._lock:
            return self._accounts.get(username.lower())

    def accounts(self) -> list[Account]:
        with self._lock:
            return sorted(self._accounts.values(), key=lambda a: a.username.lower())

    def __len__(self) -> int:
        with self._lock:
            return len(self._accounts)

    def challenge_params(self, username: str) -> tuple[bytes, int]:
        """(salt, iterations) to put in the challenge for `username`, real or decoy."""
        account = self.get(username)
        if account is not None:
            return account.salt, account.iterations
        decoy = hmac.new(self._decoy_secret, username.lower().encode("utf-8"), hashlib.sha256)
        return decoy.digest()[:SALT_SIZE], self.iterations

    # ---- changes -----------------------------------------------------------
    def add(self, username: str, password: str, role: Role | str = Role.USER) -> Account:
        """Create or replace an account. Raises ValidationError."""
        if not isinstance(username, str) or _USERNAME_RE.fullmatch(username) is None:
            raise ValidationError(f"Username must match {USERNAME_PATTERN}.")
        validate_password(password)
        try:
            role = Role(role)
        except ValueError:
            raise ValidationError(f"Unknown role {role!r}.") from None
        salt = secrets.token_bytes(SALT_SIZE)
        account = Account(username, role, salt, self.iterations,
                          derive_password_key(password, salt, self.iterations))
        with self._lock:
            self._accounts[username.lower()] = account
        return account

    def remove(self, username: str) -> bool:
        with self._lock:
            return self._accounts.pop(username.lower(), None) is not None

    def set_role(self, username: str, role: Role | str) -> None:
        """Raises ValidationError for an unknown user or role."""
        try:
            role = Role(role)
        except ValueError:
            raise ValidationError(f"Unknown role {role!r}.") from None
        with self._lock:
            account = self._accounts.get(username.lower())
            if account is None:
                raise ValidationError(f"No account named '{username}'.")
            self._accounts[username.lower()] = Account(
                account.username, role, account.salt, account.iterations, account.key
            )


# ---------------------------------------------------------------------- #
# Command line
# ---------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m socketlink.server.accounts",
                                     description="Manage SocketLink server accounts.")
    parser.add_argument("--file", default=ACCOUNTS_FILE, help=f"default: {ACCOUNTS_FILE}")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="create an account or change its password")
    add.add_argument("username")
    add.add_argument("--role", choices=[r.value for r in Role], default=Role.USER.value)
    add.add_argument("--password", help="omit to be asked (safer: not kept in shell history)")
    commands.add_parser("list", help="show accounts and roles")
    role = commands.add_parser("role", help="change the role of an account")
    role.add_argument("username")
    role.add_argument("role", choices=[r.value for r in Role])
    remove = commands.add_parser("remove", help="delete an account")
    remove.add_argument("username")
    args = parser.parse_args(argv)

    store = AccountStore(args.file)
    try:
        store.load()
        if args.command == "list":
            for account in store.accounts():
                print(f"{account.username:<16} {account.role.value}")
            if not len(store):
                print(f"No accounts in {args.file}.")
            return 0
        if args.command == "add":
            password = args.password or getpass.getpass(f"Password for {args.username}: ")
            store.add(args.username, password, args.role)
        elif args.command == "role":
            store.set_role(args.username, args.role)
        elif args.command == "remove" and not store.remove(args.username):
            raise ValidationError(f"No account named '{args.username}'.")
        store.save()
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Saved {args.file}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
