# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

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
