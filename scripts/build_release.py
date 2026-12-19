"""Validate a checkout and build a clean AstrBot installation archive locally."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 16 * 1024 * 1024
STATIC_SUFFIXES = {".html", ".js", ".css", ".json", ".svg", ".png", ".jpg", ".jpeg", ".webp"}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".yaml", ".yml", ".json", ".html", ".js", ".css", ".svg"}
EXCLUDED_PARTS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "audio_tmp",
    "visual_tmp",
    "node_modules",
    "dist",
}


def validate() -> dict:
    metadata = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise ValueError("metadata.yaml must be a mapping")
    for key in ("name", "desc", "version", "author", "repo"):
        value = metadata.get(key)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError(f"metadata.{key} must be a nonempty trimmed string")
    if not re.fullmatch(r"astrbot_plugin_[a-zA-Z0-9_]+", metadata["name"]):
        raise ValueError("Invalid AstrBot plugin identifier")
    if "/" in metadata["author"] or any(
        ord(char) < 32 or ord(char) == 127 for char in metadata["author"]
    ):
        raise ValueError("Invalid plugin author namespace")
    if not re.fullmatch(
        r"https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+(?:\.git)?", metadata["repo"]
    ):
        raise ValueError("metadata.repo must point to a public GitHub plugin repository")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", metadata["version"]):
        raise ValueError("metadata.version must use semantic versioning")
    main = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    constants = {
        target.id: node.value.value
        for node in main.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    if (
        constants.get("VERSION") != metadata["version"]
        or constants.get("PLUGIN") != metadata["name"]
    ):
        raise ValueError("main.py VERSION and PLUGIN must match metadata.version and metadata.name")
    for path in ROOT.rglob("*.py"):
        if not EXCLUDED_PARTS.intersection(path.relative_to(ROOT).parts):
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path.relative_to(ROOT)))
    for path in (ROOT / ".astrbot-plugin").rglob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))
    for name in (
        "__init__.py",
        "main.py",
        "usage.py",
        "sources.py",
        "host_compat.py",
        "feeds.py",
        "memory.py",
        "journal.py",
        "taste.py",
        "recall.py",
        "interaction.py",
        "agent_tools.py",
        "library_service.py",
        "native_video.py",
        "adaptive.py",
        "sheets.py",
        "metadata.yaml",
        "requirements.txt",
        "README.md",
        "LICENSE",
        "NOTICE.md",
        "THIRD_PARTY_LICENSES.md",
        "views/settings/index.html",
        "views/settings/app.js",
        "views/settings/digests.js",
        "views/settings/studio.js",
        "views/settings/sources.js",
        "views/settings/style.css",
        "views/settings/cinema.css",
        "views/settings/studio.css",
        "views/settings/sources.css",
        "views/settings/explore.js",
        "views/settings/explore.css",
    ):
        if not (ROOT / name).is_file():
            raise ValueError(f"Missing required release file: {name}")
    return metadata


def package_files() -> list[Path]:
    """Include runtime source and authored docs, excluding developer and account data."""
    result = []
    for path in sorted(ROOT.rglob("*")):
        relative = path.relative_to(ROOT)
        if EXCLUDED_PARTS.intersection(relative.parts):
            continue
        if path.name == "credential.json" or path.name.startswith(".env"):
            continue
        if path.is_symlink():
            raise ValueError(f"Symlinks are not supported in the release: {relative}")
        if not path.is_file():
            continue
        root_file = len(relative.parts) == 1 and (
            path.suffix in {".py", ".md"}
            or path.name in {"LICENSE", "metadata.yaml", "requirements.txt"}
        )
        static_file = (
            relative.parts[0] in {"views", ".astrbot-plugin"} and path.suffix in STATIC_SUFFIXES
        )
        documentation = relative.parts[0] == "docs" and path.suffix in STATIC_SUFFIXES | {".md"}
        if root_file or static_file or documentation:
            result.append(path)
    return result


def main() -> None:
    metadata = validate()
    data = io.BytesIO()
    files = package_files()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            name = (Path(metadata["name"]) / path.relative_to(ROOT)).as_posix()
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            content = path.read_bytes()
            if path.suffix in TEXT_SUFFIXES or path.name == "LICENSE":
                content = content.replace(b"\r\n", b"\n")
            archive.writestr(entry, content, compresslevel=9)
    raw = data.getvalue()
    if len(raw) > LIMIT:
        raise ValueError("Plugin ZIP exceeds the AstrBot market 16 MiB limit")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.testzip() is not None:
            raise ValueError("Release ZIP CRC check failed")
        if f"{metadata['name']}/metadata.yaml" not in archive.namelist():
            raise ValueError("Release ZIP has no root metadata.yaml")
    destination = ROOT / "dist"
    destination.mkdir(exist_ok=True)
    archive_path = destination / f"{metadata['name']}-{metadata['version']}.zip"
    archive_path.write_bytes(raw)
    checksum = hashlib.sha256(raw).hexdigest()
    (destination / "SHA256SUMS.txt").write_text(
        f"{checksum}  {archive_path.name}\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "version": metadata["version"],
                "files": len(files),
                "bytes": len(raw),
                "archive": str(archive_path.relative_to(ROOT)),
                "sha256": checksum,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
