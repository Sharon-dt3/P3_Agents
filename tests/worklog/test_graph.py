from __future__ import annotations

import re

import httpx
import pytest

from worklog.graph import (
    MAX_FILE_BYTES,
    MAX_FILES_PER_PERSON,
    GraphAuth,
    GraphAuthError,
    GraphClient,
    GraphError,
    GraphNotFound,
    GraphPermissionError,
)
from worklog.graph_testing import CLIENT_ID, SECRET, TENANT, TOKEN, FakeTenant

PATTERN = re.compile(r"(?i)timesheet.*\.xlsx$")
ANN = "ann@dt3.example.invalid"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def build(tenant: FakeTenant, *, clock: Clock | None = None, secret: str = SECRET) -> tuple[GraphClient, GraphAuth]:
    transport = httpx.MockTransport(tenant)
    auth = GraphAuth(TENANT, CLIENT_ID, secret, transport=transport, now=clock or Clock())
    return GraphClient(auth, transport=transport, sleep=lambda s: None), auth


def files(tenant, email=ANN, **kw):
    client, _ = build(tenant)
    return client.timesheets(email, folder=kw.get("folder", "Timesheets"), name_pattern=kw.get("pattern", PATTERN), search_text=kw.get("search_text", "timesheet"))


# ---- signing in as the app


def test_the_app_signs_in_with_its_own_credentials_and_the_token_is_sent_to_graph():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    assert [f.name for f in files(tenant)] == ["Timesheet_2026.xlsx"]
    assert tenant.tokens_issued == 1
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in tenant.graph_calls)


def test_one_token_is_reused_until_it_is_about_to_expire():
    tenant, clock = FakeTenant(expires_in=3600), Clock()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    client, _ = build(tenant, clock=clock)
    for _ in range(3):
        client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    assert tenant.tokens_issued == 1
    clock.now += 3600 - 60  # inside the two-minute margin
    client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    assert tenant.tokens_issued == 2


def test_a_token_still_valid_with_time_to_spare_is_not_replaced():
    tenant, clock = FakeTenant(expires_in=3600), Clock()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    client, _ = build(tenant, clock=clock)
    client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    clock.now += 3600 - 121
    client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    assert tenant.tokens_issued == 1


def test_a_wrong_secret_is_a_clear_refusal_with_the_code_and_a_hint_and_never_the_secret():
    tenant = FakeTenant()
    _, auth = build(tenant, secret="wrong-secret-value")
    with pytest.raises(GraphAuthError) as caught:
        auth.token()
    message = str(caught.value)
    assert "Microsoft refused the app's sign-in (invalid_client, AADSTS7000215)" in message
    assert "client secret is correct and has not expired" in message
    assert "wrong-secret-value" not in message and SECRET not in message


def test_a_sign_in_that_cannot_reach_microsoft_says_so():
    def down(request):
        raise httpx.ConnectError("no route")

    auth = GraphAuth(TENANT, CLIENT_ID, SECRET, transport=httpx.MockTransport(down))
    with pytest.raises(GraphError, match=r"could not reach Microsoft's sign-in \(ConnectError\)"):
        auth.token()


def test_the_secret_is_sent_only_to_microsofts_sign_in_and_nowhere_else():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"data", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    client.download(file)
    sent_secret = [r for r in tenant.requests if SECRET in r.content.decode(errors="ignore") or SECRET in str(r.url)]
    assert [r.url.host for r in sent_secret] == ["login.microsoftonline.com"]
    assert SECRET not in "".join(f"{k}{v}" for r in tenant.requests for k, v in r.headers.items())


# ---- finding timesheets


def test_only_timesheet_workbooks_are_listed_newest_first():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2025.xlsx", b"a", folder="Timesheets", modified="2025-12-31T10:00:00Z")
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"b", folder="Timesheets", modified="2026-10-20T10:00:00Z")
    tenant.add_file(ANN, "Budget.xlsx", b"c", folder="Timesheets")  # not a timesheet by name
    tenant.add_file(ANN, "Timesheet notes.docx", b"d", folder="Timesheets")  # not a workbook
    tenant.add_file(ANN, "~$Timesheet_2026.xlsx", b"e", folder="Timesheets")  # Excel's lock file
    tenant.add_folder_item(ANN, "Timesheet archive.xlsx", folder="Timesheets")  # a folder that happens to look like one
    assert [f.name for f in files(tenant)] == ["Timesheet_2026.xlsx", "Timesheet_2025.xlsx"]


def test_a_listed_file_carries_the_link_the_size_and_the_owner():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"12345", folder="Timesheets")
    [file] = files(tenant)
    assert (file.owner, file.size, file.web_url) == (ANN, 5, f"https://dt3.example.invalid/personal/{ANN}/Timesheet_2026.xlsx")


def test_a_long_folder_is_read_across_pages_and_only_the_newest_few_are_kept():
    tenant = FakeTenant(page_size=2)
    for n in range(7):
        tenant.add_file(ANN, f"Timesheet_{n}.xlsx", b"x", folder="Timesheets", modified=f"2026-0{n + 1}-01T00:00:00Z")
    got = files(tenant)
    assert len(got) == MAX_FILES_PER_PERSON == 5
    assert got[0].name == "Timesheet_6.xlsx"
    assert len([r for r in tenant.graph_calls if "children" in r.url.path]) == 4  # 7 items over pages of 2


def test_a_folder_with_a_space_and_a_nested_path_is_asked_for_correctly():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Documents/My Timesheets")
    assert [f.name for f in files(tenant, folder="/Documents/My Timesheets/")] == ["Timesheet_2026.xlsx"]


def test_with_no_folder_the_whole_drive_is_searched_by_name():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Somewhere")
    assert [f.name for f in files(tenant, folder=None)] == ["Timesheet_2026.xlsx"]
    assert any("search(q='timesheet')" in r.url.path for r in tenant.graph_calls)


def test_a_quote_in_the_search_text_cannot_break_out_of_the_query():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Somewhere")
    files(tenant, folder=None, search_text="o'brien")
    assert any("search(q='o''brien')" in r.url.path or "o%27%27brien" in str(r.url) for r in tenant.graph_calls)


def test_a_person_with_no_such_folder_is_not_found_for_that_person_only():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    with pytest.raises(GraphNotFound, match="has no OneDrive or no such folder"):
        files(tenant, email="nobody@dt3.example.invalid")
    with pytest.raises(GraphNotFound):
        files(tenant, folder="No such folder")


def test_a_missing_permission_is_a_permission_error_naming_what_to_ask_for():
    tenant = FakeTenant()
    tenant.fail["/children"] = 403
    with pytest.raises(GraphPermissionError, match=r"Files\.Read\.All, with admin consent"):
        files(tenant)


def test_an_error_from_microsoft_never_carries_its_address_into_the_message():
    tenant = FakeTenant()
    tenant.fail["/children"] = 500
    with pytest.raises(GraphError) as caught:
        files(tenant)
    assert "secret.example.invalid" not in str(caught.value) and "SECRET" not in str(caught.value)


# ---- downloading


def test_a_file_is_downloaded_through_the_redirect_without_sending_the_token_to_the_download_address():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"WORKBOOK-BYTES", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    assert client.download(file) == b"WORKBOOK-BYTES"
    download = [r for r in tenant.requests if r.url.host == "download.example.invalid"]
    assert len(download) == 1 and "authorization" not in download[0].headers


def test_a_direct_answer_without_a_redirect_is_accepted_too():
    tenant = FakeTenant()
    tenant.redirect = False
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"DIRECT", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    assert client.download(file) == b"DIRECT"


def test_a_file_too_big_is_refused_before_any_download():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets", size=MAX_FILE_BYTES + 1)
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    with pytest.raises(GraphError, match="more than the 30 MB"):
        client.download(file)
    assert not [r for r in tenant.requests if "content" in r.url.path]


def test_a_download_that_fails_after_the_redirect_is_an_error_not_empty_data():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    del tenant.content[file.id]
    tenant.redirect = False
    with pytest.raises(GraphNotFound):
        client.download(file)


def test_a_redirect_with_no_address_is_an_error():
    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 3600})
        return httpx.Response(302)

    transport = httpx.MockTransport(handler)
    client = GraphClient(GraphAuth(TENANT, CLIENT_ID, SECRET, transport=transport), transport=transport, sleep=lambda s: None)
    from worklog.graph import DriveFile

    with pytest.raises(GraphError, match="redirect that has no address"):
        client.download(DriveFile(ANN, "id", "Timesheet.xlsx", 5, None, None))


def test_nothing_but_reads_is_ever_sent_to_graph():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    client.download(file)
    assert {r.method for r in tenant.graph_calls} == {"GET"}
    assert [r.method for r in tenant.requests if r.url.host == "login.microsoftonline.com"] == ["POST"]


def test_a_download_address_that_answers_with_an_error_is_an_error_not_empty_data():
    tenant = FakeTenant()
    tenant.add_file(ANN, "Timesheet_2026.xlsx", b"x", folder="Timesheets")
    client, _ = build(tenant)
    [file] = client.timesheets(ANN, folder="Timesheets", name_pattern=PATTERN)
    tenant.download_status = 500
    with pytest.raises(GraphError, match=r"the download failed \(HTTP 500\)"):
        client.download(file)
