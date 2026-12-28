import io
import logging
import sys

from app.core.config import get_settings
from app.core.logging import (
    SecretRedactingFormatter,
    SecretRedactionFilter,
    setup_logging,
)


def _failing_helper_for_traceback_test(detail: str) -> None:
    raise RuntimeError(f"boom_source_marker: {detail}")


def _capture_setup_logging_output(monkeypatch, fn) -> str:
    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    uvicorn_state = {
        name: (
            list(logging.getLogger(name).filters),
            {h: list(h.filters) for h in logging.getLogger(name).handlers},
        )
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access")
    }
    buf = io.StringIO()
    try:
        log = setup_logging()
        assert len(root.handlers) == 1
        handler = root.handlers[0]
        assert isinstance(handler.formatter, SecretRedactingFormatter)
        monkeypatch.setattr(handler, "stream", buf)
        fn(log)
        return buf.getvalue()
    finally:
        root.handlers[:] = orig_handlers
        root.setLevel(orig_level)
        for name, (filters, handler_filters) in uvicorn_state.items():
            uv_log = logging.getLogger(name)
            uv_log.filters[:] = filters
            for h, h_filters in handler_filters.items():
                h.filters[:] = h_filters


def test_logger_exception_prints_type_message_and_source_line(monkeypatch):
    def _emit(log: logging.Logger) -> None:
        try:
            _failing_helper_for_traceback_test("expected_failure_detail")
        except RuntimeError:
            log.exception("Unhandled operation error")

    output = _capture_setup_logging_output(monkeypatch, _emit)
    assert "Unhandled operation error" in output
    assert "Traceback (most recent call last):" in output
    assert "_failing_helper_for_traceback_test" in output
    assert 'raise RuntimeError(f"boom_source_marker: {detail}")' in output
    assert "RuntimeError: boom_source_marker: expected_failure_detail" in output


def test_logger_exception_redacts_secrets_and_paths_in_traceback(monkeypatch):
    settings = get_settings()
    configured_secret = "configured_test_secret_987654321"
    storage_root = r"S:\Ascensify\fake_storage_root"
    monkeypatch.setattr(settings, "STORAGE_DIR", storage_root)
    monkeypatch.setattr(
        type(settings),
        "configured_secret_values",
        lambda _self: [configured_secret],
    )

    api_key = "sk-proj-TestOpenAIKey1234567890"
    gemini_key = "AIzaSyTestGeminiKey1234567890123"
    hf_key = "hf_TestHuggingFaceToken123456"
    cohere_key = "co-TestCohereToken123456"
    jwt_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMSJ9.FakeSignatureValue99"
    bearer_secret = "OpaqueBearerSecretTokenValue77"
    win_home = r"C:\Users\Alice\project\app.py"
    unix_home = "/home/bob/project/app.py"

    def _emit(log: logging.Logger) -> None:
        try:
            _failing_helper_for_traceback_test(
                f"openai={api_key} gemini={gemini_key} hf={hf_key} cohere={cohere_key} "
                f"jwt={jwt_token} auth=Bearer {bearer_secret} "
                f"cfg={configured_secret} API_SECRET=inline_env_secret "
                f"storage={storage_root}\\ws\\file.py win={win_home} unix={unix_home}"
            )
        except RuntimeError:
            log.exception(
                "Request failed with Authorization: Bearer %s and key=%s",
                bearer_secret,
                api_key,
            )

    output = _capture_setup_logging_output(monkeypatch, _emit)
    assert "Traceback (most recent call last):" in output
    assert "RuntimeError: boom_source_marker:" in output
    assert "_failing_helper_for_traceback_test" in output

    for sensitive in (
        api_key,
        gemini_key,
        hf_key,
        cohere_key,
        jwt_token,
        "FakeSignatureValue99",
        bearer_secret,
        configured_secret,
        "inline_env_secret",
        storage_root,
        r"C:\Users\Alice",
        "/home/bob",
    ):
        assert sensitive not in output

    assert "[REDACTED_KEY]" in output
    assert "[REDACTED_JWT]" in output
    assert "Bearer [REDACTED]" in output
    assert "<STORAGE_DIR>" in output
    assert "<USER_HOME>" in output


def test_filter_preserves_exc_info_and_redacts_normal_message():
    redactor = SecretRedactionFilter()
    api_key = "sk-FilterTestKey1234567890"
    jwt_token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.FilterSig12345"

    try:
        raise ValueError(f"inner error {api_key}")
    except ValueError:
        exc_info = sys.exc_info()
        record = logging.LogRecord(
            name="ascen_engine",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Outer message key=%s token=%s",
            args=(api_key, jwt_token),
            exc_info=exc_info,
        )
        assert redactor.filter(record) is True
        assert record.exc_info is exc_info
        assert record.exc_text is None
        rendered = record.getMessage()
        assert api_key not in rendered
        assert jwt_token not in rendered
        assert "[REDACTED_KEY]" in rendered
        assert "[REDACTED_JWT]" in rendered


def test_filter_redacts_prepopulated_exc_text():
    redactor = SecretRedactionFilter()
    secret_key = "AIzaSyPrePopulatedSecret1234567890"
    record = logging.LogRecord(
        name="ascen_engine",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Preformatted traceback",
        args=(),
        exc_info=None,
    )
    record.exc_text = (
        "Traceback (most recent call last):\n"
        f"RuntimeError: leaked {secret_key} in C:\\Users\\Charlie\\secret.py"
    )
    assert redactor.filter(record) is True
    assert secret_key not in record.exc_text
    assert r"C:\Users\Charlie" not in record.exc_text
    assert "[REDACTED_KEY]" in record.exc_text
    assert "<USER_HOME>" in record.exc_text
