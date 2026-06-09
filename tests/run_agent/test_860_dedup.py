"""Tests for issue #860 — SQLite session transcript deduplication.

Verifies that:
1. _flush_messages_to_session_db uses _last_flushed_db_idx to avoid re-writing
2. Multiple _persist_session calls don't duplicate messages
3. append_to_transcript(skip_db=True) skips SQLite but writes JSONL
4. The gateway doesn't double-write messages the agent already persisted
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch



# ---------------------------------------------------------------------------
# Test: _flush_messages_to_session_db only writes new messages
# ---------------------------------------------------------------------------

class TestFlushDeduplication:
    """Verify _flush_messages_to_session_db tracks what it already wrote."""

    def _make_agent(self, session_db):
        """Create a minimal AIAgent with a real session DB."""
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            from run_agent import AIAgent
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                model="test/model",
                quiet_mode=True,
                session_db=session_db,
                session_id="test-session-860",
                skip_context_files=True,
                skip_memory=True,
            )
        # Simulate lazy session creation (normally done by run_conversation)
        agent._ensure_db_session()
        return agent

    def test_flush_writes_only_new_messages(self):
        """First flush writes all new messages, second flush writes none."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                conversation_history = [
                    {"role": "user", "content": "old message"},
                ]
                messages = list(conversation_history) + [
                    {"role": "user", "content": "new question"},
                    {"role": "assistant", "content": "new answer"},
                ]

                # First flush — should write 2 new messages
                agent._flush_messages_to_session_db(messages, conversation_history)

                rows = db.get_messages(agent.session_id)
                assert len(rows) == 2, f"Expected 2 messages, got {len(rows)}"

                # Second flush with SAME messages — should write 0 new messages
                agent._flush_messages_to_session_db(messages, conversation_history)

                rows = db.get_messages(agent.session_id)
                assert len(rows) == 2, f"Expected still 2 messages after second flush, got {len(rows)}"
            finally:
                db.close()

    def test_flush_writes_incrementally(self):
        """Messages added between flushes are written exactly once."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                conversation_history = []
                messages = [
                    {"role": "user", "content": "hello"},
                ]

                # First flush — 1 message
                agent._flush_messages_to_session_db(messages, conversation_history)
                rows = db.get_messages(agent.session_id)
                assert len(rows) == 1

                # Add more messages
                messages.append({"role": "assistant", "content": "hi there"})
                messages.append({"role": "user", "content": "follow up"})

                # Second flush — should write only 2 new messages
                agent._flush_messages_to_session_db(messages, conversation_history)
                rows = db.get_messages(agent.session_id)
                assert len(rows) == 3, f"Expected 3 total messages, got {len(rows)}"
            finally:
                db.close()

    def test_persist_session_multiple_calls_no_duplication(self):
        """Multiple _persist_session calls don't duplicate DB entries."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                conversation_history = [{"role": "user", "content": "old"}]
                messages = list(conversation_history) + [
                    {"role": "user", "content": "q1"},
                    {"role": "assistant", "content": "a1"},
                    {"role": "user", "content": "q2"},
                    {"role": "assistant", "content": "a2"},
                ]

                # Simulate multiple persist calls (like the agent's many exit paths)
                for _ in range(5):
                    agent._persist_session(messages, conversation_history)

                rows = db.get_messages(agent.session_id)
                assert len(rows) == 4, f"Expected 4 messages, got {len(rows)} (duplication bug!)"
            finally:
                db.close()

    def test_flush_persists_claude_cli_internal_tool_events_as_shadow_rows(self):
        """Claude CLI MCP internals are searchable but not replayed as prompt history."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            agent = self._make_agent(db)

            messages = [
                {"role": "user", "content": "run the smoke"},
                {
                    "role": "assistant",
                    "content": "done",
                    "_claude_cli_internal_tool_events": [
                        {
                            "kind": "tool_call",
                            "tool_call_id": "toolu_shadow_1",
                            "tool_name": "terminal",
                            "arguments": {"command": "echo CLI_SHADOW_NEEDLE"},
                            "session_id": "claude-sess-1",
                        },
                        {
                            "kind": "tool_result",
                            "tool_call_id": "toolu_shadow_1",
                            "tool_name": "terminal",
                            "content": "CLI_SHADOW_NEEDLE OK",
                            "session_id": "claude-sess-1",
                        },
                    ],
                },
            ]

            agent._flush_messages_to_session_db(messages, conversation_history=[])
            agent._flush_messages_to_session_db(messages, conversation_history=[])

            rows = db.get_messages(agent.session_id)
            assert [row["role"] for row in rows] == ["user", "assistant", "tool", "assistant"]
            assert rows[1]["observed"] == 1
            assert rows[1]["tool_calls"][0]["function"]["name"] == "terminal"
            assert rows[2]["observed"] == 1
            assert rows[2]["content"] == "CLI_SHADOW_NEEDLE OK"
            assert rows[3]["content"] == "done"
            assert len(db.search_messages("CLI_SHADOW_NEEDLE")) >= 1

            replay = db.get_messages_as_conversation(agent.session_id)
            assert [
                {"role": row["role"], "content": row["content"]}
                for row in replay
            ] == [
                {"role": "user", "content": "run the smoke"},
                {"role": "assistant", "content": "done"},
            ]

    def test_flush_recovers_after_repair_replaces_already_flushed_tail(self):
        """Message repair can shrink/rewrite the list after the user row flushed.

        A later final assistant at the same list length must still be persisted;
        otherwise the next Gateway turn resumes without the answer it just sent.
        """
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                before_repair = [
                    {"role": "user", "content": "old question"},
                    {"role": "assistant", "content": "old answer"},
                    {"role": "user", "content": "set the cron jobs"},
                ]
                agent._flush_messages_to_session_db(before_repair, conversation_history=[])

                assert agent._last_flushed_db_idx == 3
                assert [row["content"] for row in db.get_messages(agent.session_id)] == [
                    "old question",
                    "old answer",
                    "set the cron jobs",
                ]

                repaired_same_length = [
                    {"role": "user", "content": "old question"},
                    {"role": "user", "content": "set the cron jobs"},
                    {
                        "role": "assistant",
                        "content": "Cron jobs are set.",
                        "_claude_cli_internal_tool_events": [
                            {
                                "kind": "tool_call",
                                "tool_call_id": "toolu_repair_1",
                                "tool_name": "cron_create",
                                "arguments": {"name": "daily"},
                                "session_id": "claude-repair-session",
                            },
                            {
                                "kind": "tool_result",
                                "tool_call_id": "toolu_repair_1",
                                "tool_name": "cron_create",
                                "content": "created",
                                "session_id": "claude-repair-session",
                            },
                        ],
                    },
                ]

                agent._flush_messages_to_session_db(repaired_same_length, conversation_history=before_repair[:2])
                agent._flush_messages_to_session_db(repaired_same_length, conversation_history=before_repair[:2])

                rows = db.get_messages(agent.session_id)
                assert [row["role"] for row in rows] == [
                    "user",
                    "assistant",
                    "user",
                    "assistant",
                    "tool",
                    "assistant",
                ]
                assert rows[-1]["content"] == "Cron jobs are set."
                assert rows[-2]["content"] == "created"
            finally:
                db.close()

    def test_flush_recovery_does_not_reappend_repaired_user_history(self):
        """Recovery must not turn repaired old prompt fragments into new user rows."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                already_persisted = [
                    {"role": "user", "content": "create the SK checklist"},
                    {"role": "assistant", "content": "The checklist is created."},
                    {"role": "user", "content": "why did it create it again?"},
                ]
                agent._flush_messages_to_session_db(already_persisted, conversation_history=[])

                # Simulate a stale cursor after message repair/compaction shrank
                # the in-memory list and rewrote user history into a different
                # prompt shape. Exact-fingerprint diffing alone would miss this.
                agent._last_flushed_db_idx = 9

                repaired = [
                    {
                        "role": "user",
                        "content": (
                            "create the SK checklist\n\n"
                            "why did it create it again?\n\n"
                            "current request after repair"
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": "It should not create another checklist.",
                        "_claude_cli_internal_tool_events": [
                            {
                                "kind": "tool_call",
                                "tool_call_id": "toolu_repair_2",
                                "tool_name": "read_file",
                                "arguments": {"path": "/tmp/sk.md"},
                                "session_id": "claude-repair-session",
                            },
                            {
                                "kind": "tool_result",
                                "tool_call_id": "toolu_repair_2",
                                "tool_name": "read_file",
                                "content": "exists",
                                "session_id": "claude-repair-session",
                            },
                        ],
                    },
                ]

                agent._flush_messages_to_session_db(repaired, conversation_history=already_persisted[:2])
                agent._flush_messages_to_session_db(repaired, conversation_history=already_persisted[:2])

                rows = db.get_messages(agent.session_id)
                user_rows = [row["content"] for row in rows if row["role"] == "user"]
                assert user_rows == [
                    "create the SK checklist",
                    "why did it create it again?",
                ]
                assert rows[-1]["role"] == "assistant"
                assert rows[-1]["content"] == "It should not create another checklist."
                assert len([row for row in rows if row["role"] == "tool" and row["tool_name"] == "read_file"]) == 1
                assert any(
                    row["role"] == "assistant"
                    and row["observed"] == 1
                    and "read_file" in str(row["tool_calls"])
                    for row in rows
                )
            finally:
                db.close()

    def test_flush_recovery_still_persists_current_turn_user(self):
        """Turn-start recovery must not drop the live user message.

        Gateway skips its own DB write when the agent has a SessionDB handle,
        so the agent's early turn-start persistence is authoritative for the
        current user row. If the previous turn left a stale flush cursor, the
        diff-recovery path must still write that current user while skipping
        older repaired user fragments.
        """
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                prior = [
                    {"role": "user", "content": "old request"},
                    {"role": "assistant", "content": "old answer"},
                ]
                agent._flush_messages_to_session_db(prior, conversation_history=[])

                messages = [
                    *prior,
                    {"role": "user", "content": "new live request"},
                ]
                agent._last_flushed_db_idx = 9
                agent._persist_user_message_idx = 2

                agent._flush_messages_to_session_db(messages, conversation_history=prior)
                agent._flush_messages_to_session_db(messages, conversation_history=prior)

                rows = db.get_messages(agent.session_id)
                assert [row["role"] for row in rows] == ["user", "assistant", "user"]
                assert [row["content"] for row in rows if row["role"] == "user"] == [
                    "old request",
                    "new live request",
                ]
            finally:
                db.close()

    def test_flush_reset_after_compression(self):
        """After compression creates a new session, flush index resets."""
        from hermes_state import SessionDB

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            db = SessionDB(db_path=db_path)
            try:
                agent = self._make_agent(db)

                # Write some messages
                messages = [
                    {"role": "user", "content": "msg1"},
                    {"role": "assistant", "content": "reply1"},
                ]
                agent._flush_messages_to_session_db(messages, [])

                old_session = agent.session_id
                assert agent._last_flushed_db_idx == 2

                # Simulate what _compress_context does: new session, reset idx
                agent.session_id = "compressed-session-new"
                db.create_session(session_id=agent.session_id, source="test")
                agent._last_flushed_db_idx = 0

                # Now flush compressed messages to new session
                compressed_messages = [
                    {"role": "user", "content": "summary of conversation"},
                ]
                agent._flush_messages_to_session_db(compressed_messages, [])

                new_rows = db.get_messages(agent.session_id)
                assert len(new_rows) == 1

                # Old session should still have its 2 messages
                old_rows = db.get_messages(old_session)
                assert len(old_rows) == 2
            finally:
                db.close()


# ---------------------------------------------------------------------------
# Test: append_to_transcript skip_db parameter
# ---------------------------------------------------------------------------

class TestAppendToTranscriptSkipDb:
    """Verify skip_db=True skips the SQLite write."""

    def test_skip_db_prevents_sqlite_write(self, tmp_path):
        """With skip_db=True and a real DB, message does NOT appear in SQLite."""
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from hermes_state import SessionDB

        db_path = tmp_path / "test_skip.db"
        db = SessionDB(db_path=db_path)

        config = GatewayConfig()
        with patch("gateway.session.SessionStore._ensure_loaded"):
            store = SessionStore(sessions_dir=tmp_path, config=config)
        store._db = db
        store._loaded = True

        session_id = "test-skip-db-real"
        db.create_session(session_id=session_id, source="test")

        msg = {"role": "assistant", "content": "hello world"}
        store.append_to_transcript(session_id, msg, skip_db=True)

        # SQLite should NOT have the message
        rows = db.get_messages(session_id)
        assert len(rows) == 0, f"Expected 0 DB rows with skip_db=True, got {len(rows)}"

    def test_default_writes_to_sqlite(self, tmp_path):
        """Without skip_db, message appears in SQLite."""
        from gateway.config import GatewayConfig
        from gateway.session import SessionStore
        from hermes_state import SessionDB

        db_path = tmp_path / "test_both.db"
        db = SessionDB(db_path=db_path)

        config = GatewayConfig()
        with patch("gateway.session.SessionStore._ensure_loaded"):
            store = SessionStore(sessions_dir=tmp_path, config=config)
        store._db = db
        store._loaded = True

        session_id = "test-default-write"
        db.create_session(session_id=session_id, source="test")

        msg = {"role": "user", "content": "test message"}
        store.append_to_transcript(session_id, msg)

        # SQLite should have the message
        rows = db.get_messages(session_id)
        assert len(rows) == 1


# ---------------------------------------------------------------------------
# Test: _last_flushed_db_idx initialization
# ---------------------------------------------------------------------------

class TestFlushIdxInit:
    """Verify _last_flushed_db_idx is properly initialized."""

    def test_init_zero(self):
        """Agent starts with _last_flushed_db_idx = 0."""
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            from run_agent import AIAgent
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                model="test/model",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )
        assert agent._last_flushed_db_idx == 0

    def test_no_session_db_noop(self):
        """Without session_db, flush is a no-op and doesn't crash."""
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            from run_agent import AIAgent
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                model="test/model",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )
        messages = [{"role": "user", "content": "test"}]
        agent._flush_messages_to_session_db(messages, [])
        # Should not crash, idx should remain 0
        assert agent._last_flushed_db_idx == 0
