"""Alembic revision q1_msg_thinking — conversation_messages.thinking.

Drives the real upgrade/downgrade path against throwaway SQLite files and
pins the schema-drift guard: a database whose column arrived before its
alembic version must upgrade as a no-op instead of failing, because the
packaged sidecar runs ``upgrade head`` on startup with no error handling.

Nothing here needs q1_msg_thinking to still be the head: upgrades go to
whatever revision the versions directory currently ends at (read through
``ScriptDirectory``, which must report exactly one) and downgrades name
q1's own ``down_revision``. What stays pinned to this revision is the column
it owns and that it sits directly on p4_audit_chain.

The databases live in the system temp directory, never under the repo's
``data/``.
"""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from alembic import command
from packages.db.models import Conversation, ConversationMessage

ALEMBIC_SCRIPT_LOC = str(Path(__file__).resolve().parents[2] / "alembic")
REVISION = "q1_msg_thinking"
PREVIOUS_HEAD = "p4_audit_chain"
SEEDED_ROWS = [("user", "q", None), ("assistant", "a", None)]


@pytest.fixture
def db_path():
    with TemporaryDirectory(prefix="zcode-thinking-migration-") as tmp:
        yield Path(tmp) / "agent_platform.db"


@pytest.fixture
def engine(db_path):
    eng = create_engine(f"sqlite:///{db_path.as_posix()}")
    yield eng
    eng.dispose()


def _config(db_path) -> Config:
    """Programmatic Config: env.py keeps the URL given here (no ini file)."""
    cfg = Config()
    cfg.set_main_option("script_location", ALEMBIC_SCRIPT_LOC)
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _script() -> ScriptDirectory:
    """The versions directory as the commands below resolve it (no database)."""
    cfg = Config()
    cfg.set_main_option("script_location", ALEMBIC_SCRIPT_LOC)
    return ScriptDirectory.from_config(cfg)


def _head() -> str:
    """The one revision the versions directory ends at today -- not a constant.

    Read through ``ScriptDirectory`` so a later migration does not redden
    these tests; a branched history is itself a failure.
    """
    heads = _script().get_heads()
    assert len(heads) == 1, f"expected exactly one alembic head, found {heads}"
    return heads[0]


def _upgrade(db_path, target=None):
    """Upgrade to *target*, by default the current head."""
    command.upgrade(_config(db_path), _head() if target is None else target)


def _downgrade(db_path, target):
    command.downgrade(_config(db_path), target)


def _columns(engine) -> list[dict]:
    return inspect(engine).get_columns("conversation_messages")


def _version(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT role, content, thinking FROM conversation_messages ORDER BY created_at")
        ).all()


def _seed(engine) -> None:
    """Two turns written the way the pre-thinking schema allows (no thinking column)."""
    with engine.begin() as conn:
        conn.execute(
            Conversation.__table__.insert().values(id="conv-1", user_id="u1", edition="personal")
        )
        for index, (role, content) in enumerate((("user", "q"), ("assistant", "a"))):
            stamp = datetime(2026, 1, index + 1)
            conn.execute(
                ConversationMessage.__table__.insert().values(
                    id=f"msg-{index}",
                    conversation_id="conv-1",
                    role=role,
                    content=content,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )


@pytest.mark.unit
class TestThinkingMigration:
    def test_fresh_database_upgrade_head_adds_column(self, db_path, engine):
        _upgrade(db_path)

        thinking = next(col for col in _columns(engine) if col["name"] == "thinking")
        assert thinking["nullable"] is True
        assert _version(engine) == _head()

    def test_upgrade_from_previous_head_adds_column_and_keeps_rows(self, db_path, engine):
        _upgrade(db_path, PREVIOUS_HEAD)
        assert "thinking" not in {col["name"] for col in _columns(engine)}
        _seed(engine)

        _upgrade(db_path)

        assert _version(engine) == _head()
        assert "thinking" in {col["name"] for col in _columns(engine)}
        assert _rows(engine) == SEEDED_ROWS

    def test_downgrade_drops_column_then_upgrade_restores_it(self, db_path, engine):
        _upgrade(db_path, PREVIOUS_HEAD)
        _seed(engine)
        _upgrade(db_path)

        # q1's own down_revision, not "-1": whatever is stacked on top of it
        # later must not decide how far this downgrade reaches.
        _downgrade(db_path, PREVIOUS_HEAD)

        assert _version(engine) == PREVIOUS_HEAD
        assert "thinking" not in {col["name"] for col in _columns(engine)}
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT role, content FROM conversation_messages ORDER BY created_at")
            ).all()
        assert rows == [("user", "q"), ("assistant", "a")]

        _upgrade(db_path)

        assert _version(engine) == _head()
        assert "thinking" in {col["name"] for col in _columns(engine)}
        assert _rows(engine) == SEEDED_ROWS

    def test_upgrade_is_a_noop_when_the_column_already_exists(self, db_path, engine):
        """Drift: the column entered before its revision was stamped."""
        _upgrade(db_path, PREVIOUS_HEAD)
        _seed(engine)
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE conversation_messages ADD COLUMN thinking TEXT"))

        # Unguarded this dies with "duplicate column name: thinking".
        _upgrade(db_path)

        assert _version(engine) == _head()
        assert [col["name"] for col in _columns(engine)].count("thinking") == 1
        assert _rows(engine) == SEEDED_ROWS

        # The guarded downgrade still removes the drifted column.
        _downgrade(db_path, PREVIOUS_HEAD)

        assert _version(engine) == PREVIOUS_HEAD
        assert "thinking" not in {col["name"] for col in _columns(engine)}

    def test_downgrade_is_a_noop_when_the_column_is_missing(self, db_path, engine):
        """Drift the other way: the version is ahead of the schema."""
        _upgrade(db_path)
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE conversation_messages DROP COLUMN thinking"))

        _downgrade(db_path, PREVIOUS_HEAD)

        assert _version(engine) == PREVIOUS_HEAD
        assert "thinking" not in {col["name"] for col in _columns(engine)}

    def test_revision_descends_directly_from_the_previous_head(self):
        """The link the explicit ``downgrade PREVIOUS_HEAD`` above relies on."""
        assert _script().get_revision(REVISION).down_revision == PREVIOUS_HEAD
