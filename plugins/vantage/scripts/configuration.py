from contextlib import contextmanager
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request


INGEST = "https://ingest.vantage.sh"
CLASSIFIER = "https://api.vantage.sh/plugins/classifier"
CLASSIFIER_TOKEN_ENV = "VANTAGE_CLASSIFIER_TOKEN"
MAX_DOCUMENT_BYTES = 256 * 1024
SAFE_TOKEN = re.compile(r"[A-Za-z0-9._-]{16,2048}", re.ASCII)


class SetupError(Exception):
    pass


class VantageHTTPError(SetupError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"Vantage returned HTTP {code}.")


def claude_home():
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser().resolve() if configured else Path.home() / ".claude"


def private_dir(home):
    directory = home / "vantage"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise SetupError("The Vantage state path must be a directory.")
    if os.name != "nt":
        directory.chmod(0o700)
    return directory


@contextmanager
def settings_lock(home):
    path = private_dir(home) / "settings-lock.sqlite3"
    if path.is_symlink():
        raise SetupError("The Vantage settings lock must be a regular file.")
    connection = sqlite3.connect(str(path), timeout=2)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            yield
    finally:
        connection.close()


def write_private_text(path, value):
    if path.is_symlink():
        raise SetupError("The settings file is a symlink. Configure its target directly.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".vantage-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as error:
        raise SetupError(f"{path.name} must contain valid JSON.") from error
    if not isinstance(value, dict):
        raise SetupError(f"{path.name} must contain a JSON object.")
    return value


def write_json(path, value):
    write_private_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def token_ok(token, prefix):
    return isinstance(token, str) and token.startswith(prefix) and SAFE_TOKEN.fullmatch(token)


def read_token(label, prefix):
    if not sys.stdin.isatty():
        raise SetupError("Run setup in an interactive terminal to enter the token privately.")
    token = getpass.getpass(f"{label}: ").strip()
    if not token_ok(token, prefix):
        raise SetupError(f"Expected a Vantage token starting with {prefix}.")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def get_json(url, token):
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=4) as response:
            body = response.read(MAX_DOCUMENT_BYTES + 1)
        if len(body) > MAX_DOCUMENT_BYTES:
            raise SetupError("Vantage returned a response that was too large.")
        result = json.loads(body)
    except urllib.error.HTTPError as error:
        error.close()
        raise VantageHTTPError(error.code) from None
    except (OSError, ValueError) as error:
        raise SetupError("Could not read the Vantage response.") from error
    if not isinstance(result, dict):
        raise SetupError("Vantage returned an unexpected response.")
    return result


def telemetry_env(token):
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_TRACES_EXPORTER": "none",
        "ENABLE_BETA_TRACING_DETAILED": "0",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{INGEST}/v1/logs",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS": f"authorization=Bearer {token}",
        "OTEL_LOG_USER_PROMPTS": "0",
        "OTEL_LOG_TOOL_DETAILS": "0",
        "OTEL_LOG_TOOL_CONTENT": "0",
        "OTEL_LOG_RAW_API_BODIES": "0",
        "OTEL_LOG_ASSISTANT_RESPONSES": "0",
    }


def settings_and_env(home):
    path = home / "settings.json"
    if path.is_symlink():
        raise SetupError("settings.json is a symlink. Configure its target directly.")
    settings = read_json(path)
    env = settings.get("env", {})
    if not isinstance(env, dict):
        raise SetupError("The env field in settings.json must be a JSON object.")
    return path, settings, env.copy()


def owns(ownership, key, value):
    fingerprints = ownership.get(key)
    return (
        isinstance(value, str)
        and isinstance(fingerprints, list)
        and digest(value) in fingerprints
    )


def configure_telemetry(home, token):
    if not token_ok(token, "vntg_ti_"):
        raise SetupError("Expected a Vantage ingest token.")
    receipt = private_dir(home) / "managed-settings.json"
    ownership = read_json(receipt)
    path, settings, current_env = settings_and_env(home)
    desired = telemetry_env(token)
    inherited_endpoint = current_env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if inherited_endpoint is not None and inherited_endpoint not in (INGEST, f"{INGEST}/v1/logs"):
        raise SetupError("Settings already specify another OpenTelemetry destination.")
    previous_header = current_env.get("OTEL_EXPORTER_OTLP_HEADERS")
    if previous_header and previous_header != desired["OTEL_EXPORTER_OTLP_LOGS_HEADERS"]:
        raise SetupError("Settings already specify shared OpenTelemetry headers.")
    conflicts = [
        key for key, value in desired.items()
        if key in current_env and current_env[key] != value and not owns(ownership, key, current_env[key])
    ]
    if conflicts:
        raise SetupError("Review the existing settings before connecting: " + ", ".join(conflicts) + ".")
    verified = get_json(f"{INGEST}/v1/token/validate", token)
    if verified.get("ok") is not True or verified.get("provider") != "claude_code":
        raise SetupError("Use an ingest token created for the Claude OpenTelemetry feed.")

    managed = {}
    recovery = {}
    for key, value in desired.items():
        previous = current_env.get(key)
        if key not in current_env or owns(ownership, key, previous):
            managed[key] = [digest(value)]
            recovery[key] = managed[key].copy()
            if previous is not None and previous != value:
                recovery[key].append(digest(previous))
    if any(current_env.get(key) != value for key, value in desired.items()):
        write_json(receipt, recovery)
        settings["env"] = current_env | desired
        write_json(path, settings)
    write_json(receipt, managed)


def disconnect_telemetry(home):
    receipt = private_dir(home) / "managed-settings.json"
    ownership = read_json(receipt)
    path, settings, current_env = settings_and_env(home)
    owned = [key for key, value in current_env.items() if owns(ownership, key, value)]
    if owned:
        for key in owned:
            del current_env[key]
        settings["env"] = current_env
        write_json(path, settings)
    receipt.unlink(missing_ok=True)
    return len(owned)


def classifier_token(home):
    configured = os.environ.get(CLASSIFIER_TOKEN_ENV)
    if configured is not None:
        return configured.strip()
    try:
        return (private_dir(home) / "classifier-token").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def classifier_state(home):
    token = classifier_token(home)
    if not token_ok(token, "vntg_cr_"):
        return None
    cache = read_json(private_dir(home) / "classifier.json")
    if cache.get("credential") != digest(token) or not isinstance(cache.get("markdown"), str):
        return None
    return cache


def refresh_classifier(home, token=None):
    connecting = token is not None
    if connecting and CLASSIFIER_TOKEN_ENV in os.environ:
        raise SetupError(f"{CLASSIFIER_TOKEN_ENV} already configures the classifier for this session.")
    if not connecting:
        token = classifier_token(home)
        if not token:
            return
    if not token_ok(token, "vntg_cr_"):
        raise SetupError("Expected a Vantage classifier read token.")
    state = private_dir(home)
    cache = state / "classifier.json"
    try:
        markdown = get_json(CLASSIFIER, token).get("classifier_markdown")
    except VantageHTTPError as error:
        if error.code == 401 and read_json(cache).get("credential") == digest(token):
            cache.unlink(missing_ok=True)
        raise
    if not isinstance(markdown, str) or not markdown.strip():
        raise SetupError("Vantage returned an empty classifier document.")
    write_json(cache, {"credential": digest(token), "markdown": markdown})
    if connecting:
        write_private_text(state / "classifier-token", token + "\n")


def status(home):
    _, _, current_env = settings_and_env(home)
    state = home / "vantage"
    ownership = read_json(state / "managed-settings.json")
    return {
        "native_logs": current_env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") == f"{INGEST}/v1/logs"
        and current_env.get("OTEL_LOGS_EXPORTER") == "otlp"
        and current_env.get("CLAUDE_CODE_ENABLE_TELEMETRY") == "1",
        "managed_settings": any(owns(ownership, key, value) for key, value in current_env.items()),
        "classifier_cached": classifier_state(home) is not None,
        "classifier_reporting": "local",
    }
