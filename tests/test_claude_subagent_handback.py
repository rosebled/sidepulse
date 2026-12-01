"""Claude subagents that end with a SubagentHandback call and no SubagentStop."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sidepulse.collector import AgentMonitor, LiveAgentMonitor, SourceSpec
from sidepulse.models import AgentMode
from sidepulse.providers import parse_log_line

SESSION = "parent-session"
AGENT = "a4ec3d27b611f9dd6"


class ClaudeSubagentHandbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log = self.root / "claude.jsonl"
        self.now = datetime.now(timezone.utc) - timedelta(seconds=30)

    def payload(self, name: str, seconds: int, *, agent: bool = False, **fields: object) -> dict:
        payload = {
            "logged_at": (self.now + timedelta(seconds=seconds)).isoformat(),
            "hook_event_name": name,
            "session_id": SESSION,
            "cwd": "/tmp/project",
            **fields,
        }
        if agent:
            payload |= {"agent_id": AGENT, "agent_type": "web-fetch"}
        return payload

    def subagent_running(self) -> list[dict]:
        return [
            self.payload("UserPromptSubmit", 0, prompt="Look something up"),
            self.payload("PreToolUse", 1, agent=True, tool_name="WebFetch", tool_input={"url": "https://example.com"}),
        ]

    def parent_agent_done(self, seconds: int, status: str = "completed") -> dict:
        return self.payload(
            "PostToolUse", seconds,
            tool_name="Agent",
            tool_input={"prompt": "Read it", "subagent_type": "web-fetch"},
            tool_response={"status": status, "agentId": AGENT, "content": "report"},
        )

    def live(self, payloads: list[dict]) -> LiveAgentMonitor:
        monitor = LiveAgentMonitor(
            sources=(SourceSpec("event-bus", self.root / "events.sock"),), stale_after_seconds=3600,
        )
        for payload in payloads:
            record = parse_log_line("claude", json.dumps(payload))
            self.assertIsNotNone(record)
            monitor.ingest_record(record)
        return monitor

    def replayed(self, payloads: list[dict]) -> AgentMonitor:
        self.log.write_text("".join(json.dumps(payload) + "\n" for payload in payloads))
        return AgentMonitor(sources=(SourceSpec("claude", self.log),), stale_after_seconds=3600)

    def subagent_row(self, monitor):
        snapshot = monitor.snapshot(include_stale=True)
        rows = [s for s in snapshot.statuses + snapshot.stale_statuses if s.agent_id == f"claude:agent:{AGENT}"]
        return rows[0] if rows else None

    def test_handback_call_finishes_the_subagent_row(self) -> None:
        payloads = self.subagent_running() + [
            self.payload("PreToolUse", 2, agent=True, tool_name="SubagentHandback", tool_input={"message": "report"}),
            self.payload("PostToolUse", 2, agent=True, tool_name="SubagentHandback", tool_input={"message": "report"}),
        ]
        for build in (self.live, self.replayed):
            with self.subTest(build=build.__name__):
                row = self.subagent_row(build(payloads))
                self.assertEqual(row.mode, AgentMode.COMPLETED)
                self.assertEqual(row.event_name, "SubagentStop")

    def test_parent_agent_result_finishes_a_subagent_row_left_working(self) -> None:
        payloads = self.subagent_running() + [self.parent_agent_done(3)]
        for build in (self.live, self.replayed):
            with self.subTest(build=build.__name__):
                monitor = build(payloads)
                row = self.subagent_row(monitor)
                self.assertEqual(row.mode, AgentMode.COMPLETED)
                self.assertEqual(row.event_name, "SubagentStop")
                # The parent's own row still sees its tool call.
                snapshot = monitor.snapshot(include_stale=True)
                parent = next(s for s in snapshot.statuses if s.agent_id == f"claude:session:{SESSION}")
                self.assertEqual(parent.event_name, "PostToolUse")

    def test_background_launch_leaves_the_subagent_working(self) -> None:
        payloads = self.subagent_running() + [self.parent_agent_done(3, status="async_launched")]
        for build in (self.live, self.replayed):
            with self.subTest(build=build.__name__):
                row = self.subagent_row(build(payloads))
                self.assertNotIn(row.mode, {AgentMode.COMPLETED, AgentMode.IDLE_READY})

    def test_parent_agent_result_keeps_a_worktree_subagents_folder(self) -> None:
        payloads = [
            self.payload("UserPromptSubmit", 0, prompt="Fix bug", cwd="/tmp/repo"),
            self.payload(
                "PreToolUse", 1, agent=True, cwd="/tmp/repo/.claude/worktrees/fix-1",
                tool_name="Edit", tool_input={},
            ),
            self.parent_agent_done(3) | {"cwd": "/tmp/repo"},
        ]
        for build in (self.live, self.replayed):
            with self.subTest(build=build.__name__):
                monitor = build(payloads)
                row = self.subagent_row(monitor)
                self.assertEqual(row.mode, AgentMode.COMPLETED)
                self.assertEqual(row.cwd, "/tmp/repo/.claude/worktrees/fix-1")
                self.assertIn("fix-1", row.display_name)
                snapshot = monitor.snapshot(include_stale=True)
                parent = next(s for s in snapshot.statuses if s.agent_id == f"claude:session:{SESSION}")
                self.assertEqual(parent.cwd, "/tmp/repo")

    def test_parent_agent_result_adds_no_row_for_an_unseen_subagent(self) -> None:
        payloads = [self.payload("UserPromptSubmit", 0, prompt="Go"), self.parent_agent_done(3)]
        for build in (self.live, self.replayed):
            with self.subTest(build=build.__name__):
                self.assertIsNone(self.subagent_row(build(payloads)))


if __name__ == "__main__":
    unittest.main()
