import logging
import time
from typing import Any

from ..http import (
    HttpClient,
    HttpResponse,
    ProviderAuthenticationError,
    ProviderRejectedError,
)
from ..utils.diagnostics import compact_payload_for_log, credential_logger

_LOGGER = credential_logger(__name__)


class ProviderTransport:
    """Sends requests to widget providers, outside the Aula session.

    It never retries and never refreshes the Aula session (docs/adr/0001). The
    caller mints the widget token and puts it in whichever header its provider
    reads.
    """

    def __init__(self, http_client: HttpClient) -> None:
        self._http = http_client

    async def send(
        self,
        widget_id: str,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: object | None = None,
    ) -> Any:
        """Send one request and return its JSON body, or ``None`` when it has none.

        Raises :class:`ProviderAuthenticationError` on 401 and 403, the usual
        errors on 404, 429 and 5xx, and :class:`ProviderRejectedError` on any
        other 4xx.
        """
        start = time.monotonic()
        resp = await self._http.request(method, url, headers=headers, params=params, json=json)
        _LOGGER.debug(
            "%s %s widget=%s -> %d (%.2fs)",
            method.upper(),
            url.split("?")[0],
            widget_id,
            resp.status_code,
            time.monotonic() - start,
        )
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("Response widget=%s: %s", widget_id, compact_payload_for_log(resp.json()))

        self._raise_for_refusal(widget_id, resp)
        return resp.json()

    async def post_form(
        self,
        widget_id: str,
        url: str,
        data: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        """Post an HTML form and return the whole response.

        For browser-style flows such as SAML single sign-on, where the provider
        answers with HTML rather than JSON. Like :meth:`send` it never retries,
        because a SAML message may only be accepted once. The form fields are
        never logged: they carry the widget token and SAML messages.
        """
        start = time.monotonic()
        resp = await self._http.request("post", url, headers=headers, data=data)
        _LOGGER.debug(
            "POST %s widget=%s form -> %d (%.2fs)",
            url.split("?")[0],
            widget_id,
            resp.status_code,
            time.monotonic() - start,
        )
        self._raise_for_refusal(widget_id, resp)
        return resp

    @staticmethod
    def _raise_for_refusal(widget_id: str, resp: HttpResponse) -> None:
        """Raise the error that fits a provider's 4xx or 5xx answer."""
        if resp.status_code in (401, 403):
            raise ProviderAuthenticationError(
                f"Provider refused widget {widget_id} (HTTP {resp.status_code})",
                resp.status_code,
                widget_id=widget_id,
            )
        if 400 <= resp.status_code < 500 and resp.status_code not in (404, 429):
            raise ProviderRejectedError(
                f"Provider rejected the request for widget {widget_id} (HTTP {resp.status_code})",
                resp.status_code,
                widget_id=widget_id,
                provider_message=_provider_message(resp.json()),
            )
        resp.raise_for_status()


def _provider_message(body: Any) -> str | None:
    """Return the explanation in a provider's error body, in the field Meebook uses."""
    message = body.get("exceptionMessage") if isinstance(body, dict) else None
    return message if isinstance(message, str) else None
