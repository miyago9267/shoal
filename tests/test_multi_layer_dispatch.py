"""multi-layer-dispatch Phase 1：Claude role 檔的派工矩陣、證據區塊與 tools。"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "plugins" / "claude" / "agents"
ROLES = ["applier", "executor", "plan-critic", "researcher", "scout", "security-executor",
         "security-reviewer", "verifier", "watcher"]
DISPATCHERS = {
    "executor": ["executor", "applier", "scout", "watcher", "verifier", "neon", "codex"],
    "researcher": ["researcher", "scout", "neon"],
    "verifier": ["scout", "watcher"],
}


def parts(role: str) -> tuple[list[str], str]:
    text = (AGENTS / f"{role}.md").read_text(encoding="utf-8")
    tools = re.search(r"^tools: (.*)$", text, re.M).group(1).split(", ")
    return tools, text


class ClaudeRoleDispatchTests(unittest.TestCase):
    def test_no_role_keeps_the_leaf_only_sentence(self) -> None:
        for role in ROLES:
            with self.subTest(role=role):
                self.assertNotIn("Never spawn further subagents", parts(role)[1])

    def test_dispatchers_list_their_matrix_row_and_hold_agent(self) -> None:
        for role, targets in DISPATCHERS.items():
            tools, text = parts(role)
            with self.subTest(role=role):
                self.assertIn("Agent", tools)
                sentence = re.search(r"you may dispatch only ([^;]*);", text).group(1)
                self.assertEqual(re.findall(r"`([a-z-]+)`", sentence), targets)
                self.assertIn("remaining depth", text)
                self.assertNotIn("cannot delegate", text)

    def test_other_roles_dispatch_nothing_and_have_no_agent_tool(self) -> None:
        for role in ROLES:
            if role in DISPATCHERS:
                continue
            tools, text = parts(role)
            with self.subTest(role=role):
                self.assertNotIn("Agent", tools)
                self.assertIn("this role dispatches no other role", text)

    def test_every_role_asks_for_an_evidence_block(self) -> None:
        for role in ROLES:
            with self.subTest(role=role):
                text = parts(role)[1]
                self.assertIn("block headed `證據`", text)
                self.assertIn("`推論` or `未查證`", text)

    def test_bootstrap_states_the_matrix_rule(self) -> None:
        text = (ROOT / "plugins" / "claude" / "policy" / "claude-md.bootstrap.md").read_text(encoding="utf-8")
        self.assertNotIn("never spawn subagents", text)
        self.assertIn("dispatch only the roles your own role file allows", text)


if __name__ == "__main__":
    unittest.main()
