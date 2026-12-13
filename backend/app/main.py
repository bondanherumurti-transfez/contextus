import truststore

truststore.inject_into_ssl()

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import os

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routers import crawl, session, chat, brief, waitlist, jobs, config, events, auth, portal
from app.services.analytics import init_amplitude, shutdown_amplitude
from app.services.database import init_db
from app.services.llm import check_configured_models
from app.services.telemetry import init_telemetry, instrument_app

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_telemetry()
    init_amplitude()
    logger.info("[startup] Running init_db...")
    try:
        await init_db()
        logger.info("[startup] init_db complete")
    except Exception as e:
        logger.error("[startup] init_db failed: %s — continuing without Neon", e)
    model_check_task = asyncio.create_task(check_configured_models())
    yield
    if not model_check_task.done():
        model_check_task.cancel()
        with suppress(asyncio.CancelledError):
            await model_check_task
    shutdown_amplitude()
    logger.info("[shutdown] App shutting down")


app = FastAPI(
    title="contextus API",
    description="Backend API for contextus - AI-powered chat widget for SMBs",
    version="1.0.0",
    lifespan=lifespan,
)

allowed_origins = os.getenv(
    "ALLOWED_ORIGINS", "http://localhost:8000,http://localhost:3000"
).split(",")

portal_url = os.getenv("PORTAL_FRONTEND_URL", "")
if portal_url:
    allowed_origins.append(portal_url)

allowed_origin_regex = os.getenv("ALLOWED_ORIGIN_REGEX", "")

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=allowed_origin_regex or None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(crawl.router, prefix="/api")
app.include_router(session.router, prefix="/api")
app.include_router(chat.router, prefix="/api")
app.include_router(brief.router, prefix="/api")
app.include_router(waitlist.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(config.router, prefix="/api")
app.include_router(events.router, prefix="/api")
app.include_router(auth.router)
app.include_router(portal.router)

instrument_app(app)


@app.get("/api/health")
async def health_check():
    return {"status": "ok"}
