#!/usr/bin/env python3
"""Validate orca-plugin.json, package flat release ZIP, and verify SHA256SUMS.txt.

Shares strict SemVer 2.0.0 parsing with scripts/update_orca_catalog.py and reads
publisher, plugin ID, version, and asset paths directly from orca-plugin.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
import zipfile

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from update_orca_catalog import normalize_release_tag, parse_semver  # noqa: E402

REQUIRED_MANIFEST_STRINGS = (
    "id",
    "publisher",
    "name",
    "version",
    "icon",
    "license",
    "main",
    "execution",
)

REQUIRED_VOICE_MODULES = (
    "voice/speak_response.py",
    "voice/voice.py",
    "voice/voice_sample.py",
    "voice/voice_runtime.py",
    "voice/voice_transcripts.py",
    "voice/voice_playback.py",
)

FORBIDDEN_SEGMENTS = frozenset(
    {
        ".git",
        ".github",
        ".claude",
        ".agents",
        ".codegraph",
        ".orca",
        ".scratch",
        ".factory",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        "__pycache__",
        "dist",
        "scripts",
        "types",
    }
)

FORBIDDEN_NAMES = frozenset(
    {
        "orca-catalog.json",
        "AGENTS.md",
        "CLAUDE.md",
        ".gitattributes",
        ".gitignore",
        "pyproject.toml",
        "tsconfig.json",
        "tsconfig.ci.json",
        ".voice-state",
        ".voice-state.tmp",
        ".voice-last-hash",
        ".voice-play.pid",
        ".voice-worker.pid",
        ".voice-last-error.log",
        ".voice.lock",
        "__init__.py",
    }
)


def validate_manifest(
    repo_root: Path,
    *,
    ref_type: str = "",
    ref_name: str = "",
) -> dict[str, object]:
    """Validate orca-plugin.json fields, referenced files, and strict SemVer / tag match."""
    manifest_path = repo_root / "orca-plugin.json"
    if not manifest_path.is_file():
        raise ValueError(f"Missing orca-plugin.json at {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("orca-plugin.json must contain a JSON object")

    for field in REQUIRED_MANIFEST_STRINGS:
        val = manifest.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Missing or invalid required orca-plugin.json field: {field}")

    cover = manifest.get("cover")
    if (
        not isinstance(cover, dict)
        or not isinstance(cover.get("path"), str)
        or not cover["path"].strip()
    ):
        raise ValueError("orca-plugin.json 'cover' must be an object with a non-empty 'path'")

    for rel in (str(manifest["icon"]), str(cover["path"]), str(manifest["main"])):
        if not (repo_root / rel).is_file():
            raise ValueError(f"Manifest references missing file: {rel}")

    version = str(manifest["version"]).strip()
    if version.startswith("v") or version.startswith("refs/tags/"):
        raise ValueError(f"Manifest version must not include a 'v' prefix: {version!r}")
    parse_semver(version)

    if ref_type == "tag":
        tag = normalize_release_tag(ref_name)
        tag_version = tag[1:]
        if tag_version != version:
            raise ValueError(
                f"Tag '{tag}' (version '{tag_version}') does not match "
                f"orca-plugin.json version '{version}'"
            )

    publisher = str(manifest["publisher"]).strip()
    plugin_id = str(manifest["id"]).strip()
    zip_name = f"Nem-Orca-Voice-Plugin-v{version}.zip"

    return {
        "manifest": manifest,
        "publisher": publisher,
        "id": plugin_id,
        "plugin_key": f"{publisher}.{plugin_id}",
        "version": version,
        "zip_name": zip_name,
        "zip_path": f"dist/{zip_name}",
    }


def collect_release_files(repo_root: Path, manifest: dict[str, object]) -> list[Path]:
    """Collect public/runtime files preserving flat voice/*.py packaging."""
    files: list[Path] = [
        repo_root / "orca-plugin.json",
        repo_root / "README.md",
        repo_root / "CHANGELOG.md",
        repo_root / "LICENSE",
    ]

    images_dir = repo_root / "images"
    if images_dir.is_dir():
        for img in sorted(images_dir.iterdir()):
            if img.is_file() and not img.name.startswith("."):
                files.append(img)

    src_dir = repo_root / "src"
    if src_dir.is_dir():
        for src in sorted(src_dir.rglob("*.ts")):
            if src.is_file() and not src.name.endswith(".test.ts") and not src.name.startswith("."):
                files.append(src)

    voice_dir = repo_root / "voice"
    if voice_dir.is_dir():
        for py in sorted(voice_dir.iterdir()):
            if (
                py.is_file()
                and py.suffix == ".py"
                and not py.name.startswith(".")
                and not py.name.startswith("test_")
                and not py.name.endswith("_test.py")
                and py.name != "__init__.py"
            ):
                files.append(py)

    # Ensure manifest-referenced assets are included even if outside default globs.
    cover = manifest.get("cover")
    cover_path = cover["path"] if isinstance(cover, dict) else ""
    for rel in (str(manifest["icon"]), str(cover_path), str(manifest["main"])):
        candidate = repo_root / rel
        if candidate not in files:
            files.append(candidate)

    missing = [str(p.relative_to(repo_root)) for p in files if not p.is_file()]
    if missing:
        raise ValueError(f"Missing expected source files: {missing}")

    return sorted(files, key=lambda p: p.relative_to(repo_root).as_posix())


def verify_release_zip(zip_path: Path, manifest: dict[str, object]) -> list[str]:
    """Verify ZIP integrity, flat voice/*.py layout, required files, and zero forbidden leaks."""
    cover = manifest.get("cover")
    cover_path = str(cover["path"]) if isinstance(cover, dict) else "images/cover.png"

    required = {
        "orca-plugin.json",
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        str(manifest["icon"]),
        cover_path,
        str(manifest["main"]),
        *REQUIRED_VOICE_MODULES,
    }

    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"Corrupt ZIP entry: {bad_member}")
        names = sorted(zf.namelist())

    name_set = set(names)
    missing = sorted(required - name_set)
    if missing:
        raise ValueError(f"Release ZIP missing required files: {missing}")

    leaked: list[str] = []
    for name in names:
        parts = PurePosixPath(name).parts
        if (
            any(seg in FORBIDDEN_SEGMENTS for seg in parts)
            or parts[-1] in FORBIDDEN_NAMES
            or parts[-1].endswith(".test.ts")
            or parts[-1].startswith("test_")
            or parts[-1].endswith("_test.py")
            or parts[-1].startswith(".voice-payload-")
        ):
            leaked.append(name)
        # Enforce flat voice/*.py layout (no nested subdirectories under voice/).
        if parts[0] == "voice" and len(parts) != 2:
            leaked.append(name)

    if leaked:
        raise ValueError(f"Release ZIP contains forbidden or non-flat entries: {leaked}")

    return names


def write_and_verify_checksums(zip_path: Path, checksums_path: Path) -> str:
    """Write SHA256SUMS.txt in standard sha256sum format and verify it matches zip_path."""
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    line = f"{digest}  {zip_path.name}\n"
    checksums_path.write_text(line, encoding="utf-8", newline="\n")

    recorded = checksums_path.read_text(encoding="utf-8").strip().split()
    if len(recorded) != 2 or recorded[0] != digest or recorded[1] != zip_path.name:
        raise ValueError(f"Checksum verification failed for {checksums_path}")
    return digest


def build_release_package(
    repo_root: Path,
    output_dir: Path,
    *,
    ref_type: str = "",
    ref_name: str = "",
) -> dict[str, object]:
    """Validate manifest, build release ZIP and SHA256SUMS.txt, and verify both."""
    meta = validate_manifest(repo_root, ref_type=ref_type, ref_name=ref_name)
    manifest = meta["manifest"]
    assert isinstance(manifest, dict)

    files = collect_release_files(repo_root, manifest)
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / str(meta["zip_name"])
    checksums_path = output_dir / "SHA256SUMS.txt"

    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in files:
            arcname = file_path.relative_to(repo_root).as_posix()
            zf.write(file_path, arcname=arcname)

    if zip_path.stat().st_size <= 0:
        raise ValueError(f"Built empty release ZIP: {zip_path}")

    entries = verify_release_zip(zip_path, manifest)
    sha256 = write_and_verify_checksums(zip_path, checksums_path)

    return {
        **meta,
        "zip_file": zip_path,
        "checksums_file": checksums_path,
        "entries": entries,
        "sha256": sha256,
    }


def _write_github_output(output_path: Path, meta: dict[str, object]) -> None:
    lines = [
        f"version={meta['version']}",
        f"publisher={meta['publisher']}",
        f"plugin_id={meta['id']}",
        f"plugin_key={meta['plugin_key']}",
        f"zip_name={meta['zip_name']}",
        f"zip_path={meta['zip_path']}",
    ]
    with output_path.open("a", encoding="utf-8", newline="\n") as out:
        for line in lines:
            out.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate manifest, build flat Nem Voice release ZIP, and verify checksums."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Repository root containing orca-plugin.json (default: cwd).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for release ZIP and SHA256SUMS.txt (default: <repo-root>/dist).",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Only validate manifest and optional tag ref without building a ZIP.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate manifest and build+verify release ZIP in a temp directory without modifying repo.",
    )
    parser.add_argument(
        "--ref-type",
        default=os.environ.get("GITHUB_REF_TYPE", ""),
        help="Git ref type (defaults to GITHUB_REF_TYPE).",
    )
    parser.add_argument(
        "--ref-name",
        default=os.environ.get("GITHUB_REF_NAME", ""),
        help="Git ref name (defaults to GITHUB_REF_NAME).",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None,
        help="Optional GITHUB_OUTPUT file to append validated release metadata.",
    )
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()

    try:
        if args.validate_only:
            meta = validate_manifest(repo_root, ref_type=args.ref_type, ref_name=args.ref_name)
            if args.github_output is not None:
                _write_github_output(args.github_output, meta)
            print(
                f"Validated {meta['plugin_key']} v{meta['version']} -> {meta['zip_path']}"
            )
            return 0

        if args.check:
            with tempfile.TemporaryDirectory() as tmpdir:
                result = build_release_package(
                    repo_root,
                    Path(tmpdir),
                    ref_type=args.ref_type,
                    ref_name=args.ref_name,
                )
                entries = result["entries"]
                assert isinstance(entries, list)
                print(
                    f"Checked {result['plugin_key']} v{result['version']} "
                    f"({len(entries)} entries, sha256={str(result['sha256'])[:12]}...)"
                )
                for entry in entries:
                    print(f"  {entry}")
            return 0

        output_dir = args.output_dir.resolve() if args.output_dir else (repo_root / "dist")
        result = build_release_package(
            repo_root,
            output_dir,
            ref_type=args.ref_type,
            ref_name=args.ref_name,
        )
        if args.github_output is not None:
            _write_github_output(args.github_output, result)
        entries = result["entries"]
        assert isinstance(entries, list)
        print(
            f"Verified release archive: {result['zip_file']} "
            f"({len(entries)} entries, sha256={result['sha256']})"
        )
        for entry in entries:
            print(f"  {entry}")
        return 0
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
