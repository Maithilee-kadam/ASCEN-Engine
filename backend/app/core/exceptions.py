from typing import Any, Optional


class AscenException(Exception):
    """Base exception carrying a safe, user-facing error message."""

    def __init__(
        self,
        message: str,
        status_code: int = 500,
        error_code: str = "internal_error",
        internal_detail: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.internal_detail = internal_detail or message
        self.metadata = metadata or {}


class ConfigurationError(AscenException):
    """Raised when required external API credentials are missing."""

    def __init__(
        self,
        message: str = (
            "The AI service is not configured yet. Please set the required "
            "API credentials in the backend environment file and try again."
        ),
        internal_detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status_code=503,
            error_code="service_not_configured",
            internal_detail=internal_detail,
        )


class ProviderError(AscenException):
    """Raised when an upstream hosted AI provider returns an error."""

    def __init__(
        self,
        message: str = "The AI service encountered an error while processing your request.",
        status_code: int = 502,
        error_code: str = "provider_error",
        internal_detail: Optional[str] = None,
        retryable: bool = True,
    ):
        super().__init__(
            message=message,
            status_code=status_code,
            error_code=error_code,
            internal_detail=internal_detail,
        )
        self.retryable = retryable


class ProviderTimeoutError(ProviderError):
    def __init__(self, internal_detail: Optional[str] = None):
        super().__init__(
            message="The request took too long to complete. Please try again.",
            status_code=504,
            error_code="provider_timeout",
            internal_detail=internal_detail,
            retryable=True,
        )


class ProviderRateLimitError(ProviderError):
    def __init__(
        self,
        internal_detail: Optional[str] = None,
        *,
        is_daily_quota: bool = False,
        reset_after_seconds: Optional[float] = None,
        scope_provider: bool = False,
        limit: Optional[int] = None,
        remaining: Optional[int] = None,
    ):
        user_msg = (
            "The daily free usage allowance for this AI service has been reached. "
            "No paid services were used."
            if is_daily_quota
            else "Service capacity is temporarily busy. Please try again shortly."
        )
        super().__init__(
            message=user_msg,
            status_code=429,
            error_code="daily_quota_exhausted" if is_daily_quota else "rate_limited",
            internal_detail=internal_detail,
            retryable=False,
        )
        self.is_daily_quota = is_daily_quota
        self.reset_after_seconds = reset_after_seconds
        self.scope_provider = scope_provider
        self.limit = limit
        self.remaining = remaining


class QuotaExhaustedError(AscenException):
    def __init__(
        self,
        message: str = (
            "The available usage allowance for this capability has been reached for today. "
            "No paid services were used. Please try again tomorrow."
        ),
        internal_detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status_code=429,
            error_code="quota_exhausted",
            internal_detail=internal_detail,
        )


class BudgetExceededError(AscenException):
    """Raised before a provider call when a configured task or daily token/turn budget is exceeded."""

    def __init__(
        self,
        message: str,
        *,
        budget_type: str,
        limit: int,
        used: int,
        internal_detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status_code=429,
            error_code="budget_exceeded",
            internal_detail=internal_detail or message,
            metadata={"budget_type": budget_type, "limit": int(limit), "used": int(used)},
        )
        self.budget_type = budget_type
        self.limit = int(limit)
        self.used = int(used)


class AllProvidersFailedError(AscenException):
    def __init__(
        self,
        message: str = (
            "Unable to complete your request right now because all available AI services "
            "could not be reached. Please try again shortly."
        ),
        internal_detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status_code=503,
            error_code="all_providers_failed",
            internal_detail=internal_detail,
        )


class TaskCancelledError(AscenException):
    def __init__(self, message: str = "This task was cancelled before completion."):
        super().__init__(
            message=message,
            status_code=499,
            error_code="task_cancelled",
        )


class AuthenticationError(AscenException):
    def __init__(self, message: str = "Authentication required or credentials are invalid."):
        super().__init__(
            message=message,
            status_code=401,
            error_code="unauthorized",
        )


class AuthorizationError(AscenException):
    def __init__(self, message: str = "Administrator access is required for this action."):
        super().__init__(
            message=message,
            status_code=403,
            error_code="forbidden",
        )


class NotFoundError(AscenException):
    def __init__(self, message: str = "The requested resource was not found."):
        super().__init__(
            message=message,
            status_code=404,
            error_code="not_found",
        )


class ValidationError(AscenException):
    def __init__(self, message: str = "The submitted input is invalid."):
        super().__init__(
            message=message,
            status_code=400,
            error_code="validation_error",
        )


class ApprovalRequiredError(AscenException):
    def __init__(self, message: str = "This action requires your approval before executing."):
        super().__init__(
            message=message,
            status_code=409,
            error_code="approval_required",
        )
