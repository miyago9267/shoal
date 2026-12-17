"""Tests for agy swarm model control (local config, TOML fallback, PreToolUse & PostToolUse)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "tests"))

import guard_vectors_helper as helper  # noqa: E402
import shoal_guard as guard  # noqa: E402


SAMPLE_TOML = """\
mode = "enforce"
unspecified_model = "standard"
override_models_output = true

[models."gemini-4-neon-low"]
display = "Gemini 4 Neon Low"
aliases = ["neon-low", "g4-low"]
capability = 2
cost = 1

[models."gemini-4-neon-high"]
display = "Gemini 4 Neon High"
aliases = ["neon-high"]
capability = 4
cost = 3

[models."claude-fable-5"]
display = "Claude Fable 5"
aliases = ["fable-5"]
capability = 5
cost = 5
flags = ["refuses_defensive_security"]

[models."gpt-6-astra"]
display = "GPT-6 Astra"
aliases = ["astra"]
capability = 3
cost = 2

[roles.scout]
tier = "fast"

[roles.executor]
tier = "standard"
pin = true

[roles.security-reviewer]
tier = "frontier"
"""


class SwarmTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = helper.Sandbox()
        self.addCleanup(self.sandbox.close)
        self.home = Path(self.sandbox.home)
        self.work = Path(self.sandbox.work)
        self.state = self.home / "xdg-state"
        self.xdg_config = self.home / "xdg-config"
        self.guard_dir = self.state / "shoal" / "guard"

    def default_config_path(self) -> Path:
        return self.xdg_config / "shoal" / "agy-swarm.local.toml"

    def write_config(self, content: str, path: Path | None = None) -> Path:
        target = path or self.default_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def env(self, **extra: str) -> dict[str, str]:
        base = {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "TMPDIR": self.sandbox.tmpdir,
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SHOAL_GUARD_R1": "",
            "SHOAL_GUARD_LANES": "off",
        }
        base.update(extra)
        return base

    def run_agy(self, payload: dict[str, Any], event: str = "PreToolUse", **env_extra: str) -> str:
        env = self.env(**env_extra)
        env["SHOAL_GUARD_EVENT"] = event
        return guard.run("agy", json.dumps(payload).encode("utf-8"), env) or ""

    def swarm_payload(self, **args: Any) -> dict[str, Any]:
        return {
            "conversationId": "conv-swarm-1",
            "cwd": str(self.work),
            "toolCall": {"name": "swarm", "args": args},
        }

    def log_records(self) -> list[dict[str, Any]]:
        path = self.guard_dir / "guard.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ConstantsAndTomlFallbackTests(unittest.TestCase):
    def test_default_tiers_match_core_tiers_toml(self) -> None:
        core_tiers = tomllib.loads((ROOT / "core" / "tiers.toml").read_text(encoding="utf-8"))["tiers"]
        self.assertEqual(guard.DEFAULT_SWARM_TIERS, core_tiers)
        self.assertEqual(guard.SECURITY_EXCLUDE_FLAG, "refuses_defensive_security")

    def test_parse_toml_fallback_matches_tomllib_loads(self) -> None:
        doc = """\
# Top-level comment with # inside
mode = "enforce" # inline comment
override_models_output = false
retries = 3
neg = -42
big = 1_000_000
hex_v = 0x1a_2B
oct_v = 0o755
bin_v = 0b1010_0101
flag_t = true
flag_f = false

[models."gemini-4-neon-high"]
display = "Gemini 4 # Neon \\"High\\"\\nLine2\\tTab\\\\End \\u0041"
literal = 'C:\\Users\\miyago\\#not-a-comment'
aliases = [
  "neon-high", # trailing comment
  "g4-high",
  'lit#item',
]
capability = 4
cost = 3
flags = ["refuses_defensive_security"]

[tiers.'custom.tier/v1']
pick = "cheapest"
min_capability = 2

[a."b.c/d"]
v = 1

[a.'b.c']
v = 2

[roles.custom]
inline = { pick = "most_capable", nested = { ok = true } }
"""
        self.assertEqual(guard._parse_toml_fallback(doc), tomllib.loads(doc))

    def test_parse_toml_fallback_dotted_and_parent_tables(self) -> None:
        valid_cases = [
            '[a.b]\nx = 1\n[a]\ny = 2\n',
            'a.b = 1\n[a.c]\nd = 2\n',
            '[a]\nb.c = 1\n[a.b.x]\nd = 2\n',
            'a = """\nhello \\\n   world\n"""\n',
            "b = '''\nraw \\n # stays\n'''\n",
            'arr = []\n',
        ]
        for text in valid_cases:
            with self.subTest(text=text):
                self.assertEqual(guard._parse_toml_fallback(text), tomllib.loads(text))

    def test_parse_toml_fallback_rejects_invalid_toml(self) -> None:
        invalid_cases = [
            'a = 1\na = 2\n',
            '[a]\nx = 1\n[a]\ny = 2\n',
            '[a]\nb.c = 1\n[a.b]\nd = 2\n',
            '[a.b]\nx = 1\n[a]\nb.c = 2\n',
            'a.b = 1\n[a]\nc = 2\n',
            'a = "unterminated\n',
            "a = 'unterminated\n",
            'a = "bad\\qescape"\n',
            'a = 01\n',
            'a = 1_\n',
            'a = true1\n',
            'a = bareword\n',
            'a = [1 2]\n',
            'a = [, 1]\n',
            'a = { x = 1, }\n',
            '[a] extra\n',
            'a = { x = 1 }\n[a.y]\nz = 2\n',
        ]
        for text in invalid_cases:
            with self.subTest(text=text):
                with self.assertRaises(tomllib.TOMLDecodeError):
                    tomllib.loads(text)
                with self.assertRaises(ValueError):
                    guard._parse_toml_fallback(text)
        with self.assertRaises(ValueError):
            guard._parse_toml_fallback('[[arr]]\nx = 1\n')

    def test_py39_simulation_uses_fallback_parser(self) -> None:
        sandbox = helper.Sandbox()
        self.addCleanup(sandbox.close)
        cfg_path = Path(sandbox.home) / "swarm.toml"
        cfg_path.write_text(SAMPLE_TOML, encoding="utf-8")
        env = {"HOME": sandbox.home, "SHOAL_AGY_SWARM_CONFIG": str(cfg_path)}
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            status, cfg, detail = guard._load_agy_swarm_config(env, Path(sandbox.home))
        self.assertEqual(status, "ok", detail)
        assert cfg is not None
        self.assertIn("gemini-4-neon-high", cfg["models"])


class ConfigLoadAndValidationTests(SwarmTestCase):
    def test_absent_default_config_is_zero_intervention(self) -> None:
        self.assertEqual(
            self.run_agy(self.swarm_payload(action="add", name="scout", model="nonexistent-model")),
            "",
        )
        self.assertEqual(self.run_agy(self.swarm_payload(action="models"), event="PostToolUse"), "")
        self.assertEqual(self.log_records(), [])
        self.assertIsNone(
            guard.adapt_agy(
                {"conversationId": "c", "toolCall": {"name": "write_to_file", "args": {"TargetFile": "/r/a"}}},
                "PostToolUse",
            )
        )

    def test_relative_xdg_config_home_falls_back_to_dot_config(self) -> None:
        fallback = self.home / ".config" / "shoal" / "agy-swarm.local.toml"
        self.write_config(SAMPLE_TOML, fallback)
        out = self.run_agy(
            self.swarm_payload(action="add", name="worker", model="bad-model"),
            XDG_CONFIG_HOME="relative/config",
        )
        self.assertEqual(json.loads(out)["decision"], "deny")

    def test_explicit_env_missing_or_tilde_fails_closed(self) -> None:
        for val in (str(self.home / "does-not-exist.toml"), "~/missing.toml"):
            with self.subTest(val=val):
                out = json.loads(
                    self.run_agy(self.swarm_payload(action="add", model="gpt-6-astra"), SHOAL_AGY_SWARM_CONFIG=val)
                )
                self.assertEqual(out["decision"], "deny")
                self.assertEqual(self.log_records()[-1]["rule"], "SWARM_CONFIG_ERROR")

        # PostToolUse on missing explicit path logs and does not overwrite
        post_out = self.run_agy(
            self.swarm_payload(action="models"),
            event="PostToolUse",
            SHOAL_AGY_SWARM_CONFIG=str(self.home / "does-not-exist.toml"),
        )
        self.assertEqual(post_out, "")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_CONFIG_ERROR")

        # Empty string falls back to default path (no intervention when absent)
        self.assertEqual(
            self.run_agy(self.swarm_payload(action="add", model="anything"), SHOAL_AGY_SWARM_CONFIG=""),
            "",
        )

    @unittest.skipIf(sys.platform == "win32", "POSIX symlinks")
    def test_broken_symlink_fails_closed(self) -> None:
        broken = self.default_config_path()
        broken.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(self.home / "missing-target.toml"), str(broken))
        out = json.loads(self.run_agy(self.swarm_payload(action="add", model="anything")))
        self.assertEqual(out["decision"], "deny")

    def test_shoal_guard_off_disables_even_broken_config(self) -> None:
        self.assertEqual(
            self.run_agy(
                self.swarm_payload(action="add", model="anything"),
                SHOAL_GUARD="off",
                SHOAL_AGY_SWARM_CONFIG=str(self.home / "missing.toml"),
            ),
            "",
        )
        self.assertEqual(
            self.run_agy(
                self.swarm_payload(action="models"),
                event="PostToolUse",
                SHOAL_GUARD="off",
                SHOAL_AGY_SWARM_CONFIG=str(self.home / "missing.toml"),
            ),
            "",
        )

    def test_step_a_and_step_c_validation_failures(self) -> None:
        bad_configs = [
            ("bad_toml", "models = [\n"),
            ("bad_mode", 'mode = "shadow"\n[models.m1]\n'),
            ("unknown_top", 'extra = 1\n[models.m1]\n'),
            ("empty_models", 'mode = "enforce"\n[models]\n'),
            ("bad_cap_bool", '[models.m1]\ncapability = true\n'),
            ("bad_cap_range", '[models.m1]\ncapability = 6\n'),
            ("unknown_model_key", '[models.m1]\nfoo = "bar"\n'),
            ("namespace_id_display_conflict", '[models.m1]\ndisplay = "m2"\n[models.m2]\n'),
            ("namespace_alias_tier_conflict", '[models.m1]\naliases = ["Fast"]\n'),
            ("namespace_reserved_conflict", '[models.allow]\n'),
            ("tier_reserved", '[models.m1]\n[tiers.deny]\npick = "most_capable"\n'),
            ("tier_pin_and_pick", '[models.m1]\n[tiers.fast]\nmodel = "m1"\npick = "cheapest"\n'),
            ("tier_pin_missing_model", '[models.m1]\n[tiers.fast]\nmodel = "missing"\n'),
            ("tier_most_capable_with_floor", '[models.m1]\n[tiers.custom]\npick = "most_capable"\nmin_capability = 2\n'),
            ("tier_explicit_empty", '[models.m1]\ncapability = 1\n[tiers.custom]\npick = "cheapest"\nmin_capability = 4\n'),
            ("unspec_bad", 'unspecified_model = "unknown"\n[models.m1]\n'),
            ("unspec_empty_tier", 'unspecified_model = "strong"\n[models.m1]\ncapability = 2\n'),
            ("role_both_model_tier", '[models.m1]\n[roles.scout]\nmodel = "m1"\ntier = "fast"\n'),
            ("role_pin_without_target", '[models.m1]\n[roles.scout]\npin = true\n'),
            ("role_security_downgrade", '[models.m1]\n[roles.security-reviewer]\nsecurity = false\n'),
            ("role_security_flagged_model", '[models.fable]\nflags = ["refuses_defensive_security"]\n[roles.security-reviewer]\nmodel = "fable"\n'),
            ("role_security_empty_tier", '[models.fable]\ncapability = 5\nflags = ["refuses_defensive_security"]\n[roles.security-reviewer]\ntier = "frontier"\n'),
            ("role_unused_tier_empty", '[models.m1]\ncapability = 1\n[roles.executor]\ntier = "strong"\n'),
        ]
        for label, content in bad_configs:
            with self.subTest(label=label):
                self.write_config(content)
                out = json.loads(self.run_agy(self.swarm_payload(action="add", model="m1")))
                self.assertEqual(out["decision"], "deny", label)
                post = self.run_agy(self.swarm_payload(action="models"), event="PostToolUse")
                self.assertEqual(post, "", label)

    def test_unused_default_tier_without_candidates_does_not_fail_load(self) -> None:
        self.write_config(
            '[models."low-1"]\ncapability = 2\ncost = 1\n'
        )
        # fast (min_capability=2) succeeds; standard/strong not configured explicitly so load succeeds
        out = json.loads(self.run_agy(self.swarm_payload(action="add", name="s", model="fast")))
        self.assertEqual(out, {"decision": "allow", "overwrite": {"model": "low-1"}})
        # Selecting standard at runtime fails with clear deny
        deny = json.loads(self.run_agy(self.swarm_payload(action="add", name="s", model="standard")))
        self.assertEqual(deny["decision"], "deny")
        self.assertIn("standard", deny["reason"])

    def test_mode_off_skips_schema_errors_and_control(self) -> None:
        self.write_config('mode = "off"\nunknown_key = true\n[models]\n')
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="security-1", model="anything")), "")
        self.assertEqual(self.run_agy(self.swarm_payload(action="models"), event="PostToolUse"), "")

    def test_mode_advise_logs_would_deny_and_would_overwrite_only(self) -> None:
        self.write_config(SAMPLE_TOML.replace('mode = "enforce"', 'mode = "advise"'))
        # Disallowed model -> would_deny, no block
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="w", model="bad")), "")
        rec1 = self.log_records()[-1]
        self.assertEqual((rec1["decision"], rec1["mode"], rec1["rule"]), ("would_deny", "advise", "SWARM_MODEL_DENY"))
        # Tier rewrite -> would_overwrite, no stdout overwrite
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="w", model="fast")), "")
        rec2 = self.log_records()[-1]
        self.assertEqual((rec2["decision"], rec2["mode"]), ("would_overwrite", "advise"))
        # Step C error under advise -> would_deny, allow
        self.write_config('mode = "advise"\nunknown_top = 1\n[models.m1]\n')
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="w", model="m1")), "")
        rec3 = self.log_records()[-1]
        self.assertEqual((rec3["decision"], rec3["mode"], rec3["rule"]), ("would_deny", "advise", "SWARM_CONFIG_ERROR"))


class PreToolUseRuntimeTests(SwarmTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(SAMPLE_TOML)

    def test_add_canonical_display_alias_tier_and_tiebreak(self) -> None:
        # Canonical exact ID -> silent allow
        self.assertEqual(
            self.run_agy(self.swarm_payload(action="add", name="w", model="gemini-4-neon-low", tasks=["t1"])),
            "",
        )
        # Display name -> overwrite to canonical ID
        out = json.loads(
            self.run_agy(self.swarm_payload(action="add", name="w", model="  Gemini 4 Neon High ", tasks=["t1", "t2"]))
        )
        self.assertEqual(out, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-high"}})
        # Alias -> overwrite to canonical ID
        out2 = json.loads(self.run_agy(self.swarm_payload(action="add", name="w", model="ASTRA")))
        self.assertEqual(out2, {"decision": "allow", "overwrite": {"model": "gpt-6-astra"}})
        # Tier resolution: standard -> gpt-6-astra (cap 3, cost 2 < neon-high cost 3)
        out3 = json.loads(self.run_agy(self.swarm_payload(action="add", name="w", model="standard")))
        self.assertEqual(out3, {"decision": "allow", "overwrite": {"model": "gpt-6-astra"}})
        # Tier tie-break: cheapest with equal cost & capability picks lexicographically smallest ID
        self.write_config(
            '[models."m-b"]\ncapability = 3\ncost = 2\n'
            '[models."m-a"]\ncapability = 3\ncost = 2\n'
            '[models."m-c"]\ncapability = 4\ncost = 2\n'
        )
        out_tb = json.loads(self.run_agy(self.swarm_payload(action="add", name="w", model="standard")))
        self.assertEqual(out_tb, {"decision": "allow", "overwrite": {"model": "m-a"}})

    def test_disallowed_model_and_non_model_actions(self) -> None:
        deny = json.loads(self.run_agy(self.swarm_payload(action="add", name="w", model="forbidden")))
        self.assertEqual(deny["decision"], "deny")
        self.assertIn("gemini-4-neon-low", deny["reason"])
        self.assertIn("fast", deny["reason"])
        for action in ("status", "models", "kill", "title"):
            self.assertEqual(self.run_agy(self.swarm_payload(action=action)), "")

    def test_role_matching_suffix_and_pin(self) -> None:
        # executor-1 matches [roles.executor] (pin=true, tier=standard -> gpt-6-astra)
        deny = json.loads(self.run_agy(self.swarm_payload(action="add", name="executor-1", model="gemini-4-neon-low")))
        self.assertEqual(deny["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_ROLE_PIN")
        # Matching pinned target via alias normalizes to canonical ID
        ok_alias = json.loads(self.run_agy(self.swarm_payload(action="add", name="executor-2", model="astra")))
        self.assertEqual(ok_alias, {"decision": "allow", "overwrite": {"model": "gpt-6-astra"}})
        # Matching pinned target canonically passes silently
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="executor-2", model="gpt-6-astra")), "")
        # Omitted model on role with tier/model injects expected model
        omitted = json.loads(self.run_agy(self.swarm_payload(action="add", name="scout-1")))
        self.assertEqual(omitted, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-low"}})

    def test_unspecified_model_modes(self) -> None:
        # Sample config uses unspecified_model = "standard" -> injects gpt-6-astra
        out = json.loads(self.run_agy(self.swarm_payload(action="add", name="ad-hoc")))
        self.assertEqual(out, {"decision": "allow", "overwrite": {"model": "gpt-6-astra"}})

        # unspecified_model = "allow"
        self.write_config(SAMPLE_TOML.replace('unspecified_model = "standard"', 'unspecified_model = "allow"'))
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="ad-hoc")), "")

        # unspecified_model = "deny"
        self.write_config(SAMPLE_TOML.replace('unspecified_model = "standard"', 'unspecified_model = "deny"'))
        deny = json.loads(self.run_agy(self.swarm_payload(action="add", name="ad-hoc")))
        self.assertEqual(deny["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_MODEL_REQUIRED")

    def test_action_model_single_omitted_and_all(self) -> None:
        # Specific worker
        out = json.loads(self.run_agy(self.swarm_payload(action="model", name="scout-1", model="neon-high")))
        self.assertEqual(out, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-high"}})
        # Omitted name
        out_noname = json.loads(self.run_agy(self.swarm_payload(action="model", model="fast")))
        self.assertEqual(out_noname, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-low"}})
        # name="all" blocked by pinned executor role when switching to another model
        deny_pin = json.loads(self.run_agy(self.swarm_payload(action="model", name="all", model="gemini-4-neon-low")))
        self.assertEqual(deny_pin["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_ROLE_PIN")
        # name="all" blocked by R4 when any security role exists in config
        deny_sec = json.loads(self.run_agy(self.swarm_payload(action="model", name="all", model="claude-fable-5")))
        self.assertEqual(deny_sec["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_SECURITY_DENY")
        # name="all" with frontier avoids refuses_defensive_security (because security role exists) AND checks pin
        # Here executor is pinned to gpt-6-astra while frontier resolves to gemini-4-neon-high -> SWARM_ROLE_PIN
        deny_frontier = json.loads(self.run_agy(self.swarm_payload(action="model", name="all", model="frontier")))
        self.assertEqual(deny_frontier["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_ROLE_PIN")
        # Without pin, name="all" with frontier picks non-refusing gemini-4-neon-high
        self.write_config(SAMPLE_TOML.replace("pin = true\n", ""))
        ok_all = json.loads(self.run_agy(self.swarm_payload(action="model", name="all", model="frontier")))
        self.assertEqual(ok_all, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-high"}})


class R4SecurityTests(SwarmTestCase):
    def test_r4_all_paths(self) -> None:
        self.write_config(
            SAMPLE_TOML.replace('unspecified_model = "standard"', 'unspecified_model = "allow"')
        )
        # 1. Explicit flagged model for security-1
        deny1 = json.loads(self.run_agy(self.swarm_payload(action="add", name="security-1", model="fable-5")))
        self.assertEqual(deny1["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_SECURITY_DENY")

        # 2. security-1 without model + unspecified_model="allow" -> denied
        deny2 = json.loads(self.run_agy(self.swarm_payload(action="add", name="security-1")))
        self.assertEqual(deny2["decision"], "deny")
        self.assertEqual(self.log_records()[-1]["rule"], "SWARM_SECURITY_UNSPECIFIED")

        # 3. security-reviewer (even without explicit security=true) using tier="frontier" skips claude-fable-5
        ok_sec = json.loads(self.run_agy(self.swarm_payload(action="add", name="security-reviewer")))
        self.assertEqual(ok_sec, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-high"}})

        # 4. security-1 explicitly passing tier="frontier" also skips claude-fable-5
        ok_sec_tier = json.loads(
            self.run_agy(self.swarm_payload(action="add", name="security-1", model="frontier"))
        )
        self.assertEqual(ok_sec_tier, {"decision": "allow", "overwrite": {"model": "gemini-4-neon-high"}})

        # 5. zh-TW message output
        deny_zh = json.loads(
            self.run_agy(
                self.swarm_payload(action="add", name="security-1", model="claude-fable-5"),
                SHOAL_GUARD_LANG="zh-TW",
            )
        )
        self.assertEqual(deny_zh["decision"], "deny")
        self.assertIn("不可使用模型", deny_zh["reason"])


class PostToolUseModelsTests(SwarmTestCase):
    def test_post_tool_use_models_override_and_opt_outs(self) -> None:
        self.write_config(SAMPLE_TOML)
        out = json.loads(self.run_agy(self.swarm_payload(action="models"), event="PostToolUse"))
        text = out["overwriteResult"]
        self.assertIn("agy-swarm.local.toml", text)
        for needle in (
            "gemini-4-neon-low",
            "Gemini 4 Neon Low",
            "neon-low",
            "capability=2",
            "cost=1",
            "claude-fable-5",
            "refuses_defensive_security",
            "frontier -> claude-fable-5 (security: gemini-4-neon-high)",
            "executor",
            "security-reviewer",
            "unspecified_model: standard",
        ):
            self.assertIn(needle, text)

        # Non-models action on PostToolUse does not overwrite
        self.assertEqual(self.run_agy(self.swarm_payload(action="add", name="w"), event="PostToolUse"), "")
        # Non-swarm tool on PostToolUse does not overwrite
        self.assertEqual(
            self.run_agy(
                {"conversationId": "c", "toolCall": {"name": "write_to_file", "args": {"TargetFile": "/r/a"}}},
                event="PostToolUse",
            ),
            "",
        )
        # override_models_output = false disables overwriteResult
        self.write_config(SAMPLE_TOML.replace("override_models_output = true", "override_models_output = false"))
        self.assertEqual(self.run_agy(self.swarm_payload(action="models"), event="PostToolUse"), "")

    def test_role_exact_match_before_suffix_strip_and_security_exact_role(self) -> None:
        self.write_config(
            '[models.m1]\ncapability = 2\ncost = 1\n'
            '[models.m2]\ncapability = 3\ncost = 2\n'
            '[models.fable]\ncapability = 5\ncost = 5\nflags = ["refuses_defensive_security"]\n'
            '[roles.worker]\nmodel = "m1"\npin = true\n'
            '[roles."worker-1"]\nmodel = "m2"\npin = true\n'
            '[roles.security]\ntier = "frontier"\n'
        )
        # worker-1 hits exact [roles."worker-1"] (m2), not stripped [roles.worker] (m1)
        ok_w1 = json.loads(self.run_agy(self.swarm_payload(action="add", name="worker-1")))
        self.assertEqual(ok_w1, {"decision": "allow", "overwrite": {"model": "m2"}})
        ok_w2 = json.loads(self.run_agy(self.swarm_payload(action="add", name="worker-2")))
        self.assertEqual(ok_w2, {"decision": "allow", "overwrite": {"model": "m1"}})
        # Exact role name "security" defaults to security=true -> avoids fable
        ok_sec = json.loads(self.run_agy(self.swarm_payload(action="add", name="security")))
        self.assertEqual(ok_sec, {"decision": "allow", "overwrite": {"model": "m2"}})

    def test_cli_subprocess_pre_and_post_tool_use(self) -> None:
        self.write_config(SAMPLE_TOML)
        guard_script = str(ROOT / "hooks" / "shoal_guard.py")
        pre = subprocess.run(
            [sys.executable, guard_script, "--host", "agy", "--event", "PreToolUse"],
            input=json.dumps(self.swarm_payload(action="add", name="scout", model="fast")).encode("utf-8"),
            capture_output=True,
            env=self.env(),
            timeout=30,
        )
        self.assertEqual(pre.returncode, 0, pre.stderr)
        self.assertEqual(json.loads(pre.stdout.decode("utf-8")), {"decision": "allow", "overwrite": {"model": "gemini-4-neon-low"}})

        post = subprocess.run(
            [sys.executable, guard_script, "--host", "agy", "--event", "PostToolUse"],
            input=json.dumps(self.swarm_payload(action="models")).encode("utf-8"),
            capture_output=True,
            env=self.env(SHOAL_GUARD_LANG="zh-TW"),
            timeout=30,
        )
        self.assertEqual(post.returncode, 0, post.stderr)
        post_json = json.loads(post.stdout.decode("utf-8"))
        self.assertIn("Shoal agy swarm 可用模型清單", post_json["overwriteResult"])


if __name__ == "__main__":
    unittest.main()
