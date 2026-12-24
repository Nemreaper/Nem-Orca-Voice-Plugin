#!/usr/bin/env python3
"""Synchronize orca-catalog.json with a public SemVer Git release tag (vX.Y.Z).

Uses the exact `orca-plugin-tree-v1` SHA-256 hashing algorithm that Orca uses
when validating catalog releases, with zero external dependencies so it runs
cleanly in GitHub Actions without needing the Orca desktop binary.
"""

from __future__ import annotations

import argparse
from functools import total_ordering
import hashlib
import json
import re
import struct
import subprocess
import sys
from pathlib import Path

SCHEMA_URL = (
    "https://raw.githubusercontent.com/stablyai/orca/main/"
    "docs/schemas/plugins/orca-catalog.v2.schema.json"
)
CATALOG_PATH = Path("orca-catalog.json")
CATALOG_VERSION = 2
CATALOG_NAME = "Nemreaper Orca Plugins"
CATALOG_OWNER = "Nemreaper"
PLUGIN_KEY = "nemreaper.nem-voice"
REPO_URL = "https://github.com/Nemreaper/Nem-Orca-Voice-Plugin.git"
REPO_REF = "main"
CATEGORIES = ["productivity", "audio"]
MAX_RELEASES = 32
TAG_RE = re.compile(
    r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(-(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(\.(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)
SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?$"
)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@total_ordering
class SemVer:
    """SemVer 2.0.0 version supporting strict precedence comparison."""

    def __init__(
        self,
        major: int,
        minor: int,
        patch: int,
        prerelease: tuple[str, ...] = (),
    ) -> None:
        self.major = major
        self.minor = minor
        self.patch = patch
        self.prerelease = prerelease

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return (
            self.major == other.major
            and self.minor == other.minor
            and self.patch == other.patch
            and self.prerelease == other.prerelease
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        core_self = (self.major, self.minor, self.patch)
        core_other = (other.major, other.minor, other.patch)
        if core_self != core_other:
            return core_self < core_other
        if not self.prerelease and not other.prerelease:
            return False
        # Normal release has higher precedence than a pre-release of the same core version.
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        for a, b in zip(self.prerelease, other.prerelease):
            if a == b:
                continue
            a_num = a.isdigit()
            b_num = b.isdigit()
            if a_num and b_num:
                return int(a) < int(b)
            if a_num != b_num:
                # Numeric identifiers always have lower precedence than non-numeric identifiers.
                return a_num
            return a < b
        return len(self.prerelease) < len(other.prerelease)


def parse_semver(version_or_tag: str) -> SemVer:
    raw = version_or_tag.strip()
    if raw.startswith("refs/tags/"):
        raw = raw.removeprefix("refs/tags/")
    if raw.startswith("v"):
        raw = raw[1:]
    match = SEMVER_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Invalid SemVer 2.0.0 version: {version_or_tag!r}")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw else ()
    return SemVer(major, minor, patch, prerelease)


def is_prerelease(version_or_tag: str) -> bool:
    return parse_semver(version_or_tag).is_prerelease

CONTRIBUTION_KINDS = (
    "themes",
    "terminalThemes",
    "iconThemes",
    "grammars",
    "translations",
    "commands",
    "keybindings",
    "statusBarItems",
    "panels",
    "editors",
)


def git(*args: str, text: bool = True) -> str | bytes:
    proc = subprocess.run(
        ["git", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return proc.stdout.decode("utf-8") if text else proc.stdout


def normalize_release_tag(ref: str) -> str:
    tag = ref.strip()
    if tag.startswith("refs/tags/"):
        tag = tag.removeprefix("refs/tags/")
    if not TAG_RE.fullmatch(tag):
        raise ValueError(
            f"Catalog entries may only be created from a release tag 'vX.Y.Z', got {ref!r}"
        )
    return tag


def commit_exists(commit: str) -> bool:
    if not HEX40_RE.fullmatch(commit):
        return False
    proc = subprocess.run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def resolve_commit(ref: str) -> tuple[str, str]:
    tag = normalize_release_tag(ref)
    try:
        commit = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Release tag {tag!r} does not exist in this repository") from exc
    if not HEX40_RE.fullmatch(commit):
        raise ValueError(f"Expected 40-char SHA-1 commit for tag {tag!r}, got {commit!r}")
    return tag, commit


def compute_content_hash(commit: str) -> str:
    """Compute Orca's `orca-plugin-tree-v1` SHA-256 content hash for a commit."""
    raw = git("ls-tree", "-r", "-z", commit, text=False)
    tree: dict[str, object] = {}
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta, path_bytes = entry.split(b"\t", 1)
        _mode, obj_type, oid = meta.decode("ascii").split(" ")
        if obj_type != "blob":
            continue
        rel_path = path_bytes.decode("utf-8")
        parts = rel_path.split("/")
        node = tree
        for part in parts[:-1]:
            node = node.setdefault(part, {})  # type: ignore[assignment]
        node[parts[-1]] = oid

    files: list[tuple[str, str]] = []

    def walk(node: dict[str, object], prefix: str) -> None:
        for name in sorted(node.keys()):
            val = node[name]
            rel = f"{prefix}/{name}" if prefix else name
            if isinstance(val, dict):
                walk(val, rel)
            else:
                files.append((rel, val))  # type: ignore[arg-type]

    walk(tree, "")

    digest = hashlib.sha256()
    digest.update(b"orca-plugin-tree-v1\x00")
    for rel, oid in files:
        rel_bytes = rel.encode("utf-8")
        blob = git("cat-file", "blob", oid, text=False)
        digest.update(struct.pack(">Q", len(rel_bytes)))
        digest.update(rel_bytes)
        digest.update(struct.pack(">Q", len(blob)))
        digest.update(blob)
    return digest.hexdigest()


def png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Only PNG images are supported for dimension extraction")
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def image_entry(commit: str, path: str, alt: str) -> dict[str, object]:
    data = git("show", f"{commit}:{path}", text=False)
    width, height = png_dimensions(data)
    return {
        "path": path,
        "alt": alt,
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": width,
        "height": height,
    }


def build_contributes(manifest: dict[str, object]) -> list[dict[str, str]]:
    contributes = manifest.get("contributes") or {}
    summary: list[dict[str, str]] = []
    if not isinstance(contributes, dict):
        return summary
    for kind in CONTRIBUTION_KINDS:
        items = contributes.get(kind)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if kind == "keybindings":
                key = item.get("key")
                cmd = item.get("command")
                if isinstance(key, str) and key:
                    row: dict[str, str] = {"kind": kind, "name": key}
                    if isinstance(cmd, str) and cmd:
                        row["detail"] = cmd
                    summary.append(row)
                continue
            name = (
                item.get("title")
                or item.get("text")
                or item.get("name")
                or item.get("label")
                or item.get("id")
            )
            if isinstance(name, str) and name:
                summary.append({"kind": kind, "name": name})
    return summary


def build_images(commit: str, manifest: dict[str, object]) -> dict[str, object] | None:
    images: dict[str, object] = {}
    plugin_name = str(manifest.get("name", ""))

    icon = manifest.get("icon")
    if isinstance(icon, str) and icon:
        images["icon"] = image_entry(commit, icon, plugin_name)
    elif isinstance(icon, dict) and isinstance(icon.get("path"), str):
        images["icon"] = image_entry(
            commit, icon["path"], str(icon.get("alt") or plugin_name)
        )

    cover = manifest.get("cover")
    if isinstance(cover, str) and cover:
        images["cover"] = image_entry(commit, cover, plugin_name)
    elif isinstance(cover, dict) and isinstance(cover.get("path"), str):
        images["cover"] = image_entry(
            commit, cover["path"], str(cover.get("alt") or plugin_name)
        )

    return images or None


def build_release_entry(commit: str) -> tuple[dict[str, object], dict[str, object]]:
    manifest = json.loads(git("show", f"{commit}:orca-plugin.json"))
    if manifest.get("manifestVersion") != 2:
        raise ValueError("Catalog releases require manifestVersion 2")

    engines = manifest.get("engines") or {}
    orca_range = str(engines.get("orca", ""))
    if not orca_range.startswith(">="):
        raise ValueError(f"Expected engines.orca to start with '>=': {orca_range!r}")
    minimum_orca = orca_range.removeprefix(">=")

    entry: dict[str, object] = {
        "version": manifest["version"],
        "commit": commit,
        "contentHash": compute_content_hash(commit),
        "execution": manifest["execution"],
        "minimumOrca": minimum_orca,
        "name": manifest["name"],
        "contributes": build_contributes(manifest),
    }

    capabilities = manifest.get("capabilities") or []
    if capabilities:
        cap_kinds = list(
            dict.fromkeys(
                c["kind"] if isinstance(c, dict) else str(c) for c in capabilities
            )
        )
        entry["capabilities"] = cap_kinds

    images = build_images(commit, manifest)
    if images:
        entry["images"] = images

    return manifest, entry


def is_valid_existing_release(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    version = entry.get("version")
    commit = entry.get("commit")
    content_hash = entry.get("contentHash")
    if not isinstance(version, str) or not version.strip():
        return False
    try:
        parsed = parse_semver(version)
    except ValueError:
        return False
    if parsed.is_prerelease:
        return False
    if not isinstance(commit, str) or not commit_exists(commit):
        return False
    if not isinstance(content_hash, str) or not HEX64_RE.fullmatch(content_hash):
        return False
    return True


def load_existing_releases(catalog_path: Path) -> list[dict[str, object]]:
    if not catalog_path.exists():
        return []
    raw_text = catalog_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    data = json.loads(raw_text)
    for plugin in data.get("plugins", []):
        if plugin.get("id") == PLUGIN_KEY and isinstance(plugin.get("releases"), list):
            return [r for r in plugin["releases"] if is_valid_existing_release(r)]
    return []


def validate_catalog(catalog: dict[str, object], expected_ref: str | None = None) -> None:
    if catalog.get("catalogVersion") != CATALOG_VERSION:
        raise ValueError(f"Invalid catalogVersion: {catalog.get('catalogVersion')!r}")
    plugins = catalog.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise ValueError("Catalog must contain at least one plugin entry")
    plugin = next((p for p in plugins if isinstance(p, dict) and p.get("id") == PLUGIN_KEY), None)
    if plugin is None:
        raise ValueError(f"Catalog missing plugin {PLUGIN_KEY!r}")
    releases = plugin.get("releases")
    if not isinstance(releases, list) or not releases:
        raise ValueError("Catalog plugin must contain at least one release row")

    seen_versions: set[str] = set()
    parsed_versions: list[SemVer] = []
    for row in releases:
        if not is_valid_existing_release(row):
            raise ValueError(f"Invalid or unreachable release row in catalog: {row!r}")
        version = str(row["version"])
        if version in seen_versions:
            raise ValueError(f"Duplicate release version in catalog: {version!r}")
        seen_versions.add(version)
        parsed_versions.append(parse_semver(version))

    if parsed_versions != sorted(parsed_versions, reverse=True):
        raise ValueError(
            "Catalog releases are not sorted in descending SemVer precedence order: "
            f"{[str(r['version']) for r in releases]!r}"
        )

    if expected_ref is not None:
        tag, commit = resolve_commit(expected_ref)
        if is_prerelease(tag):
            raise ValueError(f"Prerelease tag {tag!r} is excluded from the main catalog")
        expected_version = tag[1:]
        matched = next(
            (
                row
                for row in releases
                if row.get("version") == expected_version and row.get("commit") == commit
            ),
            None,
        )
        if matched is None:
            raise ValueError(
                f"Catalog does not contain expected release {expected_version} @ {commit}"
            )


def update_catalog(ref: str, catalog_path: Path) -> dict[str, object]:
    tag, commit = resolve_commit(ref)
    if is_prerelease(tag):
        raise ValueError(f"Prerelease tag {tag!r} is excluded from the main catalog")
    manifest, new_entry = build_release_entry(commit)
    expected_version = tag[1:]
    if manifest.get("version") != expected_version:
        raise ValueError(
            f"Tag {tag!r} (version {expected_version!r}) does not match "
            f"orca-plugin.json version {manifest.get('version')!r} at {commit[:12]}"
        )

    existing = [
        r
        for r in load_existing_releases(catalog_path)
        if r.get("version") != new_entry["version"]
    ]
    releases = sorted(
        [new_entry, *existing],
        key=lambda r: parse_semver(str(r["version"])),
        reverse=True,
    )[:MAX_RELEASES]

    description = manifest["description"]
    newest_commit = str(releases[0]["commit"])
    if newest_commit != commit:
        try:
            newest_manifest = json.loads(git("show", f"{newest_commit}:orca-plugin.json"))
            if isinstance(newest_manifest.get("description"), str) and newest_manifest["description"]:
                description = newest_manifest["description"]
        except Exception:
            pass

    catalog: dict[str, object] = {
        "$schema": SCHEMA_URL,
        "catalogVersion": CATALOG_VERSION,
        "name": CATALOG_NAME,
        "owner": CATALOG_OWNER,
        "plugins": [
            {
                "id": PLUGIN_KEY,
                "source": {
                    "kind": "git",
                    "url": REPO_URL,
                    "ref": REPO_REF,
                },
                "description": description,
                "categories": CATEGORIES,
                "releases": releases,
            }
        ],
    }
    validate_catalog(catalog, expected_ref=tag)
    return catalog


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate, update, or validate orca-catalog.json for a public Git release tag."
    )
    parser.add_argument(
        "--ref",
        help="Public SemVer Git tag to publish in orca-catalog.json (e.g. v1.1.3).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=CATALOG_PATH,
        help="Path to orca-catalog.json (default: orca-catalog.json).",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate an existing orca-catalog.json without modifying it.",
    )
    args = parser.parse_args()

    if args.validate_only:
        if not args.output.exists():
            raise SystemExit(f"Catalog file not found: {args.output}")
        catalog = json.loads(args.output.read_text(encoding="utf-8"))
        validate_catalog(catalog, expected_ref=args.ref)
        count = len(catalog["plugins"][0]["releases"])
        print(f"Validated {args.output} ({count} release row(s))")
        return 0

    if not args.ref:
        parser.error("--ref is required unless --validate-only is specified")

    catalog = update_catalog(args.ref, args.output)
    rendered = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
    args.output.write_text(rendered, encoding="utf-8", newline="\n")
    expected_version = normalize_release_tag(args.ref)[1:]
    releases = catalog["plugins"][0]["releases"]  # type: ignore[index]
    release = next((r for r in releases if r["version"] == expected_version), releases[0])
    print(
        f"Updated {args.output} for {PLUGIN_KEY} "
        f"v{release['version']} ({release['commit'][:12]})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
