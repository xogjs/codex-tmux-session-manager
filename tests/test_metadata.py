"""Validate public plugin and third-party integration metadata."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlparse


REPOSITORY = Path(__file__).resolve().parents[1]
PLUGIN_MANIFEST = REPOSITORY / ".codex-plugin" / "plugin.json"
MARKETPLACE = REPOSITORY / ".agents" / "plugins" / "marketplace.json"
INTEGRATION = REPOSITORY / "INTEGRATION.md"
SKILL = REPOSITORY / "skills" / "setup-codex-tmux-sessions"
SKILL_INTEGRATION = SKILL / "references" / "INTEGRATION.md"
INTEGRATION_ADAPTER = REPOSITORY / "integration_adapter.py"
SKILL_INTEGRATION_ADAPTER = SKILL / "references" / "integration_adapter.py"
SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


class PublicMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))
        self.marketplace = json.loads(MARKETPLACE.read_text(encoding="utf-8"))
        self.integration = INTEGRATION.read_text(encoding="utf-8")

    def test_plugin_manifest_is_the_pinned_skill_only_package(self) -> None:
        self.assertEqual(self.manifest["name"], "codex-tmux-session-manager")
        self.assertRegex(self.manifest["version"], SEMVER)
        self.assertEqual(self.manifest["version"], "0.2.0")
        self.assertEqual(self.manifest["skills"], "./skills/")
        self.assertEqual(self.manifest["license"], "MIT")
        self.assertNotIn("apps", self.manifest)
        self.assertNotIn("mcpServers", self.manifest)
        self.assertNotIn("hooks", self.manifest)

        allowed = {
            "name",
            "version",
            "description",
            "author",
            "homepage",
            "repository",
            "license",
            "keywords",
            "skills",
            "interface",
        }
        self.assertEqual(set(self.manifest), allowed)
        self.assertNotIn("email", self.manifest["author"])
        self.assertNotIn("privacyPolicyURL", self.manifest["interface"])
        self.assertNotIn("termsOfServiceURL", self.manifest["interface"])

        for url in (
            self.manifest["homepage"],
            self.manifest["repository"],
            self.manifest["author"]["url"],
            self.manifest["interface"]["websiteURL"],
        ):
            parsed = urlparse(url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "github.com")

    def test_plugin_package_has_no_implicitly_discovered_capabilities(self) -> None:
        prohibited = (
            REPOSITORY / "hooks",
            REPOSITORY / ".mcp.json",
            REPOSITORY / ".app.json",
        )
        for path in prohibited:
            with self.subTest(path=path.relative_to(REPOSITORY)):
                self.assertFalse(
                    path.exists(),
                    "skill-only plugin must not auto-discover hooks, MCP, or app code",
                )

    def test_marketplace_pins_the_immutable_release_tag(self) -> None:
        self.assertEqual(set(self.marketplace), {"name", "interface", "plugins"})
        self.assertEqual(self.marketplace["name"], self.manifest["name"])
        self.assertEqual(len(self.marketplace["plugins"]), 1)
        entry = self.marketplace["plugins"][0]
        self.assertEqual(entry["name"], self.manifest["name"])
        self.assertEqual(entry["source"]["source"], "url")
        self.assertEqual(
            entry["source"]["url"],
            "https://github.com/xogjs/codex-tmux-session-manager.git",
        )
        self.assertEqual(entry["source"]["ref"], f"v{self.manifest['version']}")
        self.assertEqual(
            entry["policy"],
            {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        )

    def test_integration_contract_covers_the_machine_safety_boundary(self) -> None:
        required_phrases = (
            "Integration contract version: **1.0**",
            "First published for: **v0.2.0**",
            "<vendor>-<skill>-<task>",
            "Machine JSON schema v1",
            "`list --json-v1`",
            "`--status NAME --json-v1`",
            "preserves `status` as a valid shorthand session name",
            "Legacy `list --json` array",
            "`managed`",
            "`absent`",
            "`occupied`",
            "never returns that session's path",
            "incomplete or unverified creation",
            "Never automatically adopt, kill, or retry",
            "exit `0`",
            "exit `1`",
            "exit `130`",
            "Stderr is untrusted, human-facing text",
            "same-name",
            "unknown outcome",
            "absolute, canonical path to a regular executable",
            "reviewed workspace-root allowlist",
            "must not equal `namespace.session_prefix`",
            "Every `NAME` in this process interface is a logical name",
            "Explicit name commands",
            "Only the legacy shorthand form `codex-tmux NAME [DIR]`",
            "must not rely on that shorthand normalization",
            "Callers sharing a launcher",
            "short stable digest",
            "fixed allowlist",
            "(`-C` / `--cd`)",
            "Never automate `stop-all`",
            "Never automate installer `--force`",
            "Keep raw output local",
            "account-specific launcher",
            "PATH order is not an account selector",
            "Every launch-capable runtime path holds a nonblocking shared launch-admission lock",
            "Third-party callers must use the installed process interface",
            "release that lock before the snapshot-conditional tmux kill",
            "Runtime stale-gate cleanup preserves state `1` even when it is unlocked",
            "aborts without mutation if any gate is locked before session shutdown",
            "removes any unlocked gate whose state is valid `0`, `1`, or `2`",
            "Re-pin dependencies after upgrades",
            "Python **3.11 or later**",
            "tmux **3.1c or later**",
            "Codex CLI support for `-C` and `resume` is an installation assumption",
            "human diagnostic, not an automation capability probe",
            "supplied `DIR` itself must be an absolute canonical existing directory",
            "reject a relative path, `~` form, symlink, or a path containing `/./`",
            "Legacy shorthand `codex-tmux NAME [DIR]`",
            "it is not an automation interface",
            "approve the workspace and the complete Codex-argument profile before",
            "Same-path idempotence cannot verify argv",
            "digest should cover the approved arguments",
            "`integration_adapter.py` is an optional, stdlib-only **mutation-capable** reference",
            "`LocalStartAdapter.start` can create a detached Codex session",
            'MANAGER_SKILL_DIR="/absolute/path/to/setup-codex-tmux-sessions"',
            'CALLER_SCRIPTS_DIR="/absolute/path/to/your-skill/scripts"',
            'manager_fd, "LICENSE", "license"',
            "os.O_WRONLY | os.O_CREAT | os.O_EXCL",
            "refusing to replace {kind}",
            "dangling symlink",
            "rolls back only same-invocation files",
            "Obtain explicit approval to remove or replace each exact destination",
            "version -> namespace -> pre-status -> start -> post-status",
            "records SHA-256 pins for the running Python interpreter, `tmux`, the resolved native Codex runtime, and the installed launcher",
            "detects dependency drift or replacement",
            "Python interpreter is part of the TCB before its own self-check can run",
            "cooperative TOCTOU reduction",
            "private, non-group-writable prefixes",
            "extended ACL",
            "python3 -I -",
            "spec_from_file_location",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.integration)

    def test_release_docs_and_bundled_license_track_plugin_version(self) -> None:
        release = f"v{self.manifest['version']}"
        readme = (REPOSITORY / "README.md").read_text(encoding="utf-8")
        changelog = (REPOSITORY / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"--ref {release}", readme)
        self.assertIn(f"gh release verify {release}", readme)
        self.assertIn("git clone --branch vNEXT --depth 1", readme)
        self.assertIn("gh release verify vNEXT", readme)
        self.assertIn(
            "codex plugin marketplace remove codex-tmux-session-manager",
            readme,
        )
        self.assertIn(
            "codex plugin marketplace add xogjs/codex-tmux-session-manager --ref vNEXT",
            readme,
        )
        self.assertIn(f"## [{self.manifest['version']}]", changelog)
        self.assertEqual(changelog.count(f"## [{self.manifest['version']}]"), 1)
        self.assertNotIn("## [0.1.1]", changelog)
        self.assertEqual(
            (SKILL / "LICENSE").read_bytes(),
            (REPOSITORY / "LICENSE").read_bytes(),
        )

    def test_standalone_skill_bundles_the_exact_integration_contract(self) -> None:
        root_contract = INTEGRATION.read_bytes()
        self.assertEqual(SKILL_INTEGRATION.read_bytes(), root_contract)
        skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("`references/INTEGRATION.md`", skill_text)
        self.assertNotIn("`../../INTEGRATION.md`", skill_text)

        release = f"v{self.manifest['version']}"
        expected_readme = (
            "https://github.com/xogjs/codex-tmux-session-manager/blob/"
            f"{release}/README.md#codex-plugin"
        )
        self.assertIn(expected_readme, self.integration)
        self.assertNotIn("](README.md", self.integration)
        self.assertNotIn("$SKILL_DIR", self.integration)
        self.assertNotIn("$MANAGER_SKILL/references", self.integration)
        self.assertNotIn("your_skill.vendor", self.integration)

    def test_python_startup_isolation_is_documented(self) -> None:
        install_sh = (REPOSITORY / "install.sh").read_text(encoding="utf-8")
        self.assertIn("exec python3 -I ", install_sh)

        for document in (
            REPOSITORY / "README.md",
            SKILL / "SKILL.md",
            INTEGRATION,
            SKILL_INTEGRATION,
            REPOSITORY / "MIGRATION.md",
            REPOSITORY / "CHANGELOG.md",
            REPOSITORY / "SECURITY.md",
        ):
            with self.subTest(document=document.name):
                self.assertIn("`-I`", document.read_text(encoding="utf-8"))

    def test_vendoring_contract_uses_no_clobber_exclusive_create(self) -> None:
        self.assertNotIn('cp "$MANAGER_SKILL_DIR', self.integration)
        self.assertIn("os.O_CREAT | os.O_EXCL", self.integration)
        self.assertIn("os.O_NOFOLLOW", self.integration)
        self.assertIn("dir_fd=caller_fd", self.integration)
        self.assertIn("open_trusted_directory", self.integration)
        self.assertIn("os.fchmod(descriptor, 0o644)", self.integration)
        self.assertIn("os.fsync(descriptor)", self.integration)
        self.assertIn(
            "os.stat(destination, dir_fd=caller_fd, follow_symlinks=False)",
            self.integration,
        )
        self.assertIn("never automate replacement", self.integration)

    def _vendoring_snippet(self) -> str:
        match = re.search(
            r'python3 -I - "\$MANAGER_SKILL_DIR" "\$CALLER_SCRIPTS_DIR" <<\'PY\'\n'
            r"(?P<snippet>.*?)\nPY",
            self.integration,
            re.DOTALL,
        )
        self.assertIsNotNone(
            match, "integration contract must embed the vendoring code"
        )
        assert match is not None
        return match.group("snippet")

    def _vendoring_layout(
        self,
    ) -> tuple[tempfile.TemporaryDirectory[str], Path, Path, bytes, bytes]:
        temporary_directory = tempfile.TemporaryDirectory(
            prefix="codex-tmux-vendoring-contract-"
        )
        root = Path(temporary_directory.name).resolve()
        manager = root / "manager-skill"
        references = manager / "references"
        references.mkdir(parents=True)
        adapter = INTEGRATION_ADAPTER.read_bytes()
        license_text = (SKILL / "LICENSE").read_bytes()
        (references / "integration_adapter.py").write_bytes(adapter)
        (manager / "LICENSE").write_bytes(license_text)
        caller = root / "caller-scripts"
        caller.mkdir()
        return temporary_directory, manager, caller, adapter, license_text

    def _run_vendoring_snippet(
        self, snippet: str, manager: Path, caller: Path
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-c", snippet, str(manager), str(caller)],
            check=False,
            text=True,
            capture_output=True,
        )

    def test_vendoring_snippet_creates_and_refuses_to_replace_files(self) -> None:
        temporary_directory, manager, caller, adapter, license_text = (
            self._vendoring_layout()
        )
        self.addCleanup(temporary_directory.cleanup)
        snippet = self._vendoring_snippet()
        adapter_destination = caller / "codex_tmux_integration_adapter.py"
        license_destination = caller / "LICENSE.codex-tmux-session-manager"

        first = self._run_vendoring_snippet(snippet, manager, caller)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(adapter_destination.read_bytes(), adapter)
        self.assertEqual(license_destination.read_bytes(), license_text)
        self.assertEqual(stat.S_IMODE(adapter_destination.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(license_destination.stat().st_mode), 0o644)

        second = self._run_vendoring_snippet(snippet, manager, caller)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn(
            f"source codex_tmux_integration_adapter.py sha256={__import__('hashlib').sha256(adapter).hexdigest()}",
            second.stdout,
        )
        self.assertIn(
            f"source LICENSE.codex-tmux-session-manager sha256={__import__('hashlib').sha256(license_text).hexdigest()}",
            second.stdout,
        )
        self.assertEqual(adapter_destination.read_bytes(), adapter)
        self.assertEqual(license_destination.read_bytes(), license_text)

    def test_vendoring_snippet_refuses_existing_and_dangling_destinations(self) -> None:
        snippet = self._vendoring_snippet()
        for destination_kind in ("regular", "dangling-symlink"):
            with self.subTest(destination_kind=destination_kind):
                temporary_directory, manager, caller, _, _ = self._vendoring_layout()
                self.addCleanup(temporary_directory.cleanup)
                adapter_destination = caller / "codex_tmux_integration_adapter.py"
                license_destination = caller / "LICENSE.codex-tmux-session-manager"
                if destination_kind == "regular":
                    adapter_destination.write_bytes(b"do not replace")
                    expected = adapter_destination.read_bytes()
                else:
                    referent = caller / "missing-referent"
                    adapter_destination.symlink_to(referent)
                    expected = None

                result = self._run_vendoring_snippet(snippet, manager, caller)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(license_destination.exists())
                if expected is None:
                    self.assertTrue(adapter_destination.is_symlink())
                    self.assertFalse(referent.exists())
                else:
                    self.assertEqual(adapter_destination.read_bytes(), expected)

    def test_vendoring_snippet_rolls_back_first_file_on_second_create_failure(
        self,
    ) -> None:
        temporary_directory, manager, caller, _, _ = self._vendoring_layout()
        self.addCleanup(temporary_directory.cleanup)
        snippet = self._vendoring_snippet()
        injected_failure = """
_original_open = os.open
def _fail_second_destination(path, flags, mode=0o777, *, dir_fd=None):
    if Path(path).name == "LICENSE.codex-tmux-session-manager" and flags & os.O_CREAT:
        raise FileExistsError("injected second-destination failure")
    if flags & os.O_CREAT:
        return _original_open(path, flags, mode, dir_fd=dir_fd)
    return _original_open(path, flags, dir_fd=dir_fd)
os.open = _fail_second_destination
"""
        snippet = snippet.replace(
            'manager = canonical_existing_dir(sys.argv[1], label="MANAGER_SKILL_DIR")',
            injected_failure
            + 'manager = canonical_existing_dir(sys.argv[1], label="MANAGER_SKILL_DIR")',
            1,
        )

        result = self._run_vendoring_snippet(snippet, manager, caller)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("injected second-destination failure", result.stderr)
        self.assertFalse((caller / "codex_tmux_integration_adapter.py").exists())
        self.assertFalse((caller / "LICENSE.codex-tmux-session-manager").exists())

    def test_vendoring_snippet_rejects_an_unsafe_ancestor(self) -> None:
        temporary_directory, manager, caller, _, _ = self._vendoring_layout()
        self.addCleanup(temporary_directory.cleanup)
        unsafe = manager.parent / "unsafe"
        unsafe.mkdir()
        unsafe.chmod(0o777)
        unsafe_manager = unsafe / "manager-skill"
        manager.rename(unsafe_manager)

        result = self._run_vendoring_snippet(
            self._vendoring_snippet(), unsafe_manager, caller
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((caller / "codex_tmux_integration_adapter.py").exists())

    def test_vendoring_snippet_keeps_using_validated_parent_after_path_swap(
        self,
    ) -> None:
        temporary_directory, manager, caller, adapter, license_text = (
            self._vendoring_layout()
        )
        self.addCleanup(temporary_directory.cleanup)
        snippet = self._vendoring_snippet()
        swap = """
swapped_caller = caller_scripts.with_name("caller-scripts-original")
attacker_directory = caller_scripts.with_name("attacker-directory")
attacker_directory.mkdir()
caller_scripts.rename(swapped_caller)
caller_scripts.symlink_to(attacker_directory, target_is_directory=True)
"""
        snippet = snippet.replace(
            'caller_fd = open_trusted_directory(caller_scripts, label="CALLER_SCRIPTS_DIR")',
            'caller_fd = open_trusted_directory(caller_scripts, label="CALLER_SCRIPTS_DIR")\n'
            + swap,
            1,
        )

        result = self._run_vendoring_snippet(snippet, manager, caller)

        original = caller.with_name("caller-scripts-original")
        attacker = caller.with_name("attacker-directory")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (original / "codex_tmux_integration_adapter.py").read_bytes(), adapter
        )
        self.assertEqual(
            (original / "LICENSE.codex-tmux-session-manager").read_bytes(), license_text
        )
        self.assertFalse((attacker / "codex_tmux_integration_adapter.py").exists())
        self.assertFalse((attacker / "LICENSE.codex-tmux-session-manager").exists())

    def test_vendoring_snippet_keeps_using_validated_source_after_path_swap(
        self,
    ) -> None:
        temporary_directory, manager, caller, adapter, _ = self._vendoring_layout()
        self.addCleanup(temporary_directory.cleanup)
        snippet = self._vendoring_snippet()
        swap = """
    source_references = manager / "references"
    original_references = manager / "references-original"
    attacker_references = manager / "attacker-references"
    attacker_references.mkdir()
    (attacker_references / "integration_adapter.py").write_bytes(b"attacker")
    source_references.rename(original_references)
    source_references.symlink_to(attacker_references, target_is_directory=True)
"""
        snippet = snippet.replace(
            "references_fd = open_trusted_child_directory(\n"
            '        manager_fd, "references", manager / "references", "manager references"\n'
            "    )",
            "references_fd = open_trusted_child_directory(\n"
            '        manager_fd, "references", manager / "references", "manager references"\n'
            "    )\n" + swap,
            1,
        )

        result = self._run_vendoring_snippet(snippet, manager, caller)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (caller / "codex_tmux_integration_adapter.py").read_bytes(), adapter
        )

    def test_vendoring_and_explicit_adjacent_import_ignore_hostile_pythonpath(
        self,
    ) -> None:
        temporary_directory, manager, caller, _, _ = self._vendoring_layout()
        self.addCleanup(temporary_directory.cleanup)
        hostile = Path(temporary_directory.name) / "hostile"
        hostile.mkdir()
        (hostile / "sitecustomize.py").write_text(
            "raise RuntimeError('hostile sitecustomize imported')\n", encoding="utf-8"
        )
        (hostile / "codex_tmux_integration_adapter.py").write_text(
            "raise RuntimeError('hostile adapter imported')\n", encoding="utf-8"
        )
        environment = {**os.environ, "PYTHONPATH": str(hostile)}

        vendored = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                self._vendoring_snippet(),
                str(manager),
                str(caller),
            ],
            check=False,
            text=True,
            capture_output=True,
            env=environment,
        )
        self.assertEqual(vendored.returncode, 0, vendored.stderr)

        caller_script = caller / "caller.py"
        caller_script.write_text(
            "import importlib.util\n"
            "from pathlib import Path\n"
            "import sys\n"
            "adapter_path = Path(__file__).resolve().with_name('codex_tmux_integration_adapter.py')\n"
            "adapter_spec = importlib.util.spec_from_file_location('codex_tmux_integration_adapter', adapter_path)\n"
            "if adapter_spec is None or adapter_spec.loader is None:\n"
            "    raise RuntimeError('unable to load the adjacent integration adapter')\n"
            "adapter_module = importlib.util.module_from_spec(adapter_spec)\n"
            "sys.modules[adapter_spec.name] = adapter_module\n"
            "adapter_spec.loader.exec_module(adapter_module)\n"
            "print(adapter_module.__file__)\n",
            encoding="utf-8",
        )
        imported = subprocess.run(
            [sys.executable, "-I", str(caller_script)],
            check=False,
            text=True,
            capture_output=True,
            env=environment,
        )
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(
            Path(imported.stdout.strip()).resolve(),
            (caller / "codex_tmux_integration_adapter.py").resolve(),
        )

    def test_standalone_skill_bundles_the_exact_optional_adapter(self) -> None:
        self.assertEqual(
            SKILL_INTEGRATION_ADAPTER.read_bytes(), INTEGRATION_ADAPTER.read_bytes()
        )
        adapter = INTEGRATION_ADAPTER.read_text(encoding="utf-8")
        self.assertIn(
            "version, namespace, targeted pre-status, start",
            adapter,
        )
        self.assertIn("and targeted post-status", adapter)

    def test_security_policy_tracks_the_supported_release_line(self) -> None:
        security = (REPOSITORY / "SECURITY.md").read_text(encoding="utf-8")
        self.assertIn("latest 0.2.x release", security)
        self.assertNotIn("latest 0.1.x release", security)


if __name__ == "__main__":
    unittest.main()
