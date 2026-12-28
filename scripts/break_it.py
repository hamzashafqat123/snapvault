"""Break one rule at a time in a copy of the code and check that the tests notice.

python scripts/break_it.py            all of them
python scripts/break_it.py fsync      only those with this word in the description
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent


class Break(NamedTuple):
    what: str
    file: str
    old: str
    new: str
    tests: str  # where to look first. If they pass, everything else runs too


BREAKS = [
    Break(
        "files are cut at fixed places",
        "chunker.py",
        "                if len(found):\n",
        "                if len(found) and False:\n",
        "chunker",
    ),
    Break(
        "chunks that exist are stored again",
        "repository.py",
        "if key not in self._repository.index.places and key not in self._waiting:",
        "if key not in self._waiting:",
        "random_trees",
    ),
    Break(
        "a file is not synced before it gets its name",
        "repository.py",
        "        disk.sync(temporary)\n",
        "",
        "crash",
    ),
    Break(
        "files are written under their final name",
        "repository.py",
        "        disk.write(temporary, content)\n        disk.sync(temporary)\n"
        '        disk.rename(temporary, f"{area}/{name}")\n',
        '        disk.write(f"{area}/{name}", content)\n        disk.sync(f"{area}/{name}")\n',
        "crash",
    ),
    Break(
        "the new name is not synced",
        "repository.py",
        "        disk.sync_folder(area)\n    except",
        "    except",
        "crash",
    ),
    Break(
        "the snapshot is written before the index",
        "backup.py",
        "        backup.writer.flush_index()\n",
        "        backup.writer.flush_pack()\n",
        "crash",
    ),
    Break(
        "prune deletes packs before the index that names them",
        "prune.py",
        '            repository.delete_all("index", sorted(repository.disk.list("index").keys() '
        '- {index}))\n            repository.delete_all("packs", obsolete)\n',
        '            repository.delete_all("packs", obsolete)\n'
        '            repository.delete_all("index", sorted(repository.disk.list("index").keys() '
        "- {index}))\n",
        "crash",
    ),
    Break(
        "prune deletes the old index before it writes the new one",
        "prune.py",
        "            index = repository.save_index(",
        '            repository.delete_all("index", sorted(repository.disk.list("index")))\n'
        "            index = repository.save_index(",
        "crash",
    ),
    Break(
        "prune only shares the lock",
        "prune.py",
        "lock(exclusive=True):\n        snapshots",
        "lock():\n        snapshots",
        "processes",
    ),
    Break(
        "a backup takes no lock",
        "backup.py",
        "    with repository.lock():\n",
        "    if True:\n",
        "processes",
    ),
    Break(
        "prune ignores snapshots it cannot read",
        "prune.py",
        "        if problems:\n",
        "        if False:\n",
        "corruption",
    ),
    Break(
        "prune does not notice that needed chunks are missing",
        "prune.py",
        "        if used - {blob.key for info in whole.values() for blob in info.blobs}:\n",
        "        if False:\n",
        "corruption",
    ),
    Break(
        "damaged bytes are decrypted without a check of their seal",
        "crypto.py",
        "            return self._aead.decrypt(offset.to_bytes(12), sealed, binding)\n"
        "        except InvalidTag:\n"
        '            raise Damaged("bytes were changed, moved or cut off") from None\n',
        "            return self._aead.decrypt(offset.to_bytes(12), sealed, binding)\n"
        "        except InvalidTag:\n"
        "            whole = self._aead.encrypt(offset.to_bytes(12), sealed[:-16], binding)\n"
        "            return whole[:-16]  # GCM is its own inverse\n",
        "corruption",
    ),
    Break(
        "a wrong chunk is returned",
        "packs.py",
        "if len(body) != blob.raw or self._keys.blob_id(blob.kind, body) != blob.id:",
        "if False:",
        "formats",
    ),
    Break(
        "a chunk is not bound to its kind and name",
        "packs.py",
        "        return _BINDING.pack(self.kind, self.codec, self.raw, self.id)\n",
        '        return b""\n',
        "formats",
    ),
    Break(
        "every part of a file is sealed with the same nonce",
        "crypto.py",
        "        return self._aead.encrypt(offset.to_bytes(12), data, binding)\n",
        "        return self._aead.encrypt(bytes(12), data, binding)\n",
        "rules",
    ),
    Break(
        "a file that was just written counts as unchanged",
        "scan.py",
        "        and newest < read_at - FRESH_NS\n",
        "",
        "backup",
    ),
    Break(
        "a replaced file counts as unchanged",
        "scan.py",
        "        and before.identity == identity(info)\n",
        "",
        "backup",
    ),
    Break(
        "a file that changes while it is read is not reported",
        "scan.py",
        "            part.left == 0\n",
        "            True or part.left == 0\n",
        "backup",
    ),
    Break(
        "an unreadable file is passed over in silence",
        "backup.py",
        "                self.report.problems.append(Problem(where, error.strerror or "
        "str(error)))\n",
        "",
        "backup",
    ),
    Break(
        "repeated names in a folder are accepted",
        "tree.py",
        "        if entry.name <= before:\n",
        "        if False:\n",
        "restore",
    ),
    Break(
        'names such as ".." are accepted',
        "tree.py",
        '        if entry.name in ("", ".", "..") or "/" in entry.name or "\\0" in entry.name:\n',
        "        if False:\n",
        "restore",
    ),
    Break(
        "a link in the target is followed",
        "restore.py",
        "    return stat.S_ISDIR(info.st_mode) and scan.odd_kind(info) is None\n",
        "    return True\n",
        "restore",
    ),
    Break(
        "existing files are replaced without being asked",
        "restore.py",
        "        if not self.overwrite:\n",
        "        if False:\n",
        "restore",
    ),
    Break(
        "restored files are not read back",
        "restore.py",
        "if self.verify and not self._has_content(entry, part):",
        "if False:",
        "restore",
    ),
    Break(
        "names that differ in case overwrite each other",
        "restore.py",
        "        if there and (there.st_dev, there.st_ino) in made:\n",
        "        if False:\n",
        "restore",
    ),
]


def tests_that_fail(change: Break) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="snapvault-break-", ignore_cleanup_errors=True) as name:
        copy = Path(name)
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(ROOT / "snapvault", copy / "snapvault", ignore=ignore)
        shutil.copytree(ROOT / "tests", copy / "tests", ignore=ignore)
        shutil.copy(ROOT / "pyproject.toml", copy)
        target = copy / "snapvault" / change.file
        source = target.read_text(encoding="utf-8")
        if source.count(change.old) != 1:
            raise SystemExit(f"cannot apply: {change.what}")
        target.write_text(source.replace(change.old, change.new), encoding="utf-8", newline="\n")
        environment = os.environ | {"PYTHONPATH": name, "PYTHONDONTWRITEBYTECODE": "1"}
        where = "import snapvault; print(snapvault.__file__)"
        loaded = subprocess.run(
            [sys.executable, "-c", where], cwd=copy, env=environment, capture_output=True, text=True
        ).stdout.strip()
        if copy.resolve() not in Path(loaded).resolve().parents:
            raise SystemExit(f"the tests would use {loaded}, not the changed copy")
        first = f"tests/test_{change.tests}.py"
        for tests in ([first], ["tests", f"--ignore={first}"]):
            output = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", *tests],
                cwd=copy,
                env=environment,
                capture_output=True,
                text=True,
            ).stdout
            if failed := re.findall(r"^(?:FAILED|ERROR) tests/(\S+)", output, re.MULTILINE):
                return failed
    return []


def main() -> int:
    wanted = " ".join(sys.argv[1:])
    missed = 0
    for change in BREAKS:
        if wanted not in change.what:
            continue
        failed = tests_that_fail(change)
        missed += not failed
        shown = f"{len(failed):3} failed, e.g. {failed[0]}" if failed else "NOT NOTICED"
        print(f"{change.what}\n    {shown}", flush=True)
    print(f"{missed} breaks went unnoticed" if missed else "every break was noticed")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
