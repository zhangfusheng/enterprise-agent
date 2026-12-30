"""Persistence and optimistic concurrency for rolling conversation summaries."""

from datetime import UTC
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from enterprise_agent.contracts.conversation import ConversationSummarySnapshot
from enterprise_agent.contracts.runs import RunStatus
from enterprise_agent.contracts.sessions import SessionMessageRole
from enterprise_agent.infrastructure.database.models import (
    ChatMessageRow,
    ChatSessionRow,
    ConversationSummaryRow,
    RunRow,
)


class ConversationSessionNotFound(LookupError):
    """The session is absent or not owned by the supplied identity."""


class ConversationSummaryConflict(RuntimeError):
    """The expected summary version no longer matches persisted state."""


class InvalidConversationSummary(RuntimeError):
    """The snapshot does not describe a valid completed conversation prefix."""


class ConversationSummaryRepository:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    def get(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
    ) -> ConversationSummarySnapshot | None:
        with self.session_factory() as session:
            _require_owned_session(session, tenant_id, user_id, session_id)
            row = session.scalar(
                select(ConversationSummaryRow).where(
                    ConversationSummaryRow.session_id == session_id,
                    ConversationSummaryRow.tenant_id == tenant_id,
                    ConversationSummaryRow.user_id == user_id,
                )
            )
            return _to_snapshot(row) if row is not None else None

    def save(
        self,
        snapshot: ConversationSummarySnapshot,
        *,
        expected_version: int | None,
    ) -> None:
        """Create or replace one snapshot using compare-and-swap semantics."""
        try:
            with self.session_factory() as session, session.begin():
                _require_owned_session(
                    session,
                    snapshot.tenant_id,
                    snapshot.user_id,
                    snapshot.session_id,
                )
                existing = session.scalar(
                    select(ConversationSummaryRow).where(
                        ConversationSummaryRow.session_id == snapshot.session_id
                    )
                )
                _validate_coverage(session, snapshot)

                if expected_version is None:
                    if existing is not None:
                        raise ConversationSummaryConflict("summary already exists")
                    if snapshot.version != 1:
                        raise InvalidConversationSummary("the initial summary version must be 1")
                    session.add(_to_row(snapshot))
                    return

                if existing is None or existing.version != expected_version:
                    raise ConversationSummaryConflict("summary version does not match")
                if snapshot.version != expected_version + 1:
                    raise InvalidConversationSummary(
                        "the next summary version must increment by exactly one"
                    )
                if snapshot.covered_through_sequence <= existing.covered_through_sequence:
                    raise InvalidConversationSummary("summary coverage must advance")
                if snapshot.source_message_count <= existing.source_message_count:
                    raise InvalidConversationSummary("source message count must advance")

                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(ConversationSummaryRow)
                        .where(
                            ConversationSummaryRow.session_id == snapshot.session_id,
                            ConversationSummaryRow.tenant_id == snapshot.tenant_id,
                            ConversationSummaryRow.user_id == snapshot.user_id,
                            ConversationSummaryRow.version == expected_version,
                        )
                        .values(**_row_values(snapshot))
                    ),
                )
                if result.rowcount != 1:
                    raise ConversationSummaryConflict("summary was updated concurrently")
        except IntegrityError as exc:
            raise ConversationSummaryConflict("summary was created concurrently") from exc


def _require_owned_session(
    session: Session,
    tenant_id: str,
    user_id: str,
    session_id: str,
) -> None:
    owned = session.scalar(
        select(ChatSessionRow.session_id).where(
            ChatSessionRow.session_id == session_id,
            ChatSessionRow.tenant_id == tenant_id,
            ChatSessionRow.user_id == user_id,
        )
    )
    if owned is None:
        raise ConversationSessionNotFound(session_id)


def _validate_coverage(
    session: Session,
    snapshot: ConversationSummarySnapshot,
) -> None:
    run_status = session.scalar(
        select(RunRow.status).where(
            RunRow.run_id == snapshot.covered_through_run_id,
            RunRow.tenant_id == snapshot.tenant_id,
            RunRow.user_id == snapshot.user_id,
        )
    )
    if run_status != RunStatus.SUCCEEDED:
        raise InvalidConversationSummary("summary coverage must end at a succeeded run")

    messages = session.execute(
        select(ChatMessageRow.sequence, ChatMessageRow.role).where(
            ChatMessageRow.session_id == snapshot.session_id,
            ChatMessageRow.tenant_id == snapshot.tenant_id,
            ChatMessageRow.user_id == snapshot.user_id,
            ChatMessageRow.run_id == snapshot.covered_through_run_id,
        )
    ).all()
    roles = {role for _, role in messages}
    if not messages or roles != {
        SessionMessageRole.USER,
        SessionMessageRole.ASSISTANT,
    }:
        raise InvalidConversationSummary("summary coverage must end at a complete turn")
    if max(sequence for sequence, _ in messages) != snapshot.covered_through_sequence:
        raise InvalidConversationSummary("coverage sequence is not the end of its run")

    prefix_count = session.scalar(
        select(func.count())
        .select_from(ChatMessageRow)
        .where(
            ChatMessageRow.session_id == snapshot.session_id,
            ChatMessageRow.tenant_id == snapshot.tenant_id,
            ChatMessageRow.user_id == snapshot.user_id,
            ChatMessageRow.sequence <= snapshot.covered_through_sequence,
        )
    )
    if int(prefix_count or 0) != snapshot.source_message_count:
        raise InvalidConversationSummary("source message count does not match coverage")


def _to_row(snapshot: ConversationSummarySnapshot) -> ConversationSummaryRow:
    return ConversationSummaryRow(
        session_id=snapshot.session_id,
        tenant_id=snapshot.tenant_id,
        user_id=snapshot.user_id,
        **_row_values(snapshot),
    )


def _row_values(snapshot: ConversationSummarySnapshot) -> dict:
    return {
        "version": snapshot.version,
        "format_version": snapshot.format_version,
        "covered_through_sequence": snapshot.covered_through_sequence,
        "covered_through_run_id": snapshot.covered_through_run_id,
        "source_message_count": snapshot.source_message_count,
        "model_profile": snapshot.model_profile,
        "content_json": snapshot.content.model_dump(mode="json"),
        "updated_at": snapshot.updated_at,
    }


def _to_snapshot(row: ConversationSummaryRow) -> ConversationSummarySnapshot:
    updated_at = row.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return ConversationSummarySnapshot.model_validate(
        {
            "format_version": row.format_version,
            "tenant_id": row.tenant_id,
            "user_id": row.user_id,
            "session_id": row.session_id,
            "version": row.version,
            "covered_through_sequence": row.covered_through_sequence,
            "covered_through_run_id": row.covered_through_run_id,
            "source_message_count": row.source_message_count,
            "model_profile": row.model_profile,
            "content": row.content_json,
            "updated_at": updated_at,
        }
    )
