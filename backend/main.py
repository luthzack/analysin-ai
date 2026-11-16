import logging

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.api.errors import install_error_handling
from backend.api.v1 import router as api_v1_router
from backend.core.config import get_settings
from backend.core.logging import configure_logging
from backend.database.dependencies import get_db

_settings = get_settings()
configure_logging(_settings.LOG_LEVEL, _settings.LOG_FORMAT)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Analysin AI",
    description="Evidence-based Crypto Market Intelligence Platform",
    version="0.1.0"
)
install_error_handling(app)
app.include_router(api_v1_router)


@app.get("/")
async def root():
    return {
        "application": "Analysin AI",
        "status": "running",
        "version": "0.1.0"
    }


@app.get("/health")
async def health():
    return {"status": "healthy"}


@app.get("/health/database")
def database_health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))

        return {
            "status": "healthy",
            "database": "connected"
        }

    except SQLAlchemyError as exc:
        logger.error("Database health check failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Database unavailable"
        ) from exc
