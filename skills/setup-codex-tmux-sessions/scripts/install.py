#!/usr/bin/env python3
"""Install the Codex tmux session manager without modifying Codex itself."""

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
import struct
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
NATIVE_HOST_PLATFORM = sys.platform
DEPENDENCY_HASH_KEYS = {
    "python_binary",
    "tmux_binary",
    "codex_binary",
    "codex_launcher",
}
MAX_NATIVE_LOAD_COMMANDS = 4096
MAX_NATIVE_FAT_ARCHITECTURES = 128
MAX_NATIVE_HOST_SLICES = 8
MAX_NATIVE_TABLE_SIZE = 64 * 1024 * 1024
MINIMUM_TMUX_VERSION = (3, 1, 3)  # tmux 3.1c; earlier upstream is vulnerable.
ELF64_HEADER_SIZE = 64
ELF64_PROGRAM_HEADER_SIZE = 56
MACHO64_HEADER_SIZE = 32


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
    p.add_argument(
        "--codex-bin",
        help="Path to a native Codex executable or recognized official npm wrapper.",
    )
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


class SkillDestinationChangedError(RuntimeError):
    """The copied skill path can no longer be proven installer-owned."""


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
        # A root-owned sticky directory such as /tmp cannot be used by another
        # account to replace this account's entries.  Other writable directories can.
        if writable_by_others and not (
            metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        ):
            fail("refusing {} writable by another account: {}".format(label, path))
    finally:
        os.close(descriptor)
    return True


def validate_path(path: Path, label: str, leaf_may_be_missing: bool = True) -> None:
    """Reject symlinked or locally replaceable existing components, without resolving."""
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


def executable(value: Optional[str], name: str) -> str:
    candidate = value or shutil.which(name)
    if not candidate:
        fail("{} was not found; pass --{}-bin.".format(name, name))
    path = validated_executable_path(Path(candidate), "{} executable".format(name))
    return str(path)


def tmux_version(tmux_bin: str) -> Tuple[int, int, int]:
    """Return a monotonic tmux release key from its argv-safe version probe."""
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
    release_match = re.fullmatch(r"tmux[ \t]+(\d+)\.(\d+)([a-z]|-rc\d*)?", output)
    match = next_match or release_match
    if match is None:
        fail("could not parse tmux version: {!r}".format(result.stdout.strip()))
    suffix = "" if next_match is not None else (match.group(3) or "")
    patch = -1 if next_match is not None or suffix.startswith("-rc") else 0
    if len(suffix) == 1:
        patch = ord(suffix) - ord("a") + 1
    return int(match.group(1)), int(match.group(2)), patch


def require_supported_tmux(tmux_bin: str) -> None:
    version = tmux_version(tmux_bin)
    if version < MINIMUM_TMUX_VERSION:
        fail("tmux >= 3.1c is required")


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
        validate_descriptor_acl(fd, label)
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
DescriptorState = Tuple[int, int, int]
TreeRecord = Tuple[str, bytes, int, bytes]
StableNodeState = Tuple[int, int, int, int, int, int, int, int]


def stable_node_state(metadata: os.stat_result) -> StableNodeState:
    """Return mutation-sensitive metadata for one opened tree entry."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def require_path_binds_descriptor(
    path: Path,
    descriptor: int,
    expected: Optional[DescriptorState],
    label: str,
) -> DescriptorState:
    """Prove that a canonical pathname still names one open directory."""
    try:
        before = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, label)
        current = os.lstat(path)
        after = os.fstat(descriptor)
    except (OSError, RuntimeError) as exc:
        raise SkillDestinationChangedError(
            "{} path no longer names the opened directory; retry".format(label)
        ) from exc
    before_state = (before.st_dev, before.st_ino, before.st_ctime_ns)
    current_state = (current.st_dev, current.st_ino, current.st_ctime_ns)
    after_state = (after.st_dev, after.st_ino, after.st_ctime_ns)
    if (
        not stat.S_ISDIR(before.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or not stat.S_ISDIR(after.st_mode)
        or before_state != current_state
        or current_state != after_state
        or (expected is not None and after_state != expected)
    ):
        raise SkillDestinationChangedError(
            "{} path no longer names the opened directory; retry".format(label)
        )
    return after_state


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
        self.mutation_ctime_ns: Optional[int] = None
        self.deleted = False


class Rollback:
    """Restore touched paths if a later install action fails."""

    def __init__(self) -> None:
        self._snapshots: List[Snapshot] = []
        self._created_directories: List[Tuple[Path, Tuple[int, int]]] = []
        self._preserved_paths: set[Path] = set()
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
        self,
        path: Path,
        identity: Optional[Tuple[int, int]] = None,
        ctime_ns: Optional[int] = None,
    ) -> None:
        snapshot = self._snapshot(path)
        snapshot.mutation_identity = identity or file_identity(path)
        snapshot.mutation_ctime_ns = ctime_ns
        snapshot.deleted = False

    def register_deleted(self, path: Path) -> None:
        snapshot = self._snapshot(path)
        snapshot.mutation_identity = None
        snapshot.mutation_ctime_ns = None
        snapshot.deleted = True

    def preserve(self, path: Path) -> None:
        """Never remove a path whose installer ownership became ambiguous."""
        self._snapshot(path)
        self._preserved_paths.add(path)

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
                if path in self._preserved_paths:
                    change = (
                        "created" if snapshot.original_identity is None else "changed"
                    )
                    failures.append(
                        "{}: concurrently {} path preserved".format(path, change)
                    )
                    continue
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
                    mutation_matches = (
                        snapshot.mutation_identity is not None
                        and identity_matches(path, snapshot.mutation_identity)
                    )
                    if mutation_matches and snapshot.mutation_ctime_ns is not None:
                        try:
                            mutation_matches = (
                                os.lstat(path).st_ctime_ns == snapshot.mutation_ctime_ns
                            )
                        except OSError:
                            mutation_matches = False
                    if not mutation_matches:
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


def native_host_cpu_type() -> int:
    machine = os.uname().machine.lower()
    if machine in {"x86_64", "amd64"}:
        return 0x01000007
    if machine in {"arm64", "aarch64"}:
        return 0x0100000C
    fail("unsupported native Codex architecture: {}".format(machine))


def native_host_elf_machine() -> int:
    machine = os.uname().machine.lower()
    if machine in {"x86_64", "amd64"}:
        return 62
    if machine in {"arm64", "aarch64"}:
        return 183
    fail("unsupported native Codex architecture: {}".format(machine))


def _validate_native_region(offset: int, size: int, file_size: int) -> None:
    if offset < 0 or size < 0 or offset > file_size or size > file_size - offset:
        fail("native executable has an out-of-bounds region")


def _pread_exact(descriptor: int, offset: int, size: int, file_size: int) -> bytes:
    _validate_native_region(offset, size, file_size)
    if size > MAX_NATIVE_TABLE_SIZE:
        fail("native executable has an excessive table")
    try:
        result = os.pread(descriptor, size, offset)
    except OSError as exc:
        fail("cannot inspect native executable: {}".format(exc))
    if len(result) != size:
        fail("native executable is truncated")
    return result


def _unpack_native(format_string: str, data: bytes) -> Tuple[int, ...]:
    try:
        return cast(Tuple[int, ...], struct.unpack(format_string, data))
    except struct.error as exc:
        fail("malformed native executable header: {}".format(exc))


def _validate_elf64_descriptor(descriptor: int, file_size: int) -> None:
    if not NATIVE_HOST_PLATFORM.startswith("linux"):
        fail("ELF executable is not compatible with this host")
    header = _pread_exact(descriptor, 0, ELF64_HEADER_SIZE, file_size)
    if header[:4] != b"\x7fELF":
        fail("malformed ELF executable")
    if header[4:7] != b"\x02\x01\x01":
        fail("ELF executable must be 64-bit little-endian version 1")
    (
        executable_type,
        machine,
        version,
        entry,
        program_offset,
        _section_offset,
        _flags,
        header_size,
        program_entry_size,
        program_count,
        _section_entry_size,
        _section_count,
        _section_names,
    ) = _unpack_native("<HHIQQQIHHHHHH", header[16:])
    if executable_type not in {2, 3} or version != 1:
        fail("ELF executable is not ET_EXEC or ET_DYN")
    if machine != native_host_elf_machine():
        fail("ELF executable architecture does not match this host")
    if (
        header_size != ELF64_HEADER_SIZE
        or program_entry_size != ELF64_PROGRAM_HEADER_SIZE
    ):
        fail("ELF executable has an invalid header size")
    if not 0 < program_count <= MAX_NATIVE_LOAD_COMMANDS:
        fail("ELF executable has an invalid program-header count")
    table_size = program_entry_size * program_count
    if program_offset < header_size or table_size > MAX_NATIVE_TABLE_SIZE:
        fail("ELF executable has an invalid program-header table")
    program_headers = _pread_exact(descriptor, program_offset, table_size, file_size)
    if entry == 0:
        fail("ELF executable has no entry point")
    entry_in_executable_segment = False
    interpreter_count = 0
    maximum_uint64 = (1 << 64) - 1
    for index in range(program_count):
        program_header = program_headers[
            index * program_entry_size : (index + 1) * program_entry_size
        ]
        (
            segment_type,
            segment_flags,
            segment_offset,
            virtual_address,
            _physical_address,
            file_bytes,
            memory_bytes,
            alignment,
        ) = _unpack_native("<IIQQQQQQ", program_header)
        _validate_native_region(segment_offset, file_bytes, file_size)
        if file_bytes > memory_bytes:
            fail("ELF executable segment filesz exceeds memsz")
        if (
            virtual_address > maximum_uint64 - memory_bytes
            or virtual_address > maximum_uint64 - file_bytes
        ):
            fail("ELF executable segment address overflows")
        if alignment not in {0, 1}:
            if alignment & (alignment - 1):
                fail("ELF executable segment alignment is not a power of two")
            if segment_offset % alignment != virtual_address % alignment:
                fail("ELF executable segment alignment is inconsistent")
        if segment_type == 3:
            interpreter_count += 1
            if interpreter_count > 1 or not 2 <= file_bytes <= 4096:
                fail("ELF executable has an invalid PT_INTERP size or count")
            interpreter = _pread_exact(
                descriptor, segment_offset, file_bytes, file_size
            )
            interpreter_path = interpreter[:-1]
            if (
                interpreter[-1:] != b"\0"
                or b"\0" in interpreter_path
                or not interpreter_path.startswith(b"/")
                or interpreter_path.endswith(b"/")
                or any(
                    component in {b"", b".", b".."}
                    for component in interpreter_path.split(b"/")[1:]
                )
            ):
                fail("ELF executable has an invalid PT_INTERP path")
        if (
            segment_type == 1
            and segment_flags & 0x1
            and virtual_address <= entry < virtual_address + file_bytes
        ):
            entry_in_executable_segment = True
    if not entry_in_executable_segment:
        fail("ELF entry point is not in a file-backed executable PT_LOAD segment")


def _macho_byte_order(magic: bytes) -> Optional[str]:
    if magic in {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}:
        return ">" if magic.startswith(b"\xca") else "<"
    if magic in {b"\xfe\xed\xfa\xcf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"}:
        return "<" if magic.startswith((b"\xbe", b"\xbf")) else ">"
    return None


def _validate_macho_string_command(
    descriptor: int,
    cursor: int,
    command_size: int,
    minimum_size: int,
    slice_end: int,
    byte_order: str,
) -> None:
    if command_size < minimum_size:
        fail("Mach-O executable has a short string load command")
    command = _pread_exact(descriptor, cursor, command_size, slice_end)
    string_offset = _unpack_native(byte_order + "I", command[8:12])[0]
    if string_offset < minimum_size or string_offset >= command_size:
        fail("Mach-O executable has an invalid load-command string offset")
    if b"\0" not in command[string_offset:]:
        fail("Mach-O executable has an unterminated load-command string")


def _validate_macho_linkedit_region(
    descriptor: int,
    cursor: int,
    command_size: int,
    slice_size: int,
    slice_end: int,
    byte_order: str,
) -> None:
    if command_size != 16:
        fail("Mach-O executable has an invalid linkedit_data_command")
    command = _pread_exact(descriptor, cursor, 16, slice_end)
    _command, _size, data_offset, data_size = _unpack_native(
        byte_order + "IIII", command
    )
    _validate_native_region(data_offset, data_size, slice_size)


def _validate_macho_thin_descriptor(
    descriptor: int,
    offset: int,
    size: int,
    expected_cpu: Optional[int],
    expected_cpu_subtype: Optional[int] = None,
) -> int:
    header = _pread_exact(descriptor, offset, MACHO64_HEADER_SIZE, size + offset)
    byte_order = _macho_byte_order(header[:4])
    if byte_order is None or header[:4] != b"\xcf\xfa\xed\xfe":
        fail("malformed 64-bit Mach-O executable")
    (
        cpu_type,
        cpu_subtype,
        file_type,
        command_count,
        command_size,
        _flags,
        _reserved,
    ) = _unpack_native(byte_order + "IIIIIII", header[4:])
    if cpu_type not in {0x01000007, 0x0100000C}:
        fail("Mach-O executable has an unsupported CPU type")
    if expected_cpu is not None and cpu_type != expected_cpu:
        fail("Mach-O executable architecture does not match its fat entry")
    if expected_cpu_subtype is not None and (cpu_subtype & 0x00FFFFFF) != (
        expected_cpu_subtype & 0x00FFFFFF
    ):
        fail("Mach-O executable CPU subtype does not match its fat entry")
    if file_type != 2:
        fail("Mach-O executable is not MH_EXECUTE")
    if command_count > MAX_NATIVE_LOAD_COMMANDS or command_size > MAX_NATIVE_TABLE_SIZE:
        fail("Mach-O executable has an excessive load-command table")
    if command_count == 0 or command_size < command_count * 8:
        fail("Mach-O executable has an invalid load-command table")
    command_start = offset + MACHO64_HEADER_SIZE
    if command_size > size - MACHO64_HEADER_SIZE:
        fail("Mach-O executable has an out-of-bounds load-command table")
    cursor = command_start
    command_end = command_start + command_size
    executable_segments: List[Tuple[int, int]] = []
    entry_offsets: List[int] = []
    macos_platform_commands = 0
    for _ in range(command_count):
        command = _pread_exact(descriptor, cursor, 8, offset + size)
        command_type, current_size = _unpack_native(byte_order + "II", command)
        if current_size < 8 or current_size % 8 or current_size > command_end - cursor:
            fail("Mach-O executable has an invalid load command")
        if command_type == 0x19:
            if current_size < 72:
                fail("Mach-O executable has a short LC_SEGMENT_64")
            segment_command = _pread_exact(descriptor, cursor, 72, offset + size)
            (
                _segment_command,
                _segment_size,
                _segment_name,
                _virtual_address,
                virtual_size,
                file_offset,
                file_bytes,
                _maximum_protection,
                initial_protection,
                section_count,
                _segment_flags,
            ) = struct.unpack(byte_order + "II16sQQQQiiII", segment_command)
            if (
                section_count > MAX_NATIVE_LOAD_COMMANDS
                or current_size != 72 + section_count * 80
                or file_bytes > virtual_size
            ):
                fail("Mach-O executable has an invalid LC_SEGMENT_64")
            _validate_native_region(file_offset, file_bytes, size)
            if initial_protection & 0x4 and file_bytes:
                executable_segments.append((file_offset, file_offset + file_bytes))
        elif command_type == 0x80000028:
            if current_size != 24:
                fail("Mach-O executable has an invalid LC_MAIN")
            main_command = _pread_exact(descriptor, cursor, 24, offset + size)
            _main_command, _main_size, entry_offset, _stack_size = _unpack_native(
                byte_order + "IIQQ", main_command
            )
            entry_offsets.append(entry_offset)
        elif command_type == 0x32:
            if current_size < 24:
                fail("Mach-O executable has a short LC_BUILD_VERSION")
            build_command = _pread_exact(descriptor, cursor, 24, offset + size)
            (
                _build_command,
                _build_size,
                platform,
                _minimum_os,
                _sdk,
                tool_count,
            ) = _unpack_native(byte_order + "IIIIII", build_command)
            if (
                platform != 1
                or tool_count > MAX_NATIVE_LOAD_COMMANDS
                or current_size != 24 + tool_count * 8
            ):
                fail("Mach-O executable is not built for macOS")
            macos_platform_commands += 1
        elif command_type == 0x24:
            if current_size != 16:
                fail("Mach-O executable has an invalid LC_VERSION_MIN_MACOSX")
            macos_platform_commands += 1
        elif command_type in {0x25, 0x2F, 0x30}:
            fail("Mach-O executable targets a non-macOS Apple platform")
        elif command_type in {
            0x0C,
            0x0D,
            0x80000018,
            0x8000001F,
            0x20,
            0x80000023,
        }:
            _validate_macho_string_command(
                descriptor,
                cursor,
                current_size,
                24,
                offset + size,
                byte_order,
            )
        elif command_type in {0x0E, 0x8000001C}:
            _validate_macho_string_command(
                descriptor,
                cursor,
                current_size,
                12,
                offset + size,
                byte_order,
            )
        elif command_type == 0x02:
            if current_size != 24:
                fail("Mach-O executable has an invalid LC_SYMTAB")
            symtab = _pread_exact(descriptor, cursor, 24, offset + size)
            _command, _size, symbol_offset, symbol_count, string_offset, string_size = (
                _unpack_native(byte_order + "IIIIII", symtab)
            )
            _validate_native_region(symbol_offset, symbol_count * 16, size)
            _validate_native_region(string_offset, string_size, size)
        elif command_type == 0x0B:
            if current_size != 80:
                fail("Mach-O executable has an invalid LC_DYSYMTAB")
        elif command_type == 0x80000022:
            if current_size != 48:
                fail("Mach-O executable has an invalid LC_DYLD_INFO_ONLY")
            dyld_info = _pread_exact(descriptor, cursor, 48, offset + size)
            values = _unpack_native(byte_order + "IIIIIIIIIIII", dyld_info)
            for data_offset, data_size in zip(values[2::2], values[3::2]):
                _validate_native_region(data_offset, data_size, size)
        elif command_type in {
            0x1D,
            0x1E,
            0x26,
            0x29,
            0x2B,
            0x2E,
            0x80000033,
            0x80000034,
        }:
            _validate_macho_linkedit_region(
                descriptor,
                cursor,
                current_size,
                size,
                offset + size,
                byte_order,
            )
        elif command_type == 0x1B and current_size != 24:
            fail("Mach-O executable has an invalid LC_UUID")
        elif command_type == 0x2A and current_size != 16:
            fail("Mach-O executable has an invalid LC_SOURCE_VERSION")
        elif command_type & 0x80000000:
            fail("Mach-O executable has an unrecognized required load command")
        cursor += current_size
    if cursor != command_end:
        fail("Mach-O executable has trailing load-command bytes")
    if not executable_segments:
        fail("Mach-O executable has no file-backed executable segment")
    if len(entry_offsets) != 1 or not any(
        segment_start <= entry_offsets[0] < segment_end
        for segment_start, segment_end in executable_segments
    ):
        fail("Mach-O LC_MAIN entry is not in an executable segment")
    if macos_platform_commands != 1:
        fail("Mach-O executable must contain one macOS platform load command")
    return cpu_type


def _validate_macho_descriptor(descriptor: int, file_size: int) -> None:
    if NATIVE_HOST_PLATFORM != "darwin":
        fail("Mach-O executable is not compatible with this host")
    magic = _pread_exact(descriptor, 0, 4, file_size)
    if magic in {b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"}:
        cpu_type = _validate_macho_thin_descriptor(descriptor, 0, file_size, None)
        if cpu_type != native_host_cpu_type():
            fail("Mach-O executable architecture does not match this host")
        return
    byte_order = _macho_byte_order(magic)
    if byte_order is None:
        fail("malformed Mach-O executable")
    is_64 = magic in {b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}
    header = _pread_exact(descriptor, 0, 8, file_size)
    architecture_count = _unpack_native(byte_order + "I", header[4:])[0]
    if not 0 < architecture_count <= MAX_NATIVE_FAT_ARCHITECTURES:
        fail("Mach-O executable has an invalid fat architecture count")
    entry_size = 32 if is_64 else 20
    table_size = architecture_count * entry_size
    table_end = 8 + table_size
    table = _pread_exact(descriptor, 8, table_size, file_size)
    intervals: List[Tuple[int, int]] = []
    host_slices: List[Tuple[int, int, int, int]] = []
    for index in range(architecture_count):
        entry = table[index * entry_size : (index + 1) * entry_size]
        if is_64:
            cpu_type, subtype, offset, size, alignment, _reserved = _unpack_native(
                byte_order + "IIQQII", entry
            )
        else:
            cpu_type, subtype, offset, size, alignment = _unpack_native(
                byte_order + "IIIII", entry
            )
        if alignment > 30 or offset < table_end or size < MACHO64_HEADER_SIZE:
            fail("Mach-O executable has an invalid fat slice")
        if offset % (1 << alignment):
            fail("Mach-O executable fat slice is misaligned")
        _validate_native_region(offset, size, file_size)
        intervals.append((offset, offset + size))
        if cpu_type == native_host_cpu_type():
            host_slices.append((offset, size, cpu_type, subtype))
    for previous, current in zip(sorted(intervals), sorted(intervals)[1:]):
        if previous[1] > current[0]:
            fail("Mach-O executable has overlapping fat slices")
    if not host_slices or len(host_slices) > MAX_NATIVE_HOST_SLICES:
        fail("Mach-O executable has an invalid host-slice count")
    for offset, size, cpu_type, cpu_subtype in host_slices:
        _validate_macho_thin_descriptor(descriptor, offset, size, cpu_type, cpu_subtype)


def validate_native_descriptor(descriptor: int, file_size: int) -> bool:
    """Validate one supported native executable through an already-open FD.

    False means only that the file has no recognized native magic; recognized
    but malformed or host-incompatible binaries fail closed.
    """
    magic = _pread_exact(descriptor, 0, min(4, file_size), file_size)
    if magic == b"\x7fELF":
        _validate_elf64_descriptor(descriptor, file_size)
        return True
    if magic in {
        b"\xcf\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }:
        _validate_macho_descriptor(descriptor, file_size)
        return True
    return False


def secure_dependency_digest(
    path: Path,
    label: str,
    *,
    require_native: bool = False,
    expected_identity: Optional[Tuple[int, int]] = None,
) -> str:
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
        validate_descriptor_acl(descriptor, label)
        if (
            expected_identity is not None
            and (
                before.st_dev,
                before.st_ino,
            )
            != expected_identity
        ):
            fail("{} changed before hashing: {}".format(label, path))
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in (os.getuid(), 0)
            or before.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not before.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        ):
            fail("{} is not a trusted executable file: {}".format(label, path))
        if require_native and not validate_native_descriptor(
            descriptor, before.st_size
        ):
            fail("{} is not a native executable: {}".format(label, path))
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


def codex_host_triple() -> Tuple[str, str]:
    """Return the package suffix and vendor triple supported on this host."""
    machine = os.uname().machine.lower()
    if NATIVE_HOST_PLATFORM == "darwin":
        if machine in {"arm64", "aarch64"}:
            return "darwin-arm64", "aarch64-apple-darwin"
        if machine in {"x86_64", "amd64"}:
            return "darwin-x64", "x86_64-apple-darwin"
    elif NATIVE_HOST_PLATFORM.startswith("linux"):
        if machine in {"arm64", "aarch64"}:
            return "linux-arm64", "aarch64-unknown-linux-musl"
        if machine in {"x86_64", "amd64"}:
            return "linux-x64", "x86_64-unknown-linux-musl"
    fail(
        "unsupported host for the official Codex native runtime: {} {}".format(
            NATIVE_HOST_PLATFORM, machine
        )
    )


def is_native_executable(path: Path, label: str) -> bool:
    """Validate a native executable through a no-follow descriptor."""
    path = validated_executable_path(path, label)
    if not hasattr(os, "O_NOFOLLOW"):
        fail("secure native executable validation is unavailable")
    try:
        descriptor = os.open(
            str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        )
    except OSError as exc:
        fail("cannot inspect {}: {}".format(label, exc))
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid not in (os.getuid(), 0)
            or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not metadata.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        ):
            fail("{} is not a trusted executable file: {}".format(label, path))
        return validate_native_descriptor(descriptor, metadata.st_size)
    finally:
        os.close(descriptor)


def _official_codex_wrapper_root(path: Path) -> Optional[Path]:
    """Return an official package root only for its canonical npm wrapper."""
    if path.name != "codex.js" or path.parent.name != "bin":
        return None
    root = path.parent.parent
    package_json = root / "package.json"
    try:
        package = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(package, dict)
        or package.get("name") != "@openai/codex"
        or not isinstance(package.get("bin"), dict)
        or package["bin"].get("codex") != "bin/codex.js"
    ):
        return None
    return root


def codex_package_manager_marker(package_root: Path) -> str:
    """Return the one package-manager marker canonical for an npm-style root."""
    parts = package_root.parts
    if ".pnpm" in parts:
        return "CODEX_MANAGED_BY_PNPM"
    for index in range(len(parts) - 2):
        if parts[index : index + 3] == (".bun", "install", "global"):
            return "CODEX_MANAGED_BY_BUN"
    return "CODEX_MANAGED_BY_NPM"


def resolve_codex_native_runtime(
    entrypoint: str,
) -> Tuple[str, Optional[Path], Tuple[int, int]]:
    """Resolve the one accepted native Codex runtime without running a wrapper."""
    path = validated_executable_path(Path(entrypoint), "codex executable")
    if is_native_executable(path, "codex executable"):
        return str(path), None, file_identity(path)

    root = _official_codex_wrapper_root(path)
    if root is None:
        fail(
            "--codex-bin must be a native Mach-O/ELF executable or the official "
            "@openai/codex bin/codex.js wrapper"
        )
    package_suffix, triple = codex_host_triple()
    optional_roots = (
        root.parent / "codex-{}".format(package_suffix),
        root / "node_modules" / "@openai" / "codex-{}".format(package_suffix),
    )
    candidates: List[Path] = []
    seen: set[Path] = set()
    for optional_root in optional_roots:
        try:
            resolved_root = optional_root.resolve(strict=True)
        except OSError:
            continue
        candidate = resolved_root / "vendor" / triple / "bin" / "codex"
        if candidate.exists():
            resolved_candidate = validated_executable_path(
                candidate, "official Codex native runtime"
            )
            if resolved_candidate not in seen:
                seen.add(resolved_candidate)
                candidates.append(resolved_candidate)
    if len(candidates) > 1:
        fail(
            "official @openai/codex wrapper resolved multiple optional native "
            "vendor/{}/bin/codex runtimes".format(triple)
        )
    if candidates:
        native = candidates[0]
    else:
        fallback = root / "vendor" / triple / "bin" / "codex"
        if not fallback.exists():
            fail(
                "official @openai/codex wrapper must resolve a native "
                "vendor/{}/bin/codex runtime".format(triple)
            )
        native = validated_executable_path(fallback, "official Codex native runtime")
    if not is_native_executable(native, "official Codex native runtime"):
        fail(
            "official Codex runtime is not a native Mach-O or ELF executable: {}".format(
                native
            )
        )
    return str(native), root, file_identity(native)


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
    records: List[TreeRecord],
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
                validate_descriptor_acl(child_fd, label)
                opened_state = stable_node_state(opened)
                if not stat.S_ISDIR(
                    opened.st_mode
                ) or opened_state != stable_node_state(metadata):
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
                after = os.fstat(child_fd)
                current = os.stat(
                    entry.name, dir_fd=directory_fd, follow_symlinks=False
                )
                if (
                    not stat.S_ISDIR(after.st_mode)
                    or not stat.S_ISDIR(current.st_mode)
                    or stable_node_state(after) != opened_state
                    or stable_node_state(current) != opened_state
                ):
                    fail("{} changed while hashing: {}".format(label, display_path))
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(metadata.st_mode):
            child_fd = os.open(
                entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            try:
                opened = os.fstat(child_fd)
                validate_descriptor_acl(child_fd, label)
                opened_state = stable_node_state(opened)
                if not stat.S_ISREG(
                    opened.st_mode
                ) or opened_state != stable_node_state(metadata):
                    fail("{} changed while hashing: {}".format(label, display_path))
                content = _read_regular_file_descriptor(child_fd)
                after = os.fstat(child_fd)
                current = os.stat(
                    entry.name, dir_fd=directory_fd, follow_symlinks=False
                )
                if (
                    not stat.S_ISREG(after.st_mode)
                    or not stat.S_ISREG(current.st_mode)
                    or stable_node_state(after) != opened_state
                    or stable_node_state(current) != opened_state
                ):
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


def _tree_records_fd(
    root_fd: int,
    display_root: Path,
    label: str,
    ignore_copy_exclusions: bool,
) -> Tuple[List[TreeRecord], DescriptorState]:
    before = os.fstat(root_fd)
    validate_descriptor_acl(root_fd, label)
    if not stat.S_ISDIR(before.st_mode):
        fail("{} is not a directory: {}".format(label, display_root))
    before_tree_state = stable_node_state(before)
    records: List[TreeRecord] = []
    _collect_tree_entries(
        root_fd,
        display_root,
        Path(),
        label,
        ignore_copy_exclusions,
        records,
    )
    after = os.fstat(root_fd)
    after_tree_state = stable_node_state(after)
    if not stat.S_ISDIR(after.st_mode) or after_tree_state != before_tree_state:
        fail("{} changed while hashing: {}".format(label, display_root))
    after_state = (after.st_dev, after.st_ino, after.st_ctime_ns)
    return sorted(records, key=lambda record: record[0]), after_state


def _tree_records(
    path: Path,
    label: str,
    ignore_copy_exclusions: bool,
) -> List[TreeRecord]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        fail("safe tree inspection is unavailable on this platform")
    root_fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        records, _state = _tree_records_fd(root_fd, path, label, ignore_copy_exclusions)
    finally:
        os.close(root_fd)
    return records


def _digest_tree_records(records: Sequence[TreeRecord], include_modes: bool) -> str:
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


def tree_digest_fd(
    root_fd: int,
    display_root: Path,
    label: str,
    ignore_copy_exclusions: bool = False,
) -> Tuple[str, DescriptorState]:
    """Hash a tree without reinterpreting its root pathname."""
    records, state = _tree_records_fd(
        root_fd, display_root, label, ignore_copy_exclusions
    )
    return _digest_tree_records(records, include_modes=True), state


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
                validate_descriptor_acl(child_source_fd, "skill source")
                if not stat.S_ISDIR(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("skill source changed while copying: {}".format(display_path))
                try:
                    os.mkdir(entry.name, mode=mode, dir_fd=destination_fd)
                except FileExistsError as exc:
                    raise SkillDestinationChangedError(
                        "skill destination entry appeared while copying: {}".format(
                            child_relative
                        )
                    ) from exc
                try:
                    created = os.stat(
                        entry.name, dir_fd=destination_fd, follow_symlinks=False
                    )
                    child_destination_fd = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=destination_fd,
                    )
                except OSError as exc:
                    raise SkillDestinationChangedError(
                        "skill destination entry changed while opening: {}".format(
                            child_relative
                        )
                    ) from exc
                try:
                    require_directory_child_binds_descriptor(
                        destination_fd,
                        entry.name,
                        child_destination_fd,
                        (created.st_dev, created.st_ino, created.st_ctime_ns),
                        "skill destination directory",
                    )
                    os.fchmod(child_destination_fd, mode)
                    _copy_skill_directory(
                        child_source_fd,
                        child_destination_fd,
                        source_root,
                        child_relative,
                    )
                    require_directory_child_binds_descriptor(
                        destination_fd,
                        entry.name,
                        child_destination_fd,
                        None,
                        "skill destination directory",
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
                validate_descriptor_acl(source_file_fd, "skill source")
                if not stat.S_ISREG(opened.st_mode) or (
                    opened.st_dev,
                    opened.st_ino,
                ) != (metadata.st_dev, metadata.st_ino):
                    fail("skill source changed while copying: {}".format(display_path))
                try:
                    destination_file_fd = os.open(
                        entry.name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        mode,
                        dir_fd=destination_fd,
                    )
                except OSError as exc:
                    raise SkillDestinationChangedError(
                        "skill destination entry appeared while copying: {}".format(
                            child_relative
                        )
                    ) from exc
                try:
                    try:
                        validate_descriptor_acl(
                            destination_file_fd, "skill destination"
                        )
                    except RuntimeError as exc:
                        raise SkillDestinationChangedError(
                            "skill destination entry changed while copying: {}".format(
                                child_relative
                            )
                        ) from exc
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
                    require_child_binds_descriptor(
                        destination_fd,
                        entry.name,
                        destination_file_fd,
                        "skill destination file",
                    )
                finally:
                    os.close(destination_file_fd)
            finally:
                os.close(source_file_fd)
        else:
            fail("refusing special file in skill source: {}".format(display_path))


def require_child_binds_descriptor(
    directory_fd: int,
    name: str,
    child_fd: int,
    label: str,
    expected: Optional[DescriptorState] = None,
    expected_content: Optional[bytes] = None,
) -> DescriptorState:
    """Require one directory entry to retain the exact open file identity."""
    try:
        before = os.fstat(child_fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        content = b""
        if expected_content is not None:
            chunks: List[bytes] = []
            offset = 0
            while True:
                chunk = os.pread(child_fd, 1024 * 1024, offset)
                if not chunk:
                    break
                chunks.append(chunk)
                offset += len(chunk)
            content = b"".join(chunks)
        after = os.fstat(child_fd)
        current_after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        validate_descriptor_acl(child_fd, label)
    except (OSError, RuntimeError) as exc:
        raise SkillDestinationChangedError(
            "{} changed while it was created; retry".format(label)
        ) from exc
    before_state = (before.st_dev, before.st_ino, before.st_ctime_ns)
    current_state = (current.st_dev, current.st_ino, current.st_ctime_ns)
    after_state = (after.st_dev, after.st_ino, after.st_ctime_ns)
    current_after_state = (
        current_after.st_dev,
        current_after.st_ino,
        current_after.st_ctime_ns,
    )
    if (
        not stat.S_ISREG(before.st_mode)
        or not stat.S_ISREG(current.st_mode)
        or not stat.S_ISREG(after.st_mode)
        or before.st_uid != os.getuid()
        or after.st_nlink != 1
        or before_state != current_state
        or current_state != after_state
        or after_state != current_after_state
        or (expected is not None and after_state != expected)
        or (
            expected_content is not None
            and (after.st_size != len(expected_content) or content != expected_content)
        )
    ):
        raise SkillDestinationChangedError(
            "{} changed while it was created; retry".format(label)
        )
    return after_state


def require_directory_child_binds_descriptor(
    directory_fd: int,
    name: str,
    child_fd: int,
    expected: Optional[DescriptorState],
    label: str,
) -> DescriptorState:
    """Require one directory entry to retain its open directory identity."""
    try:
        before = os.fstat(child_fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        after = os.fstat(child_fd)
        validate_descriptor_acl(child_fd, label)
    except (OSError, RuntimeError) as exc:
        raise SkillDestinationChangedError(
            "{} changed while it was created; retry".format(label)
        ) from exc
    before_state = (before.st_dev, before.st_ino, before.st_ctime_ns)
    current_state = (current.st_dev, current.st_ino, current.st_ctime_ns)
    after_state = (after.st_dev, after.st_ino, after.st_ctime_ns)
    if (
        not stat.S_ISDIR(before.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or not stat.S_ISDIR(after.st_mode)
        or before.st_uid != os.getuid()
        or before_state != current_state
        or current_state != after_state
        or (expected is not None and after_state != expected)
    ):
        raise SkillDestinationChangedError(
            "{} changed while it was created; retry".format(label)
        )
    return after_state


def unlink_exact_child_at(
    directory_fd: int,
    name: str,
    child_fd: int,
    expected: DescriptorState,
    expected_content: bytes,
) -> None:
    """Remove only the still-bound directory entry for one open child."""
    try:
        before = os.fstat(child_fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        chunks: List[bytes] = []
        offset = 0
        while True:
            chunk = os.pread(child_fd, 1024 * 1024, offset)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
        after = os.fstat(child_fd)
        current_after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        before_state = (before.st_dev, before.st_ino, before.st_ctime_ns)
        current_state = (current.st_dev, current.st_ino, current.st_ctime_ns)
        after_state = (after.st_dev, after.st_ino, after.st_ctime_ns)
        current_after_state = (
            current_after.st_dev,
            current_after.st_ino,
            current_after.st_ctime_ns,
        )
        if (
            stat.S_ISREG(before.st_mode)
            and stat.S_ISREG(current.st_mode)
            and stat.S_ISREG(after.st_mode)
            and stat.S_ISREG(current_after.st_mode)
            and before_state == expected
            and current_state == expected
            and after_state == expected
            and current_after_state == expected
            and after.st_size == len(expected_content)
            and b"".join(chunks) == expected_content
        ):
            os.unlink(name, dir_fd=directory_fd)
            os.fsync(directory_fd)
    except OSError:
        return


def atomic_create_bytes_at(
    directory_fd: int,
    name: str,
    content: bytes,
    mode: int,
    label: str,
) -> Tuple[int, DescriptorState]:
    """Create a no-clobber regular file and return its still-open descriptor."""
    if not name or name in {".", ".."} or os.sep in name:
        fail("invalid descriptor-relative file name")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
    if not hasattr(os, "O_NOFOLLOW"):
        fail("safe descriptor-relative file creation is unavailable")
    flags |= os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = -1
    committed_state: Optional[DescriptorState] = None
    try:
        try:
            descriptor = os.open(name, flags, mode, dir_fd=directory_fd)
        except FileExistsError as exc:
            raise SkillDestinationChangedError(
                "{} appeared while it was created; retry".format(label)
            ) from exc
        metadata = os.fstat(descriptor)
        validate_descriptor_acl(descriptor, label)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
        ):
            raise SkillDestinationChangedError(
                "{} is not a private regular file".format(label)
            )
        os.fchmod(descriptor, mode)
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written == 0:
                fail("could not finish writing {}".format(label))
            view = view[written:]
        os.fsync(descriptor)
        committed_state = require_child_binds_descriptor(
            directory_fd,
            name,
            descriptor,
            label,
            expected_content=content,
        )
        os.fsync(directory_fd)
        return descriptor, committed_state
    except BaseException:
        if descriptor >= 0:
            if committed_state is not None:
                unlink_exact_child_at(
                    directory_fd,
                    name,
                    descriptor,
                    committed_state,
                    content,
                )
            os.close(descriptor)
        raise


def verified_destination_digest(
    destination_fd: int,
    destination: Path,
    label: str,
) -> Tuple[str, DescriptorState]:
    """Convert any descriptor-tree ambiguity into a preserve-only failure."""
    try:
        return tree_digest_fd(destination_fd, destination, label)
    except SkillDestinationChangedError:
        raise
    except (OSError, RuntimeError) as exc:
        raise SkillDestinationChangedError(
            "{} changed while it was verified; retry".format(label)
        ) from exc


def copy_skill_tree(
    source_root: Path,
    destination: Path,
    expected_source_state: DirectoryState,
    destination_created: Optional[Callable[[Tuple[int, int]], None]] = None,
    marker_content: Optional[bytes] = None,
) -> Tuple[str, DescriptorState]:
    """Copy and finalize a skill while retaining its root descriptor."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        fail("safe skill copying is unavailable on this platform")
    require_skill_source_state(source_root, expected_source_state)
    source_fd = os.open(str(source_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    destination_fd = -1
    try:
        source_metadata = os.fstat(source_fd)
        validate_descriptor_acl(source_fd, "skill source")
        if (source_metadata.st_dev, source_metadata.st_ino) != expected_source_state[0]:
            fail("skill source changed after preflight; retry")
        destination.mkdir()
        destination_metadata = os.lstat(destination)
        destination_identity = (
            destination_metadata.st_dev,
            destination_metadata.st_ino,
        )
        destination_fd = os.open(
            str(destination), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        opened_destination = os.fstat(destination_fd)
        validate_descriptor_acl(destination_fd, "skill destination")
        if (
            opened_destination.st_dev,
            opened_destination.st_ino,
        ) != destination_identity or (
            opened_destination.st_ctime_ns != destination_metadata.st_ctime_ns
        ):
            raise SkillDestinationChangedError(
                "skill destination changed while starting copy; retry"
            )
        if destination_created is not None:
            destination_created(destination_identity)
        os.fchmod(destination_fd, stat.S_IMODE(source_metadata.st_mode))
        _copy_skill_directory(source_fd, destination_fd, source_root, Path())
        require_skill_source_state(source_root, expected_source_state)
        copied_digest, copied_state = verified_destination_digest(
            destination_fd, destination, "copied skill"
        )
        if copied_digest != expected_source_state[1]:
            raise SkillDestinationChangedError(
                "copied skill does not match the preflighted source; retry"
            )
        require_path_binds_descriptor(
            destination,
            destination_fd,
            copied_state,
            "skill destination",
        )
        if marker_content is None:
            return copied_digest, copied_state

        marker_name = ".codex-tmux-session-manager-installed"
        marker_fd, marker_state = atomic_create_bytes_at(
            destination_fd, marker_name, marker_content, 0o600, "skill marker"
        )
        marker_committed = False
        try:
            require_child_binds_descriptor(
                destination_fd,
                marker_name,
                marker_fd,
                "skill marker",
                marker_state,
                marker_content,
            )
            require_path_binds_descriptor(
                destination, destination_fd, None, "skill destination"
            )
            final_digest, final_state = verified_destination_digest(
                destination_fd, destination, "installed skill"
            )
            require_child_binds_descriptor(
                destination_fd,
                marker_name,
                marker_fd,
                "skill marker",
                marker_state,
                marker_content,
            )
            require_path_binds_descriptor(
                destination,
                destination_fd,
                final_state,
                "skill destination",
            )
            marker_committed = True
            return final_digest, final_state
        finally:
            if not marker_committed:
                unlink_exact_child_at(
                    destination_fd,
                    marker_name,
                    marker_fd,
                    marker_state,
                    marker_content,
                )
            os.close(marker_fd)
    finally:
        if destination_fd >= 0:
            os.close(destination_fd)
        os.close(source_fd)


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
) -> Optional[str]:
    require_skill_source_state(source_root, source_state)
    if destination == source_root:
        print(
            terminal_safe(
                "skill source is already installed at {}; skipping copy".format(
                    destination
                )
            )
        )
        return None
    if dry_run:
        require_optional_directory_state(
            destination, expected_state, "skill destination"
        )
        print(terminal_safe("would install skill to {}".format(destination)))
        return None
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
    destination_opened = False

    def register_created(identity: Tuple[int, int]) -> None:
        nonlocal destination_opened
        destination_opened = True
        if rollback is not None:
            rollback.register_created(destination, identity)

    try:
        installed_digest, final_state = copy_skill_tree(
            source_root,
            destination,
            source_state,
            register_created if rollback is not None else None,
            "{}\n".format(scoped_marker(TOOL, manager_id)).encode("utf-8"),
        )
    except BaseException:
        if rollback is not None and destination_opened:
            rollback.preserve(destination)
        raise
    if rollback is not None:
        rollback.register_created(
            destination,
            (final_state[0], final_state[1]),
            ctime_ns=final_state[2],
        )
        # Once a descriptor-verified skill tree has been published, a later
        # transaction failure cannot prove that no nested entry was edited by
        # another process. Preserve the tree and retain recovery data instead
        # of recursively deleting potentially foreign content.
        rollback.preserve(destination)
    return installed_digest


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
    # Preserve this original entrypoint solely while authenticating an exact
    # v1 image.  New artifacts must never retain a script/wrapper runtime.
    original_codex_bin = executable(args.codex_bin, "codex")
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
                original_codex_bin,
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
            paths_same(Path(original_codex_bin), managed_path)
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

        codex_bin, codex_package_root, codex_native_identity = (
            resolve_codex_native_runtime(original_codex_bin)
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
        shim = '#!/bin/sh\n{}\nexec {} -I {} --config {} "$@"\n'.format(
            scoped_marker(SHIM_MARKER, manager_id),
            shell_quote(python_bin),
            shell_quote(str(data_path)),
            shell_quote(str(config_path)),
        )
        launcher_lines = [
            "#!/bin/sh",
            scoped_marker(LAUNCHER_MARKER, manager_id),
            "export CODEX_HOME={}".format(shell_quote(str(codex_home))),
        ]
        # A wrapper may have set one or more management hints.  The pinned
        # native runtime must inherit none of them.  npm installs receive only
        # the canonical package-root hint and one explicit npm marker.
        launcher_lines.extend(
            [
                "unset CODEX_MANAGED_PACKAGE_ROOT",
                "unset CODEX_MANAGED_BY_NPM CODEX_MANAGED_BY_PNPM CODEX_MANAGED_BY_BUN",
            ]
        )
        if codex_package_root is not None:
            codex_package_marker = codex_package_manager_marker(codex_package_root)
            launcher_lines.extend(
                [
                    "export CODEX_MANAGED_PACKAGE_ROOT={}".format(
                        shell_quote(str(codex_package_root))
                    ),
                    "export {}=1".format(codex_package_marker),
                ]
            )
        launcher_lines.append('exec {} "$@"'.format(shell_quote(codex_bin)))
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
                Path(codex_bin),
                "codex executable",
                require_native=True,
                expected_identity=codex_native_identity,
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
                    installed_skill_digest = install_skill(
                        skill_source_root,
                        skill_path,
                        manager_id,
                        False,
                        skill_source_state,
                        rollback,
                        skill_state,
                    )
                    if installed_skill_digest is None:
                        fail("installed skill digest is unavailable")
                    config["skill_tree_sha256"] = installed_skill_digest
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
