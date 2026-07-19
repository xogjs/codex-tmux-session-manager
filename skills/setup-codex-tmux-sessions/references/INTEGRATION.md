# Third-party skill integration contract

Integration contract version: **1.0**
Release line: **codex-tmux 0.2.x**
First published for: **v0.2.0**

This document defines the supported process boundary for a trusted Codex skill or other local automation that invokes `codex-tmux`. It is not a Python library API. Treat changes to the commands, exit codes, or JSON shape described here as integration-contract changes.

## Trust and authorization boundary

`codex-tmux` runs with the invoking operating-system user's permissions. Its ownership markers prevent accidental adoption or removal of unrelated tmux sessions; they do not isolate mutually untrusted skills, processes running as the same user, or privileged users. Only allow a reviewed, trusted skill to invoke the command.

Callers that share one installed launcher also share its manager namespace. Any such caller can inventory that manager's sessions and can request a stop by logical name. Session names and ownership markers are coordination and safety mechanisms, not per-caller access controls. Trusted callers must coordinate their name prefixes or use a shared registry; use separate operating-system identities when callers require a genuine security boundary.

The command does not collect credentials or provide a new remote service. It launches the user's existing Codex CLI with the installation-pinned `CODEX_HOME`. A calling skill must still respect the user's Codex sandbox and approval policies.

Require user authorization before installing, updating, launching with `start`/`open`/`reopen`, attaching an interactive client, stopping a session, or changing shell configuration. Never automate installer `--force` or `--force-alias`. Never automate `stop-all` or `stop-all --yes`; stop only the explicitly named session after showing the user what will be affected.

## Install from an immutable release

Use a reviewed immutable release rather than a moving branch. The release installer installs the `codex-tmux` launcher and copies the bundled `setup-codex-tmux-sessions` skill into the active `CODEX_HOME`:

```sh
git clone --branch v0.2.0 --depth 1 \
  https://github.com/xogjs/codex-tmux-session-manager.git
cd codex-tmux-session-manager
git rev-parse HEAD
gh release verify v0.2.0 -R xogjs/codex-tmux-session-manager
./install.sh --dry-run
./install.sh
```

`gh release verify` requires GitHub CLI. Without it, compare `git rev-parse HEAD` with the commit shown on the immutable GitHub release before executing the installer. The plugin installation and update commands are documented in the [v0.2.0 release README](https://github.com/xogjs/codex-tmux-session-manager/blob/v0.2.0/README.md#codex-plugin).

## Discover the intended launcher

For a single default installation, resolve `codex-tmux` once with `command -v codex-tmux`, reject an empty result, and canonicalize it with strict symlink resolution. Require an absolute, canonical path to a regular executable, retain that exact path for the operation, and reject a missing, non-regular, or non-executable target. Do not fall back to a different command with the same name.

For multiple installation scopes, the integrator must receive the intended launcher path from the user or its own reviewed configuration. Do not switch scope by changing `CODEX_HOME` immediately before invoking a generic `codex-tmux`: the installed launcher pins the `CODEX_HOME`, Codex executable, configuration, and session scope chosen at installation. Each scope must have distinct `--bin-dir`, `--config-dir`, and `--session-prefix` values. Invoke that scope's exact `<bin-dir>/codex-tmux` path.

Treat that exact path as the account-specific launcher. PATH order is not an account selector, and an integration must never infer account scope from whichever same-named executable appears first.

Before the first mutation in a workflow, run the exact launcher with `doctor` and confirm the displayed configuration, `codex_binary`, `codex_home`, Codex launcher, and session prefix with the user. `doctor` preflights the pinned Codex binary and home but is diagnostic output for a person, not a stable machine-readable format.

The supported runtime requires Python **3.11 or later** and tmux **3.1c or later**. Older upstream tmux releases are refused so the supported range does not include CVE-2020-27347; the version probe cannot authenticate an older vendor backport. Production Python hops use `-I`: the bootstrap installer, generated manager shim, tmux launch-gate child, and uninstaller manager subprocess ignore `PYTHONPATH` and a `sitecustomize` module supplied through it. Codex CLI support for `-C` and `resume` is an installation assumption: the installer and `doctor` do not execute or probe either capability, because doing so could create or alter user-visible Codex state. `doctor` remains a human diagnostic, not an automation capability probe.

## Supported process interface

Always invoke the command as an argv array. Never concatenate user-controlled values into a shell command, use `shell=True`, or use `eval`. Pass initial Codex CLI arguments as separate argv elements after `--`.

| Operation | Argv after the launcher | Contract |
| --- | --- | --- |
| Version | `--version` | Prints the release version. Reject unsupported major/minor lines before mutation. |
| Diagnose | `doctor` | Human-facing local report. Read-only; it does not create or write the registry, inspect panes, launch Codex, attach, or mutate foreign sessions. |
| Inspect one | `--status NAME --json-v1` | Preferred targeted reconciliation. Returns live `managed`, closed `recorded`, `absent`, or opaque `occupied` status in the v1 envelope below. The leading `--` preserves `status` as a valid shorthand session name. |
| Inspect all | `list --json-v1` | Preferred read-only inventory in the v1 envelope below. |
| Inspect all (legacy) | `list --json` | Stable bare-array response retained for existing callers; it is live-only. New integrations should use `--json-v1`. |
| Start | `start NAME DIR -- CODEX_ARG...` | Creates a detached session, or reports an existing same-name managed session. |
| Open | `open NAME DIR -- CODEX_ARG...` | Creates/attaches interactively; not suitable for a headless subprocess. |
| Attach | `attach NAME` | Attaches only to a live verified managed session. Accepts no `DIR`, `--`, or Codex arguments and never creates or adopts. |
| Reopen | `reopen NAME` | For a durable `closed` record only: starts the official `codex -C DIR resume` picker in its canonical recorded directory, never `--last`, then attaches. |
| Stop one | `stop NAME` | Stops only the verified, manager-owned named session. Requires user authorization. |

Every `NAME` in this process interface is a logical name, never the physical tmux name. Explicit name commands—`open`/`new`/`attach`/`reopen`, `start`, `--status`, and `stop`/`kill`/`rm`—reject a name equal to `namespace.session_prefix` or beginning with `<prefix>-`. Only the legacy shorthand form `codex-tmux NAME [DIR]` retains physical-prefix alias normalization for backward compatibility. New integrations must use the explicit commands and must not rely on that shorthand normalization.

Stable process results are:

- exit `0`: the requested operation completed, or `start` found the same managed name already running;
- exit `1`: general operation failure; do not infer a failure category or final session state from this code or from its message;
- exit `130`: the command handled an interrupt;
- any other nonzero result: unspecified failure; preserve stderr for the user after redacting sensitive paths if it will leave the local machine.

Interactive `open`, `attach`, and `reopen` hand the terminal to a snapshot-conditional tmux client action, so their eventual exit status is not a machine-operation acknowledgement. Stderr is untrusted, human-facing text: never parse it as a protocol, execute or interpolate it, or use it to decide session ownership. If it must leave the local machine, redact sensitive paths and identifiers first.

## Machine JSON schema v1

Successful `list --json-v1` and `--status NAME --json-v1` commands write one JSON object and a trailing newline to stdout. Both use this common envelope:

```json
{
  "schema_version": 1,
  "manager_version": "0.2.0",
  "namespace": {
    "manager_id": "reviewed-manager-id",
    "session_prefix": "scope"
  }
}
```

- `schema_version`: integer `1`; select the parser from this field, not from `manager_version`;
- `manager_version`: string release version of the invoked manager;
- `namespace.manager_id`: string identifier for this installed manager scope;
- `namespace.session_prefix`: string physical tmux name prefix for this scope.

`--namespace --json-v1` returns this envelope only. It does not inspect tmux or the registry and is the preferred way to obtain `namespace.session_prefix` while choosing a logical name. It is not inventory or reconciliation: use `--status NAME --json-v1` for a targeted name before a mutation, and use `list --json-v1` only when an inventory is needed.

`list --json-v1` adds a `sessions` array. Each item has exactly `name`, `state`, and `path` in schema v1:

```json
{
  "schema_version": 1,
  "manager_version": "0.2.0",
  "namespace": {
    "manager_id": "reviewed-manager-id",
    "session_prefix": "scope"
  },
  "sessions": [
    {
      "name": "acme-review-pr123",
      "state": "attached",
      "path": "/absolute/path/to/project"
    }
  ]
}
```

An empty inventory uses `"sessions": []`. Live rows are included only after the manager marker, session schema, logical-name/path metadata, and complete tmux server/session identity are revalidated after metadata reads. Durable `closed` rows come only from strict owner-only registry records bound to this manager namespace.

`--status NAME --json-v1` adds exactly one `session` object. Its shape depends on `status`:

```json
{
  "schema_version": 1,
  "manager_version": "0.2.0",
  "namespace": {
    "manager_id": "reviewed-manager-id",
    "session_prefix": "scope"
  },
  "session": {
    "name": "acme-review-pr123",
    "status": "managed",
    "state": "detached",
    "path": "/absolute/path/to/project"
  }
}
```

- `managed`: the object has exactly `name`, `status`, `state`, and `path`; its state is live (`attached` or `detached`);
- `recorded`: the object has exactly `name`, `status`, `state`, and `path`; its state is `closed` and is not a live tmux target;
- `absent`: the object has exactly `name` and `status`; no verified live session or durable closed record exists and no tmux session uses the corresponding physical name;
- `occupied`: the object has exactly `name` and `status`; a foreign, schema-incompatible, incomplete, or otherwise unverified tmux session uses that physical name.

An `occupied` response is deliberately opaque. It can represent an unrelated session or an incomplete or unverified creation whose ownership-marker commit did not finish. It never returns that session's path, attachment state, tmux ID, ownership markers, command, or other metadata. Never automatically adopt, kill, or retry an occupied name; do not inspect it further through this integration or retag it. Report the collision and require an explicit manual recovery decision outside the automated integration.

If a same-named foreign or otherwise unverified tmux session exists, it takes precedence over a closed registry record: `list --json-v1` omits that closed row and targeted status is `occupied`. Do not infer that the record is safe to reopen until the collision is resolved outside this integration.

In both commands, `state` is the string enum `attached`, `detached`, or `closed`. Results are ordered by that state rank and then by most recent observed activity, with the logical name as a deterministic tie-breaker. `path` is the validated absolute canonical starting-directory string stored by the manager; the runtime never falls back to pane inspection. Treat a missing or extra field, an unknown enum, invalid JSON, a schema version other than `1`, or a nonzero exit as an unsupported or failed response; do not guess.

A `closed`/`recorded` result records a past manager-owned session, not a live tmux target and not a Codex transcript identity. `attach` must reject it. `reopen` uses the official `codex -C DIR resume` picker for that canonical directory, never `--last`, so only the official Codex CLI can determine whether anything is restored. A newly created tmux session must never be reported as proof that a conversation was restored.

The non-JSON forms of `list` and `--status NAME` are human-facing output and are not part of the machine contract.

## Legacy `list --json` array

The original `list --json` interface remains stable for existing callers. It writes one bare JSON array and a trailing newline containing only live sessions:

```json
[
  {
    "name": "acme-review-pr123",
    "state": "attached",
    "path": "/absolute/path/to/project"
  }
]
```

An empty legacy result is `[]`. It has no `schema_version`, `manager_version`, or namespace fields, excludes closed records, and cannot distinguish an absent name from an occupied one. Do not use it for a new integration; prefer `--status NAME --json-v1` for reconciliation and `list --json-v1` for inventory.

Managed-session paths, the manager namespace, and `doctor` output can reveal local usernames, project locations, or installation identifiers. Keep raw output local, redact it from telemetry and bug reports, and do not add it to prompts or remote logs unless the user explicitly authorizes that disclosure. Output and registry schemas are fixed allowlists. They never include pane content, Codex prompts or transcripts, environment values, credentials, tokens, tmux/Codex session IDs, or raw command lines.

## Directory and Codex argument policy

Resolve `DIR` strictly before invoking the launcher. For explicit `start NAME DIR` and `open NAME DIR`, the supplied `DIR` itself must be an absolute canonical existing directory: reject a relative path, `~` form, symlink, or a path containing `/./` (or any other non-canonical spelling), even if resolving it would reach an allowed location. Verify that exact canonical directory is inside the caller's reviewed workspace-root allowlist using path-component-aware containment, not a string prefix. If it is outside that allowlist, require the user's explicit approval for that exact canonical directory. The caller must approve the workspace and the complete Codex-argument profile before constructing or invoking an adapter. Do not let a repository name, symlink, environment variable, or model-supplied string silently expand the allowed scope. Legacy shorthand `codex-tmux NAME [DIR]` is retained for interactive backward compatibility; it is not an automation interface.

Define a fixed allowlist for `CODEX_ARG...` and pass only reviewed argv elements after `--`. Unless the user explicitly approves the exact option and value, reject arguments that change the working directory (`-C` / `--cd`), identity or authentication context, sandbox or approval policy, configuration or profile, provider, or model. Never forward arbitrary model-generated arguments, and never allow a bypass-sandbox or bypass-approval option implicitly.

## Names and same-name idempotency

Before choosing a name, call `--namespace --json-v1` and read only `namespace.session_prefix`. Use a deterministic, caller-owned logical name in the form `<vendor>-<skill>-<task>`, normalized to ASCII letters, digits, `_`, and `-`. Names must begin with an ASCII letter or digit and be no more than 40 characters. A generated `NAME` must not equal `namespace.session_prefix` or begin with `<prefix>-`; explicit name commands enforce this and fail instead of normalizing a physical-name alias. Truncate components deterministically while preserving enough of the task identifier to avoid collisions; do not use generic names such as `work`, `default`, or `review`.

Before starting, reopening, attaching, or stopping that one name, call `--status NAME --json-v1`. Use `managed` only for a live target, `recorded` only for a closed record, `absent` only for a name with neither target nor record, and `occupied` as a hard collision. Do not use a prior list result as authorization for a later targeted action.

Callers sharing a launcher must coordinate distinct name roots because any caller with that launcher can list and stop the other's managed names. If initial Codex argv or other task identity must distinguish sessions, include a short stable digest of the canonical project, approved argument set, and/or stable task ID in `NAME`. The digest should cover the approved arguments, not merely the requested arguments. Do not use a process-randomized hash or put secrets and raw arguments in the name.

`start` is idempotent by live managed session name, not by directory or Codex argv. If that live name already exists, the new directory and Codex arguments are ignored. Same-path idempotence cannot verify argv, so a caller that needs argument identity must encode a digest of its approved argument profile in the logical name before the pre-status call. A `closed`/`recorded` record is not live: `start` begins a fresh ordinary Codex invocation, while `reopen` requests the official picker. Inspect the name first and obtain an explicit choice rather than treating those operations as interchangeable.

After every `start`, call `--status NAME --json-v1`. Require live `managed` and compare its `path` with the canonical requested directory. An `attached` or `detached` state is live. A resulting `recorded`/`closed` state means the launched Codex process has already exited; it does not prove a resumable or running conversation. If the path differs, stop and ask the user to choose a new name or explicitly authorize stopping the old live session. Never silently stop, replace, retag, or reopen it.

If status is `occupied`, a foreign, schema-incompatible, incomplete, or unverified tmux session has the corresponding physical name. `codex-tmux` refuses it. Treat that as a hard collision and do not automatically adopt, kill, or retry the session. If status is unexpectedly `absent` after a successful `start`, report the inconsistency instead of silently retrying.

## Timeouts and reconciliation

The runtime intentionally has no caller-facing timeout guarantee. An external caller may apply a bounded subprocess timeout suitable for its environment, but a timeout is an unknown outcome: tmux may have created the session before the caller stopped waiting.

After a timeout, interrupted `start`, or exit whose final state is unclear, do not immediately retry and do not parse stderr to guess. Run `--status NAME --json-v1` with the same exact launcher. If it returns live `managed` at the canonical requested path, treat creation as successful. If it returns `recorded`/`closed`, report that creation was recorded but no managed process is live. If it returns `absent`, report the unknown outcome and let the user authorize another attempt. If it returns `occupied`, or `managed` with another path, follow the collision procedure above. If reconciliation itself fails or times out, preserve the unknown outcome and stop automation.

## Optional adapters

The portable core installs and enables no remote service, workspace plugin, message integration, or environment-specific adapter. The local process/JSON boundary above is sufficient for ordinary use. If another project needs an adapter, keep it optional and disabled by default, consume only the documented JSON allowlist, and never copy user names, absolute installation paths, identity identifiers, or vendor-specific configuration into this core.

### Read-only inventory integrations

A read-only inventory integration may invoke only `list --json-v1`, `--status NAME --json-v1`, and `--namespace --json-v1`; it must not invoke `start`, `open`, `reopen`, `attach`, `stop`, or installer commands. It may report only the documented JSON allowlist and must not read pane content, process environments, command lines, Codex prompts/transcripts, credentials, or registry files directly. An inventory snapshot is stale immediately after reading it. Before any separately authorized action, invoke that targeted manager command so the runtime can revalidate identity at the final action boundary. An adapter must never adopt, retag, attach to, or stop an `occupied` name.

### Optional local start adapter

`integration_adapter.py` is an optional, stdlib-only **mutation-capable** reference implementation of the start boundary. Its `LocalStartAdapter.start` can create a detached Codex session; it is not a read-only adapter. It is disabled unless trusted caller code imports it and explicitly supplies a canonical launcher, at least one reviewed canonical workspace root or exact approved project, and pre-approved argument profiles. It does not approve any workspace or arguments on the caller's behalf.

Pass all workspace-policy entries and each `start` project as raw `str` values, never as `Path` objects: constructing a `Path` can already discard a spelling such as `/./`. The adapter rejects non-absolute, noncanonical, `~`, symlink, and `/./` forms before resolving the project, then enforces path-component-aware containment in `approved_workspace_roots` or exact equality in `approved_projects`. It rejects filesystem root and the canonical current-user home as either policy entries or projects; approve a narrower project root such as `/work/acme` instead. It fails closed when neither policy is supplied.

The adapter validates the launcher and every component of each approved or requested project through no-follow directory descriptors. Each component must be owned by root or the invoking user and must not be group- or world-writable. On macOS it rejects every descriptor-bound extended ACL **allow** entry, including read/search-only grants, while accepting deny-only entries; it fails closed if descriptor ACL inspection is unavailable or errors. The only ancestor exception is a root-owned sticky directory (such as `/tmp`); it does not apply to the final launcher or project directory. This is a local trust policy, not isolation from the invoking user or root.

Vendor the bundled reference beside the calling skill's actual Python script; the installed skill's `references/` directory is documentation, not an import package. Set both variables to absolute directories. Run both the vendoring command and the caller with `python3 -I`; the caller must load the adjacent copied file by its explicit canonical `__file__` path, never through ambient module search:

```sh
MANAGER_SKILL_DIR="/absolute/path/to/setup-codex-tmux-sessions"
CALLER_SCRIPTS_DIR="/absolute/path/to/your-skill/scripts"
python3 -I - "$MANAGER_SKILL_DIR" "$CALLER_SCRIPTS_DIR" <<'PY'
from __future__ import annotations

import ctypes
import errno
import hashlib
import os
from pathlib import Path
import stat
import sys

if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11 or later is required")


def directory_open_flags() -> int:
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        raise SystemExit("secure directory operations are unavailable")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def darwin_acl_has_unsafe_allow_entries(descriptor: int) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        get_acl = libc.acl_get_fd_np
        get_entry = libc.acl_get_entry
        get_tag_type = libc.acl_get_tag_type
        validate_acl = libc.acl_valid
        free_acl = libc.acl_free
        get_acl.argtypes = (ctypes.c_int, ctypes.c_int)
        get_acl.restype = ctypes.c_void_p
        get_entry.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        get_entry.restype = ctypes.c_int
        get_tag_type.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
        get_tag_type.restype = ctypes.c_int
        validate_acl.argtypes = (ctypes.c_void_p,)
        validate_acl.restype = ctypes.c_int
        free_acl.argtypes = (ctypes.c_void_p,)
        free_acl.restype = ctypes.c_int
        ctypes.set_errno(0)
        acl = get_acl(descriptor, 0x100)  # ACL_TYPE_EXTENDED from <sys/acl.h>
        if not acl:
            error_number = ctypes.get_errno()
            if error_number == errno.ENOENT:
                return False
            raise OSError(error_number, "acl_get_fd_np failed")
        try:
            ctypes.set_errno(0)
            if validate_acl(acl) != 0:
                raise OSError(ctypes.get_errno(), "acl_valid failed")
            entry = ctypes.c_void_p()
            entry_selector = 0  # ACL_FIRST_ENTRY
            entry_count = 0
            while True:
                if entry_count >= 4096:
                    raise OSError(errno.E2BIG, "extended ACL contains too many entries")
                ctypes.set_errno(0)
                result = get_entry(acl, entry_selector, ctypes.byref(entry))
                if result == -1:
                    if entry_selector == -1 and ctypes.get_errno() == errno.EINVAL:
                        return False
                    raise OSError(ctypes.get_errno(), "acl_get_entry failed")
                if result != 0:
                    raise OSError(ctypes.get_errno(), "acl_get_entry failed")
                entry_count += 1
                entry_selector = -1  # ACL_NEXT_ENTRY
                tag = ctypes.c_int()
                ctypes.set_errno(0)
                if get_tag_type(entry, ctypes.byref(tag)) != 0:
                    raise OSError(ctypes.get_errno(), "acl_get_tag_type failed")
                if tag.value == 2:  # ACL_EXTENDED_DENY
                    continue
                if tag.value == 1:  # ACL_EXTENDED_ALLOW
                    return True
                raise OSError(errno.EINVAL, "unsupported extended ACL entry")
        finally:
            ctypes.set_errno(0)
            if free_acl(acl) != 0:
                raise OSError(ctypes.get_errno(), "acl_free failed")
    except (AttributeError, OSError) as exc:
        raise SystemExit("Darwin ACL inspection is unavailable") from exc


def validate_directory(
    descriptor: int, metadata: os.stat_result, *, final: bool, label: str
) -> None:
    mode = stat.S_IMODE(metadata.st_mode)
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid not in {0, os.getuid()}:
        raise SystemExit(f"{label} path is unsafe")
    writable_by_others = bool(mode & 0o022)
    root_sticky_ancestor = not final and metadata.st_uid == 0 and bool(mode & stat.S_ISVTX)
    if writable_by_others and not root_sticky_ancestor:
        raise SystemExit(f"{label} path is writable by another account")
    if darwin_acl_has_unsafe_allow_entries(descriptor):
        raise SystemExit(f"{label} has an unsafe extended ACL")


def open_trusted_directory(path: Path, *, label: str) -> int:
    if not path.is_absolute():
        raise SystemExit(f"{label} path must be absolute")
    try:
        current_fd = os.open(path.anchor, directory_open_flags())
    except OSError as exc:
        raise SystemExit(f"{label} path is unavailable") from exc
    try:
        descendants = path.parts[1:]
        if not descendants:
            validate_directory(current_fd, os.fstat(current_fd), final=True, label=label)
            return current_fd
        for index, name in enumerate(descendants):
            try:
                next_fd = os.open(name, directory_open_flags(), dir_fd=current_fd)
            except OSError as exc:
                raise SystemExit(f"{label} path is unsafe") from exc
            os.close(current_fd)
            current_fd = next_fd
            validate_directory(
                current_fd, os.fstat(current_fd),
                final=index == len(descendants) - 1, label=label,
            )
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def canonical_existing_dir(raw: str, *, label: str) -> Path:
    supplied = Path(raw)
    if not supplied.is_absolute():
        raise SystemExit(f"{label} must be an absolute canonical directory")
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"{label} is unavailable") from exc
    if str(supplied) != raw or supplied != resolved or not resolved.is_dir():
        raise SystemExit(f"{label} must be an existing canonical directory")
    descriptor = open_trusted_directory(resolved, label=label)
    os.close(descriptor)
    return resolved


def open_trusted_child_directory(parent_fd: int, name: str, path: Path, label: str) -> int:
    try:
        descriptor = os.open(name, directory_open_flags(), dir_fd=parent_fd)
    except OSError as exc:
        raise SystemExit(f"{label} path is unsafe") from exc
    try:
        validate_directory(descriptor, os.fstat(descriptor), final=True, label=label)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def pread_regular(directory_fd: int, name: str, label: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise SystemExit("secure no-follow reads are unavailable")
    descriptor = os.open(name, flags | os.O_NOFOLLOW, dir_fd=directory_fd)
    try:
        before = os.fstat(descriptor)
        mode = stat.S_IMODE(before.st_mode)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in {0, os.getuid()}
            or mode & 0o022
        ):
            raise SystemExit(f"source is not a trusted regular file: {label}")
        if darwin_acl_has_unsafe_allow_entries(descriptor):
            raise SystemExit(f"source has an unsafe extended ACL: {label}")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    if identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or identity != (
        current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns
    ):
        raise SystemExit(f"source changed while reading: {label}")
    return b"".join(chunks)


manager = canonical_existing_dir(sys.argv[1], label="MANAGER_SKILL_DIR")
caller_scripts = canonical_existing_dir(sys.argv[2], label="CALLER_SCRIPTS_DIR")
manager_fd = open_trusted_directory(manager, label="MANAGER_SKILL_DIR")
caller_fd = open_trusted_directory(caller_scripts, label="CALLER_SCRIPTS_DIR")
try:
    references_fd = open_trusted_child_directory(
        manager_fd, "references", manager / "references", "manager references"
    )
    try:
        sources = {
            "codex_tmux_integration_adapter.py": pread_regular(
                references_fd, "integration_adapter.py", "integration adapter"
            ),
            "LICENSE.codex-tmux-session-manager": pread_regular(
                manager_fd, "LICENSE", "license"
            ),
        }
    finally:
        os.close(references_fd)

    for destination, contents in sources.items():
        print(f"source {destination} sha256={hashlib.sha256(contents).hexdigest()}")

    for destination in sources:
        try:
            existing = os.stat(destination, dir_fd=caller_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        kind = "symlink" if stat.S_ISLNK(existing.st_mode) else "existing file"
        raise SystemExit(f"refusing to replace {kind}: {destination}")

    created: dict[str, tuple[int, tuple[int, int]]] = {}
    try:
        for destination in sources:
            descriptor = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o644,
                dir_fd=caller_fd,
            )
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise SystemExit(f"destination is not a regular file: {destination}")
            created[destination] = (descriptor, (metadata.st_dev, metadata.st_ino))
            os.fchmod(descriptor, 0o644)
        for destination, contents in sources.items():
            descriptor, _ = created[destination]
            offset = 0
            while offset < len(contents):
                offset += os.write(descriptor, contents[offset:])
            os.fsync(descriptor)
    except BaseException:
        for descriptor, _ in created.values():
            os.close(descriptor)
        for destination, (_, identity) in created.items():
            try:
                current = os.stat(destination, dir_fd=caller_fd, follow_symlinks=False)
                if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity:
                    os.unlink(destination, dir_fd=caller_fd)
            except FileNotFoundError:
                pass
        raise
    else:
        for descriptor, _ in created.values():
            os.close(descriptor)
    for destination, contents in sources.items():
        print(f"created {destination} sha256={hashlib.sha256(contents).hexdigest()}")
finally:
    os.close(manager_fd)
    os.close(caller_fd)
PY
```

This is an install-only procedure: it validates every source and destination ancestor with the same root/current-user ownership and mode policy, and on macOS rejects extended ACL allow entries through those same directory and source-file descriptors. It therefore fails closed if descriptor ACL inspection is unavailable, refuses unsafe writable ancestors, and continues to operate in the originally validated directory if a pathname is swapped later. It pre-reads both regular source files, prints their SHA-256 digests before refusing any existing destination (including a dangling symlink), creates both destinations exclusively with mode `0644`, and rolls back only same-invocation files after a partial failure. It never updates or clobbers either file. For an update, compare the printed source digests and review the new source and license. Obtain explicit approval to remove or replace each exact destination, perform that approved removal outside this procedure, then rerun it; never automate replacement. Run the caller with `python3 -I` and load the adjacent copied module by canonical `__file__` path—not through an ambient `integration_adapter` module. A real caller uses it only after obtaining that approval:

```python
import importlib.util
from pathlib import Path
import sys

caller_file = Path(__file__)
if not caller_file.is_absolute() or str(caller_file) != __file__:
    raise RuntimeError("caller must be invoked by its absolute canonical path")
caller_file = caller_file.resolve(strict=True)
if str(caller_file) != __file__:
    raise RuntimeError("caller path must not contain symlinks or aliases")
adapter_path = caller_file.with_name("codex_tmux_integration_adapter.py")
adapter_spec = importlib.util.spec_from_file_location(
    "codex_tmux_integration_adapter", adapter_path
)
if adapter_spec is None or adapter_spec.loader is None:
    raise RuntimeError("unable to load the adjacent integration adapter")
adapter_module = importlib.util.module_from_spec(adapter_spec)
sys.modules[adapter_spec.name] = adapter_module
adapter_spec.loader.exec_module(adapter_module)
LocalStartAdapter = adapter_module.LocalStartAdapter

approved_workspace = "/absolute/canonical/workspace"
approved_profile = ("--model", "reviewed")
adapter = LocalStartAdapter(
    "/absolute/canonical/path/to/codex-tmux",
    approved_workspace_roots=[approved_workspace],
    approved_codex_args=[approved_profile],
)
result = adapter.start(
    "acme-review-pr123-8d2c",  # digest includes the approved profile
    approved_workspace,
    codex_args=approved_profile,
)
```

For a non-idempotent start, its exact command sequence is **version -> namespace -> pre-status -> start -> post-status**. On an already-managed same-path name it stops after pre-status; that idempotence result cannot establish that a prior invocation used the same argv. The adapter invokes no shell and accepts only its constructor's approved argument profiles.

The portable core owns registry mutation. Its registry directory is mode `0700`; lock and record files are mode `0600`. Mutations take an exclusive lock, write records by atomic replacement, revalidate configuration identity, and use per-session ownership guards. A private `.gate-<32hex>` allowlist entry holds a new pane until its ownership marker and durable record are committed. Its one-byte protocol is `0` (parent preparing), `1` (ownership and record committed), then `2` (child validated and acknowledged). The parent downgrades the gate from exclusive to shared lock after publishing `1`; the child takes a shared lock, validates the exact owner/mode/link/inode plus the pinned launcher and native Codex path/digests and bound directory, writes and syncs `2`, then removes the gate through the validated directory descriptor.

Every launch-capable runtime path holds a nonblocking shared launch-admission lock, derived from the canonical configuration directory, from before registry creation through gate acknowledgement. Install and uninstall hold the same stable lock exclusively and revalidate configuration identity after admission. An existing admitted launch therefore completes before an installation change begins, while a new launch during that change fails fast instead of waiting in a synchronous tmux hook. `stop-all` does not take the admission lock. Third-party callers must use the installed process interface and must not open, replace, or attempt to coordinate through the operation-lock or registry files directly.

Runtime stale-gate cleanup and uninstall both probe gates with `LOCK_EX|LOCK_NB` instead of blocking while holding the registry lock. Runtime stale-gate cleanup preserves state `1` even when it is unlocked and removes only unlocked `0` or `2` residue. After exclusive launch admission, uninstall performs a read-only registry-and-gate preflight, releases the registry lock before an explicitly requested `stop-all`, and then acquires a fresh registry snapshot for removal. It aborts without mutation if any gate is locked before session shutdown and removes any unlocked gate whose state is valid `0`, `1`, or `2`; any other byte fails closed. This distinction avoids registry-lock recursion, prevents routine cleanup from beating a delayed consumer, and lets an explicitly authorized uninstall cancel an orphaned launch safely. `list`, `--status`, and `doctor` use `LOCK_SH` only on an existing lock and must never create a registry, add a guard, or modify a record.

Named stop and `stop-all` revalidate the exact tmux snapshot inside a short exclusive registry section before publishing their durable base records, release that lock before the snapshot-conditional tmux kill, and conditionally finalize only records that no newer same-name lifecycle changed. A synchronous tmux hook may therefore run a supported registry-reading command without waiting on the stopper's registry lock, while a stale stopper cannot overwrite a replacement lifecycle's workspace record. This does not authorize hooks to launch work during install or uninstall: the launch-admission lock still makes such a launch fail fast.

The session guard uses a non-user-option tmux session environment name so a window-scoped `@` option cannot shadow the final format check. Because tmux can fall back to a same-name global environment entry, the runtime checks only that global name's presence (never its value) and fails closed if it is occupied; the child also removes the private key before executing Codex. These checks prevent accidental or cooperative scope confusion, but they are not authorization against another process running as the same operating-system user with direct control of the tmux server. Such a process can mutate tmux state between client commands, just as it can attach or kill sessions directly; use separate operating-system identities for that adversarial boundary.

## Re-pin dependencies after upgrades

The installer records SHA-256 pins for the running Python interpreter, `tmux`, the resolved native Codex runtime, and the installed launcher. `--codex-bin` may name that native Mach-O/ELF executable directly or the recognized official `@openai/codex` `bin/codex.js` wrapper, which is resolved without executing it to its host-native runtime; arbitrary wrappers are rejected. Before manager work touches tmux, the runtime verifies those pins and detects dependency drift or replacement. This reduces ordinary PATH substitution and time-of-check/time-of-use mistakes, but it is a cooperative TOCTOU reduction, not isolation from a process running as the same user or from a privileged user. The Python interpreter is part of the TCB before its own self-check can run. When group writers are not trusted, install under private, non-group-writable prefixes and use separate operating-system identities for an adversarial boundary.

A Homebrew, pyenv, npm, Python, tmux, Codex, or launcher upgrade can legitimately change a pinned file. If `doctor` reports drift or a missing executable after such an upgrade, use a fresh reviewed release checkout and rerun the installer for the same configuration scope to re-pin current executable paths. The `./install.sh` commands below run their installer with `python3 -I`. Preview first:

```sh
command -v codex
command -v tmux
./install.sh --dry-run \
  --codex-bin /reviewed/absolute/path/to/codex \
  --tmux-bin /reviewed/absolute/path/to/tmux
./install.sh \
  --codex-bin /reviewed/absolute/path/to/codex \
  --tmux-bin /reviewed/absolute/path/to/tmux
```

For a non-default installation, run under its pinned `CODEX_HOME` and pass its existing `--config-dir` if it is not the XDG default. Do not change the owned installation identity, binary directory, configuration directory, shell file, or session prefix during a re-pin; create a separate installation for a new scope.

## Minimal calling pattern

Use the reference adapter after the caller has approved the workspace and argument profile. It performs the complete version, namespace, pre-status, start, and post-status sequence and returns only a verified live result:

```python
import importlib.util
from pathlib import Path
import sys

caller_file = Path(__file__)
if not caller_file.is_absolute() or str(caller_file) != __file__:
    raise RuntimeError("caller must be invoked by its absolute canonical path")
caller_file = caller_file.resolve(strict=True)
if str(caller_file) != __file__:
    raise RuntimeError("caller path must not contain symlinks or aliases")
adapter_path = caller_file.with_name("codex_tmux_integration_adapter.py")
adapter_spec = importlib.util.spec_from_file_location(
    "codex_tmux_integration_adapter", adapter_path
)
if adapter_spec is None or adapter_spec.loader is None:
    raise RuntimeError("unable to load the adjacent integration adapter")
adapter_module = importlib.util.module_from_spec(adapter_spec)
sys.modules[adapter_spec.name] = adapter_module
adapter_spec.loader.exec_module(adapter_module)
LocalStartAdapter = adapter_module.LocalStartAdapter

adapter = LocalStartAdapter(
    "/absolute/canonical/path/to/codex-tmux",
    approved_workspace_roots=["/absolute/canonical/workspace"],
    approved_codex_args=[(), ("--model", "reviewed-model")],
    timeout_seconds=30,
)
result = adapter.start(
    "acme-review-pr123-8d2c",
    "/absolute/canonical/path/to/project",
    codex_args=("--model", "reviewed-model"),
)
```

A raw `subprocess.run([launcher, "start", ...])` call is only a low-level primitive, not a complete integration: it omits the required compatibility, namespace, collision, and reconciliation checks. If a caller implements the boundary itself, it must reproduce the full sequence and exact allowlists in this contract rather than parsing stderr or retrying an unknown outcome.
