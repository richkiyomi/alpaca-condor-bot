# db_test.py

import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError


def build_db_url() -> str:
    """Build a PostgreSQL connection URL from .env variables."""
    load_dotenv()

    host = os.getenv("DATABASE_HOST")
    name = os.getenv("DATABASE_NAME")
    port = os.getenv("DATABASE_PORT", "5432")
    user = os.getenv("DATABASE_USER")
    password = os.getenv("DATABASE_PASSWORD")

    missing = [
        key
        for key, value in [
            ("DATABASE_HOST", host),
            ("DATABASE_NAME", name),
            ("DATABASE_USER", user),
            ("DATABASE_PASSWORD", password),
        ]
        if not value
    ]
    if missing:
        raise RuntimeError(f"Missing required DB env vars: {', '.join(missing)}")

    # postgresql+psycopg2://user:password@host:port/dbname
    return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{name}"


def main():
    try:
        db_url = build_db_url()
    except RuntimeError as e:
        print(f"[DB TEST] Config error: {e}")
        return

    print("[DB TEST] Attempting to connect to PostgreSQL...")

    # Azure usually requires SSL
    engine = create_engine(
        db_url,
        connect_args={"sslmode": "require"},
        pool_pre_ping=True,
    )

    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT version();"))
            version = result.scalar()
            print("[DB TEST] ✅ Connection successful!")
            print(f"[DB TEST] PostgreSQL version: {version}")
    except SQLAlchemyError as e:
        print("[DB TEST] ❌ Connection failed.")
        print(f"[DB TEST] Error: {e}")


if __name__ == "__main__":
    main()
