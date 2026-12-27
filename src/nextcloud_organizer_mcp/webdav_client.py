"""Async WebDAV client for Nextcloud Files (remote.php/dav/files/<user>/).

Deliberately separate from caldav_client.py: WebDAV PROPFIND/GET/PUT/MKCOL/MOVE
on the files tree has nothing to do with the `caldav` library's VTODO/VEVENT
parsing or its blocking-call/worker-thread handling. Like notes_client.py,
`WebDavService` talks to Nextcloud directly over `httpx`, natively async.

Scope (project decision 17.12.2026, extended 27.12.2026): six operations -
list, get, put (UTF-8 text), put_binary (base64), mkdir, move. Deliberately
**no delete** (deletion convention: trashbin via the web UI or a full WebDAV
client), and the put tools support optional If-Match/ETag optimistic locking
(412 on conflict).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx
from lxml import etree

from .errors import (
    AuthenticationFailedError,
    ConnectionFailedError,
    FileAlreadyExistsError,
    FileConflictError,
    FileNotFoundError,
    InvalidFileContentError,
    InvalidPathError,
    TaskMcpError,
)

logger = logging.getLogger(__name__)

_DAV = "DAV:"
_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop>"
    "<d:getetag/><d:getcontentlength/><d:getlastmodified/>"
    "<d:getcontenttype/><d:resourcetype/>"
    "</d:prop>"
    "</d:propfind>"
)

_PROPFIND_TYPE_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop><d:resourcetype/></d:prop>"
    "</d:propfind>"
)

#: Cap on a single get_file response body; larger files must be fetched in
#: chunks by a future tool - returning hundreds of MB through an MCP tool
#: result would blow up client context windows.
_MAX_GET_BYTES = 5 * 1024 * 1024

#: Cap on a single put_file_binary upload, in DECODED bytes. Matches the mail
#: module's get_attachment limit (10 MB) so every attachment that can be read
#: can also be stored; get_file's read-back cap stays 5 MB, so round-trip
#: checks must use smaller files. The decoded size is estimated from the
#: base64 length first, so an oversized payload is rejected before decoding.
_MAX_PUT_BINARY_BYTES = 10 * 1024 * 1024


def _clean_etag(raw: str | None) -> str | None:
    """Normalize an ETag for comparisons and If-Match headers.

    Nextcloud appends "-gzip" to ETags served with gzip content encoding
    (observed on GET responses), while PROPFIND/PUT report the bare ETag.
    Sending the suffixed form back in If-Match would 412 against the bare one,
    so strip quotes and the suffix everywhere we read or write an ETag.
    """
    if not raw:
        return None
    etag = raw.strip().strip('"')
    if etag.endswith("-gzip"):
        etag = etag[: -len("-gzip")]
    return etag or None


def _estimated_decoded_size(content_base64: str) -> int:
    """Decoded-size estimate from the base64 length, used as a cheap early
    reject before decoding. Exact for well-formed input (length a multiple
    of 4, '=' padding only at the end); malformed input is caught by the
    strict decode afterwards anyway."""
    padding = len(content_base64) - len(content_base64.rstrip("="))
    return max(0, (len(content_base64) * 3) // 4 - padding)


def _decode_base64_strict(content_base64: str) -> bytes:
    """Decode base64 strictly - anything outside the alphabet or with bad
    padding is rejected. Raises InvalidFileContentError (not binascii.Error)
    so tool callers never see library internals."""
    try:
        return base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidFileContentError(
            "content_base64 is not valid base64 (strict alphabet, correct padding) - "
            "nothing was written."
        ) from exc


def _validate_path(path: str) -> str:
    """Normalize a server-relative path and reject anything escaping the tree.

    Returns the path without leading/trailing slashes ("" for the root).
    """
    if "\x00" in path:
        raise InvalidPathError("Path must not contain NUL bytes.")
    segments = [seg for seg in path.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in segments):
        raise InvalidPathError("Path must not contain '..' segments.")
    return "/".join(segments)


def _encode_path(path: str) -> str:
    """URL-encode each path segment (UTF-8, slashes kept as separators)."""
    return "/".join(quote(seg, safe="") for seg in path.split("/") if seg)


def _decode_href(href: str, base: str) -> str:
    """Turn a PROPFIND d:href into a server-relative path.

    hrefs come back percent-encoded and absolute (full URL) or root-relative;
    both are normalized against the files base URL.
    """
    parsed = urlparse(href)
    raw = parsed.path if parsed.scheme else href
    base_path = urlparse(base).path.rstrip("/")
    if raw.startswith(base_path + "/"):
        raw = raw[len(base_path) + 1 :]
    elif raw == base_path:
        raw = ""
    return unquote(raw).strip("/")


def _parse_propfind(
    xml_text: str, base: str, requested: str, include_self: bool = False
) -> list[dict[str, Any]]:
    """Parse a PROPFIND multistatus body into a list of entry dicts.

    Every response becomes one entry with keys: path, name, is_folder, size,
    modified, etag, mime_type. The response describing the requested resource
    itself is skipped unless include_self is set - depth=1 semantics list only
    the children, depth=0 semantics describe the entry itself.
    """
    root = etree.fromstring(xml_text.encode("utf-8"))
    entries: list[dict[str, Any]] = []
    for resp in root.findall(f"{{{_DAV}}}response"):
        href_el = resp.find(f"{{{_DAV}}}href")
        if href_el is None or not href_el.text:
            continue
        rel = _decode_href(href_el.text, base)
        if rel == requested and not include_self:
            continue  # the requested resource itself, not a child
        prop = resp.find(f"{{{_DAV}}}propstat/{{{_DAV}}}prop")
        if prop is None:
            continue
        resourcetype = prop.find(f"{{{_DAV}}}resourcetype")
        is_folder = (
            resourcetype is not None
            and resourcetype.find(f"{{{_DAV}}}collection") is not None
        )
        etag_el = prop.find(f"{{{_DAV}}}getetag")
        size_el = prop.find(f"{{{_DAV}}}getcontentlength")
        modified_el = prop.find(f"{{{_DAV}}}getlastmodified")
        mime_el = prop.find(f"{{{_DAV}}}getcontenttype")
        etag = _clean_etag(etag_el.text) if etag_el is not None else None
        try:
            size = int(size_el.text) if size_el is not None and size_el.text else 0
        except ValueError:
            size = 0
        entries.append(
            {
                "path": rel,
                "name": rel.rsplit("/", 1)[-1] if rel else "",
                "is_folder": is_folder,
                "size": None if is_folder else size,
                "modified": modified_el.text if modified_el is not None else None,
                "etag": etag,
                "mime_type": mime_el.text if mime_el is not None else None,
            }
        )
    entries.sort(key=lambda e: (not e["is_folder"], e["name"].lower()))
    return entries


def _raise_for_status(response: httpx.Response, method: str, path: str) -> None:
    """Translate a non-2xx WebDAV response into the matching TaskMcpError."""
    if response.status_code == 401:
        raise AuthenticationFailedError(
            "Nextcloud rejected the WebDAV credentials (check username/app password)."
        )
    if response.status_code == 403:
        raise TaskMcpError(f"Nextcloud denied {method} on '{path}' (403 Forbidden).")
    if response.status_code == 404:
        raise FileNotFoundError(f"No such file or folder: '{path}'.")
    if response.status_code == 405:
        # MKCOL on an existing collection answers 405
        raise FileAlreadyExistsError(f"A folder already exists at '{path}'.")
    if response.status_code == 409:
        raise FileNotFoundError(f"Parent folder of '{path}' does not exist (409 Conflict).")
    if response.status_code == 412:
        raise FileConflictError(
            f"Precondition failed for {method} on '{path}' (412) - the file changed "
            "since you read its ETag, or the move destination already exists."
        )
    if response.status_code == 507:
        raise TaskMcpError("Nextcloud storage quota exceeded - the file could not be saved.")
    if response.is_error:
        logger.warning("WebDAV request failed: %s %s -> %s", method, path, response.status_code)
        raise TaskMcpError(
            f"The WebDAV request ({method} '{path}') failed on the Nextcloud server."
        )


class WebDavService:
    """Holds one reused HTTP client and exposes WebDAV file operations on it."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: int = 30,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # base_url is the user's files root, e.g.
        # https://cloud.example.com/remote.php/dav/files/alice/
        self._base = base_url.rstrip("/") + "/"
        # `transport` is only ever given in tests (httpx.MockTransport), to
        # exercise this class with no real network access - production
        # callers rely on httpx's own default transport.
        self._client = httpx.AsyncClient(
            base_url=self._base,
            auth=(username, password),
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client and its connection pool (tests)."""
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, _encode_path(path), **kwargs)
        except httpx.TimeoutException as exc:
            raise ConnectionFailedError(
                "Could not reach Nextcloud over WebDAV (request timed out)."
            ) from exc
        except httpx.TransportError as exc:
            raise ConnectionFailedError(
                "Could not reach Nextcloud over WebDAV (connection failed)."
            ) from exc
        _raise_for_status(response, method, path)
        return response

    async def list_files(self, path: str = "", depth: int = 1) -> list[dict[str, Any]]:
        """PROPFIND a folder's children (depth 1) or the entry itself (depth 0).

        depth=1 lists the direct children; the requested folder itself is not
        included, and on a single file the result is empty (files have no
        children). depth=0 returns a one-element list describing the requested
        file or folder itself.
        """
        rel = _validate_path(path)
        if depth not in (0, 1):
            raise InvalidPathError("depth must be 0 (the entry itself) or 1 (its children).")
        response = await self._request(
            "PROPFIND",
            rel,
            content=_PROPFIND_BODY.encode("utf-8"),
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
        )
        return _parse_propfind(response.text, self._base, rel, include_self=(depth == 0))

    async def _is_folder(self, rel: str) -> bool:
        """PROPFIND Depth 0 and check resourcetype - a GET on a collection
        returns 200 with an HTML listing, which get_file must not hand out
        as file content."""
        response = await self._request(
            "PROPFIND",
            rel,
            content=_PROPFIND_TYPE_BODY.encode("utf-8"),
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
        )
        root = etree.fromstring(response.content)
        resourcetype = root.find(
            f"{{{_DAV}}}response/{{{_DAV}}}propstat/{{{_DAV}}}prop/{{{_DAV}}}resourcetype"
        )
        return resourcetype is not None and resourcetype.find(f"{{{_DAV}}}collection") is not None

    async def get_file(self, path: str) -> dict[str, Any]:
        """GET a file; text content is returned as UTF-8, binary as base64."""
        rel = _validate_path(path)
        if not rel:
            raise InvalidPathError("get_file needs a file path, not the root folder.")
        if await self._is_folder(rel):
            raise InvalidPathError(
                f"'{rel}' is a folder - use list_files on it, or get_file on a file inside it."
            )
        response = await self._request("GET", rel)
        raw = response.content
        if len(raw) > _MAX_GET_BYTES:
            raise TaskMcpError(
                f"File '{rel}' is {len(raw)} bytes, over the {_MAX_GET_BYTES}-byte limit "
                "for get_file - fetch it via a WebDAV client instead."
            )
        result: dict[str, Any] = {
            "path": rel,
            "size": len(raw),
            "etag": _clean_etag(response.headers.get("etag")),
            "modified": response.headers.get("last-modified"),
            "mime_type": response.headers.get("content-type"),
        }
        try:
            result["encoding"] = "utf-8"
            result["content"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            result["encoding"] = "base64"
            result["content"] = base64.b64encode(raw).decode("ascii")
        return result

    async def put_file(
        self, path: str, content: str, if_match: str | None = None
    ) -> dict[str, Any]:
        """PUT (create or overwrite) a text file.

        Pass if_match=<etag from a previous list_files/get_file> for optimistic
        locking: if the file changed in between, Nextcloud answers 412 and
        nothing is written.
        """
        rel = _validate_path(path)
        if not rel:
            raise InvalidPathError("put_file needs a file path, not the root folder.")
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if if_match:
            headers["If-Match"] = f'"{_clean_etag(if_match)}"'
        body = content.encode("utf-8")
        response = await self._request("PUT", rel, content=body, headers=headers)
        return {
            "path": rel,
            "size": len(body),
            "etag": _clean_etag(response.headers.get("etag")),
        }

    async def put_file_binary(
        self,
        path: str,
        content_base64: str,
        content_type: str = "application/octet-stream",
        if_match: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """PUT (create or overwrite) a binary file; content travels as base64.

        Every validation (strict base64, size limit, optional SHA-256) runs
        BEFORE the PUT, so a rejected call never touches the server. Pass
        if_match=<etag from a previous list_files/get_file> for optimistic
        locking (412 on conflict, nothing written) and expected_sha256 to
        verify the decoded bytes against the source's hash before writing.
        """
        rel = _validate_path(path)
        if not rel:
            raise InvalidPathError("put_file_binary needs a file path, not the root folder.")
        if not content_type or any(c in content_type for c in "\r\n"):
            raise InvalidFileContentError(
                "content_type must be a single-line MIME type - nothing was written."
            )
        if _estimated_decoded_size(content_base64) > _MAX_PUT_BINARY_BYTES:
            raise InvalidFileContentError(
                f"Content is over the {_MAX_PUT_BINARY_BYTES}-byte limit for "
                "put_file_binary - nothing was written."
            )
        body = _decode_base64_strict(content_base64)
        if len(body) > _MAX_PUT_BINARY_BYTES:
            raise InvalidFileContentError(
                f"Decoded content is {len(body)} bytes, over the "
                f"{_MAX_PUT_BINARY_BYTES}-byte limit for put_file_binary - nothing was written."
            )
        digest = hashlib.sha256(body).hexdigest()
        expected = (expected_sha256 or "").strip().lower() or None
        if expected is not None and digest != expected:
            raise InvalidFileContentError(
                f"SHA-256 mismatch: expected {expected}, decoded content hashes to "
                f"{digest} - nothing was written. Re-fetch the source and retry."
            )
        headers = {"Content-Type": content_type}
        if if_match:
            headers["If-Match"] = f'"{_clean_etag(if_match)}"'
        response = await self._request("PUT", rel, content=body, headers=headers)
        return {
            "path": rel,
            "size": len(body),
            "etag": _clean_etag(response.headers.get("etag")),
            "sha256": digest,
            "mime_type": content_type,
        }

    async def create_folder(self, path: str) -> dict[str, str]:
        """MKCOL a folder; 405 (already exists) raises FileAlreadyExistsError."""
        rel = _validate_path(path)
        if not rel:
            raise InvalidPathError("create_folder needs a folder path, not the root.")
        await self._request("MKCOL", rel)
        return {"path": rel}

    async def move_file(self, source: str, destination: str) -> dict[str, Any]:
        """MOVE (rename/move) a file or folder; refuses to overwrite (Overwrite: F)."""
        src = _validate_path(source)
        dst = _validate_path(destination)
        if not src or not dst:
            raise InvalidPathError("move_file needs both a source and a destination path.")
        if src == dst:
            raise InvalidPathError("Source and destination are identical.")
        destination_url = self._base + _encode_path(dst)
        response = await self._request(
            "MOVE", src, headers={"Destination": destination_url, "Overwrite": "F"}
        )
        return {
            "source": src,
            "destination": dst,
            "etag": _clean_etag(response.headers.get("etag")),
        }
