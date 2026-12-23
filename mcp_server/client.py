"""Cynitor's REST API, read only: the tools' one way to the server."""

import re
import time
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx2
from mcp.server.mcpserver.exceptions import ToolError


class NotFound(ToolError):
    """Cynitor answered 404: it knows no such subject or type, or has nothing on it yet."""


class CynitorClient:
    """GET requests to a running Cynitor. It makes no others, so no tool can change anything through it."""

    def __init__(self, url: str, token: Optional[str] = None, transport: Any = None) -> None:
        self._http = httpx2.AsyncClient(
            base_url=url, headers={"Authorization": f"Bearer {token}"} if token else {}, transport=transport,
            # A node with many registers, or one that answers late, takes its time to be read.
            timeout=httpx2.Timeout(60, connect=5))
        # For the agent's programs, not for the tools: without the name and password that the URL may have for a proxy.
        self.stream_url = re.sub("^http(s?)://([^/@]*@)?", r"ws\1://", url.rstrip("/")) + "/ws"
        self.has_token = bool(token)
        self.now = time.time()  # by Cynitor's clock, at its last answer: that of another computer may be off

    async def get(self, path: str, **params: Any) -> dict[str, Any]:
        """The JSON object Cynitor answers with; a ToolError that tells the agent why, if there is none."""
        try:
            response = await self._http.get(path, params=params)
        except httpx2.HTTPError as e:
            # Only what kind it is: its text may quote what was sent, the token included.
            raise ToolError(f"No answer from Cynitor ({type(e).__name__}). It has to be running at CYNITOR_URL, "
                            "by default http://127.0.0.1:8080.") from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not (response.is_success or "error" in body):
            raise ToolError(f"What answers at CYNITOR_URL is not Cynitor (HTTP {response.status_code}).")
        if response.status_code == 401:
            raise ToolError("Cynitor asks for its token: CYNITOR_AUTH_TOKEN is not set for this MCP server, or wrong.")
        if response.status_code == 404:
            raise NotFound(body["error"])
        if response.status_code == 503:  # for want of a CAN connection, though not every reason says so
            raise ToolError(f"{body['error']}. get_status says what Cynitor is connected to.")
        if not response.is_success:
            raise ToolError(body["error"])
        date = response.headers.get("Date")
        self.now = parsedate_to_datetime(date).timestamp() if date else time.time()
        return body
