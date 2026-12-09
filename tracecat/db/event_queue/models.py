"""SQLAlchemy models for the separate event queue Postgres database.

These models use their own ``MetaData`` and declarative base (never
``tracecat.db.models.Base``) so neither Alembic environment autogenerates the
other database's tables. No foreign keys reference the main application DB.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    CheckConstraint,
    Index,
    Integer,
    MetaData,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from tracecat.db.event_queue.types import SegmentSliceMetadata

EVENT_QUEUE_NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class EventQueueBase(DeclarativeBase):
    """Declarative base dedicated to the event queue database."""

    __abstract__ = True
    metadata = MetaData(naming_convention=EVENT_QUEUE_NAMING_CONVENTION)


class EventReceiver(EventQueueBase):
    """Per-(receiver instance, workspace) sequence fence for gap-free segment commits."""

    __tablename__ = "event_receiver"
    __table_args__ = (
        CheckConstraint("last_n >= 0", name="last_n_non_negative"),
        Index("ix_event_receiver_workspace_id", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    last_n: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )


class EventSegment(EventQueueBase):
    """Committed immutable object-storage segment pointer and per-shard slice map."""

    __tablename__ = "event_segment"
    __table_args__ = (
        UniqueConstraint("receiver_id", "workspace_id", "n"),
        CheckConstraint("n >= 1", name="n_positive"),
        CheckConstraint("byte_size >= 0", name="byte_size_non_negative"),
        CheckConstraint("slice_count >= 0", name="slice_count_non_negative"),
        Index("ix_event_segment_workspace_id_created_at", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    receiver_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    n: Mapped[int] = mapped_column(BigInteger, nullable=False)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    slice_count: Mapped[int] = mapped_column(Integer, nullable=False)
    slices: Mapped[list[SegmentSliceMetadata]] = mapped_column(JSONB, nullable=False)
    min_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    max_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class EventShardCursor(EventQueueBase):
    """Last segment sequence processed by a shard coalescer for one receiver/workspace."""

    __tablename__ = "event_shard_cursor"
    __table_args__ = (
        CheckConstraint("shard >= 0", name="shard_non_negative"),
        CheckConstraint("n >= 0", name="n_non_negative"),
        Index("ix_event_shard_cursor_workspace_id", "workspace_id"),
    )

    shard: Mapped[int] = mapped_column(Integer, primary_key=True)
    receiver_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    n: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
