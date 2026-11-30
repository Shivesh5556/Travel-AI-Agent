"""
Database setup with SQLAlchemy (async).

The old version of this project stored trips in a Python dictionary, so every
time you restarted uvicorn all the plans disappeared. Now they go in a real
database. SQLite by default (zero setup), Postgres if you want it - just
change DATABASE_URL in .env, no code changes needed.
"""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

import config


class Base(DeclarativeBase):
    """Every table below inherits from this."""
    pass


_IS_POSTGRES = config.DATABASE_URL.startswith("postgresql")

engine = create_async_engine(
    config.DATABASE_URL,
    echo=False,          # set True if you want to see every SQL query printed
    future=True,
    connect_args=config.DATABASE_CONNECT_ARGS,
    # Hosted Postgres (Neon, Supabase) closes idle connections. pool_pre_ping
    # checks a connection before using it, so a sleeping database never turns
    # into a 500 error on the first request after a quiet hour.
    **({"pool_pre_ping": True, "pool_recycle": 300} if _IS_POSTGRES else {}),
)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db():
    """Create the tables if they do not exist yet. Called once on startup."""
    import db_models  # noqa: F401  (importing registers the tables on Base)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
    print("[db] tables ready ->", engine.url.render_as_string(hide_password=True))


async def get_session():
    """FastAPI dependency: gives each request its own database session."""
    async with SessionLocal() as session:
        yield session


def _add_missing_columns(sync_conn):
    """
    create_all() never changes an existing table, so an old ghumi.db from
    v23 would crash on the new owner_id column. Add any missing nullable
    column by hand - a two-line migration instead of setting up Alembic.
    """
    from sqlalchemy import inspect, text
    inspector = inspect(sync_conn)
    if "trips" not in inspector.get_table_names():
        return
    have = {c["name"] for c in inspector.get_columns("trips")}
    if "owner_id" not in have:
        sync_conn.execute(text("ALTER TABLE trips ADD COLUMN owner_id VARCHAR(64)"))
        print("[db] added trips.owner_id")
    if "request" not in have:
        sync_conn.execute(text("ALTER TABLE trips ADD COLUMN request JSON"))
        print("[db] added trips.request")
    # SQLite does not enforce VARCHAR widths. PostgreSQL needs the explicit
    # widening so existing deployments accept the full UUID identifiers.
    if sync_conn.dialect.name == "postgresql":
        for table, column in (("trips", "id"), ("alerts", "id"), ("alerts", "trip_id")):
            columns = {c["name"]: c["type"] for c in inspector.get_columns(table)}
            if getattr(columns.get(column), "length", 32) < 32:
                sync_conn.execute(text(
                    f"ALTER TABLE {table} ALTER COLUMN {column} TYPE VARCHAR(32)"))
