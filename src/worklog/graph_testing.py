"""A simulated Microsoft tenant for the tests: the sign-in endpoint, people's OneDrives with folders and files, and pre-authorised download addresses.

It answers with the shapes Microsoft Graph's documentation describes. It also records every request, so a test can check that nothing but reads was made, that the app's token
went to Graph and never to a download address, and that no secret appeared where it should not.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, unquote

import httpx

TENANT = "tenant-guid"
CLIENT_ID = "client-guid"
SECRET = "s3cret-value-that-must-never-be-printed"
TOKEN = "access-token-abc"
DOWNLOAD_HOST = "https://download.example.invalid"


class FakeTenant:
    def __init__(self, *, secret: str = SECRET, expires_in: int = 3600, page_size: int = 200) -> None:
        self.secret = secret
        self.expires_in = expires_in
        self.page_size = page_size
        self.drives: dict[str, dict[str, list[dict]]] = {}  # email -> folder ("" for the root) -> items
        self.content: dict[str, bytes] = {}  # item id -> file bytes
        self.requests: list[httpx.Request] = []
        self.tokens_issued = 0
        self.fail: dict[str, int] = {}  # a fragment of a path -> the status to answer with
        self.redirect = True
        self.no_drive: set[str] = set()
        self.download_status: int | None = None  # make the pre-authorised download address answer with this status

    def add_file(self, email: str, name: str, data: bytes, *, folder: str = "", modified: str = "2026-10-20T10:00:00Z", size: int | None = None, item_id: str | None = None) -> str:
        item_id = item_id or f"{email}-{name}"
        self.drives.setdefault(email, {}).setdefault(folder, []).append(
            {"id": item_id, "name": name, "size": len(data) if size is None else size, "webUrl": f"https://dt3.example.invalid/personal/{email}/{name}", "lastModifiedDateTime": modified, "file": {}}
        )
        self.content[item_id] = data
        return item_id

    def add_folder_item(self, email: str, name: str, *, folder: str = "") -> None:
        self.drives.setdefault(email, {}).setdefault(folder, []).append({"id": f"dir-{name}", "name": name, "folder": {}})

    # ---- the transport

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if request.url.host == "login.microsoftonline.com":
            return self._token(request)
        if request.url.host == "download.example.invalid":
            if "authorization" in request.headers:
                return httpx.Response(400, json={"error": "the app's token must not be sent to a download address"})
            if self.download_status:
                return httpx.Response(self.download_status)
            item_id = unquote(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, content=self.content[item_id])
        assert request.url.host == "graph.microsoft.com", url
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})
        path = unquote(request.url.path)
        for fragment, status in self.fail.items():
            if fragment in path:
                return httpx.Response(status, json={"error": {"code": "x", "message": "https://secret.example.invalid/?sig=SECRET"}})
        marker = "/v1.0/users/"
        email, _, rest = path[path.index(marker) + len(marker) :].partition("/drive")
        if (email in self.no_drive or email not in self.drives) and (email in self.no_drive or "/items/" not in rest):
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        if rest.startswith("/root:/") and rest.endswith(":/children"):
            return self._page(request, email, rest[len("/root:/") : -len(":/children")])
        if rest.startswith("/root/search(q='"):
            return self._page(request, email, None)
        if rest.startswith("/items/") and rest.endswith("/content"):
            item_id = rest[len("/items/") : -len("/content")]
            if item_id not in self.content:
                return httpx.Response(404, json={})
            if self.redirect:
                return httpx.Response(302, headers={"location": f"{DOWNLOAD_HOST}/{item_id}"})
            return httpx.Response(200, content=self.content[item_id])
        return httpx.Response(404, json={})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        ok = form.get("client_secret") == [self.secret] and form.get("client_id") == [CLIENT_ID] and form.get("grant_type") == ["client_credentials"] and form.get("scope") == ["https://graph.microsoft.com/.default"]
        if not ok or TENANT not in request.url.path:
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided. Trace ID: 1234 Correlation ID: abcd"})
        self.tokens_issued += 1
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": self.expires_in, "token_type": "Bearer"})

    def _page(self, request: httpx.Request, email: str, folder: str | None) -> httpx.Response:
        if folder is not None:
            if folder not in self.drives.get(email, {}):
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            items = self.drives[email][folder]
        else:
            items = [i for folder_items in self.drives.get(email, {}).values() for i in folder_items]
        start = int(request.url.params.get("page", 0))
        chunk = items[start : start + self.page_size]
        body: dict = {"value": chunk}
        if start + self.page_size < len(items):
            body["@odata.nextLink"] = f"{str(request.url).split('?')[0]}?page={start + self.page_size}"
        return httpx.Response(200, json=body)

    # ---- what a test checks

    @property
    def graph_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "graph.microsoft.com"]

    def everything_sent(self) -> str:
        return json.dumps([(r.method, str(r.url), dict(r.headers)) for r in self.requests], default=str)


def timesheet_bytes(person: str | None, rows: list[list], *, sheet: str = "October 26") -> bytes:
    """An .xlsx in the monthly layout DT3's timesheets use: a header block with the employee's name in D2, the table's headers on row 11, then one row per day.
    Each row is [date, day name, hours, what was done, PBI]. A row's date is text like "22/10/2026"."""
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws["A1"] = "Monthly Timesheet"
    ws["A2"], ws["D2"] = "Employee Name", person
    for col, head in enumerate(["Timesheet Date", "Day", "No of Hours", "Day Summary", "PBI"], start=1):
        ws.cell(row=11, column=col, value=head)
    for offset, row in enumerate(rows):
        for col, value in enumerate(row, start=1):
            ws.cell(row=12 + offset, column=col, value=value)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
