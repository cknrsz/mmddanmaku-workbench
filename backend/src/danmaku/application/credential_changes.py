from contextlib import contextmanager
import logging

from pydantic import SecretStr

from danmaku.application.ports import CredentialStore
from danmaku.diagnostics import event
from danmaku.domain.workbench import WorkbenchError

class CredentialChanges:
    def __init__(self):
        self.created: list[tuple[CredentialStore, str]] = []
        self.superseded: list[tuple[CredentialStore, str]] = []

    def put(self, store: CredentialStore, secret: SecretStr, previous: str | None) -> str:
        reference = store.put(secret)
        self.created.append((store, reference))
        self.remove(store, previous)
        return reference

    def remove(self, store: CredentialStore, reference: str | None) -> None:
        if reference:
            self.superseded.append((store, reference))

    @staticmethod
    def discard(references: list[tuple[CredentialStore, str]]) -> None:
        for store, reference in references:
            try:
                store.delete(reference)
            except WorkbenchError as exc:
                event("credentials", "cleanup_failed", logging.WARNING, error=exc, private=True, repeat=True,
                      code=exc.info.code)


@contextmanager
def credential_changes():
    changes = CredentialChanges()
    try:
        yield changes
    except BaseException:
        changes.discard(changes.created)
        raise
    else:
        changes.discard(changes.superseded)
