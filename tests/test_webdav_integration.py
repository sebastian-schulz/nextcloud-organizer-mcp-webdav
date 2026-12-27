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

import base64
import hashlib
import os

import pytest
from conftest import run_async

from nextcloud_organizer_mcp.errors import (
    FileAlreadyExistsError,
    FileConflictError,
    FileNotFoundError,
    InvalidFileContentError,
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


def test_webdav_binary_put_roundtrip_and_locking() -> None:
    """put_file_binary against live NC: byte-identical read-back, SHA-256
    precheck, If-Match locking, and textual put_file regression.

    Payload stays well under the 5 MB get_file read-back cap. Running this
    writes to INTEGRATION_TEST_WEBDAV_PATH only and needs RUN_INTEGRATION_TESTS=1
    plus explicit approval (server-setup AGENTS.md rule 8); teardown DELETEs
    the test root into the Nextcloud trashbin, recoverable.
    """

    async def scenario() -> None:
        svc = _make_service()
        try:
            try:
                await svc.create_folder(TEST_ROOT)
            except FileAlreadyExistsError:
                pass

            # deterministic 64 KiB binary payload incl. NUL and 0xff
            payload = bytes(range(256)) * 256
            digest = hashlib.sha256(payload).hexdigest()
            b64 = base64.b64encode(payload).decode("ascii")
            target = f"{TEST_ROOT}/binary.bin"

            put = await svc.put_file_binary(
                target,
                b64,
                content_type="application/octet-stream",
                expected_sha256=digest,
            )
            assert put["size"] == len(payload)
            assert put["sha256"] == digest
            assert put["etag"]

            # byte-identical read-back via get_file (base64) + hash compare
            got = await svc.get_file(target)
            assert got["encoding"] == "base64"
            read_back = base64.b64decode(got["content"])
            assert read_back == payload
            assert hashlib.sha256(read_back).hexdigest() == digest

            # If-Match with the fresh ETag succeeds
            await svc.put_file_binary(target, b64, if_match=put["etag"])

            # stale ETag -> 412, content unchanged
            with pytest.raises(FileConflictError):
                await svc.put_file_binary(target, b64, if_match="stale-etag")
            assert base64.b64decode((await svc.get_file(target))["content"]) == payload

            # SHA-256 mismatch -> rejected before any write, content unchanged
            with pytest.raises(InvalidFileContentError):
                await svc.put_file_binary(target, b64, expected_sha256="0" * 64)
            assert base64.b64decode((await svc.get_file(target))["content"]) == payload

            # invalid base64 -> rejected before any write
            with pytest.raises(InvalidFileContentError):
                await svc.put_file_binary(target, "!!!invalid!!!")

            # regression: the textual put_file still works next to the binary tool
            await svc.put_file(f"{TEST_ROOT}/text.md", "# text\n")
            assert (await svc.get_file(f"{TEST_ROOT}/text.md"))["content"] == "# text\n"
        finally:
            await _cleanup(svc)

    run_async(scenario())


def test_webdav_list_files_depth0_describes_the_entry_itself() -> None:
    """depth=0 returns the entry itself (file and folder); depth=1 on a single
    file returns [] (files have no children); depth=1 on a folder lists
    children only. Runs against live NC after the fix is deployed."""

    async def scenario() -> None:
        svc = _make_service()
        try:
            try:
                await svc.create_folder(TEST_ROOT)
            except FileAlreadyExistsError:
                pass
            await svc.put_file(f"{TEST_ROOT}/depth.md", "depth\n")

            folder = await svc.list_files(TEST_ROOT, depth=0)
            assert len(folder) == 1
            assert folder[0]["path"] == TEST_ROOT
            assert folder[0]["is_folder"] is True

            file_entry = await svc.list_files(f"{TEST_ROOT}/depth.md", depth=0)
            assert len(file_entry) == 1
            assert file_entry[0]["path"] == f"{TEST_ROOT}/depth.md"
            assert file_entry[0]["is_folder"] is False
            assert file_entry[0]["size"] == len("depth\n")
            assert file_entry[0]["etag"]

            # depth=1 on a single file: no children -> empty list
            assert await svc.list_files(f"{TEST_ROOT}/depth.md", depth=1) == []

            # depth=1 on the folder: children only, self-entry stays skipped
            children = await svc.list_files(TEST_ROOT, depth=1)
            assert "depth.md" in [e["name"] for e in children]
            assert all(e["path"] != TEST_ROOT for e in children)
        finally:
            await _cleanup(svc)

    run_async(scenario())
