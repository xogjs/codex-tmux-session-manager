#!/usr/bin/env python3
"""Persistent, named Codex CLI sessions backed by tmux."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple


VERSION = "0.2.0"
MINIMUM_PYTHON = (3, 11)
MACOS_FIXED_VAR_ALIAS = sys.platform == "darwin"
MACHINE_SCHEMA_VERSION = 1
REGISTRY_SCHEMA_VERSION = 1
REGISTRY_DIRECTORY_PREFIX = "sessions-"
REGISTRY_LOCK = ".lock"
LAUNCH_GATE_PREFIX = ".gate-"
MAX_RECORD_BYTES = 16 * 1024
MAX_CONFIG_BYTES = 256 * 1024
MAX_REGISTRY_RECORDS = 4096
MAX_REGISTRY_TRANSIENTS = 4096
REGISTRY_TEMP_RE = re.compile(r"^\.tmp-[1-9][0-9]*-[0-9a-f]{32}$")
LAUNCH_GATE_RE = re.compile(r"^\.gate-[0-9a-f]{32}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
SESSION_ID_RE = re.compile(r"^\$[0-9]+$")
SERVER_IDENTITY_RE = re.compile(r"^[0-9]+$")
TMUX_COMMAND_TOKEN_RE = re.compile(r"^[A-Za-z0-9_@./:$=+-]+$")
TMUX_NEXT_VERSION_RE = re.compile(r"^tmux[ \t]+next-([0-9]+)\.([0-9]+)$")
TMUX_RELEASE_VERSION_RE = re.compile(
    r"^tmux[ \t]+([0-9]+)\.([0-9]+)([a-z]|-rc[0-9]*)?$"
)
MINIMUM_TMUX_VERSION = (3, 1, 3)  # tmux 3.1c; earlier upstream is vulnerable.
DEPENDENCY_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
DEPENDENCY_HASH_KEYS = {
    "python_binary",
    "tmux_binary",
    "codex_binary",
    "codex_launcher",
}
SUPPORTED_HOMEBREW_PREFIXES = (
    Path("/opt/homebrew"),
    Path("/usr/local"),
    Path("/home/linuxbrew/.linuxbrew"),
)
MANAGER_OPTION = "@codex_tmux_manager"
LOGICAL_NAME_OPTION = "@codex_tmux_logical_name"
START_DIR_OPTION = "@codex_tmux_start_dir"
START_DIR_B64_OPTION = "@codex_tmux_start_dir_b64"
CREATE_TOKEN_OPTION = "@codex_tmux_create_token"
SCHEMA_OPTION = "@codex_tmux_schema"
SESSION_SCHEMA = "1"
INTERNAL_GUARD_ENV = "CODEX_TMUX_INTERNAL_GUARD"
RESERVED = {
    "attach",
    "doctor",
    "help",
    "kill",
    "list",
    "ls",
    "new",
    "open",
    "reopen",
    "rm",
    "start",
    "stop",
    "stop-all",
}


class ManagerError(RuntimeError):
    pass


def tmux_version_key(output: str) -> Optional[Tuple[int, int, int]]:
    """Return a monotonic tmux release key; prereleases sort before finals."""
    next_match = TMUX_NEXT_VERSION_RE.fullmatch(output)
    if next_match is not None:
        return int(next_match.group(1)), int(next_match.group(2)), -1
    release_match = TMUX_RELEASE_VERSION_RE.fullmatch(output)
    if release_match is None:
        return None
    suffix = release_match.group(3) or ""
    patch = ord(suffix) - ord("a") + 1 if len(suffix) == 1 else 0
    if suffix.startswith("-rc"):
        patch = -1
    return int(release_match.group(1)), int(release_match.group(2)), patch


def require_supported_python() -> None:
    if sys.version_info < MINIMUM_PYTHON:
        raise ManagerError("Python >= 3.11 is required")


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
        raise ManagerError("{}: {}".format(label, problem))


def _normalized_parts(path: Path) -> Tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def launch_admission_lock_path(config_dir: Path) -> Path:
    """Return the installer operation-lock path shared by this config directory."""
    canonical = Path(os.path.realpath(str(config_dir)))
    resource = "path\0" + "\0".join(_normalized_parts(canonical))
    digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()
    lock_root = Path("/tmp") / ".codex-tmux-session-manager-{}".format(os.getuid())
    if not lock_root.exists():
        try:
            lock_root.mkdir(mode=0o700)
        except FileExistsError:
            pass
    metadata = os.lstat(str(lock_root))
    if hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        descriptor = os.open(
            str(lock_root),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            validate_descriptor_acl(descriptor, "installer operation lock root")
        finally:
            os.close(descriptor)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise ManagerError("installer operation lock root is unsafe")
    return lock_root / "{}.lock".format(digest)


@contextmanager
def launch_admission(config_dir: Path) -> Iterator[None]:
    """Fail fast if install/uninstall owns the launch admission barrier."""
    lock_path = launch_admission_lock_path(config_dir)
    flags = os.O_RDWR | os.O_CREAT
    if not hasattr(os, "O_NOFOLLOW"):
        raise ManagerError("secure installer operation locks are unavailable")
    flags |= os.O_NOFOLLOW
    descriptor = os.open(str(lock_path), flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, "installer operation lock")
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid not in (os.getuid(), 0)
            or metadata.st_nlink != 1
        ):
            raise ManagerError("installer operation lock is unsafe")
        if metadata.st_uid == os.getuid():
            os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ManagerError("installation change in progress; retry launch") from exc
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class Config:
    path: Path
    path_device: int
    path_inode: int
    tmux_binary: Path
    python_binary: Path
    codex_binary: Path
    codex_launcher: Path
    codex_home: Path
    dependency_hashes: Dict[str, str]
    session_prefix: str
    manager_id: str
    default_directory: Optional[Path]


@dataclass(frozen=True)
class Session:
    physical_name: str
    logical_name: str
    session_id: str
    server_pid: str
    server_start_time: str
    attached: bool
    working_directory: str
    last_activity: int


@dataclass(frozen=True)
class RegistryRecord:
    logical_name: str
    working_directory: str
    last_activity: int


@dataclass(frozen=True)
class SessionView:
    logical_name: str
    state: str
    working_directory: str
    last_activity: int


def default_config_path() -> Path:
    override = os.environ.get("CODEX_TMUX_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        base = Path(xdg).expanduser()
        if not base.is_absolute():
            raise ManagerError("XDG_CONFIG_HOME must be an absolute path")
    else:
        base = Path.home() / ".config"
    return base / "codex-tmux" / "config.json"


def require_string(data: Dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ManagerError(f"config field '{key}' must be a non-empty string")
    return value


def terminal_safe(value: object) -> str:
    """Render untrusted filesystem/process text without terminal control bytes."""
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
            rendered.append(f"\\x{codepoint:02x}")
        elif unicodedata.category(character) in {"Cc", "Cf", "Cs"}:
            rendered.append(f"\\u{codepoint:04x}")
        else:
            rendered.append(character)
    return "".join(rendered)


def tmux_literal(value: object) -> str:
    """Escape trailing semicolons handled specially by tmux's CLI parser."""
    text = str(value)
    if not text.endswith(";"):
        return text
    return text[:-1] + "\\;"


def canonical_config_path(path: Path) -> Path:
    """Require a canonical config path, allowing only macOS' fixed /var alias."""
    if not path.is_absolute() or os.path.normpath(str(path)) != str(path):
        raise ManagerError("config path must be canonical and absolute")
    current = Path(path.anchor)
    for index, component in enumerate(path.parts[1:]):
        candidate = current / component
        try:
            metadata = os.lstat(candidate)
        except FileNotFoundError as exc:
            raise ManagerError(
                f"config not found: {terminal_safe(path)}\n"
                "Run the repository installer first."
            ) from exc
        except OSError as exc:
            raise ManagerError("cannot inspect config path") from exc
        if stat.S_ISLNK(metadata.st_mode):
            try:
                parent = os.stat(current, follow_symlinks=False)
                target = os.readlink(candidate)
            except OSError as exc:
                raise ManagerError("config path contains an unsafe symlink") from exc
            if not (
                MACOS_FIXED_VAR_ALIAS
                and candidate == Path("/var")
                and index != len(path.parts[1:]) - 1
                and target == "private/var"
                and metadata.st_uid == 0
                and parent.st_uid == 0
                and not stat.S_IMODE(parent.st_mode) & 0o022
            ):
                raise ManagerError("config path contains an unsafe symlink")
            current = Path("/private/var")
            continue
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        if index != len(path.parts[1:]) - 1:
            if not hasattr(os, "O_DIRECTORY"):
                raise ManagerError("secure config validation is unavailable")
            flags |= os.O_DIRECTORY
        try:
            descriptor = os.open(candidate, flags)
        except OSError as exc:
            raise ManagerError("cannot inspect config path") from exc
        try:
            validate_descriptor_acl(descriptor, "config path")
        finally:
            os.close(descriptor)
        current = candidate
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ManagerError("cannot resolve config path") from exc
    if resolved != current:
        raise ManagerError("config path contains an unsafe symlink")
    trusted_directory_identity(resolved.parent, "config parent")
    return resolved


def read_config(path: Path) -> Tuple[Path, Tuple[int, int], Dict[str, object]]:
    canonical = canonical_config_path(path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise ManagerError("secure config operations are unavailable")
    flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(canonical, flags)
    except OSError as exc:
        raise ManagerError(f"cannot read config {terminal_safe(canonical)}") from exc
    try:
        metadata = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, "config")
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) & 0o022
            or metadata.st_size > MAX_CONFIG_BYTES
        ):
            raise ManagerError(
                "config must be a small current-user regular file not writable "
                "by other users"
            )
        chunks: List[bytes] = []
        remaining = MAX_CONFIG_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 8192))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ManagerError("config is too large")
    finally:
        os.close(descriptor)

    def reject_duplicate_keys(
        pairs: List[Tuple[str, object]],
    ) -> Dict[str, object]:
        result: Dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate config key")
            result[key] = value
        return result

    try:
        decoded = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=reject_duplicate_keys,
        )
    except (UnicodeError, ValueError) as exc:
        raise ManagerError(f"cannot read config {terminal_safe(canonical)}") from exc
    if not isinstance(decoded, dict):
        raise ManagerError("unsupported or missing config schema_version")
    return canonical, (metadata.st_dev, metadata.st_ino), decoded


def require_absolute_path(data: Dict[str, object], key: str) -> Path:
    value = require_string(data, key)
    path = Path(value)
    if not path.is_absolute() or str(path) != value:
        raise ManagerError(f"config field '{key}' must be a canonical absolute path")
    return path


def require_dependency_hashes(data: Dict[str, object]) -> Dict[str, str]:
    """Return the complete v2 dependency digest manifest, or fail closed."""
    hashes = data.get("dependency_hashes")
    if (
        not isinstance(hashes, dict)
        or set(hashes) != DEPENDENCY_HASH_KEYS
        or any(
            not isinstance(value, str) or not DEPENDENCY_HASH_RE.fullmatch(value)
            for value in hashes.values()
        )
    ):
        raise ManagerError("config dependency_hashes is invalid")
    launcher_hash = hashes["codex_launcher"]
    artifacts = data.get("artifact_hashes")
    if (
        not isinstance(artifacts, dict)
        or artifacts.get("internal_launcher") != launcher_hash
    ):
        raise ManagerError("config launcher dependency hash is invalid")
    return {key: value for key, value in hashes.items() if isinstance(value, str)}


def dependency_path_components(path: Path) -> Iterator[Path]:
    """Yield every lexical component of one already-absolute dependency path."""
    current = Path(path.anchor)
    yield current
    for part in path.parts[1:]:
        current = current / part
        yield current


def trusted_directory_identity(path: Path, label: str) -> Tuple[int, int]:
    """Validate one canonical directory path through no-follow descriptors."""
    if (
        not path.is_absolute()
        or not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
    ):
        raise ManagerError("secure {} validation is unavailable".format(label))
    try:
        if path.resolve(strict=True) != path:
            raise ManagerError("{} path is not canonical".format(label))
    except OSError as exc:
        raise ManagerError("{} is not a directory".format(label)) from exc
    components = tuple(dependency_path_components(path))
    current_fd: Optional[int] = None
    try:
        for index, component in enumerate(components):
            flags = (
                os.O_RDONLY
                | os.O_DIRECTORY
                | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                next_fd = os.open(component, flags)
            except OSError as exc:
                raise ManagerError("{} path is unsafe".format(label)) from exc
            if current_fd is not None:
                os.close(current_fd)
            current_fd = next_fd
            metadata = os.fstat(current_fd)
            validate_descriptor_acl(current_fd, label)
            final = index == len(components) - 1
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid not in (
                os.getuid(),
                0,
            ):
                raise ManagerError("{} path is unsafe".format(label))
            writable_by_others = bool(metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
            root_sticky_ancestor = (
                not final
                and metadata.st_uid == 0
                and bool(metadata.st_mode & stat.S_ISVTX)
            )
            if writable_by_others and not root_sticky_ancestor:
                raise ManagerError(
                    "{} path is writable by another account".format(label)
                )
        if current_fd is None:
            raise ManagerError("{} is not a directory".format(label))
        metadata = os.fstat(current_fd)
        return metadata.st_dev, metadata.st_ino
    finally:
        if current_fd is not None:
            os.close(current_fd)


def validate_dependency_executable(path: Path, label: str) -> None:
    """Apply the install-time executable trust policy again at runtime."""
    try:
        if path.resolve(strict=True) != path:
            raise ManagerError("{} path is not canonical".format(label))
    except OSError as exc:
        raise ManagerError("{} is not executable".format(label)) from exc
    for component in dependency_path_components(path):
        try:
            metadata = os.lstat(component)
        except OSError as exc:
            raise ManagerError("{} is not executable".format(label)) from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise ManagerError("{} path contains a symlink".format(label))
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        if component != path:
            if not hasattr(os, "O_DIRECTORY"):
                raise ManagerError("secure dependency validation is unavailable")
            flags |= os.O_DIRECTORY
        try:
            descriptor = os.open(component, flags)
        except OSError as exc:
            raise ManagerError("{} is not executable".format(label)) from exc
        try:
            metadata = os.fstat(descriptor)
            validate_descriptor_acl(descriptor, label)
        finally:
            os.close(descriptor)
        if component != path and not stat.S_ISDIR(metadata.st_mode):
            raise ManagerError("{} path component is not a directory".format(label))
        if metadata.st_uid not in (os.getuid(), 0):
            raise ManagerError("{} path is owned by another account".format(label))
        group_writable = bool(metadata.st_mode & stat.S_IWGRP)
        world_writable = bool(metadata.st_mode & stat.S_IWOTH)
        sticky_root = (
            metadata.st_uid == 0
            and bool(metadata.st_mode & stat.S_ISVTX)
            and component != path
        )
        homebrew_component = (
            metadata.st_uid == os.getuid()
            and group_writable
            and not world_writable
            and component != path
            and any(
                component == prefix or prefix in component.parents
                for prefix in SUPPORTED_HOMEBREW_PREFIXES
            )
        )
        if (group_writable or world_writable) and not (
            sticky_root or homebrew_component
        ):
            raise ManagerError("{} path is writable by another account".format(label))
    leaf = os.lstat(path)
    if not stat.S_ISREG(leaf.st_mode) or not os.access(path, os.X_OK):
        raise ManagerError("{} is not executable".format(label))


def secure_file_digest(path: Path, label: str) -> str:
    """Hash one regular file through a no-follow descriptor with stable identity."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise ManagerError("secure dependency validation is unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(str(path), flags)
    except OSError as exc:
        raise ManagerError("{} is unavailable".format(label)) from exc
    try:
        before = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, label)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in (os.getuid(), 0)
            or before.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not before.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        ):
            raise ManagerError("{} is not a trusted executable file".format(label))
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
            raise ManagerError(
                "{} changed while validating its hash".format(label)
            ) from exc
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
            raise ManagerError("{} changed while validating its hash".format(label))
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def load_config(path: Path) -> Config:
    canonical_path, config_identity, data = read_config(path)

    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
    ):
        raise ManagerError("unsupported or missing config schema_version")

    prefix = require_string(data, "session_prefix")
    if not NAME_RE.fullmatch(prefix):
        raise ManagerError("config session_prefix is invalid")

    tmux_binary = require_absolute_path(data, "tmux_binary")
    python_binary = require_absolute_path(data, "python_binary")
    codex_binary = require_absolute_path(data, "codex_binary")
    codex_launcher = require_absolute_path(data, "codex_launcher")
    codex_home = require_absolute_path(data, "codex_home")
    dependency_hashes = require_dependency_hashes(data)

    manager_id = require_string(data, "manager_id")
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", manager_id):
        raise ManagerError("config manager_id is invalid")

    default_raw = data.get("default_directory")
    if default_raw is not None and not isinstance(default_raw, str):
        raise ManagerError("config default_directory must be a string or null")

    return Config(
        path=canonical_path,
        path_device=config_identity[0],
        path_inode=config_identity[1],
        tmux_binary=tmux_binary,
        python_binary=python_binary,
        codex_binary=codex_binary,
        codex_launcher=codex_launcher,
        codex_home=codex_home,
        dependency_hashes=dependency_hashes,
        session_prefix=prefix,
        manager_id=manager_id,
        default_directory=Path(default_raw).expanduser() if default_raw else None,
    )


class SessionManager:
    def __init__(self, config: Config) -> None:
        self.config = config

    def preflight_dependency(self, path: Path, key: str, label: str) -> None:
        """Verify a configured executable without following replacement links."""
        validate_dependency_executable(path, label)
        if secure_file_digest(path, label) != self.config.dependency_hashes[key]:
            raise ManagerError(
                "{} hash does not match the installation manifest".format(label)
            )
        validate_dependency_executable(path, label)

    def preflight_tmux_and_python(self, *, probe_tmux_version: bool = True) -> None:
        """Check the launch TCB before any manager command touches tmux."""
        self.preflight_dependency(self.config.tmux_binary, "tmux_binary", "tmux")
        self.preflight_dependency(
            self.config.python_binary,
            "python_binary",
            "configured Python interpreter",
        )
        try:
            running_python = Path(sys.executable).resolve(strict=True)
        except OSError as exc:
            raise ManagerError("running Python interpreter is unavailable") from exc
        if running_python != self.config.python_binary:
            raise ManagerError(
                "running Python interpreter differs from the pinned interpreter"
            )
        if probe_tmux_version:
            self.validated_tmux_version()

    def validated_tmux_version(self) -> str:
        tmux_version = self.tmux(["-V"]).stdout.strip()
        version = tmux_version_key(tmux_version)
        if version is None:
            raise ManagerError("tmux returned an invalid version")
        if version < MINIMUM_TMUX_VERSION:
            raise ManagerError("tmux >= 3.1c is required")
        return tmux_version

    def preflight_codex(self) -> None:
        """Validate pinned account launch paths without reading account data."""
        self.preflight_dependency(
            self.config.codex_binary, "codex_binary", "pinned Codex binary"
        )
        self.preflight_dependency(
            self.config.codex_launcher,
            "codex_launcher",
            "Codex account launcher",
        )
        trusted_directory_identity(self.config.codex_home, "pinned Codex account home")

    def revalidate_config_identity(self) -> None:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        if not hasattr(os, "O_NOFOLLOW"):
            raise ManagerError("secure config operations are unavailable")
        flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(self.config.path, flags)
        except OSError as exc:
            raise ManagerError("config identity changed") from exc
        try:
            metadata = os.fstat(descriptor)
            validate_descriptor_acl(descriptor, "config")
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o022
                or (metadata.st_dev, metadata.st_ino)
                != (self.config.path_device, self.config.path_inode)
            ):
                raise ManagerError("config identity changed")
        finally:
            os.close(descriptor)

    @staticmethod
    def directory_open_flags() -> int:
        if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
            raise ManagerError("secure directory operations are unavailable")
        return (
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | os.O_DIRECTORY | os.O_NOFOLLOW
        )

    @staticmethod
    def file_open_flags() -> int:
        if not hasattr(os, "O_NOFOLLOW"):
            raise ManagerError("secure file operations are unavailable")
        return (
            getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0) | os.O_NOFOLLOW
        )

    def registry_directory_name(self) -> str:
        namespace = hashlib.sha256(
            (self.config.manager_id + "\x00" + self.config.session_prefix).encode(
                "ascii"
            )
        ).hexdigest()[:24]
        return f"{REGISTRY_DIRECTORY_PREFIX}{namespace}"

    @staticmethod
    def validate_ancestor(st: os.stat_result, *, final: bool) -> None:
        mode = stat.S_IMODE(st.st_mode)
        owner = os.getuid()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in {0, owner}:
            raise ManagerError("registry parent path is unsafe")
        writable = bool(mode & 0o022)
        trusted_sticky = st.st_uid == 0 and bool(mode & stat.S_ISVTX)
        if writable and (final or not trusted_sticky):
            raise ManagerError("registry parent path is writable by other users")
        if final and st.st_uid != owner:
            raise ManagerError("registry parent directory has the wrong owner")

    def open_config_directory(self) -> int:
        """Open the canonical config directory component-by-component."""
        directory = self.config.path.parent
        if not directory.is_absolute():
            raise ManagerError("config path must be absolute")
        parts = directory.parts
        if any(component in {".", ".."} for component in parts):
            raise ManagerError("config path traversal is not allowed")
        try:
            current_fd = os.open(directory.anchor, self.directory_open_flags())
        except OSError as exc:
            raise ManagerError("cannot open registry parent path") from exc
        try:
            validate_descriptor_acl(current_fd, "registry parent path")
            for index, component in enumerate(parts[1:]):
                try:
                    next_fd = os.open(
                        component,
                        self.directory_open_flags(),
                        dir_fd=current_fd,
                    )
                except OSError as exc:
                    raise ManagerError("registry parent path is unsafe") from exc
                os.close(current_fd)
                current_fd = next_fd
                validate_descriptor_acl(current_fd, "registry parent path")
                self.validate_ancestor(
                    os.fstat(current_fd), final=index == len(parts[1:]) - 1
                )
            if len(parts) == 1:
                self.validate_ancestor(os.fstat(current_fd), final=True)
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    def open_registry_directory(self, *, create: bool) -> Optional[int]:
        if create:
            self.revalidate_config_identity()
        parent_fd = self.open_config_directory()
        directory_name = self.registry_directory_name()
        try:
            created = False
            if create:
                previous_umask = os.umask(0o077)
                try:
                    try:
                        os.mkdir(directory_name, mode=0o700, dir_fd=parent_fd)
                        created = True
                    except FileExistsError:
                        pass
                finally:
                    os.umask(previous_umask)
            try:
                registry_fd = os.open(
                    directory_name,
                    self.directory_open_flags(),
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                if not create:
                    return None
                raise ManagerError("registry directory disappeared during creation")
            except OSError as exc:
                raise ManagerError("registry directory is unsafe") from exc
            if created:
                os.fchmod(registry_fd, 0o700)
                os.fsync(registry_fd)
                os.fsync(parent_fd)
                try:
                    self.revalidate_config_identity()
                except BaseException:
                    os.close(registry_fd)
                    try:
                        os.rmdir(directory_name, dir_fd=parent_fd)
                    except OSError:
                        pass
                    raise
        finally:
            os.close(parent_fd)

        try:
            registry_stat = os.fstat(registry_fd)
            validate_descriptor_acl(registry_fd, "registry directory")
            if (
                not stat.S_ISDIR(registry_stat.st_mode)
                or registry_stat.st_uid != os.getuid()
                or stat.S_IMODE(registry_stat.st_mode) != 0o700
            ):
                raise ManagerError(
                    "registry directory must be owned by the current user and mode 0700"
                )
            return registry_fd
        except BaseException:
            os.close(registry_fd)
            raise

    @contextmanager
    def locked_registry(self) -> Iterator[int]:
        registry_fd = self.open_registry_directory(create=True)
        if registry_fd is None:
            raise ManagerError("registry directory could not be created")
        lock_fd: Optional[int] = None
        try:
            created = False
            try:
                lock_fd = os.open(
                    REGISTRY_LOCK,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | self.file_open_flags(),
                    0o600,
                    dir_fd=registry_fd,
                )
                created = True
            except FileExistsError:
                try:
                    lock_fd = os.open(
                        REGISTRY_LOCK,
                        os.O_RDWR | self.file_open_flags(),
                        dir_fd=registry_fd,
                    )
                except OSError as exc:
                    raise ManagerError("registry lock is unsafe") from exc
            except OSError as exc:
                raise ManagerError("registry lock is unsafe") from exc
            lock_stat = os.fstat(lock_fd)
            validate_descriptor_acl(lock_fd, "registry lock")
            if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
                raise ManagerError(
                    "registry lock must be owned by the current user and mode 0600"
                )
            if created:
                os.fchmod(lock_fd, 0o600)
                lock_stat = os.fstat(lock_fd)
                validate_descriptor_acl(lock_fd, "registry lock")
                os.fsync(lock_fd)
                os.fsync(registry_fd)
            if (
                stat.S_IMODE(lock_stat.st_mode) != 0o600
                or lock_stat.st_nlink != 1
                or lock_stat.st_size != 0
            ):
                raise ManagerError(
                    "registry lock must be owned by the current user and mode 0600"
                )
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self.revalidate_config_identity()
            yield registry_fd
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            os.close(registry_fd)

    @contextmanager
    def shared_registry(self) -> Iterator[Optional[int]]:
        """Open an existing registry under its existing lock without writing."""
        registry_fd = self.open_registry_directory(create=False)
        if registry_fd is None:
            self.revalidate_config_identity()
            yield None
            return
        lock_fd: Optional[int] = None
        try:
            try:
                lock_fd = os.open(
                    REGISTRY_LOCK,
                    os.O_RDONLY | self.file_open_flags(),
                    dir_fd=registry_fd,
                )
            except OSError as exc:
                raise ManagerError(
                    "existing registry lock is missing or unsafe"
                ) from exc
            lock_stat = os.fstat(lock_fd)
            validate_descriptor_acl(lock_fd, "registry lock")
            if (
                not stat.S_ISREG(lock_stat.st_mode)
                or lock_stat.st_uid != os.getuid()
                or stat.S_IMODE(lock_stat.st_mode) != 0o600
                or lock_stat.st_nlink != 1
                or lock_stat.st_size != 0
            ):
                raise ManagerError(
                    "registry lock must be owned by the current user and mode 0600"
                )
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
            self.revalidate_config_identity()
            yield registry_fd
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            os.close(registry_fd)

    @staticmethod
    def record_filename(logical_name: str) -> str:
        if not NAME_RE.fullmatch(logical_name):
            raise ManagerError("registry record name is invalid")
        return f"r-{logical_name.encode('ascii').hex()}.json"

    @classmethod
    def logical_name_from_filename(cls, filename: str) -> str:
        if not filename.startswith("r-") or not filename.endswith(".json"):
            raise ManagerError("registry record filename is invalid")
        encoded = filename[2 : -len(".json")]
        try:
            logical_name = bytes.fromhex(encoded).decode("ascii")
        except (ValueError, UnicodeError) as exc:
            raise ManagerError("registry record filename is invalid") from exc
        if cls.record_filename(logical_name) != filename:
            raise ManagerError("registry record filename is invalid")
        return logical_name

    @staticmethod
    def validate_record_path(value: str) -> str:
        try:
            encoded = os.fsencode(value)
        except UnicodeError as exc:
            raise ManagerError("registry record path is invalid") from exc
        if not value or "\x00" in value or len(encoded) > 4096:
            raise ManagerError("registry record path is invalid")
        path = Path(value)
        if (
            not path.is_absolute()
            or path == Path(path.anchor)
            or str(path) != value
            or any(component in {".", ".."} for component in path.parts)
        ):
            raise ManagerError("registry record path is invalid")
        return value

    def decode_record(self, raw: bytes, expected_name: str) -> RegistryRecord:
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
            data = json.loads(
                raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys
            )
        except (UnicodeError, ValueError) as exc:
            raise ManagerError("registry record is not valid JSON") from exc
        expected_keys = {
            "schema_version",
            "manager_id",
            "name",
            "path",
            "last_activity",
        }
        if not isinstance(data, dict) or set(data) != expected_keys:
            raise ManagerError("registry record has an unsupported schema")
        if (
            type(data["schema_version"]) is not int
            or data["schema_version"] != REGISTRY_SCHEMA_VERSION
            or data["manager_id"] != self.config.manager_id
            or data["name"] != expected_name
            or not isinstance(data["path"], str)
            or type(data["last_activity"]) is not int
            or not 0 <= data["last_activity"] <= 2**63 - 1
        ):
            raise ManagerError("registry record failed validation")
        return RegistryRecord(
            logical_name=expected_name,
            working_directory=self.validate_record_path(data["path"]),
            last_activity=data["last_activity"],
        )

    def read_record_locked(
        self, registry_fd: int, logical_name: str
    ) -> Optional[RegistryRecord]:
        filename = self.record_filename(logical_name)
        try:
            record_fd = os.open(
                filename,
                os.O_RDONLY | self.file_open_flags(),
                dir_fd=registry_fd,
            )
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ManagerError("registry record is unsafe") from exc
        try:
            record_stat = os.fstat(record_fd)
            validate_descriptor_acl(record_fd, "registry record")
            if (
                not stat.S_ISREG(record_stat.st_mode)
                or record_stat.st_uid != os.getuid()
                or stat.S_IMODE(record_stat.st_mode) != 0o600
                or record_stat.st_nlink != 1
                or record_stat.st_size > MAX_RECORD_BYTES
            ):
                raise ManagerError(
                    "registry record must be a small owner-only regular file"
                )
            chunks: List[bytes] = []
            remaining = MAX_RECORD_BYTES + 1
            while remaining:
                chunk = os.read(record_fd, min(remaining, 4096))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > MAX_RECORD_BYTES:
                raise ManagerError("registry record is too large")
            return self.decode_record(raw, logical_name)
        finally:
            os.close(record_fd)

    def write_record_locked(self, registry_fd: int, record: RegistryRecord) -> None:
        self.revalidate_config_identity()
        filename = self.record_filename(record.logical_name)
        validated_path = self.validate_record_path(record.working_directory)
        existing = self.read_record_locked(registry_fd, record.logical_name)
        if existing == record:
            return
        payload = (
            json.dumps(
                {
                    "schema_version": REGISTRY_SCHEMA_VERSION,
                    "manager_id": self.config.manager_id,
                    "name": record.logical_name,
                    "path": validated_path,
                    "last_activity": record.last_activity,
                },
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        if len(payload) > MAX_RECORD_BYTES:
            raise ManagerError("registry record is too large")

        temporary = f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
        temporary_fd: Optional[int] = None
        try:
            temporary_fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | self.file_open_flags(),
                0o600,
                dir_fd=registry_fd,
            )
            validate_descriptor_acl(temporary_fd, "registry transient file")
            os.fchmod(temporary_fd, 0o600)
            offset = 0
            while offset < len(payload):
                written = os.write(temporary_fd, payload[offset:])
                if written <= 0:
                    raise ManagerError("could not write registry record")
                offset += written
            os.fsync(temporary_fd)
            os.close(temporary_fd)
            temporary_fd = None
            os.replace(
                temporary,
                filename,
                src_dir_fd=registry_fd,
                dst_dir_fd=registry_fd,
            )
            os.fsync(registry_fd)
        except OSError as exc:
            raise ManagerError("could not atomically write registry record") from exc
        finally:
            if temporary_fd is not None:
                os.close(temporary_fd)
            try:
                os.unlink(temporary, dir_fd=registry_fd)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def registry_records(self) -> List[RegistryRecord]:
        with self.shared_registry() as registry_fd:
            if registry_fd is None:
                return []
            return self.registry_records_locked(registry_fd)

    def registry_records_locked(self, registry_fd: int) -> List[RegistryRecord]:
        records: List[RegistryRecord] = []
        try:
            names = os.listdir(registry_fd)
        except OSError as exc:
            raise ManagerError("cannot list registry records") from exc
        record_count = 0
        transient_count = 0
        for filename in sorted(names):
            if filename == REGISTRY_LOCK:
                continue
            if REGISTRY_TEMP_RE.fullmatch(filename):
                transient_count += 1
                if transient_count > MAX_REGISTRY_TRANSIENTS:
                    raise ManagerError("registry contains too many transient files")
                self.validate_registry_transient(
                    registry_fd,
                    filename,
                    exact_size=None,
                )
                continue
            if LAUNCH_GATE_RE.fullmatch(filename):
                transient_count += 1
                if transient_count > MAX_REGISTRY_TRANSIENTS:
                    raise ManagerError("registry contains too many transient files")
                self.validate_registry_transient(
                    registry_fd,
                    filename,
                    exact_size=1,
                )
                continue
            if not filename.endswith(".json"):
                raise ManagerError("registry contains an unknown entry")
            record_count += 1
            if record_count > MAX_REGISTRY_RECORDS:
                raise ManagerError("registry contains too many records")
            logical_name = self.logical_name_from_filename(filename)
            record = self.read_record_locked(registry_fd, logical_name)
            if record is None:
                raise ManagerError("registry changed while it was being read")
            records.append(record)
        return records

    def validate_registry_transient(
        self,
        registry_fd: int,
        filename: str,
        *,
        exact_size: Optional[int],
    ) -> None:
        try:
            descriptor = os.open(
                filename,
                os.O_RDONLY | self.file_open_flags(),
                dir_fd=registry_fd,
            )
        except OSError as exc:
            raise ManagerError("registry transient file is unsafe") from exc
        try:
            metadata = os.fstat(descriptor)
            validate_descriptor_acl(descriptor, "registry transient file")
            size_valid = (
                metadata.st_size <= MAX_RECORD_BYTES
                if exact_size is None
                else metadata.st_size == exact_size
            )
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
                or not size_valid
            ):
                raise ManagerError("registry transient file is unsafe")
            if exact_size == 1:
                state = os.read(descriptor, 2)
                if state not in {b"0", b"1", b"2"}:
                    raise ManagerError("registry launch gate state is invalid")
        finally:
            os.close(descriptor)

    def registry_record(self, logical_name: str) -> Optional[RegistryRecord]:
        self.record_filename(logical_name)
        with self.shared_registry() as registry_fd:
            if registry_fd is None:
                return None
            for record in self.registry_records_locked(registry_fd):
                if record.logical_name == logical_name:
                    return record
            return None

    def persist_session_record(
        self,
        logical_name: str,
        working_directory: str,
        last_activity: int,
        *,
        new_lifecycle: bool = False,
    ) -> None:
        record = RegistryRecord(
            logical_name=logical_name,
            working_directory=self.validate_record_path(working_directory),
            last_activity=last_activity,
        )
        with self.locked_registry() as registry_fd:
            existing = self.read_record_locked(registry_fd, logical_name)
            if (
                existing is not None
                and not new_lifecycle
                and existing.last_activity >= last_activity
            ):
                record = existing
            self.write_record_locked(registry_fd, record)

    def ensure_registry(self) -> None:
        with self.locked_registry():
            pass

    def create_launch_gate(self) -> Tuple[Path, int, Tuple[int, int], int]:
        """Create and exclusively hold a private one-byte launch gate."""
        filename = LAUNCH_GATE_PREFIX + uuid.uuid4().hex
        with self.locked_registry() as registry_fd:
            self.revalidate_config_identity()
            self.cleanup_stale_launch_gates(registry_fd)
            gate_fd: Optional[int] = None
            gate_directory_fd: Optional[int] = None
            try:
                gate_fd = os.open(
                    filename,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | self.file_open_flags(),
                    0o600,
                    dir_fd=registry_fd,
                )
                os.fchmod(gate_fd, 0o600)
                if os.write(gate_fd, b"0") != 1:
                    raise ManagerError("could not initialize session launch gate")
                os.fsync(gate_fd)
                gate_stat = os.fstat(gate_fd)
                validate_descriptor_acl(gate_fd, "session launch gate")
                if (
                    not stat.S_ISREG(gate_stat.st_mode)
                    or gate_stat.st_uid != os.getuid()
                    or stat.S_IMODE(gate_stat.st_mode) != 0o600
                    or gate_stat.st_size != 1
                    or gate_stat.st_nlink != 1
                ):
                    raise ManagerError("session launch gate is unsafe")
                fcntl.flock(gate_fd, fcntl.LOCK_EX)
                os.fsync(registry_fd)
                gate_path = (
                    self.config.path.parent / self.registry_directory_name() / filename
                )
                gate_directory_fd = os.dup(registry_fd)
                os.set_inheritable(gate_directory_fd, False)
                return (
                    gate_path,
                    gate_fd,
                    (gate_stat.st_dev, gate_stat.st_ino),
                    gate_directory_fd,
                )
            except BaseException:
                if gate_directory_fd is not None:
                    try:
                        os.close(gate_directory_fd)
                    except OSError:
                        pass
                if gate_fd is not None:
                    os.close(gate_fd)
                try:
                    os.unlink(filename, dir_fd=registry_fd)
                except OSError:
                    pass
                raise

    def cleanup_stale_launch_gates(self, registry_fd: int) -> None:
        """Remove only unlocked, validated crash residue from earlier launches."""
        try:
            names = os.listdir(registry_fd)
        except OSError as exc:
            raise ManagerError("cannot inspect session launch gates") from exc
        for filename in names:
            if not re.fullmatch(r"\.gate-[0-9a-f]{32}", filename):
                continue
            try:
                descriptor = os.open(
                    filename,
                    os.O_RDWR | self.file_open_flags(),
                    dir_fd=registry_fd,
                )
            except OSError as exc:
                raise ManagerError("session launch gate is unsafe") from exc
            try:
                metadata = os.fstat(descriptor)
                validate_descriptor_acl(descriptor, "session launch gate")
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_size != 1
                    or metadata.st_nlink != 1
                ):
                    raise ManagerError("session launch gate is unsafe")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                current = os.stat(filename, dir_fd=registry_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (
                    metadata.st_dev,
                    metadata.st_ino,
                ):
                    raise ManagerError("session launch gate changed during cleanup")
                os.lseek(descriptor, 0, os.SEEK_SET)
                state = os.read(descriptor, 2)
                if state not in {b"0", b"1", b"2"}:
                    raise ManagerError("session launch gate state is invalid")
                if state in {b"0", b"2"}:
                    os.unlink(filename, dir_fd=registry_fd)
                    os.fsync(registry_fd)
            finally:
                os.close(descriptor)

    @staticmethod
    def release_launch_gate(
        gate_path: Path,
        gate_directory_fd: int,
        gate_fd: int,
        gate_identity: Tuple[int, int],
        *,
        allow_launch: bool,
    ) -> None:
        """Publish success/failure and release a gate without exposing argv."""
        try:
            gate_stat = os.fstat(gate_fd)
            validate_descriptor_acl(gate_fd, "session launch gate")
            current = os.stat(
                gate_path.name,
                dir_fd=gate_directory_fd,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(gate_stat.st_mode)
                or gate_stat.st_uid != os.getuid()
                or stat.S_IMODE(gate_stat.st_mode) != 0o600
                or gate_stat.st_size != 1
                or gate_stat.st_nlink != 1
                or (gate_stat.st_dev, gate_stat.st_ino) != gate_identity
                or (current.st_dev, current.st_ino) != gate_identity
                or current.st_nlink != 1
            ):
                raise ManagerError("session launch gate changed before release")
            os.lseek(gate_fd, 0, os.SEEK_SET)
            state = b"1" if allow_launch else b"0"
            if os.write(gate_fd, state) != 1:
                raise ManagerError("could not release session launch gate")
            os.ftruncate(gate_fd, 1)
            os.fsync(gate_fd)
        except BaseException:
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
            finally:
                os.close(gate_fd)
            raise
        if allow_launch:
            # Keep this descriptor open until the child acknowledges the exact
            # inode by writing state ``2`` and removing its path.  Downgrading
            # to SH prevents an EX_NB stale cleaner from winning before the
            # child obtains its own shared consumer lock.
            fcntl.flock(gate_fd, fcntl.LOCK_SH)
            return
        fcntl.flock(gate_fd, fcntl.LOCK_UN)
        os.close(gate_fd)
        SessionManager.remove_launch_gate(
            gate_path,
            gate_directory_fd,
            gate_identity,
        )

    @staticmethod
    def remove_launch_gate(
        gate_path: Path,
        gate_directory_fd: int,
        gate_identity: Tuple[int, int],
        timeout_seconds: float = 0.25,
    ) -> bool:
        """Cancel one inactive exact gate; never wait forever or unlink active."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            descriptor: Optional[int] = None
            try:
                descriptor = os.open(
                    gate_path.name,
                    os.O_RDWR | SessionManager.file_open_flags(),
                    dir_fd=gate_directory_fd,
                )
                metadata = os.fstat(descriptor)
                validate_descriptor_acl(descriptor, "session launch gate")
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_size != 1
                    or metadata.st_nlink != 1
                    or (metadata.st_dev, metadata.st_ino) != gate_identity
                ):
                    return False
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return False
                    os.close(descriptor)
                    descriptor = None
                    time.sleep(0.02)
                    continue
                current = os.stat(
                    gate_path.name,
                    dir_fd=gate_directory_fd,
                    follow_symlinks=False,
                )
                if (
                    current.st_dev,
                    current.st_ino,
                ) != gate_identity or current.st_nlink != 1:
                    return False
                os.lseek(descriptor, 0, os.SEEK_SET)
                state = os.read(descriptor, 2)
                if state not in {b"0", b"1", b"2"}:
                    return False
                if state == b"1":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    if os.write(descriptor, b"0") != 1:
                        return False
                    os.fsync(descriptor)
                os.unlink(gate_path.name, dir_fd=gate_directory_fd)
                os.fsync(gate_directory_fd)
                return True
            except FileNotFoundError:
                return True
            except OSError:
                return False
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    @staticmethod
    def wait_launch_gate_consumed(
        gate_path: Path,
        gate_directory_fd: int,
        gate_fd: int,
        gate_identity: Tuple[int, int],
        timeout_seconds: float = 5.0,
    ) -> bool:
        deadline = time.monotonic() + timeout_seconds
        try:
            while time.monotonic() < deadline:
                os.lseek(gate_fd, 0, os.SEEK_SET)
                acknowledged = os.read(gate_fd, 2) == b"2"
                try:
                    current = os.stat(
                        gate_path.name,
                        dir_fd=gate_directory_fd,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    if acknowledged:
                        return True
                except OSError:
                    return False
                else:
                    if (current.st_dev, current.st_ino) != gate_identity:
                        return False
                time.sleep(0.02)
            return False
        finally:
            os.close(gate_fd)

    @staticmethod
    def exact_session_target(physical_name: str) -> str:
        """Return tmux's exact session-name target syntax."""
        return f"={physical_name}:"

    def tmux(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(self.config.tmux_binary), *args],
            text=True,
            capture_output=capture,
            check=False,
        )
        if check and result.returncode != 0:
            raise ManagerError("tmux command failed")
        return result

    def global_guard_present(self) -> bool:
        """Check only presence; never read or forward the global value."""
        result = subprocess.run(
            [
                str(self.config.tmux_binary),
                "show-environment",
                "-g",
                INTERNAL_GUARD_ENV,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return result.returncode == 0

    def all_session_rows(self) -> List[Tuple[str, str, bool, str, str, int]]:
        result = self.tmux(
            [
                "list-sessions",
                "-F",
                (
                    "#{session_name}\t#{session_id}\t#{session_attached}"
                    "\t#{pid}\t#{start_time}\t#{session_activity}"
                ),
            ],
            check=False,
        )
        if result.returncode != 0:
            detail = (
                result.stderr or result.stdout or "tmux list-sessions failed"
            ).strip()
            lowered = detail.lower()
            if any(
                expected in lowered
                for expected in (
                    "no server running on",
                    "(no such file or directory)",
                    "(connection refused)",
                )
            ):
                return []
            raise ManagerError("tmux session inventory failed")

        rows: List[Tuple[str, str, bool, str, str, int]] = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 6:
                raise ManagerError("tmux returned malformed session identity metadata")
            (
                name,
                session_id,
                attached,
                server_pid,
                server_start_time,
                activity,
            ) = fields
            if (
                not SESSION_ID_RE.fullmatch(session_id)
                or not SERVER_IDENTITY_RE.fullmatch(attached)
                or not SERVER_IDENTITY_RE.fullmatch(server_pid)
                or not SERVER_IDENTITY_RE.fullmatch(server_start_time)
                or not SERVER_IDENTITY_RE.fullmatch(activity)
            ):
                raise ManagerError("tmux returned invalid session identity metadata")
            rows.append(
                (
                    name,
                    session_id,
                    bool(int(attached)),
                    server_pid,
                    server_start_time,
                    int(activity),
                )
            )
        return rows

    def session_snapshot_for(
        self, physical_name: str
    ) -> Optional[Tuple[str, str, str]]:
        for (
            name,
            session_id,
            _,
            server_pid,
            server_start_time,
            _,
        ) in self.all_session_rows():
            if name == physical_name:
                return session_id, server_pid, server_start_time
        return None

    def session_snapshot_for_id(
        self, expected_id: str
    ) -> Optional[Tuple[str, str, str]]:
        for (
            _,
            session_id,
            _,
            server_pid,
            server_start_time,
            _,
        ) in self.all_session_rows():
            if session_id == expected_id:
                return session_id, server_pid, server_start_time
        return None

    @staticmethod
    def valid_snapshot(snapshot: Tuple[str, str, str]) -> bool:
        session_id, server_pid, server_start_time = snapshot
        return bool(
            SESSION_ID_RE.fullmatch(session_id)
            and SERVER_IDENTITY_RE.fullmatch(server_pid)
            and SERVER_IDENTITY_RE.fullmatch(server_start_time)
        )

    @classmethod
    def snapshot_condition(
        cls,
        snapshot: Tuple[str, str, str],
        guard: Optional[str] = None,
    ) -> Optional[str]:
        if not cls.valid_snapshot(snapshot):
            return None
        if guard is not None and not re.fullmatch(r"[0-9a-f]{64}", guard):
            return None
        session_id, server_pid, server_start_time = snapshot
        identity = (
            "#{&&:"
            "#{==:#{session_id}," + session_id + "},"
            "#{&&:"
            "#{==:#{pid}," + server_pid + "},"
            "#{==:#{start_time}," + server_start_time + "}"
            "}"
            "}"
        )
        if guard is None:
            return identity
        return (
            "#{&&:" + identity + ",#{==:#{" + INTERNAL_GUARD_ENV + "}," + guard + "}}"
        )

    def run_snapshot_command(
        self,
        snapshot: Tuple[str, str, str],
        command: Sequence[str],
        *,
        target: Optional[str] = None,
        capture: bool = True,
        guard: Optional[str] = None,
    ) -> bool:
        """Run one tmux command only if the original server/session still exists."""
        condition = self.snapshot_condition(snapshot, guard)
        if condition is None:
            return False
        if guard is not None and self.global_guard_present():
            return False
        if not command or any(
            not TMUX_COMMAND_TOKEN_RE.fullmatch(argument) for argument in command
        ):
            return False
        not_run = "__codex_tmux_snapshot_mismatch__"
        # ``if-shell -F`` evaluates a tmux format, not a shell expression.  Its
        # branch is a tmux command-list argument; every token above is restricted
        # to a metacharacter-free allowlist before this required encoding step.
        tmux_command = " ".join(command)
        failure_command = (
            f"display-message -p {not_run}"
            if capture
            else "source-file /dev/null/__codex_tmux_snapshot_mismatch__"
        )
        result = self.tmux(
            [
                "if-shell",
                "-t",
                target or snapshot[0],
                "-F",
                condition,
                tmux_command,
                failure_command,
            ],
            check=False,
            capture=capture,
        )
        if result.returncode != 0:
            return False
        return not capture or result.stdout.strip() != not_run

    def set_snapshot_option(
        self,
        snapshot: Tuple[str, str, str],
        option_name: str,
        value: str,
    ) -> bool:
        return self.run_snapshot_command(
            snapshot,
            ["set-option", "-q", "-t", snapshot[0], option_name, value],
        )

    def session_environment(self, session_id: str, name: str) -> Optional[str]:
        result = self.tmux(
            ["show-environment", "-t", session_id, name],
            check=False,
        )
        if result.returncode != 0:
            return None
        prefix = name + "="
        rendered = result.stdout.rstrip("\n")
        if not rendered.startswith(prefix) or "\n" in rendered:
            return ""
        value = rendered[len(prefix) :]
        return value

    @staticmethod
    def ownership_guard(
        manager_id: str,
        logical_name: str,
        snapshot: Tuple[str, str, str],
        create_token: str,
    ) -> str:
        fields = (
            "codex-tmux-guard-v1",
            manager_id,
            SESSION_SCHEMA,
            logical_name,
            *snapshot,
            create_token,
        )
        return hashlib.sha256("\x00".join(fields).encode("utf-8")).hexdigest()

    def expected_guard(
        self,
        physical_name: str,
        snapshot: Tuple[str, str, str],
    ) -> Optional[str]:
        session_id = snapshot[0]
        if (
            self.session_snapshot_for(physical_name) != snapshot
            or self.option(session_id, MANAGER_OPTION) != self.config.manager_id
            or self.option(session_id, SCHEMA_OPTION) != SESSION_SCHEMA
        ):
            return None
        logical_name = self.logical_name(physical_name, session_id)
        create_token = self.option(session_id, CREATE_TOKEN_OPTION)
        if (
            logical_name is None
            or create_token is None
            or not re.fullmatch(r"[0-9a-f]{32}", create_token)
        ):
            return None
        guard = self.ownership_guard(
            self.config.manager_id,
            logical_name,
            snapshot,
            create_token,
        )
        if (
            self.option(session_id, MANAGER_OPTION) != self.config.manager_id
            or self.option(session_id, SCHEMA_OPTION) != SESSION_SCHEMA
            or self.logical_name(physical_name, session_id) != logical_name
            or self.option(session_id, CREATE_TOKEN_OPTION) != create_token
            or self.session_snapshot_for(physical_name) != snapshot
        ):
            return None
        return guard

    def ensure_atomic_guard(
        self,
        physical_name: str,
        snapshot: Tuple[str, str, str],
    ) -> Optional[str]:
        """Return or safely migrate the unshadowable session ownership guard."""
        if self.global_guard_present():
            return None
        expected = self.expected_guard(physical_name, snapshot)
        if expected is None:
            return None
        current = self.session_environment(snapshot[0], INTERNAL_GUARD_ENV)
        if current is not None and current != expected:
            return None
        if current is None:
            if not self.run_snapshot_command(
                snapshot,
                [
                    "set-environment",
                    "-t",
                    snapshot[0],
                    INTERNAL_GUARD_ENV,
                    expected,
                ],
            ):
                return None
        if (
            self.expected_guard(physical_name, snapshot) != expected
            or self.session_environment(snapshot[0], INTERNAL_GUARD_ENV) != expected
            or self.session_snapshot_for(physical_name) != snapshot
        ):
            return None
        return expected

    def session_id_for(self, physical_name: str) -> Optional[str]:
        snapshot = self.session_snapshot_for(physical_name)
        return snapshot[0] if snapshot else None

    def option(self, session_id: str, option_name: str) -> Optional[str]:
        result = self.tmux(
            ["show-options", "-qv", "-t", session_id, option_name],
            check=False,
        )
        if result.returncode != 0:
            return None
        value = result.stdout.rstrip("\n")
        return value or None

    def is_managed_id(self, session_id: str) -> bool:
        return (
            self.option(session_id, MANAGER_OPTION) == self.config.manager_id
            and self.option(session_id, SCHEMA_OPTION) == SESSION_SCHEMA
        )

    def verified_managed_snapshot(
        self, physical_name: str
    ) -> Optional[Tuple[str, str, str]]:
        snapshot = self.session_snapshot_for(physical_name)
        if not snapshot or not self.is_managed_id(snapshot[0]):
            return None
        if self.session_snapshot_for(physical_name) != snapshot:
            return None
        return snapshot

    def verified_managed_id(self, physical_name: str) -> Optional[str]:
        snapshot = self.verified_managed_snapshot(physical_name)
        return snapshot[0] if snapshot else None

    def wait_for_verified_id(
        self, physical_name: str, timeout_seconds: float = 5.0
    ) -> Optional[str]:
        deadline = time.monotonic() + timeout_seconds
        observed_snapshot: Optional[Tuple[str, str, str]] = None
        while True:
            snapshot = self.session_snapshot_for(physical_name)
            if not snapshot:
                return None
            if observed_snapshot is None:
                observed_snapshot = snapshot
            elif snapshot != observed_snapshot:
                return None
            session_id = snapshot[0]
            if self.is_managed_id(session_id):
                if self.session_snapshot_for(physical_name) == snapshot:
                    return session_id
                continue
            # The manager marker is deliberately published last.  Once any
            # nonempty marker is visible, a missing/wrong schema is therefore
            # terminal rather than an in-progress legitimate creation.  Retry
            # the complete check once to close the race where publication
            # finishes between the first check and this marker read.
            if self.option(session_id, MANAGER_OPTION) is not None:
                if (
                    self.is_managed_id(session_id)
                    and self.session_snapshot_for(physical_name) == snapshot
                ):
                    return session_id
                return None
            # ``after-new-session`` hooks run before the creator's tmux command
            # returns.  During that bounded interval the new session is visible
            # by name but cannot yet carry even its create token.  Keep polling
            # the same server/session snapshot; a genuinely foreign collision or
            # a restarted server still fails closed at the deadline.
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def cleanup_created_session(
        self, snapshot: Tuple[str, str, str], create_token: str
    ) -> None:
        """Remove only the exact partially-created session carrying our nonce.

        A global ``after-new-session`` hook may rename the session before this
        process gets another chance to address it by name.  tmux session IDs
        identify that object independently of its mutable name, while the server
        PID/start time prevent a reused ID on a replacement server from matching.
        """
        try:
            session_id = snapshot[0]
            if self.session_snapshot_for_id(session_id) != snapshot:
                return
            if self.option(session_id, CREATE_TOKEN_OPTION) != create_token:
                return
            if self.session_snapshot_for_id(session_id) != snapshot:
                return
            self.run_snapshot_command(
                snapshot,
                ["kill-session", "-t", session_id],
            )
        except (ManagerError, OSError):
            return

    def validate_name(self, requested: str, *, allow_prefix_alias: bool = True) -> str:
        """Validate a logical name, retaining shorthand compatibility when asked.

        Older shorthand/open invocations accepted tmux physical names such as
        ``codex-work``.  Explicit machine-facing commands must not do that:
        accepting both ``work`` and ``codex-work`` makes two distinct caller
        inputs address the same session.
        """
        if requested == "default":
            return "default"
        if requested == self.config.session_prefix:
            if allow_prefix_alias:
                return "default"
            raise ManagerError(
                "explicit session names must be logical names; use 'default' "
                "instead of the session prefix"
            )
        if requested.startswith(f"{self.config.session_prefix}-"):
            if not allow_prefix_alias:
                raise ManagerError(
                    "explicit session names must be logical names; omit the "
                    "configured session prefix"
                )
            requested = requested[len(self.config.session_prefix) + 1 :]
        if not NAME_RE.fullmatch(requested):
            raise ManagerError(
                "session names must start with an ASCII letter or number and use "
                "only letters, numbers, '-' or '_' (maximum 40 characters)"
            )
        return requested

    def physical_name(self, logical_name: str) -> str:
        if logical_name == "default":
            return self.config.session_prefix
        return f"{self.config.session_prefix}-{logical_name}"

    def logical_name(self, physical_name: str, session_id: str) -> Optional[str]:
        stored = self.option(session_id, LOGICAL_NAME_OPTION)
        if stored:
            candidate = stored
        elif physical_name == self.config.session_prefix:
            candidate = "default"
        else:
            prefix = f"{self.config.session_prefix}-"
            if not physical_name.startswith(prefix):
                return None
            candidate = physical_name[len(prefix) :]
        try:
            logical_name = self.validate_name(candidate, allow_prefix_alias=False)
        except ManagerError:
            return None
        if self.physical_name(logical_name) != physical_name:
            return None
        return logical_name

    def canonical_directory(self, value: Path) -> Path:
        try:
            resolved = value.expanduser().resolve(strict=True)
        except OSError as exc:
            raise ManagerError(
                f"directory does not exist: {terminal_safe(value)}"
            ) from exc
        if not resolved.is_dir():
            raise ManagerError(f"not a directory: {terminal_safe(resolved)}")
        home = Path.home().resolve()
        if resolved == Path(resolved.anchor) or resolved == home:
            raise ManagerError(
                "refusing broad working directory: "
                f"{terminal_safe(resolved)}; pass a project directory"
            )
        trusted_directory_identity(resolved, "working directory")
        return resolved

    def resolve_directory(
        self,
        requested: Optional[str],
        *,
        require_canonical_input: bool = False,
    ) -> Path:
        if requested:
            supplied = Path(requested)
            resolved = self.canonical_directory(supplied)
            if require_canonical_input and (
                not supplied.is_absolute()
                or str(supplied) != requested
                or supplied != resolved
            ):
                raise ManagerError("DIR must be an absolute canonical directory path")
            return resolved

        try:
            return self.canonical_directory(Path.cwd())
        except ManagerError:
            if self.config.default_directory is not None:
                return self.canonical_directory(self.config.default_directory)
            raise ManagerError(
                "no safe project directory is available; pass DIR or reinstall with "
                "--default-dir"
            )

    @staticmethod
    def directory_identity(path: Path) -> Tuple[int, int]:
        return trusted_directory_identity(path, "working directory")

    def create_session(
        self,
        logical_name: str,
        working_directory: Path,
        codex_args: Sequence[str] = (),
        expected_directory_identity: Optional[Tuple[int, int]] = None,
    ) -> Tuple[str, bool]:
        # Install and uninstall take the matching operation lock exclusively.
        # A nonblocking shared admission makes synchronous tmux hooks fail fast
        # instead of deadlocking while an uninstall is stopping sessions.
        with launch_admission(self.config.path.parent):
            self.revalidate_config_identity()
            return self._create_session_admitted(
                logical_name,
                working_directory,
                codex_args,
                expected_directory_identity,
            )

    def _create_session_admitted(
        self,
        logical_name: str,
        working_directory: Path,
        codex_args: Sequence[str] = (),
        expected_directory_identity: Optional[Tuple[int, int]] = None,
    ) -> Tuple[str, bool]:
        if self.global_guard_present():
            raise ManagerError("tmux global ownership guard name is occupied")
        self.ensure_registry()
        physical_name = self.physical_name(logical_name)
        try:
            existing = self.session_id_for(physical_name)
        except ManagerError as exc:
            raise ManagerError(
                f"could not create tmux session: {physical_name}"
            ) from exc
        if existing:
            managed = self.wait_for_verified_id(physical_name)
            if not managed:
                raise ManagerError(
                    f"an unmanaged tmux session already uses the name: {physical_name}"
                )
            return managed, False

        create_token = uuid.uuid4().hex
        encoded_directory = base64.urlsafe_b64encode(
            os.fsencode(str(working_directory))
        ).decode("ascii")
        bound_directory_identity = self.directory_identity(working_directory)
        if (
            expected_directory_identity is not None
            and bound_directory_identity != expected_directory_identity
        ):
            raise ManagerError("working directory identity changed before start")
        manager_script = Path(__file__).resolve(strict=True)
        gate_path, gate_fd, gate_identity, gate_directory_fd = self.create_launch_gate()
        gate_open = True
        command: List[str] = [
            "new-session",
            "-d",
            "-P",
            "-F",
            "#{session_id}\t#{pid}\t#{start_time}",
            "-s",
            physical_name,
            "-c",
            tmux_literal(working_directory),
            tmux_literal(sys.executable),
            "-I",
            tmux_literal(manager_script),
            "--internal-launch-gate",
            tmux_literal(gate_path),
            str(gate_identity[0]),
            str(gate_identity[1]),
            tmux_literal(self.config.codex_launcher),
            self.config.dependency_hashes["codex_launcher"],
            tmux_literal(self.config.codex_binary),
            self.config.dependency_hashes["codex_binary"],
            tmux_literal(working_directory),
            str(bound_directory_identity[0]),
            str(bound_directory_identity[1]),
            *(tmux_literal(argument) for argument in codex_args),
        ]
        try:
            self.revalidate_config_identity()
            result = self.tmux(command, check=False)
        except BaseException:
            try:
                try:
                    self.release_launch_gate(
                        gate_path,
                        gate_directory_fd,
                        gate_fd,
                        gate_identity,
                        allow_launch=False,
                    )
                except BaseException:
                    self.remove_launch_gate(
                        gate_path,
                        gate_directory_fd,
                        gate_identity,
                    )
                    raise
            finally:
                gate_open = False
                os.close(gate_directory_fd)
            raise
        try:
            if result.returncode == 0:
                returned = result.stdout.splitlines()[0] if result.stdout else ""
                fields = returned.split("\t")
                if len(fields) != 3:
                    raise ManagerError(
                        "tmux created a session without returning its full identity"
                    )
                snapshot = (fields[0], fields[1], fields[2])
                if not self.valid_snapshot(snapshot):
                    raise ManagerError("tmux returned an invalid new session identity")
                session_id = snapshot[0]
                try:
                    self.revalidate_config_identity()
                    for key, value in (
                        (CREATE_TOKEN_OPTION, create_token),
                        (SCHEMA_OPTION, SESSION_SCHEMA),
                        (LOGICAL_NAME_OPTION, logical_name),
                        (START_DIR_B64_OPTION, encoded_directory),
                        # Publish compatibility ownership after all metadata.
                        (MANAGER_OPTION, self.config.manager_id),
                    ):
                        if not self.set_snapshot_option(snapshot, key, value):
                            raise ManagerError(
                                "failed to set a new session ownership marker"
                            )
                    if self.session_snapshot_for(physical_name) != snapshot:
                        raise ManagerError("new session name changed during creation")
                    guard = self.ownership_guard(
                        self.config.manager_id,
                        logical_name,
                        snapshot,
                        create_token,
                    )
                    if not self.run_snapshot_command(
                        snapshot,
                        [
                            "set-environment",
                            "-t",
                            session_id,
                            INTERNAL_GUARD_ENV,
                            guard,
                        ],
                    ):
                        raise ManagerError("failed to commit session ownership")
                    if (
                        self.session_snapshot_for_id(session_id) != snapshot
                        or not self.is_managed_id(session_id)
                        or self.option(session_id, CREATE_TOKEN_OPTION) != create_token
                        or self.expected_guard(physical_name, snapshot) != guard
                        or self.session_environment(session_id, INTERNAL_GUARD_ENV)
                        != guard
                    ):
                        raise ManagerError(
                            "failed to verify the new session ownership marker"
                        )
                    # The launch gate keeps the pane alive until ownership and
                    # the durable record are committed, even if Codex exits at
                    # its first instruction after exec.
                    with self.locked_registry() as registry_fd:
                        self.write_record_locked(
                            registry_fd,
                            RegistryRecord(
                                logical_name=logical_name,
                                working_directory=str(working_directory),
                                last_activity=int(time.time()),
                            ),
                        )
                        self.revalidate_config_identity()
                        if self.global_guard_present():
                            raise ManagerError(
                                "tmux global ownership guard name is occupied"
                            )
                    # Gate acknowledgement and its failure cleanup may invoke
                    # synchronous tmux hooks.  Keep the durable record commit
                    # above atomic, then release the registry lock before any
                    # hook-capable tmux operation so a hook can safely call a
                    # read-only manager command.
                    try:
                        self.release_launch_gate(
                            gate_path,
                            gate_directory_fd,
                            gate_fd,
                            gate_identity,
                            allow_launch=True,
                        )
                    except BaseException:
                        gate_open = False
                        raise
                    try:
                        consumed = self.wait_launch_gate_consumed(
                            gate_path,
                            gate_directory_fd,
                            gate_fd,
                            gate_identity,
                        )
                    finally:
                        gate_open = False
                    if not consumed:
                        # The enclosing handler performs exact-session cleanup
                        # now that no registry lock is held.
                        raise ManagerError("session launch gate did not complete")
                except BaseException:
                    self.cleanup_created_session(snapshot, create_token)
                    if not gate_open:
                        self.remove_launch_gate(
                            gate_path,
                            gate_directory_fd,
                            gate_identity,
                            timeout_seconds=1.0,
                        )
                    raise
                return session_id, True

            managed = self.wait_for_verified_id(physical_name)
            if managed:
                return managed, False
            raise ManagerError(f"could not create tmux session: {physical_name}")
        finally:
            try:
                if gate_open:
                    try:
                        self.release_launch_gate(
                            gate_path,
                            gate_directory_fd,
                            gate_fd,
                            gate_identity,
                            allow_launch=False,
                        )
                    except BaseException:
                        self.remove_launch_gate(
                            gate_path,
                            gate_directory_fd,
                            gate_identity,
                        )
                        raise
            finally:
                os.close(gate_directory_fd)

    def attach_snapshot(
        self, physical_name: str, snapshot: Tuple[str, str, str]
    ) -> None:
        # This is the last operation before handing the terminal to tmux.  Read
        # both ownership markers and the full server/session snapshot again so
        # an ID reused by a replacement server is never accepted.
        if self.verified_managed_snapshot(physical_name) != snapshot:
            raise ManagerError("session identity changed before attach")
        guard = self.ensure_atomic_guard(physical_name, snapshot)
        if guard is None:
            raise ManagerError("session ownership changed before attach")
        command = (
            ["switch-client", "-t", snapshot[0]]
            if os.environ.get("TMUX")
            else ["attach-session", "-t", snapshot[0]]
        )
        sys.stdout.flush()
        sys.stderr.flush()
        if not self.run_snapshot_command(
            snapshot,
            command,
            target=self.exact_session_target(physical_name),
            capture=False,
            guard=guard,
        ):
            raise ManagerError("session identity changed before attach")

    def open_session(
        self,
        requested_name: str,
        requested_dir: Optional[str],
        codex_args: Sequence[str] = (),
        *,
        allow_prefix_alias: bool = True,
    ) -> None:
        self.preflight_codex()
        logical_name = self.validate_name(
            requested_name, allow_prefix_alias=allow_prefix_alias
        )
        physical_name = self.physical_name(logical_name)
        existing_id = self.session_id_for(physical_name)
        if existing_id:
            verified_id = self.wait_for_verified_id(physical_name)
            if not verified_id:
                raise ManagerError(
                    f"an unmanaged tmux session already uses the name: {physical_name}"
                )
            if requested_dir or codex_args:
                print(
                    f"Existing session '{logical_name}' found; new DIR/Codex arguments "
                    "are ignored.",
                    file=sys.stderr,
                )
            managed = self.managed_session_for(physical_name)
            if managed is None or managed.session_id != verified_id:
                raise ManagerError("session identity changed before attach")
            snapshot = (
                managed.session_id,
                managed.server_pid,
                managed.server_start_time,
            )
            if self.ensure_atomic_guard(physical_name, snapshot) is None:
                raise ManagerError("session ownership changed before attach")
            self.persist_session_record(
                managed.logical_name,
                managed.working_directory,
                managed.last_activity,
            )
            self.attach_snapshot(physical_name, snapshot)
            return

        working_directory = self.resolve_directory(
            requested_dir,
            require_canonical_input=not allow_prefix_alias,
        )
        directory_identity = self.directory_identity(working_directory)
        session_id, _ = self.create_session(
            logical_name,
            working_directory,
            codex_args,
            directory_identity,
        )
        created_snapshot = self.verified_managed_snapshot(physical_name)
        if created_snapshot is None or created_snapshot[0] != session_id:
            raise ManagerError("session identity changed before attach")
        self.attach_snapshot(physical_name, created_snapshot)

    def attach_session(self, requested_name: str) -> None:
        logical_name = self.validate_name(requested_name, allow_prefix_alias=False)
        physical_name = self.physical_name(logical_name)
        managed = self.managed_session_for(physical_name)
        if managed is None:
            if self.session_snapshot_for(physical_name) is not None:
                raise ManagerError(
                    f"refusing to attach to unmanaged session: {physical_name}"
                )
            if self.registry_record(logical_name) is not None:
                raise ManagerError(
                    f"session is closed: {logical_name}; use 'codex-tmux reopen "
                    f"{logical_name}'"
                )
            raise ManagerError(f"session is not running: {logical_name}")
        snapshot = (
            managed.session_id,
            managed.server_pid,
            managed.server_start_time,
        )
        if self.ensure_atomic_guard(physical_name, snapshot) is None:
            raise ManagerError("session ownership changed before attach")
        self.persist_session_record(
            logical_name,
            managed.working_directory,
            managed.last_activity,
        )
        self.attach_snapshot(physical_name, snapshot)

    def reopen_session(self, requested_name: str) -> None:
        self.preflight_codex()
        logical_name = self.validate_name(requested_name, allow_prefix_alias=False)
        physical_name = self.physical_name(logical_name)
        snapshot = self.session_snapshot_for(physical_name)
        if snapshot is not None:
            if self.verified_managed_snapshot(physical_name) == snapshot:
                raise ManagerError(
                    f"session is still running: {logical_name}; use 'codex-tmux "
                    f"attach {logical_name}'"
                )
            raise ManagerError(
                f"an unmanaged tmux session already uses the name: {physical_name}"
            )
        record = self.registry_record(logical_name)
        if record is None:
            raise ManagerError(f"no closed session is recorded: {logical_name}")
        working_directory = self.canonical_directory(Path(record.working_directory))
        if str(working_directory) != record.working_directory:
            raise ManagerError("recorded working directory is no longer canonical")
        print(
            f"Starting the official Codex resume picker for '{logical_name}'; "
            "choose the intended conversation. Session creation does not confirm "
            "chat restoration.",
            file=sys.stderr,
        )
        directory_identity = self.directory_identity(working_directory)
        session_id, created = self.create_session(
            logical_name,
            working_directory,
            ("resume",),
            directory_identity,
        )
        if not created:
            raise ManagerError(
                "another managed session won the reopen race; use "
                f"'codex-tmux attach {logical_name}'"
            )
        reopened = self.verified_managed_snapshot(physical_name)
        if reopened is None or reopened[0] != session_id:
            raise ManagerError("session identity changed before attach")
        self.attach_snapshot(physical_name, reopened)

    def start_session(
        self,
        requested_name: str,
        requested_dir: Optional[str],
        codex_args: Sequence[str] = (),
    ) -> None:
        self.preflight_codex()
        logical_name = self.validate_name(requested_name, allow_prefix_alias=False)
        physical_name = self.physical_name(logical_name)
        try:
            existing_id = self.session_id_for(physical_name)
        except ManagerError as exc:
            raise ManagerError(
                f"could not create tmux session: {physical_name}"
            ) from exc
        if existing_id:
            verified_id = self.wait_for_verified_id(physical_name)
            if not verified_id:
                raise ManagerError(
                    f"an unmanaged tmux session already uses the name: {physical_name}"
                )
            managed = self.managed_session_for(physical_name)
            if managed is None or managed.session_id != verified_id:
                raise ManagerError("session identity changed during start")
            snapshot = (
                managed.session_id,
                managed.server_pid,
                managed.server_start_time,
            )
            if self.ensure_atomic_guard(physical_name, snapshot) is None:
                raise ManagerError("session ownership changed during start")
            self.persist_session_record(
                managed.logical_name,
                managed.working_directory,
                managed.last_activity,
            )
            print(f"Session already exists: {logical_name}")
            return
        working_directory = self.resolve_directory(
            requested_dir,
            require_canonical_input=True,
        )
        directory_identity = self.directory_identity(working_directory)
        _, created = self.create_session(
            logical_name,
            working_directory,
            codex_args,
            directory_identity,
        )
        if created:
            print(
                f"Started detached session: {logical_name} "
                f"({terminal_safe(working_directory)})"
            )

    def stored_directory(self, session_id: str) -> Optional[str]:
        encoded = self.option(session_id, START_DIR_B64_OPTION)
        if encoded:
            try:
                decoded = base64.b64decode(
                    encoded.encode("ascii"), altchars=b"-_", validate=True
                )
                value = os.fsdecode(decoded)
            except (ValueError, UnicodeError):
                return None
        else:
            legacy_value = self.option(session_id, START_DIR_OPTION)
            if legacy_value is None:
                return None
            value = legacy_value
        try:
            validated = self.validate_record_path(value)
        except ManagerError:
            return None
        if Path(validated) == Path.home():
            return None
        return validated

    def managed_session_from_row(
        self,
        physical_name: str,
        session_id: str,
        attached: bool,
        server_pid: str,
        server_start_time: str,
        last_activity: int,
    ) -> Optional[Session]:
        snapshot = (session_id, server_pid, server_start_time)
        if not self.is_managed_id(session_id):
            return None
        if self.session_snapshot_for(physical_name) != snapshot:
            return None
        logical_name = self.logical_name(physical_name, session_id)
        working_directory = self.stored_directory(session_id)
        if logical_name is None or working_directory is None:
            return None
        guard = self.session_environment(session_id, INTERNAL_GUARD_ENV)
        if guard is not None and self.expected_guard(physical_name, snapshot) != guard:
            return None
        # Metadata is untrusted until ownership and the full server/session
        # identity are checked again after every field has been read.
        if (
            not self.is_managed_id(session_id)
            or self.session_environment(session_id, INTERNAL_GUARD_ENV) != guard
            or self.session_snapshot_for(physical_name) != snapshot
        ):
            return None
        return Session(
            physical_name=physical_name,
            logical_name=logical_name,
            session_id=session_id,
            server_pid=server_pid,
            server_start_time=server_start_time,
            attached=attached,
            working_directory=working_directory,
            last_activity=last_activity,
        )

    def managed_session_for(self, physical_name: str) -> Optional[Session]:
        # tmux falls back to the global environment when a session-local key is
        # absent.  Reject an occupied global guard once, before reading any
        # row's ownership metadata, so it can never satisfy a local guard read.
        if self.global_guard_present():
            raise ManagerError("tmux global ownership guard name is occupied")
        for row in self.all_session_rows():
            if row[0] == physical_name:
                return self.managed_session_from_row(*row)
        return None

    def managed_sessions(self) -> List[Session]:
        sessions, _ = self.session_inventory()
        return sessions

    def session_inventory(self) -> Tuple[List[Session], set[str]]:
        # Keep this presence-only check ahead of every session-local guard read.
        # Its value is intentionally neither captured nor rendered.
        if self.global_guard_present():
            raise ManagerError("tmux global ownership guard name is occupied")
        sessions: List[Session] = []
        rows = self.all_session_rows()
        occupied = {row[0] for row in rows}
        for row in rows:
            session = self.managed_session_from_row(*row)
            if session is not None:
                sessions.append(session)
        return sessions, occupied

    @staticmethod
    def view_sort_key(item: SessionView) -> Tuple[int, int, str, str]:
        state_order = {"attached": 0, "detached": 1, "closed": 2}
        return (
            state_order[item.state],
            -item.last_activity,
            item.logical_name.casefold(),
            item.logical_name,
        )

    def listed_sessions(self, *, include_closed: bool = True) -> List[SessionView]:
        # Every list mode validates an existing registry under LOCK_SH.  The
        # legacy JSON surface discards records after validation so it remains
        # live-only without weakening the shared consistency barrier.
        records = self.registry_records()
        if not include_closed:
            records = []
        # Take the tmux inventory after the registry snapshot.  This bounded
        # final recheck prevents a record from being presented as closed when a
        # managed or foreign same-name session already occupies its target.
        live_sessions, occupied_names = self.session_inventory()
        live_names = {item.logical_name for item in live_sessions}
        views = [
            SessionView(
                logical_name=item.logical_name,
                state="attached" if item.attached else "detached",
                working_directory=item.working_directory,
                last_activity=item.last_activity,
            )
            for item in live_sessions
        ]
        views.extend(
            SessionView(
                logical_name=record.logical_name,
                state="closed",
                working_directory=record.working_directory,
                last_activity=record.last_activity,
            )
            for record in records
            if record.logical_name not in live_names
            and self.physical_name(record.logical_name) not in occupied_names
        )
        return sorted(views, key=self.view_sort_key)

    @staticmethod
    def session_json(item: SessionView) -> Dict[str, str]:
        return {
            "name": item.logical_name,
            "state": item.state,
            "path": item.working_directory,
        }

    def machine_envelope(self) -> Dict[str, object]:
        return {
            "schema_version": MACHINE_SCHEMA_VERSION,
            "manager_version": VERSION,
            "namespace": {
                "manager_id": self.config.manager_id,
                "session_prefix": self.config.session_prefix,
            },
        }

    def list_sessions(self, json_format: Optional[str] = None) -> None:
        sessions = self.listed_sessions(include_closed=json_format != "legacy")
        if json_format == "legacy":
            print(
                json.dumps(
                    [self.session_json(item) for item in sessions],
                    indent=2,
                )
            )
            return
        if json_format == "v1":
            payload = self.machine_envelope()
            payload["sessions"] = [self.session_json(item) for item in sessions]
            print(json.dumps(payload, indent=2))
            return
        if not sessions:
            print("No managed Codex tmux sessions are running.")
            return
        print(f"{'NAME':<18} {'STATE':<10} PATH")
        for item in sessions:
            safe_name = terminal_safe(item.logical_name)
            print(
                f"{safe_name:<18} {item.state:<10} "
                f"{terminal_safe(item.working_directory)}"
            )

    def status_session(self, requested_name: str, as_json_v1: bool = False) -> None:
        logical_name = self.validate_name(requested_name, allow_prefix_alias=False)
        physical_name = self.physical_name(logical_name)
        record = self.registry_record(logical_name)
        # Inventory after the registry snapshot so a current same-name live
        # session always wins over a durable record.
        managed = self.managed_session_for(physical_name)
        if managed is not None:
            result: Dict[str, object] = {
                "name": logical_name,
                "status": "managed",
                "state": "attached" if managed.attached else "detached",
                "path": managed.working_directory,
            }
        elif self.session_snapshot_for(physical_name) is not None:
            # Foreign and incompatible sessions are opaque to callers.  An
            # occupied result is sufficient to stop before a mutating action.
            result = {"name": logical_name, "status": "occupied"}
        else:
            if record is None:
                result = {"name": logical_name, "status": "absent"}
            else:
                result = {
                    "name": logical_name,
                    "status": "recorded",
                    "state": "closed",
                    "path": record.working_directory,
                }

        if as_json_v1:
            payload = self.machine_envelope()
            payload["session"] = result
            print(json.dumps(payload, indent=2))
            return

        status = str(result["status"])
        if status in {"managed", "recorded"}:
            print(
                "Session {} is {}, {} ({})".format(
                    terminal_safe(logical_name),
                    status,
                    terminal_safe(result["state"]),
                    terminal_safe(result["path"]),
                )
            )
        elif status == "absent":
            print(f"Session is not running: {terminal_safe(logical_name)}")
        else:
            print(f"Session name is occupied: {terminal_safe(logical_name)}")

    def kill_snapshot(
        self,
        physical_name: str,
        expected_id: str,
        expected_pid: str,
        expected_start_time: str,
    ) -> bool:
        """Kill only the still-current, owned member of a session snapshot.

        Session ownership is read explicitly from the session option scope;
        tmux format lookup for ``#{@option}`` can be shadowed by a window option.
        The final server identity and session ID conditions are evaluated by tmux
        together with the kill, so neither a rename/replacement nor session-ID
        reuse after a server restart can redirect the action.
        """
        if (
            not SESSION_ID_RE.fullmatch(expected_id)
            or not SERVER_IDENTITY_RE.fullmatch(expected_pid)
            or not SERVER_IDENTITY_RE.fullmatch(expected_start_time)
        ):
            return False
        if not self.is_managed_id(expected_id):
            print(
                f"Ownership marker changed; not stopping {physical_name}.",
                file=sys.stderr,
            )
            return False
        snapshot = (expected_id, expected_pid, expected_start_time)
        guard = self.ensure_atomic_guard(physical_name, snapshot)
        if guard is None:
            return False
        return self.run_snapshot_command(
            snapshot,
            ["kill-session", "-t", expected_id],
            target=self.exact_session_target(physical_name),
            guard=guard,
        )

    def stop_session(self, requested_name: str) -> None:
        logical_name = self.validate_name(requested_name, allow_prefix_alias=False)
        physical_name = self.physical_name(logical_name)
        managed = self.managed_session_for(physical_name)
        if managed is None:
            if self.session_id_for(physical_name):
                raise ManagerError(
                    f"refusing to stop unmanaged session: {physical_name}"
                )
            raise ManagerError(f"session is not running: {logical_name}")
        snapshot = (
            managed.session_id,
            managed.server_pid,
            managed.server_start_time,
        )
        if self.ensure_atomic_guard(physical_name, snapshot) is None:
            raise ManagerError(f"could not stop session: {logical_name}")
        base_record = RegistryRecord(
            logical_name=logical_name,
            working_directory=self.validate_record_path(managed.working_directory),
            last_activity=managed.last_activity,
        )
        with self.locked_registry() as registry_fd:
            if self.ensure_atomic_guard(physical_name, snapshot) is None:
                raise ManagerError(
                    f"session ownership changed before stop: {logical_name}"
                )
            existing = self.read_record_locked(registry_fd, logical_name)
            if (
                existing is not None
                and existing.last_activity > base_record.last_activity
            ):
                base_record = RegistryRecord(
                    logical_name=logical_name,
                    working_directory=base_record.working_directory,
                    last_activity=existing.last_activity,
                )
            self.write_record_locked(registry_fd, base_record)
        if not self.kill_snapshot(physical_name, *snapshot):
            raise ManagerError(f"could not stop session: {logical_name}")
        stopped_at = int(time.time())
        with self.locked_registry() as registry_fd:
            current = self.read_record_locked(registry_fd, logical_name)
            # A synchronous tmux hook may have started a new same-name
            # lifecycle after the exact old snapshot was killed.  Preserve its
            # record instead of overwriting it with the stopped lifecycle.
            if current is None or current == base_record:
                self.write_record_locked(
                    registry_fd,
                    RegistryRecord(
                        logical_name=logical_name,
                        working_directory=base_record.working_directory,
                        last_activity=max(base_record.last_activity, stopped_at),
                    ),
                )
        print(f"Stopped session: {logical_name}")

    def current_session_id(self) -> Optional[str]:
        if not os.environ.get("TMUX"):
            return None
        result = self.tmux(["display-message", "-p", "#{session_id}"], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def stop_all(self, assume_yes: bool) -> None:
        snapshot = self.managed_sessions()
        if not snapshot:
            print("No managed Codex tmux sessions are running.")
            return

        print("Sessions to stop:")
        for item in snapshot:
            print(f"  - {terminal_safe(item.logical_name)}")

        if not assume_yes:
            if not sys.stdin.isatty():
                raise ManagerError("stop-all requires an interactive terminal or --yes")
            answer = input(f"Stop all {len(snapshot)} managed sessions? [y/N] ").strip()
            if answer.lower() not in {"y", "yes"}:
                print("Cancelled.")
                return

        current_id = self.current_session_id()
        ordered = [item for item in snapshot if item.session_id != current_id]
        ordered.extend(item for item in snapshot if item.session_id == current_id)
        for item in ordered:
            item_snapshot = (
                item.session_id,
                item.server_pid,
                item.server_start_time,
            )
            if self.ensure_atomic_guard(item.physical_name, item_snapshot) is None:
                raise ManagerError(
                    f"session ownership changed before stop: {item.logical_name}"
                )
        stopped = 0
        failed = 0
        base_records: Dict[str, RegistryRecord] = {}
        with self.locked_registry() as registry_fd:
            for item in ordered:
                item_snapshot = (
                    item.session_id,
                    item.server_pid,
                    item.server_start_time,
                )
                if self.ensure_atomic_guard(item.physical_name, item_snapshot) is None:
                    raise ManagerError(
                        "session ownership changed before stop: {}".format(
                            item.logical_name
                        )
                    )
            for item in ordered:
                record = RegistryRecord(
                    logical_name=item.logical_name,
                    working_directory=self.validate_record_path(item.working_directory),
                    last_activity=item.last_activity,
                )
                existing = self.read_record_locked(registry_fd, item.logical_name)
                if (
                    existing is not None
                    and existing.last_activity > record.last_activity
                ):
                    record = RegistryRecord(
                        logical_name=item.logical_name,
                        working_directory=record.working_directory,
                        last_activity=existing.last_activity,
                    )
                self.write_record_locked(registry_fd, record)
                base_records[item.logical_name] = record
        stopped_records: List[Tuple[RegistryRecord, int]] = []
        for item in ordered:
            if self.kill_snapshot(
                item.physical_name,
                item.session_id,
                item.server_pid,
                item.server_start_time,
            ):
                stopped += 1
                stopped_records.append(
                    (base_records[item.logical_name], int(time.time()))
                )
            else:
                failed += 1
        if stopped_records:
            with self.locked_registry() as registry_fd:
                for base, stopped_at in stopped_records:
                    current = self.read_record_locked(registry_fd, base.logical_name)
                    if current is not None and current != base:
                        continue
                    self.write_record_locked(
                        registry_fd,
                        RegistryRecord(
                            logical_name=base.logical_name,
                            working_directory=base.working_directory,
                            last_activity=max(base.last_activity, stopped_at),
                        ),
                    )
        if failed:
            raise ManagerError(f"partial stop: {stopped} stopped, {failed} failed")
        print(f"Stopped {stopped} managed sessions.")

    def doctor(self) -> None:
        self.preflight_codex()
        tmux_version = self.validated_tmux_version()
        sessions = self.listed_sessions()
        live_count = sum(item.state != "closed" for item in sessions)
        closed_count = sum(item.state == "closed" for item in sessions)
        print(f"config: {terminal_safe(self.config.path)}")
        print(
            f"tmux: {terminal_safe(tmux_version)} "
            f"({terminal_safe(self.config.tmux_binary)})"
        )
        print(f"Codex binary: {terminal_safe(self.config.codex_binary)}")
        print(f"Codex account home: {terminal_safe(self.config.codex_home)}")
        print(f"Codex launcher: {terminal_safe(self.config.codex_launcher)}")
        print(f"session prefix: {self.config.session_prefix}")
        print(f"managed sessions: {live_count}")
        print(f"recorded closed sessions: {closed_count}")
        print("registry permissions: 0700 directory, 0600 records")
        print(f"inside tmux: {'yes' if os.environ.get('TMUX') else 'no'}")


def run_internal_launch_gate(args: Sequence[str]) -> int:
    """Wait for an ownership commit, then exec the pinned account launcher."""
    if len(args) < 10:
        return 125
    (
        gate_raw,
        gate_device_raw,
        gate_inode_raw,
        launcher_raw,
        launcher_digest_raw,
        codex_binary_raw,
        codex_binary_digest_raw,
        directory_raw,
        directory_device_raw,
        directory_inode_raw,
        *codex_args,
    ) = args
    if not all(
        value.isdigit()
        for value in (
            gate_device_raw,
            gate_inode_raw,
            directory_device_raw,
            directory_inode_raw,
        )
    ):
        return 125
    if not DEPENDENCY_HASH_RE.fullmatch(
        launcher_digest_raw
    ) or not DEPENDENCY_HASH_RE.fullmatch(codex_binary_digest_raw):
        return 125
    gate_path = Path(gate_raw)
    if (
        not gate_path.is_absolute()
        or os.path.normpath(str(gate_path)) != str(gate_path)
        or not re.fullmatch(r"\.gate-[0-9a-f]{32}", gate_path.name)
        or not re.fullmatch(r"sessions-[0-9a-f]{24}", gate_path.parent.name)
    ):
        return 125
    try:
        if gate_path.parent.resolve(strict=True) != gate_path.parent:
            return 125
        parent_fd = os.open(gate_path.parent, SessionManager.directory_open_flags())
    except (OSError, ManagerError):
        return 125
    gate_fd: Optional[int] = None
    try:
        parent_stat = os.fstat(parent_fd)
        validate_descriptor_acl(parent_fd, "session launch gate parent")
        if (
            not stat.S_ISDIR(parent_stat.st_mode)
            or parent_stat.st_uid != os.getuid()
            or stat.S_IMODE(parent_stat.st_mode) != 0o700
        ):
            return 125
        try:
            gate_fd = os.open(
                gate_path.name,
                os.O_RDWR | SessionManager.file_open_flags(),
                dir_fd=parent_fd,
            )
        except OSError:
            return 125
        gate_stat = os.fstat(gate_fd)
        validate_descriptor_acl(gate_fd, "session launch gate")
        expected_identity = (int(gate_device_raw), int(gate_inode_raw))
        if (
            not stat.S_ISREG(gate_stat.st_mode)
            or gate_stat.st_uid != os.getuid()
            or stat.S_IMODE(gate_stat.st_mode) != 0o600
            or gate_stat.st_size != 1
            or gate_stat.st_nlink != 1
            or (gate_stat.st_dev, gate_stat.st_ino) != expected_identity
        ):
            return 125
        deadline = time.monotonic() + 15.0
        while True:
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return 125
                time.sleep(0.02)
        current = os.stat(gate_path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            current.st_dev,
            current.st_ino,
        ) != expected_identity or current.st_nlink != 1:
            return 125
        os.lseek(gate_fd, 0, os.SEEK_SET)
        state = os.read(gate_fd, 2)
        if state != b"1":
            try:
                os.unlink(gate_path.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except OSError:
                pass
            return 125
        launcher = Path(launcher_raw)
        codex_binary = Path(codex_binary_raw)
        working_directory = Path(directory_raw)
        try:
            validate_dependency_executable(launcher, "Codex account launcher")
            launcher_digest = secure_file_digest(launcher, "Codex account launcher")
            validate_dependency_executable(codex_binary, "pinned Codex binary")
            codex_binary_digest = secure_file_digest(
                codex_binary, "pinned Codex binary"
            )
        except (OSError, ManagerError):
            return 125
        if (
            not launcher.is_absolute()
            or launcher_digest != launcher_digest_raw
            or not codex_binary.is_absolute()
            or codex_binary_digest != codex_binary_digest_raw
            or not working_directory.is_absolute()
            or os.path.normpath(str(working_directory)) != str(working_directory)
            or any(part in {".", ".."} for part in working_directory.parts)
        ):
            return 125
        directory_fd: Optional[int] = None
        try:
            directory_fd = os.open(
                working_directory,
                SessionManager.directory_open_flags(),
            )
        except (OSError, ManagerError):
            return 125
        try:
            directory_stat = os.fstat(directory_fd)
            validate_descriptor_acl(directory_fd, "working directory")
            expected_directory_identity = (
                int(directory_device_raw),
                int(directory_inode_raw),
            )
            if (
                not stat.S_ISDIR(directory_stat.st_mode)
                or (directory_stat.st_dev, directory_stat.st_ino)
                != expected_directory_identity
            ):
                return 125
            # ``fchdir`` binds the process cwd to the approved inode.  Codex
            # receives ``-C .`` rather than the mutable input pathname, so it
            # resolves its directory relative to this bound cwd.  The launcher
            # is a direct ``exec`` wrapper and cannot change that cwd.
            os.fchdir(directory_fd)
        except (OSError, ManagerError):
            return 125
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
        os.lseek(gate_fd, 0, os.SEEK_SET)
        if os.write(gate_fd, b"2") != 1:
            return 125
        os.ftruncate(gate_fd, 1)
        os.fsync(gate_fd)
        try:
            os.unlink(gate_path.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            return 125
    finally:
        if gate_fd is not None:
            try:
                fcntl.flock(gate_fd, fcntl.LOCK_UN)
            finally:
                os.close(gate_fd)
        os.close(parent_fd)
    # A pre-existing tmux global environment entry with this private name must
    # never reach the official Codex process.  Remove the key without reading
    # or exposing its value; the authoritative copy remains session-scoped in
    # the tmux server for final CAS checks.
    if INTERNAL_GUARD_ENV in os.environ:
        del os.environ[INTERNAL_GUARD_ENV]
    os.execv(
        str(launcher),
        [str(launcher), "-C", ".", *codex_args],
    )
    return 125


HELP = """Persistent named Codex CLI sessions with tmux.

Usage:
  codex-tmux                             Create or attach the default session
  codex-tmux NAME [DIR] [-- CODEX_ARGS] Create or attach a named session
  codex-tmux open NAME [DIR] [-- ...]   Explicit form of the command above
  codex-tmux start NAME [DIR] [-- ...]  Create without attaching
  codex-tmux attach NAME                Attach only to a live managed session
  codex-tmux reopen NAME                Run the `codex resume` picker for a record
  codex-tmux list [--json|--json-v1]    List managed sessions
  codex-tmux --namespace --json-v1      Print only this manager's namespace
  codex-tmux --status NAME --json-v1    Inspect one name without mutating it
  codex-tmux stop NAME                  Stop one managed session
  codex-tmux stop-all [--yes]           Stop all managed sessions
  codex-tmux doctor                     Check the installation
  codex-tmux help                       Show this help

The official `codex` command is unchanged by the default installation.
"""


def need_arity(args: Sequence[str], minimum: int, maximum: int) -> None:
    if not minimum <= len(args) <= maximum:
        raise ManagerError("invalid arguments; run 'codex-tmux help' for usage")


def split_codex_args(args: Sequence[str]) -> Tuple[List[str], List[str]]:
    values = list(args)
    if "--" not in values:
        return values, []
    separator = values.index("--")
    return values[:separator], values[separator + 1 :]


def run(argv: Sequence[str]) -> int:
    require_supported_python()
    args = list(argv)
    if args[:1] == ["--internal-launch-gate"]:
        return run_internal_launch_gate(args[1:])
    config_path = default_config_path()
    if args[:1] == ["--config"]:
        if len(args) < 2:
            raise ManagerError("--config requires a path")
        config_path = Path(args[1]).expanduser()
        args = args[2:]

    if args == ["--version"]:
        print(VERSION)
        return 0

    if args and args[0] in {"help", "-h", "--help"}:
        need_arity(args[1:], 0, 0)
        print(HELP)
        return 0

    manager = SessionManager(load_config(config_path))
    namespace_request = args == ["--namespace", "--json-v1"]
    manager.preflight_tmux_and_python(probe_tmux_version=not namespace_request)
    if namespace_request:
        print(json.dumps(manager.machine_envelope(), indent=2))
        return 0
    if not args:
        manager.open_session("default", None)
        return 0

    command, rest = args[0], args[1:]
    if command in {"list", "ls"}:
        if rest not in ([], ["--json"], ["--json-v1"]):
            raise ManagerError("list accepts only --json or --json-v1")
        manager.list_sessions(
            json_format=(
                "legacy"
                if rest == ["--json"]
                else "v1"
                if rest == ["--json-v1"]
                else None
            )
        )
    elif command == "--status":
        if len(rest) not in (1, 2) or (len(rest) == 2 and rest[1] != "--json-v1"):
            raise ManagerError("--status requires NAME and accepts only --json-v1")
        manager.status_session(rest[0], as_json_v1=len(rest) == 2)
    elif command in {"open", "new"}:
        manager_args, codex_args = split_codex_args(rest)
        need_arity(manager_args, 1, 2)
        manager.open_session(
            manager_args[0],
            manager_args[1] if len(manager_args) == 2 else None,
            codex_args,
            allow_prefix_alias=False,
        )
    elif command == "attach":
        need_arity(rest, 1, 1)
        manager.attach_session(rest[0])
    elif command == "reopen":
        need_arity(rest, 1, 1)
        manager.reopen_session(rest[0])
    elif command == "start":
        manager_args, codex_args = split_codex_args(rest)
        need_arity(manager_args, 1, 2)
        manager.start_session(
            manager_args[0],
            manager_args[1] if len(manager_args) == 2 else None,
            codex_args,
        )
    elif command in {"stop", "kill", "rm"}:
        need_arity(rest, 1, 1)
        manager.stop_session(rest[0])
    elif command == "stop-all":
        if rest not in ([], ["--yes"]):
            raise ManagerError("stop-all accepts only --yes")
        manager.stop_all(assume_yes=rest == ["--yes"])
    elif command == "doctor":
        need_arity(rest, 0, 0)
        manager.doctor()
    else:
        if command in RESERVED:
            raise ManagerError("reserved names require 'codex-tmux open NAME [DIR]'")
        manager_args, codex_args = split_codex_args(rest)
        need_arity(manager_args, 0, 1)
        manager.open_session(
            command,
            manager_args[0] if manager_args else None,
            codex_args,
        )
    return 0


def main() -> int:
    try:
        return run(sys.argv[1:])
    except ManagerError as exc:
        print(f"codex-tmux: {exc}", file=sys.stderr)
        return 1
    except OSError:
        # OSError details can include attacker-controlled paths or terminal
        # escapes.  The CLI boundary must not surface either to integrations.
        print("codex-tmux: operating system error", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
