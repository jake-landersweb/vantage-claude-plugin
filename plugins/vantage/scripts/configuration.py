import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

DEFAULT_INGEST_ENDPOINT = "https://ingest.vantage.sh/v1/logs"
DEFAULT_CLASSIFIER_ENDPOINT = "https://api.vantage.sh/plugins/classifier"
INGEST_ENDPOINT_ENV = "VANTAGE_CLAUDE_INGEST_ENDPOINT"
CLASSIFIER_ENDPOINT_ENV = "VANTAGE_CLASSIFIER_ENDPOINT"
INGEST_TOKEN_ENV = "VANTAGE_CLAUDE_INGEST_TOKEN"
CLASSIFIER_TOKEN_ENV = "VANTAGE_CLASSIFIER_TOKEN"
MAX_DOCUMENT_BYTES = 256 * 1024
SAFE_TOKEN = re.compile(r"[A-Za-z0-9._-]{16,2048}", re.ASCII)


class SetupError(Exception):
    pass


class VantageHTTPError(SetupError):
    def __init__(self, code, reason=None):
        self.code = code
        self.reason = reason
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
            host = parsed.hostname.lower()
            authority = f"[{host}]" if ":" in host else host
            if parsed.port and parsed.port != {"https": 443, "http": 80}[parsed.scheme]:
                authority += f":{parsed.port}"
            if parsed.query:
                raise ValueError
            return urlunsplit((parsed.scheme, authority, parsed.path, "", ""))
    except ValueError:
        pass
    raise SetupError(f"{variable} must be an HTTPS or loopback HTTP URL without user credentials.")


def ingest_endpoint():
    url = urlsplit(endpoint(INGEST_ENDPOINT_ENV, DEFAULT_INGEST_ENDPOINT))
    path = url.path.rstrip("/")
    url = url._replace(path=path if path.endswith("/v1/logs") else path + "/v1/logs")
    return urlunsplit(url)


def classifier_endpoint():
    return endpoint(CLASSIFIER_ENDPOINT_ENV, DEFAULT_CLASSIFIER_ENDPOINT)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def get_json(url, token, etag=None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=2) as response:
            body = response.read(MAX_DOCUMENT_BYTES + 1)
            etag = response.headers.get("ETag")
        if len(body) > MAX_DOCUMENT_BYTES:
            raise SetupError("Vantage returned a response that was too large.")
        result = json.loads(body)
    except urllib.error.HTTPError as error:
        try:
            if error.code == 304:
                return None, etag
            reason = None
            if error.code in (401, 403) and error.fp is not None:
                try:
                    detail = json.loads(error.read(4096))
                    if isinstance(detail, dict) and detail.get("reason") in ("expired", "revoked"):
                        reason = detail["reason"]
                except (OSError, ValueError, http.client.HTTPException):
                    pass
        finally:
            if error.fp is not None:
                error.close()
        raise VantageHTTPError(error.code, reason) from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SetupError("Could not read the Vantage response.") from error
    if not isinstance(result, dict):
        raise SetupError("Vantage returned an unexpected response.")
    return result, etag


def ingest_token():
    token = os.environ.get(INGEST_TOKEN_ENV)
    return token if token_ok(token, "vntg_ti_") else None


@dataclass(frozen=True)
class Identity:
    endpoint: str
    token: str
    fingerprint: str
    account: str = ""
    reason: str = ""
    expires_at: str = ""

    @property
    def provisional_scope(self):
        return "pending:" + self.fingerprint

    @property
    def scope(self):
        if self.account:
            return digest(self.endpoint + "\0" + self.account)
        return self.provisional_scope


def validate_token(destination, token):
    logs_path = "/v1/logs"
    origin = destination[: -len(logs_path)] if destination.endswith(logs_path) else destination
    url = origin + "/v1/token/validate"
    result, _ = get_json(url, token)
    if not result or result.get("ok") is not True:
        raise SetupError("Vantage could not validate the managed token.")
    account = result.get("account")
    if not isinstance(account, str) or not account.strip():
        raise SetupError("Vantage did not return an account.")
    if result.get("kind") != "organization":
        raise VantageHTTPError(403, "requires an organization token")
    tools = result.get("enabled_tools") or []
    if not isinstance(tools, list):
        raise SetupError("Vantage returned unexpected enabled tools.")
    if "claude_code" not in tools and (tools or result.get("provider") != "claude_code"):
        raise VantageHTTPError(403, "is disabled for Claude Code")
    expires_at = result.get("expires_at")
    return account, expires_at if isinstance(expires_at, str) else ""


def report_classifier_failure(home, hook, error):
    from diagnostics import report_error

    report_error(
        home,
        "classifier_fetch_failed",
        "configuration",
        hook=hook,
        http_status=error.code if isinstance(error, VantageHTTPError) else None,
    )


def classifier_state(home, connection, identity, hook):
    try:
        destination = classifier_endpoint()
    except SetupError:
        return {}
    cache = connection.execute(
        """SELECT etag, document, checked_at FROM classifiers WHERE scope = ? AND endpoint = ?""",
        (identity.scope, destination),
    ).fetchone()
    if identity.reason and identity.reason != "unavailable":
        return {}
    if not identity.account:
        return {}
    now = time.time()
    if hook != "SessionStart" and cache and cache["checked_at"] > now - 300:
        return json.loads(cache["document"])

    etag = cache["etag"] if cache else None
    try:
        document, etag = get_json(destination, identity.token, etag)
    except VantageHTTPError as error:
        fallback = os.environ.get(CLASSIFIER_TOKEN_ENV, "").strip()
        if error.code not in (401, 403, 404):
            report_classifier_failure(home, hook, error)
            return json.loads(cache["document"]) if cache else {}
        if not token_ok(fallback, "vntg_cr_"):
            report_classifier_failure(home, hook, error)
            document = {}
        else:
            try:
                # A legacy endpoint may return only classifier_markdown.
                document, _ = get_json(destination, fallback)
                if document is None:
                    return {}
                # Legacy responses do not identify their account.
                document["commit_message_policy"] = "none"
                etag = None
            except SetupError as fallback_error:
                report_classifier_failure(home, hook, fallback_error)
                return {}
    except SetupError as error:
        report_classifier_failure(home, hook, error)
        return json.loads(cache["document"]) if cache else {}

    if document is None:
        if not cache:
            return {}
        document = json.loads(cache["document"])
    policy = document.get("commit_message_policy")
    document["commit_message_policy"] = policy if policy in ("full", "tickets_only") else "none"
    with connection:
        connection.execute(
            "INSERT OR REPLACE INTO classifiers VALUES (?, ?, ?, ?, ?)",
            (identity.scope, destination, etag, json.dumps(document), now),
        )
    return document
