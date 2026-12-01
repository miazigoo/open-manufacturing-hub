"""Add role column to auth_users for RBAC separation."""

from alembic import op
import sqlalchemy as sa

revision = "0040_auth_user_role"
down_revision = "0039_event_journal_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "auth_users" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("auth_users")}
    if "role" not in columns:
        op.add_column(
            "auth_users",
            sa.Column("role", sa.String(length=32), nullable=False, server_default="admin"),
        )
        op.create_index("ix_auth_users_role", "auth_users", ["role"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "auth_users" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("auth_users")}
    if "role" in columns:
        op.drop_index("ix_auth_users_role", table_name="auth_users")
        op.drop_column("auth_users", "role")
