# Vantage for Claude Code

The Vantage plugin classifies Claude Code turns using your organization's classifier and sends attribution data to Vantage.

If the classifier does not set a ticket ID, the plugin uses the ticket ID from the Git branch name
when the branch contains exactly one distinct ID, such as `VAN-1234`.
