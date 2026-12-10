"""Unified event attributes and the small OTLP Logs protobuf subset we emit."""

import json
import platform
import re
import struct
import uuid
from pathlib import Path

from configuration import read_json

MANIFEST = Path(__file__).resolve().parents[1] / ".claude-plugin" / "plugin.json"
VERSION = read_json(MANIFEST).get("version", "unknown")
SERVICE_NAME = "vantage-agent-hook"
TAG_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,63}", re.ASCII)
MAX_TAGS = 32
IDENTITY_FIELDS = {"git_user_email", "git_user_name", "git_identity_source", "github_login"}
TURN_EXECUTION_TAGS = {"hooks_ran", "classifier_ran"}


def tag_value(value):
    try:
        return isinstance(value, str) and 1 <= len(value.encode("utf-8")) <= 256
    except UnicodeEncodeError:
        return False


def with_turn_execution(facts, tags, *, completed, classifier_ran=False):
    tags = {key: value for key, value in tags.items() if key not in TURN_EXECUTION_TAGS}
    if not completed:
        return facts, tags
    signals = {"hooks_ran": True}
    if classifier_ran:
        signals["classifier_ran"] = True
    return (
        {
            **facts,
            **{f"vntg.meta.{key}": value for key, value in signals.items()},
            "vntg.meta.tag_sources": dict.fromkeys(signals, "plugin"),
        },
        {
            **dict(list(tags.items())[: MAX_TAGS - len(signals)]),
            **dict.fromkeys(signals, "true"),
        },
    )


def event(name, session, prompt, facts, tags=None, environment=None):
    attributes = {
        "event.name": f"vntg.event.{name}",
        "vntg.meta.source_provider": "claude_code",
        "vntg.meta.source": "claude_code_hook",
        "vntg.meta.session_id": session,
        "vntg.meta.plugin_version": VERSION,
    }
    if prompt:
        attributes.update({"prompt.id": prompt, "vntg.meta.turn_id": prompt})
    # The reporting views read event-specific fields from the raw attributes.
    # Metadata carries shared fields the intake recognizes across event types.
    attributes.update(
        {
            f"vntg.meta.{key}" if key in IDENTITY_FIELDS else key: value
            for key, value in facts.items()
            if value is not None
        }
    )
    if facts.get("git_user_email"):
        attributes["vntg.meta.identity"] = facts["git_user_email"]
    attributes.update({f"vntg.tag.{key}": value for key, value in (tags or {}).items()})
    attributes.update({f"vntg.env.{key}": value for key, value in (environment or {}).items() if value})
    return attributes


def device_facts(tool_version=None):
    return {"os": platform.system().lower(), "arch": platform.machine().lower(), "tool_version": tool_version}


def varint(value):
    value &= (1 << 64) - 1
    parts = bytearray()
    while value >= 128:
        parts.append((value & 127) | 128)
        value >>= 7
    parts.append(value)
    return bytes(parts)


def field(number, data):
    if isinstance(data, str):
        data = data.encode("utf-8", errors="replace")
    return varint(number * 8 + 2) + varint(len(data)) + data


def attribute(key, value):
    return field(1, key) + field(2, any_value(value))


def any_value(value):
    if isinstance(value, bool):
        return b"\x10" + varint(int(value))
    if isinstance(value, int):
        return b"\x18" + varint(value)
    if isinstance(value, list):
        # AnyValue.array_value contains an ArrayValue of AnyValue messages.
        return field(5, b"".join(field(1, any_value(item)) for item in value))
    if isinstance(value, dict):
        # AnyValue.kvlist_value contains a KeyValueList of KeyValue messages.
        return field(6, b"".join(field(1, attribute(key, item)) for key, item in sorted(value.items())))
    return field(1, value)


def encode_logs(rows):
    records = []
    for row in rows:
        attributes = json.loads(row["document"])
        identifier = row["id"]
        if attributes["event.name"] == "vntg.event.turn_attribution":
            # Keep each revision in ClickHouse even if an older retry arrives later.
            identifier = str(uuid.uuid5(uuid.UUID(identifier), str(row["revision"])))
        attributes["vntg.event.id"] = identifier
        attributes["vntg.event.revision"] = row["revision"]
        # ExportLogsServiceRequest.resource_logs -> ResourceLogs.scope_logs
        # -> ScopeLogs.log_records. LogRecord.time_unix_nano is fixed64.
        record = b"\x09" + struct.pack("<Q", row["timestamp_ns"])
        record += field(5, field(1, attributes["event.name"]))
        record += b"".join(field(6, attribute(key, value)) for key, value in sorted(attributes.items()))
        records.append(field(2, record))
    resource = field(1, attribute("service.name", SERVICE_NAME))
    scope_logs = field(1, field(1, SERVICE_NAME)) + b"".join(records)
    return field(1, field(1, resource) + field(2, scope_logs))
