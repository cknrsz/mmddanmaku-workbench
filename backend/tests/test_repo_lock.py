from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from uuid import uuid4

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "repo_lock.py"
LOCK_NAME = "codex-repo-lock.sqlite3"
THREAD_ENV = "CODEX_THREAD_ID"
TOKEN_ENV = "CODEX_REPO_LOCK_TOKEN"


def git(root, *args):
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", *args],
        cwd=root, capture_output=True, timeout=15, check=True,
    )


@pytest.fixture
def worktrees(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("lock")
    main = tmp_path / "main"
    linked = tmp_path / "关联工作树"
    main.mkdir()
    git(main, "init", "--template=")
    git(main, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Fixture")
    git(main, "worktree", "add", "--detach", str(linked))
    return main, linked


def invocation(*args, thread=None, token=None):
    env = os.environ.copy()
    env.pop(THREAD_ENV, None)
    env.pop(TOKEN_ENV, None)
    if thread is not None:
        env[THREAD_ENV] = thread
    if token is not None:
        env[TOKEN_ENV] = token
    return [sys.executable, str(SCRIPT), *args], env


def run_lock(root, *args, thread=None, token=None, code=0, stdout=subprocess.PIPE):
    command, env = invocation(*args, thread=thread, token=token)
    process = subprocess.run(
        command, cwd=root, env=env, stdout=stdout, stderr=subprocess.PIPE, timeout=15,
    )
    assert process.returncode == code, process.stderr.decode(errors="replace")
    return process


def lock(root, *args, **kwargs):
    return json.loads(run_lock(root, *args, **kwargs).stdout)


def database(main):
    return main / ".git" / LOCK_NAME


def credential_ids(main):
    with closing(sqlite3.connect(database(main))) as db:
        return [row[0] for row in db.execute("SELECT lock_id FROM repo_lock_credential")]


def recover(root, lock_id, *, code=0):
    return lock(root, "recover", "--lock-id", lock_id, "--confirm-owner-stopped", code=code)


def test_resumes_across_processes_without_acquire_output(worktrees):
    main, linked = worktrees
    thread = str(uuid4())
    run_lock(main, "acquire", "--owner", "original", thread=thread, stdout=subprocess.DEVNULL)
    owner = lock(linked, "status")
    assert owner["owner"] == "original"
    assert lock(linked, "check", thread=thread) == owner
    assert credential_ids(main) == [owner["lock_id"]]
    assert lock(main, "release", thread=thread)["cleared"] == owner["lock_id"]
    assert credential_ids(main) == []
    assert lock(linked, "status")["state"] == "unlocked"
    lock(linked, "check", thread=thread, code=2)

    new_owner = lock(linked, "acquire", "--owner", "new", thread=str(uuid4()))
    assert new_owner["lock_id"] != owner["lock_id"]
    assert lock(main, "release", thread=thread, code=2)["lock_id"] == new_owner["lock_id"]


def test_public_metadata_does_not_authorize_another_task(worktrees):
    main, linked = worktrees
    thread = str(uuid4())
    announced = lock(main, "acquire", "--owner", "public-owner", thread=thread)
    assert "token" not in announced and "token_hash" not in announced
    assert thread.encode("ascii") not in json.dumps(announced).encode("ascii")
    other = str(uuid4())
    assert lock(main, "acquire", "--owner", announced["owner"], thread=other, code=2) == announced
    assert lock(main, "check", thread=other, token=announced["lock_id"], code=2)["state"] == "locked"
    for supplied in (announced["owner"], announced["lock_id"], announced["worktree"]):
        assert lock(main, "release", thread=supplied, token=supplied, code=2)["state"] == "locked"
    assert lock(linked, "release", thread=thread)["state"] == "unlocked"


@pytest.mark.parametrize("thread", [None, "invalid"])
def test_acquire_requires_a_session(worktrees, thread):
    main, _ = worktrees
    failed = run_lock(main, "acquire", "--owner", "no-session", thread=thread, code=1)
    assert THREAD_ENV.encode("ascii") in failed.stderr
    assert not database(main).exists()


def test_only_one_process_acquires_shared_lock(worktrees):
    main, linked = worktrees
    assert lock(linked, "status")["state"] == "unlocked"
    assert not database(main).exists()

    processes = {}
    try:
        for number in range(8):
            label = f"task-{number}"
            thread = str(uuid4())
            command, env = invocation("acquire", "--owner", label, thread=thread)
            processes[label] = (thread, subprocess.Popen(
                command, cwd=worktrees[number % 2], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        outcomes = []
        for thread, process in processes.values():
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode in (0, 2), stderr.decode(errors="replace")
            outcomes.append((process.returncode, thread, json.loads(stdout)))
    finally:
        for _, process in processes.values():
            if process.poll() is None:
                process.kill()
                process.communicate()

    winners = [(thread, owner) for code, thread, owner in outcomes if code == 0]
    assert len(winners) == 1
    winner_thread, winner = winners[0]
    assert all(owner == winner and "token" not in owner for _, _, owner in outcomes)
    assert Path(winner["path"]).parent == main.resolve() / ".git"
    assert credential_ids(main) == [winner["lock_id"]]
    for root in worktrees:
        assert lock(root, "status") == winner
    assert lock(linked, "check", thread=winner_thread) == winner
    assert lock(main, "release", thread=winner_thread)["state"] == "unlocked"


@pytest.mark.parametrize("interrupt", [
    "raise sqlite3.OperationalError('injected credential write failure')",
    "save(*args); os._exit(73)",
])
def test_acquire_rolls_back_lock_and_credential_on_failure(worktrees, interrupt):
    main, linked = worktrees
    wrapper = f"""
import os
import runpy
import sqlite3
import sys
module = runpy.run_path(sys.argv.pop(1))
main = module['main']
save = main.__globals__['save_credential']
def interrupt_save(*args):
    {interrupt}
main.__globals__['save_credential'] = interrupt_save
sys.exit(main())
"""
    command, env = invocation("acquire", "--owner", "interrupted", thread=str(uuid4()))
    process = subprocess.run(
        [command[0], "-c", wrapper, *command[1:]],
        cwd=main, env=env, capture_output=True, timeout=15,
    )
    assert process.returncode == (73 if "os._exit" in interrupt else 1), process.stderr
    assert not process.stdout
    assert lock(linked, "status")["state"] == "unlocked"
    thread = str(uuid4())
    current = lock(linked, "acquire", "--owner", "retry", thread=thread)
    assert credential_ids(main) == [current["lock_id"]]
    lock(linked, "release", thread=thread)


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_damaged_credentials_require_authorized_recovery(worktrees, damage):
    main, linked = worktrees
    thread = str(uuid4())
    abandoned = lock(main, "acquire", "--owner", "abandoned", thread=thread)
    with closing(sqlite3.connect(database(main))) as db, db:
        if damage == "corrupt":
            db.execute("UPDATE repo_lock_credential SET protected_token = ?", (b"corrupt",))
        else:
            db.execute("DELETE FROM repo_lock_credential")
    error = 1 if damage == "corrupt" else 2
    run_lock(linked, "check", thread=thread, code=error)
    run_lock(linked, "release", thread=thread, code=error)
    assert lock(linked, "status") == abandoned
    assert recover(linked, abandoned["lock_id"])["cleared"] == abandoned["lock_id"]
    assert credential_ids(main) == []


def test_recovery_requires_confirmation_and_only_clears_the_expected_owner(worktrees):
    main, linked = worktrees
    previous = str(uuid4())
    abandoned = lock(main, "acquire", "--owner", "abandoned", thread=previous)
    run_lock(linked, "recover", "--lock-id", abandoned["lock_id"], code=2)
    assert credential_ids(main) == [abandoned["lock_id"]]
    assert recover(linked, abandoned["lock_id"])["cleared"] == abandoned["lock_id"]
    assert credential_ids(main) == []

    current = str(uuid4())
    next_owner = lock(linked, "acquire", "--owner", "next", thread=current)
    assert recover(main, abandoned["lock_id"], code=2)["lock_id"] == next_owner["lock_id"]
    assert lock(main, "release", thread=previous, code=2)["lock_id"] == next_owner["lock_id"]
    assert credential_ids(main) == [next_owner["lock_id"]]
    assert lock(main, "release", thread=current)["cleared"] == next_owner["lock_id"]


def test_legacy_lock_and_token_environment(worktrees):
    main, linked = worktrees
    legacy_token = "synthetic-legacy-token"
    legacy_id = uuid4().hex
    with closing(sqlite3.connect(database(main))) as db, db:
        db.execute("""
            CREATE TABLE repo_lock (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                lock_id TEXT NOT NULL, owner TEXT NOT NULL, host TEXT NOT NULL,
                worktree TEXT NOT NULL, acquired_at TEXT NOT NULL, token_hash TEXT NOT NULL
            )
        """)
        db.execute("INSERT INTO repo_lock VALUES (1, ?, ?, ?, ?, ?, ?)", (
            legacy_id, "legacy", "legacy-host", str(main), "2020-01-01",
            sha256(legacy_token.encode("ascii")).hexdigest(),
        ))
    assert lock(linked, "status")["lock_id"] == legacy_id
    lock(main, "check", thread=str(uuid4()), code=2)
    lock(linked, "release", token="wrong", code=2)
    assert lock(linked, "check", token=legacy_token)["lock_id"] == legacy_id
    assert lock(main, "release", token=legacy_token)["cleared"] == legacy_id

    thread = str(uuid4())
    current = lock(main, "acquire", "--owner", "upgraded", thread=thread)
    assert credential_ids(main) == [current["lock_id"]]
    lock(linked, "release", token=legacy_token, code=2)
    # Simulate the exact deletion issued by the previous CLI's authorized recovery.
    with closing(sqlite3.connect(database(main))) as db, db:
        db.execute("DELETE FROM repo_lock WHERE singleton = 1")
    assert credential_ids(main) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI integration")
def test_windows_persists_a_protected_blob(worktrees):
    main, linked = worktrees
    thread = str(uuid4())
    owner = lock(main, "acquire", "--owner", "dpapi", thread=thread)
    with closing(sqlite3.connect(database(main))) as db:
        blob, expected = db.execute(
            "SELECT protected_token, token_hash FROM repo_lock_credential JOIN repo_lock USING (lock_id)"
        ).fetchone()
    assert isinstance(blob, bytes)
    assert len(blob) > 43  # A 32-byte URL-safe token encodes to 43 characters.
    assert sha256(blob).hexdigest() != expected
    assert lock(linked, "check", thread=thread) == owner
    lock(linked, "release", thread=thread)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_posix_database_must_be_private(worktrees):
    main, linked = worktrees
    path = database(main)
    path.touch(mode=0o644)
    path.chmod(0o644)
    thread = str(uuid4())
    lock(main, "acquire", "--owner", "private", thread=thread)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    run_lock(linked, "check", thread=thread, code=1)
    path.chmod(0o600)
    assert lock(linked, "release", thread=thread)["state"] == "unlocked"
