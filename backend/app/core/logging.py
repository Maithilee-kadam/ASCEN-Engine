import logging
import re
import sys
from app.core.config import get_settings

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-_\.=]+", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(
    r"([?&](?:token|access_token|refresh_token|key|api_key)=)[^&\s\"']+",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b")
_KEY_RE = re.compile(
    r"(sk-[A-Za-z0-9\-_]{10,}|hf_[A-Za-z0-9]{10,}|AIza[A-Za-z0-9\-_]{15,}|AQ\.[A-Za-z0-9\-_]{10,}|co-[A-Za-z0-9\-_]{10,})"
)


def redact_secrets(text: str) -> str:
    """Redacts API keys, JWTs, bearer tokens, query tokens, and configured secrets from text."""
    msg = str(text or "")
    msg = _BEARER_RE.sub(r"\1[REDACTED]", msg)
    msg = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", msg)
    msg = _JWT_RE.sub("[REDACTED_JWT]", msg)
    msg = _KEY_RE.sub("[REDACTED_KEY]", msg)
    for secret in get_settings().configured_secret_values():
        if secret and secret in msg:
            msg = msg.replace(secret, "[REDACTED]")
    try:
        from app.security.api_keys import active_dynamic_secret_values
        for secret in active_dynamic_secret_values():
            if secret and secret in msg:
                msg = msg.replace(secret, "[REDACTED]")
    except Exception:
        pass
    return msg


_WIN_USER_HOME_RE = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}[^\\/'\"\s<>|]+", re.IGNORECASE)
_UNIX_USER_HOME_RE = re.compile(r"/(?:home|Users)/[^/'\"\s<>|]+")
_ENV_ASSIGN_RE = re.compile(
    r"(\b(?:[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|REFRESH_TOKEN|PASSWORD|SECRET|TOKEN))\s*[=:]\s*['\"]?)([^'\"\s,;]+)",
    re.IGNORECASE,
)


def redact_url_for_log(path: str, query: str = "") -> str:
    """Formats a request path and query string with sensitive parameters redacted."""
    full = f"{path}?{query}" if query else path
    return redact_secrets(full)


def _redact_traceback_text(text: str) -> str:
    """Redacts secrets, env secret assignments, storage roots, and user home paths from tracebacks."""
    msg = redact_secrets(text)
    msg = _ENV_ASSIGN_RE.sub(r"\1[REDACTED]", msg)
    storage_dir = (get_settings().STORAGE_DIR or "").strip()
    if storage_dir:
        variants = {
            storage_dir,
            storage_dir.replace("\\", "\\\\"),
            storage_dir.replace("\\", "/"),
        }
        for v in sorted(variants, key=len, reverse=True):
            if len(v) >= 4 and v in msg:
                msg = msg.replace(v, "<STORAGE_DIR>")
    msg = _WIN_USER_HOME_RE.sub("<USER_HOME>", msg)
    msg = _UNIX_USER_HOME_RE.sub("<USER_HOME>", msg)
    return msg


class SecretRedactingFormatter(logging.Formatter):
    """Formats log records while redacting secrets and host paths from tracebacks."""

    def formatException(self, ei) -> str:
        return _redact_traceback_text(super().formatException(ei))


class SecretRedactionFilter(logging.Filter):
    """Prevents accidental logging of API keys, JWT tokens, query tokens, or Authorization headers."""

    BEARER_RE = _BEARER_RE
    QUERY_TOKEN_RE = _QUERY_TOKEN_RE
    JWT_RE = _JWT_RE
    KEY_RE = _KEY_RE

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        msg = redact_secrets(rendered)
        if msg != rendered:
            record.msg = msg
            record.args = ()
        if record.exc_text:
            record.exc_text = _redact_traceback_text(record.exc_text)
        return True


def setup_logging() -> logging.Logger:
    settings = get_settings()
    level = logging.DEBUG if settings.DEBUG else logging.INFO

    formatter = SecretRedactingFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    redactor = SecretRedactionFilter()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handler.addFilter(redactor)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)

    # Also redact tokens/JWTs from uvicorn's own WebSocket/access loggers
    for uvicorn_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_log = logging.getLogger(uvicorn_name)
        uv_log.addFilter(redactor)
        for uv_handler in uv_log.handlers:
            uv_handler.addFilter(redactor)

    # Log outbound HTTP provider API hits (redacted via SecretRedactionFilter)
    httpx_log = logging.getLogger("httpx")
    httpx_log.addFilter(redactor)
    httpx_log.setLevel(logging.INFO if settings.LOG_OUTBOUND_HTTP else logging.WARNING)

    # Quiet low-level socket/duplicate access logs
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    return logging.getLogger("ascen_engine")


logger = logging.getLogger("ascen_engine")
