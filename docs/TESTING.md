# Verification policy

Status: current

Purpose: define the software acceptance boundary and the review required for changed inputs.

Audience: developers, testers and release owners.

Authority: this document owns test design, failure diagnosis, documentation review and artifact retirement.

Code anchors: [test battery index](../tests/README.md).

Update when: the acceptance boundary or review method changes.

For executable commands, case selection, coverage and manual procedures, start with the
[test battery index](../tests/README.md).

<a id="local-verification-boundary"></a>

## Rules for writing tests

1. **Cover every property that can be decided without measuring time in a test
   that takes no time measurements.** Use events for order, payloads for content
   and supplied clock values for deadline logic. Split a mixed scenario so that
   only the verdict that requires actual elapsed time depends on its measurement.
2. **Run elapsed-time tests as a separate final stage.** Run the selected
   non-measuring checks locally first. Start the measurement stage only after all
   other selected checks pass. Use a dedicated Docker Compose project for this
   stage in either location. The user chooses local execution or an external
   stand reached over SSH. Use pinned environments and isolated dependencies.
3. **Derive every product verdict from normative project documentation.** Cite
   the governing clause for each threshold, tolerance, boundary and condition of
   application. Show the calculation for a derived value. Test documentation
   describes the method. If a required value has no normative basis, agree and
   document it with the requirement owner before using it to decide pass or fail.
4. **Test one product client at a time.** Exercise it directly with tests or
   through the server with an independent meter. Use controlled participants
   when contention or isolation requires additional roles. Never use another
   product client as the counterpart or reference.
5. **State what the test proves.** Identify the requirement or invariant, the
   conditions the fixture controls, the action the component performs and the
   observable result that determines success or failure.
6. **Observe the property at its owner or output.** Exercise the real component
   at the boundary under test and establish the expected result independently of
   its implementation. A server receipt proves server acceptance. A claim about
   complete decoded audio requires observing PCM through the final samples.
7. **Make execution reproducible and bounded.** Establish asynchronous order
   with explicit events or controlled scheduler steps. Use finite watchdogs to
   detect hangs. Release resources and restore modified state on every exit.
8. **Identify a violation the check will detect.** Review a concrete adverse
   case for each changed invariant. Before relying on a meter, exercise the
   measurement path with known correct and deliberately faulty inputs.
9. **Qualify quantitative measurements.** Choose the method and required
   precision in advance. Use repeated controls to estimate within-run and
   between-run spread and instrument uncertainty. Proceed when the method can
   distinguish the effect at issue. Report sample size and uncertainty.
10. **Preserve coverage by property.** Each scenario must contribute a distinct
    condition or observation. When merging or removing checks, identify where
    each assertion and its conditions survive, or establish that the underlying
    requirement was retired.
11. **Bind a result to its inputs and method.** Select affected checks before
    execution. Reuse a result only when all relevant inputs and the method
    match. Preserve the original failure and diagnose its cause before changing
    an expectation.

The [test index](../tests/README.md#test-selection) maps checks to suites.
[Test design and failure diagnosis](#test-design-and-failure-diagnosis) gives
the detailed procedures. Physical device observations require separate authorization.

## Conversation quality measurements

Separate conversation quality measurements are recommended for evaluating the
five [conversation requirements](PRODUCT.md#conversation-quality). When these
measurements are commissioned, use the requirements as the basis for product
verdicts. Keep findings per client, route and applicable profile. Use the actual
acoustic endpoints for an audibility verdict.

| Requirement | Observation |
|---|---|
| Access to speech | Timestamp PTT and present known first words at controlled offsets. Use blinded word recognition at the receiving end. Estimate the needed offset for the specified recognition rate separately for first use after idle and a reply after the previous turn. |
| Speech delay | Time-align identifiable source and receiving acoustic events on a calibrated time basis. Measure the one-way intervals and record unmatched events for the phrase accuracy result. |
| Phrase accuracy | Score each first presentation against the reference transcript. Count complete loss as a failed presentation. Use the number of eligible presentations attempted as the denominator. |
| Speech continuity | Compare the received sound with the source, align corresponding speech, and sum only added audible breaks per utterance. Include an interrupted or missing passage when assessing its breaks. |
| Listening quality | Present the received sound under a repeatable listening setup. Collect listening-only Absolute Category Ratings and report their arithmetic mean. See [ITU-T P.800, Annex B](https://www.itu.int/rec/t-rec-p.800-199608-i/en). |

Preserve trial order and the selected network trace. For the two acoustic
profiles, record speech and background levels and wind at the microphone.
Before a measured comparison, qualify the observer on the actual route using
repeatable controls. Report the sample size, within-run and between-run spread,
and measurement uncertainty under [test design](#test-design-and-failure-diagnosis).

Current protocol and PCM checks cover parts of the delivery chain. Full
conversation-quality verdicts require the applicable independent acoustic or
listening observations.

## Test design and failure diagnosis

Apply [KISS](../AGENTS.md#1-kiss-and-decision-making) to the verification design.
Bind observations to the same verified source and artifact inputs.

For repeated timing runs, record the quantity being estimated, the independent
unit (pair or run), the reference configuration and the intended coverage before
using a statistical range to make decisions. Estimate within-run spread from
matched trials and between-run spread from independent comparable jobs. Preserve
pair order, warm-up and time blocks. Report sample counts, exclusions, the
estimator, clock uncertainty and sampling uncertainty separately. Use a prediction
or tolerance interval appropriate to the intended claim and check its assumptions.
If the baseline cannot support the requested coverage, report the observed spread
and the missing evidence. Keep the contractual product limit and every original
gate verdict. Select any future change to the decision rule before collecting
the data used to validate it.

Before changing an expectation, locate the failing layer: product behavior,
fixture assumptions, execution environment, observation or result collection.
Use the original failure and the relevant contract to explain the difference.
An infrastructure failure does not prove a product defect; a raw test pass does
not establish acceptance when required independent evidence is incomplete.

For a voice delay, compare saved slow and matched fast transmissions frame by
frame. Compare send intervals and host arrival intervals on their respective
clocks. A pause between send calls points upstream of that boundary. Regular
sends followed by a burst at the host narrow the search to the intervening
path. To split that path, choose a boundary where the same frame can be
identified on both sides. Carry clock-mapping uncertainty into cross-clock
intervals and treat missing bytes in a truncated capture as inconclusive.

To test interference from diagnostic HTTP traffic, keep the request, voice
cadence and route fixed. Move the upload from overlapping the first voice
frame to after its passage and verify the actual overlap in the capture.
Vary trial order across matched pairs and repeat when the delay is rare.
Use this short experiment for localization and the applicable acceptance
checks to verify the correction under normal operating conditions.

For each changed-property test, state the observable property it proves and what
its fixture controls. A test that manually releases a blocked close proves neither
bounded retirement nor shutdown. Exercise the pinned implementation at that
boundary with controlled callbacks; a watchdog detects a hang but does not prove
a latency target. Check actual invocation time, including synchronous callbacks
between classification and invocation, rather than assuming only awaits matter.

Qualify transport/capture adapters locally before an expensive runtime job:
iteration, acknowledgement barriers, close/resume semantics and output closure
must match the public interfaces actually used. Before declaring a stage complete,
review a concrete adverse case for each changed invariant. For evidence readers,
include newly constructed control inputs that remain structurally valid, with
valid control hashes where required, but violate semantics: duplicates, reset/replay order, inactive
registration and the wrong returned cursor. Never modify accepted originals.
Integrity checks and semantic checks establish different properties.

Simplify by property, not by test count. Map every removed scenario/assertion to
its exact surviving node and conditions; preserve independent network, PCM audio,
time and data-ownership checks. Retire an assertion only when its subject is
proven obsolete. Review the final diff against the pre-change source snapshot.
Do not keep parameterized executions whose parameter changes neither the inputs
nor the scenario. Load the real module through the existing loader instead of
reconstructing functions/globals with AST extraction. Restore method patches,
environment, signals and exit hooks after tests that install observers.

In asynchronous tests, establish ordering with explicit events or controlled
scheduler steps, not elapsed sleeps or a guessed number of loop turns. A loop
turn may yield control but does not prove that a particular operation completed.
Finalize created tasks in finally. Memory assertions must account for every live
owner, including fake-client histories, queued inputs and shared output chunks;
check both retained ownership and actual release/consumption.

Qualify the checker with literal positive and deliberately corrupted inputs
before relying on an expensive scenario. An audio reference must distinguish
reordering, truncation, silence and wrong content at the unchanged thresholds.
Derive finite observer capacity from the full workload: payload, metadata,
controls, heartbeat, duplicated observation points and close/finalizer bursts.
Overflow or failed write/flush/closure invalidates the dependent evidence. Fix
uninformative event traffic at its owner; never discard required observations to
make a capture appear complete. See [Headless trace verification](../tests/HEADLESS_DEBUG_CONTRACT.md) for the observer bounds and negative controls.

Reuse the maintained command with its interpreter, working directory, PYTHONPATH,
settings and workspace temporary paths. For Python inspection scripts on Windows,
use explicit UTF-8 file I/O and `-X utf8` for console output. Use `rg -g` for file
patterns rather than passing an unexpanded shell wildcard as a path. Discovery
source digests use the validator's LF normalization; runtime/archive and original
evidence hashes bind exact bytes. Do not interchange those identity domains.

Select affected checks from changed behavior and dependency identities before
execution. Reuse unchanged accepted artifacts and results by their full relevant
input/method identity. When splitting a suite, require every applicable original
and check the union against the intended inventory.

### Documentation-only review

For text-only changes, review the task delta, links, document ownership and status
pointers; verify unchanged executable sources and relevant artifact identities.
Apply the following scope before choosing checks:

| Scope | Required verification |
|---|---|
| Ordinary text-only edit outside frozen method/execution inputs | Document/link/identity review; no functional gate solely for the text delta. |
| Documentation follow-up to accepted work | The same review, with the separate delta and applicable original acceptance retained. Never extend that acceptance to a different source snapshot. |
| A new selected delivery run, including a documentation-only selection | The [delivery interface controls](../tests/TESTING.md#delivery-interface-controls) required by the [selection procedure](DEVELOPMENT_WORKFLOW.md#development-steps), plus every other check in the frozen selection. The text-only review does not waive pipeline prerequisites. |

A document bound into a method/configuration/procedure manifest is an execution
input: follow [dependent-check rules](#artifact-retirement-and-dependent-checks)
before reuse. Protocol or verification-contract changes require affected checks;
a Markdown extension alone does not make a change text-only. Commit binding and
publication hooks remain governed by [DEVELOPMENT_WORKFLOW.md](DEVELOPMENT_WORKFLOW.md#commit-and-publish).

### Artifact retirement and dependent checks

Give each new automated run a fresh run ID and output directory. Record the
date, build or source identity, executed checks, verdict and cleanup status in
its final result. Preserve the first test failure and available diagnostics,
with collection and cleanup errors recorded independently. Collect service
diagnostics before stopping the test stack.

Release Docker resources and temporary audio modules at the end of the run.
Use ownership recorded before startup and verify absence after removal. Keep
original evidence until the final reader has validated it. A parent requesting
full child evidence also owns its retention. After successful standalone
validation, keep the result and remove working files. The version closure
procedure below owns evidence still needed by release acceptance.

Release acceptance records that the installed delivery passed its checks.
Cleanup is complete once retirement is verified for each registered attempt
and resource, or its retention has a reason and a named consumer.
Report a pending cleanup independently of the product verdict.

Keep one-off scripts, PID notes, logs and other scratch files under the attempt
directory. A retry belongs to the same release and gets its own attempt ID.
For a custom step, reserve that directory with `release-to-stand.py
--register-only --release-id <first-attempt-id>` before creating resources.
Write a terminal `result.json` with the status, original failure, log path and
cleanup outcome. Finish all writers before preparing the closure manifest.

Run direct checks for an open release with
`test-run.py command --attempt <attempt-id> <kind> <arguments>`.
The runner reserves a directory named for that attempt before running the
command. Put temporary downloads, codec copies and other custom output under
the registered attempt directory, or under `ZENPTT_TEST_RUN_DIRECTORY` when
using the direct runner. When a tool must write elsewhere in the checkout,
record each disposable path before use in `external-scratch.json` in the
registered attempt directory. The file maps exact checkout-relative paths
to the names of their owners. Retire that output through its owner. Closure
keeps cleanup pending while any of those paths exists. For another finished local run
under `acceptance/artifacts/`, review its exact directory as a separate
`runs` entry. A failed direct check reports cleanup as `pending` while its
original log and temporary output await review.

Reserve Docker resources with `test-run.py prepare` for Compose or
`prepare-named` for standalone jobs. Give each disposable build a unique
job tag. Immediately after building, run `test-run.py bind-images <path>` on
its `docker-ownership.json` to bind the tags to image IDs. Clean up after the
last consumer with `test-run.py cleanup <path>`. When the public ECHO observer
needs a local image, keep its ownership record under the registered attempt
until ECHO finishes. Include the attempt ID in its Compose project or named
job and use that job as the prefix for its temporary tags. Delivery closure also checks outstanding ownership
records in its reviewed runs against the daemon and releases those resources.

**BuildKit cache ownership.** Image-tag cleanup and build-cache cleanup are
separate checks in the same ownership record. For a one-off build with
registry or scratch inputs, reserve a private worker before the first build:

```powershell
$builder = & $python scripts/test-run.py private-builder $ownership --protect zenptt-web-build:latest
docker buildx build --builder $builder --load --metadata-file "$attempt/build.json" --tag $jobTag $context
```

Use the returned builder for every build in the attempt, including
`docker compose build --builder $builder`. Run Compose services with
`up --no-build` after that build. The last consumer invokes the existing
cleanup command. It verifies the builder's driver, unique node and endpoint,
then verifies absence of its registration, worker container and state volume.
Pass `--protect` for pre-existing image tags whose ID and ordered filesystem
layers must survive retirement.

For a build that requires a daemon-local base image, or the qualified native
Windows release path, use the shared worker. The release runner opens its
observation before the battery and seals it after the local checks. A custom
build outside that interval (including an ECHO observer) needs its own
ownership record. Use `shared-builder $ownership` before building and
`seal-cache $ownership --protect <output-to-keep>` after the last build.
Use these as subcommands of `scripts/test-run.py`.

The sealed record contains the builder, worker IDs, observed build refs and
new cache IDs. Newly observed IDs start unresolved: concurrent builds can
create entries in the same interval. Review them before preparing the
closure manifest. For each ID use
`decide-cache $ownership <id> remove "<ownership evidence>" --build-ref <ref>`,
`retain "<named cache consumer>"` or `foreign "<attribution evidence>"`.
For an evicted history entry, pass the build's original metadata JSON under
the ownership directory to `decide-cache --metadata-file <path>`. Match build steps or layer identities
and check other consumers. An image sharing a layer alone does not establish
a need for the cache record. Unresolved IDs block completion. Retirement
checks the graph and leases and prunes verified leaf IDs individually. It
checks their absence and the protected image identities again. The compact
receipt includes the reviewed decisions. Older ownership records cover their
original Docker resources only.

When a native release seals `zenptt-web-build:latest` as a protected output,
it first records the attempt's `<job>-web-protection:latest` name, then pins
the exact Docker image ID there. The pin preserves the original through
later writes to the shared tag. Closure checks IDs and ordered filesystem
layers before and after cache retirement. For a superseded output it checks
both the original pin and the live shared tag against the later accepted
owner in the same registered release, on the same engine and worker.
After journaling successful Docker cleanup, closure removes its temporary
pins and verifies that the accepted shared image is still intact.

For legacy records that already lost the shared tag, reserve the same
attempt-specific pin and recover the original image by digest. Buildx
history attachments may still hold the exported OCI index. Verify its
SHA-256, every referenced manifest, config, layer and attestation blob,
and compare the Linux config's ordered diff IDs with the original sealed
record. Load the verified graph under only the reserved pin. Check all
pre-existing tags, the accepted shared image, and the recovered image ID
and filesystem layers. Preserve the recovery plan and result with the
release. If the original is unavailable, the protection check stays open.

`acceptance/artifacts/disposable/` is the common local directory for test-run
output that can be deleted in full. Move a completed run there only after
confirming that no active process, pending collection, investigation, comparison,
reuse manifest or acceptance record needs its files. Use a subdirectory for the
runner and keep the run ID. Apply the same rule to new test runners.

Keep raw observations while the investigation or acceptance is in progress.
At closure, keep only the verification result: date, build identity, scope,
conditions and outcome. Remove the run's logs, traces, exports and temporary
copies from the development machine and the stand after checking their owners
as described below. Keep current release inputs in their operational locations. A later comparison that needs raw observations requires a new run.

Separate current configuration, canonical expected values and maintained fixtures
from historical execution output. Before deleting an artifact, inspect its current
consumers, including imported helpers, operator controls and evidence-reader tests.
Move required configuration to its existing owner. Keep the smallest reviewed
fixture needed for a regression; do not make a deterministic reader control depend
on an entire old run archive. Literal positive and deliberately corrupted controls
exercise the reader and never substitute for actual runtime/audio/timing evidence.
Run the affected owning controlled suites against the replacement inputs before
retiring the source receipts; testing only one known caller is insufficient.

Validate the complete explicit target set and preservation scope before moving
results to the disposable directory or deleting artifacts. Derive ownership and
dependencies from actual paths, mounts, process references and immutable
identities, not directory age or a naming prefix alone.
After retirement verify target absence, protected identities and affected working
endpoints. A successful command exit alone does not prove the intended deletion.
Retire stale evidence links/verdicts while retaining current nodes, requirement
mappings and independent assertions. Removed historical proof cannot certify a
new snapshot. Operational commands and platform details belong to the selected
private operator procedure.

Finish changes to all declared method/configuration/procedure inputs before
qualification and freeze. A changed bound document can stale an exact-manifest
receipt; retain its original scope and validate or requalify before the next
execution that depends on it. Do not relabel the receipt. For documentation outside
that manifest, review links, the task delta and unchanged executable/artifact
identities without repeating unrelated functional gates. Preserve existing line
endings so the review exposes the intended changes.

#### Close version acceptance

Record initial Android installation or update admission as observed. The
first accepted release provides the APK and receipt used to select the
baseline for a later upgrade. See [unattended stand acceptance](DEPLOYMENT.md#unattended-stand-acceptance).

For a deployed stand release, close acceptance to retain the current package and
record the verified outcome. Use the successful official run ID and the
public ECHO result directory relative to `acceptance/artifacts/`. The ECHO
peer's `result.json` records two complete PCM matches on the same connection;
its `verification.json` binds that result by SHA-256. The binding in the
ECHO result identifies the stand, run, commit, sources, installed files and
endpoint report. For [unattended stand acceptance](DEPLOYMENT.md#unattended-stand-acceptance)
pass the successful run's `echo` subdirectory. The draft includes the parent
acceptance result's hash. Closure checks its Git ID, target, package, official
deployment and individual evidence hashes. To repeat acceptance on the retained
package after closure, keep the deployment's `result.json`, `installed.json`,
`local/result.json`, `endpoints.json` and `https-target.json`. The stand runner
reads the retained copies when the original run has been retired.
Finish collection and store the closure manifest outside
all selected run directories.

```powershell
$plan = 'acceptance/artifacts/version-close.json'
.\.venv\Scripts\python.exe -B scripts/close-acceptance.py $plan --prepare-delivery $runId $echoDirectory
```

Review and edit that same manifest in place before applying it. It includes the official run,
its registered attempts, and the ECHO directory. Record any timing results and conditions needed
for future reference in `summary`.

The Web gate regression removes its generated fixture workspace on completion.
On failure the infrastructure run keeps the original gate output and command
observations in `web-gate-failure.zip` beside its log. The release closure
manifest selects this archive when retiring a failed attempt. If saving the evidence
fails, the fixture workspace remains available for diagnosis.

Acceptance requires a Git commit matching the candidate's complete source tree.
If the commit was created after the candidate was tested, set
`delivery.source_commit` to its full SHA in the manifest. Closure separately
records the HEAD observed during the original tests and preserves the ECHO
binding to those observations.

For a failed attempt, supply the resolution in `reason` and review
`keep_files`, a mapping of run-relative file paths to SHA-256 digests.
Include the first failure and the original observations still needed to explain
it. The draft leaves the resolution blank for the reviewer. Closure verifies and saves these files under
`accepted-versions/evidence/<successful-attempt>/<run-directory>/` before
retiring the working directory. The draft includes every registered direct
test for the release and selects the original result and command log of each
failed direct test. Review that selection and its resolution. Name the
consumer in `reason` if it requires the whole directory. For older runs
without an attempt registry, review
related runs explicitly. A legacy candidate that reads APK provenance from
a run directory still needs that path. New candidates own their copy.

Add earlier run directories to `runs` only after checking their consumers
and closing outstanding investigations. For an eligible failed run, include
the reviewed result hash and its resolution in `reason`. A completed candidate
matching a retired official run ID is also retired unless it is the current accepted package. Use `delivery.retire_candidates` for additional reviewed,
complete candidate directory names. To retire obsolete copies in
`server/releases/`, supply the optional `delivery.retire_published_apks`
mapping from exact versioned APK filenames to SHA-256 hashes. The tool
protects the current local APK and the current accepted APK. Keep any APK
pair, provenance, fixture or configuration that a maintained check or future
build still reads. Update register links that point into raw directories before
retiring those directories.

```powershell
.\.venv\Scripts\python.exe -B scripts/close-acceptance.py $plan --retire-stand $trustedHostKey
.\.venv\Scripts\python.exe -B scripts/delivery-pipeline.py verify-retained --record $compactRecord
```

Set `$compactRecord` to the compact record path printed by closure.
For stand cleanup authority and deferred retention, follow
[the stand procedure](DEPLOYMENT.md#retire-the-completed-stand-job).
Historical manifests without a registered stand job still support local-only closure.
The compact record can be passed to
`verify-retained --record` while its exact package is retained. For identical
redeployments the compact record points to the original package directory.
The verifier compares the exact four files to their accepted hashes without
consulting the old build checkout, APK provenance or raw deployment run.
The build-time `verify-candidate` check still runs before deployment.

The record includes the version and versionCode, acceptance date, Git SHA,
run ID, stand, package hashes, check results, timing summary and response PCM
hashes. The closure locks local release and acceptance operations, records its
intent before deletion, and verifies the former accepted package and its Git tree before retirement. If it is
interrupted, rerun the same manifest. After completion the temporary manifest
and superseded drafts may be removed once their final receipt is recorded and
any references to their exact files are resolved. Existing packages and archives are retired only through reviewed
closures. This operation acts on the development checkout.

For a checkout with the legacy two-package state, finish any pending closure
using its original tool and manifest, then run
`.\.venv\Scripts\python.exe -B scripts/close-acceptance.py --migrate-retention`.
This validates the recorded packages against their acceptance records and Git
trees, and switches the state to the current package. Retire the obsolete copy
after reviewing its consumers and hashes. The compact acceptance records remain
the source of older release identities.

**Other local verification runs.** Use the generic acceptance manifest below
for reviewed test-run retirement independently of release rotation.

After the applicable verification and acceptance for a version have been
completed, close acceptance with [close-acceptance.py](../scripts/close-acceptance.py).
Prepare a JSON manifest with the version, the SHA-256 of the accepted build or
frozen delivery identity, a summary of the accepted results and their conditions,
and the reviewed run directories. Use paths relative to `acceptance/artifacts/`.
Keep the manifest outside every run directory selected for retirement.

```json
{
  "version": "1.2.3",
  "build_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "summary": "The selected local and timing checks passed on the accepted build.",
  "runs": [
    {
      "directory": "local-tests/finished-run-id",
      "disposition": "retire",
      "result_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    },
    {
      "directory": "web-gate/retained-run-id",
      "disposition": "retain",
      "reason": "Original observations are needed for an open comparison."
    }
  ]
}
```

Mark a run `retire` only after reviewing the consumers and execution state above.
Use the SHA-256 of the original `result.json` bytes. A run needs a terminal
`passed` or `failed` result and completed collection and resource cleanup where
the runner reports those states. Direct checks with reviewed failures may
still report pending cleanup of their working files. Include a `reason` and
the SHA-256 of both the original `result.json` and `command.log` (when present)
in `keep_files` for a failed direct check. For standalone closure, selected
files go under `accepted-versions/evidence/<version>-<build-sha256>/<run-directory>/`.
Use `retain` with a named consumer in the reason for evidence that still has a
consumer, including runs without a final `result.json`. The command also accepts
a result digest for a retained run and includes its result in the summary.

```powershell
.\.venv\Scripts\python.exe -B .\scripts\close-acceptance.py .\acceptance\artifacts\version-close.json
```

The command verifies the run set and saves a readable summary under
`acceptance/artifacts/accepted-versions/` before moving the selected directories
to `acceptance/artifacts/disposable/acceptance/` for deletion. The summary records
the accepted build identity, report digests, reported outcomes, available
aggregates, and the cleanup result. Only the explicitly selected `retire` entries
are eligible for deletion. A preflight failure leaves the run set in place.
Before recording cleanup as complete, verify that each selected source and
staging directory is absent and that the retained evidence still matches
its recorded hashes. Delivery closure also verifies the retained package.
Interrupted retirement leaves cleanup pending with the original manifest
available for retry.
Rerun the same manifest after an interruption to resume cleanup. The final
record lists the removed runs, their total file sizes
and the observed filesystem free-space change during the completing invocation.
Once cleanup is complete and verified on the applicable targets, reduce the
accepted-version record to the result described above and remove its temporary
closure manifest. Keep the full manifest and cleanup state until then so an
interrupted retirement can resume.
Use fresh checks for a changed build or measurement method.

## Earlier command-guide bookmarks

<a id="test-classification"></a>[Test classification](../tests/README.md#find-a-check)

<a id="repeatable-windows-development-battery"></a>[Repeatable Windows development battery](../tests/README.md#find-a-check)

<a id="prerequisites"></a>[Prerequisites](../tests/README.md#find-a-check)

<a id="full-gate"></a>[Full gate](../tests/README.md#delivery)

<a id="refactoring-acceptance-and-ci"></a>[Refactoring acceptance and CI](../tests/README.md#delivery)

<a id="browser-client-checks"></a>[Browser client checks](../tests/README.md#web)

<a id="detailed-browser-trace-and-additional-runtime-observations"></a>[Detailed browser trace and additional runtime observations](../tests/README.md#web)

<a id="server-checks"></a>[Server checks](../tests/README.md#server)

<a id="headless-checks"></a>[Headless checks](../tests/README.md#headless)

<a id="protocol-v5-managed-library-checks"></a>[Protocol v5 managed library checks](../tests/README.md#find-a-check)

<a id="protocol-v5-managed-application-checks"></a>[Protocol v5 managed application checks](../tests/README.md#headless)

<a id="android-jvm-lint-and-assembly"></a>[Android JVM, lint, and assembly](../tests/README.md#android)

<a id="protocol-v5-controlled-android-selection"></a>[Protocol v5 controlled Android selection](../tests/README.md#android)

<a id="connected-android-instrumentation"></a>[Connected Android instrumentation](../tests/README.md#android)

<a id="compose-configuration-check"></a>[Compose configuration check](../tests/README.md#delivery)

<a id="local-caddy-and-live-stack-gate"></a>[Local Caddy and live-stack gate](../tests/README.md#delivery)

<a id="installer-and-shell-gates"></a>[Installer and shell gates](../tests/README.md#delivery)

<a id="hosting-candidates-and-acceptance"></a>[Hosting candidates and acceptance](../tests/README.md#delivery)

<a id="what-automation-cannot-establish"></a>[What automation cannot establish](../tests/README.md#physical)

<a id="unified-diagnostic-checks"></a>[Unified diagnostic checks](../tests/README.md#diagnostics)

<a id="verification-of-the-revised-application-expiry-contract"></a>[Verification of the revised application-expiry contract](../tests/README.md#find-a-check)

<a id="v5-discovery-and-helper-verification"></a>[V5 discovery and helper verification](../tests/README.md#find-a-check)


<a id="managed-headless-regression-coverage"></a>[Managed headless regression coverage](../tests/README.md#headless)
