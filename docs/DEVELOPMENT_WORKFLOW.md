# Development and publication

## Development steps

1. **Define the outcome.** Use the current implementation, configuration defaults
   and tests as the baseline. Identify the affected contract and the observable
   result that will satisfy it. [Find the contract](README.md#choose-by-task).
2. **Make and check the change.** Run focused checks while developing. Choose
   the applicable route below.
3. **Accept the result.** Record which checks passed and which source or package
   they cover. Include any required [physical checks](../tests/README.md#physical).
   Follow the [publication rules](#commit-and-publish) for Git operations and the
   [deployment procedure](DEPLOYMENT.md) for an authorized installation.

| Task | Verification route | Completion |
|---|---|---|
| Ordinary text edit | [Review the change and its links](TESTING.md#documentation-only-review). If a requirement or test method changes, [select checks for the affected properties](../tests/README.md#test-selection). | The text matches its source, links resolve and any affected checks pass. |
| Isolated component change | Run `scripts/test-local.ps1 -Component <name>` and select any additional checks for the changed property from the [test index](../tests/README.md#find-a-check). | The selected checks pass on the final inputs. |
| Shared protocol change or uncertain impact | Run `scripts/test-local.ps1 -All`, then any required [elapsed-time checks](TESTING.md#rules-for-writing-tests). | The full local battery and applicable measurements pass. |
| Release to the existing stand | Start with the [automated stand update](DEPLOYMENT.md#automated-update-of-the-existing-stand). It runs the full local battery as part of the release. | The verified package is installed, stand acceptance passes and [version acceptance is closed](TESTING.md#close-version-acceptance). |

Freeze the selection and source identity before running checks. Include Infrastructure
when shared test tooling changes. If the baseline cannot establish affected scope,
run the full local battery. Record selected commands, source identity and results
in the run directory. Recheck affected properties when inputs change.
For every selected delivery run, include the
[delivery interface controls](../tests/TESTING.md#delivery-interface-controls)
and all other checks in its frozen selection. A hosting package change also
requires the [installer lifecycle on the exact candidate](DEPLOYMENT.md#build-the-delivery-package).

## Prepare a checkout

Install the pinned [test prerequisites](../tests/TESTING.md#prerequisites).
Copy the environment example to ignored `private/secrets/server.env`. For a distributed APK,
configure the existing signing identity as described in [ANDROID_BUILD.md](ANDROID_BUILD.md).
Run `pwsh scripts/setup-publication.ps1` to configure publication hooks.

The setup script discovers a checkout's single root commit and pins it in local
`zenptt.publicRoot`. It uses the configured publication remote or origin's exact
push URL. Use `-PublicRemote <exact-push-url>` for another destination, including
a fork or SSH URL. No operator account or repository root is compiled into the
scripts. Review the selected root and destination before your first push.

Initialize a new checkout with `git init --initial-branch=main` and run setup
before its initial commit to enable staged-content and message checks. The local
test runner supports an unborn HEAD and freezes the exact working source with
its content hash. After the applicable checks pass, stage the reviewed files
for an authorized initial commit. After that reviewed
commit, run setup again to pin the root and destination. Pushes fail until both
are configured. Do not import another repository's history into a snapshot that
is intended to have an independent root.

On Unix, preserve executable mode for `.githooks/*`, `android/gradlew` and the
Linux shell scripts. They use LF line endings. When importing this source into
a fresh Git index on Windows, after authorized staging mark the shell entry
points executable with `git update-index --chmod=+x -- .githooks/pre-commit
.githooks/commit-msg .githooks/pre-push android/gradlew` and the tracked
`*.sh` launchers. Review `git ls-files --stage` before the initial commit.

## Change and verify

Inspect the current Git status and affected implementation before editing. Run
the smallest applicable regressions while developing, then the required release
checks on the final candidate. Commands and coverage are in
[test battery index](../tests/README.md) and [RELIABILITY_MATRIX.md](../tests/RELIABILITY_MATRIX.md).

Apply the [KISS decision rule](../AGENTS.md#1-kiss-and-decision-making) before
adding code or process. Use existing owners and record only significant tradeoffs.

## Commit and publish

Complete the applicable [local verification](#development-steps) and
compare the staged changes with the tested inputs. Use the
[documentation-only review](TESTING.md#documentation-only-review) for edits
whose affected properties can be checked by review.

The pre-commit hook scans the complete index; commit-msg validates and scans the
message. Run `pwsh scripts/check-publication.ps1 -Mode worktree` to inspect current
source without staging, or `-Mode staged` to inspect the index. Neither commits
nor publishes anything.

Push only after a separate explicit user command. Verify the authenticated
account, destination, outgoing commits and acceptance evidence. Compare with
the destination's latest release and confirm any visible version change,
including Android `versionName`. Allocate Android `versionCode` values under the
[standing project authorization](../AGENTS.md#8-project-invariants-and-delivery).
Explicit decisions already made for those commits remain valid. Tags and
Releases need their own authorization.

The pre-push hook checks the actual outgoing refs against the pinned root and
exact destination. It scans all reachable history and annotated tag metadata,
including secrets or private files deleted in later commits. Review outgoing
changes and never bypass hooks.

Source release tags use `vX.Y.Z`. Increment the patch number for fixes and the
minor number for features. Describe compatibility changes in release notes. Android's monotonically allocated
`versionCode` is independent of that visible version. Protocol v5 and the release
metadata format have their own compatibility contracts.

## Check the publication controls

Run the [publication and interface controls](../tests/README.md#delivery) to verify the hooks in disposable repositories.
