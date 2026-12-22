"""Integration tests for CardDavService against a real Nextcloud instance.

Skipped by default - set RUN_INTEGRATION_TESTS=1 plus NEXTCLOUD_BASE_URL /
NEXTCLOUD_USERNAME / NEXTCLOUD_APP_PASSWORD to run these (see CONTRIBUTING.md).

Safety convention (server-setup AGENTS.md rule 8, OK from Sebastian
22.12.2026): WRITE tests only ever touch the test address book
INTEGRATION_TEST_ADDRESSBOOK (default "cli-test"); the real books
("contacts", the z-*-generated ones) are only read. Every card created here
is deleted again at the end of its scenario.

Repo convention: each scenario runs inside ONE `asyncio.run` with its own
service instance (a shared httpx client would die with "Event loop is closed").
"""

from __future__ import annotations

import os

import pytest
from conftest import run_async

from nextcloud_organizer_mcp.carddav_client import CardDavService
from nextcloud_organizer_mcp.errors import (
    ContactConflictError,
    ContactNotFoundError,
    GroupCardReadOnlyError,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION_TESTS") != "1",
    reason="Set RUN_INTEGRATION_TESTS=1 (plus real credentials) to run these tests.",
)

#: Address book all CardDAV write tests use.
TEST_BOOK = os.environ.get("INTEGRATION_TEST_ADDRESSBOOK", "cli-test")

DAV_ROOT = (
    os.environ["NEXTCLOUD_BASE_URL"].rstrip("/") + "/remote.php/dav/"
    if os.environ.get("RUN_INTEGRATION_TESTS") == "1"
    else ""
)


def _make_service() -> CardDavService:
    return CardDavService(
        dav_root=DAV_ROOT,
        username=os.environ["NEXTCLOUD_USERNAME"],
        password=os.environ["NEXTCLOUD_APP_PASSWORD"],
    )


async def _ensure_test_book(svc: CardDavService) -> None:
    """Create the test address book via extended MKCOL if it is missing
    (plain MKCOL answers 403 on Nextcloud)."""
    home = await svc._home()
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<d:mkcol xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
        "<d:set><d:prop>"
        "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
        f"<d:displayname>{TEST_BOOK}</d:displayname>"
        "</d:prop></d:set></d:mkcol>"
    )
    try:
        await svc._request(
            "MKCOL",
            f"{home}{TEST_BOOK}/",
            content=body.encode(),
            headers={"Content-Type": "application/xml; charset=utf-8"},
        )
    except Exception:
        pass  # 405/403 - book already exists


def test_carddav_read_only_against_real_books() -> None:
    """Read-only sanity against the production books (no writes here)."""

    async def scenario() -> None:
        svc = _make_service()
        try:
            books = await svc.list_address_books()
            ids = [b["id"] for b in books]
            assert "contacts" in ids
            main = next(b for b in books if b["id"] == "contacts")
            assert main["displayname"]
            assert main["generated"] is False
            # the main book exposes a sync-token (Nextcloud has no getctag);
            # generated books may lack one - handled fault-tolerantly (None)
            assert main["sync_token"]
            assert all(b["sync_token"] is None or isinstance(b["sync_token"], str) for b in books)

            listing = await svc.list_contacts("contacts", limit=10)
            assert listing["total"] >= 50  # baseline 22.12.2026: 96 contacts
            assert len(listing["contacts"]) == 10
            first = listing["contacts"][0]
            assert first["uid"] and first["fn"] and first["etag"] and first["href"]

            full = await svc.get_contact("contacts", first["uid"])
            assert full["uid"] == first["uid"]
            assert "BEGIN:VCARD" in full["raw_vcard"]
            assert full["fields"]["fn"] == [first["fn"]]
            assert full["etag"] == first["etag"]

            hits = await svc.search_contacts("Schulz")
            assert hits["count"] >= 1
            assert hits["matches"]
            # search restricted to one book
            hits2 = await svc.search_contacts("Schulz", address_book="contacts", limit=5)
            assert hits2["count"] >= 1
            assert all(m["address_book"] == "contacts" for m in hits2["matches"])

            with pytest.raises(ContactNotFoundError):
                await svc.get_contact("contacts", "no-such-uid-000000")
        finally:
            await svc.aclose()

    run_async(scenario())


def test_carddav_write_lifecycle_in_test_book() -> None:
    async def scenario() -> None:
        svc = _make_service()
        created_uid: str | None = None
        try:
            await _ensure_test_book(svc)

            # create via fields
            created = await svc.create_contact(
                TEST_BOOK,
                fields={
                    "fn": "CLI Integration Test",
                    "n": ["Test", "Integration", "", "", ""],
                    "emails": [{"value": "cli-test@example.com", "type": ["work"]}],
                    "tels": ["+49 123 456"],
                    "note": "Komma, Semikolon; und\nZeile2",
                    "categories": ["CLI", "Test"],
                },
            )
            created_uid = created["uid"]
            assert created["etag"] and created["href"].endswith(f"{created_uid}.vcf")

            # duplicate create -> 412 -> ContactAlreadyExistsError
            dup_card = (
                f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{created_uid}\r\n"
                "FN:Dup\r\nEND:VCARD\r\n"
            )
            with pytest.raises(Exception, match="already exists"):
                await svc.create_contact(TEST_BOOK, raw_vcard=dup_card)

            # get round-trips the fields
            got = await svc.get_contact(TEST_BOOK, created_uid)
            assert got["fn"] == "CLI Integration Test"
            assert got["fields"]["email"] == ["cli-test@example.com"]
            assert got["fields"]["note"] == ["Komma, Semikolon; und\nZeile2"]
            assert got["fields"]["categories"] == [["CLI", "Test"]]
            assert got["property_params"]["email"] == [{"TYPE": ["work"]}]
            etag = got["etag"]

            # update with stale etag -> 412, card unchanged
            with pytest.raises(ContactConflictError):
                await svc.update_contact(
                    TEST_BOOK, created_uid, {"fn": "Hacked"}, "stale-etag"
                )
            assert (await svc.get_contact(TEST_BOOK, created_uid))["fn"] == "CLI Integration Test"

            # update with correct etag -> only named fields change
            updated = await svc.update_contact(
                TEST_BOOK, created_uid, {"fn": "CLI Integration Test v2", "org": "Acme"}, etag
            )
            assert updated["etag"] != etag
            got2 = await svc.get_contact(TEST_BOOK, created_uid)
            assert got2["fn"] == "CLI Integration Test v2"
            assert got2["fields"]["org"] == [["Acme"]]
            # untouched fields survive
            assert got2["fields"]["note"] == ["Komma, Semikolon; und\nZeile2"]
            assert got2["fields"]["tel"] == ["+49 123 456"]
            etag2 = got2["etag"]

            # delete with stale etag -> 412; with fresh etag -> gone
            with pytest.raises(ContactConflictError):
                await svc.delete_contact(TEST_BOOK, created_uid, etag)
            deleted = await svc.delete_contact(TEST_BOOK, created_uid, etag2)
            assert deleted["deleted"] is True
            with pytest.raises(ContactNotFoundError):
                await svc.get_contact(TEST_BOOK, created_uid)
        finally:
            if created_uid is not None:
                try:
                    current = await svc.get_contact(TEST_BOOK, created_uid)
                    await svc.delete_contact(TEST_BOOK, created_uid, current["etag"])
                except Exception:
                    pass
            await svc.aclose()

    run_async(scenario())


def test_carddav_group_cards_are_read_only() -> None:
    async def scenario() -> None:
        svc = _make_service()
        uid = "cli-test-group-0001"
        try:
            await _ensure_test_book(svc)
            # raw PUT, because create_contact refuses group cards by design
            home = await svc._home()
            await svc._request(
                "PUT",
                f"{home}{TEST_BOOK}/{uid}.vcf",
                content=(
                    "BEGIN:VCARD\r\nVERSION:3.0\r\n"
                    f"UID:{uid}\r\nFN:CLI Testgruppe\r\n"
                    "X-ADDRESSBOOKSERVER-KIND:group\r\n"
                    "END:VCARD\r\n"
                ).encode(),
                headers={"Content-Type": "text/vcard; charset=utf-8", "If-None-Match": "*"},
                not_found=ContactNotFoundError,
            )
            # creating a group card is refused up front
            with pytest.raises(GroupCardReadOnlyError):
                await svc.create_contact(
                    TEST_BOOK,
                    raw_vcard=(
                        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:cli-test-group-0002\r\n"
                        "FN:G2\r\nKIND:group\r\nEND:VCARD\r\n"
                    ),
                )
            got = await svc.get_contact(TEST_BOOK, uid)
            assert got["is_group"] is True
            with pytest.raises(GroupCardReadOnlyError):
                await svc.update_contact(TEST_BOOK, uid, {"fn": "x"}, got["etag"])
            with pytest.raises(GroupCardReadOnlyError):
                await svc.delete_contact(TEST_BOOK, uid, got["etag"])
        finally:
            # cleanup via raw DELETE (the module itself refuses group writes)
            try:
                home = await svc._home()
                from nextcloud_organizer_mcp.carddav_client import _uid_equals_filter

                entries = await svc._query(f"{home}{TEST_BOOK}/", _uid_equals_filter(uid))
                for href, _e in entries:
                    await svc._request("DELETE", href)
            except Exception:
                pass
            await svc.aclose()

    run_async(scenario())
