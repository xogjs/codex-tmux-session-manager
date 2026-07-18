"""Focused security regressions for the uninstaller ownership checks."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from typing import Any, Dict, Optional, Tuple
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
UNINSTALL = (
    REPOSITORY / "skills" / "setup-codex-tmux-sessions" / "scripts" / "uninstall.py"
)


def load_uninstaller() -> Any:
    spec = importlib.util.spec_from_file_location("uninstaller_security", UNINSTALL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UninstallerSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.uninstaller = load_uninstaller()

    def valid_v2_config(self, config_dir: Path, codex_home: Path) -> dict[str, object]:
        return {
            "schema_version": 1,
            "installer_schema_version": 2,
            "managed_by": self.uninstaller.TOOL,
            "manager_id": "manager-id",
            "account_identity": {
                "uid": os.getuid(),
                "home": str(Path.home()),
                "codex_home": str(codex_home),
                "config_dir": str(config_dir),
            },
            "tmux_binary": "/usr/bin/tmux",
            "python_binary": str(Path(os.sys.executable).resolve()),
            "codex_binary": "/usr/bin/codex",
            "codex_launcher": str(config_dir / "codex_launcher.sh"),
            "session_prefix": "codex",
            "alias_codex": False,
            "codex_home": str(codex_home),
            "bin_dir": "/tmp/bin",
            "shell_rc": "/tmp/shellrc",
            "artifact_hashes": {
                "manager": "0" * 64,
                "internal_launcher": "1" * 64,
                "shim": "2" * 64,
            },
            "dependency_hashes": {
                "python_binary": "3" * 64,
                "tmux_binary": "4" * 64,
                "codex_binary": "5" * 64,
                "codex_launcher": "1" * 64,
            },
        }

    def write_v2_install(
        self,
        root: Path,
        bin_dir: Optional[Path] = None,
        shell_rc: Optional[Path] = None,
    ) -> Tuple[Dict[str, object], Dict[str, Path]]:
        """Create a minimal, ownership-valid schema-v2 install image."""
        config_dir = root / "config"
        codex_home = root / "codex-home"
        chosen_bin = bin_dir or root / "bin"
        chosen_rc = shell_rc or root / "shellrc"
        config_dir.mkdir(parents=True)
        chosen_bin.mkdir(parents=True)
        codex_home.mkdir(parents=True)
        config = self.valid_v2_config(config_dir, codex_home)
        config["bin_dir"] = str(chosen_bin)
        config["shell_rc"] = str(chosen_rc)
        manager_id = str(config["manager_id"])
        artifacts = {
            "manager": config_dir / "codex_tmux.py",
            "internal_launcher": config_dir / "codex_launcher.sh",
            "shim": chosen_bin / "codex-tmux",
        }
        contents = {
            "manager": "#!/usr/bin/env python3\n{}\n".format(
                self.uninstaller.scoped_marker(
                    self.uninstaller.MANAGER_MARKER, manager_id
                )
            ),
            "internal_launcher": "#!/usr/bin/env sh\n{}\n".format(
                self.uninstaller.scoped_marker(
                    self.uninstaller.LAUNCHER_MARKER, manager_id
                )
            ),
            "shim": "#!/usr/bin/env sh\n{}\n".format(
                self.uninstaller.scoped_marker(self.uninstaller.SHIM_MARKER, manager_id)
            ),
        }
        hashes = config["artifact_hashes"]
        assert isinstance(hashes, dict)
        for name, path in artifacts.items():
            path.write_text(contents[name], encoding="utf-8")
            hashes[name] = self.uninstaller.file_digest(path)
        dependency_hashes = config["dependency_hashes"]
        assert isinstance(dependency_hashes, dict)
        dependency_hashes["codex_launcher"] = hashes["internal_launcher"]
        (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return config, artifacts

    def test_v2_identity_requires_every_current_value(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            config_dir = root / "config"
            codex_home = root / "codex-home"
            config = self.valid_v2_config(config_dir, codex_home)
            self.uninstaller.exact_v2_config(config, config_dir, codex_home)

            for name, value in (
                ("uid", os.getuid() + 1),
                ("home", str(root / "other-home")),
                ("codex_home", str(root / "other-codex-home")),
                ("config_dir", str(root / "other-config")),
            ):
                changed = json.loads(json.dumps(config))
                changed["account_identity"][name] = value
                with self.assertRaisesRegex(RuntimeError, "identity or scope"):
                    self.uninstaller.exact_v2_config(changed, config_dir, codex_home)

            malformed_hashes = []
            missing_manifest = json.loads(json.dumps(config))
            missing_manifest.pop("artifact_hashes")
            malformed_hashes.append(missing_manifest)
            missing_key = json.loads(json.dumps(config))
            missing_key["artifact_hashes"].pop("manager")
            malformed_hashes.append(missing_key)
            invalid_digest = json.loads(json.dumps(config))
            invalid_digest["artifact_hashes"]["manager"] = "0" * 63
            malformed_hashes.append(invalid_digest)
            boolean_schema = json.loads(json.dumps(config))
            boolean_schema["schema_version"] = True
            malformed_hashes.append(boolean_schema)
            boolean_uid = json.loads(json.dumps(config))
            boolean_uid["account_identity"]["uid"] = True
            malformed_hashes.append(boolean_uid)
            for malformed in malformed_hashes:
                with self.subTest(artifact_hashes=malformed.get("artifact_hashes")):
                    with self.assertRaisesRegex(RuntimeError, "malformed schema v2"):
                        self.uninstaller.exact_v2_config(
                            malformed, config_dir, codex_home
                        )

    def test_session_shutdown_uses_the_manifest_pinned_python(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            manager_id = "manager-id"
            data_path = root / "codex_tmux.py"
            data_path.write_text(
                "#!/usr/bin/env python3\n{}\n".format(
                    self.uninstaller.scoped_marker(
                        self.uninstaller.MANAGER_MARKER, manager_id
                    )
                ),
                encoding="utf-8",
            )
            pinned_python = root / "pinned-python"
            pinned_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            pinned_python.chmod(0o700)
            pinned_digest = hashlib.sha256(pinned_python.read_bytes()).hexdigest()
            config_path = root / "config.json"
            config_path.write_text("{}\n", encoding="utf-8")

            completed = mock.Mock(returncode=0)
            with (
                mock.patch.object(
                    self.uninstaller.sys,
                    "executable",
                    str(root / "different-uninstaller-python"),
                ),
                mock.patch.object(
                    self.uninstaller.subprocess,
                    "run",
                    return_value=completed,
                ) as run_mock,
            ):
                stopped = self.uninstaller.stop_sessions(
                    config_path,
                    data_path,
                    manager_id,
                    pinned_python,
                    pinned_digest,
                    False,
                )

            self.assertTrue(stopped)
            argv = run_mock.call_args.args[0]
            self.assertEqual(
                argv,
                [
                    str(pinned_python),
                    "-I",
                    str(data_path),
                    "--config",
                    str(config_path),
                    "stop-all",
                    "--yes",
                ],
            )

            with (
                mock.patch.object(
                    self.uninstaller.subprocess,
                    "run",
                    return_value=completed,
                ) as drift_run,
                self.assertRaisesRegex(RuntimeError, "hash does not match"),
            ):
                self.uninstaller.stop_sessions(
                    config_path,
                    data_path,
                    manager_id,
                    pinned_python,
                    "0" * 64,
                    False,
                )
            drift_run.assert_not_called()

    def test_legacy_manifest_is_exact_before_any_stored_scope_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            config_dir = root / "config"
            config_dir.mkdir()
            config = {
                "schema_version": 1,
                "managed_by": self.uninstaller.TOOL,
                "manager_id": "manager-id",
                "tmux_binary": "/usr/bin/tmux",
                "codex_launcher": str(config_dir / "codex_launcher.sh"),
                "session_prefix": "codex",
                "alias_codex": False,
            }
            self.uninstaller.exact_legacy_config(config, config_dir)

            for name, value in (
                ("bin_dir", str(root / "injected-bin")),
                ("shell_rc", str(root / "injected-rc")),
                ("schema_version", True),
                ("alias_codex", 1),
            ):
                malformed = dict(config)
                malformed[name] = value
                with self.subTest(name=name):
                    with self.assertRaisesRegex(RuntimeError, "malformed legacy"):
                        self.uninstaller.exact_legacy_config(malformed, config_dir)

            (config_dir / "config.json").write_text(
                json.dumps(config), encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "refusing broad --bin-dir"):
                self.uninstaller.main(
                    [
                        "--config-dir",
                        str(config_dir),
                        "--bin-dir",
                        str(Path.home()),
                    ]
                )
            self.assertTrue((config_dir / "config.json").is_file())

    def test_alias_preflight_requires_one_exact_literal_and_removes_only_it(
        self,
    ) -> None:
        manager_id = "manager-id"
        start, end = self.uninstaller.block_markers(manager_id)
        expected = (
            "{}\nalias codex='/tmp/bin/codex-tmux'\n"
            "alias codex-cli='/tmp/bin/codex-cli'\n{}\n"
        ).format(start, end)
        expected_bytes = expected.encode("utf-8")
        self.uninstaller.require_exact_alias_block(
            expected_bytes, expected_bytes, start, end
        )

        with self.assertRaisesRegex(RuntimeError, "modified, missing, or duplicated"):
            self.uninstaller.require_exact_alias_block(
                expected_bytes + expected_bytes, expected_bytes, start, end
            )
        tampered = expected.replace("codex-cli", "alternate-cli", 1)
        with self.assertRaisesRegex(RuntimeError, "modified, missing, or duplicated"):
            self.uninstaller.require_exact_alias_block(
                tampered.encode("utf-8"), expected_bytes, start, end
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            rc_path = root / "shellrc"
            prefix = b"export KEEP=1\r\n"
            suffix = b"# user content\r\n\r\n"
            original = prefix + expected.encode("utf-8") + suffix
            rc_path.write_bytes(original)
            self.uninstaller.require_exact_alias_block(
                original, expected_bytes, start, end
            )
            updated = original.replace(expected_bytes, b"", 1)
            self.assertEqual(updated, prefix + suffix)

            rc_path.write_text(expected + tampered, encoding="utf-8")
            before = rc_path.read_bytes()
            with self.assertRaisesRegex(
                RuntimeError, "modified, missing, or duplicated"
            ):
                self.uninstaller.require_exact_alias_block(
                    before, expected_bytes, start, end
                )
            self.assertEqual(rc_path.read_bytes(), before)

    def test_legacy_alias_preflight_also_requires_one_exact_literal(self) -> None:
        expected = self.uninstaller.legacy_managed_block(Path("/tmp/bin"))
        self.uninstaller.require_exact_alias_block(
            expected,
            expected,
            self.uninstaller.LEGACY_BLOCK_START,
            self.uninstaller.LEGACY_BLOCK_END,
        )
        with self.assertRaisesRegex(RuntimeError, "modified, missing, or duplicated"):
            self.uninstaller.require_exact_alias_block(
                expected + expected,
                expected,
                self.uninstaller.LEGACY_BLOCK_START,
                self.uninstaller.LEGACY_BLOCK_END,
            )

    def test_incomplete_rollback_reports_and_retains_recovery_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            target = root / "target"
            target.write_text("before", encoding="utf-8")
            rollback = self.uninstaller.Rollback()
            try:
                rollback.capture(target, "target")
                target.write_text("after", encoding="utf-8")
                rollback.register_created(target)
                report = io.StringIO()
                with (
                    contextlib.redirect_stderr(report),
                    mock.patch.object(
                        self.uninstaller.shutil,
                        "copy2",
                        side_effect=OSError("injected restore failure"),
                    ),
                ):
                    rollback.restore()
                rollback.close()
                self.assertTrue(rollback._temporary.is_dir())
                self.assertIn(
                    b"before",
                    [path.read_bytes() for path in rollback._temporary.iterdir()],
                )
                self.assertIn("recovery backups retained", report.getvalue())
                self.assertIn("injected restore failure", report.getvalue())
            finally:
                shutil.rmtree(rollback._temporary, ignore_errors=True)

    def test_legacy_skill_manifest_is_immutable_and_ignores_modes(self) -> None:
        self.assertEqual(
            self.uninstaller.LEGACY_SKILL_TREE_CONTENT_SHA256,
            "6f7d5c9b5f940efc813b79a694df321f995e64b4766c906f01cace8cbc477ee3",
        )
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            marker = skill / ".codex-tmux-session-manager-installed"
            marker.write_text("codex-tmux-session-manager\n", encoding="utf-8")
            (skill / "scripts" / "example.py").write_text(
                "print('synthetic')\n", encoding="utf-8"
            )
            legacy_digest = self.uninstaller.legacy_tree_digest(skill)
            v2_digest = self.uninstaller.tree_digest(skill)

            marker.chmod(stat.S_IMODE(marker.stat().st_mode) ^ stat.S_IXUSR)
            self.assertEqual(self.uninstaller.legacy_tree_digest(skill), legacy_digest)
            self.assertNotEqual(self.uninstaller.tree_digest(skill), v2_digest)

    def test_legacy_manager_allowlist_has_only_the_immutable_release_digest(
        self,
    ) -> None:
        self.assertEqual(
            self.uninstaller.legacy_manager_digests(),
            {self.uninstaller.LEGACY_MANAGER_PAYLOAD_SHA256},
        )

    def test_default_uninstall_removes_config_without_touching_codex_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            config, artifacts = self.write_v2_install(root)
            codex_home = Path(str(config["codex_home"]))
            login = codex_home / "auth.json"
            login.write_text("user login\n", encoding="utf-8")

            self.assertEqual(
                self.uninstaller.main(["--config-dir", str(root / "config")]), 0
            )

            self.assertFalse((root / "config" / "config.json").exists())
            self.assertTrue(login.exists())
            self.assertTrue(all(not path.exists() for path in artifacts.values()))

    def test_alias_disabled_declared_backup_is_preflighted_before_session_stop(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            config, artifacts = self.write_v2_install(root)
            backup = root / "shellrc.codex-tmux-session-manager.bak"
            backup.write_bytes(b"modified backup\n")
            config["shell_rc_backup_sha256"] = "0" * 64
            config_path = root / "config" / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            with mock.patch.object(self.uninstaller, "stop_sessions") as stop:
                with self.assertRaisesRegex(
                    RuntimeError, "modified shell startup backup"
                ):
                    self.uninstaller.main(
                        ["--config-dir", str(root / "config"), "--stop-sessions"]
                    )

            stop.assert_not_called()
            self.assertTrue(config_path.is_file())
            self.assertTrue(all(path.is_file() for path in artifacts.values()))

    def test_v2_rejects_coherent_markerless_or_duplicate_artifacts(self) -> None:
        marker_names = {
            "manager": self.uninstaller.MANAGER_MARKER,
            "internal_launcher": self.uninstaller.LAUNCHER_MARKER,
            "shim": self.uninstaller.SHIM_MARKER,
        }
        for change in ("missing", "duplicate"):
            for artifact_name, marker in marker_names.items():
                with self.subTest(change=change, artifact=artifact_name):
                    with tempfile.TemporaryDirectory() as temporary:
                        root = self.uninstaller.lexical_path(
                            Path(temporary), "test root"
                        )
                        config, artifacts = self.write_v2_install(root)
                        path = artifacts[artifact_name]
                        scoped = self.uninstaller.scoped_marker(
                            marker, str(config["manager_id"])
                        )
                        content = path.read_text(encoding="utf-8")
                        if change == "missing":
                            content = content.replace(scoped, "# foreign marker", 1)
                        else:
                            content += scoped + "\n"
                        path.write_text(content, encoding="utf-8")
                        hashes = config["artifact_hashes"]
                        assert isinstance(hashes, dict)
                        hashes[artifact_name] = self.uninstaller.file_digest(path)
                        if artifact_name == "internal_launcher":
                            dependency_hashes = config["dependency_hashes"]
                            assert isinstance(dependency_hashes, dict)
                            dependency_hashes["codex_launcher"] = hashes[artifact_name]
                        config_path = root / "config" / "config.json"
                        config_path.write_text(json.dumps(config), encoding="utf-8")

                        with self.assertRaisesRegex(
                            RuntimeError, "missing, modified, or foreign"
                        ):
                            self.uninstaller.main(
                                ["--config-dir", str(root / "config")]
                            )
                        self.assertTrue(path.exists())
                        self.assertTrue(config_path.exists())

    def test_v2_overlapping_manifest_paths_fail_before_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.uninstaller.lexical_path(Path(temporary), "test root")
            config_dir = root / "config"
            config, artifacts = self.write_v2_install(root, bin_dir=config_dir / "bin")
            config_path = config_dir / "config.json"

            with self.assertRaisesRegex(RuntimeError, "overlapping managed paths"):
                self.uninstaller.main(["--config-dir", str(config_dir)])

            self.assertTrue(config_path.exists())
            self.assertTrue(all(path.exists() for path in artifacts.values()))


if __name__ == "__main__":
    unittest.main()
