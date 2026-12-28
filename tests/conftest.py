from __future__ import annotations

import os
import random
import threading
import time
from collections.abc import Iterator

import pytest

# Set to 1, this makes every thread switch late at random, as an overloaded machine does.
STALLS = os.environ.get("SNAPVAULT_TEST_STALLS") == "1"


@pytest.fixture(autouse=True)
def stalls() -> Iterator[None]:
    if not STALLS:
        yield
        return
    done = threading.Event()

    def hog() -> None:
        while not done.is_set():
            until = time.monotonic() + random.uniform(0, 0.2)
            while time.monotonic() < until:
                pass
            time.sleep(random.uniform(0, 0.05))

    threads = [threading.Thread(target=hog) for _ in range(3)]
    for thread in threads:
        thread.start()
    yield
    done.set()
    for thread in threads:
        thread.join()
