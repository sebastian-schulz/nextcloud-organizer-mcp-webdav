"""Integration tests for WebDavService against a real Nextcloud instance.

Skipped by default - set RUN_INTEGRATION_TESTS=1 plus NEXTCLOUD_BASE_URL /
NEXTCLOUD_USERNAME / NEXTCLOUD_APP_PASSWORD to run these (see CONTRIBUTING.md).

Repo convention (mirrors test_notes_full_lifecycle): each scenario runs inside
ONE `asyncio.run`, with its service created inside that scenario - a shared
session-scoped httpx client would die with "Event loop is closed" because
`run_async` opens a fresh loop per call.

Safety convention (server-setup AGENTS.md rule 8): every write goes to
INTEGRATION_TEST_WEBDAV_PATH only (default "vibe-spike-test"), and each
scenario deletes that folder at the end - Nextcloud moves it to the trashbin,
so nothing is lost irrecoverably.
"""

from __future__ import annotations

import os

import pytest
from conftest import run_async

from nextcloud_organizer_mcp.errors import (
    FileAlreadyExistsError,
    FileConflictError,
    FileNotFoundError,
    InvalidPathError,
)
from nextcloud_organizer_mcp.webdav_client import WebDavService

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION_TESTS") != "1",
    reason="Set RUN_INTEGRATION_TESTS=1 (plus real credentials) to run these tests.",
)

#: Server-relative folder all WebDAV integration tests write into.
TEST_ROOT = os.environ.get("INTEGRATION_TEST_WEBDAV_PATH", "vibe-spike-test")


def _make_service() -> WebDavService:
    base_url = (
        os.environ["NEXTCLOUD_BASE_URL"].rstrip("/")
        + "/remote.php/dav/files/"
        + os.environ["NEXTCLOUD_USERNAME"]
        + "/"
    )
    return WebDavService(
        base_url=base_url,
        username=os.environ["NEXTCLOUD_USERNAME"],
        password=os.environ["NEXTCLOUD_APP_PASSWORD"],
    )


async def _cleanup(svc: WebDavService) -> None:
    """DELETE the test root (lands in the Nextcloud trashbin, recoverable).

    The module deliberately has no delete tool, so the test teardown uses the
    raw request path.
    """
    try:
        await svc._request("DELETE", TEST_ROOT)
    except Exception:
        pass  # already gone - nothing to clean up
    await svc.aclose()


def test_webdav_full_file_lifecycle() -> None:
    async def scenario() -> None:
        svc = _make_service()
        try:
            # create_folder (405 if it already exists from an aborted run)
            try:
                await svc.create_folder(TEST_ROOT)
            except FileAlreadyExistsError:
                pass

            # put_file + returned ETag
            put = await svc.put_file(f"{TEST_ROOT}/spike.md", "# Spike v1\n")
            assert put["size"] == len("# Spike v1\n")
            assert put["etag"]

            # get_file round-trips the content and the ETag
            got = await svc.get_file(f"{TEST_ROOT}/spike.md")
            assert got["content"] == "# Spike v1\n"
            assert got["etag"] == put["etag"]

            # list_files shows the file
            entries = await svc.list_files(TEST_ROOT)
            assert [e["name"] for e in entries] == ["spike.md"]
            assert entries[0]["is_folder"] is False

            # put_file with the correct If-Match succeeds
            await svc.put_file(f"{TEST_ROOT}/spike.md", "# Spike v2\n", if_match=put["etag"])
            assert (await svc.get_file(f"{TEST_ROOT}/spike.md"))["content"] == "# Spike v2\n"

            # put_file with a stale If-Match -> 412, content unchanged
            with pytest.raises(FileConflictError):
                await svc.put_file(f"{TEST_ROOT}/spike.md", "# evil\n", if_match="stale-etag")
            assert (await svc.get_file(f"{TEST_ROOT}/spike.md"))["content"] == "# Spike v2\n"

            # move_file renames; old path is gone afterwards
            await svc.move_file(f"{TEST_ROOT}/spike.md", f"{TEST_ROOT}/spike-v2.md")
            with pytest.raises(FileNotFoundError):
                await svc.get_file(f"{TEST_ROOT}/spike.md")
            entries = await svc.list_files(TEST_ROOT)
            assert [e["name"] for e in entries] == ["spike-v2.md"]
        finally:
            await _cleanup(svc)

    run_async(scenario())


def test_webdav_move_refuses_to_overwrite() -> None:
    async def scenario() -> None:
        svc = _make_service()
        try:
            try:
                await svc.create_folder(TEST_ROOT)
            except FileAlreadyExistsError:
                pass
            await svc.put_file(f"{TEST_ROOT}/a.md", "a\n")
            await svc.put_file(f"{TEST_ROOT}/b.md", "b\n")
            with pytest.raises(FileConflictError):
                await svc.move_file(f"{TEST_ROOT}/a.md", f"{TEST_ROOT}/b.md")
            # destination untouched
            assert (await svc.get_file(f"{TEST_ROOT}/b.md"))["content"] == "b\n"
        finally:
            await _cleanup(svc)

    run_async(scenario())


def test_webdav_create_folder_conflict_and_missing_file() -> None:
    async def scenario() -> None:
        svc = _make_service()
        try:
            try:
                await svc.create_folder(TEST_ROOT)
            except FileAlreadyExistsError:
                pass
            with pytest.raises(FileAlreadyExistsError):
                await svc.create_folder(TEST_ROOT)
            with pytest.raises(FileNotFoundError):
                await svc.get_file(f"{TEST_ROOT}/gibt-es-nicht.md")
            # a folder is not a file: PROPFIND probe rejects it before any GET
            with pytest.raises(InvalidPathError, match="is a folder"):
                await svc.get_file(TEST_ROOT)
        finally:
            await _cleanup(svc)

    run_async(scenario())


def test_webdav_path_validation_is_local() -> None:
    async def scenario() -> None:
        svc = _make_service()
        try:
            # no server contact: '..' must be rejected client-side
            with pytest.raises(InvalidPathError):
                await svc.list_files("../other-user")
        finally:
            await svc.aclose()

    run_async(scenario())
