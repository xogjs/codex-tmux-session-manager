#!/usr/bin/env python3
"""Persistent, named Codex CLI sessions backed by tmux."""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple


VERSION = "0.1.0"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
SESSION_ID_RE = re.compile(r"^\$[0-9]+$")
SERVER_IDENTITY_RE = re.compile(r"^[0-9]+$")
MANAGER_OPTION = "@codex_tmux_manager"
LOGICAL_NAME_OPTION = "@codex_tmux_logical_name"
START_DIR_OPTION = "@codex_tmux_start_dir"
START_DIR_B64_OPTION = "@codex_tmux_start_dir_b64"
CREATE_TOKEN_OPTION = "@codex_tmux_create_token"
SCHEMA_OPTION = "@codex_tmux_schema"
SESSION_SCHEMA = "1"
RESERVED = {
    "attach",
    "doctor",
    "help",
    "kill",
    "list",
    "ls",
    "new",
    "open",
    "rm",
    "start",
    "stop",
    "stop-all",
}


class ManagerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    path: Path
    tmux_binary: Path
    codex_launcher: Path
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


def load_config(path: Path) -> Config:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ManagerError(
            f"config not found: {terminal_safe(path)}\n"
            "Run the repository installer first."
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ManagerError(
            f"cannot read config {terminal_safe(path)}: {terminal_safe(exc)}"
        ) from exc

    if (
        not isinstance(data, dict)
        or type(data.get("schema_version")) is not int
        or data["schema_version"] != 1
    ):
        raise ManagerError("unsupported or missing config schema_version")

    prefix = require_string(data, "session_prefix")
    if not NAME_RE.fullmatch(prefix):
        raise ManagerError("config session_prefix is invalid")

    tmux_binary = Path(require_string(data, "tmux_binary")).expanduser()
    codex_launcher = Path(require_string(data, "codex_launcher")).expanduser()
    if not tmux_binary.is_file() or not os.access(tmux_binary, os.X_OK):
        raise ManagerError(f"tmux is not executable: {terminal_safe(tmux_binary)}")
    if not codex_launcher.is_file() or not os.access(codex_launcher, os.X_OK):
        raise ManagerError(
            f"Codex launcher is not executable: {terminal_safe(codex_launcher)}"
        )

    manager_id = require_string(data, "manager_id")
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,128}", manager_id):
        raise ManagerError("config manager_id is invalid")

    default_raw = data.get("default_directory")
    if default_raw is not None and not isinstance(default_raw, str):
        raise ManagerError("config default_directory must be a string or null")

    return Config(
        path=path,
        tmux_binary=tmux_binary.resolve(),
        codex_launcher=codex_launcher.resolve(),
        session_prefix=prefix,
        manager_id=manager_id,
        default_directory=Path(default_raw).expanduser() if default_raw else None,
    )


class SessionManager:
    def __init__(self, config: Config) -> None:
        self.config = config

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
            detail = terminal_safe(
                (result.stderr or result.stdout or "tmux command failed").strip()
            )
            raise ManagerError(detail)
        return result

    def all_session_rows(self) -> List[Tuple[str, str, bool, str, str]]:
        result = self.tmux(
            [
                "list-sessions",
                "-F",
                (
                    "#{session_name}\t#{session_id}\t#{session_attached}"
                    "\t#{pid}\t#{start_time}"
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
            raise ManagerError(terminal_safe(detail))

        rows: List[Tuple[str, str, bool, str, str]] = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 5:
                raise ManagerError("tmux returned malformed session identity metadata")
            name, session_id, attached, server_pid, server_start_time = fields
            if (
                not SESSION_ID_RE.fullmatch(session_id)
                or not SERVER_IDENTITY_RE.fullmatch(attached)
                or not SERVER_IDENTITY_RE.fullmatch(server_pid)
                or not SERVER_IDENTITY_RE.fullmatch(server_start_time)
            ):
                raise ManagerError("tmux returned invalid session identity metadata")
            rows.append(
                (name, session_id, bool(int(attached)), server_pid, server_start_time)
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
        ) in self.all_session_rows():
            if name == physical_name:
                return session_id, server_pid, server_start_time
        return None

    def session_snapshot_for_id(
        self, expected_id: str
    ) -> Optional[Tuple[str, str, str]]:
        for _, session_id, _, server_pid, server_start_time in self.all_session_rows():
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
    def snapshot_condition(cls, snapshot: Tuple[str, str, str]) -> Optional[str]:
        if not cls.valid_snapshot(snapshot):
            return None
        session_id, server_pid, server_start_time = snapshot
        return (
            "#{&&:"
            "#{==:#{session_id}," + session_id + "},"
            "#{&&:"
            "#{==:#{pid}," + server_pid + "},"
            "#{==:#{start_time}," + server_start_time + "}"
            "}"
            "}"
        )

    def run_snapshot_command(
        self,
        snapshot: Tuple[str, str, str],
        command: Sequence[str],
        *,
        target: Optional[str] = None,
    ) -> bool:
        """Run one tmux command only if the original server/session still exists."""
        condition = self.snapshot_condition(snapshot)
        if condition is None:
            return False
        not_run = "__codex_tmux_snapshot_mismatch__"
        result = self.tmux(
            [
                "if-shell",
                "-t",
                target or snapshot[0],
                "-F",
                condition,
                shlex.join(command),
                f"display-message -p {not_run}",
            ],
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() != not_run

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
        return self.option(session_id, MANAGER_OPTION) == self.config.manager_id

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

    def validate_name(self, requested: str) -> str:
        if requested == "default" or requested == self.config.session_prefix:
            return "default"
        if requested.startswith(f"{self.config.session_prefix}-"):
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

    def logical_name(self, physical_name: str, session_id: str) -> str:
        stored = self.option(session_id, LOGICAL_NAME_OPTION)
        if stored:
            return stored
        if physical_name == self.config.session_prefix:
            return "default"
        prefix = f"{self.config.session_prefix}-"
        return (
            physical_name[len(prefix) :]
            if physical_name.startswith(prefix)
            else physical_name
        )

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
        return resolved

    def resolve_directory(self, requested: Optional[str]) -> Path:
        if requested:
            return self.canonical_directory(Path(requested))

        try:
            return self.canonical_directory(Path.cwd())
        except ManagerError:
            if self.config.default_directory is not None:
                return self.canonical_directory(self.config.default_directory)
            raise ManagerError(
                "no safe project directory is available; pass DIR or reinstall with "
                "--default-dir"
            )

    def create_session(
        self,
        logical_name: str,
        working_directory: Path,
        codex_args: Sequence[str] = (),
    ) -> Tuple[str, bool]:
        physical_name = self.physical_name(logical_name)
        existing = self.session_id_for(physical_name)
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
            tmux_literal(self.config.codex_launcher),
            "-C",
            tmux_literal(working_directory),
            *(tmux_literal(argument) for argument in codex_args),
        ]
        try:
            result = self.tmux(command, check=False)
        except BaseException:
            raise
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
                for key, value in (
                    (CREATE_TOKEN_OPTION, create_token),
                    (SCHEMA_OPTION, SESSION_SCHEMA),
                    (LOGICAL_NAME_OPTION, logical_name),
                    (START_DIR_B64_OPTION, encoded_directory),
                    # Publish ownership last: waiters treat this option as the
                    # commit point for a fully initialized managed session.
                    (MANAGER_OPTION, self.config.manager_id),
                ):
                    if not self.set_snapshot_option(snapshot, key, value):
                        raise ManagerError(
                            "failed to set a new session ownership marker"
                        )
                if (
                    self.session_snapshot_for_id(session_id) != snapshot
                    or not self.is_managed_id(session_id)
                    or self.option(session_id, CREATE_TOKEN_OPTION) != create_token
                ):
                    raise ManagerError(
                        "failed to verify the new session ownership marker"
                    )
                if self.session_snapshot_for(physical_name) != snapshot:
                    raise ManagerError("new session name changed during creation")
            except BaseException:
                self.cleanup_created_session(snapshot, create_token)
                raise
            return session_id, True

        managed = self.wait_for_verified_id(physical_name)
        if managed:
            return managed, False
        detail = terminal_safe((result.stderr or result.stdout).strip())
        raise ManagerError(detail or f"could not create tmux session {physical_name}")

    def attach(self, session_id: str) -> None:
        if os.environ.get("TMUX"):
            self.tmux(["switch-client", "-t", session_id], capture=False)
            return
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(
            str(self.config.tmux_binary),
            [str(self.config.tmux_binary), "attach-session", "-t", session_id],
        )

    def open_session(
        self,
        requested_name: str,
        requested_dir: Optional[str],
        codex_args: Sequence[str] = (),
    ) -> None:
        logical_name = self.validate_name(requested_name)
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
            self.attach(verified_id)
            return

        working_directory = self.resolve_directory(requested_dir)
        session_id, _ = self.create_session(logical_name, working_directory, codex_args)
        self.attach(session_id)

    def start_session(
        self,
        requested_name: str,
        requested_dir: Optional[str],
        codex_args: Sequence[str] = (),
    ) -> None:
        logical_name = self.validate_name(requested_name)
        physical_name = self.physical_name(logical_name)
        existing_id = self.session_id_for(physical_name)
        if existing_id:
            if not self.wait_for_verified_id(physical_name):
                raise ManagerError(
                    f"an unmanaged tmux session already uses the name: {physical_name}"
                )
            print(f"Session already exists: {logical_name}")
            return
        working_directory = self.resolve_directory(requested_dir)
        _, created = self.create_session(logical_name, working_directory, codex_args)
        if created:
            print(
                f"Started detached session: {logical_name} "
                f"({terminal_safe(working_directory)})"
            )

    def pane_directory(self, session_id: str) -> str:
        result = self.tmux(
            ["list-panes", "-t", session_id, "-F", "#{pane_current_path}"],
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return "(exiting)"
        return result.stdout.splitlines()[0]

    def stored_directory(self, session_id: str) -> Optional[str]:
        encoded = self.option(session_id, START_DIR_B64_OPTION)
        if encoded:
            try:
                return os.fsdecode(base64.urlsafe_b64decode(encoded.encode("ascii")))
            except (ValueError, UnicodeError):
                pass
        return self.option(session_id, START_DIR_OPTION)

    def managed_sessions(self) -> List[Session]:
        sessions: List[Session] = []
        for (
            physical_name,
            session_id,
            attached,
            server_pid,
            server_start_time,
        ) in self.all_session_rows():
            if not self.is_managed_id(session_id):
                continue
            if self.session_snapshot_for(physical_name) != (
                session_id,
                server_pid,
                server_start_time,
            ):
                continue
            sessions.append(
                Session(
                    physical_name=physical_name,
                    logical_name=self.logical_name(physical_name, session_id),
                    session_id=session_id,
                    server_pid=server_pid,
                    server_start_time=server_start_time,
                    attached=attached,
                    working_directory=(
                        self.stored_directory(session_id)
                        or self.pane_directory(session_id)
                    ),
                )
            )
        return sorted(sessions, key=lambda item: item.logical_name)

    def list_sessions(self, as_json: bool = False) -> None:
        sessions = self.managed_sessions()
        if as_json:
            print(
                json.dumps(
                    [
                        {
                            "name": item.logical_name,
                            "state": "attached" if item.attached else "detached",
                            "path": item.working_directory,
                        }
                        for item in sessions
                    ],
                    indent=2,
                )
            )
            return
        if not sessions:
            print("No managed Codex tmux sessions are running.")
            return
        print(f"{'NAME':<18} {'STATE':<10} PATH")
        for item in sessions:
            state = "attached" if item.attached else "detached"
            safe_name = terminal_safe(item.logical_name)
            print(
                f"{safe_name:<18} {state:<10} {terminal_safe(item.working_directory)}"
            )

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
        return self.run_snapshot_command(
            (expected_id, expected_pid, expected_start_time),
            ["kill-session", "-t", expected_id],
            target=self.exact_session_target(physical_name),
        )

    def stop_session(self, requested_name: str) -> None:
        logical_name = self.validate_name(requested_name)
        physical_name = self.physical_name(logical_name)
        snapshot = self.verified_managed_snapshot(physical_name)
        if not snapshot:
            if self.session_id_for(physical_name):
                raise ManagerError(
                    f"refusing to stop unmanaged session: {physical_name}"
                )
            raise ManagerError(f"session is not running: {logical_name}")
        if not self.kill_snapshot(physical_name, *snapshot):
            raise ManagerError(f"could not stop session: {logical_name}")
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
        stopped = 0
        failed = 0
        for item in ordered:
            if self.kill_snapshot(
                item.physical_name,
                item.session_id,
                item.server_pid,
                item.server_start_time,
            ):
                stopped += 1
            else:
                failed += 1
        if failed:
            raise ManagerError(f"partial stop: {stopped} stopped, {failed} failed")
        print(f"Stopped {stopped} managed sessions.")

    def doctor(self) -> None:
        tmux_version = self.tmux(["-V"]).stdout.strip()
        print(f"config: {terminal_safe(self.config.path)}")
        print(
            f"tmux: {terminal_safe(tmux_version)} "
            f"({terminal_safe(self.config.tmux_binary)})"
        )
        print(f"Codex launcher: {terminal_safe(self.config.codex_launcher)}")
        print(f"session prefix: {self.config.session_prefix}")
        print(f"managed sessions: {len(self.managed_sessions())}")
        print(f"inside tmux: {'yes' if os.environ.get('TMUX') else 'no'}")


HELP = """Persistent named Codex CLI sessions with tmux.

Usage:
  codex-tmux                             Create or attach the default session
  codex-tmux NAME [DIR] [-- CODEX_ARGS] Create or attach a named session
  codex-tmux open NAME [DIR] [-- ...]   Explicit form of the command above
  codex-tmux start NAME [DIR] [-- ...]  Create without attaching
  codex-tmux list [--json]              List managed sessions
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
    args = list(argv)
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
    if not args:
        manager.open_session("default", None)
        return 0

    command, rest = args[0], args[1:]
    if command in {"list", "ls"}:
        if rest not in ([], ["--json"]):
            raise ManagerError("list accepts only --json")
        manager.list_sessions(as_json=rest == ["--json"])
    elif command in {"open", "new", "attach"}:
        manager_args, codex_args = split_codex_args(rest)
        need_arity(manager_args, 1, 2)
        manager.open_session(
            manager_args[0],
            manager_args[1] if len(manager_args) == 2 else None,
            codex_args,
        )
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
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
