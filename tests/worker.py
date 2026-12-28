"""A real process that works on a repository and can be held at any step.

    python -m tests.worker REPOSITORY SEED HOLD ACTION [ARGUMENT]

HOLD is "" or "STEP:NUMBER", for example "rename:2": stop before the second rename. "locked:1"
stops right after the lock was taken. The process then prints "held" and goes on when it reads a
line. At the end it prints a line of JSON.
"""

from __future__ import annotations

import json
import random
import sys
from collections.abc import Callable

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.disk import LocalDisk
from snapvault.errors import SnapVaultError
from snapvault.prune import forget_these, prune
from tests.support import reopen
from tests.test_crash import small_packs


class HeldDisk(LocalDisk):
    def __init__(self, root: str, hold: str) -> None:
        super().__init__(root)
        step, _, number = hold.partition(":")
        self.hold = (step, int(number or 0))
        self.counts: dict[str, int] = {}
        self.steps = 0

    def pass_by(self, *names: str) -> None:
        for name in names:
            self.counts[name] = self.counts.get(name, 0) + 1
            if (name, self.counts[name]) == self.hold:
                print("held", flush=True)
                sys.stdin.readline()

    def write(self, path: str, content: bytes) -> None:
        self.pass_by("write", "step")
        super().write(path, content)

    def rename(self, source: str, target: str) -> None:
        self.pass_by("rename", "step", f"rename-{target.partition('/')[0]}")
        super().rename(source, target)

    def delete(self, path: str) -> None:
        self.pass_by("delete", "step", f"delete-{path.partition('/')[0]}")
        super().delete(path)

    def try_lock(self, path: str, exclusive: bool) -> Callable[[], None] | None:
        release = super().try_lock(path, exclusive)
        self.pass_by("locked" if release else "busy")
        return release


def main() -> None:
    root, seed, hold, action, *arguments = sys.argv[1:]
    random.seed(int(seed))
    disk = HeldDisk(root, hold)
    repository = small_packs(reopen(disk))
    repository.wait = 60 if hold.startswith("busy") else 0
    answer: dict[str, object] = {}
    try:
        if action == "backup":
            report = back_up(repository, arguments[0])
            answer = {"snapshot": report.snapshot, "new": report.new_chunks}
        elif action == "prune":
            answer = {"after": prune(repository, max_unused=0).after}
        elif action == "forget":
            answer = {"gone": forget_these(repository, arguments)}
        else:
            answer = {"ok": check(repository, read_data=True).ok}
    except SnapVaultError as error:
        answer = {"error": type(error).__name__}
    answer["steps"] = disk.counts.get("step", 0)
    print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
