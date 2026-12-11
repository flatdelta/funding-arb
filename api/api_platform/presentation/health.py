"""Process-level liveness probe - does not touch upstream artefacts."""

from __future__ import annotations

from fastapi import APIRouter


alive_router = APIRouter()


@alive_router.get("/api/v1/_alive")
async def alive() -> dict[str, str]:
    return {"status": "ok"}
