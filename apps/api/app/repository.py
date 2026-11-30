from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

IGNORED = frozenset(
    {
        ".git",
        ".next",
        ".agent_worktrees",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "__pycache__",
        ".venv",
        "dist",
        "build",
    }
)


@dataclass(frozen=True)
class RepositoryFile:
    path: str
    size: int
    language: str


def _language(path: Path) -> str:
    return {
        ".py": "python",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".go": "go",
        ".rs": "rust",
        ".java": "java",
        ".md": "markdown",
        ".json": "json",
        ".yml": "yaml",
        ".yaml": "yaml",
    }.get(path.suffix.lower(), "other")


def inspect_repository(root: str, max_files: int = 500) -> list[RepositoryFile]:
    base = Path(root).resolve()
    if not base.is_dir():
        raise ValueError("Repository root does not exist or is not a directory.")
    files: list[RepositoryFile] = []
    for path in base.rglob("*"):
        if any(part in IGNORED for part in path.parts):
            continue
        if path.name.lower().endswith(("-wal", "-shm", "-journal", ".pyc")):
            continue
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue
        files.append(RepositoryFile(str(path.relative_to(base)), size, _language(path)))
        if len(files) >= max_files:
            break
    return sorted(files, key=lambda item: item.path)
