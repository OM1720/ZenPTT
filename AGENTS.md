# Project Instructions

These rules apply to the selected ZenPTT checkout. Follow current user instructions
within platform/tool permissions; procedures and historical plans do not grant
authority or override a newer user decision. Document ownership is defined in
[docs/README.md](docs/README.md#authority-rules).

## 1. KISS and decision making

Choose the simplest working solution that meets current requirements, security
constraints and architectural invariants. The procedure below applies to ZenPTT
code, verification, operations and documentation regardless of model capability.

- Inspect the closest existing implementation first. Prefer extending its current
  owner and using the maintained execution path.
- Before adopting or substantially revising a solution, compare it with that
  simplest viable approach. Each added file, abstraction, dependency, configuration
  option, mutable state or process step needs a concrete current requirement.
  Hypothetical reuse and future flexibility are insufficient reasons.
- For a significant decision, briefly record the simpler alternative and the
  requirement it cannot satisfy in the existing task record. Routine edits need
  no separate report, approval or decision document.
- Review the task diff for unreachable paths, write-only state, duplicate scenarios
  and unnecessary machinery. Remove only proven unnecessary parts within scope;
  preserve independent network, audio, time and data-ownership verification.
  Fewer lines or tests alone do not establish a simpler solution.

## 2. Scope and priorities

- Change only what the task requires; avoid unrelated refactors, renames,
  formatting churn and dependency changes. Preserve user-made changes.
- Prefer reliable, maintainable, clear code. Optimize performance only with evidence.
- Use existing naming, structure and formatting, including existing line endings.
  Explain a significant tradeoff briefly before choosing; do not create extra
  process for a routine choice.

## 3. Architecture boundaries

- Keep Caddy and other third-party components unmodified upstream products.
  Patching or forking their source, adding custom modules to their distribution,
  monkey-patching their behavior, or using private transport hooks to implement
  ZenPTT business rules requires the user's explicit permission for that change.
  A requirement, old experiment or general implementation approval is not such
  permission. Use documented configuration and public integration APIs; ordinary
  ZenPTT adapters such as JNI/WASM codec bridges are allowed. This rule does not
  independently authorize dependency upgrades or replacement products.
- Keep transport handlers thin: validate input, call business logic, shape responses.
  Business rules belong in existing service/domain owners; data access belongs in
  the persistence layer. Do not add layers merely to match these labels.
- Use the existing create/update/delete path. A second write path needs a concrete
  requirement and explicit ownership/concurrency reasoning.
- Keep significant domain values, environment-dependent values and repeated
  identifiers in configuration or named constants. Keep obvious local values local.
- Make initialization order explicit where it affects correctness.

## 4. Safety and data ownership

- Use shared reviewed validation and security paths. Never disable authentication,
  authorization, rate limiting, CSRF protection, validation or security middleware.
- Check consequences before changing middleware, interceptor or hook ordering.
- Give shared mutable resources explicit concurrency protection where needed,
  using existing transactions, locks, queues or another established mechanism.
- Keep secrets, tracebacks, stack traces and internal errors out of client responses.
  Log internal errors through the project logger; logging must not crash the app.

## 5. Code and artifact conventions

- Keep repository content in English, including comments, logs, fixtures and UI.
  Comments/docstrings explain why; preserve a consistent tone and existing API
  response/error envelopes.
- Keep cacheable state in its established owner and name repeated cache keys.
- Keep local SDK paths, credentials, host settings,
  build output and acceptance evidence ignored. Do not commit generated noise
  unless the project explicitly tracks it. Never commit keys or passwords.
- Keep maintained local runners, reference peers, drivers and fixtures with the project. Keep experimental campaigns in
  ignored `private/experiments/`. The four-file hosting package has its own scope.
- For a cleanup or snapshot audit, inventory the full requested scope, including
  hidden and ignored files and project-owned resources outside the checkout.
  Identify what the current development, tests and deployment require. Use prior
  cleanup records to account for completed work and current retention decisions.
  Split directories or resource groups when their contents have different uses.
- Before filtering candidates, record each in-scope object's path or resource ID.
  For each item or group, state one outcome: remove now, remove after a named
  prerequisite, retain for a named purpose, or unresolved for a specific reason.
  List the members of each group. Before reporting, save the original inventory,
  the decisions and their reconciliation by path or ID in the existing ignored
  task record. Record which objects have no decision or multiple decisions, even
  when both lists are empty. Resolve every such mismatch and every question
  that available read-only checks can answer before marking the audit complete.
  State any scope that could not be inspected. A request for a list authorizes
  read-only work.
- Before the first destructive operation, validate the complete exact target set,
  current consumers and protected resources. Detach required inputs and verify
  affected readers before deleting historical artifacts; follow
  [artifact-retirement checks](docs/TESTING.md#artifact-retirement-and-dependent-checks).
- Register retries and one-off resources with the release before use. At handoff
  and closure reconcile them with the filesystem, Docker, BuildKit and the target job.
  Record the build worker before use. To retain an attempt's cache entry, identify
  the consumer of that entry. A shared image layer establishes image identity only.
  Report any pending retirement, its consumer and the required action under
  the same [retirement procedure](docs/TESTING.md#artifact-retirement-and-dependent-checks).

## 6. Verification

- Follow the [test battery index](tests/README.md) for commands and the
  [verification policy](docs/TESTING.md#rules-for-writing-tests) for test design,
  client isolation, stage order and the user's choice of measurement location.
- Use the project's isolated environment, pinned dependencies and existing checks.
  Run relevant tests, lint, type/build/import checks as applicable before completion.
  State any check not run and why; never simulate unavailable environment evidence.
- Verification commands must terminate. Start services detached/background and
  use bounded probes; a running server is not a passing verification result.
- Select affected checks before execution and reuse unchanged accepted proof by
  its relevant input/method identity. For text-only changes, follow
  [documentation-only review](docs/TESTING.md#documentation-only-review).

## 7. Requests, operator routing and records

- Requests to explain/evaluate authorize analysis; requests to fix/implement
  authorize the corresponding work, including when phrased as questions.
  Standing user authorization covers all local and remote read-only operations
  for ZenPTT through available access. Perform them without asking the user again.
  Clarify material uncertainty while continuing independent authorized work.
  Do not ask again for existing authority. For missing authority, identify the
  operations, resources and intended scope.
- Use the [existing stand recorded in the deployment procedure](docs/DEPLOYMENT.md#automated-update-of-the-existing-stand)
  for ZenPTT stand work unless the user selects a different target.
- Follow [document ownership](docs/README.md#authority-rules): keep changing task
  status in its authoritative register and link to it from summaries/procedures.
  Preserve history and label superseded instructions; never repeat completed cleanup.
- Update documentation when behavior, architecture, setup or data flows change.
  Keep later documentation changes distinct from accepted runtime evidence.
- Inspect a tool result's type and shape before printing it. Keep bulk JSON,
  inventories and command output in the existing ignored task record; return
  bounded summaries and the specific errors needed for the next decision.
- Answer concisely, cite relevant files and state changes, checks and remaining
  limits. Avoid code listings unless requested or a minimal excerpt is essential.
  When only the user can perform a required check, give one precise request with
  the action, expected result and evidence to return.

## 8. Project invariants and delivery

- Preserve protocol v5, HTTP/WebSocket routes, release metadata and the four-file
  hosting contract unless the task explicitly changes them.
- Configure distributed APK signing through ignored `private/secrets/android/signing.properties`;
  preserve released signing identities. Every distinct application or instrumentation
  APK needs a previously unused `versionCode`. The user gives standing
  authorization to allocate Android application and instrumentation version
  codes for ZenPTT. Obtain build authority before constructing new APK bytes
  and reuse accepted bytes when applicable. Keep the version allocator and
  signing identity available to the operator.
- Use the pinned Linux container for web/Linux artifacts. Construct candidates only
  with `scripts/build-hosting-package.ps1` and follow
  [the verification workflow](docs/DEVELOPMENT_WORKFLOW.md#development-steps) for frozen selection, explicit
  full coverage when scope or baseline is insufficient, and source identity.
  A selective pass is not a full-gate pass.
- Candidate construction, local verification and each target's deployment
  verification are separate states. Reuse unchanged accepted bytes for new targets
  and verify the actual destination. Keep tested inputs frozen through acceptance;
  changed inputs require affected checks. Never relabel old proof for a new snapshot.
- Follow [DEVELOPMENT_WORKFLOW.md](docs/DEVELOPMENT_WORKFLOW.md#commit-and-publish):
  commits, pushes, tags, releases and version changes outside the standing
  `versionCode` allocation permission each require explicit user instruction.
  Commit after applicable local checks pass for the staged inputs.
  Review staged/outgoing changes and never bypass publication hooks. Push cannot deploy.
  Diagnose a rejected required check before retrying and preserve its scope.
- Remote mutation/deployment and physical checks require their respective authority.
  Preparation, recommendations and a successful check do not grant that authority.

## 9. Continuous Authorized Execution

Continue authorized work until its objective is achieved. Apply operation intervals,
acceptance criteria, resource limits and finite hang watchdogs.

Preserve one-start-per-job identity. Reconcile an ambiguous start or interrupted
collection before any new job; observation/collection never starts execution.
After diagnosis, a distinct corrected job may proceed within existing authority.
An earlier grant remains valid within its action/resource scope until revoked,
superseded, exhausted or fulfilled. Completing one job does not itself exhaust
a broader authorization. Do not use inactive grants for new work. Retired
task-wide time and attempt budgets remain history.

Complete the task when its goal is achieved. Pause a dependent step only for a
necessary model switch, missing required information/access/authority, or the user's
stop instruction. Continue independent authorized work when possible; explain the
exact blocker and smallest required user action when none remains. Do not broaden
resource scope, bypass permissions or weaken required evidence to continue.

Use the user's applicable model-planning policy for substantial work; routine tasks
need a brief action description. Never claim an unconfirmed switch or infer new
authority from a model/chat change.
