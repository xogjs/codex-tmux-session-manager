# Security policy

## Supported versions

Security fixes are applied to the latest 0.2.x release.

## Reporting a vulnerability

Please do not open a public issue or publish a proof of concept for a suspected vulnerability. Instead, use GitHub's [private vulnerability reporting form](https://github.com/xogjs/codex-tmux-session-manager/security/advisories/new).

Include a clear description, affected version or commit, impact, relevant logs with secrets redacted, and any proposed mitigation. Do not send credentials, API keys, session transcripts, personal configuration files, or a working exploit to a public channel. You should receive an acknowledgement within seven days; follow-up and a disclosure timeline will be coordinated privately.

## Security boundaries

This project manages local tmux sessions and local shell configuration. Its scoped ownership markers, path validation, launch-admission and registry locks, and runtime SHA-256 pins for Python, tmux, the actual native Codex runtime, and the launcher help avoid overwriting unrelated local files, racing an installation change, dependency drift, or stopping unrelated tmux sessions. It requires tmux 3.1c or later so the supported upstream range excludes CVE-2020-27347; `tmux -V` cannot authenticate an older vendor-backported build. It accepts a host-compatible native Mach-O/ELF Codex executable directly, or statically resolves only the recognized official `@openai/codex` npm wrapper to its expected optional-package native runtime or bundled fallback; arbitrary scripts and wrapper chains are refused rather than executed. It refuses symlinked managed paths and unsafe writable path components, and creates the configuration directory with mode `0700` and its config file with mode `0600`. Bootstrap, newly generated schema-v2 shim, internal launch-gate child, and uninstaller manager Python processes use `-I`, which excludes `PYTHONPATH` and a `sitecustomize` module supplied through it from those hops. The Python interpreter is in the trusted computing base before it can self-check; hashes are a cooperative TOCTOU reduction, not authentication, authorization, or isolation against the same operating-system account or a privileged user. Install under private, non-group-writable prefixes when group writers are not trusted, and use separate operating-system identities for a real adversarial boundary. Locks are cooperative and advisory; abrupt process termination can leave validated residue for a later cleanup. Treat local configuration, tmux access, `CODEX_HOME`, and Codex transcripts according to your system's security model.
