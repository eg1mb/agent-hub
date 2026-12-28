"""Hook installation, verification, allowlist/profile management, and gc."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import load_config, save_config, validate_data_source_id
from .models import (
    DEFAULT_SUMMARY_AGENT,
    SUPPORTED_SUMMARY_AGENTS,
    AllowlistEntry,
    HubConfig,
    ProfileEntry,
)
from .notion_client import NotionClient, NotionError, read_token
from .paths import HubPaths
from .platform_compat import (
    atomic_write_json,
    atomic_write_text,
    chmod_safe,
    ensure_dir,
    find_executable,
    find_python311,
    format_hook_command,
    is_subpath,
    is_windows,
    normalize_path,
)
from .store import iter_turn_files, load_profile_status, read_turn

AGENT_HUB_MARKER = "agent-hub"


def _package_source_dir() -> Path:
    return Path(__file__).resolve().parent


def _repo_skill_path() -> Path:
    # src/agent_hub/hooks_mgr.py -> repo/skills/agent-hub/SKILL.md
    return Path(__file__).resolve().parent.parent.parent / "skills" / "agent-hub" / "SKILL.md"


def _backup_file(paths: HubPaths, target: Path) -> Path | None:
    """Save a pre-edit 0600 safety copy in <HUB_HOME>/data/backups/ before modifying target."""
    if not target.is_file():
        return None
    ensure_dir(paths.backups_dir, mode=0o700)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = target.name.replace(os.sep, "_")
    dest = paths.backups_dir / f"{safe_name}.{stamp}.bak"
    counter = 1
    while dest.exists():
        dest = paths.backups_dir / f"{safe_name}.{stamp}.{counter}.bak"
        counter += 1
    shutil.copy2(target, dest)
    chmod_safe(dest, 0o600)
    return dest


def _read_json_strict_or_empty(target: Path) -> tuple[dict[str, Any], bool]:
    """Read JSON object strictly; raise ValueError on malformed JSON so we never clobber user settings."""
    if not target.exists():
        return {}, False
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {target}: {exc}") from exc
    if not raw_text.strip():
        return {}, True
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"broken JSON in {target} (aborting without modification): {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object in {target} (aborting without modification)")
    return parsed, True


def _is_agent_hub_command(cmd: object) -> bool:
    if not isinstance(cmd, str):
        return False
    return ("agent-hub" in cmd or "agent_hub" in cmd) and (" hook " in cmd or cmd.rstrip().endswith("hook"))


def _install_entrypoints(paths: HubPaths, *, dry_run: bool = False) -> tuple[Path, Path]:
    """Install fixed-path <HUB_HOME>/bin/agent-hub (+ hub alias, .cmd) and <HUB_HOME>/lib/agent_hub."""
    posix_bin = paths.bin_dir / "agent-hub"
    win_cmd = paths.bin_dir / "agent-hub.cmd"
    if dry_run:
        return posix_bin, win_cmd

    ensure_dir(paths.home, mode=0o700)
    ensure_dir(paths.bin_dir, mode=0o755)
    ensure_dir(paths.lib_dir, mode=0o755)
    ensure_dir(paths.data_dir, mode=0o700)
    ensure_dir(paths.turns_dir, mode=0o700)
    ensure_dir(paths.state_dir, mode=0o700)
    ensure_dir(paths.logs_dir, mode=0o700)
    ensure_dir(paths.backups_dir, mode=0o700)

    src_pkg = _package_source_dir()
    dst_pkg = paths.lib_dir / "agent_hub"
    if normalize_path(src_pkg) != normalize_path(dst_pkg):
        if dst_pkg.exists():
            shutil.rmtree(dst_pkg)
        shutil.copytree(src_pkg, dst_pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    py_exe = find_python311()
    wrapper_body = (
        f"#!{py_exe}\n"
        "import os, sys\n"
        f"LIB_DIR = {repr(str(paths.lib_dir))}\n"
        "if LIB_DIR not in sys.path:\n"
        "    sys.path.insert(0, LIB_DIR)\n"
        "from agent_hub.cli import main\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main(sys.argv[1:]))\n"
    )
    atomic_write_text(posix_bin, wrapper_body, mode=0o755, dir_mode=0o755)

    # Also provide short `hub` alias inside <HUB_HOME>/bin/
    hub_alias = paths.bin_dir / "hub"
    atomic_write_text(hub_alias, wrapper_body, mode=0o755, dir_mode=0o755)

    cmd_body = (
        "@echo off\r\n"
        f'set "PYTHONPATH={paths.lib_dir};%PYTHONPATH%"\r\n'
        f'"{py_exe}" -m agent_hub %*\r\n'
    )
    atomic_write_text(win_cmd, cmd_body, mode=0o755, dir_mode=0o755)
    hub_cmd = paths.bin_dir / "hub.cmd"
    atomic_write_text(hub_cmd, cmd_body, mode=0o755, dir_mode=0o755)
    return posix_bin, win_cmd


def _hook_command_for_agent(paths: HubPaths, agent: str) -> str:
    if is_windows():
        return format_hook_command([str(paths.bin_dir / "agent-hub.cmd"), "hook", agent])
    return format_hook_command([str(paths.bin_dir / "agent-hub"), "hook", agent])


def _agy_read_rule(paths: HubPaths) -> str:
    return f"read_file({normalize_path(paths.home)})"


# ---------------------------------------------------------------------------
# Surgical hook JSON editors (manage ONLY agent-hub's own entries)
# ---------------------------------------------------------------------------


def _upsert_claude_codex_hook(
    paths: HubPaths,
    settings_path: Path,
    hook_cmd: str,
    *,
    dry_run: bool,
) -> tuple[bool, bool]:
    """Add/update agent-hub Stop hook in Claude settings.json or Codex hooks.json.

    Returns (changed, has_other_stop_hooks).
    """
    data, existed = _read_json_strict_or_empty(settings_path)
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        raise ValueError(f"'hooks' must be a JSON object in {settings_path}")

    stop_list = hooks.get("Stop")
    if stop_list is None:
        stop_list = []
    if not isinstance(stop_list, list):
        raise ValueError(f"'hooks.Stop' must be a list in {settings_path}")

    other_exists = False
    found_idx = -1
    for idx, entry in enumerate(stop_list):
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list) and any(_is_agent_hub_command(h.get("command")) for h in inner if isinstance(h, dict)):
            found_idx = idx
        elif inner:
            other_exists = True

    desired_entry = {
        "hooks": [
            {
                "type": "command",
                "command": hook_cmd,
            }
        ]
    }
    if found_idx >= 0:
        if stop_list[found_idx] == desired_entry:
            return False, other_exists
        stop_list[found_idx] = desired_entry
    else:
        stop_list.append(desired_entry)

    hooks["Stop"] = stop_list
    data["hooks"] = hooks
    if not dry_run:
        if existed:
            _backup_file(paths, settings_path)
        atomic_write_json(settings_path, data, mode=0o600, dir_mode=0o700)
    return True, other_exists


def _remove_claude_codex_hook(
    paths: HubPaths,
    settings_path: Path,
    *,
    dry_run: bool,
) -> bool:
    if not settings_path.is_file():
        return False
    data, _ = _read_json_strict_or_empty(settings_path)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or not isinstance(hooks.get("Stop"), list):
        return False

    new_stop: list[Any] = []
    removed = False
    for entry in hooks["Stop"]:
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
            if any(_is_agent_hub_command(h.get("command")) for h in entry["hooks"] if isinstance(h, dict)):
                # Preserve any non-agent-hub commands if somehow grouped together
                remaining = [
                    h
                    for h in entry["hooks"]
                    if not (isinstance(h, dict) and _is_agent_hub_command(h.get("command")))
                ]
                removed = True
                if remaining:
                    updated_entry = dict(entry)
                    updated_entry["hooks"] = remaining
                    new_stop.append(updated_entry)
                continue
        new_stop.append(entry)

    if not removed:
        return False

    if new_stop:
        hooks["Stop"] = new_stop
    else:
        hooks.pop("Stop", None)
    if not dry_run:
        _backup_file(paths, settings_path)
        atomic_write_json(settings_path, data, mode=0o600, dir_mode=0o700)
    return True


def _upsert_agy_hook(
    paths: HubPaths,
    hooks_path: Path,
    hook_cmd: str,
    *,
    dry_run: bool,
) -> tuple[bool, bool]:
    data, existed = _read_json_strict_or_empty(hooks_path)
    other_exists = any(
        k != AGENT_HUB_MARKER and isinstance(v, dict) and bool(v.get("Stop"))
        for k, v in data.items()
    )
    desired_block = {
        "Stop": [
            {
                "type": "command",
                "command": hook_cmd,
                "timeout": 10,
            }
        ]
    }
    if data.get(AGENT_HUB_MARKER) == desired_block:
        return False, other_exists
    data[AGENT_HUB_MARKER] = desired_block
    if not dry_run:
        if existed:
            _backup_file(paths, hooks_path)
        atomic_write_json(hooks_path, data, mode=0o600, dir_mode=0o700)
    return True, other_exists


def _remove_agy_hook(paths: HubPaths, hooks_path: Path, *, dry_run: bool) -> bool:
    if not hooks_path.is_file():
        return False
    data, _ = _read_json_strict_or_empty(hooks_path)
    if AGENT_HUB_MARKER not in data:
        return False
    data.pop(AGENT_HUB_MARKER, None)
    if not dry_run:
        _backup_file(paths, hooks_path)
        atomic_write_json(hooks_path, data, mode=0o600, dir_mode=0o700)
    return True


def _upsert_agy_permissions(
    paths: HubPaths,
    agy_settings_path: Path,
    *,
    dry_run: bool,
) -> bool:
    data, existed = _read_json_strict_or_empty(agy_settings_path)
    perms = data.get("permissions")
    if perms is None:
        perms = {}
    if not isinstance(perms, dict):
        raise ValueError(f"'permissions' must be a JSON object in {agy_settings_path}")
    allow = perms.get("allow")
    if allow is None:
        allow = []
    if not isinstance(allow, list):
        raise ValueError(f"'permissions.allow' must be a list in {agy_settings_path}")

    rule = _agy_read_rule(paths)
    if rule in allow:
        return False
    allow.append(rule)
    perms["allow"] = allow
    data["permissions"] = perms
    if not dry_run:
        if existed:
            _backup_file(paths, agy_settings_path)
        atomic_write_json(agy_settings_path, data, mode=0o600, dir_mode=0o700)
    return True


def _remove_agy_permissions(
    paths: HubPaths,
    agy_settings_path: Path,
    *,
    dry_run: bool,
) -> bool:
    if not agy_settings_path.is_file():
        return False
    data, _ = _read_json_strict_or_empty(agy_settings_path)
    perms = data.get("permissions")
    if not isinstance(perms, dict) or not isinstance(perms.get("allow"), list):
        return False
    rule = _agy_read_rule(paths)
    if rule not in perms["allow"]:
        return False
    perms["allow"] = [r for r in perms["allow"] if r != rule]
    if not dry_run:
        _backup_file(paths, agy_settings_path)
        atomic_write_json(agy_settings_path, data, mode=0o600, dir_mode=0o700)
    return True


def _install_skill(home_dir: Path, *, dry_run: bool) -> bool:
    src = _repo_skill_path()
    if not src.is_file():
        return False
    dst = home_dir / ".agents" / "skills" / "agent-hub" / "SKILL.md"
    src_text = src.read_text(encoding="utf-8")
    if dst.is_file():
        try:
            if dst.read_text(encoding="utf-8") == src_text:
                return False
        except OSError:
            pass
    if not dry_run:
        atomic_write_text(dst, src_text, mode=0o644, dir_mode=0o755)
    return True


def _remove_skill(home_dir: Path, *, dry_run: bool) -> bool:
    dst = home_dir / ".agents" / "skills" / "agent-hub" / "SKILL.md"
    if not dst.exists():
        return False
    if not dry_run:
        dst.unlink()
        try:
            dst.parent.rmdir()
        except OSError:
            pass
    return True


# ---------------------------------------------------------------------------
# Cross-platform CLI PATH / symlink helpers (never touch shell rc files)
# ---------------------------------------------------------------------------


def _path_entries(path_env: str | None = None) -> list[Path]:
    raw = os.environ.get("PATH", "") if path_env is None else path_env
    return [normalize_path(part) for part in raw.split(os.pathsep) if part]


def _is_dir_on_path(target_dir: Path, path_env: str | None = None) -> bool:
    norm_target = normalize_path(target_dir)
    entries = _path_entries(path_env)
    if is_windows():
        target_str = str(norm_target).rstrip("\\/").lower()
        return any(str(e).rstrip("\\/").lower() == target_str for e in entries)
    return norm_target in entries


def _resolve_symlink_target(link_path: Path) -> Path:
    raw = link_path.readlink()
    if raw.is_absolute():
        return normalize_path(raw)
    return normalize_path(link_path.parent / raw)


def _expose_cli_posix(
    paths: HubPaths,
    eff_home: Path,
    *,
    dry_run: bool,
    path_env: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    actions: list[str] = []
    infos: list[str] = []
    warnings: list[str] = []

    if _is_dir_on_path(paths.bin_dir, path_env):
        return actions, infos, warnings

    local_bin = eff_home / ".local" / "bin"
    if not _is_dir_on_path(local_bin, path_env):
        infos.append(
            f"CLI PATH tip: {paths.bin_dir} is not on PATH (and {local_bin} is not on PATH). "
            f'Add to your shell profile: export PATH="{paths.bin_dir}:$PATH"'
        )
        return actions, infos, warnings

    if not dry_run:
        ensure_dir(local_bin, mode=0o755)

    for cmd_name in ("agent-hub", "hub"):
        target = paths.bin_dir / cmd_name
        link_path = local_bin / cmd_name
        if link_path.is_symlink():
            existing = _resolve_symlink_target(link_path)
            if existing == normalize_path(target):
                continue
            if is_subpath(existing, paths.bin_dir):
                if not dry_run:
                    link_path.unlink()
                    link_path.symlink_to(target)
                actions.append(f"updated symlink {link_path} -> {target}")
            else:
                warnings.append(
                    f"WARNING: skipped symlink {link_path} (already points to {existing}); "
                    f"invoke {target} directly or add {paths.bin_dir} to PATH"
                )
        elif link_path.exists():
            warnings.append(
                f"WARNING: skipped symlink {link_path} (existing non-agent-hub file); "
                f"invoke {target} directly or add {paths.bin_dir} to PATH"
            )
        else:
            if not dry_run:
                link_path.symlink_to(target)
            actions.append(f"linked {link_path} -> {target}")

    return actions, infos, warnings


def _remove_cli_posix(paths: HubPaths, eff_home: Path, *, dry_run: bool) -> list[str]:
    removed: list[str] = []
    local_bin = eff_home / ".local" / "bin"
    for cmd_name in ("agent-hub", "hub"):
        link_path = local_bin / cmd_name
        if not link_path.is_symlink():
            continue
        existing = _resolve_symlink_target(link_path)
        target = normalize_path(paths.bin_dir / cmd_name)
        if existing == target or is_subpath(existing, paths.bin_dir):
            if not dry_run:
                link_path.unlink()
            removed.append(f"removed symlink {link_path}")
    return removed


def _norm_win_path_entry(entry: str) -> str:
    return entry.strip().strip('"').rstrip("\\/").lower()


def _merge_windows_user_path(existing_path: str, bin_dir_str: str) -> tuple[str, bool]:
    norm_target = _norm_win_path_entry(bin_dir_str)
    parts = [p for p in existing_path.split(";") if p.strip()]
    if any(_norm_win_path_entry(p) == norm_target for p in parts):
        return existing_path, False
    parts.append(bin_dir_str)
    return ";".join(parts), True


def _prune_windows_user_path(existing_path: str, bin_dir_str: str) -> tuple[str, bool]:
    norm_target = _norm_win_path_entry(bin_dir_str)
    parts = [p for p in existing_path.split(";") if p.strip()]
    kept = [p for p in parts if _norm_win_path_entry(p) != norm_target]
    if len(kept) == len(parts):
        return existing_path, False
    return ";".join(kept), True


def _default_windows_env_ops() -> tuple[Any, Any, Any]:
    import ctypes
    import winreg  # type: ignore[import-not-found]

    subkey = "Environment"
    value_name = "Path"

    def _read() -> tuple[str, int]:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            try:
                val, reg_type = winreg.QueryValueEx(key, value_name)
                return (str(val) if val is not None else ""), int(reg_type)
            except FileNotFoundError:
                return "", int(winreg.REG_EXPAND_SZ)

    def _write(new_val: str, reg_type: int) -> None:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, value_name, 0, reg_type, new_val)

    def _broadcast() -> None:
        try:
            result = ctypes.c_ulong()
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF,
                0x001A,
                0,
                "Environment",
                0x0002,
                5000,
                ctypes.byref(result),
            )
        except (OSError, AttributeError):
            pass

    return _read, _write, _broadcast


def _expose_cli_windows(
    paths: HubPaths,
    *,
    dry_run: bool,
    win_env_ops: Any = None,
) -> tuple[list[str], list[str], list[str]]:
    read_fn, write_fn, broadcast_fn = win_env_ops or _default_windows_env_ops()
    existing_val, reg_type = read_fn()
    new_val, changed = _merge_windows_user_path(existing_val, str(paths.bin_dir))
    if not changed:
        return [], [], []
    if not dry_run:
        write_fn(new_val, reg_type)
        broadcast_fn()
    return [f"added {paths.bin_dir} to Windows user PATH (open a new terminal to take effect)"], [], []


def _remove_cli_windows(
    paths: HubPaths,
    *,
    dry_run: bool,
    win_env_ops: Any = None,
) -> list[str]:
    read_fn, write_fn, broadcast_fn = win_env_ops or _default_windows_env_ops()
    existing_val, reg_type = read_fn()
    new_val, changed = _prune_windows_user_path(existing_val, str(paths.bin_dir))
    if not changed:
        return []
    if not dry_run:
        write_fn(new_val, reg_type)
        broadcast_fn()
    return [f"removed {paths.bin_dir} from Windows user PATH"]


# ---------------------------------------------------------------------------
# Public setup / status / remove / profile / allowlist / gc APIs
# ---------------------------------------------------------------------------


def _target_file_for_profile(profile: ProfileEntry) -> Path:
    base = Path(os.path.expanduser(profile.path))
    if profile.agent == "claude":
        return base / "settings.json"
    if profile.agent in ("codex", "agy"):
        return base / "hooks.json"
    raise ValueError(f"unsupported agent: {profile.agent}")


def _resolve_profile_dir(raw_path: str, eff_home: Path, home_dir: Path | None) -> Path:
    if home_dir is not None and raw_path.startswith("~/"):
        return eff_home / raw_path[2:]
    return Path(os.path.expanduser(raw_path))


def default_profile_alias(agent: str, raw_path: str, *, home_dir: Path | None = None) -> str:
    """Compute deterministic default profile alias shared by scan, setup, add, and hook runtime."""
    eff_home = home_dir or Path.home()
    resolved = _resolve_profile_dir(raw_path, eff_home, home_dir)
    if agent == "agy":
        return "default"
    bare = resolved.name.lstrip(".")
    lower = bare.lower()
    if lower == agent:
        return "default"
    if lower.startswith(agent):
        rest = bare[len(agent) :].strip("-_. ")
        if rest:
            return rest
    return bare or agent


def _agy_is_present(eff_home: Path) -> bool:
    """Return True if Antigravity CLI directories exist (config/ may not exist before first hook)."""
    return (eff_home / ".gemini" / "config").is_dir() or (eff_home / ".gemini" / "antigravity-cli").is_dir()


def validate_profile_path(agent: str, raw_path: str, *, home_dir: Path | None = None) -> Path:
    """Validate agent-specific directory naming convention and verify directory exists."""
    if agent not in ("claude", "codex", "agy"):
        raise ValueError(f"unsupported agent: {agent}")
    eff_home = home_dir or Path.home()
    resolved = _resolve_profile_dir(raw_path, eff_home, home_dir)
    if agent == "agy":
        expected = normalize_path(eff_home / ".gemini" / "config")
        if normalize_path(resolved) != expected:
            raise ValueError(
                f"invalid agy profile path {raw_path!r}: "
                f"agy only supports the global directory ~/.gemini/config"
            )
        if not _agy_is_present(eff_home):
            raise ValueError(f"profile directory does not exist: {resolved}")
        return resolved
    bare_lower = resolved.name.lstrip(".").lower()
    if not bare_lower.startswith(agent):
        example = "~/.claude, ~/.claude-personal" if agent == "claude" else "~/.codex, ~/.codex-work"
        raise ValueError(
            f"invalid {agent} profile directory name {resolved.name!r}: "
            f"directory name must start with '.{agent}' or '{agent}' (e.g. {example})"
        )
    if not resolved.is_dir():
        raise ValueError(f"profile directory does not exist: {resolved}")
    return resolved


def scan_profile_candidates(home_dir: Path | None = None) -> list[dict[str, str]]:
    """Scan ~/.claude*, ~/.codex*, and ~/.gemini/config candidate directories (read-only; never auto-add)."""
    base = home_dir or Path.home()
    candidates: list[dict[str, str]] = []
    if not base.is_dir():
        return candidates
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        name = entry.name
        lower = name.lower()
        if lower.startswith(".claude"):
            alias = default_profile_alias("claude", str(entry), home_dir=home_dir)
            candidates.append({"agent": "claude", "name": alias, "path": str(entry)})
        elif lower.startswith(".codex"):
            alias = default_profile_alias("codex", str(entry), home_dir=home_dir)
            candidates.append({"agent": "codex", "name": alias, "path": str(entry)})
    if _agy_is_present(base):
        candidates.append({"agent": "agy", "name": "default", "path": str(base / ".gemini" / "config")})
    return candidates


def setup_hub(
    paths: HubPaths,
    *,
    non_interactive: bool = False,
    agent_filter: str = "all",
    dry_run: bool = False,
    no_path: bool = False,
    path_env: str | None = None,
    win_env_ops: Any = None,
    home_dir: Path | None = None,
    input_fn: Any = input,
    notion_client: NotionClient | None = None,
) -> dict[str, Any]:
    """Initialize <HUB_HOME>, validate DB/token/allowlist, and register agent-hub hooks."""
    eff_home = home_dir or Path.home()
    warnings: list[str] = []
    infos: list[str] = []
    actions_taken: list[str] = []

    config_existed = paths.config_file.is_file()
    cfg = load_config(paths)
    if not config_existed:
        # First-time setup: if --agent is specified, register only that agent;
        # otherwise register only default profiles whose directories actually exist on disk.
        if agent_filter != "all":
            cfg.profiles = [prof for prof in cfg.profiles if prof.agent == agent_filter]
        else:
            cfg.profiles = [
                prof
                for prof in cfg.profiles
                if (
                    _agy_is_present(eff_home)
                    if prof.agent == "agy"
                    else _resolve_profile_dir(prof.path, eff_home, home_dir).is_dir()
                )
            ]

    # Optionally prompt for default data source ID on first interactive run
    raw_default_ds = str(cfg.notion.get("data_source_id", "") or "").strip()
    if not non_interactive and not raw_default_ds and sys.stdin.isatty():
        entered = input_fn(
            "Default Notion Data Source ID (Notion DB: Settings -> Manage data sources -> ... -> Copy data source ID; "
            "leave empty to configure later): "
        ).strip()
        if entered:
            validate_data_source_id(entered)
            cfg.notion["data_source_id"] = entered
            raw_default_ds = entered
            actions_taken.append(f"configured default notion.data_source_id in {paths.config_file}")

    # Empty default_db_allowlist is valid when only logging repos with .notion-logger.json
    if not cfg.default_db_allowlist:
        if not non_interactive and sys.stdin.isatty():
            entered_root = input_fn(
                "Optional: enter workspace root path to also log repos without .notion-logger.json "
                "(press Enter to skip): "
            ).strip()
            if entered_root:
                cfg.default_db_allowlist.append(AllowlistEntry(path=entered_root, mode="prefix"))
                actions_taken.append(f"added allowlist prefix {entered_root}")
        if not cfg.default_db_allowlist:
            infos.append(
                "default_db_allowlist is empty: only directories with a repo .notion-logger.json will be logged "
                "(optional: run `hub allowlist add <path>` later)."
            )

    # Read-only Data Source & token validation if default data_source_id is configured
    if raw_default_ds and notion_client is not None:
        try:
            norm_ds = validate_data_source_id(raw_default_ds)
            eff_tok_path = str(cfg.notion.get("token_path", ""))
            tok = read_token(eff_tok_path)
            notion_client.inspect_data_source(norm_ds, tok, paths=paths)
            actions_taken.append("verified default Notion data source schema (read-only)")
        except Exception as exc:
            warnings.append(f"WARNING: Notion data source/token verification failed: {exc}")

    # Discover unregistered profile candidates not yet in cfg.profiles
    known_paths = {
        normalize_path(_resolve_profile_dir(p.path, eff_home, home_dir))
        for p in cfg.profiles
    }
    candidates = [
        cand
        for cand in scan_profile_candidates(eff_home)
        if normalize_path(cand["path"]) not in known_paths
        and (agent_filter == "all" or cand["agent"] == agent_filter)
    ]
    if candidates and not non_interactive and sys.stdin.isatty():
        for cand in candidates:
            if any(p.agent == cand["agent"] and p.name == cand["name"] for p in cfg.profiles):
                continue
            ans = input_fn(f"Discovered profile {cand['agent']} ({cand['path']}). Register? [y/N]: ").strip().lower()
            if ans in ("y", "yes"):
                cfg.profiles.append(ProfileEntry(agent=cand["agent"], name=cand["name"], path=cand["path"]))
    elif candidates:
        warnings.append(
            "Discovered unregistered profile dirs (run `hub profile add` to include): "
            + ", ".join(f"{c['agent']}:{c['path']}" for c in candidates)
        )

    # Ensure <HUB_HOME> layout & fixed bin/lib entrypoints
    _install_entrypoints(paths, dry_run=dry_run)
    if not dry_run:
        save_config(paths, cfg)
    actions_taken.append(f"initialized {paths.home}")

    if not no_path:
        if is_windows():
            if home_dir is None or win_env_ops is not None:
                p_actions, p_infos, p_warnings = _expose_cli_windows(
                    paths, dry_run=dry_run, win_env_ops=win_env_ops
                )
                actions_taken.extend(p_actions)
                infos.extend(p_infos)
                warnings.extend(p_warnings)
        else:
            p_actions, p_infos, p_warnings = _expose_cli_posix(
                paths, eff_home, dry_run=dry_run, path_env=path_env
            )
            actions_taken.extend(p_actions)
            infos.extend(p_infos)
            warnings.extend(p_warnings)

    # Register hooks for selected profiles
    for prof in cfg.profiles:
        if not prof.enabled:
            continue
        if agent_filter != "all" and prof.agent != agent_filter:
            continue

        resolved_prof_dir = Path(os.path.expanduser(prof.path))
        # When running under custom home_dir (e.g. tests), map default ~/.claude etc. under home_dir
        if home_dir is not None and prof.path.startswith("~/"):
            resolved_prof_dir = eff_home / prof.path[2:]

        target_file = resolved_prof_dir / ("settings.json" if prof.agent == "claude" else "hooks.json")
        cmd = _hook_command_for_agent(paths, prof.agent)
        if prof.agent in ("claude", "codex"):
            changed, other_stop = _upsert_claude_codex_hook(paths, target_file, cmd, dry_run=dry_run)
        else:
            changed, other_stop = _upsert_agy_hook(paths, target_file, cmd, dry_run=dry_run)
            agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
            if _upsert_agy_permissions(paths, agy_settings, dry_run=dry_run):
                actions_taken.append(f"added agy read_file rule in {agy_settings}")
        if changed:
            actions_taken.append(f"registered Stop hook in {target_file}")
        if other_stop:
            warnings.append(
                f"WARNING: other Stop hook entries already exist in {target_file} (may duplicate logging until removed)"
            )

    if _install_skill(eff_home, dry_run=dry_run):
        actions_taken.append(f"installed shared SKILL.md under {eff_home / '.agents' / 'skills' / 'agent-hub'}")

    return {
        "dry_run": dry_run,
        "hub_home": str(paths.home),
        "actions": actions_taken,
        "infos": infos,
        "warnings": warnings,
    }


def remove_hub(
    paths: HubPaths,
    *,
    agent_filter: str = "all",
    profile_filter: str | None = None,
    dry_run: bool = False,
    win_env_ops: Any = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Remove ONLY agent-hub managed hooks, agy allow rule, and shared skill."""
    eff_home = home_dir or Path.home()
    cfg = load_config(paths)
    removed: list[str] = []

    for prof in cfg.profiles:
        if agent_filter != "all" and prof.agent != agent_filter:
            continue
        if profile_filter and prof.name != profile_filter:
            continue
        resolved_prof_dir = (
            eff_home / prof.path[2:]
            if home_dir is not None and prof.path.startswith("~/")
            else Path(os.path.expanduser(prof.path))
        )
        target_file = resolved_prof_dir / ("settings.json" if prof.agent == "claude" else "hooks.json")
        if prof.agent in ("claude", "codex"):
            if _remove_claude_codex_hook(paths, target_file, dry_run=dry_run):
                removed.append(f"removed agent-hub Stop hook from {target_file}")
        elif prof.agent == "agy":
            if _remove_agy_hook(paths, target_file, dry_run=dry_run):
                removed.append(f"removed agent-hub Stop hook from {target_file}")
            agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
            if _remove_agy_permissions(paths, agy_settings, dry_run=dry_run):
                removed.append(f"removed agy read_file rule from {agy_settings}")

    if agent_filter == "all" and not profile_filter:
        if _remove_skill(eff_home, dry_run=dry_run):
            removed.append("removed shared SKILL.md")
        if is_windows():
            if home_dir is None or win_env_ops is not None:
                removed.extend(_remove_cli_windows(paths, dry_run=dry_run, win_env_ops=win_env_ops))
        else:
            removed.extend(_remove_cli_posix(paths, eff_home, dry_run=dry_run))

    return {"dry_run": dry_run, "removed": removed}


def _probe_path(path: Path) -> tuple[str, os.stat_result | None, str]:
    """Stat path once, distinguishing missing vs permission-denied across Python 3.11-3.14+ and OSes."""
    try:
        return "ok", path.stat(), ""
    except FileNotFoundError:
        return "missing", None, ""
    except NotADirectoryError:
        return "not_dir", None, ""
    except PermissionError as exc:
        return "inaccessible", None, str(exc)
    except OSError as exc:
        return "error", None, str(exc)


def _read_json_for_status(target: Path) -> tuple[str, dict[str, Any], str]:
    """Read a JSON object for diagnostics without conflating PermissionError with missing files."""
    state, st, err = _probe_path(target)
    if state in ("missing", "not_dir"):
        return "missing", {}, ""
    if state == "inaccessible":
        return "inaccessible", {}, err
    if state != "ok" or st is None:
        return "error", {}, f"cannot inspect {target}: {err}"
    if not stat.S_ISREG(st.st_mode):
        return "error", {}, f"expected regular file at {target}"
    try:
        raw_text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", {}, ""
    except PermissionError as exc:
        return "inaccessible", {}, str(exc)
    except OSError as exc:
        return "error", {}, f"cannot read {target}: {exc}"
    if not raw_text.strip():
        return "ok", {}, ""
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return "error", {}, f"broken JSON in {target}: {exc}"
    if not isinstance(parsed, dict):
        return "error", {}, f"expected JSON object in {target}"
    return "ok", parsed, ""


def collect_status(
    paths: HubPaths,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect full local diagnostics for `hub status` (read-only, sandbox-safe)."""
    eff_home = home_dir or Path.home()
    warnings: list[str] = []

    home_state, home_st, _ = _probe_path(paths.home)
    home_exists = home_state == "ok" and home_st is not None and stat.S_ISDIR(home_st.st_mode)
    data_state, data_st, _ = _probe_path(paths.data_dir)
    data_is_dir = data_state == "ok" and data_st is not None and stat.S_ISDIR(data_st.st_mode)
    data_writable = os.access(paths.data_dir, os.W_OK) if data_is_dir else False
    data_readable = os.access(paths.data_dir, os.R_OK) if data_is_dir else False

    cfg = load_config(paths)
    default_db_status = "unconfigured"
    default_data_source_id = ""
    raw_ds = cfg.notion.get("data_source_id", "")
    if raw_ds is not None and str(raw_ds).strip():
        try:
            default_data_source_id = validate_data_source_id(raw_ds)
            eff_tok = str(cfg.notion.get("token_path", ""))
            read_token(eff_tok)
            default_db_status = "ok"
        except Exception as exc:
            if isinstance(exc, PermissionError) or isinstance(exc.__cause__, PermissionError):
                default_db_status = "inaccessible"
                warnings.append(f"Default Notion token inaccessible (sandbox/permission): {exc}")
            else:
                default_db_status = f"error: {exc}"
                warnings.append(f"Default Notion config error: {exc}")

    # Inspect configured allowlist paths without conflating sandbox PermissionError with missing paths
    for entry in cfg.default_db_allowlist:
        p_check = eff_home / entry.path[2:] if (home_dir is not None and entry.path.startswith("~/")) else Path(os.path.expanduser(entry.path))
        a_state, _, a_err = _probe_path(p_check)
        if a_state in ("missing", "not_dir"):
            warnings.append(f"allowlist path does not exist: {entry.path}")
        elif a_state == "inaccessible":
            warnings.append(f"allowlist path inaccessible (sandbox/permission): {entry.path}")
        elif a_state == "error":
            warnings.append(f"cannot inspect allowlist path {entry.path}: {a_err}")

    pstatus = load_profile_status(paths)
    seen_map = pstatus.get("profiles") or {}

    default_profile_keys = {
        (
            dp.agent,
            normalize_path(
                eff_home / dp.path[2:]
                if home_dir is not None and dp.path.startswith("~/")
                else Path(os.path.expanduser(dp.path))
            ),
        )
        for dp in HubConfig.default().profiles
    }

    profile_reports: list[dict[str, Any]] = []
    for prof in cfg.profiles:
        resolved_prof_dir = (
            eff_home / prof.path[2:]
            if home_dir is not None and prof.path.startswith("~/")
            else Path(os.path.expanduser(prof.path))
        )
        is_custom_profile = (prof.agent, normalize_path(resolved_prof_dir)) not in default_profile_keys
        if is_custom_profile:
            d_state, d_st, d_err = _probe_path(resolved_prof_dir)
            if d_state in ("missing", "not_dir"):
                warnings.append(
                    f"profile {prof.agent}:{prof.name} path does not exist: {resolved_prof_dir} "
                    f"(run `hub profile remove {prof.agent} {prof.name}`)"
                )
            elif d_state == "inaccessible":
                warnings.append(
                    f"profile {prof.agent}:{prof.name} path inaccessible (sandbox/permission): {resolved_prof_dir}"
                )
            elif d_state == "error":
                warnings.append(f"cannot inspect profile {prof.agent}:{prof.name} path {resolved_prof_dir}: {d_err}")
            elif d_st is not None and not stat.S_ISDIR(d_st.st_mode):
                warnings.append(f"profile {prof.agent}:{prof.name} path is not a directory: {resolved_prof_dir}")

        target_file = resolved_prof_dir / ("settings.json" if prof.agent == "claude" else "hooks.json")

        registered: bool | None = False
        other_stop_hooks = False
        parse_err = ""
        hook_inaccessible = False
        f_state, pdata, f_err = _read_json_for_status(target_file)
        if f_state == "ok":
            if prof.agent in ("claude", "codex"):
                stops = ((pdata.get("hooks") or {}).get("Stop")) if isinstance(pdata.get("hooks"), dict) else None
                if isinstance(stops, list):
                    for item in stops:
                        if not isinstance(item, dict):
                            continue
                        inner = item.get("hooks")
                        if isinstance(inner, list) and any(
                            _is_agent_hub_command(h.get("command")) for h in inner if isinstance(h, dict)
                        ):
                            registered = True
                        elif inner:
                            other_stop_hooks = True
            elif prof.agent == "agy":
                registered = AGENT_HUB_MARKER in pdata
                other_stop_hooks = any(
                    k != AGENT_HUB_MARKER and isinstance(v, dict) and bool(v.get("Stop"))
                    for k, v in pdata.items()
                )
        elif f_state == "inaccessible":
            registered = None
            hook_inaccessible = True
            warnings.append(f"cannot inspect hook config (sandbox/permission): {target_file}")
        elif f_state == "error":
            parse_err = f_err
            warnings.append(parse_err)

        if other_stop_hooks:
            warnings.append(f"Other Stop hooks coexist in {target_file}")

        last_info = seen_map.get(f"{prof.agent}:{prof.name}") or {}
        rep: dict[str, Any] = {
            "agent": prof.agent,
            "name": prof.name,
            "path": str(resolved_prof_dir),
            "enabled": prof.enabled,
            "registered": registered,
            "other_stop_hooks": other_stop_hooks,
            "last_seen_at": last_info.get("last_seen_at", ""),
            "last_result": last_info.get("last_result", ""),
        }
        if hook_inaccessible:
            rep["inaccessible"] = True
        if prof.agent == "agy":
            agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
            has_read_rule: bool | None = False
            s_state, sdata, s_err = _read_json_for_status(agy_settings)
            if s_state == "ok":
                allow = ((sdata.get("permissions") or {}).get("allow")) if isinstance(sdata.get("permissions"), dict) else None
                if isinstance(allow, list):
                    has_read_rule = _agy_read_rule(paths) in allow
            elif s_state == "inaccessible":
                has_read_rule = None
                warnings.append(f"cannot inspect agy settings (sandbox/permission): {agy_settings}")
            elif s_state == "error":
                has_read_rule = None
                warnings.append(s_err)
            rep["read_allow_rule"] = has_read_rule
        if parse_err:
            rep["error"] = parse_err
        profile_reports.append(rep)

    # Turn queue counts
    counts = {"total": 0, "pending": 0, "failed": 0, "synced": 0, "local_only": 0}
    for fpath in iter_turn_files(paths, reverse=False):
        turn = read_turn(fpath)
        if turn is None:
            continue
        counts["total"] += 1
        if turn.summary.status == "failed" or turn.notion.status == "failed":
            counts["failed"] += 1
        elif turn.summary.status in ("pending", "retry_wait") or turn.notion.status in ("pending", "retry_wait"):
            counts["pending"] += 1
        elif turn.notion.status == "synced":
            counts["synced"] += 1
        elif turn.notion.status == "local_only":
            counts["local_only"] += 1

    sum_agent = str(cfg.summary.get("agent", DEFAULT_SUMMARY_AGENT) or DEFAULT_SUMMARY_AGENT).strip().lower()
    if cfg.summary.get("enabled", True) and sum_agent not in SUPPORTED_SUMMARY_AGENTS:
        warnings.append(
            f"Unsupported summary.agent '{sum_agent}' in {paths.config_file} "
            f"(expected one of: {', '.join(SUPPORTED_SUMMARY_AGENTS)})"
        )

    return {
        "hub_home": str(paths.home),
        "home_exists": home_exists,
        "data_readable": data_readable,
        "data_writable": data_writable,
        "default_notion_config": str(paths.config_file),
        "default_db_status": default_db_status,
        "default_data_source_id": default_data_source_id,
        "default_db_allowlist": [{"path": e.path, "mode": e.mode} for e in cfg.default_db_allowlist],
        "summary": dict(cfg.summary),
        "profiles": profile_reports,
        "turns": counts,
        "warnings": warnings,
    }


def add_profile(
    paths: HubPaths,
    agent: str,
    path: str,
    *,
    name: str | None = None,
    home_dir: Path | None = None,
) -> ProfileEntry:
    """Validate path & alias uniqueness, install Stop hook, then persist to config.json atomically."""
    eff_home = home_dir or Path.home()
    resolved_dir = validate_profile_path(agent, path, home_dir=home_dir)
    norm_new = normalize_path(resolved_dir)

    cfg = load_config(paths)
    alias = (name or "").strip() or default_profile_alias(agent, path, home_dir=home_dir)

    # Check duplicate alias BEFORE installing hook so external settings files remain untouched on error
    existing_by_path: ProfileEntry | None = None
    for prof in cfg.profiles:
        if prof.agent != agent:
            continue
        prof_norm = normalize_path(_resolve_profile_dir(prof.path, eff_home, home_dir))
        if prof_norm == norm_new:
            existing_by_path = prof
        elif prof.name == alias:
            raise ValueError(
                f"profile alias '{agent}:{alias}' is already used by {prof.path}; "
                f"pass --name to specify a different alias"
            )

    # Install/validate hook BEFORE updating config.json so broken JSON never leaves a half-registered profile
    target_file = resolved_dir / ("settings.json" if agent == "claude" else "hooks.json")
    cmd = _hook_command_for_agent(paths, agent)
    if agent in ("claude", "codex"):
        _upsert_claude_codex_hook(paths, target_file, cmd, dry_run=False)
    else:
        _upsert_agy_hook(paths, target_file, cmd, dry_run=False)
        agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
        _upsert_agy_permissions(paths, agy_settings, dry_run=False)

    if existing_by_path is not None:
        existing_by_path.name = alias
        existing_by_path.enabled = True
        save_config(paths, cfg)
        return existing_by_path

    entry = ProfileEntry(agent=agent, name=alias, path=path, enabled=True)
    cfg.profiles.append(entry)
    save_config(paths, cfg)
    return entry


def add_profile_interactive(
    paths: HubPaths,
    *,
    input_fn: Any = input,
    output_fn: Any = print,
    home_dir: Path | None = None,
) -> ProfileEntry | None:
    """Scan unregistered profile candidates and guide interactive selection or manual entry."""
    eff_home = home_dir or Path.home()
    cfg = load_config(paths)
    known = {
        (p.agent, normalize_path(_resolve_profile_dir(p.path, eff_home, home_dir)))
        for p in cfg.profiles
    }
    candidates = [
        c
        for c in scan_profile_candidates(eff_home)
        if (c["agent"], normalize_path(c["path"])) not in known
    ]

    agent = ""
    raw_path = ""
    if candidates:
        output_fn("Unregistered profile candidates:")
        for idx, cand in enumerate(candidates, start=1):
            output_fn(f"  [{idx}] {cand['agent']}:{cand['name']} -> {cand['path']}")
        output_fn("  [m] Enter agent & path manually")
        output_fn("  [q] Cancel")
        choice = input_fn("Select profile to add: ").strip().lower()
        if not choice or choice == "q":
            return None
        if choice.isdigit():
            sel = int(choice)
            if 1 <= sel <= len(candidates):
                chosen = candidates[sel - 1]
                agent = chosen["agent"]
                raw_path = chosen["path"]
            else:
                raise ValueError(f"invalid selection: {choice!r}")
        elif choice != "m":
            raise ValueError(f"invalid selection: {choice!r}")
    else:
        output_fn("No unregistered profile directories discovered under home.")

    if not agent:
        agent = input_fn("Agent (claude/codex/agy, leave empty to cancel): ").strip().lower()
        if not agent:
            return None
        if agent not in ("claude", "codex", "agy"):
            raise ValueError(f"unsupported agent: {agent}")
        if agent == "agy":
            entered_path = input_fn("Profile path [~/.gemini/config]: ").strip()
            raw_path = entered_path or "~/.gemini/config"
        else:
            raw_path = input_fn("Profile directory path: ").strip()
            if not raw_path:
                return None

    validate_profile_path(agent, raw_path, home_dir=home_dir)
    suggested = default_profile_alias(agent, raw_path, home_dir=home_dir)
    alias_input = input_fn(f"Alias [{suggested}] (press Enter to keep): ").strip()
    return add_profile(paths, agent, raw_path, name=alias_input or suggested, home_dir=home_dir)


def remove_profile(
    paths: HubPaths,
    agent: str,
    name_or_path: str,
    *,
    home_dir: Path | None = None,
) -> bool:
    """Remove Stop hook (and global agy allow rule if last agy profile), then delete from config.json.

    Missing directories/hook files are skipped cleanly; broken JSON aborts without modifying config.json.
    """
    eff_home = home_dir or Path.home()
    cfg = load_config(paths)
    norm_input = normalize_path(_resolve_profile_dir(name_or_path, eff_home, home_dir))
    matched = [
        p
        for p in cfg.profiles
        if p.agent == agent
        and (
            p.name == name_or_path
            or normalize_path(_resolve_profile_dir(p.path, eff_home, home_dir)) == norm_input
        )
    ]
    if not matched:
        return False
    if len(matched) > 1:
        paths_list = ", ".join(p.path for p in matched)
        raise ValueError(
            f"ambiguous profile '{agent}:{name_or_path}' matches multiple paths ({paths_list}); "
            f"specify the exact profile path"
        )

    prof = matched[0]
    resolved_dir = _resolve_profile_dir(prof.path, eff_home, home_dir)
    target_file = resolved_dir / ("settings.json" if prof.agent == "claude" else "hooks.json")
    if prof.agent in ("claude", "codex"):
        _remove_claude_codex_hook(paths, target_file, dry_run=False)
    elif prof.agent == "agy":
        _remove_agy_hook(paths, target_file, dry_run=False)
        remaining_agy = [p for p in cfg.profiles if p is not prof and p.agent == "agy"]
        if not remaining_agy:
            agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
            _remove_agy_permissions(paths, agy_settings, dry_run=False)

    cfg.profiles = [p for p in cfg.profiles if p is not prof]
    save_config(paths, cfg)
    return True


def add_allowlist(paths: HubPaths, raw_path: str, *, mode: str = "prefix") -> AllowlistEntry:
    cfg = load_config(paths)
    norm_new = normalize_path(raw_path)
    for entry in cfg.default_db_allowlist:
        if normalize_path(entry.path) == norm_new:
            entry.mode = mode
            save_config(paths, cfg)
            return entry
    new_entry = AllowlistEntry(path=raw_path, mode=mode)
    cfg.default_db_allowlist.append(new_entry)
    save_config(paths, cfg)
    return new_entry


def remove_allowlist(paths: HubPaths, raw_path: str) -> bool:
    cfg = load_config(paths)
    norm_target = normalize_path(raw_path)
    before = len(cfg.default_db_allowlist)
    cfg.default_db_allowlist = [
        e for e in cfg.default_db_allowlist if normalize_path(e.path) != norm_target and e.path != raw_path
    ]
    if len(cfg.default_db_allowlist) == before:
        return False
    save_config(paths, cfg)
    return True


def gc_turns(
    paths: HubPaths,
    *,
    older_than_days: int = 30,
    purge_agy_history: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete completed old turn files and optionally clean tracked agy -p history."""
    cutoff = datetime.now().astimezone() - timedelta(days=older_than_days)
    deleted_files: list[str] = []
    purged_convs: list[str] = []
    agy_exe = find_executable("agy") if purge_agy_history else None

    for fpath in iter_turn_files(paths, reverse=False):
        turn = read_turn(fpath)
        if turn is None:
            continue
        # Never delete turns that are still queued or failed
        if turn.notion.status not in ("synced", "local_only"):
            continue
        try:
            dt = datetime.fromisoformat(turn.occurred_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=cutoff.tzinfo)
        except ValueError:
            continue
        if dt >= cutoff:
            continue

        deleted_files.append(str(fpath))
        if turn.summary.agy_conversation_id:
            purged_convs.append(turn.summary.agy_conversation_id)
        if not dry_run:
            if purge_agy_history and agy_exe and turn.summary.agy_conversation_id:
                subprocess.run(
                    [agy_exe, "conversations", "clean", "--yes", turn.summary.agy_conversation_id],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=15,
                )
            fpath.unlink(missing_ok=True)
            try:
                fpath.parent.rmdir()
            except OSError:
                pass

    return {
        "dry_run": dry_run,
        "deleted_count": len(deleted_files),
        "deleted_files": deleted_files,
        "purged_agy_conversations": purged_convs if purge_agy_history else [],
    }
