# Vantage for Claude Code

The Vantage plugin classifies Claude Code turns using your organization's rules and reports attribution, Git context, and subagent lineage to Vantage.

## Managed setup

Install the plugin with `/plugin install vantage --marketplace vantage-sh/vantage-claude-plugin`. Deploy the settings below through [Claude Code managed settings](https://code.claude.com/docs/en/settings#settings-files-and-who-they-affect). If your organization uses `allowManagedHooksOnly`, include the plugin's full ID in managed `enabledPlugins` so Claude Code runs its hooks.

```json
{
  "enabledPlugins": {
    "vantage@vantage-claude-plugin": true
  },
  "env": {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_TRACES_EXPORTER": "none",
    "ENABLE_BETA_TRACING_DETAILED": "0",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://ingest.vantage.sh/v1/logs",
    "OTEL_EXPORTER_OTLP_LOGS_HEADERS": "authorization=Bearer <ORGANIZATION_INGEST_TOKEN>",
    "OTEL_LOG_USER_PROMPTS": "0",
    "OTEL_LOG_TOOL_DETAILS": "0",
    "OTEL_LOG_TOOL_CONTENT": "0",
    "OTEL_LOG_RAW_API_BODIES": "0",
    "OTEL_LOG_ASSISTANT_RESPONSES": "0",
    "VANTAGE_CLAUDE_INGEST_TOKEN": "<ORGANIZATION_INGEST_TOKEN>"
  }
}
```

Use the same `vntg_ti_*` organization token for the native exporter and plugin. Claude Code removes the native exporter variables from hook subprocesses, so the plugin reads `VANTAGE_CLAUDE_INGEST_TOKEN` directly. The plugin validates the token with ingest to discover its account and fetches the organization's structured rules and commit-message policy using the same token. `VANTAGE_CLASSIFIER_TOKEN` can be set explicitly for an older classifier endpoint. Git attribution works when the classifier is unavailable.

For staging, set `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` and `VANTAGE_CLAUDE_INGEST_ENDPOINT` to `https://ingest-staging.vantage.sh/v1/logs`, set `VANTAGE_CLASSIFIER_ENDPOINT` to `https://api.staging.vantage.sh/plugins/classifier`, and use the staging organization token. Queued events belong to the validated account and normalized ingest endpoint. A new token for that account and endpoint can deliver queued events.

## Runtime and delivery

- **Python 3.8 or newer** with the standard-library `sqlite3` module. The plugin has zero third-party Python dependencies.
- **`curl`** on macOS and Linux for attribution delivery. On Windows, delivery uses Python's HTTP client and hooks use Git Bash.
- **`git`** (optional, on `PATH`) for repository, branch, commit, and ticket context.
- **`gh`** (optional, on `PATH` and authenticated) for GitHub identity and PR attribution.

Hooks can use interpreter fallbacks if `python3` is absent. Make `python3` available on Claude Code's PATH for the attribution MCP tool.

- `SessionStart` refreshes the classifier with its cached ETag and wakes the sender. The plugin injects structured rules directly into the next turn's hook context.
- `UserPromptSubmit` saves the turn and its Git and device context before the model runs. `Stop` adds the end time and final tags in a new revision. Each revision has a stable event ID that is reused on retry. Native Claude Code logs supply usage and cost, joined through `session.id` and `prompt.id`.
- Subagent hooks record lineage. The Agent tool result links the child to its confirmed immediate parent, including nested agents.
- Turn and session hooks observe the worktree's HEAD reflog. The sender revisits recent non-default branch commits for 14 days and applies the account's `full`, `tickets_only`, or `none` commit-message policy.
- If `gh` is available, the plugin uses it to confirm the active GitHub login and resolve pull requests for GitHub branches. It skips the known default branch and retries unresolved pull requests on later sender runs.
- Classifier PR tags take precedence. GitHub fills missing tags when the PR matches and space is available within the tag limit.
- The sender treats OTLP partial acknowledgements as delivered. It keeps records after authentication failures, backs off on transient failures, and dead-letters other HTTP 4xx responses. The outbox prunes records after 30 days and keeps its revision counter.

Completed turns carry the Tokenomics tag `hooks_ran=true`. A successful classifier save for the same turn also adds `classifier_ran=true`, even when the save contains zero tags. Inherited tags alone do not set the classifier signal. The plugin records both signals as diagnostic booleans when observed and gives their tags priority within the 32-tag limit.

Run the following commands from the installed plugin directory. Provide the managed token and endpoint overrides in the command's environment if Claude Code supplies them only to its own processes.

```sh
python3 scripts/vantage.py status
python3 scripts/vantage.py flush-attribution
```

`status` reports the active account, token health, queue counts, last acknowledgement, and Git email configuration. Claude Code also displays throttled notices for rejected tokens, stalled delivery, and missing Git email.

The plugin sends throttled classifier, hook, and delivery error diagnostics to `/v1/diagnostics/logs` in the background. Diagnostic records include error codes, runtime details, and HTTP status when available.

## Remove

Quit Claude Code sessions that use the plugin, then run `python3 scripts/vantage.py remove` from the installed plugin directory with the managed token available. The command attempts one final flush and removes the plugin's local state under `$CLAUDE_CONFIG_DIR/vantage` (default `~/.claude/vantage`). Then run `claude plugin uninstall vantage@vantage-claude-plugin`. For managed deployments, remove the corresponding `enabledPlugins` entry and environment settings through your managed configuration.
