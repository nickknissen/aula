# Aula login: clean-room specification

This document describes how a client logs in to Aula the way the Aula app does. A new
`src/aula/auth/mitid_client.py` is written from it alone.

It holds facts only: addresses, field names, cookie names, the order of the steps and what
each answer looks like. It holds no code and does not describe how any earlier
implementation was organised. See [Provenance](#provenance) for where each fact comes from.

## Before the implementer starts

The maintainer commits one change that removes the old client and everything that shows its
internals:

- `src/aula/auth/mitid_client.py`;
- the tests under `tests/auth/` that start with `test_mitid_client_`, and
  `tests/auth/test_oauth_callback.py`;
- in `tests/test_diagnostic_redaction.py`, the two tests
  `test_oauth_redirect_log_redacts_query_values_but_preserves_actual_redirect` and
  `test_failed_completion_does_not_log_hidden_authentication_html`, which call private methods
  of the old client;
- in `docs/aula-authentication.md`, the name of a private method of the old client (the
  sentence is reworded without it).

The implementer starts from that commit and does not look at its diff. Until the new client
exists, imports of `aula.auth.mitid_client` fail; that is expected.

## Rules for the implementer

- Work from this document, the public interface below, and the files listed under
  [What you may use](#what-you-may-use).
- Do not read the current or any earlier `src/aula/auth/mitid_client.py`, in the working tree
  or in git history (`git log -p`, `git show`, `git blame` on that file).
- Do not read the tests under `tests/auth/` that start with `test_mitid_client_`, or
  `tests/auth/test_oauth_callback.py`. They test the old internals, and new ones replace them.
- Do not read or search for code from scaarup/aula, HairingX/aula, HairingX/aula_connect,
  HairingX/ha_aula_connect, or any other Aula login client.
- Where this document leaves something open, choose for yourself and note the choice in the
  pull request. Do not look for how others did it.

## Overview

The login is OAuth 2.0 authorization code with PKCE (RFC 6749, RFC 7636). The authorization
server at `login.aula.dk` sends the user through SAML to the UniLogin broker, which sends them
on to NemLog-in, where MitID approves the login. The answer travels back the same way as SAML,
and the authorization server finally redirects to the app's redirect URI with a code. The
client swaps the code for tokens.

Every step is a plain HTTP request. No JavaScript has to run, except where noted. Redirects
are followed by the client itself, one at a time, so that it can see each address:

- Every request the new modules send passes `follow_redirects=False` on the request itself,
  whatever the client's default is. (`BrowserClient` sends its own requests and is not
  affected.)
- A `Location` can be absolute or a path only; a path is resolved against the address that
  answered. A form's `action` can also be a path, and is resolved against the address of the
  page that holds the form.
- Stop after 10 redirects in a row and raise the error the step names (see below).

Each request sends the `User-Agent` from `aula.const.USER_AGENT` and nothing else by default.
A caller can hand in their own `httpx.AsyncClient`; the login must not change that client's
own headers or settings, only send its requests through it, with cookies in its jar.

**Unexpected answers.** When an answer is not the redirect, page or form the step expects
(wrong status, no `Location`, form or field missing), raise `SAMLError` in steps 2 to 10 and
`OAuthError` in steps 1, 11 and 12, unless the step names another error. The message names the
step's purpose and the status, never a value from the answer.

## Module layout

The MitID part through NemLog-in (steps 4 to 7) is the same for every service that logs in
with NemLog-in. Keep it in its own module, `src/aula/auth/nemlogin.py`, which knows nothing
about Aula, UniLogin or OAuth: it takes the `httpx.AsyncClient`, the address of
`https://nemlog-in.mitid.dk/login/mitid` reached in step 3, the MitID username, the
authenticator choice and the callbacks, and it returns the page with the `SAMLResponse` form
(its address and HTML). It imports nothing from `aula` except `aula.auth.browser_client`,
`aula.auth.exceptions`, `aula.auth._utils` and `aula.utils.diagnostics`.

`src/aula/auth/mitid_client.py` holds `MitIDAuthClient` and does steps 1 to 3 and 8 to 12
around it. The aim is that `nemlogin.py`, `browser_client.py` and `srp.py` can later become a
package of their own without changes.

## Constants

All in `aula.const`:

| Name | Value |
|---|---|
| `AUTH_BASE_URL` | `https://login.aula.dk` |
| `OAUTH_AUTHORIZE_PATH` | `/simplesaml/module.php/oidc/authorize.php` |
| `OAUTH_TOKEN_PATH` | `/simplesaml/module.php/oidc/token.php` |
| `APP_REDIRECT_URI` | `https://app-private.aula.dk` |
| `OAUTH_CLIENT_ID` | `_99949a54b8b65423862aac1bf629599ed64231607a` |
| `OAUTH_SCOPE` | `aula-sensitive` |
| `USER_AGENT` | a desktop Chrome user agent |

Other addresses that appear below: `https://broker.unilogin.dk`, `https://login.nemlog-in.dk`,
`https://nemlog-in.mitid.dk`, `https://www.mitid.dk`.

## The steps

Steps 1 to 5 and 7 to 12 were all seen in a captured browser login (see Provenance). Step 6 is
done by the existing `BrowserClient`.

### 1. Start OAuth

Make a PKCE pair: a random code verifier, and its challenge as the unpadded base64url of its
SHA-256 (method `S256`). Make a random `state`.

`GET {AUTH_BASE_URL}{OAUTH_AUTHORIZE_PATH}` with the query:

| Parameter | Value |
|---|---|
| `response_type` | `code` |
| `client_id` | `OAUTH_CLIENT_ID` |
| `scope` | `OAUTH_SCOPE` |
| `redirect_uri` | `APP_REDIRECT_URI` |
| `state` | the random state |
| `code_challenge` | the challenge |
| `code_challenge_method` | `S256` |

Answer: `302` to `https://broker.unilogin.dk/auth/realms/broker/protocol/saml-stil` with
`SAMLRequest`, `SigAlg` and `Signature` in the query. Cookie `SimpleSAML` is set on
`login.aula.dk`; keep it, it is needed in step 10.

### 2. The broker's choice of identity provider

`GET` the broker address from step 1. Answer: `200`, an HTML page with one form:

- `method="post"`, `action` an absolute address on
  `broker.unilogin.dk/auth/realms/broker/login-actions/authenticate`, with `client_data`,
  `client_id`, `execution`, `session_code` and `tab_id` in its query. Post to the action as it
  stands; its query has to be kept.
- Two submit buttons named `selectedIdp`, with the values `uni_idp` (UniLogin's own login) and
  `nemlogin3` (MitID through NemLog-in), and one named `showIdpList`.

Cookies set: `AUTH_SESSION_ID`, `KC_AUTH_SESSION_HASH`, `KC_RESTART`, `stil_generic_persist`.

**Bot check.** Some clients are sent somewhere else before this page: the broker redirects to
`https://broker.unilogin.dk/NDBD/init?...`, which redirects to
`https://security-check.stil.dk/NDBD/validate?...`. That host answers `200` with a challenge
page that needs JavaScript to pass. Seen in issue #43. The usual cause is a connection from
outside Denmark. When a redirect leads to `security-check.stil.dk`, stop and raise
`SecurityCheckError`. The first line of its message must say that the likely cause is not
connecting from a Danish IP address, and the message must name `security-check.stil.dk`.

### 3. Choose MitID

`POST` the form's action with the form body `selectedIdp=nemlogin3`
(`application/x-www-form-urlencoded`).

Answer: `303` to `broker.unilogin.dk/auth/realms/broker/broker/nemlogin3/login` (query
`client_id`, `session_code`, `tab_id`). Cookie `RECENTLY_USED_IDP` is set.

Follow the redirects:

1. `broker.unilogin.dk/.../nemlogin3/login`: `302` to `https://login.nemlog-in.dk/idp/saml/3.0/`
   with `RelayState`, `SAMLRequest`, `SigAlg`, `Signature`.
2. `login.nemlog-in.dk/idp/saml/3.0/`: `307` to `https://nemlog-in.mitid.dk/idp/saml/3.0/`, same
   query.
3. `nemlog-in.mitid.dk/idp/saml/3.0/`: `302` to the path `/login/mitid`. Cookies set on
   `nemlog-in.mitid.dk` include `SessionUuid`, `Challenge`, `AuthnTicket` and `Flow`.

### 4. The MitID page

`GET https://nemlog-in.mitid.dk/login/mitid`. Answer: `200`, HTML, and cookie
`__RequestVerificationToken`. The page has one `POST` form to `/login/mitid` with these hidden
fields:

`__RequestVerificationToken`, `NewCulture`, `MitIDUseConfirmed`, `MitIDAuthCode`,
`MitIDAuthenticationCancelled`, `MitIDCoreClientError`, `SessionStorageActiveSessionUuid`,
`SessionStorageActiveChallenge`.

Read the value of the hidden `__RequestVerificationToken` field. It is not the same as the
cookie of that name. If the field is missing, raise `SAMLError`.

### 5. Start MitID

`POST https://nemlog-in.mitid.dk/login/mitid/initialize`, form-encoded, with:

| Field | Value |
|---|---|
| `__RequestVerificationToken` | the field from step 4 |
| `SessionStorageActiveSessionUuid` | the value of the cookie `SessionUuid` |
| `SessionStorageActiveChallenge` | the value of the cookie `Challenge` |

Read `SessionUuid` and `Challenge` from the cookies whose domain is `nemlog-in.mitid.dk`,
ignoring a leading dot (httpx stores a cookie set with `Domain=` as `.nemlog-in.mitid.dk`). If
either is missing, raise `SAMLError`. Step 7 uses the same two values.

The browser also sends the headers `X-Requested-With: XMLHttpRequest`, `Origin:
https://nemlog-in.mitid.dk` and `Referer: https://nemlog-in.mitid.dk/login/mitid`. Send them as
well.

Answer: `200`, `application/json`. The body is a JSON **string** whose content is itself JSON:
decode twice when the first decode gives a string. The object has the keys `CoreClientUrl`,
`Checksum`, `Algorithm` and `Aux`.

`Aux` is base64 of a JSON object with the keys `coreClient` and `parameters`:

- `coreClient.checksum` is base64. The `BrowserClient` wants it as lower-case hex: decode the
  base64, then write the bytes as hex.
- `parameters.authenticationSessionId` is the MitID authentication session id.

If `Aux` is missing, raise `MitIDError`. `CoreClientUrl`, `Checksum` and `Algorithm` are not
needed. A wrong checksum is only noticed by the real MitID, never by a mock, so take care to
get the conversion right.

### 6. MitID approval

This step uses `aula.auth.browser_client.BrowserClient`, which is not part of the rewrite.
Create it with, in order: the checksum as hex, the authentication session id, the
`httpx.AsyncClient` in use, and the keyword arguments `on_qr_codes`, `on_qr_done` and
`on_otp_code` (the caller's callbacks, see below).

Then:

1. `await initialize()`.
2. `await identify_as_user_and_get_available_authenticators(mitid_username)`. It returns a
   `dict` from authenticator code to a readable name. The codes in use are `APP` (the MitID
   app) and `TOKEN` (a code display, "kodeviser").
3. Depending on `auth_method`:
   - `"app"` (the default): `APP` must be offered. Then `await authenticate_with_app()`.
   - `"token"`: `TOKEN` must be offered. Ask the caller for the 6 digits shown on the code
     display (`on_token_digits`) and for the password (`on_password`), then
     `await authenticate_with_token_and_password(digits, password)`.

   If the wanted authenticator is not offered, raise `MitIDError` whose message names both the
   wanted one and the readable names of those offered, or says that none are offered.
4. `await finalize_authentication_and_get_authorization_code()`. It returns the MitID
   authorization code.

Checks on what the caller gives for `"token"`:

- `on_token_digits` missing: raise `MitIDError`.
- The digits, with surrounding whitespace removed, must be numeric (`MitIDError` otherwise)
  and exactly 6 long (`MitIDError` naming the length otherwise).
- `on_password` missing, or the password empty: raise `MitIDError`.

### 7. Finish MitID

`POST https://nemlog-in.mitid.dk/login/mitid`, form-encoded, with the eight fields from step 4:

| Field | Value |
|---|---|
| `__RequestVerificationToken` | the field from step 4 |
| `NewCulture` | empty |
| `MitIDUseConfirmed` | `True` |
| `MitIDAuthCode` | the code from step 6 |
| `MitIDAuthenticationCancelled` | empty |
| `MitIDCoreClientError` | empty |
| `SessionStorageActiveSessionUuid` | cookie `SessionUuid` |
| `SessionStorageActiveChallenge` | cookie `Challenge` |

For a user with **one** MitID identity, the answer is `200` with an HTML page holding a `POST`
form to `https://broker.unilogin.dk/auth/realms/broker/broker/nemlogin3/endpoint`, with the
hidden fields `RelayState` and `SAMLResponse`. The browser submits it by script.

For a user with **several** identities (for example a private one and one for a company), the
answer is a `302` to `/loginoption`, possibly with a query string, so match on the path. Its
body is empty. Follow it:

1. `GET /loginoption` gives a page with a hidden `__RequestVerificationToken` input and one
   link per identity: an `a` element with class `list-link` and a `data-loginoptions`
   attribute holding a small JSON text. Inside the link, `div.list-link-text` holds the name
   and `div.link-list-detail` a detail such as "Privat" or a company name.
2. Show the identities to the caller as a list of `"<name> (<detail>)"`, or just `"<name>"`
   without a detail, in page order, through `on_identity_selected`. It answers with the
   0-based index of the chosen one. Without a callback, take the first.
3. `POST` the address of the `/loginoption` page, form-encoded, with every hidden input of
   that page, plus `ChosenOptionJson` set to the chosen link's `data-loginoptions` text as it
   stands, plus `SessionStorageActiveSessionUuid` and `SessionStorageActiveChallenge` from the
   cookies as in step 5.
4. The answer is either the page with the SAML form, or a `302` to a page that has it. Follow
   redirects until it is found.

If no page with `SAMLResponse` is reached, raise `SAMLError`. Its message must name the path
of the last page reached (such as `/login/error`), and the error text that page shows, if it
has an element with class `validation-summary-errors`.

### 8. Back to the broker

`POST` the form's action with `RelayState` and `SAMLResponse`, form-encoded. Answer: `302` to
`https://broker.unilogin.dk/auth/realms/broker/login-actions/post-broker-login` (query
`client_data`, `client_id`, `tab_id`).

### 9. The broker's post-login page

`GET` the `post-broker-login` address. Answer: `200`, HTML with one `POST` form whose action is
the `post-broker-login` address with `client_data`, `client_id`, `execution`, `session_code`
and `tab_id` in its query. Post to the action as it stands.

What the form holds varies:

- In the capture it had a single submit button named `accept`, and the page submitted it by
  script. The browser's `POST` had an **empty body**: the button is not sent. Post the form's
  `input` elements only, never its buttons (this is what `parse_form` returns).
- A user with more than one role at UniLogin (for example a parent who also works at a school)
  gets a hidden field `selected-aktoer`, empty, which the page's script fills when the user
  picks a role. The role buttons call a script function with the role's code; the parent role
  is `KONTAKT`, staff is for example `MEDARBEJDER_EKSTERN`. Posting it empty is refused with
  `400`. When the form has a `selected-aktoer` field, send `KONTAKT`.
- Other hidden fields are posted as they are, such as `state`.

Post the form's fields, with the change above. Answers:

- `302` to `https://broker.unilogin.dk/auth/realms/broker/broker/after-post-broker-login`
  (query `client_data`, `client_id`, `session_code`, `tab_id`). Go to step 10.
- `200` with a confirmation page, recognised as a `POST` form that has an input named
  `confirmed` (action for example `/auth/realms/broker/login-actions/confirm?...`). Post its
  inputs with `confirmed=true`, and follow its `302` to `after-post-broker-login`.
- Anything else, such as `400`: raise `SAMLError` whose message says there was no redirect from
  post-broker-login, gives the status, and quotes the page's error text (the text in the
  element with id `kc-error-message`, or the page title with id `kc-page-title` when there is
  none).

**Private organisation.** When the user's identity is tied to a private organisation, the
`post-broker-login` page shows no form, but an error in an element with class `alert-text` or
class `kc-feedback-text` ("Du er tilknyttet en privat organisation. ..."). The live broker page
uses `alert-text`; earlier reports had `kc-feedback-text`. Look for both, and use the first
element found. Do not post anything.
Raise `PrivateOrganisationError`, as described under
[MitID for private organisation](#mitid-for-private-organisation).

### 10. SAML to Aula

`GET` the `after-post-broker-login` address. Answer: `200`, HTML with a form with
`id="saml-post-binding"`, `method="post"`, action
`https://login.aula.dk/simplesaml/module.php/saml/sp/saml2-acs.php/app-level3-sp`, and the
hidden field `SAMLResponse`. A `RelayState` field may also be there; post every hidden field
the form has. The page submits it by script.

Cookies set: `KC_RESTART`, `KEYCLOAK_IDENTITY`, `KEYCLOAK_SESSION`.

`POST` the form's action with its fields, form-encoded. Answer: `303` back to
`{AUTH_BASE_URL}{OAUTH_AUTHORIZE_PATH}` with the same query as step 1. Cookies set on
`login.aula.dk`: `SimpleSAML`, `SimpleSAMLAuthToken`.

If the page has no form with `SAMLResponse`, raise `SAMLError`.

### 11. The code

`GET` the `authorize.php` address from the redirect. Answer: `302` to
`https://app-private.aula.dk` with `code` and `state` in the query. Do not request that
address; read the query from the `Location`.

Before any request for tokens:

- `state` must be present and equal to the one sent in step 1. If not, raise `OAuthError`
  whose message mentions the state, and request nothing more.
- `code` must be present. If not, raise `OAuthError` whose message contains
  "No authorization code".

If the `authorize.php` answer is not a redirect to `APP_REDIRECT_URI`, raise `OAuthError`.
Compare the parsed scheme and host exactly with those of `APP_REDIRECT_URI`; a text prefix
check would accept `https://app-private.aula.dk.evil.example`.

### 12. Tokens

Standard OAuth (RFC 6749 section 4.1.3, RFC 7636 section 4.5). Not in the capture, as a
browser cannot make this request.

`POST {AUTH_BASE_URL}{OAUTH_TOKEN_PATH}`, form-encoded, with `Accept: application/json`:

| Field | Value |
|---|---|
| `grant_type` | `authorization_code` |
| `code` | from step 11 |
| `redirect_uri` | `APP_REDIRECT_URI` |
| `client_id` | `OAUTH_CLIENT_ID` |
| `code_verifier` | from step 1 |

The answer is JSON with at least `access_token`, and normally `refresh_token`, `expires_in` and
`token_type`. Add `expires_at` as the current Unix time plus `expires_in` when `expires_in` is
there. Keep the dict as the client's tokens. A non-success answer, a body that is not JSON, or
a JSON object without `access_token` raises `OAuthError`.

### Refresh

`POST {AUTH_BASE_URL}{OAUTH_TOKEN_PATH}`, form-encoded, with `Accept: application/json`:
`grant_type=refresh_token`, `client_id=OAUTH_CLIENT_ID`, `refresh_token`.

| Answer | Result |
|---|---|
| `2xx` with a JSON object holding `access_token` | the new token dict; if it has no `refresh_token`, keep the one sent (Aula usually rotates it); add `expires_at` as above; the client's tokens become this dict |
| `2xx` without `access_token`, or a body that is not JSON | raise `OAuthError`; tokens unchanged |
| `408`, any `5xx`, or a redirect (Aula maintenance) | raise `TokenServerUnavailableError(status_code)` |
| `429` | raise `RateLimitedError` |
| any other non-success | raise `OAuthError` naming the status; the client's tokens stay unchanged |
| any `httpx.TransportError`, timeouts included (a timeout is a `TransportError` but not an `httpx.NetworkError`) | raise `NetworkError` |

Every `OAuthError` from refresh has a message containing "Token refresh failed". Only
`MitIDAuthError` subclasses leave `refresh_access_token`; hass-aula tells a refused token
(`MitIDAuthError`) from a connection problem (`NetworkError`) by class, and asks the user to
log in again only for the first.

### Refresh without a login client

Added 2026-12-04 for issue #291. Callers that only refresh (hass-aula, the CLI's automatic
retry in `auth_flow.py`) should not need a `MitIDAuthClient`. A module-level function in
`mitid_client.py` makes the refresh request:

```text
async refresh_tokens(refresh_token: str, httpx_client: httpx.AsyncClient | None = None) -> dict
```

- It sends the request and follows the table above, except that there are no client tokens to
  set. It returns the new token dict.
- Only `MitIDAuthError` subclasses leave it, as for `refresh_access_token`.
- With `httpx_client`, it uses that client for the one request, with `follow_redirects=False`
  on the request, and does not close it. Without one, it makes its own through
  `httpx.AsyncClient(...)` (redirects off, a 30 second timeout, the Aula user agent), as the
  constructor does, and closes it afterwards.
- `MitIDAuthClient.refresh_access_token` calls it with the client's own `httpx.AsyncClient`
  and sets the client's tokens from the result. Its behaviour does not change.
- It is exported from `aula.auth` and from `aula`.
- `MitIDAuthClient(mitid_username="")` keeps working, because released hass-aula versions use
  it to refresh.

`auth_flow._refresh_token_via_oidc` calls `refresh_tokens` instead of making its own request,
and maps its errors to the ones it raises today:

| From `refresh_tokens` | `_refresh_token_via_oidc` |
|---|---|
| `TokenServerUnavailableError` | `AulaServerError` with the status code |
| `RateLimitedError` | `AulaRateLimitError` with status code 429 |
| `NetworkError` (other) | `AulaConnectionError` |
| `OAuthError` | `AulaLoginRequiredError` |

Before, a `2xx` answer without a usable body returned `None`; now it raises
`AulaLoginRequiredError` like other refusals. `auth_flow.py` keeps no request code of its own.

### MitID for private organisation

Added 2026-12-07 for PR #300 and its follow-up.

UniLogin refuses a MitID that is tied to a private organisation when it comes in through
`nemlogin3`: step 9 shows the refusal page described there. UniLogin wants these users to log in
through "MitID for privat organisation", which it lists under "Lokalt login" and which is the
identity provider `nemlogin3_privat`.

**Already in the client (PR #300).** These facts describe what the client does today, so the
implementer keeps it working:

- The constructor takes `private_organisation: bool = False`. When it is `True`, step 3 posts
  `selectedIdp=nemlogin3_privat` instead of `selectedIdp=nemlogin3`. The addresses in steps 3
  and 8 then have `nemlogin3_privat` in place of `nemlogin3` (`.../broker/nemlogin3_privat/login`
  and `.../broker/nemlogin3_privat/endpoint`). The other steps are the same.
- `aula.auth_flow.authenticate` and `aula.auth_flow.authenticate_and_create_client` take the
  same keyword argument, default `False`, and pass it on to the constructor.
- In step 9, after the role is chosen, a login through `nemlogin3_privat` can answer `200` with
  a page that says the user is logged in. Its `POST` form has no `confirmed` input, only a
  submit button with id `confirmation-button` ("Næste"). Post that form's inputs the way the
  confirmation page's are posted, without the button, and follow the answer as for the
  confirmation page. Do not add a `confirmed` field when the form has none.

**Change: a typed error for the refusal.** Callers need to tell this refusal apart from other
failures without reading the message, so that they can offer the private login. Today it is a
plain `SAMLError` whose message names the Python argument `private_organisation=True`, which
means nothing to a user of the CLI or of hass-aula.

- Add `PrivateOrganisationError` to `aula.auth.exceptions`, a subclass of `SAMLError`, next to
  `SecurityCheckError`. Its docstring says that UniLogin refused the MitID because it is tied
  to a private organisation.
- Step 9 raises it for the refusal, in place of the plain `SAMLError`. As before, nothing is
  posted.
- Its message says that the MitID is tied to a private organisation, that the login has to go
  through "MitID for private organisation", and quotes the refusal text from step 9. It names
  no Python argument and no CLI option, because both library and CLI users read it.
- It is raised the same way with `private_organisation=True`. That can only happen if UniLogin
  refuses the private login too, and the caller should see that.
- Export it from `aula.auth` as well (`from aula.auth import PrivateOrganisationError`).
- `aula.auth_flow.authenticate` does not change: it wraps the error in a `RuntimeError` like
  every other `MitIDAuthError`, with the `PrivateOrganisationError` as `__cause__`. hass-aula
  already reads `TokenInvalidError` and `PasswordInvalidError` from `__cause__`, and will read
  this one the same way.

**Correction 2026-12-07 (1.28.1).** The author of PR #300 reported, from a live login with a
MitID that is tied to a private organisation, that the refusal text is in an element with class
`alert-text`, not `kc-feedback-text`. Version 1.28.0 looked only for `kc-feedback-text`, so the
live refusal ended as "The post-broker-login page has no form: HTTP 200" and
`PrivateOrganisationError` was never raised. Step 9 now names both classes.

## Public interface to keep

`aula.auth.mitid_client.MitIDAuthClient`. Its callers are `src/aula/auth_flow.py`, the tests
in `tests/test_auth_flow.py`, `tests/auth/test_refresh_tokens.py` and
`tests/test_diagnostic_redaction.py`, and the Home Assistant integration hass-aula, which
creates it directly (`MitIDAuthClient(mitid_username="", httpx_client=...)`, then
`refresh_access_token`) and passes its own client with `follow_redirects=False` and
`timeout=30`. Read the aula files; hass-aula's use is described here.

- `mitid_username` may be empty. hass-aula passes `""` to refresh only. Only `authenticate()`
  needs a real username; with an empty one it raises `MitIDError`.
- An `auth_method` other than `"app"` or `"token"` raises `ValueError` in the constructor.
- Without `httpx_client`, the constructor creates its own client by calling
  `httpx.AsyncClient(...)` through the module (`import httpx` at the top of
  `mitid_client.py`), so that a test can patch `aula.auth.mitid_client.httpx.AsyncClient`.

Constructor, all keyword arguments allowed:

| Argument | Type | Default |
|---|---|---|
| `mitid_username` | `str` | required |
| `timeout` | `int` (seconds) | `30` |
| `on_qr_codes` | `Callable[[qrcode.QRCode, qrcode.QRCode], None] \| None` | `None` |
| `on_qr_done` | `Callable[[], None] \| None` | `None` |
| `httpx_client` | `httpx.AsyncClient \| None` | `None`; without one, the client makes its own with redirects off and `timeout` |
| `on_identity_selected` | `Callable[[list[str]], Awaitable[int]] \| None` | `None` |
| `auth_method` | `str`: `"app"` or `"token"` | `"app"` |
| `on_token_digits` | `Callable[[], Awaitable[str]] \| None` | `None` |
| `on_password` | `Callable[[], Awaitable[str]] \| None` | `None` |
| `on_otp_code` | `Callable[[str], None] \| None` | `None` |
| `private_organisation` | `bool` | `False`; see [MitID for private organisation](#mitid-for-private-organisation) |

Members:

- `async authenticate() -> dict`: runs steps 1 to 12 and returns `{"success": True, "tokens":
  <token dict>}`.
- `async refresh_access_token(refresh_token: str) -> dict`: as under Refresh.
- `access_token`, `refresh_token`: from the tokens, or `None`.
- `is_authenticated`: whether there is an access token.
- `tokens`: the token dict or `None`, and settable (callers set cached tokens).
- `cookies`: `dict[str, str]` of the cookies in the jar whose domain is `aula.dk` or a
  subdomain of it; other domains left out.
- `mitid_client`: the `BrowserClient` once step 6 has created it, else `None`.
- `async close()`: closes the `httpx.AsyncClient` only if this object made it.
- `async with` support: `__aenter__` returns the client, `__aexit__` calls `close()`.

Errors, all from `aula.auth.exceptions` (keep the classes and their hierarchy as they are):
`MitIDAuthError` is the base; under it `MitIDError`, `NetworkError`, `SAMLError` and
`OAuthError`; `SecurityCheckError` and `PrivateOrganisationError` are `SAMLError`s;
`TokenServerUnavailableError` and
`RateLimitedError` are `NetworkError`s.

- `authenticate()` raises a `MitIDAuthError` subclass for every failure. A `MitIDAuthError`
  raised anywhere inside, including by `BrowserClient` (for example `TokenInvalidError` or
  `PasswordInvalidError`), reaches the caller as the same object. Any other `Exception` is
  wrapped in a `MitIDAuthError` whose message starts with "Authentication failed", with the
  original as its cause. Only `Exception` is caught: `asyncio.CancelledError` passes through
  untouched (hass-aula cancels a running login when the user closes the dialog). hass-aula
  reads `TokenInvalidError` and `PasswordInvalidError` to tell the user what was wrong, so they
  must not be wrapped.
- **Except callbacks:** an exception raised by one of the caller's callbacks
  (`on_qr_codes`, `on_qr_done`, `on_identity_selected`, `on_token_digits`, `on_password`,
  `on_otp_code`) reaches the caller of `authenticate()` unchanged, the same object, not
  wrapped. This includes callbacks the `BrowserClient` calls.

## Logging

Log through `aula.utils.diagnostics.credential_logger(__name__)`, and pass URLs through
`aula.utils.diagnostics.diagnostic_url()` before logging them. Never log a value of a token,
code, cookie, SAML message, form field or query parameter, nor the MitID username. Logging the
names of a form's fields is fine and useful (for example "selected-aktoer, state"). Log one
info line per step.

## What you may use

- `aula.auth.browser_client.BrowserClient` and `aula.auth.srp` (MIT, from
  Hundter/MitID-BrowserClient).
- `aula.auth._utils.parse_form(form) -> (action, fields)`: reads a BeautifulSoup form's action
  and its inputs. Used by the widgets as well.
- `aula.auth.exceptions`, `aula.const`, `aula.utils.diagnostics`.
- `httpx`, `beautifulsoup4`, `qrcode`, the standard library.
- RFC 6749 and RFC 7636.

## Tests to write

New tests, from this document, against `httpx.MockTransport`. `BrowserClient` checks the
server's SRP proof, so a mock server cannot get through step 6: tests replace
`BrowserClient` with a fake (patching the name where the new modules import it) that returns
an authorization code or raises. At least:

1. A full login from step 1 to 12 with one identity, one role and the app.
2. The bot check gives `SecurityCheckError`, with the message as in step 2.
3. Several identities: the `/loginoption` detour, the names given to `on_identity_selected`,
   `ChosenOptionJson` posted, a `302` after the choice followed.
4. The error page after MitID named in the `SAMLError`.
5. Several roles: `selected-aktoer=KONTAKT` posted.
6. A form without `selected-aktoer` posted unchanged.
7. The confirmation page posted with `confirmed=true`.
8. A refused post-broker-login quotes the page; private organisation raises
   `PrivateOrganisationError` with its text, names neither `private_organisation=True` nor a CLI
   option, and posts nothing. Through `aula.auth_flow.authenticate` it arrives as a
   `RuntimeError` whose `__cause__` is the `PrivateOrganisationError`. The refusal is
   recognised with its text in an `alert-text` element and in a `kc-feedback-text` element.
9. State missing, empty or wrong, and code missing: no token request is made.
10. The token request carries the code verifier.
11. Token method checks: digits, password, authenticator not offered.
12. A callback's own exception reaches the caller unchanged; other failures are
    `MitIDAuthError`.
13. Requests send the Aula user agent and leave a caller's client unchanged; `cookies` keeps
    only aula.dk domains.
14. Refresh: rotation, a refusal leaves tokens unchanged, the error table above, and a timeout
    giving `NetworkError`.
15. Logging: no secret value reaches the log during the OAuth start (a marker in the `state`
    or the redirect query must not appear, the redirect's host and path should), nor when step
    7 fails (markers in the verification token, the MitID code and a `SAMLResponse` field must
    not appear; the log should say the status, such as "HTTP 200", and mention SAML).
16. An empty username is accepted for refresh; an unknown `auth_method` raises `ValueError`.
17. `TokenInvalidError` from the fake `BrowserClient` reaches the caller as the same object;
    cancellation is not wrapped.
18. A redirect from `authorize.php` to a look-alike host raises `OAuthError`.
19. `nemlogin.py` imports nothing Aula-specific (`aula.const`, `mitid_client`).
20. `refresh_tokens`: the error table, rotation and a timeout, with and without a caller's
    client; a caller's client is not closed; `refresh_access_token` sets the client's tokens
    from it; `_refresh_token_via_oidc` maps each error as in its table and makes no request
    of its own.

Put the tests for point 15 in `tests/test_diagnostic_redaction.py`, which lost two tests on
the same subject in the removal commit. Leave the rest of that file as it is.

## Provenance

Why this exists: the earlier `mitid_client.py` came in commit c7ede21 (2026-02-16), adapted
from the login client in scaarup/aula (`custom_components/aula/aula_login_client/client.py`,
`__author__ = "mchrdk"`). That repository is GPL-3.0, while this library is MIT. Some of that
code was still in the file on 2026-12-02. `browser_client.py` and `srp.py` came from
Hundter/MitID-BrowserClient (MIT) and are kept.

Sources of the facts above:

| Steps | Source |
|---|---|
| 1 to 5, 7 (one identity), 8 to 11 | a browser capture (HAR) of a login with the app's OAuth address, made by the maintainer on 2026-12-02, read for names of addresses, fields, cookies and keys only |
| 6 | the public methods of `BrowserClient` (MIT) |
| 2 (bot check), 7 (several identities, error page), 9 (roles, confirmation, refusal, private organisation) | this project's own issues and tests, written from failures users reported (for example issue #43 and the hass-aula setup with several roles), August to November 2026 |
| 12, Refresh | RFC 6749 and RFC 7636, `aula.const`, and this project's own refresh error handling (October and November 2026) |
| Public interface | `auth_flow.py`, the tests that call `MitIDAuthClient`, and hass-aula's use of it; `timeout=30`, `is_authenticated`, `mitid_client` and the `{"success": True, ...}` return shape appear in none of those and were taken from the current `mitid_client.py`'s signature |
| Step 9 empty body | the same capture |
| Errors passing unwrapped, empty username, refresh message | hass-aula's code and `tests/auth/test_refresh_tokens.py` |
| MitID for private organisation (`nemlogin3_privat`, the page with only a Next button) | PR #300 (2026-12-07), tested by its author with a real MitID that is tied to a private organisation; the `alert-text` class from the author's comment on #300 after a live refusal (2026-12-07) |

The spec writer had read parts of the GPL client earlier on 2026-12-02 (while comparing it with
this library), and parts of the current `mitid_client.py` (its public interface, refresh, and
briefly its handling of `follow_redirects`) while writing this document. The spec writer
therefore writes no code for the new files. The implementer has read neither.

An independent reviewer, under the same reading rules as the implementer, checked this
document against the allowed sources on 2026-12-02 before it was handed over.

The implementer reported one departure from the reading list: the first 80 lines of
`docs/aula-authentication.md`, this project's own prose about the OAuth constants and the
order of the browser login. It holds no code, and the old client's private names had been
removed from it in the removal commit.

Both new modules passed a live login through the MitID app and a live refresh, made the way
hass-aula calls it, on 2026-12-03.
