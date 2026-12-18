"""Unit tests for WebDavService with WebDAV mocked via httpx.MockTransport.

No real network access - `httpx.MockTransport` intercepts every request, mirroring
how test_notes_client.py mocks the Notes REST API.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from nextcloud_organizer_mcp.errors import (
    AuthenticationFailedError,
    FileAlreadyExistsError,
    FileConflictError,
    FileNotFoundError,
    InvalidPathError,
    TaskMcpError,
)
from nextcloud_organizer_mcp.webdav_client import WebDavService

BASE = "https://cloud.example.com/remote.php/dav/files/u/"


def _run(coro: Any) -> Any:
    """`asyncio.run` wrapper shared by every async call below (mirrors tests/test_auth.py)."""
    return asyncio.run(coro)


def _service(handler: Callable[[httpx.Request], httpx.Response]) -> WebDavService:
    return WebDavService(
        base_url=BASE,
        username="u",
        password="p",
        transport=httpx.MockTransport(handler),
    )


_PROPFIND_XML = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:">
  <d:response>
    <d:href>/remote.php/dav/files/u/Dokumente/</d:href>
    <d:propstat><d:prop>
      <d:resourcetype><d:collection/></d:resourcetype>
      <d:getetag>"aaa"</d:getetag>
    </d:prop></d:propstat>
  </d:response>
  <d:response>
    <d:href>/remote.php/dav/files/u/Dokumente/neu/</d:href>
    <d:propstat><d:prop>
      <d:resourcetype><d:collection/></d:resourcetype>
      <d:getetag>"bbb"</d:getetag>
      <d:getlastmodified>Mon, 01 Dec 2026 10:00:00 GMT</d:getlastmodified>
    </d:prop></d:propstat>
  </d:response>
  <d:response>
    <d:href>/remote.php/dav/files/u/Dokumente/notiz.md</d:href>
    <d:propstat><d:prop>
      <d:resourcetype/>
      <d:getetag>"ccc"</d:getetag>
      <d:getcontentlength>42</d:getcontentlength>
      <d:getcontenttype>text/markdown</d:getcontenttype>
      <d:getlastmodified>Tue, 02 Dec 2026 11:00:00 GMT</d:getlastmodified>
    </d:prop></d:propstat>
  </d:response>
</d:multistatus>
"""


def test_list_files_parses_propfind() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(207, text=_PROPFIND_XML, headers={"Content-Type": "application/xml"})

    svc = _service(handler)
    entries = _run(svc.list_files("Dokumente"))
    assert seen[0].method == "PROPFIND"
    assert seen[0].headers["Depth"] == "1"
    assert seen[0].url.path == "/remote.php/dav/files/u/Dokumente"
    # The requested collection itself is skipped; folders sort before files.
    assert [e["name"] for e in entries] == ["neu", "notiz.md"]
    folder, file = entries
    assert folder["is_folder"] is True and folder["path"] == "Dokumente/neu"
    assert folder["size"] is None and folder["etag"] == "bbb"
    assert file["is_folder"] is False and file["path"] == "Dokumente/notiz.md"
    assert file["size"] == 42 and file["etag"] == "ccc"
    assert file["mime_type"] == "text/markdown"
    assert file["modified"] == "Tue, 02 Dec 2026 11:00:00 GMT"


def test_list_files_root_and_umlaut_encoding() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(207, text=_PROPFIND_XML)

    svc = _service(handler)
    _run(svc.list_files("/"))
    assert seen[0].url.raw_path == b"/remote.php/dav/files/u/"
    _run(svc.list_files(".Kollektive/Familie Dr. Schulz/IT"))
    assert seen[1].url.raw_path == (
        b"/remote.php/dav/files/u/.Kollektive/Familie%20Dr.%20Schulz/IT"
    )


def test_path_validation_rejects_dotdot() -> None:
    svc = _service(lambda request: httpx.Response(207, text=_PROPFIND_XML))
    with pytest.raises(InvalidPathError):
        _run(svc.list_files("../other-user"))
    with pytest.raises(InvalidPathError):
        _run(svc.put_file("", "x"))
    with pytest.raises(InvalidPathError):
        _run(svc.get_file("/"))


_PROPFIND_FILE_XML = (
    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
    "<d:href>/remote.php/dav/files/u/x</d:href>"
    "<d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat>"
    "</d:response></d:multistatus>"
)
_PROPFIND_FOLDER_XML = (
    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
    "<d:href>/remote.php/dav/files/u/x</d:href>"
    "<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>"
    "</d:response></d:multistatus>"
)


def _get_handler(request: httpx.Request) -> httpx.Response:
    """PROPFIND (type probe) says 'file', then the GET answers."""
    if request.method == "PROPFIND":
        return httpx.Response(207, text=_PROPFIND_FILE_XML)
    return httpx.Response(
        200,
        content=b"# Hallo\n",
        headers={
            "ETag": '"ccc"',
            "Last-Modified": "Tue, 02 Dec 2026 11:00:00 GMT",
            "Content-Type": "text/markdown",
        },
    )


def test_get_file_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method in ("PROPFIND", "GET")
        if request.method == "GET":
            assert request.url.path == "/remote.php/dav/files/u/Dokumente/notiz.md"
        return _get_handler(request)

    result = _run(_service(handler).get_file("Dokumente/notiz.md"))
    assert result["encoding"] == "utf-8"
    assert result["content"] == "# Hallo\n"
    assert result["size"] == 8
    assert result["etag"] == "ccc"
    assert result["mime_type"] == "text/markdown"


def test_get_file_binary_is_base64() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_PROPFIND_FILE_XML)
        return httpx.Response(200, content=b"\xff\xd8\xff", headers={"Content-Type": "image/jpeg"})

    result = _run(_service(handler).get_file("Photos/bild.jpg"))
    assert result["encoding"] == "base64"
    assert result["content"] == "/9j/"


def test_get_file_404() -> None:
    svc = _service(lambda request: httpx.Response(404))
    with pytest.raises(FileNotFoundError):
        _run(svc.get_file("fehlt.md"))


def test_get_file_on_folder_is_rejected() -> None:
    """A GET on a collection returns 200 + HTML listing on Nextcloud; get_file
    must reject folders via a PROPFIND probe instead of handing that out."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.method == "PROPFIND":
            assert request.headers["Depth"] == "0"
            return httpx.Response(207, text=_PROPFIND_FOLDER_XML)
        return httpx.Response(200, text="<html>listing</html>")

    svc = _service(handler)
    with pytest.raises(InvalidPathError, match="is a folder"):
        _run(svc.get_file("Dokumente"))
    assert seen == ["PROPFIND"]  # GET must never be sent


def test_put_file_sends_if_match() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "PUT"
        return httpx.Response(201, headers={"ETag": '"ddd"'})

    svc = _service(handler)
    result = _run(svc.put_file("Dokumente/notiz.md", "neu", if_match="ccc"))
    assert seen[0].headers["If-Match"] == '"ccc"'
    assert seen[0].content == b"neu"
    assert result == {"path": "Dokumente/notiz.md", "size": 3, "etag": "ddd"}


def test_put_file_412_conflict() -> None:
    svc = _service(lambda request: httpx.Response(412))
    with pytest.raises(FileConflictError):
        _run(svc.put_file("Dokumente/notiz.md", "neu", if_match="alt"))


def test_put_file_507_quota() -> None:
    svc = _service(lambda request: httpx.Response(507))
    with pytest.raises(TaskMcpError, match="quota"):
        _run(svc.put_file("Dokumente/big.bin", "x"))


def test_create_folder() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201)

    result = _run(_service(handler).create_folder("Dokumente/neu"))
    assert seen[0].method == "MKCOL"
    assert result == {"path": "Dokumente/neu"}


def test_create_folder_405_already_exists() -> None:
    svc = _service(lambda request: httpx.Response(405))
    with pytest.raises(FileAlreadyExistsError):
        _run(svc.create_folder("Dokumente"))


def test_move_file_headers_and_conflict() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, headers={"ETag": '"eee"'})

    svc = _service(handler)
    result = _run(svc.move_file("a.md", "Dokumente/b.md"))
    assert seen[0].method == "MOVE"
    assert seen[0].headers["Destination"] == BASE + "Dokumente/b.md"
    assert seen[0].headers["Overwrite"] == "F"
    assert result["source"] == "a.md" and result["destination"] == "Dokumente/b.md"
    assert result["etag"] == "eee"

    conflict = _service(lambda request: httpx.Response(412))
    with pytest.raises(FileConflictError):
        _run(conflict.move_file("a.md", "bestehend.md"))


def test_move_file_same_path_rejected() -> None:
    svc = _service(lambda request: httpx.Response(201))
    with pytest.raises(InvalidPathError):
        _run(svc.move_file("a.md", "/a.md"))


def test_401_auth_failed() -> None:
    svc = _service(lambda request: httpx.Response(401))
    with pytest.raises(AuthenticationFailedError):
        _run(svc.list_files(""))


def test_etag_gzip_suffix_is_stripped() -> None:
    """Nextcloud appends -gzip to ETags on gzip-encoded GETs; If-Match must
    compare against the bare ETag or every locked write would 412."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_PROPFIND_FILE_XML)
        if request.method == "GET":
            return httpx.Response(200, content=b"hi", headers={"ETag": '"abc-gzip"'})
        return httpx.Response(204, headers={"ETag": '"def"'})

    svc = _service(handler)
    assert _run(svc.get_file("a.md"))["etag"] == "abc"
    result = _run(svc.put_file("a.md", "x", if_match='"abc-gzip"'))
    assert [m for m in (r.method for r in seen)] == ["PROPFIND", "GET", "PUT"]
    assert seen[-1].headers["If-Match"] == '"abc"'
    assert result["etag"] == "def"
