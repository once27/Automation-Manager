"""Rules for who may log in, their sessions, and who a user is at the provider.

Nobody can log in yet: the routes come later. Three new columns on ``users`` and two
new tables. An address of ``users`` becomes optional and may occur twice in a tenant,
because it is only shown: a new employee can get the address of a former one.

No row is rewritten. It locks ``users`` and, for the foreign keys, writes to
``tenants`` for a moment. Downgrade drops the rules, the sessions and who the users are
at the provider. It is refused while the old rules for addresses do not hold.

Revision ID: a2d9f4c7b581
Revises: f3b6d0a9c471
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a2d9f4c7b581"
down_revision: str | None = "f3b6d0a9c471"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("uq_users_tenant_email_lower", table_name="users")
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=True)
    op.add_column("users", sa.Column("oidc_issuer", sa.String(2048), nullable=True))
    op.add_column("users", sa.Column("oidc_subject", sa.String(255), nullable=True))
    op.add_column(
        "users", sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_users_oidc_identity",
        "users",
        "(oidc_issuer IS NULL) = (oidc_subject IS NULL)",
    )
    op.create_unique_constraint(
        "uq_users_tenant_oidc_identity",
        "users",
        ["tenant_id", "oidc_issuer", "oidc_subject"],
    )
    op.create_table(
        "access_rules",
        sa.Column("tenant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("value", sa.String(255), nullable=False),
        sa.Column("role", sa.String(30), nullable=False),
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint(
            "tenant_id", "kind", "value", name="uq_access_rules_tenant_kind_value"
        ),
        sa.CheckConstraint("kind IN ('group', 'subject')", name="ck_access_rules_kind"),
        sa.CheckConstraint("value <> ''", name="ck_access_rules_value"),
        sa.CheckConstraint(
            "role IN ('admin', 'operator', 'viewer')", name="ck_access_rules_role"
        ),
    )
    op.create_table(
        "user_sessions",
        sa.Column("tenant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        # Only for offering a switch; access is checked again at every login.
        sa.Column("tenant_ids", sa.ARRAY(sa.Uuid(as_uuid=True)), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            ondelete="RESTRICT",
            name="fk_user_sessions_tenant_user",
        ),
        sa.UniqueConstraint("token_hash", name="uq_user_sessions_token_hash"),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'", name="ck_user_sessions_token_hash"
        ),
        sa.CheckConstraint(
            "tenant_id = ANY (tenant_ids)", name="ck_user_sessions_tenant_ids"
        ),
    )
    op.create_index(
        "ix_user_sessions_tenant_user", "user_sessions", ["tenant_id", "user_id"]
    )


def downgrade() -> None:
    connection = op.get_bind()
    op.execute("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
    without = connection.scalar(
        sa.text("SELECT count(*) FROM users WHERE email IS NULL")
    )
    shared = connection.scalar(
        sa.text(
            "SELECT count(*) FROM (SELECT 1 FROM users WHERE email IS NOT NULL "
            "GROUP BY tenant_id, lower(email) HAVING count(*) > 1) AS address"
        )
    )
    if without or shared:
        raise RuntimeError(
            f"{without} user(s) have no email address and {shared} address(es) belong "
            "to more than one user of a tenant, which the older version cannot hold. "
            "Give these users an address of their own with SQL, and run the downgrade "
            "again."
        )
    op.drop_table("user_sessions")
    op.drop_table("access_rules")
    # The two constraints go with their columns.
    op.drop_column("users", "last_login_at")
    op.drop_column("users", "oidc_subject")
    op.drop_column("users", "oidc_issuer")
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=False)
    op.create_index(
        "uq_users_tenant_email_lower",
        "users",
        ["tenant_id", sa.text("lower(email)")],
        unique=True,
    )
