"""Integration tests for the installer and uninstaller.

All commands run with a temporary HOME, CODEX_HOME, configuration directory,
and shell rc file.  The one tmux test uses a separate ``-L`` socket, so it
cannot inspect or alter a developer's tmux server.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from typing import Optional, Tuple
from unittest import mock


REPOSITORY = Path(__file__).resolve().parents[1]
SCRIPTS = REPOSITORY / "skills" / "setup-codex-tmux-sessions" / "scripts"
INSTALL = SCRIPTS / "install.py"
UNINSTALL = SCRIPTS / "uninstall.py"


class InstallerTestMixin:
    """Exercise installation without using a real home, Codex, or tmux socket."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-installer-test-"
        )
        self.root = Path(self.temporary_directory.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.root / "codex-home"
        self.bin_dir = self.root / "bin"
        self.config_dir = self.root / "config"
        self.rc_path = self.root / "shellrc"
        self.fake_codex = self.root / "official-codex"
        self._copy_native_executable(self.fake_codex)
        self.real_tmux = shutil.which("tmux")
        if self.real_tmux is None:
            self.tmux = self.root / "fake-tmux"
            self._write_executable(self.tmux, "#!/bin/sh\nprintf 'tmux 3.4\\n'\n")
        else:
            self.tmux = Path(self.real_tmux)
        self.environment = {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SHELL": "/bin/zsh",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TMUX": "",
        }
        if "COVERAGE_PROCESS_CONFIG" in os.environ:
            self.environment["COVERAGE_PROCESS_CONFIG"] = os.environ[
                "COVERAGE_PROCESS_CONFIG"
            ]

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    @staticmethod
    def _copy_native_executable(path: Path) -> None:
        """Provide a disposable native executable without modifying Python."""
        shutil.copyfile(Path(sys.executable), path)
        path.chmod(0o700)

    @staticmethod
    def _host_codex_package() -> tuple[str, str]:
        machine = os.uname().machine.lower()
        if sys.platform == "darwin":
            return (
                ("darwin-arm64", "aarch64-apple-darwin")
                if machine in {"arm64", "aarch64"}
                else ("darwin-x64", "x86_64-apple-darwin")
            )
        return (
            ("linux-arm64", "aarch64-unknown-linux-musl")
            if machine in {"arm64", "aarch64"}
            else ("linux-x64", "x86_64-unknown-linux-musl")
        )

    def _official_npm_wrapper(self, *, sibling: bool = True) -> tuple[Path, Path, Path]:
        root = self.root / "node_modules" / "@openai" / "codex"
        wrapper = root / "bin" / "codex.js"
        wrapper.parent.mkdir(parents=True)
        self._write_executable(wrapper, "#!/bin/sh\nexit 0\n")
        (root / "package.json").write_text(
            json.dumps({"name": "@openai/codex", "bin": {"codex": "bin/codex.js"}}),
            encoding="utf-8",
        )
        suffix, triple = self._host_codex_package()
        runtime_root = root.parent / "codex-{}".format(suffix) if sibling else root
        native = runtime_root / "vendor" / triple / "bin" / "codex"
        native.parent.mkdir(parents=True)
        self._copy_native_executable(native)
        return wrapper, root, native

    def installer_arguments(self, *extra: str) -> list[str]:
        return [
            "--codex-bin",
            str(self.fake_codex),
            "--tmux-bin",
            str(self.tmux),
            "--shell-rc",
            str(self.rc_path),
            "--bin-dir",
            str(self.bin_dir),
            "--config-dir",
            str(self.config_dir),
            *extra,
        ]

    def run_install(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(INSTALL), *self.installer_arguments(*extra)],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

    def run_uninstall(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(UNINSTALL),
                "--codex-home",
                str(self.codex_home),
                "--shell-rc",
                str(self.rc_path),
                "--bin-dir",
                str(self.bin_dir),
                "--config-dir",
                str(self.config_dir),
                *extra,
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

    def install(self, *extra: str) -> None:
        result = self.run_install(*extra)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def config(self) -> dict[str, object]:
        return json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))

    def _registry_path(self) -> Path:
        config = self.config()
        identity = config["account_identity"]
        self.assertIsInstance(identity, dict)
        canonical_config_dir = Path(str(identity["config_dir"]))
        manager_id = str(config["manager_id"])
        session_prefix = str(config["session_prefix"])
        namespace = hashlib.sha256(
            (manager_id + "\x00" + session_prefix).encode("ascii")
        ).hexdigest()[:24]
        return canonical_config_dir / "sessions-{}".format(namespace)

    def _create_registry(
        self,
        *,
        record: Optional[object] = None,
        transient: bool = False,
    ) -> Tuple[Path, Path, Optional[Path]]:
        config = self.config()
        registry = self._registry_path()
        registry.mkdir(mode=0o700)
        registry.chmod(0o700)
        lock = registry / ".lock"
        lock.write_bytes(b"")
        lock.chmod(0o600)
        logical_name = "alpha"
        record_path = registry / "r-{}.json".format(logical_name.encode("ascii").hex())
        if record is None:
            record = {
                "schema_version": 1,
                "manager_id": config["manager_id"],
                "name": logical_name,
                "path": str(self.root / "project"),
                "last_activity": 123,
            }
        if isinstance(record, bytes):
            payload = record
        else:
            payload = (
                json.dumps(record, separators=(",", ":"), sort_keys=True).encode(
                    "utf-8"
                )
                + b"\n"
            )
        record_path.write_bytes(payload)
        record_path.chmod(0o600)
        transient_path: Optional[Path] = None
        if transient:
            transient_path = registry / (".tmp-123-" + "a" * 32)
            transient_path.write_bytes(b"partial")
            transient_path.chmod(0o600)
        return registry, record_path, transient_path

    @staticmethod
    def _create_launch_gate(
        registry: Path, state: bytes = b"0", suffix: str = "b" * 32
    ) -> Path:
        gate = registry / (".gate-" + suffix)
        gate.write_bytes(state)
        gate.chmod(0o600)
        return gate

    def _make_legacy_install(self, omit_codex_home: bool = False) -> None:
        """Convert a current install into the supported generic-marker image."""
        self.install("--alias-codex")
        config_path = self.config_dir / "config.json"
        config = self.config()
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
        if omit_codex_home:
            config.pop("codex_home", None)
        replacements = {
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-manager", manager_id
            ): "# codex-tmux-session-manager: managed-manager",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-shim", manager_id
            ): "# codex-tmux-session-manager: managed-shim",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-launcher", manager_id
            ): "# codex-tmux-session-manager: managed-launcher",
            "# >>> codex-tmux-session-manager:{} >>>".format(
                manager_id
            ): "# >>> codex-tmux-session-manager >>>",
            "# <<< codex-tmux-session-manager:{} <<<".format(
                manager_id
            ): "# <<< codex-tmux-session-manager <<<",
        }
        for path in (
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
            self.bin_dir / "codex-cli",
            self.rc_path,
        ):
            text = path.read_text(encoding="utf-8")
            for old, new in replacements.items():
                text = text.replace(old, new)
            if omit_codex_home and path.name in {
                "codex_launcher.sh",
                "codex-cli",
            }:
                text = (
                    "\n".join(
                        line
                        for line in text.splitlines()
                        if not line.startswith("export CODEX_HOME=")
                    )
                    + "\n"
                )
            path.write_text(text, encoding="utf-8")
        config_path.write_text(json.dumps(config), encoding="utf-8")

    def _owned_snapshot(self) -> dict[Path, tuple[bytes, int]]:
        paths = [
            self.config_dir / "config.json",
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
            self.bin_dir / "codex-cli",
            self.rc_path,
            self.rc_path.with_name(
                self.rc_path.name + ".codex-tmux-session-manager.bak"
            ),
        ]
        return {
            path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in paths
            if path.is_file()
        }

    def _test_dry_run_writes_nothing(self) -> None:
        result = self.run_install("--dry-run", "--alias-codex", "--install-skill")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would write config", result.stdout)
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.rc_path.exists())

    def _test_default_install_leaves_official_codex_and_rc_unchanged(self) -> None:
        official_before = self.fake_codex.read_bytes()
        self.rc_path.write_text("export KEEP_THIS=1\n", encoding="utf-8")

        self.install()

        self.assertEqual(self.fake_codex.read_bytes(), official_before)
        self.assertEqual(
            self.rc_path.read_text(encoding="utf-8"), "export KEEP_THIS=1\n"
        )
        self.assertFalse((self.bin_dir / "codex-cli").exists())
        self.assertIn(
            'alias_codex": false', (self.config_dir / "config.json").read_text()
        )
        self.assertTrue((self.bin_dir / "codex-tmux").is_file())

    def _test_direct_native_codex_is_pinned_and_launcher_clears_wrapper_markers(
        self,
    ) -> None:
        self.install()
        config = self.config()
        launcher = (self.config_dir / "codex_launcher.sh").read_text(encoding="utf-8")

        self.assertEqual(config["codex_binary"], str(self.fake_codex.resolve()))
        self.assertEqual(
            config["dependency_hashes"]["codex_binary"],
            hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
        )
        self.assertIn("unset CODEX_MANAGED_PACKAGE_ROOT", launcher)
        self.assertIn(
            "unset CODEX_MANAGED_BY_NPM CODEX_MANAGED_BY_PNPM CODEX_MANAGED_BY_BUN",
            launcher,
        )
        self.assertNotIn("CODEX_MANAGED_BY_NPM=1", launcher)
        self.assertIn("exec '{}' \"$@\"".format(self.fake_codex.resolve()), launcher)
        result = subprocess.run(
            [
                str(self.config_dir / "codex_launcher.sh"),
                "-c",
                "import json, os; print(json.dumps([os.getenv('CODEX_MANAGED_BY_NPM'), "
                "os.getenv('CODEX_MANAGED_BY_PNPM'), "
                "os.getenv('CODEX_MANAGED_BY_BUN'), "
                "os.getenv('CODEX_MANAGED_PACKAGE_ROOT')]))",
            ],
            env=dict(
                self.environment,
                CODEX_MANAGED_BY_NPM="inherited-npm",
                CODEX_MANAGED_BY_PNPM="inherited-pnpm",
                CODEX_MANAGED_BY_BUN="inherited-bun",
                CODEX_MANAGED_PACKAGE_ROOT="inherited-root",
            ),
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [None, None, None, None])

    def _test_native_descriptor_validation_rejects_malformed_or_wrong_binaries(
        self,
    ) -> None:
        spec = importlib.util.spec_from_file_location("native_validation", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        self.assertTrue(installer.is_native_executable(self.fake_codex, "native"))
        self.assertEqual(
            installer.secure_dependency_digest(
                self.fake_codex.resolve(), "native", require_native=True
            ),
            hashlib.sha256(self.fake_codex.read_bytes()).hexdigest(),
        )

        def native_file(name: str, content: bytes) -> Path:
            path = self.root / name
            path.write_bytes(content)
            path.chmod(0o700)
            return path

        host_elf_machine = (
            183 if os.uname().machine.lower() in {"arm64", "aarch64"} else 62
        )
        wrong_elf_machine = 62 if host_elf_machine == 183 else 183

        def elf64(machine: int) -> bytes:
            content = bytearray(64 + 56)
            content[:7] = b"\x7fELF\x02\x01\x01"
            struct.pack_into(
                "<HHIQQQIHHHHHH",
                content,
                16,
                3,
                machine,
                1,
                0,
                64,
                0,
                0,
                64,
                56,
                1,
                0,
                0,
                0,
            )
            return bytes(content)

        wrong_macho_cpu = (
            0x01000007
            if os.uname().machine.lower() in {"arm64", "aarch64"}
            else 0x0100000C
        )
        wrong_macho = bytearray(40)
        wrong_macho[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<IIIIIII", wrong_macho, 4, wrong_macho_cpu, 0, 2, 1, 8, 0, 0)
        struct.pack_into("<II", wrong_macho, 32, 0, 8)
        wrong_architecture = (
            bytes(wrong_macho) if sys.platform == "darwin" else elf64(wrong_elf_machine)
        )
        wrong_platform = (
            elf64(host_elf_machine) if sys.platform == "darwin" else bytes(wrong_macho)
        )
        candidates = {
            "truncated": b"\x7fELF",
            "malformed": b"\x7fELF\x02\x01\x01" + b"\0" * 57,
            "wrong-architecture": wrong_architecture,
            "wrong-platform": wrong_platform,
        }
        for name, content in candidates.items():
            with self.subTest(candidate=name):
                path = native_file(name, content)
                with self.assertRaises(RuntimeError):
                    installer.is_native_executable(path, name)
                with self.assertRaises(RuntimeError):
                    installer.secure_dependency_digest(
                        path.resolve(), name, require_native=True
                    )

    def _test_elf_program_headers_require_file_backed_executable_entry(self) -> None:
        spec = importlib.util.spec_from_file_location("elf_validation", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        machine = 183 if os.uname().machine.lower() in {"arm64", "aarch64"} else 62

        def elf64(entry: int, program_header: tuple[int, ...]) -> bytes:
            content = bytearray(64 + 56)
            content[:7] = b"\x7fELF\x02\x01\x01"
            struct.pack_into(
                "<HHIQQQIHHHHHH",
                content,
                16,
                3,
                machine,
                1,
                entry,
                64,
                0,
                0,
                64,
                56,
                1,
                0,
                0,
                0,
            )
            struct.pack_into("<IIQQQQQQ", content, 64, *program_header)
            return bytes(content)

        virtual_address = 0x400000
        file_size = 120
        invalid = {
            "zero-no-load": elf64(0, (0, 0, 0, 0, 0, 0, 0, 0)),
            "no-load": elf64(
                virtual_address + 64,
                (0, 5, 0, virtual_address, 0, file_size, file_size, 0x1000),
            ),
            "out-of-bounds": elf64(
                virtual_address + 64,
                (1, 5, 4096, virtual_address, 0, 8, 8, 1),
            ),
            "non-executable": elf64(
                virtual_address + 64,
                (1, 4, 0, virtual_address, 0, file_size, file_size, 0x1000),
            ),
            "entry-outside": elf64(
                virtual_address + file_size,
                (1, 5, 0, virtual_address, 0, file_size, file_size, 0x1000),
            ),
        }
        with mock.patch.object(installer, "NATIVE_HOST_PLATFORM", "linux"):
            for name, content in invalid.items():
                with self.subTest(candidate=name):
                    path = self.root / "{}.elf".format(name)
                    path.write_bytes(content)
                    path.chmod(0o700)
                    with self.assertRaises(RuntimeError):
                        installer.is_native_executable(path, name)
                    with self.assertRaises(RuntimeError):
                        installer.secure_dependency_digest(
                            path.resolve(), name, require_native=True
                        )

            def elf_with_interpreters(interpreters: tuple[bytes, ...]) -> bytes:
                program_count = 1 + len(interpreters)
                payload_offset = 64 + program_count * 56
                total_size = payload_offset + sum(map(len, interpreters))
                content = bytearray(total_size)
                content[:7] = b"\x7fELF\x02\x01\x01"
                struct.pack_into(
                    "<HHIQQQIHHHHHH",
                    content,
                    16,
                    3,
                    machine,
                    1,
                    virtual_address + 64,
                    64,
                    0,
                    0,
                    64,
                    56,
                    program_count,
                    0,
                    0,
                    0,
                )
                struct.pack_into(
                    "<IIQQQQQQ",
                    content,
                    64,
                    1,
                    5,
                    0,
                    virtual_address,
                    0,
                    total_size,
                    total_size,
                    0x1000,
                )
                cursor = payload_offset
                for index, interpreter in enumerate(interpreters, start=1):
                    struct.pack_into(
                        "<IIQQQQQQ",
                        content,
                        64 + index * 56,
                        3,
                        4,
                        cursor,
                        0,
                        0,
                        len(interpreter),
                        len(interpreter),
                        1,
                    )
                    content[cursor : cursor + len(interpreter)] = interpreter
                    cursor += len(interpreter)
                return bytes(content)

            invalid_interpreters = {
                "unterminated-interpreter": (b"x",),
                "relative-interpreter": (b"lib/ld.so\0",),
                "embedded-nul-interpreter": (b"/lib\0/ld.so\0",),
                "duplicate-interpreter": (b"/lib/ld.so\0", b"/lib/ld2.so\0"),
            }
            for name, interpreters in invalid_interpreters.items():
                with self.subTest(candidate=name):
                    path = self.root / "{}.elf".format(name)
                    path.write_bytes(elf_with_interpreters(interpreters))
                    path.chmod(0o700)
                    with self.assertRaises(RuntimeError):
                        installer.is_native_executable(path, name)

            absent_interpreter = self.root / "absent-interpreter.elf"
            absent_interpreter.write_bytes(
                elf_with_interpreters((b"/does/not/exist/ld.so\0",))
            )
            absent_interpreter.chmod(0o700)
            self.assertTrue(
                installer.is_native_executable(absent_interpreter, "absent interpreter")
            )

    def _test_macho_load_commands_and_sparse_fat_slice_are_validated(self) -> None:
        spec = importlib.util.spec_from_file_location("macho_validation", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        cpu_type = (
            0x0100000C
            if os.uname().machine.lower() in {"arm64", "aarch64"}
            else 0x01000007
        )

        def macho64(
            slice_size: int,
            *,
            initial_protection: int = 5,
            entry_offset: int = 128,
            include_main: bool = True,
            platform: int = 1,
            legacy_macos: bool = False,
            cpu_subtype: int = 0,
            extra_commands: tuple[bytes, ...] = (),
        ) -> bytes:
            segment = struct.pack(
                "<II16sQQQQiiII",
                0x19,
                72,
                b"__TEXT".ljust(16, b"\0"),
                0x100000000,
                slice_size,
                0,
                slice_size,
                7,
                initial_protection,
                0,
                0,
            )
            main = struct.pack("<IIQQ", 0x80000028, 24, entry_offset, 0)
            platform_command = (
                struct.pack("<IIII", 0x24, 16, 0, 0)
                if legacy_macos
                else struct.pack("<IIIIII", 0x32, 24, platform, 0, 0, 0)
            )
            commands = (
                segment
                + (main if include_main else b"")
                + platform_command
                + b"".join(extra_commands)
            )
            header = b"\xcf\xfa\xed\xfe" + struct.pack(
                "<IIIIIII",
                cpu_type,
                cpu_subtype,
                2,
                (3 if include_main else 2) + len(extra_commands),
                len(commands),
                0,
                0,
            )
            content = header + commands
            return content.ljust(slice_size, b"\0") if slice_size <= 4096 else content

        malformed_command = (
            b"\xcf\xfa\xed\xfe"
            + struct.pack("<IIIIIII", cpu_type, 0, 2, 1, 10, 0, 0)
            + struct.pack("<II", 0, 10)
            + b"\0\0"
        )
        invalid = {
            "unaligned-command": malformed_command,
            "no-executable-segment": macho64(4096, initial_protection=1),
            "entry-outside": macho64(4096, entry_offset=4096),
            "no-main": macho64(4096, include_main=False),
            "ios-platform": macho64(4096, platform=2),
            "short-load-dylib": macho64(
                4096, extra_commands=(struct.pack("<II", 0x0C, 8),)
            ),
            "oob-code-signature": macho64(
                4096,
                extra_commands=(struct.pack("<IIII", 0x1D, 16, 8192, 16),),
            ),
            "unknown-required-command": macho64(
                4096,
                extra_commands=(struct.pack("<II", 0x80001234, 8),),
            ),
        }
        with mock.patch.object(installer, "NATIVE_HOST_PLATFORM", "darwin"):
            for name, content in invalid.items():
                with self.subTest(candidate=name):
                    path = self.root / "{}.macho".format(name)
                    path.write_bytes(content)
                    path.chmod(0o700)
                    with self.assertRaises(RuntimeError):
                        installer.is_native_executable(path, name)
                    with self.assertRaises(RuntimeError):
                        installer.secure_dependency_digest(
                            path.resolve(), name, require_native=True
                        )

            sparse = self.root / "sparse-fat.macho"
            slice_offset = 4096
            slice_size = installer.MAX_NATIVE_TABLE_SIZE + 8192
            fat_header = b"\xca\xfe\xba\xbf" + struct.pack(">I", 1)
            fat_entry = struct.pack(
                ">IIQQII", cpu_type, 0, slice_offset, slice_size, 12, 0
            )
            with sparse.open("wb") as handle:
                handle.write(fat_header + fat_entry)
                handle.seek(slice_offset)
                handle.write(macho64(slice_size))
                handle.truncate(slice_offset + slice_size)
            sparse.chmod(0o700)
            self.assertTrue(installer.is_native_executable(sparse, "sparse fat"))

            legacy = self.root / "legacy-macos.macho"
            legacy.write_bytes(macho64(4096, legacy_macos=True))
            legacy.chmod(0o700)
            self.assertTrue(installer.is_native_executable(legacy, "legacy macOS"))

            def write_two_host_slices(
                path: Path,
                *,
                malformed_second: bool = False,
                mismatched_second_subtype: bool = False,
            ) -> None:
                first_offset = 4096
                second_offset = 8192
                slice_size = 4096
                header = b"\xca\xfe\xba\xbf" + struct.pack(">I", 2)
                entries = b"".join(
                    (
                        struct.pack(
                            ">IIQQII",
                            cpu_type,
                            subtype,
                            slice_offset,
                            slice_size,
                            12,
                            0,
                        )
                        for subtype, slice_offset in (
                            (0, first_offset),
                            (0x80000002, second_offset),
                        )
                    )
                )
                with path.open("wb") as handle:
                    handle.write(header + entries)
                    handle.seek(first_offset)
                    handle.write(macho64(slice_size, cpu_subtype=0))
                    handle.seek(second_offset)
                    handle.write(
                        b"malformed".ljust(slice_size, b"\0")
                        if malformed_second
                        else macho64(
                            slice_size,
                            cpu_subtype=0 if mismatched_second_subtype else 2,
                        )
                    )
                    handle.truncate(second_offset + slice_size)
                path.chmod(0o700)

            subtype_fat = self.root / "host-subtypes-fat.macho"
            write_two_host_slices(subtype_fat)
            self.assertTrue(
                installer.is_native_executable(subtype_fat, "host subtype slices")
            )

            malformed_sibling = self.root / "malformed-host-sibling-fat.macho"
            write_two_host_slices(malformed_sibling, malformed_second=True)
            with self.assertRaises(RuntimeError):
                installer.is_native_executable(
                    malformed_sibling, "malformed host sibling"
                )

            subtype_mismatch = self.root / "subtype-mismatch-fat.macho"
            write_two_host_slices(subtype_mismatch, mismatched_second_subtype=True)
            with self.assertRaises(RuntimeError):
                installer.is_native_executable(
                    subtype_mismatch, "mismatched host subtype"
                )

    def _test_official_npm_wrapper_resolves_and_pins_native_runtime(self) -> None:
        wrapper, package_root, native = self._official_npm_wrapper()
        _suffix, triple = self._host_codex_package()
        bundled = package_root / "vendor" / triple / "bin" / "codex"
        bundled.parent.mkdir(parents=True)
        self._copy_native_executable(bundled)
        self.fake_codex = wrapper

        self.install("--alias-codex")

        config = self.config()
        launcher = (self.config_dir / "codex_launcher.sh").read_text(encoding="utf-8")
        self.assertEqual(config["codex_binary"], str(native.resolve()))
        self.assertEqual(
            config["dependency_hashes"]["codex_binary"],
            hashlib.sha256(native.read_bytes()).hexdigest(),
        )
        self.assertIn(
            "export CODEX_MANAGED_PACKAGE_ROOT='{}'".format(package_root.resolve()),
            launcher,
        )
        self.assertEqual(launcher.count("export CODEX_MANAGED_BY_NPM=1"), 1)
        self.assertIn("exec '{}' \"$@\"".format(native.resolve()), launcher)
        self.assertNotIn(str(wrapper), launcher)
        self.assertEqual(
            (self.bin_dir / "codex-cli").read_text(encoding="utf-8"), launcher
        )

    def _test_official_npm_bundled_runtime_resolves_without_node_execution(
        self,
    ) -> None:
        wrapper, package_root, native = self._official_npm_wrapper(sibling=False)
        spec = importlib.util.spec_from_file_location(
            "native_runtime_installer", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        resolved, resolved_root, _identity = installer.resolve_codex_native_runtime(
            str(wrapper)
        )

        self.assertEqual(resolved, str(native.resolve()))
        self.assertEqual(resolved_root, package_root.resolve())

    def _test_npm_package_root_selects_one_canonical_manager_marker(self) -> None:
        spec = importlib.util.spec_from_file_location("marker_installer", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        self.assertEqual(
            installer.codex_package_manager_marker(
                Path("/packages/node_modules/@openai/codex")
            ),
            "CODEX_MANAGED_BY_NPM",
        )
        self.assertEqual(
            installer.codex_package_manager_marker(
                Path("/packages/.pnpm/codex/node_modules/@openai/codex")
            ),
            "CODEX_MANAGED_BY_PNPM",
        )
        self.assertEqual(
            installer.codex_package_manager_marker(
                Path("/packages/.bun/install/global/node_modules/@openai/codex")
            ),
            "CODEX_MANAGED_BY_BUN",
        )

    def _test_unrecognized_or_ambiguous_codex_runtime_refuses_before_writes(
        self,
    ) -> None:
        cases: list[tuple[str, Path]] = []
        arbitrary = self.root / "arbitrary-wrapper"
        self._write_executable(arbitrary, "#!/bin/sh\nexit 0\n")
        cases.append(("arbitrary", arbitrary))

        malformed_root = self.root / "malformed" / "@openai" / "codex"
        malformed_wrapper = malformed_root / "bin" / "codex.js"
        malformed_wrapper.parent.mkdir(parents=True)
        self._write_executable(malformed_wrapper, "#!/bin/sh\nexit 0\n")
        (malformed_root / "package.json").write_text(
            json.dumps({"name": "@openai/codex", "bin": {"codex": "wrong.js"}}),
            encoding="utf-8",
        )
        cases.append(("malformed", malformed_wrapper))

        missing_root = self.root / "missing" / "@openai" / "codex"
        missing_wrapper = missing_root / "bin" / "codex.js"
        missing_wrapper.parent.mkdir(parents=True)
        self._write_executable(missing_wrapper, "#!/bin/sh\nexit 0\n")
        (missing_root / "package.json").write_text(
            json.dumps({"name": "@openai/codex", "bin": {"codex": "bin/codex.js"}}),
            encoding="utf-8",
        )
        cases.append(("missing", missing_wrapper))

        wrapper, root, _native = self._official_npm_wrapper()
        suffix, triple = self._host_codex_package()
        second_optional = (
            root
            / "node_modules"
            / "@openai"
            / "codex-{}".format(suffix)
            / "vendor"
            / triple
            / "bin"
            / "codex"
        )
        second_optional.parent.mkdir(parents=True)
        self._copy_native_executable(second_optional)
        cases.append(("ambiguous", wrapper))

        non_native = self.root / "non-native"
        self._write_executable(non_native, "#!/bin/sh\nexit 0\n")
        cases.append(("non-native", non_native))

        for label, codex in cases:
            with self.subTest(case=label):
                self.fake_codex = codex
                result = self.run_install("--dry-run")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse(self.config_dir.exists())
                self.assertFalse(self.bin_dir.exists())

    def _test_custom_config_path_permissions_and_pinned_launcher(self) -> None:
        custom_config = self.root / "a path" / "custom-config"
        pinned_home = self.root / "pinned codex home"
        args = [
            "--config-dir",
            str(custom_config),
            "--codex-home",
            str(pinned_home),
        ]
        # Replace the default config option in the helper arguments with the exact path.
        result = subprocess.run(
            [
                sys.executable,
                str(INSTALL),
                "--codex-bin",
                str(self.fake_codex),
                "--tmux-bin",
                str(self.tmux),
                "--shell-rc",
                str(self.rc_path),
                "--bin-dir",
                str(self.bin_dir),
                *args,
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        config_path = custom_config / "config.json"
        self.assertTrue(config_path.is_file())
        self.assertFalse(self.config_dir.exists())
        self.assertEqual(stat.S_IMODE(custom_config.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
        launcher = (custom_config / "codex_launcher.sh").read_text(encoding="utf-8")
        shim = (self.bin_dir / "codex-tmux").read_text(encoding="utf-8")
        pinned_home = pinned_home.resolve()
        config = json.loads(config_path.read_text())
        self.assertIn("export CODEX_HOME='{}'".format(pinned_home), launcher)
        self.assertTrue(launcher.startswith("#!/bin/sh\n"))
        self.assertTrue(shim.startswith("#!/bin/sh\n"))
        self.assertNotIn("exec python3 ", shim)
        self.assertEqual(config["codex_home"], str(pinned_home))
        self.assertEqual(config["python_binary"], str(Path(sys.executable).resolve()))
        self.assertIn("exec '{}' -I ".format(config["python_binary"]), shim)

    def _test_installed_shim_ignores_pythonpath_sitecustomize(self) -> None:
        self.install()
        customization_dir = self.root / "python-customization"
        customization_dir.mkdir()
        sentinel = self.root / "sitecustomize-loaded"
        (customization_dir / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "Path({!r}).write_text('loaded', encoding='utf-8')\n".format(str(sentinel)),
            encoding="utf-8",
        )

        result = subprocess.run(
            [str(self.bin_dir / "codex-tmux"), "--version"],
            env=dict(self.environment, PYTHONPATH=str(customization_dir)),
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(sentinel.exists())

    def _test_legacy_v1_shim_recognition_remains_byte_exact(self) -> None:
        spec = importlib.util.spec_from_file_location("legacy_installer", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        legacy_root = (self.root / "legacy").resolve()
        config_dir = legacy_root / "config"
        bin_dir = legacy_root / "bin"
        codex_home = legacy_root / "codex-home"
        config_dir.mkdir(parents=True)
        bin_dir.mkdir()
        codex_home.mkdir()
        config_path = config_dir / "config.json"
        data_path = config_dir / "codex_tmux.py"
        internal_launcher = config_dir / "codex_launcher.sh"
        shim_path = bin_dir / "codex-tmux"
        launcher_path = bin_dir / "codex-cli"
        rc_path = legacy_root / "shellrc"
        manager_id = "legacy-id"
        config = {
            "schema_version": 1,
            "managed_by": installer.TOOL,
            "manager_id": manager_id,
            "tmux_binary": str(self.tmux),
            "codex_launcher": str(internal_launcher),
            "session_prefix": "codex",
            "alias_codex": False,
        }
        data_path.write_text("legacy manager\n", encoding="utf-8")
        internal_launcher.write_text(
            '#!/usr/bin/env sh\n{}\nexec {} "$@"\n'.format(
                installer.LAUNCHER_MARKER, installer.shell_quote(str(self.fake_codex))
            ),
            encoding="utf-8",
        )
        legacy_shim = (
            '#!/usr/bin/env sh\n{}\nexec python3 {} --config {} "$@"\n'.format(
                installer.SHIM_MARKER,
                installer.shell_quote(str(data_path)),
                installer.shell_quote(str(config_path)),
            )
        )
        shim_path.write_text(legacy_shim, encoding="utf-8")

        arguments = (
            config,
            SCRIPTS.parent,
            config_path,
            data_path,
            internal_launcher,
            shim_path,
            launcher_path,
            rc_path,
            bin_dir,
            codex_home,
            str(self.fake_codex),
            False,
        )
        with mock.patch.object(
            installer,
            "file_digest",
            return_value=installer.LEGACY_MANAGER_PAYLOAD_SHA256,
        ):
            self.assertTrue(installer.validate_legacy_install(*arguments))
            shim_path.write_text(
                legacy_shim.replace("exec python3 ", "exec python3 -I "),
                encoding="utf-8",
            )
            self.assertFalse(installer.validate_legacy_install(*arguments))

    def _test_reinstall_preserves_manager_identity_and_settings(self) -> None:
        default_directory = self.root / "project"
        default_directory.mkdir(exist_ok=True)
        self.install(
            "--session-prefix",
            "account_one",
            "--default-dir",
            str(default_directory),
        )
        original = self.config()
        old_v2 = dict(original)
        old_v2.pop("python_binary")
        old_v2.pop("dependency_hashes")
        (self.config_dir / "config.json").write_text(
            json.dumps(old_v2), encoding="utf-8"
        )

        self.install()
        updated = self.config()

        self.assertEqual(updated["manager_id"], original["manager_id"])
        self.assertEqual(updated["session_prefix"], "account_one")
        self.assertEqual(updated["default_directory"], str(default_directory.resolve()))
        self.assertEqual(updated["codex_home"], str(self.codex_home.resolve()))
        self.assertEqual(updated["python_binary"], str(Path(sys.executable).resolve()))

    def _test_multiple_accounts_remain_isolated_and_cannot_share_alias_rc(self) -> None:
        def install_account(
            name: str, shell_rc: Path, force_alias: bool = False
        ) -> subprocess.CompletedProcess[str]:
            account_root = self.root / name
            command = [
                sys.executable,
                str(INSTALL),
                "--codex-bin",
                str(self.fake_codex),
                "--tmux-bin",
                str(self.tmux),
                "--config-dir",
                str(account_root / "config"),
                "--bin-dir",
                str(account_root / "bin"),
                "--codex-home",
                str(account_root / "codex-home"),
                "--shell-rc",
                str(shell_rc),
                "--session-prefix",
                name.replace("-", "_"),
                "--alias-codex",
            ]
            if force_alias:
                command.append("--force-alias")
            return subprocess.run(
                command,
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=45,
            )

        first_root = self.root / "account-one"
        second_root = self.root / "account-two"
        first_rc = first_root / "zshrc"
        second_rc = second_root / "zshrc"
        first = install_account("account-one", first_rc)
        second = install_account("account-two", second_rc)

        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        first_config = json.loads(
            (first_root / "config" / "config.json").read_text(encoding="utf-8")
        )
        second_config = json.loads(
            (second_root / "config" / "config.json").read_text(encoding="utf-8")
        )
        for key in ("bin_dir", "codex_home", "shell_rc"):
            self.assertNotEqual(first_config[key], second_config[key])
        self.assertNotEqual(
            first_config["session_prefix"], second_config["session_prefix"]
        )

        first_before = {
            path: path.read_bytes()
            for path in (
                first_root / "config" / "config.json",
                first_root / "bin" / "codex-tmux",
                first_root / "bin" / "codex-cli",
                first_rc,
            )
        }
        shared_rc_attempt = install_account("account-three", first_rc, force_alias=True)

        self.assertNotEqual(shared_rc_attempt.returncode, 0)
        self.assertIn("another manager's alias block", shared_rc_attempt.stderr)
        self.assertFalse((self.root / "account-three" / "config").exists())
        self.assertEqual(
            {path: path.read_bytes() for path in first_before}, first_before
        )

    def _test_alias_is_idempotent_and_no_alias_removes_only_managed_block(self) -> None:
        original_rc = b"export KEEP_THIS=1\n\n# preserve trailing blanks\n\n"
        self.rc_path.write_bytes(original_rc)
        self.rc_path.chmod(0o640)
        original_mode = stat.S_IMODE(self.rc_path.stat().st_mode)

        self.install("--alias-codex")
        enabled = self.rc_path.read_bytes()
        backup = self.rc_path.with_name(
            self.rc_path.name + ".codex-tmux-session-manager.bak"
        )
        self.assertTrue(enabled.startswith(original_rc))
        self.assertIn(b"alias codex=", enabled)
        self.assertIn(b"# >>> codex-tmux-session-manager:", enabled)
        self.assertEqual(backup.read_bytes(), original_rc)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.rc_path.stat().st_mode), original_mode)
        self.assertTrue((self.bin_dir / "codex-cli").is_file())

        self.install("--alias-codex")
        self.assertEqual(self.rc_path.read_bytes(), enabled)

        self.install("--no-alias-codex")
        self.assertEqual(self.rc_path.read_bytes(), original_rc)
        self.assertEqual(stat.S_IMODE(self.rc_path.stat().st_mode), original_mode)
        self.assertFalse((self.bin_dir / "codex-cli").exists())
        self.assertFalse(backup.exists())

        self.install("--alias-codex")
        removed = self.run_uninstall()
        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertEqual(self.rc_path.read_bytes(), original_rc)
        self.assertFalse(backup.exists())

        # A complete uninstall must not leave an owned fixed-name backup that
        # would block a later opt-in alias install.
        self.install("--alias-codex")
        self.assertEqual(backup.read_bytes(), original_rc)

    def _test_managed_alias_block_operations_preserve_exact_shell_bytes(self) -> None:
        spec = importlib.util.spec_from_file_location("installer_rc_text", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        block = installer.managed_block(self.bin_dir, "manager-id")
        legacy = installer.legacy_managed_block(self.bin_dir)
        prefix = b"export KEEP=1\r\n\r\n"
        suffix = b"# preserve this exactly\r\n\r\n"

        self.assertEqual(
            installer.updated_rc_bytes(prefix + legacy + suffix, block, legacy, True),
            prefix + block + suffix,
        )
        self.assertEqual(
            installer.updated_rc_bytes(prefix + block + suffix, block, legacy, True),
            prefix + block + suffix,
        )
        self.assertEqual(
            installer.updated_rc_bytes(
                prefix + block + block + suffix, block, legacy, False
            ),
            prefix + block + suffix,
        )
        self.assertEqual(
            installer.updated_rc_bytes(prefix, block, legacy, True), prefix + block
        )
        no_newline = b"export KEEP=1"
        installed = installer.updated_rc_bytes(no_newline, block, legacy, True)
        self.assertEqual(
            installer.updated_rc_bytes(installed, block, legacy, False), no_newline
        )

    def _test_tmux_version_requirement_accepts_suffixed_modern_versions(self) -> None:
        old_tmux = self.root / "tmux-2.5"
        self._write_executable(old_tmux, "#!/bin/sh\nprintf 'tmux 2.5\\n'\n")
        rejected = self.run_install("--tmux-bin", str(old_tmux))

        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("tmux >= 3.1c is required", rejected.stderr)
        self.assertFalse(self.config_dir.exists())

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
            with self.subTest(minimum_prerelease=output):
                prerelease = self.root / "tmux-minimum-prerelease-{}".format(index)
                self._write_executable(
                    prerelease, "#!/bin/sh\nprintf '{}\\n'\n".format(output)
                )
                rejected = self.run_install("--tmux-bin", str(prerelease))
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("tmux >= 3.1c is required", rejected.stderr)
                self.assertFalse(self.config_dir.exists())

        for name, output in (
            ("tmux-3.1c", "tmux 3.1c"),
            ("tmux-3.1d", "tmux 3.1d"),
            ("tmux-3.4a", "tmux 3.4a"),
            ("tmux-3.6-rc", "tmux 3.6-rc"),
            ("tmux-3.6-rc2", "tmux 3.6-rc2"),
            ("tmux-next-3.6", "tmux next-3.6"),
        ):
            with self.subTest(output=output):
                modern_tmux = self.root / name
                self._write_executable(
                    modern_tmux, "#!/bin/sh\nprintf '{}\\n'\n".format(output)
                )
                accepted = self.run_install("--tmux-bin", str(modern_tmux))
                self.assertEqual(
                    accepted.returncode, 0, accepted.stderr or accepted.stdout
                )
                removed = self.run_uninstall()
                self.assertEqual(
                    removed.returncode, 0, removed.stderr or removed.stdout
                )

        for index, output in enumerate(
            (
                "tmux next-3.6a",
                "tmux 3.6-evil",
                "tmux 3.6.1",
                "tmux next-3",
                "tmux 3.6 trailing",
            )
        ):
            with self.subTest(rejected=output):
                malformed = self.root / "tmux-malformed-{}".format(index)
                self._write_executable(
                    malformed, "#!/bin/sh\nprintf '{}\\n'\n".format(output)
                )
                rejected = self.run_install("--tmux-bin", str(malformed))
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("could not parse tmux version", rejected.stderr)
                self.assertFalse((self.config_dir / "config.json").exists())

    def _test_unsafe_dependency_executables_fail_before_execution(self) -> None:
        unsafe_codex = self.root / "world-writable-codex"
        self._write_executable(unsafe_codex, "#!/bin/sh\nexit 0\n")
        unsafe_codex.chmod(0o777)

        codex_result = self.run_install("--codex-bin", str(unsafe_codex))

        self.assertEqual(codex_result.returncode, 2)
        self.assertIn(
            "codex executable writable by another account", codex_result.stderr
        )
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        unsafe_codex.chmod(0o770)
        group_writable_result = self.run_install("--codex-bin", str(unsafe_codex))
        self.assertEqual(group_writable_result.returncode, 2)
        self.assertIn(
            "codex executable writable by another account",
            group_writable_result.stderr,
        )
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        sentinel = self.root / "unsafe-tmux-executed"
        unsafe_tmux = self.root / "world-writable-tmux"
        self._write_executable(
            unsafe_tmux,
            "#!/bin/sh\n: > '{}'\nprintf 'tmux 3.4\\n'\n".format(sentinel),
        )
        unsafe_tmux.chmod(0o777)

        tmux_result = self.run_install("--tmux-bin", str(unsafe_tmux))

        self.assertEqual(tmux_result.returncode, 2)
        self.assertIn("tmux executable writable by another account", tmux_result.stderr)
        self.assertFalse(sentinel.exists())
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        unsafe_component = self.root / "world-writable-dependencies"
        unsafe_component.mkdir(mode=0o700)
        component_codex = unsafe_component / "codex"
        self._write_executable(component_codex, "#!/bin/sh\nexit 0\n")
        unsafe_component.chmod(0o777)

        component_result = self.run_install("--codex-bin", str(component_codex))

        self.assertEqual(component_result.returncode, 2)
        self.assertIn(
            "codex executable writable by another account", component_result.stderr
        )
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        spec = importlib.util.spec_from_file_location("dependency_owner_check", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        component_codex.chmod(0o700)
        unsafe_component.chmod(0o700)
        original_fstat = installer.os.fstat

        def foreign_descriptor_owner(descriptor: int) -> os.stat_result:
            metadata = original_fstat(descriptor)
            if stat.S_ISREG(metadata.st_mode):
                values = list(metadata)
                values[4] = os.getuid() + 1000
                return os.stat_result(values)
            return metadata

        with mock.patch.object(
            installer.os, "fstat", side_effect=foreign_descriptor_owner
        ):
            with self.assertRaisesRegex(RuntimeError, "owned by another account"):
                installer.validated_executable_path(component_codex, "codex executable")

        unsafe_python = self.root / "world-writable-python"
        self._write_executable(unsafe_python, "#!/bin/sh\nexit 0\n")
        unsafe_python.chmod(0o777)
        arguments = self.installer_arguments()
        with (
            mock.patch.object(installer.sys, "executable", str(unsafe_python)),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "running Python interpreter writable by another account"
            ):
                installer.main(arguments)
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        self.assertEqual(
            installer.validated_executable_path(
                Path(sys.executable), "running Python interpreter"
            ),
            Path(sys.executable).resolve(),
        )
        self.assertEqual(
            installer.validated_executable_path(Path("/bin/sh"), "system executable"),
            Path("/bin/sh").resolve(),
        )

        unsafe_tmux.chmod(0o777)
        self.install()
        config = self.config()
        config["tmux_binary"] = str(unsafe_tmux)
        (self.config_dir / "config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        unsafe_uninstall = self.run_uninstall("--stop-sessions", "--dry-run")
        self.assertEqual(unsafe_uninstall.returncode, 2)
        self.assertIn(
            "tmux executable writable by another account", unsafe_uninstall.stderr
        )
        self.assertFalse(sentinel.exists())
        self.assertTrue((self.config_dir / "config.json").exists())

    def _test_installer_and_uninstaller_escape_terminal_control_values(self) -> None:
        control = "\x1b]52;c;SYNTHETIC\x07-bidi-\u202e"
        self.config_dir = self.root / ("config-" + control)

        dry_run = self.run_install("--dry-run")

        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        self.assertNotIn("\x1b", dry_run.stdout)
        self.assertNotIn("\x07", dry_run.stdout)
        self.assertNotIn("\u202e", dry_run.stdout)
        self.assertIn(r"\x1b", dry_run.stdout)
        self.assertIn(r"\x07", dry_run.stdout)
        self.assertIn(r"\u202e", dry_run.stdout)

        self.install()
        uninstall_dry_run = self.run_uninstall("--dry-run")
        self.assertEqual(
            uninstall_dry_run.returncode,
            0,
            uninstall_dry_run.stderr or uninstall_dry_run.stdout,
        )
        combined = uninstall_dry_run.stdout + uninstall_dry_run.stderr
        self.assertNotIn("\x1b", combined)
        self.assertNotIn("\x07", combined)
        self.assertNotIn("\u202e", combined)
        self.assertIn(r"\x1b", combined)
        self.assertIn(r"\x07", combined)
        self.assertIn(r"\u202e", combined)

        for script in (INSTALL, UNINSTALL):
            argument_error = subprocess.run(
                [sys.executable, str(script), "--unknown-" + control],
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=45,
            )
            self.assertEqual(argument_error.returncode, 2)
            self.assertNotIn("\x1b", argument_error.stderr)
            self.assertNotIn("\x07", argument_error.stderr)
            self.assertNotIn("\u202e", argument_error.stderr)
            self.assertIn(r"\x1b", argument_error.stderr)

    def _test_fresh_alias_refuses_unowned_backup_before_mutation(self) -> None:
        original_rc = b"export KEEP=1\r\n"
        foreign_backup = b"unrelated backup\x00bytes\n"
        self.rc_path.write_bytes(original_rc)
        backup = self.rc_path.with_name(
            self.rc_path.name + ".codex-tmux-session-manager.bak"
        )
        backup.write_bytes(foreign_backup)
        backup.chmod(0o640)
        before_mode = stat.S_IMODE(backup.stat().st_mode)

        for extra in ((), ("--force", "--force-alias")):
            with self.subTest(extra=extra):
                result = self.run_install("--alias-codex", *extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unowned shell startup backup collision", result.stderr)
                self.assertEqual(self.rc_path.read_bytes(), original_rc)
                self.assertEqual(backup.read_bytes(), foreign_backup)
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), before_mode)
                self.assertFalse(self.config_dir.exists())
                self.assertFalse(self.bin_dir.exists())

    def _test_rc_lifecycle_preserves_crlf_and_missing_trailing_newline(self) -> None:
        for original in (
            b"export KEEP=1\r\n# preserve CRLF\r\n",
            b"export KEEP=1\r\n# preserve CRLF without a final newline",
            b"export KEEP=1",
        ):
            with self.subTest(original=original):
                self.rc_path.write_bytes(original)
                self.rc_path.chmod(0o640)
                self.install("--alias-codex")
                backup = self.rc_path.with_name(
                    self.rc_path.name + ".codex-tmux-session-manager.bak"
                )
                self.assertEqual(backup.read_bytes(), original)
                removed = self.run_uninstall()
                self.assertEqual(
                    removed.returncode, 0, removed.stderr or removed.stdout
                )
                self.assertEqual(self.rc_path.read_bytes(), original)
                self.assertEqual(stat.S_IMODE(self.rc_path.stat().st_mode), 0o640)
                self.assertFalse(backup.exists())

    def _test_absent_and_empty_rc_lifecycles_remain_distinct(self) -> None:
        dry_install = self.run_install("--dry-run", "--alias-codex")
        self.assertEqual(dry_install.returncode, 0, dry_install.stderr)
        self.assertFalse(self.rc_path.exists())

        self.install("--alias-codex")
        self.assertTrue(bool(self.config()["shell_rc_created"]))
        self.assertEqual(stat.S_IMODE(self.rc_path.stat().st_mode), 0o600)
        dry_remove = self.run_uninstall("--dry-run")
        self.assertEqual(dry_remove.returncode, 0, dry_remove.stderr)
        self.assertIn("would remove installer-created shell startup", dry_remove.stdout)
        self.assertTrue(self.rc_path.exists())
        removed = self.run_uninstall()
        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertFalse(self.rc_path.exists())

        self.rc_path.write_bytes(b"")
        self.rc_path.chmod(0o640)
        self.install("--alias-codex")
        self.assertFalse(bool(self.config()["shell_rc_created"]))
        removed = self.run_uninstall()
        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertTrue(self.rc_path.is_file())
        self.assertEqual(self.rc_path.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(self.rc_path.stat().st_mode), 0o640)

    def _test_no_alias_rejects_non_file_rc_before_mutation(self) -> None:
        self.rc_path.mkdir()
        marker = self.rc_path / "keep"
        marker.write_bytes(b"preserve")

        result = self.run_install("--no-alias-codex")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("shell startup path is not a regular file", result.stderr)
        self.assertEqual(marker.read_bytes(), b"preserve")
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

    def _test_alias_disabled_older_v2_uninstall_ignores_directory_rc(self) -> None:
        self.install("--no-alias-codex")
        config_path = self.config_dir / "config.json"
        config = self.config()
        config.pop("shell_rc_block_format", None)
        config.pop("shell_rc_created", None)
        config.pop("python_binary", None)
        config.pop("dependency_hashes", None)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.rc_path.mkdir()
        sentinel = self.rc_path / "keep"
        sentinel.write_bytes(b"foreign directory content\n")

        removed = self.run_uninstall()

        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertEqual(sentinel.read_bytes(), b"foreign directory content\n")
        self.assertFalse(config_path.exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_rejects_overlapping_managed_paths_before_mutation(self) -> None:
        shell_rc_overlap = self.run_install(
            "--shell-rc", str(self.bin_dir / "codex-tmux")
        )

        self.assertNotEqual(shell_rc_overlap.returncode, 0)
        self.assertIn("managed paths overlap", shell_rc_overlap.stderr)
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        skill_destination_config = (
            self.codex_home / "skills" / "setup-codex-tmux-sessions" / "state"
        )
        skill_overlap = self.run_install(
            "--config-dir", str(skill_destination_config), "--install-skill"
        )

        self.assertNotEqual(skill_overlap.returncode, 0)
        self.assertIn("managed paths overlap", skill_overlap.stderr)
        self.assertFalse(self.codex_home.exists())

    def _test_overlapping_v2_and_legacy_manifests_fail_closed(self) -> None:
        self.install()
        config_path = self.config_dir / "config.json"
        config = self.config()
        config["codex_home"] = str(self.config_dir)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before_v2 = self._owned_snapshot()
        v2_environment = dict(self.environment, CODEX_HOME=str(self.config_dir))
        v2 = subprocess.run(
            [sys.executable, str(INSTALL), *self.installer_arguments()],
            env=v2_environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertNotEqual(v2.returncode, 0)
        self.assertIn("managed paths overlap", v2.stderr)
        self.assertEqual(self._owned_snapshot(), before_v2)

        config.pop("installer_schema_version")
        for key in (
            "bin_dir",
            "shell_rc",
            "account_identity",
            "artifact_hashes",
            "codex_binary",
            "python_binary",
            "dependency_hashes",
            "shell_rc_block_format",
            "shell_rc_backup_sha256",
            "shell_rc_created",
        ):
            config.pop(key, None)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before_legacy = self._owned_snapshot()
        legacy = subprocess.run(
            [
                sys.executable,
                str(INSTALL),
                *self.installer_arguments("--codex-home", str(self.config_dir)),
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertNotEqual(legacy.returncode, 0)
        self.assertIn("managed paths overlap", legacy.stderr)
        self.assertEqual(self._owned_snapshot(), before_legacy)

    def _test_refuses_unrecognized_targets_aliases_and_symlinks(self) -> None:
        self.bin_dir.mkdir()
        collision = self.bin_dir / "codex-tmux"
        collision.write_text("user command\n", encoding="utf-8")
        result = self.run_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to replace unrecognized file", result.stderr)
        self.assertEqual(collision.read_text(encoding="utf-8"), "user command\n")

        collision.unlink()
        self.rc_path.write_text("alias codex='user-codex'\n", encoding="utf-8")
        result = self.run_install("--alias-codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already defines codex", result.stderr)
        self.assertEqual(
            self.rc_path.read_text(encoding="utf-8"), "alias codex='user-codex'\n"
        )

        self.rc_path.unlink()
        self.config_dir.mkdir()
        target = self.root / "config-target"
        target.write_text("{}", encoding="utf-8")
        (self.config_dir / "config.json").symlink_to(target)
        result = self.run_install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing unsafe config path", result.stderr)
        self.assertTrue((self.config_dir / "config.json").is_symlink())

    def _test_refuses_shell_rc_symlink_and_codex_cli_self_loop(self) -> None:
        rc_target = self.root / "real-zshrc"
        rc_target.write_text("export KEEP=1\n", encoding="utf-8")
        self.rc_path.symlink_to(rc_target)
        result = self.run_install("--alias-codex")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing unsafe shell startup file path", result.stderr)
        self.assertTrue(self.rc_path.is_symlink())
        self.assertEqual(rc_target.read_text(encoding="utf-8"), "export KEEP=1\n")

        self.rc_path.unlink()
        self.bin_dir.mkdir(exist_ok=True)
        recursive_launcher = self.bin_dir / "codex-cli"
        self._write_executable(recursive_launcher, "#!/bin/sh\nexit 0\n")
        result = self.run_install(
            "--alias-codex", "--codex-bin", str(recursive_launcher)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not this manager", result.stderr)

    def _test_xdg_default_and_existing_codex_home_are_preserved(self) -> None:
        xdg_root = self.root / "xdg config"
        old_codex_home = self.root / "old account home"
        environment = dict(self.environment)
        environment.pop("CODEX_HOME", None)
        environment["XDG_CONFIG_HOME"] = str(xdg_root)
        base = [
            sys.executable,
            str(INSTALL),
            "--codex-bin",
            str(self.fake_codex),
            "--tmux-bin",
            str(self.tmux),
            "--shell-rc",
            str(self.rc_path),
            "--bin-dir",
            str(self.bin_dir),
        ]
        first = subprocess.run(
            base
            + [
                "--codex-home",
                str(old_codex_home),
                "--install-skill",
            ],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        config_path = xdg_root / "codex-tmux" / "config.json"
        self.assertTrue(config_path.is_file())
        installed_skill = (
            old_codex_home / "skills" / "setup-codex-tmux-sessions" / "SKILL.md"
        )
        self.assertTrue(installed_skill.is_file())

        second = subprocess.run(
            base + ["--install-skill"],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["codex_home"], str(old_codex_home.resolve()))
        self.assertTrue(installed_skill.is_file())
        self.assertFalse((self.home / ".codex" / "skills").exists())

    def _test_failed_requested_session_stop_aborts_uninstall(self) -> None:
        self.install()
        failing_tmux = self.root / "tmux-permission-error"
        self._write_executable(
            failing_tmux,
            "#!/bin/sh\n"
            'if [ "$1" = "-V" ]; then echo \'tmux 3.4\'; exit 0; fi\n'
            "echo 'permission denied opening tmux socket' >&2\n"
            "exit 1\n",
        )
        config_path = self.config_dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["tmux_binary"] = str(failing_tmux.resolve())
        dependency_hashes = config["dependency_hashes"]
        assert isinstance(dependency_hashes, dict)
        dependency_hashes["tmux_binary"] = hashlib.sha256(
            failing_tmux.read_bytes()
        ).hexdigest()
        config_path.write_text(json.dumps(config), encoding="utf-8")

        result = self.run_uninstall("--stop-sessions")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uninstall was aborted", result.stderr)
        self.assertTrue((self.bin_dir / "codex-tmux").is_file())
        self.assertTrue((self.config_dir / "codex_tmux.py").is_file())
        self.assertTrue((self.config_dir / "codex_launcher.sh").is_file())

    def _test_uninstall_refuses_modified_expected_artifacts_before_mutation(
        self,
    ) -> None:
        self.install("--alias-codex")
        user_launcher = self.bin_dir / "codex-cli"
        user_launcher.write_text("my unrelated launcher\n", encoding="utf-8")
        rc_before = self.rc_path.read_text(encoding="utf-8")

        dry_run = self.run_uninstall("--dry-run")
        self.assertNotEqual(dry_run.returncode, 0)
        self.assertTrue((self.bin_dir / "codex-tmux").exists())
        self.assertTrue((self.config_dir / "codex_tmux.py").exists())
        self.assertEqual(self.rc_path.read_text(encoding="utf-8"), rc_before)

        result = self.run_uninstall()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.bin_dir / "codex-tmux").exists())
        self.assertTrue((self.config_dir / "codex_tmux.py").exists())
        self.assertTrue((self.config_dir / "codex_launcher.sh").exists())
        self.assertEqual(
            user_launcher.read_text(encoding="utf-8"), "my unrelated launcher\n"
        )
        self.assertTrue((self.config_dir / "config.json").exists())
        self.assertEqual(self.rc_path.read_text(encoding="utf-8"), rc_before)

    def _test_deprecated_uninstall_cleanup_flags_remain_compatible(self) -> None:
        self.install("--install-skill")
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"
        self.assertTrue((skill / ".codex-tmux-session-manager-installed").is_file())

        result = self.run_uninstall("--purge", "--remove-skill")

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse(skill.exists())

    def _test_default_uninstall_removes_config_and_allows_clean_reinstall(self) -> None:
        self.install("--install-skill")
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"
        registry = self._registry_path()
        self.assertFalse(registry.exists())

        result = self.run_uninstall()

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse(skill.exists())
        self.assertFalse(registry.exists())

        self.install("--install-skill")
        self.assertTrue((skill / ".codex-tmux-session-manager-installed").is_file())

    def _test_uninstall_registry_dry_run_and_default_cleanup_are_exact(self) -> None:
        self.install()
        registry, record, transient = self._create_registry(transient=True)
        gate = self._create_launch_gate(registry, b"2")
        foreign_registry = registry.parent / ("sessions-" + "f" * 24)
        foreign_registry.mkdir(mode=0o700)
        foreign_data = foreign_registry / "foreign-data"
        foreign_data.write_bytes(b"preserve")
        self.assertIsNotNone(transient)
        before = self._owned_snapshot()
        record_before = record.read_bytes()
        transient_before = transient.read_bytes() if transient is not None else b""
        gate_before = gate.read_bytes()

        preview = self.run_uninstall("--dry-run")

        self.assertEqual(preview.returncode, 0, preview.stderr or preview.stdout)
        self.assertIn(str(registry), preview.stdout)
        self.assertIn("1 records, 1 transient files", preview.stdout)
        self.assertIn("1 launch gates", preview.stdout)
        self.assertEqual(self._owned_snapshot(), before)
        self.assertEqual(record.read_bytes(), record_before)
        self.assertIsNotNone(transient)
        if transient is not None:
            self.assertEqual(transient.read_bytes(), transient_before)
        self.assertEqual(gate.read_bytes(), gate_before)

        removed = self.run_uninstall()

        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertFalse(registry.exists())
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertTrue(self.config_dir.is_dir())
        self.assertEqual(foreign_data.read_bytes(), b"preserve")

    def _test_uninstall_registry_tampering_fails_closed_before_mutation(self) -> None:
        self.install()
        outside = self.root / "outside-registry-data"
        outside_gate = self.root / "outside-gate-data"

        def rewrite_field(record: Path, key: str, value: object) -> None:
            data = json.loads(record.read_text(encoding="utf-8"))
            data[key] = value
            record.write_text(json.dumps(data), encoding="utf-8")
            record.chmod(0o600)

        def unknown_entry(registry: Path, _record: Path) -> None:
            entry = registry / "notes.txt"
            entry.write_bytes(b"foreign")
            entry.chmod(0o600)

        def record_symlink(_registry: Path, record: Path) -> None:
            outside.write_bytes(b"outside")
            record.unlink()
            record.symlink_to(outside)

        def directory_mode(registry: Path, _record: Path) -> None:
            registry.chmod(0o755)

        def missing_lock(registry: Path, _record: Path) -> None:
            (registry / ".lock").unlink()

        def lock_mode(registry: Path, _record: Path) -> None:
            (registry / ".lock").chmod(0o644)

        def lock_hardlink(registry: Path, _record: Path) -> None:
            os.link(registry / ".lock", self.root / "outside-lock-hardlink")

        def nonempty_lock(registry: Path, _record: Path) -> None:
            (registry / ".lock").write_bytes(b"tampered")

        def record_mode(_registry: Path, record: Path) -> None:
            record.chmod(0o644)

        def record_hardlink(_registry: Path, record: Path) -> None:
            os.link(record, self.root / "outside-registry-hardlink")

        def record_fifo(_registry: Path, record: Path) -> None:
            record.unlink()
            os.mkfifo(record, mode=0o600)

        def gate_symlink(registry: Path, _record: Path) -> None:
            outside_gate.write_bytes(b"0")
            gate = registry / (".gate-" + "c" * 32)
            gate.symlink_to(outside_gate)

        def gate_mode(registry: Path, _record: Path) -> None:
            self._create_launch_gate(registry).chmod(0o644)

        def gate_hardlink(registry: Path, _record: Path) -> None:
            gate = self._create_launch_gate(registry)
            os.link(gate, self.root / "outside-gate-hardlink")

        def gate_size(registry: Path, _record: Path) -> None:
            self._create_launch_gate(registry, b"00")

        def gate_state(registry: Path, _record: Path) -> None:
            self._create_launch_gate(registry, b"x")

        def gate_fifo(registry: Path, _record: Path) -> None:
            gate = registry / (".gate-" + "d" * 32)
            os.mkfifo(gate, mode=0o600)

        def noncanonical_filename(_registry: Path, record: Path) -> None:
            record.rename(record.with_name("r-416c706861.json"))

        def wrong_schema(_registry: Path, record: Path) -> None:
            rewrite_field(record, "schema_version", 2)

        def wrong_manager(_registry: Path, record: Path) -> None:
            rewrite_field(record, "manager_id", "foreign-manager")

        def wrong_name(_registry: Path, record: Path) -> None:
            rewrite_field(record, "name", "beta")

        def invalid_path(_registry: Path, record: Path) -> None:
            rewrite_field(record, "path", "/")

        def noncanonical_path(_registry: Path, record: Path) -> None:
            rewrite_field(record, "path", str(self.root) + "/./project")

        def invalid_time(_registry: Path, record: Path) -> None:
            rewrite_field(record, "last_activity", True)

        def duplicate_key(_registry: Path, record: Path) -> None:
            config = self.config()
            record.write_text(
                '{"schema_version":1,"manager_id":'
                + json.dumps(config["manager_id"])
                + ',"name":"alpha","name":"alpha","path":'
                + json.dumps(str(self.root / "project"))
                + ',"last_activity":123}\n',
                encoding="utf-8",
            )
            record.chmod(0o600)

        cases = (
            ("unknown entry", unknown_entry),
            ("record symlink", record_symlink),
            ("directory mode", directory_mode),
            ("missing lock", missing_lock),
            ("lock mode", lock_mode),
            ("lock hardlink", lock_hardlink),
            ("nonempty lock", nonempty_lock),
            ("record mode", record_mode),
            ("record hardlink", record_hardlink),
            ("record fifo", record_fifo),
            ("gate symlink", gate_symlink),
            ("gate mode", gate_mode),
            ("gate hardlink", gate_hardlink),
            ("gate size", gate_size),
            ("gate state", gate_state),
            ("gate fifo", gate_fifo),
            ("noncanonical filename", noncanonical_filename),
            ("schema", wrong_schema),
            ("manager", wrong_manager),
            ("name", wrong_name),
            ("path", invalid_path),
            ("noncanonical path", noncanonical_path),
            ("time", invalid_time),
            ("duplicate key", duplicate_key),
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                registry = self._registry_path()
                if registry.exists():
                    registry.chmod(0o700)
                    shutil.rmtree(registry)
                registry, record, _transient = self._create_registry()
                mutate(registry, record)
                before = self._owned_snapshot()

                result = self.run_uninstall()

                self.assertNotEqual(result.returncode, 0, label)
                self.assertEqual(self._owned_snapshot(), before, label)
                self.assertTrue(registry.exists(), label)
                if outside.exists():
                    self.assertEqual(outside.read_bytes(), b"outside")
                if outside_gate.exists():
                    self.assertEqual(outside_gate.read_bytes(), b"0")

    def _test_uninstall_rejects_registry_directory_symlink(self) -> None:
        self.install()
        registry, record, _transient = self._create_registry()
        outside_registry = self.root / "outside-registry"
        registry.rename(outside_registry)
        registry.symlink_to(outside_registry, target_is_directory=True)
        before = self._owned_snapshot()
        record_before = (outside_registry / record.name).read_bytes()

        result = self.run_uninstall()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._owned_snapshot(), before)
        self.assertTrue(registry.is_symlink())
        self.assertEqual((outside_registry / record.name).read_bytes(), record_before)

    def _test_uninstall_waits_for_registry_lock_before_any_deletion(self) -> None:
        self.install()
        registry, _record, _transient = self._create_registry()
        before = self._owned_snapshot()
        lock_fd = os.open(str(registry / ".lock"), os.O_RDWR)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        process = subprocess.Popen(
            [
                sys.executable,
                str(UNINSTALL),
                "--codex-home",
                str(self.codex_home),
                "--shell-rc",
                str(self.rc_path),
                "--bin-dir",
                str(self.bin_dir),
                "--config-dir",
                str(self.config_dir),
            ],
            env=self.environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            time.sleep(0.35)
            self.assertIsNone(process.poll())
            self.assertEqual(self._owned_snapshot(), before)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        stdout, stderr = process.communicate(timeout=10)

        self.assertEqual(process.returncode, 0, stderr or stdout)
        self.assertFalse(registry.exists())

    def _test_uninstall_active_launch_gate_aborts_without_deadlock(self) -> None:
        self.install()
        registry, _record, _transient = self._create_registry()
        tmux_log = self.root / "unexpected-tmux-invocation.log"
        observed_tmux = self.root / "observed-tmux"
        self.environment["CODEX_TMUX_TEST_LOG"] = str(tmux_log)
        self._write_executable(
            observed_tmux,
            "#!/bin/sh\n"
            'printf \'%s\\n\' "$*" >> "$CODEX_TMUX_TEST_LOG"\n'
            'if [ "$1" = "-V" ]; then printf \'tmux 3.4\\n\'; exit 0; fi\n'
            'if [ "$1" = show-environment ]; then exit 1; fi\n'
            'if [ "$1" = list-sessions ]; then\n'
            "  echo 'no server running on test socket' >&2\n"
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
        )
        config_path = self.config_dir / "config.json"
        config = self.config()
        config["tmux_binary"] = str(observed_tmux.resolve())
        dependency_hashes = config["dependency_hashes"]
        assert isinstance(dependency_hashes, dict)
        dependency_hashes["tmux_binary"] = hashlib.sha256(
            observed_tmux.read_bytes()
        ).hexdigest()
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before = self._owned_snapshot()
        for label, state, lock_kind, suffix in (
            ("blocked", b"0", fcntl.LOCK_EX, "e" * 32),
            ("published", b"1", fcntl.LOCK_SH, "f" * 32),
        ):
            with self.subTest(state=label):
                gate = self._create_launch_gate(registry, state, suffix)
                gate_fd = os.open(str(gate), os.O_RDWR)
                fcntl.flock(gate_fd, lock_kind)
                started = time.monotonic()
                try:
                    result = self.run_uninstall("--stop-sessions")
                finally:
                    fcntl.flock(gate_fd, fcntl.LOCK_UN)
                    os.close(gate_fd)

                self.assertNotEqual(result.returncode, 0)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertIn("active session launch", result.stderr)
                self.assertEqual(self._owned_snapshot(), before)
                self.assertTrue(gate.is_file())
                self.assertFalse(tmux_log.exists())
                gate.unlink()

        stale_gates = tuple(
            self._create_launch_gate(registry, state, suffix * 32)
            for state, suffix in ((b"0", "7"), (b"1", "8"), (b"2", "9"))
        )
        removed = self.run_uninstall()

        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        for gate in stale_gates:
            self.assertFalse(gate.exists())
        self.assertFalse(registry.exists())

    def _test_stop_preflight_is_read_only_and_final_registry_pass_is_fresh(
        self,
    ) -> None:
        self.install()
        registry, record, _transient = self._create_registry()
        gates = tuple(
            self._create_launch_gate(registry, state, suffix * 32)
            for state, suffix in ((b"0", "4"), (b"1", "5"), (b"2", "6"))
        )
        gate_snapshots = {
            gate: (
                (os.lstat(gate).st_dev, os.lstat(gate).st_ino),
                gate.read_bytes(),
            )
            for gate in gates
        }
        spec = importlib.util.spec_from_file_location(
            "uninstaller_fresh_registry_pass", UNINSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)

        def mutate_after_preflight(
            _config_path: Path,
            _data_path: Path,
            _manager_id: str,
            _python_path: Path,
            _expected_python_digest: Optional[str],
            dry_run: bool,
        ) -> bool:
            self.assertFalse(dry_run)
            for gate, (identity, content) in gate_snapshots.items():
                metadata = os.lstat(gate)
                self.assertEqual((metadata.st_dev, metadata.st_ino), identity)
                self.assertEqual(gate.read_bytes(), content)
            lock_fd = os.open(str(registry / ".lock"), os.O_RDWR)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                updated = json.loads(record.read_text(encoding="utf-8"))
                updated["last_activity"] = 456
                record.write_text(
                    json.dumps(updated, separators=(",", ":"), sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                record.chmod(0o600)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            return True

        with (
            mock.patch.object(
                uninstaller,
                "stop_sessions",
                side_effect=mutate_after_preflight,
            ) as stopped,
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            result = uninstaller.main(
                [
                    "--config-dir",
                    str(self.config_dir),
                    "--bin-dir",
                    str(self.bin_dir),
                    "--shell-rc",
                    str(self.rc_path),
                    "--codex-home",
                    str(self.codex_home),
                    "--stop-sessions",
                ]
            )

        self.assertEqual(result, 0)
        stopped.assert_called_once()
        self.assertFalse(registry.exists())

    def _test_registry_cleanup_accepts_default_macos_tmpdir_var_alias(self) -> None:
        if not Path("/var").is_symlink() or os.path.realpath("/var") != "/private/var":
            self.skipTest("standard macOS /var alias is not present")
        if not str(self.root).startswith("/var/"):
            self.skipTest("TemporaryDirectory is not using the default /var TMPDIR")
        self.install()
        registry, _record, _transient = self._create_registry()

        result = self.run_uninstall()

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(registry.exists())

    def _test_registry_removal_failure_restores_registry_and_artifacts(self) -> None:
        self.install()
        registry, record, transient = self._create_registry(transient=True)
        self._create_launch_gate(registry, b"2", "9" * 32)
        self.assertIsNotNone(transient)
        before = self._owned_snapshot()
        registry_before = {
            path.name: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in registry.iterdir()
        }
        spec = importlib.util.spec_from_file_location(
            "uninstaller_registry_rollback", UNINSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        original_restore_registry = uninstaller.Rollback._restore_registry
        registry_restore_started = False

        def remove_one_then_fail(state: object, _manager_id: str) -> None:
            entry = sorted(name for name in state.files if name != ".lock")[0]
            os.unlink(entry, dir_fd=state.directory_fd)
            raise OSError("injected failure during registry removal")

        def observe_registry_restore(rollback: object, snapshot: object) -> object:
            nonlocal registry_restore_started
            registry_restore_started = True
            self.assertFalse((self.config_dir / "config.json").exists())
            return original_restore_registry(rollback, snapshot)

        with (
            mock.patch.object(
                uninstaller,
                "remove_registry_locked",
                side_effect=remove_one_then_fail,
            ),
            mock.patch.object(
                uninstaller.Rollback,
                "_restore_registry",
                new=observe_registry_restore,
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(OSError, "injected failure"):
                uninstaller.main(
                    [
                        "--config-dir",
                        str(self.config_dir),
                        "--bin-dir",
                        str(self.bin_dir),
                        "--shell-rc",
                        str(self.rc_path),
                        "--codex-home",
                        str(self.codex_home),
                    ]
                )

        self.assertEqual(self._owned_snapshot(), before)
        self.assertTrue(registry_restore_started)
        self.assertTrue(registry.is_dir())
        self.assertEqual(
            {
                path.name: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
                for path in registry.iterdir()
            },
            registry_before,
        )
        self.assertEqual(record.read_bytes(), registry_before[record.name][0])

    def _test_refuses_parent_symlinks_for_install_and_uninstall(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(outside, target_is_directory=True)

        result = self.run_install("--bin-dir", str(linked_parent / "bin"))

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing unsafe bin directory path", result.stderr)
        self.assertFalse((outside / "bin").exists())

        self.install()
        moved_bin = outside / "installed-bin"
        self.bin_dir.rename(moved_bin)
        self.bin_dir.symlink_to(moved_bin, target_is_directory=True)

        result = self.run_uninstall()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing unsafe bin directory path", result.stderr)
        self.assertTrue((moved_bin / "codex-tmux").is_file())

    def _test_refuses_replaceable_destination_directory(self) -> None:
        self.bin_dir.mkdir()
        self.bin_dir.chmod(0o777)

        result = self.run_install()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("writable by another account", result.stderr)
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_uninstall_uses_configured_paths_and_scoped_markers(self) -> None:
        self.install("--alias-codex", "--install-skill")
        foreign_bin = self.root / "foreign-bin"
        foreign_bin.mkdir()
        foreign_launcher = foreign_bin / "codex-tmux"
        foreign_launcher.write_text(
            "# codex-tmux-session-manager: managed-shim\n", encoding="utf-8"
        )
        foreign_home = self.root / "foreign-home"
        foreign_skill = foreign_home / "skills" / "setup-codex-tmux-sessions"
        foreign_skill.mkdir(parents=True)
        (foreign_skill / ".codex-tmux-session-manager-installed").write_text(
            "codex-tmux-session-manager\n", encoding="utf-8"
        )

        wrong_bin = self.run_uninstall("--bin-dir", str(foreign_bin))
        wrong_home = self.run_uninstall(
            "--remove-skill", "--codex-home", str(foreign_home)
        )

        self.assertNotEqual(wrong_bin.returncode, 0)
        self.assertIn("conflicts with installer-owned bin_dir", wrong_bin.stderr)
        self.assertTrue(foreign_launcher.exists())
        self.assertNotEqual(wrong_home.returncode, 0)
        self.assertIn("conflicts with installer-owned CODEX_HOME", wrong_home.stderr)
        self.assertTrue(foreign_skill.exists())

        manager_id = str(self.config()["manager_id"])
        other_block = (
            "# >>> codex-tmux-session-manager:other-manager >>>\n"
            "alias codex='other'\n"
            "# <<< codex-tmux-session-manager:other-manager <<<\n"
        )
        with self.rc_path.open("a", encoding="utf-8") as handle:
            handle.write(other_block)
        result = self.run_uninstall()
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(other_block, self.rc_path.read_text(encoding="utf-8"))
        self.assertNotIn(
            "{}:{}".format("# >>> codex-tmux-session-manager", manager_id),
            self.rc_path.read_text(encoding="utf-8"),
        )

    def _test_v1_nonrelease_image_is_not_trusted_for_migration(self) -> None:
        self.install("--alias-codex")
        config_path = self.config_dir / "config.json"
        config = self.config()
        manager_id = str(config["manager_id"])
        config["schema_version"] = 1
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
        replacements = {
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-manager", manager_id
            ): "# codex-tmux-session-manager: managed-manager",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-shim", manager_id
            ): "# codex-tmux-session-manager: managed-shim",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-launcher", manager_id
            ): "# codex-tmux-session-manager: managed-launcher",
            "# >>> codex-tmux-session-manager:{} >>>".format(
                manager_id
            ): "# >>> codex-tmux-session-manager >>>",
            "# <<< codex-tmux-session-manager:{} <<<".format(
                manager_id
            ): "# <<< codex-tmux-session-manager <<<",
        }
        for path in (
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
            self.bin_dir / "codex-cli",
            self.rc_path,
        ):
            text = path.read_text(encoding="utf-8")
            for old, new in replacements.items():
                text = text.replace(old, new)
            path.write_text(text, encoding="utf-8")
        before = self._owned_snapshot()
        result = self.run_install("--alias-codex")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy install", result.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_v1_default_launcher_shape_is_not_enough_without_release_digest(
        self,
    ) -> None:
        self._make_legacy_install(omit_codex_home=True)
        launcher = self.config_dir / "codex_launcher.sh"
        self.assertNotIn("export CODEX_HOME=", launcher.read_text(encoding="utf-8"))
        before = self._owned_snapshot()

        result = self.run_install("--alias-codex")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy install", result.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_v1_tampered_manager_refuses_before_mutation_even_with_force(self) -> None:
        self._make_legacy_install()
        data_path = self.config_dir / "codex_tmux.py"
        original = data_path.read_bytes()
        data_path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        before = self._owned_snapshot()

        result = self.run_install("--alias-codex", "--force", "--force-alias")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("legacy install", result.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_v2_manifest_tampering_refuses_before_update_writes(self) -> None:
        self.install("--alias-codex", "--install-skill")
        config_path = self.config_dir / "config.json"
        original_config = self.config()
        config = dict(original_config)
        config.pop("account_identity")
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before = self._owned_snapshot()

        malformed = self.run_install("--force", "--alias-codex", "--install-skill")

        self.assertNotEqual(malformed.returncode, 0)
        self.assertIn("malformed schema v2", malformed.stderr)
        self.assertEqual(self._owned_snapshot(), before)

        config = dict(original_config)
        config["managed_by"] = "foreign-manager"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before = self._owned_snapshot()

        wrong_owner = self.run_install("--force", "--alias-codex", "--install-skill")

        self.assertNotEqual(wrong_owner.returncode, 0)
        self.assertIn("malformed schema v2", wrong_owner.stderr)
        self.assertEqual(self._owned_snapshot(), before)

        malformed_hash_manifests: list[dict[str, object]] = []
        missing_hashes = json.loads(json.dumps(original_config))
        missing_hashes.pop("artifact_hashes")
        malformed_hash_manifests.append(missing_hashes)
        missing_hash_key = json.loads(json.dumps(original_config))
        missing_hash_key["artifact_hashes"].pop("manager")
        malformed_hash_manifests.append(missing_hash_key)
        invalid_hash = json.loads(json.dumps(original_config))
        invalid_hash["artifact_hashes"]["manager"] = "0" * 63
        malformed_hash_manifests.append(invalid_hash)
        missing_dependency_hashes = json.loads(json.dumps(original_config))
        missing_dependency_hashes.pop("dependency_hashes")
        malformed_hash_manifests.append(missing_dependency_hashes)
        mismatched_launcher_hash = json.loads(json.dumps(original_config))
        mismatched_launcher_hash["dependency_hashes"]["codex_launcher"] = "0" * 64
        malformed_hash_manifests.append(mismatched_launcher_hash)
        boolean_schema = json.loads(json.dumps(original_config))
        boolean_schema["schema_version"] = True
        malformed_hash_manifests.append(boolean_schema)
        boolean_uid = json.loads(json.dumps(original_config))
        boolean_uid["account_identity"]["uid"] = True
        malformed_hash_manifests.append(boolean_uid)
        for malformed_hashes in malformed_hash_manifests:
            with self.subTest(artifact_hashes=malformed_hashes.get("artifact_hashes")):
                config_path.write_text(json.dumps(malformed_hashes), encoding="utf-8")
                before = self._owned_snapshot()

                malformed = self.run_install(
                    "--force", "--alias-codex", "--install-skill"
                )

                self.assertNotEqual(malformed.returncode, 0)
                self.assertIn("malformed schema v2", malformed.stderr)
                self.assertEqual(self._owned_snapshot(), before)

        config_path.write_text(json.dumps(original_config), encoding="utf-8")
        shim_path = self.bin_dir / "codex-tmux"
        original_shim = shim_path.read_bytes()
        shim_path.write_bytes(original_shim[:-1] + bytes([original_shim[-1] ^ 1]))
        before = self._owned_snapshot()

        modified = self.run_install("--force", "--alias-codex", "--install-skill")

        self.assertNotEqual(modified.returncode, 0)
        self.assertIn("modified or foreign shim", modified.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_config_scope_change_while_locking_fails_before_mutation(self) -> None:
        self.install()
        before = self._owned_snapshot()
        spec = importlib.util.spec_from_file_location("installer_config_race", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        original_load = installer.load_existing_config
        calls = 0

        def stale_first_load(path: Path, force: bool) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {}
            return original_load(path, force)

        other_root = self.root / "other-scope"
        arguments = self.installer_arguments(
            "--bin-dir",
            str(other_root / "bin"),
            "--shell-rc",
            str(other_root / "shellrc"),
            "--codex-home",
            str(other_root / "codex-home"),
        )
        with (
            mock.patch.object(
                installer, "load_existing_config", side_effect=stale_first_load
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(RuntimeError, "changed while acquiring locks"):
                installer.main(arguments)

        self.assertEqual(self._owned_snapshot(), before)
        self.assertFalse(other_root.exists())

    def _test_session_prefix_scope_is_immutable_for_v2_install(self) -> None:
        self.install("--session-prefix", "account_one")
        before = self._owned_snapshot()

        changed = self.run_install("--session-prefix", "account_two")

        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("installer-owned session scope", changed.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_casefolded_path_aliases_fail_before_mutation(self) -> None:
        case_config = self.root / "Scope"
        case_rc = self.root / "scope" / "config.json"

        result = self.run_install(
            "--config-dir",
            str(case_config),
            "--shell-rc",
            str(case_rc),
            "--alias-codex",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("managed paths overlap", result.stderr)
        self.assertFalse(case_config.exists())
        self.assertFalse(case_rc.exists())

    def _test_case_alias_cannot_pin_managed_shim_as_codex(self) -> None:
        self.install()
        shim = self.bin_dir / "codex-tmux"
        case_alias = shim.with_name("CODEX-TMUX")
        if not case_alias.exists() or not os.path.samefile(shim, case_alias):
            self.skipTest("case-insensitive filesystem required")
        before = self._owned_snapshot()

        result = self.run_install("--codex-bin", str(case_alias))

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("official Codex executable", result.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_self_located_skill_is_not_claimed_or_removed(self) -> None:
        located_home = self.root / "located-codex-home"
        located_skill = located_home / "skills" / "setup-codex-tmux-sessions"
        shutil.copytree(
            SCRIPTS.parent,
            located_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        before = {
            path.relative_to(located_skill): path.read_bytes()
            for path in located_skill.rglob("*")
            if path.is_file()
        }
        located_install = located_skill / "scripts" / "install.py"
        located_uninstall = located_skill / "scripts" / "uninstall.py"
        located_config = self.root / "located-config"
        located_bin = self.root / "located-bin"
        located_rc = self.root / "located-rc"
        common = [
            "--codex-home",
            str(located_home),
            "--config-dir",
            str(located_config),
            "--bin-dir",
            str(located_bin),
            "--shell-rc",
            str(located_rc),
        ]
        install_command = [
            sys.executable,
            str(located_install),
            "--codex-bin",
            str(self.fake_codex),
            "--tmux-bin",
            str(self.tmux),
            *common,
            "--install-skill",
        ]

        first = subprocess.run(
            install_command,
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )
        second = subprocess.run(
            install_command,
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )
        config = json.loads((located_config / "config.json").read_text())
        removed = subprocess.run(
            [sys.executable, str(located_uninstall), *common],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        self.assertNotIn("skill_tree_sha256", config)
        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        self.assertEqual(
            {
                path.relative_to(located_skill): path.read_bytes()
                for path in located_skill.rglob("*")
                if path.is_file()
            },
            before,
        )

    def _test_skill_source_symlinks_are_refused_before_mutation(self) -> None:
        copied_skill = self.root / "source-copy" / "setup-codex-tmux-sessions"
        shutil.copytree(
            SCRIPTS.parent,
            copied_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        nested = copied_skill / "references" / "nested"
        nested.mkdir(parents=True)
        outside = self.root / "outside-sensitive"
        outside.write_bytes(b"synthetic outside content\n")
        link = nested / "escape-\x1b]52;c;SYNTHETIC\x07"
        link.symlink_to(outside)

        result = subprocess.run(
            [
                sys.executable,
                str(copied_skill / "scripts" / "install.py"),
                *self.installer_arguments("--install-skill"),
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing symlink in skill source", result.stderr)
        self.assertNotIn("\x1b", result.stderr)
        self.assertNotIn("\x07", result.stderr)
        self.assertIn(r"\x1b", result.stderr)
        self.assertIn(r"\x07", result.stderr)
        self.assertEqual(outside.read_bytes(), b"synthetic outside content\n")
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.rc_path.exists())

    def _test_skill_source_race_never_dereferences_a_new_symlink(self) -> None:
        copied_skill = self.root / "raced" / "setup-codex-tmux-sessions"
        shutil.copytree(
            SCRIPTS.parent,
            copied_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        copied_install = copied_skill / "scripts" / "install.py"
        spec = importlib.util.spec_from_file_location(
            "raced_skill_source_installer", copied_install
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        outside = self.root / "race-outside-sensitive"
        outside.write_bytes(b"synthetic race outside content\n")
        raced_file = copied_skill / "SKILL.md"
        skill_destination = self.codex_home / "skills" / "setup-codex-tmux-sessions"
        original_open = installer.os.open
        raced = False

        def replace_before_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> int:
            nonlocal raced
            if (
                not raced
                and path == "SKILL.md"
                and dir_fd is not None
                and flags & (installer.os.O_WRONLY | installer.os.O_RDWR) == 0
                # Allow both descriptor-based preflight digests to finish;
                # trigger only once the protected copy has created its root.
                and skill_destination.exists()
            ):
                raced = True
                raced_file.unlink()
                raced_file.symlink_to(outside)
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(installer.os, "open", side_effect=replace_before_open),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "rollback incomplete.*concurrently created path preserved"
            ) as failure:
                installer.main(self.installer_arguments("--install-skill"))

        self.assertTrue(raced)
        self.assertEqual(outside.read_bytes(), b"synthetic race outside content\n")
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertTrue(skill_destination.is_dir())
        self.assertFalse((skill_destination / "SKILL.md").exists())
        self.assertFalse(self.rc_path.exists())
        recovery = Path(
            str(failure.exception)
            .split("recovery backup retained at ", 1)[1]
            .split(":", 1)[0]
        )
        self.assertTrue(recovery.is_dir())
        shutil.rmtree(recovery)

    def _test_skill_source_hash_race_fails_before_any_mutation(self) -> None:
        copied_skill = self.root / "hash-raced" / "setup-codex-tmux-sessions"
        shutil.copytree(
            SCRIPTS.parent,
            copied_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        copied_install = copied_skill / "scripts" / "install.py"
        spec = importlib.util.spec_from_file_location(
            "hash_raced_skill_source_installer", copied_install
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        outside = self.root / "hash-race-outside-sensitive"
        outside.write_bytes(b"synthetic hash race outside content\n")
        raced_file = copied_skill / "SKILL.md"
        original_open = installer.os.open
        raced = False

        def replace_before_hash_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> int:
            nonlocal raced
            if not raced and path == "SKILL.md" and dir_fd is not None:
                raced = True
                raced_file.unlink()
                raced_file.symlink_to(outside)
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(
                installer.os, "open", side_effect=replace_before_hash_open
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaises(OSError):
                installer.main(self.installer_arguments("--install-skill"))

        self.assertTrue(raced)
        self.assertEqual(outside.read_bytes(), b"synthetic hash race outside content\n")
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.rc_path.exists())

    def _test_renamed_skill_source_fails_before_install(self) -> None:
        renamed = self.root / "third-party-session-skill"
        shutil.copytree(
            SCRIPTS.parent,
            renamed,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

        result = subprocess.run(
            [
                sys.executable,
                str(renamed / "scripts" / "install.py"),
                *self.installer_arguments("--install-skill"),
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=45,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "skill source directory must be named setup-codex-tmux-sessions",
            result.stderr,
        )
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.codex_home.exists())
        self.assertFalse(self.rc_path.exists())

    def _test_atomic_create_and_rollback_preserve_race_winner(self) -> None:
        spec = importlib.util.spec_from_file_location("installer_o_excl", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        target = Path(os.path.realpath(self.root)) / "race-winner"
        sentinel = b"concurrent owner\n"
        original_open = installer.os.open

        def lose_create(path: str, flags: int, mode: int = 0o777) -> int:
            if Path(path) == target and flags & os.O_CREAT and flags & os.O_EXCL:
                fd = original_open(
                    path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                os.write(fd, sentinel)
                os.close(fd)
                raise FileExistsError(path)
            return original_open(path, flags, mode)

        with mock.patch.object(installer.os, "open", side_effect=lose_create):
            with self.assertRaises(FileExistsError):
                installer.atomic_create_bytes(target, b"ours", 0o600, "race target")
        self.assertEqual(target.read_bytes(), sentinel)

        target.unlink()
        rollback = installer.Rollback()
        rollback.capture(target, "race target")
        target.write_bytes(sentinel)
        with self.assertRaisesRegex(RuntimeError, "recovery backup retained"):
            rollback.restore()
        self.assertEqual(target.read_bytes(), sentinel)
        recovery = rollback.recovery_path
        rollback.close()
        self.assertTrue(recovery.exists())
        shutil.rmtree(recovery)

    def _test_concurrent_rc_edits_are_never_overwritten(self) -> None:
        original = b"export KEEP=1\n"
        concurrent = b"export CONCURRENT=1\n"
        self.rc_path.write_bytes(original)
        spec = importlib.util.spec_from_file_location("installer_rc_race", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        original_update = installer.backup_then_write_rc

        def edit_before_update(*args: object, **kwargs: object) -> None:
            self.rc_path.write_bytes(concurrent)
            original_update(*args, **kwargs)

        with (
            mock.patch.object(
                installer, "backup_then_write_rc", side_effect=edit_before_update
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(RuntimeError, "shell startup file changed"):
                installer.main(self.installer_arguments("--alias-codex"))
        self.assertEqual(self.rc_path.read_bytes(), concurrent)
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())

        # Repeat the race with an initially absent RC.  The concurrent creator
        # must win O_EXCL, survive rollback, and never be mistaken for ours.
        self.rc_path.unlink()
        absent_winner = b"export CREATED_CONCURRENTLY=1\n"
        original_create = installer.atomic_create_bytes

        def create_rc_first(
            path: Path, content: bytes, mode: int, label: str
        ) -> tuple[int, int]:
            if path == installer.lexical_path(self.rc_path, "test shell startup file"):
                path.write_bytes(absent_winner)
                raise FileExistsError(path)
            return original_create(path, content, mode, label)

        original_mkdtemp = installer.tempfile.mkdtemp

        def local_mkdtemp(*args: object, **kwargs: object) -> str:
            kwargs["dir"] = str(self.root)
            return original_mkdtemp(*args, **kwargs)

        with (
            mock.patch.object(
                installer, "atomic_create_bytes", side_effect=create_rc_first
            ),
            mock.patch.object(installer.tempfile, "mkdtemp", side_effect=local_mkdtemp),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(RuntimeError, "concurrently created path"):
                installer.main(self.installer_arguments("--alias-codex"))
        self.assertEqual(self.rc_path.read_bytes(), absent_winner)
        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        for recovery in self.root.glob("codex-tmux-session-manager-rollback-*"):
            shutil.rmtree(recovery)

        self.rc_path.write_bytes(original)
        self.install("--alias-codex")
        config_before = (self.config_dir / "config.json").read_bytes()
        shim_before = (self.bin_dir / "codex-tmux").read_bytes()
        spec = importlib.util.spec_from_file_location("uninstaller_rc_race", UNINSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        original_recheck = uninstaller.require_unchanged_rc
        raced = False

        def edit_before_recheck(*args: object, **kwargs: object) -> bytes:
            nonlocal raced
            if not raced:
                raced = True
                with self.rc_path.open("ab") as handle:
                    handle.write(b"# concurrent user edit\n")
            return original_recheck(*args, **kwargs)

        with (
            mock.patch.object(
                uninstaller, "require_unchanged_rc", side_effect=edit_before_recheck
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(RuntimeError, "shell startup file changed"):
                uninstaller.main(
                    [
                        "--codex-home",
                        str(self.codex_home),
                        "--shell-rc",
                        str(self.rc_path),
                        "--bin-dir",
                        str(self.bin_dir),
                        "--config-dir",
                        str(self.config_dir),
                    ]
                )
        self.assertEqual((self.config_dir / "config.json").read_bytes(), config_before)
        self.assertEqual((self.bin_dir / "codex-tmux").read_bytes(), shim_before)
        self.assertIn(b"# concurrent user edit\n", self.rc_path.read_bytes())

    def _test_v01_synthetic_backup_provenance(self) -> None:
        """Prove legacy backup ownership without retaining historical source."""
        spec = importlib.util.spec_from_file_location("installer_provenance", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        original = b"export LEGACY_KEEP=1\r\n"
        legacy_block = installer.legacy_managed_block(self.bin_dir)
        original_text = original.decode("utf-8")
        installed = (
            original_text.rstrip("\n")
            + ("\n\n" if original_text.strip() else "")
            + legacy_block.decode("utf-8")
        ).encode("utf-8")
        backup = self.rc_path.with_name(
            self.rc_path.name + ".codex-tmux-session-manager.bak"
        )
        backup.write_bytes(original)
        self.assertTrue(
            installer.legacy_backup_matches_install(
                backup.read_bytes(), installed, legacy_block
            )
        )
        backup.write_bytes(b"foreign\n")
        self.assertFalse(
            installer.legacy_backup_matches_install(
                backup.read_bytes(), installed, legacy_block
            )
        )

    def _test_rollback_failure_retains_recovery_backup(self) -> None:
        spec = importlib.util.spec_from_file_location("installer_rollback", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        target = Path(os.path.realpath(self.root)) / "rollback-target"
        target.write_text("before\n", encoding="utf-8")
        rollback = installer.Rollback()
        rollback.capture(target, "rollback test")
        target.write_text("after\n", encoding="utf-8")
        rollback.register_created(target)
        original_copy = installer.shutil.copy2

        def fail_restore(
            source: object, destination: object, *args: object, **kwargs: object
        ) -> object:
            if Path(destination) == target:
                raise OSError("injected restoration failure")
            return original_copy(source, destination, *args, **kwargs)

        with mock.patch.object(installer.shutil, "copy2", side_effect=fail_restore):
            with self.assertRaisesRegex(RuntimeError, "recovery backup retained"):
                rollback.restore()
        recovery = rollback.recovery_path
        self.assertTrue(recovery.is_dir())
        self.assertIn(b"before\n", [path.read_bytes() for path in recovery.iterdir()])
        rollback.close()
        self.assertTrue(recovery.is_dir())
        shutil.rmtree(recovery)

    def _test_identity_change_refuses_even_with_force(self) -> None:
        self.install("--alias-codex")
        config_path = self.config_dir / "config.json"
        config = self.config()
        original_id = str(config["manager_id"])
        config["account_identity"] = {
            "uid": -1,
            "home": "other",
            "codex_home": "other",
            "config_dir": "other",
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")

        result = self.run_install("--force", "--force-alias")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("identity or scope changed", result.stderr)
        self.assertEqual(self.config()["manager_id"], original_id)

    def _test_v2_paths_are_immutable_and_omitted_values_reuse_config(self) -> None:
        self.install()
        original = self.config()

        unchanged = self.run_install()
        wrong_bin = self.run_install("--bin-dir", str(self.root / "other-bin"))
        wrong_rc = self.run_install("--shell-rc", str(self.root / "other-rc"))
        wrong_home = self.run_install("--codex-home", str(self.root / "other-home"))

        self.assertEqual(unchanged.returncode, 0, unchanged.stderr or unchanged.stdout)
        self.assertNotEqual(wrong_bin.returncode, 0)
        self.assertNotEqual(wrong_rc.returncode, 0)
        self.assertNotEqual(wrong_home.returncode, 0)
        self.assertEqual(self.config()["bin_dir"], original["bin_dir"])
        self.assertEqual(self.config()["shell_rc"], original["shell_rc"])
        self.assertEqual(self.config()["codex_home"], original["codex_home"])

    def _test_v1_uninstall_rejects_nonrelease_legacy_image_without_mutation(
        self,
    ) -> None:
        self.install("--alias-codex")
        config_path = self.config_dir / "config.json"
        config = self.config()
        manager_id = str(config["manager_id"])
        for key in (
            "bin_dir",
            "shell_rc",
            "account_identity",
            "installer_schema_version",
            "artifact_hashes",
            "codex_binary",
            "python_binary",
            "dependency_hashes",
            "shell_rc_block_format",
            "shell_rc_backup_sha256",
            "shell_rc_created",
        ):
            config.pop(key, None)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        replacements = {
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-manager", manager_id
            ): "# codex-tmux-session-manager: managed-manager",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-shim", manager_id
            ): "# codex-tmux-session-manager: managed-shim",
            "{}:{}".format(
                "# codex-tmux-session-manager: managed-launcher", manager_id
            ): "# codex-tmux-session-manager: managed-launcher",
            "# >>> codex-tmux-session-manager:{} >>>".format(
                manager_id
            ): "# >>> codex-tmux-session-manager >>>",
            "# <<< codex-tmux-session-manager:{} <<<".format(
                manager_id
            ): "# <<< codex-tmux-session-manager <<<",
        }
        for path in (
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
            self.bin_dir / "codex-cli",
            self.rc_path,
        ):
            text = path.read_text(encoding="utf-8")
            for old, new in replacements.items():
                text = text.replace(old, new)
            path.write_text(text, encoding="utf-8")

        before = self._owned_snapshot()
        result = self.run_uninstall()

        # The immutable v0.1 manager bytes are intentionally not retained in
        # this test suite.  A generic-marker image made from this checkout is
        # therefore foreign and must be left untouched.
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("manager data is modified or foreign", result.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_late_skill_failure_preserves_destination_and_other_rollbacks(
        self,
    ) -> None:
        spec = importlib.util.spec_from_file_location("installer_under_test", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments(
            "--codex-home", str(self.codex_home), "--install-skill"
        )
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"
        source_skill = SCRIPTS.parent

        def partial_skill_copy(
            source: object,
            destination: object,
            source_state: object,
            destination_created: object = None,
            marker_content: object = None,
        ) -> None:
            source_path = Path(os.path.realpath(str(source)))
            destination_path = Path(os.path.realpath(str(destination)))
            if source_path == source_skill.resolve() and destination_path == Path(
                os.path.realpath(skill)
            ):
                destination_path.mkdir(parents=True)
                if callable(destination_created):
                    destination_created(installer.file_identity(destination_path))
                (destination_path / "partial").write_bytes(b"partial copy\n")
                raise OSError("injected partial skill copy failure")
            raise AssertionError("unexpected skill copy target")

        with (
            mock.patch.object(
                installer, "copy_skill_tree", side_effect=partial_skill_copy
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "rollback incomplete.*concurrently created path preserved"
            ) as first_failure:
                installer.main(args)

        self.assertFalse(self.config_dir.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.rc_path.exists())
        self.assertEqual((skill / "partial").read_bytes(), b"partial copy\n")
        recovery_prefix = "recovery backup retained at "
        first_recovery = Path(
            str(first_failure.exception).split(recovery_prefix, 1)[1].split(":", 1)[0]
        )
        self.assertTrue(first_recovery.is_dir())
        shutil.rmtree(first_recovery)
        shutil.rmtree(self.codex_home)

        self.install("--install-skill")
        owned_before = self._owned_snapshot()
        original_write_file_state = installer.write_file_state
        sentinel = skill / "agents" / "late-concurrent-owner"
        config_writes = 0

        def fail_after_skill_publication(
            path: Path,
            content: bytes,
            mode: int,
            label: str,
            state: object,
        ) -> object:
            nonlocal config_writes
            if label == "config":
                config_writes += 1
                if config_writes == 2:
                    sentinel.write_bytes(b"preserve late nested change\n")
                    raise OSError("injected post-publication config failure")
            return original_write_file_state(path, content, mode, label, state)

        with (
            mock.patch.object(
                installer,
                "write_file_state",
                side_effect=fail_after_skill_publication,
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "rollback incomplete.*concurrently changed path preserved"
            ) as late_failure:
                installer.main(args)
        self.assertEqual(config_writes, 2)
        self.assertEqual(self._owned_snapshot(), owned_before)
        self.assertEqual(sentinel.read_bytes(), b"preserve late nested change\n")
        self.assertTrue((skill / ".codex-tmux-session-manager-installed").is_file())
        late_recovery = Path(
            str(late_failure.exception).split(recovery_prefix, 1)[1].split(":", 1)[0]
        )
        self.assertTrue(late_recovery.is_dir())
        self.assertTrue(any(late_recovery.rglob("SKILL.md")))
        shutil.rmtree(late_recovery)

    def _test_skill_copy_race_winner_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location("installer_skill_race", INSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"
        winner = skill / "concurrent-winner"

        def concurrent_winner(
            source: object,
            destination: object,
            source_state: object,
            destination_created: object = None,
            marker_content: object = None,
        ) -> None:
            self.assertIsNotNone(destination_created)
            destination_path = Path(str(destination))
            destination_path.mkdir()
            winner.write_bytes(b"preserve concurrent creator\n")
            raise FileExistsError("simulated destination mkdir race")

        with (
            mock.patch.object(
                installer, "copy_skill_tree", side_effect=concurrent_winner
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertEqual(winner.read_bytes(), b"preserve concurrent creator\n")
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_skill_copy_replacement_before_open_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_open_race", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        winner = skill / "concurrent-replacement"
        original_open = installer.os.open
        replaced = False

        def replace_before_destination_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> int:
            nonlocal replaced
            if not replaced and Path(str(path)) == skill and skill.is_dir():
                replaced = True
                before = os.lstat(skill)
                winner.write_bytes(b"preserve replacement\n")
                skill.chmod(stat.S_IMODE(before.st_mode) ^ stat.S_IWUSR)
                after = os.lstat(skill)
                self.assertEqual(
                    (after.st_dev, after.st_ino), (before.st_dev, before.st_ino)
                )
                self.assertNotEqual(after.st_ctime_ns, before.st_ctime_ns)
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(
                installer.os, "open", side_effect=replace_before_destination_open
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(replaced)
        self.assertEqual(winner.read_bytes(), b"preserve replacement\n")
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_skill_copy_post_open_identical_replacement_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_post_open_race", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        displaced = skill.with_name(skill.name + "-displaced")
        original_digest = installer.verified_destination_digest
        replaced = False

        def replace_after_descriptor_digest(
            destination_fd: int, destination: Path, label: str
        ) -> object:
            nonlocal replaced
            result = original_digest(destination_fd, destination, label)
            if label == "copied skill" and not replaced:
                replaced = True
                os.rename(skill, displaced)
                shutil.copytree(displaced, skill)
                self.assertEqual(
                    installer.tree_digest(skill), installer.tree_digest(displaced)
                )
            return result

        with (
            mock.patch.object(
                installer,
                "verified_destination_digest",
                side_effect=replace_after_descriptor_digest,
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(replaced)
        self.assertTrue(skill.is_dir())
        self.assertFalse((skill / ".codex-tmux-session-manager-installed").exists())
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_skill_copy_post_open_special_file_is_preserved(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo is required for the special-file race test")
        spec = importlib.util.spec_from_file_location(
            "installer_skill_special_file_race", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        fifo = skill / "concurrent-fifo"
        original_digest = installer.verified_destination_digest
        injected = False

        def add_special_file(
            destination_fd: int, destination: Path, label: str
        ) -> object:
            nonlocal injected
            if label == "copied skill" and not injected:
                injected = True
                os.mkfifo(fifo)
            return original_digest(destination_fd, destination, label)

        with (
            mock.patch.object(
                installer,
                "verified_destination_digest",
                side_effect=add_special_file,
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(injected)
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
        self.assertFalse((skill / ".codex-tmux-session-manager-installed").exists())
        self.assertFalse((self.config_dir / "config.json").exists())

    def _test_skill_copy_post_open_digest_error_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_digest_error_race", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        sentinel = skill / "concurrent-digest-error"
        original_digest = installer.tree_digest_fd
        injected = False

        def fail_destination_digest(
            root_fd: int,
            display_root: Path,
            label: str,
            ignore_copy_exclusions: bool = False,
        ) -> object:
            nonlocal injected
            if label == "copied skill" and not injected:
                injected = True
                sentinel.write_bytes(b"preserve generic digest failure\n")
                raise OSError("injected descriptor digest failure")
            return original_digest(root_fd, display_root, label, ignore_copy_exclusions)

        with (
            mock.patch.object(
                installer, "tree_digest_fd", side_effect=fail_destination_digest
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(injected)
        self.assertEqual(sentinel.read_bytes(), b"preserve generic digest failure\n")
        self.assertFalse((skill / ".codex-tmux-session-manager-installed").exists())
        self.assertFalse((self.config_dir / "config.json").exists())

    def _test_skill_marker_collision_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_marker_collision", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        marker_name = ".codex-tmux-session-manager-installed"
        marker = skill / marker_name
        sentinel = b"preserve concurrent marker\n"
        original_open = installer.os.open
        injected = False

        def collide_with_marker(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> int:
            nonlocal injected
            if (
                not injected
                and str(path) == marker_name
                and dir_fd is not None
                and flags & os.O_EXCL
            ):
                injected = True
                sentinel_fd = original_open(
                    marker_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
                try:
                    os.write(sentinel_fd, sentinel)
                    os.fsync(sentinel_fd)
                finally:
                    os.close(sentinel_fd)
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(installer.os, "open", side_effect=collide_with_marker),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(injected)
        self.assertEqual(marker.read_bytes(), sentinel)
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_skill_marker_in_place_change_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_marker_change", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        marker = skill / ".codex-tmux-session-manager-installed"
        sentinel = b"preserve in-place marker change\n"
        original_require = installer.require_child_binds_descriptor
        marker_checks = 0

        def change_marker_before_revalidation(
            directory_fd: int,
            name: str,
            child_fd: int,
            label: str,
            expected: object = None,
            expected_content: object = None,
        ) -> object:
            nonlocal marker_checks
            if label == "skill marker":
                marker_checks += 1
                if marker_checks == 2:
                    before = os.lstat(marker)
                    marker.write_bytes(sentinel)
                    after = os.lstat(marker)
                    self.assertEqual(
                        (after.st_dev, after.st_ino),
                        (before.st_dev, before.st_ino),
                    )
            return original_require(
                directory_fd,
                name,
                child_fd,
                label,
                expected,
                expected_content,
            )

        with (
            mock.patch.object(
                installer,
                "require_child_binds_descriptor",
                side_effect=change_marker_before_revalidation,
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertGreaterEqual(marker_checks, 2)
        self.assertEqual(marker.read_bytes(), sentinel)
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_tree_digest_rejects_in_place_file_change(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_tree_file_change", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        tree = self.root / "descriptor-tree-file-change"
        tree.mkdir()
        target = tree / "payload"
        target.write_bytes(b"before\n")
        tree_fd = os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        original_read = installer._read_regular_file_descriptor
        changed = False

        def change_after_read(descriptor: int) -> bytes:
            nonlocal changed
            content = original_read(descriptor)
            if not changed:
                changed = True
                target.write_bytes(b"after\n")
            return content

        try:
            with mock.patch.object(
                installer,
                "_read_regular_file_descriptor",
                side_effect=change_after_read,
            ):
                with self.assertRaisesRegex(RuntimeError, "changed while hashing"):
                    installer.tree_digest_fd(tree_fd, tree, "test tree")
        finally:
            os.close(tree_fd)
        self.assertTrue(changed)

    def _test_tree_digest_rejects_nested_directory_change(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_tree_directory_change", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        tree = self.root / "descriptor-tree-directory-change"
        nested = tree / "nested"
        nested.mkdir(parents=True)
        (nested / "payload").write_bytes(b"stable\n")
        sentinel = nested / "concurrent-entry"
        tree_fd = os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        original_collect = installer._collect_tree_entries
        changed = False

        def change_after_nested_walk(
            directory_fd: int,
            root: Path,
            relative: Path,
            label: str,
            ignore_copy_exclusions: bool,
            records: object,
        ) -> None:
            nonlocal changed
            original_collect(
                directory_fd,
                root,
                relative,
                label,
                ignore_copy_exclusions,
                records,
            )
            if relative == Path("nested") and not changed:
                changed = True
                sentinel.write_bytes(b"concurrent nested change\n")

        try:
            with mock.patch.object(
                installer,
                "_collect_tree_entries",
                side_effect=change_after_nested_walk,
            ):
                with self.assertRaisesRegex(RuntimeError, "changed while hashing"):
                    installer.tree_digest_fd(tree_fd, tree, "test tree")
        finally:
            os.close(tree_fd)
        self.assertTrue(changed)
        self.assertTrue(sentinel.is_file())

    def _test_skill_nested_directory_collision_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_directory_collision", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        sentinel_name = "concurrent-directory-owner"
        sentinel = skill / "agents" / sentinel_name
        original_mkdir = installer.os.mkdir
        original_open = installer.os.open
        injected = False

        def collide_with_directory(
            path: object,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> None:
            nonlocal injected
            if not injected and str(path) == "agents" and dir_fd is not None:
                injected = True
                original_mkdir(path, mode, dir_fd=dir_fd)
                child_fd = original_open(
                    path,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
                try:
                    sentinel_fd = original_open(
                        sentinel_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=child_fd,
                    )
                    try:
                        os.write(sentinel_fd, b"preserve directory collision\n")
                        os.fsync(sentinel_fd)
                    finally:
                        os.close(sentinel_fd)
                finally:
                    os.close(child_fd)
            if dir_fd is None:
                original_mkdir(path, mode)
            else:
                original_mkdir(path, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(
                installer.os, "mkdir", side_effect=collide_with_directory
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(injected)
        self.assertEqual(sentinel.read_bytes(), b"preserve directory collision\n")
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_skill_nested_file_collision_is_preserved(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "installer_skill_file_collision", INSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        args = self.installer_arguments("--install-skill")
        skill = Path(
            os.path.realpath(self.codex_home / "skills" / "setup-codex-tmux-sessions")
        )
        collision = skill / "agents" / "openai.yaml"
        sentinel = b"preserve nested file collision\n"
        original_open = installer.os.open
        injected = False

        def collide_with_file(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: object = None,
        ) -> int:
            nonlocal injected
            if (
                not injected
                and str(path) == "openai.yaml"
                and dir_fd is not None
                and flags & os.O_EXCL
            ):
                injected = True
                sentinel_fd = original_open(
                    path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
                try:
                    os.write(sentinel_fd, sentinel)
                    os.fsync(sentinel_fd)
                finally:
                    os.close(sentinel_fd)
            if dir_fd is None:
                return original_open(path, flags, mode)
            return original_open(path, flags, mode, dir_fd=dir_fd)

        with (
            mock.patch.object(installer.os, "open", side_effect=collide_with_file),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "concurrently created path preserved"
            ):
                installer.main(args)

        self.assertTrue(injected)
        self.assertEqual(collision.read_bytes(), sentinel)
        self.assertFalse((self.config_dir / "config.json").exists())
        self.assertFalse((self.bin_dir / "codex-tmux").exists())

    def _test_scoped_marker_does_not_match_another_manager_prefix(self) -> None:
        self.install()
        config_path = self.config_dir / "config.json"
        config = self.config()
        manager_id = str(config["manager_id"])
        transferred_id = manager_id + "-other"
        shim = self.bin_dir / "codex-tmux"
        shim.write_text(
            "# {}:{}\n".format(
                "codex-tmux-session-manager: managed-shim", transferred_id
            ),
            encoding="utf-8",
        )
        config["manager_id"] = manager_id
        config_path.write_text(json.dumps(config), encoding="utf-8")

        result = self.run_uninstall()

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(shim.exists())
        self.assertIn(transferred_id, shim.read_text(encoding="utf-8"))

    def _test_v2_rejects_every_modified_owned_artifact_before_mutating(self) -> None:
        self.rc_path.write_bytes(b"export KEEP=1\n")
        self.install("--alias-codex", "--install-skill")
        skill_file = (
            self.codex_home / "skills" / "setup-codex-tmux-sessions" / "SKILL.md"
        )
        targets = [
            self.config_dir / "config.json",
            self.config_dir / "codex_tmux.py",
            self.config_dir / "codex_launcher.sh",
            self.bin_dir / "codex-tmux",
            self.bin_dir / "codex-cli",
            self.rc_path,
            self.rc_path.with_name(
                self.rc_path.name + ".codex-tmux-session-manager.bak"
            ),
            skill_file,
        ]
        for target in targets:
            original = target.read_bytes()
            mode = stat.S_IMODE(target.stat().st_mode)
            target.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            target.chmod(mode)
            before = self._owned_snapshot()
            result = self.run_uninstall("--purge", "--remove-skill")
            self.assertNotEqual(result.returncode, 0, target)
            self.assertEqual(self._owned_snapshot(), before, target)
            target.write_bytes(original)
            target.chmod(mode)

    def _test_v2_update_refuses_modified_declared_backup_before_mutating(self) -> None:
        original_rc = b"export KEEP=1\r\n"
        self.rc_path.write_bytes(original_rc)
        self.install("--alias-codex")
        backup = self.rc_path.with_name(
            self.rc_path.name + ".codex-tmux-session-manager.bak"
        )
        backup.write_bytes(b"tampered backup\n")
        before = self._owned_snapshot()

        updated = self.run_install("--force", "--alias-codex")

        self.assertNotEqual(updated.returncode, 0)
        self.assertIn("shell startup backup is modified", updated.stderr)
        self.assertEqual(self._owned_snapshot(), before)

    def _test_uninstall_late_failure_restores_bytes_modes_and_rc_backup(self) -> None:
        self.rc_path.write_text("export KEEP=1\n", encoding="utf-8")
        self.install("--alias-codex", "--install-skill")
        before = self._owned_snapshot()
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"

        def skill_snapshot() -> dict[Path, tuple[str, int, bytes]]:
            snapshot: dict[Path, tuple[str, int, bytes]] = {}
            for path in (skill, *sorted(skill.rglob("*"))):
                relative = path.relative_to(skill)
                mode = stat.S_IMODE(path.stat().st_mode)
                snapshot[relative] = (
                    "directory" if path.is_dir() else "file",
                    mode,
                    b"" if path.is_dir() else path.read_bytes(),
                )
            return snapshot

        skill_before = skill_snapshot()
        spec = importlib.util.spec_from_file_location(
            "uninstaller_under_test", UNINSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        original_write = uninstaller.atomic_write_bytes

        def fail_on_rc_write(
            path: Path,
            content: bytes,
            mode: int,
            label: str,
            *expected: object,
        ) -> tuple[int, int]:
            if label == "shell startup file":
                raise OSError("injected late failure")
            return original_write(path, content, mode, label, *expected)

        with (
            mock.patch.object(
                uninstaller, "atomic_write_bytes", side_effect=fail_on_rc_write
            ),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaises(OSError):
                uninstaller.main(
                    [
                        "--config-dir",
                        str(self.config_dir),
                        "--bin-dir",
                        str(self.bin_dir),
                        "--shell-rc",
                        str(self.rc_path),
                        "--codex-home",
                        str(self.codex_home),
                        "--purge",
                        "--remove-skill",
                    ]
                )
        self.assertEqual(self._owned_snapshot(), before)
        self.assertEqual(skill_snapshot(), skill_before)

    def _test_partial_skill_removal_failure_restores_the_complete_tree(self) -> None:
        self.install("--install-skill")
        before = self._owned_snapshot()
        skill = self.codex_home / "skills" / "setup-codex-tmux-sessions"

        def skill_snapshot() -> dict[Path, tuple[str, int, bytes]]:
            return {
                path.relative_to(skill): (
                    "directory" if path.is_dir() else "file",
                    stat.S_IMODE(path.stat().st_mode),
                    b"" if path.is_dir() else path.read_bytes(),
                )
                for path in (skill, *sorted(skill.rglob("*")))
            }

        skill_before = skill_snapshot()
        spec = importlib.util.spec_from_file_location(
            "uninstaller_partial_skill", UNINSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        original_rmtree = uninstaller.shutil.rmtree
        injected = False

        def partial_rmtree(path: object, *args: object, **kwargs: object) -> None:
            nonlocal injected
            if (
                Path(os.path.realpath(str(path))) == Path(os.path.realpath(skill))
                and not injected
            ):
                injected = True
                (skill / "SKILL.md").unlink()
                raise OSError("injected partial skill removal failure")
            original_rmtree(path, *args, **kwargs)

        with (
            mock.patch.object(uninstaller.shutil, "rmtree", side_effect=partial_rmtree),
            mock.patch.dict(os.environ, self.environment, clear=False),
        ):
            with self.assertRaisesRegex(OSError, "partial skill removal"):
                uninstaller.main(
                    [
                        "--config-dir",
                        str(self.config_dir),
                        "--bin-dir",
                        str(self.bin_dir),
                        "--shell-rc",
                        str(self.rc_path),
                        "--codex-home",
                        str(self.codex_home),
                    ]
                )

        self.assertEqual(self._owned_snapshot(), before)
        self.assertEqual(skill_snapshot(), skill_before)

    def _test_legacy_manifest_constants_are_immutable_sha256_values(self) -> None:
        spec = importlib.util.spec_from_file_location("uninstaller_manifest", UNINSTALL)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        self.assertEqual(
            uninstaller.LEGACY_MANAGER_PAYLOAD_SHA256,
            "b6da905a8aa1eca833fe4942840618a3f026775d81b3201f9f6f92cfb33d5fc7",
        )
        self.assertEqual(
            uninstaller.LEGACY_SKILL_TREE_CONTENT_SHA256,
            "6f7d5c9b5f940efc813b79a694df321f995e64b4766c906f01cace8cbc477ee3",
        )
        installer_spec = importlib.util.spec_from_file_location(
            "installer_manifest", INSTALL
        )
        self.assertIsNotNone(installer_spec)
        self.assertIsNotNone(installer_spec.loader)
        installer = importlib.util.module_from_spec(installer_spec)
        installer_spec.loader.exec_module(installer)
        self.assertEqual(
            installer.LEGACY_MANAGER_PAYLOAD_SHA256,
            uninstaller.LEGACY_MANAGER_PAYLOAD_SHA256,
        )
        self.assertEqual(
            installer.legacy_manager_digests(),
            {installer.LEGACY_MANAGER_PAYLOAD_SHA256},
        )
        self.assertEqual(
            installer.LEGACY_SKILL_TREE_SHA256,
            uninstaller.LEGACY_SKILL_TREE_CONTENT_SHA256,
        )

    def _test_subprocess_locks_ignore_tmpdir_and_inverse_resource_order(self) -> None:
        """Separate processes must serialize even when callers order paths differently."""
        config_a = self.root / "config-a"
        config_b = self.root / "config-b"
        shared_bin = self.root / "shared-bin"
        shared_rc = self.root / "shared-rc"
        code = (
            "import importlib.util,sys,time; from pathlib import Path; "
            "s=importlib.util.spec_from_file_location('install_lock',sys.argv[1]); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "p=[Path(x) for x in sys.argv[2:]]; "
            "exec(\"with m.operation_lock(*p):\\n print('locked', flush=True)\\n time.sleep(.45)\")"
        )
        first_env = dict(self.environment, TMPDIR=str(self.root / "tmp-a"))
        second_env = dict(self.environment, TMPDIR=str(self.root / "tmp-b"))
        first = subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                str(INSTALL),
                str(config_a),
                str(shared_bin),
                str(shared_rc),
            ],
            env=first_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(first.stdout.readline().strip(), "locked")
        started = time.monotonic()
        second = subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                str(INSTALL),
                str(shared_rc),
                str(shared_bin),
                str(config_b),
            ],
            env=second_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        second_stdout, second_stderr = second.communicate(timeout=5)
        first_stdout, first_stderr = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 0, first_stderr)
        self.assertEqual(second.returncode, 0, second_stderr)
        self.assertIn("locked", second_stdout)
        self.assertGreaterEqual(time.monotonic() - started, 0.35)

        transition = self.root / "lock-transition"
        transition_body = (
            "with m.operation_lock(p):\n"
            " p.mkdir(exist_ok=True)\n"
            " print('locked', flush=True)\n"
            " time.sleep(.45)\n"
        )
        transition_code = (
            "import importlib.util,sys,time; from pathlib import Path; "
            "s=importlib.util.spec_from_file_location('install_transition',sys.argv[1]); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "p=Path(sys.argv[2]); "
            "exec({!r})".format(transition_body)
        )
        first = subprocess.Popen(
            [sys.executable, "-c", transition_code, str(INSTALL), str(transition)],
            env=self.environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertIsNotNone(first.stdout)
        self.assertEqual(first.stdout.readline().strip(), "locked")
        started = time.monotonic()
        second = subprocess.Popen(
            [sys.executable, "-c", transition_code, str(INSTALL), str(transition)],
            env=self.environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        second_stdout, second_stderr = second.communicate(timeout=5)
        first_stdout, first_stderr = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 0, first_stderr)
        self.assertEqual(second.returncode, 0, second_stderr)
        self.assertIn("locked", second_stdout)
        self.assertGreaterEqual(time.monotonic() - started, 0.35)

    def _test_launch_admission_fails_fast_during_installer_operation(self) -> None:
        self.install()
        self.codex_home.mkdir(mode=0o700)
        project = self.root / "project"
        project.mkdir()
        project = project.resolve()
        spec = importlib.util.spec_from_file_location(
            "uninstaller_launch_admission", UNINSTALL
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        uninstaller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(uninstaller)
        manager = self.config_dir / "codex_tmux.py"

        with uninstaller.operation_lock(self.config_dir):
            started = time.monotonic()
            result = subprocess.run(
                [
                    sys.executable,
                    str(manager),
                    "--config",
                    str(self.config_dir / "config.json"),
                    "start",
                    "blocked",
                    str(project),
                ],
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIn("installation change in progress", result.stderr)
        self.assertFalse(self._registry_path().exists())

    def _test_uninstall_waits_for_admitted_launch_before_session_stop(self) -> None:
        self.install()
        tmux_log = self.root / "tmux-after-admission.log"
        observed_tmux = self.root / "admission-observed-tmux"
        self.environment["CODEX_TMUX_TEST_LOG"] = str(tmux_log)
        self._write_executable(
            observed_tmux,
            "#!/bin/sh\n"
            'printf \'%s\\n\' "$*" >> "$CODEX_TMUX_TEST_LOG"\n'
            'if [ "$1" = "-V" ]; then printf \'tmux 3.4\\n\'; exit 0; fi\n'
            'if [ "$1" = show-environment ]; then exit 1; fi\n'
            'if [ "$1" = list-sessions ]; then\n'
            "  echo 'no server running on test socket' >&2\n"
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
        )
        config_path = self.config_dir / "config.json"
        config = self.config()
        config["tmux_binary"] = str(observed_tmux.resolve())
        dependency_hashes = config["dependency_hashes"]
        assert isinstance(dependency_hashes, dict)
        dependency_hashes["tmux_binary"] = hashlib.sha256(
            observed_tmux.read_bytes()
        ).hexdigest()
        config_path.write_text(json.dumps(config), encoding="utf-8")
        before = self._owned_snapshot()
        manager_path = self.config_dir / "codex_tmux.py"
        spec = importlib.util.spec_from_file_location(
            "runtime_launch_admission", manager_path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        runtime = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: runtime}):
            spec.loader.exec_module(runtime)

        with runtime.launch_admission(self.config_dir):
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(UNINSTALL),
                    "--codex-home",
                    str(self.codex_home),
                    "--shell-rc",
                    str(self.rc_path),
                    "--bin-dir",
                    str(self.bin_dir),
                    "--config-dir",
                    str(self.config_dir),
                    "--stop-sessions",
                ],
                env=self.environment,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            time.sleep(0.35)
            self.assertIsNone(process.poll())
            self.assertFalse(tmux_log.exists())
            self.assertEqual(self._owned_snapshot(), before)

        stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stderr or stdout)
        self.assertTrue(tmux_log.is_file())


class InstallerTests(InstallerTestMixin, unittest.TestCase):
    """Install and uninstall behavior that does not need a tmux server."""

    test_dry_run_writes_nothing = InstallerTestMixin._test_dry_run_writes_nothing
    test_default_install_leaves_official_codex_and_rc_unchanged = (
        InstallerTestMixin._test_default_install_leaves_official_codex_and_rc_unchanged
    )
    test_direct_native_codex_is_pinned_and_launcher_clears_wrapper_markers = InstallerTestMixin._test_direct_native_codex_is_pinned_and_launcher_clears_wrapper_markers
    test_native_descriptor_validation_rejects_malformed_or_wrong_binaries = InstallerTestMixin._test_native_descriptor_validation_rejects_malformed_or_wrong_binaries
    test_elf_program_headers_require_file_backed_executable_entry = InstallerTestMixin._test_elf_program_headers_require_file_backed_executable_entry
    test_macho_load_commands_and_sparse_fat_slice_are_validated = (
        InstallerTestMixin._test_macho_load_commands_and_sparse_fat_slice_are_validated
    )
    test_official_npm_wrapper_resolves_and_pins_native_runtime = (
        InstallerTestMixin._test_official_npm_wrapper_resolves_and_pins_native_runtime
    )
    test_official_npm_bundled_runtime_resolves_without_node_execution = InstallerTestMixin._test_official_npm_bundled_runtime_resolves_without_node_execution
    test_npm_package_root_selects_one_canonical_manager_marker = (
        InstallerTestMixin._test_npm_package_root_selects_one_canonical_manager_marker
    )
    test_unrecognized_or_ambiguous_codex_runtime_refuses_before_writes = InstallerTestMixin._test_unrecognized_or_ambiguous_codex_runtime_refuses_before_writes
    test_custom_config_path_permissions_and_pinned_launcher = (
        InstallerTestMixin._test_custom_config_path_permissions_and_pinned_launcher
    )
    test_installed_shim_ignores_pythonpath_sitecustomize = (
        InstallerTestMixin._test_installed_shim_ignores_pythonpath_sitecustomize
    )
    test_legacy_v1_shim_recognition_remains_byte_exact = (
        InstallerTestMixin._test_legacy_v1_shim_recognition_remains_byte_exact
    )
    test_reinstall_preserves_manager_identity_and_settings = (
        InstallerTestMixin._test_reinstall_preserves_manager_identity_and_settings
    )
    test_multiple_accounts_remain_isolated_and_cannot_share_alias_rc = InstallerTestMixin._test_multiple_accounts_remain_isolated_and_cannot_share_alias_rc
    test_alias_is_idempotent_and_no_alias_removes_only_managed_block = InstallerTestMixin._test_alias_is_idempotent_and_no_alias_removes_only_managed_block
    test_managed_alias_block_operations_preserve_exact_shell_bytes = InstallerTestMixin._test_managed_alias_block_operations_preserve_exact_shell_bytes
    test_tmux_version_requirement_accepts_suffixed_modern_versions = InstallerTestMixin._test_tmux_version_requirement_accepts_suffixed_modern_versions
    test_unsafe_dependency_executables_fail_before_execution = (
        InstallerTestMixin._test_unsafe_dependency_executables_fail_before_execution
    )
    test_installer_and_uninstaller_escape_terminal_control_values = InstallerTestMixin._test_installer_and_uninstaller_escape_terminal_control_values
    test_fresh_alias_refuses_unowned_backup_before_mutation = (
        InstallerTestMixin._test_fresh_alias_refuses_unowned_backup_before_mutation
    )
    test_rc_lifecycle_preserves_crlf_and_missing_trailing_newline = InstallerTestMixin._test_rc_lifecycle_preserves_crlf_and_missing_trailing_newline
    test_absent_and_empty_rc_lifecycles_remain_distinct = (
        InstallerTestMixin._test_absent_and_empty_rc_lifecycles_remain_distinct
    )
    test_no_alias_rejects_non_file_rc_before_mutation = (
        InstallerTestMixin._test_no_alias_rejects_non_file_rc_before_mutation
    )
    test_alias_disabled_older_v2_uninstall_ignores_directory_rc = (
        InstallerTestMixin._test_alias_disabled_older_v2_uninstall_ignores_directory_rc
    )
    test_rejects_overlapping_managed_paths_before_mutation = (
        InstallerTestMixin._test_rejects_overlapping_managed_paths_before_mutation
    )
    test_overlapping_v2_and_legacy_manifests_fail_closed = (
        InstallerTestMixin._test_overlapping_v2_and_legacy_manifests_fail_closed
    )
    test_refuses_unrecognized_targets_aliases_and_symlinks = (
        InstallerTestMixin._test_refuses_unrecognized_targets_aliases_and_symlinks
    )
    test_refuses_shell_rc_symlink_and_codex_cli_self_loop = (
        InstallerTestMixin._test_refuses_shell_rc_symlink_and_codex_cli_self_loop
    )
    test_xdg_default_and_existing_codex_home_are_preserved = (
        InstallerTestMixin._test_xdg_default_and_existing_codex_home_are_preserved
    )
    test_failed_requested_session_stop_aborts_uninstall = (
        InstallerTestMixin._test_failed_requested_session_stop_aborts_uninstall
    )
    test_uninstall_refuses_modified_expected_artifacts_before_mutation = InstallerTestMixin._test_uninstall_refuses_modified_expected_artifacts_before_mutation
    test_deprecated_uninstall_cleanup_flags_remain_compatible = (
        InstallerTestMixin._test_deprecated_uninstall_cleanup_flags_remain_compatible
    )
    test_default_uninstall_removes_config_and_allows_clean_reinstall = InstallerTestMixin._test_default_uninstall_removes_config_and_allows_clean_reinstall
    test_uninstall_registry_dry_run_and_default_cleanup_are_exact = InstallerTestMixin._test_uninstall_registry_dry_run_and_default_cleanup_are_exact
    test_uninstall_registry_tampering_fails_closed_before_mutation = InstallerTestMixin._test_uninstall_registry_tampering_fails_closed_before_mutation
    test_uninstall_rejects_registry_directory_symlink = (
        InstallerTestMixin._test_uninstall_rejects_registry_directory_symlink
    )
    test_uninstall_waits_for_registry_lock_before_any_deletion = (
        InstallerTestMixin._test_uninstall_waits_for_registry_lock_before_any_deletion
    )
    test_uninstall_active_launch_gate_aborts_without_deadlock = (
        InstallerTestMixin._test_uninstall_active_launch_gate_aborts_without_deadlock
    )
    test_stop_preflight_is_read_only_and_final_registry_pass_is_fresh = InstallerTestMixin._test_stop_preflight_is_read_only_and_final_registry_pass_is_fresh
    test_registry_cleanup_accepts_default_macos_tmpdir_var_alias = (
        InstallerTestMixin._test_registry_cleanup_accepts_default_macos_tmpdir_var_alias
    )
    test_registry_removal_failure_restores_registry_and_artifacts = InstallerTestMixin._test_registry_removal_failure_restores_registry_and_artifacts
    test_refuses_parent_symlinks_for_install_and_uninstall = (
        InstallerTestMixin._test_refuses_parent_symlinks_for_install_and_uninstall
    )
    test_refuses_replaceable_destination_directory = (
        InstallerTestMixin._test_refuses_replaceable_destination_directory
    )
    test_uninstall_uses_configured_paths_and_scoped_markers = (
        InstallerTestMixin._test_uninstall_uses_configured_paths_and_scoped_markers
    )
    test_v1_nonrelease_image_is_not_trusted_for_migration = (
        InstallerTestMixin._test_v1_nonrelease_image_is_not_trusted_for_migration
    )
    test_v1_default_launcher_shape_is_not_enough_without_release_digest = InstallerTestMixin._test_v1_default_launcher_shape_is_not_enough_without_release_digest
    test_v1_tampered_manager_refuses_before_mutation_even_with_force = InstallerTestMixin._test_v1_tampered_manager_refuses_before_mutation_even_with_force
    test_v2_manifest_tampering_refuses_before_update_writes = (
        InstallerTestMixin._test_v2_manifest_tampering_refuses_before_update_writes
    )
    test_config_scope_change_while_locking_fails_before_mutation = (
        InstallerTestMixin._test_config_scope_change_while_locking_fails_before_mutation
    )
    test_session_prefix_scope_is_immutable_for_v2_install = (
        InstallerTestMixin._test_session_prefix_scope_is_immutable_for_v2_install
    )
    test_casefolded_path_aliases_fail_before_mutation = (
        InstallerTestMixin._test_casefolded_path_aliases_fail_before_mutation
    )
    test_case_alias_cannot_pin_managed_shim_as_codex = (
        InstallerTestMixin._test_case_alias_cannot_pin_managed_shim_as_codex
    )
    test_self_located_skill_is_not_claimed_or_removed = (
        InstallerTestMixin._test_self_located_skill_is_not_claimed_or_removed
    )
    test_skill_source_symlinks_are_refused_before_mutation = (
        InstallerTestMixin._test_skill_source_symlinks_are_refused_before_mutation
    )
    test_skill_source_race_never_dereferences_a_new_symlink = (
        InstallerTestMixin._test_skill_source_race_never_dereferences_a_new_symlink
    )
    test_skill_source_hash_race_fails_before_any_mutation = (
        InstallerTestMixin._test_skill_source_hash_race_fails_before_any_mutation
    )
    test_renamed_skill_source_fails_before_install = (
        InstallerTestMixin._test_renamed_skill_source_fails_before_install
    )
    test_atomic_create_and_rollback_preserve_race_winner = (
        InstallerTestMixin._test_atomic_create_and_rollback_preserve_race_winner
    )
    test_concurrent_rc_edits_are_never_overwritten = (
        InstallerTestMixin._test_concurrent_rc_edits_are_never_overwritten
    )
    test_v01_synthetic_backup_provenance = (
        InstallerTestMixin._test_v01_synthetic_backup_provenance
    )
    test_identity_change_refuses_even_with_force = (
        InstallerTestMixin._test_identity_change_refuses_even_with_force
    )
    test_v2_paths_are_immutable_and_omitted_values_reuse_config = (
        InstallerTestMixin._test_v2_paths_are_immutable_and_omitted_values_reuse_config
    )
    test_v1_uninstall_rejects_nonrelease_legacy_image_without_mutation = InstallerTestMixin._test_v1_uninstall_rejects_nonrelease_legacy_image_without_mutation
    test_late_skill_failure_preserves_destination_and_other_rollbacks = InstallerTestMixin._test_late_skill_failure_preserves_destination_and_other_rollbacks
    test_skill_copy_race_winner_is_preserved = (
        InstallerTestMixin._test_skill_copy_race_winner_is_preserved
    )
    test_skill_copy_replacement_before_open_is_preserved = (
        InstallerTestMixin._test_skill_copy_replacement_before_open_is_preserved
    )
    test_skill_copy_post_open_identical_replacement_is_preserved = (
        InstallerTestMixin._test_skill_copy_post_open_identical_replacement_is_preserved
    )
    test_skill_copy_post_open_special_file_is_preserved = (
        InstallerTestMixin._test_skill_copy_post_open_special_file_is_preserved
    )
    test_skill_copy_post_open_digest_error_is_preserved = (
        InstallerTestMixin._test_skill_copy_post_open_digest_error_is_preserved
    )
    test_skill_marker_collision_is_preserved = (
        InstallerTestMixin._test_skill_marker_collision_is_preserved
    )
    test_skill_marker_in_place_change_is_preserved = (
        InstallerTestMixin._test_skill_marker_in_place_change_is_preserved
    )
    test_tree_digest_rejects_in_place_file_change = (
        InstallerTestMixin._test_tree_digest_rejects_in_place_file_change
    )
    test_tree_digest_rejects_nested_directory_change = (
        InstallerTestMixin._test_tree_digest_rejects_nested_directory_change
    )
    test_skill_nested_directory_collision_is_preserved = (
        InstallerTestMixin._test_skill_nested_directory_collision_is_preserved
    )
    test_skill_nested_file_collision_is_preserved = (
        InstallerTestMixin._test_skill_nested_file_collision_is_preserved
    )
    test_rollback_failure_retains_recovery_backup = (
        InstallerTestMixin._test_rollback_failure_retains_recovery_backup
    )
    test_scoped_marker_does_not_match_another_manager_prefix = (
        InstallerTestMixin._test_scoped_marker_does_not_match_another_manager_prefix
    )
    test_v2_rejects_every_modified_owned_artifact_before_mutating = InstallerTestMixin._test_v2_rejects_every_modified_owned_artifact_before_mutating
    test_v2_update_refuses_modified_declared_backup_before_mutating = InstallerTestMixin._test_v2_update_refuses_modified_declared_backup_before_mutating
    test_uninstall_late_failure_restores_bytes_modes_and_rc_backup = InstallerTestMixin._test_uninstall_late_failure_restores_bytes_modes_and_rc_backup
    test_partial_skill_removal_failure_restores_the_complete_tree = InstallerTestMixin._test_partial_skill_removal_failure_restores_the_complete_tree
    test_legacy_manifest_constants_are_immutable_sha256_values = (
        InstallerTestMixin._test_legacy_manifest_constants_are_immutable_sha256_values
    )
    test_subprocess_locks_ignore_tmpdir_and_inverse_resource_order = InstallerTestMixin._test_subprocess_locks_ignore_tmpdir_and_inverse_resource_order
    test_launch_admission_fails_fast_during_installer_operation = (
        InstallerTestMixin._test_launch_admission_fails_fast_during_installer_operation
    )
    test_uninstall_waits_for_admitted_launch_before_session_stop = (
        InstallerTestMixin._test_uninstall_waits_for_admitted_launch_before_session_stop
    )


class InstallerStopSessionsTests(InstallerTestMixin, unittest.TestCase):
    """Verify uninstall delegates ownership filtering to the installed manager."""

    def setUp(self) -> None:
        super().setUp()
        if self.real_tmux is None:
            self.skipTest(
                "tmux is required for the isolated session-stop integration test"
            )
        self.socket_name = "ctm_installer_" + uuid.uuid4().hex[:16]
        self.tmux_config = self.root / "tmux.conf"
        self.tmux_config.write_text(
            "set-window-option -g remain-on-exit on\n", encoding="utf-8"
        )
        self.tmux_shim = self.root / "tmux-isolated"
        self._write_executable(
            self.tmux_shim,
            "#!/bin/sh\nexec '{}' -L '{}' -f '{}' \"$@\"\n".format(
                self.tmux, self.socket_name, self.tmux_config
            ),
        )
        project = self.root / "project"
        project.mkdir()
        self.project = project.resolve()
        self.codex_home.mkdir(mode=0o700)
        yes_binary = shutil.which("yes")
        if yes_binary is None:
            self.skipTest(
                "a native yes executable is required for the session-stop test"
            )
        shutil.copyfile(Path(yes_binary), self.fake_codex)
        self.fake_codex.chmod(0o700)
        spec = importlib.util.spec_from_file_location("yes_validation", INSTALL)
        if spec is None or spec.loader is None:
            self.skipTest("cannot load native validator")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        if not installer.is_native_executable(self.fake_codex, "yes executable"):
            self.skipTest("yes is not a supported native executable")

    def tearDown(self) -> None:
        if hasattr(self, "tmux_shim"):
            subprocess.run(
                [str(self.tmux_shim), "kill-server"],
                env=getattr(self, "environment", None),
                text=True,
                capture_output=True,
                check=False,
                timeout=8,
            )
        super().tearDown()

    def test_stop_sessions_leaves_foreign_prefix_session_running(self) -> None:
        result = self.run_install("--tmux-bin", str(self.tmux_shim))
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        config_path = self.config_dir / "config.json"
        manager = self.config_dir / "codex_tmux.py"
        managed = subprocess.run(
            [
                sys.executable,
                str(manager),
                "--config",
                str(config_path),
                "start",
                "owned",
                str(self.project),
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(managed.returncode, 0, managed.stderr or managed.stdout)
        for _ in range(40):
            owned_before = subprocess.run(
                [str(self.tmux_shim), "has-session", "-t", "codex-owned"],
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=8,
            )
            if owned_before.returncode == 0:
                break
            time.sleep(0.05)
        self.assertEqual(owned_before.returncode, 0, owned_before.stderr)
        foreign = subprocess.run(
            [
                str(self.tmux_shim),
                "new-session",
                "-d",
                "-s",
                "codex-foreign",
                "-c",
                str(self.project),
                "sleep",
                "600",
            ],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(foreign.returncode, 0, foreign.stderr)

        removed = self.run_uninstall("--stop-sessions")

        self.assertEqual(removed.returncode, 0, removed.stderr or removed.stdout)
        owned_status = subprocess.run(
            [str(self.tmux_shim), "has-session", "-t", "codex-owned"],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=8,
        )
        foreign_status = subprocess.run(
            [str(self.tmux_shim), "has-session", "-t", "codex-foreign"],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=8,
        )
        self.assertNotEqual(owned_status.returncode, 0)
        self.assertEqual(foreign_status.returncode, 0, foreign_status.stderr)


if __name__ == "__main__":
    unittest.main()
