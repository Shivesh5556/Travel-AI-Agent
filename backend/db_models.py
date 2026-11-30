"""
The database tables.

Tables:
  trips          - one row per trip somebody planned
  alerts         - things the background monitor agent noticed later
  shared_trips   - read-only snapshots behind a share link (v32)
  trip_groups    - a group trip: a plan snapshot friends can vote on (v33)
  group_members  - who joined a group (a display name, no account)
  group_votes    - one thumbs up/down per member per stop
  group_expenses - money actually spent on the trip, and who shares it

The big plan JSON (itinerary, hotels, flights) is stored in a JSON column
instead of 10 separate tables. For a project this size that is the sane
choice, and SQLite and Postgres both support JSON fine.
"""

import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


def new_id() -> str:
    """128-bit random identifier; private access still requires a session."""
    return uuid.uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc)


class Trip(Base):
    __tablename__ = "trips"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)

    # what the user asked for
    source_city: Mapped[str] = mapped_column(String(120))
    destination_city: Mapped[str] = mapped_column(String(120))
    start_date: Mapped[str] = mapped_column(String(10))     # "2026-09-14"
    end_date: Mapped[str] = mapped_column(String(10))
    travelers: Mapped[int] = mapped_column(Integer, default=1)
    budget_inr: Mapped[int] = mapped_column(Integer)
    interests: Mapped[list] = mapped_column(JSON, default=list)
    travel_style: Mapped[str] = mapped_column(String(20), default="balanced")
    notes: Mapped[str] = mapped_column(Text, default="")     # free text like "no early flights"

    # what the agent produced
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/running/done/failed
    # Anonymous browser id (X-Client-Id header). "My trips" only lists your
    # own trips and only you can delete them; a share link still opens.
    owner_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True, default=None)
    plan: Mapped[dict] = mapped_column(JSON, default=dict)
    # The full request as submitted (adults, children, confirmed map points...).
    # The chat editor (agent/editor.py) changes a copy of it and plans again.
    request: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    trace: Mapped[list] = mapped_column(JSON, default=list)  # every agent step, for the UI + viva
    replan_rounds: Mapped[int] = mapped_column(Integer, default=0)
    fits_budget: Mapped[bool] = mapped_column(Boolean, default=False)
    total_cost_inr: Mapped[int] = mapped_column(Integer, default=0)

    # how expensive was it for US to plan this
    plan_cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    plan_ms: Mapped[float] = mapped_column(Float, default=0.0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    alerts: Mapped[list["Alert"]] = relationship(back_populates="trip", cascade="all, delete-orphan")


class Alert(Base):
    """
    Written by monitor.py, the agent that keeps running after you close the
    tab. Example: rain now forecast for Day 3, here is a swapped plan.
    """
    __tablename__ = "alerts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    trip_id: Mapped[str] = mapped_column(ForeignKey("trips.id"))
    kind: Mapped[str] = mapped_column(String(40))       # "weather" / "budget"
    severity: Mapped[str] = mapped_column(String(20), default="info")  # info / warning
    message: Mapped[str] = mapped_column(Text)
    suggestion: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    trip: Mapped[Trip] = relationship(back_populates="alerts")


def new_share_token() -> str:
    """Long and random: a share link is the only key to a shared trip."""
    return secrets.token_urlsafe(18)


class SharedTrip(Base):
    """
    A read-only COPY of a finished plan, behind an unguessable link.

    Why a copy and not a pointer to the trip? Trips are private and view-once:
    the owner's browser deletes its trip when they are done, and monitor.py
    clears anything older than TRIP_TTL_HOURS. A share link that died the
    moment you closed your tab would be useless, so sharing takes a snapshot
    that lives for SHARE_TTL_DAYS. The snapshot leaves out the traveller's
    notes, what we read from them and their chat edits - those can be personal.
    """
    __tablename__ = "shared_trips"

    token: Mapped[str] = mapped_column(String(40), primary_key=True, default=new_share_token)
    trip_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    plan: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


# ---------------------------------------------------------------------------
# v33: group trips
# ---------------------------------------------------------------------------
# Separate tables (not one JSON blob) on purpose: when two friends add an
# expense at the same moment, each is its own INSERT, so neither overwrites
# the other. A JSON list updated by read-modify-write would lose one.

class TripGroup(Base):
    """A plan snapshot that a group can vote on and log expenses against."""
    __tablename__ = "trip_groups"

    token: Mapped[str] = mapped_column(String(40), primary_key=True, default=new_share_token)
    trip_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    plan: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class GroupMember(Base):
    __tablename__ = "group_members"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    group_token: Mapped[str] = mapped_column(ForeignKey("trip_groups.token", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(40))
    # A member proves who they are with a random key kept in their browser.
    # Only its SHA-256 is stored, like a password.
    key_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class GroupVote(Base):
    __tablename__ = "group_votes"
    __table_args__ = (UniqueConstraint("group_token", "member_id", "stop_key", name="one_vote_per_stop"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    group_token: Mapped[str] = mapped_column(ForeignKey("trip_groups.token", ondelete="CASCADE"), index=True)
    member_id: Mapped[str] = mapped_column(ForeignKey("group_members.id", ondelete="CASCADE"))
    stop_key: Mapped[str] = mapped_column(String(120))
    value: Mapped[int] = mapped_column(Integer)            # +1 or -1


class GroupExpense(Base):
    __tablename__ = "group_expenses"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    group_token: Mapped[str] = mapped_column(ForeignKey("trip_groups.token", ondelete="CASCADE"), index=True)
    payer_id: Mapped[str] = mapped_column(ForeignKey("group_members.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(String(32))
    amount_inr: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(30), default="Other")
    note: Mapped[str] = mapped_column(String(120), default="")
    split_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
