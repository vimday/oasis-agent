from unittest.mock import patch

import pytest

from oasis_agent import commands
from scripts.run_pinned_fork import PublicPoster


@pytest.mark.parametrize(
    "error",
    [
        commands.Failed(28),
        commands.TimedOut("synthetic timeout"),
    ],
)
def test_curl_failure_uses_redacted_retryable_transport_error(error):
    with (
        patch("scripts.run_pinned_fork.commands.run", side_effect=error),
        pytest.raises(OSError, match=r"^public RPC transport failed$"),
    ):
        PublicPoster("https://example.invalid").post(b"{}")
