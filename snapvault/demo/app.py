"""HTTP API and page for the demo. The library and the command line do not use it."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from snapvault.demo.vault import DemoError, DemoVault
from snapvault.errors import Refused, SnapVaultError

PAGE = Path(__file__).parent / "static" / "index.html"

State = dict[str, Any]


def create_app(folder: str | None = None) -> FastAPI:
    vault = DemoVault(folder or os.environ.get("SNAPVAULT_DEMO_DIR") or None)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        vault.close()

    app = FastAPI(title="SnapVault demo", version="0.1.0", lifespan=lifespan)
    app.state.vault = vault

    def problem(status: int, title: str, detail: str) -> JSONResponse:
        return JSONResponse(
            {"type": "about:blank", "title": title, "status": status, "detail": detail},
            status,
            media_type="application/problem+json",
        )

    @app.exception_handler(DemoError)
    @app.exception_handler(SnapVaultError)
    async def conflict(_: Request, error: Exception) -> JSONResponse:
        if isinstance(error, Refused):
            return problem(404, "Not found", str(error))
        return problem(409, "Not possible right now", str(error))

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        return problem(422, "Invalid request", f"{where}: {first['msg']}")

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PAGE)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/state")
    def state() -> State:
        """The folder, all snapshots, what they share, and the last result."""
        return vault.state()

    @app.post("/api/change/{what}")
    def change(what: Literal["insert", "edit", "copy", "note"]) -> State:
        """Change the folder. Nothing is stored until the next backup."""
        return vault.change(what)

    @app.post("/api/backup")
    def backup() -> State:
        """Make a snapshot of the folder."""
        return vault.back_up()

    @app.post("/api/restore/{snapshot}")
    def restore(snapshot: str) -> State:
        """Restore into a new folder and compare with SHA-256 sums from backup time."""
        return vault.restore(snapshot)

    @app.post("/api/forget")
    def forget(keep: Annotated[int, Query(ge=1, le=100)] = 2) -> State:
        """Keep the newest snapshots, then prune."""
        return vault.forget(keep)

    simple: dict[str, tuple[Callable[[], State], str]] = {
        "corrupt": (vault.corrupt, "Flip one bit in a pack."),
        "check": (vault.check, "Decrypt and compare every chunk."),
        "repair": (vault.repair, "Rebuild the index without damaged chunks, then back up again."),
        "reset": (vault.reset, "Start over with fresh files."),
    }
    for name, (action, text) in simple.items():
        app.add_api_route(f"/api/{name}", action, methods=["POST"], description=text, name=name)

    return app
