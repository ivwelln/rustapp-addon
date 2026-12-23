from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModerationControl(Base):
    __tablename__ = "moderation_control"

    project_id: Mapped[int] = mapped_column(primary_key=True)
    autoban_enabled: Mapped[bool] = mapped_column(server_default=true())
    poll_seconds: Mapped[int] = mapped_column(server_default="150")
    p01_tolerance_seconds: Mapped[int | None]
    __table_args__ = (
        CheckConstraint("p01_tolerance_seconds BETWEEN 0 AND 259200", name="ck_p01_tolerance"),
    )


class CollectionJob(Base):
    __tablename__ = "collection_jobs"
    project_id: Mapped[int] = mapped_column(primary_key=True)
    steam_id: Mapped[str] = mapped_column(Text, primary_key=True)
    requested_at: Mapped[int] = mapped_column(BigInteger)
    collected_at: Mapped[int | None] = mapped_column(BigInteger)
    due_at: Mapped[int | None] = mapped_column(BigInteger, index=True)
    report_pending: Mapped[bool] = mapped_column(server_default="false")
    playtime_due_at: Mapped[int | None] = mapped_column(BigInteger)
    kill_feed_covered_from: Mapped[int | None] = mapped_column(BigInteger)
    kill_feed_covered_through: Mapped[int | None] = mapped_column(BigInteger)


class Observation(Base):
    __tablename__ = "rustapp_observations"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int]
    steam_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[dict] = mapped_column(JSONB)
    request_params: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (Index("ix_observation_lookup", "project_id", "steam_id", "source", "id"),)


class CombatKill(Base):
    __tablename__ = "combat_kills"
    project_id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    server_id: Mapped[int]
    steam_id: Mapped[str] = mapped_column(Text)
    at: Mapped[int] = mapped_column(BigInteger)
    facts: Mapped[dict] = mapped_column(JSONB)
    payload: Mapped[dict | None] = mapped_column(JSONB)
    __table_args__ = (
        Index("ix_kill_window", "project_id", "steam_id", "server_id", "at"),
        Index("ix_kill_dashboard", "project_id", "steam_id", "at"),
    )


class CombatDeath(Base):
    __tablename__ = "combat_deaths"
    __table_args__ = (Index("ix_death_dashboard", "project_id", "steam_id", "at"),)

    project_id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    steam_id: Mapped[str] = mapped_column(Text)
    at: Mapped[int] = mapped_column(BigInteger)


class ReferenceBan(Base):
    __tablename__ = "rustapp_bans"
    project_id: Mapped[int] = mapped_column(primary_key=True)
    ban_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    steam_id: Mapped[str] = mapped_column(Text)
    at: Mapped[int] = mapped_column(BigInteger)
    signed_at: Mapped[int | None] = mapped_column(BigInteger)
    server_id: Mapped[int | None]
    pirated: Mapped[bool]
    eligible: Mapped[bool]
    payload: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (
        Index("ix_ban_registration", "project_id", "signed_at"),
        Index("ix_ban_time", "project_id", "at"),
    )


class Decision(Base):
    __tablename__ = "moderation_decisions"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int]
    steam_id: Mapped[str] = mapped_column(Text)
    server_id: Mapped[int]
    connected_at: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    primary_pattern: Mapped[str] = mapped_column(Text)
    matches: Mapped[dict] = mapped_column(JSONB)
    ban_ip: Mapped[str | None] = mapped_column(Text)
    external_id: Mapped[int | None] = mapped_column(BigInteger)
    joined_at: Mapped[int | None] = mapped_column(BigInteger)
    reference_ban_id: Mapped[int | None] = mapped_column(BigInteger)
    verdict: Mapped[str | None] = mapped_column(Text)
    eligibility: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    verdict_note: Mapped[str | None] = mapped_column(Text)
    verdict_at: Mapped[int | None] = mapped_column(BigInteger)
    __table_args__ = (
        Index(
            "uq_decision_session",
            "project_id",
            "steam_id",
            "server_id",
            "connected_at",
            unique=True,
        ),
    )


class TelegramContact(Base):
    __tablename__ = "telegram_contacts"

    project_id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(String(32))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    __table_args__ = (
        CheckConstraint("chat_id > 0", name="private_chat"),
        Index("ix_telegram_contacts_recent", project_id, last_seen_at.desc(), chat_id.desc()),
    )


class TelegramSubscription(Base):
    __tablename__ = "telegram_subscriptions"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    dashboard_id: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(String(32))
    profile_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    subscribed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class TelegramBanNotification(Base):
    __tablename__ = "telegram_ban_notifications"

    decision_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("moderation_decisions.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    # Ties the delivery to one subscription. Legacy deliveries have no subscription.
    subscription_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index(
            "ix_telegram_ban_pending",
            "decision_id",
            "chat_id",
            postgresql_where=text("message_id IS NULL AND subscription_at IS NOT NULL"),
        ),
    )


class TelegramRustAppAlert(Base):
    __tablename__ = "telegram_rustapp_alerts"

    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_subscriptions.chat_id", ondelete="CASCADE"),
        primary_key=True,
    )
    project_id: Mapped[int] = mapped_column(primary_key=True)
    endpoint: Mapped[str] = mapped_column(Text, primary_key=True)
    problem: Mapped[str] = mapped_column(Text, primary_key=True)
    occurrences: Mapped[int]
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retry_seconds: Mapped[int | None] = mapped_column(BigInteger)


class TelegramKDNotice(Base):
    __tablename__ = "telegram_kd_notices"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int]
    server_id: Mapped[int]
    steam_id: Mapped[str] = mapped_column(Text)
    connected_at: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("telegram_subscriptions.chat_id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text, server_default="kd")
    card: Mapped[str] = mapped_column(Text)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str | None] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        Index(
            "uq_kd_session",
            "project_id",
            "steam_id",
            "server_id",
            "connected_at",
            "chat_id",
            "kind",
            unique=True,
        ),
        Index(
            "ix_kd_dispatch", "id", postgresql_where=text("message_id IS NULL OR reply IS NOT NULL")
        ),
        Index("ix_kd_actions", "id", postgresql_where=text("action IS NOT NULL")),
    )


class RegistrationBatch(Base):
    __tablename__ = "registration_batches"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int]
    start_s: Mapped[int] = mapped_column(BigInteger)
    end_s: Mapped[int] = mapped_column(BigInteger)
    mode: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(server_default="1")
    stats: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        Index("ix_batch_project", "project_id", "mode"),
        CheckConstraint("start_s <= end_s AND end_s - start_s < 259200", name="ck_batch_span"),
        CheckConstraint(
            "mode IN ('review','observe','suggested','ignored','expired')",
            name="ck_batch_mode",
        ),
    )


class BatchNotice(Base):
    __tablename__ = "telegram_batch_notices"
    batch_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("registration_batches.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_subscriptions.chat_id", ondelete="CASCADE"),
        primary_key=True,
    )
    message_id: Mapped[int | None] = mapped_column(BigInteger)


class TelegramGrant(Base):
    __tablename__ = "telegram_grants"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int]
    discord_id: Mapped[str] = mapped_column(Text)
    digest: Mapped[str | None] = mapped_column(Text, unique=True)
    permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp() + interval '24 hours'")
    )
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index(
            "uq_live_telegram_discord",
            "project_id",
            "discord_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "uq_live_telegram_chat",
            "project_id",
            "chat_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class TelegramActivationLimit(Base):
    __tablename__ = "telegram_activation_limits"
    project_id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    failures: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_telegram_activation_expiry", "expires_at"),)
