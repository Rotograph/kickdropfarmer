# Ported from rangermix/TwitchDropsMiner (MIT), src/web/origin.py at c04eabc.
"""Dashboard public origin, independent of forwarded-header and client-IP trust."""

from __future__ import annotations

import re
from ipaddress import IPv4Address
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl
from starlette.requests import HTTPConnection


class DashboardOrigin:
    # Names of the local network: a public website cannot make a browser resolve one of these to
    # an address it picks, which DNS rebinding needs. The same goes for a name without a dot.
    LOCAL_SUFFIXES = (".localhost", ".local", ".home.arpa", ".internal")

    def __init__(self, public_base_url: str = "", allowed_hosts: str = ""):
        self.public_origin = self._parse(public_base_url) if public_base_url else None
        public = urlsplit(self.public_origin or "")
        self._public_scheme = public.scheme
        self._public_host_port = self._host_port(public.netloc, public.scheme)
        self.allowed_hosts = self._parse_hosts(allowed_hosts)

    @staticmethod
    def _parse_hosts(value: str) -> frozenset[str]:
        hosts = {item.strip().lower().removesuffix(".") for item in value.split(",")} - {""}
        if not all(re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host) for host in hosts):
            raise ValueError(
                "ALLOWED_HOSTS must be comma-separated host names without schemes or ports"
            )
        return frozenset(hosts)

    @staticmethod
    def _parse(value: str) -> str:
        try:
            # Reject characters URL parsers may silently discard or reinterpret.
            if any(char.isspace() or ord(char) < 32 or char in "\\%?#" for char in value):
                raise ValueError
            parts = urlsplit(value)
            # Use browser-compatible serialization, including mapped IPv6 and IDNA.
            url = AnyHttpUrl(value)
            if (
                parts.scheme not in ("http", "https")
                or not parts.netloc
                or parts.path not in ("", "/")
                or parts.username is not None
                or parts.password is not None
                or not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[^:\[\]]+)(?::[0-9]+)?", parts.netloc)
                or not url.host
                or parts.netloc.endswith(":")
                or url.port is None
                or not 1 <= url.port <= 65535
                or (":" not in url.host and not re.fullmatch(r"[a-z0-9_.-]+", url.host))
            ):
                raise ValueError
            host = parts.hostname or ""
            if ":" not in host and re.fullmatch(
                r"[0-9]+|0x[0-9a-f]*", host.removesuffix(".").rsplit(".", 1)[-1]
            ):
                # Require dotted decimal instead of legacy short/octal/hex IPv4 forms.
                IPv4Address(host.removesuffix("."))
            return str(url).removesuffix("/")
        except (ValueError, UnicodeError):
            # The supplied URL could contain accidentally pasted credentials.
            raise ValueError(
                "PUBLIC_BASE_URL must be one absolute http(s) root URL without "
                "credentials, a path, query, or fragment"
            ) from None

    def _is_public(self, connection: HTTPConnection) -> bool:
        """The Host is the configured public host and port."""
        host = connection.headers.get("host", "")
        return (
            self._public_host_port is not None
            and self._host_port(host, self._public_scheme) == self._public_host_port
        )

    def _by_public_origin(self, connection: HTTPConnection) -> bool:
        # A proxy may keep the IP Host; then only its Origin names the public address.
        return self._is_public(connection) or (
            self.public_origin is not None
            and connection.headers.get("origin") == self.public_origin
        )

    def expected(self, connection: HTTPConnection) -> str:
        if self.public_origin is not None and self._by_public_origin(connection):
            return self.public_origin
        scheme = "https" if connection.scope["scheme"] in ("https", "wss") else "http"
        return f"{scheme}://{connection.headers.get('host', '')}"

    @staticmethod
    def _host_port(host: str, scheme: str) -> tuple[str, int] | None:
        """(hostname, port) of a Host value; a missing port is the scheme default."""
        match = re.fullmatch(r"([A-Za-z0-9_.-]+|\[[0-9a-fA-F:.]+\])(?::([1-9][0-9]{0,4}))?", host)
        if match is None:
            return None
        name = match[1].lower().removesuffix(".")  # one trailing dot (FQDN form), hostname only
        return name, int(match[2] or (443 if scheme == "https" else 80))

    def host_allowed(self, connection: HTTPConnection) -> bool:
        # Under DNS rebinding the Host header is attacker-chosen; only IP literals, names of the
        # local network and the configured hosts cannot be rebound to a foreign address.
        host = connection.headers.get("host", "").lower()
        if self._is_public(connection) or re.fullmatch(
            r"(?:[0-9.]+|\[[0-9a-f:.]+\])(?::[0-9]+)?", host
        ):
            return True
        match = re.fullmatch(r"([a-z0-9_-]+(?:\.[a-z0-9_-]+)*)\.?(?::[0-9]+)?", host)
        if match is None:
            return False
        name = match[1]
        return "." not in name or name.endswith(self.LOCAL_SUFFIXES) or name in self.allowed_hosts

    def secure_cookie(self, connection: HTTPConnection) -> bool:
        if self.public_origin is not None and self._by_public_origin(connection):
            return self.public_origin.startswith("https://")
        return connection.scope["scheme"] in ("https", "wss")
