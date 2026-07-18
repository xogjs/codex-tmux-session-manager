---
name: setup-codex-tmux-sessions
description: Install, configure, diagnose, update, or safely remove persistent named Codex CLI sessions backed by tmux. Use when someone wants app-like Codex terminal sessions that can be created, detached, listed, reattached, and stopped by name; wants several independent Codex CLI tasks in one repository or across repositories; or needs help with this repository's codex-tmux command, optional codex alias, installer, config, or uninstaller on macOS or Linux.
---

# Set Up Codex tmux Sessions

Provide persistent named Codex CLI sessions while preserving the official `codex` command by default. Treat shell startup files, live tmux sessions, and Codex account data as user-owned state.

## Inspect first

1. Identify the shell, operating system, Python version, `tmux` path/version, standalone `codex` path, `CODEX_HOME`, current directory, and whether already inside tmux.
2. Resolve the repository or skill directory before invoking scripts. Do not assume a username, Homebrew prefix, account number, project path, or ChatGPT app location.
3. Run `python3 scripts/install.py --help` and select only supported options.
4. Never read, print, copy, or delete Codex credentials, login state, transcripts, or unrelated tmux sessions.

## Install or update

1. Require Python 3.9 or later, tmux 2.6 or later, and a standalone Codex CLI executable.
2. Preview the exact operation with `python3 scripts/install.py --dry-run` plus any requested options.
3. Explain the target command, config path, binary directory, and any shell-file change.
4. Run the installer only after the user has authorized installation. Shell modification is opt-in through `--alias-codex`; never select `--force`, `--force-alias`, or overwrite an existing command unless the user explicitly approves that conflict.
5. Verify with `codex-tmux doctor` and `codex-tmux list`. Do not create a live session unless requested; a safe detached smoke test may use `codex-tmux start NAME DIR`, followed by an explicitly authorized `codex-tmux stop NAME`.

On an existing schema-v2 installation, treat its ownership manifest as authoritative. Omitted path options reuse the stored values; conflicting `--bin-dir`, `--config-dir`, `--shell-rc`, `--codex-home`, account identity, or scope must fail rather than transfer ownership, even when `--force` is present. Create a separate configuration for another account.

Keep at most one active optional `codex` alias in a shell startup file. Separate account installations must use distinct config and binary directories, distinct session prefixes on a shared tmux server, and distinct shell startup files if aliases are enabled.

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
- Pass initial Codex arguments as an argv array after `--`; never join arguments or use `eval`.
- Use `codex-tmux list --json` for machine-readable inspection.
- Stop one session only when requested. Before `stop-all`, show the list and obtain explicit confirmation; use `--yes` only after that confirmation.
- If a same-named foreign tmux session exists, report the collision. Do not adopt, retag, or kill it.

## Diagnose

Run `codex-tmux doctor`, inspect the configured executable paths, and use `codex-tmux list`. Keep read-only commands read-only. For deeper checks, inspect only this tool's configuration and ownership-tagged sessions; use an isolated tmux socket and unset an inherited `TMUX` variable for fully isolated tests.

## Uninstall

1. Preview with `python3 scripts/uninstall.py --dry-run`. The stored ownership manifest selects installed paths; any supplied custom path options are consistency checks and must match it.
2. Explain what will be removed and preserved.
3. Explain that uninstall removes its ownership manifest, managed executables, and installer-owned copied skill, while preserving active sessions unless their explicit shutdown option is requested.
4. Never remove tmux, the official Codex CLI, an entire `CODEX_HOME`, or unrelated shell configuration.
5. If the manifest, a managed digest, or a scoped ownership marker does not match, stop and report the tamper/conflict instead of forcing removal.

## Scripts

- `scripts/install.py`: portable installer and updater
- `scripts/codex_tmux.py`: session manager runtime
- `scripts/uninstall.py`: conservative uninstaller

When working from the repository root, `./install.sh` invokes the installer and also installs this skill into the selected Codex home.
