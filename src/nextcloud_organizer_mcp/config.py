"""Environment-based configuration for the server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# The exact placeholder shipped (commented out) in .env.example. If this literal
# string ever ends up as the configured MCP_OAUTH_PASSWORD, someone copy-pasted
# the example without generating a real secret - reject it unconditionally
# (independent of the public/local host gate below), so it can never
# accidentally satisfy that gate simply by being non-empty. (D1)
_PLACEHOLDER_OAUTH_PASSWORD = "change-me-to-a-long-random-password"


class ConfigError(RuntimeError):
    """Raised when required environment variables are missing or invalid."""


def is_local_hostname(hostname: str | None) -> bool:
    """True if `hostname` is a loopback/local address (localhost/127.0.0.1/::1).

    `None` (e.g. from an unparseable URL) is treated as NOT local - fail safe,
    so a malformed URL can't accidentally bypass a security gate that only
    relaxes for local addresses.
    """
    return hostname in _LOCAL_HOSTS


@dataclass(frozen=True)
class Settings:
    """Runtime configuration, always read from environment variables."""

    # The effective CalDAV DAV root URL. When NEXTCLOUD_CALDAV_URL is unset or empty,
    # from_env() derives it from NEXTCLOUD_BASE_URL (notes_base_url) as
    # <base>/remote.php/dav/.
    caldav_url: str
    caldav_username: str
    caldav_password: str
    # Base URL of the Nextcloud instance (no path). Required. Used for the Notes
    # app REST API (notes_client.py) and as the base from which NEXTCLOUD_CALDAV_URL
    # is derived when unset. Reuses caldav_username/caldav_password for Basic Auth -
    # same Nextcloud account, same app password.
    notes_base_url: str
    public_base_url: str
    oauth_password: str | None
    oauth_state_dir: str
    oauth_allowed_redirect_domains: list[str] | None
    oauth_access_token_expiry_seconds: int
    host: str
    port: int
    allow_insecure_http: bool = False
    caldav_timeout_seconds: int = 30
    # Bounds how long a leaked oauth_tokens.json grants indefinite access for
    # (D5) - PersonalAuthProvider previously minted refresh tokens with
    # expires_at=None (never expire); see personal_auth.py LOCAL PATCH 4.
    oauth_refresh_token_expiry_seconds: int = 180 * 24 * 60 * 60
    default_timezone: str = "Europe/Berlin"
    # WebDAV files root (remote.php/dav/files/<user>/). When None,
    # files_dav_url derives it from notes_base_url + caldav_username; set
    # NEXTCLOUD_WEBDAV_URL only for a non-standard DAV endpoint.
    webdav_url: str | None = None
    # CardDAV addressbook home (remote.php/dav/addressbooks/users/<user>/).
    # When None, the contacts module discovers it per PROPFIND
    # addressbook-home-set on the principal; set NEXTCLOUD_CARDDAV_URL only
    # for a non-standard layout.
    carddav_url: str | None = None

    @property
    def files_dav_url(self) -> str:
        """Effective files WebDAV root URL (always with a trailing slash)."""
        if self.webdav_url:
            return self.webdav_url.rstrip("/") + "/"
        return f"{self.notes_base_url.rstrip('/')}/remote.php/dav/files/{self.caldav_username}/"

    @property
    def carddav_home_url(self) -> str | None:
        """Explicit CardDAV addressbook home override, if configured."""
        if self.carddav_url:
            return self.carddav_url.rstrip("/") + "/"
        return None

    def __post_init__(self) -> None:
        # Validated here rather than where a datetime is first parsed: an
        # unusable zone name must stop the server at startup, not surface as a
        # failing tool call hours later.
        try:
            ZoneInfo(self.default_timezone)
        except (ZoneInfoNotFoundError, ValueError, IsADirectoryError) as exc:
            raise ConfigError(
                f"MCP_DEFAULT_TIMEZONE is not a known IANA timezone name: "
                f"{self.default_timezone!r} (e.g. 'Europe/Berlin', or 'UTC')."
            ) from exc
        if self.oauth_password == _PLACEHOLDER_OAUTH_PASSWORD:
            raise ConfigError(
                "MCP_OAUTH_PASSWORD is set to the placeholder value from "
                "'.env.example' ('change-me-to-a-long-random-password') - generate a "
                "real secret instead, e.g. with: "
                'python3 -c "import secrets; print(secrets.token_urlsafe(24))". '
                "See docs/deployment.md."
            )

        # PersonalAuthProvider's /authorize has no login/consent step of its own -
        # the redirect-domain allow-list alone does not stop a scripted client from
        # registering itself and self-issuing a valid access token (it never needs
        # to actually control the redirect domain, only claim one that's on the
        # list). Once this server is reachable from anywhere but localhost - either
        # because PUBLIC_BASE_URL says so, or because it's actually bound to a
        # non-local address (MCP_HOST=0.0.0.0 with a stale localhost
        # PUBLIC_BASE_URL is a common Docker mistake, D3) - the password is the
        # only real gate, so it must be set. Enforced here (not just in from_env)
        # so it holds regardless of how Settings is constructed.
        public_base_is_local = is_local_hostname(urlparse(self.public_base_url).hostname)
        # An empty bind host isn't a value we expect in practice, but there's no
        # reason to treat it as a non-local bind - unlike PUBLIC_BASE_URL above,
        # failing safe here would just demand a password nobody asked for. The
        # dangerous cases (0.0.0.0, an explicit external interface) are still
        # non-local and still caught.
        bind_is_local = not self.host or self.host in _LOCAL_HOSTS
        if not (public_base_is_local and bind_is_local) and not self.oauth_password:
            raise ConfigError(
                "MCP_OAUTH_PASSWORD is required when PUBLIC_BASE_URL is not localhost "
                "or MCP_HOST is not a local bind address - without it, anyone who can "
                "reach this server can self-issue a valid OAuth access token. See "
                "docs/deployment.md."
            )

        # A http:// URL sends the Nextcloud app password in cleartext Basic Auth
        # on every request. Require https:// unless the URL genuinely points at a
        # local address, or the operator has explicitly opted in via
        # NEXTCLOUD_ALLOW_INSECURE_HTTP=1 (local testing only). (D8)
        #
        # NEXTCLOUD_BASE_URL is checked *first* because the CalDAV URL is derived
        # from it when NEXTCLOUD_CALDAV_URL is unset: with the checks the other
        # way round, a http:// base URL would be reported as a problem with
        # NEXTCLOUD_CALDAV_URL - a variable that is then nowhere in the
        # operator's environment.
        parsed_notes = urlparse(self.notes_base_url)
        notes_is_https = parsed_notes.scheme == "https"
        notes_is_local = is_local_hostname(parsed_notes.hostname)
        if not notes_is_https and not (notes_is_local or self.allow_insecure_http):
            raise ConfigError(
                "NEXTCLOUD_BASE_URL must use https:// - a http:// URL sends the "
                "Nextcloud app password in cleartext Basic Auth. Use an https:// URL, "
                "or set NEXTCLOUD_ALLOW_INSECURE_HTTP=1 if NEXTCLOUD_BASE_URL "
                "genuinely points at a local address (localhost/127.0.0.1/::1) for "
                "testing."
            )

        # Same cleartext-credential risk, same escape hatch
        # (NEXTCLOUD_ALLOW_INSECURE_HTTP is shared across both Nextcloud HTTP
        # clients - one "I understand this is insecure" flag). Reaching this
        # check with a non-https URL means NEXTCLOUD_CALDAV_URL was set
        # explicitly, since a derived one inherits the base URL's scheme, which
        # the check above already accepted.
        parsed_caldav = urlparse(self.caldav_url)
        caldav_is_https = parsed_caldav.scheme == "https"
        caldav_is_local = is_local_hostname(parsed_caldav.hostname)
        if not caldav_is_https and not (caldav_is_local or self.allow_insecure_http):
            raise ConfigError(
                "NEXTCLOUD_CALDAV_URL must use https:// - a http:// URL sends the "
                "Nextcloud app password in cleartext Basic Auth. Use an https:// URL, "
                "or set NEXTCLOUD_ALLOW_INSECURE_HTTP=1 if NEXTCLOUD_CALDAV_URL "
                "genuinely points at a local address (localhost/127.0.0.1/::1) for "
                "testing."
            )

    @classmethod
    def from_env(cls) -> Settings:
        """Build settings from environment variables, raising ConfigError if invalid."""

        def require(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise ConfigError(f"Missing required environment variable: {name}")
            return value

        port_raw = os.environ.get("MCP_PORT", "8000")
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ConfigError(f"MCP_PORT must be an integer, got: {port_raw!r}") from exc

        expiry_raw = os.environ.get("MCP_OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS", str(30 * 24 * 60 * 60))
        try:
            oauth_access_token_expiry_seconds = int(expiry_raw)
        except ValueError as exc:
            raise ConfigError(
                f"MCP_OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS must be an integer, got: {expiry_raw!r}"
            ) from exc

        refresh_expiry_raw = os.environ.get(
            "MCP_OAUTH_REFRESH_TOKEN_EXPIRY_SECONDS", str(180 * 24 * 60 * 60)
        )
        try:
            oauth_refresh_token_expiry_seconds = int(refresh_expiry_raw)
        except ValueError as exc:
            raise ConfigError(
                f"MCP_OAUTH_REFRESH_TOKEN_EXPIRY_SECONDS must be an integer, got: "
                f"{refresh_expiry_raw!r}"
            ) from exc

        allowed_domains_raw = os.environ.get("MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS")
        oauth_allowed_redirect_domains = (
            [domain.strip() for domain in allowed_domains_raw.split(",") if domain.strip()]
            if allowed_domains_raw is not None
            else None
        )

        allow_insecure_http = os.environ.get("NEXTCLOUD_ALLOW_INSECURE_HTTP", "").strip() == "1"

        timeout_raw = os.environ.get("NEXTCLOUD_HTTP_TIMEOUT_SECONDS", "30")
        try:
            caldav_timeout_seconds = int(timeout_raw)
        except ValueError as exc:
            raise ConfigError(
                f"NEXTCLOUD_HTTP_TIMEOUT_SECONDS must be an integer, got: {timeout_raw!r}"
            ) from exc

        default_timezone = default_timezone_from_env()

        notes_base_url = require("NEXTCLOUD_BASE_URL")
        # A base URL is an origin plus an optional install subdirectory - never
        # a query or fragment. Both are plausible leftovers from copying the URL
        # out of a browser address bar, and appending the DAV path to one
        # produces a nonsense endpoint ("...?ref=1/remote.php/dav/") that still
        # passes every scheme/host check, so the server would start and only
        # fail on the first CalDAV request. Reject it here instead.
        parsed_base = urlparse(notes_base_url)
        if parsed_base.query or parsed_base.fragment:
            raise ConfigError(
                "NEXTCLOUD_BASE_URL must not contain a query string or fragment: "
                f"{notes_base_url!r}. Use the plain instance URL, e.g. "
                "'https://cloud.example.com' (or 'https://cloud.example.com/nextcloud' "
                "for a subdirectory install)."
            )

        username = require("NEXTCLOUD_USERNAME")
        caldav_url_raw = os.environ.get("NEXTCLOUD_CALDAV_URL", "").strip()
        caldav_url = (
            caldav_url_raw if caldav_url_raw else f"{notes_base_url.rstrip('/')}/remote.php/dav/"
        )
        # Optional override; the derived default lives in files_dav_url.
        webdav_url_raw = os.environ.get("NEXTCLOUD_WEBDAV_URL", "").strip()
        # Optional override; the default is discovered via the principal.
        carddav_url_raw = os.environ.get("NEXTCLOUD_CARDDAV_URL", "").strip()

        return cls(
            caldav_url=caldav_url,
            caldav_username=username,
            caldav_password=require("NEXTCLOUD_APP_PASSWORD"),
            notes_base_url=notes_base_url,
            public_base_url=require("PUBLIC_BASE_URL"),
            oauth_password=os.environ.get("MCP_OAUTH_PASSWORD", "").strip() or None,
            oauth_state_dir=os.environ.get("MCP_OAUTH_STATE_DIR", ".oauth-state"),
            oauth_allowed_redirect_domains=oauth_allowed_redirect_domains,
            oauth_access_token_expiry_seconds=oauth_access_token_expiry_seconds,
            oauth_refresh_token_expiry_seconds=oauth_refresh_token_expiry_seconds,
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=port,
            allow_insecure_http=allow_insecure_http,
            caldav_timeout_seconds=caldav_timeout_seconds,
            default_timezone=default_timezone,
            webdav_url=webdav_url_raw or None,
            carddav_url=carddav_url_raw or None,
        )


def default_timezone_from_env() -> str:
    """`MCP_DEFAULT_TIMEZONE`, or the shipped default when it is unset/empty.

    Split out of `Settings.from_env` so the admin CLI - which has no reason to
    require a full server configuration just to print a token expiry - can
    format its timestamps in the same zone the server uses.
    """
    configured = os.environ.get("MCP_DEFAULT_TIMEZONE", "").strip()
    return configured or Settings.default_timezone
