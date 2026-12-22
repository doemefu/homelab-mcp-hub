"""A summary header block cut at its 64 KiB cap is read the same way by the list tools, `get_message` and `get_thread`
(#55 item 1; spec 080 §5.4 "IMAP headers", T9-X; MF-T9-4), a text part that does not come back counts as not read
(#55 item 2), and pass 1 of the list tools uses no Message-ID or From that its 2 KiB item or the 320-character bound
shortened (#86)."""

import json
import logging
from collections.abc import Iterator
from datetime import timedelta

import pytest

from mcp_hub.providers.base import MAX_HEADER_BYTES, ListQuery, MailDetail, MailSummary, SearchTerms
from mcp_hub.providers.headers import CANDIDATE_HEADER_BYTES, parse_summary_headers, trim_cut
from mcp_hub.providers.imap import MAX_CANDIDATE_FROM_CHARS
from mcp_hub.providers.imap_session import _candidate_headers, summary_headers
from tests.support.imap_fake import PLAIN, FakeImapServer, FakeMessage
from tests.support.imap_threads import NOW, deadline, gmail, icloud, mailbox, mid_ref, thread
from tests.support.logcapture import Capture

PAD_TOKEN = "<r{:05d}@example.test>"


def _block(fields: list[tuple[str, str]], last: tuple[str, str], cut_inside: str) -> bytes:
    """Header lines in this order, padded by a `References` field placed before `last` so that the block reaches the
    cap exactly after `cut_inside` (a prefix of `last`'s value)."""
    lines = "".join(f"{name}: {value}\r\n" for name, value in fields)
    tail = f"{last[0]}: {cut_inside}"
    room = MAX_HEADER_BYTES - len(lines) - len(tail) - len("References: \r\n")
    tokens: list[str] = []
    while room - sum(len(t) + 1 for t in tokens) > 60:
        tokens.append(PAD_TOKEN.format(len(tokens)))
    rest = room - sum(len(t) + 1 for t in tokens)
    tokens.append("<p" + "x" * (rest - len("<p@example.test>")) + "@example.test>")
    block = f"{lines}References: {' '.join(tokens)}\r\n{last[0]}: {last[1]}\r\n\r\n".encode()
    assert block[:MAX_HEADER_BYTES].endswith(tail.encode())
    return block


BASE = [("Subject", "cut"), ("Message-ID", "<m1@example.test>")]
CASES = {
    "to cut inside an angle address": _block(
        [("From", "Sender <sender@example.test>"), *BASE],
        ("To", "a@x.example, Bob <bob@example.test>"),
        "a@x.example, Bob <bob@exa",
    ),
    "to cut inside a plain address list": _block(
        [("From", "Sender <sender@example.test>"), *BASE],
        ("To", "a@x.example, b@y.example, c@z.example"),
        "a@x.example, b@y.example, c@z.ex",
    ),
    "to cut inside a quoted name with @": _block(
        [("From", "Sender <sender@example.test>"), *BASE],
        ("To", 'a@x.example, "c@evil.example" <real@example.test>'),
        'a@x.example, "c@evil.example" <real@exa',
    ),
    "from cut": _block(
        [("To", "a@x.example"), *BASE],
        ("From", "Sender <sender@example.test>"),
        "Sender <sender@exa",
    ),
    "message-id ends at the cap": _block(
        [("From", "Sender <sender@example.test>"), ("To", "a@x.example"), ("Subject", "cut")],
        ("Message-ID", "<m1@example.test>"),
        "<m1@example.test>",
    ),
}


TO = {"to cut inside a plain address list": ("a@x.example", "b@y.example")}


def _server(block: bytes) -> FakeImapServer:
    return icloud(inbox=[FakeMessage(1, NOW - timedelta(minutes=5), headers=block, text=b"Hello")])


def _list_item(block: bytes) -> MailSummary:
    server = _server(block)
    page = mailbox(server).list_messages(ListQuery("inbox", NOW - timedelta(days=1), False, None, 50), deadline(server))
    [item] = page.items
    return item


def _shape(item: MailSummary | MailDetail) -> tuple[object, ...]:
    meta = item.meta
    return (item.from_address, tuple(item.to_addresses), meta.message_id, meta.references, meta.thread)


@pytest.mark.parametrize("case", list(CASES))
def test_list_and_get_message_read_a_cut_block_alike(case: str) -> None:
    block = CASES[case]
    server = _server(block)
    detail = mailbox(server).get_message(mid_ref(server, "INBOX", 1, 7), deadline(server))
    item = _list_item(block)
    assert _shape(item) == _shape(detail)
    assert item.from_address == (None if case == "from cut" else "sender@example.test")
    assert item.to_addresses == TO.get(case, ("a@x.example",))
    assert item.meta.message_id == (None if case == "message-id ends at the cap" else "m1@example.test")


@pytest.mark.parametrize("case", [c for c in CASES if c != "message-id ends at the cap"])
def test_get_thread_reads_a_cut_block_like_the_list(case: str) -> None:
    block = CASES[case]
    server = _server(block)
    page = thread(server, seed=mid_ref(server, "INBOX", 1, 7))
    [member] = page.members
    assert _shape(member.summary) == _shape(_list_item(block))


def test_cut_fields_keep_only_what_ended_before_the_cut() -> None:
    to = summary_headers(CASES["to cut inside an angle address"][:MAX_HEADER_BYTES])
    assert to.to == ("a@x.example",)  # neither `Bob` nor a shortened `bob@exa`
    quoted = summary_headers(CASES["to cut inside a quoted name with @"][:MAX_HEADER_BYTES])
    assert quoted.to == ("a@x.example",)  # the quoted name is no address
    sender = summary_headers(CASES["from cut"][:MAX_HEADER_BYTES])
    assert (sender.from_address, sender.from_name) == (None, None)
    mid = summary_headers(CASES["message-id ends at the cap"][:MAX_HEADER_BYTES])
    assert (mid.message_id, mid.root) == (None, "r00000@example.test")


def test_message_id_at_the_cap_also_drops_its_own_root() -> None:
    tail = "\r\nMessage-ID: <m1@example.test>"
    head = "From: s@example.test\r\nSubject: "
    block = (head + "s" * (MAX_HEADER_BYTES - len(head) - len(tail)) + tail).encode()
    assert len(block) == MAX_HEADER_BYTES
    assert parse_summary_headers(trim_cut(block)).root is not None  # the id is its own root before the rule
    parsed = summary_headers(block)
    assert (parsed.message_id, parsed.root) == (None, None)


def test_uncut_block_is_parsed_unchanged() -> None:
    block = b"From: Sender <sender@example.test>\r\nTo: a@x.example, root\r\nMessage-ID: <m1@example.test>\r\n\r\n"
    assert summary_headers(block) == parse_summary_headers(block)


@pytest.fixture
def provider_log() -> Iterator[Capture]:
    handler = Capture()
    logger = logging.getLogger("mcp_hub.providers")
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)


BIG_PLAIN = (*PLAIN[:6], 300_000, *PLAIN[7:])  # a text part above the 256 KiB fetch cap


@pytest.mark.parametrize("structure", [PLAIN, BIG_PLAIN], ids=["small", "above-cap"])
def test_get_message_body_not_returned_counts_as_not_read(structure: object, provider_log: Capture) -> None:
    message = FakeMessage(1, NOW - timedelta(minutes=5), headers=b"Subject: s\r\n\r\n", bodystructure=structure)
    message.text = None  # type: ignore[assignment]  # FakeMessage.text is bytes; None makes the fake answer NIL
    server = icloud(inbox=[message])
    detail = mailbox(server).get_message(mid_ref(server, "INBOX", 1, 7), deadline(server))
    assert (detail.body_text, detail.body_source, detail.body_cut) == ("", "none", False)
    lines = [json.loads(line) for line in provider_log.lines]
    assert [(line["event"], line["exception"]) for line in lines] == [("item_degraded", "BodyNotReturned")]


def test_get_message_empty_body_is_read() -> None:
    message = FakeMessage(1, NOW - timedelta(minutes=5), headers=b"Subject: s\r\n\r\n", text=b"")
    server = icloud(inbox=[message])
    detail = mailbox(server).get_message(mid_ref(server, "INBOX", 1, 7), deadline(server))
    assert (detail.body_text, detail.body_source) == ("", "text/plain")


def test_get_thread_body_not_returned_is_omitted() -> None:
    message = FakeMessage(1, NOW - timedelta(minutes=5), headers=b"Subject: s\r\nMessage-ID: <m1@example.test>\r\n\r\n")
    message.text = None  # type: ignore[assignment]  # FakeMessage.text is bytes; None makes the fake answer NIL
    server = icloud(inbox=[message])
    page = thread(server, seed=mid_ref(server, "INBOX", 1, 7))
    [member] = page.members
    assert (member.body.text, member.body.source, member.body.omitted) == ("", "none", True)
    assert page.truncated


# --- pass 1 of the list tools: the 2 KiB candidate item (#86) -----------------------------------------------------

SENDER = "Sender <sender@example.test>"
OWNER = "owner@example.org"  # the own address of `mailbox`


def _at_cap(template: str) -> bytes:
    """Header lines in which `~` is padding and `|` the end of the 2 KiB candidate item."""
    head, tail = template.split("|")
    head = head.replace("~", "p" * (CANDIDATE_HEADER_BYTES - len(head) + 1))
    assert len(head) == CANDIDATE_HEADER_BYTES
    return (head + tail).encode()


def _pass_one(block: bytes, cap: int | None = CANDIDATE_HEADER_BYTES) -> tuple[str | None, str | None]:
    row: dict[bytes, object] = {b"BODY[HEADER.FIELDS (MESSAGE-ID FROM)]<0>": block[:CANDIDATE_HEADER_BYTES]}
    return _candidate_headers(row, cap=cap)


CUT_BLOCKS: dict[str, tuple[str, tuple[str | None, str | None]]] = {
    "message-id cut in brackets": (
        f"From: {SENDER}\r\nMessage-ID: (~) <m1@exam|ple.test>\r\n\r\n",
        (None, "sender@example.test"),
    ),
    "bare message-id cut": (
        f"From: {SENDER}\r\nMessage-ID: (~) m1@exam|ple.test\r\n\r\n",
        (None, "sender@example.test"),
    ),
    "message-id past the cut": (
        f"From: (~) {SENDER}\r\nMess|age-ID: <m1@example.test>\r\n\r\n",
        (None, "sender@example.test"),
    ),
    "cut right after the from line": (  # a folded line may follow: nothing shows that the From ended
        f"From: (~) {SENDER}\r\n|Message-ID: <m1@example.test>\r\n\r\n",
        (None, None),
    ),
    "from cut in an angle address": (
        f"Message-ID: <m1@example.test>\r\nFrom: (~) Sender <{OWNER}|.evil.example>\r\n\r\n",
        (None, None),
    ),
    "from cut in a plain address": (
        f"Message-ID: <m1@example.test>\r\nFrom: (~) {OWNER}|.evil.example\r\n\r\n",
        (None, None),
    ),
    "from cut after a quoted name with @": (
        f'Message-ID: <m1@example.test>\r\nFrom: (~) "{OWNER}" <evil@ev|il.example>\r\n\r\n',
        (None, None),
    ),
    "from past the cut": (
        "Message-ID: (~) <m1@example.test>\r\nFr|om: sender@example.test\r\n\r\n",
        (None, None),
    ),
    "bare LF before a cut from": (
        f'Message-ID: <m1@example.test> (~)\nFrom: "{OWNER}" <evil@ev|il.example>\r\n\r\n',
        (None, None),
    ),
    "bare CR before a cut from": (
        f'Message-ID: <m1@example.test> (~)\rFrom: "{OWNER}" <evil@ev|il.example>\r\n\r\n',
        (None, None),
    ),
    "from ended without an address": (
        "From: \r\nMessage-ID: <m1@example.test> (~)\r\n\r\n|",
        ("m1@example.test", None),
    ),
    "both ended": (
        f"From: {SENDER}\r\nMessage-ID: <m1@example.test> (~)\r\n\r\n|",
        ("m1@example.test", "sender@example.test"),
    ),
}


@pytest.mark.parametrize("case", list(CUT_BLOCKS))
def test_candidate_block_at_the_cap_keeps_only_what_ended(case: str) -> None:
    template, expected = CUT_BLOCKS[case]
    assert _pass_one(_at_cap(template)) == expected


def test_candidate_block_below_the_cap_is_parsed_unchanged() -> None:
    block = _at_cap(CUT_BLOCKS["both ended"][0]).replace(b"pp", b"p", 1)
    assert len(block) == CANDIDATE_HEADER_BYTES - 1
    assert _pass_one(block) == _pass_one(block, cap=None) == ("m1@example.test", "sender@example.test")


def test_candidate_headers_without_a_cap_leave_the_cut_to_the_caller() -> None:
    """`locate` and `get_message_status` check the cut themselves, with their own cap."""
    bare = _at_cap(CUT_BLOCKS["bare message-id cut"][0])
    assert _pass_one(bare, cap=None) == ("m1@exam", "sender@example.test")


def _mail(uid: int, minutes: int, headers: bytes, *labels: bytes) -> FakeMessage:
    return FakeMessage(uid, NOW - timedelta(minutes=minutes), headers=headers, text=b"Hello", labels=labels)


def _listed(
    server: FakeImapServer, folder: str = "all", direction: str | None = None, search: SearchTerms | None = None
) -> list[tuple[str, int, str]]:
    """(mailbox, UID, direction) of the items."""
    query = ListQuery(folder, NOW - timedelta(days=1), False, direction, 50, None, search)  # type: ignore[arg-type]
    page = mailbox(server).list_messages(query, deadline(server))
    return [(i.ref.folder, i.ref.uid, i.meta.direction) for i in page.items]


LONG = "owner+" + "p" * (MAX_CANDIDATE_FROM_CHARS - len("owner+@example.org")) + "@example.org"  # exactly the bound


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            _at_cap(f"From: {SENDER}\r\nMessage-ID: (~) m1@exam|ple.test\r\n\r\n"),
            _at_cap(f"From: {SENDER}\r\nMessage-ID: (~) m1@exam|ine.test\r\n\r\n"),
        ),
        (
            _at_cap("Message-ID: <m1@example.test>\r\nFrom: (~) a@exam|ple.test\r\n\r\n"),
            _at_cap("Message-ID: <m1@example.test>\r\nFrom: (~) a@exam|ine.test\r\n\r\n"),
        ),
        (
            f"Message-ID: <m1@example.test>\r\nFrom: {LONG}.a.example\r\n\r\n".encode(),
            f"Message-ID: <m1@example.test>\r\nFrom: {LONG}.b.example\r\n\r\n".encode(),
        ),
    ],
    ids=["message-id cut", "from cut", "from above 320 characters"],
)
def test_all_never_merges_on_a_shortened_key(first: bytes, second: bytes) -> None:
    server = icloud(inbox=[_mail(1, 5, first)], archive=[_mail(11, 6, second)])
    assert _listed(server) == [("INBOX", 1, "incoming"), ("Archive", 11, "incoming")]


def test_all_lists_an_inbox_and_a_sent_copy_with_a_cut_from_twice() -> None:
    """Accepted: a visible duplicate. Both items carry the same Message-ID, so a consumer can recognise the pair."""
    block = _at_cap("Message-ID: <m1@example.test>\r\nFrom: (~) Sender <s@example|.test>\r\n\r\n")
    server = icloud(inbox=[_mail(1, 5, block)], sent=[_mail(21, 6, block)])
    query = ListQuery("all", NOW - timedelta(days=1), False, None, 50)
    items = mailbox(server).list_messages(query, deadline(server)).items
    assert [(i.meta.folder, i.meta.direction) for i in items] == [("inbox", "incoming"), ("sent", "outgoing")]
    assert [i.meta.message_id for i in items] == ["m1@example.test"] * 2


def test_all_still_merges_complete_copies_at_the_cap() -> None:
    block = _at_cap(CUT_BLOCKS["both ended"][0])
    server = icloud(inbox=[_mail(1, 5, block)], sent=[_mail(21, 6, block)])
    assert _listed(server) == [("Sent Messages", 21, "outgoing")]


@pytest.mark.parametrize(
    "headers",
    [_at_cap(f"From: (~) {OWNER}|.evil.example\r\n\r\n"), f"From: {LONG}.evil.example\r\n\r\n".encode()],
    ids=["cut after the own address", "above 320 characters"],
)
@pytest.mark.parametrize("folder", ["inbox", "all"])
def test_a_shortened_from_is_never_the_owner(folder: str, headers: bytes) -> None:
    found = {d: _listed(icloud(inbox=[_mail(1, 5, headers)]), folder, d) for d in ("incoming", "outgoing")}
    assert found == {"incoming": [("INBOX", 1, "incoming")], "outgoing": []}


def test_search_uses_the_same_rule() -> None:
    headers = _at_cap(f"From: (~) {OWNER}|.evil.example\r\nSubject: report\r\n\r\n")
    server = icloud(inbox=[_mail(1, 5, headers)])
    found = _listed(server, "inbox", "incoming", SearchTerms((), None, None, "report"))
    assert found == [("INBOX", 1, "incoming")]


def test_gmail_label_decides_when_the_from_is_unknown() -> None:
    block = _at_cap(f"From: (~) Owner <{OWNER}|>\r\n\r\n")
    server = gmail(all_mail=[_mail(1, 5, block, b"\\Sent"), _mail(2, 6, block, b"\\Inbox")])
    assert [uid for _, uid, _ in _listed(server, "all", "outgoing")] == [1]


def test_gmail_without_all_mail_lists_self_sent_mail_once() -> None:
    block = _at_cap(f"Message-ID: <m1@example.test>\r\nFrom: (~) Owner <{OWNER}|>\r\n\r\n")
    copy = (b"\\Inbox", b"\\Sent")
    server = gmail(inbox=[_mail(1, 5, block, *copy)], sent=[_mail(21, 5, block, *copy)], with_all=False)
    assert [(folder, uid) for folder, uid, _ in _listed(server)] == [("INBOX", 1)]
