"""Everything that can go wrong, said in words a user can act on."""

from __future__ import annotations

from typing import NamedTuple


class SnapVaultError(Exception):
    """Base of all errors raised on purpose."""


class NotARepository(SnapVaultError):
    pass


class WrongPassword(SnapVaultError):
    pass


class Busy(SnapVaultError):
    """Another process holds the lock."""


class Damaged(SnapVaultError):
    """Stored bytes are missing, or are not what was written."""


class StorageFailed(SnapVaultError):
    """The repository could not be written, for example because the disk is full."""


class Refused(SnapVaultError):
    """The request makes no sense or would be unsafe. Nothing was changed."""


class Problem(NamedTuple):
    """One file or object that could not be handled while the rest went on."""

    where: str
    why: str
