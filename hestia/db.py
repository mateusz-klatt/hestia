"""SQLite persistence foundation — SQLAlchemy 2.0 models + Alembic-managed schema.

INERT in Phase 1: nothing in the live path imports this module yet. It defines the
on-disk schema (one SQLite DB, default ``/data/hestia.db`` via ``HESTIA_DB``) that
later phases migrate the registry / automations / users / settings / audit onto. The
in-memory model stays the source of truth; this is the durability layer (see the #57
migration plan). Importing JSON state, cutting persistence over, and the cancel-safe
``_db_write_and_settle`` write path all land in later, separately-reviewed phases.

We use SYNC SQLAlchemy (driven from the event loop via ``run_in_executor`` in later
phases), NOT async/aiosqlite — it matches hestia's existing offload pattern. Durability
PRAGMAs (WAL, ``synchronous=FULL``, foreign keys, ``busy_timeout``) are set per
connection. Schema changes go through Alembic migrations (``hestia/migrations``), run
programmatically at startup (``init_db``) — never runtime autogenerate.

This module deliberately does NOT use ``from __future__ import annotations``: the
SQLAlchemy declarative mapper resolves ``Mapped[...]`` annotations at class-creation
time, and real (non-stringised) PEP 604 unions are the most robust on Python 3.14.
"""
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import RLock

from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from sqlalchemy import CheckConstraint, URL, Engine, ForeignKey, ForeignKeyConstraint, Index, JSON, String, Text, UniqueConstraint, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

DEFAULT_DB_PATH = "/data/hestia.db"


def db_path() -> Path:
    """The SQLite file path (``HESTIA_DB`` env, else ``/data/hestia.db``)."""
    return Path(os.environ.get("HESTIA_DB", DEFAULT_DB_PATH))


def _is_sqlite_contention(error: Exception) -> bool:
    original = error.orig if isinstance(error, OperationalError) else error
    if not isinstance(original, sqlite3.OperationalError):
        return False
    code = getattr(original, "sqlite_errorcode", None)
    if code is not None:
        # The low byte contains the primary code even for extended result codes.
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(original) in ("database is locked", "database is busy")


class Base(DeclarativeBase):
    pass


class AppMeta(Base):
    """Key/value bookkeeping: runtime ``mode``, per-store authority markers, schema notes."""

    __tablename__ = "app_meta"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


class Node(Base):
    """One device-registry node, stored as the exact entry dict (lossless JSON) so unknown
    / future fields survive verbatim — a normalised table would silently drop them."""

    __tablename__ = "nodes"
    key: Mapped[str] = mapped_column(primary_key=True)
    entry_json: Mapped[str]


class Automation(Base):
    """One automation rule (canonical ``Rule.to_dict`` JSON). ``position`` preserves eval order."""

    __tablename__ = "automations"
    id: Mapped[str] = mapped_column(primary_key=True)
    position: Mapped[int]
    rule_json: Mapped[str]


class User(Base):
    """An app-login account: username → scrypt password hash (see ``hestia.auth``) + an access ``role``
    (admin/operator/viewer; enforced by the web authz middleware, resolved via
    ``store_sql.current_user_role``). The column default is ``viewer`` (least privilege) so a row created
    without an explicit role is never silently an admin; legacy/imported accounts are set to ``admin`` at
    migration/cutover (they predate roles, so the operator keeps full access). ``server_default`` mirrors
    migration ``0002`` exactly — the drift guard (``test_models_match_migration_no_drift``) enforces it.

    ``disabled`` (#PR-D) temporarily revokes access without deleting the account: a disabled user is
    filtered out of ``current_users`` (can't log in) AND ``current_user_role`` returns None for them (any
    live cookie dies at once). Default ``false`` (existing accounts stay enabled); mirrors migration 0003."""

    __tablename__ = "users"
    username: Mapped[str] = mapped_column(primary_key=True)
    password_hash: Mapped[str]
    role: Mapped[str] = mapped_column(default="viewer", server_default=text("'viewer'"))
    disabled: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    budget_owner: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    credential_generation: Mapped[int] = mapped_column(default=0, server_default=text("0"))


class PermissionGrant(Base):
    """Direct installation-scoped (``target_owner IS NULL``) or owner-scoped permission grant."""

    __tablename__ = "permission_grants"
    __table_args__ = (
        Index("uq_permission_grants_installation", "username", "permission_id", unique=True,
              sqlite_where=text("target_owner IS NULL")),
        Index("uq_permission_grants_owner", "username", "permission_id", "target_owner", unique=True,
              sqlite_where=text("target_owner IS NOT NULL")),
    )
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    permission_id: Mapped[str]
    target_owner: Mapped[str | None] = mapped_column(ForeignKey("users.username"))


class NativeLoginCode(Base):
    """One-time QR native login code; ``code_hmac`` is an HMAC, never the code."""

    __tablename__ = "native_login_codes"
    __table_args__ = (
        UniqueConstraint("code_hmac", name="uq_native_login_codes_code_hmac"),
        Index("ix_native_login_codes_active_user", "username", "expires_at",
              sqlite_where=text("consumed_at IS NULL")),
        CheckConstraint("length(code_hmac) = 64 AND code_hmac NOT GLOB '*[^0-9a-f]*'",
                        name="ck_native_login_codes_hmac"),
        CheckConstraint("generation >= 0", name="ck_native_login_codes_generation"),
        CheckConstraint("expires_at > created_at", name="ck_native_login_codes_expiry"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    code_hmac: Mapped[str]
    generation: Mapped[int]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    consumed_at: Mapped[float | None]


class AuthSessionRevocation(Base):
    """A revoked v2 session ``jti`` (deny-list); mirrors migration 0042.

    ``expires_at`` is the envelope's integer expiry (prune key); ``revoked_at`` is the wall clock.
    ``username`` is a plain column, not an FK: the row describes a token, so account changes and
    user-sync deletions must never fail on it."""

    __tablename__ = "auth_session_revocations"
    __table_args__ = (
        Index("ix_auth_session_revocations_expires_at", "expires_at"),
        CheckConstraint("typeof(jti) = 'text' AND length(jti) = 22 AND instr(jti, char(0)) = 0 AND jti NOT GLOB '*[^A-Za-z0-9_-]*'",
                        name="ck_auth_session_revocations_jti"),
        CheckConstraint("typeof(username) = 'text' AND length(username) > 0 AND instr(username, char(0)) = 0",
                        name="ck_auth_session_revocations_username"),
        CheckConstraint("typeof(expires_at) = 'integer' AND expires_at > 0",
                        name="ck_auth_session_revocations_expires_at"),
        CheckConstraint("typeof(revoked_at) = 'real' AND revoked_at >= 0 AND revoked_at < 9e999",
                        name="ck_auth_session_revocations_revoked_at"),
    )
    jti: Mapped[str] = mapped_column(primary_key=True)
    username: Mapped[str]
    expires_at: Mapped[int]
    revoked_at: Mapped[float]


class UserSetting(Base):
    """Per-user UI settings and ordered budget display languages."""

    __tablename__ = "user_settings"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    locale: Mapped[str | None]
    temp_scale: Mapped[str | None]
    theme: Mapped[str | None]
    preferred_languages: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))


class Audit(Base):
    """Append-only event log (#56): who/what did which action. Pruned by row/age cap later."""

    __tablename__ = "audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    ts: Mapped[float]
    actor: Mapped[str | None]
    action: Mapped[str | None]
    target: Mapped[str | None]
    detail: Mapped[str | None]
    result: Mapped[str | None]


class CalendarGroup(Base):
    """Only explicitly configured calendars participate in a group."""

    __tablename__ = "calendar_groups"
    id: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool]


class CalendarEndpoint(Base):
    __tablename__ = "calendar_endpoints"
    id: Mapped[str] = mapped_column(primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("calendar_groups.id"))
    provider: Mapped[str]
    account: Mapped[str]
    calendar_id: Mapped[str]
    enabled: Mapped[bool]
    cursor: Mapped[str | None]
    last_success: Mapped[float | None]
    last_error: Mapped[str | None]


class CalendarEvent(Base):
    """A canonical series, including exceptions; tombstones are never pruned."""

    __tablename__ = "calendar_events"
    __table_args__ = (UniqueConstraint("group_id", "uid"),
                      Index("uq_calendar_events_create_key", "group_id", "create_key", unique=True))
    id: Mapped[str] = mapped_column(primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("calendar_groups.id"))
    uid: Mapped[str]
    payload_json: Mapped[str]
    fingerprint: Mapped[str]
    deleted: Mapped[bool]
    deleted_at: Mapped[float | None]
    revision: Mapped[int]
    modified_at: Mapped[float]
    source: Mapped[str]
    create_key: Mapped[str | None]
    create_fingerprint: Mapped[str | None]


class CalendarReplica(Base):
    """Reserved before HTTP, so a lost response cannot allocate a second external ID."""

    __tablename__ = "calendar_replicas"
    __table_args__ = (UniqueConstraint("endpoint_id", "remote_id"),)
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("calendar_endpoints.id"), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("calendar_events.id"), primary_key=True, index=True)
    remote_id: Mapped[str]
    etag: Mapped[str | None]
    observed_hash: Mapped[str | None]
    applied_revision: Mapped[int]
    seen: Mapped[bool]
    deleted: Mapped[bool]
    outbound_hash: Mapped[str | None]
    outbound_revision: Mapped[int | None]
    uncertain: Mapped[bool]


class CalendarOutbox(Base):
    """Coalescing, durable delivery queue. A row survives every failed HTTP operation."""

    __tablename__ = "calendar_outbox"
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("calendar_endpoints.id"), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("calendar_events.id"), primary_key=True, index=True)
    revision: Mapped[int]
    attempts: Mapped[int]
    next_attempt: Mapped[float]
    last_error: Mapped[str | None]


class BudgetConnection(Base):
    """Opt-in bank acquisition state; session IDs and keys stay outside SQLite."""

    __tablename__ = "budget_connections"
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    application_id: Mapped[str]
    bank_name: Mapped[str]
    country: Mapped[str]
    enabled: Mapped[bool]
    paused: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    control_version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    background_enabled: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    credential_mode: Mapped[str] = mapped_column(default="external", server_default=text("'external'"))
    consent_generation: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    active_consent_id: Mapped[str | None]
    attention: Mapped[str | None]
    valid_until: Mapped[float | None]
    last_attempt: Mapped[float | None]
    last_success: Mapped[float | None]
    next_attempt: Mapped[float]
    failures: Mapped[int]
    last_error: Mapped[str | None]
    # Diagnostic for the last round-level HTTP failure: a status and a fixed Enable Banking
    # identifier, never response text. Cleared whenever last_error stops describing that failure.
    last_http_status: Mapped[int | None]
    last_provider_error: Mapped[str | None]


class BudgetConsentFlow(Base):
    """One browser-bound authorization; codes and session IDs never enter SQLite."""

    __tablename__ = "budget_consent_flows"
    __table_args__ = (Index("ix_budget_consent_flows_owner_created", "owner", "created_at"),)
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    application_id: Mapped[str]
    bank_name: Mapped[str]
    country: Mapped[str]
    intent: Mapped[str]
    expected_connection_version: Mapped[int]
    expected_generation: Mapped[int]
    state_hash: Mapped[str] = mapped_column(unique=True)
    nonce_hash: Mapped[str]
    auth_fingerprint: Mapped[str]
    binding_revision: Mapped[int]
    flow_revision: Mapped[int]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    status: Mapped[str]
    error: Mapped[str | None]
    callback_at: Mapped[float | None]
    exchange_at: Mapped[float | None]
    exchange_binding_revision: Mapped[int | None]
    exchange_flow_revision: Mapped[int | None]
    code_ref: Mapped[str | None]
    code_expires_at: Mapped[float | None]
    candidate_consent_id: Mapped[str | None]
    callback_error: Mapped[str | None] = mapped_column(String(32))


class BudgetConsent(Base):
    """Owned managed session metadata and an opaque private-file reference."""

    __tablename__ = "budget_consents"
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    application_id: Mapped[str]
    bank_name: Mapped[str]
    country: Mapped[str]
    provenance: Mapped[str]
    status: Mapped[str]
    capsule_ref: Mapped[str]
    valid_until: Mapped[float | None]
    generation: Mapped[int]
    metadata_json: Mapped[str]
    created_at: Mapped[float]


class BudgetConsentAudit(Base):
    """Private local transitions, never a shared audit or provider payload."""

    __tablename__ = "budget_consent_audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    flow_id: Mapped[str] = mapped_column(ForeignKey("budget_consent_flows.id"))
    actor: Mapped[str]
    origin: Mapped[str]
    action: Mapped[str]
    old_value_json: Mapped[str]
    new_value_json: Mapped[str]
    changed_at: Mapped[float]


class BudgetAccount(Base):
    """Stable owner-scoped identity, independent of session account UIDs."""

    __tablename__ = "budget_accounts"
    __table_args__ = (
        UniqueConstraint("owner", "identification_hash"),
        Index("uq_budget_accounts_id_owner", "id", "owner", unique=True),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    identification_hash: Mapped[str]
    enabled: Mapped[bool]
    control_version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    configured: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    closed: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    kind: Mapped[str] = mapped_column(default="unknown", server_default=text("'unknown'"))
    kind_confirmed_at: Mapped[float | None]
    kind_confirmed_by: Mapped[str | None]
    kind_confirmation_origin: Mapped[str | None]
    balances_json: Mapped[str]
    observed_at: Mapped[float | None]
    last_attempt: Mapped[float | None]
    last_error: Mapped[str | None]


class BudgetAccountDisplay(Base):
    """Optional portable account labels, independent of controls and API freshness."""

    __tablename__ = "budget_account_display"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"), primary_key=True)
    product: Mapped[str | None]
    currency: Mapped[str | None]
    masked_suffix: Mapped[str | None]
    source: Mapped[str] = mapped_column(default="offline_import", server_default=text("'offline_import'"))
    observed_at: Mapped[float]
    imported_at: Mapped[float]
    digest: Mapped[str]


class BudgetBalanceDay(Base):
    """The last balance that a bank told on a day in Europe/Warsaw. It can't tell the balance of an earlier day (#627)."""

    __tablename__ = "budget_balance_days"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[str] = mapped_column(primary_key=True)
    balance_type: Mapped[str] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(primary_key=True)
    amount: Mapped[str]
    reference_date: Mapped[str | None]
    fetched_at: Mapped[float]


class BudgetComponent(Base):
    """Independent complete API observations and crash-safe in-flight markers."""

    __tablename__ = "budget_components"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"), primary_key=True)
    operation: Mapped[str] = mapped_column(primary_key=True)
    last_attempt: Mapped[float | None]
    last_success: Mapped[float | None]
    last_error: Mapped[str | None]
    failures: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    next_attempt: Mapped[float] = mapped_column(default=0, server_default=text("0"))
    attempt_id: Mapped[str | None]
    lease_until: Mapped[float | None]
    retry_at: Mapped[float | None]
    suspended: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    backoff_until: Mapped[float] = mapped_column(default=0, server_default=text("0"))
    # Diagnostic for last_error when it came from an HTTP response; see BudgetConnection.
    last_http_status: Mapped[int | None]
    last_provider_error: Mapped[str | None]


class BudgetAcquisition(Base):
    """Immutable quota debits; every page of one acquisition shares a debit."""

    __tablename__ = "budget_acquisitions"
    __table_args__ = (UniqueConstraint("account_id", "operation", "attempt_id"),
                      Index("ix_budget_acquisition_window", "account_id", "operation", "started_at"))
    id: Mapped[str] = mapped_column(primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"))
    operation: Mapped[str]
    attempt_id: Mapped[str]
    started_at: Mapped[float]
    origin: Mapped[str]


class BudgetRequestLimit(Base):
    """Shared persistent cooldowns and application-wide transport pacing."""

    __tablename__ = "budget_request_limits"
    scope: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    next_attempt: Mapped[float] = mapped_column(default=0, server_default=text("0"))
    next_request_at: Mapped[float] = mapped_column(default=0, server_default=text("0"))
    last_request_at: Mapped[float | None]
    retry_at: Mapped[float | None]
    suspended: Mapped[bool] = mapped_column(default=False, server_default=text("0"))


class BudgetLimitAudit(Base):
    """Operator review of suspended limits, without financial or secret payloads."""

    __tablename__ = "budget_limit_audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scope: Mapped[str]
    target_key: Mapped[str]
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    actor: Mapped[str]
    origin: Mapped[str]
    field: Mapped[str]
    old_value_json: Mapped[str]
    new_value_json: Mapped[str]
    changed_at: Mapped[float]


class BudgetAccountAudit(Base):
    """Append-only account control history, without financial payloads."""

    __tablename__ = "budget_account_audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"))
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    actor: Mapped[str]
    origin: Mapped[str]
    field: Mapped[str]
    old_value_json: Mapped[str]
    new_value_json: Mapped[str]
    changed_at: Mapped[float]


class BudgetJob(Base):
    """Durable local acquisition intent; debits in budget_acquisitions stay authoritative."""

    __tablename__ = "budget_jobs"
    __table_args__ = (Index("uq_budget_jobs_active", "connection_id", unique=True,
                            sqlite_where=text("status IN ('queued', 'running')")),
                      Index("ix_budget_jobs_owner_created", "owner", "created_at"))
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    source: Mapped[str]
    account_id: Mapped[str | None] = mapped_column(ForeignKey("budget_accounts.id"))
    operation: Mapped[str | None]
    expected_version: Mapped[int]
    status: Mapped[str]
    error: Mapped[str | None]
    next_attempt: Mapped[float | None]
    created_at: Mapped[float]
    started_at: Mapped[float | None]
    finished_at: Mapped[float | None]


class BudgetJobRequest(Base):
    """Owner-scoped idempotency keys; several keys may coalesce into one job."""

    __tablename__ = "budget_job_requests"
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str]
    job_id: Mapped[str] = mapped_column(ForeignKey("budget_jobs.id", ondelete="CASCADE"))
    created_at: Mapped[float]


class BudgetConnectionAudit(Base):
    """Private connection pause controls, separate from shared application audit."""

    __tablename__ = "budget_connection_audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("budget_connections.id"))
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    actor: Mapped[str]
    origin: Mapped[str]
    field: Mapped[str]
    old_value_json: Mapped[str]
    new_value_json: Mapped[str]
    changed_at: Mapped[float]


class BudgetTransaction(Base):
    """Canonical entries have a provider-guaranteed account-scoped reference."""

    __tablename__ = "budget_transactions"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"), primary_key=True)
    entry_reference: Mapped[str] = mapped_column(primary_key=True)
    payload_json: Mapped[str]
    observed_at: Mapped[float]
    uncertain: Mapped[bool]
    source: Mapped[str] = mapped_column(default="api", server_default=text("'api'"))
    api_observed_at: Mapped[float | None]


class BudgetAccountIdentity(Base):
    __tablename__ = "budget_account_identity"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"), primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    identities_json: Mapped[str]
    source: Mapped[str]
    observed_at: Mapped[float]
    version: Mapped[int]


class BudgetTransactionMetadata(Base):
    __tablename__ = "budget_transaction_metadata"
    __table_args__ = (ForeignKeyConstraint(["account_id", "entry_reference"],
                                           ["budget_transactions.account_id", "budget_transactions.entry_reference"]),)
    account_id: Mapped[str] = mapped_column(primary_key=True)
    entry_reference: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    ledger_fingerprint: Mapped[str]
    payload_json: Mapped[str]
    provenance_json: Mapped[str] = mapped_column(Text, default="{}", server_default=text("'{}'"))
    source: Mapped[str]
    observed_at: Mapped[float]
    version: Mapped[int]


class BudgetCategory(Base):
    """Owner category. Parent depth is store-enforced; ``color_hue`` is meaningful only at the root."""

    __tablename__ = "budget_categories"
    __table_args__ = (
        UniqueConstraint("owner", "name_key"),
        CheckConstraint("parent_id IS NULL OR parent_id != id", name="ck_budget_categories_parent_not_self"),
        CheckConstraint("color_hue IS NULL OR (color_hue >= 0 AND color_hue <= 359)",
                        name="ck_budget_categories_color_hue_range"),
        CheckConstraint("parent_id IS NULL OR color_hue IS NULL", name="ck_budget_categories_color_hue_root"),
        Index("ix_budget_categories_parent_id", "parent_id"),
        Index("uq_budget_categories_id_owner", "id", "owner", unique=True),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    name: Mapped[str]
    name_key: Mapped[str]
    archived: Mapped[bool]
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("budget_categories.id", name="fk_budget_categories_parent_id"))
    color_hue: Mapped[int | None]


class BudgetCategoryTranslation(Base):
    """Translated display name bound to a category and its owner."""

    __tablename__ = "budget_category_translations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["category_id", "owner"], ["budget_categories.id", "budget_categories.owner"],
            name="fk_budget_category_translations_category_owner", ondelete="CASCADE",
        ),
    )
    category_id: Mapped[str] = mapped_column(primary_key=True)
    lang: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    name: Mapped[str]
    name_key: Mapped[str]


class BudgetCategoryLimit(Base):
    """Owner-configured monthly spending limit for one category and currency."""

    __tablename__ = "budget_category_limits"
    __table_args__ = (
        UniqueConstraint("owner", "category_id", "currency"),
        CheckConstraint("version >= 1", name="ck_budget_category_limits_version"),
        CheckConstraint("warning_percent >= 1 AND warning_percent <= 99",
                        name="ck_budget_category_limits_warning_percent"),
        CheckConstraint("enabled IN (0, 1)", name="ck_budget_category_limits_enabled"),
        CheckConstraint("length(monthly_limit) >= 1 AND length(monthly_limit) <= 80",
                        name="ck_budget_category_limits_monthly_limit_len"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    category_id: Mapped[str] = mapped_column(ForeignKey("budget_categories.id"))
    currency: Mapped[str]
    monthly_limit: Mapped[str]
    warning_percent: Mapped[int]
    enabled: Mapped[bool]
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetMortgageSchedule(Base):
    """Owner-private mortgage reminder schedule; stores destination_kind only (no PII targets)."""

    __tablename__ = "budget_mortgage_schedules"
    __table_args__ = (
        UniqueConstraint("id", "owner", name="uq_budget_mortgage_schedules_id_owner"),
        Index("ix_budget_mortgage_schedules_owner", "owner"),
        CheckConstraint("length(label) >= 1 AND length(label) <= 256",
                        name="ck_budget_mortgage_schedules_label_len"),
        CheckConstraint("length(amount) >= 1 AND length(amount) <= 80",
                        name="ck_budget_mortgage_schedules_amount_len"),
        CheckConstraint("length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'",
                        name="ck_budget_mortgage_schedules_currency"),
        CheckConstraint("due_day >= 1 AND due_day <= 31",
                        name="ck_budget_mortgage_schedules_due_day"),
        CheckConstraint(
            "length(start_date) = 10 AND start_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
            name="ck_budget_mortgage_schedules_start_date",
        ),
        CheckConstraint(
            "end_date IS NULL OR (length(end_date) = 10 "
            "AND end_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' "
            "AND end_date >= start_date)",
            name="ck_budget_mortgage_schedules_end_date",
        ),
        CheckConstraint("remind_days_before >= 0 AND remind_days_before <= 31",
                        name="ck_budget_mortgage_schedules_remind_days"),
        CheckConstraint("destination_kind IN ('owner_inbox', 'owner_push', 'owner_email')",
                        name="ck_budget_mortgage_schedules_destination_kind"),
        CheckConstraint("enabled IN (0, 1)", name="ck_budget_mortgage_schedules_enabled"),
        CheckConstraint("version >= 1", name="ck_budget_mortgage_schedules_version"),
        CheckConstraint(
            "match_references_key_id IS NULL OR (typeof(match_references_key_id) = 'text' "
            "AND length(match_references_key_id) = 16 AND match_references_key_id NOT GLOB '*[^0-9a-f]*')",
            name="ck_budget_mortgage_schedules_match_references_key_id",
        ),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    label: Mapped[str]
    amount: Mapped[str]
    currency: Mapped[str]
    due_day: Mapped[int]
    start_date: Mapped[str]
    end_date: Mapped[str | None]
    remind_days_before: Mapped[int]
    destination_kind: Mapped[str]
    enabled: Mapped[bool]
    match_references: Mapped[list[dict[str, str]] | None] = mapped_column(JSON(none_as_null=True))
    # Rule key id of the owner-keyed reference HMACs (#373). NULL marks legacy unkeyed SHA-256 digests.
    match_references_key_id: Mapped[str | None] = mapped_column(String(16))
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetMortgagePayment(Base):
    """Explicit owner-recorded YYYY-MM payment marks bound to an owned mortgage schedule."""

    __tablename__ = "budget_mortgage_payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["schedule_id", "owner"],
            ["budget_mortgage_schedules.id", "budget_mortgage_schedules.owner"],
            name="fk_budget_mortgage_payments_schedule_owner",
        ),
        Index("ix_budget_mortgage_payments_owner", "owner"),
        CheckConstraint(
            "length(month) = 7 AND month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' "
            "AND substr(month, 6, 2) BETWEEN '01' AND '12'",
            name="ck_budget_mortgage_payments_month",
        ),
    )
    schedule_id: Mapped[str] = mapped_column(primary_key=True)
    month: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    marked_at: Mapped[float]


class BudgetProjectionRevision(Base):
    """Owner-scoped input generation of the classified analytics projection."""

    __tablename__ = "budget_projection_revisions"
    owner: Mapped[str] = mapped_column(ForeignKey("users.username", ondelete="CASCADE", onupdate="CASCADE"),
                                       primary_key=True)
    generation: Mapped[bytes] = mapped_column(server_default=text("(randomblob(16))"))
    revision: Mapped[int] = mapped_column(server_default=text("0"))


class BudgetOwnerInboxState(Base):
    """Monotonic per-owner read-marker revision, independent of the analytics projection."""

    __tablename__ = "budget_owner_inbox_state"
    __table_args__ = (
        CheckConstraint("reads_revision >= 0", name="ck_budget_owner_inbox_state_reads_revision"),
        CheckConstraint("updated_at >= 0", name="ck_budget_owner_inbox_state_updated_at"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    reads_revision: Mapped[int]
    updated_at: Mapped[float]


class BudgetMonthSettlement(Base):
    """The mark that the result of one ended month is settled with savings, with the result at that time (#560)."""

    __tablename__ = "budget_month_settlements"
    __table_args__ = (
        CheckConstraint(
            "length(period) = 7 AND period GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' "
            "AND substr(period, 6, 2) BETWEEN '01' AND '12'",
            name="ck_budget_month_settlements_period",
        ),
        CheckConstraint("length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'",
                        name="ck_budget_month_settlements_currency"),
        CheckConstraint("length(amount) BETWEEN 1 AND 192", name="ck_budget_month_settlements_amount"),
        CheckConstraint("settled_at >= 0", name="ck_budget_month_settlements_settled_at"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    period: Mapped[str] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(primary_key=True)
    amount: Mapped[str]
    settled_at: Mapped[float]


class BudgetOwnerInboxRead(Base):
    """Durable per-owner read markers for live inbox alerts; never pruned automatically in v1."""

    __tablename__ = "budget_owner_inbox_reads"
    __table_args__ = (
        Index("ix_budget_owner_inbox_reads_owner", "owner"),
        CheckConstraint(
            "kind IN ('consent_renewal', 'mortgage_due', 'spending_limit', 'device_added', "
            "'appointment_slot', 'appointment_attention')",
            name="ck_budget_owner_inbox_reads_kind",
        ),
        CheckConstraint(
            "length(subject_id) = 64 AND subject_id NOT GLOB '*[^0-9a-f]*'",
            name="ck_budget_owner_inbox_reads_subject_id",
        ),
        CheckConstraint(
            "length(milestone) >= 1 AND length(milestone) <= 128",
            name="ck_budget_owner_inbox_reads_milestone",
        ),
        CheckConstraint("read_at >= 0", name="ck_budget_owner_inbox_reads_read_at"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    kind: Mapped[str] = mapped_column(primary_key=True)
    subject_id: Mapped[str] = mapped_column(primary_key=True)
    milestone: Mapped[str] = mapped_column(primary_key=True)
    read_at: Mapped[float]


def annotation_label_check_sql() -> str:
    """Nullable trimmed label of at most 80 characters, with no C0 controls or DEL.

    ``char(0)`` is included: SQLite ``instr`` treats it as absent, so a normal label
    still passes, and a stored NUL cannot sneak through as text.
    """
    banned = " AND ".join(f"instr(label, char({code})) = 0" for code in (*range(32), 127))
    return (
        "label IS NULL OR (length(label) >= 1 AND length(label) <= 80 AND label = trim(label) AND "
        + banned + ")"
    )


class BudgetHouseholdMember(Base):
    """One member granted read-only access to exactly one admin owner's budget.

    ``grant_id`` is a server-generated immutable 64-hex scope id. An identical
    member/owner pair keeps it; any regrant allocates a new one. Migration 0023
    revises 0022. Restrictive user foreign keys refuse deleting a user who still
    participates in a grant.
    """

    __tablename__ = "budget_household_members"
    __table_args__ = (
        Index("ix_budget_household_members_owner", "owner"),
        UniqueConstraint("grant_id", name="uq_budget_household_members_grant_id"),
        CheckConstraint("member_username <> owner", name="ck_budget_household_members_distinct"),
        CheckConstraint(
            "typeof(grant_id) = 'text' AND length(grant_id) = 64 AND grant_id NOT GLOB '*[^0-9a-f]*' "
            "AND instr(grant_id, char(0)) = 0",
            name="ck_budget_household_members_grant_id",
        ),
    )
    member_username: Mapped[str] = mapped_column(
        ForeignKey("users.username", ondelete="RESTRICT", name="fk_budget_household_members_member"),
        primary_key=True)
    owner: Mapped[str] = mapped_column(
        ForeignKey("users.username", ondelete="RESTRICT", name="fk_budget_household_members_owner"))
    grant_id: Mapped[str]


class BudgetAnnotation(Base):
    __tablename__ = "budget_annotations"
    __table_args__ = (
        ForeignKeyConstraint(["account_id", "entry_reference"],
                             ["budget_transactions.account_id", "budget_transactions.entry_reference"]),
        CheckConstraint(annotation_label_check_sql(), name="ck_budget_annotations_label"),
        CheckConstraint(
            "budget_period IS NULL OR (length(budget_period) = 7 "
            "AND budget_period GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' "
            "AND substr(budget_period, 6, 2) BETWEEN '01' AND '12')",
            name="ck_budget_annotations_budget_period",
        ),
    )
    account_id: Mapped[str] = mapped_column(primary_key=True)
    entry_reference: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    mode: Mapped[str]
    category_id: Mapped[str | None] = mapped_column(ForeignKey("budget_categories.id"))
    kind: Mapped[str]
    ledger_fingerprint: Mapped[str]
    version: Mapped[int]
    updated_at: Mapped[float]
    label: Mapped[str | None] = mapped_column(Text())
    budget_period: Mapped[str | None]


class BudgetAnnotationLabelTranslation(Base):
    """Translated display text for one annotation's one-off label."""

    __tablename__ = "budget_annotation_label_translations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["account_id", "entry_reference"], ["budget_annotations.account_id", "budget_annotations.entry_reference"],
            name="fk_budget_annotation_label_translations_annotation", ondelete="CASCADE",
        ),
        CheckConstraint(annotation_label_check_sql(), name="ck_budget_annotation_label_translations_label"),
    )
    account_id: Mapped[str] = mapped_column(primary_key=True)
    entry_reference: Mapped[str] = mapped_column(primary_key=True)
    lang: Mapped[str] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(Text())


class BudgetRule(Base):
    __tablename__ = "budget_rules"
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    field: Mapped[str]
    operator: Mapped[str]
    value: Mapped[str]
    category_id: Mapped[str | None] = mapped_column(ForeignKey("budget_categories.id"))
    kind: Mapped[str]
    priority: Mapped[int]
    enabled: Mapped[bool]
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetRulePreview(Base):
    __tablename__ = "budget_rule_previews"
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    candidate_json: Mapped[str]
    snapshot_digest: Mapped[str]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    saved_rule_id: Mapped[str | None] = mapped_column(ForeignKey("budget_rules.id"))
    saved_version: Mapped[int | None]


class BudgetTransferDecision(Base):
    __tablename__ = "budget_transfer_decisions"
    __table_args__ = (UniqueConstraint("owner", "debit_account_id", "debit_ref", "credit_account_id", "credit_ref"),
                      ForeignKeyConstraint(["debit_account_id", "debit_ref"],
                                           ["budget_transactions.account_id", "budget_transactions.entry_reference"]),
                      ForeignKeyConstraint(["credit_account_id", "credit_ref"],
                                           ["budget_transactions.account_id", "budget_transactions.entry_reference"]))
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    debit_account_id: Mapped[str]
    debit_ref: Mapped[str]
    credit_account_id: Mapped[str]
    credit_ref: Mapped[str]
    source: Mapped[str]
    status: Mapped[str]
    debit_fingerprint: Mapped[str]
    credit_fingerprint: Mapped[str]
    rule_version: Mapped[int]
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetTransferLeg(Base):
    __tablename__ = "budget_transfer_legs"
    __table_args__ = (ForeignKeyConstraint(["account_id", "entry_reference"],
                                           ["budget_transactions.account_id", "budget_transactions.entry_reference"]),)
    account_id: Mapped[str] = mapped_column(primary_key=True)
    entry_reference: Mapped[str] = mapped_column(primary_key=True)
    decision_id: Mapped[str] = mapped_column(ForeignKey("budget_transfer_decisions.id"))


class BudgetAnalyticsAudit(Base):
    __tablename__ = "budget_analytics_audit"
    __table_args__ = (Index("ix_budget_analytics_audit_subject_action_at", "subject_id", "action", "changed_at"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    subject_type: Mapped[str]
    subject_id: Mapped[str]
    action: Mapped[str]
    before_json: Mapped[str]
    after_json: Mapped[str]
    changed_at: Mapped[float]


class BudgetUnresolved(Base):
    """Last complete ambiguous observations; ordinal preserves real multiplicity."""

    __tablename__ = "budget_unresolved"
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"), primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    payload_json: Mapped[str]
    observed_at: Mapped[float]


class BudgetImportBatch(Base):
    """One normalized offline observation; no file paths or credential material."""

    __tablename__ = "budget_import_batches"
    id: Mapped[str] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(unique=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("budget_accounts.id"))
    fetched_at: Mapped[float]
    imported_at: Mapped[float]
    balances_json: Mapped[str | None]
    report_json: Mapped[str]


class BudgetImportUnresolved(Base):
    """Offline uncertainty never replaces the latest API unresolved snapshot."""

    __tablename__ = "budget_import_unresolved"
    batch_id: Mapped[str] = mapped_column(ForeignKey("budget_import_batches.id"), primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    reason: Mapped[str]
    payload_json: Mapped[str]


class BudgetShop(Base):
    __tablename__ = "budget_shops"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"]),
        UniqueConstraint("id", "owner", name="uq_budget_shops_id_owner"),
        Index("ix_budget_shops_owner_chain", "owner", "chain_key"),
        CheckConstraint("length(name) BETWEEN 1 AND 128", name="ck_budget_shops_name_len"),
        CheckConstraint("chain_key IS NULL OR length(chain_key) BETWEEN 1 AND 64",
                        name="ck_budget_shops_chain_key_len"),
        CheckConstraint(
            "nip IS NULL OR (length(nip) = 10 AND nip GLOB "
            "'[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]')",
            name="ck_budget_shops_nip",
        ),
        CheckConstraint("version >= 1", name="ck_budget_shops_version"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    name: Mapped[str]
    chain_key: Mapped[str | None]
    nip: Mapped[str | None]
    merchant_tokens: Mapped[str] = mapped_column(Text, server_default=text("'[]'"))
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetReceipt(Base):
    __tablename__ = "budget_receipts"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"]),
        ForeignKeyConstraint(["shop_id", "owner"], ["budget_shops.id", "budget_shops.owner"],
                             name="fk_budget_receipts_shop_owner"),
        ForeignKeyConstraint(["linked_account_id", "linked_entry_ref"],
                             ["budget_transactions.account_id", "budget_transactions.entry_reference"],
                             name="fk_budget_receipts_transaction"),
        ForeignKeyConstraint(["linked_account_id", "owner"],
                             ["budget_accounts.id", "budget_accounts.owner"],
                             name="fk_budget_receipts_account_owner"),
        UniqueConstraint("id", "owner", name="uq_budget_receipts_id_owner"),
        Index("ix_budget_receipts_owner_date", "owner", "receipt_date", "id"),
        Index("uq_budget_receipts_gateway_ref", "owner", "gateway", "gateway_ref_hmac", unique=True,
              sqlite_where=text("gateway_ref_hmac IS NOT NULL")),
        Index("ix_budget_receipts_owner_blik_ref", "owner", "blik_ref_hmac",
              sqlite_where=text("blik_ref_hmac IS NOT NULL")),
        Index("uq_budget_receipts_tx_link", "linked_account_id", "linked_entry_ref", unique=True,
              sqlite_where=text("status IN ('confirmed', 'needs_review') AND linked_account_id IS NOT NULL "
                                "AND linked_entry_ref IS NOT NULL")),
        CheckConstraint("raw_shop_name IS NULL OR length(raw_shop_name) <= 128",
                        name="ck_budget_receipts_raw_shop_name_len"),
        CheckConstraint("receipt_kind IN ('purchase', 'refund')", name="ck_budget_receipts_kind"),
        CheckConstraint(
            "receipt_date IS NULL OR (length(receipt_date) = 10 AND receipt_date GLOB "
            "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')",
            name="ck_budget_receipts_date",
        ),
        CheckConstraint("total_amount IS NULL OR length(total_amount) BETWEEN 1 AND 80",
                        name="ck_budget_receipts_total_len"),
        CheckConstraint("currency IS NULL OR (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]')",
                        name="ck_budget_receipts_currency"),
        CheckConstraint("payment_method IS NULL OR payment_method IN ('card', 'blik', 'cash', 'mixed', 'unknown')",
                        name="ck_budget_receipts_payment"),
        CheckConstraint("status IN ('draft', 'confirmed', 'needs_review', 'imported')", name="ck_budget_receipts_status"),
        CheckConstraint("source_kind IN ('live_text', 'local_ocr', 'cloud_ai', 'paste', 'photo', 'email', 'attachment')",
                        name="ck_budget_receipts_source"),
        CheckConstraint(
            "status IN ('draft', 'imported') OR (forwarded_manually = 1 AND status = 'needs_review') "
            "OR (receipt_date IS NOT NULL AND total_amount IS NOT NULL "
            "AND currency IS NOT NULL AND payment_method IS NOT NULL)",
            name="ck_budget_receipts_confirmed_fields",
        ),
        CheckConstraint("forwarded_manually IN (0, 1)", name="ck_budget_receipts_forwarded_manually"),
        CheckConstraint(
            "forwarded_sender_domain IS NULL OR (length(forwarded_sender_domain) BETWEEN 1 AND 253 "
            "AND instr(forwarded_sender_domain, '@') = 0 AND forwarded_sender_domain GLOB '*.*' "
            "AND forwarded_sender_domain NOT GLOB '*[A-Z]*' "
            "AND forwarded_sender_domain NOT GLOB '*[^a-z0-9.-]*')",
            name="ck_budget_receipts_forwarded_sender_domain",
        ),
        CheckConstraint(
            "(linked_account_id IS NULL AND linked_entry_ref IS NULL AND linked_fingerprint IS NULL "
            "AND linked_evidence IS NULL) "
            "OR (status IN ('confirmed', 'needs_review') AND linked_account_id IS NOT NULL AND linked_entry_ref IS NOT NULL "
            "AND linked_fingerprint IS NOT NULL AND linked_evidence IS NOT NULL)",
            name="ck_budget_receipts_link_fields",
        ),
        CheckConstraint(
            "linked_evidence IS NULL OR length(linked_evidence) BETWEEN 1 AND 4096",
            name="ck_budget_receipts_evidence_len",
        ),
        CheckConstraint(
            "raw_ocr_text IS NULL OR raw_text_expires_at IS NOT NULL",
            name="ck_budget_receipts_raw_text_expiry",
        ),
        CheckConstraint("version >= 1", name="ck_budget_receipts_version"),
        CheckConstraint("document_kind IN ('receipt', 'invoice', 'payment_confirmation')",
                        name="ck_budget_receipts_document_kind"),
        CheckConstraint("gateway IS NULL OR length(gateway) BETWEEN 1 AND 64", name="ck_budget_receipts_gateway"),
        CheckConstraint("gateway_status IS NULL OR (gateway IS NOT NULL "
                        "AND gateway_status IN ('registered', 'paid'))", name="ck_budget_receipts_gateway_status"),
        CheckConstraint("gateway_ref_hmac IS NULL OR (length(gateway_ref_hmac) = 64 "
                        "AND gateway_ref_hmac NOT GLOB '*[^0-9a-f]*')", name="ck_budget_receipts_gateway_ref_hmac"),
        CheckConstraint("blik_ref_hmac IS NULL OR (length(blik_ref_hmac) = 64 "
                        "AND blik_ref_hmac NOT GLOB '*[^0-9a-f]*')", name="ck_budget_receipts_blik_ref_hmac"),
        CheckConstraint("card_last4 IS NULL OR (length(card_last4) = 4 "
                        "AND card_last4 NOT GLOB '*[^0-9]*')", name="ck_budget_receipts_card_last4"),
        CheckConstraint("fee_amount IS NULL OR (length(fee_amount) BETWEEN 1 AND 80 "
                        "AND fee_amount NOT GLOB '-*')", name="ck_budget_receipts_fee_amount"),
        CheckConstraint("payee_host IS NULL OR (length(payee_host) BETWEEN 1 AND 253 "
                        "AND instr(payee_host, '@') = 0 AND payee_host GLOB '*.*' "
                        "AND payee_host NOT GLOB '*[A-Z]*' AND payee_host NOT GLOB '*[^a-z0-9.-]*')",
                        name="ck_budget_receipts_payee_host"),
        CheckConstraint("import_expires_at IS NULL OR import_expires_at >= 0", name="ck_budget_receipts_import_expiry"),
        CheckConstraint("invoice_number IS NULL OR length(invoice_number) BETWEEN 1 AND 128",
                        name="ck_budget_receipts_invoice_number"),
        CheckConstraint("due_date IS NULL OR due_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
                        name="ck_budget_receipts_due_date"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    shop_id: Mapped[str | None]
    raw_shop_name: Mapped[str | None]
    raw_nip: Mapped[str | None]
    receipt_kind: Mapped[str] = mapped_column(server_default=text("'purchase'"))
    receipt_date: Mapped[str | None]
    date_assumed: Mapped[bool] = mapped_column(default=False, server_default=text("0"))
    receipt_time: Mapped[str | None]
    total_amount: Mapped[str | None]
    currency: Mapped[str | None]
    payment_method: Mapped[str | None]
    status: Mapped[str]
    source_kind: Mapped[str]
    document_kind: Mapped[str] = mapped_column(server_default=text("'receipt'"))
    gateway: Mapped[str | None]
    gateway_status: Mapped[str | None]
    gateway_ref_hmac: Mapped[str | None]
    blik_ref_hmac: Mapped[str | None]
    card_last4: Mapped[str | None]
    fee_amount: Mapped[str | None]
    payee_host: Mapped[str | None]
    # Migration 0031 enforces same-owner evidence with triggers and clears the
    # pointer via ON DELETE SET NULL. SQLite's dialect omits inline FK actions
    # when reflecting the schema, so the model omits the action too.
    evidence_for_receipt_id: Mapped[str | None] = mapped_column(ForeignKey("budget_receipts.id"))
    import_expires_at: Mapped[float | None]
    invoice_number: Mapped[str | None]
    due_date: Mapped[str | None]
    forwarded_manually: Mapped[int] = mapped_column(server_default=text("0"))
    forwarded_sender_domain: Mapped[str | None]
    gmail_review_reason: Mapped[str | None] = mapped_column(CheckConstraint(
        "gmail_review_reason IN ('encrypted_pdf', 'pdf_too_large', 'invalid_pdf_mime', 'pdf_parse_timeout')",
        name="ck_budget_receipts_gmail_review_reason",
    ))
    image_relpath: Mapped[str | None]
    image_expires_at: Mapped[float | None]
    raw_ocr_text: Mapped[str | None] = mapped_column(Text)
    raw_text_expires_at: Mapped[float | None]
    linked_account_id: Mapped[str | None]
    linked_entry_ref: Mapped[str | None]
    linked_fingerprint: Mapped[str | None]
    linked_evidence: Mapped[str | None] = mapped_column(Text)
    submitted_by: Mapped[str | None] = mapped_column(ForeignKey("users.username"))
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetReceiptLinkGroup(Base):
    """One bank transaction reserved for multiple receipts owned by the same user."""

    __tablename__ = "budget_receipt_link_groups"
    __table_args__ = (
        UniqueConstraint("id", "owner", name="uq_budget_receipt_link_groups_id_owner"),
        UniqueConstraint("account_id", "entry_reference", name="uq_budget_receipt_link_groups_tx"),
        ForeignKeyConstraint(["account_id", "entry_reference"],
                             ["budget_transactions.account_id", "budget_transactions.entry_reference"],
                             name="fk_budget_receipt_link_groups_tx"),
        ForeignKeyConstraint(["account_id", "owner"], ["budget_accounts.id", "budget_accounts.owner"],
                             name="fk_budget_receipt_link_groups_account_owner"),
        ForeignKeyConstraint(["evidence_receipt_id", "owner"], ["budget_receipts.id", "budget_receipts.owner"],
                             name="fk_budget_receipt_link_groups_evidence_owner"),
        CheckConstraint("length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'",
                        name="ck_budget_receipt_link_groups_currency"),
        CheckConstraint("length(tx_amount) BETWEEN 1 AND 80", name="ck_budget_receipt_link_groups_amount"),
        CheckConstraint("credit_debit_indicator IN ('DBIT', 'CRDT')", name="ck_budget_receipt_link_groups_direction"),
        CheckConstraint("fee_amount IS NULL OR (length(fee_amount) BETWEEN 1 AND 80 AND fee_amount NOT GLOB '-*')",
                        name="ck_budget_receipt_link_groups_fee"),
        CheckConstraint("status IN ('confirmed', 'needs_review')", name="ck_budget_receipt_link_groups_status"),
        CheckConstraint("length(linked_evidence) BETWEEN 1 AND 4096", name="ck_budget_receipt_link_groups_evidence"),
        CheckConstraint("version >= 1", name="ck_budget_receipt_link_groups_version"),
        Index("uq_budget_receipt_link_groups_evidence", "evidence_receipt_id", unique=True,
              sqlite_where=text("evidence_receipt_id IS NOT NULL")),
        Index("ix_budget_receipt_link_groups_owner_status", "owner", "status", "id"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"))
    account_id: Mapped[str]
    entry_reference: Mapped[str]
    currency: Mapped[str]
    tx_amount: Mapped[str]
    credit_debit_indicator: Mapped[str]
    fee_amount: Mapped[str | None]
    evidence_receipt_id: Mapped[str | None]
    status: Mapped[str]
    linked_fingerprint: Mapped[str]
    linked_evidence: Mapped[str] = mapped_column(Text)
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetReceiptLinkMember(Base):
    """A receipt may be a summed member of one transaction link group."""

    __tablename__ = "budget_receipt_link_members"
    __table_args__ = (
        ForeignKeyConstraint(["group_id", "owner"],
                             ["budget_receipt_link_groups.id", "budget_receipt_link_groups.owner"],
                             name="fk_budget_receipt_link_members_group_owner"),
        ForeignKeyConstraint(["receipt_id", "owner"], ["budget_receipts.id", "budget_receipts.owner"],
                             name="fk_budget_receipt_link_members_receipt_owner"),
        Index("ix_budget_receipt_link_members_group", "group_id"),
    )
    group_id: Mapped[str]
    receipt_id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]


class BudgetReceiptLine(Base):
    __tablename__ = "budget_receipt_lines"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"]),
        ForeignKeyConstraint(["receipt_id", "owner"], ["budget_receipts.id", "budget_receipts.owner"],
                             name="fk_budget_receipt_lines_receipt_owner"),
        CheckConstraint("line_no BETWEEN 1 AND 300", name="ck_budget_receipt_lines_no"),
        CheckConstraint("line_kind IN ('item', 'deposit', 'basket_discount', 'other')",
                        name="ck_budget_receipt_lines_kind"),
        CheckConstraint("length(raw_name) BETWEEN 1 AND 128", name="ck_budget_receipt_lines_name_len"),
        CheckConstraint("length(raw_name_key) BETWEEN 1 AND 128", name="ck_budget_receipt_lines_name_key_len"),
        CheckConstraint("ptu_code IS NULL OR ptu_code IN ('A', 'B', 'C', 'D', 'E', 'F', 'G')",
                        name="ck_budget_receipt_lines_ptu"),
    )
    receipt_id: Mapped[str] = mapped_column(primary_key=True)
    line_no: Mapped[int] = mapped_column(primary_key=True)
    owner: Mapped[str]
    line_kind: Mapped[str]
    raw_name: Mapped[str]
    raw_name_key: Mapped[str]
    ptu_code: Mapped[str | None]
    quantity: Mapped[str]
    raw_unit: Mapped[str | None]
    unit_price_raw: Mapped[str | None]
    gross_line_total: Mapped[str]
    discount_amount: Mapped[str] = mapped_column(server_default=text("'0'"))
    net_line_total: Mapped[str]


class BudgetReceiptDeviceToken(Base):
    """Receipts-scoped device credential. ``token_hmac`` is an HMAC, never the bearer."""

    __tablename__ = "budget_receipt_device_tokens"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"]),
        UniqueConstraint("token_hmac", name="uq_budget_receipt_device_tokens_hmac"),
        Index("ix_budget_receipt_device_tokens_owner", "owner"),
        Index("ix_budget_receipt_device_tokens_owner_actor", "owner", "actor"),
        Index("ix_budget_receipt_device_tokens_renewed_to", "renewed_to_id"),
        CheckConstraint("length(device_name) BETWEEN 1 AND 64", name="ck_budget_receipt_device_tokens_name"),
        CheckConstraint("length(token_hmac) = 64 AND token_hmac NOT GLOB '*[^0-9a-f]*'",
                        name="ck_budget_receipt_device_tokens_hmac"),
        CheckConstraint("expires_at <= hard_expires_at", name="ck_budget_receipt_device_tokens_expiry"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    actor: Mapped[str | None] = mapped_column(ForeignKey("users.username"))
    device_name: Mapped[str]
    token_hmac: Mapped[str]
    issued_permissions: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float]
    expires_at: Mapped[float]
    hard_expires_at: Mapped[float]
    sliding_written_at: Mapped[float]
    last_used_at: Mapped[float | None]
    revoked_at: Mapped[float | None]
    # When the budget owner revoked the device: sign-ins up to then get no new token for this ledger.
    owner_revoked_at: Mapped[float | None]
    # When a newer phone of the same person took over presence reporting (#476).
    presence_replaced_at: Mapped[float | None]
    # Migration 0064 adds ON DELETE SET NULL. SQLite's dialect omits inline FK actions when reflecting the schema, so
    # the model omits the action too.
    renewed_to_id: Mapped[str | None] = mapped_column(ForeignKey("budget_receipt_device_tokens.id"))


class BudgetReceiptPairCode(Base):
    """One-time pairing code. ``code_hmac`` is an HMAC, never the code shown to the owner."""

    __tablename__ = "budget_receipt_pair_codes"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"]),
        UniqueConstraint("code_hmac", name="uq_budget_receipt_pair_codes_hmac"),
        Index("ix_budget_receipt_pair_codes_owner", "owner"),
        CheckConstraint("length(code_hmac) = 64 AND code_hmac NOT GLOB '*[^0-9a-f]*'",
                        name="ck_budget_receipt_pair_codes_hmac"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    code_hmac: Mapped[str]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    consumed_at: Mapped[float | None]

class BudgetGmailState(Base):
    """Per-owner local grant and resumable sync checkpoints."""

    __tablename__ = "budget_gmail_state"
    __table_args__ = (
        CheckConstraint("grant_status IN ('disabled', 'active', 'revoked')", name="ck_budget_gmail_state_grant_status"),
        CheckConstraint("grant_generation >= 0", name="ck_budget_gmail_state_grant_generation"),
        CheckConstraint("granted_at IS NULL OR granted_at >= 0", name="ck_budget_gmail_state_granted_at"),
        CheckConstraint("revoked_at IS NULL OR revoked_at >= 0", name="ck_budget_gmail_state_revoked_at"),
        CheckConstraint("mailbox_hmac IS NULL OR (length(mailbox_hmac) = 64 AND mailbox_hmac NOT GLOB '*[^0-9a-f]*')",
                        name="ck_budget_gmail_state_mailbox_hmac"),
        CheckConstraint("sync_phase IN ('idle', 'backfill', 'incremental', 'full_resync')",
                        name="ck_budget_gmail_state_sync_phase"),
        CheckConstraint("history_id IS NULL OR length(history_id) BETWEEN 1 AND 64", name="ck_budget_gmail_state_history_id"),
        CheckConstraint("pending_history_id IS NULL OR length(pending_history_id) BETWEEN 1 AND 64",
                        name="ck_budget_gmail_state_pending_history_id"),
        CheckConstraint("resume_page_token IS NULL OR length(resume_page_token) BETWEEN 1 AND 512",
                        name="ck_budget_gmail_state_resume_page_token"),
        CheckConstraint("history_page_token IS NULL OR length(history_page_token) BETWEEN 1 AND 512",
                        name="ck_budget_gmail_state_history_page_token"),
        CheckConstraint("scope_scan_page_token IS NULL OR length(scope_scan_page_token) BETWEEN 1 AND 512",
                        name="ck_budget_gmail_state_scope_scan_page_token"),
        CheckConstraint("scope_scan_query_hmac IS NULL OR (length(scope_scan_query_hmac) = 64 "
                        "AND scope_scan_query_hmac NOT GLOB '*[^0-9a-f]*')", name="ck_budget_gmail_state_scope_scan_query_hmac"),
        CheckConstraint("resume_cutoff_ts IS NULL OR resume_cutoff_ts >= 0", name="ck_budget_gmail_state_resume_cutoff_ts"),
        CheckConstraint("batch_processed_count >= 0", name="ck_budget_gmail_state_batch_processed_count"),
        CheckConstraint("last_sync_at IS NULL OR last_sync_at >= 0", name="ck_budget_gmail_state_last_sync_at"),
        CheckConstraint("last_attempt_at IS NULL OR last_attempt_at >= 0", name="ck_budget_gmail_state_last_attempt_at"),
        CheckConstraint("next_sync_at >= 0", name="ck_budget_gmail_state_next_sync_at"),
        CheckConstraint("backoff_until >= 0", name="ck_budget_gmail_state_backoff_until"),
        CheckConstraint("failures >= 0", name="ck_budget_gmail_state_failures"),
        CheckConstraint("attention IS NULL OR attention IN ('authorization', 'configuration', 'identity_mismatch', 'quota')",
                        name="ck_budget_gmail_state_attention"),
        CheckConstraint("last_http_status IS NULL OR last_http_status BETWEEN 100 AND 599",
                        name="ck_budget_gmail_state_last_http_status"),
        CheckConstraint("last_error IS NULL OR length(last_error) <= 64", name="ck_budget_gmail_state_last_error"),
        CheckConstraint("backfill_completed_at IS NULL OR backfill_completed_at >= 0",
                        name="ck_budget_gmail_state_backfill_completed_at"),
        CheckConstraint("version >= 1", name="ck_budget_gmail_state_version"),
        CheckConstraint("run_requested IN (0, 1)", name="ck_budget_gmail_state_run_requested"),
        CheckConstraint("force_full_resync IN (0, 1)", name="ck_budget_gmail_state_force_full_resync"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    grant_status: Mapped[str] = mapped_column(server_default=text("'disabled'"))
    grant_generation: Mapped[int] = mapped_column(server_default=text("0"))
    granted_at: Mapped[float | None]
    revoked_at: Mapped[float | None]
    mailbox_hmac: Mapped[str | None]
    sync_phase: Mapped[str] = mapped_column(server_default=text("'idle'"))
    history_id: Mapped[str | None]
    pending_history_id: Mapped[str | None]
    resume_page_token: Mapped[str | None]
    history_page_token: Mapped[str | None]
    scope_scan_page_token: Mapped[str | None]
    scope_scan_query_hmac: Mapped[str | None]
    resume_cutoff_ts: Mapped[float | None]
    batch_processed_count: Mapped[int] = mapped_column(server_default=text("0"))
    last_sync_at: Mapped[float | None]
    last_attempt_at: Mapped[float | None]
    next_sync_at: Mapped[float] = mapped_column(server_default=text("0"))
    backoff_until: Mapped[float] = mapped_column(server_default=text("0"))
    failures: Mapped[int] = mapped_column(server_default=text("0"))
    attention: Mapped[str | None]
    last_http_status: Mapped[int | None]
    last_error: Mapped[str | None]
    backfill_completed_at: Mapped[float | None]
    version: Mapped[int] = mapped_column(server_default=text("1"))
    run_requested: Mapped[int] = mapped_column(server_default=text("0"))
    force_full_resync: Mapped[int] = mapped_column(server_default=text("0"))


class BudgetGmailMessage(Base):
    """Owner-scoped HMAC dedupe ledger and structured receipt provenance."""

    __tablename__ = "budget_gmail_messages"
    __table_args__ = (
        Index("ix_budget_gmail_messages_owner_date", "owner", "internal_date"),
        Index("ix_budget_gmail_messages_owner_rfc", "owner", "rfc_message_id_hmac",
              sqlite_where=text("rfc_message_id_hmac IS NOT NULL")),
        ForeignKeyConstraint(["receipt_id", "owner"], ["budget_receipts.id", "budget_receipts.owner"],
                             name="fk_budget_gmail_messages_receipt_owner"),
        CheckConstraint("length(gmail_id_hmac) = 64 AND gmail_id_hmac NOT GLOB '*[^0-9a-f]*'",
                        name="ck_budget_gmail_messages_gmail_id_hmac"),
        CheckConstraint("rfc_message_id_hmac IS NULL OR (length(rfc_message_id_hmac) = 64 "
                        "AND rfc_message_id_hmac NOT GLOB '*[^0-9a-f]*')", name="ck_budget_gmail_messages_rfc_message_id_hmac"),
        CheckConstraint("internal_date >= 0", name="ck_budget_gmail_messages_internal_date"),
        CheckConstraint("trust_path IN ('direct_allowlist', 'spouse_forward', 'owner_forward', 'untrusted')",
                        name="ck_budget_gmail_messages_trust_path"),
        CheckConstraint("outcome IN ('imported', 'skipped_non_receipt', 'skipped_untrusted_sender', "
                        "'skipped_oversized', 'skipped_duplicate', 'parse_failed', 'deleted')",
                        name="ck_budget_gmail_messages_outcome"),
        CheckConstraint("created_at >= 0", name="ck_budget_gmail_messages_created_at"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    gmail_id_hmac: Mapped[str] = mapped_column(primary_key=True)
    rfc_message_id_hmac: Mapped[str | None]
    internal_date: Mapped[float]
    trust_path: Mapped[str]
    outcome: Mapped[str]
    receipt_id: Mapped[str | None]
    created_at: Mapped[float]


_PAYSLIP_MONEY_COLUMNS = ("gross_amount", "net_amount", "pit_advance", "social_employee", "health")
PAYSLIP_MIN_YEAR = 2000
PAYSLIP_MAX_YEAR = 2100
PAYSLIP_COMPONENT_CODES = ("ppk_employee", "benefit_package", "union_fee", "employee_loan",
                           "non_cash_benefit", "other_deduction")
# Tab, line breaks and every other ASCII control character, as a GLOB character class.
_PAYSLIP_CONTROL_CLASS = "'*[' || char(" + ", ".join(str(code) for code in (*range(1, 32), 127)) + ") || ']*'"


def _payslip_required_text(*columns: str) -> str:
    """NOT NULL TEXT columns. SQLite is typeless and GLOB stops at NUL, so both are refused."""
    return " AND ".join(f"typeof({column}) = 'text' AND instr({column}, char(0)) = 0" for column in columns)


def _payslip_text(column: str, body: str = "") -> str:
    """A nullable TEXT column with the same type and NUL checks."""
    return f"{column} IS NULL OR ({_payslip_required_text(column)}{' AND ' + body if body else ''})"


def _payslip_year_range(column: str) -> str:
    return f"substr({column}, 1, 4) BETWEEN '{PAYSLIP_MIN_YEAR}' AND '{PAYSLIP_MAX_YEAR}'"


def _payslip_money_check(column: str, *, nullable: bool = True) -> str:
    """Exactly two fraction digits, no leading zero, at most 9999999.99."""
    body = (f"length({column}) BETWEEN 4 AND 10 AND {column} NOT GLOB '*[^0-9.]*' "
            f"AND {column} GLOB '*.[0-9][0-9]' AND instr({column}, '.') = length({column}) - 2 "
            f"AND {column} NOT GLOB '0[0-9]*'")
    return _payslip_text(column, body) if nullable else f"{_payslip_required_text(column)} AND {body}"


class BudgetPayslip(Base):
    """Owner-only payslip headline figures. No employee identifiers, raw text or PDF bytes."""

    __tablename__ = "budget_payslips"
    __table_args__ = (
        ForeignKeyConstraint(["owner"], ["users.username"], name="fk_budget_payslips_owner"),
        ForeignKeyConstraint(["linked_account_id", "linked_entry_ref"],
                             ["budget_transactions.account_id", "budget_transactions.entry_reference"],
                             name="fk_budget_payslips_transaction"),
        ForeignKeyConstraint(["linked_account_id", "owner"], ["budget_accounts.id", "budget_accounts.owner"],
                             name="fk_budget_payslips_account_owner"),
        UniqueConstraint("id", "owner", name="uq_budget_payslips_id_owner"),
        Index("ix_budget_payslips_owner_period", "owner", "pay_period", "id"),
        Index("uq_budget_payslips_tx_link", "linked_account_id", "linked_entry_ref", unique=True,
              sqlite_where=text("linked_account_id IS NOT NULL")),
        CheckConstraint(_payslip_required_text("id", "owner", "status", "source_kind", "currency"),
                        name="ck_budget_payslips_key_types"),
        CheckConstraint("status IN ('draft', 'confirmed')", name="ck_budget_payslips_status"),
        CheckConstraint("source_kind IN ('paste', 'pdf')", name="ck_budget_payslips_source"),
        CheckConstraint(_payslip_text("employer_name", (
            "length(employer_name) BETWEEN 1 AND 128 "
            f"AND employer_name NOT GLOB {_PAYSLIP_CONTROL_CLASS} "
            "AND employer_name NOT GLOB '*[0-9][0-9][0-9][0-9][0-9]*'")),
            name="ck_budget_payslips_employer_name"),
        CheckConstraint(_payslip_text("employer_nip", "length(employer_nip) = 10 AND employer_nip NOT GLOB '*[^0-9]*'"),
                        name="ck_budget_payslips_employer_nip"),
        CheckConstraint(_payslip_text("pay_period", "length(pay_period) = 7 "
                                      "AND date(pay_period || '-01') IS pay_period || '-01' AND "
                                      + _payslip_year_range("pay_period")),
                        name="ck_budget_payslips_period"),
        CheckConstraint(_payslip_text("payment_date",
                                      "date(payment_date) IS payment_date AND " + _payslip_year_range("payment_date")),
                        name="ck_budget_payslips_payment_date"),
        CheckConstraint("currency = 'PLN'", name="ck_budget_payslips_currency"),
        *(CheckConstraint(_payslip_money_check(column), name=f"ck_budget_payslips_{column}")
          for column in _PAYSLIP_MONEY_COLUMNS),
        CheckConstraint("status = 'draft' OR (pay_period IS NOT NULL AND net_amount IS NOT NULL "
                        "AND gross_amount IS NOT NULL)", name="ck_budget_payslips_confirmed_fields"),
        CheckConstraint(
            "(linked_account_id IS NULL AND linked_entry_ref IS NULL AND linked_fingerprint IS NULL) "
            "OR (status = 'confirmed' AND linked_account_id IS NOT NULL AND linked_entry_ref IS NOT NULL "
            "AND linked_fingerprint IS NOT NULL)",
            name="ck_budget_payslips_link_fields",
        ),
        CheckConstraint(_payslip_text("linked_account_id"), name="ck_budget_payslips_linked_account_type"),
        CheckConstraint(_payslip_text("linked_entry_ref"), name="ck_budget_payslips_linked_entry_type"),
        CheckConstraint(_payslip_text("linked_fingerprint", "length(linked_fingerprint) = 64 "
                                                            "AND linked_fingerprint NOT GLOB '*[^0-9a-f]*'"),
                        name="ck_budget_payslips_linked_fingerprint"),
        CheckConstraint("draft_expires_at IS NULL OR (typeof(draft_expires_at) = 'real' AND draft_expires_at >= 0)",
                        name="ck_budget_payslips_draft_expiry"),
        CheckConstraint("typeof(version) = 'integer' AND version >= 1", name="ck_budget_payslips_version"),
        CheckConstraint("typeof(created_at) = 'real' AND typeof(updated_at) = 'real'",
                        name="ck_budget_payslips_timestamps"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    status: Mapped[str]
    source_kind: Mapped[str]
    employer_name: Mapped[str | None]
    employer_nip: Mapped[str | None]
    pay_period: Mapped[str | None]
    payment_date: Mapped[str | None]
    currency: Mapped[str] = mapped_column(server_default=text("'PLN'"))
    gross_amount: Mapped[str | None]
    net_amount: Mapped[str | None]
    pit_advance: Mapped[str | None]
    social_employee: Mapped[str | None]
    health: Mapped[str | None]
    linked_account_id: Mapped[str | None]
    linked_entry_ref: Mapped[str | None]
    linked_fingerprint: Mapped[str | None]
    draft_expires_at: Mapped[float | None]
    version: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class BudgetPayslipComponent(Base):
    """One coded deduction or benefit total per payslip. Free-text labels are never stored."""

    __tablename__ = "budget_payslip_components"
    __table_args__ = (
        ForeignKeyConstraint(["payslip_id", "owner"], ["budget_payslips.id", "budget_payslips.owner"],
                             name="fk_budget_payslip_components_payslip_owner", ondelete="CASCADE"),
        CheckConstraint(_payslip_required_text("payslip_id", "owner", "code"),
                        name="ck_budget_payslip_components_key_types"),
        CheckConstraint(f"code IN ({', '.join(repr(code) for code in PAYSLIP_COMPONENT_CODES)})",
                        name="ck_budget_payslip_components_code"),
        CheckConstraint(_payslip_money_check("amount", nullable=False), name="ck_budget_payslip_components_amount"),
    )
    payslip_id: Mapped[str] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(primary_key=True)
    owner: Mapped[str]
    amount: Mapped[str]


class AppointmentsWatchState(Base):
    """Minimal per-watch health, opaque config key (never doctor/clinic/specialty IDs), and backoff state."""

    __tablename__ = "appointments_watch_state"
    __table_args__ = (
        Index("ix_appointments_watch_state_updated", "updated_at"),
        CheckConstraint("length(watch_id) BETWEEN 1 AND 64", name="ck_appointments_watch_state_watch_id"),
        CheckConstraint("provider IN ('cmp')", name="ck_appointments_watch_state_provider"),
        CheckConstraint(
            "last_status IN ('ok', 'backoff', 'auth_attention', 'circuit_open', 'error')",
            name="ck_appointments_watch_state_last_status",
        ),
        CheckConstraint(
            "last_error_code IS NULL OR last_error_code IN "
            "('network', 'rate_limit', 'provider_http', 'authorization', 'invalid_response', 'run_limit')",
            name="ck_appointments_watch_state_last_error_code",
        ),
        CheckConstraint("consecutive_failures >= 0", name="ck_appointments_watch_state_failures"),
        CheckConstraint("last_run_at IS NULL OR last_run_at >= 0", name="ck_appointments_watch_state_last_run_at"),
        CheckConstraint("next_poll_at IS NULL OR next_poll_at >= 0", name="ck_appointments_watch_state_next_poll_at"),
        CheckConstraint(
            "cooldown_until IS NULL OR cooldown_until >= 0",
            name="ck_appointments_watch_state_cooldown_until",
        ),
        CheckConstraint(
            "attention_notified_at IS NULL OR attention_notified_at >= 0",
            name="ck_appointments_watch_state_attention_notified_at",
        ),
        CheckConstraint(
            "notify_window_start_at IS NULL OR notify_window_start_at >= 0",
            name="ck_appointments_watch_state_notify_window_start",
        ),
        CheckConstraint("notify_window_count >= 0", name="ck_appointments_watch_state_notify_window_count"),
        CheckConstraint("updated_at >= 0", name="ck_appointments_watch_state_updated_at"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    watch_id: Mapped[str] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(server_default=text("'cmp'"))
    last_status: Mapped[str] = mapped_column(server_default=text("'ok'"))
    last_error_code: Mapped[str | None]
    consecutive_failures: Mapped[int] = mapped_column(server_default=text("0"))
    last_run_at: Mapped[float | None]
    next_poll_at: Mapped[float | None]
    cooldown_until: Mapped[float | None]
    attention_notified_at: Mapped[float | None]
    notify_window_start_at: Mapped[float | None]
    notify_window_count: Mapped[int] = mapped_column(server_default=text("0"))
    updated_at: Mapped[float]


class AppointmentsActiveSlot(Base):
    """Current active appointment slot HMAC hashes + coarse day bucket only (no IDs, names, or exact times)."""

    __tablename__ = "appointments_active_slots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner", "watch_id"],
            ["appointments_watch_state.owner", "appointments_watch_state.watch_id"],
            name="fk_appointments_active_slots_watch",
            ondelete="CASCADE",
        ),
        Index("ix_appointments_active_slots_expiry", "expires_at", "slot_date"),
        CheckConstraint(
            "length(slot_hash) = 64 AND slot_hash NOT GLOB '*[^0-9a-f]*'",
            name="ck_appointments_active_slots_hash",
        ),
        CheckConstraint(
            "length(slot_date) = 10 AND slot_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
            name="ck_appointments_active_slots_date",
        ),
        CheckConstraint("better_than_booked IN (0, 1)", name="ck_appointments_active_slots_better"),
        CheckConstraint("pending_notify IN (0, 1)", name="ck_appointments_active_slots_pending"),
        CheckConstraint("first_seen_at >= 0", name="ck_appointments_active_slots_first_seen"),
        CheckConstraint("last_seen_at >= 0", name="ck_appointments_active_slots_last_seen"),
        CheckConstraint("expires_at >= last_seen_at", name="ck_appointments_active_slots_expires"),
        CheckConstraint("notified_at IS NULL OR notified_at >= 0", name="ck_appointments_active_slots_notified"),
    )
    owner: Mapped[str] = mapped_column(primary_key=True)
    watch_id: Mapped[str] = mapped_column(primary_key=True)
    slot_hash: Mapped[str] = mapped_column(primary_key=True)
    slot_date: Mapped[str]
    better_than_booked: Mapped[bool] = mapped_column(server_default=text("0"))
    pending_notify: Mapped[bool] = mapped_column(server_default=text("0"))
    first_seen_at: Mapped[float]
    last_seen_at: Mapped[float]
    expires_at: Mapped[float]
    notified_at: Mapped[float | None]


class AppointmentsInboxAlert(Base):
    """Minimal metadata-only owner-inbox slot alert (zero human text or exact time at rest)."""

    __tablename__ = "appointments_inbox_alerts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner", "watch_id", "slot_hash"],
            [
                "appointments_active_slots.owner",
                "appointments_active_slots.watch_id",
                "appointments_active_slots.slot_hash",
            ],
            name="fk_appointments_inbox_alerts_slot",
            ondelete="CASCADE",
        ),
        Index("ix_appointments_inbox_alerts_expires", "expires_at"),
        CheckConstraint(
            "length(slot_date) = 10 AND slot_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
            name="ck_appointments_inbox_alerts_date",
        ),
        CheckConstraint(
            "alert_kind IN ('better_slot', 'new_slot')",
            name="ck_appointments_inbox_alerts_kind",
        ),
        CheckConstraint("created_at >= 0", name="ck_appointments_inbox_alerts_created"),
        CheckConstraint("expires_at >= created_at", name="ck_appointments_inbox_alerts_expires"),
    )
    owner: Mapped[str] = mapped_column(primary_key=True)
    watch_id: Mapped[str] = mapped_column(primary_key=True)
    slot_hash: Mapped[str] = mapped_column(primary_key=True)
    slot_date: Mapped[str]
    alert_kind: Mapped[str] = mapped_column(server_default=text("'new_slot'"))
    created_at: Mapped[float]
    expires_at: Mapped[float]


class AppointmentsPollerState(Base):
    """Persisted round-robin watch start cursor preventing starvation under per-run request caps."""

    __tablename__ = "appointments_poller_state"
    __table_args__ = (
        CheckConstraint("next_watch_index >= 0", name="ck_appointments_poller_state_index"),
        CheckConstraint("updated_at >= 0", name="ck_appointments_poller_state_updated"),
    )
    owner: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    next_watch_index: Mapped[int] = mapped_column(server_default=text("0"))
    updated_at: Mapped[float]


class PushToken(Base):
    __tablename__ = "push_tokens"
    __table_args__ = (
        CheckConstraint(
            "(platform = 'ios' AND provider = 'apns' AND env IS NOT NULL AND env IN ('sandbox', 'production')) "
            "OR (platform = 'android' AND provider = 'fcm' AND env IS NULL)",
            name="ck_push_tokens_platform_provider_env",
        ),
        Index("uq_push_tokens_active_token", "provider", "token", unique=True,
              sqlite_where=text("revoked_at IS NULL")),
        Index("uq_push_tokens_active_install", "username", "device_install_id", "provider", unique=True,
              sqlite_where=text("revoked_at IS NULL")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username", ondelete="CASCADE"))
    platform: Mapped[str]
    provider: Mapped[str]
    token: Mapped[str]
    env: Mapped[str | None]
    device_install_id: Mapped[str]
    last_seen_at: Mapped[float]
    revoked_at: Mapped[float | None]
    registration_id: Mapped[str | None]


class AlarmPresence(Base):
    """Enrollment plus optional latest home/away report. No coordinates; for the history see AlarmPresenceSpan."""

    __tablename__ = "alarm_presence"
    __table_args__ = (
        Index("ix_alarm_presence_username", "username"),
        CheckConstraint(
            "typeof(device_id) = 'text' AND length(device_id) BETWEEN 1 AND 128 "
            "AND instr(device_id, char(0)) = 0",
            name="ck_alarm_presence_device_id",
        ),
        CheckConstraint(
            "typeof(username) = 'text' AND length(username) > 0 AND instr(username, char(0)) = 0",
            name="ck_alarm_presence_username",
        ),
        CheckConstraint(
            "state IS NULL OR state IN ('home', 'away')",
            name="ck_alarm_presence_state",
        ),
        CheckConstraint(
            "reported_at IS NULL OR (typeof(reported_at) = 'real' AND reported_at >= 0)",
            name="ck_alarm_presence_reported_at",
        ),
    )
    device_id: Mapped[str] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username", name="fk_alarm_presence_username"))
    state: Mapped[str | None]
    reported_at: Mapped[float | None]


class AlarmHouseholdMember(Base):
    """A member whose presence has counted for Auto mode at least once (#525).

    ``held`` is decided when the member drops out: true if an arming in Auto was remembered, so that they don't block
    it yet, and false if they are missing. While they are counted it is null, or false until a phone of theirs reports
    if they were missing or ended a phone's reporting themselves: then they will be missing again.
    ``left_out_by`` and ``left_out_at`` record a manager's confirmation that Auto may arm without them; ``held`` then
    says what a take-back restores.
    The row stays, as missing, while the member isn't eligible for the household, and goes with the account.
    """

    __tablename__ = "alarm_household_members"
    __table_args__ = (
        CheckConstraint("held IN (0, 1)", name="ck_alarm_household_members_held"),
        CheckConstraint(
            "(left_out_by IS NULL AND left_out_at IS NULL) OR (held IS NOT NULL "
            "AND typeof(left_out_by) = 'text' AND length(left_out_by) > 0 AND instr(left_out_by, char(0)) = 0 "
            "AND typeof(left_out_at) = 'real' AND left_out_at >= 0)",
            name="ck_alarm_household_members_left_out",
        ),
    )
    username: Mapped[str] = mapped_column(
        ForeignKey("users.username", name="fk_alarm_household_members_username", ondelete="CASCADE"), primary_key=True)
    held: Mapped[bool | None]
    left_out_by: Mapped[str | None]
    left_out_at: Mapped[float | None]


class AlarmPresenceHistoryConsent(Base):
    """A person who accepted that a history of their presence is kept (#543). Only they can accept."""

    __tablename__ = "alarm_presence_history_consents"
    __table_args__ = (
        CheckConstraint("typeof(accepted_at) = 'real' AND accepted_at >= 0",
                        name="ck_alarm_presence_history_consents_accepted_at"),
        CheckConstraint("kept_since IS NULL OR (typeof(kept_since) = 'real' AND kept_since >= 0)",
                        name="ck_alarm_presence_history_consents_kept_since"),
    )
    username: Mapped[str] = mapped_column(
        ForeignKey("users.username", name="fk_alarm_presence_history_consents_username", ondelete="CASCADE"),
        primary_key=True)
    accepted_at: Mapped[float]
    # Nothing from before this is added. Null while the others can't see the person: then nothing is recorded.
    kept_since: Mapped[float | None]


class AlarmPresenceSpan(Base):
    """How long one phone's report counted (#543). ``ended_at`` lies ahead while the report is fresh."""

    __tablename__ = "alarm_presence_spans"
    __table_args__ = (
        Index("ix_alarm_presence_spans_username_ended_at", "username", "ended_at"),
        Index("ix_alarm_presence_spans_device_id_ended_at", "device_id", "ended_at"),
        Index("ix_alarm_presence_spans_ended_at", "ended_at"),
        Index("ix_alarm_presence_spans_started_at", "started_at"),
        CheckConstraint("state IN ('home', 'away')", name="ck_alarm_presence_spans_state"),
        CheckConstraint(
            "typeof(started_at) = 'real' AND typeof(ended_at) = 'real' AND started_at >= 0 AND ended_at >= started_at",
            name="ck_alarm_presence_spans_times",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(
        ForeignKey("alarm_presence_history_consents.username", name="fk_alarm_presence_spans_username",
                   ondelete="CASCADE"))
    device_id: Mapped[str]
    state: Mapped[str]
    started_at: Mapped[float]
    ended_at: Mapped[float]


class AlarmMode(Base):
    """Singleton arming mode: auto, armed, or disarmed."""

    __tablename__ = "alarm_mode"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_alarm_mode_singleton"),
        CheckConstraint("mode IN ('auto', 'armed', 'disarmed')", name="ck_alarm_mode_mode"),
        CheckConstraint(
            "set_by IS NULL OR (typeof(set_by) = 'text' AND length(set_by) > 0 "
            "AND instr(set_by, char(0)) = 0)",
            name="ck_alarm_mode_set_by",
        ),
        CheckConstraint("typeof(set_at) = 'real' AND set_at >= 0", name="ck_alarm_mode_set_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(server_default=text("'auto'"))
    set_by: Mapped[str | None]
    set_at: Mapped[float]


class AlarmSettings(Base):
    """Singleton alarm settings. Sensor node ids are configured, never hard-coded."""

    __tablename__ = "alarm_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_alarm_settings_singleton"),
        CheckConstraint(
            "typeof(entry_delay_s) = 'integer' AND entry_delay_s >= 0 AND entry_delay_s <= 600",
            name="ck_alarm_settings_entry_delay",
        ),
        CheckConstraint(
            "typeof(quiet_start) = 'integer' AND quiet_start >= 0 AND quiet_start <= 1439",
            name="ck_alarm_settings_quiet_start",
        ),
        CheckConstraint(
            "typeof(quiet_end) = 'integer' AND quiet_end >= 0 AND quiet_end <= 1439",
            name="ck_alarm_settings_quiet_end",
        ),
        CheckConstraint(
            "typeof(presence_stale_s) = 'integer' AND presence_stale_s >= 60 "
            "AND presence_stale_s <= 604800",
            name="ck_alarm_settings_stale",
        ),
        CheckConstraint(
            "enabled_sensors IS NULL OR (typeof(enabled_sensors) = 'text' "
            "AND instr(enabled_sensors, char(0)) = 0)",
            name="ck_alarm_settings_sensors",
        ),
        CheckConstraint(
            "typeof(silent_device_threshold_s) = 'integer' AND silent_device_threshold_s >= 86400 "
            "AND silent_device_threshold_s <= 7776000",
            name="ck_alarm_settings_silent_device_threshold",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    entry_delay_s: Mapped[int] = mapped_column(server_default=text("30"))
    quiet_start: Mapped[int] = mapped_column(server_default=text("1380"))
    quiet_end: Mapped[int] = mapped_column(server_default=text("360"))
    presence_stale_s: Mapped[int] = mapped_column(server_default=text("86400"))
    enabled_sensors: Mapped[str | None] = mapped_column(Text, nullable=True)
    silent_device_threshold_s: Mapped[int] = mapped_column(server_default=text("604800"))


class AlarmEventRow(Base):
    """One door or PIR trigger: pending until entry delay elapses, then fired or cancelled."""

    __tablename__ = "alarm_events"
    __table_args__ = (
        Index("ix_alarm_events_occurred_at", "occurred_at"),
        CheckConstraint(
            "typeof(id) = 'text' AND length(id) BETWEEN 1 AND 64 AND instr(id, char(0)) = 0",
            name="ck_alarm_events_id",
        ),
        CheckConstraint("typeof(node) = 'integer' AND node >= 0 AND node <= 255", name="ck_alarm_events_node"),
        CheckConstraint("kind IN ('door', 'motion')", name="ck_alarm_events_kind"),
        CheckConstraint(
            "typeof(occurred_at) = 'real' AND occurred_at >= 0",
            name="ck_alarm_events_occurred_at",
        ),
        CheckConstraint("state IN ('pending', 'fired', 'cancelled')", name="ck_alarm_events_state"),
        CheckConstraint(
            "acked_by IS NULL OR (typeof(acked_by) = 'text' AND length(acked_by) > 0 "
            "AND instr(acked_by, char(0)) = 0)",
            name="ck_alarm_events_acked_by",
        ),
        CheckConstraint(
            "acked_at IS NULL OR (typeof(acked_at) = 'real' AND acked_at >= 0)",
            name="ck_alarm_events_acked_at",
        ),
        CheckConstraint(
            "fire_at IS NULL OR (typeof(fire_at) = 'real' AND fire_at >= 0)",
            name="ck_alarm_events_fire_at",
        ),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    node: Mapped[int]
    kind: Mapped[str]
    occurred_at: Mapped[float]
    state: Mapped[str]
    acked_by: Mapped[str | None]
    acked_at: Mapped[float | None]
    fire_at: Mapped[float | None]


class McpOAuthClient(Base):
    """A pre-registered remote MCP connector client. Only the SHA-256 of its secret is stored.

    ``owner`` is the member who registered it and the only person who can use it; NULL means everybody."""

    __tablename__ = "mcp_oauth_clients"
    __table_args__ = (
        CheckConstraint(
            "auth_method IN ('client_secret_basic', 'client_secret_post')",
            name="ck_mcp_oauth_clients_auth_method",
        ),
    )
    client_id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    secret_hash: Mapped[str]
    auth_method: Mapped[str]
    redirect_uris: Mapped[str]
    scopes: Mapped[str]
    created_by: Mapped[str]
    created_at: Mapped[float]
    revoked_at: Mapped[float | None]
    # Migration 0063 adds ON DELETE CASCADE. SQLite's dialect omits inline FK actions when reflecting the schema, so
    # the model omits the action too.
    owner: Mapped[str | None] = mapped_column(ForeignKey("users.username"))


class McpOAuthRequest(Base):
    """A validated authorization request waiting for the signed-in user's consent (hashed id)."""

    __tablename__ = "mcp_oauth_requests"
    __table_args__ = (Index("ix_mcp_oauth_requests_client_id", "client_id"),)
    id_hash: Mapped[str] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"))
    redirect_uri: Mapped[str]
    state: Mapped[str | None]
    scopes: Mapped[str]
    code_challenge: Mapped[str]
    resource: Mapped[str]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    decided_at: Mapped[float | None]


class McpOAuthGrant(Base):
    """One user's consent to one client for a scope set and one RFC 8707 resource; revoking it kills
    every token it issued."""

    __tablename__ = "mcp_oauth_grants"
    __table_args__ = (
        Index("ix_mcp_oauth_grants_client_id", "client_id"),
        Index("ix_mcp_oauth_grants_username", "username"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"))
    username: Mapped[str] = mapped_column(ForeignKey("users.username", ondelete="CASCADE"))
    scopes: Mapped[str]
    resource: Mapped[str]
    created_at: Mapped[float]
    last_used_at: Mapped[float | None]
    revoked_at: Mapped[float | None]
    revoked_reason: Mapped[str | None]


class McpOAuthCode(Base):
    """A single-use authorization code (hashed), bound to its grant, redirect URI and PKCE challenge."""

    __tablename__ = "mcp_oauth_codes"
    __table_args__ = (Index("ix_mcp_oauth_codes_grant_id", "grant_id"),)
    code_hash: Mapped[str] = mapped_column(primary_key=True)
    grant_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"))
    redirect_uri: Mapped[str]
    code_challenge: Mapped[str]
    expires_at: Mapped[float]
    consumed_at: Mapped[float | None]


class McpOAuthToken(Base):
    """An opaque access or refresh token (hashed). Refresh tokens rotate within one family."""

    __tablename__ = "mcp_oauth_tokens"
    __table_args__ = (
        Index("ix_mcp_oauth_tokens_grant_id", "grant_id"),
        CheckConstraint("kind IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_kind"),
    )
    token_hash: Mapped[str] = mapped_column(primary_key=True)
    grant_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"))
    kind: Mapped[str]
    family_id: Mapped[str]
    scopes: Mapped[str]
    created_at: Mapped[float]
    expires_at: Mapped[float]
    used_at: Mapped[float | None]
    replaced_by: Mapped[str | None]
    revoked_at: Mapped[float | None]


class McpReceiptSubmission(Base):
    """One receipt saved through the MCP ``receipt_add`` tool, kept 7 days so a retry is recognized even
    after the draft is gone (``receipt_id`` is no foreign key). Holds hashes, never contents."""

    __tablename__ = "mcp_receipt_submissions"
    __table_args__ = (
        Index("ix_mcp_receipt_submissions_caller", "client_id", "actor", "owner", "fingerprint"),
        Index("ix_mcp_receipt_submissions_created_at", "created_at"),
        Index("uq_mcp_receipt_submissions_key", "client_id", "actor", "key_hash", unique=True,
              sqlite_where=text("key_hash IS NOT NULL")),
    )
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"))
    actor: Mapped[str] = mapped_column(ForeignKey("users.username", ondelete="CASCADE"))
    owner: Mapped[str] = mapped_column(ForeignKey("users.username", ondelete="CASCADE"))
    key_hash: Mapped[str | None]
    fingerprint: Mapped[str]
    receipt_id: Mapped[str]
    created_at: Mapped[float]


metadata = Base.metadata

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _apply_pragmas(dbapi_conn) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=FULL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def make_engine(path) -> Engine:
    """A SQLite engine for ``path`` with hestia's durability PRAGMAs applied per connection.
    The parent dir is created so a first run on an empty volume succeeds."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: writes run in run_in_executor worker threads (the cancel-safe write
    # path), so the connection must be usable off the creating thread. Explicit, not relying on the
    # dialect default. Single-writer serialisation is handled by the caller's save_lock + WAL.
    # hide_parameters: an error that is logged must not carry what was to be stored.
    engine = create_engine(URL.create("sqlite", database=str(p)), hide_parameters=True,
                           connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda dbapi_conn, _record: _apply_pragmas(dbapi_conn))
    return engine


def _alembic_config(connection) -> Config:
    """An Alembic config wired to ship our migration scripts + the live connection (no .ini file)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    cfg.attributes["connection"] = connection
    return cfg


# One engine + session factory per resolved DB path, created (and Alembic-upgraded) ONCE for the
# process lifetime. The hot store_sql paths (the ~30 s autosave, every audit row, each /api/db/stats)
# call init_db on every invocation; without this they each built a fresh engine AND re-ran the Alembic
# upgrade (logging "Context impl SQLiteImpl…" every time + churning a new connection pool). Keyed by the
# resolved path string so tests on distinct temp DBs stay isolated; reset_engine_cache() disposes them.
_ENGINE_CACHE: "dict[str, tuple[Engine, sessionmaker[Session]]]" = {}
_ENGINE_CACHE_LOCK = RLock()


def init_db(path=None) -> tuple[Engine, sessionmaker[Session]]:
    """Engine + session factory for the DB at ``path`` (default ``HESTIA_DB``), upgraded to the latest
    schema via Alembic. **Cached per resolved path**: the engine is built and the migration run ONCE per
    DB file for the process lifetime; later calls return the same pair (call ``reset_engine_cache`` to
    rebuild). Migrations run programmatically — never runtime autogenerate. The upgrade uses one
    dedicated connection: foreign keys off, a real ``BEGIN IMMEDIATE``, then ``PRAGMA foreign_key_check``
    before commit. Every other connection still opens with ``PRAGMA foreign_keys=ON``."""
    with _ENGINE_CACHE_LOCK:
        return _init_db_locked(path)


def downgrade_db(path, revision: str) -> None:
    """Downgrade the database at explicit ``path`` to ``revision``.

    Unlike ``init_db(None)``, a downgrade never defaults to ``HESTIA_DB``. A ``None``,
    empty, or whitespace-only path raises ``ValueError`` before target resolution or cache access.

    Shares ``_run_sqlite_migration`` with ``init_db``: ``PRAGMA foreign_keys=OFF`` (read back
    and required to be 0), an explicit ``BEGIN IMMEDIATE``, the Alembic downgrade, ``PRAGMA
    foreign_key_check``, then commit or roll back and raise. Foreign keys are turned back on
    before that connection is discarded. Every other connection still opens with
    ``PRAGMA foreign_keys=ON``.

    Reuses the cached engine for ``path`` when ``init_db`` already opened it (normalising the
    cache key the same way ``init_db`` does). The cache entry is dropped and the engine disposed
    before this returns, including when the downgrade rolls back, so the next ``init_db`` on this
    path runs migrations again. A ``None``, empty/whitespace, non-string, or invalid revision
    raises ``ValueError``.
    """
    if path is None or (isinstance(path, str) and not path.strip()):
        raise ValueError("Downgrade requires an explicit database path")
    if not isinstance(revision, str) or not revision.strip():
        raise ValueError(f"Invalid downgrade revision: {revision!r}")
    target, key = _resolve_db_target(path)
    with _ENGINE_CACHE_LOCK:
        cached = _ENGINE_CACHE.pop(key, None)
        engine = cached[0] if cached is not None else make_engine(target)
        try:
            _run_sqlite_migration(
                engine,
                lambda connection: command.downgrade(_alembic_config(connection), revision),
            )
        except CommandError as exc:
            raise ValueError(str(exc)) from exc
        finally:
            engine.dispose()


def _set_sqlite_foreign_keys(connection, enabled: bool) -> None:
    """Set ``PRAGMA foreign_keys`` and require the new value to read back.

    SQLite ignores this pragma while a transaction is open and leaves the previous
    value in place. Callers must already be in autocommit, with no transaction open.
    """
    statement = "PRAGMA foreign_keys=ON" if enabled else "PRAGMA foreign_keys=OFF"
    cursor = connection.connection.dbapi_connection.cursor()
    try:
        cursor.execute(statement)
        cursor.execute("PRAGMA foreign_keys")
        observed = cursor.fetchone()[0]
    finally:
        cursor.close()
    if int(observed) != int(enabled):
        raise RuntimeError(
            f"{statement} did not apply (read back {observed!r}). "
            "SQLite ignores this pragma inside a transaction."
        )


def _run_sqlite_migration(engine: Engine, apply) -> None:
    """Run one Alembic operation in the SQLite batch transaction Alembic recommends.

    ``batch_alter_table`` rebuilds a table by copying it and dropping the original.
    Child foreign keys reject that DROP while ``PRAGMA foreign_keys`` is ON, and the
    pragma cannot be changed inside a transaction. sqlite3's legacy transaction mode
    also autocommits DDL unless a real ``BEGIN`` is already open, which is how a
    failed rebuild leaves ``_alembic_tmp_*`` behind.

    On this connection only: turn foreign keys off in autocommit and read the pragma
    back, ``BEGIN IMMEDIATE`` (acquiring the write lock up front), run ``apply``, then
    ``PRAGMA foreign_key_check``. Any violation rolls the whole migration back (no
    partial DDL). Commit (rolling back ``raw`` explicitly if commit raises), turn
    foreign keys back on, and invalidate the connection so the pool never reuses
    autocommit or foreign_keys=OFF. Other connections keep the usual pragmas.
    """
    connection = engine.connect()
    try:
        raw = connection.connection.dbapi_connection
        # sqlite3 must not emit its own BEGIN; SQLAlchemy's begin() does not either.
        # An explicit BEGIN IMMEDIATE then keeps DDL inside the transaction we commit or
        # roll back and acquires the write lock up front.
        raw.isolation_level = None
        _set_sqlite_foreign_keys(connection, False)
        transaction = connection.begin()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            apply(connection)
            violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
            if violations:
                detail = ", ".join(repr(tuple(row)) for row in violations)
                raise RuntimeError(f"PRAGMA foreign_key_check failed after migration: {detail}")
            transaction.commit()
        except Exception:
            try:
                transaction.rollback()
            finally:
                # RootTransaction._do_commit deactivates the transaction before commit failure
                # escapes, so transaction.rollback() becomes a no-op while sqlite3 stays open.
                with suppress(Exception):
                    if raw.in_transaction:
                        raw.rollback()
                with suppress(Exception):
                    _set_sqlite_foreign_keys(connection, True)
            raise
        _set_sqlite_foreign_keys(connection, True)
    finally:
        connection.invalidate()
        connection.close()


def _resolve_db_target(path) -> tuple[Path, str]:
    """Return the raw target ``Path`` and its resolved string used as the ``_ENGINE_CACHE`` key."""
    target = db_path() if path is None else Path(path)
    return target, str(target.resolve())


def _init_db_locked(path) -> tuple[Engine, sessionmaker[Session]]:
    target, key = _resolve_db_target(path)
    cached = _ENGINE_CACHE.get(key)
    if cached is not None:
        return cached
    engine = make_engine(target)
    try:
        _run_sqlite_migration(
            engine, lambda connection: command.upgrade(_alembic_config(connection), "head")
        )
    except Exception:
        engine.dispose()
        raise
    result = (engine, sessionmaker(bind=engine))
    _ENGINE_CACHE[key] = result
    return result


def reset_engine_cache() -> None:
    """Dispose every cached engine and clear the cache. For test isolation (a fresh temp DB per test)
    and the rare case of re-initialising after the on-disk file is replaced underneath us."""
    with _ENGINE_CACHE_LOCK:
        for engine, _ in _ENGINE_CACHE.values():
            engine.dispose()
        _ENGINE_CACHE.clear()


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """A transactional session: commit on success, roll back on error, always close."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
