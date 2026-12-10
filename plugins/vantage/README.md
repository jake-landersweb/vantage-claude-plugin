# Vantage for Claude Code

The Vantage plugin classifies Claude Code turns using your organization's Vantage classifier and sends the resulting attribution data to Vantage. Classifier tags can capture details such as the purpose of a turn or the work item it relates to.

## Managed setup

Install with `/plugin install vantage --marketplace vantage-sh/vantage-claude-plugin`. Deploy the following `env` block through [Claude Code managed settings](https://code.claude.com/docs/en/settings#settings-files-and-who-they-affect). Use the same Claude Code ingest token for native OpenTelemetry logs and the plugin's attribution sender.

```json
{
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_TRACES_EXPORTER": "none",
    "ENABLE_BETA_TRACING_DETAILED": "0",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://ingest.vantage.sh/v1/logs",
    "OTEL_EXPORTER_OTLP_LOGS_HEADERS": "authorization=Bearer <CLAUDE_INGEST_TOKEN>",
    "OTEL_LOG_USER_PROMPTS": "0",
    "OTEL_LOG_TOOL_DETAILS": "0",
    "OTEL_LOG_TOOL_CONTENT": "0",
    "OTEL_LOG_RAW_API_BODIES": "0",
    "OTEL_LOG_ASSISTANT_RESPONSES": "0",
    "VANTAGE_CLAUDE_INGEST_TOKEN": "<CLAUDE_INGEST_TOKEN>",
    "VANTAGE_CLASSIFIER_TOKEN": "<CLASSIFIER_READ_TOKEN>"
  }
}
```

`VANTAGE_CLASSIFIER_TOKEN` is optional. The plugin adds classifier tags when the organization's rules are available. Git context still gets recorded when the classifier is unavailable. Claude Code removes `OTEL_*` exporter variables from hook subprocesses, so the sender gets its credentials from `VANTAGE_CLAUDE_INGEST_TOKEN`. Managed settings supply both tokens and the native exporter configuration.

For staging, set both `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` and `VANTAGE_CLAUDE_INGEST_ENDPOINT` to `https://ingest-staging.vantage.sh/v1/logs`, and set `VANTAGE_CLASSIFIER_ENDPOINT` to `https://api.staging.vantage.sh/plugins/classifier`. Use staging credentials. To move to production, restore the native logs endpoint and production credentials and remove the two Vantage endpoint overrides. The sender keeps pending records scoped to the credential and destination that queued them.

The shared token identifies the feed. When joining attribution to native usage on `session.id` and `prompt.id`, use Claude Code's native `user.account_uuid` for per-developer reporting. API key and Bedrock sessions do not supply a Claude account UUID. [Claude Code monitoring](https://code.claude.com/docs/en/monitoring-usage#attribute-actions-to-users)

## Runtime requirements

- **Python 3.8 or newer** with the standard-library `sqlite3` module. The plugin has **no third-party Python dependencies** (`dependencies = []`) and does not require `pip`, `uv`, or the `sqlite3` CLI.
- **`git`** (optional, on `PATH`) for capturing repository, branch, commit, and ticket context.
- **`gh`** (optional, on `PATH` and authenticated) for GitHub PR attribution.

Hooks can use common macOS Python installations, `python`, or the Windows `py` launcher when `python3` is unavailable. On Windows the plugin hooks use Git Bash. The plugin's MCP manifest runs `python3` directly on every platform. Make that command available on Claude Code's PATH to enable classifier calls. When hooks run through a fallback, they still capture Git context and drain queued events.

## Hook behavior

- `SessionStart` launches the outbox sender for pending events and refreshes the classifier.
- `UserPromptSubmit` captures Git context and injects the attribution instruction. Each turn gets a fixed classifier document. A refresh applies to later turns, and Claude can reuse tags while the task, Git scope, and classifier stay the same.
- `Stop` commits completed attribution to the outbox and launches the detached sender before Claude Code can finish the turn or exit print mode. Uploads run in the background. A later session can retry a queued record using the same event ID.

The plugin adds the Tokenomics tag `hooks_ran=true` to completed turns. A successful
classifier save for that same turn also sets `classifier_ran=true`, even if the
classifier saves no tags. Inherited tags alone leave the classifier signal
unset. The turn snapshot also carries the observed signals as diagnostic booleans.
The updated plugin upgrades the local turn database automatically when it opens it.

Claude Code already emits tokens and cost on native API-request events and correlates them with `prompt.id`. Those request records supply the usage data for turn attribution.

## GitHub PR attribution

At `Stop`, the plugin refreshes the checkout's Git context. For github.com
repositories, the background sender uses the developer's existing `gh` login
to look up the PR for that branch. A verified match adds the PR ID
(`owner/repo#number`), URL, provider (`github`), and opening time from GitHub.
The lookup requires `gh` on the plugin's PATH with access to the repository.
Classifier PR tags take precedence. If the classifier identifies a different
PR, the sender leaves that PR’s tags as provided by the classifier.
GitHub credentials stay with `gh`.

The Claude Code and Codex implementations use their own events and payloads. Both use a durable outbox, a detached sender, stable event IDs for deduplication, interpreter fallback, injected instructions, matching tag validation, and privacy instructions.
