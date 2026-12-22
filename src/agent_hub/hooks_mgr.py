"""Hook installation, verification, allowlist/profile management, and gc."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import load_config, parse_database_id_or_url, parse_notion_logger_file, save_config
from .models import AllowlistEntry, HubConfig, ProfileEntry
from .notion_client import NotionClient, NotionError, read_token
from .paths import HubPaths, resolve_hub_path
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


def scan_profile_candidates(home_dir: Path | None = None) -> list[dict[str, str]]:
    """Scan ~/.claude* and ~/.codex* candidate directories (report only; never auto-add)."""
    base = home_dir or Path.home()
    candidates: list[dict[str, str]] = []
    if not base.is_dir():
        return candidates
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        name = entry.name
        if name == ".claude" or name.startswith(".claude-"):
            alias = "default" if name == ".claude" else name[len(".claude-") :]
            candidates.append({"agent": "claude", "name": alias, "path": str(entry)})
        elif name == ".codex" or name.startswith(".codex-"):
            alias = "default" if name == ".codex" else name[len(".codex-") :]
            candidates.append({"agent": "codex", "name": alias, "path": str(entry)})
    return candidates


def setup_hub(
    paths: HubPaths,
    *,
    non_interactive: bool = False,
    database_id: str | None = None,
    token_path: str | None = None,
    allow_roots: list[str] | None = None,
    allow_exacts: list[str] | None = None,
    agent_filter: str = "all",
    profile_filter: str | None = None,
    dry_run: bool = False,
    yes: bool = False,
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

    cfg = load_config(paths)
    if token_path:
        cfg.notion["token_path"] = token_path

    for p in allow_roots or []:
        if not any(e.path == p and e.mode == "prefix" for e in cfg.default_db_allowlist):
            cfg.default_db_allowlist.append(AllowlistEntry(path=p, mode="prefix"))
    for p in allow_exacts or []:
        if not any(e.path == p and e.mode == "exact" for e in cfg.default_db_allowlist):
            cfg.default_db_allowlist.append(AllowlistEntry(path=p, mode="exact"))

    # Resolve/optionally prompt for default database ID & token
    default_notion_path = resolve_hub_path(cfg.default_notion_config, paths.home)
    if database_id:
        norm_db = parse_database_id_or_url(database_id)
        if not dry_run:
            ensure_dir(paths.home, mode=0o700)
            atomic_write_json(
                default_notion_path,
                {
                    "database_id": norm_db,
                    "token_path": cfg.notion.get("token_path", "~/keyfiles/notion_token.txt"),
                    "enabled": True,
                },
                mode=0o600,
                dir_mode=0o700,
            )
        actions_taken.append(f"configured {default_notion_path}")
    elif not non_interactive and not default_notion_path.exists() and sys.stdin.isatty():
        entered = input_fn("Default Notion Database ID or URL (leave empty to configure later): ").strip()
        if entered:
            norm_db = parse_database_id_or_url(entered)
            if not dry_run:
                ensure_dir(paths.home, mode=0o700)
                atomic_write_json(
                    default_notion_path,
                    {
                        "database_id": norm_db,
                        "token_path": cfg.notion.get("token_path", "~/keyfiles/notion_token.txt"),
                        "enabled": True,
                    },
                    mode=0o600,
                    dir_mode=0o700,
                )
            actions_taken.append(f"configured {default_notion_path}")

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

    # Read-only DB & token validation if default config exists
    if default_notion_path.is_file() and notion_client is not None:
        try:
            parsed_def = parse_notion_logger_file(default_notion_path, require_database_id=False)
            eff_tok_path = parsed_def.token_path or str(cfg.notion.get("token_path", ""))
            tok = read_token(eff_tok_path)
            if parsed_def.database_id:
                notion_client.inspect_database(parsed_def.database_id, tok, paths=paths)
                actions_taken.append("verified default Notion DB schema (read-only)")
        except Exception as exc:
            warnings.append(f"WARNING: Notion DB/token verification failed: {exc}")

    # Discover extra ~/.claude-* / ~/.codex-* candidates not yet in cfg.profiles
    known_paths = {normalize_path(p.path) for p in cfg.profiles}
    candidates = [
        cand for cand in scan_profile_candidates(eff_home) if normalize_path(cand["path"]) not in known_paths
    ]
    if candidates and not non_interactive and not yes and sys.stdin.isatty():
        for cand in candidates:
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
        if profile_filter and prof.name != profile_filter:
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


def collect_status(
    paths: HubPaths,
    *,
    home_dir: Path | None = None,
    notion_client: NotionClient | None = None,
) -> dict[str, Any]:
    """Collect full diagnostics for `hub status` (read-only)."""
    eff_home = home_dir or Path.home()
    warnings: list[str] = []

    home_exists = paths.home.is_dir()
    data_writable = os.access(paths.data_dir, os.W_OK) if paths.data_dir.is_dir() else False
    data_readable = os.access(paths.data_dir, os.R_OK) if paths.data_dir.is_dir() else False

    cfg = load_config(paths)
    default_notion_path = resolve_hub_path(cfg.default_notion_config, paths.home)
    default_db_status = "missing"
    default_db_id = ""
    if default_notion_path.is_file():
        try:
            parsed = parse_notion_logger_file(default_notion_path, require_database_id=False)
            default_db_id = parsed.database_id
            eff_tok = parsed.token_path or str(cfg.notion.get("token_path", ""))
            tok = read_token(eff_tok)
            if not parsed.enabled:
                default_db_status = "disabled"
            elif notion_client is not None and parsed.database_id:
                notion_client.inspect_database(parsed.database_id, tok, paths=None)
                default_db_status = "ok"
            else:
                default_db_status = "ok"
        except Exception as exc:
            default_db_status = f"error: {exc}"
            warnings.append(f"Default Notion config error: {exc}")

    # Warn only for configured allowlist paths that do not exist on disk
    for entry in cfg.default_db_allowlist:
        p_check = eff_home / entry.path[2:] if (home_dir is not None and entry.path.startswith("~/")) else Path(os.path.expanduser(entry.path))
        if not p_check.exists():
            warnings.append(f"allowlist path does not exist: {entry.path}")

    pstatus = load_profile_status(paths)
    seen_map = pstatus.get("profiles") or {}

    profile_reports: list[dict[str, Any]] = []
    registered_norm_paths: set[Path] = set()
    for prof in cfg.profiles:
        resolved_prof_dir = (
            eff_home / prof.path[2:]
            if home_dir is not None and prof.path.startswith("~/")
            else Path(os.path.expanduser(prof.path))
        )
        registered_norm_paths.add(normalize_path(resolved_prof_dir))
        target_file = resolved_prof_dir / ("settings.json" if prof.agent == "claude" else "hooks.json")

        registered = False
        other_stop_hooks = False
        parse_err = ""
        if target_file.is_file():
            try:
                pdata, _ = _read_json_strict_or_empty(target_file)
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
            except Exception as exc:
                parse_err = str(exc)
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
        if prof.agent == "codex":
            rep["trust_state"] = "unknown"
        if prof.agent == "agy":
            agy_settings = eff_home / ".gemini" / "antigravity-cli" / "settings.json"
            has_read_rule = False
            if agy_settings.is_file():
                try:
                    sdata, _ = _read_json_strict_or_empty(agy_settings)
                    allow = ((sdata.get("permissions") or {}).get("allow")) if isinstance(sdata.get("permissions"), dict) else None
                    if isinstance(allow, list):
                        has_read_rule = _agy_read_rule(paths) in allow
                except Exception:
                    pass
            rep["read_allow_rule"] = has_read_rule
        if parse_err:
            rep["error"] = parse_err
        profile_reports.append(rep)

    # Check active CLAUDE_CONFIG_DIR / CODEX_HOME env vars against registered profiles
    for env_key, expected_agent in (("CLAUDE_CONFIG_DIR", "claude"), ("CODEX_HOME", "codex")):
        val = os.environ.get(env_key, "").strip()
        if val and normalize_path(val) not in registered_norm_paths:
            warnings.append(
                f"Active {env_key}={val} is not in registered profiles (`hub profile add {expected_agent} {val}`)"
            )

    # Turn queue counts
    counts = {"total": 0, "pending": 0, "retry_wait": 0, "failed": 0, "synced": 0, "local_only": 0}
    next_retry_at = ""
    for fpath in iter_turn_files(paths, reverse=False):
        turn = read_turn(fpath)
        if turn is None:
            continue
        counts["total"] += 1
        if turn.summary.status == "failed" or turn.notion.status == "failed":
            counts["failed"] += 1
        elif turn.summary.status == "retry_wait" or turn.notion.status == "retry_wait":
            counts["retry_wait"] += 1
            cand_at = turn.summary.next_retry_at or turn.notion.next_retry_at
            if cand_at and (not next_retry_at or cand_at < next_retry_at):
                next_retry_at = cand_at
        elif turn.summary.status == "pending" or turn.notion.status == "pending":
            counts["pending"] += 1
        elif turn.notion.status == "synced":
            counts["synced"] += 1
        elif turn.notion.status == "local_only":
            counts["local_only"] += 1

    has_issue = bool(parse_err for rep in profile_reports if "error" in rep) or default_db_status.startswith("error:")
    return {
        "hub_home": str(paths.home),
        "home_exists": home_exists,
        "data_readable": data_readable,
        "data_writable": data_writable,
        "default_notion_config": str(default_notion_path),
        "default_db_status": default_db_status,
        "default_db_id": default_db_id,
        "default_db_allowlist": [{"path": e.path, "mode": e.mode} for e in cfg.default_db_allowlist],
        "profiles": profile_reports,
        "turns": counts,
        "next_retry_at": next_retry_at,
        "warnings": warnings,
        "has_strict_error": has_issue or any("not in registered profiles" in w for w in warnings),
    }


def add_profile(paths: HubPaths, agent: str, path: str, *, name: str | None = None) -> ProfileEntry:
    cfg = load_config(paths)
    alias = name or Path(os.path.expanduser(path)).name.lstrip(".") or agent
    for prof in cfg.profiles:
        if prof.agent == agent and normalize_path(prof.path) == normalize_path(path):
            prof.name = alias
            prof.enabled = True
            save_config(paths, cfg)
            return prof
    entry = ProfileEntry(agent=agent, name=alias, path=path, enabled=True)
    cfg.profiles.append(entry)
    save_config(paths, cfg)
    return entry


def remove_profile(paths: HubPaths, agent: str, name_or_path: str) -> bool:
    cfg = load_config(paths)
    before = len(cfg.profiles)
    cfg.profiles = [
        p
        for p in cfg.profiles
        if not (
            p.agent == agent
            and (p.name == name_or_path or normalize_path(p.path) == normalize_path(name_or_path))
        )
    ]
    if len(cfg.profiles) == before:
        return False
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
