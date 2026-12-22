"""Unit tests for CardDavService with CardDAV mocked via httpx.MockTransport.

No real network access - `httpx.MockTransport` intercepts every request, mirroring
how test_webdav_client.py mocks WebDAV. The mock keeps a small in-memory
address book so the full create/list/get/update/delete lifecycle can run
against it, including the 412 conflict paths.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from nextcloud_organizer_mcp.carddav_client import CardDavService
from nextcloud_organizer_mcp.errors import (
    AddressBookNotFoundError,
    AuthenticationFailedError,
    ContactAlreadyExistsError,
    ContactConflictError,
    ContactNotFoundError,
    GroupCardReadOnlyError,
    InvalidContactDataError,
    InvalidPathError,
)

DAV_ROOT = "https://cloud.example.com/remote.php/dav/"
HOME = "/remote.php/dav/addressbooks/users/u/"
BOOK = "contacts"
BOOK_URL = HOME + BOOK + "/"

CARD_ANTJE = (
    "BEGIN:VCARD\r\n"
    "VERSION:3.0\r\n"
    "UID:uid-antje\r\n"
    "REV;VALUE=DATE-TIME:20261213T192806Z\r\n"
    "FN:Antje Krause\r\n"
    "N:Krause;Antje;;;\r\n"
    "EMAIL;TYPE=INTERNET,WORK:a.krause@agentur.lvm.de\r\n"
    "TEL;TYPE=WORK:+49 421 1651670\r\n"
    "ORG:LVM\r\n"
    "CATEGORIES:myContacts\r\n"
    "X-CUSTOM:wert\r\n"
    "END:VCARD\r\n"
)
CARD_GROUP = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:uid-group\r\nFN:Familie\r\n"
    "X-ADDRESSBOOKSERVER-KIND:group\r\nEND:VCARD\r\n"
)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


_HOME_XML = (
    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
    'xmlns:card="urn:ietf:params:xml:ns:carddav">'
    "<d:response><d:propstat><d:prop>"
    f"<card:addressbook-home-set><d:href>{HOME}</d:href></card:addressbook-home-set>"
    "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    "</d:multistatus>"
)

_BOOKS_XML = (
    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
    'xmlns:card="urn:ietf:params:xml:ns:carddav">'
    f"<d:response><d:href>{HOME}</d:href><d:propstat><d:prop>"
    "<d:resourcetype><d:collection/></d:resourcetype></d:prop>"
    "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    f"<d:response><d:href>{BOOK_URL}</d:href><d:propstat><d:prop>"
    "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
    "<d:displayname>Kontakte</d:displayname><d:sync-token>http://sabre.io/ns/sync/42</d:sync-token>"
    "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    f"<d:response><d:href>{HOME}z-app-generated--contactsinteraction--recent/</d:href>"
    "<d:propstat><d:prop>"
    "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
    "<d:displayname>Zuletzt kontaktiert</d:displayname>"
    "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    "</d:multistatus>"
)


def _query_xml(href: str, etag: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
        f'<d:getetag>&quot;{etag}&quot;</d:getetag>'
        f"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


def _multistatus(*responses: str) -> str:
    return (
        '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
        'xmlns:card="urn:ietf:params:xml:ns:carddav">' + "".join(responses) + "</d:multistatus>"
    )


class MockCardDav:
    """Stateful in-memory CardDAV mock: one book `contacts` with cards."""

    def __init__(self) -> None:
        self.cards: dict[str, tuple[str, str]] = {}  # href path -> (etag, vcard text)
        self.requests: list[httpx.Request] = []
        self.etag_counter = 0

    def add_card(self, href_suffix: str, vcard: str) -> str:
        self.etag_counter += 1
        etag = f"etag{self.etag_counter}"
        self.cards[BOOK_URL + href_suffix] = (etag, vcard)
        return etag

    def _next_etag(self) -> str:
        self.etag_counter += 1
        return f"etag{self.etag_counter}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method
        if method == "PROPFIND" and path.rstrip("/") == "/remote.php/dav/principals/users/u":
            return httpx.Response(207, text=_HOME_XML)
        if method == "PROPFIND" and path.rstrip("/") == HOME.rstrip("/"):
            return httpx.Response(207, text=_BOOKS_XML)
        if method == "REPORT" and path.rstrip("/") == BOOK_URL.rstrip("/"):
            body = request.content.decode("utf-8")
            assert body.count("<card:filter") == 1, f"filter must not be nested: {body}"
            responses = []
            if 'match-type="equals"' in body:
                uid = body.split("match-type=\"equals\">", 1)[1].split("</card:text-match>", 1)[0]
                for href, (_etag, text) in self.cards.items():
                    if f"UID:{uid}\r\n" in text or f"UID:{uid}\n" in text:
                        responses.append(_query_xml(href, self.cards[href][0]))
            elif "text-match" in body:
                needle = body.split("<card:text-match", 1)[1]
                needle = needle.split(">", 1)[1].split("</card:text-match>", 1)[0].lower()
                for href, (etag, text) in self.cards.items():
                    if needle in text.lower():
                        responses.append(_query_xml(href, etag))
            else:  # plain FN listing
                for href, (etag, text) in self.cards.items():
                    if "FN:" in text:
                        responses.append(_query_xml(href, etag))
            return httpx.Response(207, text=_multistatus(*responses))
        if method == "GET" and path.startswith(BOOK_URL):
            entry = self.cards.get(path + ("/" if not path.endswith("/") else ""))
            if entry is None:
                entry = self.cards.get(path)
            if entry is None:
                return httpx.Response(404, text="not found")
            etag, text = entry
            return httpx.Response(200, text=text, headers={"ETag": f'"{etag}"'})
        if method == "PUT" and path.startswith(BOOK_URL):
            if request.headers.get("If-None-Match") == "*" and path in self.cards:
                return httpx.Response(412)
            if "If-Match" in request.headers:
                current = self.cards.get(path)
                want = request.headers["If-Match"].strip('"')
                if current is None or current[0] != want:
                    return httpx.Response(412)
            etag = self._next_etag()
            self.cards[path] = (etag, request.content.decode("utf-8"))
            status = 201 if request.headers.get("If-None-Match") == "*" else 204
            return httpx.Response(status, headers={"ETag": f'"{etag}"'})
        if method == "DELETE" and path.startswith(BOOK_URL):
            current = self.cards.get(path)
            if current is None:
                return httpx.Response(404)
            want = request.headers.get("If-Match", "").strip('"')
            if current[0] != want:
                return httpx.Response(412)
            del self.cards[path]
            return httpx.Response(204)
        return httpx.Response(404, text=f"unmocked: {method} {path}")


def _service(handler: Callable[[httpx.Request], httpx.Response]) -> CardDavService:
    return CardDavService(
        dav_root=DAV_ROOT,
        username="u",
        password="p",
        transport=httpx.MockTransport(handler),
    )


@pytest.fixture()
def mock() -> MockCardDav:
    return MockCardDav()


def test_discovery_and_list_address_books(mock: MockCardDav) -> None:
    svc = _service(mock.handler)
    books = _run(svc.list_address_books())
    ids = [b["id"] for b in books]
    assert ids == ["contacts", "z-app-generated--contactsinteraction--recent"]
    contacts = books[0]
    assert contacts["displayname"] == "Kontakte"
    assert contacts["generated"] is False
    assert contacts["sync_token"] == "http://sabre.io/ns/sync/42"
    assert contacts["url"].endswith(BOOK_URL.rstrip("/"))
    assert books[1]["generated"] is True
    # discovery went through the principal, not a hardcoded path
    assert mock.requests[0].url.path.rstrip("/") == "/remote.php/dav/principals/users/u"
    assert mock.requests[1].url.path.rstrip("/") == HOME.rstrip("/")


def test_list_contacts_paginates_and_summarizes(mock: MockCardDav) -> None:
    mock.add_card("uid-antje", CARD_ANTJE)
    mock.add_card("uid-group", CARD_GROUP)
    svc = _service(mock.handler)
    result = _run(svc.list_contacts(BOOK, limit=50))
    assert result["total"] == 2
    assert result["address_book"] == "contacts"
    by_uid = {c["uid"]: c for c in result["contacts"]}
    antje = by_uid["uid-antje"]
    assert antje["fn"] == "Antje Krause"
    assert antje["emails"] == ["a.krause@agentur.lvm.de"]
    assert antje["tels"] == ["+49 421 1651670"]
    assert antje["org"] == ["LVM"]
    assert antje["etag"] and antje["href"].endswith("uid-antje")
    assert by_uid["uid-group"]["is_group"] is True
    # pagination: offset beyond the end is clamped
    result2 = _run(svc.list_contacts(BOOK, limit=1, offset=5))
    assert result2["total"] == 2 and result2["offset"] == 2 and result2["contacts"] == []
    with pytest.raises(InvalidPathError):
        _run(svc.list_contacts(BOOK, limit=0))


def test_get_contact_returns_fields_and_raw(mock: MockCardDav) -> None:
    mock.add_card("uid-antje", CARD_ANTJE)
    svc = _service(mock.handler)
    result = _run(svc.get_contact(BOOK, "uid-antje"))
    assert result["uid"] == "uid-antje"
    assert result["fn"] == "Antje Krause"
    assert result["etag"] == "etag1"
    assert result["raw_vcard"] == CARD_ANTJE
    assert result["fields"]["email"] == ["a.krause@agentur.lvm.de"]
    assert result["fields"]["n"] == [["Krause", "Antje", "", "", ""]]
    assert result["fields"]["x-custom"] == ["wert"]
    assert result["property_params"]["email"] == [{"TYPE": ["INTERNET", "WORK"]}]
    assert result["is_group"] is False
    with pytest.raises(ContactNotFoundError):
        _run(svc.get_contact(BOOK, "nobody"))


def test_search_contacts_server_side_text_match(mock: MockCardDav) -> None:
    mock.add_card("uid-antje", CARD_ANTJE)
    mock.add_card("uid-group", CARD_GROUP)
    svc = _service(mock.handler)
    result = _run(svc.search_contacts("krause"))
    assert result["count"] == 1
    assert result["matches"][0]["uid"] == "uid-antje"
    # the REPORT used a contains text-match with casemap collation
    report = [r for r in mock.requests if r.method == "REPORT"][0]
    body = report.content.decode()
    assert 'match-type="contains"' in body
    assert 'collation="i;unicode-casemap"' in body
    assert "krause" in body
    with pytest.raises(InvalidContactDataError):
        _run(svc.search_contacts("  "))


def test_create_contact_put_if_none_match(mock: MockCardDav) -> None:
    svc = _service(mock.handler)
    result = _run(
        svc.create_contact(BOOK, fields={"fn": "Neu Person", "emails": ["n@e.de"], "note": "a,b"})
    )
    assert result["address_book"] == "contacts"
    assert result["uid"]  # generated uuid4
    assert result["etag"] == "etag1"
    put = [r for r in mock.requests if r.method == "PUT"][0]
    assert put.headers["If-None-Match"] == "*"
    assert put.headers["Content-Type"].startswith("text/vcard")
    body = put.content.decode()
    assert f"UID:{result['uid']}\r\n" in body
    assert "VERSION:3.0\r\n" in body
    assert "FN:Neu Person\r\n" in body
    assert "EMAIL;TYPE=INTERNET:n@e.de\r\n" in body
    assert "NOTE:a\\,b\r\n" in body
    # same href again -> 412 -> ContactAlreadyExistsError
    with pytest.raises(ContactAlreadyExistsError):
        _run(svc.create_contact(BOOK, raw_vcard=body))


def test_create_contact_validation(mock: MockCardDav) -> None:
    svc = _service(mock.handler)
    with pytest.raises(InvalidContactDataError):
        _run(svc.create_contact(BOOK))  # neither fields nor raw_vcard
    with pytest.raises(InvalidContactDataError):
        _run(svc.create_contact(BOOK, fields={"fn": "x"}, raw_vcard="BEGIN:VCARD\r\nEND:VCARD\r\n"))
    with pytest.raises(InvalidContactDataError, match="fn"):
        _run(svc.create_contact(BOOK, fields={"note": "x"}))
    with pytest.raises(InvalidContactDataError):
        _run(svc.create_contact(BOOK, raw_vcard="not a vcard"))
    with pytest.raises(GroupCardReadOnlyError):
        _run(svc.create_contact(BOOK, raw_vcard=CARD_GROUP))


def test_update_contact_patches_only_named_fields(mock: MockCardDav) -> None:
    etag = mock.add_card("uid-antje", CARD_ANTJE)
    svc = _service(mock.handler)
    result = _run(
        svc.update_contact(BOOK, "uid-antje", {"fn": "Antje K.", "categories": ["neu"]}, etag)
    )
    assert result["changed_fields"] == ["fn", "categories"]
    assert result["etag"] == "etag2"
    put = [r for r in mock.requests if r.method == "PUT"][0]
    assert put.headers["If-Match"] == f'"{etag}"'
    body = put.content.decode()
    assert "FN:Antje K.\r\n" in body
    assert "CATEGORIES:neu\r\n" in body
    # untouched properties are preserved byte-identically
    assert "X-CUSTOM:wert\r\n" in body
    assert "EMAIL;TYPE=INTERNET,WORK:a.krause@agentur.lvm.de\r\n" in body
    assert "ORG:LVM\r\n" in body
    # REV was bumped automatically
    assert "REV;VALUE=DATE-TIME:" in body
    # the stored card still round-trips
    from nextcloud_organizer_mcp import vcard as vc

    assert vc.VCard.parse(body).serialize() == body


def test_update_contact_412_conflict(mock: MockCardDav) -> None:
    mock.add_card("uid-antje", CARD_ANTJE)
    svc = _service(mock.handler)
    with pytest.raises(ContactConflictError):
        _run(svc.update_contact(BOOK, "uid-antje", {"fn": "x"}, "stale-etag"))
    with pytest.raises(InvalidContactDataError, match="etag"):
        _run(svc.update_contact(BOOK, "uid-antje", {"fn": "x"}, ""))
    with pytest.raises(InvalidContactDataError, match="fields"):
        _run(svc.update_contact(BOOK, "uid-antje", {}, "etag1"))
    with pytest.raises(ContactNotFoundError):
        _run(svc.update_contact(BOOK, "nobody", {"fn": "x"}, "etag1"))


def test_update_and_delete_refuse_group_cards(mock: MockCardDav) -> None:
    etag = mock.add_card("uid-group", CARD_GROUP)
    svc = _service(mock.handler)
    with pytest.raises(GroupCardReadOnlyError):
        _run(svc.update_contact(BOOK, "uid-group", {"fn": "x"}, etag))
    with pytest.raises(GroupCardReadOnlyError):
        _run(svc.delete_contact(BOOK, "uid-group", etag))
    # the group card is still there
    assert _run(svc.get_contact(BOOK, "uid-group"))["is_group"] is True


def test_delete_contact_lifecycle_and_conflict(mock: MockCardDav) -> None:
    etag = mock.add_card("uid-antje", CARD_ANTJE)
    svc = _service(mock.handler)
    with pytest.raises(ContactConflictError):
        _run(svc.delete_contact(BOOK, "uid-antje", "wrong"))
    result = _run(svc.delete_contact(BOOK, "uid-antje", etag))
    assert result["deleted"] is True
    delete = [r for r in mock.requests if r.method == "DELETE"][-1]
    assert delete.headers["If-Match"] == f'"{etag}"'
    with pytest.raises(ContactNotFoundError):
        _run(svc.get_contact(BOOK, "uid-antje"))
    with pytest.raises(InvalidContactDataError, match="etag"):
        _run(svc.delete_contact(BOOK, "uid-antje", ""))


def test_book_id_validation() -> None:
    svc = _service(lambda request: httpx.Response(207, text=_multistatus()))
    with pytest.raises(InvalidPathError):
        _run(svc.list_contacts("../other-user"))
    with pytest.raises(InvalidPathError):
        _run(svc.list_contacts("a/b"))
    with pytest.raises(InvalidPathError):
        _run(svc.list_contacts(""))


def test_401_and_404_mapping() -> None:
    svc = _service(lambda request: httpx.Response(401))
    with pytest.raises(AuthenticationFailedError):
        _run(svc.list_address_books())
    svc2 = _service(lambda request: httpx.Response(404))
    with pytest.raises(AddressBookNotFoundError):
        _run(svc2.list_contacts("contacts"))


def test_addressbook_home_override_skips_discovery() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(207, text=_BOOKS_XML)

    svc = CardDavService(
        dav_root=DAV_ROOT,
        username="u",
        password="p",
        transport=httpx.MockTransport(handler),
        addressbook_home="https://cloud.example.com/remote.php/dav/addressbooks/users/u/",
    )
    books = _run(svc.list_address_books())
    assert [b["id"] for b in books] == ["contacts", "z-app-generated--contactsinteraction--recent"]
    assert [p.rstrip("/") for p in seen] == [HOME.rstrip("/")]  # no principal PROPFIND
