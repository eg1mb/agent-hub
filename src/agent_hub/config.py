"""Configuration loading, walk-up repo discovery, and allowlist resolution."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import AllowlistEntry, HubConfig, NotionTarget
from .paths import HubPaths, resolve_hub_path
from .platform_compat import atomic_write_json, is_subpath, normalize_path

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_URL_HEX32_RE = re.compile(r"([0-9a-fA-F]{32})(?:[?#].*)?$")


@dataclass
class ParsedNotionConfig:
    """Validated .notion-logger.json content."""

    path: Path
    enabled: bool = True
    database_id: str = ""
    token_path: str = ""
    project_name: str = ""


@dataclass
class TargetResolution:
    """Outcome of resolving allowlist + project_root + Notion destination."""

    allowed: bool
    project_root: str
    project_name: str
    notion_target: NotionTarget


def validate_database_id(raw: object) -> str:
    """Validate 32-char hex or UUID and return normalized lowercase 32-char hex."""
    if not isinstance(raw, str):
        raise ValueError("database_id must be a string")
    text = raw.strip()
    if _HEX32_RE.match(text):
        return text.lower()
    if _UUID_RE.match(text):
        return text.replace("-", "").lower()
    raise ValueError(f"invalid database_id format: {text!r}")


def parse_database_id_or_url(raw: str) -> str:
    """Extract and normalize a 32-char hex database ID from an ID, UUID, or Notion URL."""
    text = raw.strip()
    try:
        return validate_database_id(text)
    except ValueError:
        pass
    match = _URL_HEX32_RE.search(text.rstrip("/"))
    if match:
        return match.group(1).lower()
    # Try finding a hyphenated UUID inside URL path
    cleaned = text.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if "-" in cleaned:
        tail = cleaned.rsplit("-", 1)[-1]
        if _HEX32_RE.match(tail):
            return tail.lower()
    raise ValueError(f"could not extract valid Notion database ID from: {raw!r}")


def load_config(paths: HubPaths) -> HubConfig:
    """Load <HUB_HOME>/config.json, filling defaults for missing keys."""
    if not paths.config_file.is_file():
        return HubConfig.default()
    with open(paths.config_file, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"config.json must be a JSON object: {paths.config_file}")
    return HubConfig.from_dict(raw)


def save_config(paths: HubPaths, cfg: HubConfig) -> None:
    """Persist <HUB_HOME>/config.json atomically with 0600 permissions."""
    atomic_write_json(paths.config_file, cfg.to_dict(), mode=0o600, dir_mode=0o700)


def parse_notion_logger_file(path: Path, *, require_database_id: bool = False) -> ParsedNotionConfig:
    """Parse and validate a .notion-logger.json file strictly."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw: Any = json.load(fh)
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"{path} root must be a JSON object")

    enabled_raw = raw.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise ValueError(f"'enabled' must be boolean in {path}")

    db_raw = raw.get("database_id")
    db_id = ""
    if db_raw is not None and db_raw != "":
        db_id = validate_database_id(db_raw)
    elif require_database_id and enabled_raw:
        raise ValueError(f"missing required 'database_id' in {path}")

    token_raw = raw.get("token_path", "")
    if token_raw is None:
        token_raw = ""
    if not isinstance(token_raw, str):
        raise ValueError(f"'token_path' must be a string in {path}")

    proj_raw = raw.get("project_name", "")
    if proj_raw is None:
        proj_raw = ""
    if not isinstance(proj_raw, str):
        raise ValueError(f"'project_name' must be a string in {path}")

    return ParsedNotionConfig(
        path=path,
        enabled=enabled_raw,
        database_id=db_id,
        token_path=token_raw.strip(),
        project_name=proj_raw.strip(),
    )


def find_project_root_and_repo_config(
    cwd: str | Path,
    paths: HubPaths,
    *,
    home_dir: Path | None = None,
) -> tuple[Path, Path | None]:
    """Walk up from cwd without invoking git; stop at .git (after checking it) and before home/<HUB_HOME>.

    Returns (project_root, repo_config_path_or_none).
    """
    start = normalize_path(cwd)
    if start.is_file():
        start = start.parent

    home_norm = normalize_path(home_dir if home_dir is not None else Path.home())
    hub_norm = normalize_path(paths.home)

    repo_cfg_path: Path | None = None
    cfg_dir: Path | None = None
    git_dir: Path | None = None

    cur = start
    while True:
        if cur == home_norm or cur == hub_norm:
            break

        candidate = cur / ".notion-logger.json"
        if repo_cfg_path is None and candidate.exists():
            repo_cfg_path = candidate
            cfg_dir = cur

        if (cur / ".git").exists():
            git_dir = cur
            break

        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    project_root = git_dir or cfg_dir or start
    return project_root, repo_cfg_path


def match_allowlist(cwd: str | Path, allowlist: list[AllowlistEntry]) -> bool:
    """Return True if cwd matches any entry in default_db_allowlist."""
    if not allowlist:
        return False
    cwd_norm = normalize_path(cwd)
    if cwd_norm.is_file():
        cwd_norm = cwd_norm.parent
    for entry in allowlist:
        raw_path = entry.path.strip()
        if not raw_path:
            continue
        target_norm = normalize_path(raw_path)
        if entry.mode == "exact":
            if cwd_norm == target_norm:
                return True
        else:
            if is_subpath(cwd_norm, target_norm):
                return True
    return False


def _resolve_default_notion(cfg: HubConfig, paths: HubPaths, *, token_override: str = "") -> NotionTarget:
    default_cfg_path = resolve_hub_path(cfg.default_notion_config, paths.home)
    global_token = str(cfg.notion.get("token_path", "~/keyfiles/notion_token.txt"))
    if not default_cfg_path.exists():
        return NotionTarget(
            source="none",
            config_path=str(default_cfg_path),
            database_id="",
            token_path=token_override or global_token,
            error="",
        )
    try:
        parsed = parse_notion_logger_file(default_cfg_path, require_database_id=True)
    except ValueError as exc:
        return NotionTarget(
            source="error",
            config_path=str(default_cfg_path),
            database_id="",
            token_path=token_override or global_token,
            error=str(exc),
        )

    eff_token = token_override or parsed.token_path or global_token
    if not parsed.enabled:
        return NotionTarget(
            source="none",
            config_path=str(default_cfg_path),
            database_id=parsed.database_id,
            token_path=eff_token,
            error="",
        )
    return NotionTarget(
        source="default",
        config_path=str(default_cfg_path),
        database_id=parsed.database_id,
        token_path=eff_token,
        error="",
    )


def resolve_target(
    cwd: str | Path,
    cfg: HubConfig,
    paths: HubPaths,
    *,
    home_dir: Path | None = None,
) -> TargetResolution:
    """Resolve allowlist + project_root + Notion target according to Option 2 + Fail-Closed rules."""
    project_root, repo_cfg_path = find_project_root_and_repo_config(cwd, paths, home_dir=home_dir)
    global_token = str(cfg.notion.get("token_path", "~/keyfiles/notion_token.txt"))
    default_proj_name = project_root.name or str(project_root)

    if repo_cfg_path is not None:
        try:
            parsed = parse_notion_logger_file(repo_cfg_path, require_database_id=False)
        except ValueError as exc:
            # Fail-closed: NEVER fall back to default DB when repo config is broken!
            return TargetResolution(
                allowed=True,
                project_root=str(project_root),
                project_name=default_proj_name,
                notion_target=NotionTarget(
                    source="error",
                    config_path=str(repo_cfg_path),
                    database_id="",
                    token_path=global_token,
                    error=str(exc),
                ),
            )

        proj_name = parsed.project_name or default_proj_name
        eff_token = parsed.token_path or global_token
        if not parsed.enabled:
            return TargetResolution(
                allowed=True,
                project_root=str(project_root),
                project_name=proj_name,
                notion_target=NotionTarget(
                    source="none",
                    config_path=str(repo_cfg_path),
                    database_id=parsed.database_id,
                    token_path=eff_token,
                    error="",
                ),
            )
        if parsed.database_id:
            return TargetResolution(
                allowed=True,
                project_root=str(project_root),
                project_name=proj_name,
                notion_target=NotionTarget(
                    source="repo",
                    config_path=str(repo_cfg_path),
                    database_id=parsed.database_id,
                    token_path=eff_token,
                    error="",
                ),
            )
        # database_id intentionally omitted -> fall back to default DB config
        target = _resolve_default_notion(cfg, paths, token_override=parsed.token_path)
        return TargetResolution(
            allowed=True,
            project_root=str(project_root),
            project_name=proj_name,
            notion_target=target,
        )

    # No repo .notion-logger.json found -> Option 2 path allowlist check
    if not match_allowlist(cwd, cfg.default_db_allowlist):
        return TargetResolution(
            allowed=False,
            project_root=str(project_root),
            project_name=default_proj_name,
            notion_target=NotionTarget(source="none"),
        )

    target = _resolve_default_notion(cfg, paths)
    return TargetResolution(
        allowed=True,
        project_root=str(project_root),
        project_name=default_proj_name,
        notion_target=target,
    )
