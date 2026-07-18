"""End-to-end tests for the isolated Codex tmux session manager.

Every test configures the manager with a shim that forces tmux onto a fresh
``-L`` socket and an empty configuration file.  The fake Codex process only
records its argv and sleeps, so these tests neither connect to a user's tmux
server nor invoke Codex (or read its credentials).
"""

from __future__ import annotations

import json
import os
import base64
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from typing import Optional


REPOSITORY = Path(__file__).resolve().parents[1]
MANAGER = REPOSITORY / "skills/setup-codex-tmux-sessions/scripts/codex_tmux.py"


class CodexTmuxManagerTests(unittest.TestCase):
    """Exercise the CLI through a real tmux server that exists only per test."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-manager-test-"
        )
        self.root = Path(self.temporary_directory.name)
        self.home = self.root / "home"
        self.home.mkdir()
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
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "record = {'argv': sys.argv[1:], 'cwd': os.getcwd()}\n"
            "with Path(os.environ['FAKE_CODEX_LOG']).open('a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(record, ensure_ascii=False) + '\\n')\n"
            "while True:\n"
            "    time.sleep(60)\n",
        )

        self.config_path = self.root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "tmux_binary": str(self.tmux_shim),
                    "codex_launcher": str(self.fake_codex),
                    "session_prefix": "codex",
                    "manager_id": self.manager_id,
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

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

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
        race_config = self.root / "server-restart-verification-race-config.json"
        race_config.write_text(json.dumps(config), encoding="utf-8")
        return race_config, entered, release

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
        target_check_config = self.root / "exact-target-config.json"
        target_check_config.write_text(json.dumps(config), encoding="utf-8")
        return target_check_config

    def test_list_with_no_server_is_empty(self) -> None:
        result = self.manager("list")

        self.assert_ok(result)
        self.assertEqual(result.stdout, "No managed Codex tmux sessions are running.\n")
        self.assertEqual(self.tmux("has-session", "-t", "codex").returncode, 1)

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

        records = self.fake_records()
        self.assertEqual(
            records,
            [
                {
                    "argv": ["-C", str(self.project.resolve()), *payload],
                    "cwd": str(self.project.resolve()),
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

        stopped = self.manager("stop", "alpha")
        self.assert_ok(stopped)
        self.assertEqual(stopped.stdout, "Stopped session: alpha\n")
        self.assertEqual(self.tmux("has-session", "-t", "=codex-alpha").returncode, 1)
        self.assertEqual(
            self.manager("list").stdout, "No managed Codex tmux sessions are running.\n"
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
            module.load_config = lambda path: object()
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
            "#!/bin/sh\necho 'permission denied opening tmux socket' >&2\nexit 1\n",
        )
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(failing_tmux)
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
        self.assertIn("permission denied opening tmux socket", result.stderr)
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

    def test_name_validation_and_prefix_aliases(self) -> None:
        default = self.manager("start", "codex", str(self.project))
        self.assert_ok(default)
        self.assertIn("default", default.stdout)
        self.assertEqual(self.session_id("codex"), self.session_id("codex"))

        prefixed = self.manager("start", "codex-feature_1", str(self.project))
        self.assert_ok(prefixed)
        self.assertIn("feature_1", prefixed.stdout)
        self.session_id("codex-feature_1")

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
        self.assertEqual(records[0]["cwd"], str(unusual.resolve()))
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
