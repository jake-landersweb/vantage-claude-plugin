import argparse
import json
import sqlite3
import sys
from pathlib import Path

from attribution import hook, set_turn_attribution
from attribution_sender import remove, run_sender
from configuration import SetupError, claude_home, ingest_endpoint
from diagnostics import report_error
from git_history import git_observation
from outbox import outbox, queue_status, resolve_identity
from wire import VERSION

TOOL = {
    "name": "set_turn_attribution",
    "description": (
        "Replace the complete local attribution for the current Claude Code turn using the hook's "
        "session_id and prompt_id. Pass every selected classifier dimension as a key with a string "
        "value, including dimensions described as command-line flags. Omitted dimensions are cleared. "
        "An empty tags object clears all dimensions. A failed or blocked call means attribution was "
        "not saved. Report that failure to the user."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Session ID from the Vantage hook."},
            "prompt_id": {"type": "string", "description": "Claude prompt ID from the Vantage hook."},
            "tags": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "required": ["session_id", "prompt_id", "tags"],
        "additionalProperties": False,
    },
}
LOCAL_ERRORS = (SetupError, OSError, UnicodeError, sqlite3.Error)


def mcp_result(home, method, params):
    if method == "initialize":
        requested = params.get("protocolVersion")
        supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
        return {
            "protocolVersion": requested if requested in supported else supported[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "vantage_local", "version": VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method != "tools/call":
        return None
    try:
        if params.get("name") != TOOL["name"]:
            raise SetupError("Unknown Vantage tool.")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict) or arguments.keys() != set(TOOL["inputSchema"]["required"]):
            raise SetupError("Provide session_id, prompt_id, and the complete tags object.")
        set_turn_attribution(home, **arguments)
    except LOCAL_ERRORS as error:
        message = str(error) if isinstance(error, SetupError) else "Local Vantage state is unavailable."
        return {"content": [{"type": "text", "text": message}], "isError": True}
    return {"content": [{"type": "text", "text": "Turn attribution saved locally."}]}


def mcp(home):
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            reply = {"id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        else:
            if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                reply = {"id": None, "error": {"code": -32600, "message": "Invalid request"}}
            elif "id" not in message:
                continue
            else:
                params = message.get("params", {})
                result = mcp_result(home, message["method"], params) if isinstance(params, dict) else None
                reply = {"id": message["id"]}
                if result is None:
                    code = -32601 if isinstance(params, dict) else -32602
                    reply["error"] = {"code": code, "message": "Unsupported request"}
                else:
                    reply["result"] = result
        print(json.dumps({"jsonrpc": "2.0", **reply}), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Connect Claude Code to Vantage.")
    parser.add_argument(
        "action",
        choices=["status", "flush-attribution", "remove", "hook", "mcp"],
    )
    action = parser.parse_args().action
    home = claude_home()
    hook_event = None
    try:
        if action == "hook":
            payload = json.load(sys.stdin)
            if isinstance(payload, dict):
                hook_event = payload.get("hook_event_name")
            result = hook(home, payload)
            if result:
                print(json.dumps(result))
        elif action == "mcp":
            mcp(home)
        elif action == "flush-attribution":
            print(json.dumps(run_sender(home), indent=2))
        elif action == "remove":
            print(json.dumps({"sent": remove(home), "removed": True}, indent=2))
        elif action == "status":
            with outbox(home) as connection:
                identity = resolve_identity(connection)
                status = queue_status(connection, identity)
                if identity:
                    _, facts = git_observation(Path.cwd())
                    status["git_email_configured"] = bool(facts.get("git_user_email"))
                print(json.dumps({"ingest_endpoint": ingest_endpoint(), **status}, indent=2))
    except (ValueError, *LOCAL_ERRORS) as error:
        if action == "hook":
            report_error(home, "local_state_error", "attribution", hook=hook_event)
            return 0
        message = str(error) if isinstance(error, SetupError) else "Local Vantage state is unavailable."
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
