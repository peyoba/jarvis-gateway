"""Read-only folder navigation for the local recording-settings console."""
from __future__ import annotations

import heapq
import os
import sys
from pathlib import Path

DIRECTORY_LIMIT = 200


class DirectoryBrowseError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _safe_text(value: str) -> bool:
    return not any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)


def _roots(configured: list[tuple[str, str]]) -> dict[Path, str]:
    roots = {Path.home().resolve(): "用户目录"}
    volumes = Path("/Volumes")
    if sys.platform == "darwin" and volumes.is_dir() and not volumes.is_symlink():
        roots[volumes] = "外接磁盘"
    for label, value in configured:
        path = Path(value)
        try:
            if path.is_absolute() and path != path.parent and path.resolve(strict=True) == path and path.is_dir():
                roots.setdefault(path, label)
        except (OSError, RuntimeError):
            continue
    return {path: label for path, label in roots.items() if path != path.parent}


def _subdirectories(path: Path) -> list[str]:
    with os.scandir(path) as entries:
        names = (entry.name for entry in entries
                 if not entry.name.startswith(".") and _safe_text(entry.name) and entry.is_dir(follow_symlinks=False))
        return heapq.nsmallest(DIRECTORY_LIMIT + 1, names, key=lambda name: (name.casefold(), name))


def browse_directory(value: str, configured: list[tuple[str, str]]) -> dict:
    roots = _roots(configured)
    if not roots:
        raise DirectoryBrowseError(404, "没有可浏览的文件夹，请手动填写路径。")
    path = Path(value) if value else next(iter(roots))
    if len(value) > 4096 or not path.is_absolute() or ".." in path.parts or not _safe_text(value):
        raise DirectoryBrowseError(400, "请输入有效的绝对目录。")
    if not any(path.is_relative_to(root) for root in roots):
        raise DirectoryBrowseError(404, "该目录不在可浏览范围内，可手动填写路径。")
    try:
        if path.resolve(strict=True) != path or not path.is_dir():
            raise DirectoryBrowseError(404, "该目录不存在或是快捷链接，不能浏览。")
        names = _subdirectories(path)
    except (FileNotFoundError, NotADirectoryError, RuntimeError) as exc:
        raise DirectoryBrowseError(404, "该目录不存在或是快捷链接，不能浏览。") from exc
    except OSError as exc:
        raise DirectoryBrowseError(403, "无法读取该目录，请检查权限或手动填写路径。") from exc
    parent = path.parent
    return {
        "path": str(path),
        "parent": str(parent) if any(parent.is_relative_to(root) for root in roots) else None,
        "roots": [{"label": label, "path": str(root)} for root, label in roots.items()],
        "directories": [{"name": name, "path": str(path / name)} for name in names[:DIRECTORY_LIMIT]],
        "truncated": len(names) > DIRECTORY_LIMIT,
    }
