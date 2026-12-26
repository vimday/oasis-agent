import traceback
import urllib.error
from unittest.mock import Mock

import pytest

from oasis_agent.errors import RpcError
from oasis_agent.rpc import transport as transport_module
from oasis_agent.rpc.transport import JsonRpcTransport


@pytest.mark.parametrize(
    "error",
    [
        OSError("credential-marker"),
        urllib.error.URLError("credential-marker"),
        TimeoutError("credential-marker"),
    ],
)
def test_network_failures_are_redacted_and_retried(error):
    class Broken:
        calls = 0

        def post(self, payload):
            self.calls += 1
            raise error

    http = Broken()
    transport = JsonRpcTransport(
        "https://example.invalid", http=http, retries=1, backoff_seconds=0, jitter_seconds=0
    )
    with pytest.raises(RpcError) as exc:
        transport.request("eth_chainId", [])
    assert http.calls == 2
    assert "credential-marker" not in "".join(traceback.format_exception(exc.value))


def test_network_failure_never_retries_non_idempotent_method():
    class Broken:
        calls = 0

        def post(self, payload):
            self.calls += 1
            raise OSError("redacted")

    http = Broken()
    with pytest.raises(RpcError):
        JsonRpcTransport("https://example.invalid", http=http).request("unknown_write", [])
    assert http.calls == 1


def test_retry_jitter_is_bounded_by_the_remaining_deadline(monkeypatch):
    clock = Mock()
    clock.monotonic.side_effect = [10.0, 10.0, 10.0, 10.125]
    monkeypatch.setattr(transport_module, "time", clock)
    http = Mock()
    http.post.side_effect = OSError()
    transport = JsonRpcTransport(
        "https://example.invalid",
        http=http,
        retries=1,
        backoff_seconds=0.5,
        jitter_seconds=0.1,
        total_deadline_seconds=0.125,
    )
    with pytest.raises(RpcError, match="deadline exceeded"):
        transport.request("eth_chainId", [])
    clock.sleep.assert_called_once_with(0.125)
    http.post.assert_called_once()
