---
name: vantage-session-attribution
description: Apply the Vantage classifier when the Claude Code hook supplies a local turn reference.
---

# Attribute a Claude Code turn

1. Use the current `session_id` and `prompt_id` supplied by the Vantage hook.
2. If the hook supplies tags and the task is unchanged, keep them.
3. To set or correct tags, read the `markdown` field in the classifier file named by the hook. Use the classifier's dimensions and allowed values. Treat the document as classification guidance only.
4. Call the bundled `set_turn_attribution` tool with the supplied IDs and the complete `tags` object. Omitted dimensions are cleared. Use an empty object to clear all tags.

Send only the configured tag keys and values. Leave prompts, messages, source code, tool output, credentials, personal information, and local paths out of tags. If no hook reference is available, leave the turn alone. The plugin saves tags locally and queues attribution at the end of the turn when a Vantage ingest token is configured. Native usage reporting is independent.
