import http.client
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from background import start_background
from configuration import (
    NoRedirect,
    SetupError,
    digest,
    ingest_endpoint,
    ingest_token,
    private_dir,
    validate_token,
)
from wire import VERSION

SERVICE_NAME = "vantage-claude-plugin"
EVENT_NAME = "plugin.error"
DIAGNOSTIC_PATH = "/v1/diagnostics/logs"
THROTTLE_SECONDS = 3600
THROTTLE_LOCK_TIMEOUT = 0.05
REQUEST_TIMEOUT = 2
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, urllib.error.URLError, ValueError, SetupError)


def diagnostics_endpoint():
    url = urlsplit(ingest_endpoint())
    return urlunsplit(url._replace(path=DIAGNOSTIC_PATH, query="", fragment=""))


def os_type():
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform in ("win32", "cygwin", "msys"):
        return "windows"
    return ""


def runtime_version():
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def attribute(key, value):
    encoded = {"intValue": str(value)} if type(value) is int else {"stringValue": value}
    return {"key": key, "value": encoded}


def encode_diagnostic_log(error_code, component, hook=None, http_status=None, severity="error"):
    severity_text = "WARN" if severity == "warn" else "ERROR"
    severity_number = 13 if severity == "warn" else 17

    resource_attrs = [
        attribute("service.name", SERVICE_NAME),
        attribute("process.runtime.name", "python"),
        attribute("process.runtime.version", runtime_version()),
    ]
    if isinstance(VERSION, str) and VERSION:
        resource_attrs.append(attribute("service.version", VERSION))
    platform_name = os_type()
    if platform_name:
        resource_attrs.append(attribute("os.type", platform_name))

    record_attrs = [
        attribute("event.name", EVENT_NAME),
        attribute("error.type", error_code),
        attribute("vantage.component", component),
    ]
    if hook:
        record_attrs.append(attribute("vantage.hook", hook))
    if type(http_status) is int and 100 <= http_status <= 599:
        record_attrs.append(attribute("http.response.status_code", http_status))

    return json.dumps(
        {
            "resourceLogs": [
                {
                    "resource": {"attributes": resource_attrs},
                    "scopeLogs": [
                        {
                            "scope": {"name": SERVICE_NAME},
                            "logRecords": [
                                {
                                    "timeUnixNano": str(time.time_ns()),
                                    "severityNumber": severity_number,
                                    "severityText": severity_text,
                                    "attributes": record_attrs,
                                }
                            ],
                        }
                    ],
                }
            ]
        },
        separators=(",", ":"),
    ).encode()


@contextmanager
def state_db(home):
    path = private_dir(home) / "diagnostics.sqlite3"
    if path.is_symlink():
        raise SetupError("Vantage diagnostics state must use a regular file.")
    connection = sqlite3.connect(str(path), timeout=THROTTLE_LOCK_TIMEOUT)
    try:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS throttles (
                key TEXT PRIMARY KEY,
                last_sent_at REAL NOT NULL
            )
        """)
        with connection:
            yield connection
    finally:
        connection.close()


def should_send(home, key, now):
    try:
        with state_db(home) as connection:
            claim = connection.execute(
                """
                INSERT INTO throttles (key, last_sent_at) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET last_sent_at = excluded.last_sent_at
                WHERE throttles.last_sent_at <= ?
                """,
                (key, now, now - THROTTLE_SECONDS),
            )
            return claim.rowcount == 1
    except (SetupError, OSError, sqlite3.Error):
        return False


def report_error(home, error_code, component, hook=None, http_status=None, severity="error"):
    token = ingest_token()
    if not token:
        return False
    if hook not in ("SessionStart", "UserPromptSubmit", "Stop"):
        hook = None
    try:
        scope = digest(ingest_endpoint() + "\0" + token)
    except SetupError:
        return False
    throttle_key = f"{scope}:{error_code}:{component}:{hook or ''}:{http_status or ''}"
    if not should_send(home, throttle_key, time.time()):
        return False
    payload = encode_diagnostic_log(error_code, component, hook, http_status, severity)
    try:
        start_background(Path(__file__).resolve(), payload.decode("utf-8"))
    except OSError:
        return False
    return True


def send_diagnostic(payload):
    token = ingest_token()
    if not token:
        return False
    try:
        validate_token(ingest_endpoint(), token)
        endpoint = diagnostics_endpoint()
        request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": f"{SERVICE_NAME}/{VERSION or 'unknown'}",
            },
        )
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=REQUEST_TIMEOUT) as response:
            response.read(256)
            return 200 <= response.status < 300
    except urllib.error.HTTPError as error:
        if error.fp is not None:
            error.close()
        return False
    except TRANSPORT_ERRORS:
        return False


if __name__ == "__main__" and len(sys.argv) == 2:
    send_diagnostic(sys.argv[1].encode("utf-8"))
