# v0.2.0 migration and rollback

This guide covers the portable manager's durable closed-session registry, live-only attach behavior, and official-picker reopen flow. It does not migrate Codex credentials, configuration, transcripts, installation identity, or foreign tmux sessions.

## Before an upgrade

1. Use a reviewed release checkout and confirm its commit against the published release metadata.
2. Run `python3 -I skills/setup-codex-tmux-sessions/scripts/install.py --help` from that checkout.
3. Run the exact installer command with `--dry-run`, including the existing non-default `--config-dir` when applicable. Do not use an update to move an installation to another scope, binary directory, shell file, or session prefix.
4. Keep the existing ownership manifest. It preserves the manager identity required to recognize already-owned live sessions.

The v0.2.0 runtime keeps installer `schema_version` 1 and `installer_schema_version` 2. The installer does not need a dependency, lockfile, or SBOM migration for this feature; the runtime remains Python-standard-library only. The existing manifest is an identity barrier: conflicting path or scope overrides must fail rather than transfer ownership.

This release requires Python 3.11+ and tmux 3.1c+; older upstream tmux versions are refused to exclude CVE-2020-27347 from the supported range. Its runtime SHA-256 pins cover the Python interpreter, tmux, the actual native Codex runtime, and launcher and fail closed on dependency drift. The installer accepts a host-compatible native Mach-O/ELF binary directly or resolves only the recognized official `@openai/codex` npm wrapper to its optional-package native binary or bundled fallback; arbitrary wrappers are refused and never run. Before upgrading Codex or npm, use a reviewed release checkout and run the installer for the same scope with `--dry-run`, then rerun it to resolve and re-pin the current native executable. Existing pre-v0.2 installs need this update before their launcher pins the native runtime. Newly generated schema-v2 shims and all downstream manager hops use Python `-I`, isolating them from `PYTHONPATH` and a `sitecustomize` module supplied through it; immutable legacy-v1 shim recognition retains its original byte shape. The Python interpreter is TCB before its own self-check; hashes reduce cooperative TOCTOU risk and do not isolate same-user or privileged writers. Use private, non-group-writable prefixes when group writers are not trusted.

Launch admission is a v0.2 runtime protocol. A still-running v0.1 manager does not participate in it. Before upgrading or uninstalling a v0.1 installation, stop issuing launch-capable manager commands, wait for every in-flight manager command to return, and disable any tmux hook that launches through the old manager for the duration of the change. The v0.2 installer operation lock cannot retroactively serialize an already loaded legacy runtime.

## Registry migration behavior

The runtime creates one manager-and-prefix-namespaced registry directory beside `config.json` only for a mutation that needs it. The directory must be owned by the invoking user with mode `0700`; its lock and record files must be regular owner-only files with mode `0600`. Record names are encoded rather than used as paths, and writes use a locked temporary file, `fsync`, and atomic replacement through an already validated directory descriptor.

Each record contains only a registry schema version, manager binding, logical name, canonical starting directory, and last observed activity time. It contains no tmux or Codex session ID, pane content or pane path, prompt, conversation, transcript, environment value, token, credential, or raw command line. Do not add those fields during migration.

Sessions created by v0.2.0 are recorded before `start` reports success. A private `.gate-<32hex>` allowlist entry holds a new pane until ownership markers, the per-session guard, and its durable record are committed. Gates use the one-byte `0` (preparing), `1` (committed), `2` (child acknowledged) protocol with owner-only regular files and a single link. The parent retains a shared gate lock after publishing `1`. Launch-capable runtime paths also hold a shared config-scope admission lock through gate acknowledgement; install and uninstall take that same lock exclusively, so an existing launch finishes first and a new launch fails fast once a change begins. Runtime stale-gate cleanup uses a nonblocking exclusive probe, preserves state `1` even when it is unlocked, removes only unlocked `0` or `2` residue, and rejects every other byte. After taking exclusive admission, uninstall performs a read-only gate preflight, releases the registry lock before optional session shutdown, and uses a fresh final registry snapshot. It aborts without mutation if any gate is locked before shutdown and removes any unlocked gate with valid state `0`, `1`, or `2`. This distinction avoids lock inversion and registry-lock recursion, prevents routine cleanup from beating a delayed consumer, and lets an explicitly authorized uninstall cancel an orphaned launch safely. Existing live sessions from an earlier release remain usable when their manager/schema markers and canonical start metadata validate. A v0.2 mutation can add the durable record and authoritative guard. `list`, `--status`, and `doctor` are deliberately read-only: they acquire `LOCK_SH` only for an existing registry and never create it, write a record, or add a guard. A session that ended before a durable record existed cannot be reconstructed.

Stop commands revalidate the exact tmux snapshot before writing their base records under a short registry lock, release it for the snapshot-conditional tmux kill, and finalize only unchanged records afterward. This lets synchronous tmux hooks run read-only manager commands without a registry-lock deadlock while preventing a stale stopper from replacing a newer same-name lifecycle record.

The record is not a transcript pointer. `reopen NAME` verifies the recorded directory and invokes the official picker with `codex -C DIR resume`, never `--last`. The official Codex CLI decides whether anything can resume. A successful tmux creation alone never means a conversation was restored.

## Behavior changes to consider

- `attach NAME` accepts only one logical name and only a live, finally revalidated manager-owned tmux session. It never creates or adopts.
- `reopen NAME` accepts only a durable `closed` record. A concurrent live or foreign same-name session wins the name and makes reopen fail safely.
- `open NAME [DIR]` retains create-or-attach compatibility. With no live session it starts an ordinary fresh Codex invocation, even if a closed record exists.
- Human output and `list --json-v1` order sessions as `attached`, `detached`, then `closed`, followed by most recent observed activity and a deterministic name tie-breaker. Legacy `list --json` is live-only.
- JSON session objects retain exactly `name`, `state`, and `path`; schema v1 adds `closed` to the state enum. A targeted closed result is `status: "recorded", state: "closed"`, never live `managed`.
- A same-named foreign or unverified tmux session hides a closed record in `list --json-v1` and produces opaque targeted status `occupied`.
- `--namespace --json-v1` returns only the v1 envelope for name construction. Reconcile a selected name with `--status NAME --json-v1`, not a stale inventory snapshot.
- Explicit `start NAME DIR` and `open NAME DIR` require `DIR` itself to be absolute and canonical; relative, `~`, symlink, and `/./` spellings are rejected. The interactive legacy shorthand is not an automation interface.
- The optional adapter requires caller approval of its workspace and argument profile before construction. Its start sequence is version -> namespace -> pre-status -> start -> post-status; same-path idempotence cannot verify prior argv, so names that require argv identity must digest approved arguments.

Update integrations to make the fresh-start versus resume choice explicit. Never infer restoration from an exit code, stderr, a new tmux session, or the presence of a registry record.

## Roll back the runtime

Use only a previously reviewed release and preview its installer against the same ownership scope. Do not delete or edit registry files to make an older runtime work. A pre-v0.2 runtime can continue to operate compatible live sessions but does not provide v0.2's closed-record contract, read-only inspection guarantee, or ownership guard. Returning to v0.2 with the same manager identity and prefix makes valid records visible again.

Rolling back does not authorize stopping sessions, changing the official Codex CLI, changing `CODEX_HOME`, or removing Codex data. If an older release cannot safely consume the current ownership manifest, stop the rollback and keep the current manager available rather than forcing files into an older shape.

## Uninstall and later recovery

The installer passes the manifest-bound registry scope to the uninstaller. The conservative uninstaller removes only verified installer-owned artifacts and the one validated private registry; it preserves live and foreign tmux sessions by default. `--stop-sessions` is a separate explicit request. Once the ownership manifest and launcher are removed, a fresh installation normally receives a new manager identity and will not adopt an old registry. That isolation is intentional.

If uninstall cannot validate the exact registry, it fails closed rather than removing it. Treat any such leftover registry as private local history. Remove one only after identifying the exact directory, confirming its owner and `0700` mode, confirming that no retained installation uses its manager scope, and reviewing the allowlisted records. Never use a broad recursive path, wildcard, home directory, or entire configuration root as a cleanup target.

For multiple installation scopes, keep distinct config directories, launcher directories, Codex homes, and tmux prefixes. Do not copy a registry between scopes or alter its manager binding to make another launcher accept it.
