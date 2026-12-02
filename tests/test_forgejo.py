import unittest
from unittest.mock import MagicMock, patch

from forgejo_client import ForgejoClient, is_safe_url


class TestForgejoClientSecurity(unittest.TestCase):
    def test_safe_urls(self):
        self.assertTrue(is_safe_url("https://git.gluek.info"))
        self.assertTrue(is_safe_url("https://github.com/mrgluek/repo"))

    def test_http_is_rejected(self):
        self.assertFalse(is_safe_url("http://example.com/api"))
        self.assertFalse(is_safe_url("http://git.gluek.info"))

    def test_credentials_in_url_rejected(self):
        self.assertFalse(is_safe_url("https://user:pw@git.gluek.info"))

    def test_no_dns_lookup_in_static_check(self):
        with patch('socket.getaddrinfo', side_effect=AssertionError("DNS lookup")):
            self.assertTrue(is_safe_url("https://git.example.com"))

    def test_rejected_schemes(self):
        self.assertFalse(is_safe_url("ftp://git.gluek.info"))
        self.assertFalse(is_safe_url("file:///etc/passwd"))
        self.assertFalse(is_safe_url("javascript:alert(1)"))
        self.assertFalse(is_safe_url(""))
        self.assertFalse(is_safe_url(None))

    def test_rejected_local_hostnames(self):
        self.assertFalse(is_safe_url("https://localhost:3000"))
        self.assertFalse(is_safe_url("https://server.local"))
        self.assertFalse(is_safe_url("https://git.internal"))
        self.assertFalse(is_safe_url("https://forgejo.lan"))

    def test_rejected_ip_literals(self):
        self.assertFalse(is_safe_url("https://127.0.0.1:3000"))
        self.assertFalse(is_safe_url("https://169.254.169.254/latest/meta-data"))
        self.assertFalse(is_safe_url("https://192.168.1.1:3000"))
        self.assertFalse(is_safe_url("https://10.0.0.1"))
        self.assertFalse(is_safe_url("https://[::1]"))

    def test_connect_to_private_peer_is_refused_before_tls(self):
        # name resolves to a private address: refused after connect, before TLS and the token
        import forgejo_client
        conn = forgejo_client._GuardedHTTPSConnection("git.example.com", 443)
        fake_sock = MagicMock()
        fake_sock.getpeername.return_value = ("10.0.0.5", 443)
        with patch.object(conn, "_create_connection", return_value=fake_sock):
            with patch.object(conn, "_context") as ctx:
                with self.assertRaises(ConnectionError):
                    conn.connect()
                ctx.wrap_socket.assert_not_called()
        fake_sock.close.assert_called_once()

    def test_connect_to_public_peer_starts_tls(self):
        import forgejo_client
        conn = forgejo_client._GuardedHTTPSConnection("git.example.com", 443)
        fake_sock = MagicMock()
        fake_sock.getpeername.return_value = ("93.184.216.34", 443)
        with patch.object(conn, "_create_connection", return_value=fake_sock):
            with patch.object(conn, "_context") as ctx:
                conn.connect()
                ctx.wrap_socket.assert_called_once()

    def test_redirects_are_not_followed(self):
        # the Authorization header must never be resent to another host
        import forgejo_client
        import urllib.request
        handler = forgejo_client._NoRedirect()
        req = urllib.request.Request("https://git.example.com/api", headers={"Authorization": "token x"})
        self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/"))
        self.assertTrue(any(isinstance(h, forgejo_client._NoRedirect) for h in forgejo_client._OPENER.handlers))
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) and h.proxies for h in forgejo_client._OPENER.handlers))

    def test_error_body_is_not_in_the_exception(self):
        import io, urllib.error
        client = ForgejoClient(base_url="https://git.gluek.info", token="t", repo_owner="o", repo_name="r")
        err = urllib.error.HTTPError("u", 422, "x", {}, io.BytesIO(b"internal path /srv/secret"))
        with patch('forgejo_client._OPENER') as opener:
            opener.open.side_effect = err
            with self.assertRaises(RuntimeError) as ctx:
                client.commit_files([], "m")
        self.assertIn("HTTP 422", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))

    def test_status_check_is_cached(self):
        client = ForgejoClient(base_url="https://git.gluek.info", token="t", repo_owner="o", repo_name="r")
        with patch.object(client, "check_connection", return_value=True) as chk:
            for _ in range(100):
                self.assertTrue(client.check_connection_cached())
            self.assertEqual(chk.call_count, 1)

    def test_commit_files_rejects_unsafe_base_url(self):
        client = ForgejoClient(
            base_url="https://127.0.0.1:3000",
            token="test-token",
            repo_owner="user",
            repo_name="repo",
        )
        with self.assertRaises(ValueError) as ctx:
            client.commit_files([{"operation": "create", "path": "test.md", "content": "dGVzdA=="}], "Commit")
        self.assertIn("Unsafe or forbidden", str(ctx.exception))

    def test_check_connection_rejects_unsafe_base_url(self):
        client = ForgejoClient(
            base_url="https://169.254.169.254",
            token="test-token",
            repo_owner="user",
            repo_name="repo",
        )
        self.assertFalse(client.check_connection())

    def test_commit_files_with_safe_url(self):
        client = ForgejoClient(
            base_url="https://git.gluek.info",
            token="test-token",
            repo_owner="gluek",
            repo_name="blog",
        )
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"content": {"name": "test.md"}}'
        mock_resp.__enter__.return_value = mock_resp

        with patch('forgejo_client._OPENER') as opener:
            opener.open.return_value = mock_resp
            res = client.commit_files([{"operation": "create", "path": "test.md", "content": "dGVzdA=="}], "Commit")
            self.assertEqual(res["content"]["name"], "test.md")


if __name__ == "__main__":
    unittest.main()
