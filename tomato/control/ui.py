"""Serves the front page at /, the test guide at /guide and the admin UI at /admin: plain files, no
build step.

The data behind /admin needs the admin token, or the reviewer token to read it.
"""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from tomato.common.settings import get_settings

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


@router.get("/guide")
async def guide() -> FileResponse:
    return FileResponse(FILES["guide.html"], headers=HEADERS)


@router.get("/api/guide")
async def guide_facts(request: Request) -> dict:
    """What the guide needs to run its examples. The reviewer login is given out only while the
    public test hooks are on, so a private installation never publishes it."""
    settings = get_settings()
    return {
        "test_hooks": settings.eval_hooks,
        "reviewer_token": (settings.reviewer_token or None) if settings.eval_hooks else None,
        "providers": request.app.state.registry.names,
    }


@router.get("/admin")
async def page() -> FileResponse:
    return FileResponse(FILES["index.html"], headers=HEADERS)


@router.get("/admin/{name}")
async def asset(name: str) -> FileResponse:
    if name not in FILES:
        raise HTTPException(404)
    return FileResponse(FILES[name], headers=HEADERS)
