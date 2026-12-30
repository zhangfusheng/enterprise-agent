"""Verify migration head creates an empty summary store and matches ORM metadata."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def _config(database_url: str) -> Config:
    root = Path(__file__).resolve().parents[2]
    config = Config(root / "alembic.ini")
    config.set_main_option("script_location", str(root / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = False
    return config


def test_upgrade_head_creates_an_empty_conversation_summary_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    database_url = f"sqlite:///{tmp_path}/migration.sqlite"
    monkeypatch.setenv("EA_DATABASE_URL", database_url)
    config = _config(database_url)

    command.upgrade(config, "head")
    command.check(config)

    engine = create_engine(database_url)
    try:
        schema = inspect(engine)
        assert "conversation_summaries" in schema.get_table_names()
        assert {column["name"] for column in schema.get_columns("conversation_summaries")} == {
            "session_id",
            "tenant_id",
            "user_id",
            "version",
            "format_version",
            "covered_through_sequence",
            "covered_through_run_id",
            "source_message_count",
            "model_profile",
            "content_json",
            "updated_at",
        }
        assert {index["name"] for index in schema.get_indexes("conversation_summaries")} == {
            "ix_conversation_summaries_owner",
            "ix_conversation_summaries_tenant_id",
            "ix_conversation_summaries_user_id",
            "ix_conversation_summaries_covered_through_run_id",
        }
        with engine.connect() as connection:
            count = connection.scalar(text("SELECT COUNT(*) FROM conversation_summaries"))
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
        assert count == 0
        assert revision == "0006_schema_index_parity"
    finally:
        engine.dispose()
