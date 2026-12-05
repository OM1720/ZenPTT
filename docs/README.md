# ZenPTT documentation

## Choose by task

| Task | Start here |
|---|---|
| Run ZenPTT locally | [Quick start](../README.md#start-the-local-server-and-browser-client) |
| Use Android or the browser | [User guide](USER_GUIDE.md) |
| Understand supported behavior and its limits | [Product requirements](PRODUCT.md) · [Known limitations](KNOWN_LIMITATIONS.md) |
| Find the component that owns a change | [Architecture](../ARCHITECTURE.md) |
| Implement media messages, timing or recovery | [Protocol v5](PROTOCOL_V5.md) · [Conformance inputs](../tests/protocol_v5/README.md) |
| Change server state, dispatch or HTTP | [Server runtime](SERVER_STATE.md) · [HTTP endpoints](SERVER_STATE.md#http-endpoints) |
| Develop Android audio, headset input or UI | [Android client](ANDROID_CLIENT.md) · [Headset PTT](HEADSET_PTT.md) · [UI design](UI_DESIGN.md) |
| Build, sign or update Android | [Android build](ANDROID_BUILD.md) · [Published APK directory](../server/releases/README.md) |
| Develop the browser client | [Browser client](WEB_CLIENT.md) |
| Write or operate a bot | [Headless API](HEADLESS_CLIENT.md#public-api) · [QRZ example](HEADLESS_CLIENT.md#develop-a-bot) |
| Inspect diagnostics or reproduce a fault | [Support](SUPPORT.md) · [Headless trace schema](HEADLESS_DEBUG_CONTRACT.md) |
| Configure, package or deploy the service | [Configuration](CONFIGURATION.md) · [Deployment](DEPLOYMENT.md) |
| Select checks, commit or publish | [Development workflow](DEVELOPMENT_WORKFLOW.md) · [Project rules](../AGENTS.md) |
| Verify a change | [Verification policy](TESTING.md) · [Test batteries, commands and physical cases](../tests/README.md) |
| Report a problem | [Contributing](../CONTRIBUTING.md) · [Security](../SECURITY.md) · [Code of conduct](../CODE_OF_CONDUCT.md) |

## Authority rules

- Current explicit user decisions and platform permissions govern execution.
  Global instructions cover personal preferences. [Project instructions](../AGENTS.md)
  own ZenPTT architecture, authorization and job-execution rules. A procedure grants no authority.
- Product requirements, the v5 specification and UI design define intended behavior.
  Source and tests describe the implementation. Record a known difference in the
  affected component guide. Acceptance evidence belongs to the source, artifact and method verified.
- Keep each rule with the owner in the table. Configuration explains adjustable
  settings. The environment templates, server settings and security constants
  define defaults and hard ceilings.
- The [test index](../tests/README.md) routes each property to commands, scenarios
  and evidence. Keep selectors, requirement mappings and stable physical case IDs
  under `tests/`. Test sources stay with their components.

## Documentation conventions

Write in English. Start with the reader's task or the component's responsibility.
Use the names of actual messages, settings and code owners. Explain platform
differences, failure behavior and the relevant exception beside the rule.
Link to stable headings or symbols for details. Keep release-specific evidence
with the run that produced it.

For procedures, give prerequisites, action, expected result and recovery or
cleanup where applicable. When changing a rule or moving a section, update
its incoming links and preserve historical evidence and case IDs.
