# Releasing

Releases are published only from a reviewed commit whose pull-request checks are all
green. Do not install from, publish, or move a release tag while validation is still
running.

## Candidate gate

1. Freeze the candidate commit and confirm the worktree is clean.
2. Confirm `VERSION`, plugin metadata, documentation examples, and `CHANGELOG.md`
   all name the intended version.
3. Run the complete local quality, security, coverage, Python 3.11/3.14, macOS/Linux,
   and minimum-tmux checks documented in `CONTRIBUTING.md`.
4. Push the candidate branch, wait for every required pull-request check to pass, and
   obtain explicit approval to merge and release.
5. Merge without changing candidate files. Verify the merge commit and rerun the
   required tag workflow against that exact commit.

## Immutable publication gate

1. Create one annotated `vX.Y.Z` tag on the verified release commit and push only
   that tag.
2. Create a draft GitHub Release for the tag. Attach the committed
   `sbom/dev-dependencies.cdx.json`, clearly labeled as a development/test lock
   inventory rather than a runtime BOM, and include the release commit ID in the
   notes.
3. Review the draft asset digests and generated source archives, then publish it with
   the repository's Immutable Releases setting enabled.
4. Require the following command to succeed before advertising the release or using
   its tag in the Codex marketplace:

   ```sh
   gh release verify vX.Y.Z -R xogjs/codex-tmux-session-manager
   ```

5. Clone the immutable tag into a fresh directory, compare `git rev-parse HEAD` with
   the published commit, run `./install.sh --dry-run`, and perform the documented
   isolated third-party integration smoke test.

If immutable verification fails, do not move or reuse the tag. Diagnose the failed
publication and issue a new patch version after review.
