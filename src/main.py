"""ASGI application for the multi-agent investment system, served by uvicorn."""

from contextlib import asynccontextmanager
from fastapi import FastAPI

from app.api.auth import router as auth_router
from app.api.endpoints.research_jobs import router as research_job_router
from app.api.endpoints.sec import router as sec_router

from app.task_queue.broker import broker


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start and stop the task queue broker.

    The schema comes from ``alembic upgrade head``, which runs before startup.
    """
    await broker.startup()
    yield
    await broker.shutdown()


app = FastAPI(lifespan=lifespan)
app.include_router(sec_router)
app.include_router(research_job_router)
app.include_router(auth_router)
