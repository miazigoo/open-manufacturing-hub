"""Add persistent retention_policies table and cleanup performance indexes."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0041_retention_policy"
down_revision: str | None = "0040_auth_user_role"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json_type():
    return postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "retention_policies" not in tables:
        op.create_table(
            "retention_policies",
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("cleanup_mode", sa.String(length=32), nullable=False, server_default="partial"),
            sa.Column("events_retention_days", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("artifacts_retention_days", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("health_checks_retention_days", sa.Integer(), nullable=False, server_default="7"),
            sa.Column("queue_retention_days", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("audit_retention_days", sa.Integer(), nullable=False, server_default="180"),
            sa.Column("clean_expired", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("clean_events", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("clean_artifacts", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("clean_health_checks", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("clean_queue", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("clean_dlq_archived", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("clean_inbox", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("clean_audit", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("event_statuses_json", _json_type(), nullable=False, server_default="[]"),
            sa.Column("preserve_pinned", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("auto_interval_hours", sa.Integer(), nullable=False, server_default="24"),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_run_status", sa.String(length=32), nullable=True),
            sa.Column("last_run_trigger", sa.String(length=32), nullable=True),
            sa.Column("last_run_summary_json", _json_type(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )

    for table_name, index_name, cols in (
        ("health_checks", "ix_health_checks_checked_at", ["checked_at"]),
        ("artifacts", "ix_artifacts_created_at", ["created_at"]),
        ("integration_queue_messages", "ix_integration_queue_status_created", ["status", "created_at"]),
    ):
        if table_name not in tables:
            continue
        existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
        if index_name not in existing:
            op.create_index(index_name, table_name, cols, unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    for table_name, index_name in (
        ("integration_queue_messages", "ix_integration_queue_status_created"),
        ("artifacts", "ix_artifacts_created_at"),
        ("health_checks", "ix_health_checks_checked_at"),
    ):
        if table_name not in tables:
            continue
        existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
        if index_name in existing:
            op.drop_index(index_name, table_name=table_name)

    if "retention_policies" in tables:
        op.drop_table("retention_policies")
