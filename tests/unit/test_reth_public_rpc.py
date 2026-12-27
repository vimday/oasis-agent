"""The five observation scripts keep their own caps and error types."""

from types import ModuleType

import httpx
import pytest

from scripts import (
    collect_reth_burn_bribe_traces as traces,
)
from scripts import (
    collect_reth_burn_panel as panel,
)
from scripts import (
    reconstruct_reth_burn_executable_quotes as quotes,
)
from scripts import (
    reconstruct_reth_burn_profit as profit,
)
from scripts import (
    run_reth_burn_live_shadow as shadow,
)


@pytest.mark.parametrize(
    ("lane", "mib"), [(traces, 64), (panel, 64), (quotes, 8), (profit, 8), (shadow, 16)]
)
def test_response_boundary(lane: ModuleType, mib: int, monkeypatch: pytest.MonkeyPatch) -> None:
    assert mib * 1024 * 1024 == lane.MAX_RESPONSE_BYTES
    monkeypatch.setattr(lane, "MAX_RESPONSE_BYTES", 5)
    url = "https://offline.invalid/rpc"
    replies = iter(
        [
            httpx.Response(200, stream=httpx.ByteStream(b"12345")),
            httpx.Response(429, content=b"wait"),
            httpx.Response(307, headers={"location": "/unapproved"}),
            httpx.Response(200, content=b"123456"),
        ]
    )

    def send(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == url
        assert request.headers["Content-Type"] == "application/json"
        assert request.read() == b"{}"
        return next(replies)

    with httpx.Client(transport=httpx.MockTransport(send), follow_redirects=True) as client:
        if lane is shadow:
            post = shadow.make_http_post(client)
        else:
            monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
            post = lane.make_http_post()
        assert post(url, b"{}") == (200, b"12345")
        assert post(url, b"{}") == (429, b"wait")
        assert post(url, b"{}") == (307, b"")
        with pytest.raises(lane.MalformedResponse, match="size cap"):
            post(url, b"{}")
        assert not client.is_closed
