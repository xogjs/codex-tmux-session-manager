# codex-tmux

Persistent, named [Codex CLI](https://openai.com/codex/) sessions backed by tmux. `codex-tmux` lets you leave a Codex session running, detach, and return to it by name.

This is an independent community tool, not an OpenAI product or endorsement. It does not collect Codex credentials or authenticate accounts; the installed launcher invokes your existing local Codex CLI.

The default installation leaves the official `codex` command unchanged.

## Requirements

- macOS or Linux
- Python 3.9 or later
- [tmux](https://github.com/tmux/tmux/wiki) 2.6 or later
- A standalone Codex CLI installation available as `codex` with `-C`/`--cd` support

## Install

Clone a reviewed release selected by tag and run the installer. No `curl | sh` is required or recommended. Replace `v0.1.0` below with the release tag you intend to install. A tag selects the intended release; after cloning, compare its resolved commit ID with that release's published metadata before installing.

```sh
git clone --branch v0.1.0 --depth 1 https://github.com/xogjs/codex-tmux-session-manager.git
cd codex-tmux-session-manager
git rev-parse HEAD
gh release verify v0.1.0 -R xogjs/codex-tmux-session-manager  # optional, requires GitHub CLI
./install.sh --dry-run
./install.sh
```

The GitHub release should be marked `Immutable`; the optional `gh release verify` command verifies its release attestation. Without GitHub CLI, compare `git rev-parse HEAD` with the commit shown by the release before running code.

The installer and manager use this XDG-compatible config path by default:

```text
${XDG_CONFIG_HOME:-~/.config}/codex-tmux/config.json
```

The installer creates `codex-tmux` in `~/.local/bin` by default. Ensure that directory is on your `PATH`, then open a new shell (or refresh your shell's command cache) and check the installation:

```sh
codex-tmux doctor
```

### What the installer changes

By default it writes its manager, shim, and config files; it does not alias, replace, or otherwise shadow `codex`. It also copies the included Codex skill into `CODEX_HOME/skills` (by default, `~/.codex/skills`).

Use `--dry-run` to see the planned writes first:

```sh
./install.sh --dry-run
```

When it updates a shell startup file for the optional alias, the installer creates a `.codex-tmux-session-manager.bak` backup. If that backup already exists and its manager ownership cannot be proven, the installer preserves it and refuses before making any changes. It also refuses to replace unrecognized target files or an existing non-managed `codex` alias/function unless you explicitly use the applicable force option. These ownership checks are safeguards against accidental overwrites, not a security boundary.

The config directory is created with mode `0700` and `config.json` with mode `0600`. Symlinked shell startup files, configuration files, managed-file targets, and installed-skill targets are refused rather than followed or replaced. Existing regular shell startup files retain their existing mode when their managed block is updated.

After the first successful installation, the ownership manifest in `config.json` is authoritative. Updates reuse its manager identity, account scope, binary directory, shell startup file, and `CODEX_HOME`; conflicting path or account overrides are rejected, including with `--force`. Use a separate configuration directory for another account or scope. Install and uninstall operations roll back completed writes after an ordinary in-process failure, while an interrupted or tampered installation fails closed and may require manual recovery from the reported files.

### Optional `codex` alias

If you deliberately want `codex` to open managed tmux sessions, opt in:

```sh
./install.sh --alias-codex
```

This adds a managed shell alias named `codex` and provides `codex-cli` as the launcher for the original Codex executable. If your shell startup file already defines `codex`, the installer refuses to alter it unless you pass `--force-alias`.

The optional alias writes POSIX-compatible startup syntax intended for Bash or Zsh. With Fish or another non-POSIX shell, leave the alias disabled and invoke `codex-tmux` directly.

Keep exactly one active optional `codex` alias in each shell startup file. Do not install aliases for multiple accounts into the same startup file: select one account there, or leave the alias disabled and invoke the appropriate account-specific `codex-tmux` launcher directly.

## Use

```sh
# Create or attach the default session
codex-tmux

# Create or attach a named session, optionally in a project directory
codex-tmux NAME [DIR]

# Start a named session without attaching
codex-tmux start NAME [DIR]

# List only sessions owned by this manager
codex-tmux list

# Stop one session, or all owned sessions
codex-tmux stop NAME
codex-tmux stop-all

# Report the resolved configuration, tmux binary/version, launcher, prefix,
# managed-session count, and whether the current shell is inside tmux
codex-tmux doctor
```

`doctor` is a local configuration and tmux diagnostic. It does not authenticate with Codex, validate a Codex account, inspect transcripts, or diagnose remote service availability.

Pass Codex CLI arguments only after `--`:

```sh
codex-tmux research ~/src/project -- --no-alt-screen
codex-tmux start review ~/src/project -- --sandbox workspace-write
```

When a named session already exists, new directory and Codex arguments are ignored and the existing session is attached (or reported as already running for `start`). `stop-all` asks for confirmation; use `codex-tmux stop-all --yes` only for non-interactive use.

Run `codex-tmux help` for the built-in usage reference, including `list --json` and explicit `open` forms.

## Multiple Codex accounts

Use separate `CODEX_HOME` locations and install separate manager configurations when you need isolated Codex accounts. The installer accepts `--codex-home` and `--codex-bin`; its dedicated launcher pins the supplied `CODEX_HOME` for managed sessions whether or not the optional alias is enabled. The isolation is operational separation, not a substitute for separate operating-system users or filesystem permissions.

For each account, choose distinct `--bin-dir`, `--config-dir`, and, when sessions share a tmux server, `--session-prefix` values. This prevents launchers, configuration, and session names from colliding. Use distinct shell startup files if aliases are enabled, and keep only one active `codex` alias in each file.

## Included Codex skill

`install.sh` installs the `setup-codex-tmux-sessions` skill into the active `CODEX_HOME` by default. In Codex, ask to set up persistent named tmux sessions, then review the proposed installation before it runs. The skill is also available in this repository at `skills/setup-codex-tmux-sessions/` for inspection and manual installation.

## Uninstall

Run the bundled uninstaller directly:

```sh
python3 skills/setup-codex-tmux-sessions/scripts/uninstall.py \
  --dry-run
python3 skills/setup-codex-tmux-sessions/scripts/uninstall.py
```

Uninstall derives installed paths from the ownership manifest; optional path arguments are consistency checks and must match it. It removes the installer config, managed executables, copied skill, and shell block only when their stored digests and scoped ownership markers still match. It preserves active tmux sessions, Codex login state, and Codex transcripts by default. `--stop-sessions` is an explicit opt-in; run with `--dry-run` first to review all effects. If an explicitly requested session shutdown fails, uninstall aborts and keeps the manager available for recovery.

## Security and support

See [SECURITY.md](SECURITY.md) for vulnerability reporting and [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines.

## License

[MIT](LICENSE) © 2026 Tony Kim.
