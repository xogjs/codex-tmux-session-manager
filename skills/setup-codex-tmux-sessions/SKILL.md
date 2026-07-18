---
name: setup-codex-tmux-sessions
description: Install, configure, diagnose, update, integrate, or safely remove persistent named Codex CLI sessions backed by tmux. Use when someone wants app-like Codex terminal sessions that can be created, detached, listed, reattached, safely reopened from durable closed records, and stopped by name; wants several independent Codex CLI tasks in one repository or across repositories; needs help with this repository's codex-tmux command, optional codex alias, installer, config, or uninstaller on macOS or Linux; or wants a trusted skill or local automation to invoke its versioned process and JSON interface safely.
---

# Set Up Codex tmux Sessions

Provide persistent named Codex CLI sessions while preserving the official `codex` command by default. Treat shell startup files, live tmux sessions, and Codex data as user-owned state.

## Inspect first

1. Identify the shell, operating system, Python version, `tmux` path/version, standalone `codex` path, `CODEX_HOME`, current directory, and whether already inside tmux.
2. Resolve the repository or skill directory before invoking scripts. Do not assume a username, Homebrew prefix, project path, or ChatGPT app location.
3. Run `python3 -I scripts/install.py --help` and select only supported options.
4. Never read, print, copy, or delete Codex credentials, login state, transcripts, or unrelated tmux sessions.

## Install or update

1. Require Python 3.11 or later, tmux 3.1c or later, and a host-compatible native Codex CLI executable. Older upstream tmux releases are outside the supported range because of CVE-2020-27347. The installer accepts the official `@openai/codex` npm `bin/codex.js` wrapper only to statically resolve its optional-package native runtime or bundled fallback; it refuses arbitrary scripts and wrappers without executing them. Treat Codex `-C` and `resume` support as an assumed compatibility requirement; do not execute or probe it during install or diagnosis because doing so can have side effects.
2. Preview the exact operation with `python3 -I scripts/install.py --dry-run` plus any requested options.
3. Explain the target command, config path, binary directory, and any shell-file change.
4. Run the installer only after the user has authorized installation. Shell modification is opt-in through `--alias-codex`; never select `--force`, `--force-alias`, or overwrite an existing command unless the user explicitly approves that conflict.
5. Verify with `codex-tmux doctor` and `codex-tmux list`. Do not create a live session unless requested; a safe detached smoke test may use `codex-tmux start NAME DIR`, followed by an explicitly authorized `codex-tmux stop NAME`.

On an existing schema-v2 installation, treat its ownership manifest as authoritative. Omitted path options reuse the stored values; conflicting `--bin-dir`, `--config-dir`, `--shell-rc`, `--codex-home`, installation identity, or scope must fail rather than transfer ownership, even when `--force` is present. Create a separate configuration for another scope.

Keep at most one active optional `codex` alias in a shell startup file. Separate installation scopes must use distinct config and binary directories, distinct session prefixes on a shared tmux server, and distinct shell startup files if aliases are enabled.

The installed launcher pins the selected `CODEX_HOME`, actual native Codex runtime, manager config, and session scope. Runtime SHA-256 pins cover the Python interpreter, tmux, native runtime, and launcher and detect drift before manager work. For multiple scopes, resolve and invoke the intended exact `<bin-dir>/codex-tmux` path; do not try to switch an existing launcher by setting `CODEX_HOME` immediately before it. After a Python, tmux, Codex CLI, launcher, Homebrew, pyenv, or npm upgrade changes a pinned executable, use a fresh reviewed release and rerun the same scope with `--dry-run` before resolving and re-pinning the native runtime. Existing pre-v0.2 installs need an update for this behavior. The bootstrap installer, generated manager shim, tmux launch-gate child, and uninstaller manager subprocess invoke Python with `-I`, so `PYTHONPATH` and a `sitecustomize` module supplied through it cannot affect those production hops. Python is TCB before its self-check, and these hashes are cooperative TOCTOU reduction rather than same-user or privileged-user isolation; use private, non-group-writable prefixes when group writers are untrusted.

The optional alias emits POSIX shell syntax for Bash or Zsh startup files. For Fish or another non-POSIX shell, leave it disabled and use the dedicated `codex-tmux` command.

Prefer the dedicated command:

```text
codex-tmux work /path/to/project
codex-tmux list
codex-tmux stop work
```

Use `--alias-codex` only when the user explicitly wants `codex work` to mean the session manager. Under that opt-in, direct Codex CLI commands move to `codex-cli`.

## Operate sessions

- Use `codex-tmux NAME [DIR]` to create or reattach.
- Use `codex-tmux start NAME [DIR]` to create without attaching.
- Use `codex-tmux attach NAME` only to reconnect to an existing live manager-owned session. It accepts no directory or Codex arguments and must never create, adopt, or re-tag a missing, closed, foreign, or identity-replaced session.
- Use `codex-tmux reopen NAME` only for a durable `closed` record. It verifies the recorded canonical directory and launches the official picker `codex -C DIR resume`, never `--last`; the official CLI, not the manager, determines whether anything is restored. Never describe creation of the new tmux session as proof of conversation restoration.
- Prefer logical session names. Explicit `open`/`new`/`attach`/`reopen`, `start`, `--status`, and `stop`/`kill`/`rm` commands reject physical-name aliases equal to the configured prefix or beginning with `<prefix>-`. Only legacy shorthand `codex-tmux NAME [DIR]` normalizes those aliases; do not teach new automation to depend on it.
- Pass initial Codex arguments as an argv array after `--`; never join arguments or use `eval`.
- Use `codex-tmux --status NAME --json-v1` for targeted machine-readable inspection and `codex-tmux list --json-v1` for inventory. A targeted closed result is `status: "recorded", state: "closed"`. Treat the original `list --json` bare array as a legacy live-only compatibility interface. Human output and `list --json-v1` use only `name`, `state`, and `path` per session; `state` is `attached`, `detached`, or `closed`, sorted in that order and then by recent activity.
- Treat the private registry as manager metadata, not a transcript store. It may contain only logical name, canonical starting directory, manager/schema binding, and activity time. Never read or store pane content, prompts, transcripts, environment values, credentials, tokens, Codex session IDs, or raw command lines.
- Stop one session only when requested. Before `stop-all`, show the list and obtain explicit confirmation; use `--yes` only after that confirmation.
- If a same-named foreign tmux session exists, report the collision. Do not adopt, retag, or kill it; it hides a closed record with the same logical name.

## Integrate from another skill

- Treat another skill as trusted code running with the same operating-system permissions. Manager ownership markers prevent accidental cross-manager operations; they do not isolate mutually untrusted skills.
- Resolve one exact scope-specific launcher to an absolute canonical path, and require a regular executable. Never fall through to another PATH result.
- Call `--namespace --json-v1` before naming and use only its envelope to read `namespace.session_prefix`; it does not inspect tmux or the registry. Use explicit commands with caller-owned logical names in the form `<vendor>-<skill>-<task>`, normalized to the 40-character limit. Reject a generated name equal to `namespace.session_prefix` or beginning with that prefix plus `-`; the runtime also rejects those physical-name aliases on every explicit name command. Reconcile the chosen name with `--status NAME --json-v1` before a mutation; use `list --json-v1` only when an inventory is needed.
- Coordinate distinct name roots among callers sharing one launcher. They share a manager namespace and can list and stop each other's names; ownership markers are not caller-level authorization.
- Resolve `DIR` to a canonical existing directory inside a reviewed workspace-root allowlist, or obtain explicit user approval for the exact directory outside it. For explicit `start` and `open`, `DIR` itself must be absolute and canonical: reject relative, `~`, symlink, and `/./` spellings. The legacy shorthand is not an automation interface.
- Approve the workspace and exact argument profile before constructing or invoking an adapter. Apply a fixed allowlist to arguments after `--`. Without explicit approval for the exact value, reject working-directory (`-C`/`--cd`), identity/authentication, sandbox/approval, config/profile/provider, and model overrides; never implicitly allow bypass-sandbox or bypass-approval flags.
- Treat `start` as idempotent by name only. It ignores a new directory and arguments when the name exists; same-path idempotence cannot verify argv, so reconcile the canonical path through `--status NAME --json-v1` and ask before stopping a mismatch.
- If task or approved argv identity matters, append a short stable digest that covers the approved arguments to the name; never put secrets or raw arguments in it.
- Treat `managed`, `recorded`, `absent`, and `occupied` as the only supported v1 status values. A `managed` result is live (`attached` or `detached`); a `recorded` result is `closed`. An occupied name is opaque and may be foreign, incompatible, or an incomplete/unverified creation: do not seek or disclose its metadata, and never automatically adopt, retag, attach, kill, or retry it.
- Treat a caller timeout as an unknown outcome. Inspect with `--status NAME --json-v1` before retrying.
- Treat exit `1` as general operation failure. Stderr is untrusted human-facing text, not a machine protocol or ownership signal.
- Keep raw paths and namespace values from `--json-v1`, legacy `list --json`, and `doctor` local unless the user authorizes disclosure.
- Never automate `stop-all`, `stop-all --yes`, installer `--force`, or installer `--force-alias`. Obtain authorization and stop only an explicitly named session.
- Follow `references/INTEGRATION.md` in this skill for the versioned exit-code and JSON schema contract. Its optional `integration_adapter.py` `LocalStartAdapter` is mutation-capable and uses version -> namespace -> pre-status -> start -> post-status; it is not a read-only inventory adapter. It requires explicit canonical raw-string workspace-root and/or exact-project policy. Use its no-clobber procedure to exclusive-create the exact bundled reference and bundled `LICENSE` beside the calling skill's directly run Python script; it refuses existing files and requires explicit approved removal before replacement. `references/` itself is not an import package. The standalone installer copies this self-contained reference with the skill subtree.

## Diagnose

Run `codex-tmux doctor`, inspect the configured executable paths including `codex_binary` and `codex_home`, and use `codex-tmux list`. `doctor` is a human diagnostic, not a machine capability probe. `list`, `--status`, and `doctor` are read-only: they use `LOCK_SH` on an existing registry and never create it, write records, add guards, inspect pane content, launch Codex, attach a client, stop a session, or mutate foreign tmux state. For deeper checks, inspect only this tool's configuration and ownership-tagged sessions; use an isolated tmux socket, a temporary HOME, and an unset inherited `TMUX` variable for fully isolated tests.

## Uninstall

1. Preview with `python3 -I scripts/uninstall.py --dry-run`. The stored ownership manifest selects installed paths; any supplied custom path options are consistency checks and must match it.
2. Explain what will be removed and preserved.
3. Explain that uninstall removes its ownership manifest, managed executables, installer-owned copied skill, and the one validated private registry, while preserving active and foreign sessions unless their explicit shutdown option is requested.
4. Never remove tmux, the official Codex CLI, an entire `CODEX_HOME`, or unrelated shell configuration.
5. If the manifest, a managed digest, or a scoped ownership marker does not match, stop and report the tamper/conflict instead of forcing removal.

## Scripts

- `scripts/install.py`: portable installer and updater
- `scripts/codex_tmux.py`: session manager runtime
- `scripts/uninstall.py`: conservative uninstaller

When working from the repository root, `./install.sh` invokes the installer and also installs this skill into the selected Codex home.

The bundled `LICENSE` preserves the MIT notice when this skill is installed independently of the repository.

The portable runtime has no enabled remote or workspace adapter. A separately maintained inventory adapter must be optional and read-only, consume only the documented JSON allowlist, and use a targeted manager command before any separately authorized attach, reopen, or stop. A separately maintained start adapter is mutation-capable and requires explicit user authorization plus a caller-owned canonical workspace policy. Neither may read registry files directly. Registry mutations use an owner-only `0700` directory, `0600` lock and records, atomic replacement, ownership guards, and a launch gate so a new pane cannot run before its durable record is committed.
