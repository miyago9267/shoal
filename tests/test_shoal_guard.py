"""Dispatch guard: shared vectors, role table, per-host adapters, CLI behavior."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import guard_vectors_helper as helper  # noqa: E402
import install_hooks  # noqa: E402
import shoal_guard as guard  # noqa: E402

GUARD = ROOT / "hooks" / "shoal_guard.py"


# POSIX permission bits mean nothing on Windows; the per-user profile ACL protects the state dir there.
POSIX_MODE_VECTORS = frozenset(("state_dir_group_readable_rejected", "state_dirs_are_private"))


class VectorTests(unittest.TestCase):
    def test_shared_vectors(self) -> None:
        data = helper.load_vectors()
        self.assertGreaterEqual(len(data["vectors"]), 90)
        names = [v["name"] for v in data["vectors"]]
        self.assertEqual(len(names), len(set(names)))
        for vector in data["vectors"]:
            with self.subTest(vector["name"]):
                if os.name == "nt" and vector["name"] in POSIX_MODE_VECTORS:
                    continue
                self.assertEqual(helper.run_vector(vector, data["log_whitelist"], guard, data.get("env_defaults")), [])

    def test_vectors_cover_the_spec_r8_list(self) -> None:
        names = " ".join(v["name"] for v in helper.load_vectors()["vectors"])
        for needle in ("dotdot", "symlink", "dispatch_scout", "dispatch_executor", "skip_missing", "log_whitelist",
                       "xdg_unset", "xdg_relative", "symlinked", "foreign_owner", "r1_", "direct_env", "exempt",
                       "leaf", "verify_edit", "mode_shadow", "agy_mode_shadow_override"):
            self.assertIn(needle, names)

    def test_log_whitelist_constant_matches_vectors(self) -> None:
        self.assertEqual(list(guard.LOG_FIELDS), helper.load_vectors()["log_whitelist"])


class ShellWriteDetectorTests(unittest.TestCase):
    """G5: shell_write_targets is replayed from the fixture the TypeScript port also replays."""

    def test_shared_cases(self) -> None:
        data = json.loads((ROOT / "tests" / "fixtures" / "shell_write_cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["cases"]), 60)
        commands = [c["command"] for c in data["cases"]]
        self.assertEqual(len(commands), len(set(commands)))
        for case in data["cases"]:
            with self.subTest(case["command"]):
                self.assertEqual(guard.shell_write_targets(case["command"]), case["targets"])

    def test_interpreter_and_copy_writes_are_out_of_scope(self) -> None:
        for command in ("python3 write_it.py", "python3 -c \"import subprocess; subprocess.run(['cp', 'a', 'b'])\"", "node -e \"require('fs').writeFileSync('f','x')\"",
                        "cp a b", "mv a b", "git apply x.patch", "patch -p1 < x.patch", "dd if=a of=b", "install -m 644 a b"):
            self.assertEqual(guard.shell_write_targets(command), [], command)

    def test_scanner_terminates_on_malformed_input(self) -> None:
        for command in ("cat > ", ">", ">>", "echo '", 'echo "', "echo $(", "echo ${", "echo `", "(( a", "[[ a",
                        "cat <<", "cat <<EOF", "cat <<EOF\nbody", "\\", "echo >(", "tee", "sed -i", "2>", "&>",
                        "x" * 5000 + " > f", "(" * 400, "'" * 401):
            self.assertIsInstance(guard.shell_write_targets(command), list, command)


class DeclarationParserTests(unittest.TestCase):
    """M3: parse_declaration is replayed from the fixture the TypeScript port also replays."""

    def test_shared_cases(self) -> None:
        data = json.loads((ROOT / "tests" / "fixtures" / "declaration_cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["cases"]), 100)
        commands = [c["command"] for c in data["cases"]]
        self.assertEqual(len(commands), len(set(commands)))
        self.assertTrue(any(c["reason"] for c in data["cases"]))
        for case in data["cases"]:
            with self.subTest(case["command"]):
                self.assertEqual(guard.parse_declaration(case["command"]), case["reason"])

    def test_non_strings_are_not_declarations(self) -> None:
        for value in (None, 7, [": shoal-direct x"], b": shoal-direct x"):
            self.assertIsNone(guard.parse_declaration(value))

    def test_log_reason_is_clean_and_cut_at_200_characters(self) -> None:
        self.assertEqual(guard.log_reason("a\tb\x01c\x7fd\x85e\nf"), "abcdef")
        self.assertEqual(guard.log_reason("x" * 250), "x" * 200)
        self.assertEqual(guard.log_reason("\u6539" * 250), "\u6539" * 200)

    def test_resolve_r1(self) -> None:
        for host in ("claude", "codex", "opencode", "grok", "agy"):
            default = "strict"  # claude too since 2026-11-19 (guard-declared-direct M14); M13's advise default is superseded
            for env, want in (({}, default), ({"SHOAL_GUARD_R1": ""}, default), ({"SHOAL_GUARD_R1": "bogus"}, default),
                              ({"SHOAL_GUARD_R1": "STRICT"}, default), ({"SHOAL_GUARD_R1": "strict"}, "strict"),
                              ({"SHOAL_GUARD_R1": "declare"}, "declare"), ({"SHOAL_GUARD_R1": "advise"}, "advise"),
                              ({"SHOAL_GUARD_R1": "classified"}, "classified"), ({"SHOAL_GUARD_R1": "off"}, "off")):
                self.assertEqual(guard.resolve_r1(host, env), want, (host, env))
            # M15: `small` is claude only; elsewhere the host default
            want = "small" if host == "claude" else default
            self.assertEqual(guard.resolve_r1(host, {"SHOAL_GUARD_R1": "small"}), want, host)
        # a host that cannot gate keeps v3.1.0, whatever is asked
        for host in ("",):
            for value in ("", "declare", "strict", "advise", "bogus", "classified"):
                self.assertEqual(guard.resolve_r1(host, {"SHOAL_GUARD_R1": value}), "classified", (host, value))
            self.assertEqual(guard.resolve_r1(host, {"SHOAL_GUARD_R1": "off"}), "off")

    def test_every_english_message_has_a_zh_tw_counterpart(self) -> None:
        self.assertEqual(set(guard.MESSAGES["zh-TW"]), set(guard.MESSAGES["en"]))
        for key, text in guard.MESSAGES["zh-TW"].items():
            self.assertTrue(text.strip(), key)

    def test_messages_carry_the_three_exits(self) -> None:
        for lang in ("en", "zh-TW"):
            text = guard.MESSAGES[lang]["DECLARE"]
            for needle in ("executor", "applier", ': shoal-direct "<'):
                self.assertIn(needle, text, (lang, needle))
        self.assertIn("#direct", guard.MESSAGES["en"]["DECLARE"])
        self.assertEqual(
            guard.MESSAGES["en"]["DECLARE"],
            "Shoal dispatch guard: the main session delegates edits by default. Dispatch a write-capable role "
            '(executor or applier), or declare direct work first by running exactly : shoal-direct "<reason>" '
            "as its own shell command, or ask the user to add #direct to the prompt.")


@unittest.skipUnless(os.name == "nt", "Windows path mapping")
class WindowsPathTests(unittest.TestCase):
    def test_git_bash_paths_map_to_native_ones(self) -> None:
        temp = guard._real(tempfile.gettempdir())
        self.assertEqual(guard._real("/tmp/x"), temp + "/x")
        self.assertEqual(guard._real("/c/Users"), guard._real(r"C:\Users"))
        self.assertEqual(guard.resolve_path(r"C:\A\b", ""), "c:/a/b")
        self.assertTrue(guard.is_exempt(guard.resolve_path("/tmp/y", ""), "claude", {}, Path.home()))
        self.assertRaises(ValueError, guard._real, "a\u0000b")


class RoleTableTests(unittest.TestCase):
    def test_role_access_matches_core_and_host_bindings(self) -> None:
        expected = {}
        roles = tomllib.loads((ROOT / "core" / "roles.toml").read_text(encoding="utf-8"))["roles"]
        expected.update({name: spec["access"] for name, spec in roles.items()})
        for binding in sorted((ROOT / "hosts").glob("*/binding.toml")):
            extra = tomllib.loads(binding.read_text(encoding="utf-8")).get("extra_roles", {})
            for name, spec in extra.items():
                self.assertNotIn(name, expected, "%s redefines %s" % (binding, name))
                expected[name] = spec["access"]
        self.assertEqual(guard.ROLE_ACCESS, expected)


class RoleNameTests(unittest.TestCase):
    """K3: only a bare name or the `shoal:` prefix names a known role."""

    def test_normalize_role_uses_an_explicit_allowlist(self) -> None:
        for name, want in (("executor", "executor"), ("shoal:executor", "executor"), ("shoal:verifier", "verifier"),
                           ("x:executor", "x:executor"), ("shoal:shoal:executor", "shoal:executor"),
                           ("SHOAL:executor", "SHOAL:executor"), ("", ""), ("shoal:", "")):
            self.assertEqual(guard.normalize_role(name), want, name)
        self.assertIsNone(guard.normalize_role(None))
        self.assertIsNone(guard.normalize_role(7))

    def test_role_access_sees_through_the_shoal_namespace_only(self) -> None:
        self.assertEqual(guard.role_access("shoal:executor"), "write")
        self.assertEqual(guard.role_access("shoal:verifier"), "verify")
        for bad in ("x:executor", "shoal:shoal:executor", "SHOAL:verifier", "shoal:", None):
            self.assertIsNone(guard.role_access(bad), bad)


class SyntaxTests(unittest.TestCase):
    def test_guard_parses_as_python_39(self) -> None:
        ast.parse(GUARD.read_text(encoding="utf-8"), feature_version=(3, 9))

    def test_default_mode_table(self) -> None:
        self.assertEqual(guard.HOST_DEFAULT_MODE, {"claude": "enforce", "codex": "enforce", "grok": "enforce", "agy": "enforce"})

    def test_valid_id(self) -> None:
        self.assertTrue(guard.valid_id("ses_ab-1"))
        self.assertTrue(guard.valid_id("x" * 128))
        for bad in ("", "x" * 129, "a b", "a/b", "a:b", "..", None, 7):
            self.assertFalse(guard.valid_id(bad), bad)
        self.assertTrue(guard.valid_id("conv_1:2", composed=True))
        self.assertFalse(guard.valid_id("conv/1:2", composed=True))


class CliCase(unittest.TestCase):
    """Runs the real script with a temp HOME and XDG_STATE_HOME."""

    def setUp(self) -> None:
        self.sandbox = helper.Sandbox()
        self.addCleanup(self.sandbox.close)
        self.home = self.sandbox.home
        self.work = self.sandbox.work
        self.state = os.path.join(self.home, "xdg-state")
        self.guard_dir = os.path.join(self.state, "shoal", "guard")

    def env(self, **extra: str) -> dict:
        # The v3.1.0 tests run in `classified` mode; the declare tests pass SHOAL_GUARD_R1="declare", the strict tests "" (host default).
        env = {"HOME": self.home, "XDG_STATE_HOME": self.state, "TMPDIR": self.sandbox.tmpdir,
               "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHOAL_GUARD_R1": "classified",
               "SHOAL_GUARD_LANES": "off"}  # LaneAdapterTests switches the dispatch-lane rule on
        env.update(extra)
        return env

    def run_guard(self, host: str, payload, event: str = "", **env_extra: str) -> str:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        argv = [sys.executable, str(GUARD), "--host", host] + (["--event", event] if event else [])
        proc = subprocess.run(argv, input=raw, capture_output=True,
                              env=self.env(**env_extra), timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.decode()

    def log_records(self, name: str = "guard.jsonl") -> list:
        path = os.path.join(self.guard_dir, name)
        if not os.path.exists(path):
            return []
        return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]

    def write_turn(self, session: str, turn: str, role: str) -> None:
        turns = Path(self.guard_dir) / "turns"
        turns.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(turns, 0o700)
        (turns / (session + ".json")).write_text(json.dumps({"turn_id": turn, "role": role}), encoding="utf-8")

    def path(self, name: str) -> str:
        return os.path.join(self.work, name)


def claude_prompt(**kw):
    return {"session_id": "sess-1", "prompt_id": "p-1", "cwd": "WORK", "hook_event_name": "UserPromptSubmit",
            "prompt": "SECRET-PROMPT-TEXT please edit", "transcript_path": "/x/y.jsonl", **kw}


def claude_tool(tool, tool_input, **kw):
    return {"session_id": "sess-1", "prompt_id": "p-1", "cwd": "WORK", "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_input": tool_input, "tool_use_id": "tu-1", **kw}


def claude_start(role="shoal:executor", **kw):
    """The SubagentStart payload (tests/fixtures/claude_subagent_start_shape.json): the new subagent's id and type."""
    return {"session_id": "sess-1", "prompt_id": "p-1", "cwd": "WORK", "hook_event_name": "SubagentStart",
            "agent_id": "ag-1", "agent_type": role, "transcript_path": "/x/y.jsonl", **kw}


class SmallModeTests(CliCase):
    """M15 (`SHOAL_GUARD_R1=small`, claude only) and M16.2 (main's shell writes to text documents)."""

    def setUp(self) -> None:
        super().setUp()
        self.git("init", "-q")
        for name in ("a.py", "b.py", "notes.md", "auth_util.py", "hooks/x.py", ".claude/settings.json",
                     "config/ai/claude/settings.json", ".github/workflows/ci.yml", "db/migrations/1.sql", ".env"):
            self.make(name)
            self.git("add", "-f", name)
        self.guard_run(claude_prompt(cwd=self.work))

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", self.work, *args], check=True, capture_output=True)

    def make(self, name: str) -> None:
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        Path(self.path(name)).write_text("x = 1\n", encoding="utf-8")

    def guard_run(self, payload, **env: str) -> str:
        return self.run_guard("claude", payload, **{"SHOAL_GUARD_R1": "small", **env})

    def edit(self, name: str = "a.py", old: str = "x = 1", new: str = "x = 2", prompt_id: str = "p-1",
             env=None, **tool_input) -> str:
        payload = {"file_path": self.path(name), "old_string": old, "new_string": new, **tool_input}
        return self.guard_run(claude_tool("Edit", payload, cwd=self.work, prompt_id=prompt_id), **(env or {}))

    def bash(self, command: str, **env: str) -> str:
        return self.guard_run(claude_tool("Bash", {"command": command}, cwd=self.work), **env)

    def stop(self) -> str:
        return self.guard_run({"session_id": "sess-1", "prompt_id": "p-1", "cwd": self.work,
                               "hook_event_name": "Stop", "stop_hook_active": False})

    def test_twenty_lines_pass_and_twenty_one_are_denied(self) -> None:
        self.assertIn("deny", self.edit(new="y\n" * 21))
        self.assertIn("deny", self.edit(old="y\n" * 21, new=""))
        self.assertEqual(self.edit(new="y\n" * 20), "")
        self.assertEqual(self.log_records()[-1]["rule"], "small")

    def test_lines_accumulate_over_the_turn_and_reset_on_the_next(self) -> None:
        self.assertEqual(self.edit(new="y\n" * 12), "")
        self.assertEqual(self.edit(new="y\n" * 8), "")
        out = self.edit()
        self.assertIn("deny", out)
        self.assertIn("20 lines", out)
        self.assertIn("#direct", out)
        self.assertIn("applier", out)
        self.guard_run(claude_prompt(cwd=self.work, prompt_id="p-2", prompt="next"))
        self.assertEqual(self.edit(new="y\n" * 20, prompt_id="p-2"), "")

    def test_a_second_file_is_denied_until_the_next_turn(self) -> None:
        self.assertEqual(self.edit(), "")
        self.assertIn("one file", self.edit("b.py"))
        self.assertEqual(self.edit(), "")
        self.assertEqual(self.edit("notes.md", new="y\n" * 50), "")  # text documents stay outside the budget
        self.guard_run(claude_prompt(cwd=self.work, prompt_id="p-2", prompt="next"))
        self.assertEqual(self.edit("b.py", prompt_id="p-2"), "")

    def test_only_a_plain_edit_of_a_tracked_file_qualifies(self) -> None:
        self.make("new.py")
        self.assertIn("tracked", self.edit("new.py"))
        self.assertIn("tracked", self.edit("missing.py"))
        self.assertIn("replace_all", self.edit(replace_all=True))
        self.assertIn("deny", self.edit(old=None))
        for tool in ("Write", "MultiEdit", "NotebookEdit"):
            payload = claude_tool(tool, {"file_path": self.path("a.py"), "content": "y"}, cwd=self.work)
            self.assertIn("deny", self.guard_run(payload), tool)
        self.assertIn("deny", self.bash("echo x > a.py"))

    def test_git_environment_does_not_change_the_answer(self) -> None:
        other = self.sandbox.tmpdir
        self.assertEqual(self.edit(env={"GIT_DIR": other, "GIT_INDEX_FILE": os.path.join(other, "i")}), "")

    def test_sensitive_files_are_denied_also_through_a_symlink(self) -> None:
        for name in ("auth_util.py", "hooks/x.py", ".claude/settings.json", "config/ai/claude/settings.json",
                     ".github/workflows/ci.yml", "db/migrations/1.sql", ".env"):
            self.assertIn("sensitive", self.edit(name), name)
        os.symlink(self.path("hooks/x.py"), self.path("plain.py"))
        self.assertIn("sensitive", self.edit("plain.py"))
        os.symlink(self.path("a.py"), self.path("secret_link.py"))
        self.assertIn("sensitive", self.edit("secret_link.py"))

    def test_sensitive_is_judged_inside_the_repository_and_by_word(self) -> None:
        blocked = ("auth_service.ts", "userAuth.ts", "OAuthClient.py", "tokens.py", "hooks/x.sh",
                   "config/ai/claude/mcp.json", "config/ai/x.toml", ".claude.json")
        allowed = ("author.py", "tokenizer.py", "config/ai/notes.py")
        for name in blocked + allowed:
            self.make(name)
            self.git("add", "-f", name)
        for name in blocked:
            self.assertIn("sensitive", self.edit(name), name)
        for index, name in enumerate(allowed):
            turn = "p-%d" % (index + 2)
            self.guard_run(claude_prompt(cwd=self.work, prompt_id=turn, prompt="next"))
            self.assertEqual(self.edit(name, prompt_id=turn), "", name)

    def test_directories_above_the_repository_do_not_count(self) -> None:
        for index, (repo, expected) in enumerate(((".claude/worktrees/x", ""), ("auth/hooks/y", ""),
                                                  ("secrets/z", "sensitive"), (".ssh/w", "sensitive"))):
            self.make(repo + "/src/a.py")
            subprocess.run(["git", "-C", self.path(repo), "init", "-q"], check=True, capture_output=True)
            subprocess.run(["git", "-C", self.path(repo), "add", "-f", "src/a.py"], check=True, capture_output=True)
            turn = "p-%d" % (index + 2)
            self.guard_run(claude_prompt(cwd=self.work, prompt_id=turn, prompt="next"))
            out = self.edit(repo + "/src/a.py", prompt_id=turn)
            self.assertIn(expected, out, repo)
            self.assertEqual(out == "", expected == "", repo)

    def test_a_small_edit_is_a_change_until_it_is_checked(self) -> None:
        self.assertEqual(self.edit(), "")
        self.assertIn("block", self.stop())
        self.guard_run(claude_prompt(cwd=self.work, prompt_id="p-1", prompt="again"))
        self.assertEqual(self.edit(), "")
        self.assertEqual(self.bash("python3 a.py"), "")
        self.assertEqual(self.stop(), "")

    def test_the_default_and_other_hosts_stay_strict(self) -> None:
        self.assertIn("deny", self.edit(env={"SHOAL_GUARD_R1": ""}))
        payload = {"session_id": "s2", "turn_id": "t1", "cwd": self.work, "hook_event_name": "PreToolUse",
                   "tool_name": "apply_patch",
                   "tool_input": {"command": "*** Begin Patch\n*** Update File: a.py\n+y\n*** End Patch\n"}}
        self.assertIn("deny", self.run_guard("codex", payload, SHOAL_GUARD_R1="small"))

    def test_main_shell_writes_to_text_documents_are_allowed(self) -> None:
        py = "python3 - <<'EOF'\np = 'notes.md'\ns = open(p).read()\nopen(p, 'w').write(s)\nEOF"
        for mode in ("", "small", "declare", "classified"):
            for command in (py, "echo x >> notes.md", "echo x | tee notes.md /tmp/x.py"):
                self.assertEqual(self.bash(command, SHOAL_GUARD_R1=mode), "", (mode, command))
                self.assertEqual(self.log_records()[-1]["rule"], "text", (mode, command))
        self.assertEqual(self.stop(), "")  # not a change
        os.symlink(self.path("a.py"), self.path("link.md"))
        for command in ("echo x | tee notes.md b.py", "echo x > link.md", "echo x > $OUT.md",
                        py.replace("s = open", "p = sys.argv[1]\ns = open")):
            self.assertIn("deny", self.bash(command), command)

    def test_a_verify_role_may_not_write_repo_text_documents(self) -> None:
        payload = claude_tool("Bash", {"command": "echo x > notes.md"}, cwd=self.work, agent_id="ag-1",
                              agent_type="shoal:verifier")
        self.assertIn("deny", self.guard_run(payload))


class LogAttributionTests(CliCase):
    """guard.jsonl says which agent and which session/turn made the call (short hashes, never raw ids)."""

    HEX8 = r"^[0-9a-f]{8}$"

    def test_claude_subagent_e1_deny_logs_agent_type_and_short_hashes(self) -> None:
        payload = claude_tool("Edit", {"file_path": self.path("a.py")}, cwd=self.work, agent_id="ag-9",
                              agent_type="general-purpose")
        out = self.run_guard("claude", payload, SHOAL_GUARD="enforce", SHOAL_GUARD_SUBAGENT_WRITE="on")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        record = self.log_records()[-1]
        self.assertEqual((record["rule"], record["agent_type"], record["agent_id"]), ("E1", "general-purpose", "ag-9"))
        self.assertRegex(record["session"], self.HEX8)
        self.assertRegex(record["turn"], self.HEX8)
        self.assertNotIn("sess-1", json.dumps(record))
        self.assertNotIn("p-1", json.dumps(record))
        self.run_guard("claude", payload, SHOAL_GUARD="enforce", SHOAL_GUARD_SUBAGENT_WRITE="on")
        first, second = self.log_records()[-2:]
        self.assertEqual((first["session"], first["turn"]), (second["session"], second["turn"]))  # stable

    def test_shadow_would_deny_keeps_the_fields(self) -> None:
        payload = claude_tool("Edit", {"file_path": self.path("a.py")}, cwd=self.work, agent_id="ag-9",
                              agent_type="shoal:scout")
        self.run_guard("claude", payload, SHOAL_GUARD="shadow", SHOAL_GUARD_SUBAGENT_WRITE="on")
        record = self.log_records()[-1]
        self.assertEqual((record["decision"], record["agent_type"]), ("would_deny", "shoal:scout"))

    def test_main_session_event_has_no_agent_fields(self) -> None:
        self.run_guard("claude", claude_tool("Edit", {"file_path": self.path("a.py")}, cwd=self.work),
                       SHOAL_GUARD="enforce")
        record = self.log_records()[-1]
        self.assertNotIn("agent_type", record)
        self.assertNotIn("agent_id", record)
        self.assertRegex(record["session"], self.HEX8)


class ClaudeAdapterTests(CliCase):
    def test_normalizes_main_edit_and_dispatch(self) -> None:
        event = guard.adapt_claude(claude_tool("MultiEdit", {"file_path": "/r/a.py", "edits": []}))
        self.assertEqual((event["kind"], event["tool_kind"], event["paths"], event["is_subagent"]),
                         ("tool", "edit", ["/r/a.py"], False))
        self.assertEqual((event["session_id"], event["turn_id"]), ("sess-1", "p-1"))
        notebook = guard.adapt_claude(claude_tool("NotebookEdit", {"notebook_path": "/r/n.ipynb"}))
        self.assertEqual(notebook["paths"], ["/r/n.ipynb"])
        for tool in ("Edit", "Write"):
            self.assertEqual(guard.adapt_claude(claude_tool(tool, {"file_path": "/r/a"}))["tool_kind"], "edit")
        agent = guard.adapt_claude(claude_tool("Agent", {"subagent_type": "executor", "prompt": "x"}))
        self.assertEqual((agent["tool_kind"], agent["dispatched_role"]), ("dispatch", "executor"))
        workflow = guard.adapt_claude(claude_tool("Workflow", {"script": "x"}))
        self.assertEqual((workflow["tool_kind"], workflow["dispatched_role"]), ("dispatch", None))
        shell = guard.adapt_claude(claude_tool("Bash", {"command": "ls"}))
        self.assertEqual((shell["tool_kind"], shell["command"]), ("shell", "ls"))
        background = guard.adapt_claude(claude_tool("Bash", {"command": "ls > f", "run_in_background": True}))
        self.assertEqual((background["tool_kind"], background["command"]), ("background_shell", None))
        self.assertIsNone(guard.adapt_claude(claude_tool("Bash", {"command": 7}))["command"])

    def test_recorded_subagent_start_shape_is_accepted(self) -> None:
        shape = json.loads((ROOT / "tests" / "fixtures" / "claude_subagent_start_shape.json").read_text(encoding="utf-8"))
        make = {"str": "synthetic"}
        for agent_type in shape["agent_types"]:
            payload = {key: make[kind] for key, kind in shape["keys"].items()}
            payload["hook_event_name"] = shape["hook_event_name"]
            payload["agent_type"] = agent_type
            with self.subTest(agent_type):
                event = guard.adapt_claude(payload)
                # the payload's agent_id names the NEW subagent: the event is the main session's, not a subagent call
                self.assertEqual((event["kind"], event["is_subagent"], event["tool_kind"]), ("subagent_start", False, None))
                self.assertEqual((event["session_id"], event["turn_id"], event["role"]), ("synthetic", "synthetic", agent_type))
        self.assertEqual(guard.adapt_claude({"hook_event_name": "SubagentStart"})["role"], None)

    def test_malformed_subagent_start_payloads_fail_open(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        for payload in ({"hook_event_name": "SubagentStart"}, claude_start(7), claude_start(None), claude_start(session_id=None),
                        claude_start(session_id="bad id/x"), claude_start(prompt_id=["x"]),
                        {"hook_event_name": "SubagentStart", "agent_type": "shoal:executor", "session_id": {}}):
            self.assertEqual(self.run_guard("claude", payload), "", payload)
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertEqual((state["dispatched"], state["pending"]), (False, 0))

    def test_subagent_identified_by_agent_id(self) -> None:
        event = guard.adapt_claude(claude_tool("Edit", {"file_path": "/r/a"}, agent_id="ag-1", agent_type="verifier"))
        self.assertTrue(event["is_subagent"])
        self.assertEqual(event["role"], "verifier")

    def test_grok_camel_case_payload_is_noop(self) -> None:
        payload = {"hookEventName": "pre_tool_use", "sessionId": "s", "promptId": "p", "toolName": "search_replace",
                   "toolInput": {"file_path": "/r/a"}, "session_id": "s", "prompt_id": "p"}
        self.assertIsNone(guard.adapt_claude(payload))
        for index in range(3):
            self.assertEqual(self.run_guard("claude", {**payload, "toolInput": {"file_path": self.path("f%d" % index)}}), "")
        self.assertFalse(os.path.exists(self.guard_dir))

    def test_other_events_are_noop(self) -> None:
        for name in ("SessionStart", "SubagentStop", "PostToolUse", "Notification"):
            self.assertIsNone(guard.adapt_claude({"hook_event_name": name, "session_id": "s"}), name)

    def test_end_to_end_enforce_then_dispatch_unlocks(self) -> None:
        cwd = self.work
        self.run_guard("claude", claude_prompt(cwd=cwd))
        self.write_turn("sess-1", "p-1", "judgment")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=cwd))
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(set(body), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual((body["hookEventName"], body["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("classified as implementation work", body["permissionDecisionReason"])
        self.assertIn("#direct", body["permissionDecisionReason"])
        self.assertEqual(self.run_guard("claude", claude_tool("Agent", {"subagent_type": "scout"}, cwd=cwd)), "")
        self.assertIn("deny", self.run_guard("claude", claude_tool("Write", {"file_path": "a.py"}, cwd=cwd)))
        for role in ("watcher", "researcher"):
            self.assertEqual(self.run_guard("claude", claude_tool("Agent", {"subagent_type": role}, cwd=cwd)), "")
        self.assertIn("deny", self.run_guard("claude", claude_tool("Write", {"file_path": "a.py"}, cwd=cwd)))
        self.assertEqual(self.run_guard("claude", claude_tool("Agent", {"subagent_type": "executor"}, cwd=cwd)), "")
        self.assertIn("deny", self.run_guard("claude", claude_tool("Write", {"file_path": "a.py"}, cwd=cwd)))  # not started
        self.assertEqual(self.run_guard("claude", claude_start("scout", cwd=cwd)), "")
        self.assertIn("deny", self.run_guard("claude", claude_tool("Write", {"file_path": "a.py"}, cwd=cwd)))
        self.assertEqual(self.run_guard("claude", claude_start("shoal:executor", cwd=cwd)), "")
        self.assertEqual(self.run_guard("claude", claude_tool("Write", {"file_path": "a.py"}, cwd=cwd)), "")
        decisions = [(r.get("decision"), r.get("rule")) for r in self.log_records()]
        self.assertEqual(decisions, [("state", None), ("deny", "R1"), ("allow", "dispatch"), ("deny", "R1"),
                                     ("allow", "dispatch"), ("allow", "dispatch"), ("deny", "R1"),
                                     ("allow", "dispatch_pending"), ("deny", "R1"), ("deny", "R1"),
                                     ("state", "dispatch_started"), ("allow", "dispatched")])

    def test_r1_stays_advise_on_codex_and_never_prints_a_deny(self) -> None:
        payload = {"session_id": "sess-1", "turn_id": "t-1", "cwd": self.work, "hook_event_name": "UserPromptSubmit"}
        self.run_guard("codex", payload)
        self.write_turn("sess-1", "t-1", "judgment")
        edit = {"session_id": "sess-1", "turn_id": "t-1", "cwd": self.work, "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch", "tool_input": {"command": "*** Update File: a.py\n"}}
        out = self.run_guard("codex", edit)
        self.assertIn("additionalContext", out)
        self.assertNotIn("permissionDecision", out)
        self.assertEqual(self.log_records()[-1]["decision"], "advise")

    def test_prompt_direct_marker_releases_r1_for_that_turn_only(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt="please #direct fix it"))
        self.write_turn("sess-1", "p-1", "mechanical")
        self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)), "")
        self.assertEqual(self.log_records()[-1]["rule"], "direct")
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertIs(state["direct"], True)
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt_id="p-2", prompt="next one"))
        self.write_turn("sess-1", "p-2", "mechanical")
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertIs(state["direct"], False)
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id="p-2"))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_direct_token_must_stand_alone(self) -> None:
        def flag(prompt):
            return guard.adapt_claude(claude_prompt(prompt=prompt))["direct"]

        for text in ("#direct", "do it #direct", "#direct do it", "fix it, #direct.", "請 #direct 修",
                     "line one\n#direct", "請直接改 #direct。"):
            self.assertTrue(flag(text), text)
        for text in ("#directory", "x#direct", "##direct", "#direct-ly", "#direct_mode", "#directs", "# direct",
                     "direct", "#Direct", "", None, 7, "(#direct)", "修好#direct吧", "`#direct`",
                     "see docs/x#direct for details"):
            self.assertFalse(flag(text), text)
        self.assertFalse(guard.adapt_claude(claude_prompt())["direct"])  # no token in the default prompt

    def test_direct_token_vectors(self) -> None:
        """tests/fixtures/direct_token_vectors.json is shared with the TypeScript mirror."""
        vectors = json.loads((ROOT / "tests" / "fixtures" / "direct_token_vectors.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(vectors["vectors"]), 30)
        for vector in vectors["vectors"]:
            self.assertIs(guard.has_direct_token(vector["prompt"]), vector["direct"], vector["name"])
            self.assertIs(
                guard.adapt_claude(claude_prompt(prompt=vector["prompt"]))["direct"], vector["direct"], vector["name"]
            )

    def test_fast_switch_vectors(self) -> None:
        """tests/fixtures/fast_switch_vectors.json is shared with the TypeScript mirror (raw prompt -> on/off/none)."""
        doc = json.loads((ROOT / "tests" / "fixtures" / "fast_switch_vectors.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(doc["vectors"]), 30)
        codex = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t"}
        grok = {"hookEventName": "user_prompt_submit", "sessionId": "s", "promptId": "p"}
        for vector in doc["vectors"]:
            want = None if vector["fast"] == "none" else vector["fast"]
            prompt = vector["prompt"]
            self.assertEqual(guard.fast_switch(prompt), want, vector["name"])
            self.assertEqual(guard.adapt_claude(claude_prompt(prompt=prompt))["fast"], want, vector["name"])
            self.assertEqual(guard.adapt_codex({**codex, "prompt": prompt})["fast"], want, vector["name"])
            self.assertEqual(guard.adapt_grok({**grok, "prompt": prompt})["fast"], want, vector["name"])
        self.assertIsNone(guard.fast_switch(None))
        self.assertIsNone(guard.fast_switch(7))

    def test_fast_flag_from_raw_prompt_end_to_end(self) -> None:
        """Each host: a raw prompt payload -> adapter -> state file's fast flag (set by #fast, cleared by #strict)."""
        hosts = (
            ("claude", "sess-1", lambda text, n: claude_prompt(cwd=self.work, prompt_id="p-%d" % n, prompt=text)),
            ("codex", "019f-s", lambda text, n: CodexAdapterTests.prompt(cwd=self.work, turn_id="t-%d" % n, prompt=text)),
            ("grok", "gs-main", lambda text, n: {"hookEventName": "user_prompt_submit", "sessionId": "gs-main",
                                                 "cwd": self.work, "promptId": "gp-%d" % n, "prompt": text}),
        )
        for host, session, make in hosts:
            state_file = Path(self.guard_dir, "state", session + ".json")

            def fast() -> bool:
                return json.loads(state_file.read_text(encoding="utf-8")).get("fast") is True

            with self.subTest(host):
                self.run_guard(host, make("what does `#fast` do?", 1))
                self.assertFalse(fast())
                self.run_guard(host, make("go #fast, please", 2))
                self.assertTrue(fast())
                self.run_guard(host, make("carry on", 3))
                self.assertTrue(fast())
                self.run_guard(host, make("#fast and #strict", 4))
                self.assertFalse(fast())

    def test_quoted_direct_does_not_release_r1(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt="why does `#direct` exist?"))
        self.write_turn("sess-1", "p-1", "judgment")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_direct_flag_is_recorded_but_the_prompt_text_never_is(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt="#direct SECRET-DIRECT-PROMPT"))
        blob = ""
        for dirpath, _, names in os.walk(self.guard_dir):
            for name in names:
                blob += Path(dirpath, name).read_text(encoding="utf-8")
        self.assertNotIn("SECRET-DIRECT-PROMPT", blob)
        self.assertIn('"direct": true', blob)

    def test_direct_marker_comes_from_claude_codex_and_grok_prompts(self) -> None:
        codex = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t"}
        self.assertTrue(guard.adapt_codex({**codex, "prompt": "do it #direct"})["direct"])
        self.assertFalse(guard.adapt_codex({**codex, "prompt": "do it `#direct`"})["direct"])
        self.assertFalse(guard.adapt_codex(codex)["direct"])
        grok = {"hookEventName": "user_prompt_submit", "sessionId": "s", "promptId": "p"}
        self.assertTrue(guard.adapt_grok({**grok, "prompt": "#direct"})["direct"])
        self.assertFalse(guard.adapt_grok({**grok, "prompt": "do it `#direct`"})["direct"])
        self.assertFalse(guard.adapt_grok(grok)["direct"])

    def test_direct_env_suppresses_advise(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_DIRECT="1")
        self.write_turn("sess-1", "p-1", "judgment")
        for name in ("a", "b", "c"):
            out = self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work), SHOAL_GUARD_DIRECT="1")
            self.assertEqual(out, "")
        self.assertEqual([(r["decision"], r["rule"]) for r in self.log_records()[1:]], [("allow", "direct")] * 3)

    def test_advise_once_per_turn_and_rearms_on_new_turn(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        for name in ("a", "b"):
            self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work)), "")
        first = self.run_guard("claude", claude_tool("Edit", {"file_path": "c"}, cwd=self.work))
        self.assertIn("additionalContext", first)
        for name in ("d", "e"):
            self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work)), "")
        advised = [r for r in self.log_records() if r["decision"] == "advise"]
        self.assertEqual(len(advised), 3)  # R2 fires on every new file past the limit; only the first one prints
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertTrue(state["advised"])
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt_id="p-2"))
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertFalse(state["advised"])
        for name in ("a", "b"):
            self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work, prompt_id="p-2")), "")
        again = self.run_guard("claude", claude_tool("Edit", {"file_path": "c"}, cwd=self.work, prompt_id="p-2"))
        self.assertIn("additionalContext", again)

    def test_zh_tw_message(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_LANG="zh-TW")
        for name in ("a", "b"):
            self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work), SHOAL_GUARD_LANG="zh-TW")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "c"}, cwd=self.work), SHOAL_GUARD_LANG="zh-TW")
        reason = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("提醒", reason)
        self.assertIn("3 個檔案", reason)
        self.assertIn("applier", reason)

    def test_zh_tw_deny_messages(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_LANG="zh-TW")
        self.write_turn("sess-1", "p-1", "mechanical")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work), SHOAL_GUARD_LANG="zh-TW")
        self.assertIn("已被分類為實作工作", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])
        out = self.run_guard("claude", claude_tool("Bash", {"command": "sleep 9", "run_in_background": True}, cwd=self.work),
                             SHOAL_GUARD_LANG="zh-TW")
        self.assertIn("watcher", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("背景 shell", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_r2_message_counts_files(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        for name in ("a", "b"):
            self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work)), "")
        reason = json.loads(self.run_guard("claude", claude_tool("Edit", {"file_path": "c"}, cwd=self.work)))[
            "hookSpecificOutput"]["additionalContext"]
        self.assertIn("edited 3 files", reason)

    def test_shadow_outputs_nothing_and_logs_would_deny(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD="shadow")
        self.write_turn("sess-1", "p-1", "judgment")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work), SHOAL_GUARD="shadow")
        self.assertEqual(out, "")
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("would_deny", "R1"))
        out = self.run_guard("claude", claude_tool("Bash", {"command": "x", "run_in_background": True}, cwd=self.work),
                             SHOAL_GUARD="shadow")
        self.assertEqual(out, "")
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("would_deny", "G4"))

    def test_g5_shell_write_is_denied_like_r1(self) -> None:
        heredoc = "cat > src/a.py <<'EOF'\nx\nEOF"
        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.write_turn("sess-1", "p-1", "judgment")
        out = self.run_guard("claude", claude_tool("Bash", {"command": heredoc}, cwd=self.work))
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(body["permissionDecision"], "deny")
        self.assertIn("#direct", body["permissionDecisionReason"])
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("deny", "R1"))
        before = len(self.log_records())
        self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": "pytest -q 2>&1 | tail -5"}, cwd=self.work)), "")
        self.assertEqual(len(self.log_records()), before)
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt="#direct write it"))
        self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": heredoc}, cwd=self.work)), "")
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("allow", "direct"))

    def test_g5_shadow_logs_would_deny_and_prints_nothing(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD="shadow")
        self.write_turn("sess-1", "p-1", "mechanical")
        out = self.run_guard("claude", claude_tool("Bash", {"command": "echo x > out.py"}, cwd=self.work), SHOAL_GUARD="shadow")
        self.assertEqual(out, "")
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("would_deny", "R1"))

    def test_g5_background_write_is_one_g4_deny(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.write_turn("sess-1", "p-1", "judgment")
        payload = claude_tool("Bash", {"command": "cat > f <<EOF\nx\nEOF", "run_in_background": True}, cwd=self.work)
        out = self.run_guard("claude", payload)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("watcher", out)
        self.assertEqual([r["rule"] for r in self.log_records() if r.get("decision") == "deny"], ["G4"])

    def test_g5_leaves_other_hosts_and_subagents_alone(self) -> None:
        self.write_turn("sess-1", "p-1", "judgment")
        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": "echo x > out.py"}, cwd=self.work,
                                                              agent_id="a1", agent_type="executor")), "")
        codex = {"session_id": "sess-1", "turn_id": "p-1", "cwd": self.work, "hook_event_name": "PreToolUse",
                 "tool_name": "Bash", "tool_input": {"command": "echo x > out.py"}}
        self.assertEqual(self.run_guard("codex", codex), "")

    def test_g5_an_allowed_shell_write_does_not_count_toward_r2(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        for name in ("x1", "x2", "x3"):
            self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": "echo 1 > " + name}, cwd=self.work)), "")
        for name in ("a", "b"):
            self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": name}, cwd=self.work)), "")
        self.assertIn("edited 3 files", self.run_guard("claude", claude_tool("Edit", {"file_path": "c"}, cwd=self.work)))

    def test_subagent_leaf_and_verify_edit(self) -> None:
        out = self.run_guard("claude", claude_tool("Agent", {"subagent_type": "scout"}, agent_id="a1", agent_type="applier"))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        out = self.run_guard("claude", claude_tool("MultiEdit", {"file_path": self.path("a")}, agent_id="a1", agent_type="verifier"))
        self.assertIn("deny", out)
        self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": self.path("a")}, agent_id="a1", agent_type="executor")), "")
        self.assertEqual([r["rule"] for r in self.log_records()], ["LEAF", "VERIFY_EDIT"])

    def test_dispatch_matrix_by_caller_role(self) -> None:
        """multi-layer-dispatch R1: the caller's agent_type decides which subagent_type an Agent call may name."""
        cases = [
            ("shoal:executor", "shoal:executor", True), ("executor", "applier", True), ("executor", "neon", True),
            ("executor", "plan-critic", False), ("executor", "security-executor", False),
            ("verifier", "executor", False), ("verifier", "watcher", True), ("verifier", "scout", True),
            ("researcher", "researcher", True), ("researcher", "executor", False),
            ("scout", "scout", False), ("applier", "executor", False), ("plan-critic", "scout", False),
            ("security-reviewer", "scout", False), ("watcher", "scout", False), ("neon", "scout", False),
        ]
        for caller, target, allowed in cases:
            with self.subTest(caller=caller, target=target):
                out = self.run_guard("claude", claude_tool("Agent", {"subagent_type": target}, agent_id="a1", agent_type=caller))
                if allowed:
                    self.assertEqual(out, "")
                else:
                    self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        out = self.run_guard("claude", claude_tool("Agent", {"subagent_type": "scout"}, agent_id="a1", agent_type="executor"))
        self.assertEqual(out, "")
        out = self.run_guard("claude", claude_tool("Workflow", {"script": "x"}, agent_id="a1", agent_type="executor"))
        self.assertIn("deny", out)

    def test_missing_ids_record_skip_reason(self) -> None:
        payload = claude_tool("Edit", {"file_path": "a"}, cwd=self.work)
        del payload["session_id"]
        self.assertEqual(self.run_guard("claude", payload), "")
        bad = claude_tool("Edit", {"file_path": "a"}, cwd=self.work, session_id="../../etc")
        self.assertEqual(self.run_guard("claude", bad), "")
        self.assertEqual([r["skip_reason"] for r in self.log_records()], ["missing_id", "invalid_id"])

    def test_prompt_id_is_optional_for_claude_tools_and_prompts(self) -> None:
        """M1: after `/login` both UserPromptSubmit and PreToolUse arrive without prompt_id."""
        def no_id(payload):
            del payload["prompt_id"]
            return payload

        def edit(name):
            return no_id(claude_tool("Edit", {"file_path": self.path(name)}, cwd=self.work))

        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.run_guard("claude", edit("a"))
        self.run_guard("claude", edit("b"))
        agent = claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work)
        self.assertEqual(self.run_guard("claude", agent), "")
        self.assertEqual(self.run_guard("claude", no_id(claude_prompt(cwd=self.work))), "")
        self.assertIn("edited 3 files", self.run_guard("claude", edit("c")))
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertEqual(state["turn_id"], "p-1")
        self.assertFalse(state["dispatched"])
        self.assertEqual(len(state["edited"]), 3)

    def test_prompt_without_id_and_no_state_writes_nothing(self) -> None:
        payload = claude_prompt(cwd=self.work)
        del payload["prompt_id"]
        self.assertEqual(self.run_guard("claude", payload), "")
        self.assertFalse(os.path.exists(os.path.join(self.guard_dir, "state", "sess-1.json")))
        self.assertEqual([r["skip_reason"] for r in self.log_records()], ["missing_id"])

    def test_log_and_state_never_contain_prompt_or_tool_input(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        secret_input = {"file_path": self.path("deep/name.py"), "new_string": "SECRET-TOOL-BODY", "content": "SECRET-TOOL-BODY"}
        self.run_guard("claude", claude_tool("Write", secret_input, cwd=self.work))
        blob = ""
        for dirpath, _, names in os.walk(self.guard_dir):
            for name in names:
                blob += Path(dirpath, name).read_text(encoding="utf-8")
        self.assertNotIn("SECRET-PROMPT-TEXT", blob)
        self.assertNotIn("SECRET-TOOL-BODY", blob)
        self.assertNotIn("transcript", blob)
        self.assertIn('"file":"name.py"', blob)


class AdviseCliTests(CliCase):
    """`advise` (the claude default, guard-declared-direct M8): an undeclared main edit goes through with one reminder per turn."""

    def run_advise(self, payload, **env) -> str:
        return self.run_guard("claude", payload, **{"SHOAL_GUARD_R1": "advise", **env})

    def edit(self, name="a.py", **env) -> str:
        return self.run_advise(claude_tool("Edit", {"file_path": name}, cwd=self.work), **env)

    def test_claude_unset_is_no_longer_advise(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_R1="")
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work), SHOAL_GUARD_R1="")
        self.assertIn("deny", out)
        self.assertNotEqual(self.log_records()[-1]["rule"], "undeclared")

    def test_undeclared_edit_is_advised_once_per_turn(self) -> None:
        self.run_advise(claude_prompt(cwd=self.work))
        first = json.loads(self.edit("a.py"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("shoal-direct", first)
        self.assertEqual(self.edit("b.py"), "")
        self.assertEqual([(r["decision"], r["rule"]) for r in self.log_records() if r.get("tool") == "Edit"],
                         [("advise", "undeclared")] * 2)

    def test_zh_tw_reminder(self) -> None:
        self.run_advise(claude_prompt(cwd=self.work))
        out = self.edit("a.py", SHOAL_GUARD_LANG="zh-TW")
        self.assertIn("未宣告", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_declared_direct_and_dispatched_keep_their_rules(self) -> None:
        self.run_advise(claude_prompt(cwd=self.work))
        self.run_advise(claude_tool("Bash", {"command": ': shoal-direct "typo"'}, cwd=self.work))
        self.assertEqual(self.edit("a.py"), "")
        self.assertEqual(self.log_records()[-1]["rule"], "declared")
        self.run_advise(claude_prompt(cwd=self.work, prompt_id="p-2", prompt="x #direct"))
        self.assertEqual(self.run_advise(claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id="p-2")), "")
        self.assertEqual(self.log_records()[-1]["rule"], "direct")
        self.run_advise(claude_prompt(cwd=self.work, prompt_id="p-3"))
        self.run_advise(claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work, prompt_id="p-3"))
        self.run_advise(claude_start("shoal:executor", cwd=self.work, prompt_id="p-3"))
        self.assertEqual(self.run_advise(claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id="p-3")), "")
        self.assertEqual(self.log_records()[-1]["rule"], "dispatched")

    def test_undeclared_edit_is_not_a_stop_change(self) -> None:
        self.run_advise(claude_prompt(cwd=self.work))
        self.edit("a.py")
        stop = {"session_id": "sess-1", "prompt_id": "p-1", "cwd": self.work, "hook_event_name": "Stop",
                "stop_hook_active": False, "permission_mode": "default"}
        self.assertEqual(self.run_advise(stop), "")

    def test_shell_write_is_not_judged(self) -> None:
        self.run_advise(claude_prompt(cwd=self.work))
        self.assertEqual(self.run_advise(claude_tool("Bash", {"command": "echo x > a.py"}, cwd=self.work)), "")


class DeclareCliTests(CliCase):
    """`declare` mode through the real script (SHOAL_GUARD_R1=declare; no classification file anywhere)."""

    def guard_run(self, payload) -> str:
        return self.run_guard("claude", payload, SHOAL_GUARD_R1="declare")

    def edit(self, name="a.py", **kw) -> str:
        return self.guard_run(claude_tool("Edit", {"file_path": name}, cwd=self.work, **kw))

    def bash(self, command, **kw) -> str:
        return self.guard_run(claude_tool("Bash", {"command": command}, cwd=self.work, **kw))

    def start(self, **kw) -> None:
        self.guard_run(claude_prompt(cwd=self.work, **kw))

    def test_undeclared_edit_and_shell_write_are_denied_with_the_three_exits(self) -> None:
        self.start()
        for out in (self.edit(), self.bash("cat > a.py <<'EOF'\nx\nEOF")):
            body = json.loads(out)["hookSpecificOutput"]
            self.assertEqual((body["hookEventName"], body["permissionDecision"]), ("PreToolUse", "deny"))
            self.assertEqual(body["permissionDecisionReason"], guard.MESSAGES["en"]["DECLARE"])
        self.assertFalse(os.path.exists(os.path.join(self.guard_dir, "turns")) and
                         os.listdir(os.path.join(self.guard_dir, "turns")))

    def test_declaration_releases_edits_and_shell_writes_for_that_turn_only(self) -> None:
        self.start()
        self.assertIn("deny", self.edit())
        self.assertEqual(self.bash('  : shoal-direct "fix a typo"  '), "")
        self.assertEqual(self.edit(), "")
        self.assertEqual(self.bash("echo x > a.py"), "")
        self.guard_run(claude_prompt(cwd=self.work, prompt_id="p-2", prompt="next"))
        self.assertIn("deny", self.edit(prompt_id="p-2"))
        self.assertIn("deny", self.bash("echo x > a.py", prompt_id="p-2"))
        records = self.log_records()
        declared = [r for r in records if r.get("rule") == "declare"]
        self.assertEqual(len(declared), 1)
        self.assertEqual((declared[0]["decision"], declared[0]["reason"], declared[0]["tool"]), ("state", "fix a typo", "Bash"))

    def test_declaration_reason_is_logged_not_stored_in_state(self) -> None:
        self.start()
        self.bash(': shoal-direct "SECRET-REASON ' + "x" * 300 + '"')
        state = Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8")
        self.assertNotIn("SECRET-REASON", state)
        self.assertIn('"declared": true', state)
        logged = [r for r in self.log_records() if r.get("rule") == "declare"][0]["reason"]
        self.assertEqual(len(logged), 200)
        self.assertTrue(logged.startswith("SECRET-REASON"))

    def test_chained_or_malformed_declarations_are_not_declarations(self) -> None:
        self.start()
        for command in (': shoal-direct "x"; rm -rf foo', 'ls; : shoal-direct "x"', ': shoal-direct ""',
                        ': shoal-direct "x" && ls', ': shoal-direct "x"\nls'):
            self.assertEqual(self.bash(command), "", command)
        self.assertIn("deny", self.edit())
        self.assertEqual([r for r in self.log_records() if r.get("rule") == "declare"], [])
        self.assertIn("deny", self.bash(': shoal-direct "x" > a.py'))

    def test_compound_declaration_deny_says_to_send_it_alone(self) -> None:
        self.start()
        for command in (': shoal-direct "x"; sed -i s/a/b/ a.py', 'sed -i s/a/b/ a.py && : shoal-direct "x"',
                        ': shoal-direct "x" > a.py'):
            reason = json.loads(self.bash(command))["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertEqual(reason, guard.MESSAGES["en"]["DECLARE_COMBINED"], command)
        self.assertIn("own shell call", guard.MESSAGES["en"]["DECLARE_COMBINED"])
        self.assertNotEqual(guard.MESSAGES["en"]["DECLARE_COMBINED"], guard.MESSAGES["en"]["DECLARE"])
        # a write that never mentions a declaration keeps the generic text
        reason = json.loads(self.bash("sed -i s/a/b/ a.py"))["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(reason, guard.MESSAGES["en"]["DECLARE"])
        # the standalone declaration still works and the message exists in zh-TW
        self.assertEqual(self.bash(': shoal-direct "x"'), "")
        self.assertIn("shoal-direct", guard.MESSAGES["zh-TW"]["DECLARE_COMBINED"])

    def test_subagent_declaration_is_ignored(self) -> None:
        self.start()
        self.assertEqual(self.bash(': shoal-direct "x"', agent_id="ag-1", agent_type="executor"), "")
        self.assertIn("deny", self.edit())
        self.assertEqual(self.edit("b.py", agent_id="ag-1", agent_type="executor"), "")

    def test_declaration_does_not_unlock_the_background_shell_rule(self) -> None:
        self.start()
        self.bash(': shoal-direct "x"')
        out = self.guard_run(claude_tool("Bash", {"command": "sleep 1", "run_in_background": True}, cwd=self.work))
        self.assertIn(guard.MESSAGES["en"]["G4"], out)

    def test_dispatch_direct_and_parent_local_release_without_a_declaration(self) -> None:
        self.start(prompt="fix it #direct")
        self.assertEqual(self.edit(), "")
        self.start(prompt_id="p-2", prompt="plain")
        self.assertIn("deny", self.edit(prompt_id="p-2"))
        self.guard_run(claude_tool("Agent", {"subagent_type": "scout"}, cwd=self.work, prompt_id="p-2"))
        self.assertIn("deny", self.edit(prompt_id="p-2"))
        self.guard_run(claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work, prompt_id="p-2"))
        self.assertIn("deny", self.edit(prompt_id="p-2"))  # dispatched but not started
        self.guard_run(claude_start("shoal:executor", cwd=self.work, prompt_id="p-2"))
        self.assertEqual(self.edit(prompt_id="p-2"), "")
        self.start(prompt_id="p-3", prompt="plain")
        self.write_turn("sess-1", "p-3", "judgment")
        self.assertIn("deny", self.edit(prompt_id="p-3"))
        self.write_turn("sess-1", "p-3", "parent_local")
        self.assertEqual(self.edit(prompt_id="p-3"), "")
        self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": "z.py"}, cwd=self.work, prompt_id="p-4"),
                                        SHOAL_GUARD_R1="declare", SHOAL_GUARD_DIRECT="1"), "")

    def test_off_and_classified_modes_do_not_deny_without_a_classification(self) -> None:
        self.start()
        for mode in ("off", "classified"):
            out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work), SHOAL_GUARD_R1=mode)
            self.assertEqual(out, "", mode)
            self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": 'echo x > a.py'}, cwd=self.work),
                                            SHOAL_GUARD_R1=mode), "", mode)

    def test_zh_tw_message(self) -> None:
        self.start()
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work),
                             SHOAL_GUARD_R1="declare", SHOAL_GUARD_LANG="zh-TW")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"], guard.MESSAGES["zh-TW"]["DECLARE"])

    def test_codex_declare_end_to_end(self) -> None:
        patch = "*** Begin Patch\n*** Add File: a\n+x\n*** End Patch"

        def codex(payload) -> str:
            return self.run_guard("codex", payload, SHOAL_GUARD_R1="declare")

        codex(CodexAdapterTests.prompt(cwd=self.work))
        out = json.loads(codex(CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work)))["hookSpecificOutput"]
        self.assertEqual((out["permissionDecision"], out["permissionDecisionReason"]),
                         ("deny", guard.MESSAGES["en"]["DECLARE"]))
        self.assertEqual(codex(CodexAdapterTests.tool("Bash", {"command": 'echo ok'}, cwd=self.work)), "")
        self.assertEqual([r.get("tool") for r in self.log_records()], [None, "apply_patch"])  # echo ok: no log line
        self.assertEqual(codex(CodexAdapterTests.tool("Bash", {"command": ' : shoal-direct "tiny fix" '}, cwd=self.work)), "")
        self.assertEqual(codex(CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work)), "")
        self.assertEqual(self.log_records()[-1]["rule"], "declared")
        codex(CodexAdapterTests.prompt(cwd=self.work, turn_id="019f-t2"))
        heredoc = "cat > f.py <<'EOF'\nhi\nEOF"
        out = json.loads(codex(CodexAdapterTests.tool("Bash", {"command": heredoc}, cwd=self.work, turn_id="019f-t2")))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        # a subagent's declaration is ignored
        self.assertEqual(codex(CodexAdapterTests.tool("Bash", {"command": ': shoal-direct "x"'}, cwd=self.work,
                                                      turn_id="019f-t2", agent_id="a1", agent_type="executor")), "")
        self.assertIn("deny", codex(CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work, turn_id="019f-t2")))
        # classified on codex keeps the advise-only behaviour
        out = self.run_guard("codex", CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work, turn_id="019f-t2"),
                             SHOAL_GUARD_R1="classified")
        self.assertNotIn("permissionDecision", out)


class StrictCliTests(CliCase):
    """`strict` (the codex default since 3.3.0; claude selects it with SHOAL_GUARD_R1=strict) through the real script."""

    PATCH = "*** Begin Patch\n*** Add File: a\n+x\n*** End Patch"

    def claude(self, payload) -> str:
        return self.run_guard("claude", payload, SHOAL_GUARD_R1="strict")

    def codex(self, payload) -> str:
        return self.run_guard("codex", payload, SHOAL_GUARD_R1="")

    def deny_reason(self, out: str) -> str:
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(body["permissionDecision"], "deny")
        return body["permissionDecisionReason"]

    def test_messages(self) -> None:
        self.assertEqual(
            guard.MESSAGES["en"]["STRICT"],
            "Shoal dispatch guard: the main session does not edit files itself. Dispatch a write-capable role "
            "(executor or applier), or ask the user to add #direct to the prompt.")
        for lang in ("en", "zh-TW"):
            text = guard.MESSAGES[lang]["STRICT"]
            for needle in ("executor", "applier", "#direct"):
                self.assertIn(needle, text)
            self.assertNotIn("shoal-direct", text)

    def test_claude_exits_are_dispatch_and_hash_direct_only(self) -> None:
        self.claude(claude_prompt(cwd=self.work))
        edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)
        self.assertEqual(self.deny_reason(self.claude(edit)), guard.MESSAGES["en"]["STRICT"])
        before = self.log_records()
        self.assertEqual(self.claude(claude_tool("Bash", {"command": ': shoal-direct "tiny fix"'}, cwd=self.work)), "")
        self.assertEqual(self.log_records(), before)  # a declaration is an ordinary no-op: no state, no log
        self.assertIn("deny", self.claude(edit))
        self.write_turn("sess-1", "p-1", "parent_local")
        self.assertIn("deny", self.claude(edit))
        self.assertIn("deny", self.claude(claude_tool("Bash", {"command": "echo x > a.py"}, cwd=self.work)))
        self.assertEqual(self.claude(claude_tool("Agent", {"subagent_type": "scout"}, cwd=self.work)), "")
        self.assertIn("deny", self.claude(edit))
        self.assertEqual(self.claude(claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work)), "")
        self.assertIn("deny", self.claude(edit))  # the role has not started yet
        self.assertEqual(self.claude(claude_start("shoal:executor", cwd=self.work)), "")
        self.assertEqual(self.claude(edit), "")
        self.claude(claude_prompt(cwd=self.work, prompt_id="p-2", prompt="fix it #direct"))
        self.assertEqual(self.claude(claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id="p-2")), "")
        self.assertEqual(self.run_guard("claude", claude_tool("Edit", {"file_path": "b.py"}, cwd=self.work, prompt_id="p-3"),
                                        SHOAL_GUARD_R1="strict", SHOAL_GUARD_DIRECT="1"), "")

    def test_claude_unset_defaults_to_strict_and_denies_main_edits(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_R1="")
        edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)
        out = self.run_guard("claude", edit, SHOAL_GUARD_R1="")
        self.assertEqual(self.deny_reason(out), guard.MESSAGES["en"]["STRICT"])
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("deny", "R1"))
        self.assertIn("deny", self.run_guard("claude", claude_tool("Bash", {"command": "echo x > a.py"}, cwd=self.work),
                                             SHOAL_GUARD_R1=""))

    def test_claude_default_ignores_main_shoal_direct_declaration(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_R1="")
        decl = claude_tool("Bash", {"command": ': shoal-direct "tiny fix"'}, cwd=self.work)
        self.assertEqual(self.run_guard("claude", decl, SHOAL_GUARD_R1=""), "")
        self.assertFalse(any(r.get("rule") == "declare" for r in self.log_records()))
        edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)
        self.assertIn("deny", self.run_guard("claude", edit, SHOAL_GUARD_R1=""))
        self.assertIn("deny", self.run_guard("claude", claude_tool("Bash", {"command": "echo x > a.py"}, cwd=self.work),
                                             SHOAL_GUARD_R1=""))
        state = Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8")
        self.assertIn('"declared": false', state)

    def test_claude_default_releases_user_hash_direct(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt_id="p-2", prompt="fix it #direct"), SHOAL_GUARD_R1="")
        edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id="p-2")
        self.assertEqual(self.run_guard("claude", edit, SHOAL_GUARD_R1=""), "")
        self.assertEqual(self.log_records()[-1]["rule"], "direct")

    def test_claude_default_deny_text_has_no_shoal_direct_in_either_language(self) -> None:
        for lang in ("en", "zh-TW"):
            self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_R1="", SHOAL_GUARD_LANG=lang)
            edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)
            reason = self.deny_reason(self.run_guard("claude", edit, SHOAL_GUARD_R1="", SHOAL_GUARD_LANG=lang))
            self.assertNotIn("shoal-direct", reason, lang)
            for needle in ("executor", "applier", "#direct"):
                self.assertIn(needle, reason, (lang, needle))

    def test_codex_exits_are_dispatch_and_hash_direct_only(self) -> None:
        self.codex(CodexAdapterTests.prompt(cwd=self.work))
        patch = CodexAdapterTests.tool("apply_patch", {"command": self.PATCH}, cwd=self.work)
        self.assertEqual(self.deny_reason(self.codex(patch)), guard.MESSAGES["en"]["STRICT"])
        self.assertEqual(self.codex(CodexAdapterTests.tool("Bash", {"command": ': shoal-direct "x"'}, cwd=self.work)), "")
        self.assertIn("deny", self.codex(patch))
        self.assertIn("deny", self.codex(CodexAdapterTests.tool("Bash", {"command": "cat > f <<'EOF'\nhi\nEOF"}, cwd=self.work)))
        self.assertEqual(self.codex(CodexAdapterTests.tool("Bash", {"command": "echo ok"}, cwd=self.work)), "")
        self.assertEqual(self.codex(CodexAdapterTests.tool("spawn_agent", {"agent_type": "scout"}, cwd=self.work)), "")
        self.assertIn("deny", self.codex(patch))
        self.assertEqual(self.codex(CodexAdapterTests.tool("spawn_agent", {"agent_type": "executor"}, cwd=self.work)), "")
        self.assertIn("deny", self.codex(patch))  # a dispatched role unlocks once it has started (SubagentStart), not at the call
        self.assertEqual(self.codex(CodexAdapterTests.start("executor", cwd=self.work)), "")
        self.assertEqual(self.codex(patch), "")
        self.codex(CodexAdapterTests.prompt(cwd=self.work, turn_id="019f-t2", prompt="do it #direct"))
        self.assertEqual(self.codex(CodexAdapterTests.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, turn_id="019f-t2")), "")

    def test_selectable_modes_keep_their_behavior(self) -> None:
        self.claude(claude_prompt(cwd=self.work))
        edit = claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)
        self.assertEqual(self.run_guard("claude", edit, SHOAL_GUARD_R1="off"), "")
        self.assertEqual(self.run_guard("claude", edit, SHOAL_GUARD_R1="classified"), "")
        self.assertEqual(self.deny_reason(self.run_guard("claude", edit, SHOAL_GUARD_R1="declare")),
                         guard.MESSAGES["en"]["DECLARE"])


class StopCheckCliTests(CliCase):
    """B2-B4 (docs/specs/shared-rules): the completion check, run through the real script.  The vectors carry the
    rule table for both implementations; these tests cover the output format, the recorded payload shapes, the
    one-block-per-turn persistence and the fail-open paths that need a real process or a patched write."""

    SHAPES = json.loads((ROOT / "tests" / "fixtures" / "stop_payload_shapes.json").read_text(encoding="utf-8"))
    TEXT = ("Shoal completion check: this turn changed files and no check ran afterwards. Run a verification now "
            "(tests, a verifier or watcher role), or say explicitly in your report that the change is unverified.")

    def env(self, **extra: str) -> dict:
        return super().env(**{"SHOAL_GUARD_R1": "", **extra})  # the host default: strict

    def claude_roles(self, turn: str = "p-1") -> tuple:
        """A turn in which a write role (executor) was dispatched and started: the only thing STOP counts as a change
        (main's own #direct or declared edits are not)."""
        return (claude_prompt(cwd=self.work, prompt_id=turn, prompt="do it"),
                claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work, prompt_id=turn),
                claude_start(cwd=self.work, prompt_id=turn, agent_id="ag-" + turn))

    def codex_roles(self, turn: str = "t-1") -> tuple:
        return (CodexAdapterTests.prompt(cwd=self.work, turn_id=turn, prompt="do it"),
                CodexAdapterTests.tool("spawn_agent", {"agent_type": "executor"}, cwd=self.work, turn_id=turn),
                CodexAdapterTests.start("executor", agent_id="ag-" + turn, cwd=self.work))

    def begin_claude(self, turn: str = "p-1") -> None:
        for payload in (*self.claude_roles(turn), claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id=turn)):
            self.run_guard("claude", payload)  # the edit hands the write role's start skip back to the Stop check

    def claude_stop(self, turn: str = "p-1", **kw) -> dict:
        return {"session_id": "sess-1", "prompt_id": turn, "cwd": self.work, "hook_event_name": "Stop",
                "stop_hook_active": False, "permission_mode": "default", **kw}

    def codex_stop(self, turn: str = "t-1", **kw) -> dict:
        return {"session_id": "019f-s", "turn_id": turn, "cwd": self.work, "hook_event_name": "Stop",
                "stop_hook_active": False, "model": "m", **kw}

    def test_recorded_stop_shapes_are_accepted(self) -> None:
        make = {"str": "synthetic", "bool": False, "dict": {}, "list": []}
        for host, adapt in (("claude", guard.adapt_claude), ("codex", guard.adapt_codex)):
            shape = self.SHAPES[host]
            payload = {key: make[kind] for key, kind in shape["keys"].items()}
            payload["hook_event_name"] = shape["hook_event_name"]
            with self.subTest(host):
                event = adapt(payload)
                self.assertEqual((event["kind"], event["is_subagent"], event["tool_kind"]), ("stop", False, None))
                self.assertEqual((event["session_id"], event["turn_id"]), ("synthetic", "synthetic"))
                self.assertIs(event["stop_hook_active"], False)
                self.assertIn(shape["turn_key"], payload)
                payload["stop_hook_active"] = True
                self.assertIs(adapt(payload)["stop_hook_active"], True)
                del payload["stop_hook_active"]
                self.assertIsNone(adapt(payload)["stop_hook_active"])

    def test_claude_flow_blocks_once_and_a_check_releases_it(self) -> None:
        def turn(turn_id: str, edit: bool, check: str = "") -> list:
            roles = self.claude_roles(turn_id)
            outs = [self.run_guard("claude", payload) for payload in (roles if edit else roles[:1])]
            if edit:
                outs.append(self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id=turn_id)))
            if check:
                outs.append(self.run_guard("claude", claude_tool("Bash", {"command": check}, cwd=self.work, prompt_id=turn_id)))
            outs.append(self.run_guard("claude", self.claude_stop(turn_id)))
            return outs

        first = turn("p-1", edit=True)
        self.assertEqual(first[:-1], ["", "", "", ""])
        self.assertEqual(json.loads(first[-1]), {"decision": "block", "reason": self.TEXT})  # (a)
        self.assertEqual(self.run_guard("claude", self.claude_stop("p-1")), "")  # (b) one block per turn
        self.assertEqual(self.run_guard("claude", self.claude_stop("p-1", stop_hook_active=True)), "")
        self.assertEqual(turn("p-2", edit=True, check="python3 -m unittest")[-1], "")  # (c)
        self.assertEqual(turn("p-3", edit=False)[-1], "")  # (d)
        records = [r for r in self.log_records() if r.get("event") == "stop"]
        self.assertEqual([(r["decision"], r.get("rule")) for r in records if r["decision"] == "block"], [("block", "STOP")])

    def test_codex_flow_blocks_once_and_a_check_releases_it(self) -> None:
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-a\n+b\n*** End Patch"

        def turn(turn_id: str, edit: bool, check: str = "") -> list:
            roles = self.codex_roles(turn_id)
            outs = [self.run_guard("codex", payload) for payload in (roles if edit else roles[:1])]
            if edit:
                outs.append(self.run_guard("codex", CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work, turn_id=turn_id)))
            if check:
                outs.append(self.run_guard("codex", CodexAdapterTests.tool("Bash", {"command": check}, cwd=self.work, turn_id=turn_id)))
            outs.append(self.run_guard("codex", self.codex_stop(turn_id)))
            return outs

        first = turn("t-1", edit=True)
        self.assertEqual(first[:-1], ["", "", "", ""])
        self.assertEqual(json.loads(first[-1]), {"decision": "block", "reason": self.TEXT})
        self.assertEqual(self.run_guard("codex", self.codex_stop("t-1")), "")
        self.assertEqual(turn("t-2", edit=True, check="python3 -m unittest")[-1], "")
        self.assertEqual(turn("t-3", edit=False)[-1], "")

    def test_posttoolusefailure_counts_as_a_check_on_claude(self) -> None:
        # E8: a Bash call that failed (non-zero exit) fires PostToolUseFailure instead of PostToolUse; it still ran.
        # The failure payload shape was not captured: only tool_name, tool_input, agent_id, session_id, prompt_id are read.
        def fail(command: str, turn: str, **kw) -> dict:
            return claude_tool("Bash", {"command": command}, cwd=self.work, prompt_id=turn,
                               hook_event_name="PostToolUseFailure", **kw)

        prompt = self.claude_roles
        def edit(t): return claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id=t)

        for payload in (*prompt("f-1"), edit("f-1"), fail("make test", "f-1", error="exit 1")):
            self.assertEqual(self.run_guard("claude", payload), "")
        self.assertEqual(self.run_guard("claude", self.claude_stop("f-1")), "")
        # a subagent's failure does not count
        for payload in (*prompt("f-2"), edit("f-2"), fail("make test", "f-2", agent_id="ag-1", agent_type="shoal:executor")):
            self.assertEqual(self.run_guard("claude", payload), "")
        self.assertEqual(json.loads(self.run_guard("claude", self.claude_stop("f-2")))["decision"], "block")
        # it sets post_seen: a later PreToolUse alone no longer counts
        pre = claude_tool("Bash", {"command": "make test"}, cwd=self.work, prompt_id="f-3")
        for payload in (*prompt("f-3"), edit("f-3"), pre):
            self.assertEqual(self.run_guard("claude", payload), "")
        self.assertEqual(json.loads(self.run_guard("claude", self.claude_stop("f-3")))["decision"], "block")
        # background, non-Bash and malformed shapes: no event, no exception
        ev = fail("make test", "f-4")
        self.assertIsNotNone(guard.adapt_claude(ev))
        self.assertIsNone(guard.adapt_claude({**ev, "tool_input": {"command": "x", "run_in_background": True}}))
        self.assertIsNone(guard.adapt_claude({**ev, "tool_name": "Read"}))
        guard.adapt_claude({**ev, "tool_input": "oops"})  # any shape: fail-open, no exception
        self.assertIsNone(guard.adapt_claude({"hook_event_name": "PostToolUseFailure"}))

    def test_posttooluse_raw_payloads_set_the_check_on_claude_and_codex(self) -> None:
        # E8: PostToolUse (the call really ran) counts; PreToolUse only until the session has seen a PostToolUse.
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-a\n+b\n*** End Patch"

        def claude_post(command: str, turn: str, **kw) -> dict:
            return claude_tool("Bash", {"command": command}, cwd=self.work, prompt_id=turn, hook_event_name="PostToolUse",
                               tool_response={"stdout": ""}, duration_ms=1, **kw)

        def codex_post(command: str, turn: str, **kw) -> dict:
            return CodexAdapterTests.tool("Bash", {"command": command}, cwd=self.work, turn_id=turn,
                                          hook_event_name="PostToolUse", tool_response="ok", **kw)

        flows = (
            ("claude", self.claude_roles,
             lambda t: claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work, prompt_id=t),
             lambda c, t: claude_tool("Bash", {"command": c}, cwd=self.work, prompt_id=t),
             claude_post, self.claude_stop, {"agent_id": "ag-1", "agent_type": "shoal:executor"}),
            ("codex", self.codex_roles,
             lambda t: CodexAdapterTests.tool("apply_patch", {"command": patch}, cwd=self.work, turn_id=t),
             lambda c, t: CodexAdapterTests.tool("Bash", {"command": c}, cwd=self.work, turn_id=t),
             codex_post, self.codex_stop, {"agent_id": "ag-1", "agent_type": "applier"}),
        )
        for host, prompt, edit, pre, post, stop, sub in flows:
            with self.subTest(host):
                self.setUp()  # a fresh sandbox per host
                # fresh session, PreToolUse only: the fallback counts it (old registration without PostToolUse)
                for payload in (*prompt("a-1"), edit("a-1"), pre("make test", "a-1")):
                    self.assertEqual(self.run_guard(host, payload), "")
                self.assertEqual(self.run_guard(host, stop("a-1")), "")
                # a subagent's PostToolUse neither counts nor marks the session as post-capable
                for payload in (*prompt("a-2"), edit("a-2"), post("make test", "a-2", **sub)):
                    self.assertEqual(self.run_guard(host, payload), "")
                self.assertEqual(json.loads(self.run_guard(host, stop("a-2")))["decision"], "block")
                # the main session's PostToolUse counts and switches the Pre fallback off for the session
                for payload in (*prompt("a-3"), edit("a-3"), post("make test", "a-3")):
                    self.assertEqual(self.run_guard(host, payload), "")
                self.assertEqual(self.run_guard(host, stop("a-3")), "")
                for payload in (*prompt("a-4"), edit("a-4"), pre("make test", "a-4")):
                    self.assertEqual(self.run_guard(host, payload), "")
                self.assertEqual(json.loads(self.run_guard(host, stop("a-4")))["decision"], "block")
        # a background Bash or a non-Bash PostToolUse is no event at all
        background = claude_tool("Bash", {"command": "make test", "run_in_background": True}, cwd=self.work,
                                 hook_event_name="PostToolUse", tool_response={})
        self.assertIsNone(guard.adapt_claude(background))
        self.assertIsNone(guard.adapt_claude({**background, "tool_name": "Read", "tool_input": {"file_path": "a"}}))
        self.assertIsNone(guard.adapt_codex(CodexAdapterTests.tool("apply_patch", {"command": patch}, hook_event_name="PostToolUse")))

    def test_nothing_is_printed_for_a_subagent_stop_or_another_session(self) -> None:
        self.begin_claude()
        self.assertEqual(self.run_guard("claude", self.claude_stop(agent_id="ag-1", agent_type="executor")), "")
        self.assertEqual(self.run_guard("claude", self.claude_stop(session_id="sess-2")), "")
        self.assertEqual(self.run_guard("claude", self.claude_stop(stop_hook_active="false")), "")
        self.assertEqual(json.loads(self.run_guard("claude", self.claude_stop()))["decision"], "block")

    def test_other_hosts_never_print_a_block(self) -> None:
        grok_prompt = {"hookEventName": "user_prompt_submit", "sessionId": "sess-1", "promptId": "p-1", "cwd": self.work}
        grok_edit = {"hookEventName": "pre_tool_use", "sessionId": "sess-1", "promptId": "p-1", "cwd": self.work,
                     "toolName": "write", "toolInput": {"file_path": "a.py"}}
        self.run_guard("grok", grok_prompt, SHOAL_GUARD="enforce", SHOAL_GUARD_R1="")
        self.run_guard("grok", grok_edit, SHOAL_GUARD="enforce", SHOAL_GUARD_R1="", SHOAL_GUARD_DIRECT="1")
        self.assertEqual(self.run_guard("grok", {"hookEventName": "stop", "sessionId": "sess-1", "promptId": "p-1",
                                                  "reason": "end_turn", "stopHookActive": False},
                                        SHOAL_GUARD="enforce", SHOAL_GUARD_R1=""), "")  # grok: shadow unless asked
        self.assertEqual(self.run_guard("agy", {"conversationId": "c", "invocationNum": 1}), "")

    def test_a_failed_state_write_does_not_block_and_does_not_spend_the_turn(self) -> None:
        env = self.env()
        for payload in (*self.claude_roles(), claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)):
            guard.run("claude", json.dumps(payload).encode(), env)
        raw = json.dumps(self.claude_stop()).encode()
        with mock.patch.object(guard, "_write_json", return_value=False):
            self.assertIsNone(guard.run("claude", raw, env))
        self.assertEqual(self.log_records()[-1]["skip_reason"], "state_write_failed")
        self.assertEqual(json.loads(guard.run("claude", raw, env))["decision"], "block")  # the failed write spent nothing
        self.assertIsNone(guard.run("claude", raw, env))

    def test_plain_shell_calls_touch_neither_state_nor_log_unless_a_check_is_due(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work, prompt="#direct"))
        state_file = Path(self.guard_dir, "state", "sess-1.json")
        before = (state_file.read_bytes(), len(self.log_records()), os.stat(state_file).st_mtime_ns)
        self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": "ls"}, cwd=self.work)), "")
        self.assertEqual((state_file.read_bytes(), len(self.log_records()), os.stat(state_file).st_mtime_ns), before)
        self.run_guard("claude", claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work))  # main's #direct edit: no change
        for payload in self.claude_roles()[1:]:
            self.run_guard("claude", payload)  # a write role started: now a check is due
        changed = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual((changed["changed"], changed["checked"]), (True, False))
        logged = len(self.log_records())
        self.assertEqual(self.run_guard("claude", claude_tool("Bash", {"command": "ls"}, cwd=self.work)), "")
        checked = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual((checked["changed"], checked["checked"]), (True, True))
        self.assertEqual(len(self.log_records()), logged)  # the bookkeeping never logs

    def test_stop_switch_table(self) -> None:
        for host in ("claude", "codex"):
            for value, want in ((None, True), ("on", True), ("maybe", True), ("", True), ("off", False)):
                env = {} if value is None else {"SHOAL_GUARD_STOP": value}
                self.assertIs(guard.stop_enabled(host, env), want, (host, value))
        for host in ("grok", "agy"):
            for value, want in ((None, True), ("on", True), ("enforce", True), ("off", False)):
                env = {} if value is None else {"SHOAL_GUARD_STOP": value}
                self.assertIs(guard.stop_enabled(host, env), want, (host, value))
        for host in ("opencode", ""):
            self.assertIs(guard.stop_enabled(host, {}), False, host)
            self.assertIs(guard.stop_enabled(host, {"SHOAL_GUARD_STOP": "on"}), False, host)
        self.assertEqual(guard.STOP_HOSTS, frozenset({"claude", "codex", "grok", "agy"}))
        # grok's and agy's block output is unexercised: they block only when asked, the other hosts block unless switched off
        self.assertIs(guard.stop_blocks("agy", {}), False)
        self.assertIs(guard.stop_blocks("agy", {"SHOAL_GUARD_STOP": "enforce"}), True)
        self.assertIs(guard.stop_blocks("grok", {}), False)
        self.assertIs(guard.stop_blocks("grok", {"SHOAL_GUARD_STOP": "on"}), False)
        self.assertIs(guard.stop_blocks("grok", {"SHOAL_GUARD_STOP": "enforce"}), True)
        self.assertIs(guard.stop_blocks("claude", {}), True)

    def test_the_switch_and_the_guard_mode_silence_the_check(self) -> None:
        self.begin_claude()
        self.assertEqual(self.run_guard("claude", self.claude_stop(), SHOAL_GUARD_STOP="off"), "")
        self.assertEqual(self.run_guard("claude", self.claude_stop(), SHOAL_GUARD="shadow"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "would_block")
        self.assertEqual(self.run_guard("claude", self.claude_stop(), SHOAL_GUARD="off"), "")
        self.assertEqual(json.loads(self.run_guard("claude", self.claude_stop()))["decision"], "block")

    def test_zh_tw_message_and_state_never_hold_the_last_message(self) -> None:
        self.begin_claude()
        out = json.loads(self.run_guard("claude", self.claude_stop(last_assistant_message="SECRET-LAST-MESSAGE"),
                                        SHOAL_GUARD_LANG="zh-TW"))
        self.assertIn("本回合改過檔案", out["reason"])
        blob = ""
        for dirpath, _, names in os.walk(self.guard_dir):
            for name in names:
                blob += Path(dirpath, name).read_text(encoding="utf-8")
        self.assertNotIn("SECRET-LAST-MESSAGE", blob)


class StateLockTests(CliCase):
    """K4: the per-session state read-modify-write is serialized by flock."""

    def test_parallel_guards_keep_every_edited_entry(self) -> None:
        # Limit 40 so R2 never fires; every process edits a distinct file of one session.
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD_MAX_FILES="40")
        count = 16
        procs = []
        for index in range(count):
            raw = json.dumps(claude_tool("Edit", {"file_path": self.path("f%d.py" % index)}, cwd=self.work)).encode()
            proc = subprocess.Popen([sys.executable, str(GUARD), "--host", "claude"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=self.env(SHOAL_GUARD_MAX_FILES="40"))
            proc.stdin.write(raw)
            proc.stdin.close()
            procs.append(proc)
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0, proc.stderr.read())
            proc.stdout.close()
            proc.stderr.close()
        state = json.loads(Path(self.guard_dir, "state", "sess-1.json").read_text(encoding="utf-8"))
        self.assertEqual(len(state["edited"]), count)
        self.assertEqual(len(set(state["edited"])), count)

    def test_lock_file_is_private_and_a_held_lock_fails_open(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        lock = Path(self.guard_dir, "state", "sess-1.lock")
        fd = os.open(str(lock), os.O_RDWR)
        self.addCleanup(os.close, fd)
        if os.name == "nt":  # no POSIX modes; a byte-range lock on another handle blocks the guard's
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        event = guard.adapt_claude(claude_tool("Edit", {"file_path": self.path("a")}, cwd=self.work))
        with mock.patch.object(guard, "LOCK_WAIT_SECONDS", 0.05):
            result = guard.evaluate(event, self.env(), Path(self.home))
        self.assertEqual((result["decision"], result["skip_reason"]), ("skip", "lock_timeout"))

    def test_symlinked_lock_file_is_refused(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        lock = Path(self.guard_dir, "state", "sess-1.lock")
        lock.unlink()
        lock.symlink_to(self.path("elsewhere"))
        event = guard.adapt_claude(claude_tool("Edit", {"file_path": self.path("a")}, cwd=self.work))
        result = guard.evaluate(event, self.env(), Path(self.home))
        self.assertEqual((result["decision"], result["skip_reason"]), ("skip", "state_unavailable"))
        self.assertFalse(os.path.exists(self.path("elsewhere")))


class CodexAdapterTests(CliCase):
    PATCH = ("*** Begin Patch\n*** Add File: new/a.py\n+x\n*** Update File: src/b.py\n@@\n-a\n+b\n"
             "*** Delete File: old.py\n*** Update File: src/c.py\n*** Move to: src/d.py\n@@\n-q\n+r\n*** End Patch")

    @staticmethod
    def prompt(**kw):
        return {"session_id": "019f-s", "turn_id": "019f-t", "cwd": "WORK", "hook_event_name": "UserPromptSubmit",
                "model": "gpt", "permission_mode": "never", "prompt": "hello", **kw}

    @staticmethod
    def tool(name, tool_input, **kw):
        return {"session_id": "019f-s", "turn_id": "019f-t", "cwd": "WORK", "hook_event_name": "PreToolUse",
                "tool_name": name, "tool_input": tool_input, "tool_use_id": "c1", **kw}

    @staticmethod
    def start(agent_type, agent_id="019f-a1", **kw):
        """tests/fixtures/codex_subagent_tool_shapes.json: SubagentStart keys; turn_id is the subagent's own."""
        return {"session_id": "019f-s", "turn_id": "019f-sub", "cwd": "WORK", "hook_event_name": "SubagentStart",
                "agent_id": agent_id, "agent_type": agent_type, "model": "gpt", "permission_mode": "never",
                "transcript_path": "x", **kw}

    def test_recorded_subagent_start_shape_is_accepted(self) -> None:
        event = guard.adapt_codex(self.start("applier"))
        self.assertEqual((event["kind"], event["role"], event["agent_id"], event["session_id"], event["is_subagent"]),
                         ("subagent_start", "applier", "019f-a1", "019f-s", False))
        self.assertIsNone(event["turn_id"])  # the subagent's own turn says nothing about main's
        sub = guard.adapt_codex(self.tool("apply_patch", {"command": self.PATCH}, agent_id="019f-a1", agent_type="worker"))
        self.assertEqual((sub["is_subagent"], sub["role"], sub["agent_id"]), (True, "worker", "019f-a1"))
        self.assertIsNone(guard.adapt_codex(self.tool("Bash", {"command": "ls"}))["agent_id"])
        for bad in ({"hook_event_name": "SubagentStart"}, self.start(7, agent_id=None), self.start("applier", agent_id={})):
            self.assertEqual(guard.adapt_codex(bad)["kind"], "subagent_start")

    def test_worker_subagent_edit_is_denied_by_default_and_applier_is_not(self) -> None:
        env = {"SHOAL_GUARD": "enforce"}
        worker = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, agent_id="019f-w1", agent_type="worker")
        out = self.run_guard("codex", worker, **env)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        record = self.log_records()[-1]
        self.assertEqual((record["rule"], record["agent_type"], record["agent_id"]), ("E1", "worker", "019f-w1"))
        applier = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, agent_id="019f-a1", agent_type="applier")
        self.assertEqual(self.run_guard("codex", applier, **env), "")
        self.assertEqual(self.run_guard("codex", worker, SHOAL_GUARD_SUBAGENT_WRITE="off", **env), "")

    def test_direct_turn_releases_the_agent_started_in_it_through_the_real_script(self) -> None:
        env = {"SHOAL_GUARD": "enforce"}
        self.run_guard("codex", self.prompt(cwd=self.work, prompt="fix it #direct"), **env)
        self.assertEqual(self.run_guard("codex", self.start("worker", agent_id="019f-w1", cwd=self.work), **env), "")
        released = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, agent_id="019f-w1", agent_type="worker",
                             turn_id="019f-sub")
        self.assertEqual(self.run_guard("codex", released, **env), "")
        other = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, agent_id="019f-w2", agent_type="worker",
                          turn_id="019f-sub2")
        out = json.loads(self.run_guard("codex", other, **env))
        self.assertIn("#direct", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_patch_headers_parsed(self) -> None:
        self.assertEqual(guard.patch_paths(self.PATCH), ["new/a.py", "src/b.py", "old.py", "src/c.py", "src/d.py"])
        self.assertEqual(guard.patch_paths(None), [])
        self.assertEqual(guard.patch_paths("no headers"), [])
        self.assertEqual(guard.patch_paths(["*** Add File: x", "+y"]), ["x"])

    def test_normalizes(self) -> None:
        event = guard.adapt_codex(self.tool("apply_patch", {"command": self.PATCH}))
        self.assertEqual((event["tool_kind"], event["turn_id"], event["is_subagent"]), ("edit", "019f-t", False))
        self.assertEqual(len(event["paths"]), 5)
        for name in ("collaborationspawn_agent", "spawn_agent"):
            spawn = guard.adapt_codex(self.tool(name, {"agent_type": "sol-executor", "message": "x"}))
            self.assertEqual((spawn["tool_kind"], spawn["dispatched_role"]), ("dispatch", "sol-executor"))
        sub = guard.adapt_codex(self.tool("apply_patch", {"command": self.PATCH}, agent_id="a1", agent_type="verifier"))
        self.assertEqual((sub["is_subagent"], sub["role"]), (True, "verifier"))
        self.assertEqual(guard.adapt_codex(self.tool("shell", {"command": "ls"}))["tool_kind"], "other")
        shell = guard.adapt_codex(self.tool("Bash", {"command": "echo ok"}))
        self.assertEqual((shell["tool_kind"], shell["command"], shell["turn_id"]), ("shell", "echo ok", "019f-t"))
        for bad in ({}, {"command": 7}, {"command": ["ls"]}, {"cmd": "ls"}):
            self.assertEqual(guard.adapt_codex(self.tool("Bash", bad))["tool_kind"], "other", bad)
        self.assertTrue(guard.adapt_codex(self.tool("Bash", {"command": "ls"}, agent_id="a1", agent_type="executor"))["is_subagent"])

    def test_recorded_payload_shape_is_accepted(self) -> None:
        # tests/fixtures/codex_payload_shapes.json: keys and types of a real codex-cli 0.160.0/0.160.1 run.
        shapes = json.loads((ROOT / "tests" / "fixtures" / "codex_payload_shapes.json").read_text(encoding="utf-8"))
        make = {"str": "synthetic", "dict": {"command": "echo synthetic"}, "NoneType": None}
        for name, shape in shapes["events"].items():
            payload = {key: make[kind] for key, kind in shape["keys"].items()}
            payload["cwd"] = self.work
            payload["hook_event_name"] = shape["hook_event_name"]
            if "tool_name" in payload:
                payload["tool_name"] = shape["tool_name"]
            if "tool_input" in payload:
                payload["tool_input"] = {k: make[t] for k, t in shape["tool_input"].items()}
            with self.subTest(name):
                event = guard.adapt_codex(payload)
                self.assertEqual(event["kind"], shape["expect_kind"])
                self.assertEqual(event["tool_kind"], shape["expect_tool_kind"])
                self.assertFalse(event["is_subagent"])
                self.assertEqual((event["session_id"], event["turn_id"]), ("synthetic", "synthetic"))
                self.assertEqual(event["command"], shape.get("expect_command"))

    def test_default_enforce_and_explicit_shadow_off(self) -> None:
        self.run_guard("codex", self.prompt(cwd=self.work))
        for name in ("a", "b"):
            patch = "*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % name
            self.assertEqual(self.run_guard("codex", self.tool("apply_patch", {"command": patch}, cwd=self.work)), "")
        patch = "*** Begin Patch\n*** Add File: c\n+x\n*** End Patch"
        self.assertEqual(self.run_guard("codex", self.tool("apply_patch", {"command": patch}, cwd=self.work), SHOAL_GUARD="shadow"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "advise")
        self.assertEqual(self.run_guard("codex", self.tool("apply_patch", {"command": patch}, cwd=self.work), SHOAL_GUARD="off"), "")
        patch = "*** Begin Patch\n*** Add File: d\n+x\n*** End Patch"
        out = self.run_guard("codex", self.tool("apply_patch", {"command": patch}, cwd=self.work))
        body = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(set(body), {"hookEventName", "additionalContext"})
        self.assertIn("spawn_agent", body["additionalContext"])

    def test_multi_file_patch_advises_in_one_call(self) -> None:
        self.run_guard("codex", self.prompt(cwd=self.work), SHOAL_GUARD="enforce")
        out = self.run_guard("codex", self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work), SHOAL_GUARD="enforce")
        self.assertIn("edited 5 files", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("permissionDecision", out)

    def test_dispatch_write_role_unlocks(self) -> None:
        env = {"SHOAL_GUARD": "enforce", "SHOAL_GUARD_R1": "strict"}
        self.run_guard("codex", self.prompt(cwd=self.work), **env)
        self.assertEqual(self.run_guard("codex", self.tool("collaborationspawn_agent", {"agent_type": "executor"}, cwd=self.work), **env), "")
        patch = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work)
        self.assertIn("deny", self.run_guard("codex", patch, **env))  # the dispatch call alone no longer unlocks (E3)
        self.assertEqual(self.run_guard("codex", self.start("executor", cwd=self.work), **env), "")
        self.assertEqual(self.run_guard("codex", patch, **env), "")

    def test_verifier_subagent_apply_patch_denied(self) -> None:
        payload = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work, agent_id="a1", agent_type="verifier")
        out = self.run_guard("codex", payload, SHOAL_GUARD="enforce")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "VERIFY_EDIT")

    def test_missing_turn_id_is_skipped(self) -> None:
        payload = self.tool("apply_patch", {"command": self.PATCH}, cwd=self.work)
        del payload["turn_id"]
        self.assertEqual(self.run_guard("codex", payload, SHOAL_GUARD="enforce"), "")
        self.assertEqual(self.log_records()[-1]["skip_reason"], "missing_id")


class GrokAdapterTests(CliCase):
    @staticmethod
    def prompt(**kw):
        return {"hookEventName": "user_prompt_submit", "sessionId": "gs-1", "promptId": "gp-1", "cwd": "WORK",
                "permissionMode": "default", "prompt": "hello", **kw}

    @staticmethod
    def tool(name, tool_input, **kw):
        return {"hookEventName": "pre_tool_use", "sessionId": "gs-1", "promptId": "gp-1", "cwd": "WORK",
                "toolName": name, "toolInput": tool_input, "permissionMode": "default", **kw}

    def test_normalizes(self) -> None:
        edit = guard.adapt_grok(self.tool("search_replace", {"file_path": "/r/a", "old_string": "x"}))
        self.assertEqual((edit["kind"], edit["tool_kind"], edit["paths"], edit["session_id"], edit["turn_id"]),
                         ("tool", "edit", ["/r/a"], "gs-1", "gp-1"))
        spawn = guard.adapt_grok(self.tool("spawn_subagent", {"subagent_type": "executor"}))
        self.assertEqual((spawn["tool_kind"], spawn["dispatched_role"]), ("dispatch", "executor"))
        sub = guard.adapt_grok(self.tool("search_replace", {"file_path": "/r/a"}, subagentType="verifier"))
        self.assertEqual((sub["is_subagent"], sub["role"]), (True, "verifier"))
        self.assertEqual(guard.adapt_grok(self.prompt())["kind"], "prompt")
        self.assertIsNone(guard.adapt_grok({"hookEventName": "subagent_stop"}))

    def test_enforce_advise_prints_nothing_and_logs(self) -> None:
        env = {"SHOAL_GUARD": "enforce"}
        self.run_guard("grok", self.prompt(cwd=self.work), **env)
        self.write_turn("gs-1", "gp-1", "judgment")
        self.assertEqual(self.run_guard("grok", self.tool("search_replace", {"file_path": "a.py"}, cwd=self.work), **env), "")
        self.assertEqual(self.log_records()[-1]["decision"], "advise")
        self.assertEqual(self.run_guard("grok", self.tool("spawn_subagent", {"subagent_type": "applier"}, cwd=self.work), **env), "")
        self.assertEqual(self.run_guard("grok", self.tool("search_replace", {"file_path": "a.py"}, cwd=self.work), **env), "")

    def test_default_mode_is_enforce_and_classified_only_advises(self) -> None:
        self.run_guard("grok", self.prompt(cwd=self.work))
        self.write_turn("gs-1", "gp-1", "judgment")
        self.assertEqual(self.run_guard("grok", self.tool("search_replace", {"file_path": "a.py"}, cwd=self.work)), "")
        self.assertEqual(self.log_records()[-1]["decision"], "advise")

    def test_tool_without_prompt_id_uses_state_turn(self) -> None:
        def e0(name):
            payload = self.tool("search_replace", {"file_path": "src/" + name + ".py"}, cwd=self.work)
            del payload["promptId"]
            return payload
        self.run_guard("grok", self.prompt(cwd=self.work))
        self.assertEqual(self.run_guard("grok", e0("a")), "")
        self.assertEqual(self.run_guard("grok", e0("b")), "")
        self.assertEqual(self.run_guard("grok", e0("c")), "")
        self.assertEqual(self.log_records()[-1]["decision"], "advise")
        self.assertEqual(self.run_guard("grok", e0("d"), SHOAL_GUARD="enforce"), "")

    def test_write_file_counts_toward_r2(self) -> None:
        self.assertEqual(guard.adapt_grok(self.tool("write_file", {"path": "/r/n"}))["paths"], ["/r/n"])
        self.run_guard("grok", self.prompt(cwd=self.work))
        for key, name in (("path", "a"), ("file_path", "b"), ("file_path", "c")):
            payload = self.tool("write_file", {key: "src/" + name + ".py"}, cwd=self.work)
            del payload["promptId"]
            out = self.run_guard("grok", payload)
            self.assertEqual(out, "")

    def test_write_tool_counts_toward_r2(self) -> None:
        self.run_guard("grok", self.prompt(cwd=self.work))
        for name in ("a", "b", "c"):
            payload = self.tool("write", {"content": "x", "file_path": "src/" + name + ".py"}, cwd=self.work)
            del payload["promptId"]
            self.assertEqual(self.run_guard("grok", payload), "")
        self.assertEqual(self.log_records()[-1]["decision"], "advise")

    def test_subagent_leaf_denied(self) -> None:
        payload = self.tool("spawn_subagent", {"subagent_type": "scout"}, subagentType="executor")
        out = json.loads(self.run_guard("grok", payload, SHOAL_GUARD="enforce"))
        self.assertEqual(out["decision"], "deny")

    def test_host_from_env_when_argv_has_no_host(self) -> None:
        # grok execs the hook path directly and passes the host through the hook's env map
        payload = self.tool("spawn_subagent", {"subagent_type": "scout"}, subagentType="executor")
        proc = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload).encode(),
                              capture_output=True, timeout=30,
                              env=self.env(SHOAL_GUARD="enforce", SHOAL_GUARD_HOST="grok"))
        self.assertEqual(json.loads(proc.stdout)["decision"], "deny")
        proc = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload).encode(),
                              capture_output=True, timeout=30, env=self.env(SHOAL_GUARD="enforce"))
        self.assertEqual((proc.returncode, proc.stdout), (0, b""))


class GrokGuardTests(CliCase):
    """guard-every-gate S4: shapes from tests/fixtures/grok_guard_event_shapes.json, run through the real script."""

    ENV = {"SHOAL_GUARD_R1": ""}  # the host default (strict); CliCase pins `classified`

    def common(self, name, **kw):
        return {"hookEventName": name, "sessionId": "gs-main", "cwd": self.work, "permissionMode": "default", **kw}

    def prompt(self, text="hello", prompt_id="gp-1"):
        return self.common("user_prompt_submit", promptId=prompt_id, prompt=text)

    def tool(self, name, tool_input, sid="gs-main", **kw):
        return self.common("pre_tool_use", toolName=name, toolInput=tool_input, toolUseId="u1", **{**kw, "sessionId": sid})

    def start(self, role, agent="gs-sub1"):
        return self.common("subagent_start", subagentId=agent, subagentType=role, description="d")

    def grok(self, payload, **env):
        return self.run_guard("grok", payload, **{**self.ENV, **env})

    def denied(self, out):
        return json.loads(out)["decision"] == "deny" if out else False

    def test_recorded_shapes_are_accepted(self) -> None:
        shell = guard.adapt_grok(self.tool("run_terminal_command", {"command": "echo x > a", "description": "d"}))
        self.assertEqual((shell["tool_kind"], shell["command"], shell["is_subagent"]), ("shell", "echo x > a", False))
        self.assertEqual(guard.adapt_grok(self.tool("run_terminal_command", {"description": "d"}))["tool_kind"], "other")
        start = guard.adapt_grok(self.start("applier"))
        self.assertEqual((start["kind"], start["session_id"], start["role"], start["agent_id"], start["is_subagent"], start["turn_id"]),
                         ("subagent_start", "gs-main", "applier", "gs-sub1", False, None))
        stop = guard.adapt_grok(self.common("stop", reason="end_turn", promptId="gp-1", stopHookActive=False))
        self.assertEqual((stop["kind"], stop["turn_id"], stop["stop_hook_active"]), ("stop", "gp-1", False))
        self.assertIsNone(guard.adapt_grok(self.common("stop", reason="shutdown", stopHookActive=False)))
        self.assertIsNone(guard.adapt_grok(self.common("stop", stopHookActive=False)))
        self.assertIsNone(guard.adapt_grok(self.common("stop", reason="end_turn", promptId="p", subagentType="applier")))
        self.assertIsNone(guard.adapt_grok(self.common("subagent_stop", subagentId="x")))

    def test_main_edit_and_shell_write_are_denied_by_default_and_a_started_write_role_unlocks(self) -> None:
        self.grok(self.prompt())
        write = self.tool("write", {"file_path": "src/a.py", "content": "x"})
        shell = self.tool("run_terminal_command", {"command": "echo x > src/a.py", "description": "d"})
        for payload in (write, self.tool("search_replace", {"file_path": "src/a.py"}), shell):
            self.assertTrue(self.denied(self.grok(payload)), payload["toolName"])
        self.assertEqual(self.grok(self.tool("run_terminal_command", {"command": "ls", "description": "d"})), "")
        self.assertEqual(self.grok(self.tool("spawn_subagent", {"subagent_type": "applier", "prompt": "p"})), "")
        self.assertTrue(self.denied(self.grok(write)))  # the dispatch call alone does not unlock
        self.assertEqual(self.grok(self.start("applier")), "")
        self.assertEqual(self.grok(write), "")
        self.assertEqual(self.grok(shell), "")

    def test_subagent_events_resolve_through_the_start_record(self) -> None:
        self.grok(self.prompt())
        self.grok(self.start("applier", "gs-sub1"))
        self.grok(self.start("general", "gs-sub2"))
        edit = {"file_path": "src/a.py", "content": "x"}
        self.assertEqual(self.grok(self.tool("write", edit, sid="gs-sub1", subagentType="applier")), "")
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-sub2", subagentType="general"))))
        self.assertTrue(self.denied(self.grok(self.tool(
            "run_terminal_command", {"command": "echo x > src/a.py", "description": "d"}, sid="gs-sub2", subagentType="general"))))
        # a generic subagent whose own events carry no subagentType is still found by its session id
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-sub2"))))
        self.assertEqual(self.grok(self.tool("write", {"file_path": "/tmp/x"}, sid="gs-sub2", subagentType="general")), "")
        self.assertEqual(self.grok(self.tool("write", edit, sid="gs-sub2", subagentType="general"), SHOAL_GUARD_WRITE_AGENTS="general"), "")
        # no record (the start event was missed): the role rules still apply, nothing releases it
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-lost", subagentType="general"))))
        self.assertEqual(self.grok(self.tool("write", edit, sid="gs-lost", subagentType="applier")), "")
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-lost", subagentType="verifier"))))
        self.assertTrue(self.denied(self.grok(self.tool("spawn_subagent", {"subagent_type": "scout"}, sid="gs-sub1", subagentType="applier"))))

    def test_direct_turn_releases_main_and_the_subagents_started_in_it(self) -> None:
        edit = {"file_path": "src/a.py", "content": "x"}
        self.grok(self.prompt("fix it #direct", "gp-1"))
        self.assertEqual(self.grok(self.tool("write", edit)), "")
        self.grok(self.start("general", "gs-sub1"))
        self.grok(self.prompt("next", "gp-2"))
        self.grok(self.start("general", "gs-sub2"))
        self.assertTrue(self.denied(self.grok(self.tool("write", edit))))
        self.assertEqual(self.grok(self.tool("write", edit, sid="gs-sub1", subagentType="general")), "")
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-sub2", subagentType="general"))))
        self.assertTrue(self.denied(self.grok(self.tool("write", edit, sid="gs-sub3", subagentType="general"))))

    def test_agent_record_keeps_the_last_64(self) -> None:
        self.grok(self.prompt())
        for n in range(70):
            self.grok(self.start("general", "gs-a%d" % n))
        record = json.loads(Path(self.guard_dir, "state", "grok.agents.json").read_text(encoding="utf-8"))["agents"]
        self.assertEqual((len(record), record[0]["id"], record[-1]["id"]), (64, "gs-a6", "gs-a69"))
        self.assertEqual(record[-1], {"id": "gs-a69", "session": "gs-main", "role": "general", "direct": False})
        self.grok(self.start("applier", "gs-a69"))  # restarting an id replaces it
        record = json.loads(Path(self.guard_dir, "state", "grok.agents.json").read_text(encoding="utf-8"))["agents"]
        self.assertEqual((len(record), record[-1]["role"]), (64, "applier"))

    def test_stop_logs_would_block_by_default_and_blocks_only_when_asked(self) -> None:
        stop = self.common("stop", reason="end_turn", promptId="gp-1", stopHookActive=False)
        self.grok(self.prompt())
        self.grok(self.tool("spawn_subagent", {"subagent_type": "executor"}))
        self.grok(self.start("executor"))
        self.assertEqual(self.grok(stop), "")
        self.assertEqual((self.log_records()[-1]["decision"], self.log_records()[-1]["rule"]), ("would_block", "STOP"))
        self.assertEqual(self.grok(self.common("stop", reason="shutdown", stopHookActive=False)), "")
        out = json.loads(self.grok(stop, SHOAL_GUARD_STOP="enforce"))
        self.assertEqual(out["decision"], "block")
        self.assertEqual(self.grok(stop, SHOAL_GUARD_STOP="enforce"), "")  # one block per turn
        self.assertEqual(self.grok(self.common("stop", reason="end_turn", promptId="gp-1", stopHookActive=True),
                                   SHOAL_GUARD_STOP="enforce"), "")

    def test_mode_override_to_shadow_denies_nothing(self) -> None:
        self.grok(self.prompt(), SHOAL_GUARD="shadow")
        self.assertEqual(self.grok(self.tool("write", {"file_path": "src/a.py"}), SHOAL_GUARD="shadow"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "would_deny")


class AgyAdapterTests(CliCase):
    def env(self, **extra: str) -> dict:
        return super().env(**{"SHOAL_GUARD_R1": "", **extra})  # the host default (strict)

    @staticmethod
    def pre_invocation(n=0, steps=0, **kw):
        return {"conversationId": "conv-1", "invocationNum": n, "initialNumSteps": steps, **kw}

    @staticmethod
    def tool(name, args, **kw):
        return {"conversationId": "conv-1", "toolCall": {"name": name, "args": args}, **kw}

    @staticmethod
    def subagents(*roles):
        return {"Subagents": [{"Model": "inherit", "Prompt": "p", "Role": r, "TypeName": r} for r in roles]}

    def test_normalizes(self) -> None:
        boundary = guard.adapt_agy(self.pre_invocation(0, 12))
        self.assertEqual((boundary["kind"], boundary["session_id"], boundary["turn_id"]), ("turn_boundary", "conv-1", "conv-1:12"))
        for n in (1, 2, 7):  # later model calls inside the same turn are not boundaries
            self.assertIsNone(guard.adapt_agy(self.pre_invocation(n, 12)))
        self.assertIsNone(guard.adapt_agy({"conversationId": "c", "invocationNum": True}))
        self.assertEqual(guard.adapt_agy({"conversationId": "c", "invocationNum": 0, "initialNumSteps": 0})["turn_id"], "c:0")
        self.assertIsNone(guard.adapt_agy({"conversationId": "c", "invocationNum": 0})["turn_id"])
        write = guard.adapt_agy(self.tool("write_to_file", {"TargetFile": "/r/a", "CodeContent": "x"}))
        self.assertEqual((write["kind"], write["tool_kind"], write["paths"], write["turn_id"]), ("tool", "edit", ["/r/a"], None))
        replace = guard.adapt_agy(self.tool("multi_replace_file_content", {"TargetFile": "/r/b"}))
        self.assertEqual((replace["tool_kind"], replace["paths"]), ("edit", ["/r/b"]))
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", self.subagents("applier")))["dispatched_role"], "applier")
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", {"Subagents": [{"Role": "executor"}]}))["dispatched_role"], "executor")
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", self.subagents("executor", "scout")))["dispatched_role"], "scout")
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", self.subagents("executor", "applier")))["dispatched_role"], "executor")
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", {}))["dispatched_role"], None)
        self.assertEqual(guard.adapt_agy(self.tool("invoke_subagent", {"Subagents": []}))["dispatched_role"], None)
        self.assertEqual(guard.adapt_agy(self.tool("run_command", {}))["tool_kind"], "other")
        self.assertFalse(guard.adapt_agy(self.tool("write_to_file", {"TargetFile": "/r/a"}))["is_subagent"])
        self.assertIsNone(guard.adapt_agy({"conversationId": "c"}))

    def test_default_enforce_denies_a_main_edit_and_shadow_only_logs(self) -> None:
        self.run_guard("agy", self.pre_invocation(0, cwd=self.work), event="PreInvocation")
        edit = self.tool("write_to_file", {"TargetFile": self.path("a.py")}, workspacePaths=[self.work])
        out = json.loads(self.run_guard("agy", edit, event="PreToolUse"))
        self.assertEqual(out["decision"], "deny")
        self.assertNotIn("#direct", out["reason"])  # agy's PreInvocation carries no prompt text
        self.assertIn("SHOAL_GUARD_DIRECT=1", out["reason"])
        record = self.log_records()[-1]
        self.assertEqual((record["decision"], record["rule"], record["mode"], record["host"]), ("deny", "R1", "enforce", "agy"))
        self.assertEqual(self.run_guard("agy", edit, event="PreToolUse", SHOAL_GUARD="shadow"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "would_deny")

    def test_event_name_comes_from_the_registration(self) -> None:
        self.assertEqual(guard.adapt_agy({"conversationId": "c", "workspacePaths": ["/w"]}, "SessionStart")["kind"], "session_start")
        self.assertEqual(guard.adapt_agy({"conversationId": "c", "workspacePaths": ["/w"]}, "SessionStart")["workspace"], "/w")
        stop = guard.adapt_agy({"conversationId": "c", "fullyIdle": True, "executionNum": 1}, "Stop")
        self.assertEqual((stop["kind"], stop["fully_idle"], stop["stop_hook_active"]), ("stop", True, False))
        self.assertIsNone(guard.adapt_agy({"conversationId": "c", "invocationNum": 1, "initialNumSteps": 0}, "PreInvocation"))
        self.assertIsNone(guard.adapt_agy({"conversationId": "c"}, "PreToolUse"))  # named PreToolUse, but no toolCall
        self.assertIsNone(guard.adapt_agy(self.tool("write_to_file", {"TargetFile": "/r/a"}), "PostToolUse"))  # not an agy event we use
        self.assertEqual(guard.adapt_agy(self.tool("write_to_file", {"TargetFile": "/r/a"}), "PreToolUse")["tool_kind"], "edit")
        self.assertIsNone(guard.adapt_agy({"conversationId": "c"}))  # an old registration: no name, no shape
        shell = guard.adapt_agy(self.tool("run_command", {"CommandLine": "echo x > a", "Cwd": "/w"}), "PreToolUse")
        self.assertEqual((shell["tool_kind"], shell["command"], shell["cwd"]), ("shell", "echo x > a", "/w"))
        listed = guard.adapt_agy(self.tool("invoke_subagent", self.subagents("applier", "scout")), "PreToolUse")
        self.assertEqual(listed["dispatched_roles"], ["applier", "scout"])

    def test_old_registration_without_event_name_still_evaluated(self) -> None:
        self.run_guard("agy", self.pre_invocation(0, cwd=self.work))  # no --event
        edit = self.tool("write_to_file", {"TargetFile": self.path("a.py")}, cwd=self.work)
        self.assertEqual(json.loads(self.run_guard("agy", edit))["decision"], "deny")

    def test_env_event_name_is_accepted_too(self) -> None:
        self.run_guard("agy", {"conversationId": "conv-1", "workspacePaths": [self.work]}, SHOAL_GUARD_EVENT="SessionStart")
        self.assertEqual(self.log_records()[-1]["rule"], "conversation_main")

    def test_subagent_conversation_is_inferred_from_order_and_judged_by_role(self) -> None:
        wp = [self.work]
        self.run_guard("agy", {"conversationId": "m", "workspacePaths": wp}, event="SessionStart")
        self.run_guard("agy", self.pre_invocation(0, conversationId="m", workspacePaths=wp), event="PreInvocation")
        self.run_guard("agy", self.tool("invoke_subagent", self.subagents("scout"), conversationId="m", workspacePaths=wp),
                       event="PreToolUse")
        self.run_guard("agy", {"conversationId": "s", "workspacePaths": wp}, event="SessionStart")
        edit = self.tool("write_to_file", {"TargetFile": self.path("a.py")}, conversationId="s", workspacePaths=wp)
        out = json.loads(self.run_guard("agy", edit, event="PreToolUse"))
        self.assertEqual(out["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "E1")
        record = json.loads(Path(self.guard_dir, "state", "agy.conversations.json").read_text(encoding="utf-8"))
        self.assertEqual([(c["id"], c["kind"], c["role"]) for c in record["conversations"]], [("m", "main", ""), ("s", "sub", "scout")])
        self.assertEqual(record["pending"], [])

    def test_dispatch_alone_does_not_unlock_but_a_started_write_role_does(self) -> None:
        wp = [self.work]
        self.run_guard("agy", self.pre_invocation(0, conversationId="m"), event="PreInvocation")
        self.run_guard("agy", self.tool("invoke_subagent", self.subagents("executor"), conversationId="m", workspacePaths=wp),
                       event="PreToolUse")
        edit = self.tool("write_to_file", {"TargetFile": self.path("a.py")}, conversationId="m", cwd=self.work)
        self.assertEqual(json.loads(self.run_guard("agy", edit, event="PreToolUse"))["decision"], "deny")
        self.run_guard("agy", {"conversationId": "s", "workspacePaths": wp}, event="SessionStart")
        self.assertEqual(self.run_guard("agy", edit, event="PreToolUse"), "")
        self.assertEqual(self.log_records()[-1]["rule"], "dispatched")

    def test_deny_output_shape(self) -> None:
        self.assertEqual(json.loads(guard.deny_output("agy", "why")), {"decision": "deny", "reason": "why"})
        self.assertEqual(json.loads(guard.deny_output("grok", "why")), {"decision": "deny", "reason": "why"})
        claude = json.loads(guard.deny_output("claude", "why"))["hookSpecificOutput"]
        self.assertEqual(claude, {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "why"})
        self.assertEqual(json.loads(guard.deny_output("codex", "why")), json.loads(guard.deny_output("claude", "why")))

    def test_unlock_survives_later_model_calls_of_the_turn(self) -> None:
        self.run_guard("agy", self.pre_invocation(0, conversationId="m"), event="PreInvocation")
        self.run_guard("agy", self.tool("invoke_subagent", self.subagents("executor", "applier"), conversationId="m"),
                       event="PreToolUse")
        self.run_guard("agy", {"conversationId": "s1"}, event="SessionStart")
        self.run_guard("agy", self.pre_invocation(1, conversationId="m"), event="PreInvocation")  # state kept
        self.run_guard("agy", self.tool("write_to_file", {"TargetFile": self.path("a")}, conversationId="m", cwd=self.work),
                       event="PreToolUse")
        self.assertEqual(self.log_records()[-1]["rule"], "dispatched")
        self.run_guard("agy", self.pre_invocation(0, steps=9, conversationId="m"), event="PreInvocation")  # next turn
        out = self.run_guard("agy", self.tool("write_to_file", {"TargetFile": self.path("b")}, conversationId="m", cwd=self.work),
                             event="PreToolUse")
        self.assertEqual(json.loads(out)["decision"], "deny")

    def test_mixed_dispatch_leaves_the_class_unknown_and_is_not_denied(self) -> None:
        self.run_guard("agy", self.pre_invocation(0, conversationId="m"), event="PreInvocation")
        self.run_guard("agy", self.tool("invoke_subagent", self.subagents("applier", "scout"), conversationId="m"),
                       event="PreToolUse")
        self.run_guard("agy", {"conversationId": "s1"}, event="SessionStart")
        edit = self.tool("write_to_file", {"TargetFile": self.path("a")}, conversationId="s1", cwd=self.work)
        self.assertEqual(self.run_guard("agy", edit, event="PreToolUse"), "")
        self.assertEqual(self.log_records()[-1]["skip_reason"], "would_deny_unknown_class")

    def test_stop_logs_would_block_for_main_when_fully_idle_and_blocks_only_on_request(self) -> None:
        self.run_guard("agy", self.pre_invocation(0, conversationId="m"), event="PreInvocation")
        self.run_guard("agy", self.tool("invoke_subagent", self.subagents("executor"), conversationId="m", workspacePaths=[self.work]),
                       event="PreToolUse")
        self.run_guard("agy", {"conversationId": "s", "workspacePaths": [self.work]}, event="SessionStart")
        stop = {"conversationId": "m", "executionNum": 1, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
        self.assertEqual(self.run_guard("agy", dict(stop, fullyIdle=False), event="Stop"), "")
        self.assertEqual(self.run_guard("agy", stop, event="Stop"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "would_block")
        out = json.loads(self.run_guard("agy", stop, event="Stop", SHOAL_GUARD_STOP="enforce"))
        self.assertEqual(out["decision"], "block")


class ChainCliTests(CliCase):
    """The guard chain through the real script: raw stdin to members, host-native deny output, fail-open."""

    MEMBER = str(ROOT / "tests" / "fixtures" / "chain" / "member.py")

    def configure(self, *modes: list) -> None:
        manifest = Path(self.home) / "chain.json"
        manifest.write_text(json.dumps({"chain": [
            {"name": "m%d" % i, "command": [sys.executable, self.MEMBER, *mode], "hosts": ["claude", "codex"], "order": i}
            for i, mode in enumerate(modes)]}), encoding="utf-8")
        self.chain_env = {"SHOAL_GUARD_CHAIN_FILE": str(manifest), "SHOAL_GUARD_CHAIN_TIMEOUT_MS": "1500"}

    def test_member_deny_uses_the_host_native_deny_output(self) -> None:
        self.configure(["deny", "stop right there"])
        out = json.loads(self.run_guard("claude", claude_tool("Read", {"file_path": "x"}, cwd=self.work), **self.chain_env))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecisionReason"], "m0: stop right there")

    def test_member_receives_the_raw_stdin_bytes(self) -> None:
        record = os.path.join(self.home, "seen.txt")
        self.configure(["record", record])
        raw = b'{"session_id": "sess-1",  "hook_event_name":"PreToolUse", "tool_name":"Read","tool_input":{},"cwd":%s}' % json.dumps(self.work).encode()
        self.assertEqual(self.run_guard("claude", raw, **self.chain_env), "")
        self.assertEqual(Path(record).read_bytes(), raw + b"\n")

    def test_member_failures_allow_and_log(self) -> None:
        self.configure(["exit1"], ["garbage"], ["sleep"])
        self.chain_env["SHOAL_GUARD_CHAIN_TIMEOUT_MS"] = "400"
        self.assertEqual(self.run_guard("claude", claude_tool("Read", {"file_path": "x"}, cwd=self.work), **self.chain_env), "")
        decisions = [r["decision"] for r in self.log_records("chain.jsonl")]
        self.assertEqual(decisions, ["chain_error", "chain_error", "chain_timeout"])
        self.assertTrue(all("ms" in r and r["member"].startswith("m") for r in self.log_records("chain.jsonl")))
        self.assertEqual([r for r in self.log_records() if str(r.get("decision", "")).startswith("chain_")], [])

    def test_manifest_record_without_dispatch_guard_runs_chain_only(self) -> None:
        # modular-install S3 switch + issue #3: members present -> chain-only; none for the host -> off
        self.configure(["deny", "stop right there"])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        payload = claude_tool("Read", {"file_path": "x"}, cwd=self.work)
        for modules in (["core", "host-claude", "dispatch-guard"], ["core", "host-claude"]):
            manifest.write_text(json.dumps({**doc, "claude": {"modules": modules, "version": "3.8.0"}}), encoding="utf-8")
            self.assertTrue(self.run_guard("claude", payload, **self.chain_env), modules)
        manifest.write_text(json.dumps({"chain": [], "claude": {"modules": ["core"], "version": "3.8.0"}}), encoding="utf-8")
        self.assertEqual(self.run_guard("claude", payload, **self.chain_env), "")
        # a record for another host does not switch this host off
        manifest.write_text(json.dumps({**doc, "opencode": {"modules": ["core", "host-opencode"], "version": "3.8.0"}}), encoding="utf-8")
        self.assertTrue(self.run_guard("claude", payload, **self.chain_env))
        self.assertFalse(guard.dispatch_guard_selected("opencode", {"SHOAL_GUARD_CHAIN_FILE": str(manifest)}, Path(self.home)))

    def event_payload(self, name: str, **extra: Any) -> dict:
        return {"hook_event_name": name, "session_id": "sess-1", "cwd": self.work, **extra}

    def test_tools_filter_only_tool_events_with_a_tool_name(self) -> None:
        record = Path(self.home) / "seen.txt"
        self.configure(["record", str(record)])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        doc["chain"][0]["events"] = list(guard.CHAIN_EVENTS)

        def started(host: str, name: str, **extra: Any) -> bool:
            record.unlink(missing_ok=True)
            self.run_guard(host, self.event_payload(name, **extra), SHOAL_GUARD_R1="off", **self.chain_env)
            return record.exists()

        shell = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
        edit = {"tool_name": "Edit", "tool_input": {"file_path": "a.md"}}
        patch = {"tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch\n*** Update File: a.md\n*** End Patch"}}
        for tools in (None, ["Edit", "apply_patch"]):
            if tools:
                doc["chain"][0]["tools"] = tools
            manifest.write_text(json.dumps(doc), encoding="utf-8")
            for name in ("PreToolUse", "PostToolUse"):
                with self.subTest(tools=tools, event=name):
                    self.assertEqual(started("claude", name, **shell), tools is None)
                    self.assertEqual(started("codex", name, turn_id="t1", **shell), tools is None)
                    self.assertTrue(started("claude", name, **edit))
                    self.assertTrue(started("codex", name, turn_id="t1", **patch))
            with self.subTest(tools=tools):
                self.assertTrue(started("claude", "PreToolUse", tool_input={}))
                self.assertTrue(started("claude", "PostToolUse", tool_input={}))
                self.assertTrue(started("claude", "UserPromptSubmit", prompt="hi", prompt_id="p1"))
                self.assertTrue(started("claude", "SessionEnd"))
                self.assertTrue(started("claude", "Stop", stop_hook_active=False))
                self.assertTrue(started("claude", "Stop", stop_hook_active=False, tool_name="Bash"))

    def test_context_becomes_additional_context_on_claude_events_only(self) -> None:
        self.configure(["context", "mind the style"])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        doc["chain"][0]["events"] = ["PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionEnd", "Stop"]
        manifest.write_text(json.dumps(doc), encoding="utf-8")
        cases = (("PreToolUse", {"tool_name": "Read", "tool_input": {}}), ("PostToolUse", {"tool_name": "Edit", "tool_input": {"file_path": "a"}}),
                 ("UserPromptSubmit", {"prompt": "hi", "prompt_id": "p1"}))
        for name, extra in cases:
            out = json.loads(self.run_guard("claude", self.event_payload(name, **extra), **self.chain_env))
            self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": name, "additionalContext": "mind the style"}}, name)
        for name in ("SessionEnd", "Stop"):  # Claude has no additionalContext there: log only
            self.assertEqual(self.run_guard("claude", self.event_payload(name, stop_hook_active=True), **self.chain_env), "")
        self.assertIn("chain_context", [r["decision"] for r in self.log_records("chain.jsonl")])
        for host_name, extra in (("codex", {"tool_name": "Read", "tool_input": {}, "turn_id": "t"}),):
            doc["chain"][0]["hosts"] = ["codex"]
            manifest.write_text(json.dumps(doc), encoding="utf-8")
            self.assertEqual(self.run_guard(host_name, self.event_payload("PreToolUse", **extra), **self.chain_env), "")

    def test_post_tool_use_edit_and_session_end_reach_only_subscribers(self) -> None:
        record = os.path.join(self.home, "seen.txt")
        self.configure(["record", record])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        post = self.event_payload("PostToolUse", tool_name="Edit", tool_input={"file_path": "a"})
        end = self.event_payload("SessionEnd")
        self.assertEqual(self.run_guard("claude", post, **self.chain_env), "")
        self.assertEqual(self.run_guard("claude", end, **self.chain_env), "")
        self.assertFalse(os.path.exists(record))
        doc["chain"][0]["events"] = ["PostToolUse", "SessionEnd"]
        manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.run_guard("claude", post, **self.chain_env)
        self.run_guard("claude", end, **self.chain_env)
        self.assertEqual(len(Path(record).read_text(encoding="utf-8").splitlines()), 2)

    def test_event_nobody_needs_exits_fast_without_state_or_spawn(self) -> None:
        record = os.path.join(self.home, "seen.txt")
        self.configure(["record", record])  # a default (PreToolUse) member
        for payload in (self.event_payload("PostToolUse", tool_name="Edit", tool_input={}), self.event_payload("SessionEnd")):
            self.assertEqual(self.run_guard("claude", payload, **self.chain_env), "")
        self.assertFalse(os.path.exists(record))
        self.assertFalse(os.path.exists(self.state))
        raw = json.dumps(self.event_payload("PostToolUse", tool_name="Edit", tool_input={})).encode()
        env = self.env(**self.chain_env)
        started = time.monotonic()
        runs = 5
        for _ in range(runs):
            subprocess.run([sys.executable, str(GUARD), "--host", "claude"], input=raw, capture_output=True, env=env, timeout=30)
        guard_ms = (time.monotonic() - started) * 1000 / runs
        started = time.monotonic()
        for _ in range(runs):
            subprocess.run([sys.executable, "-c", "pass"], capture_output=True, env=env, timeout=30)
        base_ms = (time.monotonic() - started) * 1000 / runs
        print("\nfast-exit PostToolUse(Edit): %.1f ms per run, bare python %.1f ms" % (guard_ms, base_ms), file=sys.stderr)
        self.assertLess(guard_ms, base_ms + 250)

    def test_member_output_over_the_cap_is_chain_error_and_stops_the_member(self) -> None:
        env = dict(os.environ)
        called = guard._chain_call([sys.executable, self.MEMBER, "flood"], b"{}", env, 10000)
        self.assertEqual(called["outcome"], "chain_error")

    def test_first_deny_stops_later_members_even_on_log_only_events(self) -> None:
        record = os.path.join(self.home, "seen.txt")
        self.configure(["deny", "no"], ["record", record])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        for m in doc["chain"]:
            m["events"] = ["PostToolUse"]
        manifest.write_text(json.dumps(doc), encoding="utf-8")
        post = self.event_payload("PostToolUse", tool_name="Edit", tool_input={"file_path": "a"})
        self.assertEqual(self.run_guard("claude", post, **self.chain_env), "")  # log only: no block
        self.assertFalse(os.path.exists(record))
        self.assertEqual([r["decision"] for r in self.log_records("chain.jsonl")], ["chain_deny"])

    def test_numeric_version_is_reported_and_non_scalars_dropped(self) -> None:
        self.configure(["report_num"])
        self.run_guard("claude", claude_tool("Read", {"file_path": "x"}, cwd=self.work), **self.chain_env)
        reports = [r for r in self.log_records("chain.jsonl") if r.get("decision") == "chain_report"]
        self.assertEqual([r["reason"] for r in reports], ["id=fx-num version=1"])

    @unittest.skipIf(os.name == "nt", "FIFO and uid ownership are POSIX-only")
    def test_fifo_manifest_does_not_block_and_guard_stays_on(self) -> None:
        # issue #26: a FIFO at the manifest path used to block the open forever
        fifo = os.path.join(self.home, "chain.fifo")
        os.mkfifo(fifo)
        env = {"SHOAL_GUARD_CHAIN_FILE": fifo}
        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.write_turn("sess-1", "p-1", "judgment")
        payload = json.dumps(claude_tool("Edit", {"file_path": "a.py"}, cwd=self.work)).encode()
        started = time.monotonic()
        proc = subprocess.run([sys.executable, str(GUARD), "--host", "claude"], input=payload,
                              capture_output=True, env=self.env(**env), timeout=5)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(guard.chain_members("claude", env, Path(self.home)), [])
        self.assertTrue(guard.dispatch_guard_selected("claude", env, Path(self.home)))

    @unittest.skipIf(os.name == "nt", "FIFO and uid ownership are POSIX-only")
    def test_foreign_owned_manifest_is_refused(self) -> None:
        # issue #26: a manifest owned by another uid must not supply chain members or switch the guard off
        self.configure(["deny", "stop right there"])
        manifest = Path(self.chain_env["SHOAL_GUARD_CHAIN_FILE"])
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.write_text(json.dumps({**doc, "claude": {"modules": ["core"], "version": "3.8.0"}}), encoding="utf-8")
        env, home = self.chain_env, Path(self.home)
        self.assertEqual(len(guard.chain_members("claude", env, home)), 1)
        real_fstat = os.fstat

        def foreign(fd: int) -> os.stat_result:
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, *st[5:10]))

        with mock.patch.object(guard.os, "fstat", side_effect=foreign):
            self.assertEqual(guard.chain_members("claude", env, home), [])
            self.assertTrue(guard.dispatch_guard_selected("claude", env, home))

    def test_no_manifest_changes_nothing(self) -> None:
        self.assertEqual(self.run_guard("claude", claude_tool("Read", {"file_path": "x"}, cwd=self.work)), "")
        self.assertEqual([r for r in self.log_records("chain.jsonl")], [])


class RobustnessTests(CliCase):
    def test_bad_input_exits_zero_silently(self) -> None:
        for raw in (b"", b"not json", b"[1,2]", b"null", b"\xff\xfe"):
            self.assertEqual(self.run_guard("claude", raw), "")

    def test_oversize_payload_skipped_with_reason(self) -> None:
        raw = json.dumps(claude_tool("Edit", {"file_path": "a", "new_string": "x" * (guard.MAX_INPUT_BYTES + 10)})).encode()
        self.assertEqual(self.run_guard("claude", raw), "")
        self.assertEqual(self.log_records()[-1]["skip_reason"], "oversize_payload")

    def test_non_object_payload_logs_bad_payload(self) -> None:
        self.run_guard("claude", b"[1,2]")
        self.assertEqual(self.log_records()[-1]["skip_reason"], "bad_payload")

    def test_unknown_or_missing_host_exits_zero(self) -> None:
        for argv in ([], ["--host", "nope"], ["--host"]):
            proc = subprocess.run([sys.executable, str(GUARD), *argv], input=b"{}", capture_output=True, env=self.env(), timeout=30)
            self.assertEqual((proc.returncode, proc.stdout), (0, b""))

    def test_exception_fails_open_and_logs_skip_reason(self) -> None:
        env = self.env()
        raw = json.dumps(claude_tool("Edit", {"file_path": "a"}, cwd=self.work)).encode()
        with mock.patch.object(guard, "evaluate", side_effect=RuntimeError("boom")):
            self.assertIsNone(guard.run("claude", raw, env))
        self.assertEqual(self.log_records()[-1]["skip_reason"], "exception")

    def test_nul_byte_path_fails_open(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        out = self.run_guard("claude", claude_tool("Edit", {"file_path": "a\u0000b"}, cwd=self.work))
        self.assertEqual(out, "")
        self.assertEqual(self.log_records()[-1]["skip_reason"], "exception")

    def test_log_rotates_once_past_one_mib(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        path = Path(self.guard_dir) / "guard.jsonl"
        rotated = Path(self.guard_dir) / "guard.jsonl.1"
        rotated.write_text("old", encoding="utf-8")
        path.write_text("x" * (guard.MAX_LOG_BYTES + 1), encoding="utf-8")
        self.run_guard("claude", claude_tool("Edit", {"file_path": "a"}, cwd=self.work))
        self.assertEqual(rotated.stat().st_size, guard.MAX_LOG_BYTES + 1)
        self.assertLess(path.stat().st_size, 4096)
        self.assertTrue(self.log_records())
        self.assertEqual(sorted(p.name for p in Path(self.guard_dir).glob("guard.jsonl*")), ["guard.jsonl", "guard.jsonl.1"])

    def test_chain_records_go_to_chain_jsonl_not_guard_jsonl(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work))
        self.run_guard("claude", claude_tool("Edit", {"file_path": "a"}, cwd=self.work))
        self.assertTrue(self.log_records())
        self.assertFalse(os.path.exists(os.path.join(self.guard_dir, "chain.jsonl")))
        guard._append_log(Path(self.guard_dir), {"host": "claude", "decision": "chain_allow", "rule": "chain", "member": "m0"})
        guard._append_log(Path(self.guard_dir), {"host": "claude", "decision": "deny", "rule": "chain", "reason": "m0: no"})
        self.assertEqual([r["decision"] for r in self.log_records("chain.jsonl")], ["chain_allow"])
        self.assertNotIn("chain_allow", [r["decision"] for r in self.log_records()])
        self.assertEqual(self.log_records()[-1]["decision"], "deny")

    def test_chain_log_rotates_once_on_its_own(self) -> None:
        gdir = Path(self.guard_dir)
        gdir.mkdir(parents=True, exist_ok=True)
        path, rotated = gdir / "chain.jsonl", gdir / "chain.jsonl.1"
        path.write_text("x" * (guard.MAX_LOG_BYTES + 1), encoding="utf-8")
        guard._append_log(gdir, {"host": "claude", "decision": "chain_allow", "rule": "chain"})
        self.assertEqual(rotated.stat().st_size, guard.MAX_LOG_BYTES + 1)
        self.assertLess(path.stat().st_size, 4096)
        self.assertFalse((gdir / "guard.jsonl").exists())

    def test_off_mode_creates_nothing(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD="off")
        self.assertFalse(os.path.exists(self.state))

    def test_resolve_mode(self) -> None:
        self.assertEqual(guard.resolve_mode("claude", {}), "enforce")
        self.assertEqual(guard.resolve_mode("codex", {}), "enforce")
        self.assertEqual(guard.resolve_mode("codex", {"SHOAL_GUARD": "shadow"}), "shadow")
        self.assertEqual(guard.resolve_mode("codex", {"SHOAL_GUARD": "off"}), "off")
        self.assertEqual(guard.resolve_mode("agy", {}), "enforce")
        self.assertEqual(guard.resolve_mode("agy", {"SHOAL_GUARD": "enforce"}), "enforce")
        self.assertEqual(guard.resolve_mode("agy", {"SHOAL_GUARD": "shadow"}), "shadow")
        self.assertEqual(guard.resolve_mode("agy", {"SHOAL_GUARD": "off"}), "off")
        self.assertEqual(guard.resolve_mode("claude", {"SHOAL_GUARD": "shadow"}), "shadow")


class LaneAdapterTests(CliCase):
    """Dispatch lanes: where each host's adapter reads the label, and the real script's deny, per host payload shape."""

    def test_adapters_read_the_label_text(self) -> None:
        claude = guard.adapt_claude(claude_tool("Agent", {"subagent_type": "executor", "description": "[complex] fix: x"}, cwd=self.work))
        self.assertEqual(claude["dispatch_desc"], "[complex] fix: x")
        self.assertIsNone(guard.adapt_claude(claude_tool("Workflow", {"description": "[fast] x"}, cwd=self.work))["dispatch_desc"])
        codex = guard.adapt_codex(CodexAdapterTests.tool("spawn_agent", {"agent_type": "executor", "task_name": "t", "message": "[complex] do"}))
        self.assertEqual(codex["dispatch_desc"], "[complex] do")  # task_name has no label: message is read
        codex = guard.adapt_codex(CodexAdapterTests.tool("spawn_agent", {"agent_type": "applier", "task_name": "[fast] t", "message": "m"}))
        self.assertEqual(codex["dispatch_desc"], "[fast] t")
        codex = guard.adapt_codex(CodexAdapterTests.tool("spawn_agent", {"agent_type": "applier", "task_name": "t", "message": "m"}))
        self.assertEqual(codex["dispatch_desc"], "t")
        codex = guard.adapt_codex(CodexAdapterTests.tool(
            "collaborationspawn_agent",
            {"agent_type": "security-executor", "task_name": "rigorous_s_guard_fix", "message": "gAAAAencrypted"}))
        self.assertEqual(codex["dispatch_desc"], "[rigorous:s] rigorous_s_guard_fix")
        grok = guard.adapt_grok(GrokAdapterTests.tool("spawn_subagent", {"subagent_type": "applier", "description": "[fast] x", "prompt": "p"}))
        self.assertEqual(grok["dispatch_desc"], "[fast] x")
        agy = guard.adapt_agy({"conversationId": "c1", "toolCall": {"name": "invoke_subagent", "args": {"Subagents": [
            {"TypeName": "executor", "Role": "[complex] a"}, {"TypeName": "applier"}]}}}, "PreToolUse")
        self.assertEqual((agy["dispatched_roles"], agy["dispatch_descs"]), (["executor", "applier"], ["[complex] a", None]))

    def lane(self, host, payload, **env):
        return self.run_guard(host, payload, **{"SHOAL_GUARD": "enforce", "SHOAL_GUARD_LANES": "on", "SHOAL_GUARD_R1": "", **env})

    def test_claude_denies_missing_and_mismatched_labels_with_the_mapping(self) -> None:
        out = self.lane("claude", claude_tool("Agent", {"subagent_type": "executor", "description": "fix: x"}, cwd=self.work))
        reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
        for word in ("[fast]", "[complex]", "[rigorous]", "applier", "executor", "security-executor"):
            self.assertIn(word, reason)
        out = self.lane("claude", claude_tool("Agent", {"subagent_type": "executor", "description": "[fast] fix: x"}, cwd=self.work))
        self.assertIn("Dispatch applier for [fast]", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])
        ok = self.lane("claude", claude_tool("Agent", {"subagent_type": "executor", "description": "[complex] fix: x"}, cwd=self.work))
        self.assertEqual(ok, "")
        self.assertEqual(self.lane("claude", claude_tool("Agent", {"subagent_type": "scout", "description": "look"}, cwd=self.work)), "")
        self.assertEqual(self.lane("claude", claude_tool("Agent", {"subagent_type": "executor", "description": "x"}, cwd=self.work),
                                   SHOAL_GUARD_LANES="off"), "")

    def test_codex_and_grok_deny_without_a_label(self) -> None:
        out = self.lane("codex", CodexAdapterTests.tool("spawn_agent", {"agent_type": "executor", "task_name": "t", "message": "m"}, cwd=self.work))
        self.assertIn("lane label", out)
        out = self.lane("codex", CodexAdapterTests.tool("spawn_agent", {"agent_type": "executor", "task_name": "t", "message": "[complex] m"}, cwd=self.work))
        self.assertEqual(out, "")
        self.assertEqual(self.lane("grok", GrokAdapterTests.tool("spawn_subagent", {"subagent_type": "applier", "description": "[fast] x"}, cwd=self.work)), "")

    def test_codex_task_name_lane_with_encrypted_message(self) -> None:
        def dispatch(role, task_name, message="gAAAAencrypted"):
            return self.lane("codex", CodexAdapterTests.tool(
                "collaborationspawn_agent", {"agent_type": role, "task_name": task_name, "message": message},
                cwd=self.work))

        self.assertEqual(dispatch("security-executor", "rigorous_s_guard_fix"), "")
        self.assertEqual(dispatch("sol-executor", "complex_m_guard_fix"), "")
        self.assertIn("does not match", dispatch("applier", "rigorous_s_guard_fix"))
        self.assertIn("invalid", dispatch("security-executor", "rigorous_x_guard_fix"))
        self.assertIn("invalid", dispatch("security-executor", "rigorous_x_guard_fix", "[rigorous:s] edit"))
        self.assertIn("lane label", dispatch("security-executor", "guard_fix"))
        self.assertIn("conflicts", dispatch("security-executor", "rigorous_s_guard_fix", "[fast:s] edit"))
        self.assertIn("conflicts", dispatch("security-executor", "rigorous_s_guard_fix", "[rigorous:m] edit"))
        self.assertEqual(dispatch("security-executor", "rigorous_s_guard_fix", "[rigorous:s] edit"), "")

    def test_autoroute_directive_dispatch_is_allowed_by_the_lane_rule(self) -> None:
        sys.path.insert(0, str(GUARD.parent))
        import shoal_autoroute_gate as gate

        for role in sorted(gate.AUTOMATIC_ROUTE_ROLES):
            task = re.search(r"task_name=(\w+)", gate._model_route_output(role)["reason"]).group(1)
            out = self.lane("codex", CodexAdapterTests.tool(
                "spawn_agent",
                {"agent_type": role, "task_name": task, "message": "gAAAAencrypted", "fork_turns": "none"},
                cwd=self.work))
            self.assertEqual(out, "", (role, task))


class ToolCapTests(CliCase):
    """Size-labelled tool-call budget (claude): lane suffix, dispatch -> SubagentStart link, count, deny after the cap."""

    def go(self, payload, **env) -> str:
        """One guard evaluation in this process (the budget fires once per tool call, so a loop of subprocesses is slow)."""
        return guard.run("claude", json.dumps(payload).encode(),
                         self.env(SHOAL_GUARD="enforce", SHOAL_GUARD_R1="", **env)) or ""

    def dispatch(self, role, desc, **env) -> str:
        return self.go(claude_tool("Agent", {"subagent_type": role, "description": desc}, cwd=self.work), **env)

    def start(self, role, agent, **env) -> None:
        self.go(claude_start("shoal:" + role, agent_id=agent, cwd=self.work), **env)

    def call(self, role, agent, **env) -> str:
        return self.go(claude_tool("Read", {"file_path": self.path("f")}, agent_id=agent, agent_type="shoal:" + role,
                                   cwd=self.work), **env)

    def first_deny(self, role, agent, limit, **env) -> int:
        """The 1-based index of the first denied call among `limit` calls, 0 when none was denied."""
        for n in range(1, limit + 1):
            if self.call(role, agent, **env):
                return n
        return 0

    def test_lane_suffix_parsing(self) -> None:
        for desc, label, size in (("[complex:s] fix: x", "complex", "s"), ("[fast:l] x", "fast", "l"),
                                  ("  [rigorous:m] x", "rigorous", "m"), ("[complex] fix: x", "complex", None)):
            self.assertEqual((guard.lane_label(desc), guard.lane_size(desc)), (label, size))
        self.assertIsNone(guard.lane_violation("executor", "[complex:s] fix: x"))
        self.assertIsNone(guard.lane_violation("shoal:applier", "[fast:l] x"))
        for bad in ("[complex:x] x", "[complex:] x", "[complex:sm] x", "[complex: s] x", "[complex:S] x"):
            self.assertEqual(guard.lane_violation("executor", bad)[0], "LANE_MISSING", bad)
        self.assertEqual(guard.lane_violation("executor", "[fast:s] x")[0], "LANE_MISMATCH")

    def test_claude_lane_check_takes_the_suffix_and_still_rejects_mismatches(self) -> None:
        lane = {"SHOAL_GUARD_LANES": "on"}
        self.assertEqual(self.dispatch("executor", "[complex:s] fix: x", **lane), "")
        self.assertIn("lane label", self.dispatch("executor", "[complex:x] fix: x", **lane))
        out = self.dispatch("executor", "[fast:s] fix: x", **lane)
        self.assertIn("Dispatch applier for [fast]", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_denies_exactly_after_the_labelled_cap(self) -> None:
        for suffix, cap in ((":s", 40), ("", 60), (":m", 60), (":l", 120)):
            agent = "ag%d" % cap + suffix[1:]
            self.dispatch("executor", "[complex%s] fix: x" % suffix)
            self.start("executor", agent)
            self.assertEqual(self.first_deny("executor", agent, cap + 1), cap + 1)
        entry = json.loads(Path(self.state, "shoal", "guard", "state", "sess-1.cap.json").read_text(encoding="utf-8"))
        self.assertEqual({k: (v["size"], v["cap"], v["n"]) for k, v in entry["agents"].items()},
                         {"ag40s": ("s", 40, 41), "ag60": ("m", 60, 61), "ag60m": ("m", 60, 61), "ag120l": ("l", 120, 121)})
        record = [r for r in self.log_records() if r.get("rule") == "CAP"][0]
        self.assertEqual((record["decision"], record["reason"], record["agent_id"]), ("deny", "size=s cap=40 count=41", "ag40s"))

    def test_deny_reason_asks_for_the_hand_back(self) -> None:
        self.dispatch("executor", "[complex:s] fix: x")
        self.start("executor", "ag1")
        for _ in range(40):
            self.call("executor", "ag1")
        reason = json.loads(self.call("executor", "ag1"))["hookSpecificOutput"]["permissionDecisionReason"]
        for word in ("budget", "40", "hand-back", "remains", "split"):
            self.assertIn(word, reason)
        zh = json.loads(self.call("executor", "ag1", SHOAL_GUARD_LANG="zh-TW"))["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("hand-back", zh)

    def test_fifo_links_each_start_to_the_oldest_dispatch_of_its_role(self) -> None:
        self.dispatch("executor", "[complex:l] fix: a")
        self.dispatch("applier", "[fast:s] fix: b")
        self.dispatch("executor", "[complex:s] fix: c")
        self.start("applier", "ap1")
        self.start("executor", "ex1")
        self.start("executor", "ex2")
        agents = json.loads(Path(self.state, "shoal", "guard", "state", "sess-1.cap.json").read_text(encoding="utf-8"))["agents"]
        self.assertEqual({k: v["cap"] for k, v in agents.items()}, {"ap1": 40, "ex1": 120, "ex2": 40})

    def test_a_running_record_with_a_retired_cap_restarts_on_the_role_default(self) -> None:
        self.dispatch("executor", "[complex:s] fix: x")
        self.start("executor", "ag1")
        path = Path(self.state, "shoal", "guard", "state", "sess-1.cap.json")
        state = json.loads(path.read_text(encoding="utf-8"))
        state["agents"]["ag1"].update(cap=20, n=20)  # written by a guard whose `:s` was 20
        path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.first_deny("executor", "ag1", 61), 61)
        entry = json.loads(path.read_text(encoding="utf-8"))["agents"]["ag1"]
        self.assertEqual((entry["size"], entry["cap"], entry["n"]), ("m", 60, 61))

    def test_missing_queue_falls_back_to_the_role_default(self) -> None:
        self.start("executor", "ex1")  # SubagentStart with nothing queued
        self.assertEqual(self.first_deny("executor", "ex1", 61), 61)
        self.assertEqual(self.first_deny("applier", "never-started", 61), 61)  # no SubagentStart at all

    def test_verify_and_read_only_roles_are_never_capped(self) -> None:
        for role in ("verifier", "watcher", "scout"):
            self.start(role, "v-" + role)
            self.assertEqual(self.first_deny(role, "v-" + role, 130), 0, role)
        self.assertFalse(Path(self.state, "shoal", "guard", "state", "sess-1.cap.json").exists())

    def test_security_executor_is_capped_only_with_a_size(self) -> None:
        self.dispatch("security-executor", "[rigorous] fix: a")
        self.start("security-executor", "se1")
        self.assertEqual(self.first_deny("security-executor", "se1", 130), 0)
        self.start("security-executor", "se2")  # nothing queued either
        self.assertEqual(self.first_deny("security-executor", "se2", 130), 0)
        self.dispatch("security-executor", "[rigorous:s] fix: b")
        self.start("security-executor", "se3")
        self.assertEqual(self.first_deny("security-executor", "se3", 50), 41)

    def test_off_switch_disables_the_cap(self) -> None:
        off = {"SHOAL_GUARD_TOOL_CAP": "off"}
        self.dispatch("executor", "[complex:s] fix: x", **off)
        self.start("executor", "ag1", **off)
        self.assertEqual(self.first_deny("executor", "ag1", 70, **off), 0)
        self.assertFalse(Path(self.state, "shoal", "guard", "state", "sess-1.cap.json").exists())

    def test_agent_map_is_bounded(self) -> None:
        for i in range(guard.AGENTS_MAX + 5):
            self.start("executor", "ag%d" % i)
        agents = json.loads(Path(self.state, "shoal", "guard", "state", "sess-1.cap.json").read_text(encoding="utf-8"))["agents"]
        self.assertEqual(len(agents), guard.AGENTS_MAX)
        self.assertNotIn("ag0", agents)


class EnforcementEveryOsTests(CliCase):
    """Runs on every OS, Windows included: the guard denies, keeps its state and honors the kill switches."""

    def declare(self, payload, **env) -> str:
        return self.run_guard("claude", payload, **{"SHOAL_GUARD": "enforce", "SHOAL_GUARD_R1": "declare", **env})

    def edit(self, name="a.py", **env) -> str:
        return self.declare(claude_tool("Edit", {"file_path": self.path(name)}, cwd=self.work), **env)

    def test_two_event_state_round_trip_never_fails_open(self) -> None:
        self.declare(claude_prompt(cwd=self.work))
        self.assertEqual(json.loads(self.edit())["hookSpecificOutput"]["permissionDecision"], "deny")
        self.declare(claude_tool("Agent", {"subagent_type": "executor"}, cwd=self.work))
        self.declare(claude_start("shoal:executor", cwd=self.work))
        self.assertEqual(self.edit(), "")
        self.assertTrue(Path(self.guard_dir, "state", "sess-1.json").is_file())
        records = self.log_records()
        self.assertEqual([r for r in records if r.get("decision") == "skip" or "skip_reason" in r], [], records)
        self.assertEqual([r["decision"] for r in records if r.get("tool") == "Edit"], ["deny", "allow"], records)

    def test_guard_off_is_silent_where_enforce_denies(self) -> None:
        self.declare(claude_prompt(cwd=self.work))
        self.assertIn("deny", self.edit())
        before = self.log_records()
        self.assertEqual(self.edit(SHOAL_GUARD="off"), "")
        self.assertEqual(self.log_records(), before)

    def test_direct_env_releases_the_edit_and_the_deny_names_the_exits(self) -> None:
        self.declare(claude_prompt(cwd=self.work))
        reason = json.loads(self.edit())["hookSpecificOutput"]["permissionDecisionReason"]
        for exit_ in ("shoal-direct", "#direct", "executor"):
            self.assertIn(exit_, reason)
        self.assertEqual(self.edit(SHOAL_GUARD_DIRECT="1"), "")
        self.assertEqual(self.log_records()[-1]["decision"], "allow")
        self.assertEqual(self.log_records()[-1]["rule"], "direct")


class GlobalDeferralTests(CliCase):
    """K4 on every OS: the plugin copy stays silent when the global hook already covers the event."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg = Path(self.home) / "claude config"
        self.cfg.mkdir()
        self.data = Path(self.home) / "xdg-data"
        self.script = self.data / "shoal" / "guard" / "shoal_guard.py"

    def global_env(self) -> dict:
        return {**self.env(), "XDG_DATA_HOME": str(self.data), "CLAUDE_CONFIG_DIR": str(self.cfg)}

    def install_global(self) -> bytes:
        self.script.parent.mkdir(parents=True)
        shutil.copy(GUARD, self.script)
        settings = install_hooks.apply_claude({}, install_hooks.command_for(self.script, "claude"))
        (self.cfg / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        return json.dumps(claude_prompt(cwd=self.work)).encode()

    def test_defers_when_global_hooks_cover_the_event(self) -> None:
        raw = self.install_global()
        self.assertTrue(guard.defer_to_global("claude", raw, self.global_env()))
        self.assertFalse(guard.defer_to_global("codex", raw, self.global_env()))
        self.script.unlink()
        self.assertFalse(guard.defer_to_global("claude", raw, self.global_env()))

    def test_defers_under_windows_semantics(self) -> None:
        raw = self.install_global()
        with mock.patch.object(guard, "WINDOWS", True):
            self.assertTrue(guard.defer_to_global("claude", raw, self.global_env()))
        import inspect
        self.assertNotIn("os.name", inspect.getsource(guard.defer_to_global))
        self.assertNotIn("WINDOWS", inspect.getsource(guard.defer_to_global))


class TempExemptionTests(CliCase):
    def test_env_temp_dirs_are_exempt_under_windows_semantics(self) -> None:
        with mock.patch.object(guard, "WINDOWS", True):
            for key in ("TMP", "TEMP", "TMPDIR"):
                root = self.path("only-" + key.lower())
                inside = guard.resolve_path(os.path.join(root, "a.txt"), self.work)
                self.assertTrue(guard.is_exempt(inside, "claude", {key: root}, Path(self.home)), key)


@unittest.skipUnless(os.name == "nt", "Windows path spellings")
class WindowsDecisionTests(CliCase):
    """The same file gets the same decision however Windows tooling spells it."""

    def spellings(self, name: str) -> list:
        native = self.path(name)
        git_bash = "/" + native[0].lower() + native[2:].replace("\\", "/")
        return [native, native.replace("\\", "/"), git_bash, "\\\\?\\" + native, native.upper()]

    def test_every_spelling_is_denied_with_the_same_reason(self) -> None:
        self.run_guard("claude", claude_prompt(cwd=self.work), SHOAL_GUARD="enforce", SHOAL_GUARD_R1="declare")
        reasons = set()
        for spelling in self.spellings("a.dat"):
            out = self.run_guard("claude", claude_tool("Edit", {"file_path": spelling}, cwd=self.work),
                                 SHOAL_GUARD="enforce", SHOAL_GUARD_R1="declare")
            body = json.loads(out)["hookSpecificOutput"]
            self.assertEqual(body["permissionDecision"], "deny", spelling)
            reasons.add(body["permissionDecisionReason"])
        self.assertEqual(reasons, {guard.MESSAGES["en"]["DECLARE"]})

    def test_extended_length_prefix_is_dropped(self) -> None:
        native = self.path("x.txt")
        self.assertEqual(guard._real("\\\\?\\" + native), guard._real(native))
        self.assertEqual(guard._real("//?/" + native.replace("\\", "/")), guard._real(native))

    def test_only_tmp_set_exempts_writes_under_it(self) -> None:
        tmp = self.path("only-tmp")
        os.mkdir(tmp)
        env = self.env(SHOAL_GUARD="enforce", SHOAL_GUARD_R1="declare", TMP=tmp)
        del env["TMPDIR"]
        def fire(payload) -> str:
            proc = subprocess.run([sys.executable, str(GUARD), "--host", "claude"], input=json.dumps(payload).encode(),
                                  capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout.decode()
        fire(claude_prompt(cwd=self.work))
        self.assertEqual(fire(claude_tool("Edit", {"file_path": os.path.join(tmp, "a.dat")}, cwd=self.work)), "")
        self.assertIn("deny", fire(claude_tool("Edit", {"file_path": self.path("a.dat")}, cwd=self.work)))


if __name__ == "__main__":
    unittest.main()
