#!/usr/bin/env python3
"""Remove files created by install.py, leaving user data alone by default."""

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
from pathlib import Path
from typing import Dict, Iterator, List, NoReturn, Optional, Sequence, Tuple, cast


TOOL = "codex-tmux-session-manager"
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


def default_shell_rc() -> Path:
    shell = Path(os.environ.get("SHELL", "")).name
    return Path.home() / (
        ".zshrc" if shell == "zsh" else ".bashrc" if shell == "bash" else ".profile"
    )


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        candidate = Path(xdg).expanduser()
        if not candidate.is_absolute():
            raise ValueError("XDG_CONFIG_HOME must be an absolute path")
        return candidate / "codex-tmux"
    return Path.home() / ".config" / "codex-tmux"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Uninstall the Codex tmux session manager.")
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


def fail(message: str) -> NoReturn:
    raise RuntimeError(message)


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
    if writable_by_others and not (
        metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
    ):
        fail("refusing {} writable by another account: {}".format(label, path))


def validate_path(path: Path, label: str, leaf_may_be_missing: bool = True) -> None:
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


FileState = Tuple[Tuple[int, int], bytes]
DirectoryState = Tuple[Tuple[int, int], str]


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


def tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for entry in sorted(path.rglob("*"), key=lambda item: str(item.relative_to(path))):
        relative = str(entry.relative_to(path)).replace(os.sep, "/")
        metadata = os.lstat(str(entry))
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in skill destination: {}".format(entry))
        kind = b"d" if stat.S_ISDIR(metadata.st_mode) else b"f"
        digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
        digest.update(
            "{:04o}".format(stat.S_IMODE(metadata.st_mode)).encode("ascii") + b"\0"
        )
        if stat.S_ISREG(metadata.st_mode):
            digest.update(entry.read_bytes())
    return digest.hexdigest()


def legacy_tree_digest(path: Path) -> str:
    """Digest the immutable pre-release skill image without filesystem modes."""
    digest = hashlib.sha256()
    for entry in sorted(path.rglob("*"), key=lambda item: str(item.relative_to(path))):
        relative = str(entry.relative_to(path)).replace(os.sep, "/")
        metadata = os.lstat(str(entry))
        if stat.S_ISLNK(metadata.st_mode):
            fail("refusing symlink in skill destination: {}".format(entry))
        kind = b"d" if stat.S_ISDIR(metadata.st_mode) else b"f"
        digest.update(kind + b"\0" + relative.encode("utf-8") + b"\0")
        if stat.S_ISREG(metadata.st_mode):
            digest.update(entry.read_bytes())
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
    ) -> None:
        self.path = path
        self.backup = backup
        self.is_directory = is_directory
        self.original_identity = original_identity
        self.mutation_identity: Optional[Tuple[int, int]] = None
        self.deleted = False


class Rollback:
    """Snapshot every planned mutation and restore it after an in-process error."""

    def __init__(self) -> None:
        self._snapshots: List[Snapshot] = []
        self._restore_failures: List[Tuple[Path, BaseException]] = []
        self._temporary = Path(
            tempfile.mkdtemp(prefix="{}-uninstall-rollback-".format(TOOL))
        )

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
            else:
                shutil.copy2(path, backup)
        original_identity = file_identity(path) if path.exists() else None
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
                    if snapshot.is_directory:
                        shutil.copytree(
                            backup, path, symlinks=True, copy_function=shutil.copy2
                        )
                    else:
                        shutil.copy2(backup, path)
            except BaseException as exc:
                self._restore_failures.append((path, exc))
        if self._restore_failures:
            failures = "; ".join(
                "{} ({})".format(path, exc) for path, exc in self._restore_failures
            )
            print(
                "rollback incomplete; recovery backups retained at {}: {}".format(
                    self._temporary, failures
                ),
                file=sys.stderr,
            )

    def close(self) -> None:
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
    if config["codex_launcher"] != str(config_dir / "codex_launcher.sh"):
        fail("uninstall refuses malformed schema v2 config")
    if "python_binary" in config and (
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
    config_path: Path, data_path: Path, manager_id: str, dry_run: bool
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
    base = [sys.executable, str(data_path), "--config", str(config_path)]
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
                "cannot preview sessions: {}".format(listed.stderr.strip()),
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
                print("would stop managed tmux session {}".format(session["name"]))
        return True
    stopped = subprocess.run(base + ["stop-all", "--yes"], text=True, check=False)
    if stopped.returncode != 0:
        print("session shutdown failed; uninstall was aborted", file=sys.stderr)
        return False
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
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
    with operation_lock(
        config_dir, bin_dir, rc_path, codex_home, codex_home / "skills"
    ):
        for path, label in (
            (config_dir, "config directory"),
            (config_path, "config"),
            (data_path, "manager data"),
        ):
            validate_path(path, label)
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
        skill_destination_path = codex_home / "skills" / "setup-codex-tmux-sessions"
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
        if args.stop_sessions:
            if not stop_sessions(config_path, data_path, manager_id, args.dry_run):
                return 2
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
                print("would remove {}".format(path))
            if old_rc != new_rc:
                if remove_created_rc:
                    print(
                        "would remove installer-created shell startup file {}".format(
                            rc_path
                        )
                    )
                else:
                    print("would remove managed alias block from {}".format(rc_path))
            if owned_backup_digest is not None:
                print("would remove verified shell startup backup {}".format(backup))
        else:
            rollback = Rollback()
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
    except (RuntimeError, ValueError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        raise SystemExit(2)
