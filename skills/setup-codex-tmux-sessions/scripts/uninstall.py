#!/usr/bin/env python3
"""Remove files created by install.py, leaving user data alone by default."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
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
from pathlib import Path
from typing import Dict, Iterator, List, NoReturn, Optional, Sequence, Tuple, cast


TOOL = "codex-tmux-session-manager"
SKILL_NAME = "setup-codex-tmux-sessions"
MANAGER_MARKER = "# codex-tmux-session-manager: managed-manager"
SHIM_MARKER = "# codex-tmux-session-manager: managed-shim"
LAUNCHER_MARKER = "# codex-tmux-session-manager: managed-launcher"
LEGACY_BLOCK_START = "# >>> codex-tmux-session-manager >>>"
LEGACY_BLOCK_END = "# <<< codex-tmux-session-manager <<<"
SHELL_RC_BLOCK_FORMAT = "prefixed-separator-v1"
# Immutable pre-release migration manifests. These are hashes only: the
# superseded pre-release sources are deliberately not retained in release history.
LEGACY_MANAGER_PAYLOAD_SHA256 = (
    "b6da905a8aa1eca833fe4942840618a3f026775d81b3201f9f6f92cfb33d5fc7"
)
# The pre-release installer copied the skill source and then wrote the generic
# marker below.  This separate manifest intentionally omits filesystem modes:
# copytree preserves the source checkout's modes, which vary with checkout
# umask.  The value was calculated from the v0.1 git archive, not this tree.
LEGACY_SKILL_TREE_CONTENT_SHA256 = (
    "6f7d5c9b5f940efc813b79a694df321f995e64b4766c906f01cace8cbc477ee3"
)
SUPPORTED_HOMEBREW_PREFIXES = (
    Path("/opt/homebrew"),
    Path("/usr/local"),
    Path("/home/linuxbrew/.linuxbrew"),
)
REGISTRY_SCHEMA_VERSION = 1
REGISTRY_DIRECTORY_PREFIX = "sessions-"
REGISTRY_LOCK = ".lock"
MAX_REGISTRY_RECORD_BYTES = 16 * 1024
MAX_REGISTRY_RECORDS = 4096
MAX_REGISTRY_TEMP_FILES = 4096
MAX_REGISTRY_GATE_FILES = 4096
REGISTRY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
REGISTRY_RECORD_RE = re.compile(r"^r-([0-9a-f]+)\.json$")
REGISTRY_TEMP_RE = re.compile(r"^\.tmp-[1-9][0-9]*-[0-9a-f]{32}$")
REGISTRY_GATE_RE = re.compile(r"^\.gate-[0-9a-f]{32}$")
REGISTRY_GATE_STATES = {b"0", b"1", b"2"}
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
            raise ValueError("XDG_CONFIG_HOME must be an absolute path")
        return candidate / "codex-tmux"
    return Path.home() / ".config" / "codex-tmux"


class TerminalSafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "{}: error: {}\n".format(self.prog, terminal_safe(message)))


def parser() -> argparse.ArgumentParser:
    p = TerminalSafeArgumentParser(
        prog="uninstall.py", description="Uninstall the Codex tmux session manager."
    )
    p.add_argument(
        "--codex-home",
        type=Path,
        help="Expected installed CODEX_HOME; only accepted when it matches installer config.",
    )
    p.add_argument(
        "--shell-rc",
        type=Path,
        help="Expected installed shell startup file; must match installer config.",
    )
    p.add_argument(
        "--bin-dir",
        type=Path,
        help="Expected installed bin directory; must match installer config.",
    )
    p.add_argument(
        "--config-dir",
        type=Path,
        help="Config directory (defaults to XDG_CONFIG_HOME/codex-tmux).",
    )
    p.add_argument(
        "--purge",
        action="store_true",
        help="Deprecated compatibility option; the installer-owned config is removed.",
    )
    p.add_argument(
        "--remove-skill",
        action="store_true",
        help="Deprecated compatibility option; an installer-owned copied skill is removed.",
    )
    p.add_argument(
        "--stop-sessions",
        action="store_true",
        help="Stop tmux sessions with the configured prefix.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned changes without writing them.",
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


def descriptor_acl_error(descriptor: int) -> Optional[str]:
    """Return a fail-closed error for an unsafe macOS extended ACL."""
    if sys.platform != "darwin":
        return None
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        get_acl = library.acl_get_fd_np
        get_entry = library.acl_get_entry
        get_tag = library.acl_get_tag_type
        validate_acl = library.acl_valid
        free_acl = library.acl_free
    except (AttributeError, OSError):
        return "extended ACL validation is unavailable"
    get_acl.argtypes = (ctypes.c_int, ctypes.c_int)
    get_acl.restype = ctypes.c_void_p
    get_entry.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    )
    get_entry.restype = ctypes.c_int
    get_tag.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
    get_tag.restype = ctypes.c_int
    validate_acl.argtypes = (ctypes.c_void_p,)
    validate_acl.restype = ctypes.c_int
    free_acl.argtypes = (ctypes.c_void_p,)
    free_acl.restype = ctypes.c_int
    ctypes.set_errno(0)
    acl = get_acl(descriptor, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        return (
            None
            if ctypes.get_errno() == errno.ENOENT
            else "cannot inspect extended ACL"
        )
    problem: Optional[str] = None
    try:
        ctypes.set_errno(0)
        if validate_acl(acl) != 0:
            problem = "extended ACL is invalid"
        entry_id = 0  # ACL_FIRST_ENTRY
        entry_count = 0
        while problem is None:
            if entry_count >= 4096:
                problem = "extended ACL contains too many entries"
                break
            entry = ctypes.c_void_p()
            ctypes.set_errno(0)
            result = get_entry(acl, entry_id, ctypes.byref(entry))
            if result == 0:  # macOS reports success as zero.
                entry_count += 1
                tag = ctypes.c_int()
                if get_tag(entry, ctypes.byref(tag)) != 0:
                    problem = "cannot inspect extended ACL entry"
                elif tag.value == 1:  # ACL_EXTENDED_ALLOW
                    problem = "extended ACL grants additional access"
                elif tag.value != 2:  # ACL_EXTENDED_DENY
                    problem = "extended ACL contains an unsupported entry"
                entry_id = -1  # ACL_NEXT_ENTRY
            elif result == -1 and entry_id == -1 and ctypes.get_errno() == errno.EINVAL:
                break
            else:
                problem = "cannot enumerate extended ACL"
    finally:
        ctypes.set_errno(0)
        if free_acl(acl) != 0 and problem is None:
            problem = "cannot release extended ACL"
    return problem


def validate_descriptor_acl(descriptor: int, label: str) -> None:
    problem = descriptor_acl_error(descriptor)
    if problem is not None:
        fail("refusing {}: {}".format(label, problem))


def lexical_path(value: Path, label: str) -> Path:
    expanded = value.expanduser()
    if not expanded.is_absolute():
        fail("{} must be an absolute path".format(label))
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


def _safe_metadata(path: Path, label: str, require_directory: bool) -> bool:
    if not hasattr(os, "O_NOFOLLOW"):
        fail("secure {} validation is unavailable".format(label))
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    if require_directory:
        if not hasattr(os, "O_DIRECTORY"):
            fail("secure {} validation is unavailable".format(label))
        flags |= os.O_DIRECTORY
    try:
        descriptor = os.open(str(path), flags)
    except FileNotFoundError:
        return False
    except OSError as exc:
        fail("refusing unsafe {} path: {}".format(label, exc))
    try:
        metadata = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, label)
        if require_directory and not stat.S_ISDIR(metadata.st_mode):
            fail("{} path component is not a directory: {}".format(label, path))
        if metadata.st_uid not in (os.getuid(), 0):
            fail("refusing {} owned by another account: {}".format(label, path))
        writable_by_others = metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if writable_by_others and not (
            metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        ):
            fail("refusing {} writable by another account: {}".format(label, path))
    finally:
        os.close(descriptor)
    return True


def validate_path(path: Path, label: str, leaf_may_be_missing: bool = True) -> None:
    missing_seen = False
    components = list(_components(path))
    for index, component in enumerate(components):
        if missing_seen:
            continue
        if not _safe_metadata(component, label, index < len(components) - 1):
            missing_seen = True
            if index == len(components) - 1 and not leaf_may_be_missing:
                fail("{} does not exist: {}".format(label, path))
            continue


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
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        if component != path:
            if not hasattr(os, "O_DIRECTORY"):
                fail("secure {} validation is unavailable".format(label))
            flags |= os.O_DIRECTORY
        try:
            descriptor = os.open(str(component), flags)
        except OSError as exc:
            fail("cannot inspect {}: {}".format(label, exc))
        try:
            metadata = os.fstat(descriptor)
            validate_descriptor_acl(descriptor, label)
        finally:
            os.close(descriptor)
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
    if not stat.S_ISREG(metadata.st_mode) or not os.access(str(path), os.X_OK):
        fail("{} is not an executable file: {}".format(label, path))
    return path


def ensure_directory(path: Path, label: str, mode: int = 0o700) -> None:
    validate_path(path, label)
    if not path.exists():
        path.mkdir(parents=True, mode=mode, exist_ok=False)
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_dir():
        fail("{} is not a directory: {}".format(label, path))


def _normalized_parts(path: Path) -> Tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def safety_path_parts(path: Path) -> Tuple[str, ...]:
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
    """Return a stable canonical-path key plus an existing hard-link key."""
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
    return resource_lock_keys(path)[0]


@contextlib.contextmanager
def operation_lock(*resources: Path) -> Iterator[None]:
    fds: List[int] = []
    try:
        lock_root = Path("/tmp") / ".codex-tmux-session-manager-{}".format(os.getuid())
        if not lock_root.exists():
            try:
                lock_root.mkdir(mode=0o700)
            except FileExistsError:
                pass
        metadata = os.lstat(str(lock_root))
        _safe_metadata(lock_root, "installer lock root", True)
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
            fds.append(fd)
            metadata = os.fstat(fd)
            validate_descriptor_acl(fd, "installer lock")
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid not in (
                os.getuid(),
                0,
            ):
                fail("refusing unsafe installer lock {}".format(lock_path))
            if metadata.st_uid == os.getuid():
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        for fd in reversed(fds):
            os.close(fd)


def atomic_write_bytes(
    path: Path,
    content: bytes,
    mode: int,
    label: str,
    expected_identity: Optional[Tuple[int, int]] = None,
    expected_content: Optional[bytes] = None,
) -> Tuple[int, int]:
    ensure_directory(path.parent, label)
    validate_path(path, label)
    fd, temporary = tempfile.mkstemp(
        prefix=".{}-".format(path.name), dir=str(path.parent)
    )
    try:
        metadata = os.fstat(fd)
        identity = (metadata.st_dev, metadata.st_ino)
        validate_descriptor_acl(fd, label)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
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
        if fd >= 0:
            os.close(fd)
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


FileState = Tuple[Tuple[int, int], bytes]
DirectoryState = Tuple[Tuple[int, int], str]


class RegistryState:
    def __init__(
        self,
        path: Path,
        directory_name: str,
        parent_fd: int,
        directory_fd: int,
        lock_fd: int,
        directory_identity: Tuple[int, int],
        files: Dict[str, FileState],
        gate_fds: Dict[str, int],
        originally_present: bool,
    ) -> None:
        self.path = path
        self.directory_name = directory_name
        self.parent_fd = parent_fd
        self.directory_fd = directory_fd
        self.lock_fd = lock_fd
        self.directory_identity = directory_identity
        self.files = files
        self.gate_fds = gate_fds
        self.originally_present = originally_present
        self.removed = False

    @property
    def record_count(self) -> int:
        return sum(bool(REGISTRY_RECORD_RE.fullmatch(name)) for name in self.files)

    @property
    def temporary_count(self) -> int:
        return sum(bool(REGISTRY_TEMP_RE.fullmatch(name)) for name in self.files)

    @property
    def gate_count(self) -> int:
        return sum(bool(REGISTRY_GATE_RE.fullmatch(name)) for name in self.files)


def capture_file_state(path: Path, label: str) -> FileState:
    """Capture exact regular-file ownership state without following symlinks."""
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_file():
        fail("{} is not a regular file: {}".format(label, path))
    identity = file_identity(path)
    content = path.read_bytes()
    if not identity_matches(path, identity):
        fail("{} changed while it was inspected; retry".format(label))
    return identity, content


def require_file_state(path: Path, state: FileState, label: str) -> None:
    identity, content = state
    validate_path(path, label, leaf_may_be_missing=False)
    if (
        not path.is_file()
        or not identity_matches(path, identity)
        or path.read_bytes() != content
    ):
        fail("{} changed after ownership preflight; retry".format(label))


def capture_directory_state(path: Path, digest: str, label: str) -> DirectoryState:
    """Bind a validated directory digest to the exact directory inode."""
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_dir():
        fail("{} is not a directory: {}".format(label, path))
    identity = file_identity(path)
    if not identity_matches(path, identity):
        fail("{} changed while it was inspected; retry".format(label))
    return identity, digest


def require_directory_state(
    path: Path, state: DirectoryState, label: str, legacy: bool
) -> None:
    identity, expected_digest = state
    validate_path(path, label, leaf_may_be_missing=False)
    if not path.is_dir() or not identity_matches(path, identity):
        fail("{} changed after ownership preflight; retry".format(label))
    current_digest = legacy_tree_digest(path) if legacy else tree_digest(path)
    if current_digest != expected_digest or not identity_matches(path, identity):
        fail("{} changed after ownership preflight; retry".format(label))


def read_text(path: Path) -> str:
    if not path.exists():
        return ""
    # Keep every byte represented by the text encoding intact while editing a
    # shell startup file.  In particular, universal-newline translation would
    # turn unrelated CRLF bytes into LF bytes during alias removal.
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def read_rc_bytes(path: Path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def fsync_parent(path: Path) -> None:
    try:
        fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def registry_directory_name(manager_id: str, session_prefix: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", manager_id):
        fail("refusing invalid manager_id for session registry")
    if not REGISTRY_NAME_RE.fullmatch(session_prefix):
        fail("refusing invalid session_prefix for session registry")
    namespace = hashlib.sha256(
        (manager_id + "\x00" + session_prefix).encode("ascii")
    ).hexdigest()[:24]
    return "{}{}".format(REGISTRY_DIRECTORY_PREFIX, namespace)


def _registry_directory_open_flags() -> int:
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        fail("secure session registry directory operations are unavailable")
    return os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | os.O_DIRECTORY | os.O_NOFOLLOW


def _registry_file_open_flags() -> int:
    if not hasattr(os, "O_NOFOLLOW"):
        fail("secure session registry file operations are unavailable")
    return getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0) | os.O_NOFOLLOW


def _validate_registry_ancestor(metadata: os.stat_result, final: bool) -> None:
    mode = stat.S_IMODE(metadata.st_mode)
    owner = os.getuid()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid not in {0, owner}:
        fail("session registry parent path is unsafe")
    writable = bool(mode & 0o022)
    trusted_sticky = metadata.st_uid == 0 and bool(mode & stat.S_ISVTX)
    if writable and (final or not trusted_sticky):
        fail("session registry parent path is writable by another account")
    if final and metadata.st_uid != owner:
        fail("session registry parent directory has the wrong owner")


def _open_registry_parent(config_dir: Path) -> int:
    """Open config_dir component-by-component without following symlinks."""
    if not config_dir.is_absolute() or any(
        component in {".", ".."} for component in config_dir.parts
    ):
        fail("session registry config directory is not an absolute safe path")
    parts = config_dir.parts
    try:
        current_fd = os.open(config_dir.anchor, _registry_directory_open_flags())
    except OSError as exc:
        fail("cannot open session registry parent path: {}".format(exc))
    try:
        _validate_registry_ancestor(os.fstat(current_fd), final=len(parts) == 1)
        validate_descriptor_acl(current_fd, "session registry parent path")
        for index, component in enumerate(parts[1:]):
            try:
                next_fd = os.open(
                    component,
                    _registry_directory_open_flags(),
                    dir_fd=current_fd,
                )
            except OSError as exc:
                fail("session registry parent path is unsafe: {}".format(exc))
            os.close(current_fd)
            current_fd = next_fd
            validate_descriptor_acl(current_fd, "session registry parent path")
            _validate_registry_ancestor(
                os.fstat(current_fd), final=index == len(parts[1:]) - 1
            )
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def _registry_entry_identity(
    directory_fd: int, filename: str, label: str
) -> Tuple[int, int]:
    try:
        metadata = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as exc:
        fail("{} changed or is unsafe: {}".format(label, exc))
    return metadata.st_dev, metadata.st_ino


def _read_registry_file(directory_fd: int, filename: str, label: str) -> FileState:
    try:
        file_fd = os.open(
            filename,
            os.O_RDONLY | _registry_file_open_flags(),
            dir_fd=directory_fd,
        )
    except OSError as exc:
        fail("{} is unsafe: {}".format(label, exc))
    try:
        before = os.fstat(file_fd)
        validate_descriptor_acl(file_fd, label)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
            or before.st_size > MAX_REGISTRY_RECORD_BYTES
        ):
            fail(
                "{} must be a small current-user regular file with mode 0600 "
                "and one link".format(label)
            )
        chunks: List[bytes] = []
        remaining = MAX_REGISTRY_RECORD_BYTES + 1
        while remaining:
            chunk = os.read(file_fd, min(remaining, 4096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        after = os.fstat(file_fd)
        stable_fields = (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_nlink",
            "st_size",
        )
        if (
            len(content) > MAX_REGISTRY_RECORD_BYTES
            or len(content) != before.st_size
            or any(
                getattr(before, field) != getattr(after, field)
                for field in stable_fields
            )
            or _registry_entry_identity(directory_fd, filename, label)
            != (before.st_dev, before.st_ino)
        ):
            fail("{} changed while it was inspected; retry".format(label))
        return (before.st_dev, before.st_ino), content
    finally:
        os.close(file_fd)


def _registry_lock_state(directory_fd: int, lock_fd: int) -> FileState:
    metadata = os.fstat(lock_fd)
    validate_descriptor_acl(lock_fd, "session registry lock")
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_nlink != 1
        or metadata.st_size != 0
        or _registry_entry_identity(
            directory_fd, REGISTRY_LOCK, "session registry lock"
        )
        != (metadata.st_dev, metadata.st_ino)
    ):
        fail(
            "session registry lock must be an empty current-user regular file "
            "with mode 0600 and one link"
        )
    return (metadata.st_dev, metadata.st_ino), b""


def _logical_name_from_registry_filename(filename: str) -> str:
    match = REGISTRY_RECORD_RE.fullmatch(filename)
    if match is None:
        fail("session registry record filename is invalid: {}".format(filename))
    try:
        logical_name = bytes.fromhex(match.group(1)).decode("ascii")
    except (UnicodeError, ValueError) as exc:
        fail("session registry record filename is invalid: {}".format(exc))
    canonical = "r-{}.json".format(logical_name.encode("ascii").hex())
    if not REGISTRY_NAME_RE.fullmatch(logical_name) or filename != canonical:
        fail("session registry record filename is not canonical: {}".format(filename))
    return logical_name


def _validate_registry_record_path(value: str) -> None:
    try:
        encoded = os.fsencode(value)
    except UnicodeError as exc:
        fail("session registry record path is invalid: {}".format(exc))
    path = Path(value)
    if (
        not value
        or "\x00" in value
        or len(encoded) > 4096
        or not path.is_absolute()
        or path == Path(path.anchor)
        or str(path) != value
        or any(component in {".", ".."} for component in path.parts)
    ):
        fail("session registry record path is invalid")


def _decode_registry_record(
    content: bytes, manager_id: str, expected_name: str
) -> None:
    def reject_duplicate_keys(
        pairs: List[Tuple[str, object]],
    ) -> Dict[str, object]:
        result: Dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        decoded = json.loads(
            content.decode("utf-8"), object_pairs_hook=reject_duplicate_keys
        )
    except (UnicodeError, ValueError) as exc:
        fail("session registry record is not valid JSON: {}".format(exc))
    expected_keys = {
        "schema_version",
        "manager_id",
        "name",
        "path",
        "last_activity",
    }
    if not isinstance(decoded, dict) or set(decoded) != expected_keys:
        fail("session registry record has an unsupported schema")
    record = cast(Dict[str, object], decoded)
    if (
        type(record["schema_version"]) is not int
        or record["schema_version"] != REGISTRY_SCHEMA_VERSION
        or record["manager_id"] != manager_id
        or record["name"] != expected_name
        or not isinstance(record["path"], str)
        or type(record["last_activity"]) is not int
        or not 0 <= record["last_activity"] <= 2**63 - 1
    ):
        fail("session registry record failed manager, name, path, or time validation")
    _validate_registry_record_path(record["path"])


def _read_registry_gate(
    directory_fd: int,
    filename: str,
    existing_fd: Optional[int] = None,
) -> Tuple[int, FileState]:
    """Validate and non-blockingly lock one stale launch gate."""
    if not REGISTRY_GATE_RE.fullmatch(filename):
        fail("session launch gate filename is invalid: {}".format(filename))
    gate_fd = existing_fd
    acquired_here = gate_fd is None
    if gate_fd is None:
        try:
            gate_fd = os.open(
                filename,
                os.O_RDWR | _registry_file_open_flags(),
                dir_fd=directory_fd,
            )
        except OSError as exc:
            fail("session launch gate is unsafe: {}".format(exc))
    try:
        before = os.fstat(gate_fd)
        validate_descriptor_acl(gate_fd, "session launch gate")
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
            or before.st_size != 1
        ):
            fail(
                "session launch gate must be a one-byte current-user regular "
                "file with mode 0600 and one link"
            )
        if acquired_here:
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail("an active session launch is in progress; retry uninstall")
        os.lseek(gate_fd, 0, os.SEEK_SET)
        content = os.read(gate_fd, 2)
        after = os.fstat(gate_fd)
        stable_fields = (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_nlink",
            "st_size",
        )
        if (
            content not in REGISTRY_GATE_STATES
            or any(
                getattr(before, field) != getattr(after, field)
                for field in stable_fields
            )
            or _registry_entry_identity(directory_fd, filename, "session launch gate")
            != (before.st_dev, before.st_ino)
        ):
            fail("session launch gate changed or has an invalid state")
        return gate_fd, ((before.st_dev, before.st_ino), content)
    except BaseException:
        if acquired_here:
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
            finally:
                os.close(gate_fd)
        raise


def _snapshot_registry_files(
    directory_fd: int,
    lock_fd: int,
    manager_id: str,
    existing_gate_fds: Optional[Dict[str, int]] = None,
) -> Tuple[Dict[str, FileState], Dict[str, int]]:
    try:
        names = os.listdir(directory_fd)
    except OSError as exc:
        fail("cannot list session registry: {}".format(exc))
    if REGISTRY_LOCK not in names:
        fail("session registry lock is missing")
    files: Dict[str, FileState] = {
        REGISTRY_LOCK: _registry_lock_state(directory_fd, lock_fd)
    }
    gate_fds = dict(existing_gate_fds or {})
    acquired_gate_names: List[str] = []
    seen_gate_names: set[str] = set()
    record_count = 0
    temporary_count = 0
    gate_count = 0
    try:
        for filename in sorted(names):
            if filename == REGISTRY_LOCK:
                continue
            if REGISTRY_RECORD_RE.fullmatch(filename):
                record_count += 1
                if record_count > MAX_REGISTRY_RECORDS:
                    fail("session registry contains too many records")
                logical_name = _logical_name_from_registry_filename(filename)
                state = _read_registry_file(
                    directory_fd, filename, "session registry record"
                )
                _decode_registry_record(state[1], manager_id, logical_name)
                files[filename] = state
                continue
            if REGISTRY_TEMP_RE.fullmatch(filename):
                temporary_count += 1
                if temporary_count > MAX_REGISTRY_TEMP_FILES:
                    fail("session registry contains too many transient files")
                files[filename] = _read_registry_file(
                    directory_fd, filename, "session registry transient file"
                )
                continue
            if REGISTRY_GATE_RE.fullmatch(filename):
                gate_count += 1
                if gate_count > MAX_REGISTRY_GATE_FILES:
                    fail("session registry contains too many launch gates")
                seen_gate_names.add(filename)
                previous_fd = gate_fds.get(filename)
                gate_fd, gate_state = _read_registry_gate(
                    directory_fd, filename, previous_fd
                )
                if previous_fd is None:
                    gate_fds[filename] = gate_fd
                    acquired_gate_names.append(filename)
                files[filename] = gate_state
                continue
            fail("session registry contains an unknown entry: {}".format(filename))
        if set(gate_fds) != seen_gate_names:
            fail("session launch gate set changed after ownership preflight")
        return files, gate_fds
    except BaseException:
        for filename in reversed(acquired_gate_names):
            gate_fd = gate_fds.pop(filename)
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
            finally:
                os.close(gate_fd)
        raise


def _require_registry_directory(state: RegistryState) -> None:
    opened = os.fstat(state.directory_fd)
    validate_descriptor_acl(state.directory_fd, "session registry directory")
    try:
        entry = os.stat(
            state.directory_name,
            dir_fd=state.parent_fd,
            follow_symlinks=False,
        )
    except OSError as exc:
        fail("session registry directory changed or is unsafe: {}".format(exc))
    expected = state.directory_identity
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(entry.st_mode)
        or opened.st_uid != os.getuid()
        or entry.st_uid != os.getuid()
        or stat.S_IMODE(opened.st_mode) != 0o700
        or stat.S_IMODE(entry.st_mode) != 0o700
        or (opened.st_dev, opened.st_ino) != expected
        or (entry.st_dev, entry.st_ino) != expected
    ):
        fail(
            "session registry directory must remain current-user owned, mode 0700, "
            "and at its exact derived path"
        )


def require_registry_state(state: RegistryState, manager_id: str) -> None:
    if state.removed:
        fail("session registry was already removed")
    _require_registry_directory(state)
    current, current_gate_fds = _snapshot_registry_files(
        state.directory_fd,
        state.lock_fd,
        manager_id,
        state.gate_fds,
    )
    if current != state.files or current_gate_fds != state.gate_fds:
        fail("session registry changed after ownership preflight; retry")


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


def remove_registry_locked(state: RegistryState, manager_id: str) -> None:
    """Remove only one validated registry using its already-locked descriptors."""
    require_registry_state(state, manager_id)
    for filename in sorted(name for name in state.files if name != REGISTRY_LOCK):
        if REGISTRY_GATE_RE.fullmatch(filename):
            gate_fd = state.gate_fds.get(filename)
            if gate_fd is None:
                fail("session launch gate lock is missing")
            _gate_fd, current = _read_registry_gate(
                state.directory_fd, filename, gate_fd
            )
        else:
            current = _read_registry_file(
                state.directory_fd, filename, "session registry entry"
            )
        if current != state.files[filename]:
            fail("session registry entry changed immediately before removal")
        os.unlink(filename, dir_fd=state.directory_fd)
    _fsync_fd(state.directory_fd)
    try:
        remaining = os.listdir(state.directory_fd)
    except OSError as exc:
        fail("cannot verify emptied session registry: {}".format(exc))
    if remaining != [REGISTRY_LOCK]:
        fail("session registry changed while it was being removed; retry")
    if (
        _registry_lock_state(state.directory_fd, state.lock_fd)
        != state.files[REGISTRY_LOCK]
    ):
        fail("session registry lock changed immediately before removal")
    os.unlink(REGISTRY_LOCK, dir_fd=state.directory_fd)
    _fsync_fd(state.directory_fd)
    if os.listdir(state.directory_fd):
        fail("session registry received an entry while it was being removed; retry")
    _require_registry_directory(state)
    os.rmdir(state.directory_name, dir_fd=state.parent_fd)
    _fsync_fd(state.parent_fd)
    state.removed = True


@contextlib.contextmanager
def locked_session_registry(
    config_dir: Path,
    manager_id: str,
    session_prefix: str,
    expected_parent_identity: Tuple[int, int],
) -> Iterator[Optional[RegistryState]]:
    """Lock and validate the one registry bound to this manager and prefix."""
    config_dir = lexical_path(config_dir, "session registry config directory")
    directory_name = registry_directory_name(manager_id, session_prefix)
    registry_path = config_dir / directory_name
    if registry_path.parent != config_dir:
        fail("session registry escaped its config directory")
    parent_fd = _open_registry_parent(config_dir)
    parent_metadata = os.fstat(parent_fd)
    validate_descriptor_acl(parent_fd, "session registry parent")
    if (parent_metadata.st_dev, parent_metadata.st_ino) != expected_parent_identity:
        os.close(parent_fd)
        fail("session registry config directory identity changed; retry")
    directory_fd: Optional[int] = None
    lock_fd: Optional[int] = None
    gate_fds: Dict[str, int] = {}
    try:
        try:
            directory_fd = os.open(
                directory_name,
                _registry_directory_open_flags(),
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            yield None
            return
        directory_metadata = os.fstat(directory_fd)
        validate_descriptor_acl(directory_fd, "session registry directory")
        directory_identity = (
            directory_metadata.st_dev,
            directory_metadata.st_ino,
        )
        provisional = RegistryState(
            registry_path,
            directory_name,
            parent_fd,
            directory_fd,
            -1,
            directory_identity,
            {},
            {},
            True,
        )
        _require_registry_directory(provisional)
        try:
            lock_fd = os.open(
                REGISTRY_LOCK,
                os.O_RDWR | _registry_file_open_flags(),
                dir_fd=directory_fd,
            )
        except OSError as exc:
            fail("session registry lock is missing or unsafe: {}".format(exc))
        _registry_lock_state(directory_fd, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        _registry_lock_state(directory_fd, lock_fd)
        files, gate_fds = _snapshot_registry_files(directory_fd, lock_fd, manager_id)
        state = RegistryState(
            registry_path,
            directory_name,
            parent_fd,
            directory_fd,
            lock_fd,
            directory_identity,
            files,
            gate_fds,
            True,
        )
        yield state
    finally:
        for gate_fd in reversed(list(gate_fds.values())):
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
            finally:
                os.close(gate_fd)
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(parent_fd)


def has_marker(path: Path, marker: str) -> bool:
    try:
        return any(
            line.strip() == marker
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    except OSError:
        return False


def scoped_marker(marker: str, manager_id: str) -> str:
    return "{}:{}".format(marker, manager_id)


def block_markers(manager_id: str) -> Tuple[str, str]:
    return (
        "# >>> {}:{} >>>".format(TOOL, manager_id),
        "# <<< {}:{} <<<".format(TOOL, manager_id),
    )


def managed_block_body(bin_dir: Path, manager_id: str) -> bytes:
    start, end = block_markers(manager_id)
    manager = "'{}'".format(str(bin_dir / "codex-tmux").replace("'", "'\"'\"'"))
    launcher = "'{}'".format(str(bin_dir / "codex-cli").replace("'", "'\"'\"'"))
    return "{}\nalias codex={}\nalias codex-cli={}\n{}\n".format(
        start, manager, launcher, end
    ).encode("utf-8")


def managed_block(bin_dir: Path, manager_id: str) -> bytes:
    return b"\n" + managed_block_body(bin_dir, manager_id)


def legacy_managed_block(bin_dir: Path) -> bytes:
    manager = "'{}'".format(str(bin_dir / "codex-tmux").replace("'", "'\"'\"'"))
    launcher = "'{}'".format(str(bin_dir / "codex-cli").replace("'", "'\"'\"'"))
    return "{}\nalias codex={}\nalias codex-cli={}\n{}\n".format(
        LEGACY_BLOCK_START, manager, launcher, LEGACY_BLOCK_END
    ).encode("utf-8")


def require_exact_alias_block(
    content: bytes, expected_block: bytes, start: str, end: str
) -> None:
    """Accept exactly one complete, byte-for-byte managed alias block."""
    if (
        content.count(expected_block) != 1
        or sum(line == start.encode("utf-8") for line in content.splitlines()) != 1
        or sum(line == end.encode("utf-8") for line in content.splitlines()) != 1
    ):
        fail(
            "refusing uninstall: expected managed alias block is modified, missing, or duplicated"
        )


def require_unchanged_rc(
    path: Path,
    snapshot: bytes,
    snapshot_identity: Tuple[int, int],
    expected_block: bytes,
    start: str,
    end: str,
) -> bytes:
    if not path.is_file() or not identity_matches(path, snapshot_identity):
        fail("shell startup file changed during uninstall; retry")
    current = read_rc_bytes(path)
    if current != snapshot:
        fail("shell startup file changed during uninstall; retry")
    require_exact_alias_block(current, expected_block, start, end)
    return current


def owned_config(path: Path) -> Optional[Dict[str, object]]:
    validate_path(path, "config")
    if not path.exists() or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("managed_by") != TOOL
        or value.get("schema_version") != 1
    ):
        return None
    return cast(Dict[str, object], value)


def content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def secure_dependency_digest(path: Path, label: str) -> str:
    """Hash a trusted executable by stable no-follow descriptor identity."""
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
        validate_descriptor_acl(descriptor, label)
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
        try:
            path_metadata = os.lstat(path)
        except OSError as exc:
            fail("{} changed while hashing: {} ({})".format(label, path, exc))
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


def validate_owned_backup(path: Path, expected_digest: str) -> None:
    validate_path(path, "shell startup backup", leaf_may_be_missing=False)
    if not path.is_file():
        fail("uninstall refuses non-file shell startup backup: {}".format(path))
    if file_digest(path) != expected_digest:
        fail("uninstall refuses modified shell startup backup: {}".format(path))


def legacy_backup_install_base(
    backup_content: bytes, installed_content: bytes, legacy_block: bytes
) -> Optional[bytes]:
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
    records: List[Tuple[str, bytes, int, bytes]],
) -> None:
    """Collect one installed tree without dereferencing an internal link."""
    for entry in sorted(os.scandir(directory_fd), key=lambda item: item.name):
        child_relative = relative / entry.name
        display_path = root / child_relative
        metadata = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in skill destination: {}".format(display_path))
        relative_name = str(child_relative).replace(os.sep, "/")
        if stat.S_ISDIR(metadata.st_mode):
            child_fd = os.open(
                entry.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            try:
                opened = os.fstat(child_fd)
                validate_descriptor_acl(child_fd, "skill destination")
                if not stat.S_ISDIR(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail(
                        "skill destination changed while hashing: {}".format(
                            display_path
                        )
                    )
                records.append(
                    (
                        relative_name,
                        b"d",
                        stat.S_IMODE(opened.st_mode),
                        b"",
                    )
                )
                _collect_tree_entries(child_fd, root, child_relative, records)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(metadata.st_mode):
            child_fd = os.open(
                entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            try:
                opened = os.fstat(child_fd)
                validate_descriptor_acl(child_fd, "skill destination")
                if not stat.S_ISREG(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail(
                        "skill destination changed while hashing: {}".format(
                            display_path
                        )
                    )
                content = _read_regular_file_descriptor(child_fd)
                after = os.fstat(child_fd)
                if not stat.S_ISREG(after.st_mode) or (
                    after.st_dev,
                    after.st_ino,
                ) != (opened.st_dev, opened.st_ino):
                    fail(
                        "skill destination changed while hashing: {}".format(
                            display_path
                        )
                    )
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
            fail("refusing special file in skill destination: {}".format(display_path))


def _tree_records(path: Path) -> List[Tuple[str, bytes, int, bytes]]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        fail("safe tree inspection is unavailable on this platform")
    root_fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        validate_descriptor_acl(root_fd, "skill destination")
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            fail("skill destination is not a directory: {}".format(path))
        records: List[Tuple[str, bytes, int, bytes]] = []
        _collect_tree_entries(root_fd, path, Path(), records)
    finally:
        os.close(root_fd)
    return sorted(records, key=lambda record: record[0])


def tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for relative, kind, mode, content in _tree_records(path):
        digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
        digest.update("{:04o}".format(mode).encode("ascii") + b"\0")
        if kind == b"f":
            digest.update(content)
    return digest.hexdigest()


def legacy_tree_digest(path: Path) -> str:
    """Digest the immutable pre-release skill image without filesystem modes."""
    digest = hashlib.sha256()
    for relative, kind, _mode, content in _tree_records(path):
        digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
        if kind == b"f":
            digest.update(content)
    return digest.hexdigest()


def legacy_manager_digests() -> set[str]:
    """Accept only the immutable pre-release manager payload."""
    return {LEGACY_MANAGER_PAYLOAD_SHA256}


class Snapshot:
    def __init__(
        self,
        path: Path,
        backup: Optional[Path],
        is_directory: bool,
        original_identity: Optional[Tuple[int, int]] = None,
        registry_files: Optional[Dict[str, bytes]] = None,
        registry_parent_identity: Optional[Tuple[int, int]] = None,
    ) -> None:
        self.path = path
        self.backup = backup
        self.is_directory = is_directory
        self.original_identity = original_identity
        self.registry_files = registry_files
        self.registry_parent_identity = registry_parent_identity
        self.mutation_identity: Optional[Tuple[int, int]] = None
        self.deleted = False


class Rollback:
    """Snapshot every planned mutation and restore it after an in-process error."""

    def __init__(self) -> None:
        self._snapshots: List[Snapshot] = []
        self._restore_failures: List[Tuple[Path, BaseException]] = []
        self._replacement_lock_fds: List[int] = []
        self._temporary = Path(
            tempfile.mkdtemp(prefix="{}-uninstall-rollback-".format(TOOL))
        ).resolve(strict=True)
        temporary_fd = os.open(str(self._temporary), _registry_directory_open_flags())
        try:
            os.fchmod(temporary_fd, 0o700)
            validate_descriptor_acl(temporary_fd, "rollback temporary directory")
            metadata = os.fstat(temporary_fd)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700
            ):
                fail("refusing unsafe rollback temporary directory")
        except BaseException:
            os.close(temporary_fd)
            try:
                os.rmdir(self._temporary)
            except OSError:
                pass
            raise
        else:
            os.close(temporary_fd)

    def capture(self, path: Path, label: str) -> None:
        validate_path(path, label)
        backup: Optional[Path] = None
        is_directory = False
        if path.exists():
            metadata = os.lstat(str(path))
            if stat.S_ISLNK(metadata.st_mode):
                fail("refusing symlink in {} path: {}".format(label, path))
            is_directory = stat.S_ISDIR(metadata.st_mode)
            backup = self._temporary / str(len(self._snapshots))
            if is_directory:
                shutil.copytree(path, backup, symlinks=True, copy_function=shutil.copy2)
                _tree_records(backup)
            else:
                shutil.copy2(path, backup)
                capture_file_state(backup, "rollback backup")
        original_identity = file_identity(path) if path.exists() else None
        self._snapshots.append(
            Snapshot(path, backup, is_directory, original_identity=original_identity)
        )

    def capture_registry(self, state: RegistryState, manager_id: str) -> None:
        """Back up validated registry bytes without reopening its path."""
        if not state.originally_present:
            fail("refusing to snapshot an installer-created session registry")
        require_registry_state(state, manager_id)
        backup = self._temporary / str(len(self._snapshots))
        backup.mkdir(mode=0o700)
        backup.chmod(0o700)
        backup_fd = os.open(str(backup), _registry_directory_open_flags())
        try:
            validate_descriptor_acl(backup_fd, "rollback registry backup")
            backup_metadata = os.fstat(backup_fd)
            if (
                not stat.S_ISDIR(backup_metadata.st_mode)
                or backup_metadata.st_uid != os.getuid()
                or stat.S_IMODE(backup_metadata.st_mode) != 0o700
            ):
                fail("refusing unsafe rollback registry backup")
            for filename, (_identity, content) in sorted(state.files.items()):
                fd = os.open(
                    filename,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=backup_fd,
                )
                try:
                    os.fchmod(fd, 0o600)
                    validate_descriptor_acl(fd, "rollback registry backup file")
                    offset = 0
                    while offset < len(content):
                        written = os.write(fd, content[offset:])
                        if written <= 0:
                            fail("could not snapshot session registry")
                        offset += written
                    os.fsync(fd)
                finally:
                    os.close(fd)
            _fsync_fd(backup_fd)
        finally:
            os.close(backup_fd)
        parent_metadata = os.fstat(state.parent_fd)
        self._snapshots.append(
            Snapshot(
                state.path,
                backup,
                True,
                original_identity=state.directory_identity,
                registry_files={
                    name: content for name, (_identity, content) in state.files.items()
                },
                registry_parent_identity=(
                    parent_metadata.st_dev,
                    parent_metadata.st_ino,
                ),
            )
        )

    def _restore_registry(self, snapshot: Snapshot) -> None:
        """Atomically republish a complete registry under a replacement lock."""
        files = snapshot.registry_files
        parent_identity = snapshot.registry_parent_identity
        if files is None or parent_identity is None or files.get(REGISTRY_LOCK) != b"":
            fail("session registry rollback snapshot is incomplete")
        path = snapshot.path
        if not re.fullmatch(r"sessions-[0-9a-f]{24}", path.name):
            fail("session registry rollback path is invalid")
        parent_fd = _open_registry_parent(path.parent)
        staged_fd: Optional[int] = None
        replacement_lock_fd: Optional[int] = None
        staged_name: Optional[str] = None
        created_names: List[str] = []
        published = False
        try:
            parent_metadata = os.fstat(parent_fd)
            if (parent_metadata.st_dev, parent_metadata.st_ino) != parent_identity:
                fail("session registry rollback parent changed; retry")
            for _attempt in range(128):
                candidate = ".registry-restore-{}".format(os.urandom(16).hex())
                try:
                    os.mkdir(candidate, mode=0o700, dir_fd=parent_fd)
                    staged_name = candidate
                    break
                except FileExistsError:
                    continue
            if staged_name is None:
                fail("could not allocate a private session registry rollback path")
            staged_fd = os.open(
                staged_name,
                _registry_directory_open_flags(),
                dir_fd=parent_fd,
            )
            os.fchmod(staged_fd, 0o700)
            validate_descriptor_acl(staged_fd, "rollback staged registry")
            replacement_lock_fd = os.open(
                REGISTRY_LOCK,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | _registry_file_open_flags(),
                0o600,
                dir_fd=staged_fd,
            )
            created_names.append(REGISTRY_LOCK)
            os.fchmod(replacement_lock_fd, 0o600)
            validate_descriptor_acl(
                replacement_lock_fd, "rollback replacement registry lock"
            )
            fcntl.flock(replacement_lock_fd, fcntl.LOCK_EX)
            for filename, content in sorted(files.items()):
                if filename == REGISTRY_LOCK:
                    continue
                if not (
                    REGISTRY_RECORD_RE.fullmatch(filename)
                    or REGISTRY_TEMP_RE.fullmatch(filename)
                    or REGISTRY_GATE_RE.fullmatch(filename)
                ):
                    fail("session registry rollback filename is invalid")
                if len(content) > MAX_REGISTRY_RECORD_BYTES or (
                    REGISTRY_GATE_RE.fullmatch(filename)
                    and content not in REGISTRY_GATE_STATES
                ):
                    fail("session registry rollback content is invalid")
                descriptor = os.open(
                    filename,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _registry_file_open_flags(),
                    0o600,
                    dir_fd=staged_fd,
                )
                created_names.append(filename)
                try:
                    os.fchmod(descriptor, 0o600)
                    validate_descriptor_acl(descriptor, "rollback registry file")
                    offset = 0
                    while offset < len(content):
                        written = os.write(descriptor, content[offset:])
                        if written <= 0:
                            fail("could not restore session registry")
                        offset += written
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            _fsync_fd(staged_fd)
            try:
                os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                fail("concurrent session registry replacement preserved")
            os.rename(
                staged_name,
                path.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            published = True
            _fsync_fd(parent_fd)
            self._replacement_lock_fds.append(replacement_lock_fd)
            replacement_lock_fd = None
        finally:
            if replacement_lock_fd is not None:
                try:
                    fcntl.flock(replacement_lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(replacement_lock_fd)
            if not published and staged_fd is not None:
                for filename in reversed(created_names):
                    try:
                        os.unlink(filename, dir_fd=staged_fd)
                    except FileNotFoundError:
                        pass
            if staged_fd is not None:
                os.close(staged_fd)
            if not published and staged_name is not None:
                try:
                    os.rmdir(staged_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
            os.close(parent_fd)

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

    def restore(self) -> None:
        for snapshot in reversed(self._snapshots):
            path = snapshot.path
            backup = snapshot.backup
            try:
                if snapshot.mutation_identity is None and not snapshot.deleted:
                    if snapshot.original_identity is None and path.exists():
                        self._restore_failures.append(
                            (path, RuntimeError("concurrently created path preserved"))
                        )
                    elif (
                        snapshot.original_identity is not None
                        and not identity_matches(path, snapshot.original_identity)
                    ):
                        self._restore_failures.append(
                            (path, RuntimeError("concurrently changed path preserved"))
                        )
                    continue
                validate_path(path, "rollback destination")
                if path.exists():
                    if snapshot.mutation_identity is None or not identity_matches(
                        path, snapshot.mutation_identity
                    ):
                        self._restore_failures.append(
                            (path, RuntimeError("concurrent replacement preserved"))
                        )
                        continue
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                if backup is not None:
                    ensure_directory(path.parent, "rollback destination")
                    if snapshot.registry_files is not None:
                        self._restore_registry(snapshot)
                    elif snapshot.is_directory:
                        shutil.copytree(
                            backup, path, symlinks=True, copy_function=shutil.copy2
                        )
                        _tree_records(path)
                    else:
                        shutil.copy2(backup, path)
                        capture_file_state(path, "rollback destination")
            except BaseException as exc:
                self._restore_failures.append((path, exc))
        if self._restore_failures:
            failures = "; ".join(
                "{} ({})".format(path, exc) for path, exc in self._restore_failures
            )
            print(
                terminal_safe(
                    "rollback incomplete; recovery backups retained at {}: {}".format(
                        self._temporary, failures
                    )
                ),
                file=sys.stderr,
            )

    def close(self) -> None:
        for descriptor in reversed(self._replacement_lock_fds):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        self._replacement_lock_fds.clear()
        if self._restore_failures:
            return
        shutil.rmtree(self._temporary, ignore_errors=True)


def exact_v2_config(
    config: Dict[str, object], config_dir: Path, codex_home: Path
) -> None:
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
        fail("uninstall refuses malformed schema v2 config")
    if (
        type(config.get("installer_schema_version")) is not int
        or config.get("installer_schema_version") != 2
        or type(config.get("schema_version")) is not int
        or config.get("schema_version") != 1
        or config.get("managed_by") != TOOL
    ):
        fail("uninstall refuses malformed schema v2 config")
    if not isinstance(config.get("alias_codex"), bool):
        fail("uninstall refuses malformed schema v2 config")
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
            fail("uninstall refuses malformed schema v2 config")
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", cast(str, config["manager_id"])):
        fail("uninstall refuses malformed schema v2 config")
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", cast(str, config["session_prefix"])
    ):
        fail("uninstall refuses malformed schema v2 config")
    if config["codex_launcher"] != str(
        config_dir.resolve(strict=False) / "codex_launcher.sh"
    ):
        fail("uninstall refuses malformed schema v2 config")
    has_python_binary = "python_binary" in config
    has_dependency_hashes = "dependency_hashes" in config
    if has_python_binary != has_dependency_hashes:
        fail("uninstall refuses malformed schema v2 config")
    if has_python_binary and (
        not isinstance(config["python_binary"], str)
        or not Path(config["python_binary"]).is_absolute()
    ):
        fail("uninstall refuses malformed schema v2 config")
    identity = config.get("account_identity")
    if not isinstance(identity, dict) or set(identity) != {
        "uid",
        "home",
        "codex_home",
        "config_dir",
    }:
        fail("uninstall refuses malformed schema v2 config")
    if type(identity.get("uid")) is not int or any(
        not isinstance(identity.get(name), str)
        for name in ("home", "codex_home", "config_dir")
    ):
        fail("uninstall refuses malformed schema v2 config")
    expected_identity = {
        "uid": os.getuid(),
        "home": str(Path.home()),
        "codex_home": str(codex_home),
        "config_dir": str(config_dir),
    }
    if identity != expected_identity:
        fail("uninstall refuses changed installer identity or scope")
    hashes = config.get("artifact_hashes")
    if not isinstance(hashes, dict):
        fail("uninstall refuses malformed schema v2 config")
    wanted = {"manager", "internal_launcher", "shim"}
    if bool(config["alias_codex"]):
        wanted.add("raw_launcher")
    if set(hashes) != wanted or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in hashes.values()
    ):
        fail("uninstall refuses malformed schema v2 config")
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
            fail("uninstall refuses malformed schema v2 config")
    if "skill_tree_sha256" in config and (
        not isinstance(config["skill_tree_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", config["skill_tree_sha256"])
    ):
        fail("uninstall refuses malformed schema v2 config")
    if "default_directory" in config and not isinstance(
        config["default_directory"], str
    ):
        fail("uninstall refuses malformed schema v2 config")
    if "shell_rc_block_format" in config and (
        config["shell_rc_block_format"] != SHELL_RC_BLOCK_FORMAT
    ):
        fail("uninstall refuses malformed schema v2 config")
    if "shell_rc_backup_sha256" in config and (
        not isinstance(config["shell_rc_backup_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", config["shell_rc_backup_sha256"])
    ):
        fail("uninstall refuses malformed schema v2 config")
    if "shell_rc_created" in config and not isinstance(
        config["shell_rc_created"], bool
    ):
        fail("uninstall refuses malformed schema v2 config")


def exact_legacy_config(config: Dict[str, object], config_dir: Path) -> None:
    """Validate the complete immutable v0.1 manifest before using any hint."""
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
    if set(config) - required - optional or not required.issubset(config):
        fail("uninstall refuses malformed legacy config")
    if (
        type(config.get("schema_version")) is not int
        or config.get("schema_version") != 1
        or config.get("managed_by") != TOOL
        or not isinstance(config.get("alias_codex"), bool)
        or not isinstance(config.get("manager_id"), str)
        or not re.fullmatch(
            r"[A-Za-z0-9._-]{8,128}", cast(str, config.get("manager_id"))
        )
        or not isinstance(config.get("tmux_binary"), str)
        or not isinstance(config.get("session_prefix"), str)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}",
            cast(str, config.get("session_prefix")),
        )
        or config.get("codex_launcher") != str(config_dir / "codex_launcher.sh")
        or ("codex_home" in config and not isinstance(config.get("codex_home"), str))
        or (
            "default_directory" in config
            and not isinstance(config.get("default_directory"), str)
        )
    ):
        fail("uninstall refuses malformed legacy config")


def expected_v2_files(
    config: Dict[str, object], config_dir: Path, bin_dir: Path, manager_id: str
) -> Tuple[Tuple[Path, str, str], ...]:
    hashes = cast(Dict[str, object], config["artifact_hashes"])
    files: Tuple[Tuple[Path, str, str], ...] = (
        (config_dir / "codex_tmux.py", cast(str, hashes["manager"]), "manager data"),
        (
            config_dir / "codex_launcher.sh",
            cast(str, hashes["internal_launcher"]),
            "launcher",
        ),
        (bin_dir / "codex-tmux", cast(str, hashes["shim"]), "shim"),
    )
    if bool(config["alias_codex"]):
        files += (
            (bin_dir / "codex-cli", cast(str, hashes["raw_launcher"]), "launcher"),
        )
    return files


def require_v2_artifacts(
    config: Dict[str, object], config_dir: Path, bin_dir: Path, manager_id: str
) -> Tuple[Tuple[Path, str, FileState], ...]:
    """Verify every v2 artifact's immutable bytes and scoped ownership marker."""
    markers = {
        "manager data": scoped_marker(MANAGER_MARKER, manager_id),
        "launcher": scoped_marker(LAUNCHER_MARKER, manager_id),
        "shim": scoped_marker(SHIM_MARKER, manager_id),
    }
    expected_files: List[Tuple[Path, str, FileState]] = []
    for path, digest, label in expected_v2_files(
        config, config_dir, bin_dir, manager_id
    ):
        state = capture_file_state(path, label)
        content = state[1]
        marker_count = sum(
            line.strip() == markers[label]
            for line in content.decode("utf-8", errors="replace").splitlines()
        )
        if marker_count != 1 or hashlib.sha256(content).hexdigest() != digest:
            fail(
                "refusing uninstall: expected {} is missing, modified, or foreign: {}".format(
                    label, path
                )
            )
        require_file_state(path, state, label)
        expected_files.append((path, label, state))
    return tuple(expected_files)


def validate_managed_path_separation(
    config_dir: Path, bin_dir: Path, codex_home: Path, rc_path: Path
) -> None:
    """Reject manifests whose managed roots could delete one another's data."""
    paths = (
        ("config_dir", config_dir),
        ("bin_dir", bin_dir),
        ("codex_home", codex_home),
        ("shell_rc", rc_path),
        (
            "shell_backup",
            rc_path.with_name(rc_path.name + ".codex-tmux-session-manager.bak"),
        ),
    )
    for index, (left_label, left) in enumerate(paths):
        for right_label, right in paths[index + 1 :]:
            if paths_overlap(left, right):
                fail(
                    "uninstall refuses overlapping managed paths: {} and {}".format(
                        left_label, right_label
                    )
                )


def stop_sessions(
    config_path: Path,
    data_path: Path,
    manager_id: str,
    python_path: Path,
    expected_python_digest: Optional[str],
    dry_run: bool,
) -> bool:
    validate_path(data_path, "manager data")
    if not data_path.is_file() or not has_marker(
        data_path, scoped_marker(MANAGER_MARKER, manager_id)
    ):
        print(
            "cannot stop sessions: installed manager is missing or unrecognized",
            file=sys.stderr,
        )
        return False
    python_binary = validated_executable_path(
        python_path, "installed manager Python interpreter"
    )
    if (
        expected_python_digest is not None
        and secure_dependency_digest(
            python_binary, "installed manager Python interpreter"
        )
        != expected_python_digest
    ):
        fail("installed manager Python interpreter hash does not match the manifest")
    base = [str(python_binary), "-I", str(data_path), "--config", str(config_path)]
    if dry_run:
        listed = subprocess.run(
            base + ["list", "--json"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if listed.returncode != 0:
            print(
                terminal_safe(
                    "cannot preview sessions: {}".format(listed.stderr.strip())
                ),
                file=sys.stderr,
            )
            return False
        try:
            sessions = json.loads(listed.stdout)
        except json.JSONDecodeError:
            print(
                "cannot preview sessions: manager returned invalid JSON",
                file=sys.stderr,
            )
            return False
        for session in sessions if isinstance(sessions, list) else []:
            if isinstance(session, dict) and isinstance(session.get("name"), str):
                print(
                    terminal_safe(
                        "would stop managed tmux session {}".format(session["name"])
                    )
                )
        return True
    stopped = subprocess.run(base + ["stop-all", "--yes"], text=True, check=False)
    if stopped.returncode != 0:
        print("session shutdown failed; uninstall was aborted", file=sys.stderr)
        return False
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    require_supported_python()
    args = parser().parse_args(argv)
    config_dir = lexical_path(args.config_dir or default_config_dir(), "--config-dir")
    config_path = config_dir / "config.json"
    data_path = config_dir / "codex_tmux.py"
    config_hint = owned_config(config_path)
    v2_hint = False
    if isinstance(config_hint, dict):
        installer_schema = config_hint.get("installer_schema_version")
        if installer_schema is None:
            exact_legacy_config(config_hint, config_dir)
        elif type(installer_schema) is int and installer_schema == 2:
            stored_hint_home = config_hint.get("codex_home")
            if not isinstance(stored_hint_home, str):
                fail("uninstall refuses incomplete schema v2 config")
            exact_v2_config(
                config_hint,
                config_dir,
                lexical_path(Path(stored_hint_home), "stored CODEX_HOME"),
            )
            v2_hint = True
        else:
            fail("uninstall refuses unsupported installer schema")
    hint_bin = (
        config_hint.get("bin_dir")
        if v2_hint and isinstance(config_hint, dict)
        else None
    )
    hint_rc = (
        config_hint.get("shell_rc")
        if v2_hint and isinstance(config_hint, dict)
        else None
    )
    hint_home = config_hint.get("codex_home") if isinstance(config_hint, dict) else None
    bin_dir = lexical_path(
        Path(hint_bin)
        if isinstance(hint_bin, str)
        else args.bin_dir or Path.home() / ".local" / "bin",
        "stored bin_dir",
    )
    rc_path = lexical_path(
        Path(hint_rc)
        if isinstance(hint_rc, str)
        else args.shell_rc or default_shell_rc(),
        "stored shell_rc",
    )
    legacy_default_home = Path(
        os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    )
    codex_home = lexical_path(
        Path(hint_home)
        if isinstance(hint_home, str)
        else args.codex_home or legacy_default_home,
        "stored CODEX_HOME",
    )
    resolved_home = Path.home().resolve()
    for label, directory in (
        ("--config-dir", config_dir),
        ("--bin-dir", bin_dir),
        ("--codex-home", codex_home),
    ):
        if (
            directory == Path(directory.anchor)
            or Path(os.path.realpath(str(directory))) == resolved_home
        ):
            fail("refusing broad {} path: {}".format(label, directory))
    with (
        operation_lock(config_dir, bin_dir, rc_path, codex_home, codex_home / "skills"),
        contextlib.ExitStack() as cleanup_stack,
    ):
        for path, label in (
            (config_dir, "config directory"),
            (config_path, "config"),
            (data_path, "manager data"),
        ):
            validate_path(path, label)
        config_directory_identity = file_identity(config_dir)
        config_state = capture_file_state(config_path, "config")
        config = owned_config(config_path)
        require_file_state(config_path, config_state, "config")
        if config != config_hint:
            fail("installer config changed while acquiring locks; retry")
        manager_id = config.get("manager_id") if isinstance(config, dict) else None
        if not isinstance(manager_id, str) or not re.fullmatch(
            r"[A-Za-z0-9._-]{8,128}", manager_id
        ):
            manager_id = ""
        if config is None or not manager_id:
            fail("uninstall requires an installer-owned config with a valid manager_id")
        stored_bin = config.get("bin_dir")
        stored_rc = config.get("shell_rc")
        stored_home = config.get("codex_home")
        v1_config = config.get("installer_schema_version") is None
        if not v1_config:
            if (
                not isinstance(stored_bin, str)
                or not isinstance(stored_rc, str)
                or not isinstance(stored_home, str)
            ):
                fail("uninstall refuses incomplete schema v2 config")
            exact_v2_config(config, config_dir, codex_home)
            if (
                lexical_path(Path(stored_bin), "stored bin_dir") != bin_dir
                or lexical_path(Path(stored_rc), "stored shell_rc") != rc_path
                or lexical_path(Path(stored_home), "stored CODEX_HOME") != codex_home
            ):
                fail("installer-owned paths changed while acquiring locks; retry")
        else:
            exact_legacy_config(config, config_dir)
        validate_managed_path_separation(config_dir, bin_dir, codex_home, rc_path)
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
        if (
            args.codex_home is not None
            and lexical_path(args.codex_home, "--codex-home") != codex_home
        ):
            fail("--codex-home conflicts with installer-owned CODEX_HOME")
        alias_enabled = bool(config.get("alias_codex", False))
        paths_to_validate = [
            (bin_dir, "bin directory"),
            (codex_home, "CODEX_HOME"),
            (bin_dir / "codex-tmux", "shim"),
            (bin_dir / "codex-cli", "launcher"),
            (config_dir / "codex_launcher.sh", "launcher"),
            (data_path, "manager data"),
        ]
        if alias_enabled:
            paths_to_validate.append((rc_path, "shell startup file"))
        for path, label in paths_to_validate:
            validate_path(path, label)
        skill_destination_path = codex_home / "skills" / SKILL_NAME
        for path, label in (
            (codex_home / "skills", "CODEX_HOME/skills"),
            (skill_destination_path, "skill destination"),
        ):
            validate_path(path, label)
        skill_declared = (
            skill_destination_path.exists()
            if v1_config
            else "skill_tree_sha256" in config
        )

        expected_files: Tuple[Tuple[Path, str, FileState], ...]
        if v1_config:
            legacy_paths: Tuple[Tuple[Path, str], ...] = (
                (bin_dir / "codex-tmux", "shim"),
                (config_dir / "codex_launcher.sh", "launcher"),
                (data_path, "manager data"),
            )
            if bool(config.get("alias_codex", False)):
                legacy_paths += ((bin_dir / "codex-cli", "launcher"),)
            expected_files = tuple(
                (path, label, capture_file_state(path, label))
                for path, label in legacy_paths
            )
            legacy_states = {path: state for path, _label, state in expected_files}
            if (
                hashlib.sha256(legacy_states[data_path][1]).hexdigest()
                not in legacy_manager_digests()
            ):
                fail(
                    "refusing uninstall: expected manager data is modified or foreign: {}".format(
                        data_path
                    )
                )
            expected_shim = "#!/usr/bin/env sh\n{}\nexec python3 '{}' --config '{}' \"$@\"\n".format(
                SHIM_MARKER,
                str(data_path).replace("'", "'\"'\"'"),
                str(config_path).replace("'", "'\"'\"'"),
            )
            shim_text = legacy_states[bin_dir / "codex-tmux"][1].decode(
                "utf-8", errors="replace"
            )
            if shim_text != expected_shim:
                fail(
                    "refusing uninstall: expected shim is modified or foreign: {}".format(
                        bin_dir / "codex-tmux"
                    )
                )
            launchers = [config_dir / "codex_launcher.sh"] + (
                [bin_dir / "codex-cli"]
                if bool(config.get("alias_codex", False))
                else []
            )
            for launcher in launchers:
                launcher_value = legacy_states[launcher][1].decode(
                    "utf-8", errors="replace"
                )
                lines = launcher_value.splitlines()
                expected_prefix = ["#!/usr/bin/env sh", LAUNCHER_MARKER]
                if isinstance(stored_home, str):
                    expected_prefix.append(
                        "export CODEX_HOME='{}'".format(
                            stored_home.replace("'", "'\"'\"'")
                        )
                    )
                if (
                    lines[: len(expected_prefix)] != expected_prefix
                    or (
                        not isinstance(stored_home, str)
                        and "export CODEX_HOME=" in launcher_value
                    )
                    or len(lines) != len(expected_prefix) + 1
                    or not re.fullmatch(r"exec '.+' \"\$@\"", lines[-1])
                ):
                    fail(
                        "refusing uninstall: expected launcher is modified or foreign: {}".format(
                            launcher
                        )
                    )
            for path, label, state in expected_files:
                require_file_state(path, state, label)
        else:
            expected_files = require_v2_artifacts(
                config, config_dir, bin_dir, manager_id
            )
        expected_alias_block: Optional[bytes] = None
        alias_snapshot: Optional[bytes] = None
        alias_identity: Optional[Tuple[int, int]] = None
        if alias_enabled:
            if v1_config:
                expected_alias_block = legacy_managed_block(bin_dir)
                alias_start, alias_end = LEGACY_BLOCK_START, LEGACY_BLOCK_END
            else:
                alias_start, alias_end = block_markers(manager_id)
                expected_alias_block = (
                    managed_block(bin_dir, manager_id)
                    if config.get("shell_rc_block_format") == SHELL_RC_BLOCK_FORMAT
                    else managed_block_body(bin_dir, manager_id)
                )
            if not rc_path.is_file():
                fail(
                    "uninstall refuses non-file shell startup path: {}".format(rc_path)
                )
            alias_snapshot = read_rc_bytes(rc_path)
            alias_identity = file_identity(rc_path)
            require_exact_alias_block(
                alias_snapshot, expected_alias_block, alias_start, alias_end
            )
        skill_state: Optional[DirectoryState] = None
        if skill_declared:
            skill_marker = (
                skill_destination_path / ".codex-tmux-session-manager-installed"
            )
            expected_skill_marker = scoped_marker(TOOL, manager_id)
            destination = skill_marker.parent
            if not destination.is_dir() or not skill_marker.is_file():
                fail("refusing uninstall: expected installed skill is missing")
            current_skill_digest = (
                legacy_tree_digest(destination)
                if v1_config
                else tree_digest(destination)
            )
            skill_state = capture_directory_state(
                destination, current_skill_digest, "skill destination"
            )
            if v1_config:
                if (
                    skill_marker.read_text(encoding="utf-8", errors="replace").strip()
                    != TOOL
                    or current_skill_digest != LEGACY_SKILL_TREE_CONTENT_SHA256
                ):
                    fail(
                        "refusing uninstall: expected installed skill is modified or foreign"
                    )
            elif skill_marker.read_text(
                encoding="utf-8", errors="replace"
            ).strip() != expected_skill_marker or current_skill_digest != config.get(
                "skill_tree_sha256"
            ):
                fail(
                    "refusing uninstall: expected installed skill is modified or foreign"
                )
            require_directory_state(
                destination, skill_state, "skill destination", v1_config
            )
        if (
            alias_snapshot is not None
            and alias_identity is not None
            and expected_alias_block is not None
        ):
            require_unchanged_rc(
                rc_path,
                alias_snapshot,
                alias_identity,
                expected_alias_block,
                alias_start,
                alias_end,
            )
        old_rc = b""
        if (
            alias_snapshot is not None
            and alias_identity is not None
            and expected_alias_block is not None
        ):
            old_rc = require_unchanged_rc(
                rc_path,
                alias_snapshot,
                alias_identity,
                expected_alias_block,
                alias_start,
                alias_end,
            )
        new_rc = old_rc
        if expected_alias_block is not None:
            new_rc = new_rc.replace(expected_alias_block, b"", 1)
        backup = rc_path.with_name(rc_path.name + ".codex-tmux-session-manager.bak")
        backup_state: Optional[FileState] = None
        owned_backup_digest = config.get("shell_rc_backup_sha256")
        if not isinstance(owned_backup_digest, str):
            owned_backup_digest = None
        if (
            expected_alias_block is not None
            and owned_backup_digest is None
            and v1_config
        ):
            validate_path(backup, "shell startup backup")
            if backup.is_file():
                candidate_backup_state = capture_file_state(
                    backup, "shell startup backup"
                )
                legacy_install_base = legacy_backup_install_base(
                    candidate_backup_state[1], old_rc, legacy_managed_block(bin_dir)
                )
                if legacy_install_base is not None:
                    require_file_state(
                        backup, candidate_backup_state, "shell startup backup"
                    )
                    backup_state = candidate_backup_state
                    owned_backup_digest = hashlib.sha256(
                        candidate_backup_state[1]
                    ).hexdigest()
                    new_rc = legacy_install_base
        if owned_backup_digest is not None:
            if backup_state is None:
                backup_state = capture_file_state(backup, "shell startup backup")
            validate_owned_backup(backup, owned_backup_digest)
            require_file_state(backup, backup_state, "shell startup backup")
        session_prefix = config.get("session_prefix")
        if not isinstance(session_prefix, str) or not REGISTRY_NAME_RE.fullmatch(
            session_prefix
        ):
            fail("uninstall requires a valid configured session_prefix")
        if args.stop_sessions:
            tmux_binary = config.get("tmux_binary")
            if not isinstance(tmux_binary, str):
                fail("uninstall requires a configured tmux executable")
            validated_executable_path(Path(tmux_binary), "tmux executable")
            # The outer installer operation lock is also the runtime's launch
            # admission barrier.  Existing launches finish before we enter;
            # new launches fail fast.  A short registry -> gate preflight can
            # therefore be released before stop-all takes the live registry
            # lock, avoiding recursive lock acquisition without a gate TOCTOU.
            with locked_session_registry(
                config_dir,
                manager_id,
                session_prefix,
                config_directory_identity,
            ):
                pass
            stored_python = config.get("python_binary")
            manager_python = (
                Path(stored_python)
                if isinstance(stored_python, str)
                else Path(sys.executable)
            )
            dependency_hashes = config.get("dependency_hashes")
            expected_python_digest = (
                dependency_hashes.get("python_binary")
                if isinstance(dependency_hashes, dict)
                and isinstance(dependency_hashes.get("python_binary"), str)
                else None
            )
            if not stop_sessions(
                config_path,
                data_path,
                manager_id,
                manager_python,
                expected_python_digest,
                args.dry_run,
            ):
                return 2
        registry_state = cleanup_stack.enter_context(
            locked_session_registry(
                config_dir,
                manager_id,
                session_prefix,
                config_directory_identity,
            )
        )
        # Session shutdown can execute arbitrary tmux hooks.  Re-bind every
        # installer-owned path before any deletion so a hook (or another local
        # process) cannot swap a validated file for one we did not validate.
        for path, label, state in expected_files:
            require_file_state(path, state, label)
        require_file_state(config_path, config_state, "config")
        if skill_state is not None:
            require_directory_state(
                skill_destination_path,
                skill_state,
                "skill destination",
                v1_config,
            )
        if (
            alias_snapshot is not None
            and alias_identity is not None
            and expected_alias_block is not None
        ):
            require_unchanged_rc(
                rc_path,
                alias_snapshot,
                alias_identity,
                expected_alias_block,
                alias_start,
                alias_end,
            )
        if backup_state is not None:
            require_file_state(backup, backup_state, "shell startup backup")

        file_removals = list(expected_files) + [(config_path, "config", config_state)]
        paths_to_remove = [path for path, _label, _state in file_removals]
        # A preserved manifest cannot drive another useful uninstall after its
        # artifacts are gone.  It is already part of file_removals above;
        # --purge remains accepted as a no-op compatibility flag.
        if skill_state is not None:
            paths_to_remove.append(skill_destination_path)
        remove_created_rc = (
            expected_alias_block is not None
            and bool(config.get("shell_rc_created", False))
            and not new_rc
        )
        if args.dry_run:
            for path in paths_to_remove:
                print(terminal_safe("would remove {}".format(path)))
            if registry_state is not None:
                print(
                    terminal_safe(
                        "would remove session history registry {} "
                        "({} records, {} transient files, {} launch gates)".format(
                            registry_state.path,
                            registry_state.record_count,
                            registry_state.temporary_count,
                            registry_state.gate_count,
                        )
                    )
                )
            if old_rc != new_rc:
                if remove_created_rc:
                    print(
                        terminal_safe(
                            "would remove installer-created shell startup file {}".format(
                                rc_path
                            )
                        )
                    )
                else:
                    print(
                        terminal_safe(
                            "would remove managed alias block from {}".format(rc_path)
                        )
                    )
            if owned_backup_digest is not None:
                print(
                    terminal_safe(
                        "would remove verified shell startup backup {}".format(backup)
                    )
                )
        else:
            rollback = Rollback()
            registry_captured = False
            try:
                if old_rc != new_rc:
                    if (
                        alias_snapshot is None
                        or alias_identity is None
                        or expected_alias_block is None
                    ):
                        fail("missing shell startup snapshot")
                    require_unchanged_rc(
                        rc_path,
                        alias_snapshot,
                        alias_identity,
                        expected_alias_block,
                        alias_start,
                        alias_end,
                    )
                    rollback.capture(rc_path, "shell startup file")
                    require_unchanged_rc(
                        rc_path,
                        alias_snapshot,
                        alias_identity,
                        expected_alias_block,
                        alias_start,
                        alias_end,
                    )
                for path, label, state in file_removals:
                    require_file_state(path, state, label)
                    rollback.capture(path, label)
                    require_file_state(path, state, label)
                    path.unlink()
                    fsync_parent(path)
                    rollback.register_deleted(path)
                if skill_state is not None:
                    require_directory_state(
                        skill_destination_path,
                        skill_state,
                        "skill destination",
                        v1_config,
                    )
                    rollback.capture(skill_destination_path, "skill destination")
                    require_directory_state(
                        skill_destination_path,
                        skill_state,
                        "skill destination",
                        v1_config,
                    )
                    rollback.register_created(skill_destination_path, skill_state[0])
                    shutil.rmtree(skill_destination_path)
                    fsync_parent(skill_destination_path)
                    rollback.register_deleted(skill_destination_path)
                if old_rc != new_rc:
                    if (
                        alias_snapshot is None
                        or alias_identity is None
                        or expected_alias_block is None
                    ):
                        fail("missing shell startup snapshot")
                    require_unchanged_rc(
                        rc_path,
                        alias_snapshot,
                        alias_identity,
                        expected_alias_block,
                        alias_start,
                        alias_end,
                    )
                    mode = stat.S_IMODE(os.lstat(str(rc_path)).st_mode)
                    if remove_created_rc:
                        rc_path.unlink()
                        fsync_parent(rc_path)
                        rollback.register_deleted(rc_path)
                    else:
                        identity = atomic_write_bytes(
                            rc_path,
                            new_rc,
                            mode,
                            "shell startup file",
                            alias_identity,
                            alias_snapshot,
                        )
                        rollback.register_created(rc_path, identity)
                if owned_backup_digest is not None:
                    if backup_state is None:
                        fail("missing shell startup backup snapshot")
                    require_file_state(backup, backup_state, "shell startup backup")
                    rollback.capture(backup, "shell startup backup")
                    require_file_state(backup, backup_state, "shell startup backup")
                    validate_owned_backup(backup, owned_backup_digest)
                    backup.unlink()
                    fsync_parent(backup)
                    rollback.register_deleted(backup)
                if registry_state is None:
                    # Do not create metadata for an installation that never had
                    # history.  Recheck the exact path after config removal so a
                    # cooperative runtime that created it during preflight is
                    # still validated, locked, snapshotted, and removed.
                    registry_state = cleanup_stack.enter_context(
                        locked_session_registry(
                            config_dir,
                            manager_id,
                            session_prefix,
                            config_directory_identity,
                        )
                    )
                    if registry_state is not None:
                        require_registry_state(registry_state, manager_id)
                        rollback.capture_registry(registry_state, manager_id)
                        registry_captured = True
                if registry_state is not None:
                    if registry_state.originally_present:
                        require_registry_state(registry_state, manager_id)
                        if not registry_captured:
                            rollback.capture_registry(registry_state, manager_id)
                            registry_captured = True
                        rollback.register_created(
                            registry_state.path,
                            registry_state.directory_identity,
                        )
                    remove_registry_locked(registry_state, manager_id)
                    if registry_state.originally_present:
                        rollback.register_deleted(registry_state.path)
            except BaseException:
                rollback.restore()
                raise
            finally:
                rollback.close()
        print("{} complete".format("dry run" if args.dry_run else "uninstall"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(terminal_safe("error: {}".format(exc)), file=sys.stderr)
        raise SystemExit(2)
