"""Async CardDAV client for Nextcloud address books (remote.php/dav/addressbooks/...).

Same shape as webdav_client.py: native async over `httpx`, one reused client,
ETag/If-Match handling, MockTransport-injectable for tests. CalDAV's
`caldav` library does not speak CardDAV, so - like NotesService and
WebDavService - this talks to Nextcloud directly.

Scope (project decision 22.12.2026, phase 12): seven operations -
list_address_books, list_contacts, get_contact, search_contacts,
create_contact, update_contact, delete_contact. Unlike the files module,
delete_contact exists on purpose (orphan-cleanup use case) but always requires
If-Match/ETag. Group cards (KIND:group / X-ADDRESSBOOKSERVER-KIND:group) are
read-only.

Spike-verified against cloud.familieschulz.eu (22.12.2026):
- the addressbook home is discovered per PROPFIND addressbook-home-set on the
  principal (never hardcoded - the user name differs between instances);
- Nextcloud answers card:addressbook-data in PROPFIND/REPORT with 404, so full
  cards are read with plain GET on the href; listings use REPORT
  addressbook-query with getetag only;
- server-side text-match works (collation i;unicode-casemap, contains/equals),
  is-match on UID does not filter - UID lookup uses text-match equals;
- PUT with If-None-Match: * -> 201 (412 on duplicate), PUT/DELETE with
  If-Match -> 204/412, cards are stored byte-verbatim (CRLF preserved).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import httpx
from lxml import etree

from . import vcard as vc
from .errors import (
    AddressBookNotFoundError,
    AuthenticationFailedError,
    ConnectionFailedError,
    ContactAlreadyExistsError,
    ContactConflictError,
    ContactNotFoundError,
    GroupCardReadOnlyError,
    InvalidContactDataError,
    InvalidPathError,
    TaskMcpError,
)
from .webdav_client import _clean_etag, _decode_href

logger = logging.getLogger(__name__)

_DAV = "DAV:"
_CARD = "urn:ietf:params:xml:ns:carddav"

_PROPFIND_HOME_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    f'<d:propfind xmlns:d="{_DAV}" xmlns:card="{_CARD}">'
    "<d:prop><card:addressbook-home-set/></d:prop>"
    "</d:propfind>"
)

_PROPFIND_BOOKS_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    f'<d:propfind xmlns:d="{_DAV}" xmlns:card="{_CARD}">'
    "<d:prop>"
    "<d:resourcetype/><d:displayname/>"
    "<d:sync-token/>"
    "<card:addressbook-description/>"
    "</d:prop>"
    "</d:propfind>"
)

#: Default page size / cap for list_contacts and search_contacts.
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200

#: text-match searches these properties (server-side, anyof).
_SEARCH_PROPS = ("FN", "N", "NICKNAME", "EMAIL", "TEL", "ORG", "NOTE")


def _query_body(filter_xml: str) -> str:
    """`filter_xml` must be a complete <card:filter> element (see the builders)."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<card:addressbook-query xmlns:d="{_DAV}" xmlns:card="{_CARD}">'
        f"<d:prop><d:getetag/></d:prop>{filter_xml}"
        "</card:addressbook-query>"
    )


_PROP_FILTER_ANY = '<card:filter><card:prop-filter name="FN"/></card:filter>'


def _text_match_filter(query: str, match_type: str = "contains") -> str:
    q = xml_escape(query)
    match = (
        f'<card:text-match collation="i;unicode-casemap" '
        f'match-type="{match_type}">{q}</card:text-match>'
    )
    props = "".join(
        f'<card:prop-filter name="{p}">{match}</card:prop-filter>' for p in _SEARCH_PROPS
    )
    return f'<card:filter test="anyof">{props}</card:filter>'


def _uid_equals_filter(uid: str) -> str:
    u = xml_escape(uid)
    return (
        f'<card:filter><card:prop-filter name="UID">'
        f'<card:text-match collation="i;unicode-casemap" match-type="equals">{u}</card:text-match>'
        "</card:prop-filter></card:filter>"
    )


def _validate_book(book: str) -> str:
    """An address book id is a single path segment (no slashes, no '..')."""
    if not book or book.strip() != book or "/" in book or book in (".", ".."):
        raise InvalidPathError(
            f"Invalid address book id: {book!r} (use the id from list_address_books, "
            "e.g. 'contacts')."
        )
    return book


def _encode_path(path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in path.split("/") if seg)


class CardDavService:
    """Holds one reused HTTP client and exposes CardDAV operations on it.

    `dav_root` is the DAV root, e.g. https://cloud.example.com/remote.php/dav/.
    The addressbook home is discovered via PROPFIND addressbook-home-set on
    principals/users/<username>/ (cached), unless `addressbook_home` is given
    explicitly (config override NEXTCLOUD_CARDDAV_URL).
    """

    def __init__(
        self,
        dav_root: str,
        username: str,
        password: str,
        timeout: int = 30,
        transport: httpx.AsyncBaseTransport | None = None,
        addressbook_home: str | None = None,
    ) -> None:
        self._dav_root = dav_root.rstrip("/") + "/"
        self._username = username
        self._home_override = addressbook_home.rstrip("/") + "/" if addressbook_home else None
        self._home_rel: str | None = None  # relative to the DAV root, set by discovery
        # `transport` is only ever given in tests (httpx.MockTransport).
        self._client = httpx.AsyncClient(
            base_url=self._dav_root,
            auth=(username, password),
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        not_found: type[TaskMcpError] = AddressBookNotFoundError,
        **kwargs: Any,
    ) -> httpx.Response:
        try:
            response = await self._client.request(method, _encode_path(path), **kwargs)
        except httpx.TimeoutException as exc:
            raise ConnectionFailedError(
                "Could not reach Nextcloud over CardDAV (request timed out)."
            ) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailedError(
                "Could not reach Nextcloud over CardDAV (connection failed)."
            ) from exc
        self._raise_for_status(response, method, path, not_found=not_found)
        return response

    @staticmethod
    def _raise_for_status(
        response: httpx.Response,
        method: str,
        path: str,
        not_found: type[TaskMcpError] = AddressBookNotFoundError,
    ) -> None:
        if response.status_code == 401:
            raise AuthenticationFailedError(
                "Nextcloud rejected the CardDAV credentials (check username/app password)."
            )
        if response.status_code == 403:
            raise TaskMcpError(f"Nextcloud denied {method} on '{path}' (403 Forbidden).")
        if response.status_code == 404:
            raise not_found(f"No such address book or contact: '{path}' (404).")
        if response.status_code == 412:
            raise ContactConflictError(
                f"Precondition failed for {method} on '{path}' (412) - the contact changed "
                "since you read its ETag. Re-fetch the contact and retry with the new ETag."
            )
        if response.status_code == 507:
            raise TaskMcpError(
                "Nextcloud storage quota exceeded - the contact could not be saved."
            )
        if response.is_error:
            logger.warning(
                "CardDAV request failed: %s %s -> %s", method, path, response.status_code
            )
            raise TaskMcpError(
                f"The CardDAV request ({method} '{path}') failed on the Nextcloud server."
            )

    async def _home(self) -> str:
        """Addressbook home, relative to the DAV root (discovered once, cached)."""
        if self._home_rel is not None:
            return self._home_rel
        if self._home_override:
            self._home_rel = _decode_href(self._home_override, self._dav_root)
            if not self._home_rel.endswith("/"):
                self._home_rel += "/"
            return self._home_rel
        principal = f"principals/users/{self._username}/"
        response = await self._request(
            "PROPFIND",
            principal,
            content=_PROPFIND_HOME_BODY.encode("utf-8"),
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
        )
        root = etree.fromstring(response.content)
        href_el = root.find(
            f"{{{_DAV}}}response/{{{_DAV}}}propstat/{{{_DAV}}}prop"
            f"/{{{_CARD}}}addressbook-home-set/{{{_DAV}}}href"
        )
        if href_el is None or not href_el.text:
            # fall back to the conventional layout rather than failing hard
            logger.warning("addressbook-home-set not found on principal; using default layout")
            self._home_rel = f"addressbooks/users/{self._username}/"
        else:
            self._home_rel = _decode_href(href_el.text, self._dav_root)
            if not self._home_rel.endswith("/"):
                self._home_rel += "/"
        return self._home_rel

    def _book_rel(self, home_rel: str, book: str) -> str:
        return f"{home_rel}{_validate_book(book)}/"

    async def list_address_books(self) -> list[dict[str, Any]]:
        """PROPFIND depth 1 on the addressbook home; one entry per address book."""
        home = await self._home()
        response = await self._request(
            "PROPFIND",
            home,
            content=_PROPFIND_BOOKS_BODY.encode("utf-8"),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        root = etree.fromstring(response.content)
        books: list[dict[str, Any]] = []
        for resp in root.findall(f"{{{_DAV}}}response"):
            href_el = resp.find(f"{{{_DAV}}}href")
            if href_el is None or not href_el.text:
                continue
            rel = _decode_href(href_el.text, self._dav_root)
            if rel == home.rstrip("/"):
                continue  # the home collection itself
            is_book = False
            displayname: str | None = None
            description: str | None = None
            sync_token: str | None = None
            for propstat in resp.findall(f"{{{_DAV}}}propstat"):
                status = propstat.find(f"{{{_DAV}}}status")
                if status is None or "200" not in (status.text or ""):
                    continue
                prop = propstat.find(f"{{{_DAV}}}prop")
                if prop is None:
                    continue
                resourcetype = prop.find(f"{{{_DAV}}}resourcetype")
                if (
                    resourcetype is not None
                    and resourcetype.find(f"{{{_CARD}}}addressbook") is not None
                ):
                    is_book = True
                el = prop.find(f"{{{_DAV}}}displayname")
                if el is not None and el.text:
                    displayname = el.text
                el = prop.find(f"{{{_CARD}}}addressbook-description")
                if el is not None and el.text:
                    description = el.text
                el = prop.find(f"{{{_DAV}}}sync-token")
                if el is not None and el.text:
                    sync_token = el.text
            if not is_book:
                continue
            book_id = rel.rstrip("/").rsplit("/", 1)[-1]
            books.append(
                {
                    "id": book_id,
                    "displayname": displayname or book_id,
                    "description": description,
                    # Nextcloud marks system/app-generated books with a z- prefix
                    # (z-server-generated--system, z-app-generated--...).
                    "generated": book_id.startswith("z-"),
                    "sync_token": sync_token,
                    "url": self._dav_root + _encode_path(rel),
                }
            )
        books.sort(key=lambda b: (b["generated"], b["displayname"].lower()))
        return books

    async def _query(self, book_rel: str, filter_xml: str) -> list[tuple[str, str | None]]:
        """REPORT addressbook-query; returns [(href relative to DAV root, etag), ...]."""
        response = await self._request(
            "REPORT",
            book_rel,
            content=_query_body(filter_xml).encode("utf-8"),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        root = etree.fromstring(response.content)
        entries: list[tuple[str, str | None]] = []
        for resp in root.findall(f"{{{_DAV}}}response"):
            href_el = resp.find(f"{{{_DAV}}}href")
            if href_el is None or not href_el.text:
                continue
            etag: str | None = None
            for propstat in resp.findall(f"{{{_DAV}}}propstat"):
                status = propstat.find(f"{{{_DAV}}}status")
                if status is None or "200" not in (status.text or ""):
                    continue
                prop = propstat.find(f"{{{_DAV}}}prop")
                if prop is None:
                    continue
                etag_el = prop.find(f"{{{_DAV}}}getetag")
                if etag_el is not None:
                    etag = _clean_etag(etag_el.text)
            rel = _decode_href(href_el.text, self._dav_root)
            entries.append((rel, etag))
        return entries

    async def _get_card(self, href_rel: str) -> tuple[str | None, str]:
        """Plain GET on a card href (Nextcloud serves the raw vCard via GET
        only - addressbook-data in PROPFIND/REPORT answers 404)."""
        response = await self._request("GET", href_rel, not_found=ContactNotFoundError)
        return _clean_etag(response.headers.get("etag")), response.text

    async def _resolve_uid(self, book_rel: str, uid: str) -> tuple[str, str | None]:
        """href + etag of the card whose UID equals `uid` (text-match equals)."""
        entries = await self._query(book_rel, _uid_equals_filter(uid))
        if not entries:
            raise ContactNotFoundError(
                f"No contact with UID '{uid}' in this address book."
            )
        return entries[0]

    async def _books_to_search(self, address_book: str | None) -> list[str]:
        home = await self._home()
        if address_book:
            return [self._book_rel(home, address_book)]
        books = await self.list_address_books()
        # generated books (recent contacts etc.) duplicate the real ones
        return [self._book_rel(home, b["id"]) for b in books if not b["generated"]]

    @staticmethod
    def _page(total: int, limit: int | None, offset: int) -> tuple[int, int]:
        limit = _DEFAULT_LIMIT if limit is None else limit
        if limit < 1 or limit > _MAX_LIMIT:
            raise InvalidPathError(f"limit must be between 1 and {_MAX_LIMIT}.")
        if offset < 0:
            raise InvalidPathError("offset must be >= 0.")
        return limit, min(offset, total)

    async def list_contacts(
        self, address_book: str, limit: int | None = None, offset: int = 0
    ) -> dict[str, Any]:
        """All contacts of one address book (that have an FN), paginated.

        One REPORT fetches hrefs+ETags for the whole book; only the requested
        page is then read with GETs (full cards are only served via GET).
        """
        home = await self._home()
        book_rel = self._book_rel(home, address_book)
        entries = await self._query(book_rel, _PROP_FILTER_ANY)
        total = len(entries)
        limit, offset = self._page(total, limit, offset)
        contacts: list[dict[str, Any]] = []
        for href_rel, _etag in entries[offset : offset + limit]:
            etag, text = await self._get_card(href_rel)
            card = vc.VCard.parse(text)
            contacts.append({"href": href_rel, "etag": etag, **vc.summary_fields(card)})
        return {
            "address_book": address_book,
            "total": total,
            "offset": offset,
            "limit": limit,
            "contacts": contacts,
        }

    async def get_contact(self, address_book: str, uid: str) -> dict[str, Any]:
        """Full single contact: parsed fields + raw vCard + ETag."""
        home = await self._home()
        book_rel = self._book_rel(home, address_book)
        href_rel, _ = await self._resolve_uid(book_rel, uid)
        etag, text = await self._get_card(href_rel)
        card = vc.VCard.parse(text)
        result: dict[str, Any] = {
            "address_book": address_book,
            "href": href_rel,
            "etag": etag,
            "uid": card.uid,
            "fn": card.fn,
            "is_group": card.is_group(),
            "raw_vcard": text,
        }
        result.update(card.to_fields())
        return result

    async def search_contacts(
        self, query: str, address_book: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """Server-side text-match (contains, case-insensitive) over the search
        properties, across all non-generated books unless one is named."""
        if not query or not query.strip():
            raise InvalidContactDataError("search_contacts needs a non-empty query.")
        limit = _DEFAULT_LIMIT if limit is None else limit
        if limit < 1 or limit > _MAX_LIMIT:
            raise InvalidPathError(f"limit must be between 1 and {_MAX_LIMIT}.")
        matches: list[dict[str, Any]] = []
        for book_rel in await self._books_to_search(address_book):
            book_id = book_rel.rstrip("/").rsplit("/", 1)[-1]
            try:
                entries = await self._query(book_rel, _text_match_filter(query))
            except AddressBookNotFoundError:
                continue  # book vanished between listing and query - skip
            for href_rel, _etag in entries[: max(0, limit - len(matches))]:
                etag, text = await self._get_card(href_rel)
                card = vc.VCard.parse(text)
                matches.append(
                    {
                        "address_book": book_id,
                        "href": href_rel,
                        "etag": etag,
                        **vc.summary_fields(card),
                    }
                )
                if len(matches) >= limit:
                    break
            if len(matches) >= limit:
                break
        return {"query": query, "matches": matches, "count": len(matches)}

    async def create_contact(
        self,
        address_book: str,
        fields: dict[str, Any] | None = None,
        raw_vcard: str | None = None,
    ) -> dict[str, Any]:
        """PUT a new card at <book>/<uid>.vcf with If-None-Match: * (412 if the
        href already exists). Either `fields` (fn required, UID generated) or a
        full `raw_vcard` (UID/VERSION added when missing, FN required)."""
        if (fields is None) == (raw_vcard is None):
            raise InvalidContactDataError(
                "create_contact needs exactly one of 'fields' or 'raw_vcard'."
            )
        home = await self._home()
        book_rel = self._book_rel(home, address_book)
        if raw_vcard is not None:
            card = vc.VCard.parse(raw_vcard)
            if not card.uid:
                card.add("UID", vc.escape_text(str(uuid.uuid4())))
            if not card.get_all("VERSION"):
                card.add("VERSION", "3.0")
            if card.fn is None and not card.get_all("N"):
                raise InvalidContactDataError(
                    "The vCard has neither FN nor N - Nextcloud would not list it."
                )
        else:
            assert fields is not None
            card = vc.build_vcard(fields, str(uuid.uuid4()))
        if card.is_group():
            raise GroupCardReadOnlyError(
                "Refusing to create a group card (KIND:group / "
                "X-ADDRESSBOOKSERVER-KIND:group) - groups are read-only via this module."
            )
        uid = card.uid
        assert uid is not None
        href_rel = f"{book_rel}{quote(uid, safe='')}.vcf"
        body = card.serialize().encode("utf-8")
        try:
            response = await self._request(
                "PUT",
                href_rel,
                not_found=ContactNotFoundError,
                content=body,
                headers={
                    "Content-Type": "text/vcard; charset=utf-8",
                    "If-None-Match": "*",
                },
            )
        except ContactConflictError as exc:
            raise ContactAlreadyExistsError(
                f"A contact already exists at '{href_rel}' (412 on If-None-Match: *)."
            ) from exc
        return {
            "address_book": address_book,
            "uid": uid,
            "href": href_rel,
            "etag": _clean_etag(response.headers.get("etag")),
        }

    async def update_contact(
        self,
        address_book: str,
        uid: str,
        fields: dict[str, Any],
        etag: str,
    ) -> dict[str, Any]:
        """Read-modify-write with If-Match: GET the raw card, patch ONLY the
        named fields (unknown properties stay byte-identical), PUT with
        If-Match (412 on conflict). `etag` is mandatory."""
        if not etag or not etag.strip():
            raise InvalidContactDataError(
                "update_contact requires the contact's current 'etag' (from "
                "get_contact/list_contacts) for optimistic locking."
            )
        if not isinstance(fields, dict) or not fields:
            raise InvalidContactDataError("update_contact needs a non-empty 'fields' dict.")
        home = await self._home()
        book_rel = self._book_rel(home, address_book)
        href_rel, _ = await self._resolve_uid(book_rel, uid)
        _current_etag, text = await self._get_card(href_rel)
        card = vc.VCard.parse(text)
        if card.is_group():
            raise GroupCardReadOnlyError(
                "This contact is a GROUP card (KIND:group / "
                "X-ADDRESSBOOKSERVER-KIND:group) - groups are read-only via this module."
            )
        changed = vc.apply_fields(card, fields)
        if "rev" not in {k.lower() for k in fields}:
            card.set(
                "REV",
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                params_raw=";VALUE=DATE-TIME",
            )
        body = card.serialize().encode("utf-8")
        response = await self._request(
            "PUT",
            href_rel,
            not_found=ContactNotFoundError,
            content=body,
            headers={
                "Content-Type": "text/vcard; charset=utf-8",
                "If-Match": f'"{_clean_etag(etag)}"',
            },
        )
        return {
            "address_book": address_book,
            "uid": uid,
            "href": href_rel,
            "etag": _clean_etag(response.headers.get("etag")),
            "changed_fields": changed,
        }

    async def delete_contact(self, address_book: str, uid: str, etag: str) -> dict[str, Any]:
        """DELETE with If-Match (mandatory). Group cards are refused."""
        if not etag or not etag.strip():
            raise InvalidContactDataError(
                "delete_contact requires the contact's current 'etag' (from "
                "get_contact/list_contacts) for optimistic locking."
            )
        home = await self._home()
        book_rel = self._book_rel(home, address_book)
        href_rel, _ = await self._resolve_uid(book_rel, uid)
        _etag, text = await self._get_card(href_rel)
        card = vc.VCard.parse(text)
        if card.is_group():
            raise GroupCardReadOnlyError(
                "This contact is a GROUP card (KIND:group / "
                "X-ADDRESSBOOKSERVER-KIND:group) - groups are read-only via this module."
            )
        await self._request(
            "DELETE",
            href_rel,
            not_found=ContactNotFoundError,
            headers={"If-Match": f'"{_clean_etag(etag)}"'},
        )
        return {"address_book": address_book, "uid": uid, "href": href_rel, "deleted": True}
