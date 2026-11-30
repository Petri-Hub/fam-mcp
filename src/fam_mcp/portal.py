import asyncio
import sys

from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from http import HTTPStatus

from . import device
from .errors import AuthenticationError, MfaCodeInvalidError, MfaRequiredError, PortalSessionExpiredError, PortalSystemError, PortalUnavailableError, PortalUnknownError
from .utils import to_soup

class Portal:
  """Async session against the FAM portal: logs in, renews the session when it expires, decodes pages.

  One instance serves the whole server; its lifetime is managed by the lifespan in server.py."""

  def __init__(self, base_url: str, username: str, password: str) -> None:
    """Prepare the session holder; nothing is sent to the portal until start() or the first request.

    base_url is the portal address, username the CPF (digits only) and password the portal password."""
    self._base_url = base_url
    self._username = username
    self._password = password
    self._client = self._new_client()  # one client for the whole run, so in-flight requests are never cut by a re-login
    self._login_lock = asyncio.Lock()
    self._session = 0  # bumped on every successful login; lets concurrent calls share one re-login
    self._sid: str | None = None
    self._host = urlparse(base_url).hostname or ""
    self._mfa_blocked_with: dict[str, str] | None = None  # trusted-device cookies we had when the portal asked for a code; see login()

  def _new_client(self) -> httpx.AsyncClient:
    """Build the HTTP client: 30 s timeout (10 s to connect) and no automatic redirects, because a redirect is how the portal signals both a successful login and an expired session."""
    return httpx.AsyncClient(base_url=self._base_url, timeout=httpx.Timeout(30, connect=10), follow_redirects=False)

  def owns(self, url: str) -> bool:
    """True when url is served by the portal (a relative url like /arquivo.php?c=... or one on the portal host), False for any external link."""
    host = urlparse(url).hostname
    return host is None or host.lower() == self._host.lower()

  def absolute(self, url: str) -> str:
    """Full address of a portal url, relative or not."""
    return urljoin(self._base_url, url)

  async def start(self) -> None:
    """Log in when the server starts. A failure is only logged, so the server still starts; the first tool call tries again and reports the error to the client."""
    try:
      await self.login()
    except Exception as error:  # a tool call will retry the login and report the failure properly
      print(f"Initial login failed: {error!r}", file=sys.stderr)

  async def close(self) -> None:
    """Close the HTTP client when the server shuts down."""
    await self._client.aclose()

  async def login(self, seen_session: int | None = None) -> None:
    """Open a fresh session. The portal answers 302 to pg_portal.php on success, to index.php?login_falha=N on bad credentials and
    to mfa_validar.php when it wants the code it e-mailed to the student (a trusted device skips that step, see mfa.py).

    seen_session is the session number a failed request was made with; if another call already renewed it, there is nothing to do.
    Raises AuthenticationError on bad credentials and MfaRequiredError when a code is needed."""
    async with self._login_lock:
      if seen_session is not None and seen_session != self._session:
        return

      # Every login that reaches the code step e-mails the student, so do not try again until the trusted-device cookies change.
      if self._mfa_blocked_with is not None and device.load() == self._mfa_blocked_with:
        raise MfaRequiredError()

      if await self._authenticate():
        raise MfaRequiredError()

      await self._open_home()

  async def _authenticate(self) -> bool:
    """Post the credentials with the trusted-device cookies. Returns True when the portal asks for the e-mailed code instead of opening the session."""
    self._client.cookies.clear()
    self._set_cookies(device.load())
    response = await self._client.post("validacao.php", data={"user": self._username, "senha": self._password})
    self._raise_for_status(response)
    self._sid = response.cookies.get("PHPSESSID") or self._sid

    if response.status_code != HTTPStatus.FOUND:
      raise PortalUnknownError()

    location = response.headers.get("location", "")

    if location.startswith("mfa_validar.php"):
      self._mfa_blocked_with = device.load()
      return True

    if not location.startswith("pg_portal.php"):
      raise AuthenticationError()

    return False

  async def _open_home(self) -> None:
    """Finish a login: a CPA survey page can replace the home page until it is dismissed; this is the "answer later" request."""
    self._restore_cookie()
    await self._client.post("pg_portal.php", params={"frame": "frame_avisos.php", "entrada": "X", "libera_menu": "X"}, data={"libera_menu": ""})
    self._session += 1
    self._mfa_blocked_with = None
    device.save(self._device_cookies())

  async def request_mfa(self) -> bool:
    """First half of `fam-mcp mfa`: sign in and let the portal e-mail the code. Returns False if this device is already trusted (the session is then open)."""
    async with self._login_lock:
      if not await self._authenticate():
        await self._open_home()
        return False
      return True

  async def submit_mfa(self, code: str) -> None:
    """Second half of `fam-mcp mfa`: send the e-mailed code and ask the portal to remember the device for 30 days.

    Raises MfaCodeInvalidError if the portal does not accept it."""
    async with self._login_lock:
      response = await self._client.post("mfa_validar.php", data={"codigo_mfa": code, "lembrar_dispositivo": "1"})
      self._raise_for_status(response)
      self._sid = response.cookies.get("PHPSESSID") or self._sid

      if not (response.status_code == HTTPStatus.FOUND and response.headers.get("location", "").startswith("pg_portal.php")):
        raise MfaCodeInvalidError()

      await self._open_home()

  def _device_cookies(self) -> dict[str, str]:
    """The cookies in the jar that mark this device as trusted (everything but the session and load-balancer ones)."""
    return {cookie.name: cookie.value for cookie in self._client.cookies.jar if device.is_device_cookie(cookie.name) and cookie.value}

  def _set_cookies(self, cookies: dict[str, str]) -> None:
    for name, value in cookies.items():
      self._client.cookies.set(name, value, domain=self._host, path="/")

  def _restore_cookie(self) -> None:
    """The portal answers even an expired request with a fresh anonymous PHPSESSID. When such a late response lands after another call
    has logged in again, it would replace the authenticated cookie, so put the authenticated one back before every attempt."""
    if self._sid and {cookie.value for cookie in self._client.cookies.jar if cookie.name == "PHPSESSID"} != {self._sid}:
      trusted = self._device_cookies()
      self._client.cookies.clear()
      self._set_cookies({"PHPSESSID": self._sid, **trusted})

  async def request(self, method: str, path: str, params: dict | None = None, data: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """Send a request and return the response, logging in again once if the session expired.

    Raises PortalSessionExpiredError if the portal still sends us to the login page afterwards, and PortalSystemError or PortalUnavailableError on server-side failures."""
    for attempt in range(2):
      session = self._session
      self._restore_cookie()
      response = await self._send(method, path, params, data, headers)
      self._raise_for_status(response)

      if self._session_expired(response):
        if attempt == 0:
          await self.login(session)
          continue
        raise PortalSessionExpiredError()

      return response

    raise PortalUnknownError()

  async def _send(self, method: str, path: str, params: dict | None, data: dict | None, headers: dict | None) -> httpx.Response:
    """The portal's Apache sometimes drops a reused keep-alive connection; every request here is a read, so retry once."""
    try:
      return await self._client.request(method, path, params=params, data=data, headers=headers)
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
      return await self._client.request(method, path, params=params, data=data, headers=headers)

  async def get(self, path: str, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """GET a portal path with optional query parameters and headers; see request()."""
    return await self.request("GET", path, params=params, headers=headers)

  async def post(self, path: str, params: dict | None = None, data: dict | None = None) -> httpx.Response:
    """POST form data to a portal path with optional query parameters; see request()."""
    return await self.request("POST", path, params=params, data=data)

  async def page(self, frame: str, **params: str | int) -> BeautifulSoup:
    """GET pg_portal.php?frame=<frame>&... and return the parsed HTML. Extra keyword arguments become query parameters."""
    response = await self.get("pg_portal.php", params={"frame": frame, **params})
    return to_soup(self._decode(response))

  async def page_post(self, frame: str, data: dict, **params: str | int) -> BeautifulSoup:
    """Same as page(), for the few read-only screens that need a form POST; data is the form body."""
    response = await self.post("pg_portal.php", params={"frame": frame, **params}, data=data)
    return to_soup(self._decode(response))

  @staticmethod
  def _decode(response: httpx.Response) -> str:
    """The portal now serves UTF-8. The old one declared ISO-8859-1 but served Windows-1252 (a teacher's pasted en dash arrived as byte 0x96),
    so fall back to cp1252, identical to ISO-8859-1 for every other character, when the bytes are not valid UTF-8."""
    try:
      return response.content.decode("utf-8")
    except UnicodeDecodeError:
      return response.content.decode("cp1252", errors="replace")

  @staticmethod
  def _session_expired(response: httpx.Response) -> bool:
    """True when the portal redirected to its login page, meaning the session is no longer valid.
    The portal sends an anonymous request to frame_index.php, and index.php is the login page itself."""
    return response.is_redirect and "index.php" in response.headers.get("location", "")

  @staticmethod
  def _raise_for_status(response: httpx.Response) -> None:
    """Turn the portal's server-side failures into our errors: HTTP 500 is PortalSystemError, 502/503/504 are PortalUnavailableError. Other statuses pass through."""
    if response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR:
      raise PortalSystemError()
    if response.status_code in (HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT):
      raise PortalUnavailableError()
