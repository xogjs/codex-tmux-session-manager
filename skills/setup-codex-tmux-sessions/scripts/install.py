#!/usr/bin/env python3
"""Install the Codex tmux session manager without modifying Codex itself."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
    cast,
)


TOOL = "codex-tmux-session-manager"
SKILL_NAME = "setup-codex-tmux-sessions"
MANAGER_MARKER = "# codex-tmux-session-manager: managed-manager"
SHIM_MARKER = "# codex-tmux-session-manager: managed-shim"
LAUNCHER_MARKER = "# codex-tmux-session-manager: managed-launcher"
LEGACY_BLOCK_START = "# >>> codex-tmux-session-manager >>>"
LEGACY_BLOCK_END = "# <<< codex-tmux-session-manager <<<"
SHELL_RC_BLOCK_FORMAT = "prefixed-separator-v1"
# Immutable pre-release migration manifests. The superseded source itself is
# deliberately not retained in release history.
LEGACY_MANAGER_PAYLOAD_SHA256 = (
    "b6da905a8aa1eca833fe4942840618a3f026775d81b3201f9f6f92cfb33d5fc7"
)
LEGACY_SKILL_TREE_SHA256 = (
    "6f7d5c9b5f940efc813b79a694df321f995e64b4766c906f01cace8cbc477ee3"
)
SUPPORTED_HOMEBREW_PREFIXES = (
    Path("/opt/homebrew"),
    Path("/usr/local"),
    Path("/home/linuxbrew/.linuxbrew"),
)
MINIMUM_PYTHON = (3, 11)
DEPENDENCY_HASH_KEYS = {
    "python_binary",
    "tmux_binary",
    "codex_binary",
    "codex_launcher",
}


def default_shell_rc() -> Path:
    shell = Path(os.environ.get("SHELL", "")).name
    return Path.home() / (
        ".zshrc" if shell == "zsh" else ".bashrc" if shell == "bash" else ".profile"
    )


def require_supported_python() -> None:
    if sys.version_info < MINIMUM_PYTHON:
        fail("Python >= 3.11 is required")


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        candidate = Path(xdg).expanduser()
        if not candidate.is_absolute():
            fail("XDG_CONFIG_HOME must be an absolute path")
        return candidate / "codex-tmux"
    return Path.home() / ".config" / "codex-tmux"


class TerminalSafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "{}: error: {}\n".format(self.prog, terminal_safe(message)))


def parser() -> argparse.ArgumentParser:
    p = TerminalSafeArgumentParser(
        prog="install.py", description="Install the Codex tmux session manager."
    )
    p.add_argument("--codex-bin", help="Path to the unwrapped Codex executable.")
    p.add_argument("--tmux-bin", help="Path to tmux (defaults to PATH lookup).")
    p.add_argument(
        "--codex-home",
        type=Path,
        help="Codex home to pin for managed sessions and the optional raw launcher.",
    )
    p.add_argument(
        "--default-dir", type=Path, help="Default working directory for new sessions."
    )
    p.add_argument(
        "--session-prefix",
        help="Prefix for tmux session names (new installs default to codex).",
    )
    p.add_argument("--shell-rc", type=Path, help="Shell startup file to update.")
    p.add_argument("--bin-dir", type=Path, help="Directory for the managed launchers.")
    p.add_argument(
        "--config-dir",
        type=Path,
        help="Config directory (defaults to XDG_CONFIG_HOME/codex-tmux).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned changes without writing them.",
    )
    aliases = p.add_mutually_exclusive_group()
    aliases.add_argument(
        "--alias-codex",
        dest="alias_codex",
        action="store_true",
        default=None,
        help="Alias codex to codex-tmux and add codex-cli launcher.",
    )
    aliases.add_argument(
        "--no-alias-codex",
        dest="alias_codex",
        action="store_false",
        help="Remove this tool's previously installed codex alias.",
    )
    p.add_argument(
        "--force-alias",
        action="store_true",
        help="Allow an existing non-managed codex alias/function.",
    )
    p.add_argument(
        "--install-skill",
        action="store_true",
        help="Copy this skill into CODEX_HOME/skills.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Replace unrecognized installer target files.",
    )
    return p


def terminal_safe(value: object) -> str:
    """Render untrusted paths and process text without terminal control bytes."""
    rendered: List[str] = []
    for character in str(value):
        codepoint = ord(character)
        if character == "\n":
            rendered.append(r"\n")
        elif character == "\r":
            rendered.append(r"\r")
        elif character == "\t":
            rendered.append(r"\t")
        elif codepoint < 32 or 127 <= codepoint < 160:
            rendered.append("\\x{:02x}".format(codepoint))
        elif unicodedata.category(character) in {"Cc", "Cf", "Cs"}:
            rendered.append("\\u{:04x}".format(codepoint))
        else:
            rendered.append(character)
    return "".join(rendered)


def fail(message: str) -> NoReturn:
    raise RuntimeError(terminal_safe(message))


def lexical_path(value: Path, label: str) -> Path:
    expanded = value.expanduser()
    if not expanded.is_absolute():
        fail("{} must be an absolute path".format(label))
    # abspath normalizes '.' and '..' but deliberately does not resolve symlinks.
    normalized = Path(os.path.abspath(str(expanded)))
    # macOS exposes its system temporary hierarchy through /var -> /private/var.
    # Canonicalize only this immutable platform prefix; all user-controlled
    # destination components are still checked with lstat below.
    if normalized == Path("/var") or Path("/var") in normalized.parents:
        if os.path.islink("/var") and os.path.realpath("/var") == "/private/var":
            normalized = Path("/private") / normalized.relative_to("/")
    return normalized


def _components(path: Path) -> Iterator[Path]:
    current = Path(path.anchor)
    yield current
    for part in path.parts[1:]:
        current = current / part
        yield current


def _safe_metadata(path: Path, label: str, require_directory: bool) -> None:
    try:
        metadata = os.lstat(str(path))
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode):
        fail("refusing symlink in {} path: {}".format(label, path))
    if require_directory and not stat.S_ISDIR(metadata.st_mode):
        fail("{} path component is not a directory: {}".format(label, path))
    if metadata.st_uid not in (os.getuid(), 0):
        fail("refusing {} owned by another account: {}".format(label, path))
    writable_by_others = metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    # A root-owned sticky directory such as /tmp cannot be used by another
    # account to replace this account's entries.  Other writable directories can.
    if writable_by_others and not (
        metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
    ):
        fail("refusing {} writable by another account: {}".format(label, path))


def validate_path(path: Path, label: str, leaf_may_be_missing: bool = True) -> None:
    """Reject symlinked or locally replaceable existing components, without resolving."""
    missing_seen = False
    components = list(_components(path))
    for index, component in enumerate(components):
        if missing_seen:
            continue
        try:
            os.lstat(str(component))
        except FileNotFoundError:
            missing_seen = True
            if index == len(components) - 1 and not leaf_may_be_missing:
                fail("{} does not exist: {}".format(label, path))
            continue
        _safe_metadata(component, label, index < len(components) - 1)


def ensure_directory(path: Path, label: str, mode: int = 0o700) -> None:
    validate_path(path, label)
    if not path.exists():
        path.mkdir(parents=True, mode=mode, exist_ok=False)
    validate_path(path, label, leaf_may_be_missing=False)
    metadata = os.lstat(str(path))
    if not stat.S_ISDIR(metadata.st_mode):
        fail("{} is not a directory: {}".format(label, path))


def _normalized_parts(path: Path) -> Tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def safety_path_parts(path: Path) -> Tuple[str, ...]:
    """Canonicalize existing aliases and conservatively fold future components."""
    current = path
    suffix: List[str] = []
    while not current.exists():
        suffix.append(current.name)
        if current == current.parent:
            break
        current = current.parent
    canonical = Path(os.path.realpath(str(current)))
    return _normalized_parts(canonical) + tuple(
        unicodedata.normalize("NFC", part).casefold() for part in reversed(suffix)
    )


def paths_same(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists() and os.path.samefile(left, right):
            return True
    except OSError:
        pass
    return safety_path_parts(left) == safety_path_parts(right)


def paths_overlap(left: Path, right: Path) -> bool:
    left_parts = safety_path_parts(left)
    right_parts = safety_path_parts(right)
    if left_parts == right_parts:
        return True
    if (
        len(left_parts) < len(right_parts)
        and right_parts[: len(left_parts)] == left_parts
    ):
        return True
    if (
        len(right_parts) < len(left_parts)
        and left_parts[: len(right_parts)] == right_parts
    ):
        return True
    for ancestor in (right, *right.parents):
        try:
            if left.exists() and ancestor.exists() and os.path.samefile(left, ancestor):
                return True
        except OSError:
            pass
    for ancestor in (left, *left.parents):
        try:
            if (
                right.exists()
                and ancestor.exists()
                and os.path.samefile(right, ancestor)
            ):
                return True
        except OSError:
            pass
    return False


def resource_lock_keys(path: Path) -> Tuple[str, ...]:
    """Return stable path and existing-inode lock keys for one resource.

    The canonical path key remains identical when a missing destination is
    created or an existing destination is removed.  The additional inode key
    makes two existing hard-link aliases serialize as well.
    """
    path_key = "path\0" + "\0".join(safety_path_parts(path))
    keys = [path_key]
    try:
        metadata = os.stat(str(path))
    except FileNotFoundError:
        pass
    else:
        keys.append("inode\0{}\0{}".format(metadata.st_dev, metadata.st_ino))
    return tuple(keys)


def resource_lock_key(path: Path) -> str:
    """Compatibility helper returning the stable canonical-path lock key."""
    return resource_lock_keys(path)[0]


@contextlib.contextmanager
def operation_lock(*resources: Path) -> Iterator[None]:
    """Lock every mutable resource in a stable order across processes."""
    fds: List[int] = []
    try:
        lock_root = Path("/tmp") / ".codex-tmux-session-manager-{}".format(os.getuid())
        if not lock_root.exists():
            try:
                lock_root.mkdir(mode=0o700)
            except FileExistsError:
                pass
        metadata = os.lstat(str(lock_root))
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != 0o700
        ):
            fail("refusing unsafe installer lock root {}".format(lock_root))
        lock_keys = {
            key for resource in resources for key in resource_lock_keys(resource)
        }
        for resource in sorted(lock_keys):
            digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()
            lock_path = lock_root / "{}.lock".format(digest)
            flags = os.O_RDWR | os.O_CREAT
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(lock_path), flags, 0o600)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid not in (
                os.getuid(),
                0,
            ):
                os.close(fd)
                fail("refusing unsafe installer lock {}".format(lock_path))
            if metadata.st_uid == os.getuid():
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            fds.append(fd)
        yield
    finally:
        for fd in reversed(fds):
            os.close(fd)


def validated_executable_path(value: Path, label: str) -> Path:
    try:
        path = value.expanduser().resolve(strict=True)
    except OSError as exc:
        fail("cannot resolve {}: {}".format(label, exc))
    for component in _components(path):
        try:
            metadata = os.lstat(str(component))
        except FileNotFoundError:
            fail("{} does not exist: {}".format(label, path))
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in {} path: {}".format(label, component))
        if component != path and not stat.S_ISDIR(metadata.st_mode):
            fail("{} path component is not a directory: {}".format(label, component))
        if metadata.st_uid not in (os.getuid(), 0):
            fail("refusing {} owned by another account: {}".format(label, component))
        writable_by_group = bool(metadata.st_mode & stat.S_IWGRP)
        writable_by_world = bool(metadata.st_mode & stat.S_IWOTH)
        sticky_root = (
            metadata.st_uid == 0
            and bool(metadata.st_mode & stat.S_ISVTX)
            and component != path
        )
        homebrew_component = (
            metadata.st_uid == os.getuid()
            and writable_by_group
            and not writable_by_world
            # Homebrew intentionally keeps parts of its user-owned prefix
            # group-writable on supported macOS/Linux installations.
            and any(
                component == prefix or prefix in component.parents
                for prefix in SUPPORTED_HOMEBREW_PREFIXES
            )
            and component != path
        )
        if (writable_by_group or writable_by_world) and not (
            sticky_root or homebrew_component
        ):
            fail("refusing {} writable by another account: {}".format(label, component))
    metadata = os.lstat(str(path))
    if not stat.S_ISREG(metadata.st_mode) or not os.access(str(path), os.X_OK):
        fail("{} is not an executable file: {}".format(label, path))
    return path


def executable(value: Optional[str], name: str) -> str:
    candidate = value or shutil.which(name)
    if not candidate:
        fail("{} was not found; pass --{}-bin.".format(name, name))
    path = validated_executable_path(Path(candidate), "{} executable".format(name))
    return str(path)


def tmux_version(tmux_bin: str) -> Tuple[int, int]:
    """Return the tmux major/minor version from its argv-safe version probe."""
    try:
        result = subprocess.run(
            [tmux_bin, "-V"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail("could not determine tmux version: {}".format(exc))
    if result.returncode != 0:
        fail(
            "could not determine tmux version: tmux -V exited {}".format(
                result.returncode
            )
        )
    output = result.stdout.strip()
    next_match = re.fullmatch(r"tmux[ \t]+next-(\d+)\.(\d+)", output)
    release_match = re.fullmatch(r"tmux[ \t]+(\d+)\.(\d+)(?:[a-z]|-rc\d*)?", output)
    match = next_match or release_match
    if match is None:
        fail("could not parse tmux version: {!r}".format(result.stdout.strip()))
    version = (int(match.group(1)), int(match.group(2)))
    if version == (2, 6) and (next_match is not None or "-rc" in output):
        fail("tmux >= 2.6 final is required (found {})".format(output))
    return version


def require_supported_tmux(tmux_bin: str) -> None:
    version = tmux_version(tmux_bin)
    if version < (2, 6):
        fail("tmux >= 2.6 is required (found {}.{})".format(*version))


def fsync_parent(path: Path) -> None:
    try:
        fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_bytes(
    path: Path,
    content: bytes,
    mode: int = 0o644,
    label: str = "destination",
    expected_identity: Optional[Tuple[int, int]] = None,
    expected_content: Optional[bytes] = None,
) -> Tuple[int, int]:
    """Atomically write exact bytes without text newline translation."""
    ensure_directory(path.parent, label)
    validate_path(path, label)
    fd, temporary = tempfile.mkstemp(
        prefix=".{}-".format(path.name), dir=str(path.parent)
    )
    metadata = os.fstat(fd)
    identity = (metadata.st_dev, metadata.st_ino)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        validate_path(path, label)
        if (expected_identity is None) != (expected_content is None):
            fail("incomplete expected snapshot for {}".format(label))
        if expected_identity is not None and expected_content is not None:
            if (
                not path.is_file()
                or not identity_matches(path, expected_identity)
                or path.read_bytes() != expected_content
            ):
                fail("{} changed immediately before replacement; retry".format(label))
        os.replace(temporary, path)
        fsync_parent(path)
        return identity
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def file_identity(path: Path) -> Tuple[int, int]:
    metadata = os.lstat(str(path))
    return metadata.st_dev, metadata.st_ino


def identity_matches(path: Path, identity: Tuple[int, int]) -> bool:
    try:
        return file_identity(path) == identity
    except FileNotFoundError:
        return False


def atomic_create_bytes(
    path: Path, content: bytes, mode: int, label: str
) -> Tuple[int, int]:
    """Create an exact-byte file without ever replacing a collision."""
    ensure_directory(path.parent, label)
    validate_path(path, label)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, mode)
    identity = (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        fsync_parent(path)
        return identity
    except BaseException:
        if fd >= 0:
            os.close(fd)
        if identity_matches(path, identity):
            path.unlink()
            fsync_parent(path)
        raise


FileState = Tuple[Tuple[int, int], bytes]
DirectoryState = Tuple[Tuple[int, int], str]


def capture_file_state(path: Path, label: str) -> FileState:
    """Capture exact regular-file state without following a leaf symlink."""
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_file():
        fail("{} is not a regular file: {}".format(label, path))
    identity = file_identity(path)
    content = path.read_bytes()
    if not identity_matches(path, identity):
        fail("{} changed while it was inspected; retry".format(label))
    return identity, content


def capture_optional_file_state(path: Path, label: str) -> Optional[FileState]:
    validate_path(path, label)
    if not path.exists():
        return None
    return capture_file_state(path, label)


def require_file_state(path: Path, state: FileState, label: str) -> None:
    identity, content = state
    validate_path(path, label, leaf_may_be_missing=False)
    if (
        not path.is_file()
        or not identity_matches(path, identity)
        or path.read_bytes() != content
    ):
        fail("{} changed after ownership preflight; retry".format(label))


def require_optional_file_state(
    path: Path, state: Optional[FileState], label: str
) -> None:
    if state is None:
        validate_path(path, label)
        if path.exists():
            fail("{} appeared after ownership preflight; retry".format(label))
        return
    require_file_state(path, state, label)


def write_file_state(
    path: Path,
    content: bytes,
    mode: int,
    label: str,
    state: Optional[FileState],
) -> Tuple[int, int]:
    """Create an absent target or replace only the exact validated file."""
    if state is None:
        require_optional_file_state(path, None, label)
        return atomic_create_bytes(path, content, mode, label)
    return atomic_write_bytes(path, content, mode, label, state[0], state[1])


def capture_directory_state(path: Path, label: str) -> DirectoryState:
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_dir():
        fail("{} is not a directory: {}".format(label, path))
    identity = file_identity(path)
    digest = tree_digest(path)
    state = (identity, digest)
    require_directory_state(path, state, label)
    return state


def require_optional_directory_state(
    path: Path, state: Optional[DirectoryState], label: str
) -> None:
    if state is None:
        validate_path(path, label)
        if path.exists():
            fail("{} appeared after ownership preflight; retry".format(label))
        return
    require_directory_state(path, state, label)


def require_directory_state(path: Path, state: DirectoryState, label: str) -> None:
    identity, expected_digest = state
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_dir() or not identity_matches(path, identity):
        fail("{} changed after ownership preflight; retry".format(label))
    if tree_digest(path) != expected_digest or not identity_matches(path, identity):
        fail("{} changed after ownership preflight; retry".format(label))


class Snapshot:
    def __init__(
        self,
        path: Path,
        backup: Optional[Path],
        is_directory: bool,
        original_identity: Optional[Tuple[int, int]] = None,
    ) -> None:
        self.path = path
        self.backup = backup
        self.is_directory = is_directory
        self.original_identity = original_identity
        self.mutation_identity: Optional[Tuple[int, int]] = None
        self.deleted = False


class Rollback:
    """Restore touched paths if a later install action fails."""

    def __init__(self) -> None:
        self._snapshots: List[Snapshot] = []
        self._created_directories: List[Tuple[Path, Tuple[int, int]]] = []
        self._temporary = Path(tempfile.mkdtemp(prefix="{}-rollback-".format(TOOL)))
        self._retain_recovery = False

    @property
    def recovery_path(self) -> Path:
        return self._temporary

    def capture(self, path: Path, label: str) -> None:
        validate_path(path, label)
        exists = path.exists()
        backup: Optional[Path] = None
        is_directory = False
        if exists:
            metadata = os.lstat(str(path))
            if stat.S_ISLNK(metadata.st_mode):
                fail("refusing symlink in {} path: {}".format(label, path))
            backup = self._temporary / str(len(self._snapshots))
            is_directory = stat.S_ISDIR(metadata.st_mode)
            if is_directory:
                shutil.copytree(path, backup, symlinks=True)
            else:
                shutil.copy2(path, backup)
        original_identity = file_identity(path) if exists else None
        self._snapshots.append(
            Snapshot(path, backup, is_directory, original_identity=original_identity)
        )

    def _snapshot(self, path: Path) -> Snapshot:
        for snapshot in reversed(self._snapshots):
            if snapshot.path == path:
                return snapshot
        snapshot = Snapshot(path, None, False)
        self._snapshots.append(snapshot)
        return snapshot

    def register_created(
        self, path: Path, identity: Optional[Tuple[int, int]] = None
    ) -> None:
        snapshot = self._snapshot(path)
        snapshot.mutation_identity = identity or file_identity(path)
        snapshot.deleted = False

    def register_deleted(self, path: Path) -> None:
        snapshot = self._snapshot(path)
        snapshot.mutation_identity = None
        snapshot.deleted = True

    def ensure_tracked_directory(
        self, path: Path, label: str, mode: int = 0o700
    ) -> None:
        """Create missing ancestors and retain each created directory identity."""
        validate_path(path, label)
        missing: List[Path] = []
        current = path
        while not current.exists():
            missing.append(current)
            if current == current.parent:
                break
            current = current.parent
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=mode)
            except FileExistsError:
                validate_path(directory, label, leaf_may_be_missing=False)
                if not directory.is_dir():
                    fail("{} is not a directory: {}".format(label, directory))
                continue
            identity = file_identity(directory)
            self._created_directories.append((directory, identity))
        validate_path(path, label, leaf_may_be_missing=False)
        if not path.is_dir():
            fail("{} is not a directory: {}".format(label, path))

    def restore(self) -> None:
        failures: List[str] = []
        for snapshot in reversed(self._snapshots):
            path = snapshot.path
            backup = snapshot.backup
            try:
                if snapshot.mutation_identity is None and not snapshot.deleted:
                    if snapshot.original_identity is None and path.exists():
                        failures.append(
                            "{}: concurrently created path preserved".format(path)
                        )
                    elif (
                        snapshot.original_identity is not None
                        and not identity_matches(path, snapshot.original_identity)
                    ):
                        failures.append(
                            "{}: concurrently changed path preserved".format(path)
                        )
                    continue
                validate_path(path, "rollback destination")
                if path.exists():
                    if snapshot.mutation_identity is None or not identity_matches(
                        path, snapshot.mutation_identity
                    ):
                        failures.append(
                            "{}: changed by another process; preserved".format(path)
                        )
                        continue
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                if backup is not None:
                    ensure_directory(path.parent, "rollback destination")
                    if snapshot.is_directory:
                        shutil.copytree(backup, path, symlinks=True)
                    else:
                        shutil.copy2(backup, path)
            except BaseException as exc:
                failures.append("{}: {}".format(path, exc))
        for path, identity in reversed(self._created_directories):
            try:
                if not path.exists():
                    continue
                if not identity_matches(path, identity):
                    failures.append(
                        "{}: created directory was concurrently replaced; preserved".format(
                            path
                        )
                    )
                    continue
                path.rmdir()
            except OSError as exc:
                # Non-empty directories are an expected consequence of a
                # failed restore and must be included in recovery reporting.
                failures.append("{}: {}".format(path, exc))
        if failures:
            self._retain_recovery = True
            fail(
                "rollback incomplete; recovery backup retained at {}: {}".format(
                    self._temporary, "; ".join(failures)
                )
            )

    def close(self) -> None:
        if not self._retain_recovery:
            shutil.rmtree(self._temporary, ignore_errors=True)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def read_rc_bytes(path: Path) -> bytes:
    """Read a shell startup file without decoding or newline translation."""
    return path.read_bytes() if path.exists() else b""


def require_rc_snapshot(
    path: Path,
    existed: bool,
    content: bytes,
    identity: Optional[Tuple[int, int]],
) -> None:
    validate_path(path, "shell startup file")
    if path.exists() != existed:
        fail("shell startup file changed during installation; retry")
    if existed:
        if (
            identity is None
            or not path.is_file()
            or not identity_matches(path, identity)
            or read_rc_bytes(path) != content
        ):
            fail("shell startup file changed during installation; retry")
    elif identity is not None:
        fail("invalid absent shell startup snapshot")


def has_marker(path: Path, marker: str) -> bool:
    try:
        return any(
            line.strip() == marker
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    except OSError:
        return False


def ensure_replaceable(
    path: Path,
    marker: str,
    force: bool,
    label: str,
    legacy_marker: Optional[str] = None,
) -> None:
    validate_path(path, label)
    if path.exists() and not path.is_file():
        fail("refusing to replace non-file {}".format(path))
    if (
        path.exists()
        and not has_marker(path, marker)
        and not (legacy_marker and has_marker(path, legacy_marker))
        and not force
    ):
        fail("refusing to replace unrecognized file {} (use --force)".format(path))


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def block_markers(manager_id: str) -> Tuple[str, str]:
    return (
        "# >>> {}:{} >>>".format(TOOL, manager_id),
        "# <<< {}:{} <<<".format(TOOL, manager_id),
    )


def managed_block_body(bin_dir: Path, manager_id: str) -> bytes:
    start, end = block_markers(manager_id)
    manager = shell_quote(str(bin_dir / "codex-tmux"))
    launcher = shell_quote(str(bin_dir / "codex-cli"))
    return "{}\nalias codex={}\nalias codex-cli={}\n{}\n".format(
        start, manager, launcher, end
    ).encode("utf-8")


def managed_block(bin_dir: Path, manager_id: str) -> bytes:
    """Return the exact removable RC insertion, including its separator."""
    return b"\n" + managed_block_body(bin_dir, manager_id)


def legacy_managed_block(bin_dir: Path) -> bytes:
    manager = shell_quote(str(bin_dir / "codex-tmux"))
    launcher = shell_quote(str(bin_dir / "codex-cli"))
    return "{}\nalias codex={}\nalias codex-cli={}\n{}\n".format(
        LEGACY_BLOCK_START, manager, launcher, LEGACY_BLOCK_END
    ).encode("utf-8")


def legacy_backup_install_base(
    backup_content: bytes, installed_content: bytes, legacy_block: bytes
) -> Optional[bytes]:
    """Replay v0.1 and return the exact bytes to preserve after migration."""
    try:
        original = backup_content.decode("utf-8")
        installed = installed_content.decode("utf-8")
        block = legacy_block.decode("utf-8")
    except UnicodeDecodeError:
        return None
    pattern = re.compile(
        r"(?ms)^"
        + re.escape(LEGACY_BLOCK_START)
        + r"\n.*?^"
        + re.escape(LEGACY_BLOCK_END)
        + r"\n?"
    )
    unmanaged, removed = pattern.subn("", original)
    candidate = unmanaged.rstrip("\n") + ("\n\n" if unmanaged.strip() else "") + block
    if candidate.encode("utf-8") != installed_content:
        return None
    if removed == 0:
        return backup_content
    installed_unmanaged, installed_removed = pattern.subn("", installed)
    if installed_removed != 1:
        return None
    return installed_unmanaged.encode("utf-8")


def legacy_backup_matches_install(
    backup_content: bytes, installed_content: bytes, legacy_block: bytes
) -> bool:
    return (
        legacy_backup_install_base(backup_content, installed_content, legacy_block)
        is not None
    )


def remove_exact_managed_blocks(
    content: bytes, block: bytes, legacy_block: Optional[bytes]
) -> Tuple[bytes, int]:
    """Remove one matching current or legacy generated block, preserving bytes."""
    if block in content:
        return content.replace(block, b"", 1), 1
    if legacy_block is not None and legacy_block in content:
        return content.replace(legacy_block, b"", 1), 1
    return content, 0


def updated_rc_bytes(
    content: bytes,
    block: bytes,
    legacy_block: Optional[bytes],
    alias_enabled: bool,
) -> bytes:
    """Apply one exact managed-block change without rewriting other shell bytes."""
    if not alias_enabled:
        return remove_exact_managed_blocks(content, block, legacy_block)[0]
    if block in content:
        return content
    if legacy_block is not None and legacy_block in content:
        return content.replace(legacy_block, block, 1)
    return content + block


def outside_codex_override(
    content: bytes, block: bytes, legacy_block: Optional[bytes]
) -> bool:
    unmanaged_bytes, _ = remove_exact_managed_blocks(content, block, legacy_block)
    unmanaged = unmanaged_bytes.decode("utf-8", errors="replace")
    patterns = (
        r"(?m)^\s*alias\s+codex(?:\s|=)",
        r"(?m)^\s*(?:function\s+)?codex\s*\(\s*\)",
        r"(?m)^\s*function\s+codex\s*(?:\{|$)",
    )
    return any(re.search(pattern, unmanaged) for pattern in patterns)


def has_foreign_managed_block(content: bytes, manager_id: str) -> bool:
    text = content.decode("utf-8", errors="replace")
    pattern = re.compile(r"(?m)^# >>> " + re.escape(TOOL) + r":([^ ]+) >>>$")
    return any(found != manager_id for found in pattern.findall(text))


def validate_rc_backup(
    path: Path,
    expected_digest: Optional[str],
) -> Optional[str]:
    """Return the current backup digest only when its ownership is established."""
    validate_path(path, "shell startup backup")
    if not path.exists():
        if expected_digest is not None:
            fail("installer-owned shell startup backup is missing: {}".format(path))
        return None
    if not path.is_file():
        fail("shell startup backup is not a regular file: {}".format(path))
    actual = file_digest(path)
    if expected_digest is not None and actual != expected_digest:
        fail("installer-owned shell startup backup is modified: {}".format(path))
    if expected_digest is None:
        fail("refusing unowned shell startup backup collision: {}".format(path))
    return actual


def backup_then_write_rc(
    path: Path,
    old: bytes,
    new: bytes,
    dry_run: bool,
    rc_existed: bool,
    rc_identity: Optional[Tuple[int, int]],
    expected_backup_digest: Optional[str],
    keep_backup: bool,
    remove_empty_created: bool,
    rollback: Optional[Rollback],
    backup_state: Optional[FileState],
) -> None:
    if old == new:
        return
    require_rc_snapshot(path, rc_existed, old, rc_identity)
    backup = path.with_name(path.name + ".codex-tmux-session-manager.bak")
    # A backup is only consulted when this operation will create/overwrite it
    # (alias enable) or when the manifest explicitly declares ownership.  In
    # particular, alias=false migrations must not reject an unrelated legacy
    # ``.bak`` merely because the RC block is being removed.
    if (rc_existed and keep_backup) or expected_backup_digest is not None:
        validate_rc_backup(backup, expected_backup_digest)
        require_optional_file_state(backup, backup_state, "shell startup backup")
    if dry_run:
        if rc_existed and keep_backup:
            print(
                terminal_safe(
                    "would back up {} to {} and update it".format(path, backup)
                )
            )
        elif remove_empty_created and not new:
            print(
                terminal_safe(
                    "would remove installer-created shell startup file {}".format(path)
                )
            )
        else:
            print(terminal_safe("would update shell startup file {}".format(path)))
        if not keep_backup and expected_backup_digest is not None:
            print(
                terminal_safe(
                    "would remove verified shell startup backup {}".format(backup)
                )
            )
        return
    mode = stat.S_IMODE(os.lstat(str(path)).st_mode) if rc_existed else 0o600
    if rc_existed and keep_backup:
        if expected_backup_digest is None:
            require_optional_file_state(backup, None, "shell startup backup")
            identity = atomic_create_bytes(backup, old, 0o600, "shell startup backup")
        else:
            if backup_state is None:
                fail("missing shell startup backup snapshot")
            identity = atomic_write_bytes(
                backup,
                old,
                0o600,
                "shell startup backup",
                backup_state[0],
                backup_state[1],
            )
        if rollback is not None:
            rollback.register_created(backup, identity)
    require_rc_snapshot(path, rc_existed, old, rc_identity)
    if remove_empty_created and not new:
        validate_path(path, "shell startup file", leaf_may_be_missing=False)
        path.unlink()
        fsync_parent(path)
        if rollback is not None:
            rollback.register_deleted(path)
    elif rc_existed:
        identity = atomic_write_bytes(
            path,
            new,
            mode,
            "shell startup file",
            rc_identity,
            old,
        )
        if rollback is not None:
            rollback.register_created(path, identity)
    else:
        identity = atomic_create_bytes(path, new, mode, "shell startup file")
        if rollback is not None:
            rollback.register_created(path, identity)
    if not keep_backup and expected_backup_digest is not None:
        if backup_state is None:
            fail("missing shell startup backup snapshot")
        require_file_state(backup, backup_state, "shell startup backup")
        validate_rc_backup(backup, expected_backup_digest)
        backup.unlink()
        fsync_parent(backup)
        if rollback is not None:
            rollback.register_deleted(backup)


def manager_payload(original: str, manager_id: str) -> str:
    if original.startswith("#!"):
        first, separator, rest = original.partition("\n")
        return (
            first
            + "\n"
            + scoped_marker(MANAGER_MARKER, manager_id)
            + "\n"
            + (rest if separator else "")
        )
    return scoped_marker(MANAGER_MARKER, manager_id) + "\n" + original


def scoped_marker(marker: str, manager_id: str) -> str:
    return "{}:{}".format(marker, manager_id)


def content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def bytes_digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def secure_dependency_digest(path: Path, label: str) -> str:
    """Hash an executable by descriptor without following a replacement link."""
    if validated_executable_path(path, label) != path:
        fail("{} path changed before hashing".format(label))
    if not hasattr(os, "O_NOFOLLOW"):
        fail("secure dependency hashing is unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(str(path), flags)
    except OSError as exc:
        fail("cannot hash {}: {}".format(label, exc))
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in (os.getuid(), 0)
            or before.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not before.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        ):
            fail("{} is not a trusted executable file: {}".format(label, path))
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(descriptor)
        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
            before.st_mode,
            before.st_uid,
            before.st_gid,
            before.st_nlink,
        )
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
            after.st_mode,
            after.st_uid,
            after.st_gid,
            after.st_nlink,
        )
        try:
            path_metadata = os.lstat(str(path))
        except OSError as exc:
            fail("{} changed while hashing: {} ({})".format(label, path, exc))
        path_identity = (
            path_metadata.st_dev,
            path_metadata.st_ino,
            path_metadata.st_size,
            path_metadata.st_mtime_ns,
            path_metadata.st_ctime_ns,
            path_metadata.st_mode,
            path_metadata.st_uid,
            path_metadata.st_gid,
            path_metadata.st_nlink,
        )
        if (
            not stat.S_ISREG(path_metadata.st_mode)
            or before_identity != after_identity
            or after_identity != path_identity
        ):
            fail("{} changed while hashing: {}".format(label, path))
        result = digest.hexdigest()
    finally:
        os.close(descriptor)
    if validated_executable_path(path, label) != path:
        fail("{} path changed after hashing".format(label))
    return result


def skill_copy_ignored(relative: Path) -> bool:
    return "__pycache__" in relative.parts or relative.name.endswith(".pyc")


def _read_regular_file_descriptor(descriptor: int) -> bytes:
    chunks: List[bytes] = []
    while True:
        chunk = os.read(descriptor, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _collect_tree_entries(
    directory_fd: int,
    root: Path,
    relative: Path,
    label: str,
    ignore_copy_exclusions: bool,
    records: List[Tuple[str, bytes, int, bytes]],
) -> None:
    """Collect one tree through directory descriptors without following links."""
    for entry in sorted(os.scandir(directory_fd), key=lambda item: item.name):
        child_relative = relative / entry.name
        display_path = root / child_relative
        metadata = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in {}: {}".format(label, display_path))
        if ignore_copy_exclusions and skill_copy_ignored(child_relative):
            continue
        relative_name = str(child_relative).replace(os.sep, "/")
        if stat.S_ISDIR(metadata.st_mode):
            child_fd = os.open(
                entry.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            try:
                opened = os.fstat(child_fd)
                if not stat.S_ISDIR(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("{} changed while hashing: {}".format(label, display_path))
                records.append(
                    (
                        relative_name,
                        b"d",
                        stat.S_IMODE(opened.st_mode),
                        b"",
                    )
                )
                _collect_tree_entries(
                    child_fd,
                    root,
                    child_relative,
                    label,
                    ignore_copy_exclusions,
                    records,
                )
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(metadata.st_mode):
            child_fd = os.open(
                entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            try:
                opened = os.fstat(child_fd)
                if not stat.S_ISREG(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("{} changed while hashing: {}".format(label, display_path))
                content = _read_regular_file_descriptor(child_fd)
                after = os.fstat(child_fd)
                if not stat.S_ISREG(after.st_mode) or (
                    after.st_dev,
                    after.st_ino,
                ) != (opened.st_dev, opened.st_ino):
                    fail("{} changed while hashing: {}".format(label, display_path))
                records.append(
                    (
                        relative_name,
                        b"f",
                        stat.S_IMODE(after.st_mode),
                        content,
                    )
                )
            finally:
                os.close(child_fd)
        else:
            fail("refusing special file in {}: {}".format(label, display_path))


def _tree_records(
    path: Path,
    label: str,
    ignore_copy_exclusions: bool,
) -> List[Tuple[str, bytes, int, bytes]]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        fail("safe tree inspection is unavailable on this platform")
    root_fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            fail("{} is not a directory: {}".format(label, path))
        records: List[Tuple[str, bytes, int, bytes]] = []
        _collect_tree_entries(
            root_fd,
            path,
            Path(),
            label,
            ignore_copy_exclusions,
            records,
        )
    finally:
        os.close(root_fd)
    return sorted(records, key=lambda record: record[0])


def _digest_tree_records(
    records: Sequence[Tuple[str, bytes, int, bytes]], include_modes: bool
) -> str:
    digest = hashlib.sha256()
    for relative, kind, mode, content in records:
        digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
        if include_modes:
            digest.update("{:04o}".format(mode).encode("ascii") + b"\0")
        if kind == b"f":
            digest.update(content)
    return digest.hexdigest()


def tree_digest(
    path: Path,
    label: str = "skill destination",
    ignore_copy_exclusions: bool = False,
) -> str:
    """Return a stable digest of copied skill contents and file modes."""
    return _digest_tree_records(
        _tree_records(path, label, ignore_copy_exclusions), include_modes=True
    )


def capture_skill_source_state(path: Path) -> DirectoryState:
    if path.name != SKILL_NAME:
        fail("skill source directory must be named {}: {}".format(SKILL_NAME, path))
    validate_path(path, "skill source", leaf_may_be_missing=False)
    if not path.is_dir():
        fail("skill source is not a directory: {}".format(path))
    identity = file_identity(path)
    digest = tree_digest(path, "skill source", ignore_copy_exclusions=True)
    state = (identity, digest)
    require_skill_source_state(path, state)
    return state


def require_skill_source_state(path: Path, state: DirectoryState) -> None:
    identity, expected_digest = state
    validate_path(path, "skill source", leaf_may_be_missing=False)
    if not path.is_dir() or not identity_matches(path, identity):
        fail("skill source changed after preflight; retry")
    if tree_digest(
        path, "skill source", ignore_copy_exclusions=True
    ) != expected_digest or not identity_matches(path, identity):
        fail("skill source changed after preflight; retry")


def read_preflighted_skill_source_file(
    path: Path, relative: Path, state: DirectoryState
) -> bytes:
    """Read a regular source file from the exact preflighted, no-link tree."""
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        fail("invalid relative skill source file: {}".format(relative))
    identity, expected_digest = state
    validate_path(path, "skill source", leaf_may_be_missing=False)
    if not identity_matches(path, identity):
        fail("skill source changed after preflight; retry")
    records = _tree_records(path, "skill source", ignore_copy_exclusions=True)
    if _digest_tree_records(records, include_modes=True) != expected_digest:
        fail("skill source changed after preflight; retry")
    relative_name = str(relative).replace(os.sep, "/")
    matches = [
        content
        for name, kind, _mode, content in records
        if name == relative_name and kind == b"f"
    ]
    if len(matches) != 1 or not identity_matches(path, identity):
        fail("runtime manager source is missing or changed: {}".format(path / relative))
    return matches[0]


def _copy_skill_directory(
    source_fd: int,
    destination_fd: int,
    source_root: Path,
    relative: Path,
) -> None:
    entries = sorted(os.scandir(source_fd), key=lambda entry: entry.name)
    for entry in entries:
        child_relative = relative / entry.name
        display_path = source_root / child_relative
        metadata = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in skill source: {}".format(display_path))
        if skill_copy_ignored(child_relative):
            continue
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            source_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            child_source_fd = os.open(entry.name, source_flags, dir_fd=source_fd)
            try:
                opened = os.fstat(child_source_fd)
                if not stat.S_ISDIR(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("skill source changed while copying: {}".format(display_path))
                os.mkdir(entry.name, mode=mode, dir_fd=destination_fd)
                child_destination_fd = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=destination_fd,
                )
                try:
                    os.fchmod(child_destination_fd, mode)
                    _copy_skill_directory(
                        child_source_fd,
                        child_destination_fd,
                        source_root,
                        child_relative,
                    )
                finally:
                    os.close(child_destination_fd)
            finally:
                os.close(child_source_fd)
        elif stat.S_ISREG(metadata.st_mode):
            source_file_fd = os.open(
                entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source_fd
            )
            try:
                opened = os.fstat(source_file_fd)
                if not stat.S_ISREG(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("skill source changed while copying: {}".format(display_path))
                destination_file_fd = os.open(
                    entry.name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    mode,
                    dir_fd=destination_fd,
                )
                try:
                    os.fchmod(destination_file_fd, mode)
                    while True:
                        chunk = os.read(source_file_fd, 1024 * 1024)
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        while view:
                            written = os.write(destination_file_fd, view)
                            if written == 0:
                                fail(
                                    "could not finish copying skill source: {}".format(
                                        display_path
                                    )
                                )
                            view = view[written:]
                    os.fsync(destination_file_fd)
                    after = os.fstat(source_file_fd)
                    if (after.st_dev, after.st_ino) != (
                        metadata.st_dev,
                        metadata.st_ino,
                    ):
                        fail(
                            "skill source changed while copying: {}".format(
                                display_path
                            )
                        )
                finally:
                    os.close(destination_file_fd)
            finally:
                os.close(source_file_fd)
        else:
            fail("refusing special file in skill source: {}".format(display_path))


def copy_skill_tree(
    source_root: Path,
    destination: Path,
    expected_source_state: DirectoryState,
    destination_created: Optional[Callable[[Tuple[int, int]], None]] = None,
) -> None:
    """Copy a stable regular-file tree without ever following a source symlink."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        fail("safe skill copying is unavailable on this platform")
    require_skill_source_state(source_root, expected_source_state)
    source_fd = os.open(str(source_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        source_metadata = os.fstat(source_fd)
        if (source_metadata.st_dev, source_metadata.st_ino) != expected_source_state[0]:
            fail("skill source changed after preflight; retry")
        destination.mkdir()
        destination_identity = file_identity(destination)
        destination_fd = os.open(
            str(destination), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            opened_destination = os.fstat(destination_fd)
            if (
                opened_destination.st_dev,
                opened_destination.st_ino,
            ) != destination_identity:
                fail("skill destination changed while starting copy; retry")
            if destination_created is not None:
                destination_created(destination_identity)
            os.fchmod(destination_fd, stat.S_IMODE(source_metadata.st_mode))
            _copy_skill_directory(source_fd, destination_fd, source_root, Path())
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)
    require_skill_source_state(source_root, expected_source_state)
    copied_digest = tree_digest(destination, "copied skill")
    if copied_digest != expected_source_state[1]:
        fail("copied skill does not match the preflighted source; retry")


def legacy_manager_digests() -> set[str]:
    """Accept only the immutable pre-release manager payload."""
    return {LEGACY_MANAGER_PAYLOAD_SHA256}


def legacy_skill_digest(path: Path) -> str:
    """Digest the immutable legacy tree without trusting checkout file modes."""
    return _digest_tree_records(
        _tree_records(path, "skill destination", False), include_modes=False
    )


def exact_v2_config(config: Dict[str, object], config_dir: Path) -> None:
    required = {
        "schema_version",
        "installer_schema_version",
        "managed_by",
        "manager_id",
        "account_identity",
        "tmux_binary",
        "codex_binary",
        "codex_launcher",
        "session_prefix",
        "alias_codex",
        "codex_home",
        "bin_dir",
        "shell_rc",
        "artifact_hashes",
    }
    optional = {
        "default_directory",
        "skill_tree_sha256",
        "shell_rc_block_format",
        "shell_rc_backup_sha256",
        "shell_rc_created",
        "python_binary",
        "dependency_hashes",
    }
    if set(config) - required - optional or not required.issubset(config):
        fail("installer refuses malformed schema v2 config")
    if (
        type(config.get("schema_version")) is not int
        or config.get("schema_version") != 1
        or type(config.get("installer_schema_version")) is not int
        or config.get("installer_schema_version") != 2
        or config.get("managed_by") != TOOL
        or not isinstance(config.get("alias_codex"), bool)
    ):
        fail("installer refuses malformed schema v2 config")
    for name in (
        "manager_id",
        "tmux_binary",
        "codex_binary",
        "codex_launcher",
        "session_prefix",
        "codex_home",
        "bin_dir",
        "shell_rc",
    ):
        if not isinstance(config.get(name), str):
            fail("installer refuses malformed schema v2 config")
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", cast(str, config["manager_id"])):
        fail("installer refuses malformed schema v2 config")
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", cast(str, config["session_prefix"])
    ):
        fail("installer refuses malformed schema v2 config")
    if config["codex_launcher"] != str(
        config_dir.resolve(strict=False) / "codex_launcher.sh"
    ):
        fail("installer refuses malformed schema v2 config")
    has_python_binary = "python_binary" in config
    has_dependency_hashes = "dependency_hashes" in config
    if has_python_binary != has_dependency_hashes:
        fail("installer refuses malformed schema v2 config")
    if has_python_binary and (
        not isinstance(config["python_binary"], str)
        or not Path(config["python_binary"]).is_absolute()
    ):
        fail("installer refuses malformed schema v2 config")
    if "shell_rc_block_format" in config and (
        config["shell_rc_block_format"] != SHELL_RC_BLOCK_FORMAT
    ):
        fail("installer refuses malformed schema v2 config")
    identity = config.get("account_identity")
    if not isinstance(identity, dict) or set(identity) != {
        "uid",
        "home",
        "codex_home",
        "config_dir",
    }:
        fail("installer refuses malformed schema v2 config")
    if type(identity.get("uid")) is not int or any(
        not isinstance(identity.get(name), str)
        for name in ("home", "codex_home", "config_dir")
    ):
        fail("installer refuses malformed schema v2 config")
    hashes = config.get("artifact_hashes")
    if not isinstance(hashes, dict):
        fail("installer refuses malformed schema v2 config")
    expected_hashes = {"manager", "internal_launcher", "shim"}
    if bool(config["alias_codex"]):
        expected_hashes.add("raw_launcher")
    if set(hashes) != expected_hashes or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in hashes.values()
    ):
        fail("installer refuses malformed schema v2 config")
    if has_dependency_hashes:
        dependency_hashes = config.get("dependency_hashes")
        if (
            not isinstance(dependency_hashes, dict)
            or set(dependency_hashes) != DEPENDENCY_HASH_KEYS
            or any(
                not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                for value in dependency_hashes.values()
            )
            or dependency_hashes["codex_launcher"] != hashes["internal_launcher"]
        ):
            fail("installer refuses malformed schema v2 config")
    if "default_directory" in config and not isinstance(
        config["default_directory"], str
    ):
        fail("installer refuses malformed schema v2 config")
    if "skill_tree_sha256" in config and (
        not isinstance(config["skill_tree_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", config["skill_tree_sha256"])
    ):
        fail("installer refuses malformed schema v2 config")
    if "shell_rc_backup_sha256" in config and (
        not isinstance(config["shell_rc_backup_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", config["shell_rc_backup_sha256"])
    ):
        fail("installer refuses malformed schema v2 config")
    if "shell_rc_created" in config and not isinstance(
        config["shell_rc_created"], bool
    ):
        fail("installer refuses malformed schema v2 config")


def expected_v2_files(
    config: Dict[str, object], config_dir: Path, bin_dir: Path
) -> Tuple[Tuple[Path, str, str], ...]:
    hashes = cast(Dict[str, str], config["artifact_hashes"])
    files: Tuple[Tuple[Path, str, str], ...] = (
        (config_dir / "codex_tmux.py", hashes["manager"], "manager data"),
        (
            config_dir / "codex_launcher.sh",
            hashes["internal_launcher"],
            "launcher",
        ),
        (bin_dir / "codex-tmux", hashes["shim"], "shim"),
    )
    if bool(config["alias_codex"]):
        files += ((bin_dir / "codex-cli", hashes["raw_launcher"], "launcher"),)
    return files


def validate_v2_install(
    config: Dict[str, object],
    config_dir: Path,
    bin_dir: Path,
    rc_path: Path,
    codex_home: Path,
    source_root: Path,
) -> None:
    """Fail closed on any schema-v2 ownership-manifest mismatch."""
    exact_v2_config(config, config_dir)
    validate_path(rc_path, "shell startup file")
    if rc_path.exists() and not rc_path.is_file():
        fail("shell startup path is not a regular file: {}".format(rc_path))
    identity = account_identity(codex_home, config_dir)
    if config["account_identity"] != identity:
        fail(
            "installer account identity or scope changed; reinstall into a new config directory"
        )
    if (
        lexical_path(Path(cast(str, config["bin_dir"])), "stored bin_dir") != bin_dir
        or lexical_path(Path(cast(str, config["shell_rc"])), "stored shell_rc")
        != rc_path
        or lexical_path(Path(cast(str, config["codex_home"])), "stored CODEX_HOME")
        != codex_home
    ):
        fail("installer-owned paths changed while acquiring locks; retry")
    manager_id = cast(str, config["manager_id"])
    markers = {
        "manager data": scoped_marker(MANAGER_MARKER, manager_id),
        "launcher": scoped_marker(LAUNCHER_MARKER, manager_id),
        "shim": scoped_marker(SHIM_MARKER, manager_id),
    }
    for path, digest, label in expected_v2_files(config, config_dir, bin_dir):
        marker_count = (
            sum(
                line.strip() == markers[label]
                for line in path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            )
            if path.is_file()
            else 0
        )
        if not path.is_file() or marker_count != 1 or file_digest(path) != digest:
            fail("installer refuses modified or foreign {}: {}".format(label, path))
    block = (
        managed_block(bin_dir, manager_id)
        if config.get("shell_rc_block_format") == SHELL_RC_BLOCK_FORMAT
        else managed_block_body(bin_dir, manager_id)
    )
    rc_content = read_rc_bytes(rc_path)
    if bool(config["alias_codex"]):
        start, end = block_markers(manager_id)
        if (
            rc_content.count(block) != 1
            or rc_content.count(start.encode("utf-8")) != 1
            or rc_content.count(end.encode("utf-8")) != 1
        ):
            fail("installer refuses modified or missing managed alias block")
    elif (
        block in rc_content
        or block_markers(manager_id)[0].encode("utf-8") in rc_content
        or block_markers(manager_id)[1].encode("utf-8") in rc_content
    ):
        fail("installer refuses unexpected managed alias block")
    backup_digest = config.get("shell_rc_backup_sha256")
    if isinstance(backup_digest, str):
        validate_rc_backup(
            rc_path.with_name(rc_path.name + ".codex-tmux-session-manager.bak"),
            backup_digest,
        )
    skill_digest = config.get("skill_tree_sha256")
    if isinstance(skill_digest, str):
        destination = skill_destination(codex_home, source_root)
        marker = destination / ".codex-tmux-session-manager-installed"
        validate_path(destination, "skill destination")
        validate_path(marker, "skill marker")
        if (
            not destination.is_dir()
            or not marker.is_file()
            or marker.read_text(encoding="utf-8", errors="replace").strip()
            != scoped_marker(TOOL, manager_id)
            or tree_digest(destination) != skill_digest
        ):
            fail("installer refuses modified or missing installed skill")


def validate_legacy_install(
    config: Dict[str, object],
    source_root: Path,
    config_path: Path,
    data_path: Path,
    internal_launcher_path: Path,
    shim_path: Path,
    launcher_path: Path,
    rc_path: Path,
    bin_dir: Path,
    codex_home: Path,
    codex_bin: str,
    check_skill: bool,
) -> bool:
    """Return true only for a complete, exact legacy installation image."""
    validate_path(rc_path, "shell startup file")
    if rc_path.exists() and not rc_path.is_file():
        return False
    required = {
        "schema_version",
        "managed_by",
        "manager_id",
        "tmux_binary",
        "codex_launcher",
        "session_prefix",
        "alias_codex",
    }
    optional = {"codex_home", "default_directory"}
    if (
        set(config) - required - optional
        or not required.issubset(config)
        or type(config.get("schema_version")) is not int
        or config.get("schema_version") != 1
        or config.get("managed_by") != TOOL
        or config.get("codex_launcher") != str(internal_launcher_path)
        or not isinstance(config.get("alias_codex"), bool)
        or not isinstance(config.get("tmux_binary"), str)
        or not isinstance(config.get("manager_id"), str)
        or not re.fullmatch(
            r"[A-Za-z0-9._-]{8,128}", cast(str, config.get("manager_id"))
        )
        or not isinstance(config.get("session_prefix"), str)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}",
            cast(str, config.get("session_prefix")),
        )
        or (
            "default_directory" in config
            and not isinstance(config.get("default_directory"), str)
        )
        or not data_path.is_file()
        or file_digest(data_path) not in legacy_manager_digests()
    ):
        return False
    expected_shim = '#!/usr/bin/env sh\n{}\nexec python3 {} --config {} "$@"\n'.format(
        SHIM_MARKER, shell_quote(str(data_path)), shell_quote(str(config_path))
    )
    if not shim_path.is_file() or read_text(shim_path) != expected_shim:
        return False
    stored_home = config.get("codex_home")
    if stored_home is not None and (
        not isinstance(stored_home, str) or stored_home != str(codex_home)
    ):
        return False
    launcher_lines = ["#!/usr/bin/env sh", LAUNCHER_MARKER]
    if isinstance(stored_home, str):
        launcher_lines.append("export CODEX_HOME={}".format(shell_quote(stored_home)))
    launcher_lines.append('exec {} "$@"'.format(shell_quote(codex_bin)))
    expected_launcher = "\n".join(launcher_lines) + "\n"
    launchers = [internal_launcher_path]
    if bool(config.get("alias_codex", False)):
        launchers.append(launcher_path)
    if any(
        not launcher.is_file() or read_text(launcher) != expected_launcher
        for launcher in launchers
    ):
        return False
    legacy_block = legacy_managed_block(bin_dir)
    rc_content = read_rc_bytes(rc_path)
    if bool(config.get("alias_codex", False)):
        if (
            rc_content.count(legacy_block) != 1
            or rc_content.count(LEGACY_BLOCK_START.encode("utf-8")) != 1
            or rc_content.count(LEGACY_BLOCK_END.encode("utf-8")) != 1
        ):
            return False
    elif legacy_block in rc_content:
        return False
    destination = skill_destination(codex_home, source_root)
    if destination.exists():
        marker = destination / ".codex-tmux-session-manager-installed"
        if (
            not destination.is_dir()
            or not marker.is_file()
            or marker.read_text(encoding="utf-8", errors="replace").strip() != TOOL
            or legacy_skill_digest(destination) != LEGACY_SKILL_TREE_SHA256
        ):
            return False
    elif check_skill:
        # A legacy direct install may not have copied the optional skill. The
        # requested update can create it after every existing artifact is proven.
        pass
    return True


def load_existing_config(path: Path, force: bool) -> Dict[str, object]:
    validate_path(path, "config")
    if not path.exists():
        return {}
    if not path.is_file():
        fail("config is not a regular file: {}".format(path))
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if not force:
            fail(
                "refusing to replace unreadable config {} (use --force): {}".format(
                    path, exc
                )
            )
        return {}
    # A manifest that identifies itself as v2 remains installer-owned even if
    # another field was corrupted. Do not let --force erase that evidence.
    if isinstance(config, dict) and config.get("installer_schema_version") == 2:
        return cast(Dict[str, object], config)
    if not isinstance(config, dict) or config.get("managed_by") != TOOL:
        if not force:
            fail(
                "refusing to replace unrecognized config {} (use --force)".format(path)
            )
        return {}
    if config.get("schema_version") != 1:
        if not force:
            fail(
                "refusing to replace unrecognized config {} (use --force)".format(path)
            )
        return {}
    return cast(Dict[str, object], config)


def skill_destination(codex_home: Path, source_root: Path) -> Path:
    if source_root.name != SKILL_NAME:
        fail(
            "skill source directory must be named {}: {}".format(
                SKILL_NAME, source_root
            )
        )
    return codex_home / "skills" / SKILL_NAME


def ensure_skill_replaceable(
    source_root: Path,
    codex_home: Path,
    manager_id: str,
    force: bool,
    allow_legacy: bool,
) -> Optional[Path]:
    destination = skill_destination(codex_home, source_root)
    validate_path(codex_home, "CODEX_HOME")
    validate_path(codex_home / "skills", "CODEX_HOME/skills")
    validate_path(destination, "skill destination")
    marker = destination / ".codex-tmux-session-manager-installed"
    validate_path(marker, "skill marker")
    if destination == source_root:
        return None
    expected_marker = scoped_marker(TOOL, manager_id)
    marker_value = (
        marker.read_text(encoding="utf-8", errors="replace").strip()
        if marker.is_file()
        else ""
    )
    if (
        destination.exists()
        and marker_value != expected_marker
        and not (allow_legacy and marker_value == TOOL)
        and not force
    ):
        fail(
            "refusing to replace unrecognized skill {} (use --force)".format(
                destination
            )
        )
    return destination


def install_skill(
    source_root: Path,
    destination: Path,
    manager_id: str,
    dry_run: bool,
    source_state: DirectoryState,
    rollback: Optional[Rollback] = None,
    expected_state: Optional[DirectoryState] = None,
) -> None:
    require_skill_source_state(source_root, source_state)
    if destination == source_root:
        print(
            terminal_safe(
                "skill source is already installed at {}; skipping copy".format(
                    destination
                )
            )
        )
        return
    if dry_run:
        require_optional_directory_state(
            destination, expected_state, "skill destination"
        )
        print(terminal_safe("would install skill to {}".format(destination)))
        return
    ensure_directory(destination.parent, "CODEX_HOME/skills")
    require_optional_directory_state(destination, expected_state, "skill destination")
    if expected_state is not None:
        if rollback is not None:
            rollback.register_created(destination, expected_state[0])
        require_directory_state(destination, expected_state, "skill destination")
        shutil.rmtree(destination)
        if rollback is not None:
            rollback.register_deleted(destination)
    else:
        require_optional_directory_state(destination, None, "skill destination")
    register_created = (
        (lambda identity: rollback.register_created(destination, identity))
        if rollback is not None
        else None
    )
    copy_skill_tree(source_root, destination, source_state, register_created)
    atomic_create_bytes(
        destination / ".codex-tmux-session-manager-installed",
        "{}\n".format(scoped_marker(TOOL, manager_id)).encode("utf-8"),
        0o600,
        "skill marker",
    )


def account_identity(codex_home: Path, config_dir: Path) -> Dict[str, object]:
    return {
        "uid": os.getuid(),
        "home": str(Path.home()),
        "codex_home": str(codex_home),
        "config_dir": str(config_dir),
    }


def validate_managed_path_layout(
    config_dir: Path, bin_dir: Path, codex_home: Path, rc_path: Path
) -> None:
    """Reject overlapping installer-owned destinations before locking or writing."""
    backup = rc_path.with_name(rc_path.name + ".codex-tmux-session-manager.bak")
    resources = (
        ("config_dir", config_dir),
        ("bin_dir", bin_dir),
        ("CODEX_HOME", codex_home),
        ("shell_rc", rc_path),
        ("shell_rc backup", backup),
    )
    for index, (left_label, left) in enumerate(resources):
        for right_label, right in resources[index + 1 :]:
            if paths_overlap(left, right):
                fail(
                    "managed paths overlap: {} ({}) and {} ({})".format(
                        left_label, left, right_label, right
                    )
                )


def main(argv: Optional[Sequence[str]] = None) -> int:
    require_supported_python()
    args = parser().parse_args(argv)
    if args.default_dir and not args.default_dir.expanduser().is_dir():
        fail("--default-dir is not a directory: {}".format(args.default_dir))
    if args.default_dir:
        default_directory = args.default_dir.expanduser().resolve()
        if default_directory in {Path(default_directory.anchor), Path.home().resolve()}:
            fail("refusing broad --default-dir path: {}".format(default_directory))

    script_dir = Path(__file__).resolve().parent
    skill_source_root = script_dir.parent
    skill_source_state = capture_skill_source_state(skill_source_root)
    source = script_dir / "codex_tmux.py"
    source_content = read_preflighted_skill_source_file(
        skill_source_root, Path("scripts") / "codex_tmux.py", skill_source_state
    )
    try:
        source_text = source_content.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail("runtime manager source is not UTF-8: {} ({})".format(source, exc))
    python_path = validated_executable_path(
        Path(sys.executable), "running Python interpreter"
    )
    python_bin = str(python_path)
    codex_bin = executable(args.codex_bin, "codex")
    tmux_bin = executable(args.tmux_bin, "tmux")
    require_supported_tmux(tmux_bin)
    config_dir = lexical_path(args.config_dir or default_config_dir(), "--config-dir")
    config_path = config_dir / "config.json"
    config_hint = load_existing_config(config_path, args.force)
    is_v2 = bool(config_hint) and config_hint.get("installer_schema_version") == 2
    if (
        bool(config_hint)
        and not is_v2
        and config_hint.get("installer_schema_version") is not None
    ):
        fail("unsupported installer_schema_version")
    if is_v2:
        # Validate the full manifest before using any of its stored paths.
        # --force is only for foreign targets, never for an owned v2 install.
        exact_v2_config(config_hint, config_dir)
    stored_bin = config_hint.get("bin_dir")
    stored_rc = config_hint.get("shell_rc")
    stored_home = config_hint.get("codex_home")
    if is_v2 and not all(
        isinstance(value, str) for value in (stored_bin, stored_rc, stored_home)
    ):
        fail("incomplete installer ownership manifest")
    codex_home_override = args.codex_home or (
        Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else None
    )
    requested_home = lexical_path(
        codex_home_override or Path.home() / ".codex", "--codex-home"
    )
    if is_v2:
        codex_home = lexical_path(Path(cast(str, stored_home)), "stored CODEX_HOME")
        bin_dir = lexical_path(Path(cast(str, stored_bin)), "stored bin_dir")
        rc_path = lexical_path(Path(cast(str, stored_rc)), "stored shell_rc")
        if args.codex_home is not None and requested_home != codex_home:
            fail("--codex-home conflicts with installer-owned CODEX_HOME")
        if (
            args.bin_dir is not None
            and lexical_path(args.bin_dir, "--bin-dir") != bin_dir
        ):
            fail("--bin-dir conflicts with installer-owned bin_dir")
        if (
            args.shell_rc is not None
            and lexical_path(args.shell_rc, "--shell-rc") != rc_path
        ):
            fail("--shell-rc conflicts with installer-owned shell_rc")
        if codex_home_override is not None and requested_home != codex_home:
            fail("CODEX_HOME conflicts with installer-owned CODEX_HOME")
    else:
        codex_home = requested_home
        bin_dir = lexical_path(
            args.bin_dir or Path.home() / ".local" / "bin", "--bin-dir"
        )
        rc_path = lexical_path(args.shell_rc or default_shell_rc(), "--shell-rc")
    data_path = config_dir / "codex_tmux.py"
    internal_launcher_path = config_dir / "codex_launcher.sh"
    shim_path = bin_dir / "codex-tmux"
    launcher_path = bin_dir / "codex-cli"
    home = Path.home().resolve()
    for label, directory in (
        ("--bin-dir", bin_dir),
        ("--config-dir", config_dir),
        ("--codex-home", codex_home),
    ):
        if directory == Path(directory.anchor) or directory == home:
            fail("refusing broad {} path: {}".format(label, directory))
    validate_managed_path_layout(config_dir, bin_dir, codex_home, rc_path)

    with operation_lock(
        config_dir, bin_dir, rc_path, codex_home, codex_home / "skills"
    ):
        # Check all paths before any resolve, creation, read, or write, then
        # check again inside every mutating helper immediately before use.
        for path, label in (
            (config_dir, "config directory"),
            (bin_dir, "bin directory"),
            (config_path, "config"),
            (data_path, "manager data"),
            (internal_launcher_path, "launcher"),
            (shim_path, "shim"),
            (launcher_path, "launcher"),
        ):
            validate_path(path, label)
        config_state = capture_optional_file_state(config_path, "config")
        existing_config = load_existing_config(config_path, args.force)
        require_optional_file_state(config_path, config_state, "config")
        if existing_config != config_hint:
            fail("installer config changed while acquiring locks; retry")

        current_identity = account_identity(codex_home, config_dir)
        authenticated_file_states: Dict[Path, FileState] = {}
        authenticated_skill_state: Optional[DirectoryState] = None
        if is_v2:
            for path, _digest, label in expected_v2_files(
                existing_config, config_dir, bin_dir
            ):
                authenticated_file_states[path] = capture_file_state(path, label)
            if isinstance(existing_config.get("skill_tree_sha256"), str):
                installed_skill = skill_destination(codex_home, script_dir.parent)
                authenticated_skill_state = capture_directory_state(
                    installed_skill, "skill destination"
                )
            validate_v2_install(
                existing_config,
                config_dir,
                bin_dir,
                rc_path,
                codex_home,
                script_dir.parent,
            )
            require_optional_file_state(config_path, config_state, "config")
            for path, state in authenticated_file_states.items():
                require_file_state(path, state, "installer artifact")
            if authenticated_skill_state is not None:
                require_directory_state(
                    skill_destination(codex_home, script_dir.parent),
                    authenticated_skill_state,
                    "skill destination",
                )
        old_manager_id = existing_config.get("manager_id")
        if isinstance(old_manager_id, str) and re.fullmatch(
            r"[A-Za-z0-9._-]{8,128}", old_manager_id
        ):
            manager_id = old_manager_id
        else:
            manager_id = str(uuid.uuid4())
        if (
            isinstance(old_manager_id, str)
            and not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", old_manager_id)
            and not args.force
        ):
            fail("existing manager_id is invalid (use --force to replace it)")
        validate_path(rc_path, "shell startup file")
        if rc_path.exists() and not rc_path.is_file():
            fail("shell startup path is not a regular file: {}".format(rc_path))
        rc_existed = rc_path.exists()
        existing_rc = read_rc_bytes(rc_path)
        rc_identity = file_identity(rc_path) if rc_existed else None
        require_rc_snapshot(rc_path, rc_existed, existing_rc, rc_identity)
        v1_config = bool(existing_config) and (
            existing_config.get("installer_schema_version") is None
        )
        v1_artifacts_proven = False
        if v1_config:
            legacy_paths: Tuple[Tuple[Path, str], ...] = (
                (data_path, "manager data"),
                (internal_launcher_path, "launcher"),
                (shim_path, "shim"),
            )
            if bool(existing_config.get("alias_codex", False)):
                legacy_paths += ((launcher_path, "launcher"),)
            authenticated_file_states = {
                path: capture_file_state(path, label) for path, label in legacy_paths
            }
            installed_skill = skill_destination(codex_home, script_dir.parent)
            if installed_skill.exists():
                authenticated_skill_state = capture_directory_state(
                    installed_skill, "skill destination"
                )
            v1_artifacts_proven = validate_legacy_install(
                existing_config,
                script_dir.parent,
                config_path,
                data_path,
                internal_launcher_path,
                shim_path,
                launcher_path,
                rc_path,
                bin_dir,
                codex_home,
                codex_bin,
                args.install_skill,
            )
            if not v1_artifacts_proven:
                fail(
                    "installer refuses modified, incomplete, or foreign legacy install"
                )
            require_optional_file_state(config_path, config_state, "config")
            for path, state in authenticated_file_states.items():
                require_file_state(path, state, "legacy installer artifact")
            if authenticated_skill_state is not None:
                require_directory_state(
                    installed_skill,
                    authenticated_skill_state,
                    "skill destination",
                )
        previous_block: Optional[bytes] = None
        if v1_artifacts_proven:
            previous_block = legacy_managed_block(bin_dir)
        elif is_v2 and config_hint.get("shell_rc_block_format") is None:
            previous_block = managed_block_body(bin_dir, manager_id)
        managed_alias_present = (
            block_markers(manager_id)[0].encode("utf-8") in existing_rc
            and block_markers(manager_id)[1].encode("utf-8") in existing_rc
        )
        legacy_alias_present = (
            previous_block is not None and previous_block in existing_rc
        )
        alias_enabled = (
            bool(
                existing_config.get(
                    "alias_codex", managed_alias_present or legacy_alias_present
                )
            )
            if args.alias_codex is None
            else args.alias_codex
        )
        remove_old_alias = not alias_enabled and bool(
            existing_config.get("alias_codex", False)
        )
        stored_prefix = existing_config.get("session_prefix")
        if (
            is_v2
            and args.session_prefix is not None
            and args.session_prefix != stored_prefix
        ):
            fail("--session-prefix conflicts with installer-owned session scope")
        session_prefix = args.session_prefix or str(stored_prefix or "codex")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", session_prefix):
            fail(
                "--session-prefix must be 1-40 letters, digits, underscores, or hyphens"
            )
        if alias_enabled and has_foreign_managed_block(existing_rc, manager_id):
            fail("{} contains another manager's alias block".format(rc_path))
        if (
            alias_enabled
            and outside_codex_override(
                existing_rc, managed_block(bin_dir, manager_id), previous_block
            )
            and not args.force_alias
        ):
            fail(
                "{} already defines codex outside this tool's managed block; use --force-alias".format(
                    rc_path
                )
            )
        if any(
            paths_same(Path(codex_bin), managed_path)
            for managed_path in (
                shim_path,
                data_path,
                internal_launcher_path,
                launcher_path,
            )
        ):
            fail(
                "--codex-bin must point to the official Codex executable, not this manager"
            )

        targets: Tuple[Tuple[Path, str, str], ...] = (
            (data_path, scoped_marker(MANAGER_MARKER, manager_id), "manager data"),
            (
                internal_launcher_path,
                scoped_marker(LAUNCHER_MARKER, manager_id),
                "launcher",
            ),
            (shim_path, scoped_marker(SHIM_MARKER, manager_id), "shim"),
        )
        if alias_enabled:
            targets += (
                (launcher_path, scoped_marker(LAUNCHER_MARKER, manager_id), "launcher"),
            )
        target_states: Dict[Path, Optional[FileState]] = {}
        for path, marker, label in targets:
            preflight_state = authenticated_file_states.get(path)
            if preflight_state is None:
                preflight_state = capture_optional_file_state(path, label)
            generic_marker = {
                "manager data": MANAGER_MARKER,
                "launcher": LAUNCHER_MARKER,
                "shim": SHIM_MARKER,
            }[label]
            generic_is_proven = v1_artifacts_proven
            if label == "shim" and path.exists():
                generic_is_proven = (
                    generic_is_proven
                    and str(data_path) in read_text(path)
                    and str(config_path) in read_text(path)
                )
            ensure_replaceable(
                path,
                marker,
                args.force,
                label,
                generic_marker if generic_is_proven else None,
            )
            require_optional_file_state(path, preflight_state, label)
            target_states[path] = preflight_state
        launcher_removal_state: Optional[FileState] = None
        if remove_old_alias:
            launcher_removal_state = authenticated_file_states.get(launcher_path)
            if launcher_removal_state is None:
                fail("missing authenticated legacy launcher state")
            require_file_state(launcher_path, launcher_removal_state, "launcher")
        skill_path: Optional[Path] = None
        skill_state: Optional[DirectoryState] = None
        adopt_legacy_skill = (
            v1_artifacts_proven and authenticated_skill_state is not None
        )
        if args.install_skill or adopt_legacy_skill:
            candidate_skill_path = skill_destination(codex_home, script_dir.parent)
            if candidate_skill_path != script_dir.parent:
                skill_state = authenticated_skill_state
                if skill_state is None and candidate_skill_path.exists():
                    skill_state = capture_directory_state(
                        candidate_skill_path, "skill destination"
                    )
            skill_path = ensure_skill_replaceable(
                script_dir.parent,
                codex_home,
                manager_id,
                args.force,
                v1_artifacts_proven,
            )
            if skill_path is not None:
                require_optional_directory_state(
                    skill_path, skill_state, "skill destination"
                )

        manager = manager_payload(source_text, manager_id)
        shim = '#!/bin/sh\n{}\nexec {} {} --config {} "$@"\n'.format(
            scoped_marker(SHIM_MARKER, manager_id),
            shell_quote(python_bin),
            shell_quote(str(data_path)),
            shell_quote(str(config_path)),
        )
        launcher_lines = [
            "#!/bin/sh",
            scoped_marker(LAUNCHER_MARKER, manager_id),
            "export CODEX_HOME={}".format(shell_quote(str(codex_home))),
            'exec {} "$@"'.format(shell_quote(codex_bin)),
        ]
        internal_launcher = "\n".join(launcher_lines) + "\n"
        artifact_hashes: Dict[str, str] = {
            "manager": content_digest(manager),
            "internal_launcher": content_digest(internal_launcher),
            "shim": content_digest(shim),
        }
        if alias_enabled:
            artifact_hashes["raw_launcher"] = content_digest(internal_launcher)
        dependency_hashes = {
            "python_binary": secure_dependency_digest(
                python_path, "running Python interpreter"
            ),
            "tmux_binary": secure_dependency_digest(Path(tmux_bin), "tmux executable"),
            "codex_binary": secure_dependency_digest(
                Path(codex_bin), "codex executable"
            ),
            "codex_launcher": artifact_hashes["internal_launcher"],
        }
        rc_new = updated_rc_bytes(
            existing_rc,
            managed_block(bin_dir, manager_id),
            previous_block,
            alias_enabled,
        )
        backup_path = rc_path.with_name(
            rc_path.name + ".codex-tmux-session-manager.bak"
        )
        declared_backup_digest = existing_config.get("shell_rc_backup_sha256")
        if not isinstance(declared_backup_digest, str):
            declared_backup_digest = None
        backup_state: Optional[FileState] = None
        legacy_install_base: Optional[bytes] = None
        if (
            declared_backup_digest is None
            and v1_artifacts_proven
            and bool(existing_config.get("alias_codex", False))
        ):
            validate_path(backup_path, "shell startup backup")
            if backup_path.is_file():
                backup_state = capture_file_state(backup_path, "shell startup backup")
                legacy_install_base = legacy_backup_install_base(
                    backup_state[1],
                    existing_rc,
                    legacy_managed_block(bin_dir),
                )
        if legacy_install_base is not None:
            if backup_state is None:
                fail("missing shell startup backup snapshot")
            require_file_state(backup_path, backup_state, "shell startup backup")
            declared_backup_digest = hashlib.sha256(backup_state[1]).hexdigest()
            rc_new = legacy_install_base + (
                managed_block(bin_dir, manager_id) if alias_enabled else b""
            )
        rc_changes = rc_new != existing_rc
        if declared_backup_digest is not None or (
            alias_enabled and rc_changes and rc_existed
        ):
            if backup_state is None:
                backup_state = capture_optional_file_state(
                    backup_path, "shell startup backup"
                )
            validate_rc_backup(backup_path, declared_backup_digest)
            require_optional_file_state(
                backup_path, backup_state, "shell startup backup"
            )
        # v0.1 wrote a backup whenever the RC file already existed, including
        # when it was empty.  Therefore an authenticated legacy alias install
        # with no backup is the old installer's created-from-absent case.
        legacy_created_rc = (
            v1_artifacts_proven
            and bool(existing_config.get("alias_codex", False))
            and backup_state is None
        )
        previous_created = (
            bool(existing_config.get("shell_rc_created", False)) or legacy_created_rc
        )
        rc_created = alias_enabled and (
            previous_created or (rc_changes and not rc_existed)
        )
        config: Dict[str, object] = {
            "schema_version": 1,
            "installer_schema_version": 2,
            "managed_by": TOOL,
            "manager_id": manager_id,
            "account_identity": current_identity,
            "tmux_binary": tmux_bin,
            "python_binary": python_bin,
            "codex_binary": codex_bin,
            "codex_launcher": str(internal_launcher_path),
            "session_prefix": session_prefix,
            "alias_codex": alias_enabled,
            "codex_home": str(codex_home),
            "bin_dir": str(bin_dir),
            "shell_rc": str(rc_path),
            "shell_rc_block_format": SHELL_RC_BLOCK_FORMAT,
            "shell_rc_created": rc_created,
            "artifact_hashes": artifact_hashes,
            "dependency_hashes": dependency_hashes,
        }
        if alias_enabled and rc_changes and rc_existed:
            config["shell_rc_backup_sha256"] = bytes_digest(existing_rc)
        elif alias_enabled and declared_backup_digest is not None:
            config["shell_rc_backup_sha256"] = declared_backup_digest
        if args.default_dir:
            config["default_directory"] = str(args.default_dir.expanduser().resolve())
        elif isinstance(existing_config.get("default_directory"), str):
            config["default_directory"] = existing_config["default_directory"]
        if skill_path is None and isinstance(
            existing_config.get("skill_tree_sha256"), str
        ):
            config["skill_tree_sha256"] = existing_config["skill_tree_sha256"]
        if rc_changes:
            require_rc_snapshot(rc_path, rc_existed, existing_rc, rc_identity)
        for path, _marker, label in targets:
            require_optional_file_state(path, target_states[path], label)
        require_optional_file_state(config_path, config_state, "config")
        if launcher_removal_state is not None:
            require_file_state(launcher_path, launcher_removal_state, "launcher")
        if skill_path is not None:
            require_optional_directory_state(
                skill_path, skill_state, "skill destination"
            )
        if backup_state is not None:
            require_file_state(backup_path, backup_state, "shell startup backup")
        if args.dry_run:
            print(terminal_safe("would write manager data to {}".format(data_path)))
            print(
                terminal_safe(
                    "would write Codex launcher to {}".format(internal_launcher_path)
                )
            )
            print(terminal_safe("would write shim to {}".format(shim_path)))
            if alias_enabled:
                print(
                    terminal_safe(
                        "would write raw Codex launcher to {}".format(launcher_path)
                    )
                )
            print(terminal_safe("would write config to {}".format(config_path)))
            if skill_path is not None:
                install_skill(
                    skill_source_root,
                    skill_path,
                    manager_id,
                    True,
                    skill_source_state,
                    expected_state=skill_state,
                )
        else:
            rollback = Rollback()
            try:
                for path, _marker, label in targets:
                    require_optional_file_state(path, target_states[path], label)
                    rollback.capture(path, label)
                    require_optional_file_state(path, target_states[path], label)
                require_optional_file_state(config_path, config_state, "config")
                rollback.capture(config_path, "config")
                require_optional_file_state(config_path, config_state, "config")
                if launcher_removal_state is not None:
                    require_file_state(
                        launcher_path, launcher_removal_state, "launcher"
                    )
                    rollback.capture(launcher_path, "launcher")
                    require_file_state(
                        launcher_path, launcher_removal_state, "launcher"
                    )
                if rc_changes:
                    require_rc_snapshot(rc_path, rc_existed, existing_rc, rc_identity)
                    rollback.capture(rc_path, "shell startup file")
                    require_rc_snapshot(rc_path, rc_existed, existing_rc, rc_identity)
                backup_will_mutate = rc_changes and (
                    (rc_existed and alias_enabled)
                    or (not alias_enabled and declared_backup_digest is not None)
                )
                if backup_will_mutate:
                    require_optional_file_state(
                        backup_path, backup_state, "shell startup backup"
                    )
                    rollback.capture(backup_path, "shell startup backup")
                    require_optional_file_state(
                        backup_path, backup_state, "shell startup backup"
                    )
                if skill_path is not None:
                    require_optional_directory_state(
                        skill_path, skill_state, "skill destination"
                    )
                    rollback.capture(skill_path, "skill destination")
                    require_optional_directory_state(
                        skill_path, skill_state, "skill destination"
                    )
                rollback.ensure_tracked_directory(config_dir, "config directory")
                rollback.ensure_tracked_directory(bin_dir, "bin directory")
                if rc_changes:
                    rollback.ensure_tracked_directory(
                        rc_path.parent, "shell startup directory"
                    )
                if skill_path is not None:
                    rollback.ensure_tracked_directory(
                        skill_path.parent, "CODEX_HOME/skills"
                    )
                ensure_directory(config_dir, "config directory")
                identity = write_file_state(
                    data_path,
                    manager.encode("utf-8"),
                    0o700,
                    "manager data",
                    target_states[data_path],
                )
                rollback.register_created(data_path, identity)
                identity = write_file_state(
                    internal_launcher_path,
                    internal_launcher.encode("utf-8"),
                    0o700,
                    "launcher",
                    target_states[internal_launcher_path],
                )
                rollback.register_created(internal_launcher_path, identity)
                identity = write_file_state(
                    shim_path,
                    shim.encode("utf-8"),
                    0o700,
                    "shim",
                    target_states[shim_path],
                )
                rollback.register_created(shim_path, identity)
                if alias_enabled:
                    identity = write_file_state(
                        launcher_path,
                        internal_launcher.encode("utf-8"),
                        0o700,
                        "launcher",
                        target_states[launcher_path],
                    )
                    rollback.register_created(launcher_path, identity)
                elif launcher_removal_state is not None:
                    require_file_state(
                        launcher_path, launcher_removal_state, "launcher"
                    )
                    launcher_path.unlink()
                    fsync_parent(launcher_path)
                    rollback.register_deleted(launcher_path)
                config_content = (
                    json.dumps(config, indent=2, sort_keys=True) + "\n"
                ).encode("utf-8")
                identity = write_file_state(
                    config_path,
                    config_content,
                    0o600,
                    "config",
                    config_state,
                )
                rollback.register_created(config_path, identity)
                current_config_state: FileState = (identity, config_content)
                backup_then_write_rc(
                    rc_path,
                    existing_rc,
                    rc_new,
                    False,
                    rc_existed,
                    rc_identity,
                    declared_backup_digest,
                    alias_enabled,
                    previous_created and not alias_enabled,
                    rollback,
                    backup_state,
                )
                if skill_path is not None:
                    install_skill(
                        skill_source_root,
                        skill_path,
                        manager_id,
                        False,
                        skill_source_state,
                        rollback,
                        skill_state,
                    )
                    config["skill_tree_sha256"] = tree_digest(skill_path)
                    config_content = (
                        json.dumps(config, indent=2, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    identity = write_file_state(
                        config_path,
                        config_content,
                        0o600,
                        "config",
                        current_config_state,
                    )
                    rollback.register_created(config_path, identity)
            except BaseException as original_error:
                try:
                    rollback.restore()
                except BaseException as restore_error:
                    raise RuntimeError(
                        "installation failed: {}; {}".format(
                            original_error, restore_error
                        )
                    ) from original_error
                raise
            finally:
                rollback.close()
        if args.dry_run:
            backup_then_write_rc(
                rc_path,
                existing_rc,
                rc_new,
                True,
                rc_existed,
                rc_identity,
                declared_backup_digest,
                alias_enabled,
                previous_created and not alias_enabled,
                None,
                backup_state,
            )
        print(
            terminal_safe(
                "{} complete; source file {}".format(
                    "dry run" if args.dry_run else "installation", source
                )
            )
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(terminal_safe("error: {}".format(exc)), file=sys.stderr)
        raise SystemExit(2)
