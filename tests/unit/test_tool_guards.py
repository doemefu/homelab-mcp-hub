"""The tool-wide guard (spec 080 §5.1, §9.7; #73): a hub bug in any tool that calls a provider answers with the
fixed error body and logs only the exception's class name. `get_message_status` and `get_thread` have the same test next
to their own fixtures; `list_accounts` calls no provider and is not covered."""

import json
import logging
from collections.abc import Iterator
from types import ModuleType

import pytest
from starlette.testclient import TestClient

from mcp_hub.tools import calendar, mail, mail_search
from tests.support.logcapture import Capture
from tests.support.mcp import body, modern
from tests.support.tokens import TokenFactory

SECRET = "<x@example.org>"
WINDOW = {"from": "2026-10-17T00:00:00+02:00", "to": "2026-10-18T00:00:00+02:00"}


@pytest.fixture
def captured() -> Iterator[Capture]:
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        yield handler
    finally:
        logging.getLogger().removeHandler(handler)


@pytest.mark.parametrize(
    ("tool", "module", "arguments"),
    [
        ("list_unread", mail, {}),
        ("list_messages", mail, {}),
        ("get_message", mail, {"ref": "r"}),
        ("search_messages", mail_search, {"query": "invoice"}),
        ("get_events", calendar, WINDOW),
    ],
)
def test_unexpected_exception_answers_fixed_upstream_error(
    client: TestClient,
    tokens: TokenFactory,
    captured: Capture,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    module: ModuleType,
    arguments: dict[str, str],
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(module, f"run_{tool}", broken)
    params = {"name": tool, "arguments": arguments}
    result = body(modern(client, tokens.mint(), "tools/call", params, name=tool))["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"]) == {
        "code": "upstream_error",
        "message": "Provider returned an error",
    }
    assert "example.org" not in json.dumps(result) + "\n".join(captured.lines)
    [line] = [e for e in (json.loads(line) for line in captured.lines) if e["event"] == "tool_call"]
    assert (line["tool"], line["outcome"], line["accounts"], line["result_count"]) == (tool, "upstream_error", [], 0)
    assert line["exception"] == "RuntimeError"
