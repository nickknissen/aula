"""Transport-agnostic HTTP client protocol and response types."""

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class HttpRequestError(Exception):
    """Raised when an HTTP request fails with a non-2xx status code."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class AulaRejectedError(HttpRequestError):
    """Raised when Aula answers with a non-zero status code in the response body.

    ``code`` is Aula's backend status code (10 is authorization denied) and
    ``sub_code`` its optional detail code. ``status_code`` stays the HTTP status,
    which can be 200 even though Aula rejected the call.
    """

    def __init__(
        self,
        message: str,
        status_code: int,
        *,
        code: int,
        sub_code: int | None = None,
        api_method: str | None = None,
    ) -> None:
        super().__init__(message, status_code)
        self.code = code
        self.sub_code = sub_code
        self.api_method = api_method


class AulaApiVersionError(HttpRequestError):
    """Raised when every API version tried answers 410 Gone."""

    def __init__(self, message: str, status_code: int = 410) -> None:
        super().__init__(message, status_code)


class AulaResponseError(HttpRequestError):
    """Raised when Aula answers, but not in the shape the client expects."""


class AulaAuthenticationError(HttpRequestError):
    """Raised when authentication fails (401 Unauthorized, 403 Forbidden).

    This error indicates that the current credentials are invalid or have expired.
    Home Assistant integrations should trigger a reauthentication flow when this occurs.
    """

    pass


class AulaLoginRequiredError(AulaAuthenticationError):
    """Raised when stored credentials cannot be used and a new MitID login is needed."""


class AulaRefreshTokenConflictError(AulaAuthenticationError):
    """Raised when another process has rotated the refresh token in the shared token storage."""

    def __init__(
        self,
        message: str = "Another process has used the stored credentials",
        status_code: int = 0,
    ) -> None:
        super().__init__(message, status_code)


class AulaRateLimitError(HttpRequestError):
    """Raised when the API rate limit is exceeded (429 Too Many Requests).

    This error indicates temporary unavailability due to rate limiting.
    Callers should implement exponential backoff before retrying.
    """

    pass


class AulaServerError(HttpRequestError):
    """Raised when the server returns an error (5xx status codes).

    This error indicates a temporary server-side problem.
    Entities should be marked as unavailable, and retries should be attempted.
    """

    pass


class AulaNotFoundError(HttpRequestError):
    """Raised when a resource is not found (404 Not Found).

    This error indicates the requested resource does not exist.
    Retries are not helpful; the caller should skip this resource.
    """

    pass


class AulaSessionExpiredError(AulaAuthenticationError):
    """Raised when the Aula backend reports the session has expired (sub-code 23).

    The session needs to be re-established via a fresh login.
    """

    pass


class AulaStepUpRequiredError(AulaAuthenticationError):
    """Raised when the API requires elevated auth (sub-code 8, Level 3 / MitID).

    The current auth level is insufficient for the requested resource.
    """

    pass


class AulaUserDeactivatedError(AulaAuthenticationError):
    """Raised when the user account is deactivated (sub-code 7)."""

    pass


class AulaInvalidTokenError(AulaAuthenticationError):
    """Raised when the API reports an invalid access token (sub-code 9).

    A token refresh and retry may resolve this.
    """

    pass


class ProviderAuthenticationError(HttpRequestError):
    """Raised when a widget provider refuses the request (401 Unauthorized, 403 Forbidden).

    The Aula session is unaffected: treat the widget as unavailable instead of
    logging in again.
    """

    def __init__(self, message: str, status_code: int, *, widget_id: str) -> None:
        super().__init__(message, status_code)
        self.widget_id = widget_id


class ProviderRejectedError(HttpRequestError):
    """Raised when a widget provider answers with a 4xx that has no error class of its own.

    ``provider_message`` is the provider's own explanation, when it sent one. It can hold the
    guardian's UniLogin, so it is not part of the error text.
    """

    def __init__(
        self,
        message: str,
        status_code: int,
        *,
        widget_id: str,
        provider_message: str | None = None,
    ) -> None:
        super().__init__(message, status_code)
        self.widget_id = widget_id
        self.provider_message = provider_message


class ProviderLoginRequiredError(ProviderRejectedError):
    """Raised when the guardian has to log in at the widget provider once.

    The Aula session is unaffected, and a new Aula login does not help.
    """


class AulaConnectionError(HttpRequestError):
    """Raised when a network connection error occurs (timeout, network unreachable, etc).

    This error indicates a transient network problem.
    Entities should be marked as unavailable, and retries should be attempted with backoff.
    """

    def __init__(self, message: str, status_code: int = 0) -> None:
        """Initialize connection error with optional status code (0 for network errors)."""
        super().__init__(message, status_code)


class DownloadTooLargeError(Exception):
    """Raised when a download is larger than the ``max_bytes`` the caller allowed."""

    def __init__(self, message: str, *, max_bytes: int) -> None:
        super().__init__(message)
        self.max_bytes = max_bytes


@dataclass
class HttpResponse:
    """Transport-agnostic HTTP response with pre-parsed JSON data.

    Implementations should parse JSON eagerly so that .json() is always sync.
    """

    status_code: int
    data: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    text: str = ""
    url: str = ""

    def json(self) -> Any:
        """Return pre-parsed JSON data."""
        return self.data

    def raise_for_status(self) -> None:
        """Raise appropriate exception if the response status is 4xx or 5xx.

        Raises:
            AulaAuthenticationError: For 401 or 403 status codes
            AulaRateLimitError: For 429 status code
            AulaServerError: For 5xx status codes
            AulaNotFoundError: For 404 status code
            HttpRequestError: For other 4xx status codes
        """
        if self.status_code >= 400:
            if self.status_code == 401 or self.status_code == 403:
                raise AulaAuthenticationError(
                    f"HTTP {self.status_code}",
                    status_code=self.status_code,
                )
            elif self.status_code == 429:
                raise AulaRateLimitError(
                    f"HTTP {self.status_code}",
                    status_code=self.status_code,
                )
            elif self.status_code == 404:
                raise AulaNotFoundError(
                    f"HTTP {self.status_code}",
                    status_code=self.status_code,
                )
            elif self.status_code >= 500:
                raise AulaServerError(
                    f"HTTP {self.status_code}",
                    status_code=self.status_code,
                )
            else:
                raise HttpRequestError(
                    f"HTTP {self.status_code}",
                    status_code=self.status_code,
                )


@runtime_checkable
class HttpClient(Protocol):
    """Protocol for HTTP transport backends.

    Implementations must parse JSON eagerly in request() and return it
    via HttpResponse.data so that callers can use .json() synchronously.
    """

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        data: Any | None = None,
    ) -> HttpResponse: ...

    async def download_bytes(self, url: str, *, max_bytes: int | None = None) -> bytes: ...

    def get_cookie(self, name: str) -> str | None:
        """Read a cookie value by name from the underlying session.

        Returns None by default. Implementations backed by a cookie-aware
        HTTP client (e.g. httpx) should override this.
        """
        return None

    def reset_cookies(self, cookies: dict[str, str]) -> None:
        """Replace every Aula cookie with ``cookies``.

        Optional. Without it, a refreshed client that Aula refuses cannot start a new session.
        """
        ...

    async def close(self) -> None: ...
