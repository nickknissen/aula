import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from html import escape
from typing import Any, Protocol
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from ..auth._utils import parse_form
from ..auth.exceptions import SAMLError
from ..const import (
    CICERO_API,
    DOCENDO_API,
    EASYIQ_API,
    EASYIQ_AUTHENTICATE_PATH,
    EASYIQ_CALENDAR_PATH,
    EASYIQ_CHILDREN_PATH,
    EASYIQ_HOMEWORK_PATH,
    EASYIQ_PORTAL,
    EASYIQ_SWITCHCHILD_PATH,
    EASYIQ_WEEKPLAN_TEXT_PATH,
    MEEBOOK_API,
    MIN_UDDANNELSE_API,
    SFOWEB_SSO_URL,
    SYSTEMATIC_API,
    WIDGET_DOCENDO,
    WIDGET_EASYIQ_HOMEWORK,
    WIDGET_EASYIQ_WEEKPLAN,
    WIDGET_HUSKELISTEN,
    WIDGET_MEEBOOK,
    WIDGET_SFOWEB,
)
from ..http import (
    HttpClient,
    HttpResponse,
    ProviderAuthenticationError,
    ProviderLoginRequiredError,
    ProviderRejectedError,
)
from ..models import (
    HOMEWORK_ITEM_TYPES,
    WEEKPLAN_ITEM_TYPES,
    Appointment,
    Child,
    DocendoWeekPlan,
    EasyIQCalendarEvent,
    EasyIQHomework,
    LibraryStatus,
    MeebookStudentPlan,
    MomoUserCourses,
    MUTask,
    MUWeeklyPerson,
    SfoWebChild,
    SfoWebStatus,
    UserReminders,
)
from ..models.unconfirmed import UnconfirmedKind, report_unconfirmed, shareable
from ..utils.dates import aula_today
from ..utils.diagnostics import (
    compact_payload_for_log,
    credential_logger,
    describe_payload,
    warn_skipped,
)
from ..utils.jwt import jwt_claims
from ..utils.week import monday_of_week
from ._sso import MAX_SAML_HOPS, SSO_HEADERS, find_saml_form
from ._transport import ProviderTransport
from .context import WidgetContext

_LOGGER = credential_logger(__name__)


class EasyIQWrongChildSession(Exception):
    """The portal session is on a different child than the one asked for.

    ``AuthenticateAulaUser`` echoes back ``child``, the child the session is
    currently on. When that disagrees with the child we switched to, the read
    that follows would return someone else's week, which is the failure this
    whole flow exists to prevent (issue #68). Two other Aula clients guess
    identifiers and treat "200 and parseable" as success, which is how that
    goes unnoticed; this refuses instead.
    """


class EasyIQChildrenUnidentified(RuntimeError):
    """The portal did not say which children it knows, and there are several.

    Without that list there is no safe way to tell which child a read returns.
    """


class EasyIQChildNotInPortal(Exception):
    """EasyIQ's portal has no identity for this child, so it has no plan.

    ``GetChildren`` lists the children the portal knows. A child missing
    from it is not an error to retry: their institution is not on EasyIQ at
    all -- daycare, typically, which has no week plan. Reading anyway does
    not fail, it returns whichever child the session was last switched to
    (issue #68), so this is raised instead and callers report it as the
    absence it is.
    """


class SfoWebWrongChildSession(Exception):
    """SFOweb shows a different child than the one just switched to.

    Switching child changes state on SFOweb's server, so a page for the wrong
    child would put one child's status under another child's id (issue #68).
    Every page names its child in the "report sick" button, and this is raised
    when that is not the child asked for.
    """


class SfoWebNotSignedIn(Exception):
    """SFOweb showed no signed-in page even right after signing on."""


class _SfoWebSessionEnded(Exception):
    """The kept SFOweb session no longer works, so it is time to sign on again."""


@dataclass(frozen=True)
class _EasyIQContext:
    """Who one EasyIQ portal call is for. Built per call, never kept on the client."""

    token: str  # The raw widget token, without "Bearer ".
    institution_filter: tuple[str, ...]
    guardian_login: str
    child_user_ids: tuple[str, ...]
    widget_id: str
    child_user_id: str = ""


# Enough of an unreadable body to identify it, not enough to fill a log file.
_BODY_LOG_LIMIT = 300
# What a model's from_dict raises on a record in a shape it does not expect.
_RECORD_ERRORS = (KeyError, TypeError, ValueError, AttributeError)


def _as_list(data: Any, provider: str) -> list[Any]:
    """Return ``data`` if it is a list of dicts, else log and return an empty list.

    Widget providers sometimes answer 2xx with an error object instead of the
    documented array, e.g. Meebook's ``{"message": "JWT-Token expired, please
    renew."}``. Iterating that yields the keys as strings, which blows up in
    ``from_dict``. ``data`` is also ``None`` when the body was not valid JSON.
    """
    if not isinstance(data, list):
        _LOGGER.warning(
            "%s returned %s instead of a list, treating as empty",
            provider,
            describe_payload(data),
        )
        _LOGGER.debug("%s payload: %s", provider, compact_payload_for_log(data))
        _report_widget_body(provider, data)
        return []

    items = [item for item in data if isinstance(item, dict)]
    if len(items) != len(data):
        _LOGGER.warning(
            "%s returned %d non-dict item(s), skipping them",
            provider,
            len(data) - len(items),
        )
        _report_widget_body(provider, [item for item in data if not isinstance(item, dict)])
    return items


def _parse_widget_records[T](
    body: Any, key: str, parse: Callable[[dict[str, Any]], T], source: str
) -> list[T]:
    """Parse the records under ``key`` in a provider's object, skipping the ones that fail.

    A body that is not an object is logged and reported, and reads as no records.
    """
    if not isinstance(body, dict):
        _log_unreadable_body(source, body)
        return []
    records: list[T] = []
    for item in _as_list(body.get(key) or [], source):
        try:
            records.append(parse(item))
        except _RECORD_ERRORS as e:
            warn_skipped(_LOGGER, f"{source} record", item, e)
    return records


def _report_widget_body(source: str, payload: Any) -> None:
    """Report a provider body the client could not read."""
    report_unconfirmed(UnconfirmedKind.WIDGET_BODY, {"source": source, "body": shareable(payload)})


def _is_meebook_jwt_expired(payload: Any) -> bool:
    """Return whether Meebook reported its known JWT-expiry body."""
    if not isinstance(payload, dict):
        return False
    message = payload.get("message")
    return isinstance(message, str) and "jwt-token expired" in message.casefold()


def _is_meebook_login_required(error: ProviderRejectedError) -> bool:
    """Return whether Meebook refused because the guardian has never logged in there."""
    return "logge ind på meebook" in (error.provider_message or "").casefold()


def _zero_padded_week(week: str) -> str:
    """Return ``YYYY-Wn`` as ``YYYY-Wnn``, which Meebook and Docendo require."""
    parts = week.split("-W")
    if len(parts) == 2 and parts[1].isdigit():
        return f"{parts[0]}-W{int(parts[1]):02d}"
    return week


def _jwt_subject(jwt: str) -> str | None:
    """Return the unverified ``sub`` claim of a JWT, or ``None``."""
    sub = jwt_claims(jwt).get("sub")
    return sub if isinstance(sub, str) and sub else None


def _ordered_unique(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop repeats while keeping first-seen order."""
    seen: set[tuple[str, str]] = set()
    unique = []
    for pair in pairs:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


def _find_events(payload: Any) -> list[dict[str, Any]] | None:
    """Pull the event list out of EasyIQ's calendar response.

    The portal has answered with both a bare array and an object wrapping one,
    so both shapes are unwrapped rather than assumed. ``None`` means neither
    was there, which is how an error answer arrives: 2xx, a body, no events
    anywhere in it. An empty list is a real answer and stays distinct from it.
    """
    if isinstance(payload, list):
        return [event for event in payload if isinstance(event, dict)]
    if isinstance(payload, dict):
        folded = {str(key).casefold(): value for key, value in payload.items()}
        for key in ("events", "calendarevents", "weekplan", "items", "data", "result"):
            value = folded.get(key)
            if isinstance(value, list):
                return [event for event in value if isinstance(event, dict)]
            if isinstance(value, dict):
                nested = _find_events(value)
                if nested is not None:
                    return nested
    return None


def _parse_calendar_events(payload: Any) -> list[EasyIQCalendarEvent] | None:
    """Parse a week-controller body into events, or None when unreadable."""
    found = _find_events(payload)
    if found is None:
        return None
    return [EasyIQCalendarEvent.from_dict(e) for e in found]


def _find_week_plan_text(payload: Any) -> str | None:
    """Return the visible week text as HTML, or None when the body is unreadable."""
    if not isinstance(payload, dict):
        return None
    if payload.get("Show"):
        entries = [payload]
    elif "WeekPlans" in payload:
        entries = payload["WeekPlans"] or []
    else:
        return None
    if not isinstance(entries, list):
        return None

    visible = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("IsVisible")
        and isinstance(entry.get("Text"), str)
        and entry["Text"].strip()
    ]
    if len(visible) == 1:
        return visible[0]["Text"]
    return "".join(
        f"<h2>{escape(str(entry.get('ActivityName') or ''))}</h2>{entry['Text']}"
        for entry in visible
    )


def _log_unreadable_body(source: str, payload: Any, **context: str) -> None:
    """Warn about a 2xx body carrying nothing we recognise.

    EasyIQ answers this way when a school is not licensed for a widget, and the
    body is the only place the reason appears. Without a warning it is
    indistinguishable from a genuinely empty week, which has cost people hours.
    The envelope is undocumented and differs between EasyIQ's two backends, so
    the keys are logged rather than named fields, and the body at DEBUG.
    """
    _LOGGER.warning(
        "%s returned no readable data (%s): %s",
        source,
        ", ".join(f"{name}={value}" for name, value in context.items()),
        describe_payload(payload),
    )
    _report_widget_body(source, payload)
    _LOGGER.debug(
        "%s body: %s", source, compact_payload_for_log(payload, max_chars=_BODY_LOG_LIMIT)
    )


_SFOWEB_SWITCH = {
    "tx_tmsfo_pi1[requestedpage]": "F_News",
    "tx_tmsfo_pi1[formdata][action]": "",
}
"""What SFOweb's child picker posts in ``form_topmenu``, besides the child's selector."""

_SFOWEB_NEWS = {
    "tx_tmsfo_pi1[requestedpage]": "F_News",
    "tx_tmsfo_pi1[formdata][action]": "/guardian/news",
    "tx_tmsfo_pi1[formdata][submenu]": "",
}
"""What SFOweb's menu posts in ``form_submenu`` to open the start page again."""

_SFOWEB_ACTIVE_CHILD = re.compile(r"sickAjax\('(?P<id>\d+)',\s*'(?P<name>[^']*)'")


def _require_sfoweb_session(page: HttpResponse) -> None:
    """Raise :class:`_SfoWebSessionEnded` unless ``page`` is a signed-in SFOweb page.

    Every signed-in page carries the navigation form ``form_topmenu``. The login
    and SAML pages SFOweb answers with once its session has ended do not.
    """
    if BeautifulSoup(page.text, "html.parser").find("form", id="form_topmenu") is None:
        raise _SfoWebSessionEnded("SFOweb answered with a page that is not signed in")


def _active_sfoweb_child(html: str) -> tuple[str, str] | None:
    """Return SFOweb's id and short name for the child a page is about.

    The page's "report sick" button names that child: ``sickAjax('<id>', '<name>', …)``.
    """
    match = _SFOWEB_ACTIVE_CHILD.search(html)
    return (match["id"], match["name"]) if match else None


def _sfoweb_status(page: HttpResponse, child_id: str, name: str) -> SfoWebStatus:
    """Read a child's status from a signed-in page, and log a page without one."""
    status = SfoWebStatus.from_html(page.text)
    if status is None:
        _log_unreadable_body("SFOweb", page.text, sfoweb_child_id=child_id)
        status = SfoWebStatus(state=None)
    return replace(status, sfoweb_child_id=child_id, name=name)


def _bind_aula_children(
    statuses: dict[str, SfoWebStatus], children: Sequence[Child]
) -> dict[str, SfoWebStatus]:
    """Set ``aula_child_id`` where exactly one Aula child has the same name.

    SFOweb knows no Aula ids, so the name is all there is to go on. With its
    child picker SFOweb shows full names, which must match. A family with one
    child gets no picker, and the page names that child by its first names
    only (in the report-sick call), so a lone status also matches the Aula
    child whose name starts with those. A status with no such child, or
    several, keeps ``aula_child_id=None`` and is logged by id only, and the
    other children keep their match.
    """
    lone = len(statuses) == 1
    bound: dict[str, SfoWebStatus] = {}
    for sfoweb_id, status in statuses.items():
        words = _name_words(status.name or "")
        matches = [child.id for child in children if _name_words(child.name) == words]
        if not matches and lone and words:
            matches = [
                child.id for child in children if _name_words(child.name)[: len(words)] == words
            ]
        if len(matches) != 1:
            _LOGGER.warning(
                "SFOweb child %s matches %d Aula children by name; aula_child_id left unset",
                sfoweb_id,
                len(matches),
            )
        bound[sfoweb_id] = replace(status, aula_child_id=matches[0] if len(matches) == 1 else None)
    return bound


def _name_words(name: str) -> list[str]:
    return name.casefold().split()


class _WidgetRequestClient(Protocol):
    @property
    def http_client(self) -> HttpClient: ...

    async def get_widget_token(self, widget_id: str) -> str: ...

    # Only Meebook's expiry recovery calls this. It stays private until the
    # Aula session has a module of its own.
    async def _refresh_authentication(
        self,
        observed_generation: int | None = None,
        *,
        force: bool = False,
    ) -> bool: ...


class AulaWidgetsClient:
    """Widget provider API client for third-party Aula integrations."""

    def __init__(self, api_client: _WidgetRequestClient) -> None:
        self._api_client = api_client
        self._transport = ProviderTransport(api_client.http_client)
        # child user ID -> the (loginId, child header) pair EasyIQ accepted.
        self._easyiq_identifiers: dict[str, list[tuple[str, str]]] = {}
        # Whether POST /Aula/AuthenticateAulaUser has run for this client.
        self._easyiq_session_ready = False
        # Serialises the bootstrap so concurrent week reads make it once.
        self._easyiq_session_lock = asyncio.Lock()
        # child UniLogin (casefolded) -> EasyIQ's own ID, from GetChildren.
        self._easyiq_child_ids: dict[str, str] = {}
        # child UniLogin (casefolded) -> the real ``Login`` string
        # GetChildren returned for them. Not always equal in casing to the
        # UniLogin Aula hands us as ``userId``.
        self._easyiq_child_logins: dict[str, str] = {}
        # The parent's loginId from AuthenticateAulaUser. The real client
        # stores this once and reuses it, unchanged, for every child.
        self._easyiq_parent_login_id: str | None = None
        # Whether GetChildren answered with at least one usable entry. Once
        # it has, the mapping above is authoritative: a child absent from it
        # has no EasyIQ identity at all.
        self._easyiq_children_known = False
        # SwitchChild changes server-side session state, so a switch and the
        # read it selects for have to stay together. Without this, two
        # children read concurrently would interleave and each could be
        # answered with the other's data.
        self._easyiq_child_lock = asyncio.Lock()
        # Switching child in SFOweb changes its server-side session state too,
        # so a switch and the read it selects for hold this lock together.
        self._sfoweb_lock = asyncio.Lock()
        self._sfoweb_page: HttpResponse | None = None

    async def _open_widget_sso(
        self,
        widget_id: str,
        action_url: str,
        context: WidgetContext,
        *,
        assurance_level: str = "3",
    ) -> HttpResponse:
        """Sign in to a widget provider through Aula's SSO form and return its first page.

        Posts the form Aula's portal posts when a guardian opens the widget, then
        follows the provider's SAML forms (``SAMLRequest`` and ``SAMLResponse``)
        as a browser would. Every request goes through :class:`ProviderTransport`,
        so nothing is retried: a SAML message may only be accepted once. A caller
        that needs a fresh provider session starts the sign-on over.

        Raises:
            SAMLError: If a redirect was not followed, a SAML form is malformed,
                or the sign-on is still passing SAML forms after ``MAX_SAML_HOPS``.
        """
        today = aula_today().isocalendar()
        form = {
            "sessionUUID": context.session_uuid,
            "isMobileApp": "false",
            "aulaToken": await self._api_client.get_widget_token(widget_id),
            "assuranceLevel": assurance_level,
            "userProfile": "guardian",
            "childFilter": ",".join(context.child_filter),
            "institutionFilter": ",".join(context.institution_filter),
            "group": "",
            "currentWeekNumber": f"{today.year}-W{today.week}",
        }
        resp = await self._transport.post_form(widget_id, action_url, form, headers=SSO_HEADERS)
        for hop in range(MAX_SAML_HOPS + 1):
            if 300 <= resp.status_code < 400:
                raise SAMLError(
                    f"Widget {widget_id} sign-on stopped at a redirect that was not "
                    f"followed (HTTP {resp.status_code})"
                )
            saml_form = find_saml_form(resp.text)
            if saml_form is None:
                return resp
            if hop == MAX_SAML_HOPS:
                break
            action, fields = saml_form
            resp = await self._transport.post_form(
                widget_id, urljoin(resp.url, action), fields, headers=SSO_HEADERS
            )
        raise SAMLError(
            f"Widget {widget_id} sign-on did not finish within {MAX_SAML_HOPS} SAML forms"
        )

    async def get_sfoweb_children_status(
        self, context: WidgetContext, children: Sequence[Child]
    ) -> dict[str, SfoWebStatus]:
        """Return the SFOweb status of every child SFOweb shows, keyed by SFOweb child id.

        SFOweb knows no Aula ids, so a status gets ``aula_child_id`` from the
        child in ``children`` with the same name. A status with no
        such child, or several, keeps ``aula_child_id=None`` and is logged; the
        other children still get theirs.

        The SFOweb session is kept between calls and signed on again only when
        SFOweb no longer accepts it. Switching child changes state on SFOweb's
        server, so switches and reads share one lock, and every page must show
        the child that was switched to (issue #68).

        Raises:
            SfoWebNotSignedIn: If SFOweb shows no signed-in page even right after
                signing on.
            SfoWebWrongChildSession: If a page shows another child than the one
                switched to.
        """
        async with self._sfoweb_lock:
            if self._sfoweb_page is not None:
                try:
                    statuses = await self._read_sfoweb_statuses(self._sfoweb_page, fresh=False)
                except _SfoWebSessionEnded, ProviderAuthenticationError:
                    _LOGGER.debug("SFOweb session has ended, signing on again")
                    self._sfoweb_page = None
                else:
                    return _bind_aula_children(statuses, children)
            page = await self._open_widget_sso(WIDGET_SFOWEB, SFOWEB_SSO_URL, context)
            try:
                statuses = await self._read_sfoweb_statuses(page, fresh=True)
            except _SfoWebSessionEnded as err:
                self._sfoweb_page = None
                raise SfoWebNotSignedIn(
                    "SFOweb shows no signed-in page right after signing on"
                ) from err
            return _bind_aula_children(statuses, children)

    async def _read_sfoweb_statuses(
        self, page: HttpResponse, *, fresh: bool
    ) -> dict[str, SfoWebStatus]:
        """Read every child's status, starting from an SFOweb page.

        Called with :attr:`_sfoweb_lock` held. ``fresh`` means ``page`` came
        straight from signing on. Raises :class:`_SfoWebSessionEnded` as soon as
        SFOweb answers with a page that is not signed in.
        """
        if fresh:
            _require_sfoweb_session(page)
            self._sfoweb_page = page
        children = SfoWebChild.from_html(page.text)
        if not children:
            # With one child SFOweb shows no picker, and every page is that child's.
            if not fresh:
                page = await self._post_sfoweb_form(page, "form_submenu", _SFOWEB_NEWS)
                _require_sfoweb_session(page)
                self._sfoweb_page = page
            active = _active_sfoweb_child(page.text)
            if active is None:
                _log_unreadable_body("SFOweb", page.text, reason="no child picker and no child")
                return {}
            child_id, name = active
            return {child_id: _sfoweb_status(page, child_id, name)}

        statuses: dict[str, SfoWebStatus] = {}
        for child in children:
            page = await self._post_sfoweb_form(
                page,
                "form_topmenu",
                {**_SFOWEB_SWITCH, "tx_tmsfo_pi1[formdata][topmenu]": child.selector},
            )
            _require_sfoweb_session(page)
            self._sfoweb_page = page
            active = _active_sfoweb_child(page.text)
            if active is None or active[0] != child.sfoweb_child_id:
                raise SfoWebWrongChildSession(
                    f"SFOweb shows child {active[0] if active else None} "
                    f"after switching to {child.sfoweb_child_id}"
                )
            statuses[child.sfoweb_child_id] = _sfoweb_status(
                page, child.sfoweb_child_id, child.name
            )
        return statuses

    async def _post_sfoweb_form(
        self, page: HttpResponse, form_id: str, fields: dict[str, str]
    ) -> HttpResponse:
        """Submit one of SFOweb's navigation forms the way its page script does."""
        form = BeautifulSoup(page.text, "html.parser").find("form", id=form_id)
        if not isinstance(form, Tag):
            raise _SfoWebSessionEnded(f"SFOweb page has no {form_id}")
        action, data = parse_form(form)
        return await self._transport.post_form(
            WIDGET_SFOWEB, urljoin(page.url, action), {**data, **fields}, headers=SSO_HEADERS
        )

    async def get_mu_tasks(
        self,
        widget_id: str,
        child_filter: list[str],
        institution_filter: list[str],
        week: str,
        session_uuid: str,
    ) -> list[MUTask]:
        token = await self._api_client.get_widget_token(widget_id)
        params = {
            "placement": "narrow",
            "sessionUUID": session_uuid,
            "userProfile": "guardian",
            "currentWeekNumber": week,
            "isMobileApp": "false",
            "childFilter[]": child_filter,
            "institutionFilter[]": institution_filter,
        }

        body = await self._transport.send(
            widget_id,
            "get",
            f"{MIN_UDDANNELSE_API}/opgaveliste",
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        return _parse_widget_records(body, "opgaver", MUTask.from_dict, "MinUddannelse tasks")

    async def get_ugeplan(
        self,
        widget_id: str,
        child_filter: list[str],
        institution_filter: list[str],
        week: str,
        session_uuid: str,
    ) -> list[MUWeeklyPerson]:
        token = await self._api_client.get_widget_token(widget_id)
        params = {
            "assuranceLevel": "3",
            "childFilter": ",".join(child_filter),
            "currentWeekNumber": week,
            "institutionFilter": ",".join(institution_filter),
            "isMobileApp": "false",
            "placement": "narrow",
            "sessionUUID": session_uuid,
            "userProfile": "guardian",
        }

        body = await self._transport.send(
            widget_id,
            "get",
            f"{MIN_UDDANNELSE_API}/ugebrev",
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        return _parse_widget_records(
            body, "personer", MUWeeklyPerson.from_dict, "MinUddannelse weekly letters"
        )

    def easyiq_headers(self, context: _EasyIQContext) -> dict[str, str]:
        """Headers the EasyIQ portal expects from its embedded widgets.

        Mirrors the widget's own ``GetAulaHeaders`` (``/ts/Code/Util.js``).
        ``x-child`` is one child's UniLogin and ``x-childfilter`` is all of
        the guardian's children's UniLogins; both are required on every
        portal call, not just the session bootstrap. A guardian login in
        either is rejected, and omitting them makes ``GetChildren`` answer
        200 with an empty list, which reads as "no children" rather than as
        a malformed request.
        """
        child_user_ids = context.child_user_ids
        return {
            "Authorization": f"Bearer {context.token}",
            "Accept": "application/json",
            "x-institutionfilter": ",".join(context.institution_filter),
            "x-userprofile": "guardian",
            "x-login": context.guardian_login,
            "x-child": context.child_user_id or (child_user_ids[0] if child_user_ids else ""),
            "x-childfilter": ",".join(child_user_ids),
            "x-requested-with": "XMLHttpRequest",
            # EasyIQ only serves these controllers to callers that look like
            # the embedded widget.
            "Referer": f"{EASYIQ_PORTAL}/UgeplanWidget",
        }

    async def ensure_easyiq_session(
        self,
        institution_filter: list[str],
        guardian_login: str,
        child_user_ids: list[str],
        widget_id: str,
    ) -> None:
        """Establish the EasyIQ portal session once, and learn its child IDs.

        ``POST /Aula/AuthenticateAulaUser`` is what the embedded widget does
        before anything else (``/ts/Code/Aula.js``); it sets the session
        cookies the portal's other controllers require. ``GetChildren`` then
        returns EasyIQ's own ``Id`` per child, which is the ``loginId`` those
        controllers expect and which appears nowhere in the Aula API.

        Best-effort: a failure is logged rather than raised, leaving the
        identifier guessing in :meth:`easyiq_identifier_variants` as a
        fallback for single-child accounts at institutions this flow does not
        suit. Multi-child reads require the portal to identify the children.

        Safe to await concurrently: callers reading several weeks or children
        at once share the one bootstrap rather than each making their own.
        """
        if self._easyiq_session_ready or not child_user_ids:
            return

        async with self._easyiq_session_lock:
            # Another caller may have finished the bootstrap while this one
            # waited for the lock. Re-check rather than repeat it.
            if self._easyiq_session_ready:
                return
            await self._bootstrap_easyiq_session(
                institution_filter, guardian_login, child_user_ids, widget_id
            )

    async def authenticate_easyiq_session(self, context: _EasyIQContext) -> dict[str, Any]:
        """``POST /Aula/AuthenticateAulaUser``, returning its body key-folded.

        The portal answers ``{loginId, loginTypeId, child, childName,
        schoolName, schoolId}``. ``child`` is the child the session is
        currently on: the portal stores it as ``SessionStorage.AulaChild``
        and sends it back as ``x-child``. That makes this the one call that
        can say whether a ``SwitchChild`` actually took effect.

        A body that cannot be read comes back as an empty dict rather than
        raising, since every caller can carry on without it. Transport
        failures do raise.
        """
        payload = await self._transport.send(
            context.widget_id,
            "post",
            f"{EASYIQ_PORTAL}{EASYIQ_AUTHENTICATE_PATH}",
            headers=self.easyiq_headers(context),
        )
        if not isinstance(payload, dict):
            return {}
        return {str(key).lower(): value for key, value in payload.items()}

    async def _bootstrap_easyiq_session(
        self,
        institution_filter: list[str],
        guardian_login: str,
        child_user_ids: list[str],
        widget_id: str,
    ) -> None:
        """Make the portal session and read its child IDs. Holds the lock."""
        session = _EasyIQContext(
            token=await self._api_client.get_widget_token(widget_id),
            institution_filter=tuple(institution_filter),
            guardian_login=guardian_login,
            child_user_ids=tuple(child_user_ids),
            widget_id=widget_id,
        )
        try:
            body = await self.authenticate_easyiq_session(session)
        except Exception as e:
            _LOGGER.info("EasyIQ session bootstrap failed (%s); falling back to guessing", e)
            return

        try:
            await self._read_easyiq_children(session, body)
        finally:
            # Set only now: callers that skip the lock must not see a half-read portal.
            self._easyiq_session_ready = True

    async def _read_easyiq_children(self, session: _EasyIQContext, body: dict[str, Any]) -> None:
        """Keep the parent's loginId and learn each child's EasyIQ ID from GetChildren."""
        login_id = body.get("loginid")
        if login_id not in (None, ""):
            # The parent's loginId. The real client stores it once and reuses
            # it, unchanged, for every child (issue #68).
            self._easyiq_parent_login_id = str(login_id)

        try:
            payload = await self._transport.send(
                session.widget_id,
                "get",
                f"{EASYIQ_PORTAL}{EASYIQ_CHILDREN_PATH}",
                headers=self.easyiq_headers(session),
            )
        except Exception as e:
            _LOGGER.info("EasyIQ GetChildren failed (%s); falling back to guessing", e)
            return

        entries = payload.get("Children", []) if isinstance(payload, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            folded = {str(k).lower(): v for k, v in entry.items()}
            # Match on Login, the child's UniLogin, which is the same value
            # Aula calls userId. Names are neither unique nor stable.
            login = str(folded.get("login") or "")
            easyiq_id = str(folded.get("id") or "")
            if login and easyiq_id:
                key = login.casefold()
                self._easyiq_child_ids[key] = easyiq_id
                # Kept in its original casing: it is what the portal expects
                # back as ``x-child``, unlike the lookup key.
                self._easyiq_child_logins[key] = login
                self._easyiq_children_known = True

    def resolve_easyiq_child_id(self, child_user_id: str) -> str | None:
        """Return EasyIQ's own ID for a child, once the session has been made."""
        return self._easyiq_child_ids.get(child_user_id.casefold())

    def resolve_easyiq_child_login(self, child_user_id: str) -> str | None:
        """Return EasyIQ's own ``Login`` string for a child, once resolved.

        This is the exact value the real client sends back as ``x-child``.
        It is the same UniLogin Aula calls ``userId``, but not guaranteed to
        be identical in casing, so it is kept separately rather than assumed.
        """
        return self._easyiq_child_logins.get(child_user_id.casefold())

    def easyiq_identifier_variants(
        self,
        child_profile_id: str,
        child_user_id: str,
        guardian_login: str,
        easyiq_child_id: str | None = None,
    ) -> list[tuple[str, str]]:
        """Return the ``(loginId, child header)`` pairs to try, best guess first.

        The protocol-correct pair leads when both halves of it are known: the
        parent's ``loginId`` from ``AuthenticateAulaUser``, which the real
        client reuses unchanged for every child, paired with this child's
        real ``Login`` string from ``GetChildren``. That is what the real
        client actually sends (issue #68); everything else here is a guess
        that happened to work for some institution.

        When either half is missing, the fallback order is exactly what it
        always was: a pair already known to work for this child, then
        EasyIQ's own ID for the child when the session bootstrap resolved
        one, then the Aula-derived guesses that are all that is left
        without it.
        """
        protocol_correct: list[tuple[str, str]] = []
        real_login = self.resolve_easyiq_child_login(child_user_id)
        if self._easyiq_parent_login_id and real_login:
            protocol_correct = [(self._easyiq_parent_login_id, real_login)]

        resolved = [(easyiq_child_id, child_user_id)] if easyiq_child_id else []
        return _ordered_unique(
            protocol_correct
            + self._easyiq_identifiers.get(child_user_id, [])
            + resolved
            + [
                (child_profile_id, child_user_id),
                (child_user_id, child_user_id),
                (child_profile_id, child_profile_id),
                (guardian_login, child_user_id),
            ]
        )

    async def switch_easyiq_child(self, child_easyiq_id: str, context: _EasyIQContext) -> None:
        """``POST /Aula/SwitchChild``, the portal's own child-selection call.

        The real client always calls this before reading a child's data, and
        follows it with a full page reload; ``x-child`` there is only ever
        written at ``SwitchChild`` time, so it always agrees with the
        server's session state.

        That sequencing turns out to be required. Identity headers alone
        change nothing: four reads carrying four distinct, correct
        ``x-child`` values were all answered with the same child's week
        (issue #68). The child the portal answers for is session state, and
        this call is the only thing that moves it.

        ``child_easyiq_id`` must be the child's ``Id`` from ``GetChildren``
        (:meth:`resolve_easyiq_child_id`) -- not their ``Login`` string, and
        not Aula's own user ID.
        """
        await self._transport.send(
            context.widget_id,
            "post",
            f"{EASYIQ_PORTAL}{EASYIQ_SWITCHCHILD_PATH}",
            params={"loginId": child_easyiq_id},
            headers=self.easyiq_headers(context),
        )

    async def confirm_easyiq_session_child(
        self, expected_child_login: str, context: _EasyIQContext
    ) -> str:
        """Check the portal session really is on the child we asked for.

        Returns the ``child`` value the portal reported, or "" when it
        reported none. Raises :class:`EasyIQWrongChildSession` when it names
        a different child, because the read that would follow returns that
        child's week and nothing downstream could tell.

        Silence is not treated as disagreement: institutions whose answer
        omits ``child`` leave us no worse off than before this check existed.
        """
        body = await self.authenticate_easyiq_session(context)
        actual = str(body.get("child") or "")
        if not actual:
            _LOGGER.info(
                "EasyIQ did not report which child the session is on; "
                "the switch could not be confirmed"
            )
            return ""
        if expected_child_login and actual.casefold() != expected_child_login.casefold():
            # Deliberately value-free: this reaches the CLI, and both sides
            # of the comparison are UniLogins.
            raise EasyIQWrongChildSession(
                "EasyIQ's session is on a different child than the one requested"
            )
        return actual

    async def _get_easyiq_week[T](
        self,
        *,
        path: str,
        extra_params: dict[str, str],
        week: str,
        institution_filter: list[str],
        child_profile_id: str,
        child_user_id: str,
        all_child_user_ids: list[str],
        guardian_login: str,
        widget_id: str,
        parse: Callable[[Any], T | None],
        empty: T,
        all_institution_filter: list[str] | None = None,
    ) -> T:
        """Read one of the EasyIQ portal's week controllers for a child.

        Which child the portal answers for is server-side session state, so
        every read is preceded by ``SwitchChild`` and the two are held
        together under a lock. Skipping the switch does not merely risk
        stale data, it reliably returns the wrong child's week (issue #68).
        The switch is then confirmed against what ``AuthenticateAulaUser``
        says the session is on, so a switch that answered 200 without taking
        effect surfaces as an error instead of as another child's week.

        A child the session bootstrap resolved no EasyIQ ID for is not read
        at all. Those children genuinely have no week plan -- daycare has no
        EasyIQ identity -- and reading anyway does not produce an error, it
        produces whichever child the session last switched to, which looks
        like valid data.

        Only when the bootstrap failed outright, leaving no children known,
        does a single-child account fall back to trying the known
        Aula-derived identifier combinations in turn and remembering the one
        that returns rows. That path cannot select a child and is kept only
        so single-child institutions the bootstrap does not suit keep working.
        """
        # The session is made once per client and its child list is cached, so
        # it has to be established under every institution the guardian has,
        # not just this child's. Bootstrapping under one child's institution
        # would let the first child read decide which children are ever
        # resolvable, and children at the guardian's other institutions could
        # then be mistaken for children EasyIQ does not know.
        await self.ensure_easyiq_session(
            all_institution_filter or institution_filter,
            guardian_login,
            all_child_user_ids,
            widget_id,
        )

        easyiq_child_id = self.resolve_easyiq_child_id(child_user_id)
        if easyiq_child_id is None and self._easyiq_children_known:
            raise EasyIQChildNotInPortal(f"EasyIQ's portal lists no child matching {child_user_id}")
        if not self._easyiq_children_known and len(all_child_user_ids) > 1:
            raise EasyIQChildrenUnidentified(
                "EasyIQ's portal did not identify the children; "
                "cannot safely read data for an account with multiple children"
            )

        context = _EasyIQContext(
            token=await self._api_client.get_widget_token(widget_id),
            institution_filter=tuple(institution_filter),
            guardian_login=guardian_login,
            child_user_ids=tuple(all_child_user_ids),
            widget_id=widget_id,
            child_user_id=child_user_id,
        )

        async with self._easyiq_child_lock:
            if easyiq_child_id is not None:
                await self.switch_easyiq_child(easyiq_child_id, context)
                # SwitchChild answering 200 is not proof it moved the session.
                # Confirm before reading, so a wrong child is an error rather
                # than plausible-looking data.
                await self.confirm_easyiq_session_child(
                    self.resolve_easyiq_child_login(child_user_id) or "", context
                )
            return await self._read_easyiq_week(
                context,
                path=path,
                extra_params=extra_params,
                week=week,
                child_profile_id=child_profile_id,
                widget_id=widget_id,
                easyiq_child_id=easyiq_child_id,
                parse=parse,
                empty=empty,
            )

    async def _read_easyiq_week[T](
        self,
        context: _EasyIQContext,
        *,
        path: str,
        extra_params: dict[str, str],
        week: str,
        child_profile_id: str,
        widget_id: str,
        easyiq_child_id: str | None,
        parse: Callable[[Any], T | None],
        empty: T,
    ) -> T:
        """Issue the week read itself, for the child the session is on.

        Called with :attr:`_easyiq_child_lock` held and the switch already
        done, so the session is pointing at ``child_user_id``. EasyIQ answers
        either 500 or 200-with-nothing for identifiers it does not recognise,
        so the candidate ``(loginId, x-child)`` pairs are tried in turn and
        the one that returns rows is remembered. A remembered pair that stops
        working costs one wasted request before the rest are tried again.

        ``parse`` maps a response body to the read value, where None means
        unreadable. ``empty`` is returned when no variant produced a readable
        body and none raised.
        """
        child_user_id = context.child_user_id
        base_headers = self.easyiq_headers(context)
        params = {"date": monday_of_week(week), **extra_params}

        first_empty: T | None = None
        last_error: Exception | None = None
        unreadable: list[Any] = []

        for login_id, child_header in self.easyiq_identifier_variants(
            child_profile_id,
            child_user_id,
            context.guardian_login,
            easyiq_child_id,
        ):
            # x-childfilter stays the full list; only x-child varies per try.
            headers = {**base_headers, "x-child": child_header}
            try:
                payload = await self._transport.send(
                    widget_id,
                    "get",
                    f"{EASYIQ_PORTAL}{path}",
                    params={**params, "loginId": login_id},
                    headers=headers,
                )
            except Exception as e:
                last_error = e
                _LOGGER.debug("EasyIQ %s rejected loginId=%s: %s", path, login_id, e)
                continue

            found = parse(payload)
            if found is None:
                # Nothing readable in this answer; the next identifier may fare
                # better, so keep the body for the warning and carry on.
                unreadable.append(payload)
                continue

            if found:
                self._easyiq_identifiers[child_user_id] = [(login_id, child_header)]
                return found
            if first_empty is None:
                first_empty = found

        if unreadable:
            _log_unreadable_body(
                f"EasyIQ {path}",
                unreadable[0],
                widget=widget_id,
                child=child_user_id,
                week=week,
            )

        if first_empty is not None:
            return first_empty
        if last_error is not None:
            raise last_error
        return empty

    async def get_easyiq_calendar_events(
        self,
        *,
        week: str,
        institution_filter: list[str],
        child_profile_id: str,
        child_user_id: str,
        all_child_user_ids: list[str],
        guardian_login: str,
        widget_id: str = WIDGET_EASYIQ_WEEKPLAN,
        all_institution_filter: list[str] | None = None,
    ) -> list[EasyIQCalendarEvent]:
        """Fetch a child's EasyIQ week of lessons and calendar entries.

        This controller carries the weekly plan only. Homework has its own,
        see :meth:`get_easyiq_homework_events`.
        """
        return await self._get_easyiq_week(
            parse=_parse_calendar_events,
            empty=[],
            path=EASYIQ_CALENDAR_PATH,
            extra_params={
                "activityFilter": "-1",
                "courseFilter": "-1",
                "textFilter": "",
                "ownWeekPlan": "false",
            },
            week=week,
            institution_filter=institution_filter,
            child_profile_id=child_profile_id,
            child_user_id=child_user_id,
            all_child_user_ids=all_child_user_ids,
            guardian_login=guardian_login,
            widget_id=widget_id,
            all_institution_filter=all_institution_filter,
        )

    async def get_easyiq_homework_events(
        self,
        *,
        week: str,
        institution_filter: list[str],
        child_profile_id: str,
        child_user_id: str,
        all_child_user_ids: list[str],
        guardian_login: str,
        widget_id: str = WIDGET_EASYIQ_HOMEWORK,
        all_institution_filter: list[str] | None = None,
    ) -> list[EasyIQCalendarEvent]:
        """Fetch a child's EasyIQ homework rows for a week.

        The weekly plan controller never returns homework, so this reads the
        homework widget's own controller. Guardians send an empty
        ``activityFilter``, which is what the widget itself does.
        """
        return await self._get_easyiq_week(
            parse=_parse_calendar_events,
            empty=[],
            path=EASYIQ_HOMEWORK_PATH,
            extra_params={"activityFilter": ""},
            week=week,
            institution_filter=institution_filter,
            child_profile_id=child_profile_id,
            child_user_id=child_user_id,
            all_child_user_ids=all_child_user_ids,
            guardian_login=guardian_login,
            widget_id=widget_id,
            all_institution_filter=all_institution_filter,
        )

    async def get_easyiq_weekplan(
        self,
        week: str,
        session_uuid: str,
        institution_filter: list[str],
        child_id: str,
        widget_id: str = WIDGET_EASYIQ_WEEKPLAN,
        *,
        child_profile_id: str | None = None,
        all_child_user_ids: list[str] | None = None,
        all_institution_filter: list[str] | None = None,
    ) -> list[Appointment]:
        """Fetch a child's EasyIQ weekly plan.

        Tries the ``weekplaninfo`` API first and falls back to the school
        portal's calendar, which is the only source that still serves some
        institutions. The fallback needs ``child_profile_id`` (the child's
        institution profile ID) to identify the child, so it is skipped when
        the caller cannot supply one. ``all_child_user_ids`` is every child's
        UniLogin (build it with ``easyiq_child_user_ids``), and
        ``all_institution_filter`` every institution the guardian has, which
        is what the portal session is established under.

        Raises :class:`EasyIQChildNotInPortal` when the portal knows no such
        child, which means they have no week plan rather than that anything
        went wrong.
        """
        token = await self._api_client.get_widget_token(widget_id)
        headers = {
            "Authorization": f"Bearer {token}",
            "x-aula-institutionfilter": ",".join(institution_filter),
        }
        payload = {
            "sessionId": session_uuid,
            "currentWeekNr": week,
            "userProfile": "guardian",
            "institutionFilter": institution_filter,
            "childFilter": [child_id],
        }
        appointments: list[dict[str, Any]] = []
        try:
            data = await self._transport.send(
                widget_id, "post", f"{EASYIQ_API}/weekplaninfo", json=payload, headers=headers
            )
            envelope = data.get("data") if isinstance(data, dict) else None
            if isinstance(envelope, dict):
                appointments = _as_list(envelope.get("appointments", []), "EasyIQ weekplan")
            elif not (isinstance(data, dict) and "data" in data):
                # An explicit null under "data" is the API saying it has none.
                # Anything else means we are reading a shape we do not know.
                _log_unreadable_body(
                    "EasyIQ weekplaninfo", data, widget=widget_id, child=child_id, week=week
                )
        except Exception as e:
            if child_profile_id is None:
                raise
            _LOGGER.info("EasyIQ weekplaninfo failed (%s), falling back to the portal", e)

        if appointments:
            return [Appointment.from_dict(a) for a in appointments]
        if child_profile_id is None:
            return []

        events = await self.get_easyiq_calendar_events(
            week=week,
            institution_filter=institution_filter,
            child_profile_id=child_profile_id,
            child_user_id=child_id,
            all_child_user_ids=all_child_user_ids or [child_id],
            guardian_login=session_uuid,
            widget_id=widget_id,
            all_institution_filter=all_institution_filter,
        )
        return [
            Appointment(
                _raw=event._raw,
                # The row's own ID: two lessons can start at the same minute.
                appointment_id=event.event_id or event.start,
                title=event.title,
                start=event.start,
                end=event.end,
                description=event.description,
                activities=event.activities,
                item_type=event.item_type,
                owner_name=event.owner_name,
                is_all_day=event.is_all_day,
                is_notice=event.is_notice,
            )
            for event in events
            if event.item_type in WEEKPLAN_ITEM_TYPES
        ]

    async def get_easyiq_weekplan_text(
        self,
        *,
        week: str,
        session_uuid: str,
        institution_filter: list[str],
        child_id: str,
        child_profile_id: str,
        widget_id: str = WIDGET_EASYIQ_WEEKPLAN,
        all_child_user_ids: list[str] | None = None,
        all_institution_filter: list[str] | None = None,
    ) -> str:
        """Fetch the week plan's general text ("Generelt om ugen") as HTML.

        Returns ``""`` when no text is visible this week. When several classes
        have a text, each one follows an ``<h2>`` with the class name.

        Raises :class:`EasyIQChildNotInPortal` when the portal knows no such
        child, and :class:`EasyIQChildrenUnidentified` when a multi-child
        account's children could not be identified.
        """
        return await self._get_easyiq_week(
            parse=_find_week_plan_text,
            empty="",
            path=EASYIQ_WEEKPLAN_TEXT_PATH,
            extra_params={"activityFilter": ""},
            week=week,
            institution_filter=institution_filter,
            child_profile_id=child_profile_id,
            child_user_id=child_id,
            all_child_user_ids=all_child_user_ids or [child_id],
            guardian_login=session_uuid,
            widget_id=widget_id,
            all_institution_filter=all_institution_filter,
        )

    async def get_easyiq_homework(
        self,
        week: str,
        session_uuid: str,
        institution_filter: list[str],
        child_id: str,
        *,
        child_profile_id: str,
        all_child_user_ids: list[str] | None = None,
        all_institution_filter: list[str] | None = None,
    ) -> list[EasyIQHomework]:
        """Fetch a child's EasyIQ homework for a week.

        ``child_id`` is the child's Aula user ID and ``child_profile_id`` their
        institution profile ID; EasyIQ wants both. ``all_child_user_ids`` is
        every child's UniLogin (build it with ``easyiq_child_user_ids``), and
        ``all_institution_filter`` every institution the guardian has, which
        is what the portal session is established under.

        Raises :class:`EasyIQChildNotInPortal` when the portal knows no such
        child, which means they have no homework rather than that anything
        went wrong.
        """
        events = await self.get_easyiq_homework_events(
            week=week,
            institution_filter=institution_filter,
            child_profile_id=child_profile_id,
            child_user_id=child_id,
            all_child_user_ids=all_child_user_ids or [child_id],
            guardian_login=session_uuid,
            all_institution_filter=all_institution_filter,
        )
        homework = [event for event in events if event.item_type in HOMEWORK_ITEM_TYPES]
        if events and not homework:
            # The controller only serves homework, so an unfamiliar item type
            # is no reason to drop the rows and report nothing.
            _LOGGER.info(
                "EasyIQ homework returned %d row(s) of item type %s, none of type %s; keeping them",
                len(events),
                sorted({event.item_type for event in events}, key=str),
                HOMEWORK_ITEM_TYPES,
            )
            homework = events
        return [EasyIQHomework.from_calendar_event(event) for event in homework]

    async def get_meebook_weekplan(
        self,
        child_filter: list[str],
        institution_filter: list[str],
        week: str,
        session_uuid: str,
    ) -> list[MeebookStudentPlan]:
        """Return the week's plan for each child.

        Raises :class:`ProviderLoginRequiredError` when the guardian has to log
        in at Meebook once first.
        """
        params = {
            "currentWeekNumber": _zero_padded_week(week),
            "userProfile": "guardian",
            "childFilter[]": child_filter,
            "institutionFilter[]": institution_filter,
        }

        async def request_weekplan() -> Any:
            token = await self._api_client.get_widget_token(WIDGET_MEEBOOK)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "sessionUUID": session_uuid,
                "X-Version": "1.0",
            }
            try:
                return await self._transport.send(
                    WIDGET_MEEBOOK,
                    "get",
                    f"{MEEBOOK_API}/relatedweekplan/all",
                    params=params,
                    headers=headers,
                )
            except ProviderRejectedError as err:
                if not _is_meebook_login_required(err):
                    raise
                raise ProviderLoginRequiredError(
                    "Meebook asks the guardian to log in there once "
                    f"before it shares the weekplan (HTTP {err.status_code})",
                    err.status_code,
                    widget_id=err.widget_id,
                    provider_message=err.provider_message,
                ) from err

        payload = await request_weekplan()
        if _is_meebook_jwt_expired(payload):
            # The one provider answer allowed to refresh the Aula session (docs/adr/0001).
            refreshed = await self._api_client._refresh_authentication(force=True)
            if refreshed:
                payload = await request_weekplan()

            if not refreshed or _is_meebook_jwt_expired(payload):
                _LOGGER.warning("Meebook weekplan JWT expired and could not be renewed")
                return []

        plans = _as_list(payload, "Meebook weekplan")
        return [MeebookStudentPlan.from_dict(s) for s in plans]

    async def get_docendo_weekplan(self, week: str) -> list[DocendoWeekPlan]:
        """Return one weekplan per class for all of the guardian's children.

        Docendo does not filter by child. Use ``DocendoWeekPlan.matches_class``
        with the child's ``institution_profile.metadata`` to pair them up.
        """
        jwt = await self._api_client.get_widget_token(WIDGET_DOCENDO)
        headers = {
            "Accept": "application/json",
            # Docendo's own widget sends this misspelled scheme.
            "Authorization": f"Baerer {jwt}",
            "Origin": "https://www.aula.dk",
            "Referer": "https://www.aula.dk/",
        }
        session_uuid = _jwt_subject(jwt)
        if session_uuid:
            headers["aulasessionuuid"] = session_uuid

        payload = await self._transport.send(
            WIDGET_DOCENDO,
            "get",
            f"{DOCENDO_API}/weekplan",
            params={"currentWeekNumber": _zero_padded_week(week), "userProfile": "guardian"},
            headers=headers,
        )

        data = payload.get("data") if isinstance(payload, dict) else None
        plans = data.get("weekPlans") if isinstance(data, dict) else None
        if not isinstance(plans, list):
            # Only the shape is logged: the body holds class names and teachers' notes.
            _LOGGER.warning(
                "Docendo weekplan returned %s with keys %s, treating as empty",
                type(payload).__name__,
                sorted(payload)[:10] if isinstance(payload, dict) else None,
            )
            return []
        return [DocendoWeekPlan.from_dict(plan) for plan in plans if isinstance(plan, dict)]

    async def get_momo_courses(
        self,
        children: list[str],
        institutions: list[str],
        session_uuid: str,
    ) -> list[MomoUserCourses]:
        token = await self._api_client.get_widget_token(WIDGET_HUSKELISTEN)

        params = {
            "widgetVersion": "1.3",
            "userProfile": "guardian",
            "sessionId": session_uuid,
            "children": children,
            "institutions": institutions,
        }

        body = await self._transport.send(
            WIDGET_HUSKELISTEN,
            "get",
            f"{SYSTEMATIC_API}/courses/v1",
            params=params,
            headers={"Aula-Authorization": f"Bearer {token}"},
        )
        courses = _as_list(body, "Huskelisten courses")
        return [MomoUserCourses.from_dict(u) for u in courses]

    async def get_momo_reminders(
        self,
        children: list[str],
        institutions: list[str],
        session_uuid: str,
        from_date: str,
        due_no_later_than: str,
    ) -> list[UserReminders]:
        token = await self._api_client.get_widget_token(WIDGET_HUSKELISTEN)

        params = {
            "widgetVersion": "1.10",
            "userProfile": "guardian",
            "sessionId": session_uuid,
            "children": children,
            "institutions": institutions,
            "from": from_date,
            "dueNoLaterThan": due_no_later_than,
        }

        body = await self._transport.send(
            WIDGET_HUSKELISTEN,
            "get",
            f"{SYSTEMATIC_API}/reminders/v1",
            params=params,
            headers={"Aula-Authorization": f"Bearer {token}"},
        )
        reminders = _as_list(body, "Huskelisten reminders")
        return [UserReminders.from_dict(u) for u in reminders]

    async def get_library_status(
        self,
        widget_id: str,
        children: list[str],
        institutions: list[str],
        session_uuid: str,
    ) -> LibraryStatus:
        token = await self._api_client.get_widget_token(widget_id)
        params = {
            "coverImageHeight": "160",
            "widgetVersion": "1.6",
            "userProfile": "guardian",
            "sessionUUID": session_uuid,
            "institutions": institutions,
            "children": children,
        }

        data = await self._transport.send(
            widget_id,
            "get",
            f"{CICERO_API}/library/status/v3",
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if not isinstance(data, dict):
            _LOGGER.warning(
                "Library status returned %s instead of an object, treating as empty",
                type(data).__name__,
            )
            return LibraryStatus()
        return LibraryStatus.from_dict(data)
