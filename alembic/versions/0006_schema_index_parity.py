"""align migrated indexes with current ORM metadata"""

from alembic import op

revision = "0006_schema_index_parity"
down_revision = "0005_conversation_summaries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_chat_messages_run_id", "chat_messages", ["run_id"])
    op.create_index("ix_chat_messages_session_id", "chat_messages", ["session_id"])
    op.drop_index("ix_work_items_run_id", table_name="work_items")
    op.create_index(
        "ix_work_items_run_id",
        "work_items",
        ["run_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_work_items_run_id", table_name="work_items")
    op.create_index("ix_work_items_run_id", "work_items", ["run_id"])
    op.drop_index("ix_chat_messages_session_id", table_name="chat_messages")
    op.drop_index("ix_chat_messages_run_id", table_name="chat_messages")
