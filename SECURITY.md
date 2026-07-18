# Security policy

## Supported versions

Security fixes are applied to the latest 0.1.x release.

## Reporting a vulnerability

Please do not open a public issue or publish a proof of concept for a suspected vulnerability. Instead, use GitHub's [private vulnerability reporting form](https://github.com/xogjs/codex-tmux-session-manager/security/advisories/new).

Include a clear description, affected version or commit, impact, relevant logs with secrets redacted, and any proposed mitigation. Do not send credentials, API keys, session transcripts, personal configuration files, or a working exploit to a public channel. You should receive an acknowledgement within seven days; follow-up and a disclosure timeline will be coordinated privately.

## Security boundaries

This project manages local tmux sessions and local shell configuration. Its scoped ownership markers, stored digests, path validation, and installer refusal checks help avoid overwriting unrelated local files or stopping unrelated tmux sessions. It refuses symlinked managed paths and unsafe writable path components, and creates the configuration directory with mode `0700` and its config file with mode `0600`. These measures are not authentication, authorization, or isolation controls against the same operating-system account or a privileged user. Treat local configuration, tmux access, `CODEX_HOME`, and Codex transcripts according to your system's security model.
