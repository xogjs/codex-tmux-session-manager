# codex-tmux

Persistent, named [Codex CLI](https://openai.com/codex/) sessions backed by tmux. `codex-tmux` lets you leave a Codex session running, detach, and return to it by name.

This is an independent community tool, not an OpenAI product or endorsement. It does not collect Codex credentials; the installed launcher invokes your existing local Codex CLI.

The default installation leaves the official `codex` command unchanged.

## Requirements

- macOS or Linux on x86_64 or arm64
- Python 3.11 or later
- [tmux](https://github.com/tmux/tmux/wiki) 3.1c or later
- A native Codex CLI runtime available as `codex` with `-C`/`--cd` support. The installer also recognizes only the official `@openai/codex` npm `bin/codex.js` wrapper and statically resolves its optional-package native runtime or bundled fallback; arbitrary scripts and wrappers are refused.

## Install

Clone a reviewed immutable release selected by tag and run the installer. No `curl | sh` is required or recommended. A tag selects the intended release; after cloning, compare its resolved commit ID with that release's published metadata before installing.

```sh
git clone --branch v0.2.0 --depth 1 https://github.com/xogjs/codex-tmux-session-manager.git
cd codex-tmux-session-manager
git rev-parse HEAD
gh release verify v0.2.0 -R xogjs/codex-tmux-session-manager  # optional, requires GitHub CLI
./install.sh --dry-run
./install.sh
```

The GitHub release should be marked `Immutable`; the optional `gh release verify` command verifies its release attestation. Without GitHub CLI, compare `git rev-parse HEAD` with the commit shown by the release before running code.

To update, replace every `vNEXT` below with one reviewed immutable release tag, clone it into a fresh directory, and verify it before running its installer:

```sh
git clone --branch vNEXT --depth 1 \
  https://github.com/xogjs/codex-tmux-session-manager.git \
  codex-tmux-session-manager-vNEXT
cd codex-tmux-session-manager-vNEXT
git rev-parse HEAD
gh release verify vNEXT -R xogjs/codex-tmux-session-manager
./install.sh --dry-run
./install.sh
```

An existing ownership manifest keeps the installation identity and managed paths fixed; do not use an update to transfer it to another scope. For an installation with a non-default configuration directory, pass its existing `--config-dir` to both installer commands.

### Codex plugin

The repository is also a skill-only Codex plugin. Add its marketplace at the immutable release tag, then install the plugin:

```sh
codex plugin marketplace add xogjs/codex-tmux-session-manager --ref v0.2.0
codex plugin add \
  codex-tmux-session-manager@codex-tmux-session-manager
```

Start a new Codex thread after installation. The plugin makes the `setup-codex-tmux-sessions` skill available; it does not silently install executables, change shell files, start sessions, or authenticate Codex. Ask Codex to use `$setup-codex-tmux-sessions`, inspect the proposed paths, and run the dry run before authorizing the local runtime installation.

The marketplace is pinned, so updating to another immutable release is explicit. Replace `vNEXT` only with a reviewed release tag:

```sh
codex plugin marketplace remove codex-tmux-session-manager
codex plugin marketplace add xogjs/codex-tmux-session-manager --ref vNEXT
codex plugin add \
  codex-tmux-session-manager@codex-tmux-session-manager
```

Removing and re-adding the marketplace changes local Codex plugin state; review the target release before running these commands. Workspace installation or sharing can also be subject to the workspace's plugin policy.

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

After the first successful installation, the ownership manifest in `config.json` is authoritative. Updates reuse its manager identity, binary directory, shell startup file, `CODEX_HOME`, and scope; conflicting overrides are rejected, including with `--force`. Use a separate configuration directory for another scope. Install and uninstall operations roll back completed writes after an ordinary in-process failure, while an interrupted or tampered installation fails closed and may require manual recovery from the reported files.

### Optional `codex` alias

If you deliberately want `codex` to open managed tmux sessions, opt in:

```sh
./install.sh --alias-codex
```

This adds a managed shell alias named `codex` and provides `codex-cli` as the launcher for the resolved native Codex runtime. If your shell startup file already defines `codex`, the installer refuses to alter it unless you pass `--force-alias`.

The optional alias writes POSIX-compatible startup syntax intended for Bash or Zsh. With Fish or another non-POSIX shell, leave the alias disabled and invoke `codex-tmux` directly.

Keep exactly one active optional `codex` alias in each shell startup file. For multiple installation scopes, use distinct startup files or leave the alias disabled and invoke the intended `codex-tmux` launcher directly.

## Use

```sh
# Create or attach the default session
codex-tmux

# Create or attach a named session, optionally in a project directory
codex-tmux NAME [DIR]

# Start a named session without attaching
codex-tmux start NAME [DIR]

# Attach only to an existing live manager-owned session
codex-tmux attach NAME

# Reopen a closed record with the official Codex resume flow
codex-tmux reopen NAME

# List only sessions owned by this manager
codex-tmux list

# Preferred machine-readable inspection
codex-tmux --namespace --json-v1
codex-tmux list --json-v1
codex-tmux --status NAME --json-v1

# Stop one session, or all owned sessions
codex-tmux stop NAME
codex-tmux stop-all

# Report the resolved configuration, tmux binary/version, launcher, prefix,
# live/closed counts, registry permissions, and whether the shell is inside tmux
codex-tmux doctor
```

Pass logical session names to explicit commands. `open`/`new`/`attach`/`reopen`, `start`, `--status`, and `stop`/`kill`/`rm` reject a name equal to the configured session prefix or beginning with `<prefix>-`; do not pass the physical tmux name. Only the legacy shorthand `codex-tmux NAME [DIR]` still normalizes a physical-prefix alias for backward compatibility, and new automation should not rely on it.

`doctor` is a human-facing local configuration and tmux diagnostic. It preflights pinned paths and reports dependency drift, but does not inspect transcripts or diagnose remote service availability. The Codex CLI's `-C` and `resume` support is assumed, not executed or probed, to avoid side effects.

Pass Codex CLI arguments only after `--`:

```sh
codex-tmux research /path/to/project -- --no-alt-screen
codex-tmux start review /path/to/project -- --sandbox workspace-write
```

When a named live session already exists, new directory and Codex arguments are ignored and the existing session is attached (or reported as already running for `start`). `attach` never creates, adopts, or re-tags a session: it accepts exactly one logical name and reconnects only after the manager marker and server/session identity are revalidated immediately before the tmux client action. A foreign same-name session is left untouched.

When Codex exits, its tmux session disappears, or the manager explicitly stops it, the private durable registry retains only the logical name, canonical starting directory, and last observed activity time. Human output and `list --json-v1` show `attached`, then `detached`, then `closed`, with most recently active entries first inside each state. A targeted closed result is `status: "recorded", state: "closed"`. JSON session objects keep the exact `name`, `state`, and `path` key allowlist; `closed` is the added state value. Legacy `list --json` is live-only and never emits closed records.

Use `reopen NAME` only for a `closed` record. It starts the official Codex picker in the recorded canonical directory as `codex -C DIR resume`, then attaches to the newly manager-owned tmux session. It never uses `--last`. The official CLI decides what, if anything, to resume, so creating a tmux session is never a restoration guarantee. The manager deliberately stores no Codex session ID, prompt, transcript, pane content, environment value, credential, or raw command line. `open` on a name with no live session starts a fresh ordinary Codex invocation; it is not an alias for `reopen`.

The registry is namespaced by manager identity and session prefix under the installation's configuration directory. Its directory is mode `0700`; its lock and JSON records are owner-only mode `0600`. Writes are locked, atomic, and guarded; launch gates prevent a new pane from running before ownership and its durable record are committed. Record operations reject symlinks, unsafe owners or modes, traversal, malformed schemas, and configuration-identity changes. `list`, `--status`, and `doctor` are read-only: they take `LOCK_SH` on an existing registry and never create it, alter records, add ownership guards, inspect pane content, or change foreign tmux sessions. A same-named foreign session hides any closed record. `stop-all` asks for confirmation; use `codex-tmux stop-all --yes` only for non-interactive use.

Run `codex-tmux help` for the built-in usage reference, including machine-readable inspection and explicit `open` forms. New integrations should obtain the naming scope from `--namespace --json-v1`, use `--status NAME --json-v1` for one-name reconciliation, and use `list --json-v1` only for inventory. The original `list --json` bare array remains available for existing callers.

## Multiple installation scopes

The installer accepts `--codex-home` and `--codex-bin`; its dedicated launcher pins the supplied `CODEX_HOME`, resolved native Codex executable, configuration, and scope for managed sessions whether or not the optional alias is enabled. It accepts a host-compatible native Mach-O/ELF executable directly, or only the official `@openai/codex` npm `bin/codex.js` wrapper with its expected optional-package native runtime or bundled fallback. It never launches an arbitrary shebang or JavaScript wrapper chain. A Codex process running under Rosetta must use a runtime compatible with that process architecture; the installer does not translate binaries. Use distinct `--bin-dir`, `--config-dir`, and, when sessions share a tmux server, `--session-prefix` values. Invoke the intended exact `<bin-dir>/codex-tmux` path; changing `CODEX_HOME` immediately before a generic PATH lookup does not override the pinned launcher.

### Dependency upgrades

The installer records SHA-256 pins for the running Python interpreter, tmux, the actual native Codex runtime, and the launcher; the runtime verifies them before manager work and detects drift. A Homebrew, pyenv, npm, Python, tmux, Codex, or launcher upgrade can legitimately change a pin. If `doctor` reports drift, a missing executable, or an invalid pinned Codex home, use a fresh reviewed release checkout and rerun the same configuration scope with `--dry-run` first to resolve and re-pin the current native runtime. Existing pre-v0.2 installs need an update before receiving this native-runtime pinning behavior.

The Python interpreter is part of the trusted computing base before its self-check can run. The bootstrap installer, generated manager shim, tmux launch-gate child, and uninstaller manager subprocess invoke Python with `-I`, so `PYTHONPATH` and a `sitecustomize` module supplied through it cannot affect those production hops. These hashes reduce cooperative TOCTOU and PATH-substitution risk; they are not a security boundary against the same operating-system user or a privileged user. Use private, non-group-writable installation prefixes when group writers are not trusted.

### Upgrade, migration, and rollback

The v0.2.0 runtime keeps the installer configuration schema. It creates its namespaced registry only for mutations and records every new session before reporting success. Inspection commands never create or update the registry. Existing live earlier sessions remain usable when their ownership markers validate; a later mutation may add the v0.2 ownership guard and durable record. A session that ended before a durable record was created cannot be reconstructed.

Review [MIGRATION.md](MIGRATION.md) before upgrading or rolling back. A rollback runtime cannot use v0.2 closed records or the ownership guard, but it must not reinterpret registry data as Codex transcripts. The installer hands the manifest-bound registry scope to the uninstaller. The uninstaller validates and removes that exact private registry with its managed artifacts, while preserving live and foreign tmux sessions unless `--stop-sessions` is explicitly requested. It never removes Codex credentials or transcripts.

## Included Codex skill

`install.sh` installs the `setup-codex-tmux-sessions` skill into the active `CODEX_HOME` by default. In Codex, ask to set up persistent named tmux sessions, then review the proposed installation before it runs. The skill is also available in this repository at `skills/setup-codex-tmux-sessions/` for inspection and manual installation.

Authors invoking `codex-tmux` from another trusted skill should follow the versioned [third-party integration contract](INTEGRATION.md). It defines executable and scope selection, argv handling, exit codes, the preferred `--json-v1` envelope and status states, the legacy live-only `list --json` array, same-name idempotency, timeouts, privacy, and stop authorization.

In particular, an integrator must pin an absolute canonical regular executable launcher, approve the workspace and argument profile before constructing an adapter, restrict canonical existing project directories to reviewed workspace roots or exact user approval, use explicit commands with logical names, coordinate those names with other callers sharing that launcher, and use a fixed allowlist for Codex arguments. Explicit `start` and `open` require `DIR` itself to be absolute and canonical: reject relative, `~`, symlink, and `/./` spellings. The legacy shorthand is not an automation interface. An opaque `occupied` status may be foreign or an incomplete/unverified creation; automated callers must not adopt, kill, or retry it. Sharing a launcher is not a security boundary because trusted callers can list and stop names in the same manager namespace.

The optional `integration_adapter.py` is a stdlib **local start** reference, not a read-only adapter: `LocalStartAdapter.start` may create a detached session. It requires a non-empty caller-owned policy of canonical raw-string workspace roots and/or exact project directories, rejects filesystem root and the canonical current-user home, then rejects paths outside that policy before it can invoke the launcher. Use a narrow root such as `/work/acme`, not `/` or a whole home directory. Use the documented no-clobber procedure to exclusive-create the bundled `references/integration_adapter.py` and bundled `LICENSE` beside the caller's directly run Python script, then import that adjacent copy; do not import an ambient module or the installed manager skill's `references/` directory. Review and explicitly approve removal before any replacement; the procedure never updates existing files. For a new start it performs exactly version -> namespace -> pre-status -> start -> post-status. A same-path idempotence result cannot verify the prior argv, so use a logical-name digest that covers the approved argument profile when argv identity matters. See [INTEGRATION.md](INTEGRATION.md) for the exact vendoring command and API.

## Uninstall

Run the bundled uninstaller directly:

```sh
python3 -I skills/setup-codex-tmux-sessions/scripts/uninstall.py \
  --dry-run
python3 -I skills/setup-codex-tmux-sessions/scripts/uninstall.py
```

Uninstall derives installed paths and the registry scope from the ownership manifest; optional path arguments are consistency checks and must match it. It removes the installer config, managed executables, copied skill, shell block, and the one validated private registry only when their stored digests and scoped ownership markers still match. It preserves active and foreign tmux sessions, Codex credentials, and Codex transcripts by default. `--stop-sessions` is an explicit opt-in; run with `--dry-run` first to review all effects. If an explicitly requested session shutdown fails, uninstall aborts and keeps the manager available for recovery.

## Security and support

See [SECURITY.md](SECURITY.md) for vulnerability reporting and [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines.

## License

[MIT](LICENSE) © 2026 Tony Kim.
