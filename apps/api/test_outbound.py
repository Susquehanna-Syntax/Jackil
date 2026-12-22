"""Requests to addresses people typed in, against real servers on this machine."""

import datetime
import http.server
import ipaddress
import os
import socket
import ssl
import tempfile
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import SimpleTestCase

from apps.api.outbound import AddressRefused, _check, open_url


class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, self.headers["Host"], body))
        self.send_response({"/moved": 302, "/broken": 500}.get(self.path, 204))
        if self.path == "/moved":
            self.send_header("Location", "/elsewhere")
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args):
        pass


def certificate(folder, name):
    """A self-signed certificate for *name*; returns the path of the PEM file."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = os.path.join(folder, "server.pem")
    with open(path, "wb") as file:
        file.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        file.write(cert.public_bytes(serialization.Encoding.PEM))
    return path


def resolves_to(*addresses):
    """Every name has *addresses*; an address is still itself."""
    real = socket.getaddrinfo

    def look_up(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return [real(ip, port, type=socket.SOCK_STREAM)[0] for ip in addresses]
        return real(host, port, *args, **kwargs)

    return patch("socket.getaddrinfo", side_effect=look_up)


class OpenUrlTests(SimpleTestCase):
    def serve(self, pem=None):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        server.seen = []
        if pem:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(pem)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def post(self, url, allow_private=True):
        request = urllib.request.Request(url, data=b"{}", method="POST")
        with open_url(request, 5, allow_private=allow_private) as answer:
            return answer.status

    def test_posts_to_the_address_the_name_has(self):
        server = self.serve()
        with resolves_to("127.0.0.1"):
            self.assertEqual(self.post(f"http://hook.example:{server.server_port}/in"), 204)
        self.assertEqual(server.seen, [("/in", f"hook.example:{server.server_port}", b"{}")])

    def test_private_addresses_are_refused(self):
        server = self.serve()
        for url in ("http://127.0.0.1", "http://localhost", "http://[::ffff:127.0.0.1]"):
            with self.subTest(url=url), self.assertRaises(AddressRefused):
                self.post(f"{url}:{server.server_port}/", allow_private=False)
        self.assertEqual(server.seen, [])

    def test_one_private_address_among_public_ones_is_enough(self):
        with (
            resolves_to("93.184.215.14", "10.0.0.5"),
            patch("socket.create_connection") as connect,
            self.assertRaises(AddressRefused),
        ):
            self.post("http://hook.example/", allow_private=False)
        connect.assert_not_called()

    def test_connects_to_the_address_that_was_checked(self):
        """A name that answers differently the second time gains nothing."""
        with (
            resolves_to("93.184.215.14") as look_up,
            patch("socket.create_connection", side_effect=OSError("down")) as connect,
            self.assertRaises(urllib.error.URLError),
        ):
            self.post("http://hook.example/", allow_private=False)
        self.assertEqual(connect.call_args.args[0], ("93.184.215.14", 80))
        self.assertEqual(look_up.call_count, 1)

    def test_tries_the_next_address_when_one_is_down(self):
        server = self.serve()
        with resolves_to("127.0.0.2", "127.0.0.1"):
            self.assertEqual(self.post(f"http://hook.example:{server.server_port}/"), 204)

    def test_a_redirect_is_not_followed(self):
        server = self.serve()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post(f"http://127.0.0.1:{server.server_port}/moved")
        self.assertEqual(caught.exception.code, 302)
        caught.exception.close()
        self.assertEqual([path for path, _, _ in server.seen], ["/moved"])

    def test_an_error_answer_raises(self):
        server = self.serve()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post(f"http://127.0.0.1:{server.server_port}/broken")
        caught.exception.close()

    def test_only_http_and_https(self):
        for url in ("file:///etc/passwd", "ftp://127.0.0.1/x", "data:,x"):
            with self.subTest(url=url), self.assertRaises(urllib.error.URLError):
                self.post(url)

    def test_https_checks_the_certificate_against_the_name(self):
        with tempfile.TemporaryDirectory() as folder:
            pem = certificate(folder, "hook.example")
            server = self.serve(pem)
            with patch.dict("os.environ", {"SSL_CERT_FILE": pem}), resolves_to("127.0.0.1"):
                self.assertEqual(self.post(f"https://hook.example:{server.server_port}/"), 204)
                with self.assertRaises(urllib.error.URLError) as caught:
                    self.post(f"https://other.example:{server.server_port}/")
                self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
                with self.assertRaises(AddressRefused):
                    self.post(f"https://hook.example:{server.server_port}/", allow_private=False)

    def test_a_proxy_is_used_only_when_private_addresses_are_allowed(self):
        """The proxy looks the name up itself, where nothing is checked."""
        proxy = self.serve()
        env = {"http_proxy": f"http://127.0.0.1:{proxy.server_port}", "no_proxy": ""}
        with patch.dict("os.environ", env):
            self.assertEqual(self.post("http://hook.example/in"), 204)
            self.assertEqual(proxy.seen[0][0], "http://hook.example/in")
            with (
                resolves_to("93.184.215.14"),
                patch("socket.create_connection", side_effect=OSError("down")) as connect,
                self.assertRaises(urllib.error.URLError),
            ):
                self.post("http://hook.example/in", allow_private=False)
            self.assertEqual(connect.call_args.args[0], ("93.184.215.14", 80))


class AddressTests(SimpleTestCase):
    def refused(self, ip, allow_private):
        try:
            _check(ip, allow_private)
        except AddressRefused:
            return True
        return False

    def test_public(self):
        for ip in ("93.184.215.14", "2606:2800:21f:cb07::1", "64:ff9b::5db8:d70e"):
            self.assertFalse(self.refused(ip, False), ip)

    def test_private_only_when_allowed(self):
        for ip in (
            "127.0.0.1",
            "10.1.2.3",
            "172.17.0.2",
            "192.168.1.1",
            "100.64.0.1",
            "::1",
            "fd00::1",
            "::ffff:10.0.0.1",
            "64:ff9b::a00:1",
            "2002:0a00:0001::",
        ):
            self.assertTrue(self.refused(ip, False), ip)
            self.assertFalse(self.refused(ip, True), ip)

    def test_never(self):
        for ip in (
            "169.254.169.254",
            "::ffff:169.254.169.254",
            "64:ff9b::a9fe:a9fe",
            "2002:a9fe:a9fe::",
            "fe80::1%2",
            "0.0.0.0",
            "::",
            "224.0.0.1",
            "ff02::1",
        ):
            self.assertTrue(self.refused(ip, True), ip)
