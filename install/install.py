#!/usr/bin/env python3
"""Install the native Codex shoal contract without a release lock.

This route refuses malformed version output and ambiguous ownership. It never
selects the retired adapter route. Existing user bytes are preserved unless a
committed shoal sidecar proves that a legacy path is installer-owned.
"""

from __future__ import annotations

import argparse
import base64
import copy
from dataclasses import dataclass
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from datetime import datetime
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shoal_version
from hook_registration import (
    CURRENT_PROJECTION_ID,
    GUARD_PROJECTION_IDS,
    HookRegistrationError,
    load_registration,
    merge_registration,
    projection_state,
    strict_json_loads,
    validate_owned_projection,
    validate_projection_state,
    validate_source_registration,
    windows_compatibility_warnings,
)
from validate_agents import (
    AGENTS_CONCURRENCY_DEFAULT,
    AGENTS_CONCURRENCY_KEY,
    ROLES,
    is_valid_concurrency,
    validate_agent,
    validate_agents_config,
    validate_dir,
)

IS_WINDOWS = sys.platform == "win32"
MARKER_BEGIN = "<!-- shoal-codex:begin -->"
MARKER_END = "<!-- shoal-codex:end -->"
OLD_V2_KEYS = frozenset({"enabled", "max_concurrent_threads_per_session"})
LEGACY_PATHS = frozenset({
    "features.multi_agent", "features.multi_agent_v2.tool_namespace",
    "features.multi_agent_v2.hide_spawn_agent_metadata", "agents.max_threads",
    "agents.max_concurrent_threads_per_session",
})
# Roles renamed in shoal 3.0.0 (docs/specs/delegation-default/RENAME.md): sha256 of every
# released templates/agents/<old name>.toml.  An installed file with the old name is removed
# only when its bytes equal one of these; tests/test_install_renamed_roles.py keeps the table
# equal to the git history that tools/sync_global.py reads.
RENAMED_ROLE_LEGACY_DIGESTS = {
    "mech-executor": frozenset({
        "e823528dc6af8b9b0bc4c36b7b2835cf2cd7da55371dceb265eab0a66a53f26e",
        "f949feb1842cee457f39698a32f038875e7573c0e440281cadc0c64b8420b722",
        "140076bd6c7aecc6dc2902a104386e7567feed5dc1d0d11fcbc136653f8d6913",
        "f26cbfffa0ed0c4145f5541905bc2f3c28e2eef9b93e0eb4258084dc01efc26b",
        "76b0fe250031e1773a608c9838f569ce6f9ac19c9e40bfa555466903a6db3ac5",
    }),
    "plan-verifier": frozenset({
        "5a50493ab3098aa982ef75dd62e200257e9b6faaea9bc3fbadd28c085a03b2c9",
        "4721bd08d9f161657ad26c98052e6ba69bc2298a1749274f3df87c6290a50ea0",
        "1e7b99637b187e059562de4f9dc32764df74eb79462b5413d0f1efdf4af10dd4",
        "5cfd8630f9807a45eb18bfd587ab12dc41e8c06de82872ec6aa87f2c3e4c8fe0",
        "d432eadc8a2d05ad7d7f756441cca966ca8b0a684150637bd3ed66df81489d80",
        "e29dff16ee22d8dcf60f214c7226eba52e9c1d5fca475d47ca750c8850a32852",
        "cf1471212795dac891ba7c9d8c605988627745d916802cb11520571661781d77",
        "c552938705065c826da9a3cbaf09c2fbbaa9fde4adb1f691a59b694d8468f541",
    }),
}


class InstallAbort(Exception):
    """The caller must resolve this state before any target write."""


@dataclass(frozen=True)
class PolicyTargetIdentity:
    """Identity of the policy path and its resolved write target."""

    link_path: Path
    target_path: Path
    policy_root: Path | None
    symlink: bool
    link_dev: int | None
    link_ino: int | None
    target_dev: int
    target_ino: int
    target_sha256: str


MIN_COMPATIBLE_CODEX_VERSION = (0, 147, 0)
SHOAL_PLUGIN_NAME = "shoal-codex"
SHOAL_PLUGIN_VERSION = (Path(__file__).resolve().parents[1] / "hosts" / "codex" / "VERSION").read_text(encoding="utf-8").strip()
RUNTIME_STATUSES = frozenset({"integrated", "integrated-plugin-unavailable"})
RECONCILIATION_STATE_VERSION = 4
GUARD_SCRIPT_RELATIVE = "hooks/shoal_guard.py"
AUTOROUTE_SCRIPT_RELATIVE = "hooks/shoal_autoroute_gate.py"
# Backups of config.toml an installer made: (name infix, pristine marker suffix, marker text).
BACKUP_NAMING = (
    (".shoal-codex-", ".shoal-v1.2-pristine", "shoal-codex-v1.2-adapter-pristine\n"),
)


def codex_version_token(output: str) -> str | None:
    """Extract exactly one semantic version token for evidence recording."""
    tokens = re.findall(
        r"(?<![0-9A-Za-z_.-])(\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)(?![0-9A-Za-z_.-])",
        output,
    )
    return tokens[0] if len(tokens) == 1 else None


def parse_codex_version(output: str) -> tuple[int, int, int] | None:
    """Parse exactly one semantic version, retaining only its numeric base."""
    token = codex_version_token(output)
    if token is None:
        return None
    return tuple(int(part) for part in token.split("-", 1)[0].split("."))  # type: ignore[return-value]


def _plugin_version_key(value: str, *, stable_epoch: bool = False) -> shoal_version.Key | None:
    """Comparable shoal plugin version key: channel first (beta < stable), then SemVer."""
    return shoal_version.key(value, stable_epoch=stable_epoch)


def is_parseable_codex_output(output: str) -> bool:
    """Validate one version token without imposing a release pin."""
    version = parse_codex_version(output)
    return codex_version_token(output) is not None and version is not None


def is_compatible_codex_output(output: str) -> bool:
    """Accept the minimum native contract version and every later release."""
    version = parse_codex_version(output)
    return version is not None and version >= MIN_COMPATIBLE_CODEX_VERSION


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _capture_policy_identity(
    policy_path: Path,
    *,
    follow_policy_symlink: bool,
    policy_root: Path | None,
) -> PolicyTargetIdentity | None:
    """Capture an exact policy target before planning any policy write."""
    if not policy_path.exists() and not policy_path.is_symlink():
        return None
    if policy_path.is_symlink():
        if not follow_policy_symlink:
            raise InstallAbort(
                "active policy path is a symlink; explicit policy integration is required"
            )
        if policy_root is None:
            raise InstallAbort(
                "policy-root is required when following an active policy symlink"
            )
        try:
            root = policy_root.resolve(strict=True)
        except OSError as exc:
            raise InstallAbort("configured policy root is unavailable") from exc
        if not root.is_dir():
            raise InstallAbort("configured policy root is not a directory")
        try:
            target = policy_path.resolve(strict=True)
        except OSError as exc:
            raise InstallAbort("active policy symlink target is unavailable") from exc
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise InstallAbort("policy target escapes configured root") from exc
        link_stat = policy_path.lstat()
        target_stat = target.stat()
        if not stat.S_ISREG(target_stat.st_mode):
            raise InstallAbort("active policy symlink target is not a regular file")
        return PolicyTargetIdentity(
            link_path=policy_path,
            target_path=target,
            policy_root=root,
            symlink=True,
            link_dev=link_stat.st_dev,
            link_ino=link_stat.st_ino,
            target_dev=target_stat.st_dev,
            target_ino=target_stat.st_ino,
            target_sha256=_sha256_bytes(target.read_bytes()),
        )
    if not policy_path.is_file():
        raise InstallAbort("active policy path is not a regular file")
    target = policy_path.resolve(strict=True)
    target_stat = target.stat()
    return PolicyTargetIdentity(
        link_path=policy_path,
        target_path=target,
        policy_root=None,
        symlink=False,
        link_dev=None,
        link_ino=None,
        target_dev=target_stat.st_dev,
        target_ino=target_stat.st_ino,
        target_sha256=_sha256_bytes(target.read_bytes()),
    )


def _assert_policy_identity(
    identity: PolicyTargetIdentity | None,
    *,
    expected_sha256: str | None = None,
) -> None:
    """Reject a policy link/target replacement or concurrent content change."""
    if identity is None:
        return
    current = _capture_policy_identity(
        identity.link_path,
        follow_policy_symlink=identity.symlink,
        policy_root=identity.policy_root,
    )
    if current is None or (
        current.link_path != identity.link_path
        or current.target_path != identity.target_path
        or current.policy_root != identity.policy_root
        or current.symlink != identity.symlink
        or current.link_dev != identity.link_dev
        or current.link_ino != identity.link_ino
    ):
        raise InstallAbort("policy target changed while install was planned")
    if expected_sha256 is None:
        if current.target_dev != identity.target_dev or current.target_ino != identity.target_ino:
            raise InstallAbort("policy target changed while install was planned")
        expected_sha256 = identity.target_sha256
    if current.target_sha256 != expected_sha256:
        raise InstallAbort("policy target changed while install was planned")


def _policy_identity_record(identity: PolicyTargetIdentity | None) -> dict[str, object] | None:
    if identity is None:
        return None
    return {
        "link_path": str(identity.link_path),
        "target_path": str(identity.target_path),
        "policy_root": str(identity.policy_root) if identity.policy_root else "",
        "symlink": identity.symlink,
        "link_dev": identity.link_dev,
        "link_ino": identity.link_ino,
        "target_dev": identity.target_dev,
        "target_ino": identity.target_ino,
        "target_sha256": identity.target_sha256,
    }


def _table_span(lines: list[str], header: str) -> tuple[int, int] | None:
    start = None
    for i, line in enumerate(lines):
        if line.split("#", 1)[0].strip() == f"[{header}]":
            start = i
            break
    if start is None:
        return None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].split("#", 1)[0].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            return start, i
    return start, len(lines)


def _set_table_key(lines: list[str], table: str, key: str, value: str, nl: str) -> list[str]:
    span = _table_span(lines, table)
    if span is None:
        if lines and lines[-1].strip():
            lines = lines + [nl]
        return lines + [f"[{table}]{nl}", f"{key} = {value}{nl}"]
    start, end = span
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    result = list(lines)
    for i in range(start + 1, end):
        if pattern.match(result[i]):
            ending = "\r\n" if result[i].endswith("\r\n") else "\n"
            result[i] = f"{key} = {value}{ending}"
            return result
    return result[: start + 1] + [f"{key} = {value}{nl}"] + result[start + 1 :]


def _remove_root_key(lines: list[str], key: str) -> list[str]:
    """Remove one TOML root key without touching the next table."""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    table_start = next(
        (index for index, line in enumerate(lines) if line.split("#", 1)[0].strip().startswith("[")),
        len(lines),
    )
    return [line for index, line in enumerate(lines) if not (index < table_start and pattern.match(line))]


def _remove_table_key(lines: list[str], table: str, key: str) -> list[str]:
    span = _table_span(lines, table)
    if span is None:
        return lines
    start, end = span
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    return [line for i, line in enumerate(lines) if not (start < i < end and pattern.match(line))]


def _remove_table(lines: list[str], table: str) -> list[str]:
    span = _table_span(lines, table)
    if span is None:
        return lines
    start, end = span
    result = lines[:start] + lines[end:]
    while start > 0 and start <= len(result) and not result[start - 1].strip():
        result.pop(start - 1)
        start -= 1
    return result


def _inline_or_dotted_v2(text: str) -> bool:
    """Reject only forms whose rewrite would collide with a table header."""
    return bool(re.search(r"^\s*features\.multi_agent_v2\s*=|^\s*multi_agent_v2\s*=\s*\{", text, re.M))


def merge_config_text(
    text: str,
    *,
    owned_legacy: frozenset[str] = frozenset(),
    migration_proven: bool = False,
) -> tuple[str, list[str]]:
    """Render Codex's native routing and decision-card settings."""
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise InstallAbort(f"existing config.toml is invalid TOML: {exc}") from exc
    features = config.get("features", {})
    if not isinstance(features, dict):
        raise InstallAbort("features must be a TOML table")
    agents = config.get("agents", {})
    if not isinstance(agents, dict):
        raise InstallAbort("agents must be a TOML table")
    if agents and set(agents) not in (OLD_V2_KEYS, {AGENTS_CONCURRENCY_KEY}):
        raise InstallAbort("agents table has unsupported or unowned keys")
    v2 = features.get("multi_agent_v2")
    if v2 is not None and not isinstance(v2, dict):
        raise InstallAbort("legacy features.multi_agent_v2 must be an exact table")
    if _inline_or_dotted_v2(text):
        raise InstallAbort("features.multi_agent_v2 uses inline or dotted TOML syntax that cannot be safely rewritten")
    migrating_v2 = v2 is not None
    if isinstance(v2, dict):
        if set(v2) != OLD_V2_KEYS:
            raise InstallAbort("legacy V2 table has extra or unowned entries")
        if v2.get("enabled") is not True:
            raise InstallAbort("legacy features.multi_agent_v2 is explicitly disabled")
        if type(v2.get("max_concurrent_threads_per_session")) is not int or v2["max_concurrent_threads_per_session"] != 4:
            raise InstallAbort("legacy V2 concurrency must be exactly 4")
        if not migration_proven:
            raise InstallAbort("legacy V2 migration requires committed installer provenance")
    canonical_agents = set(agents) == {AGENTS_CONCURRENCY_KEY}
    legacy_agents = set(agents) == OLD_V2_KEYS
    if canonical_agents and not is_valid_concurrency(agents[AGENTS_CONCURRENCY_KEY]):
        raise InstallAbort("agents.max_concurrent_threads_per_session must be a positive integer")
    if legacy_agents:
        if agents.get("enabled") is not True:
            raise InstallAbort("agents.enabled conflicts with native migration")
        if agents.get("max_concurrent_threads_per_session") != 3:
            raise InstallAbort("agents.max_concurrent_threads_per_session conflicts with native child concurrency 3")
    root_concurrency = config.get(AGENTS_CONCURRENCY_KEY)
    if root_concurrency is not None:
        if not is_valid_concurrency(root_concurrency):
            raise InstallAbort("legacy root max_concurrent_threads_per_session must be a positive integer")
        if agents and root_concurrency != agents[AGENTS_CONCURRENCY_KEY]:
            raise InstallAbort(
                "legacy root max_concurrent_threads_per_session conflicts with "
                "agents.max_concurrent_threads_per_session"
            )
    concurrency = agents.get(
        AGENTS_CONCURRENCY_KEY,
        AGENTS_CONCURRENCY_DEFAULT if root_concurrency is None else root_concurrency,
    )
    if features.get("multi_agent") is True and "features.multi_agent" not in owned_legacy:
        raise InstallAbort("legacy_key_unowned: features.multi_agent")

    lines = text.splitlines(keepends=True)
    nl = _newline(text)
    notes: list[str] = []
    missing_root_defaults = []
    if "model" not in config:
        missing_root_defaults.append(('model = "gpt-6-luna"', "set model = gpt-6-luna"))
    if "model_reasoning_effort" not in config:
        missing_root_defaults.append(("model_reasoning_effort = \"max\"", "set model_reasoning_effort = max"))
    if "plan_mode_reasoning_effort" not in config:
        missing_root_defaults.append(("plan_mode_reasoning_effort = \"xhigh\"", "set plan_mode_reasoning_effort = xhigh"))
    if missing_root_defaults:
        index = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
        lines[index:index] = [f"{line}{nl}" for line, _ in missing_root_defaults]
        notes.extend(note for _, note in missing_root_defaults)
    if migrating_v2:
        lines = _remove_table(lines, "features.multi_agent_v2")
        notes.append("migrated exact legacy V2 table to canonical agents child concurrency")
    if legacy_agents:
        lines = _remove_table(lines, "agents")
        notes.append("migrated legacy agents concurrency table to canonical child concurrency")
    if "features.multi_agent" in owned_legacy:
        lines = _remove_table_key(lines, "features", "multi_agent")
        notes.append("removed owned legacy key features.multi_agent")
    lines = _set_table_key(lines, "features", "default_mode_request_user_input", "true", nl)
    notes.append("enabled native default-mode decision cards")
    if AGENTS_CONCURRENCY_KEY in config:
        lines = _remove_root_key(lines, AGENTS_CONCURRENCY_KEY)
        notes.append("migrated root child concurrency to the agents table")
    lines = _set_table_key(lines, "agents", AGENTS_CONCURRENCY_KEY, str(concurrency), nl)
    notes.append(f"agents child concurrency is {concurrency}")
    result = "".join(lines)
    try:
        tomllib.loads(result)
    except tomllib.TOMLDecodeError as exc:
        raise InstallAbort(f"merge produced invalid TOML: {exc}") from exc
    return result, list(dict.fromkeys(notes))


def merge_instruction_text(text: str, block: str) -> tuple[str, str]:
    begins, ends = text.count(MARKER_BEGIN), text.count(MARKER_END)
    if begins != ends or begins > 1:
        raise InstallAbort("instruction file has unmatched or multiple shoal-codex marker pairs")
    block = block.rstrip("\n")
    if begins:
        start, end = text.index(MARKER_BEGIN), text.index(MARKER_END) + len(MARKER_END)
        return text[:start] + block + text[end:], "replaced"
    return (text.rstrip("\n") + "\n\n" if text else "") + block + "\n", "appended"


def _decode_instruction_bytes(raw: bytes | None) -> tuple[str, str]:
    if raw is None:
        return "", "\n"
    text = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n").replace("\r", "\n"), newline


def _encode_instruction_text(text: str, newline: str) -> bytes:
    if newline == "\r\n":
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def active_instruction_file(home: Path) -> Path:
    agents = home / "AGENTS.md"
    override = home / "AGENTS.override.md"
    agents_active = agents.is_file() and bool(agents.read_text(encoding="utf-8").strip())
    override_active = override.is_file() and bool(override.read_text(encoding="utf-8").strip())
    if agents_active and override_active:
        raise InstallAbort("both policy files are non-empty; operator resolution required")
    return override if override_active else agents


def _assert_active_instruction_file(home: Path, expected: Path) -> None:
    if active_instruction_file(home) != expected:
        raise InstallAbort("active policy file changed while install was planned")


def _policy_ownership(home: Path, user_policy: Path, shoal_policy: Path) -> dict[str, dict[str, str]]:
    user_bytes = user_policy.read_bytes() if user_policy.is_file() else None
    shoal_bytes = shoal_policy.read_bytes() if shoal_policy.is_file() else None
    return {
        "user_policy": {
            "path": user_policy.relative_to(home).as_posix(),
            "owner": "user" if user_bytes is not None else "none",
            "status": "blocked-symlink" if user_policy.is_symlink() else "integrated",
            "sha256": _sha256_bytes(user_bytes) if user_bytes is not None else "",
        },
        "shoal_policy": {
            "path": shoal_policy.relative_to(home).as_posix(),
            "owner": "shoal",
            "status": "integrated",
            "sha256": _sha256_bytes(shoal_bytes) if shoal_bytes is not None else "",
        },
    }


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _plugin_source_digest(source_root: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(
        path
        for relative in CODEX_PLUGIN_DIRS
        for path in (source_root / relative).rglob("*")
        if path.is_file()
    )
    for path in files:
        digest.update(path.relative_to(source_root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _codex_cli() -> str:
    for candidate in ("codex", "codex.exe", "codex.cmd"):
        found = shutil.which(candidate)
        if found:
            # which() applies PATHEXT but CreateProcess only appends .exe: an npm
            # codex.cmd shim (or bare "codex" resolving to one) is reachable only by full path.
            if os.name == "nt" and (candidate == "codex" or found.lower().endswith((".cmd", ".bat"))):
                return found
            return candidate
    return "codex"


def _same_path(left: Path, right: Path) -> bool:
    return _path_key(left) == _path_key(right)


def _path_key(path: Path) -> str:
    text = str(path)
    if os.name == "nt" and text.startswith("\\\\?\\"):  # Codex reports extended-length paths
        text = text[4:]
    return os.path.normcase(os.path.realpath(os.path.abspath(text)))


CODEX_PLUGIN_DIRS = ("plugins/codex", "plugins/jev-router")
CODEX_EXPORT_PATHS = (".agents/plugins/marketplace.json", *CODEX_PLUGIN_DIRS)


def _codex_export_dir() -> Path:
    """shoal-owned marketplace root Codex registers; never a path inside the checkout."""
    configured = os.environ.get("XDG_DATA_HOME", "")
    base = Path(configured) if configured and os.path.isabs(configured) else (
        Path.home() / ".local" / "share"
    )
    return base / "shoal" / "codex-marketplace"


def _export_codex_marketplace(source_root: Path, target: Path) -> None:
    """Replace `target` with the committed HEAD of the marketplace files.

    A checkout without git history falls back to the working tree. The swap keeps the
    previous export until the new one is fully written.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".codex-marketplace-", dir=target.parent))
    try:
        archived = subprocess.run(
            ["git", "-C", str(source_root), "archive", "--format=tar", "HEAD",
             *CODEX_EXPORT_PATHS],
            capture_output=True, check=False,
        )
        if archived.returncode == 0:
            with tarfile.open(fileobj=io.BytesIO(archived.stdout)) as archive:
                archive.extractall(staging, filter="data")
        else:
            for relative in CODEX_EXPORT_PATHS:
                source = source_root / relative
                destination = staging / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir():
                    shutil.copytree(source, destination)
                else:
                    shutil.copy2(source, destination)
        if not (staging / CODEX_EXPORT_PATHS[0]).is_file():
            raise OSError("marketplace manifest missing from export")
        retired = target.with_name(target.name + ".old")
        shutil.rmtree(retired, ignore_errors=True)
        if target.exists():
            target.rename(retired)
        staging.rename(target)
        shutil.rmtree(retired, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _plugin_descriptor(source_root: Path, status: str) -> dict[str, str]:
    return {
        "name": SHOAL_PLUGIN_NAME,
        "version": SHOAL_PLUGIN_VERSION,
        "status": status,
        "source_sha256": _plugin_source_digest(source_root)
        if (source_root / CODEX_PLUGIN_DIRS[0]).is_dir() else "",
    }


def _installed_plugin_rows(codex_home: Path) -> list[dict[str, object]] | None:
    """Read Codex's installed-plugin inventory when the CLI exposes it."""
    environment = dict(os.environ)
    environment["CODEX_HOME"] = str(codex_home)
    try:
        discovered = subprocess.run(
            [_codex_cli(), "plugin", "list", "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
    except OSError:
        return None
    if discovered.returncode != 0:
        return None
    try:
        document = json.loads(discovered.stdout)
        rows = document.get("installed", [])
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return rows


def _assert_plugin_not_newer(
    *,
    source_root: Path,
    codex_home: Path,
    allow_downgrade: bool,
) -> None:
    """Refuse replacing an installed newer plugin without explicit approval."""
    if allow_downgrade or not (source_root / CODEX_PLUGIN_DIRS[0]).is_dir():
        return
    rows = _installed_plugin_rows(codex_home)
    if rows is None:
        return
    source_version = _plugin_version_key(
        SHOAL_PLUGIN_VERSION, stable_epoch=shoal_version.repo_is_stable(source_root)
    )
    if source_version is None:
        raise InstallAbort("source plugin version is malformed")
    for row in rows:
        if (
            row.get("name") != SHOAL_PLUGIN_NAME
            or row.get("marketplaceName") != SHOAL_PLUGIN_NAME
        ):
            continue
        installed = row.get("version")
        if not isinstance(installed, str):
            raise InstallAbort("installed plugin version is malformed")
        installed_version = _plugin_version_key(installed)
        if installed_version is None:
            raise InstallAbort("installed plugin version is malformed")
        if installed_version > source_version:
            raise InstallAbort(
                "installed plugin is newer than source; explicit downgrade approval required"
            )


def _plugin_is_installed(*, source_root: Path, codex_home: Path) -> bool:
    export_dir = _codex_export_dir()
    installed_plugins = _installed_plugin_rows(codex_home)
    if installed_plugins is None:
        return False
    return any(
        isinstance(item, dict)
        and item.get("name") == SHOAL_PLUGIN_NAME
        and item.get("marketplaceName") == SHOAL_PLUGIN_NAME
        and item.get("version") == SHOAL_PLUGIN_VERSION
        and item.get("enabled") is True
        and isinstance(item.get("marketplaceSource"), dict)
        and _same_path(Path(str(item["marketplaceSource"].get("source", ""))), export_dir)
        for item in installed_plugins
    )


def _probe_plugin(*, source_root: Path, codex_home: Path, enabled: bool) -> dict[str, str]:
    if not enabled or not (source_root / CODEX_PLUGIN_DIRS[0]).is_dir():
        return _plugin_descriptor(source_root, "unavailable")
    return _plugin_descriptor(
        source_root,
        "installed" if _plugin_is_installed(source_root=source_root, codex_home=codex_home)
        else "unavailable",
    )


def _marketplace_registered_elsewhere(listing: str, export_dir: Path) -> bool:
    """True when `shoal-codex` is registered from any source other than `export_dir`."""
    try:
        rows = json.loads(listing).get("marketplaces", [])
    except (json.JSONDecodeError, AttributeError):
        return False
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict) or item.get("name") != SHOAL_PLUGIN_NAME:
            continue
        source = item.get("marketplaceSource")
        registered = source.get("source") if isinstance(source, dict) else item.get("root")
        return not _same_path(Path(str(registered or "")), export_dir)
    return False


def _install_plugin(
    *, source_root: Path, codex_home: Path, dry_run: bool, enabled: bool,
) -> dict[str, str]:
    """Install through Codex's marketplace/add contract, never an arbitrary path."""
    if not (source_root / CODEX_PLUGIN_DIRS[0]).is_dir():
        return _plugin_descriptor(source_root, "unavailable")
    source_digest = _plugin_source_digest(source_root)
    if not enabled:
        return _plugin_descriptor(source_root, "unavailable")
    result = {
        "name": SHOAL_PLUGIN_NAME,
        "version": SHOAL_PLUGIN_VERSION,
        "status": "planned" if dry_run else "unavailable",
        "source_sha256": source_digest,
    }
    if dry_run:
        return result
    environment = dict(os.environ)
    environment["CODEX_HOME"] = str(codex_home)
    export_dir = _codex_export_dir()
    try:
        _export_codex_marketplace(source_root, export_dir)
        registered = subprocess.run(
            [_codex_cli(), "plugin", "marketplace", "list", "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
        if registered.returncode == 0 and _marketplace_registered_elsewhere(
            registered.stdout, export_dir,
        ):
            # Registered from a checkout path: drop it so the shoal-owned dir takes over.
            subprocess.run(
                [_codex_cli(), "plugin", "marketplace", "remove", SHOAL_PLUGIN_NAME],
                capture_output=True, text=True, check=False, env=environment,
            )
        subprocess.run(
            [_codex_cli(), "plugin", "marketplace", "add", str(export_dir), "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
        marketplaces = subprocess.run(
            [_codex_cli(), "plugin", "marketplace", "list", "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
        try:
            marketplace_rows = json.loads(marketplaces.stdout).get("marketplaces", [])
        except (json.JSONDecodeError, AttributeError):
            marketplace_rows = []
        marketplace_available = any(
            isinstance(item, dict)
            and item.get("name") == SHOAL_PLUGIN_NAME
            and _same_path(Path(str(item.get("root", ""))), export_dir)
            for item in marketplace_rows
        )
        if marketplaces.returncode != 0 or not marketplace_available:
            return result
        installed = subprocess.run(
            [_codex_cli(), "plugin", "add", f"{SHOAL_PLUGIN_NAME}@{SHOAL_PLUGIN_NAME}", "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
    except (OSError, tarfile.TarError):
        return result
    if installed.returncode == 0 and _plugin_is_installed(
        source_root=source_root, codex_home=codex_home
    ):
        result["status"] = "installed"
    return result


def _remove_plugin(*, codex_home: Path) -> bool:
    environment = dict(os.environ)
    environment["CODEX_HOME"] = str(codex_home)
    try:
        removed = subprocess.run(
            [_codex_cli(), "plugin", "remove", f"{SHOAL_PLUGIN_NAME}@{SHOAL_PLUGIN_NAME}", "--json"],
            capture_output=True, text=True, check=False, env=environment,
        )
    except OSError:
        return False
    return removed.returncode == 0


def _state_path(home: Path) -> Path:
    return home.with_name(f"{home.name}.shoal-install-state.json")


def _load_state(home: Path) -> dict | None:
    pending = _state_path(home).with_suffix(".json.pending")
    if pending.exists():
        raise InstallAbort("pending install state exists; resolve the aborted transaction before writing")
    path = _state_path(home)
    if not path.exists():
        return None
    try:
        state = strict_json_loads(path.read_bytes(), source="install state")
    except (OSError, HookRegistrationError) as exc:
        raise InstallAbort("install state is invalid; resolve it before writing") from exc
    if not isinstance(state, dict) or state.get("status") != "committed":
        raise InstallAbort("install state is not a committed transaction")
    return state


def _is_anchored(value: str) -> bool:
    """True for any absolute, rooted, drive or UNC form, whatever the host OS.

    Windows treats ``/x`` and ``C:x`` as non-absolute yet resolves them outside
    the base directory, so manifest paths are refused when either flavour sees
    an anchor.
    """
    return Path(value).is_absolute() or bool(PureWindowsPath(value).anchor)


def _home_relative_path(home: Path, relative: str, *, label: str) -> Path:
    """Resolve a manifest path while proving it remains inside Codex home."""
    candidate = home / relative
    if _is_anchored(relative) or ".." in Path(relative).parts:
        raise InstallAbort(f"{label} escapes Codex home")
    try:
        candidate.resolve(strict=False).relative_to(home.resolve(strict=False))
    except (OSError, ValueError) as exc:
        raise InstallAbort(f"{label} escapes Codex home") from exc
    return candidate


def _required_state_targets(
    policy_path: Path,
    home: Path,
    *,
    include_hooks: bool = True,
) -> frozenset[str]:
    policy_relative = policy_path.relative_to(home).as_posix()
    targets = {
        "config.toml",
        *(f"agents/{role}.toml" for role in ROLES),
        policy_relative,
    }
    if include_hooks:
        targets.update(
            {"hooks.json", "hooks/shoal_autoroute_gate.py", GUARD_SCRIPT_RELATIVE}
        )
    return frozenset(targets)


def _required_v2_state_targets(policy_path: Path, home: Path) -> frozenset[str]:
    return _required_state_targets(policy_path, home) - {"hooks.json"}


def _config_value(config: dict, dotted: str) -> tuple[bool, object | None]:
    current: object = config
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def _routing_projection(config: dict, owned_legacy: frozenset[str]) -> dict[str, object]:
    """Return only config state whose ownership belongs to shoal.

    The main-session model and effort settings are user preferences. Shoal
    supplies defaults when absent but does not claim ownership of them.
    The child concurrency value is a preference too: every valid value
    projects alike, so only a missing or invalid one counts as drift.
    """
    def value_of(path: str) -> tuple[bool, object | None]:
        present, value = _config_value(config, path)
        if path == f"agents.{AGENTS_CONCURRENCY_KEY}" and is_valid_concurrency(value):
            value = "user preference"
        elif path == "agents" and isinstance(value, dict) and is_valid_concurrency(value.get(AGENTS_CONCURRENCY_KEY)):
            value = {**value, AGENTS_CONCURRENCY_KEY: "user preference"}
        return present, value

    return {
        "agents": value_of("agents"),
        "legacy_v2": value_of("features.multi_agent_v2"),
        "owned_legacy": tuple((path, value_of(path)) for path in sorted(owned_legacy)),
    }


def _decode_config(payload: bytes, *, source: str) -> tuple[str, dict]:
    try:
        text = payload.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InstallAbort(f"{source} config.toml is invalid: {exc}") from exc
    return text, parsed


def _config_without_plugin_owned(data: dict) -> dict:
    """Drop only shoal's marketplace/plugin entries for mutation checks."""
    result = copy.deepcopy(data)
    for table_name in ("plugins", "marketplaces", "marketplace"):
        table = result.get(table_name)
        if isinstance(table, dict):
            table.pop(SHOAL_PLUGIN_NAME, None)
            table.pop(f"{SHOAL_PLUGIN_NAME}@{SHOAL_PLUGIN_NAME}", None)
            if not table:
                result.pop(table_name, None)
        elif isinstance(table, list):
            result[table_name] = [
                entry for entry in table
                if not (
                    isinstance(entry, dict)
                    and entry.get("name") in {
                        SHOAL_PLUGIN_NAME,
                        f"{SHOAL_PLUGIN_NAME}@{SHOAL_PLUGIN_NAME}",
                    }
                )
            ]
            if not result[table_name]:
                result.pop(table_name, None)
    return result


def _check_state_header(state: dict) -> tuple[bool, bool]:
    if not isinstance(state, dict) or state.get("status") != "committed":
        raise InstallAbort("install state is not a committed transaction")
    # Homes installed before shoal 3.0.0 (no state_version, or state_version 2) are not upgraded in place.
    if type(state.get("state_version")) is not int or state["state_version"] not in (3, 4):
        raise InstallAbort("install state predates shoal 3.0.0 or is malformed; reinstall")
    # guard_registration is optional (homes installed before the dispatch guard lack it).
    guard_present = "guard_registration" in state
    state_keys = set(state) - {"guard_registration"}
    # modular-install S3: a state written with --no-autoroute has no hook_registration and does not record the gate
    # script (recorded if and only if the projection is, like the guard).
    autoroute_present = "hook_registration" in state
    if not autoroute_present:
        state_keys |= {"hook_registration"}
    v3_allowed = {
        "status", "target_fingerprints", "original_targets", "owned_legacy",
        "policy_ownership", "state_version", "hook_registration",
        "plugin", "runtime_status", "rollback_backups",
    }
    v4_allowed = v3_allowed | {"reconciliation"}
    if state_keys != (v4_allowed if state["state_version"] == 4 else v3_allowed):
        raise InstallAbort("install state has missing or unknown fields")
    return guard_present, autoroute_present


def _check_plugin_and_backups(state: dict) -> None:
    if state["state_version"] == 4:
        plugin = state.get("plugin")
        if not isinstance(plugin, dict) or set(plugin) != {
            "name", "version", "status", "source_sha256"
        } or not all(isinstance(value, str) for value in plugin.values()):
            raise InstallAbort("install state plugin status is malformed")
        if plugin["name"] != SHOAL_PLUGIN_NAME or plugin["status"] not in {
            "installed", "unavailable"
        } or (plugin["source_sha256"] and not re.fullmatch(r"[0-9a-f]{64}", plugin["source_sha256"])):
            raise InstallAbort("install state plugin status is malformed")
        if state["runtime_status"] not in RUNTIME_STATUSES:
            raise InstallAbort("install state runtime status is malformed")
        rollback_backups = state["rollback_backups"]
        if not isinstance(rollback_backups, dict) or not all(
            isinstance(key, str)
            and isinstance(value, dict)
            and set(value) == {"path", "sha256", "target_sha256"}
            and isinstance(value["path"], str)
            and isinstance(value["sha256"], str)
            and isinstance(value["target_sha256"], str)
            and not _is_anchored(value["path"])
            and ".shoal-codex-" in value["path"]
            for key, value in rollback_backups.items()
        ):
            raise InstallAbort("install state rollback backup manifest is malformed")
    else:
        plugin = state.get("plugin")
        if not isinstance(plugin, dict) or set(plugin) != {
            "name", "version", "status", "source_sha256"
        } or not all(isinstance(value, str) for value in plugin.values()):
            raise InstallAbort("install state plugin status is malformed")
        if plugin["name"] != SHOAL_PLUGIN_NAME or plugin["status"] not in {
            "installed", "unavailable"
        } or (plugin["source_sha256"] and not re.fullmatch(r"[0-9a-f]{64}", plugin["source_sha256"])):
            raise InstallAbort("install state plugin status is malformed")
        if state["runtime_status"] not in RUNTIME_STATUSES:
            raise InstallAbort("install state runtime status is malformed")
        rollback_backups = state["rollback_backups"]
        if not isinstance(rollback_backups, dict) or not all(
            isinstance(key, str)
            and isinstance(value, str)
            and not _is_anchored(key)
            and Path(value).name == value
            and ".shoal-codex-" in value
            for key, value in rollback_backups.items()
        ):
            raise InstallAbort("install state rollback backup manifest is malformed")


def _check_policy_ownership(state: dict) -> None:
    if "policy_ownership" in state:
        policy_ownership = state["policy_ownership"]
        if not isinstance(policy_ownership, dict) or set(policy_ownership) != {
            "user_policy", "shoal_policy"
        }:
            raise InstallAbort("install state policy ownership is malformed")
        for entry_name in ("user_policy", "shoal_policy"):
            entry = policy_ownership[entry_name]
            if not isinstance(entry, dict) or set(entry) != {
                "path", "owner", "status", "sha256"
            }:
                raise InstallAbort("install state policy ownership is malformed")
            if not all(isinstance(entry[key], str) for key in entry):
                raise InstallAbort("install state policy ownership is malformed")


def _check_target_manifest(
    state: dict, *, home: Path, policy_path: Path, guard_present: bool, autoroute_present: bool,
) -> tuple[dict, dict, frozenset[str]]:
    targets = state.get("target_fingerprints")
    originals = state.get("original_targets")
    if not isinstance(targets, dict) or not isinstance(originals, dict):
        raise InstallAbort("install state target evidence is malformed")
    recorded = frozenset(targets)
    required = _required_v2_state_targets(policy_path, home)
    newly_managed_role_targets = {
        f"agents/{role}.toml" for role in ROLES
    }
    missing_targets = required - recorded
    # A guard script is recorded if and only if the guard projection is recorded.
    if (GUARD_SCRIPT_RELATIVE in recorded) != guard_present:
        raise InstallAbort("install state target manifest is stale or incomplete")
    if (AUTOROUTE_SCRIPT_RELATIVE in recorded) != autoroute_present:
        raise InstallAbort("install state target manifest is stale or incomplete")
    if (
        recorded - required
        or set(originals) != recorded
        or not missing_targets <= newly_managed_role_targets | {GUARD_SCRIPT_RELATIVE, AUTOROUTE_SCRIPT_RELATIVE}
    ):
        raise InstallAbort("install state target manifest is stale or incomplete")
    return targets, originals, recorded


def _check_hook_registration(
    state: dict, *, home: Path, guard_present: bool, autoroute_present: bool,
) -> str | None:
    try:
        if not autoroute_present:
            hook_projection_id = None
        else:
            hook_projection_id = validate_projection_state(state["hook_registration"])
        hooks_path = home / "hooks.json"
        if not hooks_path.is_file():
            raise HookRegistrationError("owned hooks.json is missing")
        registration = load_registration(
            hooks_path.read_bytes(), source="existing hooks.json"
        )
        if hook_projection_id is not None:
            validate_owned_projection(registration, hook_projection_id)
        if guard_present:
            recorded_guard = validate_projection_state(state["guard_registration"])
            if recorded_guard not in GUARD_PROJECTION_IDS:
                raise HookRegistrationError("guard projection state is malformed")
            validate_owned_projection(registration, recorded_guard)
    except (OSError, HookRegistrationError) as exc:
        raise InstallAbort(f"committed hook registration is invalid: {exc}") from exc
    return hook_projection_id


def _check_config_unchanged(home: Path, config_snapshot: bytes | None) -> None:
    config_path = home / "config.toml"
    config_on_disk = config_path.read_bytes() if config_path.is_file() else None
    if config_on_disk != config_snapshot:
        raise InstallAbort("config.toml changed during state validation")


def _check_target_evidence(
    *, home: Path, policy_relative: str, recorded: frozenset[str], targets: dict, originals: dict,
    allow_policy_drift: bool, accepted_drift: set[str],
) -> tuple[dict[str, bytes | None], str | None]:
    original_payloads: dict[str, bytes | None] = {}
    hook_script_fingerprint: str | None = None
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    for relative in sorted(recorded):
        fingerprint = targets.get(relative)
        evidence = originals.get(relative)
        if not isinstance(fingerprint, str) or not sha_re.fullmatch(fingerprint):
            raise InstallAbort("install state target fingerprint is malformed")
        if not isinstance(evidence, dict) or set(evidence) != {"present", "sha256", "bytes_b64"}:
            raise InstallAbort("install state original evidence is malformed")
        present, digest, encoded = evidence["present"], evidence["sha256"], evidence["bytes_b64"]
        if not isinstance(present, bool):
            raise InstallAbort("install state original presence is malformed")
        if present:
            if not isinstance(digest, str) or not sha_re.fullmatch(digest) or not isinstance(encoded, str):
                raise InstallAbort("install state original bytes are malformed")
            try:
                original = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                raise InstallAbort("install state original bytes are malformed")
            if _sha256_bytes(original) != digest:
                raise InstallAbort("install state original bytes fingerprint mismatch")
            original_payloads[relative] = original
        elif digest is not None or encoded is not None:
            raise InstallAbort("install state absent-original evidence is malformed")
        else:
            original_payloads[relative] = None
        target = home / relative
        if relative in {"config.toml", "hooks.json"}:
            continue
        if not target.is_file() or _sha256_bytes(target.read_bytes()) != fingerprint:
            if allow_policy_drift and relative == policy_relative:
                accepted_drift.add(relative)
                continue
            if allow_policy_drift and relative.startswith("agents/") and target.is_file():
                # Leave same-name role drift for the explicit role approval gate
                # in the planning pass; missing roles remain stale-state errors.
                continue
            raise InstallAbort("committed install state is stale; operator resolution required")
        if relative == "hooks/shoal_autoroute_gate.py":
            hook_script_fingerprint = fingerprint
    return original_payloads, hook_script_fingerprint


def _check_owned_legacy(state: dict) -> frozenset[str]:
    ownership = state.get("owned_legacy", {})
    if not isinstance(ownership, dict):
        raise InstallAbort("install state ownership evidence is malformed")
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    proven: set[str] = set()
    for path, evidence in ownership.items():
        if path not in LEGACY_PATHS or not isinstance(evidence, dict):
            raise InstallAbort("install state ownership evidence is malformed")
        if set(evidence) != {"original_present", "original_sha256", "original_bytes_b64"}:
            raise InstallAbort("install state ownership evidence is malformed")
        present = evidence["original_present"]
        digest = evidence["original_sha256"]
        encoded = evidence["original_bytes_b64"]
        if not isinstance(present, bool) or not present or not isinstance(digest, str) or not sha_re.fullmatch(digest) or not isinstance(encoded, str):
            raise InstallAbort("install state ownership evidence is malformed")
        try:
            original = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise InstallAbort("install state ownership evidence is malformed")
        if _sha256_bytes(original) != digest:
            raise InstallAbort("install state ownership fingerprint mismatch")
        proven.add(path)
    return frozenset(proven)


def _check_config_provenance(
    *, config_snapshot: bytes | None, targets: dict, original_payloads: dict[str, bytes | None],
    owned: frozenset[str], accepted_drift: set[str],
) -> bool:
    if config_snapshot is None:
        raise InstallAbort("committed install state is stale; operator resolution required")

    recorded_config_digest = targets["config.toml"]
    original_config = original_payloads["config.toml"] or b""
    original_text, original_parsed = _decode_config(
        original_config, source="install state original"
    )
    original_features = original_parsed.get("features", {})
    migration_proven = (
        isinstance(original_features, dict)
        and "multi_agent_v2" in original_features
    )
    reconstructed, _ = merge_config_text(
        original_text,
        owned_legacy=owned,
        migration_proven=migration_proven,
    )
    if _sha256_bytes(original_config) == recorded_config_digest:
        expected_config = original_config
    elif _sha256_bytes(reconstructed.encode()) == recorded_config_digest:
        expected_config = reconstructed.encode()
    else:
        _, reconstructed_parsed = _decode_config(
            reconstructed.encode(), source="reconstructed committed"
        )
        _, current_parsed = _decode_config(config_snapshot, source="current")
        if _routing_projection(current_parsed, owned) != _routing_projection(
            reconstructed_parsed, owned
        ):
            raise InstallAbort("committed config provenance cannot be reconstructed")
        expected_config = config_snapshot

    if _sha256_bytes(config_snapshot) != recorded_config_digest:
        accepted_drift.add("config.toml")
        _, expected_parsed = _decode_config(
            expected_config, source="reconstructed committed"
        )
        _, current_parsed = _decode_config(config_snapshot, source="current")
        if _routing_projection(current_parsed, owned) != _routing_projection(
            expected_parsed, owned
        ):
            raise InstallAbort("committed config routing projection is stale")
    return migration_proven


def _check_accepted_preimage(
    relative: str, preimage: object, *, home: Path, policy_path: Path, policy_relative: str,
) -> None:
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    identity_fields = {
        "link_path", "target_path", "policy_root", "symlink", "link_dev",
        "link_ino", "target_dev", "target_ino", "target_sha256",
    }
    if not isinstance(preimage, dict) or set(preimage) != identity_fields | {"sha256"}:
        raise InstallAbort("install state accepted preimage is malformed")
    if not isinstance(preimage["sha256"], str) or not sha_re.fullmatch(preimage["sha256"]):
        raise InstallAbort("install state accepted preimage is malformed")
    if (
        not all(isinstance(preimage[key], str) for key in ("link_path", "target_path", "policy_root", "target_sha256"))
        or not isinstance(preimage["symlink"], bool)
        or type(preimage["target_dev"]) is not int
        or type(preimage["target_ino"]) is not int
        or (preimage["link_dev"] is not None and type(preimage["link_dev"]) is not int)
        or (preimage["link_ino"] is not None and type(preimage["link_ino"]) is not int)
        or not sha_re.fullmatch(preimage["target_sha256"])
        or preimage["sha256"] != preimage["target_sha256"]
        or (
            preimage["symlink"]
            and (preimage["link_dev"] is None or preimage["link_ino"] is None)
        )
        or (
            not preimage["symlink"]
            and (preimage["link_dev"] is not None or preimage["link_ino"] is not None)
        )
    ):
        raise InstallAbort("install state accepted preimage is malformed")
    expected_link = policy_path if relative == policy_relative else home / relative
    try:
        expected_target = expected_link.resolve(strict=True)
    except OSError as exc:
        raise InstallAbort("install state accepted preimage is unavailable") from exc
    if preimage["link_path"] != str(expected_link):
        raise InstallAbort("install state accepted preimage path is malformed")
    if preimage["symlink"]:
        if relative != policy_relative or not expected_link.is_symlink():
            raise InstallAbort("install state accepted preimage symlink identity is malformed")
        try:
            root = Path(preimage["policy_root"]).resolve(strict=True)
            expected_target.relative_to(root)
        except (OSError, ValueError) as exc:
            raise InstallAbort("install state accepted preimage root is malformed") from exc
        if (
            not root.is_dir()
            or preimage["policy_root"] != str(root)
            or preimage["target_path"] != str(expected_target)
        ):
            raise InstallAbort("install state accepted preimage symlink identity is malformed")
    elif (
        expected_link.is_symlink()
        or preimage["policy_root"]
        or preimage["target_path"] != str(expected_target)
        or preimage["link_dev"] is not None
        or preimage["link_ino"] is not None
    ):
        raise InstallAbort("install state accepted preimage path is malformed")


def _check_previous_state_backup(
    reconciliation: dict, *, home: Path, previous_state_sha256: str,
) -> None:
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    previous_state_backup = reconciliation["previous_state_backup"]
    if previous_state_backup is not None:
        if not isinstance(previous_state_backup, dict) or set(previous_state_backup) != {"path", "sha256"}:
            raise InstallAbort("install state previous state backup is malformed")
        backup_path = previous_state_backup["path"]
        backup_sha256 = previous_state_backup["sha256"]
        if (
            not isinstance(backup_path, str)
            or _is_anchored(backup_path)
            or ".shoal-codex-" not in backup_path
            or not isinstance(backup_sha256, str)
            or not sha_re.fullmatch(backup_sha256)
        ):
            raise InstallAbort("install state previous state backup is malformed")
        state_backup_path = _home_relative_path(
            _state_path(home).parent,
            backup_path,
            label="install state backup",
        )
        if (
            state_backup_path.is_symlink()
            or not state_backup_path.is_file()
            or _sha256_bytes(state_backup_path.read_bytes()) != backup_sha256
        ):
            raise InstallAbort("install state previous state backup is unavailable")
    elif previous_state_sha256:
        raise InstallAbort("install state previous state backup is missing")


def _check_rollback_backups(
    state: dict, *, home: Path, recorded: frozenset[str], targets: dict, originals: dict,
    accepted_targets: list[str],
) -> None:
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    rollback_backups = state["rollback_backups"]
    required_backups = set(accepted_targets)
    for relative in recorded:
        evidence = originals[relative]
        if evidence["present"] and evidence["sha256"] != targets[relative]:
            required_backups.add(relative)
    # The equality gate also guarantees every backup key is a recorded target.
    if set(rollback_backups) != required_backups:
        raise InstallAbort("install state rollback backup manifest is incomplete")
    if any(not originals[relative]["present"] for relative in accepted_targets):
        raise InstallAbort("install state accepted target has no original evidence")
    for relative, backup in rollback_backups.items():
        path = _home_relative_path(
            home,
            backup["path"],
            label="install state rollback backup",
        )
        if (
            path.is_symlink()
            or not path.is_file()
            or not sha_re.fullmatch(backup["sha256"])
            or not sha_re.fullmatch(backup["target_sha256"])
            or _sha256_bytes(path.read_bytes()) != backup["sha256"]
            or backup["target_sha256"] != (originals[relative]["sha256"] or "")
        ):
            raise InstallAbort("install state rollback backup is unavailable")


def _check_reconciliation(
    state: dict, *, home: Path, policy_path: Path, policy_relative: str,
    recorded: frozenset[str], targets: dict, originals: dict,
) -> None:
    sha_re = re.compile(r"^[0-9a-f]{64}$")
    reconciliation = state.get("reconciliation")
    if not isinstance(reconciliation, dict) or set(reconciliation) != {
        "accepted_targets",
        "previous_state_sha256",
        "previous_state_backup",
        "previous_target_fingerprints",
        "accepted_preimages",
        "post_merge_target_fingerprints",
    }:
        raise InstallAbort("install state reconciliation metadata is malformed")
    accepted_targets = reconciliation["accepted_targets"]
    if not isinstance(accepted_targets, list) or not all(
        isinstance(value, str) for value in accepted_targets
    ):
        raise InstallAbort("install state reconciliation targets are malformed")
    if (
        accepted_targets != sorted(set(accepted_targets))
        or not accepted_targets
        or not set(accepted_targets) <= {policy_relative, "config.toml"}
        or not set(accepted_targets) <= recorded
    ):
        raise InstallAbort("install state reconciliation targets are malformed")
    previous_state_sha256 = reconciliation["previous_state_sha256"]
    if not isinstance(previous_state_sha256, str) or (
        previous_state_sha256 and not sha_re.fullmatch(previous_state_sha256)
    ):
        raise InstallAbort("install state previous state digest is malformed")
    _check_previous_state_backup(
        reconciliation, home=home, previous_state_sha256=previous_state_sha256
    )
    previous_targets = reconciliation["previous_target_fingerprints"]
    if not isinstance(previous_targets, dict) or set(previous_targets) - recorded or not all(
        isinstance(value, str) and sha_re.fullmatch(value)
        for value in previous_targets.values()
    ):
        raise InstallAbort("install state previous target fingerprints are malformed")
    preimages = reconciliation["accepted_preimages"]
    if not isinstance(preimages, dict) or set(preimages) != set(accepted_targets):
        raise InstallAbort("install state accepted preimages are malformed")
    for relative, preimage in preimages.items():
        _check_accepted_preimage(
            relative, preimage, home=home, policy_path=policy_path, policy_relative=policy_relative
        )
    post_merge = reconciliation["post_merge_target_fingerprints"]
    if not isinstance(post_merge, dict) or set(post_merge) != recorded or any(
        post_merge.get(key) != targets.get(key) for key in recorded
    ):
        raise InstallAbort("install state post-merge fingerprints are malformed")
    _check_rollback_backups(
        state, home=home, recorded=recorded, targets=targets, originals=originals,
        accepted_targets=accepted_targets,
    )


def _validate_committed_state(
    state: dict,
    *,
    home: Path,
    policy_path: Path,
    config_snapshot: bytes | None,
    allow_policy_drift: bool = False,
) -> tuple[frozenset[str], bool, str | None, bool, str | None, frozenset[str]]:
    """Validate sidecar provenance, including event-bound hook ownership."""
    guard_present, autoroute_present = _check_state_header(state)
    _check_plugin_and_backups(state)
    _check_policy_ownership(state)
    targets, originals, recorded = _check_target_manifest(
        state, home=home, policy_path=policy_path,
        guard_present=guard_present, autoroute_present=autoroute_present,
    )
    policy_relative = policy_path.relative_to(home).as_posix()
    accepted_drift: set[str] = set()
    hook_projection_id = _check_hook_registration(
        state, home=home, guard_present=guard_present, autoroute_present=autoroute_present
    )
    _check_config_unchanged(home, config_snapshot)
    original_payloads, hook_script_fingerprint = _check_target_evidence(
        home=home, policy_relative=policy_relative, recorded=recorded, targets=targets,
        originals=originals, allow_policy_drift=allow_policy_drift, accepted_drift=accepted_drift,
    )
    owned = _check_owned_legacy(state)
    migration_proven = _check_config_provenance(
        config_snapshot=config_snapshot, targets=targets, original_payloads=original_payloads,
        owned=owned, accepted_drift=accepted_drift,
    )
    if state["state_version"] == 4:
        _check_reconciliation(
            state, home=home, policy_path=policy_path, policy_relative=policy_relative,
            recorded=recorded, targets=targets, originals=originals,
        )
    return (
        owned,
        migration_proven,
        hook_projection_id,
        hook_script_fingerprint,
        frozenset(accepted_drift),
    )


def _config_path_present(data: dict, dotted: str) -> bool:
    current: object = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False
        current = current[segment]
    return True


def _backup_owned_legacy(home: Path, config_text: str) -> frozenset[str]:
    """Use an earliest matching pristine backup as per-key ownership proof."""
    try:
        current = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError:
        return frozenset()
    features = current.get("features", {})
    v2 = features.get("multi_agent_v2", {}) if isinstance(features, dict) else {}
    agents = current.get("agents", {})
    complete_adapter = (
        isinstance(features, dict) and features.get("multi_agent") is True and
        isinstance(v2, dict) and v2.get("tool_namespace") == "agents" and
        v2.get("hide_spawn_agent_metadata") is False and
        v2.get("max_concurrent_threads_per_session") == 4 and
        isinstance(agents, dict) and agents.get("max_threads") == 3
    )
    if not complete_adapter:
        return frozenset()
    # A filename is not provenance. Only release-pinned pristine bytes are
    # acceptable here; arbitrary user backups never authorize deletion.
    # Only the exact released complete adapter snapshot is backup evidence.
    # Empty or partial user backups are never ownership proof.
    known_pristine_digests = frozenset({
        "2c78ed5bf224914829127bf5c3c6537cf6277f7602577a68d8497df4922bc269",
    })
    candidates = sorted(
        path for pattern, _, _ in BACKUP_NAMING for path in home.glob(f"config.toml{pattern}*")
    )
    for backup in candidates:
        try:
            backup_bytes = backup.read_bytes()
            digest_matches = _sha256_bytes(backup_bytes) in known_pristine_digests
            blank_legacy_matches = backup_bytes == b"" and any(
                backup.name.startswith(f"config.toml{pattern}")
                and backup.with_name(f"{backup.name}{suffix}").read_text(encoding="utf-8") == proof
                for pattern, suffix, proof in BACKUP_NAMING
                if backup.with_name(f"{backup.name}{suffix}").is_file()
            )
            if not digest_matches and not blank_legacy_matches:
                continue
        except OSError:
            continue
        try:
            pristine = tomllib.loads(backup_bytes.decode("utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if blank_legacy_matches or all(_config_path_present(pristine, path) for path in LEGACY_PATHS):
            return frozenset(LEGACY_PATHS)
    return frozenset()


def _assert_agents_root(agents: Path, home: Path) -> None:
    """Fail closed if the role root is swapped or escapes its home."""
    if agents.is_symlink():
        raise InstallAbort("agents root must not be a symlink")
    try:
        home_real = home.resolve(strict=False)
        agents_real = agents.resolve(strict=False)
        agents_real.relative_to(home_real)
    except (OSError, ValueError) as exc:
        raise InstallAbort("agents root escapes Codex home") from exc
    if not agents.exists():
        return
    if not agents.is_dir():
        raise InstallAbort("agents path is not a directory")
    seen: set[str] = set()
    for path in sorted(agents.rglob("*.toml")):
        if path.is_symlink():
            raise InstallAbort(f"unsafe role symlink: {path}")
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise InstallAbort(f"malformed role TOML: {path}") from exc
        name = data.get("name")
        if not isinstance(name, str) or name != path.stem:
            raise InstallAbort(f"role filename/name mismatch: {path}")
        if name in seen:
            raise InstallAbort(f"duplicate role name: {name}")
        seen.add(name)
        errors = validate_agent(data)
        if errors:
            raise InstallAbort(f"invalid role {path}: {'; '.join(errors)}")


def _destination(path: Path) -> Path:
    if path.is_symlink():
        target = path.resolve(strict=True)
        if not target.is_file():
            raise InstallAbort(f"refusing non-file symlink target: {path}")
        return target
    return path


def _assert_hook_targets(codex_home: Path) -> None:
    """Reject symlinked or non-regular source-owned hook target paths."""
    hooks_root = codex_home / "hooks"
    try:
        home_real = codex_home.resolve(strict=False)
        hooks_real = hooks_root.resolve(strict=False)
        hooks_real.relative_to(home_real)
    except (OSError, ValueError) as exc:
        raise InstallAbort("hooks root escapes Codex home") from exc
    if hooks_root.exists() or hooks_root.is_symlink():
        if hooks_root.is_symlink() or not hooks_root.is_dir():
            raise InstallAbort("hooks root must be a non-symlink directory")
    for path in (
        codex_home / "hooks.json",
        hooks_root / "shoal_autoroute_gate.py",
        hooks_root / "shoal_guard.py",
    ):
        if not path.exists() and not path.is_symlink():
            continue
        try:
            info = path.lstat()
        except OSError as exc:
            raise InstallAbort("hook target is unavailable") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InstallAbort("hook target must be a regular non-symlink file")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _atomic_write(path: Path, payload: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.shoal-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if not IS_WINDOWS:
            os.chmod(temp, stat.S_IMODE(mode))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _copy_backup_no_follow(
    source: Path,
    backup: Path,
    expected_original: bytes,
) -> None:
    """Create a rollback copy without following a raced backup symlink."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    source_fd: int | None = None
    backup_fd: int | None = None
    try:
        # Windows has no O_NOFOLLOW and cannot open a directory: lstat first, then
        # prove the opened handle is that same non-symlink file.
        try:
            linked = source.lstat()
        except OSError as exc:
            raise InstallAbort(f"rollback source changed: {source}") from exc
        if stat.S_ISLNK(linked.st_mode):
            raise InstallAbort(f"rollback source changed: {source}")
        if not stat.S_ISREG(linked.st_mode):
            raise InstallAbort(f"rollback source is not a regular file: {source}")
        try:
            source_fd = os.open(source, os.O_RDONLY | nofollow | binary)
            source_stat = os.fstat(source_fd)
        except OSError as exc:
            raise InstallAbort(f"rollback source changed: {source}") from exc
        if not stat.S_ISREG(source_stat.st_mode):
            raise InstallAbort(f"rollback source is not a regular file: {source}")
        if (source_stat.st_dev, source_stat.st_ino) != (linked.st_dev, linked.st_ino):
            raise InstallAbort(f"rollback source changed: {source}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        payload = b"".join(chunks)
        if payload != expected_original:
            raise InstallAbort(f"rollback source changed while copying: {source}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow | binary
        try:
            backup_fd = os.open(backup, flags, 0o600)
        except FileExistsError as exc:
            raise InstallAbort(f"rollback backup path raced: {backup}") from exc
        except OSError as exc:
            raise InstallAbort(f"rollback backup is unavailable: {backup}") from exc
        view = memoryview(payload)
        while view:
            written = os.write(backup_fd, view)
            if written <= 0:
                raise InstallAbort(f"rollback backup write failed: {backup}")
            view = view[written:]
        os.fsync(backup_fd)
        created = os.fstat(backup_fd)
        if not stat.S_ISREG(created.st_mode):
            raise InstallAbort(f"rollback backup is not a regular file: {backup}")
        try:
            on_disk = backup.lstat()
        except OSError as exc:
            raise InstallAbort(f"rollback backup changed while copying: {backup}") from exc
        if (
            stat.S_ISLNK(on_disk.st_mode)
            or on_disk.st_dev != created.st_dev
            or on_disk.st_ino != created.st_ino
        ):
            raise InstallAbort(f"rollback backup changed while copying: {backup}")
    finally:
        if backup_fd is not None:
            os.close(backup_fd)
        if source_fd is not None:
            os.close(source_fd)


def _replace_staged(
    temp: Path,
    destination: Path,
    expected_original: bytes | None,
    *,
    role_directory_fd: int | None,
) -> None:
    """Last-moment compare-and-replace seam used by transaction race tests."""
    actual = destination.read_bytes() if destination.is_file() else None
    if actual != expected_original:
        raise InstallAbort(f"{destination} changed immediately before replacement")
    if role_directory_fd is None:
        os.replace(temp, destination)
    else:
        os.replace(temp, destination.name, dst_dir_fd=role_directory_fd)


def _atomic_write_if_unchanged(
    path: Path,
    payload: bytes,
    mode: int,
    expected_original: bytes | None,
) -> None:
    current = path.read_bytes() if path.is_file() else None
    if current != expected_original:
        raise InstallAbort(f"{path} changed immediately before state publication")
    _atomic_write(path, payload, mode)


def _open_agents_directory(agents_root: Path) -> int | None:
    if IS_WINDOWS:
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(agents_root, flags)


def _write_destination(path: Path, policy_identity: PolicyTargetIdentity | None) -> Path:
    if (
        policy_identity is not None
        and policy_identity.symlink
        and path == policy_identity.link_path
    ):
        return policy_identity.target_path
    return _destination(path)


def _planned_backup_path(
    path: Path,
    *,
    codex_home: Path,
    policy_identity: PolicyTargetIdentity | None,
    stamp: str,
) -> Path:
    destination = _write_destination(path, policy_identity)
    if policy_identity is not None and path == policy_identity.link_path and policy_identity.symlink:
        backup = codex_home / f"{path.name}.shoal-codex-{stamp}"
    else:
        backup = destination.with_name(f"{destination.name}.shoal-codex-{stamp}")
    try:
        backup.relative_to(codex_home)
    except ValueError as exc:
        raise InstallAbort("rollback backup escapes Codex home") from exc
    return backup


def _planned_backup_paths(
    writes: list[tuple[Path, bytes, int, bytes | None]],
    *,
    codex_home: Path,
    policy_identity: PolicyTargetIdentity | None,
    stamp: str,
) -> dict[Path, Path]:
    result: dict[Path, Path] = {}
    for path, _, _, original in writes:
        if original is None:
            continue
        result[path] = _planned_backup_path(
            path,
            codex_home=codex_home,
            policy_identity=policy_identity,
            stamp=stamp,
        )
    return result


def _commit(writes: list[tuple[Path, bytes, int, bytes | None]], stamp: str,
            *, agents_root: Path, hooks_root: Path, codex_home: Path,
            policy_path: Path,
            policy_identity: PolicyTargetIdentity | None = None,
            backup_paths: dict[Path, Path] | None = None,
            unbacked_paths: frozenset[Path] = frozenset(),
            ) -> list[tuple[Path, bytes | None, bytes, int]]:
    _assert_active_instruction_file(codex_home, policy_path)
    _assert_hook_targets(codex_home)
    _assert_policy_identity(policy_identity)
    backup_paths = backup_paths or _planned_backup_paths(
        writes,
        codex_home=codex_home,
        policy_identity=policy_identity,
        stamp=stamp,
    )
    staged: list[tuple[Path, Path, Path, bytes | None, bool, bool]] = []
    expected_post = {
        _write_destination(path, policy_identity): payload
        for path, payload, _, _ in writes
    }
    agents_root.mkdir(parents=True, exist_ok=True)
    _assert_agents_root(agents_root, codex_home)
    hooks_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _assert_hook_targets(codex_home)
    agents_fd: int | None = None
    try:
        # Windows cannot open a directory with os.open for the dir_fd form of
        # os.replace. Use the ordinary path-based replacement there; the
        # surrounding containment and fingerprint checks still apply.
        agents_fd = _open_agents_directory(agents_root)
        for path, payload, mode, original in writes:
            is_role = path.parent == agents_root
            is_hook = path == codex_home / "hooks.json" or path.parent == hooks_root
            if is_role:
                _assert_agents_root(agents_root, codex_home)
            if is_hook:
                _assert_hook_targets(codex_home)
            dest = _write_destination(path, policy_identity)
            dest.parent.mkdir(parents=True, exist_ok=True)
            temp_dir = codex_home if is_role else dest.parent
            fd, name = tempfile.mkstemp(prefix=f".{dest.name}.shoal-", dir=temp_dir)
            temp = Path(name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload); handle.flush(); os.fsync(handle.fileno())
            os.chmod(temp, stat.S_IMODE(dest.stat().st_mode) if dest.is_file() else mode)
            staged.append((path, dest, temp, original, is_role, is_hook))
        _assert_policy_identity(policy_identity)
        for _, dest, _, original, _, _ in staged:
            actual = dest.read_bytes() if dest.is_file() else None
            if actual != original:
                raise InstallAbort(f"{dest} changed while install was planned")
        _assert_active_instruction_file(codex_home, policy_path)
        _assert_policy_identity(policy_identity)
        for source_path, dest, _, original, _, _ in staged:
            if original is not None:
                backup = backup_paths.get(source_path)
                if backup is None:
                    if source_path in unbacked_paths:
                        continue
                    raise InstallAbort("rollback backup path is missing")
                if backup.exists() or backup.is_symlink():
                    raise InstallAbort(f"rollback backup already exists: {backup}")
                _copy_backup_no_follow(dest, backup, original)
        applied: list[tuple[Path, bytes | None, bytes, int]] = []
        try:
            for _, dest, temp, original, is_role, is_hook in staged:
                payload = expected_post[dest]
                mode = stat.S_IMODE(dest.stat().st_mode) if dest.is_file() else 0o600
                if is_role:
                    _assert_agents_root(agents_root, codex_home)
                else:
                    if is_hook:
                        _assert_hook_targets(codex_home)
                _replace_staged(
                    temp,
                    dest,
                    original,
                    role_directory_fd=agents_fd if is_role else None,
                )
                applied.append((dest, original, payload, mode))
                if policy_identity is not None and dest == _write_destination(
                    policy_identity.link_path,
                    policy_identity,
                ):
                    _assert_policy_identity(
                        policy_identity,
                        expected_sha256=_sha256_bytes(payload),
                    )
            for destination, expected in expected_post.items():
                if not destination.is_file() or destination.read_bytes() != expected:
                    raise InstallAbort("post-write target fingerprint mismatch")
            _assert_active_instruction_file(codex_home, policy_path)
            policy_destination = (
                _write_destination(policy_identity.link_path, policy_identity)
                if policy_identity is not None
                else None
            )
            if policy_destination is not None and policy_destination in expected_post:
                _assert_policy_identity(
                    policy_identity,
                    expected_sha256=_sha256_bytes(expected_post[policy_destination]),
                )
            else:
                _assert_policy_identity(policy_identity)
        except (OSError, InstallAbort):
            for dest, original, payload, mode in reversed(applied):
                current = dest.read_bytes() if dest.is_file() else None
                if current != payload:
                    continue
                if original is None:
                    dest.unlink(missing_ok=True)
                else:
                    _atomic_write(dest, original, mode)
            raise
        return applied
    finally:
        if agents_fd is not None:
            os.close(agents_fd)
        for _, _, temp, _, _, _ in staged:
            temp.unlink(missing_ok=True)


def _read_role_target(path: Path) -> bytes | None:
    """Read one role target without accepting symlink or special-file paths."""
    if path.is_symlink():
        raise InstallAbort(f"role target must be a regular non-symlink file: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise InstallAbort(f"role target must be a regular file: {path}")
    return path.read_bytes()


def _role_writes(
    *,
    source_root: Path,
    codex_home: Path,
    approved_drift_roles: set[str],
) -> tuple[Path, list[tuple[Path, bytes, int, bytes | None]], list[str]]:
    """Plan only role-manifest writes, independent of policy and hook state."""
    source_agents = source_root / "templates" / "agents"
    if source_agents.is_symlink() or not source_agents.is_dir():
        raise InstallAbort("source role manifest is unavailable")
    source_problems = validate_dir(source_agents, expected_names=ROLES)
    if source_problems:
        raise InstallAbort("source role manifest invalid: " + "; ".join(source_problems))

    agents = codex_home / "agents"
    _assert_agents_root(agents, codex_home)
    writes: list[tuple[Path, bytes, int, bytes | None]] = []
    notes: list[str] = []
    for role in sorted(ROLES):
        source = source_agents / f"{role}.toml"
        payload = source.read_bytes()
        target = agents / f"{role}.toml"
        current = _read_role_target(target)
        if current == payload:
            continue
        if current is not None:
            if role not in approved_drift_roles:
                raise InstallAbort(
                    f"installed_role_drift: agents/{role}.toml requires explicit replacement approval"
                )
            notes.append(f"replaced drifted role {role} with upstream canonical bytes")
        else:
            notes.append(f"installed missing role {role}")
        writes.append((target, payload, 0o600, current))
    return agents, writes, notes


def _role_backup_path(target: Path, codex_home: Path, stamp: str) -> Path:
    """Return a contained rollback path for one role target."""
    try:
        target.relative_to(codex_home)
    except ValueError as exc:
        raise InstallAbort("role rollback backup escapes Codex home") from exc
    return target.with_name(f"{target.name}.shoal-codex-{stamp}")


def _commit_role_writes(
    writes: list[tuple[Path, bytes, int, bytes | None]],
    *,
    agents_root: Path,
    codex_home: Path,
    stamp: str,
) -> list[tuple[Path, bytes | None, bytes, int]]:
    """Atomically commit an isolated role update with per-file backups."""
    if not writes:
        return []
    agents_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _assert_agents_root(agents_root, codex_home)
    agents_fd: int | None = None
    staged: list[tuple[Path, Path, bytes | None, bytes, int]] = []
    try:
        agents_fd = _open_agents_directory(agents_root)
        for target, payload, mode, original in writes:
            if target.parent != agents_root:
                raise InstallAbort("role target escapes agents root")
            if _read_role_target(target) != original:
                raise InstallAbort(f"{target} changed while install was planned")
            if original is not None:
                backup = _role_backup_path(target, codex_home, stamp)
                if backup.exists() or backup.is_symlink():
                    raise InstallAbort(f"rollback backup already exists: {backup}")
                _copy_backup_no_follow(target, backup, original)
            fd, name = tempfile.mkstemp(
                prefix=f".{target.name}.shoal-",
                dir=codex_home,
            )
            temp = Path(name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if not IS_WINDOWS:
                os.chmod(temp, stat.S_IMODE(mode))
            staged.append((target, temp, original, payload, mode))

        for target, _, original, _, _ in staged:
            if _read_role_target(target) != original:
                raise InstallAbort(f"{target} changed while install was planned")

        applied: list[tuple[Path, bytes | None, bytes, int]] = []
        try:
            for target, temp, original, payload, mode in staged:
                if _read_role_target(target) != original:
                    raise InstallAbort(f"{target} changed immediately before replacement")
                if agents_fd is None:
                    os.replace(temp, target)
                else:
                    os.replace(temp, target.name, dst_dir_fd=agents_fd)
                applied.append((target, original, payload, mode))
            expected_payloads = {target: payload for target, _, payload, _ in applied}
            for target, payload in expected_payloads.items():
                if _read_role_target(target) != payload:
                    raise InstallAbort("post-write role fingerprint mismatch")
            return applied
        except (OSError, InstallAbort):
            for target, original, payload, mode in reversed(applied):
                try:
                    current = _read_role_target(target)
                except InstallAbort:
                    continue
                if current != payload:
                    continue
                if original is None:
                    target.unlink(missing_ok=True)
                else:
                    _atomic_write(target, original, mode)
            raise
    finally:
        if agents_fd is not None:
            os.close(agents_fd)
        for _, temp, _, _, _ in staged:
            temp.unlink(missing_ok=True)


def _renamed_role_removals(agents: Path) -> tuple[list[tuple[Path, bytes]], list[str]]:
    """Old-name role files to remove (unmodified released bytes) and those left as drift."""
    removals: list[tuple[Path, bytes]] = []
    drift: list[str] = []
    for old, digests in sorted(RENAMED_ROLE_LEGACY_DIGESTS.items()):
        target = agents / f"{old}.toml"
        if not (target.is_symlink() or target.exists()):
            continue
        if target.is_symlink() or not target.is_file():
            drift.append(f"agents/{old}.toml is not a regular file")
            continue
        current = target.read_bytes()
        if _sha256_bytes(current) in digests:
            removals.append((target, current))
        else:
            drift.append(f"agents/{old}.toml differs from every released shoal template")
    return removals, drift


def _removal_notes(
    removals: list[tuple[Path, bytes]], drift: list[str], *, dry_run: bool
) -> list[str]:
    verb = "would remove" if dry_run else "removed"
    return [
        f"{verb} renamed role {target.name} (unmodified released shoal template; backup kept)"
        for target, _ in removals
    ] + [f"renamed role drift: {item}; left in place" for item in drift]


def _commit_role_removals(
    removals: list[tuple[Path, bytes]],
    *,
    agents_root: Path,
    codex_home: Path,
    stamp: str,
) -> None:
    """Back up every old-name role, then remove them; restore all of them if any step fails."""
    if not removals:
        return
    _assert_agents_root(agents_root, codex_home)
    modes: dict[Path, int] = {}
    for target, original in removals:
        if target.parent != agents_root:
            raise InstallAbort("role target escapes agents root")
        if _read_role_target(target) != original:
            raise InstallAbort(f"{target} changed while install was planned")
        backup = _role_backup_path(target, codex_home, stamp)
        if backup.exists() or backup.is_symlink():
            raise InstallAbort(f"rollback backup already exists: {backup}")
        _copy_backup_no_follow(target, backup, original)
        modes[target] = stat.S_IMODE(target.stat().st_mode)
    removed: list[tuple[Path, bytes]] = []
    try:
        for target, original in removals:
            if _read_role_target(target) != original:
                raise InstallAbort(f"{target} changed immediately before removal")
            target.unlink()
            removed.append((target, original))
    except (OSError, InstallAbort):
        for target, original in reversed(removed):
            if not (target.exists() or target.is_symlink()):
                _atomic_write(target, original, modes[target])
        raise


def install_roles(
    *,
    source_root: Path,
    codex_home: Path,
    dry_run: bool,
    check_codex: bool = True,
    replace_drifted_roles: bool = False,
    replace_drifted_role: tuple[str, ...] = (),
) -> int:
    """Install only native roles when other Codex home paths are co-managed."""
    unknown_drift_roles = set(replace_drifted_role) - set(ROLES)
    if unknown_drift_roles:
        raise InstallAbort(
            "unknown drifted role: " + ", ".join(sorted(unknown_drift_roles))
        )
    approved_drift_roles = (
        set(ROLES) if replace_drifted_roles else set(replace_drifted_role)
    )
    if check_codex:
        try:
            completed = subprocess.run(
                [_codex_cli(), "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            completed = None
        version = parse_codex_version(
            (completed.stdout + completed.stderr)
            if completed and completed.returncode == 0
            else ""
        )
        if version is None:
            print("error: version_parse_failed", file=sys.stderr)
            return 2
        if version < MIN_COMPATIBLE_CODEX_VERSION:
            minimum = ".".join(str(part) for part in MIN_COMPATIBLE_CODEX_VERSION)
            print(
                f"error: version_below_minimum (requires >= {minimum})",
                file=sys.stderr,
            )
            return 2

    agents, writes, notes = _role_writes(
        source_root=source_root,
        codex_home=codex_home,
        approved_drift_roles=approved_drift_roles,
    )
    removals, removal_drift = _renamed_role_removals(agents)
    notes += _removal_notes(removals, removal_drift, dry_run=dry_run)
    if dry_run:
        for note in notes:
            print(f"note: {note}")
        if not writes and not removals:
            print("already up to date; nothing to change")
            return 0
        for target, _, _, original in writes:
            print(f"would change primary: {target.relative_to(codex_home).as_posix()}")
            if original is not None:
                backup = _role_backup_path(target, codex_home, "<timestamp>")
                print(
                    "allowed transaction artifact: "
                    f"{backup.relative_to(codex_home).as_posix()}"
                )
        for target, _ in removals:
            print(f"would remove primary: {target.relative_to(codex_home).as_posix()}")
            backup = _role_backup_path(target, codex_home, "<timestamp>")
            print(f"allowed transaction artifact: {backup.relative_to(codex_home).as_posix()}")
        return 0

    stamp = _stamp()
    _commit_role_writes(
        writes,
        agents_root=agents,
        codex_home=codex_home,
        stamp=stamp,
    )
    _commit_role_removals(removals, agents_root=agents, codex_home=codex_home, stamp=stamp)
    for note in notes:
        print(f"note: {note}")
    print(
        "changed native role manifest"
        if writes or removals
        else "already up to date; nothing to change"
    )
    return 0


@dataclass
class _Plan:
    """Everything install() plans before the first write, plus the transaction state it fills in later."""

    source_root: Path
    codex_home: Path
    dry_run: bool
    reconcile_current: bool
    with_autoroute: bool
    with_guard: bool
    config_path: Path
    config_snapshot: bytes | None
    config_text: str
    user_policy_path: Path
    policy_path: Path
    policy_identity: PolicyTargetIdentity | None
    policy_bytes: bytes | None
    state: dict | None
    owned: frozenset
    owned_hook_projection: str | None
    owned_guard_projection: str | None
    proven_hook_script_fingerprint: str | None
    proven_guard_script_fingerprint: str | None
    notes: list[str]
    policy_payload: bytes
    policy_ownership: dict
    plugin: dict
    plugin_was_installed: bool
    plugin_install_needed: bool
    runtime_status: str
    legacy_v2: bool
    new_config: str
    # filled by _plan_writes
    writes: list = None
    agents: Path = None
    hooks_root: Path = None
    hooks_registration: Path = None
    hook_script: Path = None
    guard_script: Path = None
    removals: list = None
    script_removals: list = None
    windows_warnings: list = None
    desired_hook_projection: str | None = None
    desired_guard_projection: str | None = None
    # filled by _plan_state
    inventory: list = None
    pre_targets: dict = None
    expected_inventory: dict = None
    state_pre_targets: dict = None
    expected_state_inventory: dict = None
    policy_relative: str = ""
    state_path: Path = None
    state_original: bytes | None = None
    state_version: int = 3
    accepted_targets: set = None
    accepted_preimages: dict = None
    reconciliation_previous_targets: dict = None
    state_needs_publication: bool = False
    # filled by _prepare_transaction / _publish
    stamp: str = ""
    backup_paths: dict = None
    backup_originals: dict = None
    unbacked_paths: frozenset = frozenset()
    rollback_backups: dict = None
    pending: Path = None
    pending_record: dict = None
    pending_payload: bytes = b""
    previous_state_backup: dict | None = None
    state_backup_path: Path | None = None
    applied: list = None
    state_payload: bytes | None = None
    plugin_activated: bool = False


def _check_codex(*, source_root: Path, codex_home: Path, allow_plugin_downgrade: bool) -> int | None:
    try:
        completed = subprocess.run([_codex_cli(), "--version"], capture_output=True, text=True, check=False)
    except OSError:
        completed = None
    version = parse_codex_version((completed.stdout + completed.stderr) if completed and completed.returncode == 0 else "")
    if version is None:
        print("error: version_parse_failed", file=sys.stderr); return 2
    if version < MIN_COMPATIBLE_CODEX_VERSION:
        minimum = ".".join(str(part) for part in MIN_COMPATIBLE_CODEX_VERSION)
        print(f"error: version_below_minimum (requires >= {minimum})", file=sys.stderr); return 2
    _assert_plugin_not_newer(
        source_root=source_root,
        codex_home=codex_home,
        allow_downgrade=allow_plugin_downgrade,
    )
    return None


def _load_plan(
    *,
    source_root: Path,
    codex_home: Path,
    dry_run: bool,
    check_codex: bool,
    follow_policy_symlink: bool,
    policy_root: Path | None,
    reconcile_current: bool,
    with_guard: bool,
    with_autoroute: bool,
) -> _Plan:
    config_path = codex_home / "config.toml"
    config_snapshot = config_path.read_bytes() if config_path.is_file() else None
    config_text, parsed_config = _decode_config(
        config_snapshot or b"", source="existing"
    )
    policy_template = (source_root / "templates" / "agents-md.bootstrap.md").read_text(encoding="utf-8")
    user_policy_path = active_instruction_file(codex_home)
    policy_identity = _capture_policy_identity(
        user_policy_path,
        follow_policy_symlink=follow_policy_symlink,
        policy_root=policy_root,
    )
    if not user_policy_path.is_symlink() and user_policy_path.is_file() and user_policy_path.stat().st_nlink > 1:
        raise InstallAbort(
            "active policy path is hard-linked; explicit policy integration is required"
        )
    policy_path = user_policy_path
    policy_bytes = (
        policy_identity.target_path.read_bytes()
        if policy_identity is not None
        else None
    )
    policy_text, policy_newline = _decode_instruction_bytes(policy_bytes)
    state = _load_state(codex_home)
    owned = frozenset()
    migration_proven = False
    owned_hook_projection: str | None = None
    owned_guard_projection: str | None = None
    proven_hook_script_fingerprint: str | None = None
    proven_guard_script_fingerprint: str | None = None
    features = parsed_config.get("features", {}) if isinstance(parsed_config, dict) else {}
    legacy_v2 = isinstance(features, dict) and "multi_agent_v2" in features
    if reconcile_current and state is None:
        raise InstallAbort("reconcile-current requires committed install state")
    if state is not None:
        (
            owned,
            migration_proven,
            owned_hook_projection,
            proven_hook_script_fingerprint,
            _accepted_drift,
        ) = _validate_committed_state(
            state,
            home=codex_home,
            policy_path=policy_path,
            config_snapshot=config_snapshot,
            allow_policy_drift=reconcile_current,
        )
        if "guard_registration" in state:
            # Validated by _validate_committed_state; its script fingerprint is
            # proven against disk in the same pass.
            owned_guard_projection = state["guard_registration"]["projection_id"]
            proven_guard_script_fingerprint = state["target_fingerprints"][
                GUARD_SCRIPT_RELATIVE
            ]
    elif legacy_v2:
        # Without committed state migration_proven is False, so this call always raises:
        # it classifies malformed/disabled/extra legacy forms, else reports the missing provenance.
        merge_config_text(config_text, migration_proven=False)
    new_config, notes = merge_config_text(
        config_text,
        owned_legacy=owned,
        migration_proven=migration_proven,
    )
    new_policy, _policy_action = merge_instruction_text(policy_text, policy_template)
    policy_payload = _encode_instruction_text(new_policy, policy_newline)
    policy_ownership = _policy_ownership(codex_home, user_policy_path, policy_path)
    if policy_identity is not None and policy_identity.symlink:
        policy_ownership["user_policy"]["status"] = "integrated-symlink-target"
    policy_ownership["shoal_policy"]["sha256"] = _sha256_bytes(policy_payload)
    plugin = _probe_plugin(
        source_root=source_root,
        codex_home=codex_home,
        enabled=check_codex,
    )
    plugin_was_installed = plugin["status"] == "installed"
    plugin_install_needed = check_codex and (
        plugin["status"] != "installed"
        or state is None
        or not isinstance(state.get("plugin") if state else None, dict)
        or state["plugin"].get("source_sha256") != plugin["source_sha256"]
    )
    if dry_run and plugin_install_needed:
        plugin["status"] = "planned"
    runtime_status = (
        "integrated" if plugin["status"] == "installed"
        else "integrated-plugin-unavailable"
    )
    notes.append(f"shoal plugin status: {plugin['status']}")
    return _Plan(
        source_root=source_root,
        codex_home=codex_home,
        dry_run=dry_run,
        reconcile_current=reconcile_current,
        with_autoroute=with_autoroute,
        with_guard=with_guard,
        config_path=config_path,
        config_snapshot=config_snapshot,
        config_text=config_text,
        user_policy_path=user_policy_path,
        policy_path=policy_path,
        policy_identity=policy_identity,
        policy_bytes=policy_bytes,
        state=state,
        owned=owned,
        owned_hook_projection=owned_hook_projection,
        owned_guard_projection=owned_guard_projection,
        proven_hook_script_fingerprint=proven_hook_script_fingerprint,
        proven_guard_script_fingerprint=proven_guard_script_fingerprint,
        notes=notes,
        policy_payload=policy_payload,
        policy_ownership=policy_ownership,
        plugin=plugin,
        plugin_was_installed=plugin_was_installed,
        plugin_install_needed=plugin_install_needed,
        runtime_status=runtime_status,
        legacy_v2=legacy_v2,
        new_config=new_config,
    )


def _plan_writes(p: _Plan, *, approved_drift_roles: set[str]) -> None:
    codex_home = p.codex_home
    source_root = p.source_root
    notes = p.notes
    writes: list[tuple[Path, bytes, int, bytes | None]] = []
    if p.new_config != p.config_text:
        writes.append((p.config_path, p.new_config.encode(), 0o600, p.config_snapshot))
    agents = codex_home / "agents"
    _assert_agents_root(agents, codex_home)
    for role in sorted(ROLES):
        source = source_root / "templates" / "agents" / f"{role}.toml"
        payload = source.read_bytes()
        target = agents / f"{role}.toml"
        current = target.read_bytes() if target.exists() else None
        if current is not None and current != payload:
            if role not in approved_drift_roles:
                raise InstallAbort(f"installed_role_drift: agents/{role}.toml requires explicit replacement approval")
            writes.append((target, payload, 0o600, current))
            notes.append(f"replaced drifted role {role} with upstream canonical bytes")
        elif current is None:
            writes.append((target, payload, 0o600, None))
    removals, removal_drift = _renamed_role_removals(agents)
    notes.extend(_removal_notes(removals, removal_drift, dry_run=p.dry_run))
    if p.policy_payload != p.policy_bytes:
        writes.append((p.policy_path, p.policy_payload, 0o644, p.policy_bytes))
    hooks_registration = codex_home / "hooks.json"
    hooks_root = codex_home / "hooks"
    hook_script = hooks_root / "shoal_autoroute_gate.py"
    _assert_hook_targets(codex_home)
    source_registration = (source_root / "templates" / "hooks.json").read_bytes()
    current_registration = (
        hooks_registration.read_bytes() if hooks_registration.is_file() else None
    )
    try:
        validate_source_registration(source_registration)
        merged_registration, desired_hook_projection, desired_guard_projection = (
            merge_registration(
                current_registration,
                source_registration,
                owned_projection_id=p.owned_hook_projection,
                owned_guard_projection_id=p.owned_guard_projection,
                with_autoroute=p.with_autoroute,
                with_guard=p.with_guard,
            )
        )
    except HookRegistrationError as exc:
        raise InstallAbort(f"hook registration rejected: {exc}") from exc
    windows_warnings = (
        windows_compatibility_warnings(
            load_registration(merged_registration, source="planned hooks.json")
        )
        if IS_WINDOWS
        else []
    )
    if current_registration != merged_registration:
        writes.append(
            (
                hooks_registration,
                merged_registration,
                0o600,
                current_registration,
            )
        )
    # A module that is switched off installs nothing and removes only a script the install state proves is shoal's
    # (fingerprint match); the removal happens after the transaction commits.
    script_removals: list[Path] = []
    source_hook_script = source_root / "hooks" / "shoal_autoroute_gate.py"
    hook_script_payload = source_hook_script.read_bytes()
    current_hook_script = hook_script.read_bytes() if hook_script.is_file() else None
    proven_hook = p.proven_hook_script_fingerprint
    if not p.with_autoroute:
        if (
            current_hook_script is not None
            and proven_hook is not None
            and _sha256_bytes(current_hook_script) == proven_hook
        ):
            script_removals.append(hook_script)
    elif current_hook_script is not None and current_hook_script != hook_script_payload:
        if proven_hook is None or _sha256_bytes(current_hook_script) != proven_hook:
            raise InstallAbort(
                "installed_hook_drift: hook script requires explicit replacement approval"
            )
        writes.append((hook_script, hook_script_payload, 0o600, current_hook_script))
        notes.append("upgraded state-proven hook script")
    elif current_hook_script is None:
        writes.append((hook_script, hook_script_payload, 0o600, None))
    guard_script = hooks_root / "shoal_guard.py"
    guard_script_payload = (source_root / "hooks" / "shoal_guard.py").read_bytes()
    current_guard_script = guard_script.read_bytes() if guard_script.is_file() else None
    proven_guard = p.proven_guard_script_fingerprint
    if not p.with_guard:
        if (
            current_guard_script is not None
            and proven_guard is not None
            and _sha256_bytes(current_guard_script) == proven_guard
        ):
            script_removals.append(guard_script)
    elif current_guard_script is not None and current_guard_script != guard_script_payload:
        if proven_guard is None or _sha256_bytes(current_guard_script) != proven_guard:
            raise InstallAbort(
                "installed_hook_drift: guard script requires explicit replacement approval"
            )
        writes.append((guard_script, guard_script_payload, 0o600, current_guard_script))
        notes.append("upgraded state-proven guard script")
    elif current_guard_script is None:
        writes.append((guard_script, guard_script_payload, 0o600, None))
        notes.append(
            "dispatch guard installed; approve the new hook once with /hooks in Codex"
        )
    for path in script_removals:
        notes.append(f"module off: will remove state-proven {path.relative_to(codex_home).as_posix()}")
    if p.legacy_v2:
        allowed_migration = {
            "config.toml",
            "agents/plan-critic.toml",
            "agents/security-reviewer.toml",
            "agents/verifier.toml",
            "hooks.json",
            "hooks/shoal_autoroute_gate.py",
            GUARD_SCRIPT_RELATIVE,
            p.policy_path.relative_to(codex_home).as_posix(),
        }
        changed_migration = {path.relative_to(codex_home).as_posix() for path, _, _, _ in writes}
        if not changed_migration <= allowed_migration:
            raise InstallAbort("legacy V2 migration would replace an unapproved primary target")
    errors, _ = validate_agents_config(tomllib.loads(p.new_config))
    if errors:
        raise InstallAbort("planned native config invalid: " + "; ".join(errors))
    p.writes = writes
    p.agents = agents
    p.hooks_root = hooks_root
    p.hooks_registration = hooks_registration
    p.hook_script = hook_script
    p.guard_script = guard_script
    p.removals = removals
    p.script_removals = script_removals
    p.windows_warnings = windows_warnings
    p.desired_hook_projection = desired_hook_projection
    p.desired_guard_projection = desired_guard_projection


def _plan_state(p: _Plan) -> None:
    codex_home = p.codex_home
    state = p.state
    inventory = [
        p.config_path,
        p.policy_path,
        *(p.agents / f"{role}.toml" for role in sorted(ROLES)),
        p.hooks_registration,
        *([p.hook_script] if p.with_autoroute else []),
        *([p.guard_script] if p.with_guard else []),
    ]
    state_inventory = [path for path in inventory if path != p.hooks_registration]
    pre_targets: dict[str, dict[str, object]] = {}
    for path in inventory:
        relative = path.relative_to(codex_home).as_posix()
        current = (
            p.config_snapshot
            if path == p.config_path
            else path.read_bytes() if path.is_file() else None
        )
        pre_targets[relative] = {"present": current is not None,
                                 "sha256": _sha256_bytes(current) if current is not None else None,
                                 "bytes_b64": base64.b64encode(current).decode() if current is not None else None}
    write_payloads = {path: payload for path, payload, _, _ in p.writes}
    expected_inventory: dict[str, str] = {}
    for path in inventory:
        relative = path.relative_to(codex_home).as_posix()
        if path in write_payloads:
            expected_inventory[relative] = _sha256_bytes(write_payloads[path])
            continue
        original = pre_targets[relative]["bytes_b64"]
        if not isinstance(original, str):
            raise InstallAbort(f"inventory target is missing without a planned write: {relative}")
        expected_inventory[relative] = _sha256_bytes(base64.b64decode(original))
    state_pre_targets = {
        path.relative_to(codex_home).as_posix(): pre_targets[
            path.relative_to(codex_home).as_posix()
        ]
        for path in state_inventory
    }
    expected_state_inventory = {
        path.relative_to(codex_home).as_posix(): expected_inventory[
            path.relative_to(codex_home).as_posix()
        ]
        for path in state_inventory
    }
    policy_relative = p.policy_path.relative_to(codex_home).as_posix()
    state_path = _state_path(codex_home)
    state_original = state_path.read_bytes() if state_path.is_file() else None
    previous_reconciliation = (
        state.get("reconciliation")
        if state is not None and state.get("state_version") == RECONCILIATION_STATE_VERSION
        else None
    )
    previous_accepted_targets = (
        set(previous_reconciliation.get("accepted_targets", []))
        if isinstance(previous_reconciliation, dict)
        else set()
    )
    policy_identity = p.policy_identity
    state_version = (
        RECONCILIATION_STATE_VERSION
        if p.reconcile_current
        or (policy_identity is not None and policy_identity.symlink)
        or (state is not None and state.get("state_version") == RECONCILIATION_STATE_VERSION)
        else 3
    )
    accepted_targets: set[str] = set()
    if state_version == RECONCILIATION_STATE_VERSION:
        accepted_targets.update(previous_accepted_targets)
        if p.reconcile_current:
            accepted_targets.update({policy_relative, "config.toml"})
        if policy_identity is not None and policy_identity.symlink:
            accepted_targets.add(policy_relative)
        if not accepted_targets <= set(expected_state_inventory):
            raise InstallAbort("reconciliation target is not part of the state inventory")
    accepted_preimages: dict[str, dict[str, object]] = {}
    for relative in sorted(accepted_targets):
        identity = (
            policy_identity
            if relative == policy_relative
            else _capture_policy_identity(
                p.config_path,
                follow_policy_symlink=False,
                policy_root=None,
            )
        )
        payload = p.policy_bytes if relative == policy_relative else p.config_snapshot
        if identity is None or payload is None:
            raise InstallAbort(f"reconciliation preimage is unavailable: {relative}")
        identity_record = _policy_identity_record(identity)
        if identity_record is None:
            raise InstallAbort(f"reconciliation identity is unavailable: {relative}")
        accepted_preimages[relative] = {
            "sha256": _sha256_bytes(payload),
            **identity_record,
        }
    p.reconciliation_previous_targets = (
        dict(state.get("target_fingerprints", {})) if state is not None else {}
    )
    p.state_needs_publication = state is None or (
        p.owned_hook_projection != p.desired_hook_projection
        or p.owned_guard_projection != p.desired_guard_projection
    ) or state is None or state.get("plugin") != p.plugin or state.get("runtime_status") != p.runtime_status or p.plugin_install_needed or (
        state is not None and state.get("state_version", 3) != state_version
    ) or (
        state is not None
        and state.get("target_fingerprints") != expected_state_inventory
    )
    p.inventory = inventory
    p.pre_targets = pre_targets
    p.expected_inventory = expected_inventory
    p.state_pre_targets = state_pre_targets
    p.expected_state_inventory = expected_state_inventory
    p.policy_relative = policy_relative
    p.state_path = state_path
    p.state_original = state_original
    p.state_version = state_version
    p.accepted_targets = accepted_targets
    p.accepted_preimages = accepted_preimages


def _print_dry_run(p: _Plan) -> None:
    codex_home = p.codex_home
    state_path = p.state_path
    reconciling = p.state_version == RECONCILIATION_STATE_VERSION
    for warning in p.windows_warnings:
        print(f"warning: {warning}")
    for note in p.notes:
        print(f"note: {note}")
    if not p.writes and not p.state_needs_publication and not p.removals and not p.script_removals:
        print("already up to date; nothing to change")
        return
    for path, _, _, _ in p.writes:
        print(f"would change primary: {path.relative_to(codex_home).as_posix()}")
    for path in p.script_removals:
        print(f"would remove primary: {path.relative_to(codex_home).as_posix()}")
    for path, _ in p.removals:
        print(f"would remove primary: {path.relative_to(codex_home).as_posix()}")
        backup = _role_backup_path(path, codex_home, "<timestamp>")
        print(f"allowed transaction artifact: {backup.relative_to(codex_home).as_posix()}")
    print(f"allowed transaction artifact: {state_path.name}.pending")
    print(f"allowed transaction artifact: {state_path.name}")
    for path, _, _, original in p.writes:
        if (
            original is not None
            and not (reconciling and path == p.hooks_registration)
        ):
            backup = _planned_backup_path(
                path,
                codex_home=codex_home,
                policy_identity=p.policy_identity,
                stamp="<timestamp>",
            )
            print(
                f"allowed transaction artifact: "
                f"{backup.relative_to(codex_home).as_posix()}"
            )
    if reconciling:
        planned_sources = {path for path, _, _, _ in p.writes}
        for relative in sorted(p.accepted_targets):
            source = p.policy_path if relative == p.policy_relative else p.config_path
            if source in planned_sources:
                continue
            backup = _planned_backup_path(
                source,
                codex_home=codex_home,
                policy_identity=p.policy_identity,
                stamp="<timestamp>",
            )
            print(
                f"allowed transaction artifact: "
                f"{backup.relative_to(codex_home).as_posix()}"
            )
    if reconciling and p.state_original is not None:
        print(f"allowed transaction artifact: {state_path.name}.shoal-codex-<timestamp>")


def _prepare_transaction(p: _Plan) -> None:
    """Plan backups and write the pending sidecar (first filesystem effect)."""
    codex_home = p.codex_home
    reconciling = p.state_version == RECONCILIATION_STATE_VERSION
    p.stamp = _stamp()
    backup_paths = _planned_backup_paths(
        p.writes,
        codex_home=codex_home,
        policy_identity=p.policy_identity,
        stamp=p.stamp,
    )
    p.unbacked_paths = (
        frozenset({p.hooks_registration}) if reconciling else frozenset()
    )
    backup_paths = {
        path: backup
        for path, backup in backup_paths.items()
        if path not in p.unbacked_paths
    }
    backup_originals = {
        path: original
        for path, _, _, original in p.writes
        if original is not None and path not in p.unbacked_paths
    }
    if reconciling:
        for relative in sorted(p.accepted_targets):
            source = p.policy_path if relative == p.policy_relative else p.config_path
            if source in backup_paths:
                continue
            encoded = p.pre_targets[relative]["bytes_b64"]
            if not isinstance(encoded, str):
                raise InstallAbort(f"reconciliation backup source is unavailable: {relative}")
            original = base64.b64decode(encoded, validate=True)
            backup_paths[source] = _planned_backup_path(
                source,
                codex_home=codex_home,
                policy_identity=p.policy_identity,
                stamp=p.stamp,
            )
            backup_originals[source] = original
    if reconciling:
        rollback_backups = {
            source.relative_to(codex_home).as_posix(): {
                "path": backup.relative_to(codex_home).as_posix(),
                "sha256": _sha256_bytes(backup_originals[source]),
                "target_sha256": _sha256_bytes(backup_originals[source]),
            }
            for source, backup in backup_paths.items()
        }
    else:
        rollback_backups = {
            path.relative_to(codex_home).as_posix(): backup_paths[path].name
            for path, original in backup_originals.items()
            if path in {write[0] for write in p.writes}
        }
    p.pending = p.state_path.with_suffix(".json.pending")
    p.previous_state_backup = None
    p.state_backup_path = None
    if reconciling and p.state_original is not None:
        p.state_backup_path = p.state_path.parent / f"{p.state_path.name}.shoal-codex-{p.stamp}"
        if p.state_backup_path.exists() or p.state_backup_path.is_symlink():
            raise InstallAbort(f"previous install state backup already exists: {p.state_backup_path}")
        p.previous_state_backup = {
            "path": p.state_backup_path.name,
            "sha256": _sha256_bytes(p.state_original),
        }
    pending_record = {
        "status": "pending",
        "original_targets": p.state_pre_targets,
        "policy_ownership": p.policy_ownership,
        "plugin": p.plugin,
        "runtime_status": p.runtime_status,
        "rollback_backups": rollback_backups,
        "owned_legacy": {
            path: {
                "original_present": True,
                "original_sha256": _sha256_bytes(p.config_text.encode()),
                "original_bytes_b64": base64.b64encode(p.config_text.encode()).decode(),
            }
            for path in p.owned
        },
    }
    if reconciling:
        pending_record["reconciliation"] = _reconciliation_record(p)
    p.backup_paths = backup_paths
    p.backup_originals = backup_originals
    p.rollback_backups = rollback_backups
    p.pending_record = pending_record
    p.pending_payload = json.dumps(pending_record, sort_keys=True).encode() + b"\n"
    _atomic_write(p.pending, p.pending_payload, 0o600)


def _reconciliation_record(p: _Plan) -> dict:
    return {
        "accepted_targets": sorted(p.accepted_targets),
        "previous_state_sha256": _sha256_bytes(p.state_original) if p.state_original else "",
        "previous_state_backup": p.previous_state_backup,
        "previous_target_fingerprints": p.reconciliation_previous_targets,
        "accepted_preimages": p.accepted_preimages,
        "post_merge_target_fingerprints": p.expected_state_inventory,
    }


def _inventory_matches(p: _Plan) -> bool:
    return all(
        path.is_file()
        and _sha256_bytes(path.read_bytes()) == p.expected_inventory[path.relative_to(p.codex_home).as_posix()]
        for path in p.inventory
    )


def _assert_policy_unchanged(p: _Plan) -> None:
    _assert_active_instruction_file(p.codex_home, p.user_policy_path)
    if p.policy_identity is not None:
        _assert_policy_identity(
            p.policy_identity,
            expected_sha256=p.expected_inventory[p.policy_relative],
        )


def _install_plugin_step(p: _Plan) -> None:
    plugin_config_before = p.config_path.read_bytes() if p.config_path.is_file() else None
    if plugin_config_before is None:
        raise InstallAbort("config.toml disappeared before plugin installation")
    _, plugin_config_before_parsed = _decode_config(
        plugin_config_before,
        source="pre-plugin",
    )
    p.plugin = _install_plugin(
        source_root=p.source_root,
        codex_home=p.codex_home,
        dry_run=False,
        enabled=True,
    )
    p.runtime_status = (
        "integrated" if p.plugin["status"] == "installed"
        else "integrated-plugin-unavailable"
    )
    p.plugin_activated = not p.plugin_was_installed and p.plugin["status"] == "installed"
    # Codex records local marketplace registration in config.toml.
    # Include that host-side mutation in the committed fingerprint.
    current_config = p.config_path.read_bytes() if p.config_path.is_file() else None
    if current_config is None:
        raise InstallAbort("config.toml disappeared during Plugin installation")
    try:
        _, plugin_config_after_parsed = _decode_config(
            current_config,
            source="post-plugin",
        )
    except InstallAbort as exc:
        raise InstallAbort("foreign config mutation during plugin installation") from exc
    if _config_without_plugin_owned(plugin_config_before_parsed) != _config_without_plugin_owned(
        plugin_config_after_parsed
    ):
        raise InstallAbort("foreign config mutation during plugin installation")
    p.expected_inventory["config.toml"] = _sha256_bytes(current_config)
    p.expected_state_inventory["config.toml"] = p.expected_inventory["config.toml"]
    if p.state_version == RECONCILIATION_STATE_VERSION:
        p.pending_record["reconciliation"]["post_merge_target_fingerprints"] = dict(
            p.expected_state_inventory
        )


def _publish(p: _Plan) -> None:
    """Back up, commit the writes, verify, install the plugin and publish the state."""
    codex_home = p.codex_home
    reconciling = p.state_version == RECONCILIATION_STATE_VERSION
    if p.state_backup_path is not None:
        _atomic_write(p.state_backup_path, p.state_original or b"", 0o600)
    for source, backup in p.backup_paths.items():
        if source in {write[0] for write in p.writes}:
            continue
        _assert_policy_identity(p.policy_identity)
        destination = _write_destination(source, p.policy_identity)
        expected_original = p.backup_originals[source]
        if not destination.is_file() or destination.read_bytes() != expected_original:
            raise InstallAbort(
                f"reconciliation target changed while install was planned: "
                f"{source.relative_to(codex_home).as_posix()}"
            )
        if backup.exists() or backup.is_symlink():
            raise InstallAbort(f"rollback backup already exists: {backup}")
        _copy_backup_no_follow(destination, backup, expected_original)
    p.applied = _commit(
        p.writes,
        p.stamp,
        agents_root=p.agents,
        hooks_root=p.hooks_root,
        codex_home=codex_home,
        policy_path=p.user_policy_path,
        policy_identity=p.policy_identity,
        backup_paths=p.backup_paths,
        unbacked_paths=p.unbacked_paths,
    )
    _assert_policy_unchanged(p)
    if not _inventory_matches(p):
        raise InstallAbort("post-write transaction fingerprint mismatch")
    _assert_policy_unchanged(p)
    if not _inventory_matches(p):
        raise InstallAbort("post-write state publication fingerprint mismatch")
    if p.plugin_install_needed:
        _install_plugin_step(p)
    if reconciling:
        for source, backup in p.backup_paths.items():
            relative = source.relative_to(codex_home).as_posix()
            if relative in p.rollback_backups and backup.is_file():
                p.rollback_backups[relative]["sha256"] = _sha256_bytes(
                    backup.read_bytes()
                )
    record = {
        "state_version": p.state_version,
        "status": "committed",
        "target_fingerprints": p.expected_state_inventory,
        "original_targets": p.state_pre_targets,
        "policy_ownership": p.policy_ownership,
        "plugin": p.plugin,
        "runtime_status": p.runtime_status,
        "rollback_backups": p.rollback_backups,
        "owned_legacy": dict(p.pending_record["owned_legacy"]),
    }
    if p.desired_hook_projection is not None:
        record["hook_registration"] = projection_state(p.desired_hook_projection)
    if p.desired_guard_projection is not None:
        record["guard_registration"] = projection_state(p.desired_guard_projection)
    if reconciling:
        record["reconciliation"] = _reconciliation_record(p)
    p.state_payload = json.dumps(record, sort_keys=True).encode() + b"\n"
    _assert_active_instruction_file(codex_home, p.user_policy_path)
    _atomic_write_if_unchanged(
        p.state_path,
        p.state_payload,
        0o600,
        p.state_original,
    )
    if not p.state_path.is_file() or p.state_path.read_bytes() != p.state_payload:
        raise InstallAbort("published install state changed before verification")
    _assert_policy_unchanged(p)
    if not _inventory_matches(p):
        raise InstallAbort("post-sidecar transaction fingerprint mismatch")
    if not p.pending.is_file() or p.pending.read_bytes() != p.pending_payload:
        raise InstallAbort("pending install state changed before removal")
    p.pending.unlink()


def _rollback(p: _Plan, exc: BaseException) -> None:
    plugin_rollback = "not-required"
    if p.plugin_activated and p.plugin.get("status") == "installed":
        plugin_rollback = "removed" if _remove_plugin(codex_home=p.codex_home) else "failed"
    current_state = p.state_path.read_bytes() if p.state_path.is_file() else None
    if p.state_payload is not None and current_state == p.state_payload:
        if p.state_original is None:
            p.state_path.unlink(missing_ok=True)
        else:
            _atomic_write(p.state_path, p.state_original, 0o600)
    for path, original, payload, mode in reversed(p.applied):
        current = path.read_bytes() if path.is_file() else None
        if current != payload:
            continue
        if original is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, original, mode)
    aborted = dict(p.pending_record, status="aborted", error=type(exc).__name__)
    aborted["plugin_rollback"] = plugin_rollback
    aborted_payload = json.dumps(aborted, sort_keys=True).encode() + b"\n"
    if p.pending.is_file() and p.pending.read_bytes() == p.pending_payload:
        _atomic_write(p.pending, aborted_payload, 0o600)


def install(
    *,
    source_root: Path,
    codex_home: Path,
    dry_run: bool,
    check_codex: bool = True,
    replace_drifted_roles: bool = False,
    replace_drifted_role: tuple[str, ...] = (),
    follow_policy_symlink: bool = False,
    policy_root: Path | None = None,
    reconcile_current: bool = False,
    allow_plugin_downgrade: bool = False,
    with_guard: bool = True,
    with_autoroute: bool = True,
) -> int:
    unknown_drift_roles = set(replace_drifted_role) - set(ROLES)
    if unknown_drift_roles:
        raise InstallAbort(
            "unknown drifted role: " + ", ".join(sorted(unknown_drift_roles))
        )
    approved_drift_roles = (
        set(ROLES) if replace_drifted_roles else set(replace_drifted_role)
    )
    if check_codex:
        failed = _check_codex(
            source_root=source_root,
            codex_home=codex_home,
            allow_plugin_downgrade=allow_plugin_downgrade,
        )
        if failed is not None:
            return failed
    p = _load_plan(
        source_root=source_root,
        codex_home=codex_home,
        dry_run=dry_run,
        check_codex=check_codex,
        follow_policy_symlink=follow_policy_symlink,
        policy_root=policy_root,
        reconcile_current=reconcile_current,
        with_guard=with_guard,
        with_autoroute=with_autoroute,
    )
    _plan_writes(p, approved_drift_roles=approved_drift_roles)
    _plan_state(p)
    if dry_run:
        _print_dry_run(p)
        return 0
    if p.writes or p.state_needs_publication:
        _prepare_transaction(p)
        p.applied = []
        try:
            _publish(p)
        except BaseException as exc:
            _rollback(p, exc)
            raise
    # Old-name roles sit outside the state inventory; they get their own per-file backup and
    # all-or-nothing removal after the main transaction has committed.
    _commit_role_removals(p.removals, agents_root=p.agents, codex_home=codex_home, stamp=_stamp())
    for path in p.script_removals:
        path.unlink(missing_ok=True)
    for warning in p.windows_warnings:
        print(f"warning: {warning}")
    for note in p.notes:
        print(f"note: {note}")
    print(
        "changed native target"
        if p.writes or p.removals
        else "already up to date; nothing to change"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--roles-only",
        action="store_true",
        help="install only native role TOMLs; leave policy, config, hooks, Plugin, and state untouched",
    )
    parser.add_argument(
        "--replace-drifted-roles",
        action="store_true",
        help="explicitly replace all customized same-name roles with upstream templates",
    )
    parser.add_argument(
        "--replace-drifted-role",
        action="append",
        default=[],
        choices=sorted(ROLES),
        help="explicitly replace one named customized role; may be repeated",
    )
    parser.add_argument(
        "--follow-policy-symlink",
        action="store_true",
        help="explicitly integrate the active policy symlink target",
    )
    parser.add_argument(
        "--policy-root",
        type=Path,
        help="contained root allowed for an active policy symlink target",
    )
    parser.add_argument(
        "--reconcile-current",
        action="store_true",
        help="accept selected current policy/config drift and publish reconciliation provenance",
    )
    parser.add_argument(
        "--allow-plugin-downgrade",
        action="store_true",
        help="explicitly permit replacing an installed newer shoal plugin",
    )
    parser.add_argument(
        "--no-guard",
        action="store_true",
        help="do not install the dispatch guard; on a home that has it, remove only shoal's own guard groups and state-proven script",
    )
    parser.add_argument(
        "--no-autoroute",
        action="store_true",
        help="do not install the autoroute gate; on a home that has it, remove only shoal's own gate groups and state-proven script",
    )
    args = parser.parse_args(argv)
    try:
        if args.roles_only and (
            args.follow_policy_symlink
            or args.policy_root is not None
            or args.reconcile_current
            or args.allow_plugin_downgrade
        ):
            raise InstallAbort(
                "--roles-only cannot be combined with policy, reconciliation, or Plugin options"
            )
        if args.roles_only:
            return install_roles(
                source_root=Path(__file__).resolve().parents[1],
                codex_home=args.codex_home,
                dry_run=args.dry_run,
                replace_drifted_roles=args.replace_drifted_roles,
                replace_drifted_role=tuple(args.replace_drifted_role),
            )
        return install(
            source_root=Path(__file__).resolve().parents[1],
            codex_home=args.codex_home,
            dry_run=args.dry_run,
            replace_drifted_roles=args.replace_drifted_roles,
            replace_drifted_role=tuple(args.replace_drifted_role),
            follow_policy_symlink=args.follow_policy_symlink,
            policy_root=args.policy_root,
            reconcile_current=args.reconcile_current,
            allow_plugin_downgrade=args.allow_plugin_downgrade,
            with_guard=not args.no_guard,
            with_autoroute=not args.no_autoroute,
        )
    except InstallAbort as exc:
        print(f"aborted: {exc}", file=sys.stderr)
        if "active policy path is a symlink" in str(exc):
            print(
                "hint: 只裝 role（policy、hook、config 都不動）：加 --roles-only；"
                "要整合 symlink 指向的 policy：加 --follow-policy-symlink --policy-root <symlink 目標所在的目錄>",
                file=sys.stderr,
            )
        return 2
    except OSError as exc:
        print(f"error: install I/O failed: {exc}", file=sys.stderr); return 1


if __name__ == "__main__":
    raise SystemExit(main())
