import logging
import re
import sys
from app.core.config import get_settings


class SecretRedactionFilter(logging.Filter):
    """Prevents accidental logging of API keys, JWT tokens, query tokens, or Authorization headers."""

    BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-_\.=]+", re.IGNORECASE)
    QUERY_TOKEN_RE = re.compile(
        r"([?&](?:token|access_token|refresh_token|key|api_key)=)[^&\s\"']+",
        re.IGNORECASE,
    )
    JWT_RE = re.compile(r"\beyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\b")
    KEY_RE = re.compile(
        r"(sk-[A-Za-z0-9\-_]{10,}|hf_[A-Za-z0-9]{10,}|AIza[A-Za-z0-9\-_]{15,}|AQ\.[A-Za-z0-9\-_]{10,}|co-[A-Za-z0-9\-_]{10,})"
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        msg = self.BEARER_RE.sub(r"\1[REDACTED]", rendered)
        msg = self.QUERY_TOKEN_RE.sub(r"\1[REDACTED]", msg)
        msg = self.JWT_RE.sub("[REDACTED_JWT]", msg)
        msg = self.KEY_RE.sub("[REDACTED_KEY]", msg)
        for secret in get_settings().configured_secret_values():
            if secret in msg:
                msg = msg.replace(secret, "[REDACTED]")
        try:
            from app.security.api_keys import active_dynamic_secret_values
            for secret in active_dynamic_secret_values():
                if secret in msg:
                    msg = msg.replace(secret, "[REDACTED]")
        except Exception:
            pass
        if msg != rendered:
            record.msg = msg
            record.args = ()
        return True


def setup_logging() -> logging.Logger:
    settings = get_settings()
    level = logging.DEBUG if settings.DEBUG else logging.INFO

    formatter = logging.Formatter(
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

    # Quiet noisy loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    return logging.getLogger("ascen_engine")


logger = logging.getLogger("ascen_engine")
