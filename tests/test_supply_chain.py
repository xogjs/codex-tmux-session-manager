"""Supply-chain metadata and minimum-version CI integration tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from typing import Dict, Optional, Tuple


REPOSITORY = Path(__file__).resolve().parents[1]
LOCK = REPOSITORY / "requirements-dev.lock"
DIRECT_REQUIREMENTS = REPOSITORY / "requirements-dev.txt"
SBOM = REPOSITORY / "sbom/dev-dependencies.cdx.json"
WORKFLOW = REPOSITORY / ".github/workflows/tests.yml"
MANAGER = REPOSITORY / "skills/setup-codex-tmux-sessions/scripts/codex_tmux.py"
NORMALIZED_NAME_RE = re.compile(r"[-_.]+")
LOCK_ENTRY_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^ ;\\]+)(?:\s*;\s*(.+?))?\s*\\$")
HASH_RE = re.compile(r"^\s+--hash=sha256:([0-9a-f]{64})(?:\s*\\)?$")


def normalized_name(value: str) -> str:
    return NORMALIZED_NAME_RE.sub("-", value).lower()


def lock_entries() -> Dict[str, Tuple[str, Optional[str], Tuple[str, ...]]]:
    lines = LOCK.read_text(encoding="utf-8").splitlines()
    parsed: Dict[str, Tuple[str, Optional[str], Tuple[str, ...]]] = {}
    index = 0
    while index < len(lines):
        match = LOCK_ENTRY_RE.fullmatch(lines[index])
        if match is None:
            index += 1
            continue
        name, version, marker = match.groups()
        hashes = []
        index += 1
        while index < len(lines) and not LOCK_ENTRY_RE.fullmatch(lines[index]):
            hash_match = HASH_RE.fullmatch(lines[index])
            if hash_match is not None:
                hashes.append(hash_match.group(1))
            index += 1
        parsed[normalized_name(name)] = (version, marker, tuple(hashes))
    return parsed


class SupplyChainMetadataTests(unittest.TestCase):
    """Keep the reviewed lock, SBOM, and CI provenance controls aligned."""

    def test_lock_is_complete_hashed_and_covers_direct_inputs(self) -> None:
        lock_text = LOCK.read_text(encoding="utf-8")
        self.assertIn("--python-version 3.11", lock_text)
        self.assertNotIn("python-version 3.9", lock_text)
        entries = lock_entries()
        self.assertEqual(
            set(entries),
            {
                "coverage",
                "mypy",
                "mypy-extensions",
                "pathspec",
                "pyyaml",
                "ruff",
                "shellcheck-py",
                "typing-extensions",
                "yamllint",
            },
        )
        for name, (_version, _marker, hashes) in entries.items():
            self.assertTrue(hashes, "{} has no approved artifact hash".format(name))
            self.assertEqual(len(hashes), len(set(hashes)))

        direct = {}
        for line in DIRECT_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            name, separator, version = line.partition("==")
            self.assertEqual(separator, "==")
            direct[normalized_name(name)] = version
        self.assertEqual(
            direct,
            {name: entries[name][0] for name in direct},
        )
        self.assertTrue(
            all(marker is None for _version, marker, _hashes in entries.values())
        )

    def test_sbom_matches_the_lock_and_declares_valid_dependency_refs(self) -> None:
        sbom = json.loads(SBOM.read_text(encoding="utf-8"))
        self.assertEqual(sbom["bomFormat"], "CycloneDX")
        self.assertEqual(sbom["specVersion"], "1.6")
        entries = lock_entries()
        components = {
            normalized_name(component["name"]): component["version"]
            for component in sbom["components"]
        }
        self.assertEqual(
            components, {name: value[0] for name, value in entries.items()}
        )
        self.assertEqual(sbom["metadata"]["component"]["scope"], "excluded")
        self.assertTrue(
            all(
                component.get("scope") == "excluded" for component in sbom["components"]
            ),
            "development and test dependencies must not be classified as runtime-required",
        )

        properties = {
            item["name"]: item["value"]
            for item in sbom["metadata"]["component"]["properties"]
        }
        self.assertEqual(properties["codex-tmux:source-lock"], LOCK.name)
        self.assertEqual(
            properties["codex-tmux:source-lock-sha256"],
            hashlib.sha256(LOCK.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            properties["codex-tmux:inventory-scope"],
            "Python packages resolved by requirements-dev.lock only; excludes CI "
            "actions, Go tools, tmux, runner images, and system build inputs",
        )
        references = {"codex-tmux-python-dev-lock"} | {
            component["bom-ref"] for component in sbom["components"]
        }
        dependency_refs = {item["ref"] for item in sbom["dependencies"]}
        self.assertEqual(dependency_refs, references)
        for dependency in sbom["dependencies"]:
            self.assertTrue(set(dependency.get("dependsOn", ())).issubset(references))

    def test_workflow_uses_immutable_and_least_privilege_inputs(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertNotIn("pull_request_target:", workflow)
        uses = re.findall(r"uses:\s*([^@\s]+)@([^\s#]+)", workflow)
        self.assertTrue(uses)
        for action, reference in uses:
            self.assertRegex(reference, r"^[0-9a-f]{40}$", action)
            if action == "actions/checkout":
                start = workflow.index("uses: {}@{}".format(action, reference))
                self.assertIn(
                    "persist-credentials: false", workflow[start : start + 180]
                )

        self.assertIn("--only-binary=:all: --require-hashes", workflow)
        self.assertNotIn("actionlint@v", workflow)
        self.assertIn("GOSUMDB: sum.golang.org", workflow)
        self.assertIn("GOTOOLCHAIN: local", workflow)
        self.assertIn(
            "actions/setup-go@924ae3a1cded613372ab5595356fb5720e22ba16  # v6.5.0\n"
            "        with:\n"
            '          go-version: "1.25.12"\n'
            "          check-latest: false",
            workflow,
        )
        self.assertEqual(
            workflow.count("actionlint@914e7df21a07ef503a81201c76d2b11c789d3fca"),
            2,
        )
        self.assertEqual(
            workflow.count('python -m venv --copies "$ci_python_root/venv"'),
            2,
        )
        self.assertEqual(workflow.count('test ! -L "$ci_python"'), 2)
        self.assertEqual(
            workflow.count('"validate_dependency_executable"'),
            2,
        )
        self.assertEqual(
            workflow.count('"$ci_python_root/venv/bin" >> "$GITHUB_PATH"'),
            2,
        )
        self.assertIn(
            "918f7220447bef33a1902d4faff05317afd9db4ae1c9971bef5c787ac6c88386",
            workflow,
        )
        self.assertIn('test "$(tmux -V)" = "tmux 3.1c"', workflow)
        self.assertIn("needs: [quality, test, minimum_tmux]", workflow)


class MinimumTmuxCompatibilityTests(unittest.TestCase):
    """Exercise core manager lifecycle commands on the actual tmux 3.1c binary."""

    def setUp(self) -> None:
        configured = os.environ.get("CODEX_TMUX_MINIMUM_BINARY")
        if configured is None:
            self.skipTest(
                "CODEX_TMUX_MINIMUM_BINARY is set only by the minimum-version CI job"
            )
        self.tmux_binary = Path(configured).resolve(strict=True)
        version = subprocess.run(
            [str(self.tmux_binary), "-V"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertEqual(version.stdout, "tmux 3.1c\n")

        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-minimum-test-"
        )
        # macOS exposes the same default temporary directory through both
        # /var and /private/var.  Explicit manager commands intentionally
        # require the caller's spelling to already be canonical.
        self.root = Path(self.temporary_directory.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.socket_name = "ctm31c_" + uuid.uuid4().hex[:17]
        self.tmux_shim = self.root / "tmux-isolated"
        self._write_executable(
            self.tmux_shim,
            '#!/bin/sh\nexec {} -L {} -f /dev/null "$@"\n'.format(
                shlex.quote(str(self.tmux_binary)), shlex.quote(self.socket_name)
            ),
        )
        self.fake_codex = self.root / "fake-codex"
        self._write_executable(
            self.fake_codex,
            "#!/bin/sh\nwhile :; do sleep 60; done\n",
        )
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(mode=0o700)
        self.config = self.root / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "tmux_binary": str(self.tmux_shim.resolve()),
                    "python_binary": str(Path(sys.executable).resolve()),
                    "codex_binary": str(self.fake_codex.resolve()),
                    "codex_launcher": str(self.fake_codex.resolve()),
                    "codex_home": str(self.codex_home.resolve()),
                    "session_prefix": "codex-minimum",
                    "manager_id": "minimum-test-" + uuid.uuid4().hex,
                    "artifact_hashes": {
                        "internal_launcher": hashlib.sha256(
                            self.fake_codex.read_bytes()
                        ).hexdigest()
                    },
                    "dependency_hashes": {
                        "python_binary": hashlib.sha256(
                            Path(sys.executable).resolve().read_bytes()
                        ).hexdigest(),
                        "tmux_binary": hashlib.sha256(
                            self.tmux_shim.read_bytes()
                        ).hexdigest(),
                        "codex_binary": hashlib.sha256(
                            self.fake_codex.read_bytes()
                        ).hexdigest(),
                        "codex_launcher": hashlib.sha256(
                            self.fake_codex.read_bytes()
                        ).hexdigest(),
                    },
                }
            ),
            encoding="utf-8",
        )
        self.environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }

    def tearDown(self) -> None:
        if hasattr(self, "tmux_shim"):
            subprocess.run(
                [str(self.tmux_shim), "kill-server"],
                env=getattr(self, "environment", None),
                text=True,
                capture_output=True,
                check=False,
                timeout=5,
            )
        if hasattr(self, "temporary_directory"):
            self.temporary_directory.cleanup()

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def manager(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(MANAGER),
                "--config",
                str(self.config),
                *arguments,
            ],
            cwd=str(self.project),
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )

    def test_create_list_reuse_and_stop_lifecycle(self) -> None:
        created = self.manager("start", "compat", str(self.project))
        self.assertEqual(created.returncode, 0, created.stderr)
        reused = self.manager("start", "compat", str(self.project))
        self.assertEqual(reused.returncode, 0, reused.stderr)
        listed = self.manager("list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("compat", listed.stdout)
        doctor = self.manager("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertIn("tmux 3.1c", doctor.stdout)
        stopped = self.manager("stop", "compat")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        closed = self.manager("list")
        self.assertEqual(closed.returncode, 0, closed.stderr)
        self.assertIn("compat", closed.stdout)
        self.assertIn("closed", closed.stdout)

    def test_multiple_sessions_and_scoped_stop_all(self) -> None:
        for name in ("one", "two"):
            started = self.manager("start", name, str(self.project))
            self.assertEqual(started.returncode, 0, started.stderr)
        stopped = self.manager("stop-all", "--yes")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn("Stopped 2 managed sessions", stopped.stdout)


if __name__ == "__main__":
    unittest.main()
