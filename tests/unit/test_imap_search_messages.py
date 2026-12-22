"""IMAP `search_messages` on the list pipeline: value keys, cause -> reason table, cursor keys (spec 080 §5.2, §5.5;
WP13d T4)."""

from collections.abc import Sequence
from datetime import timedelta

import pytest

import mcp_hub.providers.imap as imap
from mcp_hub.cursors import Position
from mcp_hub.providers.base import FolderPage, ListQuery, ProviderError, SearchTerms
from mcp_hub.providers.imap_guard import MAX_EXAMINE_NAME_CHARS
from mcp_hub.providers.imap_session import MAX_SEARCH_CANDIDATES
from tests.support.imap_fake import FakeImapServer, FakeMessage
from tests.unit import test_imap_gmail as g
from tests.unit import test_imap_list_messages as lm

NOW, SINCE, OWN = lm.NOW, lm.SINCE, lm.OWN
BASE = b"NOT DRAFT SINCE 19-Oct-2026"
SENDER = "Alice <alice@example.org>"


def terms(*words: str, sender: str | None = None, subject: str | None = None) -> SearchTerms:
    return SearchTerms(words=words, sender=sender, recipient=None, subject=subject)


def squery(
    search: SearchTerms | None = None,
    folder: str = "inbox",
    *,
    position: Position | None = None,
    unread_only: bool = False,
    direction: str | None = None,
    limit: int = 20,
) -> ListQuery:
    return ListQuery(
        folder,  # type: ignore[arg-type]
        SINCE,
        unread_only,
        direction,  # type: ignore[arg-type]
        limit,
        position,
        search if search is not None else terms("rechnung"),
    )


def hit(uid: int, minutes_ago: float = 5, subject: str = "Rechnung", **h: str) -> FakeMessage:
    return lm.msg(uid, minutes_ago, subject, sender=h.pop("sender", SENDER), **h)


def three(**kw: Sequence[FakeMessage]) -> FakeImapServer:
    return lm.icloud(**kw)


def search_args(server: FakeImapServer) -> list[object]:
    return lm.searches(server)


def refuse_nth(server: FakeImapServer, command: str, n: int) -> None:
    """The n-th `command` (1-based) of the call is answered NO."""
    original = server.run
    count = {"n": 0}

    def run_command(name: str, argument: object = None) -> None:
        if name == command:
            count["n"] += 1
            if count["n"] == n:
                server.fail[command] = server.no(command)
        original(name, argument)

    server.run = run_command  # type: ignore[method-assign]


# --- criteria on the wire -----------------------------------------------------------------------------------------


def test_search_inbox_criteria_bytes() -> None:
    server = three(inbox=[hit(1)])
    page = lm.run(server, squery(terms("rechnung", sender="example.org")))
    assert search_args(server) == [BASE + b' TEXT "rechnung" FROM "example.org"']
    assert [item.ref.uid for item in page.items] == [1]


def test_search_unread_window_keys_come_first() -> None:
    server = three(inbox=[hit(1)])
    lm.run(server, squery(terms("rechnung", subject="oktober"), unread_only=True))
    assert search_args(server) == [b'NOT DRAFT UNSEEN SINCE 19-Oct-2026 TEXT "rechnung" SUBJECT "oktober"']


def test_search_non_ascii_uses_literal_path() -> None:
    server = three(inbox=[hit(1, sender="Müller <m@example.org>")])
    page = lm.run(server, squery(terms("Müller")))
    assert search_args(server) == [[b"CHARSET", b"UTF-8", BASE, b"TEXT", "Müller".encode()]]
    assert [item.ref.uid for item in page.items] == [1]


def test_search_non_ascii_value_with_spaces_stays_one_literal() -> None:
    """T4-I1: a literal with a space is one value, not two tokens."""
    server = three(
        inbox=[lm.msg(1, 5, "Gr\u00fcsse aus Bern", sender=SENDER), lm.msg(2, 6, "Gr\u00fcsse", sender=SENDER)]
    )
    page = lm.run(server, squery(terms("rechnung", subject="Gr\u00fcsse aus")))
    assert search_args(server) == [
        [b"CHARSET", b"UTF-8", BASE, b"TEXT", b'"rechnung"', b"SUBJECT", "Gr\u00fcsse aus".encode()]
    ]
    assert page.complete is True


def test_search_soft_stop_on_the_literal_path() -> None:
    """T4-m3: a stop before the second folder's literal SEARCH keeps the page empty and `time_limit`."""
    _, page = lm.soft_stop_before(three_search, squery(terms("M\u00fcller"), folder="all"), second_search)
    assert (page.items, page.truncated, page.complete) == ([], True, False)
    assert (page.incomplete, page.refused_only) == ({"time_limit"}, False)


def test_search_without_terms_sends_the_list_criteria() -> None:
    server = three(inbox=[hit(1)])
    lm.run(server, lm.query())
    assert search_args(server) == [BASE]


def test_search_empty_value_reaches_the_guard_and_sends_nothing() -> None:
    """MF-T1-3: the adapter never relies on `SearchTerms` being non-empty; the guard refuses an empty value."""
    bad = object.__new__(SearchTerms)  # the constructor refuses "": hand-built
    for name, value in (("words", ("",)), ("sender", None), ("recipient", None), ("subject", None)):
        object.__setattr__(bad, name, value)
    server = three(inbox=[hit(1)])
    with pytest.raises(ProviderError) as info:
        lm.run(server, squery(bad))
    assert (info.value.code, info.value.cause) == ("upstream_error", "ImapCommandRefused")
    assert "UID SEARCH" not in lm.names(server)


def test_search_all_non_gmail_three_folders_dedup_hits_only() -> None:
    """MF-D6: the inbox copy hits, the sent copy of the same message does not; one item, the inbox copy."""
    mid = "<m1@example.org>"
    inbox_copy = hit(1, message_id=mid)
    sent_copy = lm.msg(21, 5, "Nothing", sender=SENDER, message_id=mid, text=b"unrelated")
    server = three(inbox=[inbox_copy], sent=[sent_copy])
    page = lm.run(server, squery(folder="all"))
    assert [(i.ref.uid, i.meta.folder, i.meta.direction) for i in page.items] == [(1, "inbox", "incoming")]
    assert len(search_args(server)) == 3
    own = lm.run(
        three(inbox=[hit(1, message_id=mid)], sent=[sent_copy]),
        squery(folder="all"),
        own=frozenset({"alice@example.org"}),
    )
    assert [(i.ref.uid, i.meta.folder, i.meta.direction) for i in own.items] == [(1, "inbox", "outgoing")]


def gmail_server() -> FakeImapServer:
    return g.gmail(
        inbox=[g.gm(1, 5, "Rechnung", g.INBOX_L)],
        all_mail=[g.gm(2, 6, "Rechnung", g.INBOX_L), g.gm(3, 7, "Rechnung", g.SENT_L), g.gm(4, 8, "Rechnung")],
        sent=[g.gm(5, 9, "Rechnung", g.SENT_L)],
        trash=[g.gm(6, 10, "Rechnung")],
    )


def glist(folder: str) -> ListQuery:
    return ListQuery(folder, SINCE, False, None, 20)  # type: ignore[arg-type]


@pytest.mark.parametrize("folder", g.FOLDER_VALUES)
def test_search_gmail_all_mail_label_keys(folder: str) -> None:
    """The value keys follow the label keys of the list criteria, unchanged (sent, archive, all, trash, inbox)."""
    plain = gmail_server()
    g.run(plain, glist(folder))
    server = gmail_server()
    g.run(server, ListQuery(folder, SINCE, False, None, 20, None, terms("rechnung", sender="example")))  # type: ignore[arg-type]
    assert search_args(server) == [b'%b TEXT "rechnung" FROM "example"' % a for a in g.searches(plain)]  # type: ignore[misc]


def test_search_gmail_label_keys_literal_bytes() -> None:
    server = gmail_server()
    g.run(server, ListQuery("sent", SINCE, False, None, 20, None, terms("rechnung")))
    assert search_args(server) == [g.SENT_KEYS + b' TEXT "rechnung"']
    server = gmail_server()
    g.run(server, ListQuery("archive", SINCE, False, None, 20, None, terms("rechnung")))
    assert search_args(server) == [g.ARCHIVE_KEYS + b' TEXT "rechnung"']


@pytest.mark.parametrize("folder", ["sent", "archive", "all", "trash"])
def test_search_gmail_without_all(folder: str) -> None:
    plain = g.gmail(with_all=False, inbox=[g.gm(1, 5, "Rechnung", g.INBOX_L)], sent=[g.gm(5, 9, "Rechnung", g.SENT_L)])
    g.run(plain, glist(folder))
    server = g.gmail(with_all=False, inbox=[g.gm(1, 5, "Rechnung", g.INBOX_L)], sent=[g.gm(5, 9, "Rechnung", g.SENT_L)])
    page = g.run(server, ListQuery(folder, SINCE, False, None, 20, None, terms("rechnung")))  # type: ignore[arg-type]
    assert search_args(server) == [b'%b TEXT "rechnung"' % a for a in g.searches(plain)]  # type: ignore[misc]
    assert page.complete is True


def test_search_cursor_page_before_key() -> None:
    """S-a: a plan searched alone gets `BEFORE`; the merged `all` searches the whole window again (no `BEFORE`)."""
    position = Position(int((NOW - timedelta(minutes=5)).timestamp()), "k" * 16)
    server = three(inbox=[hit(1, 60)])
    lm.run(server, squery(position=position))
    assert search_args(server) == [BASE + b' BEFORE 23-Oct-2026 TEXT "rechnung"']
    merged = three(inbox=[hit(1, 60)])
    lm.run(merged, squery(folder="all", position=position))
    assert search_args(merged) == [BASE + b' TEXT "rechnung"'] * 3


def test_server_word_match_hit_is_kept() -> None:
    """The hub does not re-check a server hit: the word is far beyond the snippet, in no header, and kept."""
    server = three(inbox=[lm.msg(1, 5, "Hello", text=b"x" * 6000 + b" rechnung ")])
    server.word_match = True
    page = lm.run(server, squery())
    assert [item.ref.uid for item in page.items] == [1]


# --- the list tools' bytes did not move ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("inbox", [BASE]),
        ("sent", [BASE]),
        ("archive", [BASE]),
        ("trash", [BASE]),
        ("all", [BASE] * 3),
    ],
)
def test_list_messages_wire_unchanged(folder: str, expected: list[bytes]) -> None:
    server = three(inbox=[lm.msg(1, 5, "a")], sent=[lm.msg(21, 6, "b")], archive=[lm.msg(11, 7, "c")])
    lm.run(server, lm.query(folder))
    assert search_args(server) == expected


@pytest.mark.parametrize(
    ("folder", "expected"),
    [("sent", g.SENT_KEYS), ("archive", g.ARCHIVE_KEYS)],
)
def test_list_messages_wire_unchanged_gmail(folder: str, expected: bytes) -> None:
    server = gmail_server()
    g.run(server, glist(folder))
    assert search_args(server) == [expected]


# --- cause -> reason ---------------------------------------------------------------------------------------------


def test_search_badcharset_folder_incomplete() -> None:
    server = three(inbox=[hit(1)], sent=[hit(21, 6)], archive=[hit(11, 7)])
    refuse_nth(server, "UID SEARCH", 1)
    page = lm.run(server, squery(folder="all"))
    assert sorted(item.ref.uid for item in page.items) == [11, 21]  # the other folders were searched
    assert (page.complete, page.truncated) == (False, True)
    assert page.incomplete == {"search_refused"}
    assert page.refused_only is True
    assert len(search_args(server)) == 3


def test_reason_search_no_after_the_literal() -> None:
    """`NO [BADCHARSET]` after a literal: every folder is refused, nothing is an account error."""
    server = three(inbox=[hit(1, sender="Müller <m@example.org>")])
    server.badcharset = True
    page = lm.run(server, squery(terms("Müller"), folder="all"))
    assert (page.items, page.complete, page.truncated) == ([], False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


def test_reason_examine_no_pass_one() -> None:
    server = three(inbox=[hit(1)])
    server.fail["EXAMINE"] = server.no("EXAMINE")
    page = lm.run(server, squery())
    assert (page.items, page.complete, page.truncated) == ([], False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


def test_reason_missing_uidvalidity() -> None:
    server = three(inbox=[hit(1)], sent=[hit(2, 6)])
    server.folders[1].uidvalidity = None
    page = lm.run(server, squery(folder="all"))
    assert [item.ref.uid for item in page.items] == [1]
    assert (page.complete, page.truncated) == (False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


def test_reason_mailbox_name_over_1000() -> None:
    server = three(sent=[hit(5, 30)], sent_name="S" * (MAX_EXAMINE_NAME_CHARS + 1))
    page = lm.run(server, squery(folder="sent"))
    assert "EXAMINE" not in lm.names(server)
    assert (page.items, page.complete, page.truncated) == ([], False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


def test_search_cap_5000_result_cap() -> None:
    count = MAX_SEARCH_CANDIDATES + 3
    inbox = [
        FakeMessage(u, NOW - timedelta(seconds=count - u + 1), headers=lm.hdr("Rechnung")) for u in range(1, count + 1)
    ]
    page = lm.run(three(inbox=inbox), squery(limit=3))
    assert (page.more, page.truncated, page.complete) == (True, True, True)
    assert (page.incomplete, page.refused_only) == ({"result_cap"}, False)


def three_search() -> FakeImapServer:
    return three(inbox=[hit(1, 5), hit(2, 50)], archive=[hit(11, 10)], sent=[hit(21, 20)])


def second_search(commands: lm.Commands) -> int:
    return lm.nth(commands, lambda name, _: name == "UID SEARCH", 2)


def test_search_soft_stop_between_folders_time_limit() -> None:
    _, page = lm.soft_stop_before(three_search, squery(folder="all"), second_search)
    assert (page.items, page.truncated, page.complete) == ([], True, False)
    assert (page.incomplete, page.refused_only) == ({"time_limit"}, False)


@pytest.mark.parametrize("command", ["LOGIN", "CAPABILITY"])
def test_reason_soft_stop_at_login(command: str) -> None:
    _, page = lm.soft_stop_before(three_search, squery(folder="all"), lambda c: lm.nth(c, lambda n, _: n == command))
    assert (page.items, page.truncated, page.complete) == ([], True, False)
    assert page.incomplete == {"time_limit"}


def test_soft_stop_keeps_collected_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `result_cap` folder first, then the soft stop before the next folder: both reasons survive the stop."""
    monkeypatch.setattr(imap, "MAX_SEARCH_CANDIDATES", 1)
    _, page = lm.soft_stop_before(three_search, squery(folder="all"), second_search)
    assert page.incomplete == {"result_cap", "time_limit"}
    assert page.refused_only is False


def test_soft_stop_after_a_refusal_is_not_refused_only() -> None:
    def build() -> FakeImapServer:
        server = three_search()
        server.fail["EXAMINE"] = server.no("EXAMINE")
        return server

    _, page = lm.soft_stop_before(build, squery(folder="all"), second_search)
    assert page.incomplete == {"search_refused", "time_limit"}
    assert page.refused_only is False


def test_reason_soft_stop_in_pass_two() -> None:
    def snippet_fetch(commands: lm.Commands) -> int:
        return lm.nth(commands, lambda n, a: n == "UID FETCH" and "BODY.PEEK[1]<0.4096>" in a[1])  # type: ignore[index]

    _, page = lm.soft_stop_before(lambda: three(inbox=[hit(1)]), squery(), snippet_fetch)
    assert [(item.subject, item.snippet_text) for item in page.items] == [("Rechnung", "")]  # read, no snippet
    assert (page.truncated, page.complete) == (True, False)
    assert (page.incomplete, page.refused_only) == ({"time_limit"}, False)


def pass_two_loss(kind: str) -> FolderPage:
    server = three(inbox=[hit(1)], archive=[hit(11, 10)], sent=[hit(21, 20)])
    original = server.run
    count = {"examine": 0}

    def run_command(command: str, argument: object = None) -> None:
        if command == "EXAMINE":
            count["examine"] += 1
            if count["examine"] == 4:  # the first EXAMINE of pass 2 (three folders in pass 1)
                if kind == "examine_no":
                    server.fail["EXAMINE"] = server.no("EXAMINE")
                elif kind == "validity":
                    server.folders[0].uidvalidity = 99
        elif kind == "fetch_no" and command == "UID FETCH" and lm.SUMMARY_HEADER_ITEM in argument[1]:  # type: ignore[index]
            server.fail["UID FETCH"] = server.no("UID FETCH")
        original(command, argument)

    server.run = run_command  # type: ignore[method-assign]
    return lm.run(server, squery(folder="all"))


@pytest.mark.parametrize("kind", ["examine_no", "validity", "fetch_no"])
def test_pass2_losses_changed_during_call(kind: str) -> None:
    page = pass_two_loss(kind)
    assert (page.complete, page.truncated) == (False, True)
    assert (page.incomplete, page.refused_only) == ({"changed_during_call"}, False)


def test_pass2_row_expunged_changed_during_call() -> None:
    """A chosen UID the summary FETCH does not return (expunged between the passes) is a loss too."""
    server = three(inbox=[hit(1), hit(2, 6)])
    original = server.run

    def run_command(command: str, argument: object = None) -> None:
        if command == "UID FETCH" and lm.SUMMARY_HEADER_ITEM in argument[1]:  # type: ignore[index]
            del server.folders[0].messages[2]
        original(command, argument)

    server.run = run_command  # type: ignore[method-assign]
    page = lm.run(server, squery())
    assert [item.ref.uid for item in page.items] == [1]
    assert page.incomplete == {"changed_during_call"}
    assert page.refused_only is False


def candidate_fetch_loss(kind: str, *, search: bool) -> FolderPage:
    server = three(inbox=[hit(1), hit(2, 6)])
    original = server.run

    def run_command(command: str, argument: object = None) -> None:
        if command == "UID FETCH" and argument[1] == lm.CANDIDATE:  # type: ignore[index]
            if kind == "fetch_no":
                server.fail["UID FETCH"] = server.no("UID FETCH")
            else:
                del server.folders[0].messages[2]
        original(command, argument)

    server.run = run_command  # type: ignore[method-assign]
    return lm.run(server, squery() if search else lm.query())


@pytest.mark.parametrize("kind", ["fetch_no", "missing_uid"])
def test_pass1_candidate_fetch_loss_is_changed_during_call(kind: str) -> None:
    """A search hit that the pass-1 candidate FETCH does not return is a loss (WP13d, D85), never a quiet drop."""
    page = candidate_fetch_loss(kind, search=True)
    assert (page.complete, page.truncated) == (False, True)
    assert (page.incomplete, page.refused_only) == ({"changed_during_call"}, False)


@pytest.mark.parametrize("kind", ["fetch_no", "missing_uid"])
def test_pass1_candidate_fetch_loss_keeps_the_list_tools_unchanged(kind: str) -> None:
    page = candidate_fetch_loss(kind, search=False)
    assert (page.complete, page.truncated, page.incomplete) == (True, False, frozenset())


def test_list_page_truncated_is_unchanged_by_a_refusal() -> None:
    """The list tools keep their flags: a refused folder is `complete=False` only (reasons are set, unused)."""
    server = three(inbox=[lm.msg(1, 5, "a")])
    server.fail["UID SEARCH"] = server.no("UID SEARCH")
    page = lm.run(server, lm.query())
    assert (page.items, page.complete, page.truncated) == ([], False, False)
    assert page.incomplete == {"search_refused"}


# --- Gmail TEXT allowlist (Q-a): a leading `-` inside a quoted TEXT value negates on Gmail ----------------------


def gmail_inbox(search: SearchTerms) -> tuple[FakeImapServer, FolderPage]:
    server = gmail_server()
    page = g.run(server, ListQuery("inbox", SINCE, False, None, 20, None, search))
    return server, page


GMAIL_INBOX = b"NOT DRAFT SINCE 19-Oct-2026"


def test_gmail_text_word_never_reaches_the_wire_with_a_leading_minus() -> None:
    server, _ = gmail_inbox(terms("-rechnung"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "rechnung"']
    server, _ = gmail_inbox(terms("--rechnung", "-.x"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "rechnung" TEXT "x"']


def test_gmail_text_word_is_sanitised_like_graph() -> None:
    server, _ = gmail_inbox(terms("C++", "Foo.Bar@Example.org"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "c" TEXT "foo.bar@example.org"']


def test_gmail_word_with_two_tokens_is_one_text_value() -> None:
    server, _ = gmail_inbox(terms("foo/bar", "BAR"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "foo bar" TEXT "bar"']


def test_gmail_word_without_a_token_is_dropped() -> None:
    server, _ = gmail_inbox(terms("+++", "rechnung", "-.-"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "rechnung"']


def test_gmail_dropped_words_with_a_filter_search_by_the_filter() -> None:
    server, page = gmail_inbox(SearchTerms(words=("+++",), sender="Alice", recipient=None, subject=None))
    assert search_args(server) == [GMAIL_INBOX + b' FROM "Alice"']
    assert page.complete is True


def test_gmail_umlaut_word_stays_a_literal_after_sanitising() -> None:
    server, _ = gmail_inbox(terms("-M\u00fcller"))
    assert search_args(server) == [[b"CHARSET", b"UTF-8", GMAIL_INBOX, b"TEXT", "m\u00fcller".encode()]]


def test_gmail_sender_recipient_subject_values_stay_as_given() -> None:
    server, _ = gmail_inbox(SearchTerms(words=("-x",), sender="-Alice", recipient="Bob-", subject="-C++"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "x" FROM "-Alice" TO "Bob-" SUBJECT "-C++"']


@pytest.mark.parametrize("with_all", [True, False])
@pytest.mark.parametrize("folder", g.FOLDER_VALUES)
def test_gmail_dropped_word_leaves_every_folder_complete(folder: str, with_all: bool) -> None:
    """#73 G6: in every folder the dropped word is not sent, the others are neutralised, and the page is complete with
    no reason, so the tool adds no `incomplete_accounts` entry for a dropped word."""

    def server() -> FakeImapServer:
        if with_all:
            return gmail_server()
        return g.gmail(with_all=False, inbox=[g.gm(1, 5, "Rechnung", g.INBOX_L)], sent=[g.gm(5, 9, "x", g.SENT_L)])

    plain, searched = server(), server()
    g.run(plain, glist(folder))
    search = terms("+++", "Rechnung", "OR", "{5}", "in:x")
    page = g.run(searched, ListQuery(folder, SINCE, False, None, 20, None, search))  # type: ignore[arg-type]
    keys = b' TEXT "rechnung" TEXT "or" TEXT "5" TEXT "in x"'
    assert search_args(searched) == [b"%b%b" % (a, keys) for a in g.searches(plain)]  # type: ignore[misc]
    assert bool(search_args(searched)) is (with_all or folder != "archive")  # no All Mail, no archive to search
    assert (page.complete, page.truncated, page.incomplete) == (True, False, frozenset())


@pytest.mark.parametrize("folder", g.FOLDER_VALUES)
def test_gmail_dropped_word_still_finds_the_message(folder: str) -> None:
    page = g.run(gmail_server(), ListQuery(folder, SINCE, False, None, 20, None, terms("+++", "rechnung")))  # type: ignore[arg-type]
    assert page.items
    assert (page.complete, page.incomplete) == (True, frozenset())


@pytest.mark.parametrize("folder", ["sent", "archive", "all", "trash"])
def test_gmail_no_token_and_no_filter_refuses_every_folder(folder: str) -> None:
    server = gmail_server()
    page = g.run(server, ListQuery(folder, SINCE, False, None, 20, None, terms("+++", "{}")))  # type: ignore[arg-type]
    assert search_args(server) == []
    assert (page.items, page.complete, page.truncated) == ([], False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


@pytest.mark.parametrize("words", [("+++",), ("-.-", "\u2603")])
def test_gmail_no_token_and_no_filter_refuses_the_folders(words: tuple[str, ...]) -> None:
    server, page = gmail_inbox(terms(*words))
    assert lm.names(server) == ["LOGIN", "CAPABILITY", "LOGOUT"]  # nothing examined or searched
    assert (page.items, page.complete, page.truncated) == ([], False, True)
    assert (page.incomplete, page.refused_only) == ({"search_refused"}, True)


def test_gmail_filter_only_search_has_no_text_key() -> None:
    server, _ = gmail_inbox(SearchTerms(words=(), sender="-Alice", recipient=None, subject=None))
    assert search_args(server) == [GMAIL_INBOX + b' FROM "-Alice"']


def test_non_gmail_text_words_are_unchanged() -> None:
    server = three(inbox=[hit(1)])
    lm.run(server, squery(terms("-Rechnung", "C++")))
    assert search_args(server) == [BASE + b' TEXT "-Rechnung" TEXT "C++"']
    server = three(inbox=[hit(1)])
    lm.run(server, squery(terms("-M\u00fcller")))
    assert search_args(server) == [[b"CHARSET", b"UTF-8", BASE, b"TEXT", "-M\u00fcller".encode()]]


def test_gmail_joined_value_is_one_quoted_string_or_one_literal() -> None:
    server, _ = gmail_inbox(terms("C++/Code"))
    assert search_args(server) == [GMAIL_INBOX + b' TEXT "c code"']
    server, _ = gmail_inbox(terms("Müller/Köln"))
    assert search_args(server) == [[b"CHARSET", b"UTF-8", GMAIL_INBOX, b"TEXT", "müller köln".encode()]]


# --- pass 2 of search_messages: the chunked summary pass of #66 (T4 step 4b) -------------------------------------


def many_hits(count: int) -> list[FakeMessage]:
    return [hit(uid, uid, f"Rechnung {uid}") for uid in range(1, count + 1)]


def structure_chunks(server: FakeImapServer) -> list[list[int]]:
    return [uids for uids, items in lm.fetches(server) if "BODYSTRUCTURE" in items]


def test_search_summary_pass_uses_structure_chunks() -> None:
    server = three(inbox=many_hits(50))
    page = lm.run(server, squery(limit=50))
    chunks = structure_chunks(server)
    assert len(page.items) == 50
    assert all(1 <= len(uids) <= imap.SUMMARY_STRUCTURE_CHUNK_UIDS for uids in chunks)
    assert sorted(uid for uids in chunks for uid in uids) == list(range(1, 51))
    assert (page.complete, page.incomplete) == (True, frozenset())


@pytest.mark.parametrize("step", [0.6, 0.9])
def test_search_slow_server_gives_a_partial_page_with_time_limit(step: float) -> None:
    """No new chunk after the reserve: the newest items read are the page, no cursor, `time_limit`."""
    server = three(inbox=many_hits(50))
    server.step_seconds = step
    clock = lm.clock_of(server)
    page = lm.box(server).list_messages(squery(limit=50), lm.CallDeadline(clock(), 16.0, 20.0, clock))
    assert 0 < len(page.items) < 50
    assert (page.truncated, page.complete, page.frontier) == (True, False, None)
    assert (page.incomplete, page.refused_only) == ({"time_limit"}, False)


@pytest.mark.parametrize("step", [0.6, 1.0])
def test_search_three_folders_slow_commands_stay_under_the_soft_limit(step: float) -> None:
    server = three(
        inbox=many_hits(10),
        archive=[hit(u, 20 + u) for u in range(11, 21)],
        sent=[hit(u, 40 + u) for u in range(21, 31)],
    )
    server.step_seconds = step
    clock = lm.clock_of(server)
    start = clock()
    page = lm.box(server).list_messages(squery(folder="all", limit=30), lm.CallDeadline(start, 16.0, 20.0, clock))
    assert clock() - start <= 16.0 + step
    assert page.items
    if not page.complete:
        assert page.incomplete == {"time_limit"}
        assert page.truncated is True


def test_search_stop_between_structure_chunks_is_time_limit_only() -> None:
    """The rows of chunks never asked for after the stop are not `changed_during_call` (no double count)."""

    def second_chunk(commands: lm.Commands) -> int:
        return lm.nth(commands, lambda n, a: n == "UID FETCH" and "BODYSTRUCTURE" in a[1], 2)  # type: ignore[index]

    imap_reserve = imap.BODY_RESERVE_SECONDS
    imap.BODY_RESERVE_SECONDS = 1000.0
    try:
        _, page = lm.soft_stop_before(lambda: three(inbox=many_hits(8)), squery(limit=8), second_chunk)
    finally:
        imap.BODY_RESERVE_SECONDS = imap_reserve
    assert 0 < len(page.items) < 8
    assert (page.truncated, page.complete) == (True, False)
    assert (page.incomplete, page.refused_only) == ({"time_limit"}, False)


def test_search_vanished_uid_in_a_read_chunk_plus_a_later_stop_gives_both_reasons() -> None:
    # `incomplete` is a set: this test shows both reasons arise, not that nothing is counted twice; the double-count
    # guard is test_search_stop_between_structure_chunks_is_time_limit_only.
    server = three(inbox=many_hits(8))
    server.step_seconds = 1.0
    original = server.run
    seen = {"n": 0}

    def run_command(command: str, argument: object = None) -> None:
        if command == "UID FETCH" and "BODYSTRUCTURE" in argument[1]:  # type: ignore[index]
            seen["n"] += 1
            if seen["n"] == 1:
                del server.folders[0].messages[1]  # expunged between the passes (UID 1 is the newest)
        original(command, argument)

    server.run = run_command  # type: ignore[method-assign]
    clock = lm.clock_of(server)
    saved = imap.BODY_RESERVE_SECONDS
    imap.BODY_RESERVE_SECONDS = 5.5  # the reserve is spent after the first chunk
    try:
        page = lm.box(server).list_messages(squery(limit=8), lm.CallDeadline(clock(), 16.0, 20.0, clock))
    finally:
        imap.BODY_RESERVE_SECONDS = saved
    assert page.incomplete == {"changed_during_call", "time_limit"}
    assert page.truncated is True


@pytest.mark.parametrize("kind", ["slow", "examine_no", "validity", "fetch_no", "search_no", "badcharset", "cap"])
def test_search_page_without_a_cursor_is_always_explained(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """(d): a truncated or incomplete page, which gets no cursor from the tool, names a reason (or is refused-only)."""
    if kind == "cap":
        monkeypatch.setattr(imap, "MAX_SEARCH_CANDIDATES", 2)
    if kind in ("examine_no", "validity", "fetch_no"):
        page = pass_two_loss(kind)
    else:
        server = three(inbox=many_hits(50 if kind == "slow" else 5), sent=[hit(21, 90)])
        if kind == "slow":
            server.step_seconds = 0.9
        if kind == "search_no":
            server.fail["UID SEARCH"] = server.no("UID SEARCH")
        if kind == "badcharset":
            server.badcharset = True
        clock = lm.clock_of(server)
        q = squery(terms("Müller") if kind == "badcharset" else None, folder="all", limit=50 if kind == "slow" else 3)
        page = lm.box(server).list_messages(q, lm.CallDeadline(clock(), 16.0, 20.0, clock))
    assert page.truncated or not page.complete
    assert page.incomplete
    assert page.complete or page.refused_only or page.incomplete - {"search_refused"}
