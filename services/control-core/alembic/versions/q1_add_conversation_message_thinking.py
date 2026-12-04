"""Add conversation_messages.thinking (DeepSeek chain-of-thought persistence)

Revision ID: q1_msg_thinking
Revises: p4_audit_chain
Create Date: 2026-12-05

Stores the reasoning_content a DeepSeek provider returned for an assistant
turn so later turns can send it back. Nullable TEXT; existing rows keep
NULL.

Both directions check the live schema first. Some databases carry schema
that is ahead of their alembic version (tables built by create_all, or
columns added by hand, before the matching revision was stamped), so the
column may already exist here. An unguarded add_column would then fail
with "duplicate column name", and because the packaged sidecar runs
"upgrade head" on startup without error handling, the app would not
start. With the guard the step is a no-op that only advances the version.
"""
import sqlalchemy as sa

from alembic import op

revision = "q1_msg_thinking"
down_revision = "p4_audit_chain"
branch_labels = None
depends_on = None


def _has_thinking_column() -> bool:
    inspector = sa.inspect(op.get_bind())
    columns = {col["name"] for col in inspector.get_columns("conversation_messages")}
    return "thinking" in columns


def upgrade() -> None:
    if not _has_thinking_column():
        op.add_column(
            "conversation_messages",
            sa.Column("thinking", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    if _has_thinking_column():
        op.drop_column("conversation_messages", "thinking")
