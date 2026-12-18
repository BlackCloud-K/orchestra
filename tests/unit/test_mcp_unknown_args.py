"""A tool call with an argument the tool does not take is refused, naming the ones it does."""

import io
import json
from typing import Any

import httpx

from orchestra.client import KernelClient
from orchestra.mcp.server import McpProxyServer
from orchestra.schemas.common import Vendor


def _call(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(500)

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token="test-only")  # noqa: S106 - not a credential
    server = McpProxyServer(Vendor.AGY, client=client, env={})
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    out = io.BytesIO()
    server.serve_streams(io.BytesIO((json.dumps(message) + "\n").encode("utf-8")), out)
    return json.loads(out.getvalue().decode("utf-8").splitlines()[0])["result"], seen


def test_a_misnamed_argument_is_refused_before_the_kernel_is_called() -> None:
    result, seen = _call(
        "review_request", {"task_id": "T-0036", "pin_vendor": "codex", "max_tier": "low"}
    )
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "max_tier" in text and "pin_vendor" in text
    assert "task_id" in text and "vendor" in text
    assert not [path for path in seen if "review" in path]
