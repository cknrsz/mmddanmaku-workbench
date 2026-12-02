from collections.abc import Iterator
from contextlib import contextmanager
from errno import EACCES, EAGAIN, EDEADLK
import os
from pathlib import Path


class DataDirectoryBusy(RuntimeError):
    pass


@contextmanager
def data_directory_lock(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(root / ".workbench-instance.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in {EACCES, EAGAIN, EDEADLK}:
                raise DataDirectoryBusy("此数据目录已由另一工作台实例使用") from None
            raise
        yield
    finally:
        # Closing the descriptor releases the lock, including on process exit.
        # Keep the file so every instance always locks the same filesystem object.
        os.close(descriptor)
