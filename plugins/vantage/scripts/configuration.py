from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit


DEFAULT_INGEST_ENDPOINT = "https://ingest.vantage.sh/v1/logs"
DEFAULT_CLASSIFIER_ENDPOINT = "https://api.vantage.sh/plugins/classifier"
INGEST_ENDPOINT_ENV = "VANTAGE_CLAUDE_INGEST_ENDPOINT"
CLASSIFIER_ENDPOINT_ENV = "VANTAGE_CLASSIFIER_ENDPOINT"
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


def endpoint(variable, default):
    value = os.environ.get(variable, default)
    try:
        if any(character.isspace() for character in value) or "\\" in value:
            raise ValueError
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.fragment:
            raise ValueError
        if parsed.port == 0:
            raise ValueError
        if parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            return value
    except ValueError:
        pass
    raise SetupError(f"{variable} must be an HTTPS or loopback HTTP URL without user credentials.")


def ingest_endpoint():
    url = urlsplit(endpoint(INGEST_ENDPOINT_ENV, DEFAULT_INGEST_ENDPOINT))
    if url.path in ("", "/"):
        url = url._replace(path="/v1/logs")
    return urlunsplit(url)


def classifier_endpoint():
    return endpoint(CLASSIFIER_ENDPOINT_ENV, DEFAULT_CLASSIFIER_ENDPOINT)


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
        if error.fp is not None:
            error.close()
        raise VantageHTTPError(error.code) from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SetupError("Could not read the Vantage response.") from error
    if not isinstance(result, dict):
        raise SetupError("Vantage returned an unexpected response.")
    return result


def classifier_token():
    return os.environ.get(CLASSIFIER_TOKEN_ENV, "").strip()


def classifier_identity(token, destination):
    return digest(destination + "\0" + token)


def classifier_state(home):
    token = classifier_token()
    if token_ok(token, "vntg_cr_"):
        try:
            cache = read_json(home / "vantage" / "classifier.json")
            markdown = cache.get("markdown")
            if (
                cache.get("credential") == classifier_identity(token, classifier_endpoint())
                and isinstance(markdown, str) and markdown.strip()
            ):
                return cache
        except (SetupError, OSError):
            pass
    return None


def refresh_classifier(home):
    token = classifier_token()
    if not token_ok(token, "vntg_cr_"):
        return
    cache = private_dir(home) / "classifier.json"
    try:
        destination = classifier_endpoint()
        identity = classifier_identity(token, destination)
        markdown = get_json(destination, token).get("classifier_markdown")
        if not isinstance(markdown, str) or not markdown.strip():
            raise SetupError("Vantage returned an empty classifier document.")
    except (SetupError, OSError) as error:
        cache.unlink(missing_ok=True)
        from diagnostics import report_error

        report_error(
            home,
            "classifier_fetch_failed",
            "configuration",
            hook="SessionStart",
            http_status=error.code if isinstance(error, VantageHTTPError) else None,
        )
        return
    write_json(cache, {"credential": identity, "markdown": markdown})
