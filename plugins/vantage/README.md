# Vantage for Claude Code

Vantage applies your account's classifier to local Claude Code turns. For managed teams, the plugin loads the classifier when a session starts. Python 3.9 or later with SQLite must be available on the device.

Team and Enterprise admins can configure the usage exporter through Claude's org-wide settings. Individual users can configure the exporter in their user settings. Both setups use a Vantage Claude OpenTelemetry ingest token. For local classification, use a separate Vantage classifier read token from Tokenomics. Admins can distribute it in the org-wide `env` block as `VANTAGE_CLASSIFIER_TOKEN`. Individual users can follow the setup commands in the repository README.

Usage reporting uses Claude Code's native OpenTelemetry logs. The plugin queues classifier attribution at the end of each turn and exports it when an ingest token is available. For managed teams, supply the same Claude ingest token in `VANTAGE_CLAUDE_INGEST_TOKEN`.
