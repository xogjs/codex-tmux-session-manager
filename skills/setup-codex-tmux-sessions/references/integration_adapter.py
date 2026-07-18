"""Small, optional local start adapter for the codex-tmux integration contract.

This module deliberately has no manager, registry, tmux, or network imports.
It speaks only the documented command/JSON boundary and is suitable for copying
into a trusted local integration that has already obtained launch authority.

This module is deliberately mutation-capable: ``LocalStartAdapter.start`` can
create a detached Codex session.  It is not a read-only inventory adapter.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Any, Iterable, Literal, Sequence, cast


_VERSION_RE = re.compile(r"0\.2\.(?:0|[1-9][0-9]*)")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
_LIVE_STATES = frozenset({"attached", "detached"})
_STATUS_VALUES = frozenset({"managed", "recorded", "absent", "occupied"})
StatusKind = Literal["managed", "recorded", "absent", "occupied"]
LiveState = Literal["attached", "detached"]


class IntegrationAdapterError(RuntimeError):
    """Base class for errors which intentionally contain no process output."""


class ValidationError(IntegrationAdapterError):
    """A caller supplied an unsafe launcher, project, name, or argument set."""


class VersionError(IntegrationAdapterError):
    """The launcher is not a supported codex-tmux 0.2.x release."""


class ProtocolError(IntegrationAdapterError):
    """A command did not return the exact documented JSON-v1 shape."""


class CommandError(IntegrationAdapterError):
    """A non-start launcher command failed without a usable protocol result."""


class ConflictError(IntegrationAdapterError):
    """A logical name is occupied, recorded, or bound to another project."""


class UnknownOutcomeError(IntegrationAdapterError):
    """A start was attempted but reconciliation cannot establish a safe result."""


class StartNotLiveError(IntegrationAdapterError):
    """A start reconciled to a closed durable record rather than a live target."""


@dataclass(frozen=True)
class Namespace:
    """The allowlisted identity information returned by ``--namespace``."""

    manager_id: str
    session_prefix: str


@dataclass(frozen=True)
class SessionStatus:
    """The strictly validated status response for one logical name."""

    name: str
    status: StatusKind
    state: LiveState | Literal["closed"] | None
    path: str | None


@dataclass(frozen=True)
class StartResult:
    """A verified live session result.

    ``idempotent`` means a pre-start status already found the requested live
    session. ``start_acknowledged`` is false when the start timed out or exited
    nonzero but the required post-start reconciliation verified the session.
    """

    name: str
    project: str
    state: LiveState
    idempotent: bool
    start_acknowledged: bool


def canonical_launcher(value: str | Path) -> str:
    """Require an absolute canonical regular executable launcher path."""
    raw = str(value)
    supplied = Path(value)
    if not supplied.is_absolute():
        raise ValidationError("launcher must be an absolute canonical executable path")
    try:
        resolved = supplied.resolve(strict=True)
        metadata = resolved.stat()
    except OSError as exc:
        raise ValidationError("launcher is unavailable") from exc
    if str(supplied) != raw or supplied != resolved:
        raise ValidationError("launcher must already be a canonical path")
    if not stat.S_ISREG(metadata.st_mode) or not os.access(resolved, os.X_OK):
        raise ValidationError("launcher must be a regular executable file")
    return str(resolved)


def _launcher_fingerprint(path: str) -> tuple[int, int, int, int, str]:
    """Hash one no-follow launcher object and reject replacement while reading."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValidationError("secure launcher inspection is unavailable")
    descriptor = os.open(path, flags | os.O_NOFOLLOW)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise ValidationError("launcher must be a regular executable file")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    current = os.lstat(path)
    before_identity = (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    if before_identity != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ) or before_identity != (
        current.st_dev,
        current.st_ino,
        current.st_size,
        current.st_mtime_ns,
    ):
        raise ValidationError("launcher changed during inspection")
    return (*before_identity, digest.hexdigest())


def canonical_project(value: str) -> str:
    """Require an unnormalised absolute canonical existing project directory.

    Projects enter the adapter across a trust boundary, so accept only the raw
    string supplied by the caller.  A pre-built ``Path`` may already have
    discarded spellings such as ``/./``; accepting it would make that boundary
    impossible to enforce here.
    """
    if not isinstance(value, str):
        raise ValidationError("project must be supplied as its raw path string")
    raw = value
    supplied = Path(value)
    if not supplied.is_absolute():
        raise ValidationError("project must be an absolute canonical directory path")
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as exc:
        raise ValidationError("project directory is unavailable") from exc
    if str(supplied) != raw or supplied != resolved or not resolved.is_dir():
        raise ValidationError("project must be an existing canonical directory")
    if _is_broad_directory(resolved):
        raise ValidationError("project must not be the filesystem root or user home")
    return str(resolved)


def _is_broad_directory(directory: Path) -> bool:
    """Reject the canonical filesystem root and canonical current user home."""
    return directory == Path(directory.anchor) or directory == Path.home().resolve()


def _approved_directories(values: Iterable[str], *, label: str) -> frozenset[str]:
    """Validate caller-owned canonical workspace policy entries once."""
    directories = frozenset(canonical_project(value) for value in values)
    if not directories:
        return directories
    return directories


def validate_logical_name(name: str, session_prefix: str) -> None:
    """Validate the documented caller-owned logical-name and prefix rules."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValidationError("name must use the documented logical-name alphabet")
    components = name.split("-")
    if len(components) < 3 or any(not component for component in components[:3]):
        raise ValidationError("name must use the vendor-skill-task form")
    if name in {"work", "default", "review"}:
        raise ValidationError("name must not use a generic logical name")
    if name == session_prefix or name.startswith(session_prefix + "-"):
        raise ValidationError("name must not be a physical-prefix alias")


class LocalStartAdapter:
    """A bounded, no-shell, mutation-capable documented start workflow."""

    def __init__(
        self,
        launcher: str | Path,
        *,
        approved_workspace_roots: Iterable[str] = (),
        approved_projects: Iterable[str] = (),
        approved_codex_args: Iterable[Sequence[str]] = ((),),
        timeout_seconds: float = 30.0,
    ) -> None:
        if not 0 < timeout_seconds <= 120:
            raise ValidationError("timeout_seconds must be between 0 and 120")
        self._launcher = canonical_launcher(launcher)
        self._launcher_identity = _launcher_fingerprint(self._launcher)
        self._timeout_seconds = timeout_seconds
        self._approved_workspace_roots = _approved_directories(
            approved_workspace_roots, label="approved_workspace_roots"
        )
        self._approved_projects = _approved_directories(
            approved_projects, label="approved_projects"
        )
        if not self._approved_workspace_roots and not self._approved_projects:
            raise ValidationError(
                "supply at least one approved workspace root or exact project"
            )
        self._approved_codex_args = frozenset(
            self._validate_argument_sequence(arguments)
            for arguments in approved_codex_args
        )

    @property
    def launcher(self) -> str:
        """The canonical launcher retained for every command in one operation."""
        return self._launcher

    def start(
        self,
        name: str,
        project: str,
        *,
        codex_args: Sequence[str] = (),
    ) -> StartResult:
        """Start only an absent name, then always reconcile the attempted start.

        The command sequence is version, namespace, targeted pre-status, start
        (only for ``absent``), and targeted post-status.
        """
        requested_project = canonical_project(project)
        if not self._project_is_approved(requested_project):
            raise ValidationError("project is outside this adapter's approved scope")
        requested_args = self._validate_argument_sequence(codex_args)
        if requested_args not in self._approved_codex_args:
            raise ValidationError("Codex arguments are not in this adapter's allowlist")

        manager_version = self._read_version()
        namespace = self._read_namespace(manager_version)
        validate_logical_name(name, namespace.session_prefix)
        before = self._read_status(name, manager_version, namespace)

        if before.status == "managed":
            if before.path == requested_project:
                return StartResult(
                    name=name,
                    project=requested_project,
                    state=cast(LiveState, before.state),
                    idempotent=True,
                    start_acknowledged=True,
                )
            raise ConflictError(
                "same logical name is already managed for another project"
            )
        if before.status == "recorded":
            raise ConflictError("same logical name has a closed recorded session")
        if before.status == "occupied":
            raise ConflictError("same logical name is occupied and must not be adopted")

        acknowledged = self._attempt_start(name, requested_project, requested_args)
        try:
            after = self._read_status(name, manager_version, namespace)
        except IntegrationAdapterError as exc:
            raise UnknownOutcomeError(
                "start outcome is unknown after reconciliation failed"
            ) from exc

        if after.status == "managed":
            if after.path != requested_project:
                raise ConflictError(
                    "start reconciled to a managed session for another project"
                )
            return StartResult(
                name=name,
                project=requested_project,
                state=cast(LiveState, after.state),
                idempotent=False,
                start_acknowledged=acknowledged,
            )
        if after.status == "recorded":
            raise StartNotLiveError("start reconciled to a closed recorded session")
        if after.status == "occupied":
            raise ConflictError("start reconciled to an occupied logical name")
        raise UnknownOutcomeError("start reconciled to an absent logical name")

    @staticmethod
    def _validate_argument_sequence(arguments: Sequence[str]) -> tuple[str, ...]:
        if isinstance(arguments, str):
            raise ValidationError(
                "Codex arguments must be an argv sequence, not a string"
            )
        values = tuple(arguments)
        if any(not isinstance(value, str) or "\0" in value for value in values):
            raise ValidationError("Codex arguments must be strings without NUL bytes")
        return values

    def _project_is_approved(self, project: str) -> bool:
        if project in self._approved_projects:
            return True
        candidate = Path(project)
        return any(
            candidate == Path(root) or Path(root) in candidate.parents
            for root in self._approved_workspace_roots
        )

    def _read_version(self) -> str:
        output = self._run_checked((self._launcher, "--version"), "version")
        version = output.strip()
        if not _VERSION_RE.fullmatch(version):
            raise VersionError("launcher is not a supported codex-tmux 0.2.x release")
        return version

    def _read_namespace(self, manager_version: str) -> Namespace:
        payload = self._read_json(
            self._run_checked(
                (self._launcher, "--namespace", "--json-v1"), "namespace"
            ),
            "namespace",
        )
        namespace = self._validate_envelope(
            payload, manager_version, {"schema_version", "manager_version", "namespace"}
        )
        return namespace

    def _read_status(
        self, name: str, manager_version: str, namespace: Namespace
    ) -> SessionStatus:
        payload = self._read_json(
            self._run_checked(
                (self._launcher, "--status", name, "--json-v1"), "status"
            ),
            "status",
        )
        actual_namespace = self._validate_envelope(
            payload,
            manager_version,
            {"schema_version", "manager_version", "namespace", "session"},
        )
        if actual_namespace != namespace:
            raise ProtocolError("status namespace changed during the operation")
        session = payload["session"]
        if not isinstance(session, dict) or session.get("name") != name:
            raise ProtocolError("status response has an invalid logical name")
        status = session.get("status")
        if not isinstance(status, str) or status not in _STATUS_VALUES:
            raise ProtocolError("status response has an unsupported status")
        if status in {"absent", "occupied"}:
            if set(session) != {"name", "status"}:
                raise ProtocolError("status response contains unsupported fields")
            return SessionStatus(
                name=name, status=cast(StatusKind, status), state=None, path=None
            )

        if set(session) != {"name", "status", "state", "path"}:
            raise ProtocolError("status response contains unsupported fields")
        state = session.get("state")
        path = session.get("path")
        if not isinstance(path, str) or not self._is_canonical_absolute_path(path):
            raise ProtocolError("status response has an invalid project path")
        if status == "managed" and state in _LIVE_STATES:
            return SessionStatus(
                name=name,
                status="managed",
                state=cast(LiveState, state),
                path=path,
            )
        if status == "recorded" and state == "closed":
            return SessionStatus(
                name=name, status="recorded", state="closed", path=path
            )
        raise ProtocolError("status response has an invalid state")

    @staticmethod
    def _is_canonical_absolute_path(value: str) -> bool:
        if "\0" in value:
            return False
        path = Path(value)
        return (
            path.is_absolute()
            and str(path) == value
            and path == Path(os.path.realpath(path))
        )

    def _validate_envelope(
        self, payload: dict[str, Any], manager_version: str, expected_keys: set[str]
    ) -> Namespace:
        if set(payload) != expected_keys:
            raise ProtocolError("JSON-v1 envelope contains unsupported fields")
        if (
            type(payload.get("schema_version")) is not int
            or payload["schema_version"] != 1
        ):
            raise ProtocolError("JSON-v1 schema version is unsupported")
        if payload.get("manager_version") != manager_version:
            raise ProtocolError("JSON-v1 manager version changed during the operation")
        raw_namespace = payload.get("namespace")
        if not isinstance(raw_namespace, dict) or set(raw_namespace) != {
            "manager_id",
            "session_prefix",
        }:
            raise ProtocolError("JSON-v1 namespace contains unsupported fields")
        manager_id = raw_namespace.get("manager_id")
        session_prefix = raw_namespace.get("session_prefix")
        if (
            not isinstance(manager_id, str)
            or not manager_id
            or not isinstance(session_prefix, str)
            or not session_prefix
            or not _NAME_RE.fullmatch(session_prefix)
        ):
            raise ProtocolError("JSON-v1 namespace is invalid")
        return Namespace(manager_id=manager_id, session_prefix=session_prefix)

    @staticmethod
    def _read_json(output: str, operation: str) -> dict[str, Any]:
        try:
            decoded = json.loads(
                output, object_pairs_hook=_json_object_without_duplicates
            )
        except (TypeError, ValueError) as exc:
            raise ProtocolError(f"{operation} did not return JSON-v1") from exc
        if not isinstance(decoded, dict):
            raise ProtocolError(f"{operation} did not return a JSON object")
        return decoded

    def _attempt_start(
        self, name: str, project: str, codex_args: tuple[str, ...]
    ) -> bool:
        argv = (self._launcher, "start", name, project, "--", *codex_args)
        try:
            result = self._run(argv)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def _run_checked(self, argv: tuple[str, ...], operation: str) -> str:
        try:
            result = self._run(argv)
        except subprocess.TimeoutExpired as exc:
            raise CommandError(f"{operation} timed out") from exc
        except OSError as exc:
            raise CommandError(f"{operation} could not run") from exc
        if result.returncode != 0:
            raise CommandError(f"{operation} failed")
        return result.stdout

    def _run(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        # stdout is parsed only for the documented version/JSON protocols;
        # stderr is deliberately discarded and never influences control flow.
        canonical_launcher(self._launcher)
        if _launcher_fingerprint(self._launcher) != self._launcher_identity:
            raise ValidationError("launcher changed during the operation")
        return subprocess.run(
            argv,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self._timeout_seconds,
            shell=False,
        )


def _json_object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate object keys instead of letting JSON silently overwrite."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


# Compatibility spelling for integrations written against the initial v0.2
# reference.  New integrations must use the explicit mutation-capable name.
IntegrationAdapter = LocalStartAdapter
