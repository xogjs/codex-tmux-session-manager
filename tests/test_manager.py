"""End-to-end tests for the isolated Codex tmux session manager.

Every test configures the manager with a shim that forces tmux onto a fresh
``-L`` socket and an empty configuration file.  The fake Codex process records
only an allowlisted argument digest/count and sleeps, so these tests neither
connect to a user's tmux server nor invoke Codex (or read its credentials).
"""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from typing import Optional, Sequence
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
MANAGER = REPOSITORY / "skills/setup-codex-tmux-sessions/scripts/codex_tmux.py"


class CodexTmuxManagerTests(unittest.TestCase):
    """Exercise the CLI through a real tmux server that exists only per test."""

    def setUp(self) -> None:
        private_tmp = "/private/tmp" if Path("/private/tmp").is_dir() else None
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-manager-test-", dir=private_tmp
        )
        self.root = Path(self.temporary_directory.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex-account"
        self.codex_home.mkdir(mode=0o700)
        self.project = self.root / "project"
        self.project.mkdir()
        self.manager_id = "test-manager-" + uuid.uuid4().hex
        self.socket_name = "ctm_" + uuid.uuid4().hex[:20]
        self.log_path = self.root / "fake-codex.jsonl"

        real_tmux = shutil.which("tmux")
        if real_tmux is None:
            self.skipTest("tmux is required for manager integration tests")
        self.real_tmux = real_tmux

        self.tmux_shim = self.root / "tmux-isolated"
        self._write_executable(
            self.tmux_shim,
            '#!/bin/sh\nexec {!r} -L {!r} -f /dev/null "$@"\n'.format(
                real_tmux, self.socket_name
            ),
        )
        self.fake_codex = self.root / "fake-codex"
        self._write_executable(
            self.fake_codex,
            "#!/usr/bin/env python3\n"
            "import hashlib\n"
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "argv = sys.argv[1:]\n"
            "workspace_bound = (\n"
            "    len(argv) >= 2\n"
            "    and argv[0] == '-C'\n"
            "    and argv[1] == '.'\n"
            ")\n"
            "record = {\n"
            "    'argv_digest': hashlib.sha256('\\0'.join(\n"
            "        ['-C', '<bound-workspace>', *argv[2:]]\n"
            "        if workspace_bound else argv\n"
            "    ).encode('utf-8')).hexdigest(),\n"
            "    'argv_count': len(argv),\n"
            "    'workspace_bound': workspace_bound,\n"
            "    'cwd_digest': hashlib.sha256(os.getcwd().encode('utf-8')).hexdigest(),\n"
            "    'resume_flow': argv[-1:] == ['resume'],\n"
            "}\n"
            "with Path(os.environ['FAKE_CODEX_LOG']).open('a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(record, ensure_ascii=False) + '\\n')\n"
            "while True:\n"
            "    time.sleep(60)\n",
        )

        self.config_path = self.root / "config.json"
        dependency_hashes = {
            "python_binary": hashlib.sha256(
                Path(sys.executable).resolve().read_bytes()
            ).hexdigest(),
            "tmux_binary": hashlib.sha256(self.tmux_shim.read_bytes()).hexdigest(),
            "codex_binary": hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
            "codex_launcher": hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
        }
        self.config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "tmux_binary": str(self.tmux_shim.resolve()),
                    "python_binary": str(Path(sys.executable).resolve()),
                    "codex_binary": str(self.fake_codex.resolve()),
                    "codex_launcher": str(self.fake_codex.resolve()),
                    "codex_home": str(self.codex_home.resolve()),
                    "session_prefix": "codex",
                    "manager_id": self.manager_id,
                    "artifact_hashes": {
                        "internal_launcher": dependency_hashes["codex_launcher"]
                    },
                    "dependency_hashes": dependency_hashes,
                }
            ),
            encoding="utf-8",
        )

        # Do not inherit a real tmux client, Codex home, or any Codex secrets.
        self.environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "FAKE_CODEX_LOG": str(self.log_path),
        }
        coverage_config = os.environ.get("COVERAGE_PROCESS_CONFIG")
        if coverage_config is not None:
            self.environment["COVERAGE_PROCESS_CONFIG"] = coverage_config

    def tearDown(self) -> None:
        # ``kill-server`` is sent only through this test's socket shim.
        if hasattr(self, "tmux_shim"):
            subprocess.run(
                [str(self.tmux_shim), "kill-server"],
                env=getattr(self, "environment", None),
                text=True,
                capture_output=True,
                check=False,
                timeout=5,
            )
        self.temporary_directory.cleanup()

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def manager(
        self,
        *arguments: str,
        cwd: Optional[Path] = None,
        config_path: Optional[Path] = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(MANAGER),
                "--config",
                str(config_path or self.config_path),
                *arguments,
            ],
            cwd=str(cwd or self.project),
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )

    @staticmethod
    def refresh_dependency_hash(config: dict[str, object], key: str) -> None:
        path = Path(str(config[key]))
        hashes = config["dependency_hashes"]
        assert isinstance(hashes, dict)
        hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
        if key == "codex_launcher":
            artifacts = config["artifact_hashes"]
            assert isinstance(artifacts, dict)
            artifacts["internal_launcher"] = hashes[key]

    def tmux(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.tmux_shim), *arguments],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=8,
        )

    def session_id(self, name: str) -> str:
        result = self.tmux("list-sessions", "-F", "#{session_name}\t#{session_id}")
        self.assertEqual(result.returncode, 0, result.stderr)
        for line in result.stdout.splitlines():
            actual_name, session_id = line.split("\t", 1)
            if actual_name == name:
                return session_id
        self.fail("session {!r} was not found in {!r}".format(name, result.stdout))

    def session_identity(self, name: str) -> tuple[str, str, str]:
        result = self.tmux(
            "list-sessions",
            "-F",
            "#{session_name}\t#{session_id}\t#{pid}\t#{start_time}",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for line in result.stdout.splitlines():
            actual_name, session_id, server_pid, server_start_time = line.split("\t")
            if actual_name == name:
                return session_id, server_pid, server_start_time
        self.fail("session {!r} was not found in {!r}".format(name, result.stdout))

    def wait_for_process_exit(self, pid: str) -> bool:
        """Wait until the killed tmux server no longer owns its PID."""
        process_id = int(pid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(process_id, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            time.sleep(0.05)
        return False

    def managed_option_snapshot(self, session_id: str) -> dict[str, str]:
        snapshot: dict[str, str] = {}
        for option_name in (
            "@codex_tmux_create_token",
            "@codex_tmux_schema",
            "@codex_tmux_logical_name",
            "@codex_tmux_start_dir_b64",
            "@codex_tmux_manager",
        ):
            result = self.tmux("show-options", "-qv", "-t", session_id, option_name)
            self.assertEqual(result.returncode, 0, result.stderr)
            snapshot[option_name] = result.stdout
        return snapshot

    def session_guard_present(self, session_id: str) -> bool:
        """Check only the private guard's presence, never its opaque value."""
        result = self.tmux(
            "show-environment",
            "-t",
            session_id,
            "CODEX_TMUX_INTERNAL_GUARD",
        )
        return (
            result.returncode == 0
            and result.stdout.startswith("CODEX_TMUX_INTERNAL_GUARD=")
            and len(result.stdout.strip()) > len("CODEX_TMUX_INTERNAL_GUARD=")
        )

    def create_wrong_guard_legacy_session(
        self, logical_name: str, *, include_wrong_guard: bool = True
    ) -> str:
        """Create legacy-compatible metadata with a nonempty wrong guard."""
        physical_name = "codex-" + logical_name
        created = self.tmux(
            "new-session",
            "-d",
            "-s",
            physical_name,
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(created.returncode, 0, created.stderr)
        session_id = self.session_id(physical_name)
        encoded_directory = base64.urlsafe_b64encode(
            os.fsencode(str(self.project.resolve()))
        ).decode("ascii")
        for option_name, value in (
            ("@codex_tmux_manager", self.manager_id),
            ("@codex_tmux_schema", "1"),
            ("@codex_tmux_logical_name", logical_name),
            ("@codex_tmux_start_dir_b64", encoded_directory),
            ("@codex_tmux_create_token", "a" * 32),
        ):
            updated = self.tmux("set-option", "-t", session_id, option_name, value)
            self.assertEqual(updated.returncode, 0, updated.stderr)
        if include_wrong_guard:
            wrong_guard = "0" * 64
            guarded = self.tmux(
                "set-environment",
                "-t",
                session_id,
                "CODEX_TMUX_INTERNAL_GUARD",
                wrong_guard,
            )
            self.assertEqual(guarded.returncode, 0, guarded.stderr)
            self.assertTrue(self.session_guard_present(session_id))
        else:
            self.assertFalse(self.session_guard_present(session_id))
        return session_id

    def fake_records(self, count: int = 1) -> list[dict[str, object]]:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.log_path.exists():
                records = [
                    json.loads(line)
                    for line in self.log_path.read_text(encoding="utf-8").splitlines()
                    if line
                ]
                if len(records) >= count:
                    return records
            time.sleep(0.05)
        self.fail("fake Codex did not record {} launch(es)".format(count))

    @staticmethod
    def argv_digest(arguments: list[str]) -> str:
        """Match the fixture's non-reversible launch-argument assertion."""
        return hashlib.sha256("\0".join(arguments).encode("utf-8")).hexdigest()

    @staticmethod
    def path_digest(path: Path) -> str:
        return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()

    def registry_directory(self) -> Path:
        directories = list(self.root.glob("sessions-*"))
        self.assertEqual(len(directories), 1, directories)
        return directories[0]

    def registry_record(self, logical_name: str) -> Path:
        return self.registry_directory() / (
            "r-" + logical_name.encode("ascii").hex() + ".json"
        )

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def manager_version(self) -> str:
        result = self.manager("--version")
        self.assert_ok(result)
        return result.stdout.strip()

    def stop_race_config(self, replacement: bool) -> Path:
        """Return a shim that changes the target just before tmux checks it."""
        race_tmux = self.root / (
            "tmux-stop-replacement-race" if replacement else "tmux-stop-rename-race"
        )
        triggered = self.root / "stop-race-triggered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        replacement_command = ""
        if replacement:
            replacement_command = (
                "  {} new-session -d -s codex-alpha -c {} sleep 600\n".format(
                    tmux, shlex.quote(str(self.project))
                )
            )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            "  {} rename-session -t codex-alpha codex-alpha-moved\n"
            "{}"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(triggered)),
                shlex.quote(str(triggered)),
                tmux,
                replacement_command,
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "stop-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config

    def server_restart_stop_config(self) -> tuple[Path, Path, Path]:
        """Pause a stop immediately before its final atomic tmux check."""
        race_tmux = self.root / "tmux-server-restart-stop-race"
        entered = self.root / "server-restart-stop-entered"
        release = self.root / "server-restart-stop-release"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            "  attempts=0\n"
            "  while [ ! -e {} ]; do\n"
            "    attempts=$((attempts + 1))\n"
            '    if [ "$attempts" -gt 250 ]; then exit 97; fi\n'
            "    sleep 0.02\n"
            "  done\n"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(entered)),
                shlex.quote(str(entered)),
                shlex.quote(str(release)),
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "server-restart-stop-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, entered, release

    def server_restart_create_config(self) -> tuple[Path, Path, Path]:
        """Pause a creator after tmux returns its original session identity."""
        race_tmux = self.root / "tmux-server-restart-create-race"
        entered = self.root / "server-restart-create-entered"
        release = self.root / "server-restart-create-release"
        triggered = self.root / "server-restart-create-triggered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "new-session" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            '  output="$({} "$@")"\n'
            "  status=$?\n"
            "  : > {}\n"
            "  attempts=0\n"
            "  while [ ! -e {} ]; do\n"
            "    attempts=$((attempts + 1))\n"
            '    if [ "$attempts" -gt 250 ]; then exit 97; fi\n'
            "    sleep 0.02\n"
            "  done\n"
            "  printf '%s\\n' \"$output\"\n"
            '  exit "$status"\n'
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(triggered)),
                shlex.quote(str(triggered)),
                tmux,
                shlex.quote(str(entered)),
                shlex.quote(str(release)),
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "server-restart-create-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, entered, release

    def server_restart_verification_config(self) -> tuple[Path, Path, Path]:
        """Pause after reading ownership but before the final identity check."""
        race_tmux = self.root / "tmux-server-restart-verification-race"
        entered = self.root / "server-restart-verification-entered"
        release = self.root / "server-restart-verification-release"
        triggered = self.root / "server-restart-verification-triggered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "show-options" ] && '
            '[ "$5" = "@codex_tmux_manager" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            '  output="$({} "$@")"\n'
            "  status=$?\n"
            "  : > {}\n"
            "  attempts=0\n"
            "  while [ ! -e {} ]; do\n"
            "    attempts=$((attempts + 1))\n"
            '    if [ "$attempts" -gt 500 ]; then exit 97; fi\n'
            "    sleep 0.02\n"
            "  done\n"
            "  printf '%s\\n' \"$output\"\n"
            '  exit "$status"\n'
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(triggered)),
                shlex.quote(str(triggered)),
                tmux,
                shlex.quote(str(entered)),
                shlex.quote(str(release)),
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "server-restart-verification-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, entered, release

    def attach_marker_removal_config(self) -> tuple[Path, Path]:
        """Remove ownership immediately before attach's final tmux CAS.

        The branch is replaced with a harmless successful command.  A secure
        condition must instead take its failure branch after the marker removal;
        this avoids requiring a real terminal client to prove no attach occurs.
        """
        race_tmux = self.root / "tmux-attach-marker-removal-race"
        triggered = self.root / "attach-marker-removal-triggered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            "  {} set-option -u -t codex-alpha @codex_tmux_manager\n"
            "  {} set-option -u -t codex-alpha @codex_tmux_schema\n"
            "  {} set-environment -u -t codex-alpha CODEX_TMUX_INTERNAL_GUARD\n"
            '  exec {} if-shell -t "$3" -F "$5" '
            "'display-message -p __codex_tmux_attach_branch__' \"$7\"\n"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(triggered)),
                shlex.quote(str(triggered)),
                tmux,
                tmux,
                tmux,
                tmux,
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "attach-marker-removal-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, triggered

    def stop_guard_removal_config(self) -> tuple[Path, Path]:
        """Remove all ownership metadata immediately before a final stop CAS."""
        race_tmux = self.root / "tmux-stop-guard-removal-race"
        triggered = self.root / "stop-guard-removal-triggered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            race_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ] && [ ! -e {} ]; then\n'
            "  : > {}\n"
            "  {} set-option -u -t codex-alpha @codex_tmux_manager\n"
            "  {} set-option -u -t codex-alpha @codex_tmux_schema\n"
            "  {} set-environment -u -t codex-alpha CODEX_TMUX_INTERNAL_GUARD\n"
            '  exec {} if-shell -t "$3" -F "$5" '
            "'display-message -p __codex_tmux_stop_branch__' \"$7\"\n"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(triggered)),
                shlex.quote(str(triggered)),
                tmux,
                tmux,
                tmux,
                tmux,
                tmux,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(race_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        race_config = self.root / "stop-guard-removal-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, triggered

    def exact_target_config(self) -> Path:
        """Require each ownership-tag CAS to target the returned session ID."""
        target_check_tmux = self.root / "tmux-exact-target-check"
        target_log = self.root / "ownership-tag-targets"
        self.ownership_tag_target_log = target_log
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            target_check_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ]; then\n'
            '  case "$6" in\n'
            "    set-option*)\n"
            '      if [ "$3" != {} ]; then\n'
            '        echo "ownership tag CAS did not use the returned session ID: $3" >&2\n'
            "        exit 93\n"
            "      fi\n"
            "      printf x >> {}\n"
            "      ;;\n"
            "  esac\n"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote("$0"), shlex.quote(str(target_log)), tmux
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(target_check_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        target_check_config = self.root / "exact-target-config.json"
        target_check_config.write_text(json.dumps(config), encoding="utf-8")
        return target_check_config

    def test_list_with_no_server_is_empty(self) -> None:
        result = self.manager("list")

        self.assert_ok(result)
        self.assertEqual(result.stdout, "No managed Codex tmux sessions are running.\n")
        self.assertEqual(list(self.root.glob("sessions-*")), [])
        machine_result = self.manager("list", "--json-v1")
        self.assert_ok(machine_result)
        self.assertEqual(
            json.loads(machine_result.stdout),
            {
                "schema_version": 1,
                "manager_version": self.manager_version(),
                "namespace": {
                    "manager_id": self.manager_id,
                    "session_prefix": "codex",
                },
                "sessions": [],
            },
        )
        self.assertEqual(list(self.root.glob("sessions-*")), [])
        self.assert_ok(self.manager("--status", "missing", "--json-v1"))
        self.assert_ok(self.manager("doctor"))
        self.assertEqual(list(self.root.glob("sessions-*")), [])
        self.assertEqual(self.tmux("has-session", "-t", "codex").returncode, 1)

    def test_namespace_envelope_never_contacts_tmux_or_registry(self) -> None:
        forbidden_tmux = self.root / "tmux-namespace-forbidden"
        self._write_executable(
            forbidden_tmux,
            "#!/bin/sh\necho 'namespace unexpectedly contacted tmux' >&2\nexit 97\n",
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(forbidden_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        namespace_config = self.root / "namespace-config.json"
        namespace_config.write_text(json.dumps(config), encoding="utf-8")

        result = self.manager("--namespace", "--json-v1", config_path=namespace_config)

        self.assert_ok(result)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "schema_version": 1,
                "manager_version": self.manager_version(),
                "namespace": {
                    "manager_id": self.manager_id,
                    "session_prefix": "codex",
                },
            },
        )
        self.assertNotIn("sessions", result.stdout)
        self.assertNotIn(str(self.project), result.stdout)
        self.assertEqual(list(self.root.glob("sessions-*")), [])

    def test_help_and_version_do_not_require_config(self) -> None:
        missing = self.root / "missing.json"
        help_result = subprocess.run(
            [sys.executable, str(MANAGER), "--config", str(missing), "help"],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("codex-tmux list", help_result.stdout)

        version_result = subprocess.run(
            [sys.executable, str(MANAGER), "--version"],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(version_result.returncode, 0, version_result.stderr)
        self.assertRegex(version_result.stdout, r"^\d+\.\d+\.\d+\n$")

    def test_doctor_reports_pinned_binary_and_account_home(self) -> None:
        result = self.manager("doctor")

        self.assert_ok(result)
        self.assertIn("Codex binary: " + str(self.fake_codex), result.stdout)
        self.assertIn("Codex account home: " + str(self.codex_home), result.stdout)

    def test_runtime_rejects_dependency_hash_drift_and_invalid_manifest(self) -> None:
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        hashes = config["dependency_hashes"]
        self.assertIsInstance(hashes, dict)
        hashes["python_binary"] = "0" * 64
        hash_drift = self.root / "python-hash-drift.json"
        hash_drift.write_text(json.dumps(config), encoding="utf-8")

        drift = self.manager("list", config_path=hash_drift)

        self.assertEqual(drift.returncode, 1)
        self.assertIn("configured Python interpreter hash", drift.stderr)

        config.pop("dependency_hashes")
        invalid = self.root / "missing-dependency-hashes.json"
        invalid.write_text(json.dumps(config), encoding="utf-8")

        malformed = self.manager("list", config_path=invalid)

        self.assertEqual(malformed.returncode, 1)
        self.assertIn("config dependency_hashes is invalid", malformed.stderr)

    def test_runtime_rejects_dependency_permission_drift(self) -> None:
        original_mode = stat.S_IMODE(self.tmux_shim.stat().st_mode)
        try:
            self.tmux_shim.chmod(original_mode | stat.S_IWGRP)
            writable_leaf = self.manager("list")
        finally:
            self.tmux_shim.chmod(original_mode)

        self.assertEqual(writable_leaf.returncode, 1)
        self.assertIn("tmux path is writable by another account", writable_leaf.stderr)

        writable_parent = self.root / "group-writable-dependencies"
        writable_parent.mkdir()
        writable_parent.chmod(0o770)
        nested_tmux = writable_parent / "tmux"
        self._write_executable(nested_tmux, self.tmux_shim.read_text(encoding="utf-8"))
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(nested_tmux.resolve())
        self.refresh_dependency_hash(config, "tmux_binary")
        unsafe_parent_config = self.root / "unsafe-parent.json"
        unsafe_parent_config.write_text(json.dumps(config), encoding="utf-8")

        writable_ancestor = self.manager("list", config_path=unsafe_parent_config)

        self.assertEqual(writable_ancestor.returncode, 1)
        self.assertIn(
            "tmux path is writable by another account", writable_ancestor.stderr
        )

    def test_preflight_codex_revalidates_account_home_trust(self) -> None:
        """Account-home ownership and path trust must not drift after install."""
        module_name = "codex_tmux_home_preflight_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            base_config = module.load_config(self.config_path)

            def manager_for(codex_home: Path):
                return module.SessionManager(
                    module.Config(
                        path=base_config.path,
                        path_device=base_config.path_device,
                        path_inode=base_config.path_inode,
                        tmux_binary=base_config.tmux_binary,
                        python_binary=base_config.python_binary,
                        codex_binary=base_config.codex_binary,
                        codex_launcher=base_config.codex_launcher,
                        codex_home=codex_home,
                        dependency_hashes=base_config.dependency_hashes,
                        session_prefix=base_config.session_prefix,
                        manager_id=base_config.manager_id,
                        default_directory=base_config.default_directory,
                    )
                )

            manager = manager_for(self.codex_home)
            original_mode = stat.S_IMODE(self.codex_home.stat().st_mode)
            for mode in (0o770, 0o707):
                with self.subTest(mode=oct(mode)):
                    try:
                        self.codex_home.chmod(mode)
                        with mock.patch.object(manager, "preflight_dependency"):
                            with self.assertRaisesRegex(
                                module.ManagerError,
                                "pinned Codex account home path is writable by another account",
                            ):
                                manager.preflight_codex()
                    finally:
                        self.codex_home.chmod(original_mode)

            unsafe_parent = self.root / "unsafe-codex-home-parent"
            unsafe_parent.mkdir(mode=0o700)
            nested_home = unsafe_parent / "codex-account"
            nested_home.mkdir(mode=0o700)
            unsafe_parent.chmod(0o770)
            try:
                nested_manager = manager_for(nested_home)
                with mock.patch.object(nested_manager, "preflight_dependency"):
                    with self.assertRaisesRegex(
                        module.ManagerError,
                        "pinned Codex account home path is writable by another account",
                    ):
                        nested_manager.preflight_codex()
            finally:
                unsafe_parent.chmod(0o700)

            target_descriptor: list[Optional[int]] = [None]
            original_open = module.os.open
            original_fstat = module.os.fstat

            def capture_home_descriptor(*args: object, **kwargs: object) -> int:
                descriptor = original_open(*args, **kwargs)
                if Path(args[0]) == self.codex_home:
                    target_descriptor[0] = descriptor
                return descriptor

            def wrong_owner_fstat(descriptor: int) -> object:
                metadata = original_fstat(descriptor)
                if descriptor == target_descriptor[0]:
                    return mock.Mock(
                        st_mode=metadata.st_mode,
                        st_uid=os.getuid() + 1,
                        st_dev=metadata.st_dev,
                        st_ino=metadata.st_ino,
                    )
                return metadata

            with (
                mock.patch.object(
                    module.os, "open", side_effect=capture_home_descriptor
                ),
                mock.patch.object(module.os, "fstat", side_effect=wrong_owner_fstat),
                mock.patch.object(manager, "preflight_dependency"),
            ):
                with self.assertRaisesRegex(
                    module.ManagerError, "pinned Codex account home path is unsafe"
                ):
                    manager.preflight_codex()
        finally:
            sys.modules.pop(module_name, None)

    def test_runtime_rejects_launcher_tampering_and_tmux_downgrade(self) -> None:
        launcher = self.root / "pinned-launcher"
        self._write_executable(
            launcher,
            "#!/bin/sh\nexec '{}' \"$@\"\n".format(self.fake_codex),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["codex_launcher"] = str(launcher)
        self.refresh_dependency_hash(config, "codex_launcher")
        launcher.write_text("#!/bin/sh\necho tampered >&2\n", encoding="utf-8")
        launcher.chmod(0o700)
        launcher_drift = self.root / "launcher-hash-drift.json"
        launcher_drift.write_text(json.dumps(config), encoding="utf-8")

        drift = self.manager("doctor", config_path=launcher_drift)

        self.assertEqual(drift.returncode, 1)
        self.assertIn("Codex account launcher hash", drift.stderr)

        old_tmux = self.root / "tmux-3.1b"
        self._write_executable(old_tmux, "#!/bin/sh\necho 'tmux 3.1b'\n")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(old_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        old_tmux_config = self.root / "tmux-3.1b.json"
        old_tmux_config.write_text(json.dumps(config), encoding="utf-8")

        downgraded = self.manager("list", config_path=old_tmux_config)

        self.assertEqual(downgraded.returncode, 1)
        self.assertIn("tmux >= 3.1c is required", downgraded.stderr)

    def test_runtime_accepts_exact_supported_tmux_floor(self) -> None:
        floor_tmux = self.root / "tmux-3.1c"
        self._write_executable(
            floor_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "-V" ]; then echo \'tmux 3.1c\'; exit 0; fi\n'
            'exec {} "$@"\n'.format(shlex.quote(str(self.tmux_shim))),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(floor_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        floor_config = self.root / "tmux-3.1c.json"
        floor_config.write_text(json.dumps(config), encoding="utf-8")

        result = self.manager("list", config_path=floor_config)

        self.assert_ok(result)

    def test_runtime_accepts_supported_tmux_next_version_format(self) -> None:
        next_tmux = self.root / "tmux-next-3.6"
        self._write_executable(
            next_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "-V" ]; then echo \'tmux next-3.6\'; exit 0; fi\n'
            'exec {} "$@"\n'.format(shlex.quote(str(self.tmux_shim))),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(next_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        next_tmux_config = self.root / "tmux-next-3.6.json"
        next_tmux_config.write_text(json.dumps(config), encoding="utf-8")

        result = self.manager("list", config_path=next_tmux_config)

        self.assert_ok(result)

    def test_runtime_rejects_prerelease_at_minimum_tmux_boundary(self) -> None:
        for index, output in enumerate(
            (
                "tmux 3.1",
                "tmux 3.1a",
                "tmux 3.1b",
                "tmux 3.1-rc",
                "tmux 3.1-rc1",
                "tmux next-3.1",
            )
        ):
            with self.subTest(output=output):
                prerelease_tmux = self.root / "tmux-minimum-prerelease-{}".format(index)
                self._write_executable(
                    prerelease_tmux,
                    "#!/bin/sh\n"
                    'if [ "$1" = "-V" ]; then printf \'{}\\n\'; exit 0; fi\n'
                    'exec {} "$@"\n'.format(output, shlex.quote(str(self.tmux_shim))),
                )
                config = json.loads(self.config_path.read_text(encoding="utf-8"))
                config["tmux_binary"] = str(prerelease_tmux)
                self.refresh_dependency_hash(config, "tmux_binary")
                config_path = self.root / "tmux-minimum-prerelease-{}.json".format(
                    index
                )
                config_path.write_text(json.dumps(config), encoding="utf-8")

                result = self.manager("list", config_path=config_path)

                self.assertEqual(result.returncode, 1)
                self.assertIn("tmux >= 3.1c is required", result.stderr)

    def test_invalid_pinned_binary_fails_mutations_before_any_launch(self) -> None:
        cases: list[tuple[str, object, str]] = [
            ("missing", None, "config field 'codex_binary'"),
            (
                "relative",
                "not-an-absolute-binary",
                "config field 'codex_binary' must be a canonical absolute path",
            ),
            (
                "removed",
                str(self.root / "removed-pinned-codex"),
                "pinned Codex binary is not executable",
            ),
        ]
        commands = {
            "start": ("start", "blocked-start", str(self.project)),
            "open": ("open", "blocked-open", str(self.project)),
            "reopen": ("reopen", "blocked-reopen"),
        }
        for case_name, binary, expected in cases:
            for command_name, arguments in commands.items():
                with self.subTest(case=case_name, command=command_name):
                    config = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if binary is None:
                        config.pop("codex_binary")
                    else:
                        config["codex_binary"] = binary
                    config_path = self.root / (
                        "invalid-pinned-{}-{}.json".format(case_name, command_name)
                    )
                    config_path.write_text(json.dumps(config), encoding="utf-8")
                    result = self.manager(*arguments, config_path=config_path)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(expected, result.stderr)
                    self.assertFalse(self.log_path.exists())
                    self.assertEqual(
                        self.tmux(
                            "has-session", "-t", "=codex-" + arguments[1]
                        ).returncode,
                        1,
                    )
                    self.assertEqual(list(self.root.glob("sessions-*")), [])

    def test_detached_create_reuse_list_json_stop_and_marker(self) -> None:
        payload = [
            "--model",
            "gpt-5",
            "two words",
            "*?[x]",
            ";not-a-command",
            ";",
            "tail;",
            r"backslash\;",
            "line one\nline two",
            "#literal-comment",
            "$HOME",
            "~literal-home",
            'a"quote',
        ]
        sentinel = self.root / "shell-evaluation-sentinel"
        payload.append("$(touch {})".format(sentinel))

        created = self.manager("start", "alpha", str(self.project), "--", *payload)
        self.assert_ok(created)
        self.assertIn("Started detached session: alpha", created.stdout)
        session_id = self.session_id("codex-alpha")
        attached = self.tmux(
            "display-message", "-p", "-t", session_id, "#{session_attached}"
        )
        self.assertEqual(attached.stdout, "0\n")
        for option, expected in (
            ("@codex_tmux_manager", self.manager_id),
            ("@codex_tmux_schema", "1"),
            ("@codex_tmux_logical_name", "alpha"),
            (
                "@codex_tmux_start_dir_b64",
                base64.urlsafe_b64encode(
                    os.fsencode(str(self.project.resolve()))
                ).decode("ascii"),
            ),
        ):
            option_result = self.tmux("show-options", "-qv", "-t", session_id, option)
            self.assertEqual(option_result.stdout, expected + "\n")
        legacy_raw_directory = self.tmux(
            "show-options", "-qv", "-t", session_id, "@codex_tmux_start_dir"
        )
        self.assertEqual(legacy_raw_directory.stdout, "")
        create_token = self.tmux(
            "show-options", "-qv", "-t", session_id, "@codex_tmux_create_token"
        )
        self.assertRegex(create_token.stdout, r"^[0-9a-f]{32}\n$")
        self.assertTrue(self.session_guard_present(session_id))

        records = self.fake_records()
        self.assertEqual(
            records,
            [
                {
                    "argv_digest": self.argv_digest(
                        ["-C", "<bound-workspace>", *payload]
                    ),
                    "argv_count": len(payload) + 2,
                    "workspace_bound": True,
                    "cwd_digest": self.path_digest(self.project),
                    "resume_flow": False,
                }
            ],
        )
        self.assertFalse(
            sentinel.exists(), "Codex arguments must not be shell-evaluated"
        )

        reused = self.manager("start", "alpha", str(self.root), "--", "--different")
        self.assert_ok(reused)
        self.assertEqual(reused.stdout, "Session already exists: alpha\n")
        self.assertEqual(self.fake_records(), records)

        listed = self.manager("list")
        self.assert_ok(listed)
        self.assertIn("alpha", listed.stdout)
        self.assertIn("detached", listed.stdout)
        self.assertIn(str(self.project.resolve()), listed.stdout)

        listed_json = self.manager("list", "--json")
        self.assert_ok(listed_json)
        self.assertEqual(
            json.loads(listed_json.stdout),
            [
                {
                    "name": "alpha",
                    "state": "detached",
                    "path": str(self.project.resolve()),
                }
            ],
        )

        listed_v1 = self.manager("list", "--json-v1")
        self.assert_ok(listed_v1)
        self.assertEqual(
            json.loads(listed_v1.stdout),
            {
                "schema_version": 1,
                "manager_version": self.manager_version(),
                "namespace": {
                    "manager_id": self.manager_id,
                    "session_prefix": "codex",
                },
                "sessions": [
                    {
                        "name": "alpha",
                        "state": "detached",
                        "path": str(self.project.resolve()),
                    }
                ],
            },
        )

        managed_status = self.manager("--status", "alpha", "--json-v1")
        self.assert_ok(managed_status)
        self.assertEqual(
            json.loads(managed_status.stdout)["session"],
            {
                "name": "alpha",
                "status": "managed",
                "state": "detached",
                "path": str(self.project.resolve()),
            },
        )

        absent_status = self.manager("--status", "missing", "--json-v1")
        self.assert_ok(absent_status)
        self.assertEqual(
            json.loads(absent_status.stdout)["session"],
            {"name": "missing", "status": "absent"},
        )

        stopped = self.manager("stop", "alpha")
        self.assert_ok(stopped)
        self.assertEqual(stopped.stdout, "Stopped session: alpha\n")
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 1)
        self.assertEqual(
            json.loads(self.manager("list", "--json").stdout),
            [],
        )
        self.assertEqual(
            json.loads(self.manager("list", "--json-v1").stdout)["sessions"],
            [
                {
                    "name": "alpha",
                    "state": "closed",
                    "path": str(self.project.resolve()),
                }
            ],
        )
        closed_status = self.manager("--status", "alpha", "--json-v1")
        self.assert_ok(closed_status)
        self.assertEqual(
            json.loads(closed_status.stdout)["session"],
            {
                "name": "alpha",
                "status": "recorded",
                "state": "closed",
                "path": str(self.project.resolve()),
            },
        )

    def test_creation_uses_returned_session_id_for_ownership_tags(self) -> None:
        result = self.manager(
            "start",
            "exact",
            str(self.project),
            config_path=self.exact_target_config(),
        )

        self.assert_ok(result)
        self.assertEqual(self.session_id("codex-exact"), "$0")
        self.assertEqual(
            self.ownership_tag_target_log.read_text(encoding="utf-8"), "x" * 5
        )

    def test_multiple_attached_clients_are_valid_session_metadata(self) -> None:
        self.assert_ok(self.manager("start", "multi", str(self.project)))
        session_id = self.session_id("codex-multi")
        clients: list[subprocess.Popen[str]] = []
        try:
            for _ in range(2):
                clients.append(
                    subprocess.Popen(
                        [
                            str(self.tmux_shim),
                            "-C",
                            "attach-session",
                            "-t",
                            session_id,
                        ],
                        env=self.environment,
                        text=True,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                    )
                )
            deadline = time.monotonic() + 8
            while True:
                attached = self.tmux(
                    "display-message",
                    "-p",
                    "-t",
                    session_id,
                    "#{session_attached}",
                )
                if attached.stdout == "2\n":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

            listed = self.manager("list")
            self.assert_ok(listed)
            self.assertIn("multi", listed.stdout)
            self.assertIn("attached", listed.stdout)
            self.assert_ok(self.manager("stop", "multi"))
        finally:
            for client in clients:
                if client.poll() is None:
                    client.terminate()
                client.communicate(timeout=3)

    def test_after_new_session_hook_rename_fails_without_leaving_an_orphan(
        self,
    ) -> None:
        sentinel = self.tmux(
            "new-session",
            "-d",
            "-s",
            "sentinel",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(sentinel.returncode, 0, sentinel.stderr)
        hook = self.tmux(
            "set-hook",
            "-g",
            "after-new-session",
            "rename-session codex-hook-renamed",
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)

        result = self.manager("start", "hook", str(self.project))

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "codex-tmux: new session name changed during creation\n",
        )
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-hook").returncode,
            1,
        )
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-hook-renamed").returncode,
            1,
        )
        self.assertEqual(
            self.manager("list").stdout,
            "No managed Codex tmux sessions are running.\n",
        )

    def test_config_schema_version_rejects_boolean_true(self) -> None:
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["schema_version"] = True
        invalid_config = self.root / "boolean-schema-version.json"
        invalid_config.write_text(json.dumps(config), encoding="utf-8")

        result = self.manager("list", config_path=invalid_config)

        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported or missing config schema_version", result.stderr)

    def test_reserved_name_error_uses_codex_tmux_open_usage(self) -> None:
        module_name = "codex_tmux_test_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            self.assertNotIn("status", module.RESERVED)
            module.load_config = lambda path: object()
            opened: list[tuple[str, object, object, bool]] = []

            class FakeManager:
                def __init__(self, config: object) -> None:
                    self.config = config

                def preflight_tmux_and_python(
                    self, *, probe_tmux_version: bool = True
                ) -> None:
                    del probe_tmux_version

                def open_session(
                    self,
                    name: str,
                    directory: object,
                    codex_args: object = (),
                    *,
                    allow_prefix_alias: bool = True,
                ) -> None:
                    opened.append((name, directory, codex_args, allow_prefix_alias))

            module.SessionManager = FakeManager
            self.assertEqual(module.run(["status"]), 0)
            self.assertEqual(opened, [("status", None, [], True)])
            self.assertEqual(module.run(["open", "codex-status"]), 0)
            self.assertEqual(
                opened,
                [
                    ("status", None, [], True),
                    ("codex-status", None, [], False),
                ],
            )
            module.RESERVED.add("reserved-name")
            with self.assertRaises(module.ManagerError) as raised:
                module.run(["reserved-name"])
        finally:
            sys.modules.pop(module_name, None)

        self.assertEqual(
            str(raised.exception),
            "reserved names require 'codex-tmux open NAME [DIR]'",
        )

    def test_stop_all_leaves_foreign_session_running(self) -> None:
        for name in ("first", "second"):
            self.assert_ok(self.manager("start", name, str(self.project)))
        foreign = self.tmux(
            "new-session",
            "-d",
            "-s",
            "codex-foreign",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)

        stopped = self.manager("stop-all", "--yes")
        self.assert_ok(stopped)
        self.assertIn("Sessions to stop:", stopped.stdout)
        self.assertIn("Stopped 2 managed sessions.", stopped.stdout)
        self.assertEqual(self.tmux("has-session", "-t", "codex-first").returncode, 1)
        self.assertEqual(self.tmux("has-session", "-t", "codex-second").returncode, 1)
        self.assertEqual(self.tmux("has-session", "-t", "codex-foreign").returncode, 0)

    def test_stop_refuses_a_session_renamed_before_the_atomic_kill_check(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_id = self.session_id("codex-alpha")

        stopped = self.manager(
            "stop", "alpha", config_path=self.stop_race_config(replacement=False)
        )

        self.assertEqual(stopped.returncode, 1)
        self.assertIn("could not stop session: alpha", stopped.stderr)
        self.assertEqual(self.session_id("codex-alpha-moved"), original_id)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 1)

    def test_stop_refuses_a_foreign_replacement_before_the_atomic_kill_check(
        self,
    ) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_id = self.session_id("codex-alpha")

        stopped = self.manager(
            "stop", "alpha", config_path=self.stop_race_config(replacement=True)
        )

        self.assertEqual(stopped.returncode, 1)
        self.assertIn("could not stop session: alpha", stopped.stderr)
        self.assertEqual(self.session_id("codex-alpha-moved"), original_id)
        replacement_id = self.session_id("codex-alpha")
        self.assertNotEqual(replacement_id, original_id)
        self.assertEqual(
            self.tmux(
                "show-options", "-qv", "-t", replacement_id, "@codex_tmux_manager"
            ).stdout,
            "",
        )

    def test_stop_all_reports_a_replaced_snapshot_without_killing_it(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_id = self.session_id("codex-alpha")

        stopped = self.manager(
            "stop-all", "--yes", config_path=self.stop_race_config(replacement=True)
        )

        self.assertEqual(stopped.returncode, 1)
        self.assertIn("partial stop: 0 stopped, 1 failed", stopped.stderr)
        self.assertEqual(self.session_id("codex-alpha-moved"), original_id)
        replacement_id = self.session_id("codex-alpha")
        self.assertNotEqual(replacement_id, original_id)
        self.assertEqual(
            self.tmux(
                "show-options", "-qv", "-t", replacement_id, "@codex_tmux_manager"
            ).stdout,
            "",
        )

    def test_stop_refuses_reused_session_id_after_tmux_server_restart(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_identity = self.session_identity("codex-alpha")
        race_config, entered, release = self.server_restart_stop_config()

        with ThreadPoolExecutor(max_workers=1) as executor:
            stopped_future = executor.submit(
                self.manager,
                "stop",
                "alpha",
                config_path=race_config,
            )
            deadline = time.monotonic() + 8
            while not entered.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

            killed_server = self.tmux("kill-server")
            self.assertEqual(killed_server.returncode, 0, killed_server.stderr)
            self.assert_ok(self.manager("start", "alpha", str(self.project)))
            replacement_identity = self.session_identity("codex-alpha")
            release.touch()
            stopped = stopped_future.result(timeout=15)

        self.assertEqual(original_identity[0], replacement_identity[0])
        self.assertNotEqual(original_identity[1:], replacement_identity[1:])
        self.assertEqual(stopped.returncode, 1)
        self.assertIn("could not stop session: alpha", stopped.stderr)
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-alpha").returncode,
            0,
        )
        self.assertEqual(self.session_identity("codex-alpha"), replacement_identity)
        self.assertEqual(len(self.fake_records(count=2)), 2)

    def test_creator_cannot_tag_or_clean_reused_id_after_server_restart(self) -> None:
        race_config, entered, release = self.server_restart_create_config()

        with ThreadPoolExecutor(max_workers=1) as executor:
            original_future = executor.submit(
                self.manager,
                "start",
                "alpha",
                str(self.project),
                config_path=race_config,
            )
            deadline = time.monotonic() + 8
            while not entered.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

            original_identity = self.session_identity("codex-alpha")
            killed_server = self.tmux("kill-server")
            self.assertEqual(killed_server.returncode, 0, killed_server.stderr)

            self.assert_ok(self.manager("start", "beta", str(self.project)))
            replacement_identity = self.session_identity("codex-beta")
            replacement_options = self.managed_option_snapshot(replacement_identity[0])
            release.touch()
            original = original_future.result(timeout=15)

        self.assertEqual(original_identity[0], replacement_identity[0])
        self.assertNotEqual(original_identity[1:], replacement_identity[1:])
        self.assertEqual(original.returncode, 1)
        self.assertIn(
            "failed to set a new session ownership marker",
            original.stderr,
        )
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 1)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-beta").returncode, 0)
        self.assertEqual(self.session_identity("codex-beta"), replacement_identity)
        self.assertEqual(
            self.managed_option_snapshot(replacement_identity[0]),
            replacement_options,
        )

    def test_reuse_verification_rejects_restarted_unmanaged_session(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_identity = self.session_identity("codex-alpha")
        race_config, entered, release = self.server_restart_verification_config()

        with ThreadPoolExecutor(max_workers=1) as executor:
            reused_future = executor.submit(
                self.manager,
                "start",
                "alpha",
                str(self.project),
                config_path=race_config,
            )
            deadline = time.monotonic() + 8
            while not entered.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

            killed_server = self.tmux("kill-server")
            self.assertEqual(killed_server.returncode, 0, killed_server.stderr)
            self.assertTrue(self.wait_for_process_exit(original_identity[1]))
            foreign = self.tmux(
                "new-session",
                "-d",
                "-s",
                "codex-alpha",
                "-c",
                str(self.project),
                "sleep",
                "600",
            )
            self.assertEqual(foreign.returncode, 0, foreign.stderr)
            replacement_identity = self.session_identity("codex-alpha")
            release.touch()
            reused = reused_future.result(timeout=15)

        self.assertEqual(original_identity[0], replacement_identity[0])
        self.assertNotEqual(original_identity[1:], replacement_identity[1:])
        self.assertEqual(reused.returncode, 1)
        self.assertIn(
            "an unmanaged tmux session already uses the name: codex-alpha",
            reused.stderr,
        )
        self.assertNotIn("Session already exists", reused.stdout)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 0)
        self.assertEqual(self.session_identity("codex-alpha"), replacement_identity)
        replacement_manager = self.tmux(
            "show-options",
            "-qv",
            "-t",
            replacement_identity[0],
            "@codex_tmux_manager",
        )
        self.assertEqual(replacement_manager.returncode, 0, replacement_manager.stderr)
        self.assertEqual(replacement_manager.stdout, "")

    def test_tmux_listing_errors_are_not_reported_as_an_empty_server(self) -> None:
        failing_tmux = self.root / "tmux-permission-error"
        self._write_executable(
            failing_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "-V" ]; then echo \'tmux 3.4\'; exit 0; fi\n'
            "echo 'permission denied opening tmux socket' >&2\n"
            "exit 1\n",
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(failing_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        broken_config = self.root / "broken-config.json"
        broken_config.write_text(json.dumps(config), encoding="utf-8")

        result = subprocess.run(
            [sys.executable, str(MANAGER), "--config", str(broken_config), "list"],
            cwd=str(self.project),
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("tmux session inventory failed", result.stderr)
        self.assertNotIn("permission denied", result.stderr)
        self.assertNotIn("No managed", result.stdout)

    def test_foreign_collision_and_missing_ownership_marker_are_refused(self) -> None:
        foreign = self.tmux(
            "new-session",
            "-d",
            "-s",
            "codex-foreign",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)
        collision = self.manager("start", "foreign", str(self.project))
        self.assertEqual(collision.returncode, 1)
        self.assertIn(
            "unmanaged tmux session already uses the name: codex-foreign",
            collision.stderr,
        )
        self.assertEqual(self.tmux("has-session", "-t", "codex-foreign").returncode, 0)

        self.assert_ok(self.manager("start", "owned", str(self.project)))
        owned_id = self.session_id("codex-owned")
        removed = self.tmux("set-option", "-u", "-t", owned_id, "@codex_tmux_manager")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        refused = self.manager("stop", "owned")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refusing to stop unmanaged session: codex-owned", refused.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "codex-owned").returncode, 0)

    def test_missing_or_incompatible_session_schema_is_never_adopted(self) -> None:
        for logical_name, schema in (("schema-missing", None), ("schema-wrong", "2")):
            with self.subTest(logical_name=logical_name, schema=schema):
                physical_name = "codex-" + logical_name
                created = self.tmux(
                    "new-session",
                    "-d",
                    "-s",
                    physical_name,
                    "-c",
                    str(self.project),
                    "sleep",
                    "600",
                )
                self.assertEqual(created.returncode, 0, created.stderr)
                session_id = self.session_id(physical_name)
                marked = self.tmux(
                    "set-option",
                    "-q",
                    "-t",
                    session_id,
                    "@codex_tmux_manager",
                    self.manager_id,
                )
                self.assertEqual(marked.returncode, 0, marked.stderr)
                if schema is not None:
                    schema_result = self.tmux(
                        "set-option",
                        "-q",
                        "-t",
                        session_id,
                        "@codex_tmux_schema",
                        schema,
                    )
                    self.assertEqual(schema_result.returncode, 0, schema_result.stderr)

                listed = json.loads(self.manager("list", "--json-v1").stdout)
                self.assertNotIn(
                    logical_name,
                    [item["name"] for item in listed["sessions"]],
                )
                status = self.manager("--status", logical_name, "--json-v1")
                self.assert_ok(status)
                self.assertEqual(
                    json.loads(status.stdout)["session"],
                    {"name": logical_name, "status": "occupied"},
                )

                collision = self.manager("start", logical_name, str(self.project))
                self.assertEqual(collision.returncode, 1)
                self.assertIn("unmanaged tmux session", collision.stderr)

                refused = self.manager("stop", logical_name)
                self.assertEqual(refused.returncode, 1)
                self.assertIn("refusing to stop unmanaged session", refused.stderr)
                self.assertEqual(
                    self.tmux("has-session", "-t", "=" + physical_name).returncode,
                    0,
                )

    def test_window_option_cannot_hide_valid_session_ownership(self) -> None:
        self.assert_ok(self.manager("start", "shadow-valid", str(self.project)))
        session_id = self.session_id("codex-shadow-valid")
        shadowed = self.tmux(
            "set-window-option",
            "-t",
            session_id,
            "@codex_tmux_manager",
            "different-manager",
        )
        self.assertEqual(shadowed.returncode, 0, shadowed.stderr)

        stopped = self.manager("stop", "shadow-valid")

        self.assert_ok(stopped)
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-shadow-valid").returncode,
            1,
        )

    def test_window_option_cannot_forge_missing_session_ownership(self) -> None:
        self.assert_ok(self.manager("start", "shadow-foreign", str(self.project)))
        session_id = self.session_id("codex-shadow-foreign")
        shadowed = self.tmux(
            "set-window-option",
            "-t",
            session_id,
            "@codex_tmux_manager",
            self.manager_id,
        )
        self.assertEqual(shadowed.returncode, 0, shadowed.stderr)
        removed = self.tmux("set-option", "-u", "-t", session_id, "@codex_tmux_manager")
        self.assertEqual(removed.returncode, 0, removed.stderr)

        stopped = self.manager("stop", "shadow-foreign")

        self.assertEqual(stopped.returncode, 1)
        self.assertIn(
            "refusing to stop unmanaged session: codex-shadow-foreign",
            stopped.stderr,
        )
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-shadow-foreign").returncode,
            0,
        )

    def test_explicit_names_reject_prefix_aliases(self) -> None:
        default = self.manager("start", "default", str(self.project))
        self.assert_ok(default)
        self.assertIn("default", default.stdout)
        self.assertEqual(self.session_id("codex"), self.session_id("codex"))

        logical = self.manager("start", "acme-task", str(self.project))
        self.assert_ok(logical)
        self.session_id("codex-acme-task")

        for arguments in (
            ("start", "codex", str(self.project)),
            ("start", "codex-acme-task", str(self.project)),
            ("--status", "codex", "--json-v1"),
            ("--status", "codex-acme-task", "--json-v1"),
            ("stop", "codex-acme-task"),
        ):
            with self.subTest(arguments=arguments):
                result = self.manager(*arguments)
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    "explicit session names must be logical names", result.stderr
                )

        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-acme-task").returncode, 0
        )

        module_name = "codex_tmux_legacy_name_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            config_stat = self.config_path.stat()
            stored_config = json.loads(self.config_path.read_text(encoding="utf-8"))
            stored_hashes = stored_config["dependency_hashes"]
            self.assertIsInstance(stored_hashes, dict)
            manager = module.SessionManager(
                module.Config(
                    path=self.config_path,
                    path_device=config_stat.st_dev,
                    path_inode=config_stat.st_ino,
                    tmux_binary=self.tmux_shim,
                    python_binary=Path(sys.executable).resolve(),
                    codex_binary=self.fake_codex,
                    codex_launcher=self.fake_codex,
                    codex_home=self.codex_home,
                    dependency_hashes=dict(stored_hashes),
                    session_prefix="codex",
                    manager_id=self.manager_id,
                    default_directory=None,
                )
            )
            self.assertEqual(manager.validate_name("codex"), "default")
            self.assertEqual(manager.validate_name("codex-acme-task"), "acme-task")
            for physical_alias in ("codex", "codex-acme-task"):
                with self.assertRaises(module.ManagerError):
                    manager.validate_name(physical_alias, allow_prefix_alias=False)
        finally:
            sys.modules.pop(module_name, None)

        for invalid in (
            "-leading",
            "has space",
            "이름",
            "bad\nname",
            "bad\x1bname",
            "x" * 41,
        ):
            with self.subTest(invalid=repr(invalid)):
                result = self.manager("start", invalid, str(self.project))
                self.assertEqual(result.returncode, 1)
                self.assertIn("session names must start", result.stderr)

    def test_cli_boundary_sanitizes_unhandled_os_errors(self) -> None:
        module_name = "codex_tmux_os_error_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)

            def fail_with_hostile_os_error(_: object) -> int:
                raise OSError("/private/secret\\x1b[31m\\nleak")

            captured = io.StringIO()
            original_argv = module.sys.argv
            original_stderr = module.sys.stderr
            original_run = module.run
            try:
                module.run = fail_with_hostile_os_error
                module.sys.argv = ["codex-tmux"]
                module.sys.stderr = captured
                self.assertEqual(module.main(), 1)
            finally:
                module.run = original_run
                module.sys.argv = original_argv
                module.sys.stderr = original_stderr

            self.assertEqual(
                captured.getvalue(), "codex-tmux: operating system error\n"
            )
        finally:
            sys.modules.pop(module_name, None)

    def test_space_unicode_and_control_character_directories(self) -> None:
        unusual = (
            self.root
            / "project with space 한글"
            / "escape-\x1b[31m-line\nbreak-bidi-\u202e-quote-'\"-$-#-backslash\\;"
        )
        unusual.mkdir(parents=True)
        result = self.manager("start", "unusual", str(unusual))
        self.assert_ok(result)
        self.assertIn("project with space 한글", result.stdout)
        self.assertNotIn("\x1b", result.stdout)
        self.assertIn("\\x1b", result.stdout)
        self.assertIn(r"line\nbreak", result.stdout)
        self.assertNotIn("\u202e", result.stdout)
        self.assertIn(r"\u202e", result.stdout)

        records = self.fake_records()
        self.assertEqual(records[0]["cwd_digest"], self.path_digest(unusual))
        listed = self.manager("list")
        self.assert_ok(listed)
        self.assertIn("project with space 한글", listed.stdout)
        self.assertNotIn("\x1b", listed.stdout)
        self.assertIn("\\x1b", listed.stdout)
        self.assertIn(r"line\nbreak", listed.stdout)
        self.assertNotIn("\u202e", listed.stdout)
        self.assertIn(r"\u202e", listed.stdout)
        self.assertEqual(
            json.loads(self.manager("list", "--json").stdout)[0]["path"],
            str(unusual.resolve()),
        )

    def test_broad_and_invalid_directories_are_rejected(self) -> None:
        cases = (
            ("root", Path("/"), "refusing broad working directory"),
            ("home", self.home, "refusing broad working directory"),
            ("file", self.root / "not-a-directory", "directory does not exist"),
        )
        for name, directory, expected in cases:
            with self.subTest(name=name):
                result = self.manager("start", name, str(directory))
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
        (self.root / "not-a-directory").write_text("not a directory", encoding="utf-8")
        result = self.manager("start", "file2", str(self.root / "not-a-directory"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a directory", result.stderr)

        from_unsafe_cwd = self.manager("start", "cwd", cwd=self.home)
        self.assertEqual(from_unsafe_cwd.returncode, 1)
        self.assertIn("no safe project directory is available", from_unsafe_cwd.stderr)

    def test_explicit_start_requires_the_supplied_dir_to_be_canonical(self) -> None:
        symlink = self.root / "project-link"
        symlink.symlink_to(self.project, target_is_directory=True)
        cases = (
            ("relative", "."),
            ("symlink", str(symlink)),
            ("normalized", str(self.project) + "/."),
        )
        for name, requested in cases:
            with self.subTest(name=name):
                result = self.manager(
                    "start",
                    "canonical-" + name,
                    requested,
                    cwd=self.project,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    "DIR must be an absolute canonical directory path",
                    result.stderr,
                )
                self.assertEqual(
                    self.tmux(
                        "has-session", "-t", "=codex-canonical-" + name
                    ).returncode,
                    1,
                )

    def test_workspace_swap_after_parent_preflight_never_executes_codex(self) -> None:
        """The gate child must bind the inode checked by its parent.

        The tmux shim swaps the directory after ``start_session`` captured its
        device/inode pair but before the gated child can resolve its command.
        A replacement pathname must not receive the Codex process.
        """
        replacement = self.root / "replacement-project"
        replacement.mkdir()
        (replacement / "foreign-marker").write_text("foreign", encoding="utf-8")
        parked = self.root / "approved-project-parked"
        swapped = self.root / "workspace-swap-complete"
        swapping_tmux = self.root / "tmux-workspace-swap"
        self._write_executable(
            swapping_tmux,
            "#!/usr/bin/env python3\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "arguments = sys.argv[1:]\n"
            "if arguments[:1] == ['new-session']:\n"
            "    os.replace({!r}, {!r})\n"
            "    os.replace({!r}, {!r})\n"
            "    Path({!r}).touch()\n"
            "os.execv({!r}, [{!r}, '-L', {!r}, '-f', '/dev/null', *arguments])\n".format(
                str(self.project),
                str(parked),
                str(replacement),
                str(self.project),
                str(swapped),
                self.real_tmux,
                self.real_tmux,
                self.socket_name,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(swapping_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        swapping_config = self.root / "workspace-swap-config.json"
        swapping_config.write_text(json.dumps(config), encoding="utf-8")

        result = self.manager(
            "start", "workspace-swap", str(self.project), config_path=swapping_config
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("session launch gate did not complete", result.stderr)
        self.assertTrue(swapped.exists())
        self.assertTrue(parked.is_dir())
        self.assertEqual(
            (self.project / "foreign-marker").read_text(encoding="utf-8"), "foreign"
        )
        self.assertFalse(self.log_path.exists(), "Codex must not receive swapped DIR")
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-workspace-swap").returncode,
            1,
        )
        self.assertEqual(list(self.registry_directory().glob(".gate-*")), [])

    def test_gate_child_keeps_bound_workspace_after_final_path_swap(self) -> None:
        """``-C .`` stays on the descriptor-bound cwd after a final swap."""
        module_name = "codex_tmux_workspace_final_boundary_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        root = self.root.resolve()
        project = root / "final-bound-project"
        project.mkdir()
        replacement = root / "final-bound-replacement"
        replacement.mkdir()
        (replacement / "foreign-marker").write_text("foreign", encoding="utf-8")
        parked = root / "final-bound-project-parked"
        registry = root / ("sessions-" + "a" * 24)
        registry.mkdir(mode=0o700)
        gate = registry / (".gate-" + "b" * 32)
        gate.write_bytes(b"1")
        gate.chmod(0o600)
        gate_stat = gate.stat()
        project_stat = project.stat()
        original_cwd = os.open(".", os.O_RDONLY)
        captured: dict[str, object] = {}

        class ExpectedExec(Exception):
            pass

        try:
            spec.loader.exec_module(module)
            original_fchdir = module.os.fchdir

            def swap_after_binding(descriptor: int) -> None:
                original_fchdir(descriptor)
                os.replace(project, parked)
                os.replace(replacement, project)

            def capture_exec(path: str, argv: list[str]) -> None:
                captured["path"] = path
                captured["argv"] = argv
                metadata = os.stat(".")
                captured["cwd_identity"] = (metadata.st_dev, metadata.st_ino)
                raise ExpectedExec

            with (
                mock.patch.object(module.os, "fchdir", side_effect=swap_after_binding),
                mock.patch.object(module.os, "execv", side_effect=capture_exec),
                self.assertRaises(ExpectedExec),
            ):
                module.run_internal_launch_gate(
                    [
                        str(gate),
                        str(gate_stat.st_dev),
                        str(gate_stat.st_ino),
                        str(self.fake_codex.resolve()),
                        hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
                        str(self.fake_codex.resolve()),
                        hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
                        str(project),
                        str(project_stat.st_dev),
                        str(project_stat.st_ino),
                    ]
                )
        finally:
            os.fchdir(original_cwd)
            os.close(original_cwd)
            sys.modules.pop(module_name, None)

        self.assertEqual(captured["path"], str(self.fake_codex.resolve()))
        self.assertEqual(captured["argv"], [str(self.fake_codex.resolve()), "-C", "."])
        self.assertEqual(
            captured["cwd_identity"], (project_stat.st_dev, project_stat.st_ino)
        )
        self.assertTrue(parked.is_dir())
        self.assertEqual(
            (project / "foreign-marker").read_text(encoding="utf-8"), "foreign"
        )
        self.assertFalse(gate.exists())
        self.assertFalse(self.log_path.exists(), "fake Codex must not be executed")

    def test_concurrent_start_reuses_one_managed_session(self) -> None:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [
                executor.submit(self.manager, "start", "race", str(self.project))
                for _ in range(4)
            ]
        results = [future.result() for future in futures]
        for result in results:
            self.assert_ok(result)
        sessions = json.loads(self.manager("list", "--json").stdout)
        self.assertEqual(
            sessions,
            [
                {
                    "name": "race",
                    "state": "detached",
                    "path": str(self.project.resolve()),
                }
            ],
        )
        self.assertEqual(len(self.fake_records()), 1)

    def test_concurrent_start_waits_for_delayed_creation_tags(self) -> None:
        sentinel = self.tmux(
            "new-session",
            "-d",
            "-s",
            "sentinel",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(sentinel.returncode, 0, sentinel.stderr)
        hook = self.tmux(
            "set-hook",
            "-g",
            "after-new-session",
            "run-shell 'sleep 1'",
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(
                self.manager, "start", "delayed", str(self.project)
            )
            # Queue a competing client while the synchronous hook still keeps
            # the creator from applying its ownership options.
            time.sleep(0.15)
            second = self.manager("start", "delayed", str(self.project))
            first = first_future.result(timeout=15)

        self.assert_ok(first)
        self.assert_ok(second)
        combined_output = first.stdout + second.stdout
        self.assertIn("Started detached session: delayed", combined_output)
        self.assertEqual(len(self.fake_records()), 1)

    def test_open_releases_launch_admission_before_interactive_attach(self) -> None:
        module_name = "codex_tmux_admission_release_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        attached = False
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))

            def assert_admission_released(
                _manager: object,
                _physical_name: str,
                _snapshot: tuple[str, str, str],
            ) -> None:
                nonlocal attached
                lock_path = module.launch_admission_lock_path(self.config_path.parent)
                descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    attached = True
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)

            with (
                mock.patch.object(
                    module.SessionManager,
                    "attach_snapshot",
                    new=assert_admission_released,
                ),
                mock.patch.dict(os.environ, self.environment, clear=False),
            ):
                manager.open_session(
                    "admission-release",
                    str(self.project),
                    allow_prefix_alias=False,
                )
        finally:
            sys.modules.pop(module_name, None)

        self.assertTrue(attached)

    def test_launch_admission_spans_gate_acknowledgement(self) -> None:
        module_name = "codex_tmux_admission_gate_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        admission_held = False
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            original_wait = module.SessionManager.wait_launch_gate_consumed

            def observe_gate_acknowledgement(
                gate_path: Path,
                gate_directory_fd: int,
                gate_fd: int,
                gate_identity: tuple[int, int],
                timeout_seconds: float = 5.0,
            ) -> bool:
                nonlocal admission_held
                lock_path = module.launch_admission_lock_path(self.config_path.parent)
                descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    admission_held = True
                finally:
                    os.close(descriptor)
                return original_wait(
                    gate_path,
                    gate_directory_fd,
                    gate_fd,
                    gate_identity,
                    timeout_seconds,
                )

            with (
                mock.patch.object(
                    module.SessionManager,
                    "wait_launch_gate_consumed",
                    new=staticmethod(observe_gate_acknowledgement),
                ),
                mock.patch.dict(os.environ, self.environment, clear=False),
            ):
                manager.start_session(
                    "admission-gate",
                    str(self.project),
                )
        finally:
            sys.modules.pop(module_name, None)

        self.assertTrue(admission_held)

    def test_gate_timeout_cleanup_runs_without_the_registry_lock(self) -> None:
        module_name = "codex_tmux_gate_cleanup_lock_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        lock_observations: list[bool] = []
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            original_cleanup = manager.cleanup_created_session

            def observe_cleanup(
                snapshot: tuple[str, str, str], create_token: str
            ) -> None:
                lock_path = (
                    manager.config.path.parent
                    / manager.registry_directory_name()
                    / module.REGISTRY_LOCK
                )
                descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
                acquired = False
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                    except BlockingIOError:
                        pass
                    lock_observations.append(acquired)
                finally:
                    if acquired:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)
                original_cleanup(snapshot, create_token)

            with (
                mock.patch.object(
                    manager,
                    "wait_launch_gate_consumed",
                    return_value=False,
                ),
                mock.patch.object(
                    manager,
                    "cleanup_created_session",
                    side_effect=observe_cleanup,
                ),
                mock.patch.dict(os.environ, self.environment, clear=False),
            ):
                with self.assertRaisesRegex(
                    module.ManagerError, "session launch gate did not complete"
                ):
                    manager.start_session(
                        "gate-cleanup-lock",
                        str(self.project),
                    )
        finally:
            sys.modules.pop(module_name, None)

        self.assertTrue(lock_observations)
        self.assertTrue(all(lock_observations), lock_observations)
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-gate-cleanup-lock").returncode,
            1,
        )

    def test_stop_commands_release_registry_lock_before_tmux_kill(self) -> None:
        hook_output = self.root / "synchronous-tmux-hook.json"
        hook_tmux = self.root / "tmux-synchronous-hook"
        self._write_executable(
            hook_tmux,
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *kill-session*)\n"
            '    if [ "${{CODEX_TMUX_TEST_REENTRY:-0}}" = 0 ]; then\n'
            "      CODEX_TMUX_TEST_REENTRY=1\n"
            "      export CODEX_TMUX_TEST_REENTRY\n"
            "      {} {} --config {} list --json-v1 > {} || exit 97\n"
            "    fi\n"
            "    ;;\n"
            "esac\n"
            'exec {} -L {} -f /dev/null "$@"\n'.format(
                shlex.quote(sys.executable),
                shlex.quote(str(MANAGER)),
                shlex.quote(str(self.config_path)),
                shlex.quote(str(hook_output)),
                shlex.quote(self.real_tmux),
                shlex.quote(self.socket_name),
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(hook_tmux.resolve())
        self.refresh_dependency_hash(config, "tmux_binary")
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

        def stop_with_timeout(*arguments: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    sys.executable,
                    str(MANAGER),
                    "--config",
                    str(self.config_path),
                    *arguments,
                ],
                cwd=str(self.project),
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )

        self.assert_ok(self.manager("start", "hook-one", str(self.project)))
        self.assert_ok(stop_with_timeout("stop", "hook-one"))
        self.assertEqual(
            json.loads(hook_output.read_text(encoding="utf-8"))["schema_version"], 1
        )

        self.assert_ok(self.manager("start", "hook-two", str(self.project)))
        self.assert_ok(self.manager("start", "hook-three", str(self.project)))
        hook_output.unlink()
        self.assert_ok(stop_with_timeout("stop-all", "--yes"))
        self.assertEqual(
            json.loads(hook_output.read_text(encoding="utf-8"))["schema_version"], 1
        )

    def test_stale_stop_preflight_never_overwrites_a_newer_lifecycle_record(
        self,
    ) -> None:
        module_name = "codex_tmux_stop_record_cas_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        old_directory = self.root / "old-lifecycle"
        new_directory = self.root / "new-lifecycle"
        old_directory.mkdir()
        new_directory.mkdir()
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            old_session = module.Session(
                physical_name="codex-same",
                logical_name="same",
                session_id="$1",
                server_pid="11",
                server_start_time="22",
                attached=False,
                working_directory=str(old_directory),
                last_activity=10,
            )
            newer_record = module.RegistryRecord(
                logical_name="same",
                working_directory=str(new_directory),
                last_activity=20,
            )

            for operation in ("stop", "stop-all"):
                with self.subTest(operation=operation):
                    with manager.locked_registry() as registry_fd:
                        manager.write_record_locked(registry_fd, newer_record)
                    with (
                        mock.patch.object(
                            manager,
                            "ensure_atomic_guard",
                            side_effect=["old-guard", None],
                        ),
                        mock.patch.object(
                            manager,
                            "kill_snapshot",
                        ) as killed,
                        mock.patch.object(
                            manager,
                            "managed_session_for",
                            return_value=old_session,
                        ),
                        mock.patch.object(
                            manager,
                            "managed_sessions",
                            return_value=[old_session],
                        ),
                        mock.patch.object(
                            manager,
                            "current_session_id",
                            return_value=None,
                        ),
                    ):
                        with self.assertRaisesRegex(
                            module.ManagerError,
                            "session ownership changed before stop",
                        ):
                            if operation == "stop":
                                manager.stop_session("same")
                            else:
                                manager.stop_all(assume_yes=True)
                    killed.assert_not_called()
                    self.assertEqual(manager.registry_record("same"), newer_record)
        finally:
            sys.modules.pop(module_name, None)

    def test_stop_finalization_preserves_a_record_replaced_during_kill(self) -> None:
        module_name = "codex_tmux_stop_finalize_cas_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        old_directory = self.root / "finalize-old-lifecycle"
        new_directory = self.root / "finalize-new-lifecycle"
        old_directory.mkdir()
        new_directory.mkdir()
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            old_session = module.Session(
                physical_name="codex-same",
                logical_name="same",
                session_id="$1",
                server_pid="11",
                server_start_time="22",
                attached=False,
                working_directory=str(old_directory),
                last_activity=10,
            )
            old_record = module.RegistryRecord(
                logical_name="same",
                working_directory=str(old_directory),
                last_activity=10,
            )
            newer_record = module.RegistryRecord(
                logical_name="same",
                working_directory=str(new_directory),
                last_activity=20,
            )

            for operation in ("stop", "stop-all"):
                with self.subTest(operation=operation):
                    with manager.locked_registry() as registry_fd:
                        manager.write_record_locked(registry_fd, old_record)

                    def replace_record_during_kill(*_arguments: str) -> bool:
                        with manager.locked_registry() as registry_fd:
                            manager.write_record_locked(registry_fd, newer_record)
                        return True

                    with (
                        mock.patch.object(
                            manager,
                            "ensure_atomic_guard",
                            return_value="old-guard",
                        ),
                        mock.patch.object(
                            manager,
                            "kill_snapshot",
                            side_effect=replace_record_during_kill,
                        ),
                        mock.patch.object(
                            manager,
                            "managed_session_for",
                            return_value=old_session,
                        ),
                        mock.patch.object(
                            manager,
                            "managed_sessions",
                            return_value=[old_session],
                        ),
                        mock.patch.object(
                            manager,
                            "current_session_id",
                            return_value=None,
                        ),
                    ):
                        if operation == "stop":
                            manager.stop_session("same")
                        else:
                            manager.stop_all(assume_yes=True)

                    self.assertEqual(manager.registry_record("same"), newer_record)
        finally:
            sys.modules.pop(module_name, None)

    def test_incomplete_creator_never_publishes_managed_readiness(self) -> None:
        late_tag_tmux = self.root / "tmux-late-tag-failure"
        entered = self.root / "late-tag-entered"
        tmux = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            late_tag_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "if-shell" ]; then\n'
            '  for argument in "$@"; do\n'
            '    case "$argument" in\n'
            "      *@codex_tmux_start_dir_b64*)\n"
            "        : > {}\n"
            "        sleep 1\n"
            "        exit 1\n"
            "        ;;\n"
            "    esac\n"
            "  done\n"
            "fi\n"
            'exec {} "$@"\n'.format(shlex.quote(str(entered)), tmux),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(late_tag_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        failure_config = self.root / "late-tag-failure-config.json"
        failure_config.write_text(json.dumps(config), encoding="utf-8")

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(
                self.manager,
                "start",
                "incomplete",
                str(self.project),
                config_path=failure_config,
            )
            deadline = time.monotonic() + 8
            while not entered.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            second = self.manager(
                "start",
                "incomplete",
                str(self.project),
                config_path=failure_config,
            )
            first = first_future.result(timeout=15)

        self.assertEqual(first.returncode, 1)
        self.assertEqual(second.returncode, 1)
        self.assertNotIn("Session already exists", second.stdout)
        self.assertEqual(
            self.tmux("has-session", "-t", "=codex-incomplete").returncode,
            1,
        )

    def test_registry_is_private_allowlisted_and_survives_session_exit(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        registry = self.registry_directory()
        self.assertEqual(stat.S_IMODE(registry.stat().st_mode), 0o700)
        record_path = self.registry_record("alpha")
        self.assertEqual(stat.S_IMODE(record_path.stat().st_mode), 0o600)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(record),
            {"schema_version", "manager_id", "name", "path", "last_activity"},
        )
        self.assertEqual(record["name"], "alpha")
        self.assertEqual(record["path"], str(self.project.resolve()))
        self.assertNotIn("argv", record)
        self.assertNotIn("environment", record)
        self.assertNotIn("transcript", record)

        # Model Ctrl+C/Codex process termination by removing the manager-owned
        # session outside of the manager.  The record must remain durable.
        killed = self.tmux("kill-session", "-t", "=codex-alpha")
        self.assertEqual(killed.returncode, 0, killed.stderr)
        human = self.manager("list")
        self.assert_ok(human)
        self.assertIn("alpha", human.stdout)
        self.assertIn("closed", human.stdout)
        listed = self.manager("list", "--json-v1")
        self.assert_ok(listed)
        self.assertEqual(
            json.loads(listed.stdout)["sessions"],
            [
                {
                    "name": "alpha",
                    "state": "closed",
                    "path": str(self.project.resolve()),
                }
            ],
        )

    def test_foreign_live_collision_hides_same_name_closed_record_everywhere(
        self,
    ) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        self.assert_ok(self.manager("stop", "alpha"))
        foreign = self.tmux(
            "new-session",
            "-d",
            "-s",
            "codex-alpha",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)

        human = self.manager("list")
        legacy = self.manager("list", "--json")
        versioned = self.manager("list", "--json-v1")
        status = self.manager("--status", "alpha", "--json-v1")
        for result in (human, legacy, versioned, status):
            self.assert_ok(result)
        self.assertNotIn("alpha", human.stdout)
        self.assertEqual(json.loads(legacy.stdout), [])
        self.assertEqual(json.loads(versioned.stdout)["sessions"], [])
        self.assertEqual(
            json.loads(status.stdout)["session"],
            {"name": "alpha", "status": "occupied"},
        )
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 0)

    def test_list_status_and_doctor_do_not_create_or_write_registry_state(self) -> None:
        # These inspection commands must also be safe in a brand-new config.
        self.assert_ok(self.manager("list"))
        self.assert_ok(self.manager("--status", "missing", "--json-v1"))
        self.assert_ok(self.manager("doctor"))
        self.assertEqual(list(self.root.glob("sessions-*")), [])

        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        registry = self.registry_directory()
        before = {
            path.name: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in registry.iterdir()
        }
        for arguments in (
            ("list",),
            ("list", "--json"),
            ("list", "--json-v1"),
            ("--status", "alpha", "--json-v1"),
            ("doctor",),
        ):
            with self.subTest(arguments=arguments):
                self.assert_ok(self.manager(*arguments))
                after = {
                    path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                    for path in registry.iterdir()
                }
                self.assertEqual(after, before)

    def test_read_only_registry_requires_a_safe_existing_shared_lock(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        registry = self.registry_directory()
        lock = registry / ".lock"
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

        for case_name in ("missing", "wrong-mode", "symlink"):
            with self.subTest(case=case_name):
                if lock.exists() or lock.is_symlink():
                    lock.unlink()
                if case_name == "wrong-mode":
                    lock.write_bytes(b"")
                    lock.chmod(0o644)
                elif case_name == "symlink":
                    target = self.root / "foreign-lock-target"
                    target.write_bytes(b"")
                    target.chmod(0o600)
                    lock.symlink_to(target)

                result = self.manager("list", "--json-v1")
                self.assertEqual(result.returncode, 1)
                self.assertIn("registry lock", result.stderr)

                if lock.exists() or lock.is_symlink():
                    lock.unlink()
                lock.write_bytes(b"")
                lock.chmod(0o600)

    def test_read_only_registry_waits_for_writer_and_reads_a_complete_snapshot(
        self,
    ) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        killed = self.tmux("kill-session", "-t", "=codex-alpha")
        self.assertEqual(killed.returncode, 0, killed.stderr)
        record_path = self.registry_record("alpha")
        replacement_directory = self.root / "replacement-project"
        replacement_directory.mkdir()
        replacement = json.loads(record_path.read_text(encoding="utf-8"))
        replacement["path"] = str(replacement_directory.resolve())

        lock = self.registry_directory() / ".lock"
        lock_fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.manager, "list", "--json-v1")
                time.sleep(0.15)
                self.assertFalse(future.done())
                record_path.write_text(json.dumps(replacement), encoding="utf-8")
                record_path.chmod(0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                listed = future.result(timeout=10)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

        self.assert_ok(listed)
        self.assertEqual(
            json.loads(listed.stdout)["sessions"],
            [
                {
                    "name": "alpha",
                    "state": "closed",
                    "path": str(replacement_directory.resolve()),
                }
            ],
        )

    def test_stale_loaded_manager_fails_closed_after_config_and_registry_removal(
        self,
    ) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        registry = self.registry_directory()

        module_name = "codex_tmux_stale_config_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            stale_manager = module.SessionManager(module.load_config(self.config_path))
            ready = self.root / "remover-ready"
            release = self.root / "remover-release"
            removed = self.root / "remover-complete"
            remover_source = (
                "import fcntl, os, sys, time\n"
                "from pathlib import Path\n"
                "registry, config, ready, release, done = map(Path, sys.argv[1:])\n"
                "fd = os.open(registry / '.lock', os.O_RDWR)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "ready.touch()\n"
                "deadline = time.monotonic() + 8\n"
                "while not release.exists():\n"
                "    if time.monotonic() >= deadline: raise SystemExit(91)\n"
                "    time.sleep(0.01)\n"
                "for entry in registry.iterdir(): entry.unlink()\n"
                "registry.rmdir()\n"
                "config.unlink()\n"
                "done.touch()\n"
                "fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "os.close(fd)\n"
            )
            remover = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    remover_source,
                    str(registry),
                    str(self.config_path),
                    str(ready),
                    str(release),
                    str(removed),
                ],
                env=self.environment,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8
                while not ready.exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                release.touch()
                while not removed.exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                with self.assertRaises(module.ManagerError) as raised:
                    stale_manager.persist_session_record(
                        "alpha", str(self.project.resolve()), int(time.time())
                    )
                self.assertEqual(str(raised.exception), "config identity changed")
            finally:
                if remover.poll() is None:
                    remover.terminate()
                remover.wait(timeout=5)
        finally:
            sys.modules.pop(module_name, None)

        self.assertFalse(self.config_path.exists())
        self.assertFalse(registry.exists())
        self.assertEqual(list(self.root.glob("sessions-*")), [])

    def test_stale_manager_without_registry_rejects_read_only_empty_results(
        self,
    ) -> None:
        module_name = "codex_tmux_stale_empty_registry_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            stale_manager = module.SessionManager(module.load_config(self.config_path))
            self.config_path.unlink()

            for operation in (
                stale_manager.registry_records,
                stale_manager.list_sessions,
                lambda: stale_manager.status_session("missing", as_json_v1=True),
                stale_manager.doctor,
            ):
                with self.subTest(operation=operation):
                    with self.assertRaises(module.ManagerError) as raised:
                        operation()
                    self.assertEqual(str(raised.exception), "config identity changed")
        finally:
            sys.modules.pop(module_name, None)

    def test_global_guard_blocks_creation_and_existing_session_mutations(self) -> None:
        self.assert_ok(self.manager("start", "existing", str(self.project)))
        session_id = self.session_id("codex-existing")
        metadata_before = self.managed_option_snapshot(session_id)
        record_path = self.registry_record("existing")
        record_before = (record_path.read_bytes(), record_path.stat().st_mtime_ns)
        created_record = self.registry_record("blockedcreate")

        set_global = self.tmux(
            "set-environment", "-g", "CODEX_TMUX_INTERNAL_GUARD", "1"
        )
        self.assertEqual(set_global.returncode, 0, set_global.stderr)
        try:
            commands = (
                ("start", "blockedcreate", str(self.project)),
                ("start", "existing", str(self.project)),
                ("attach", "existing"),
                ("stop", "existing"),
            )
            for arguments in commands:
                with self.subTest(arguments=arguments):
                    result = self.manager(*arguments)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn(
                        "CODEX_TMUX_INTERNAL_GUARD=",
                        result.stdout + result.stderr,
                    )
                    self.assertEqual(self.session_id("codex-existing"), session_id)
                    self.assertEqual(
                        self.managed_option_snapshot(session_id), metadata_before
                    )
                    self.assertEqual(
                        (record_path.read_bytes(), record_path.stat().st_mtime_ns),
                        record_before,
                    )
                    self.assertFalse(created_record.exists())
                    self.assertEqual(
                        self.tmux(
                            "has-session", "-t", "=codex-blockedcreate"
                        ).returncode,
                        1,
                    )
        finally:
            unset_global = self.tmux(
                "set-environment", "-gu", "CODEX_TMUX_INTERNAL_GUARD"
            )
            self.assertEqual(unset_global.returncode, 0, unset_global.stderr)

    def test_global_guard_blocks_read_only_legacy_session_before_local_access(
        self,
    ) -> None:
        session_id = self.create_wrong_guard_legacy_session(
            "legacyglobal", include_wrong_guard=False
        )
        snapshot = self.session_identity("codex-legacyglobal")
        expected_guard = hashlib.sha256(
            "\0".join(
                (
                    "codex-tmux-guard-v1",
                    self.manager_id,
                    "1",
                    "legacyglobal",
                    *snapshot,
                    "a" * 32,
                )
            ).encode("utf-8")
        ).hexdigest()
        local_guard_access = self.root / "unexpected-local-guard-access"
        global_guard_access = self.root / "global-guard-presence-checks"
        observing_tmux = self.root / "tmux-global-guard-observer"
        real_tmux_command = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            observing_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "show-environment" ]; then\n'
            '  for argument in "$@"; do\n'
            '    if [ "$argument" = "-g" ]; then\n'
            "      printf x >> {}\n"
            '      exec {} "$@"\n'
            "    fi\n"
            "  done\n"
            "  : > {}\n"
            "  exit 97\n"
            "fi\n"
            'exec {} "$@"\n'.format(
                shlex.quote(str(global_guard_access)),
                real_tmux_command,
                shlex.quote(str(local_guard_access)),
                real_tmux_command,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(observing_tmux.resolve())
        self.refresh_dependency_hash(config, "tmux_binary")
        observing_config = self.root / "global-guard-read-only-config.json"
        observing_config.write_text(json.dumps(config), encoding="utf-8")
        set_global = self.tmux(
            "set-environment",
            "-g",
            "CODEX_TMUX_INTERNAL_GUARD",
            expected_guard,
        )
        self.assertEqual(set_global.returncode, 0, set_global.stderr)
        try:
            for check_count, arguments in enumerate(
                (
                    ("list", "--json-v1"),
                    ("--status", "legacyglobal", "--json-v1"),
                    ("doctor",),
                ),
                start=1,
            ):
                with self.subTest(arguments=arguments):
                    result = self.manager(*arguments, config_path=observing_config)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(
                        "tmux global ownership guard name is occupied", result.stderr
                    )
                    self.assertNotIn(
                        "CODEX_TMUX_INTERNAL_GUARD=",
                        result.stderr,
                    )
                    self.assertNotIn(expected_guard, result.stdout + result.stderr)
                    self.assertFalse(local_guard_access.exists())
                    self.assertEqual(
                        global_guard_access.read_bytes(), b"x" * check_count
                    )
                    self.assertEqual(self.session_id("codex-legacyglobal"), session_id)
            self.assertEqual(list(self.root.glob("sessions-*")), [])
        finally:
            unset_global = self.tmux(
                "set-environment", "-gu", "CODEX_TMUX_INTERNAL_GUARD"
            )
            self.assertEqual(unset_global.returncode, 0, unset_global.stderr)

    def test_read_only_reader_fails_closed_after_locked_registry_removal(self) -> None:
        commands = {
            "list": ("list", "--json-v1"),
            "status": ("--status", "reader-status", "--json-v1"),
            "doctor": ("doctor",),
        }
        remover_source = (
            "import fcntl, os, sys, time\n"
            "from pathlib import Path\n"
            "registry, config, ready, release, done = map(Path, sys.argv[1:])\n"
            "fd = os.open(registry / '.lock', os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "ready.touch()\n"
            "deadline = time.monotonic() + 8\n"
            "while not release.exists():\n"
            "    if time.monotonic() >= deadline: raise SystemExit(91)\n"
            "    time.sleep(0.01)\n"
            "for entry in registry.iterdir(): entry.unlink()\n"
            "registry.rmdir()\n"
            "config.unlink()\n"
            "done.touch()\n"
            "fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "os.close(fd)\n"
        )
        for command_name, arguments in commands.items():
            with self.subTest(command=command_name):
                case = self.root / ("shared-reader-" + command_name)
                case.mkdir(mode=0o700)
                config = json.loads(self.config_path.read_text(encoding="utf-8"))
                config["manager_id"] = "test-reader-" + uuid.uuid4().hex
                config_path = case / "config.json"
                config_path.write_text(json.dumps(config), encoding="utf-8")
                logical_name = "reader-" + command_name
                self.assert_ok(
                    self.manager(
                        "start",
                        logical_name,
                        str(self.project),
                        config_path=config_path,
                    )
                )
                module_name = "codex_tmux_shared_reader_" + uuid.uuid4().hex
                spec = importlib.util.spec_from_file_location(module_name, MANAGER)
                self.assertIsNotNone(spec)
                self.assertIsNotNone(spec.loader)
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                reader_manager = module.SessionManager(module.load_config(config_path))
                registry = next(case.glob("sessions-*"))
                ready = case / "remover-ready"
                release = case / "remover-release"
                removed = case / "remover-complete"
                remover = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        remover_source,
                        str(registry),
                        str(config_path),
                        str(ready),
                        str(release),
                        str(removed),
                    ],
                    env=self.environment,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                try:
                    deadline = time.monotonic() + 8
                    while not ready.exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    reader_actions = {
                        "list": lambda: reader_manager.list_sessions("v1"),
                        "status": lambda: reader_manager.status_session(
                            logical_name, as_json_v1=True
                        ),
                        "doctor": reader_manager.doctor,
                    }
                    original_flock = module.fcntl.flock
                    shared_probe = threading.Event()
                    allow_block = threading.Event()

                    def observe_shared_lock(descriptor: int, operation: int) -> None:
                        if operation == module.fcntl.LOCK_SH:
                            try:
                                original_flock(
                                    descriptor,
                                    module.fcntl.LOCK_SH | module.fcntl.LOCK_NB,
                                )
                            except BlockingIOError:
                                shared_probe.set()
                                if not allow_block.wait(timeout=2):
                                    raise AssertionError("reader did not enter LOCK_SH")
                            else:
                                raise AssertionError("reader bypassed remover lock")
                        original_flock(descriptor, operation)

                    with ThreadPoolExecutor(max_workers=1) as executor:
                        with mock.patch.object(
                            module.fcntl, "flock", side_effect=observe_shared_lock
                        ):
                            reader_future = executor.submit(
                                reader_actions[command_name]
                            )
                            self.assertTrue(shared_probe.wait(timeout=2))
                            allow_block.set()
                            time.sleep(0.05)
                            self.assertFalse(reader_future.done())
                            release.touch()
                            while not removed.exists():
                                self.assertLess(time.monotonic(), deadline)
                                time.sleep(0.01)
                            with self.assertRaises(module.ManagerError) as raised:
                                reader_future.result(timeout=10)
                    self.assertEqual(str(raised.exception), "config identity changed")
                finally:
                    if remover.poll() is None:
                        remover.terminate()
                    remover.wait(timeout=5)
                    self.tmux("kill-session", "-t", "=codex-" + logical_name)
                    sys.modules.pop(module_name, None)

    def test_list_orders_attached_detached_closed_then_recent_activity(self) -> None:
        for name in ("attached", "detached", "older", "newer"):
            self.assert_ok(self.manager("start", name, str(self.project)))
        self.assert_ok(self.manager("stop", "older"))
        # The persisted closed-state activity timestamp has second resolution.
        time.sleep(1.05)
        self.assert_ok(self.manager("stop", "newer"))

        session_id = self.session_id("codex-attached")
        client = subprocess.Popen(
            [str(self.tmux_shim), "-C", "attach-session", "-t", session_id],
            env=self.environment,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 8
            while (
                self.tmux(
                    "display-message", "-p", "-t", session_id, "#{session_attached}"
                ).stdout
                != "1\n"
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            payload = json.loads(self.manager("list", "--json-v1").stdout)["sessions"]
            self.assertEqual(
                [(item["name"], item["state"]) for item in payload],
                [
                    ("attached", "attached"),
                    ("detached", "detached"),
                    ("newer", "closed"),
                    ("older", "closed"),
                ],
            )
            for item in payload:
                self.assertEqual(set(item), {"name", "state", "path"})
        finally:
            if client.poll() is None:
                client.terminate()
            client.communicate(timeout=3)

    def test_attach_is_live_only_and_never_touches_foreign_or_closed_sessions(
        self,
    ) -> None:
        absent = self.manager("attach", "missing")
        self.assertEqual(absent.returncode, 1)
        self.assertIn("session is not running: missing", absent.stderr)

        self.assert_ok(self.manager("start", "closed", str(self.project)))
        self.assert_ok(self.manager("stop", "closed"))
        closed = self.manager("attach", "closed")
        self.assertEqual(closed.returncode, 1)
        self.assertIn("session is closed: closed", closed.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-closed").returncode, 1)

        foreign = self.tmux(
            "new-session",
            "-d",
            "-s",
            "codex-foreign",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)
        refused = self.manager("attach", "foreign")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refusing to attach to unmanaged session", refused.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-foreign").returncode, 0)

        for arguments in (
            ("attach", "foreign", str(self.project)),
            ("attach", "foreign", "--", "extra"),
        ):
            with self.subTest(arguments=arguments):
                invalid = self.manager(*arguments)
                self.assertEqual(invalid.returncode, 1)
                self.assertIn("invalid arguments", invalid.stderr)

    def test_attach_rejects_identity_replacement_after_metadata_read(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        original_identity = self.session_identity("codex-alpha")
        race_config, entered, release = self.server_restart_verification_config()

        with ThreadPoolExecutor(max_workers=1) as executor:
            attach_future = executor.submit(
                self.manager, "attach", "alpha", config_path=race_config
            )
            deadline = time.monotonic() + 8
            while not entered.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            killed_server = self.tmux("kill-server")
            self.assertEqual(killed_server.returncode, 0, killed_server.stderr)
            foreign = self.tmux(
                "new-session",
                "-d",
                "-s",
                "codex-alpha",
                "-c",
                str(self.project),
                "sleep",
                "600",
            )
            self.assertEqual(foreign.returncode, 0, foreign.stderr)
            replacement_identity = self.session_identity("codex-alpha")
            release.touch()
            attached = attach_future.result(timeout=15)

        self.assertEqual(original_identity[0], replacement_identity[0])
        self.assertNotEqual(original_identity[1:], replacement_identity[1:])
        self.assertEqual(attached.returncode, 1)
        self.assertIn("refusing to attach to unmanaged session", attached.stderr)
        self.assertEqual(self.session_identity("codex-alpha"), replacement_identity)

    def test_attach_rejects_guard_removal_before_final_tmux_check(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        self.assertTrue(self.session_guard_present(self.session_id("codex-alpha")))
        race_config, triggered = self.attach_marker_removal_config()

        attached = self.manager("attach", "alpha", config_path=race_config)

        self.assertTrue(triggered.exists())
        self.assertEqual(attached.returncode, 1)
        self.assertIn("session identity changed before attach", attached.stderr)
        session_id = self.session_id("codex-alpha")
        self.assertEqual(
            self.tmux(
                "show-options", "-qv", "-t", session_id, "@codex_tmux_manager"
            ).stdout,
            "",
        )
        self.assertEqual(
            self.tmux(
                "show-options", "-qv", "-t", session_id, "@codex_tmux_schema"
            ).stdout,
            "",
        )
        self.assertFalse(self.session_guard_present(session_id))

    def test_stop_rejects_guard_removal_before_final_tmux_check(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        session_id = self.session_id("codex-alpha")
        self.assertTrue(self.session_guard_present(session_id))
        race_config, triggered = self.stop_guard_removal_config()

        stopped = self.manager("stop", "alpha", config_path=race_config)

        self.assertTrue(triggered.exists())
        self.assertEqual(stopped.returncode, 1)
        self.assertIn("could not stop session: alpha", stopped.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 0)
        self.assertFalse(self.session_guard_present(session_id))

    def test_legacy_metadata_migrates_guard_only_for_a_mutating_command(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        session_id = self.session_id("codex-alpha")
        self.assertTrue(self.session_guard_present(session_id))
        removed = self.tmux(
            "set-environment",
            "-u",
            "-t",
            session_id,
            "CODEX_TMUX_INTERNAL_GUARD",
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.session_guard_present(session_id))
        metadata_before = self.managed_option_snapshot(session_id)
        record_path = self.registry_record("alpha")
        record_before = (record_path.read_bytes(), record_path.stat().st_mtime_ns)

        # Legacy compatibility metadata remains visible but read-only commands
        # must never add the authoritative v0.2 guard or touch the registry.
        self.assert_ok(self.manager("list", "--json-v1"))
        self.assert_ok(self.manager("--status", "alpha", "--json-v1"))
        self.assert_ok(self.manager("doctor"))
        self.assertFalse(self.session_guard_present(session_id))
        self.assertEqual(self.managed_option_snapshot(session_id), metadata_before)
        self.assertEqual(
            (record_path.read_bytes(), record_path.stat().st_mtime_ns), record_before
        )

        migrated = self.manager("start", "alpha", str(self.project))
        self.assert_ok(migrated)
        self.assertIn("Session already exists: alpha", migrated.stdout)
        self.assertTrue(self.session_guard_present(session_id))
        self.assertEqual(self.managed_option_snapshot(session_id), metadata_before)

    def test_wrong_nonempty_guard_never_adopts_or_records_legacy_shaped_sessions(
        self,
    ) -> None:
        commands = {
            "start": ("start", "wrong-start", str(self.project)),
            "attach": ("attach", "wrong-attach"),
            "stop": ("stop", "wrong-stop"),
            "stop-all": ("stop-all", "--yes"),
        }
        for command_name, arguments in commands.items():
            with self.subTest(command=command_name):
                logical_name = "wrong-" + command_name
                session_id = self.create_wrong_guard_legacy_session(logical_name)
                record_name = "r-" + logical_name.encode("ascii").hex() + ".json"

                result = self.manager(*arguments)

                self.assertEqual(
                    result.returncode, 0 if command_name == "stop-all" else 1
                )
                self.assertEqual(self.session_id("codex-" + logical_name), session_id)
                self.assertTrue(self.session_guard_present(session_id))
                self.assertEqual(
                    [
                        registry / record_name
                        for registry in self.root.glob("sessions-*")
                        if (registry / record_name).exists()
                    ],
                    [],
                )

    def test_reopen_uses_resume_without_claiming_restoration(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        self.assert_ok(self.manager("stop", "alpha"))
        before = self.fake_records()

        reopened = self.manager("reopen", "alpha")
        records = self.fake_records(count=2)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], before[0])
        self.assertEqual(
            records[1],
            {
                "argv_digest": self.argv_digest(["-C", "<bound-workspace>", "resume"]),
                "argv_count": 3,
                "workspace_bound": True,
                "cwd_digest": self.path_digest(self.project),
                "resume_flow": True,
            },
        )
        self.assertIn("official Codex resume picker", reopened.stderr)
        self.assertIn("does not confirm chat restoration", reopened.stderr)
        self.assertNotIn("restored", reopened.stdout.lower())
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 0)

        fresh = self.manager("start", "fresh", str(self.project))
        self.assert_ok(fresh)
        self.assertNotIn("resume", fresh.stdout.lower())
        self.assertNotIn("restor", fresh.stdout.lower())

    def test_reopen_race_and_foreign_collision_do_not_adopt_sessions(self) -> None:
        self.assert_ok(self.manager("start", "race", str(self.project)))
        self.assert_ok(self.manager("stop", "race"))
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(lambda _: self.manager("reopen", "race"), range(2))
            )
        self.assertEqual(len(self.fake_records(count=2)), 2)
        self.assertTrue(any(result.returncode != 0 for result in results))
        self.assertEqual(self.tmux("has-session", "-t", "=codex-race").returncode, 0)

        self.assert_ok(self.manager("start", "foreign", str(self.project)))
        self.assert_ok(self.manager("stop", "foreign"))
        foreign = self.tmux(
            "new-session",
            "-d",
            "-s",
            "codex-foreign",
            "-c",
            str(self.project),
            "sleep",
            "600",
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)
        refused = self.manager("reopen", "foreign")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("unmanaged tmux session already uses the name", refused.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-foreign").returncode, 0)

    def test_registry_rejects_symlinks_permissions_traversal_duplicates_and_namespace_mixup(
        self,
    ) -> None:
        safe = self.root / "safe-config"
        safe.mkdir(mode=0o700)
        config = safe / "config.json"
        config.write_text(
            self.config_path.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.assert_ok(
            self.manager("start", "safeinit", str(self.project), config_path=config)
        )
        self.assert_ok(self.tmux("kill-session", "-t", "=codex-safeinit"))
        registry = next(safe.glob("sessions-*"))
        lock = registry / ".lock"
        (registry / "r-73616665696e6974.json").unlink()
        lock.unlink()
        registry.rmdir()
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        registry.symlink_to(outside, target_is_directory=True)
        symlinked = self.manager("list", config_path=config)
        self.assertEqual(symlinked.returncode, 1)
        self.assertIn("registry directory is unsafe", symlinked.stderr)

        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        self.assert_ok(self.manager("stop", "alpha"))
        registry = self.registry_directory()
        registry.chmod(0o755)
        unsafe_mode = self.manager("list")
        self.assertEqual(unsafe_mode.returncode, 1)
        self.assertIn("mode 0700", unsafe_mode.stderr)
        registry.chmod(0o700)

        record_path = self.registry_record("alpha")
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        payload["path"] = "../outside"
        record_path.write_text(json.dumps(payload), encoding="utf-8")
        record_path.chmod(0o600)
        traversal = self.manager("list")
        self.assertEqual(traversal.returncode, 1)
        self.assertIn("registry record path is invalid", traversal.stderr)

        payload["path"] = str(self.project.resolve())
        duplicate = (
            '{"schema_version":1,"manager_id":%s,"name":"alpha",'
            '"name":"alpha","path":%s,"last_activity":1}\n'
            % (json.dumps(self.manager_id), json.dumps(payload["path"]))
        )
        record_path.write_text(duplicate, encoding="utf-8")
        record_path.chmod(0o600)
        duplicate_result = self.manager("list")
        self.assertEqual(duplicate_result.returncode, 1)
        self.assertIn("registry record is not valid JSON", duplicate_result.stderr)

        payload["manager_id"] = "other-manager-00000000"
        record_path.write_text(json.dumps(payload), encoding="utf-8")
        record_path.chmod(0o600)
        namespace_result = self.manager("list")
        self.assertEqual(namespace_result.returncode, 1)
        self.assertIn("registry record failed validation", namespace_result.stderr)

    def test_launch_and_registry_never_disclose_pane_environment_or_raw_arguments(
        self,
    ) -> None:
        private_value = "private-test-value-must-not-appear"
        self.environment["PRIVATE_TEST_TOKEN"] = private_value
        self.assert_ok(
            self.manager("start", "private", str(self.project), "--", private_value)
        )
        session_id = self.session_id("codex-private")
        pane_value = "pane-content-must-not-appear"
        self.assertEqual(
            self.tmux("send-keys", "-t", session_id, pane_value, "Enter").returncode,
            0,
        )
        transcript = self.root / "transcript-with-private-content"
        transcript.write_text(private_value + pane_value, encoding="utf-8")

        listed = self.manager("list", "--json-v1")
        self.assert_ok(listed)
        registry = self.registry_record("private").read_text(encoding="utf-8")
        fixture = json.dumps(self.fake_records()[0])
        for value in (private_value, pane_value, transcript.name, "-C"):
            self.assertNotIn(value, listed.stdout)
            self.assertNotIn(value, registry)
            self.assertNotIn(value, fixture)

        failing_tmux = self.root / "tmux-create-failure"
        real_tmux_command = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            failing_tmux,
            "#!/bin/sh\n"
            # Inventory must succeed so the manager reaches the true creation
            # failure path.  Only the new-session call reflects its supplied
            # argv, including the fake Codex argument, to stderr.
            'if [ "$1" = "new-session" ]; then\n'
            '  printf "%s\\n" "$@" >&2\n'
            "  exit 1\n"
            "fi\n"
            'exec {} "$@"\n'.format(real_tmux_command),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(failing_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        failure_config = self.root / "create-failure-config.json"
        failure_config.write_text(json.dumps(config), encoding="utf-8")
        failed = self.manager(
            "start",
            "failure",
            str(self.project),
            "--",
            private_value,
            config_path=failure_config,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertIn("could not create tmux session: codex-failure", failed.stderr)
        self.assertNotIn(private_value, failed.stderr)

    def test_immediate_exit_after_gate_commit_leaves_a_closed_record(self) -> None:
        immediate_codex = self.root / "immediate-exit-codex"
        self._write_executable(immediate_codex, "#!/bin/sh\nexit 0\n")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["codex_launcher"] = str(immediate_codex.resolve())
        self.refresh_dependency_hash(config, "codex_launcher")
        immediate_config = self.root / "immediate-exit-config.json"
        immediate_config.write_text(json.dumps(config), encoding="utf-8")

        started = self.manager(
            "start", "immediate", str(self.project), config_path=immediate_config
        )

        self.assert_ok(started)
        deadline = time.monotonic() + 5
        while self.tmux("has-session", "-t", "=codex-immediate").returncode == 0:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        record = json.loads(
            self.registry_record("immediate").read_text(encoding="utf-8")
        )
        self.assertEqual(record["name"], "immediate")
        self.assertEqual(record["path"], str(self.project.resolve()))
        listed = self.manager("list", "--json-v1", config_path=immediate_config)
        self.assert_ok(listed)
        self.assertEqual(
            json.loads(listed.stdout)["sessions"],
            [
                {
                    "name": "immediate",
                    "state": "closed",
                    "path": str(self.project.resolve()),
                }
            ],
        )

    def test_new_session_uses_internal_gate_child_without_recording_argv(self) -> None:
        observation = self.root / "new-session-child-shape.json"
        observing_tmux = self.root / "tmux-child-shape-observer"
        self._write_executable(
            observing_tmux,
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "arguments = sys.argv[1:]\n"
            "gate_child = False\n"
            "if arguments[:1] == ['new-session']:\n"
            "    try:\n"
            "        marker = arguments.index('--internal-launch-gate')\n"
            "    except ValueError:\n"
            "        marker = -1\n"
            "    gate_child = (\n"
            "        marker >= 3\n"
            "        and arguments[marker - 3] == {!r}\n"
            "        and arguments[marker - 2] == '-I'\n"
            "        and arguments[marker - 1] == {!r}\n"
            "    )\n"
            "    Path({!r}).write_text(\n"
            "        json.dumps({{'new_session_internal_gate': gate_child}}), encoding='utf-8'\n"
            "    )\n"
            "os.execv({!r}, [{!r}, '-L', {!r}, '-f', '/dev/null', *arguments])\n".format(
                sys.executable,
                str(MANAGER.resolve()),
                str(observation),
                self.real_tmux,
                self.real_tmux,
                self.socket_name,
            ),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(observing_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        observing_config = self.root / "child-shape-config.json"
        observing_config.write_text(json.dumps(config), encoding="utf-8")

        started = self.manager(
            "start", "gated", str(self.project), config_path=observing_config
        )

        self.assert_ok(started)
        self.assertEqual(
            json.loads(observation.read_text(encoding="utf-8")),
            {"new_session_internal_gate": True},
        )

    def test_launch_gate_failure_residue_and_unsafe_entries_fail_closed(self) -> None:
        failing_tmux = self.root / "tmux-gate-create-failure"
        real_tmux_command = "{} -L {} -f /dev/null".format(
            shlex.quote(self.real_tmux), shlex.quote(self.socket_name)
        )
        self._write_executable(
            failing_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "new-session" ]; then\n'
            "  echo 'creation unavailable' >&2\n"
            "  exit 1\n"
            "fi\n"
            'exec {} "$@"\n'.format(real_tmux_command),
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(failing_tmux)
        self.refresh_dependency_hash(config, "tmux_binary")
        failing_config = self.root / "gate-create-failure-config.json"
        failing_config.write_text(json.dumps(config), encoding="utf-8")

        failed = self.manager(
            "start", "failure", str(self.project), config_path=failing_config
        )

        self.assertEqual(failed.returncode, 1)
        registry = self.registry_directory()
        self.assertEqual(list(registry.glob(".gate-*")), [])
        self.assertEqual(self.tmux("has-session", "-t", "=codex-failure").returncode, 1)

        self.assert_ok(self.manager("start", "seed", str(self.project)))
        self.assert_ok(self.manager("stop", "seed"))
        crash_residue = registry / (".gate-" + "a" * 32)
        crash_residue.write_bytes(b"0")
        crash_residue.chmod(0o600)

        recovered = self.manager("start", "recovered", str(self.project))

        self.assert_ok(recovered)
        self.assertFalse(crash_residue.exists())
        self.assertEqual(list(registry.glob(".gate-*")), [])

        unsafe_gate = registry / (".gate-" + "b" * 32)
        unsafe_target = self.root / "unsafe-gate-target"
        unsafe_target.write_bytes(b"0")
        unsafe_target.chmod(0o600)
        unsafe_gate.symlink_to(unsafe_target)

        unsafe = self.manager("start", "unsafe", str(self.project))

        self.assertEqual(unsafe.returncode, 1)
        self.assertIn("session launch gate is unsafe", unsafe.stderr)
        self.assertEqual(self.tmux("has-session", "-t", "=codex-unsafe").returncode, 1)

    def test_launch_gate_wait_is_bounded_when_the_child_never_consumes_it(self) -> None:
        module_name = "codex_tmux_gate_wait_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            registry = self.root / ("sessions-" + "c" * 24)
            registry.mkdir(mode=0o700)
            gate = registry / (".gate-" + "c" * 32)
            gate.write_bytes(b"0")
            gate.chmod(0o600)
            metadata = gate.stat()
            gate_fd = os.open(gate, os.O_RDONLY)
            gate_directory_fd = os.open(
                registry, module.SessionManager.directory_open_flags()
            )

            started = time.monotonic()
            consumed = module.SessionManager.wait_launch_gate_consumed(
                gate,
                gate_directory_fd,
                gate_fd,
                (metadata.st_dev, metadata.st_ino),
                timeout_seconds=0.06,
            )
            elapsed = time.monotonic() - started
        finally:
            if "gate_directory_fd" in locals():
                os.close(gate_directory_fd)
            sys.modules.pop(module_name, None)

        self.assertFalse(consumed)
        self.assertLess(elapsed, 1.0)

    def test_config_alias_policy_allows_only_the_fixed_macos_var_alias(self) -> None:
        module_name = "codex_tmux_alias_policy_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        root_directory = mock.Mock(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        normal_directory = mock.Mock(st_mode=stat.S_IFDIR | 0o700, st_uid=os.getuid())
        trusted_alias = mock.Mock(st_mode=stat.S_IFLNK | 0o777, st_uid=0)
        user_alias = mock.Mock(st_mode=stat.S_IFLNK | 0o777, st_uid=os.getuid())
        requested = Path("/var/codex-manager/config.json")
        resolved = Path("/private/var/codex-manager/config.json")
        try:
            spec.loader.exec_module(module)
            self.assertEqual(
                module.canonical_config_path(self.config_path), self.config_path
            )

            original_open = module.os.open

            def open_trusted_fixture(*_args: object, **_kwargs: object) -> int:
                return original_open(
                    "/",
                    os.O_RDONLY
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                )

            with (
                mock.patch.object(module, "MACOS_FIXED_VAR_ALIAS", True),
                mock.patch.object(
                    module.os,
                    "lstat",
                    side_effect=lambda path: (
                        trusted_alias
                        if Path(path) == Path("/var")
                        else normal_directory
                    ),
                ),
                mock.patch.object(module.os, "stat", return_value=root_directory),
                mock.patch.object(module.os, "readlink", return_value="private/var"),
                mock.patch.object(module.os, "open", side_effect=open_trusted_fixture),
                mock.patch.object(
                    module.Path, "resolve", autospec=True, return_value=resolved
                ),
                mock.patch.object(
                    module, "trusted_directory_identity"
                ) as trusted_parent,
            ):
                self.assertEqual(module.canonical_config_path(requested), resolved)
                trusted_parent.assert_called_once_with(resolved.parent, "config parent")

            for alias, target in (
                (user_alias, "private/var"),
                (trusted_alias, "/private/var"),
                (trusted_alias, "private/other"),
            ):
                with self.assertRaisesRegex(
                    module.ManagerError, "config path contains an unsafe symlink"
                ):
                    with (
                        mock.patch.object(module, "MACOS_FIXED_VAR_ALIAS", True),
                        mock.patch.object(module.os, "lstat", return_value=alias),
                        mock.patch.object(
                            module.os, "stat", return_value=root_directory
                        ),
                        mock.patch.object(module.os, "readlink", return_value=target),
                    ):
                        module.canonical_config_path(requested)

            with (
                mock.patch.object(module, "MACOS_FIXED_VAR_ALIAS", True),
                mock.patch.object(module.os, "lstat", return_value=trusted_alias),
                mock.patch.object(module.os, "stat", return_value=root_directory),
                mock.patch.object(module.os, "readlink", return_value="private/var"),
            ):
                with self.assertRaisesRegex(
                    module.ManagerError, "config path contains an unsafe symlink"
                ):
                    module.canonical_config_path(Path("/trusted/alias/config.json"))
        finally:
            sys.modules.pop(module_name, None)

    def test_published_gate_allows_a_shared_ack_but_not_exclusive_cleanup(self) -> None:
        module_name = "codex_tmux_gate_publish_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        child_fd: Optional[int] = None
        gate_directory_fd: Optional[int] = None
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            gate, parent_fd, identity, gate_directory_fd = manager.create_launch_gate()
            module.SessionManager.release_launch_gate(
                gate, gate_directory_fd, parent_fd, identity, allow_launch=True
            )
            child_fd = os.open(
                gate, os.O_RDWR | module.SessionManager.file_open_flags()
            )
            fcntl.flock(child_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

            with manager.locked_registry() as registry_fd:
                manager.cleanup_stale_launch_gates(registry_fd)
            self.assertTrue(gate.exists())

            os.lseek(child_fd, 0, os.SEEK_SET)
            self.assertEqual(os.write(child_fd, b"2"), 1)
            os.fsync(child_fd)
            os.lseek(child_fd, 0, os.SEEK_SET)
            self.assertEqual(int(os.read(child_fd, 1)), 2)
            gate.unlink()
            self.assertTrue(
                module.SessionManager.wait_launch_gate_consumed(
                    gate,
                    gate_directory_fd,
                    parent_fd,
                    identity,
                    timeout_seconds=0.2,
                )
            )
        finally:
            if child_fd is not None:
                try:
                    fcntl.flock(child_fd, fcntl.LOCK_UN)
                finally:
                    os.close(child_fd)
            if gate_directory_fd is not None:
                os.close(gate_directory_fd)
            sys.modules.pop(module_name, None)

    def test_stale_gate_cleanup_deletes_unlocked_zero_and_two_and_rejects_links(
        self,
    ) -> None:
        module_name = "codex_tmux_gate_cleanup_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            manager.ensure_registry()
            registry = self.registry_directory()
            gates = {
                state: registry / (".gate-" + marker * 32)
                for state, marker in ((0, "d"), (1, "e"), (2, "f"))
            }
            for state, gate in gates.items():
                gate.write_bytes(str(state).encode("ascii"))
                gate.chmod(0o600)

            with manager.locked_registry() as registry_fd:
                manager.cleanup_stale_launch_gates(registry_fd)

            self.assertFalse(gates[0].exists())
            self.assertTrue(gates[1].exists())
            self.assertFalse(gates[2].exists())
            self.assertEqual(int(gates[1].read_bytes()), 1)
            gates[1].unlink()

            invalid_state = 9
            invalid_gate = registry / (".gate-" + "9" * 32)
            invalid_gate.write_bytes(str(invalid_state).encode("ascii"))
            invalid_gate.chmod(0o600)
            with manager.locked_registry() as registry_fd:
                with self.assertRaisesRegex(
                    module.ManagerError, "session launch gate state is invalid"
                ):
                    manager.cleanup_stale_launch_gates(registry_fd)
            invalid_gate.unlink()

            linked_gate = registry / (".gate-" + "a" * 32)
            linked_gate.write_bytes(b"0")
            linked_gate.chmod(0o600)
            os.link(linked_gate, self.root / "gate-hard-link")
            with manager.locked_registry() as registry_fd:
                with self.assertRaisesRegex(module.ManagerError, "gate is unsafe"):
                    manager.cleanup_stale_launch_gates(registry_fd)
        finally:
            sys.modules.pop(module_name, None)

    def test_invalid_gate_state_fails_closed_for_read_only_commands(self) -> None:
        self.assert_ok(self.manager("start", "alpha", str(self.project)))
        invalid_state = 9
        invalid_gate = self.registry_directory() / (".gate-" + "9" * 32)
        invalid_gate.write_bytes(str(invalid_state).encode("ascii"))
        invalid_gate.chmod(0o600)

        for arguments in (
            ("list", "--json-v1"),
            ("--status", "alpha", "--json-v1"),
            ("doctor",),
        ):
            with self.subTest(arguments=arguments):
                result = self.manager(*arguments)
                self.assertEqual(result.returncode, 1)
                self.assertIn("registry launch gate state is invalid", result.stderr)

    def test_gate_then_registry_and_registry_then_gate_probe_do_not_deadlock(
        self,
    ) -> None:
        module_name = "codex_tmux_gate_lock_order_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        gate_directory_fd: Optional[int] = None
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            gate, gate_fd, identity, gate_directory_fd = manager.create_launch_gate()
            registry_held = threading.Event()
            manager_waiting = threading.Event()
            allow_probe = threading.Event()

            def simulated_uninstaller_probe() -> bool:
                with manager.locked_registry():
                    registry_held.set()
                    self.assertTrue(manager_waiting.wait(timeout=1))
                    self.assertTrue(allow_probe.wait(timeout=1))
                    descriptor = os.open(
                        gate, os.O_RDWR | module.SessionManager.file_open_flags()
                    )
                    try:
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return True
                        return False
                    finally:
                        os.close(descriptor)

            def gate_then_registry() -> bool:
                manager_waiting.set()
                with manager.locked_registry():
                    return True

            with ThreadPoolExecutor(max_workers=2) as executor:
                try:
                    probe = executor.submit(simulated_uninstaller_probe)
                    self.assertTrue(registry_held.wait(timeout=1))
                    manager_lock = executor.submit(gate_then_registry)
                    self.assertTrue(manager_waiting.wait(timeout=1))
                    time.sleep(0.05)
                    self.assertFalse(manager_lock.done())
                    allow_probe.set()
                    self.assertTrue(probe.result(timeout=2))
                    self.assertTrue(manager_lock.result(timeout=2))
                finally:
                    allow_probe.set()
                    module.SessionManager.release_launch_gate(
                        gate,
                        gate_directory_fd,
                        gate_fd,
                        identity,
                        allow_launch=False,
                    )
        finally:
            if gate_directory_fd is not None:
                os.close(gate_directory_fd)
            sys.modules.pop(module_name, None)

    def test_ack_timeout_after_exact_session_kill_cleans_an_uncontended_gate(
        self,
    ) -> None:
        module_name = "codex_tmux_gate_timeout_cleanup_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        helper_name = "gate-timeout-" + uuid.uuid4().hex[:8]
        gate_directory_fd: Optional[int] = None
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            created = self.tmux("new-session", "-d", "-s", helper_name, "sleep", "600")
            self.assertEqual(created.returncode, 0, created.stderr)
            gate, gate_fd, identity, gate_directory_fd = manager.create_launch_gate()
            module.SessionManager.release_launch_gate(
                gate, gate_directory_fd, gate_fd, identity, allow_launch=True
            )

            killed = self.tmux(
                "kill-session",
                "-t",
                module.SessionManager.exact_session_target(helper_name),
            )
            self.assertEqual(killed.returncode, 0, killed.stderr)
            self.assertFalse(
                module.SessionManager.wait_launch_gate_consumed(
                    gate,
                    gate_directory_fd,
                    gate_fd,
                    identity,
                    timeout_seconds=0.06,
                )
            )
            self.assertTrue(
                module.SessionManager.remove_launch_gate(
                    gate, gate_directory_fd, identity, timeout_seconds=0.2
                )
            )
            self.assertFalse(gate.exists())
        finally:
            if self.tmux("has-session", "-t", "=" + helper_name).returncode == 0:
                self.tmux("kill-session", "-t", "=" + helper_name)
            if gate_directory_fd is not None:
                os.close(gate_directory_fd)
            sys.modules.pop(module_name, None)

    def test_failed_final_gate_release_closes_directory_fd_and_leaves_safe_residue(
        self,
    ) -> None:
        module_name = "codex_tmux_failed_final_release_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        captured: list[tuple[Path, int]] = []
        followup_gate: Optional[Path] = None
        followup_directory_fd: Optional[int] = None
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))

            def tmux_without_a_new_session(
                arguments: Sequence[str], **_: object
            ) -> subprocess.CompletedProcess[str]:
                command = list(arguments)
                return subprocess.CompletedProcess(
                    [str(manager.config.tmux_binary), *command],
                    1 if command[:1] == ["new-session"] else 0,
                    stdout="",
                    stderr="",
                )

            def fail_final_release(
                gate: Path,
                gate_directory_fd: int,
                gate_fd: int,
                _: tuple[int, int],
                *,
                allow_launch: bool,
            ) -> None:
                self.assertFalse(allow_launch)
                captured.append((gate, gate_directory_fd))
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
                os.close(gate_fd)
                raise module.ManagerError("forced final release failure")

            with (
                mock.patch.object(
                    manager, "tmux", side_effect=tmux_without_a_new_session
                ),
                mock.patch.object(
                    manager, "release_launch_gate", side_effect=fail_final_release
                ),
            ):
                with self.assertRaisesRegex(
                    module.ManagerError, "forced final release failure"
                ):
                    manager.create_session("releasefail", self.project.resolve())

            self.assertEqual(len(captured), 1)
            residue, closed_directory_fd = captured[0]
            with self.assertRaises(OSError) as raised:
                os.fstat(closed_directory_fd)
            self.assertEqual(raised.exception.errno, errno.EBADF)

            followup_gate, followup_fd, followup_identity, followup_directory_fd = (
                manager.create_launch_gate()
            )
            self.assertFalse(residue.exists())
            module.SessionManager.release_launch_gate(
                followup_gate,
                followup_directory_fd,
                followup_fd,
                followup_identity,
                allow_launch=False,
            )
        finally:
            if followup_directory_fd is not None:
                os.close(followup_directory_fd)
            sys.modules.pop(module_name, None)

    def test_launch_gate_closes_dup_fd_when_inheritability_setup_fails(self) -> None:
        module_name = "codex_tmux_gate_dup_failure_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, MANAGER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        duplicated: list[int] = []
        try:
            spec.loader.exec_module(module)
            manager = module.SessionManager(module.load_config(self.config_path))
            real_dup = module.os.dup

            def capture_dup(descriptor: int) -> int:
                duplicate = real_dup(descriptor)
                duplicated.append(duplicate)
                return duplicate

            with (
                mock.patch.object(module.os, "dup", side_effect=capture_dup),
                mock.patch.object(
                    module.os,
                    "set_inheritable",
                    side_effect=OSError("forced inheritability failure"),
                ),
            ):
                with self.assertRaises(OSError):
                    manager.create_launch_gate()

            self.assertEqual(len(duplicated), 1)
            with self.assertRaises(OSError) as raised:
                os.fstat(duplicated[0])
            self.assertEqual(raised.exception.errno, errno.EBADF)
            self.assertEqual(list(self.registry_directory().glob(".gate-*")), [])
        finally:
            sys.modules.pop(module_name, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
