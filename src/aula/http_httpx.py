"""httpx-based implementation of the HttpClient protocol."""

from typing import Any

import httpx

from .const import AULA_COOKIE_DOMAIN, USER_AGENT
from .http import AulaConnectionError, DownloadTooLargeError, HttpRequestError, HttpResponse
from .utils.diagnostics import credential_logger

credential_logger("httpx")


def _connection_error(url: str, err: httpx.TransportError) -> AulaConnectionError:
    return AulaConnectionError(
        f"Could not reach {httpx.URL(url).host}: {str(err) or type(err).__name__}"
    )


def _aula_cookies(cookies: dict[str, str]) -> httpx.Cookies:
    scoped = httpx.Cookies()
    for name, value in cookies.items():
        scoped.set(name, value, domain=AULA_COOKIE_DOMAIN)
    return scoped


def _is_aula_domain(domain: str) -> bool:
    return f".{domain.lstrip('.')}".endswith(AULA_COOKIE_DOMAIN)


async def _read_at_most(response: httpx.Response, max_bytes: int) -> bytes:
    too_large = DownloadTooLargeError(
        f"Download from {response.url.host} is larger than {max_bytes} bytes",
        max_bytes=max_bytes,
    )
    content_length = response.headers.get("Content-Length", "")
    if content_length.isdigit() and int(content_length) > max_bytes:
        raise too_large
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > max_bytes:
            raise too_large
    return bytes(body)


class HttpxHttpClient:
    """HttpClient implementation backed by httpx.AsyncClient.

    Args:
        cookies: Optional Aula session cookies to set on a new internal client.
            They are sent to aula.dk hosts only.
        httpx_client: Optional pre-configured ``httpx.AsyncClient``.  When
            provided, the caller retains ownership and must close it.
            The *cookies* parameter is ignored when *httpx_client* is given.
    """

    def __init__(
        self,
        cookies: dict[str, str] | None = None,
        httpx_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = httpx_client is None
        self._client = httpx_client or httpx.AsyncClient(
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
            cookies=_aula_cookies(cookies or {}),
            timeout=httpx.Timeout(30.0, read=60.0),
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        data: Any | None = None,
    ) -> HttpResponse:
        try:
            data_arg = {} if data is None else {"data": data}
            response = await self._client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json,
                **data_arg,
            )
        except httpx.TransportError as err:
            raise _connection_error(url, err) from err
        try:
            body = response.json()
        except ValueError, UnicodeDecodeError:
            body = None
        return HttpResponse(
            status_code=response.status_code,
            data=body,
            headers=dict(response.headers),
            text=response.text,
            url=str(response.url),
        )

    async def download_bytes(self, url: str, *, max_bytes: int | None = None) -> bytes:
        try:
            async with self._client.stream(
                "GET", url, timeout=httpx.Timeout(30.0, read=120.0)
            ) as response:
                if not response.is_success:
                    raise HttpRequestError(
                        f"Download from {response.url.host} failed with HTTP "
                        f"{response.status_code}",
                        response.status_code,
                    )
                if max_bytes is None:
                    return await response.aread()
                return await _read_at_most(response, max_bytes)
        except httpx.TransportError as err:
            raise _connection_error(url, err) from err

    def get_cookie(self, name: str) -> str | None:
        """Read a cookie from the underlying httpx session."""
        return self._client.cookies.get(name)

    def reset_cookies(self, cookies: dict[str, str]) -> None:
        """Replace every aula.dk cookie with ``cookies``; cookies for other hosts stay."""
        jar = _aula_cookies(cookies)
        for cookie in self._client.cookies.jar:
            if not _is_aula_domain(cookie.domain):
                jar.jar.set_cookie(cookie)
        self._client.cookies = jar

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
