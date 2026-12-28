"""Keys, key files and sealed bytes.

One random master key per repository. It never encrypts anything itself:

    master --HKDF--> id key     names of chunks (keyed BLAKE2b)
           --HKDF--> gear       table of the chunker
           --HKDF(salt of the file, kind of file)--> one AES-256-GCM key per stored file

Every stored file has its own random 32-byte salt and so its own key. Within one file the nonce of
a sealed part is its offset. Two parts of a file cannot start at the same offset, so a pair of key
and nonce never repeats, without counters that a crash or a second process could upset.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF, HKDFExpand

from snapvault.chunker import ChunkSizes
from snapvault.errors import Damaged, Refused, WrongPassword

TAG = 16  # bytes that sealing adds
SALT = 32
MAX_SCRYPT_MEMORY = 1 << 30


@dataclass(frozen=True)
class ScryptCost:
    """The default needs 128 MiB of memory and well under a second or two on a laptop."""

    n: int = 1 << 17
    r: int = 8
    p: int = 1


class FileCipher:
    """Seals the parts of one stored file."""

    def __init__(self, key: bytes) -> None:
        self._aead = AESGCM(key)

    def seal(self, offset: int, data: bytes, binding: bytes) -> bytes:
        return self._aead.encrypt(offset.to_bytes(12), data, binding)

    def open(self, offset: int, sealed: bytes, binding: bytes) -> bytes:
        try:
            return self._aead.decrypt(offset.to_bytes(12), sealed, binding)
        except InvalidTag:
            raise Damaged("bytes were changed, moved or cut off") from None


class Keys:
    def __init__(self, master: bytes) -> None:
        self._master = master
        self._id_key = self._derive(b"chunk names", 32)
        self.gear = self._derive(b"chunker", 1024)

    def _derive(self, purpose: bytes, length: int, salt: bytes | None = None) -> bytes:
        info = b"snapvault 1 " + purpose
        return HKDF(SHA256(), length=length, salt=salt, info=info).derive(self._master)

    def blob_id(self, kind: int, data: bytes) -> bytes:
        """The kind is part of the name: a file cannot pass for a folder listing."""
        person = b"snapvault" + bytes([kind])
        return hashlib.blake2b(data, digest_size=32, key=self._id_key, person=person).digest()

    def for_file(self, area: str, salt: bytes) -> FileCipher:
        return FileCipher(self._derive(b"file " + area.encode(), 32, salt))


@dataclass(frozen=True)
class Vault:
    """What a password unlocks. All of it is fixed when the repository is created."""

    master: bytes
    repository: str
    sizes: ChunkSizes


def new_vault(sizes: ChunkSizes) -> Vault:
    return Vault(secrets.token_bytes(32), secrets.token_hex(8), sizes)


def make_key_file(vault: Vault, password: str, cost: ScryptCost) -> tuple[str, bytes]:
    """Wrap the vault with a password. Returns the file name and its content."""
    if not password:
        raise Refused("the password must not be empty")
    header = {"snapvault": 1, "kdf": "scrypt", **asdict(cost), "salt": secrets.token_hex(SALT)}
    secret = {
        "master": vault.master.hex(),
        "repository": vault.repository,
        "sizes": asdict(vault.sizes),
    }
    # The salt is new for each key file, so this key seals exactly one message.
    cipher = FileCipher(_stretch(password, header))
    sealed = cipher.seal(0, json.dumps(secret).encode(), _canonical(header))
    content = json.dumps({**header, "sealed": sealed.hex()}, indent=1).encode()
    return hashlib.sha256(content).hexdigest(), content


def open_key_file(name: str, content: bytes, password: str) -> Vault:
    # The name is a checksum. It tells a damaged file from a wrong password, and protects nothing.
    if hashlib.sha256(content).hexdigest() != name:
        raise Damaged(f"key file {name[:12]} is damaged")
    try:
        header = json.loads(content)
        sealed = bytes.fromhex(header.pop("sealed"))
        if header["snapvault"] != 1 or header["kdf"] != "scrypt":
            raise Damaged(f"key file {name[:12]} has a format this version does not know")
        key = _stretch(password, header)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Damaged(f"key file {name[:12]} is not a key file") from None
    try:
        secret = json.loads(FileCipher(key).open(0, sealed, _canonical(header)))
    except Damaged:
        raise WrongPassword("wrong password") from None
    return Vault(
        bytes.fromhex(secret["master"]), secret["repository"], ChunkSizes(**secret["sizes"])
    )


def _stretch(password: str, header: dict[str, Any]) -> bytes:
    n, r, p = int(header["n"]), int(header["r"]), int(header["p"])
    memory = 128 * n * r
    if n < 2 or r < 1 or not 1 <= p <= 16 or memory > MAX_SCRYPT_MEMORY:
        # Whoever can write to the repository could otherwise make every command run out of memory.
        raise Damaged("the key file asks for an unreasonable amount of work")
    # The same letters can arrive composed or decomposed, depending on the keyboard and system.
    text = unicodedata.normalize("NFC", password).encode("utf-8", "surrogatepass")
    slow = hashlib.scrypt(
        text, salt=bytes.fromhex(header["salt"]), n=n, r=r, p=p, maxmem=2 * memory + (1 << 20)
    )
    return HKDFExpand(SHA256(), length=32, info=b"snapvault 1 key file").derive(slow)


def _canonical(header: dict[str, Any]) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode()
