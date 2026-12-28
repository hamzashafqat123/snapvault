from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from snapvault.demo.app import create_app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(create_app(str(tmp_path / "demo"))) as client:
        yield client


def post(client: TestClient, path: str) -> dict[str, Any]:
    response = client.post(f"/api/{path}")
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = response.json()
    return answer


def test_an_insert_stores_little(client: TestClient) -> None:
    post(client, "change/insert")
    newest = post(client, "backup")["snapshots"][-1]
    assert newest["size"] > 1_900_000
    assert 0 < newest["new_bytes"] < 100_000
    assert newest["fixed_blocks_bytes"] > 1_200_000
    sizes = {file["path"]: [size for _, size in file["runs"]] for file in newest["files"]}
    assert all(sum(sizes[file["path"]]) == file["size"] for file in newest["files"])


def test_a_copy_stores_no_content(client: TestClient) -> None:
    post(client, "change/copy")
    state = post(client, "backup")
    assert state["snapshots"][-1]["new_bytes"] < 20_000  # only listings
    assert "8 of" not in state["result"]["text"]


def test_damage_is_found_and_repaired(client: TestClient) -> None:
    first = client.get("/api/state").json()["snapshots"][0]["id"]
    post(client, "corrupt")
    state = post(client, "check")
    assert not state["result"]["ok"]
    assert len(state["snapshots"][0]["damaged"]) == 1
    result = post(client, f"restore/{first}")["result"]
    assert not result["ok"] and "0 are wrong, 1 are reported as lost" in result["text"]
    assert post(client, "repair")["result"]["ok"]
    assert post(client, f"restore/{first}")["result"]["ok"]


def test_forget_and_limits(client: TestClient) -> None:
    for _ in range(11):
        post(client, "change/note")
        post(client, "backup")
    refused = client.post("/api/backup")
    assert refused.status_code == 409
    assert refused.headers["content-type"] == "application/problem+json"
    state = post(client, "forget?keep=2")
    assert len(state["snapshots"]) == 2
    assert client.post("/api/restore/ffffffff").status_code == 404
    assert client.post("/api/change/everything").status_code == 422
    assert len(post(client, "reset")["snapshots"]) == 1


def test_it_continues_after_a_restart(tmp_path: Path) -> None:
    home = str(tmp_path / "demo")
    with TestClient(create_app(home)) as client:
        before = post(client, "change/edit")
    with TestClient(create_app(home)) as client:
        after = client.get("/api/state").json()
        assert after["snapshots"] == before["snapshots"]
        assert after["pending"] == before["pending"]
        assert client.get("/api/health").json() == {"status": "ok"}
        assert "SnapVault" in client.get("/").text


def test_a_temporary_demo_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SNAPVAULT_DEMO_DIR", raising=False)
    app = create_app()
    home: Path = app.state.vault.home
    with TestClient(app):
        assert home.exists()
    assert not home.exists()
