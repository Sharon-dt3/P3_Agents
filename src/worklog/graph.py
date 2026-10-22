"""Microsoft Graph, read-only, signed in as the app itself (no person signs in): finding and downloading people's timesheets from their OneDrive.

PERMISSION: the app registration needs the Microsoft Graph **Application** permission `Files.Read.All`, with admin consent. With it the app can open any user's
OneDrive by their sign-in name (`/users/{email}/drive`), which is why the people whose timesheets are wanted are listed in the project file. The app is not given
the permission to list users, so it cannot discover people by itself. Only read calls are made: GET to list and download, and a POST to Microsoft's token endpoint.

STATUS: written against Microsoft Graph v1.0's documented shapes and tested against a simulated Graph. It has NOT yet been run against DT3's tenant, because the
permission has not been granted. The assumptions that could be wrong, for scripts/worklog_check_graph.py to confirm:

  1. `POST {login}/{tenant}/oauth2/v2.0/token` with the client credentials and scope `https://graph.microsoft.com/.default` returns an access token.
  2. `GET /users/{email}/drive/root:/{folder}:/children` lists a folder's items, each with `name`, `id`, `size`, `webUrl`, `lastModifiedDateTime` and a `file` facet,
     and pages with `@odata.nextLink`.
  3. `GET /users/{email}/drive/root/search(q='...')` finds files by name when no folder is given.
  4. `GET /users/{email}/drive/items/{id}/content` answers 302 with a `Location` to a pre-authorised download address (which must be fetched WITHOUT the app's token).
  5. A user with no OneDrive, or no such folder, is a 404 for that person only; a missing permission is a 403 for everyone.

What is reported rather than hidden: a person with no folder or no timesheet is listed as missing; a file that cannot be downloaded or read is a problem shown in
the report; a refused sign-in or a missing permission stops the read and posts nothing. No secret is ever put in a message or a log line.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from worklog.http import HttpClient, HttpError

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
SCOPE = "https://graph.microsoft.com/.default"
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_FILES_PER_PERSON = 5
TOKEN_MARGIN_SECONDS = 120
PAGE = 200
_AADSTS = re.compile(r"AADSTS\d+")


class GraphError(Exception):
    """A Graph call failed. The message says why and carries no address, token or secret."""


class GraphAuthError(GraphError):
    """Microsoft refused the app's sign-in."""


class GraphPermissionError(GraphError):
    """The app is signed in but is not allowed to read the files: the permission or its admin consent is missing."""


class GraphNotFound(GraphError):
    """This person has no OneDrive, or no such folder."""


@dataclass(frozen=True)
class DriveFile:
    owner: str  # the sign-in name whose OneDrive it is in
    id: str
    name: str
    size: int
    web_url: str | None
    modified: str | None


class GraphAuth(httpx.Auth):
    """The app's own sign-in (client credentials). It asks for a token when it has none or the last one is about to expire, and never prints a secret."""

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        *,
        transport: httpx.BaseTransport | None = None,
        now: Callable[[], float] = time.time,
        login: str = LOGIN,
    ) -> None:
        self._tenant, self._client_id, self._secret = tenant_id, client_id, client_secret
        self._client = httpx.Client(transport=transport, timeout=30)
        self._now = now
        self._login = login.rstrip("/")
        self._token: str | None = None
        self._expires_at = 0.0

    def seconds_left(self) -> int:
        """How long the current token has left, in seconds (0 when there is none)."""
        return max(0, int(self._expires_at - self._now())) if self._token else 0

    def token(self) -> str:
        if self._token is None or self._now() >= self._expires_at - TOKEN_MARGIN_SECONDS:
            self._token, self._expires_at = self._fetch()
        return self._token

    def _fetch(self) -> tuple[str, float]:
        try:
            response = self._client.post(
                f"{self._login}/{self._tenant}/oauth2/v2.0/token",
                data={"client_id": self._client_id, "client_secret": self._secret, "scope": SCOPE, "grant_type": "client_credentials"},
            )
        except httpx.TransportError as exc:
            raise GraphError(f"could not reach Microsoft's sign-in ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise GraphAuthError(self._why(response))
        body = response.json()
        return str(body["access_token"]), self._now() + float(body.get("expires_in", 3600))

    @staticmethod
    def _why(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            body = {}
        code = str(body.get("error", f"HTTP {response.status_code}"))
        aadsts = _AADSTS.search(str(body.get("error_description", "")))
        detail = f" ({code}{', ' + aadsts.group(0) if aadsts else ''})"
        hint = "Check the tenant ID and client ID, and that the client secret is correct and has not expired." if code in ("invalid_client", "unauthorized_client") else ""
        return f"Microsoft refused the app's sign-in{detail}. {hint}".strip()

    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
        request.headers["Authorization"] = f"Bearer {self.token()}"
        yield request


class GraphClient:
    def __init__(self, auth: GraphAuth, *, transport: httpx.BaseTransport | None = None, **client_options: Any) -> None:
        self._http = HttpClient(GRAPH, auth=auth, transport=transport, **client_options)
        self._plain = httpx.Client(transport=transport, timeout=120, follow_redirects=False)  # the download address is pre-authorised: no token is sent to it

    # ---- finding

    def timesheets(self, owner: str, *, folder: str | None, name_pattern: re.Pattern[str], search_text: str = "timesheet") -> list[DriveFile]:
        """The matching .xlsx files in a person's OneDrive, newest first. Raises GraphNotFound for a person with no OneDrive or no such folder."""
        who = quote(owner, safe="@")
        if folder:
            path = f"/users/{who}/drive/root:/{quote(folder.strip('/'), safe='/')}:/children"
        else:
            path = f"/users/{who}/drive/root/search(q='{quote(search_text.replace(chr(39), chr(39) * 2))}')"
        found: list[DriveFile] = []
        next_page: str | None = path
        params: dict[str, Any] | None = {"$top": PAGE}
        while next_page:
            data = self._get(next_page, params, owner)
            for item in data["value"]:
                if "file" not in item or "folder" in item:
                    continue
                name = str(item["name"])
                if not name.lower().endswith(".xlsx") or name.startswith("~$") or not name_pattern.search(name):
                    continue
                found.append(DriveFile(owner, str(item["id"]), name, int(item.get("size", 0)), item.get("webUrl"), item.get("lastModifiedDateTime")))
            next_page, params = data.get("@odata.nextLink"), None
        return sorted(found, key=lambda f: f.modified or "", reverse=True)[:MAX_FILES_PER_PERSON]

    def _get(self, path: str, params: dict[str, Any] | None, owner: str) -> dict[str, Any]:
        try:
            return self._http.get_json(path, params=params)
        except HttpError as exc:
            raise self._map(exc, owner) from None

    # ---- reading

    def download(self, file: DriveFile) -> bytes:
        if file.size > MAX_FILE_BYTES:
            raise GraphError(f"{file.name} is {file.size // (1024 * 1024)} MB, more than the {MAX_FILE_BYTES // (1024 * 1024)} MB this reader will download")
        try:
            response = self._http.request("GET", f"/users/{quote(file.owner, safe='@')}/drive/items/{quote(file.id, safe='')}/content")
        except HttpError as exc:
            raise self._map(exc, file.owner) from None
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                raise GraphError(f"{file.name}: Microsoft answered with a redirect that has no address")
            try:
                response = self._plain.get(location)
            except httpx.TransportError as exc:
                raise GraphError(f"{file.name}: could not download it ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise GraphError(f"{file.name}: the download failed (HTTP {response.status_code})")
        return response.content

    @staticmethod
    def _map(exc: HttpError, owner: str) -> GraphError:
        if exc.status == 404:
            return GraphNotFound(f"{owner} has no OneDrive or no such folder (HTTP 404)")
        if exc.status in (401, 403):
            return GraphPermissionError(
                f"Microsoft refused access (HTTP {exc.status}). The app needs the Microsoft Graph Application permission Files.Read.All, with admin consent granted."
            )
        return GraphError(str(exc))
