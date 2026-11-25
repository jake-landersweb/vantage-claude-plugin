# Vantage Claude Code plugin

A Claude Code plugin for Vantage OpenTelemetry setup and local classifier attribution. The marketplace is named `vantage-claude-plugin` and contains the `vantage` plugin.

## Load from this checkout

Requires Claude Code with support for exec-form hooks and Python 3.9 or later with SQLite. Git is optional for repository attribution.

```sh
claude --plugin-dir "$PWD/plugins/vantage"
```

To install from the local marketplace instead:

```sh
claude plugin marketplace add "$PWD"
claude plugin install vantage@vantage-claude-plugin
```

A Team or Enterprise admin can distribute the marketplace in Claude under **Plugins & skills → Marketplaces** once the repository is available to their organization.

## Connect OpenTelemetry

Team and Enterprise organizations can use [Claude Code org-wide managed settings](https://claude.ai/admin-settings/claude-code/managed-settings/org-wide) with the JSON from **Vantage Settings → Integrations → Claude OpenTelemetry**. Individual users can use the same JSON in `~/.claude/settings.json` or run the setup helper from the repository root:

```sh
python3 plugins/vantage/scripts/vantage.py connect
```

The helper prompts privately for a Claude OpenTelemetry ingest token, checks that production Vantage ingest accepts it for Claude, and merges the logs exporter into user settings. Existing unrelated settings are preserved. Restart Claude Code to load the new configuration. Claude Code sends native usage events to `https://ingest.vantage.sh/v1/logs`.

## Connect a classifier

Create a read-only **Classifier Token** under **Vantage Tokenomics → Classifier**.

**Team or Enterprise.** In [Claude Code org-wide managed settings](https://claude.ai/admin-settings/claude-code/managed-settings/org-wide), add the following key to the existing `env` object. Distribute the plugin through your marketplace. After developers start a new Claude Code session, the plugin fetches the classifier automatically.

```json
{
  "env": {
    "VANTAGE_CLASSIFIER_TOKEN": "<classifier token>"
  }
}
```

The settings environment takes precedence over a locally saved token. The plugin caches the classifier document and keeps the managed token in the process environment. A shared read token is available to the clients covered by the managed policy.

**Individual users.** Run the setup helper and enter the classifier token at the hidden prompt.

```sh
python3 plugins/vantage/scripts/vantage.py connect-classifier
```

The plugin refreshes the account classifier when a session starts and uses it to guide turn tagging. The bundled MCP tool records the latest turn and its tags per session in a private database under `~/.claude/vantage`. Local metadata can include the repository name, branch, and commit, and inherited tags are reused within the same checkout and classifier revision. Hooks leave prompt text, model output, tool payloads, and transcripts out of local attribution state.

The current ingest pipeline handles native Claude Code usage. The plugin also sends completed-turn attribution when it has a Claude ingest token. The current receiver supports native usage; showing hook attribution in Vantage requires receiver support. Vantage browser sign-in for the Codex plugin uses a Codex-specific endpoint. This plugin uses the two credentials created in Vantage Settings.

## Send classifier attribution

For managed deployments, give the plugin access to the same Claude ingest token used for the native logs exporter. Add `VANTAGE_CLAUDE_INGEST_TOKEN` to the existing `env` object in Claude Code org-wide managed settings. Claude Code filters `OTEL_*` variables out of hook processes, so the plugin reads its own variable. For individual setups, the plugin uses the ingest token from the user's Vantage logs configuration.

The Stop hook queues a completed turn's classifier tags, Git repository name, branch, and commit. A background sender exports the records as OTLP/HTTP logs. The outbox keeps transient failures for retry on later session starts and completed turns. The sender keeps a stable event ID across retries. It leaves rejected batches in the outbox for inspection. Event payloads, including failed deliveries, stay in the private Claude state directory. Pending records are bound to the token they were queued with.

## Check or disconnect

```sh
python3 plugins/vantage/scripts/vantage.py status
python3 plugins/vantage/scripts/vantage.py flush-attribution
python3 plugins/vantage/scripts/vantage.py disconnect
python3 plugins/vantage/scripts/vantage.py disconnect-classifier
```

The status command checks the current environment and local files. Effective telemetry settings may come from the organization or launch environment. Disconnect removes settings written by this plugin whose values still match, and disconnecting the classifier clears its cached document and any locally saved credential. Revoke an unused token in Vantage to invalidate it on the server.

## Verify

```sh
./bin/test
claude plugin validate .
claude plugin validate ./plugins/vantage
```
