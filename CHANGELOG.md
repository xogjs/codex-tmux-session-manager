# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [0.2.0] - 2026-07-19

### Added

- Added a private durable registry for manager-owned closed sessions, stable v1 inventory/status envelopes, and a namespace-only discovery endpoint.
- Added live-only `attach` and picker-based `reopen`, which invokes the official `codex -C DIR resume` flow without selecting `--last` or claiming that a conversation was restored.
- Added a one-byte launch-gate protocol so a new pane cannot run Codex until its ownership guard and durable record are committed.
- Added a versioned third-party skill integration contract covering executable and account selection, argv and exit-code behavior, machine-readable session inspection, same-name reconciliation, timeouts, privacy, and authorization boundaries.
- Added an optional stdlib `integration_adapter.py` reference that performs version -> namespace -> pre-status -> start -> post-status after caller approval of the workspace and argument profile.
- Packaged the repository as a skill-only Codex plugin with an immutable-release marketplace entry, a bundled MIT license, and metadata regression coverage.

### Changed

- Made `list`, targeted status, and `doctor` registry-read-only, including shared locking of an existing validated registry without creating one.
- Pinned and preflighted the real Codex binary and account home recorded by the installer.
- Raised the supported baselines to Python 3.11 and tmux 3.1c, excluding tmux releases affected by CVE-2020-27347; runtime SHA-256 pins now cover Python, tmux, Codex, and the launcher and are re-pinned after reviewed upgrades.
- Preserved legacy `list --json` as live-only while allowing schema-v1 inventory to include validated closed records.
- Documented immutable-release installation, multi-account launcher selection, dependency re-pinning, canonical workspace checks, explicit Codex-argument allowlisting, and logical-name rules for third-party callers.

### Security

- Pin and directly launch the selected host-compatible native Codex runtime. The installer statically resolves only the recognized official `@openai/codex` npm wrapper to its optional-package runtime or bundled fallback and refuses arbitrary wrapper chains.
- Run bootstrap, newly generated schema-v2 shim, internal launch-gate child, and uninstaller manager Python processes with `-I` to ignore `PYTHONPATH`-supplied startup customization while preserving immutable legacy-v1 shim recognition.
- Revalidated manager ownership and complete tmux server/session identity at final attach, stop, and launch boundaries, including a session-scoped guard that fails closed on a same-name global environment entry.
- Hardened registry and gate access against symlinks, traversal, replacement races, unsafe ownership/modes, link-count changes, stale configuration identity, and registry/gate lock inversion.
- Serialized launch admission against install and uninstall, with fail-fast hook behavior, a two-pass gate preflight, and stop-record finalization that keeps tmux kills outside the live registry lock.
- Kept panes, prompts, transcripts, environment values, credentials, raw command lines, and foreign-session metadata outside registry and machine output.
- Documented that dependency hashes are cooperative TOCTOU reduction rather than same-user or privileged-user isolation, and recommend private prefixes when group writers are untrusted.

## [0.1.0] - 2026-07-18

### Added

- Initial release of persistent, named Codex CLI sessions managed through tmux.
- Named session create/attach, detached start, list, stop, stop-all, and doctor commands.
- Public installation, security, contribution, changelog, and licensing documentation.
- Isolated integration coverage for session lifecycle, ownership, collisions, concurrency, terminal-safe paths, literal Codex argument forwarding, installer rollback, and legacy migration.
- Pinned CI quality tooling, branch-aware coverage reporting, ShellCheck, workflow YAML linting, commit-email privacy validation, and Dependabot updates.

### Security

- Scoped every managed artifact and tmux session to a persistent manager identity.
- Made installed paths and account scope immutable within an existing ownership manifest, with exact digest validation before removal.
- Added lexical symlink, owner, permission, cross-process locking, rollback, and replacement-race defenses for installer-managed paths and sessions.
- Added disjoint managed-path enforcement, tmux 2.6 compatibility validation, and byte-preserving shell alias updates.
- Preserved exact legacy migration support without retaining the superseded implementation in the release tree.
