import argparse
import json
import sqlite3
import sys

from attribution import hook, set_turn_attribution
from attribution_sender import flush, ingest_token, queue_status
from configuration import (
    SetupError,
    claude_home,
    configure_telemetry,
    disconnect_telemetry,
    read_token,
    refresh_classifier,
    settings_lock,
    status,
)


TOOL = {
    "name": "set_turn_attribution",
    "description": "Replace the complete local attribution for the current Claude Code turn.",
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
            "serverInfo": {"name": "vantage_local", "version": "0.1.0"},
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
        choices=["connect", "connect-classifier", "status", "disconnect", "disconnect-classifier", "flush-attribution", "hook", "mcp"],
    )
    action = parser.parse_args().action
    home = claude_home()
    try:
        if action == "hook":
            result = hook(home, json.load(sys.stdin))
            if result:
                print(json.dumps(result))
        elif action == "mcp":
            mcp(home)
        elif action == "connect":
            token = read_token("Vantage ingest token", "vntg_ti_")
            with settings_lock(home):
                configure_telemetry(home, token)
            print("Claude Code telemetry is configured. Restart Claude Code to load it.")
        elif action == "connect-classifier":
            token = read_token("Vantage classifier token", "vntg_cr_")
            with settings_lock(home):
                refresh_classifier(home, token)
            print("Classifier cached. New Claude Code turns can save local attribution.")
        elif action == "flush-attribution":
            print(json.dumps({"sent": flush(home), **queue_status(home)}, indent=2))
        elif action == "status":
            current_status = status(home)
            current_status["classifier_reporting"] = "export" if ingest_token(home) else "local"
            current_status["attribution_queue"] = queue_status(home)
            print(json.dumps(current_status, indent=2))
        elif action == "disconnect":
            with settings_lock(home):
                removed = disconnect_telemetry(home)
            print(f"Removed {removed} plugin-managed settings. Restart Claude Code to reload them.")
        elif action == "disconnect-classifier":
            state = home / "vantage"
            with settings_lock(home):
                for name in ("classifier.json", "classifier-token"):
                    (state / name).unlink(missing_ok=True)
            print("Disconnected the local classifier.")
    except (ValueError, *LOCAL_ERRORS) as error:
        if action == "hook":
            return 0
        message = str(error) if isinstance(error, SetupError) else "Local Vantage state is unavailable."
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
