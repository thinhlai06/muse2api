"""Deterministic release archive builder for muse2api-app.zip + SHA-256 manifest."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import zipfile

ARCHIVE_NAME = "muse2api-app.zip"
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)

_ROOT_STATIC_FILES = (
    "admin.html",
    "version.json",
    "requirements.txt",
    "LICENSE",
    "README.md",
)
_EXTRA_FILES = (
    "tools/muse2api_cookie_importer.user.js",
)
_RECURSIVE_DIRS = (
    "web",
    "extension",
)
_REQUIRED_CORE_FILES = (
    "app.py",
    "engine.py",
    "config.py",
    "proxy.py",
    "store.py",
    "admin.html",
    "version.json",
    "requirements.txt",
    "LICENSE",
    "README.md",
    "tools/muse2api_cookie_importer.user.js",
)
_FORBIDDEN_PARTS = frozenset({".env", "data", "venv", ".git", "__pycache__"})
_FORBIDDEN_BASENAMES = frozenset({".env", "accounts.json", "tasks.json"})


def _validate_arcname(arcname: str) -> None:
    if not arcname or "\\" in arcname or arcname.startswith("/"):
        raise ValueError(f"Invalid archive entry path: {arcname!r}")
    parts = arcname.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe archive entry path: {arcname!r}")
    if any(p in _FORBIDDEN_PARTS for p in parts):
        raise ValueError(f"Forbidden path component in release archive: {arcname!r}")
    base = parts[-1]
    if base in _FORBIDDEN_BASENAMES or base.startswith(".env.") or base.endswith((".pyc", ".pyo")):
        raise ValueError(f"Forbidden file in release archive: {arcname!r}")


def _collect_runtime_files(repo_root: Path) -> list[tuple[str, Path]]:
    entries: dict[str, Path] = {}

    for py_file in sorted(repo_root.glob("*.py"), key=lambda p: p.name):
        if py_file.is_file():
            entries[py_file.name] = py_file

    for rel in (*_ROOT_STATIC_FILES, *_EXTRA_FILES):
        src = repo_root / rel
        if src.is_file():
            entries[rel] = src

    for dirname in _RECURSIVE_DIRS:
        base_dir = repo_root / dirname
        if not base_dir.is_dir():
            raise FileNotFoundError(f"Missing required runtime directory: {base_dir}")
        for item in sorted(base_dir.rglob("*"), key=lambda p: p.relative_to(repo_root).as_posix()):
            if item.is_file():
                arcname = item.relative_to(repo_root).as_posix()
                entries[arcname] = item

    for required in _REQUIRED_CORE_FILES:
        if required not in entries:
            raise FileNotFoundError(f"Missing required runtime file: {repo_root / required}")

    ordered = sorted(entries.items(), key=lambda kv: kv[0])
    for arcname, _ in ordered:
        _validate_arcname(arcname)
    return ordered


def build_release_zip(repo_root: Path, out_dir: Path) -> tuple[Path, Path]:
    repo_root = Path(repo_root).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    entries = _collect_runtime_files(repo_root)
    zip_path = out_dir / ARCHIVE_NAME
    sha_path = out_dir / f"{ARCHIVE_NAME}.sha256"

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname, src_path in entries:
            info = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, src_path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

    with zipfile.ZipFile(zip_path, mode="r") as verify_zf:
        for name in verify_zf.namelist():
            _validate_arcname(name)

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
    with open(sha_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{digest}  {ARCHIVE_NAME}\n")

    return zip_path, sha_path


def main() -> int:
    default_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Build deterministic muse2api-app.zip release archive.")
    parser.add_argument("--repo-root", type=Path, default=default_root)
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()
    repo_root = args.repo_root.resolve()
    out_dir = (args.out_dir or (repo_root / "dist")).resolve()
    zip_path, sha_path = build_release_zip(repo_root, out_dir)
    print(f"Built {zip_path} ({zip_path.stat().st_size} bytes)")
    print(sha_path.read_text(encoding="utf-8").strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
