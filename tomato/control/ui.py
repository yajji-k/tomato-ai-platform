"""Serves the front page at / and the admin UI at /admin: plain files, no build step.

The data behind /admin needs the admin token.
"""

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter(include_in_schema=False)
STATIC = Path(__file__).parent / "static"
FILES = {p.name: p for p in STATIC.iterdir() if p.is_file()}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


@router.get("/")
async def home() -> FileResponse:
    return FileResponse(FILES["home.html"])


@router.get("/admin")
async def page() -> FileResponse:
    return FileResponse(FILES["index.html"], headers=HEADERS)


@router.get("/admin/{name}")
async def asset(name: str) -> FileResponse:
    if name not in FILES:
        raise HTTPException(404)
    return FileResponse(FILES[name], headers=HEADERS)
