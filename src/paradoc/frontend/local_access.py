"""Which requests the preview servers on the user's computer answer.

Any web page can send requests to a server on localhost, so listening there keeps other computers out
but not the pages open in the browser. Two headers, which a page cannot set, tell them apart:

- `Origin`: the page that asks. Programs send none, except `websocket-client`, which sends the server's own.
- `Host`: the name the browser looked up. A web page can point its own name at 127.0.0.1 ("DNS
  rebinding") and is then of the same origin as the server, but the name in `Host` stays its own.
"""

from __future__ import annotations

import http.server
import ipaddress
from typing import Optional
from urllib.parse import urlsplit

# What browsers send for a page opened from disk. "null" is also what a sandboxed frame of any web page
# sends, so whoever sends it gets no more than showing a document takes.
FROM_DISK = ("null", "file://")


def is_this_computer(host: Optional[str]) -> bool:
    """Whether a host name or address (without port) only ever means the computer it is used on."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_name(url: str) -> Optional[str]:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def is_local_page(origin: str) -> bool:
    """Whether the page was served by this computer, on any port."""
    return origin.lower().startswith("http://") and is_this_computer(_host_name(origin))


def origin_allowed(origin: Optional[str]) -> bool:
    return origin is None or origin in FROM_DISK or is_local_page(origin)


def own_page(origin: Optional[str], host_header: Optional[str], listens_on: str) -> bool:
    """Whether the request comes from a page of the server's own, or from a program: never from a page on disk.

    A server that was started on another address knows its page by the name it was sent to."""
    if origin is None or is_local_page(origin):
        return True
    name = _host_name(origin)
    return not is_this_computer(listens_on) and name is not None and name == _host_name(f"//{host_header}")


def host_allowed(host_header: Optional[str], listens_on: str) -> bool:
    """Whether the request was sent to a name of this computer.

    A server that was started on another address has names that are not known here: it takes any."""
    if host_header is None or not is_this_computer(listens_on):
        return True
    return is_this_computer(_host_name(f"//{host_header}"))


class LocalRequestHandler(http.server.SimpleHTTPRequestHandler):
    """Serves files, but not to a web page that points its own name at this computer."""

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if host_allowed(self.headers.get("Host"), self.server.server_address[0]):
            return True
        self.send_error(403, "Not a name of this computer")
        return False
