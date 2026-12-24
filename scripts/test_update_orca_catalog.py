#!/usr/bin/env python3
"""Regression tests for release workflow, SemVer precedence, prereleases, and catalog sync."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"
SCRIPT_PATH = REPO_ROOT / "scripts" / "update_orca_catalog.py"

if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
import update_orca_catalog  # noqa: E402

REJECT_TAGS = [
    "v01.2.3",
    "v1.2.3-.",
    "v1.2.3-01",
    "v1.2.3-",
    "v1.2",
    "v1.02.3",
    "v1.2.03",
    "v1.2.3-rc.01",
    "v1.2.3-rc.",
    "1.2.3",
]

ACCEPT_TAGS = [
    "v1.1.3",
    "v1.1.3-rc.1",
    "v1.1.3-0",
    "v1.1.3-0a",
    "v10.0.2-beta.10",
]


def make_minimal_png(width: int = 16, height: int = 16) -> bytes:
    """Create a valid minimal PNG file with the given dimensions."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + (b"\x00\x00\x00" * width)
    idat = zlib.compress(raw * height)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def load_workflow_yaml() -> dict[str, object]:
    import yaml

    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def load_workflow_step_list() -> list[dict[str, object]]:
    data = load_workflow_yaml()
    return list(data["jobs"]["release"]["steps"])  # type: ignore[index]


def load_workflow_steps() -> dict[str, dict[str, object]]:
    return {str(step["name"]): step for step in load_workflow_step_list() if "name" in step}


def extract_meta_python(step_run: str) -> str:
    match = re.search(r"python3 - <<'PY'\n(.*?)\nPY", step_run, flags=re.DOTALL)
    if not match:
        raise AssertionError("Could not find embedded Python block in meta validation step")
    return match.group(1)


class TestStrictSemVerAndPrecedence(unittest.TestCase):
    def test_python_tag_regex_rejects_malformed(self) -> None:
        for tag in REJECT_TAGS:
            with self.subTest(tag=tag):
                self.assertIsNone(update_orca_catalog.TAG_RE.fullmatch(tag))
                with self.assertRaises(ValueError):
                    update_orca_catalog.normalize_release_tag(tag)

    def test_python_tag_regex_accepts_valid(self) -> None:
        for tag in ACCEPT_TAGS:
            with self.subTest(tag=tag):
                self.assertIsNotNone(update_orca_catalog.TAG_RE.fullmatch(tag))
                self.assertEqual(update_orca_catalog.normalize_release_tag(tag), tag)
                self.assertEqual(
                    update_orca_catalog.normalize_release_tag(f"refs/tags/{tag}"),
                    tag,
                )

    def test_semver_precedence_ordering(self) -> None:
        ordered = [
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
            "1.1.3",
            "1.1.10",
            "1.2.0",
            "2.0.0",
        ]
        shuffled = list(reversed(ordered))
        sorted_asc = sorted(shuffled, key=update_orca_catalog.parse_semver)
        self.assertEqual(sorted_asc, ordered)
        self.assertTrue(update_orca_catalog.is_prerelease("v1.0.0-rc.1"))
        self.assertFalse(update_orca_catalog.is_prerelease("v1.0.0"))

    def test_workflow_meta_step_enforces_strict_semver(self) -> None:
        steps = load_workflow_steps()
        py_code = extract_meta_python(str(steps["Validate manifest and tag version"]["run"]))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            (tmp / "images").mkdir()
            (tmp / "src").mkdir()
            (tmp / "images" / "icon.png").write_bytes(make_minimal_png())
            (tmp / "images" / "cover.png").write_bytes(make_minimal_png())
            (tmp / "src" / "worker.ts").write_text("export {};\n", encoding="utf-8")

            def run_meta(version: str, ref_name: str) -> subprocess.CompletedProcess[str]:
                manifest = {
                    "id": "nem-voice",
                    "publisher": "nemreaper",
                    "name": "Nem Voice",
                    "version": version,
                    "icon": "images/icon.png",
                    "cover": {"path": "images/cover.png"},
                    "license": "MIT",
                    "main": "src/worker.ts",
                    "execution": "trusted-worker",
                }
                (tmp / "orca-plugin.json").write_text(
                    json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
                )
                gh_out = tmp / "github_output.txt"
                gh_out.write_text("", encoding="utf-8")
                env = os.environ.copy()
                env["GITHUB_REF_TYPE"] = "tag"
                env["GITHUB_REF_NAME"] = ref_name
                env["GITHUB_OUTPUT"] = str(gh_out)
                return subprocess.run(
                    [sys.executable, "-B", "-c", py_code],
                    cwd=tmp,
                    env=env,
                    text=True,
                    capture_output=True,
                )

            for tag in REJECT_TAGS:
                version = tag[1:] if tag.startswith("v") else tag
                with self.subTest(reject_tag=tag):
                    proc = run_meta(version=version, ref_name=tag)
                    self.assertNotEqual(
                        proc.returncode,
                        0,
                        f"Expected workflow meta step to reject {tag!r}, stdout={proc.stdout!r}",
                    )

            for tag in ACCEPT_TAGS:
                version = tag[1:]
                with self.subTest(accept_tag=tag):
                    proc = run_meta(version=version, ref_name=tag)
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"Expected workflow meta step to accept {tag!r}, stderr={proc.stderr!r}",
                    )


def find_bash() -> str:
    """Locate a native bash executable (preferring Git Bash over WSL on Windows)."""
    if os.name == "nt":
        git_exe = shutil.which("git")
        if git_exe:
            git_root = Path(git_exe).resolve().parent.parent
            for candidate in (
                git_root / "bin" / "bash.exe",
                git_root / "usr" / "bin" / "bash.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
        for fallback in (
            Path(r"C:\Program Files\Git\bin\bash.exe"),
            Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
        ):
            if fallback.is_file():
                return str(fallback)
    found = shutil.which("bash")
    if not found:
        raise AssertionError("bash is required to execute the workflow sync script")
    return found


class TestCatalogWorkflowAndHardening(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            text=True,
            capture_output=True,
        )
        return proc.stdout.strip()

    def _write_manifest(self, repo: Path, version: str) -> None:
        manifest = {
            "manifestVersion": 2,
            "id": "nem-voice",
            "publisher": "nemreaper",
            "name": "Nem Voice",
            "version": version,
            "description": "Edge-TTS voice readback plugin",
            "engines": {"orca": ">=0.24.0"},
            "icon": "images/icon.png",
            "cover": {"path": "images/cover.png", "alt": "Nem Voice cover"},
            "license": "MIT",
            "main": "src/worker.ts",
            "execution": "trusted-worker",
            "contributes": {
                "commands": [{"id": "nem-voice.toggle", "title": "Toggle Voice"}],
            },
        }
        (repo / "orca-plugin.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

    def _init_fixture_repo(self, root: Path) -> tuple[Path, Path]:
        bare = root / "origin.git"
        work = root / "work"
        bare.mkdir()
        work.mkdir()

        self._git(bare, "init", "--bare", "--initial-branch=main")
        self._git(work, "init", "--initial-branch=main")
        self._git(work, "config", "user.name", "Test User")
        self._git(work, "config", "user.email", "test@example.com")
        self._git(work, "remote", "add", "origin", str(bare))

        (work / "images").mkdir()
        (work / "src").mkdir()
        (work / "scripts").mkdir()
        shutil.copy2(REPO_ROOT / "images" / "icon.png", work / "images" / "icon.png")
        shutil.copy2(REPO_ROOT / "images" / "cover.png", work / "images" / "cover.png")
        (work / "src" / "worker.ts").write_text("export const v = 1;\n", encoding="utf-8")
        shutil.copy2(SCRIPT_PATH, work / "scripts" / "update_orca_catalog.py")
        return bare, work

    def test_workflow_structure_p0_2_and_p2_7(self) -> None:
        wf = load_workflow_yaml()
        concurrency = wf.get("concurrency")
        self.assertIsInstance(concurrency, dict)
        group = str(concurrency["group"])  # type: ignore[index]
        self.assertNotIn("github.ref", group)
        self.assertFalse(concurrency["cancel-in-progress"])  # type: ignore[index]

        step_list = load_workflow_step_list()
        names = [str(s.get("name", "")) for s in step_list]
        rel_idx = names.index("Create or update GitHub Release")
        cat_idx = names.index("Update orca-catalog.json on tag release")
        # P0-2: Catalog update MUST run AFTER GitHub Release step.
        self.assertGreater(cat_idx, rel_idx)

        sync_run = str(step_list[cat_idx]["run"])
        self.assertIn(
            "git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main",
            sync_run,
        )
        self.assertNotIn("git fetch origin main --tags", sync_run)

        rel_run = str(step_list[rel_idx]["run"])
        self.assertIn("--prerelease", rel_run)

    def test_workflow_sync_annotated_tag_semver_sort_and_prerelease_exclusion(self) -> None:
        steps = load_workflow_steps()
        sync_run = str(steps["Update orca-catalog.json on tag release"]["run"])

        self.assertNotIn("git diff --quiet -- orca-catalog.json", sync_run)
        self.assertIn("git status --porcelain -- orca-catalog.json", sync_run)

        bash_exe = find_bash()
        adapted_run = sync_run.replace(
            "python3 scripts/update_orca_catalog.py",
            f'"{Path(sys.executable).as_posix()}" -B scripts/update_orca_catalog.py',
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            bare, work = self._init_fixture_repo(Path(tmpdir))

            # Release 1: annotated tag v1.2.0 (exercises P0-2 annotated tag safety).
            self._write_manifest(work, "1.2.0")
            self._git(work, "add", ".")
            self._git(work, "commit", "-m", "feat: release v1.2.0")
            self._git(work, "tag", "-a", "v1.2.0", "-m", "Release v1.2.0")
            self._git(work, "push", "origin", "main", "--tags")
            # Simulate actions/checkout on the annotated tag.
            self._git(work, "checkout", "refs/tags/v1.2.0")

            def run_sync(tag: str) -> subprocess.CompletedProcess[str]:
                env = os.environ.copy()
                env["DRY_RUN"] = "false"
                env["GITHUB_REF_TYPE"] = "tag"
                env["GITHUB_REF_NAME"] = tag
                return subprocess.run(
                    [bash_exe, "-c", adapted_run],
                    cwd=work,
                    env=env,
                    text=True,
                    capture_output=True,
                )

            r1 = run_sync("v1.2.0")
            self.assertEqual(r1.returncode, 0, f"Release 1 failed:\n{r1.stdout}\n{r1.stderr}")
            self.assertNotIn("would clobber existing tag", r1.stderr)
            remote_cat_1 = json.loads(self._git(bare, "show", "main:orca-catalog.json"))
            self.assertEqual([r["version"] for r in remote_cat_1["plugins"][0]["releases"]], ["1.2.0"])
            head_after_r1 = self._git(bare, "rev-parse", "main")

            # Idempotency on same tag.
            r1_again = run_sync("v1.2.0")
            self.assertEqual(r1_again.returncode, 0, f"Idempotent rerun failed:\n{r1_again.stderr}")
            self.assertIn("already up to date", r1_again.stdout)
            self.assertEqual(self._git(bare, "rev-parse", "main"), head_after_r1)

            # Prerelease tag v1.3.0-rc.1 MUST be excluded from main catalog (P1-10).
            self._write_manifest(work, "1.3.0-rc.1")
            (work / "src" / "worker.ts").write_text("export const v = 2;\n", encoding="utf-8")
            self._git(work, "add", "orca-plugin.json", "src/worker.ts")
            self._git(work, "commit", "-m", "feat: rc release")
            self._git(work, "tag", "-a", "v1.3.0-rc.1", "-m", "RC 1")
            self._git(work, "push", "origin", "main", "--tags")

            r_pre = run_sync("v1.3.0-rc.1")
            self.assertEqual(r_pre.returncode, 0, f"Prerelease sync failed:\n{r_pre.stderr}")
            self.assertIn("Prerelease tag", r_pre.stdout)
            cat_after_pre = json.loads(self._git(bare, "show", "main:orca-catalog.json"))
            self.assertEqual([r["version"] for r in cat_after_pre["plugins"][0]["releases"]], ["1.2.0"])

            # Direct script invocation on prerelease tag MUST fail (P1-10).
            direct_pre = subprocess.run(
                [sys.executable, "-B", "scripts/update_orca_catalog.py", "--ref", "v1.3.0-rc.1"],
                cwd=work,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(direct_pre.returncode, 0)

            # Publish older patch v1.1.9 AFTER v1.2.0 -> SemVer sort MUST keep 1.2.0 before 1.1.9 (P1-10).
            self._write_manifest(work, "1.1.9")
            (work / "src" / "worker.ts").write_text("export const v = 3;\n", encoding="utf-8")
            self._git(work, "add", "orca-plugin.json", "src/worker.ts")
            self._git(work, "commit", "-m", "fix: backport 1.1.9")
            self._git(work, "tag", "-a", "v1.1.9", "-m", "Patch 1.1.9")
            self._git(work, "push", "origin", "main", "--tags")

            r_old = run_sync("v1.1.9")
            self.assertEqual(r_old.returncode, 0, f"Backport sync failed:\n{r_old.stdout}\n{r_old.stderr}")
            cat_after_old = json.loads(self._git(bare, "show", "main:orca-catalog.json"))
            self.assertEqual(
                [r["version"] for r in cat_after_old["plugins"][0]["releases"]],
                ["1.2.0", "1.1.9"],
            )

            # Publish v1.10.0 -> SemVer sort MUST place 1.10.0 > 1.2.0 > 1.1.9 (not lexical!).
            self._write_manifest(work, "1.10.0")
            (work / "src" / "worker.ts").write_text("export const v = 4;\n", encoding="utf-8")
            self._git(work, "add", "orca-plugin.json", "src/worker.ts")
            self._git(work, "commit", "-m", "feat: 1.10.0")
            self._git(work, "tag", "-a", "v1.10.0", "-m", "Release 1.10.0")
            self._git(work, "push", "origin", "main", "--tags")

            r_ten = run_sync("v1.10.0")
            self.assertEqual(r_ten.returncode, 0, f"1.10.0 sync failed:\n{r_ten.stdout}\n{r_ten.stderr}")
            cat_after_ten = json.loads(self._git(bare, "show", "main:orca-catalog.json"))
            self.assertEqual(
                [r["version"] for r in cat_after_ten["plugins"][0]["releases"]],
                ["1.10.0", "1.2.0", "1.1.9"],
            )

    def test_workflow_release_step_passes_prerelease_flag_on_dash_tags(self) -> None:
        steps = load_workflow_steps()
        rel_run = str(steps["Create or update GitHub Release"]["run"])
        bash_exe = find_bash()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            log_file = tmp / "gh_args.log"
            fake_gh = bin_dir / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env bash\n"
                'if [ "$1" = "release" ] && [ "$2" = "view" ]; then exit 1; fi\n'
                f'printf "%s\\n" "$*" >> "{log_file.as_posix()}"\n'
                "exit 0\n",
                encoding="utf-8",
                newline="\n",
            )
            fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)

            def run_rel(tag: str) -> subprocess.CompletedProcess[str]:
                env = os.environ.copy()
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
                env["DRY_RUN"] = "false"
                env["GITHUB_REF_TYPE"] = "tag"
                env["GITHUB_REF_NAME"] = tag
                env["GITHUB_REPOSITORY"] = "Nemreaper/Nem-Orca-Voice-Plugin"
                env["ZIP_PATH"] = "dist/test.zip"
                env["CHECKSUMS_PATH"] = "dist/SHA256SUMS.txt"
                return subprocess.run(
                    [bash_exe, "-c", rel_run],
                    cwd=tmp,
                    env=env,
                    text=True,
                    capture_output=True,
                )

            p1 = run_rel("v1.2.0-rc.1")
            self.assertEqual(p1.returncode, 0, p1.stderr)
            p2 = run_rel("v1.2.0")
            self.assertEqual(p2.returncode, 0, p2.stderr)

            lines = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("--prerelease", lines[0])
            self.assertNotIn("--prerelease", lines[1])

    def test_workflow_catalog_push_retries_on_race(self) -> None:
        steps = load_workflow_steps()
        sync_run = str(steps["Update orca-catalog.json on tag release"]["run"])
        bash_exe = find_bash()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bare, work = self._init_fixture_repo(root)
            self._write_manifest(work, "1.1.3")
            self._git(work, "add", ".")
            self._git(work, "commit", "-m", "feat: initial v1.1.3")
            self._git(work, "tag", "-a", "v1.1.3", "-m", "v1.1.3")
            self._git(work, "push", "origin", "main", "--tags")

            # Add a pre-receive hook on bare that fails the FIRST push once to simulate a race.
            marker = root / "push_race_once.marker"
            hook = bare / "hooks" / "pre-receive"
            hook.write_text(
                "#!/usr/bin/env bash\n"
                f'if [ ! -f "{marker.as_posix()}" ]; then\n'
                f'  touch "{marker.as_posix()}"\n'
                '  echo "simulated concurrent push race" >&2\n'
                "  exit 1\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
                newline="\n",
            )
            hook.chmod(hook.stat().st_mode | stat.S_IEXEC)

            adapted_run = (
                sync_run.replace(
                    "python3 scripts/update_orca_catalog.py",
                    f'"{Path(sys.executable).as_posix()}" -B scripts/update_orca_catalog.py',
                ).replace('sleep "$attempt"', "sleep 0.05")
            )
            env = os.environ.copy()
            env["DRY_RUN"] = "false"
            env["GITHUB_REF_TYPE"] = "tag"
            env["GITHUB_REF_NAME"] = "v1.1.3"
            proc = subprocess.run(
                [bash_exe, "-c", adapted_run],
                cwd=work,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"Retry failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn("retrying", proc.stdout)
            remote_cat = json.loads(self._git(bare, "show", "main:orca-catalog.json"))
            self.assertEqual([r["version"] for r in remote_cat["plugins"][0]["releases"]], ["1.1.3"])

    def test_validate_catalog_rejects_unsorted_or_prerelease_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            _, work = self._init_fixture_repo(Path(tmpdir))
            self._write_manifest(work, "1.1.3")
            self._git(work, "add", ".")
            self._git(work, "commit", "-m", "v1.1.3")
            c1 = self._git(work, "rev-parse", "HEAD")

            self._write_manifest(work, "1.2.0")
            self._git(work, "add", "orca-plugin.json")
            self._git(work, "commit", "-m", "v1.2.0")
            c2 = self._git(work, "rev-parse", "HEAD")

            orig_cwd = os.getcwd()
            try:
                os.chdir(work)
                h = "a" * 64
                unsorted_cat = {
                    "catalogVersion": 2,
                    "plugins": [
                        {
                            "id": update_orca_catalog.PLUGIN_KEY,
                            "releases": [
                                {"version": "1.1.3", "commit": c1, "contentHash": h},
                                {"version": "1.2.0", "commit": c2, "contentHash": h},
                            ],
                        }
                    ],
                }
                with self.assertRaises(ValueError):
                    update_orca_catalog.validate_catalog(unsorted_cat)

                prerelease_cat = {
                    "catalogVersion": 2,
                    "plugins": [
                        {
                            "id": update_orca_catalog.PLUGIN_KEY,
                            "releases": [
                                {"version": "1.2.0-rc.1", "commit": c2, "contentHash": h},
                            ],
                        }
                    ],
                }
                with self.assertRaises(ValueError):
                    update_orca_catalog.validate_catalog(prerelease_cat)
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
