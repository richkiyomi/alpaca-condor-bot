# models.py — SQLAlchemy ORM models for Iron Condor trading

import os
from datetime import datetime

from dotenv import load_dotenv
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Date,
    DateTime,
    Boolean,
    Numeric,
    Float,
    ForeignKey,
    Text,
    func,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

# ------------ DB SETUP ------------

load_dotenv()

DB_HOST = os.getenv("DATABASE_HOST")
DB_NAME = os.getenv("DATABASE_NAME")
DB_PORT = os.getenv("DATABASE_PORT", "5432")
DB_USER = os.getenv("DATABASE_USER")
DB_PASSWORD = os.getenv("DATABASE_PASSWORD")

missing = [
    key
    for key, value in [
        ("DATABASE_HOST", DB_HOST),
        ("DATABASE_NAME", DB_NAME),
        ("DATABASE_USER", DB_USER),
        ("DATABASE_PASSWORD", DB_PASSWORD),
    ]
    if not value
]
if missing:
    raise RuntimeError(f"Missing required DB env vars: {', '.join(missing)}")

DB_URL = f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

engine = create_engine(
    DB_URL,
    connect_args={"sslmode": "require"},  # Azure typically requires SSL
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

Base = declarative_base()

# ------------ MODELS ------------


class IronCondor(Base):
    """
    One row per iron condor "strategy" (all 4 legs together).
    """

    __tablename__ = "iron_condors"

    id = Column(Integer, primary_key=True, index=True)

    # Optional human-readable tag like "CONDOR-QQQ-2025-12-19-123456"
    external_tag = Column(String, unique=True, nullable=True, index=True)

    underlying_symbol = Column(String, nullable=False, index=True)
    expiration_date = Column(Date, nullable=False, index=True)

    dte_at_entry = Column(Integer, nullable=True)

    # PENDING_OPEN, OPEN, PARTIALLY_OPEN, CLOSING, CLOSED, CANCELLED, etc.
    status = Column(String, nullable=False, default="PENDING_OPEN", index=True)

    entry_time = Column(DateTime(timezone=True), nullable=True)
    exit_time = Column(DateTime(timezone=True), nullable=True)

    # Per condor (4 legs combined), in dollars
    entry_net_credit = Column(Numeric(12, 4), nullable=True)  # >0 = credit
    exit_net_debit = Column(Numeric(12, 4), nullable=True)
    realized_pnl = Column(Numeric(12, 4), nullable=True)

    max_profit = Column(Numeric(12, 4), nullable=True)
    max_loss = Column(Numeric(12, 4), nullable=True)

    # Scanner ranking score
    score = Column(Float, nullable=True)

    # Strategy parameters
    wing_width = Column(Numeric(12, 4), nullable=True)
    otm_pct = Column(Numeric(6, 4), nullable=True)
    credit_ratio = Column(Numeric(6, 4), nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    legs = relationship(
        "IronCondorLeg",
        back_populates="condor",
        cascade="all, delete-orphan",
    )

    orders = relationship(
        "Order",
        back_populates="condor",
        cascade="all, delete-orphan",
    )


class IronCondorLeg(Base):
    """
    One row per leg in a condor (PUT_LONG, PUT_SHORT, CALL_LONG, CALL_SHORT).
    """

    __tablename__ = "iron_condor_legs"

    id = Column(Integer, primary_key=True, index=True)

    condor_id = Column(
        Integer,
        ForeignKey("iron_condors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # PUT_LONG, PUT_SHORT, CALL_LONG, CALL_SHORT
    leg_role = Column(String, nullable=False, index=True)

    option_symbol = Column(String, nullable=False, index=True)
    option_type = Column(String, nullable=False)  # 'call' or 'put'
    strike_price = Column(Numeric(12, 4), nullable=False)
    expiration_date = Column(Date, nullable=False)

    # How we open/close this leg logically
    side_open = Column(String, nullable=False)  # 'buy' or 'sell'
    side_close = Column(String, nullable=True)  # 'buy' or 'sell'

    quantity = Column(Integer, nullable=False)

    # Average prices over all fills for this leg
    open_avg_price = Column(Numeric(12, 4), nullable=True)
    close_avg_price = Column(Numeric(12, 4), nullable=True)

    # Per-leg realized P&L in dollars (for all contracts)
    realized_pnl = Column(Numeric(12, 4), nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    condor = relationship("IronCondor", back_populates="legs")

    orders = relationship(
        "Order",
        back_populates="leg",
        cascade="all, delete-orphan",
    )


class Order(Base):
    """
    One row per broker order (open or close, per leg).
    Mirrors Alpaca /v2/orders.
    """

    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)

    alpaca_order_id = Column(String, nullable=True, index=True)
    client_order_id = Column(String, nullable=True, index=True)

    condor_id = Column(
        Integer,
        ForeignKey("iron_condors.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    leg_id = Column(
        Integer,
        ForeignKey("iron_condor_legs.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # TRUE for opening the condor, FALSE for closing
    is_opening = Column(Boolean, nullable=False, default=True)

    side = Column(String, nullable=False)  # 'buy' or 'sell'
    order_type = Column(String, nullable=False)  # 'limit', 'market', etc.
    time_in_force = Column(String, nullable=True)  # 'day', 'gtc', etc.

    limit_price = Column(Numeric(12, 4), nullable=True)

    # Alpaca order status: NEW, PARTIALLY_FILLED, FILLED, CANCELLED, REJECTED, etc.
    status = Column(String, nullable=False, default="NEW", index=True)

    qty = Column(Integer, nullable=False)
    filled_qty = Column(Integer, nullable=False, default=0)

    avg_fill_price = Column(Numeric(12, 4), nullable=True)
    last_fill_price = Column(Numeric(12, 4), nullable=True)

    submitted_at = Column(DateTime(timezone=True), nullable=True)
    filled_at = Column(DateTime(timezone=True), nullable=True)
    canceled_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    condor = relationship("IronCondor", back_populates="orders")
    leg = relationship("IronCondorLeg", back_populates="orders")

    fills = relationship(
        "Fill",
        back_populates="order",
        cascade="all, delete-orphan",
    )


class Fill(Base):
    """
    One row per fill event (partial or full).
    """

    __tablename__ = "fills"

    id = Column(Integer, primary_key=True, index=True)

    order_id = Column(
        Integer,
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    fill_time = Column(DateTime(timezone=True), nullable=False)
    qty = Column(Integer, nullable=False)
    price = Column(Numeric(12, 4), nullable=False)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # Relationships
    order = relationship("Order", back_populates="fills")


# ------------ UTILITIES ------------

def get_db_session():
    """Convenience helper to get a new Session."""
    return SessionLocal()


if __name__ == "__main__":
    # Running this file directly will create all tables in the database.
    print("Creating tables in database...")
    Base.metadata.create_all(bind=engine)
    print("Done.")
