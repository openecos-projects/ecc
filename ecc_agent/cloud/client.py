"""Small authenticated JSON client for the ECC Cloud API."""

import json
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ecc_agent.mcp.registry import ToolError


class CloudHTTPError(ToolError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Cloud request failed with HTTP {status}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirects can forward an Authorization header to a different host.
        return None


def validate_cloud_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Cloud URL must be an HTTP(S) base URL without credentials")
    return url.rstrip("/")


class CloudClient:
    def __init__(self, url: str, token: str, *, timeout: float = 30):
        if not token or any(not 32 < ord(char) < 127 for char in token):
            raise ValueError("The cloud token environment variable must hold a bearer token")
        self.url = validate_cloud_url(url)
        self._token = token
        self.timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(self._token, "[redacted]")
        if isinstance(value, dict):
            return {self._redact(key): self._redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        return value

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: object = None,
        require_unredacted: bool = False,
    ) -> Any:
        """Send a JSON request, including PUT updates, without forwarding redirects."""
        data = None if body is None else json.dumps(body, allow_nan=False).encode("utf-8")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        query_string = "?" + urlencode(query) if query else ""
        try:
            req = Request(self.url + path + query_string, data=data, headers=headers, method=method)
            with self._opener.open(req, timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise ToolError("Cloud response exceeds the HTTP read limit")
                value = json.loads(raw) if raw else None
                redacted = self._redact(value)
        except HTTPError as exc:
            with exc:
                raise CloudHTTPError(exc.code) from None
        except (URLError, OSError, HTTPException, ValueError):
            raise ToolError("Cloud request failed or returned invalid JSON") from None
        if require_unredacted and redacted != value:
            raise ToolError("Cloud response contains redacted text and cannot be used for an edit")
        return redacted
