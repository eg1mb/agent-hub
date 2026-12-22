"""OS-isolated primitives: locking, atomic writes, detached spawn, and paths."""

from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping, Sequence


class LockBusyError(RuntimeError):
    """Raised when a non-blocking lock is already held by another process."""


def is_windows() -> bool:
    """Return True on Windows hosts."""
    return os.name == "nt"


def chmod_safe(path: Path, mode: int) -> None:
    """Apply POSIX file/directory mode without failing on Windows."""
    if is_windows():
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_dir(path: Path, mode: int = 0o700) -> Path:
    """Create directory (tolerating existing) and apply POSIX permissions."""
    path.mkdir(parents=True, exist_ok=True)
    chmod_safe(path, mode)
    return path


def normalize_path(raw: str | Path) -> Path:
    """Expand user home and resolve symlinks cleanly for reliable path comparison."""
    text = str(raw)
    if text.startswith("~"):
        text = os.path.expanduser(text)
    p = Path(text)
    try:
        return p.resolve(strict=False)
    except OSError:
        return Path(os.path.abspath(str(p)))


def is_subpath(child: Path, parent: Path) -> bool:
    """Return True if child equals parent or lies strictly inside parent."""
    c_norm = normalize_path(child)
    p_norm = normalize_path(parent)
    try:
        c_norm.relative_to(p_norm)
        return True
    except ValueError:
        return False


def atomic_write_text(path: Path, content: str, *, mode: int = 0o600, dir_mode: int = 0o700) -> None:
    """Atomically write UTF-8 text to path with restrictive POSIX permissions."""
    ensure_dir(path.parent, mode=dir_mode)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            try:
                os.fsync(tmp.fileno())
            except OSError:
                pass
        chmod_safe(Path(tmp_path), mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_json(
    path: Path,
    data: object,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
    indent: int = 2,
) -> None:
    """Serialize JSON (UTF-8, ensure_ascii=False) and write atomically."""
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, payload, mode=mode, dir_mode=dir_mode)


@contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[int]:
    """Acquire an advisory exclusive file lock across processes (POSIX/Windows)."""
    ensure_dir(lock_path.parent, mode=0o700)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    chmod_safe(lock_path, 0o600)
    try:
        if is_windows():
            import msvcrt  # type: ignore[import-not-found]

            # Ensure at least 1 byte exists for msvcrt.locking
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            flag = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fd, flag, 1)
            except OSError as exc:
                raise LockBusyError(f"Lock busy: {lock_path}") from exc
            try:
                yield fd
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise LockBusyError(f"Lock busy: {lock_path}") from exc
                raise
            try:
                yield fd
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(fd)


def spawn_detached(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    log_path: Path | None = None,
    cwd: Path | None = None,
) -> int:
    """Launch a background subprocess detached from the hook session."""
    run_env = dict(os.environ if env is None else env)
    log_file = None
    try:
        if log_path is not None:
            ensure_dir(log_path.parent, mode=0o700)
            log_file = open(log_path, "a", encoding="utf-8")
            chmod_safe(log_path, 0o600)
            out_target = log_file
        else:
            out_target = subprocess.DEVNULL

        kwargs: dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": out_target,
            "stderr": out_target,
            "env": run_env,
            "cwd": str(cwd) if cwd else None,
        }
        if is_windows():
            detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            kwargs["creationflags"] = detached | new_group | no_win
        else:
            kwargs["start_new_session"] = True
            kwargs["close_fds"] = True

        proc = subprocess.Popen(list(cmd), **kwargs)  # type: ignore[arg-type]
        return proc.pid
    finally:
        if log_file is not None:
            log_file.close()


def _python_version_tuple(exe: str) -> tuple[int, int] | None:
    """Return (major, minor) of a python executable, or None on error."""
    try:
        out = subprocess.check_output(
            [exe, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
        major, minor = out.split()[:2]
        return (int(major), int(minor))
    except Exception:
        return None


def find_python311() -> str:
    """Locate an absolute Python 3.11+ interpreter path."""
    if sys.version_info >= (3, 11) and sys.executable:
        return sys.executable
    candidates: list[str] = []
    for name in ("python3.14", "python3.13", "python3.12", "python3.11", "python3"):
        found = find_executable(name)
        if found:
            candidates.append(found)
    if not is_windows():
        candidates.extend([
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/opt/homebrew/bin/python3.13",
            "/usr/local/bin/python3.13",
        ])
    seen: set[str] = set()
    for cand in candidates:
        if cand in seen or not os.path.isfile(cand):
            continue
        seen.add(cand)
        ver = _python_version_tuple(cand)
        if ver is not None and ver >= (3, 11):
            return cand
    raise RuntimeError("Python 3.11+ interpreter not found on PATH or standard locations")


def find_executable(name: str) -> str | None:
    """Find executable across PATH plus common user/homebrew/fnm/nvm/volta dirs."""
    hit = shutil.which(name)
    if hit:
        return hit
    home = Path.home()
    extra_dirs = [
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        home / ".volta" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    exts = [".exe", ".cmd", ".bat", ""] if is_windows() else [""]
    for directory in extra_dirs:
        if not directory.is_dir():
            continue
        for ext in exts:
            candidate = directory / f"{name}{ext}"
            if candidate.is_file() and (is_windows() or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def format_hook_command(parts: Sequence[str]) -> str:
    """Format a shell-free hook command cleanly for sh (POSIX) or cmd (Windows)."""
    if is_windows():
        return subprocess.list2cmdline(list(parts))
    return shlex.join(list(parts))
