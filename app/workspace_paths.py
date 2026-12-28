"""Resolve stored references inside the active workspace, including after relocation."""

from __future__ import annotations

import stat
from pathlib import Path

from . import config, tenancy


def unlinked(path: Path, *, root: Path | None = None) -> bool:
    """Check every component below the configured data root, including dangling links."""
    current = root or config.DATA_DIR
    if current.is_symlink() or not path.is_relative_to(current):
        return False
    for part in path.relative_to(current).parts:
        current /= part
        if part.startswith(".") or current.is_symlink():
            return False
    return True


def ensure_directory(path: Path) -> None:
    if not unlinked(path):
        raise ValueError("Invalid workspace directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def regular(path: Path, *, missing_ok: bool = False, root: Path | None = None) -> bool:
    try:
        if not unlinked(path, root=root):
            return False
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except FileNotFoundError:
        return missing_ok
    except (OSError, ValueError):
        return False


def profile_reference(raw: str, owner: str, folder: str) -> str | None:
    """Map old absolute paths by layout only. Never open the old location."""
    if not isinstance(raw, str) or "\\" in raw or "\0" in raw:
        return None
    if not isinstance(owner, str) or not owner or owner.startswith(".") or any(c in owner for c in "/\\\0"):
        return None
    ref = Path(raw)
    if ".." in ref.parts or ref.as_posix() != raw or ref.name.startswith("."):
        return None
    pattern = {"history": "*.md", "drafts": "consolidation-*.json"}.get(folder)
    if not pattern or not ref.match(pattern):
        return None
    relative = Path("profile", folder, ref.name)
    if ref.is_absolute():
        layout = relative if owner == tenancy.LEGACY_ID else Path("users", owner) / relative
        if ref.parts[-len(layout.parts):] != layout.parts:
            return None
        # A member's absolute path also ends in profile/history/<name>.
        if owner == tenancy.LEGACY_ID and ref.parts[-5:-4] == ("users",):
            return None
    elif ref != relative:
        return None
    return relative.as_posix()


def profile_file(raw: str, folder: str) -> Path | None:
    relative = profile_reference(raw, tenancy.user_id(), folder)
    if relative is None:
        return None
    path = config.profile_dir().parent / relative
    return path if regular(path) else None


def document_file(raw: str | None, fmt: str, *, missing_ok: bool = False) -> Path | None:
    if not isinstance(raw, str) or "\\" in raw:
        return None
    ref = Path(raw)
    if ref.is_absolute() or ref.as_posix() != raw or ref.suffix.lower() != "." + fmt:
        return None
    path = config.DATA_DIR / ref
    if not path.is_relative_to(config.jobs_dir()) or not regular(path, missing_ok=missing_ok):
        return None
    return path
