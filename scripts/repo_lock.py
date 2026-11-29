"""Coordinate Codex writes to dev and the main worktree across shell calls."""

import argparse
from contextlib import closing
import ctypes
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import stat
import subprocess
import sys
from uuid import UUID, uuid4


LOCK_NAME = "codex-repo-lock.sqlite3"
THREAD_ENV = "CODEX_THREAD_ID"
TOKEN_ENV = "CODEX_REPO_LOCK_TOKEN"


class CredentialError(Exception):
    pass


def git_path(option):
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", option],
        check=True, capture_output=True,
    )
    return Path(result.stdout.decode("utf-8").rstrip("\r\n")).resolve()


def thread_id():
    try:
        return UUID(os.environ.get(THREAD_ENV, "")).hex
    except ValueError:
        return None


def token_hash(token):
    return sha256(token.encode("utf-8")).hexdigest()


def private_database(path, *, prepare=False):
    """Keep the POSIX database and SQLite's matching journal private."""
    if os.name == "nt":
        return
    if prepare:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(path, flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise CredentialError("Credential database must be owned by the current user")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)

    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise CredentialError("Credential database requires owner-only read and write permissions")


class DataBlob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def windows_credential(data, identity, lock_id, *, decrypt=False):
    """Use user-scoped DPAPI without prompts or machine-wide access."""
    pointer = ctypes.POINTER(DataBlob)
    crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    transform = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    transform.argtypes = [
        pointer, ctypes.c_void_p, pointer, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32, pointer,
    ]
    transform.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buffer = ctypes.create_string_buffer(data)
    context = sha256(f"codex-repo-lock/v1/{identity}/{lock_id}".encode("ascii")).digest()
    entropy = ctypes.create_string_buffer(context)
    source = DataBlob(len(data), ctypes.addressof(buffer))
    binding = DataBlob(len(context), ctypes.addressof(entropy))
    target = DataBlob()
    try:
        if not transform(ctypes.byref(source), None, ctypes.byref(binding),
                         None, None, 0x1, ctypes.byref(target)):
            raise CredentialError("Windows could not open or save the repository lock credential")
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if target.data:
            if decrypt:
                ctypes.memset(target.data, 0, target.size)
            kernel32.LocalFree(target.data)


def read_owner(db):
    row = db.execute(
        "SELECT lock_id, owner, host, worktree, acquired_at, token_hash FROM repo_lock"
    ).fetchone()
    return dict(row) if row else {}


def result(path, owner, **fields):
    return {
        "path": str(path),
        "state": "locked" if owner else "unlocked",
        **{key: value for key, value in owner.items() if key != "token_hash"},
        **fields,
    }


def has_table(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def save_credential(db, lock_id, identity, token):
    db.execute("""
        CREATE TABLE IF NOT EXISTS repo_lock_credential (
            lock_id TEXT PRIMARY KEY,
            thread_hash TEXT NOT NULL,
            protected_token BLOB NOT NULL
        )
    """)
    # The trigger also cleans up after recovery from a worktree using the old CLI.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS repo_lock_delete_credential
        AFTER DELETE ON repo_lock
        BEGIN
            DELETE FROM repo_lock_credential WHERE lock_id = OLD.lock_id;
        END
    """)
    data = token.encode("ascii")
    if os.name == "nt":
        data = windows_credential(data, identity, lock_id)
    db.execute("INSERT INTO repo_lock_credential VALUES (?, ?, ?)", (
        lock_id, token_hash(identity), data,
    ))


def matches_owner(db, path, owner, identity):
    lock_id = owner["lock_id"]
    credential = None
    if has_table(db, "repo_lock_credential"):
        credential = db.execute(
            "SELECT thread_hash FROM repo_lock_credential WHERE lock_id = ?", (lock_id,),
        ).fetchone()
    if credential is None:
        token = os.environ.get(TOKEN_ENV, "")
        if not token:
            return False
    else:
        if not identity or credential["thread_hash"] != token_hash(identity):
            return False
        private_database(path)
        data = db.execute(
            "SELECT protected_token FROM repo_lock_credential WHERE lock_id = ?", (lock_id,),
        ).fetchone()["protected_token"]
        if not isinstance(data, bytes):
            raise CredentialError("Repository lock credential is damaged")
        if os.name == "nt":
            data = windows_credential(data, identity, lock_id, decrypt=True)
        try:
            token = data.decode("ascii")
        except UnicodeError:
            raise CredentialError("Repository lock credential is damaged") from None
        if not secrets.compare_digest(owner["token_hash"], token_hash(token)):
            raise CredentialError("Repository lock credential is damaged")
        return True

    return secrets.compare_digest(owner["token_hash"], token_hash(token))


def operate(path, args):
    command = args.command
    read_only = command in {"status", "check"}
    identity = thread_id()
    if command == "acquire":
        if identity is None:
            raise CredentialError(f"Acquire requires a valid {THREAD_ENV} from the Codex session")
        worktree = git_path("--show-toplevel")
        private_database(path, prepare=True)
    elif not path.exists():
        return result(path, {}), 0 if command == "status" else 2

    mode = {"status": "ro", "check": "ro", "acquire": "rwc"}.get(command, "rw")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        if not read_only:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("PRAGMA synchronous = FULL")
        # The committed row, not the connection, holds the lock.
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        if command == "acquire":
            db.execute("""
                CREATE TABLE IF NOT EXISTS repo_lock (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    lock_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    host TEXT NOT NULL,
                    worktree TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    token_hash TEXT NOT NULL
                )
            """)
        elif not has_table(db, "repo_lock"):
            return result(path, {}), 0 if command == "status" else 2

        owner = read_owner(db)
        if command == "status":
            return result(path, owner), 0
        if command == "acquire":
            if owner:
                return result(path, owner), 2
            if os.name != "nt" and db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise CredentialError("The private credential database requires SQLite DELETE journal mode")
            lock_id = uuid4().hex
            token = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO repo_lock VALUES (1, ?, ?, ?, ?, ?, ?)",
                (
                    lock_id, args.owner, socket.gethostname(), str(worktree),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"), token_hash(token),
                ),
            )
            save_credential(db, lock_id, identity, token)
            return result(path, read_owner(db)), 0

        if command == "recover":
            matches = bool(owner and owner["lock_id"] == args.lock_id)
        else:
            matches = bool(owner and matches_owner(db, path, owner, identity))
        if not matches:
            return result(path, owner, error="Ownership check failed"), 2
        if command == "check":
            return result(path, owner), 0

        db.execute("DELETE FROM repo_lock WHERE singleton = 1")
        return result(path, {}, cleared=owner["lock_id"]), 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    acquire = commands.add_parser("acquire", help="acquire and save a private session credential")
    acquire.add_argument("--owner", required=True, help="public Codex chat or task label")
    commands.add_parser("status", help="show the current owner without revealing the token")
    commands.add_parser("check", help="verify the current Codex session's ownership")
    commands.add_parser("release", help="release the current Codex session's lock")
    recover = commands.add_parser("recover", help="clear a confirmed abandoned lock by ID")
    recover.add_argument("--lock-id", required=True)
    recover.add_argument("--confirm-owner-stopped", action="store_true", required=True)
    args = parser.parse_args()
    try:
        path = git_path("--git-common-dir") / LOCK_NAME
        output, code = operate(path, args)
    except subprocess.CalledProcessError as error:
        print(error.stderr.decode("utf-8", errors="replace").strip(), file=sys.stderr)
        return 1
    except (CredentialError, OSError, sqlite3.Error) as error:
        print(f"Repository lock unavailable: {error}", file=sys.stderr)
        return 1
    print(json.dumps(output))
    return code


if __name__ == "__main__":
    sys.exit(main())
