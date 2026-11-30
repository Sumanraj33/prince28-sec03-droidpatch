"""Async SQLAlchemy engine and session factory."""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from droidpatch.config import Settings
from droidpatch.db import database as db_database


def make_engine(settings: Settings) -> AsyncEngine:
    """Return an async engine for `settings` (or the default engine if none is overridden)."""
    url = getattr(settings, "database_url", "")
    if url:
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return create_async_engine(url, pool_pre_ping=True)
    return db_database.engine


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Return an async session factory bound to `engine`."""
    if engine is db_database.engine:
        return db_database.SessionLocal
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
