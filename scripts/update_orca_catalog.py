#!/usr/bin/env python3
"""Synchronize orca-catalog.json with a public SemVer Git release tag (vX.Y.Z).

Uses the exact `orca-plugin-tree-v1` SHA-256 hashing algorithm that Orca uses
when validating catalog releases, with zero external dependencies so it runs
cleanly in GitHub Actions without needing the Orca desktop binary.
"""

from __future__ import annotations

import argparse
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
DEFAULT_CATEGORIES: list[str] = ["productivity", "audio"]
CATEGORIES = DEFAULT_CATEGORIES
ALLOW_PRERELEASES = False

# BEGIN ORCA_CATALOG_CORE
import hashlib
import json
import os
import re
import struct
import subprocess
from collections.abc import Callable
from functools import total_ordering
from pathlib import Path
from typing import Any

MAX_RELEASES = 32
MAX_CONTRIBUTES = 64
GIT_SUBPROCESS_TIMEOUT_SEC = 60.0

TAG_RE = re.compile(
    r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(-(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(\.(0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$"
)
SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
FILE_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9+_-]{0,15}$")

CATALOG_CONTRIBUTION_KINDS: tuple[str, ...] = (
    "panels",
    "commands",
    "events",
    "hooks",
    "languagePacks",
    "keybindings",
    "vmRecipes",
    "themes",
    "terminalThemes",
    "iconThemes",
    "fonts",
    "syntaxes",
    "customEditors",
    "newFiles",
    "statusBarItems",
    "mcpServers",
)

CATEGORY_BY_CONTRIBUTION: tuple[tuple[str, str], ...] = (
    ("themes", "themes"),
    ("terminalThemes", "terminal-themes"),
    ("iconThemes", "icons"),
    ("syntaxes", "syntaxes"),
    ("languagePacks", "language-packs"),
)


class TagImmutabilityError(ValueError):
    """Raised when a release tag moves an existing version to a different commit."""


@total_ordering
class SemVer:
    """SemVer 2.0.0 version supporting strict precedence comparison."""

    def __init__(
        self,
        major: int,
        minor: int,
        patch: int,
        prerelease: tuple[str, ...] = (),
        build: str = "",
    ) -> None:
        self.major = major
        self.minor = minor
        self.patch = patch
        self.prerelease = prerelease
        self.build = build

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        # Build metadata is ignored for SemVer 2.0.0 precedence.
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
        if not self.prerelease:
            return False
        if not other.prerelease:
            return True
        for left, right in zip(self.prerelease, other.prerelease, strict=False):
            if left == right:
                continue
            left_num = left.isdigit()
            right_num = right.isdigit()
            if left_num and right_num:
                return int(left) < int(right)
            if left_num != right_num:
                return left_num
            return left < right
        return len(self.prerelease) < len(other.prerelease)


def parse_semver(version_or_tag: str) -> SemVer:
    raw = version_or_tag.strip()
    raw = raw.removeprefix("refs/tags/")
    raw = raw.removeprefix("v")
    match = SEMVER_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Invalid SemVer 2.0.0 version: {version_or_tag!r}")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    build = match.group(5) or ""
    prerelease = tuple(pre_raw.split(".")) if pre_raw else ()
    return SemVer(major, minor, patch, prerelease, build)


def is_prerelease(version_or_tag: str) -> bool:
    return parse_semver(version_or_tag).is_prerelease


def git(
    *args: str,
    text: bool = True,
    timeout: float = GIT_SUBPROCESS_TIMEOUT_SEC,
) -> str | bytes:
    proc = subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        timeout=timeout,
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
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=GIT_SUBPROCESS_TIMEOUT_SEC,
    )
    return proc.returncode == 0


def resolve_ref_commit(ref: str, *, require_tag: bool = False) -> tuple[str | None, str]:
    if require_tag:
        tag = normalize_release_tag(ref)
        try:
            commit = str(git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")).strip()
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"Release tag {tag!r} does not exist in this repository") from exc
        if not HEX40_RE.fullmatch(commit):
            raise ValueError(f"Expected 40-char SHA-1 commit for tag {tag!r}, got {commit!r}")
        return tag, commit

    commit = str(git("rev-parse", "--verify", f"{ref}^{{commit}}")).strip()
    if not HEX40_RE.fullmatch(commit):
        raise ValueError(f"Expected 40-char SHA-1 commit for {ref!r}, got {commit!r}")
    tag_cand = ref.strip().removeprefix("refs/tags/")
    matched_tag = tag_cand if TAG_RE.fullmatch(tag_cand) else None
    return matched_tag, commit


def compute_content_hash(commit: str) -> str:
    """Compute Orca's `orca-plugin-tree-v1` SHA-256 content hash for a commit."""
    raw = git("ls-tree", "-r", "-z", commit, text=False)
    assert isinstance(raw, bytes)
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
        assert isinstance(blob, bytes)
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
    assert isinstance(data, bytes)
    width, height = png_dimensions(data)
    return {
        "path": path,
        "alt": alt,
        "sha256": hashlib.sha256(data).hexdigest(),
        "width": width,
        "height": height,
    }


def _file_match_detail(item: dict[str, Any]) -> str | None:
    extensions = [e for e in (item.get("extensions") or []) if isinstance(e, str) and e]
    filenames = [f for f in (item.get("filenames") or []) if isinstance(f, str) and f]
    joined = ", ".join([*extensions, *filenames])
    if not joined:
        return None
    return joined[:160]


def _contribution_entry(kind: str, item: dict[str, Any]) -> dict[str, str] | None:
    name: Any = None
    detail: str | None = None

    if kind in ("panels", "commands", "themes", "terminalThemes", "iconThemes"):
        name = item.get("title")
    elif kind == "events":
        name = item.get("on")
    elif kind == "hooks":
        name = item.get("event")
    elif kind == "languagePacks":
        name = item.get("locale")
    elif kind == "keybindings":
        name = item.get("key")
        cmd = item.get("command")
        if isinstance(cmd, str) and cmd:
            detail = cmd[:160]
    elif kind == "vmRecipes":
        name = item.get("path")
    elif kind == "fonts":
        name = item.get("family")
    elif kind in ("syntaxes", "customEditors"):
        name = item.get("title")
        detail = _file_match_detail(item)
    elif kind == "newFiles":
        name = item.get("title")
        ext = item.get("extension")
        if isinstance(ext, str) and ext:
            detail = ext[:160]
    elif kind == "statusBarItems":
        name = item.get("text") or item.get("id")
    elif kind == "mcpServers":
        name = item.get("name")
    else:
        name = item.get("title") or item.get("name") or item.get("label") or item.get("id")

    if not isinstance(name, str) or not name:
        return None
    entry: dict[str, str] = {"kind": kind, "name": name[:160]}
    if detail:
        entry["detail"] = detail
    return entry


def build_contributes(manifest: dict[str, Any]) -> list[dict[str, str]]:
    """Build catalog contribution summaries matching Orca's pluginContributionSummary."""
    contributes = manifest.get("contributes") or {}
    summary: list[dict[str, str]] = []
    if not isinstance(contributes, dict):
        return summary
    for kind in CATALOG_CONTRIBUTION_KINDS:
        items = contributes.get(kind)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            entry = _contribution_entry(kind, item)
            if entry is not None:
                summary.append(entry)
                if len(summary) >= MAX_CONTRIBUTES:
                    return summary
    return summary


def build_categories(
    manifest: dict[str, Any],
    *,
    default_categories: list[str] | None = None,
) -> list[str]:
    """Derive catalog category slugs from manifest contributions."""
    fallback = list(DEFAULT_CATEGORIES if default_categories is None else default_categories)
    contributes = manifest.get("contributes") or {}
    if not isinstance(contributes, dict):
        return fallback
    derived: list[str] = []
    for contrib_key, slug in CATEGORY_BY_CONTRIBUTION:
        items = contributes.get(contrib_key)
        if isinstance(items, list) and items and slug not in derived:
            derived.append(slug)
    return derived or fallback


def _extract_file_types(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        for ext in item.get("extensions") or []:
            if not isinstance(ext, str) or not ext:
                continue
            cleaned = ext[1:].lower() if ext.startswith(".") else ext.lower()
            if FILE_TYPE_RE.match(cleaned) and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
                if len(result) >= 32:
                    return result
    return result


def build_file_types(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    contributes = manifest.get("contributes") or {}
    if not isinstance(contributes, dict):
        return [], []
    syntaxes = contributes.get("syntaxes") or []
    custom_editors = contributes.get("customEditors") or []
    handled = _extract_file_types(
        [
            *(syntaxes if isinstance(syntaxes, list) else []),
            *(custom_editors if isinstance(custom_editors, list) else []),
        ]
    )
    editor_only = _extract_file_types(custom_editors)
    return handled, editor_only


def build_images(commit: str, manifest: dict[str, Any]) -> dict[str, object] | None:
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


def read_manifest_at_commit(commit: str) -> dict[str, Any]:
    raw = git("show", f"{commit}:orca-plugin.json")
    assert isinstance(raw, str)
    return json.loads(raw)


def build_release_entry_core(
    commit: str,
    *,
    manifest_validator: Callable[[dict[str, Any], str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest = read_manifest_at_commit(commit)
    if manifest_validator is not None:
        manifest_validator(manifest, commit)
    elif manifest.get("manifestVersion") != 2:
        raise ValueError("Catalog releases require manifestVersion 2")

    engines = manifest.get("engines") or {}
    orca_range = str(engines.get("orca", ""))
    if not orca_range.startswith(">="):
        raise ValueError(f"Expected engines.orca to start with '>=': {orca_range!r}")
    minimum_orca = orca_range.removeprefix(">=")

    entry: dict[str, Any] = {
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

    file_types, editor_file_types = build_file_types(manifest)
    if file_types:
        entry["fileTypes"] = file_types
    if editor_file_types:
        entry["editorFileTypes"] = editor_file_types

    images = build_images(commit, manifest)
    if images:
        entry["images"] = images

    return manifest, entry


def is_valid_existing_release(
    entry: object,
    *,
    allow_prereleases: bool | None = None,
    verify_commit_exists: bool = True,
) -> bool:
    allow_pre = ALLOW_PRERELEASES if allow_prereleases is None else allow_prereleases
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
    if parsed.is_prerelease and not allow_pre:
        return False
    if not isinstance(commit, str) or not HEX40_RE.fullmatch(commit):
        return False
    if verify_commit_exists and not commit_exists(commit):
        return False
    return isinstance(content_hash, str) and bool(HEX64_RE.fullmatch(content_hash))


def load_existing_plugin_entry(
    catalog_path: Path,
    *,
    plugin_key: str | None = None,
) -> dict[str, Any] | None:
    target_key = PLUGIN_KEY if plugin_key is None else plugin_key
    if not catalog_path.exists():
        return None
    raw_text = catalog_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return None
    data = json.loads(raw_text)
    for plugin in data.get("plugins", []):
        if isinstance(plugin, dict) and plugin.get("id") == target_key:
            return plugin
    return None


def load_existing_releases(
    catalog_path: Path,
    *,
    plugin_key: str | None = None,
    filter_valid: bool = False,
    allow_prereleases: bool | None = None,
    verify_commit_exists: bool = True,
) -> list[dict[str, Any]]:
    plugin = load_existing_plugin_entry(catalog_path, plugin_key=plugin_key)
    if not plugin or not isinstance(plugin.get("releases"), list):
        return []
    releases = plugin["releases"]
    if not filter_valid:
        return list(releases)
    return [
        r
        for r in releases
        if is_valid_existing_release(
            r,
            allow_prereleases=allow_prereleases,
            verify_commit_exists=verify_commit_exists,
        )
    ]


def sort_releases_desc(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort catalog releases by SemVer 2.0.0 precedence descending."""
    return sorted(
        releases,
        key=lambda rel: parse_semver(str(rel["version"])),
        reverse=True,
    )


def check_tag_immutability(
    existing_releases: list[dict[str, Any]],
    new_entry: dict[str, Any],
    *,
    allow_retag: bool = False,
) -> None:
    """Fail if an existing version is moved to a different commit SHA without override."""
    target_version = new_entry.get("version")
    target_commit = new_entry.get("commit")
    for rel in existing_releases:
        if rel.get("version") != target_version:
            continue
        existing_commit = rel.get("commit")
        if existing_commit == target_commit:
            return
        if not allow_retag:
            raise TagImmutabilityError(
                f"Refusing to move existing release v{target_version} from commit "
                f"{existing_commit} to {target_commit}. Pass --allow-retag or set "
                f"ALLOW_RETAG=true to override."
            )
        return


def _resolve_newest_metadata(
    newest_release: dict[str, Any],
    new_entry: dict[str, Any],
    new_manifest: dict[str, Any],
    existing_plugin: dict[str, Any] | None,
    *,
    default_categories: list[str] | None = None,
    manifest_reader: Callable[[str], dict[str, Any]] | None = None,
) -> tuple[str, list[str]]:
    reader = read_manifest_at_commit if manifest_reader is None else manifest_reader
    if newest_release.get("version") == new_entry.get("version"):
        return (
            str(new_manifest["description"]),
            build_categories(new_manifest, default_categories=default_categories),
        )

    newest_commit = newest_release.get("commit")
    if isinstance(newest_commit, str) and newest_commit:
        try:
            newest_manifest = reader(newest_commit)
            desc = newest_manifest.get("description")
            if isinstance(desc, str) and desc.strip():
                return desc, build_categories(
                    newest_manifest, default_categories=default_categories
                )
        except (subprocess.CalledProcessError, ValueError, KeyError, json.JSONDecodeError):
            pass

    fallback_desc = (
        existing_plugin.get("description")
        if isinstance(existing_plugin, dict) and isinstance(existing_plugin.get("description"), str)
        else str(new_manifest["description"])
    )
    fallback_cats = (
        existing_plugin.get("categories")
        if isinstance(existing_plugin, dict) and isinstance(existing_plugin.get("categories"), list)
        else build_categories(new_manifest, default_categories=default_categories)
    )
    return fallback_desc, list(fallback_cats)


def validate_catalog_core(
    catalog: dict[str, Any],
    *,
    plugin_key: str | None = None,
    expected_ref: str | None = None,
    allow_prereleases: bool | None = None,
    verify_commit_exists: bool = True,
) -> None:
    target_key = PLUGIN_KEY if plugin_key is None else plugin_key
    allow_pre = ALLOW_PRERELEASES if allow_prereleases is None else allow_prereleases
    if catalog.get("catalogVersion") != CATALOG_VERSION:
        raise ValueError(f"Invalid catalogVersion: {catalog.get('catalogVersion')!r}")
    plugins = catalog.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        raise ValueError("Catalog must contain at least one plugin entry")
    plugin = next((p for p in plugins if isinstance(p, dict) and p.get("id") == target_key), None)
    if plugin is None:
        raise ValueError(f"Catalog missing plugin {target_key!r}")
    releases = plugin.get("releases")
    if not isinstance(releases, list) or not releases:
        raise ValueError("Catalog plugin must contain at least one release row")

    seen_versions: set[str] = set()
    parsed_versions: list[SemVer] = []
    for row in releases:
        if not is_valid_existing_release(
            row,
            allow_prereleases=allow_pre,
            verify_commit_exists=verify_commit_exists,
        ):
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
        tag, commit = resolve_ref_commit(expected_ref, require_tag=True)
        assert tag is not None
        if not allow_pre and is_prerelease(tag):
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


def update_catalog_core(
    ref: str,
    catalog_path: Path,
    *,
    plugin_key: str | None = None,
    repo_url: str | None = None,
    default_categories: list[str] | None = None,
    allow_prereleases: bool | None = None,
    allow_retag: bool = False,
    require_tag: bool = False,
    filter_existing_releases: bool = False,
    verify_commit_exists: bool = True,
    manifest_validator: Callable[[dict[str, Any], str], None] | None = None,
    catalog_validator: Callable[[dict[str, Any]], None] | None = None,
    commit_resolver: Callable[[str], tuple[str | None, str]] | None = None,
    entry_builder: Callable[[str], tuple[dict[str, Any], dict[str, Any]]] | None = None,
    manifest_reader: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    target_key = PLUGIN_KEY if plugin_key is None else plugin_key
    target_url = REPO_URL if repo_url is None else repo_url
    allow_pre = ALLOW_PRERELEASES if allow_prereleases is None else allow_prereleases

    if commit_resolver is not None:
        tag, commit = commit_resolver(ref)
    else:
        tag, commit = resolve_ref_commit(ref, require_tag=require_tag)

    if tag is not None and not allow_pre and is_prerelease(tag):
        raise ValueError(f"Prerelease tag {tag!r} is excluded from the main catalog")

    if entry_builder is not None:
        manifest, new_entry = entry_builder(commit)
    else:
        manifest, new_entry = build_release_entry_core(
            commit, manifest_validator=manifest_validator
        )

    new_version = str(new_entry.get("version", ""))
    if not allow_pre and is_prerelease(new_version):
        raise ValueError(f"Prerelease version {new_version!r} is excluded from the main catalog")
    if require_tag and tag is not None:
        expected_version = tag[1:]
        if manifest.get("version") != expected_version:
            raise ValueError(
                f"Tag {tag!r} (version {expected_version!r}) does not match "
                f"orca-plugin.json version {manifest.get('version')!r} at {commit[:12]}"
            )

    existing_plugin = load_existing_plugin_entry(catalog_path, plugin_key=target_key)
    existing_releases = load_existing_releases(
        catalog_path,
        plugin_key=target_key,
        filter_valid=filter_existing_releases,
        allow_prereleases=allow_pre,
        verify_commit_exists=verify_commit_exists,
    )
    check_tag_immutability(existing_releases, new_entry, allow_retag=allow_retag)

    merged = [
        new_entry,
        *(r for r in existing_releases if r.get("version") != new_entry["version"]),
    ]
    releases = sort_releases_desc(merged)[:MAX_RELEASES]
    newest_release = releases[0]

    description, categories = _resolve_newest_metadata(
        newest_release,
        new_entry,
        manifest,
        existing_plugin,
        default_categories=default_categories,
        manifest_reader=manifest_reader,
    )

    catalog: dict[str, Any] = {
        "$schema": SCHEMA_URL,
        "catalogVersion": CATALOG_VERSION,
        "name": CATALOG_NAME,
        "owner": CATALOG_OWNER,
        "plugins": [
            {
                "id": target_key,
                "source": {
                    "kind": "git",
                    "url": target_url,
                    "ref": REPO_REF,
                },
                "description": description,
                "categories": categories,
                "releases": releases,
            }
        ],
    }

    if catalog_validator is not None:
        catalog_validator(catalog)
    elif verify_commit_exists:
        validate_catalog_core(
            catalog,
            plugin_key=target_key,
            expected_ref=tag if require_tag else None,
            allow_prereleases=allow_pre,
            verify_commit_exists=True,
        )

    return catalog


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}
# END ORCA_CATALOG_CORE


def resolve_commit(ref: str) -> tuple[str, str]:
    tag, commit = resolve_ref_commit(ref, require_tag=True)
    assert tag is not None
    return tag, commit


def build_release_entry(commit: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return build_release_entry_core(commit)


def validate_catalog(catalog: dict[str, Any], expected_ref: str | None = None) -> None:
    validate_catalog_core(
        catalog,
        plugin_key=PLUGIN_KEY,
        expected_ref=expected_ref,
        allow_prereleases=ALLOW_PRERELEASES,
        verify_commit_exists=True,
    )


def update_catalog(
    ref: str,
    catalog_path: Path,
    *,
    allow_retag: bool = False,
) -> dict[str, Any]:
    return update_catalog_core(
        ref,
        catalog_path,
        plugin_key=PLUGIN_KEY,
        repo_url=REPO_URL,
        default_categories=DEFAULT_CATEGORIES,
        allow_prereleases=ALLOW_PRERELEASES,
        allow_retag=allow_retag,
        require_tag=True,
        filter_existing_releases=True,
        verify_commit_exists=True,
    )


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
    parser.add_argument(
        "--allow-retag",
        action="store_true",
        default=_env_flag("ALLOW_RETAG"),
        help="Allow moving an existing release version to a different commit SHA.",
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

    catalog = update_catalog(args.ref, args.output, allow_retag=args.allow_retag)
    rendered = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
    args.output.write_text(rendered, encoding="utf-8", newline="\n")
    expected_version = normalize_release_tag(args.ref)[1:]
    releases = catalog["plugins"][0]["releases"]
    release = next((r for r in releases if r["version"] == expected_version), releases[0])
    print(
        f"Updated {args.output} for {PLUGIN_KEY} "
        f"v{release['version']} ({release['commit'][:12]})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
