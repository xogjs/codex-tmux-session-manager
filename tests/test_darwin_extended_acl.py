"""macOS regressions for fail-closed extended ACL validation."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib.util
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
SCRIPTS = REPOSITORY / "skills" / "setup-codex-tmux-sessions" / "scripts"


def load_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeAclFunction:
    def __init__(self, callback: Any) -> None:
        self.callback = callback
        self.argtypes: Any = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self.callback(*args)


class FakeAclLibrary:
    def __init__(
        self,
        *,
        first_entry_error: bool = False,
        tag: int = 2,
        valid: bool = True,
        free_result: int = 0,
    ) -> None:
        self.entry_calls = 0
        self.free_calls = 0
        self.acl_get_fd_np = FakeAclFunction(lambda _fd, _kind: 1)
        self.acl_valid = FakeAclFunction(lambda _acl: 0 if valid else -1)

        def get_entry(_acl: Any, selector: int, _entry: Any) -> int:
            self.entry_calls += 1
            if first_entry_error or selector == -1:
                ctypes.set_errno(errno.EINVAL)
                return -1
            return 0

        def get_tag(_entry: Any, destination: Any) -> int:
            destination._obj.value = tag
            return 0

        def free_acl(_acl: Any) -> int:
            self.free_calls += 1
            return free_result

        self.acl_get_entry = FakeAclFunction(get_entry)
        self.acl_get_tag_type = FakeAclFunction(get_tag)
        self.acl_free = FakeAclFunction(free_acl)


class DarwinAclFfiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.modules = (
            load_module("ffi_acl_installer", "install.py"),
            load_module("ffi_acl_manager", "codex_tmux.py"),
            load_module("ffi_acl_uninstaller", "uninstall.py"),
        )

    @classmethod
    def tearDownClass(cls) -> None:
        for name in ("ffi_acl_installer", "ffi_acl_manager", "ffi_acl_uninstaller"):
            sys.modules.pop(name, None)

    def result(self, module: Any, library: FakeAclLibrary) -> str | None:
        with mock.patch.object(module.sys, "platform", "darwin"):
            with mock.patch.object(module.ctypes, "CDLL", return_value=library):
                return module.descriptor_acl_error(0)

    def test_first_entry_einval_is_an_error_but_next_entry_einval_is_end(self) -> None:
        for module in self.modules:
            with self.subTest(module=module.__name__, phase="first"):
                library = FakeAclLibrary(first_entry_error=True)
                self.assertIsNotNone(self.result(module, library))
                self.assertEqual(library.free_calls, 1)
            with self.subTest(module=module.__name__, phase="next"):
                library = FakeAclLibrary()
                self.assertIsNone(self.result(module, library))
                self.assertEqual(library.entry_calls, 2)
                self.assertEqual(library.free_calls, 1)

    def test_invalid_unknown_and_free_failure_acls_fail_closed(self) -> None:
        cases = ({"valid": False}, {"tag": 99}, {"free_result": -1})
        for module in self.modules:
            for index, arguments in enumerate(cases):
                with self.subTest(module=module.__name__, case=index):
                    library = FakeAclLibrary(**arguments)
                    self.assertIsNotNone(self.result(module, library))
                    self.assertEqual(library.free_calls, 1)


class AclCleanupRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-acl-cleanup-"
        )
        self.root = Path(self.temporary_directory.name).resolve()
        self.installer = load_module("cleanup_acl_installer", "install.py")
        self.uninstaller = load_module("cleanup_acl_uninstaller", "uninstall.py")

    def tearDown(self) -> None:
        for name in ("cleanup_acl_installer", "cleanup_acl_uninstaller"):
            sys.modules.pop(name, None)
        self.temporary_directory.cleanup()

    def reject_new_regular_file(self, module: Any) -> Any:
        original = module.validate_descriptor_acl

        def reject(descriptor: int, label: str) -> None:
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RuntimeError("injected ACL rejection")
            original(descriptor, label)

        return reject

    def test_atomic_acl_rejection_closes_and_removes_new_files(self) -> None:
        cases = (
            (self.installer, self.installer.atomic_write_bytes, "write"),
            (self.installer, self.installer.atomic_create_bytes, "create"),
            (self.uninstaller, self.uninstaller.atomic_write_bytes, "uninstall-write"),
        )
        for module, operation, name in cases:
            with self.subTest(operation=name):
                destination = self.root / name
                with mock.patch.object(
                    module,
                    "validate_descriptor_acl",
                    side_effect=self.reject_new_regular_file(module),
                ):
                    with self.assertRaisesRegex(RuntimeError, "injected ACL"):
                        operation(destination, b"x", 0o600, "cleanup destination")
                self.assertFalse(destination.exists())
                self.assertEqual(list(self.root.glob(".{}-*".format(name))), [])

    def test_registry_rollback_acl_failure_never_publishes_staged_tree(self) -> None:
        labels = (
            "rollback staged registry",
            "rollback replacement registry lock",
            "rollback registry file",
        )
        for index, rejected_label in enumerate(labels):
            with self.subTest(label=rejected_label):
                parent = self.root / "parent-{}".format(index)
                parent.mkdir(mode=0o700)
                path = parent / ("sessions-" + format(index + 1, "024x"))
                parent_stat = os.stat(parent)
                snapshot = self.uninstaller.Snapshot(
                    path,
                    None,
                    True,
                    registry_files={".lock": b"", "r-00.json": b"{}"},
                    registry_parent_identity=(parent_stat.st_dev, parent_stat.st_ino),
                )
                rollback = self.uninstaller.Rollback()
                original = self.uninstaller.validate_descriptor_acl

                def reject(descriptor: int, label: str) -> None:
                    if label == rejected_label:
                        raise RuntimeError("injected rollback ACL rejection")
                    original(descriptor, label)

                try:
                    with mock.patch.object(
                        self.uninstaller,
                        "validate_descriptor_acl",
                        side_effect=reject,
                    ):
                        with self.assertRaisesRegex(RuntimeError, "injected rollback"):
                            rollback._restore_registry(snapshot)
                    self.assertFalse(path.exists())
                    self.assertFalse(
                        any(
                            item.name.startswith(".registry-restore-")
                            for item in parent.iterdir()
                        )
                    )
                finally:
                    rollback.close()


@unittest.skipUnless(sys.platform == "darwin", "requires macOS extended ACLs")
class DarwinExtendedAclTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="codex-acl-")
        self.root = Path(self.temporary_directory.name)
        self.installer = load_module("darwin_acl_installer", "install.py")
        self.manager = load_module("darwin_acl_manager", "codex_tmux.py")
        self.uninstaller = load_module("darwin_acl_uninstaller", "uninstall.py")

    def tearDown(self) -> None:
        for name in (
            "darwin_acl_installer",
            "darwin_acl_manager",
            "darwin_acl_uninstaller",
        ):
            sys.modules.pop(name, None)
        self.temporary_directory.cleanup()

    def add_acl(self, path: Path, entry: str) -> None:
        subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True)

    def remove_acl(self, path: Path, entry: str) -> None:
        subprocess.run(["/bin/chmod", "-a", entry, str(path)], check=True)

    def test_allow_acl_is_rejected_and_deny_only_acl_is_accepted(self) -> None:
        target = self.root / "target"
        target.write_text("x", encoding="utf-8")
        target.chmod(0o700)
        allow = "everyone allow read"
        deny_entries = ("everyone deny write", "everyone deny delete")
        original_mode = stat.S_IMODE(target.stat().st_mode)
        self.add_acl(target, allow)
        try:
            with target.open("rb") as handle:
                for module in (self.installer, self.manager, self.uninstaller):
                    self.assertIsNotNone(module.descriptor_acl_error(handle.fileno()))
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), original_mode)
        finally:
            self.remove_acl(target, allow)
        for entry in deny_entries:
            self.add_acl(target, entry)
        try:

            def timeout(_signum: int, _frame: Any) -> None:
                raise TimeoutError("extended ACL iteration did not terminate")

            previous_handler = signal.signal(signal.SIGALRM, timeout)
            signal.setitimer(signal.ITIMER_REAL, 2.0)
            try:
                with target.open("rb") as handle:
                    for module in (self.installer, self.manager, self.uninstaller):
                        self.assertIsNone(module.descriptor_acl_error(handle.fileno()))
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0.0)
                signal.signal(signal.SIGALRM, previous_handler)
        finally:
            for entry in reversed(deny_entries):
                self.remove_acl(target, entry)

    def test_dependency_ancestor_and_leaf_allow_acls_are_rejected(self) -> None:
        directory = (self.root / "dependency").resolve()
        directory.mkdir(mode=0o700)
        executable = directory / "tool"
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o700)
        allow = "everyone allow read"
        self.add_acl(directory, allow)
        try:
            with self.assertRaisesRegex(RuntimeError, "extended ACL"):
                self.installer.validated_executable_path(executable, "dependency")
            with self.assertRaisesRegex(self.manager.ManagerError, "extended ACL"):
                self.manager.validate_dependency_executable(executable, "dependency")
        finally:
            self.remove_acl(directory, allow)
        self.add_acl(executable, allow)
        try:
            with self.assertRaisesRegex(RuntimeError, "extended ACL"):
                self.installer.secure_dependency_digest(executable, "dependency")
            with self.assertRaisesRegex(self.manager.ManagerError, "extended ACL"):
                self.manager.secure_file_digest(executable, "dependency")
            with self.assertRaisesRegex(RuntimeError, "extended ACL"):
                self.uninstaller.secure_dependency_digest(executable, "dependency")
        finally:
            self.remove_acl(executable, allow)

    def test_remove_launch_gate_rejects_allow_acl_and_preserves_gate(self) -> None:
        directory = self.root / ("sessions-" + "0" * 24)
        directory.mkdir(mode=0o700)
        gate = directory / (".gate-" + "1" * 32)
        gate.write_bytes(b"0")
        gate.chmod(0o600)
        allow = "everyone allow read,write"
        self.add_acl(gate, allow)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            metadata = os.stat(gate, follow_symlinks=False)
            with self.assertRaises(self.manager.ManagerError):
                self.manager.SessionManager.remove_launch_gate(
                    gate,
                    directory_fd,
                    (metadata.st_dev, metadata.st_ino),
                )
            self.assertTrue(gate.exists())
        finally:
            os.close(directory_fd)
            self.remove_acl(gate, allow)

    def test_workspace_ancestor_allow_acl_is_rejected(self) -> None:
        ancestor = self.root.resolve() / "workspace-parent"
        ancestor.mkdir(mode=0o700)
        project = ancestor / "project"
        project.mkdir(mode=0o700)
        allow = "everyone allow search,add_file"
        self.add_acl(ancestor, allow)
        try:
            manager = self.manager.SessionManager.__new__(self.manager.SessionManager)
            with self.assertRaisesRegex(self.manager.ManagerError, "extended ACL"):
                manager.canonical_directory(project)
        finally:
            self.remove_acl(ancestor, allow)

    def test_internal_child_rejects_launcher_allow_acl_before_exec(self) -> None:
        root = self.root.resolve()
        registry = root / ("sessions-" + "2" * 24)
        registry.mkdir(mode=0o700)
        gate = registry / (".gate-" + "3" * 32)
        gate.write_bytes(b"1")
        gate.chmod(0o600)
        project = root / "internal-project"
        project.mkdir(mode=0o700)
        launcher = root / "launcher"
        launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        launcher.chmod(0o700)
        gate_stat = gate.stat()
        project_stat = project.stat()
        allow = "everyone allow read,write"
        self.add_acl(launcher, allow)
        try:
            result = self.manager.run_internal_launch_gate(
                [
                    str(gate),
                    str(gate_stat.st_dev),
                    str(gate_stat.st_ino),
                    str(launcher),
                    hashlib.sha256(launcher.read_bytes()).hexdigest(),
                    str(launcher),
                    hashlib.sha256(launcher.read_bytes()).hexdigest(),
                    str(project),
                    str(project_stat.st_dev),
                    str(project_stat.st_ino),
                ]
            )
            self.assertEqual(result, 125)
            self.assertEqual(gate.read_bytes(), b"1")
        finally:
            self.remove_acl(launcher, allow)

    def test_config_and_skill_tree_allow_acls_are_rejected(self) -> None:
        config = self.root / "config.json"
        config.write_text('{"schema_version":1}', encoding="utf-8")
        config.chmod(0o600)
        allow = "everyone allow read"
        self.add_acl(config, allow)
        try:
            with self.assertRaisesRegex(self.manager.ManagerError, "extended ACL"):
                self.manager.read_config(config)
        finally:
            self.remove_acl(config, allow)

        skill = self.root / "setup-codex-tmux-sessions"
        skill.mkdir(mode=0o700)
        source = skill / "SKILL.md"
        source.write_text("skill", encoding="utf-8")
        source.chmod(0o600)
        self.add_acl(source, allow)
        try:
            with self.assertRaisesRegex(RuntimeError, "extended ACL"):
                self.installer.tree_digest(skill, "skill source")
            with self.assertRaisesRegex(RuntimeError, "extended ACL"):
                self.uninstaller.tree_digest(skill)
        finally:
            self.remove_acl(source, allow)
