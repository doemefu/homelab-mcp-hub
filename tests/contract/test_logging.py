import base64
import json
import logging
import time
import urllib.parse
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from mcp_hub.app import create_app
from mcp_hub.config import Settings
from mcp_hub.cursors import argument_digest
from mcp_hub.ids import GraphMessageRef, MessageRef, encode_ref, location_id
from mcp_hub.logging import JsonFormatter, configure_logging
from mcp_hub.metrics import REJECTION_CHECKS
from mcp_hub.providers import Adapters
from mcp_hub.providers.base import FolderPage, ListQuery, MailMeta, MailSummary, ProviderError, order_key
from mcp_hub.providers.deadline import CallDeadline
from mcp_hub.providers.imap import ImapMailbox
from mcp_hub.registry import Account, load_registry
from tests.support.imap_fake import FakeFolder, FakeImapServer, FakeMessage
from tests.support.logfields import allowed_fields
from tests.support.mcp import body, initialize, modern
from tests.support.tokens import TokenFactory

ALLOWED_CHECKS = frozenset(REJECTION_CHECKS)  # one vocabulary for logs and metrics (spec 080 §9.7, D90)


# pytest-httpserver's own request log (the test JWKS server, not the hub).
TEST_INFRASTRUCTURE_LOGGERS = frozenset({"werkzeug"})


class Capture(logging.Handler):
    """Keeps the formatted lines and the raw records, so a regression of the logger pins is visible even though
    JsonFormatter masks third-party message text."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []
        self.raw: list[tuple[str, int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))
        self.raw.append((record.name, record.levelno, record.getMessage()))


@pytest.fixture
def captured(client: TestClient) -> Iterator[Capture]:
    handler = Capture()
    logging.getLogger().addHandler(handler)
    yield handler
    logging.getLogger().removeHandler(handler)


def test_logs_contain_check_names_and_no_forbidden_data(
    client: TestClient, tokens: TokenFactory, captured: Capture
) -> None:
    minted = [
        tokens.mint(),
        tokens.mint(header={"typ": "JWT"}),
        tokens.mint(aud=["x"]),
        tokens.mint(sub="someone-else"),
        tokens.mint(scope=["mail:read"]),
        tokens.mint(exp=int(time.time()) - 300),
        tokens.hs256(),
    ]
    for token in minted:
        modern(client, token, "tools/list")
    modern(client, minted[0], "tools/call", {"name": "list_accounts", "arguments": {}}, name="list_accounts")
    initialize(client, minted[0])
    modern(client, minted[0], "tools/list", headers={"Host": "evil.example.org"})
    modern(client, minted[0], "tools/list", headers={"Origin": "https://evil.example.org"})
    modern(client, None, "tools/list", headers={"Authorization": "Bearer raw-sentinel-token"})

    raw = [(name, level, message) for name, level, message in captured.raw if name not in TEST_INFRASTRUCTURE_LOGGERS]
    raw_text = "\n".join(message for _, _, message in raw)
    # The SDK logs raw Host/Origin values at WARNING; its logger is pinned at ERROR (spec 080 §9.7).
    assert not [r for r in raw if r[0].startswith("mcp.server.transport_security") and r[1] < logging.ERROR]
    assert not [r for r in raw if not r[0].startswith("mcp_hub") and r[1] < logging.WARNING]
    for forbidden in ("raw-sentinel-token", "Bearer", "evil.example.org", "/jwks-7f3a", "HTTP Request", "@"):
        assert forbidden not in raw_text, forbidden
    for token in minted:
        assert token not in raw_text

    text = "\n".join(captured.lines)
    for token in minted:
        assert token not in text
        assert token.split(".")[1] not in text
    for forbidden in (
        "raw-sentinel-token",
        "Bearer",
        "evil.example.org",
        "/jwks-7f3a",
        "HTTP Request",
        "@",
        "icloud-app-password",
        "placeholder",
    ):
        assert forbidden not in text, forbidden

    events = [json.loads(line) for line in captured.lines]
    rejected = [e for e in events if e["event"] == "token_rejected"]
    assert {e["check"] for e in rejected} >= {"type", "audience", "subject", "time", "algorithm"}
    assert all(e["check"] in ALLOWED_CHECKS for e in events if "check" in e)
    requests = [e for e in events if e["event"] == "request"]
    assert {e.get("check") for e in requests} >= {"scope", "host", "origin"}
    assert any(e.get("sub") == "owner-test" and e["status"] == 200 for e in requests)
    calls = [e for e in events if e["event"] == "tool_call"]
    assert calls
    assert calls[0]["tool"] == "list_accounts"
    assert calls[0]["sub"] == "owner-test"
    assert all(set(e) <= allowed_fields(e["event"]) for e in events)


def test_arguments_the_sdk_refuses_log_one_line_without_names_or_values(
    client: TestClient, tokens: TokenFactory, captured: Capture
) -> None:
    """#91: the SDK's validation refusal has a `tool_call` line like the hub's own; neither the refused argument (name
    and value) nor an unknown tool name is logged."""
    token = tokens.mint()
    refused = {"limit": "value-sentinel7q", "account": ["name-sentinel7q"]}
    modern(client, token, "tools/call", {"name": "list_unread", "arguments": refused}, name="list_unread")
    unknown = {"name": "tool-sentinel7q", "arguments": {"argument-sentinel7q": 1}}
    modern(client, token, "tools/call", unknown, name="tool-sentinel7q")

    events = [json.loads(line) for line in captured.lines]
    calls = [e for e in events if e["event"] == "tool_call"]
    assert len(calls) == 1
    assert set(calls[0]) <= allowed_fields("tool_call")
    assert "exception" not in calls[0]
    expected = {"tool": "list_unread", "outcome": "invalid_argument", "accounts": [], "result_count": 0}
    assert {key: calls[0][key] for key in expected} == expected
    assert (calls[0]["sub"], calls[0]["client_id"]) == ("owner-test", "claude-mcp-hub")
    assert calls[0]["duration_ms"] >= 0
    text = "\n".join(captured.lines) + "\n".join(message for _, _, message in captured.raw)
    assert "sentinel7q" not in text
    assert "limit" not in text


# Third-party values of the mail-history test data; each must stay out of every log line (spec 080 §9.7).
HISTORY_SENTINELS = ("Sentinel9x", "sentinel9x", "Archive-Sentinel9x", "Sent Messages", "Deleted Messages", "INBOX")


def _history_message(uid: int, tag: str, minutes_ago: int, flags: tuple[bytes, ...] = ()) -> FakeMessage:
    headers = (
        f"Message-ID: <{tag}-sentinel9x@example.org>\r\n"
        "From: Peer Sentinel9x <peer-sentinel9x@example.org>\r\n"
        "To: owner-sentinel9x@example.org\r\n"
        f"Subject: Sentinel9x {tag}\r\n"
        "In-Reply-To: <root-sentinel9x@example.org>\r\n"
        "References: <root-sentinel9x@example.org>\r\n\r\n"
    ).encode()
    when = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=minutes_ago)
    return FakeMessage(uid, when, flags, headers, b"sentinel9x body")


def _history_server() -> FakeImapServer:
    return FakeImapServer(
        [
            FakeFolder("INBOX", messages={1: _history_message(1, "inbox", 5)}),
            FakeFolder("Sent Messages", (b"\\Sent",), messages={1: _history_message(1, "sent", 6, (b"\\Seen",))}),
            FakeFolder("Archive-Sentinel9x", (b"\\Archive",), messages={1: _history_message(1, "archive", 7)}),
            FakeFolder("Deleted Messages", (b"\\Trash",), messages={1: _history_message(1, "trash", 8)}),
        ]
    )


def _call(client: TestClient, tokens: TokenFactory, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    params = {"name": name, "arguments": arguments}
    result: dict[str, Any] = body(modern(client, tokens.mint(), "tools/call", params, name=name))["result"]
    return result


def test_list_messages_log_fields_allowed(settings: Settings, secrets_dir: Path, tokens: TokenFactory) -> None:
    """Spec 080 §9.7 for the WP13a paths, through the MCP endpoint and the IMAP adapter: list_messages over every
    folder value, a cursor page, get_message by `ref` and by `id`, and refused calls log only allowed fields and
    no Message-ID, reference, ref, id, thread key, cursor, folder name, subject or address."""
    server = _history_server()

    def mailbox(account: Account, _dir: Path) -> ImapMailbox:
        return ImapMailbox(
            account.id,
            host="imap.example.test",
            port=993,
            folder="INBOX",
            username="u",
            password="p",
            client_factory=lambda host, port, context, timeout: server.client(),
        )

    configure_logging(settings.log_level)
    hub = create_app(settings, load_registry(secrets_dir / "accounts.json"), adapters=Adapters(mailbox=mailbox))
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        with TestClient(hub.public, base_url="https://mcp.furchert.ch") as client:
            pages = [
                _call(client, tokens, "list_messages", {"account": "icloud", "folder": folder})["structuredContent"]
                for folder in ("inbox", "sent", "archive", "trash", "all")
            ]
            first = _call(client, tokens, "list_messages", {"account": "icloud", "folder": "all", "limit": 1})
            cursor = first["structuredContent"]["next_cursor"]
            arguments = {"account": "icloud", "folder": "all", "limit": 1, "cursor": cursor}
            pages.append(_call(client, tokens, "list_messages", arguments)["structuredContent"])
            refused = _call(client, tokens, "list_messages", arguments | {"folder": "sent"})
            items = [item for page in pages for item in page["items"]]
            opened = [_call(client, tokens, "get_message", {"ref": items[0]["ref"]})["structuredContent"]]
            opened.append(_call(client, tokens, "get_message", {"id": items[1]["id"]})["structuredContent"])
            absent = _call(client, tokens, "get_message", {"ref": encode_ref("icloud", "absent-sentinel9x@x.test")})
    finally:
        logging.getLogger().removeHandler(handler)

    assert cursor
    assert (refused["isError"], absent["isError"]) == (True, True)
    assert {item["folder"] for item in items} == {"inbox", "sent", "archive", "trash"}
    events = [json.loads(line) for line in handler.lines]
    assert all(set(e) <= allowed_fields(e["event"]) for e in events)
    calls = [(e["tool"], e["outcome"]) for e in events if e["event"] == "tool_call"]
    assert calls == [("list_messages", "ok")] * 7 + [
        ("list_messages", "invalid_cursor"),
        ("get_message", "ok"),
        ("get_message", "ok"),
        ("get_message", "not_found"),
    ]
    forbidden = {cursor, "@", "imap.example.test", *HISTORY_SENTINELS}
    for item in [*items, *opened]:
        forbidden.update(value for value in (item["id"], item["ref"], item["thread_key"]) if value)
    text = "\n".join(handler.lines) + "\n".join(message for _, _, message in handler.raw)
    for value in sorted(forbidden):
        assert value not in text, value


def test_get_message_status_log_fields_allowed(settings: Settings, secrets_dir: Path, tokens: TokenFactory) -> None:
    """Spec 080 §9.7 for get_message_status (WP13b), through the MCP endpoint and the IMAP adapter: found, gone,
    unknown (stale_id, id_mismatch, account_unavailable) and refused calls log only allowed fields, one `tool_call`
    line each, and no entry, `input`, ref, id, `reply_ref`, Message-ID, folder name or address."""
    server = _history_server()

    def mailbox(account: Account, _dir: Path) -> ImapMailbox:
        return ImapMailbox(
            account.id,
            host="imap.example.test",
            port=993,
            folder="INBOX",
            username="u",
            password="p",
            client_factory=lambda host, port, context, timeout: server.client(),
        )

    absent = encode_ref("icloud", "absent-sentinel9x@x.test")
    unavailable = encode_ref("uzh", "uzh-sentinel9x@x.test")
    stale = location_id(MessageRef("icloud", "INBOX", 7, 999))
    foreign = location_id(GraphMessageRef("icloud", "AAMkSentinel9x"))
    assert None not in (absent, unavailable, stale, foreign)
    configure_logging(settings.log_level)
    hub = create_app(settings, load_registry(secrets_dir / "accounts.json"), adapters=Adapters(mailbox=mailbox))
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        with TestClient(hub.public, base_url="https://mcp.furchert.ch") as client:
            listed = [
                item
                for folder in ("all", "trash")
                for item in _call(client, tokens, "list_messages", {"account": "icloud", "folder": folder})[
                    "structuredContent"
                ]["items"]
            ]
            entries = [value for item in listed for value in (item["ref"], item["id"])]
            calls = {
                "found": _call(client, tokens, "get_message_status", {"refs": entries}),
                "gone": _call(client, tokens, "get_message_status", {"refs": [absent]}),
                "unknown": _call(client, tokens, "get_message_status", {"refs": [stale, foreign, unavailable]}),
                "too_many": _call(client, tokens, "get_message_status", {"refs": [absent] * 51}),
                "malformed": _call(client, tokens, "get_message_status", {"refs": [absent, "sentinel9x-not-a-ref"]}),
            }
    finally:
        logging.getLogger().removeHandler(handler)

    states = {
        name: [(i["state"], i["reason"]) for i in call["structuredContent"]["items"]]
        for name, call in calls.items()
        if not call.get("isError")
    }
    assert {item["folder"] for item in listed} == {"inbox", "sent", "archive", "trash"}
    assert states == {
        "found": [("found", None)] * len(entries),
        "gone": [("gone", None)],
        "unknown": [("unknown", "stale_id"), ("unknown", "id_mismatch"), ("unknown", "account_unavailable")],
    }
    assert (calls["too_many"]["isError"], calls["malformed"]["isError"]) == (True, True)
    events = [json.loads(line) for line in handler.lines]
    assert all(set(e) <= allowed_fields(e["event"]) for e in events)
    status_calls = [e for e in events if e["event"] == "tool_call" and e["tool"] == "get_message_status"]
    assert [(e["outcome"], e["accounts"], e["result_count"]) for e in status_calls] == [
        ("ok", ["icloud"], len(entries)),
        ("ok", ["icloud"], 1),
        ("ok", ["icloud"], 3),  # stale_id needs the adapter; id_mismatch and account_unavailable do not
        ("invalid_argument", [], 0),
        ("invalid_argument", [], 0),
    ]
    forbidden = {absent, unavailable, stale, foreign, "sentinel9x-not-a-ref", "@", "imap.example.test"}
    forbidden.update(HISTORY_SENTINELS)
    for call in calls.values():
        for item in call.get("structuredContent", {}).get("items", []):
            forbidden.update(item[key] for key in ("input", "ref", "id", "reply_ref") if item.get(key))
    text = "\n".join(handler.lines) + "\n".join(message for _, _, message in handler.raw)
    for value in sorted(forbidden):
        assert value not in text, value


def test_get_thread_log_fields_allowed(settings: Settings, secrets_dir: Path, tokens: TokenFactory) -> None:
    """Spec 080 §9.7 for get_thread (WP13c), through the MCP endpoint and the IMAP adapter: a thread read by `ref`, by
    `id` and by `thread_key`, a not found and refused calls log only allowed fields, one `tool_call` line each
    (`result_count` = messages returned), and no body, subject, address, thread key, Message-ID, ref, id or folder
    name."""
    server = _history_server()

    def mailbox(account: Account, _dir: Path) -> ImapMailbox:
        return ImapMailbox(
            account.id,
            host="imap.example.test",
            port=993,
            folder="INBOX",
            username="u",
            password="p",
            client_factory=lambda host, port, context, timeout: server.client(),
        )

    absent = encode_ref("icloud", "absent-sentinel9x@x.test")
    configure_logging(settings.log_level)
    hub = create_app(settings, load_registry(secrets_dir / "accounts.json"), adapters=Adapters(mailbox=mailbox))
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        with TestClient(hub.public, base_url="https://mcp.furchert.ch") as client:
            listed = _call(client, tokens, "list_messages", {"account": "icloud", "folder": "inbox"})
            [item] = listed["structuredContent"]["items"]
            by_ref = _call(client, tokens, "get_thread", {"ref": item["ref"]})
            thread = by_ref["structuredContent"]
            calls = {
                "ref": by_ref,
                "id": _call(client, tokens, "get_thread", {"id": item["id"]}),
                "key": _call(client, tokens, "get_thread", {"thread_key": thread["thread_key"]}),
                "absent": _call(client, tokens, "get_thread", {"ref": absent}),
                "both": _call(client, tokens, "get_thread", {"ref": item["ref"], "id": item["id"]}),
                "small": _call(client, tokens, "get_thread", {"ref": item["ref"], "max_chars_per_message": 5}),
            }
    finally:
        logging.getLogger().removeHandler(handler)

    assert thread["thread_key"]
    assert {m["folder"] for m in thread["messages"]} == {"inbox", "sent", "archive", "trash"}
    assert [calls[name].get("isError", False) for name in calls] == [False, False, False, True, True, True]
    events = [json.loads(line) for line in handler.lines]
    assert all(set(e) <= allowed_fields(e["event"]) for e in events)
    thread_calls = [e for e in events if e["event"] == "tool_call" and e["tool"] == "get_thread"]
    assert [(e["outcome"], e["accounts"], e["result_count"]) for e in thread_calls] == [
        ("ok", ["icloud"], 4),
        ("ok", ["icloud"], 4),
        ("ok", ["icloud"], 4),
        ("not_found", [], 0),
        ("invalid_argument", [], 0),
        ("invalid_argument", [], 0),
    ]
    forbidden = {absent, thread["thread_key"], item["ref"], item["id"], "@", "imap.example.test", *HISTORY_SENTINELS}
    for message in thread["messages"]:
        forbidden.update(v for v in (message["id"], message["ref"], message["thread_key"]) if v)
    text = "\n".join(handler.lines) + "\n".join(message for _, _, message in handler.raw)
    for value in sorted(forbidden):
        assert value not in text, value


class _SearchMailbox:
    """Adapter stand-in for search_messages: two matches, one page at a time; records nothing it is given."""

    def __init__(self, account: str) -> None:
        self.account = account

    def check(self, deadline: CallDeadline) -> None: ...

    def get_message(self, ref: object, deadline: CallDeadline) -> Any:
        raise ProviderError("not_found")

    def list_messages(self, query: ListQuery, deadline: CallDeadline) -> FolderPage:
        now = datetime.now(UTC)
        found = [
            MailSummary(
                ref=MessageRef(self.account, "INBOX", 7, uid),
                received_at=now - timedelta(minutes=uid),
                unread=True,
                has_attachments=False,
                from_address="sentinel-from@example.test",
                from_name="Sentinel",
                subject="sentinel-subject-9x",
                snippet_text="sentinel-snippet-9x",
                meta=MailMeta(message_id=f"sentinel{uid}-9x@example.test"),
            )
            for uid in (1, 2)
        ]
        found = sorted(found, key=order_key, reverse=True)
        found = [m for m in found if query.position is None or query.position.precedes(*order_key(m))]
        page = found[: query.limit]
        return FolderPage(page, more=len(found) > query.limit, truncated=False, complete=True)


def _search_hub(settings: Settings, secrets_dir: Path) -> Any:
    for ref in ("gmail-username", "gmail-app-password"):
        (secrets_dir / ref).write_text("placeholder")
    configure_logging(settings.log_level)
    return create_app(
        settings,
        load_registry(secrets_dir / "accounts.json"),
        adapters=Adapters(mailbox=lambda account, _dir: _SearchMailbox(account.id)),
    )


def test_search_messages_log_fields_allowed(settings: Settings, secrets_dir: Path, tokens: TokenFactory) -> None:
    """Spec 080 §9.7 for search_messages through the MCP endpoint: a search, a cursor page, a non-ASCII sender and a
    refused query log only allowed fields, one `tool_call` line each, and no query, filter value, cursor, address,
    subject or Message-ID."""
    hub = _search_hub(settings, secrets_dir)
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        with TestClient(hub.public, base_url="https://mcp.furchert.ch") as client:
            first = _call(client, tokens, "search_messages", {"query": "zqxvwordone", "account": "icloud", "limit": 1})
            cursor = first["structuredContent"]["next_cursor"]
            args = {"query": "zqxvwordone", "account": "icloud", "limit": 1, "cursor": cursor}
            calls = {
                "first": first,
                "second": _call(client, tokens, "search_messages", args),
                "sender": _call(client, tokens, "search_messages", {"sender": "zqxmüllerfilter", "account": "gmail"}),
                "refused": _call(client, tokens, "search_messages", {"query": "zqxrefused OR other"}),
            }
    finally:
        logging.getLogger().removeHandler(handler)
    assert cursor
    assert [calls[name].get("isError", False) for name in calls] == [False, False, False, True]
    events = [json.loads(line) for line in handler.lines]
    assert all(set(e) <= allowed_fields(e["event"]) for e in events)
    search_calls = [e for e in events if e["event"] == "tool_call" and e["tool"] == "search_messages"]
    assert [(e["outcome"], e["accounts"], e["result_count"]) for e in search_calls] == [
        ("ok", ["icloud"], 1),
        ("ok", ["icloud"], 1),
        ("ok", ["gmail"], 2),
        ("invalid_argument", [], 0),
    ]
    forbidden = {cursor, "zqxvwordone", "zqxmüllerfilter", "zqxrefused", "sentinel", "example.test"}
    text = "\n".join(handler.lines) + "\n".join(message for _, _, message in handler.raw)
    for value in sorted(forbidden):
        assert value not in text, value


def test_search_logs_no_canary_at_debug(settings: Settings, secrets_dir: Path, tokens: TokenFactory) -> None:
    """SEC-d8 at the tool layer with `LOG_LEVEL=DEBUG` and the production logger configuration: canaries in query,
    sender, recipient, subject and cursor (ASCII and one non-ASCII word) appear in no record, in any encoding,
    neither does an argument digest; the IMAP client loggers stay at WARNING or above (V7)."""
    assert settings.log_level == "DEBUG"
    hub = _search_hub(settings, secrets_dir)
    for name in ("imapclient", "imapclient.imapclient", "imapclient.imaplib"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name
    canaries = ["zqxcanaryquery", "zqxcanarysender", "zqxcanaryrecipient", "zqxcanarysubject", "zqxcanarymüller"]
    arguments = {
        "query": f"{canaries[0]} {canaries[4]}",
        "sender": canaries[1],
        "recipient": canaries[2],
        "subject": canaries[3],
        "account": "icloud",
        "limit": 1,
    }
    handler = Capture()
    logging.getLogger().addHandler(handler)
    try:
        with TestClient(hub.public, base_url="https://mcp.furchert.ch") as client:
            first = _call(client, tokens, "search_messages", arguments)
            cursor = first["structuredContent"]["next_cursor"]
            _call(client, tokens, "search_messages", arguments | {"cursor": cursor})
            _call(client, tokens, "search_messages", arguments | {"query": "zqx:canaryoperator"})
            _call(client, tokens, "search_messages", arguments | {"cursor": "c1.zqxcanarycursor.zqx"})
            _call(client, tokens, "search_messages", arguments | {"sender": "zqxcanary\u0000"})
    finally:
        logging.getLogger().removeHandler(handler)
    digest = argument_digest(
        {n: arguments.get(n) for n in ("account", "query", "sender", "recipient", "subject", "folder", "since")}
    )
    needles = set(canaries) | {"zqxcanaryoperator", "zqxcanarycursor", digest, cursor}
    for canary in list(needles):
        needles.update(
            {
                repr(canary.encode()),
                urllib.parse.quote(canary),
                base64.urlsafe_b64encode(canary.encode()).decode().rstrip("="),
            }
        )
    text = "\n".join(handler.lines) + "\n".join(message for _, _, message in handler.raw)
    assert handler.raw
    assert "zqxcanary" not in text  # the shared prefix: a truncated or escaped print of any canary
    for needle in sorted(needles):
        assert needle not in text, needle
