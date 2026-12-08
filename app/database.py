import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./jodi.db")

# Make sure Postgres addresses use the psycopg2 driver we installed
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

# Columns added after the first version. Added to existing tables on startup.
NEW_COLUMNS = {
    "ride_requests": {
        "pickup_label": "VARCHAR DEFAULT ''",
        "drop_label": "VARCHAR DEFAULT ''",
        "created_at": "TIMESTAMP",
    },
    "ride_groups": {
        "organizer_request_id": "INTEGER",
        "created_at": "TIMESTAMP",
        "confirmed_at": "TIMESTAMP",
        "driver_id": "INTEGER",
        "driver_assigned_at": "TIMESTAMP",
        "completed_at": "TIMESTAMP",
    },
    "group_members": {
        "status": "VARCHAR DEFAULT 'accepted'",
        "responded_at": "TIMESTAMP",
        "share_token": "VARCHAR",
    },
}


def ensure_columns():
    """Add new columns to tables that already exist (works on SQLite and PostgreSQL)."""
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, cols in NEW_COLUMNS.items():
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, col_type in cols.items():
                if name not in existing:
                    conn.execute(text("ALTER TABLE " + table + " ADD COLUMN " + name + " " + col_type))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()