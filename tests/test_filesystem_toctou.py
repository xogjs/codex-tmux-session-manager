"""Deterministic regressions for validation-to-mutation replacement races.

These tests replace files at the narrow seams where an otherwise valid install
has already passed its ownership validation.  A safe implementation must fail
closed and leave the foreign replacement in place rather than deleting or
overwriting it.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
import shutil
from typing import Any
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
SCRIPTS = REPOSITORY / "skills" / "setup-codex-tmux-sessions" / "scripts"
INSTALL = SCRIPTS / "install.py"
UNINSTALL = SCRIPTS / "uninstall.py"
MANAGER = SCRIPTS / "codex_tmux.py"


def load_module(name: str, source: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, source)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FilesystemTOCTOUTests(unittest.TestCase):
    """Run installer/uninstaller mains in one process to patch race seams."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-toctou-test-"
        )
        self.root = Path(self.temporary_directory.name)
        self.home = self.root / "home"
        self.codex_home = self.root / "codex-home"
        self.config_dir = self.root / "config"
        self.bin_dir = self.root / "bin"
        self.rc_path = self.root / "shellrc"
        self.home.mkdir()
        self.fake_codex = self.root / "codex"
        self.fake_tmux = self.root / "tmux"
        self._copy_native_executable(self.fake_codex)
        self._write_executable(self.fake_tmux, "#!/bin/sh\nprintf 'tmux 3.4\\n'\n")
        self.installer = load_module("toctou_installer", INSTALL)
        self.uninstaller = load_module("toctou_uninstaller", UNINSTALL)
        self.manager = load_module("toctou_manager", MANAGER)
        self.environment = {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "SHELL": "/bin/zsh",
        }

    def tearDown(self) -> None:
        sys.modules.pop("toctou_installer", None)
        sys.modules.pop("toctou_uninstaller", None)
        sys.modules.pop("toctou_manager", None)
        self.temporary_directory.cleanup()

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    @staticmethod
    def _copy_native_executable(path: Path) -> None:
        shutil.copyfile(Path(sys.executable), path)
        path.chmod(0o700)

    @staticmethod
    def _atomic_replace(path: Path, content: bytes) -> None:
        replacement = path.with_name(".{}-external".format(path.name))
        replacement.write_bytes(content)
        os.replace(replacement, path)

    def install_arguments(self) -> list[str]:
        return [
            "--codex-bin",
            str(self.fake_codex),
            "--tmux-bin",
            str(self.fake_tmux),
            "--codex-home",
            str(self.codex_home),
            "--config-dir",
            str(self.config_dir),
            "--bin-dir",
            str(self.bin_dir),
            "--shell-rc",
            str(self.rc_path),
        ]

    def install_v2(self) -> None:
        with mock.patch.dict(os.environ, self.environment, clear=False):
            self.assertEqual(self.installer.main(self.install_arguments()), 0)

    def update_v2(self) -> int:
        with mock.patch.dict(os.environ, self.environment, clear=False):
            return self.installer.main(self.install_arguments())

    def uninstall_v2(self) -> int:
        with mock.patch.dict(os.environ, self.environment, clear=False):
            return self.uninstaller.main(
                ["--config-dir", str(self.config_dir), "--stop-sessions"]
            )

    def owned_artifacts(self) -> tuple[Path, ...]:
        return (
            self.config_dir / "config.json",
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
        )

    def test_dependency_digests_reject_replacement_and_chmod_during_read(
        self,
    ) -> None:
        digest_functions = (
            ("installer", self.installer.secure_dependency_digest),
            ("runtime", self.manager.secure_file_digest),
            ("uninstaller", self.uninstaller.secure_dependency_digest),
        )
        original_read = os.read
        for label, digest_function in digest_functions:
            with self.subTest(component=label, race="replace"):
                executable = self.root / "{}-replace-executable".format(label)
                self._write_executable(executable, "#!/bin/sh\nexit 0\n")
                replacement = executable.with_name(executable.name + "-replacement")
                replaced = False

                def replace_after_read(descriptor: int, size: int) -> bytes:
                    nonlocal replaced
                    data = original_read(descriptor, size)
                    if not replaced:
                        replaced = True
                        self._write_executable(replacement, "#!/bin/sh\nexit 9\n")
                        os.replace(replacement, executable)
                    return data

                with (
                    mock.patch.object(
                        self.installer.os, "read", side_effect=replace_after_read
                    ),
                    self.assertRaisesRegex(RuntimeError, "changed"),
                ):
                    digest_function(executable, label)

            with self.subTest(component=label, race="chmod"):
                executable = self.root / "{}-chmod-executable".format(label)
                self._write_executable(executable, "#!/bin/sh\nexit 0\n")
                original_mode = stat.S_IMODE(executable.stat().st_mode)
                changed = False

                def chmod_after_read(descriptor: int, size: int) -> bytes:
                    nonlocal changed
                    data = original_read(descriptor, size)
                    if not changed:
                        changed = True
                        executable.chmod(original_mode | stat.S_IWGRP)
                    return data

                try:
                    with (
                        mock.patch.object(
                            self.installer.os, "read", side_effect=chmod_after_read
                        ),
                        self.assertRaisesRegex(RuntimeError, "changed"),
                    ):
                        digest_function(executable, label)
                finally:
                    executable.chmod(original_mode)

    def test_python_311_floor_precedes_entrypoint_work(self) -> None:
        entrypoints = (
            ("installer", self.installer, lambda: self.installer.main(["--help"])),
            (
                "runtime",
                self.manager,
                lambda: self.manager.run(["--config", "/missing", "--version"]),
            ),
            (
                "uninstaller",
                self.uninstaller,
                lambda: self.uninstaller.main(["--help"]),
            ),
        )
        for label, module, entrypoint in entrypoints:
            with self.subTest(component=label):
                with (
                    mock.patch.object(module.sys, "version_info", (3, 10, 14)),
                    self.assertRaisesRegex(RuntimeError, "Python >= 3.11 is required"),
                ):
                    entrypoint()

    def test_uninstall_refuses_replacement_after_session_stop(self) -> None:
        self.install_v2()
        shim = self.bin_dir / "codex-tmux"
        replacement = b"#!/bin/sh\necho externally replaced\n"
        before = {
            path: path.read_bytes() for path in self.owned_artifacts() if path != shim
        }

        def replace_shim_after_preflight(*_args: object, **_kwargs: object) -> bool:
            self._atomic_replace(shim, replacement)
            return True

        with mock.patch.object(
            self.uninstaller, "stop_sessions", side_effect=replace_shim_after_preflight
        ):
            with self.assertRaises(RuntimeError):
                self.uninstall_v2()

        self.assertEqual(shim.read_bytes(), replacement)
        self.assertEqual(
            {path: path.read_bytes() for path in before},
            before,
        )

    def test_update_refuses_config_replacement_after_v2_validation(self) -> None:
        self.install_v2()
        config_path = self.config_dir / "config.json"
        replacement = b'{"foreign": true}\n'
        original_validate = self.installer.validate_v2_install

        def replace_config_after_validation(*args: object, **kwargs: object) -> None:
            original_validate(*args, **kwargs)
            self._atomic_replace(config_path, replacement)

        with mock.patch.object(
            self.installer,
            "validate_v2_install",
            side_effect=replace_config_after_validation,
        ):
            with self.assertRaises(RuntimeError):
                self.update_v2()

        self.assertEqual(config_path.read_bytes(), replacement)

    def test_update_refuses_shim_replacement_after_v2_validation(self) -> None:
        self.install_v2()
        shim = self.bin_dir / "codex-tmux"
        replacement = b"#!/bin/sh\necho externally replaced\n"
        original_validate = self.installer.validate_v2_install

        def replace_shim_after_validation(*args: object, **kwargs: object) -> None:
            original_validate(*args, **kwargs)
            self._atomic_replace(shim, replacement)

        with mock.patch.object(
            self.installer,
            "validate_v2_install",
            side_effect=replace_shim_after_validation,
        ):
            with self.assertRaises(RuntimeError):
                self.update_v2()

        self.assertEqual(shim.read_bytes(), replacement)

    def test_codex_native_resolution_hash_race_fails_before_writes(self) -> None:
        """A replacement after static resolution cannot become the pinned runtime."""
        replacement = self.root / "codex-replacement"
        self._copy_native_executable(replacement)
        original_digest = self.installer.secure_dependency_digest
        replaced = False

        def replace_before_codex_hash(path: Path, label: str, **kwargs: object) -> str:
            nonlocal replaced
            if label == "codex executable" and not replaced:
                replaced = True
                os.replace(replacement, path)
            return original_digest(path, label, **kwargs)

        with (
            mock.patch.dict(os.environ, self.environment, clear=False),
            mock.patch.object(
                self.installer,
                "secure_dependency_digest",
                side_effect=replace_before_codex_hash,
            ),
            self.assertRaisesRegex(RuntimeError, "changed before hashing"),
        ):
            self.installer.main(self.install_arguments())

        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

    def test_legacy_absent_rc_provenance_survives_migration(self) -> None:
        """An old install-created RC must be removed after migrate/uninstall."""
        with mock.patch.dict(os.environ, self.environment, clear=False):
            self.assertEqual(
                self.installer.main(self.install_arguments() + ["--alias-codex"]),
                0,
            )

        config_path = self.config_dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        manager_id = str(config["manager_id"])
        for key in (
            "bin_dir",
            "shell_rc",
            "account_identity",
            "installer_schema_version",
            "artifact_hashes",
            "skill_tree_sha256",
            "codex_binary",
            "python_binary",
            "dependency_hashes",
            "shell_rc_block_format",
            "shell_rc_backup_sha256",
            "shell_rc_created",
        ):
            config.pop(key, None)
        config_path.write_text(json.dumps(config), encoding="utf-8")

        data_path = self.config_dir / "codex_tmux.py"
        data = data_path.read_text(encoding="utf-8").replace(
            self.installer.scoped_marker(self.installer.MANAGER_MARKER, manager_id),
            self.installer.MANAGER_MARKER,
            1,
        )
        data_path.write_text(data, encoding="utf-8")
        shim = '#!/usr/bin/env sh\n{}\nexec python3 {} --config {} "$@"\n'.format(
            self.installer.SHIM_MARKER,
            self.installer.shell_quote(str(data_path)),
            self.installer.shell_quote(str(config_path)),
        )
        (self.bin_dir / "codex-tmux").write_text(shim, encoding="utf-8")
        launcher_lines = [
            "#!/usr/bin/env sh",
            self.installer.LAUNCHER_MARKER,
            "export CODEX_HOME={}".format(
                self.installer.shell_quote(str(self.codex_home))
            ),
            'exec {} "$@"'.format(self.installer.shell_quote(str(self.fake_codex))),
        ]
        launcher = "\n".join(launcher_lines) + "\n"
        (self.config_dir / "codex_launcher.sh").write_text(launcher, encoding="utf-8")
        (self.bin_dir / "codex-cli").write_text(launcher, encoding="utf-8")
        installed_bin = self.installer.lexical_path(self.bin_dir, "test bin_dir")
        self.rc_path.write_bytes(self.installer.legacy_managed_block(installed_bin))
        backup = self.rc_path.with_name(
            self.rc_path.name + ".codex-tmux-session-manager.bak"
        )
        self.assertFalse(backup.exists())

        with (
            mock.patch.dict(os.environ, self.environment, clear=False),
            mock.patch.object(
                self.installer,
                "validate_legacy_install",
                return_value=True,
            ),
        ):
            self.assertEqual(
                self.installer.main(
                    self.install_arguments() + ["--force-alias", "--force"]
                ),
                0,
            )

        migrated = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertIs(migrated["shell_rc_created"], True)
        self.assertTrue(backup.is_file())
        self.assertEqual(
            self.rc_path.read_bytes(),
            self.installer.managed_block(installed_bin, str(migrated["manager_id"])),
        )

        with mock.patch.dict(os.environ, self.environment, clear=False):
            self.assertEqual(
                self.uninstaller.main(["--config-dir", str(self.config_dir)]),
                0,
            )
        self.assertFalse(
            self.rc_path.exists(),
            self.rc_path.read_bytes() if self.rc_path.exists() else None,
        )
        self.assertFalse(backup.exists())


if __name__ == "__main__":
    unittest.main()
