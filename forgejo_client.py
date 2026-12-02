import http.client
import ipaddress
import json
import logging
import os
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from typing import List, Dict, Any

logger = logging.getLogger("deltachat_publish.forgejo")


def _forbidden_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def is_safe_url(url: str) -> bool:
    """Static check of the configured Forgejo URL: https only, a host name, no credentials in the
    URL, and not localhost or a private/link-local/reserved IP literal.

    It makes no DNS lookup. What the name resolves to is checked at connect time, on the address
    the socket really uses (see _GuardedHTTPSConnection), so there is no rebinding window."""
    if not url or not isinstance(url, str):
        return False
    try:
        p = urlparse(url)
        if p.scheme != "https":
            return False
        if p.username or p.password:
            return False
        hostname = (p.hostname or "").lower().strip()
        if not hostname:
            return False
        if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal", ".lan")):
            return False
        try:
            if _forbidden_ip(ipaddress.ip_address(hostname)):
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    """Connects, refuses a loopback/private/link-local peer address, and only then starts TLS,
    so the token is never sent to such an address."""

    def connect(self):
        sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            if _forbidden_ip(ipaddress.ip_address(sock.getpeername()[0])):
                raise ConnectionError(f"refusing to connect to a non-public address for {self.host}")
        except BaseException:
            sock.close()
            raise
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPSConnection, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would resend the Authorization header to whatever host it names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No proxy (a proxy would hide the real peer from the guard), no redirects, https only.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _GuardedHTTPSHandler(), _NoRedirect()
)


class ForgejoError(RuntimeError):
    """An error whose message is short and safe to show in a chat (details are in the log)."""


class ForgejoClient:
    def __init__(
        self,
        base_url: str = None,
        token: str = None,
        repo_owner: str = None,
        repo_name: str = None,
        branch: str = None,
    ):
        self.base_url = (base_url or os.getenv("FORGEJO_URL", "https://git.gluek.info")).rstrip("/")
        self.token = token or os.getenv("FORGEJO_TOKEN", "")
        self.repo_owner = repo_owner or os.getenv("FORGEJO_REPO_OWNER", "gluek")
        self.repo_name = repo_name or os.getenv("FORGEJO_REPO_NAME", "gluek.info")
        self.branch = branch or os.getenv("FORGEJO_BRANCH", "main")

    def is_configured(self) -> bool:
        return bool(self.token and self.base_url and self.repo_owner and self.repo_name)

    def commit_files(self, files: List[Dict[str, str]], message: str) -> Dict[str, Any]:
        """
        Creates a single commit with multiple files using Forgejo/Gitea API synchronously.
        """
        if not self.is_configured():
            raise ValueError("Forgejo client is missing configuration (FORGEJO_TOKEN required).")

        if not is_safe_url(self.base_url):
            raise ValueError("Unsafe or forbidden Forgejo target URL: FORGEJO_URL must be an https URL to a public host")

        url = f"{self.base_url}/api/v1/repos/{self.repo_owner}/{self.repo_name}/contents"
        headers = {
            "Authorization": f"token {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        payload = {
            "branch": self.branch,
            "message": message,
            "files": files,
        }

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")

        try:
            with _OPENER.open(req, timeout=30) as resp:
                body = resp.read(10 * 1024 * 1024).decode("utf-8")
                return json.loads(body)
        except urllib.error.HTTPError as e:
            error_text = e.read(65536).decode("utf-8", errors="replace")
            logger.error(f"Forgejo API error ({e.code}): {error_text}")
            # the body stays in the log: it can be long and is not meant for a chat
            raise ForgejoError(f"Forgejo API returned HTTP {e.code} (details in the server log)")
        except Exception as e:
            logger.error(f"Forgejo API request failed: {e}")
            raise ForgejoError("Forgejo API request failed (details in the server log)")

    def check_connection_cached(self, max_age: float = 60.0) -> bool:
        """check_connection(), repeated at most once per max_age seconds."""
        now = time.monotonic()
        cached = getattr(self, "_conn_cache", None)
        if cached and now - cached[0] < max_age:
            return cached[1]
        ok = self.check_connection()
        self._conn_cache = (now, ok)
        return ok

    def check_connection(self) -> bool:
        """Verifies repository access via API synchronously."""
        if not self.is_configured():
            return False
        if not is_safe_url(self.base_url):
            logger.warning(f"Unsafe Forgejo target URL: {self.base_url}")
            return False
        url = f"{self.base_url}/api/v1/repos/{self.repo_owner}/{self.repo_name}"
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/json",
        }
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with _OPENER.open(req, timeout=5) as resp:
                resp.read(65536)
                return resp.status == 200
        except Exception as e:
            logger.warning(f"Forgejo connectivity check failed: {e}")
            return False
