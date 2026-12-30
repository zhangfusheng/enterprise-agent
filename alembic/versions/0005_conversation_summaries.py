"""add rolling conversation summary snapshots"""

import sqlalchemy as sa
from alembic import op

revision = "0005_conversation_summaries"
down_revision = "0004_lease_fencing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Summary state starts empty. Deliberately do not backfill or transform
    # existing chat messages; the worker creates snapshots after new runs.
    op.create_table(
        "conversation_summaries",
        sa.Column("session_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("format_version", sa.String(64), nullable=False),
        sa.Column("covered_through_sequence", sa.Integer(), nullable=False),
        sa.Column("covered_through_run_id", sa.String(64), nullable=False),
        sa.Column("source_message_count", sa.Integer(), nullable=False),
        sa.Column("model_profile", sa.String(128), nullable=False),
        sa.Column("content_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_conversation_summaries_owner",
        "conversation_summaries",
        ["tenant_id", "user_id", "session_id"],
    )
    op.create_index(
        "ix_conversation_summaries_tenant_id",
        "conversation_summaries",
        ["tenant_id"],
    )
    op.create_index(
        "ix_conversation_summaries_user_id",
        "conversation_summaries",
        ["user_id"],
    )
    op.create_index(
        "ix_conversation_summaries_covered_through_run_id",
        "conversation_summaries",
        ["covered_through_run_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_conversation_summaries_covered_through_run_id",
        table_name="conversation_summaries",
    )
    op.drop_index(
        "ix_conversation_summaries_user_id",
        table_name="conversation_summaries",
    )
    op.drop_index(
        "ix_conversation_summaries_tenant_id",
        table_name="conversation_summaries",
    )
    op.drop_index(
        "ix_conversation_summaries_owner",
        table_name="conversation_summaries",
    )
    op.drop_table("conversation_summaries")
