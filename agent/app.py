"""The refund agent as its own service: uvicorn agent.app:app --port 8002"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from .api import open_agent, router


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with open_agent() as app.state.agent:
        yield


app = FastAPI(title="Tomato refund agent", lifespan=lifespan)
app.include_router(router)


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/agent")


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
