"""Packs read by someone who has the keys but gets genuine bytes in the wrong place."""

from __future__ import annotations

import random

import pytest

from snapvault.crypto import Keys
from snapvault.errors import Damaged
from snapvault.packs import DATA, TREE, PackBuilder, PackReader, decode_index, encode_index
from snapvault.tree import FILE, FOLDER, LINK, Entry, decode_folder, encode_folder

KEYS = Keys(b"k" * 32)


def make_pack(*chunks: tuple[int, bytes]) -> tuple[PackBuilder, bytes, PackReader]:
    builder = PackBuilder(KEYS)
    for kind, data in chunks:
        builder.add(kind, KEYS.blob_id(kind, data), data)
    content = builder.finish()
    return builder, content, reader_of(builder.name, content)


def reader_of(name: str, content: bytes) -> PackReader:
    return PackReader(KEYS, name, lambda at, length: content[at : at + length])


def test_a_pack_describes_itself() -> None:
    chunks = [(DATA, b""), (DATA, b"a" * 1000), (TREE, b"a" * 1000), (DATA, b"\1\2\3")]
    builder, content, reader = make_pack(*chunks)
    info = reader.directory(len(content))
    assert list(info.blobs) == builder.blobs
    assert [(blob.kind, reader.blob(blob)) for blob in info.blobs] == chunks
    assert decode_index(encode_index([(builder.name, info)])) == {builder.name: info}


def test_a_chunk_that_was_sealed_with_a_wrong_name_is_not_returned() -> None:
    """The seal is right, so only the comparison with the name can notice, as with bad memory."""
    builder = PackBuilder(KEYS)
    blob = builder.add(DATA, KEYS.blob_id(DATA, b"right"), b"wrong")
    with pytest.raises(Damaged, match="does not match its name"):
        reader_of(builder.name, builder.finish()).blob(blob)


def test_the_seal_covers_kind_codec_size_and_name() -> None:
    builder, _, reader = make_pack((DATA, b"a" * 1000))
    (blob,) = builder.blobs
    for changed in (
        blob._replace(kind=TREE),
        blob._replace(codec=0),
        blob._replace(raw=999),
        blob._replace(id=b"x" * 32),
        blob._replace(offset=blob.offset + 1),
    ):
        with pytest.raises(Damaged, match="changed, moved or cut off"):
            reader.blob(changed)


def test_a_pack_does_not_open_under_another_name() -> None:
    _, one, _ = make_pack((DATA, b"one"))
    two, _, _ = make_pack((DATA, b"two"))
    with pytest.raises(Damaged):
        reader_of(two.name, one).directory(len(one))
    with pytest.raises(Damaged):
        reader_of(two.name, one).blob(two.blobs[0])


def test_random_garbage_is_never_accepted() -> None:
    rng = random.Random(1)
    builder, content, _ = make_pack((DATA, b"a" * 100))
    for _ in range(3000):
        garbage = content[:40] + rng.randbytes(rng.randrange(200))
        with pytest.raises(Damaged):
            reader_of(builder.name, garbage).directory(len(garbage))
        with pytest.raises(Damaged):
            decode_folder(rng.randbytes(rng.randint(1, 80)))


def test_folder_listings_come_back() -> None:
    entries = [
        Entry("a\ud800", FILE, 0o644, -5, 3, (b"1" * 32, b"2" * 32), identity=(7, 8)),
        Entry("b\n\\", LINK, 0o777, 2**62, target="\udcff/..", to_folder=True),
        Entry("c", FOLDER, 0o755, 0, content=(b"3" * 32,)),
        Entry("d", FILE, 0, 1, changing=True),
    ]
    assert decode_folder(encode_folder(entries)) == entries
