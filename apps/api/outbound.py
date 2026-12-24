"""HTTP requests to addresses people typed in (webhooks, issues #42 and #51).

The name is looked up here, every address it has is checked, and the connection
goes to one of those same addresses. Checking first and letting urllib look the
name up again would leave room for a second, different DNS answer. Redirects are
not followed: they would lead past the check, and turn a POST into a GET.
"""

import http.client
import ipaddress
import socket
import urllib.request

NAT64 = ipaddress.ip_network("64:ff9b::/96")


class AddressRefused(Exception):
    """The URL points at an address Jackil does not send to."""


def open_url(request, timeout, *, allow_private):
    """``urllib.request.urlopen`` for *request*, held to the checks above.

    Private addresses are the local network, this machine included.
    """
    opener = urllib.request.OpenerDirector()
    # A proxy looks names up itself, out of reach of the check.
    proxies = None if allow_private else {}
    for handler in (
        urllib.request.ProxyHandler(proxies),
        _HTTPHandler(allow_private),
        _HTTPSHandler(allow_private),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def _held(connection_class, allow_private):
    """*connection_class*, made to open its socket with _dial. TLS is still
    checked against the name in the URL."""

    def dial(address, timeout, source_address=None):  # as http.client calls it
        return _dial(address, timeout, allow_private)

    def connect(host, **kwargs):
        connection = connection_class(host, **kwargs)
        connection._create_connection = dial
        return connection

    return connect


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, allow_private):
        super().__init__()
        self.connect = _held(http.client.HTTPConnection, allow_private)

    def http_open(self, request):
        return self.do_open(self.connect, request)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, allow_private):
        super().__init__()
        self.connect = _held(http.client.HTTPSConnection, allow_private)

    def https_open(self, request):
        return self.do_open(self.connect, request, context=self._context)


def _dial(address, timeout, allow_private):
    host, port = address
    found = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    for ip in found:
        _check(ip, allow_private)
    error = OSError("no address")
    for ip in found:
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as exc:
            error = exc
    raise error


def _check(ip, allow_private):
    """AddressRefused unless *ip*, or the IPv4 address inside it, may be used."""
    ip = ipaddress.ip_address(ip.partition("%")[0])
    inner = None
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if ip in NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
    ip = inner or ip
    # Link-local is where clouds hand out a server's own credentials.
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise AddressRefused("refused: reserved address")
    if not allow_private and not ip.is_global:
        raise AddressRefused("refused: private address")
