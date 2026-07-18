"""Conformance tests for the optional stdlib third-party integration adapter."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY))
adapter_module = importlib.import_module("integration_adapter")
_BUNDLED_ADAPTER = (
    REPOSITORY
    / "skills"
    / "setup-codex-tmux-sessions"
    / "references"
    / "integration_adapter.py"
)
bundled_spec = importlib.util.spec_from_file_location(
    "bundled_integration_adapter", _BUNDLED_ADAPTER
)
assert bundled_spec is not None and bundled_spec.loader is not None
bundled_adapter_module = importlib.util.module_from_spec(bundled_spec)
sys.modules[bundled_spec.name] = bundled_adapter_module
bundled_spec.loader.exec_module(bundled_adapter_module)


class IntegrationAdapterTests(unittest.TestCase):
    adapter_module = adapter_module

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-integration-adapter-"
        )
        self.root = Path(self.temporary_directory.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.log = self.root / "argv.jsonl"
        self.state = self.root / "state.json"
        self.launcher = self.root / "fake-codex-tmux"
        self._write_launcher()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _write_launcher(self) -> None:
        self.launcher.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "log = Path(os.environ['ADAPTER_LOG'])\n"
            "state_path = Path(os.environ['ADAPTER_STATE'])\n"
            "argv = sys.argv[1:]\n"
            "with log.open('a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(argv) + '\\n')\n"
            "state = json.loads(state_path.read_text()) if state_path.exists() else {}\n"
            "namespace = {'manager_id': 'reviewed-manager', 'session_prefix': 'scope'}\n"
            "def envelope():\n"
            "    return {'schema_version': 1, 'manager_version': '0.2.7', 'namespace': namespace}\n"
            "if argv == ['--version']:\n"
            "    print('0.2.7')\n"
            "elif argv == ['--namespace', '--json-v1']:\n"
            "    print(json.dumps(envelope()))\n"
            "elif len(argv) == 3 and argv[0] == '--status' and argv[2] == '--json-v1':\n"
            "    result = envelope()\n"
            "    name = argv[1]\n"
            "    entry = state.get('entry')\n"
            "    if state.get('malformed'):\n"
            "        result['unexpected'] = 'secret-output-must-not-leak'\n"
            "        result['session'] = {'name': name, 'status': 'absent'}\n"
            "    elif entry is None:\n"
            "        result['session'] = {'name': name, 'status': 'absent'}\n"
            "    else:\n"
            "        result['session'] = dict(entry)\n"
            "        result['session']['name'] = name\n"
            "    print(json.dumps(result))\n"
            "elif len(argv) >= 4 and argv[0] == 'start':\n"
            "    name, project = argv[1], argv[2]\n"
            "    if state.get('start_mode') != 'absent':\n"
            "        state['entry'] = {'name': name, 'status': 'managed', 'state': 'detached', 'path': project}\n"
            "    state_path.write_text(json.dumps(state), encoding='utf-8')\n"
            "    if state.get('start_mode') == 'timeout':\n"
            "        time.sleep(5)\n"
            "    if state.get('start_mode') == 'nonzero':\n"
            "        raise SystemExit(1)\n"
            "else:\n"
            "    raise SystemExit(2)\n",
            encoding="utf-8",
        )
        self.launcher.chmod(self.launcher.stat().st_mode | stat.S_IXUSR)

    def _adapter(self, **kwargs: object) -> object:
        return self.adapter_module.LocalStartAdapter(
            self.launcher,
            approved_workspace_roots=[str(self.root)],
            approved_codex_args=[(), ("--model", "reviewed")],
            **kwargs,
        )

    def _environment(self) -> dict[str, str]:
        return {
            "ADAPTER_LOG": str(self.log),
            "ADAPTER_STATE": str(self.state),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }

    def _read_argv(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def _set_state(self, payload: dict[str, object]) -> None:
        self.state.write_text(json.dumps(payload), encoding="utf-8")

    def test_start_uses_the_exact_documented_argv_sequence(self) -> None:
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            result = self._adapter().start(
                "vendor-skill-task",
                str(self.project),
                codex_args=("--model", "reviewed"),
            )

        self.assertFalse(result.idempotent)
        self.assertTrue(result.start_acknowledged)
        self.assertEqual(
            self._read_argv(),
            [
                ["--version"],
                ["--namespace", "--json-v1"],
                ["--status", "vendor-skill-task", "--json-v1"],
                [
                    "start",
                    "vendor-skill-task",
                    str(self.project),
                    "--",
                    "--model",
                    "reviewed",
                ],
                ["--status", "vendor-skill-task", "--json-v1"],
            ],
        )

    def test_same_name_same_path_is_idempotent_without_start_mutation(self) -> None:
        self._set_state(
            {
                "entry": {
                    "name": "vendor-skill-task",
                    "status": "managed",
                    "state": "attached",
                    "path": str(self.project),
                }
            }
        )
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            result = self._adapter().start("vendor-skill-task", str(self.project))

        self.assertTrue(result.idempotent)
        self.assertEqual(
            self._read_argv(),
            [
                ["--version"],
                ["--namespace", "--json-v1"],
                ["--status", "vendor-skill-task", "--json-v1"],
            ],
        )

    def test_same_name_different_path_is_a_safe_conflict(self) -> None:
        other_project = self.root / "other-project"
        other_project.mkdir()
        self._set_state(
            {
                "entry": {
                    "name": "vendor-skill-task",
                    "status": "managed",
                    "state": "detached",
                    "path": str(other_project),
                }
            }
        )
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ConflictError):
                self._adapter().start("vendor-skill-task", str(self.project))

        self.assertNotIn("start", [argv[0] for argv in self._read_argv()])

    def test_malformed_schema_is_rejected_without_leaking_raw_output(self) -> None:
        self._set_state({"malformed": True})
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ProtocolError) as raised:
                self._adapter().start("vendor-skill-task", str(self.project))

        self.assertNotIn("secret-output-must-not-leak", str(raised.exception))
        self.assertNotIn("start", [argv[0] for argv in self._read_argv()])

    def test_strict_json_contract_rejects_duplicate_drift_and_unknown_fields(
        self,
    ) -> None:
        adapter = self._adapter()
        with self.assertRaises(self.adapter_module.ProtocolError):
            adapter._read_json('{"schema_version":1,"schema_version":1}', "status")

        namespace = self.adapter_module.Namespace(
            manager_id="reviewed-manager", session_prefix="scope"
        )
        envelope = {
            "schema_version": 1,
            "manager_version": "0.2.7",
            "namespace": {
                "manager_id": namespace.manager_id,
                "session_prefix": namespace.session_prefix,
            },
        }
        invalid_envelopes = (
            {**envelope, "schema_version": True},
            {**envelope, "manager_version": "0.2.8"},
            {
                **envelope,
                "namespace": {
                    "manager_id": namespace.manager_id,
                    "session_prefix": "scope",
                    "unexpected": "value",
                },
            },
        )
        for payload in invalid_envelopes:
            with self.subTest(payload=payload):
                with self.assertRaises(self.adapter_module.ProtocolError):
                    adapter._validate_envelope(
                        payload,
                        "0.2.7",
                        {"schema_version", "manager_version", "namespace"},
                    )

        invalid_sessions = (
            {"name": "vendor-skill-task", "status": "unknown"},
            {
                "name": "vendor-skill-task",
                "status": "absent",
                "unexpected": "value",
            },
            {
                "name": "vendor-skill-task",
                "status": "managed",
                "state": "closed",
                "path": str(self.project),
            },
            {
                "name": "vendor-skill-task",
                "status": "managed",
                "state": "detached",
                "path": str(self.project) + "/../project",
            },
        )
        for session in invalid_sessions:
            payload = {**envelope, "session": session}
            with self.subTest(session=session):
                with mock.patch.object(
                    adapter, "_run_checked", return_value=json.dumps(payload)
                ):
                    with self.assertRaises(self.adapter_module.ProtocolError):
                        adapter._read_status("vendor-skill-task", "0.2.7", namespace)

        drifted = {
            **envelope,
            "namespace": {"manager_id": "another-manager", "session_prefix": "scope"},
            "session": {"name": "vendor-skill-task", "status": "absent"},
        }
        with mock.patch.object(
            adapter, "_run_checked", return_value=json.dumps(drifted)
        ):
            with self.assertRaises(self.adapter_module.ProtocolError):
                adapter._read_status("vendor-skill-task", "0.2.7", namespace)

    def test_timeout_reconciles_to_the_verified_managed_session(self) -> None:
        self._set_state({"start_mode": "timeout"})
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            # Leave ample startup headroom for loaded CI runners; only the
            # fake start branch's deliberate five-second sleep should expire.
            result = self._adapter(timeout_seconds=2.0).start(
                "vendor-skill-task", str(self.project)
            )

        self.assertFalse(result.idempotent)
        self.assertFalse(result.start_acknowledged)
        self.assertEqual(result.state, "detached")
        self.assertEqual(
            self._read_argv()[-1], ["--status", "vendor-skill-task", "--json-v1"]
        )

    def test_interrupt_during_start_still_reconciles_the_fifth_command(self) -> None:
        adapter = self._adapter()
        original_run = adapter._run
        calls: list[tuple[str, ...]] = []

        def interrupt_after_mutation(argv: tuple[str, ...]) -> object:
            calls.append(argv)
            if argv[1:2] == ("start",):
                self._set_state(
                    {
                        "entry": {
                            "name": "vendor-skill-task",
                            "status": "managed",
                            "state": "detached",
                            "path": str(self.project),
                        }
                    }
                )
                raise KeyboardInterrupt
            return original_run(argv)

        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with mock.patch.object(
                adapter, "_run", side_effect=interrupt_after_mutation
            ):
                result = adapter.start("vendor-skill-task", str(self.project))

        self.assertFalse(result.start_acknowledged)
        self.assertFalse(result.idempotent)
        self.assertEqual(
            calls,
            [
                (str(self.launcher), "--version"),
                (str(self.launcher), "--namespace", "--json-v1"),
                (str(self.launcher), "--status", "vendor-skill-task", "--json-v1"),
                (
                    str(self.launcher),
                    "start",
                    "vendor-skill-task",
                    str(self.project),
                    "--",
                ),
                (str(self.launcher), "--status", "vendor-skill-task", "--json-v1"),
            ],
        )

    def test_portable_extended_acl_rejection_fails_closed(self) -> None:
        with mock.patch.object(self.adapter_module.sys, "platform", "darwin"):
            with mock.patch.object(
                self.adapter_module,
                "_darwin_acl_has_unsafe_allow_entries",
                return_value=True,
            ) as checked:
                with self.assertRaises(self.adapter_module.ValidationError):
                    self._adapter()
        self.assertTrue(checked.called)

    def test_adapter_rejects_python_below_the_documented_minimum(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "integration_adapter_below_minimum", REPOSITORY / "integration_adapter.py"
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "version_info", (3, 10, 99)):
            with self.assertRaisesRegex(RuntimeError, "Python 3.11"):
                spec.loader.exec_module(module)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS extended ACLs")
    def test_darwin_extended_acl_is_rejected(self) -> None:
        subprocess.run(
            ["/bin/chmod", "+a", "everyone allow add_file,delete", str(self.project)],
            check=True,
            capture_output=True,
            text=True,
        )
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ValidationError):
                self._adapter().start("vendor-skill-task", str(self.project))

    def test_launcher_replacement_after_selection_is_rejected(self) -> None:
        adapter = self._adapter()
        replacement = self.root / "replacement-launcher"
        replacement.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        replacement.chmod(replacement.stat().st_mode | stat.S_IXUSR)
        replacement.replace(self.launcher)

        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ValidationError):
                adapter.start("vendor-skill-task", str(self.project))

        self.assertFalse(self.log.exists())

    def test_unsafe_launcher_and_project_ancestors_are_rejected(self) -> None:
        unsafe = self.root / "unsafe-ancestor"
        unsafe.mkdir()
        unsafe.chmod(0o777)
        unsafe_launcher = unsafe / "fake-codex-tmux"
        unsafe_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        unsafe_launcher.chmod(0o700)
        unsafe_project = unsafe / "project"
        unsafe_project.mkdir(mode=0o700)

        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(
                str(unsafe_launcher), approved_projects=[str(self.project)]
            )
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ValidationError):
                self._adapter().start("vendor-skill-task", str(unsafe_project))

        self.assertFalse(self.log.exists())

    def test_noncanonical_launcher_and_project_spellings_are_rejected(self) -> None:
        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(
                str(self.launcher.parent) + "/./" + self.launcher.name,
                approved_workspace_roots=[str(self.root)],
            )

        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.ValidationError):
                self._adapter().start(
                    "vendor-skill-task",
                    str(self.project.parent) + "/./" + self.project.name,
                )

        self.assertFalse(self.log.exists())

    def test_raw_path_and_approved_scope_are_enforced_by_the_adapter(self) -> None:
        sibling = self.root / "sibling-project"
        sibling.mkdir()
        linked = self.root / "project-link"
        linked.symlink_to(self.project, target_is_directory=True)
        restricted = self.adapter_module.LocalStartAdapter(
            str(self.launcher),
            approved_workspace_roots=[str(self.project)],
        )

        with mock.patch.dict(os.environ, self._environment(), clear=False):
            for unsafe in (
                self.project,
                str(self.project.parent) + "/./" + self.project.name,
                str(linked),
                str(sibling),
            ):
                with self.subTest(project=unsafe):
                    with self.assertRaises(self.adapter_module.ValidationError):
                        restricted.start("vendor-skill-task", unsafe)

        exact = self.adapter_module.LocalStartAdapter(
            str(self.launcher),
            approved_projects=[str(self.project)],
        )
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            exact.start("vendor-skill-task", str(self.project))
            with self.assertRaises(self.adapter_module.ValidationError):
                exact.start("vendor-skill-other", str(sibling))

    def test_policy_is_required_and_entries_must_be_raw_canonical_paths(self) -> None:
        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(str(self.launcher))
        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(
                str(self.launcher),
                approved_workspace_roots=[str(self.root) + "/."],
            )

    def test_broad_policy_entries_and_projects_are_rejected_before_execution(
        self,
    ) -> None:
        broad_paths = ("/", str(Path.home().resolve()))
        for broad in broad_paths:
            with self.subTest(broad=broad, policy="root"):
                with self.assertRaises(self.adapter_module.ValidationError):
                    self.adapter_module.LocalStartAdapter(
                        str(self.launcher), approved_workspace_roots=[broad]
                    )
            with self.subTest(broad=broad, policy="project"):
                with self.assertRaises(self.adapter_module.ValidationError):
                    self.adapter_module.LocalStartAdapter(
                        str(self.launcher), approved_projects=[broad]
                    )
            with self.subTest(broad=broad, supplied_project=True):
                with self.assertRaises(self.adapter_module.ValidationError):
                    self._adapter().start("vendor-skill-task", broad)
        self.assertFalse(self.log.exists())

    def test_names_and_arguments_fail_closed_before_start_mutation(self) -> None:
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            for name in (
                "review",
                "scope-vendor-task",
                "vendor--task",
                "vendor skill-task",
            ):
                with self.subTest(name=name):
                    with self.assertRaises(self.adapter_module.ValidationError):
                        self._adapter().start(name, str(self.project))
        with self.assertRaises(self.adapter_module.ValidationError):
            self._adapter().start(
                "vendor-skill-task", str(self.project), codex_args=("--danger",)
            )
        with self.assertRaises(self.adapter_module.ValidationError):
            self._adapter().start(
                "vendor-skill-task", str(self.project), codex_args="--danger"
            )
        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(
                str(self.launcher),
                approved_workspace_roots=[str(self.root)],
                approved_codex_args=[("--model\0unsafe",)],
            )
        with self.assertRaises(self.adapter_module.ValidationError):
            self.adapter_module.LocalStartAdapter(
                str(self.launcher),
                approved_workspace_roots=[str(self.root)],
                approved_codex_args=["--danger"],
            )
        self.assertNotIn("start", [argv[0] for argv in self._read_argv()])

    def test_absent_post_start_outcome_fails_closed(self) -> None:
        self._set_state({"start_mode": "absent"})
        with mock.patch.dict(os.environ, self._environment(), clear=False):
            with self.assertRaises(self.adapter_module.UnknownOutcomeError):
                self._adapter().start("vendor-skill-task", str(self.project))

        self.assertEqual(
            self._read_argv()[-1], ["--status", "vendor-skill-task", "--json-v1"]
        )

    def test_root_and_bundled_reference_are_byte_identical(self) -> None:
        bundled = (
            REPOSITORY
            / "skills"
            / "setup-codex-tmux-sessions"
            / "references"
            / "integration_adapter.py"
        )
        self.assertEqual(
            (REPOSITORY / "integration_adapter.py").read_bytes(), bundled.read_bytes()
        )


class BundledIntegrationAdapterTests(IntegrationAdapterTests):
    adapter_module = bundled_adapter_module


if __name__ == "__main__":
    unittest.main()
