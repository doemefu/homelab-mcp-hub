import tracemalloc

import pytest

from mcp_hub.providers import graph_thread
from mcp_hub.providers.base import MAX_TEXT_PART_BYTES
from mcp_hub.providers.graph_thread import (
    LIST_FLOOR,
    MAX_UNIQUE_BODY_READS,
    THREAD_LIST_TOP,
    UNIQUE_BODY_BYTES,
    body_text,
    cut_html,
    thread_list_params,
)
from mcp_hub.sanitize import convert_html, html_to_text


def test_constants() -> None:
    assert (THREAD_LIST_TOP, MAX_UNIQUE_BODY_READS, UNIQUE_BODY_BYTES) == (51, 20, 65_536)
    assert LIST_FLOOR == "1900-01-01T00:00:00Z"


def test_thread_list_params_exact() -> None:
    params = thread_list_params("AAQk-_=", select="id,subject", expand="x", unique_body=False)
    assert params == {
        "$filter": "receivedDateTime ge 1900-01-01T00:00:00Z and conversationId eq 'AAQk-_='",
        "$orderby": "receivedDateTime desc",
        "$top": "51",
        "$select": "id,subject",
        "$expand": "x",
    }
    with_unique = thread_list_params("abc", select="id,subject", expand="x", unique_body=True)
    assert with_unique["$select"] == "id,subject,uniqueBody"


@pytest.mark.parametrize("value", ["a'b", "a b", "a" * 301, "", "a/b"])
def test_conversation_id_refused(value: str) -> None:
    with pytest.raises(ValueError, match="conversation id"):
        thread_list_params(value, select="id", expand="x", unique_body=False)


def test_body_text_shapes() -> None:
    assert body_text({"uniqueBody": {"contentType": "text", "content": "hi"}}, "uniqueBody") == (
        "hi",
        "text/plain",
        False,
        False,
    )
    html = body_text({"body": {"contentType": "HTML", "content": "<p>hi</p>"}}, "body")
    assert html is not None
    assert html[1:] == ("text/html-converted", False, False)
    assert "hi" in html[0]
    assert body_text({"body": {"contentType": "weird", "content": "x"}}, "body") == ("x", "text/plain", False, False)
    assert body_text({"body": {"content": "x"}}, "body") == ("x", "text/plain", False, False)
    for raw in ({}, {"body": None}, {"body": "x"}, {"body": []}, {"body": {"content": 5}}, {"body": {}}):
        assert body_text(raw, "body") is None
    assert body_text({"body": {"content": "x"}}, "uniqueBody") is None


def test_body_text_reports_unreliable_hidden_text() -> None:
    html = "<span hidden><div>x</span>y</div>"
    found = body_text({"uniqueBody": {"contentType": "html", "content": html}}, "uniqueBody")
    assert found is not None
    assert found[1:] == ("text/html-converted", False, True)
    assert body_text({"body": {"contentType": "text", "content": html}}, "body") == (html, "text/plain", False, False)


def test_body_text_cut_at_64_kib_utf8() -> None:
    exact = "a" * UNIQUE_BODY_BYTES
    assert body_text({"body": {"content": exact}}, "body") == (exact, "text/plain", False, False)
    # a 2-byte character straddles the limit: the partial tail is dropped
    straddle = "a" * (UNIQUE_BODY_BYTES - 1) + "é"
    result = body_text({"body": {"content": straddle}}, "body")
    assert result == ("a" * (UNIQUE_BODY_BYTES - 1), "text/plain", True, False)
    multi = "€" * 30_000  # 3 bytes each
    result = body_text({"body": {"content": multi}}, "body")
    assert result is not None
    assert result[2] is True
    assert result[0] == "€" * (UNIQUE_BODY_BYTES // 3)
    # lone surrogates encode with surrogatepass and never raise
    surrogates = "\ud800" * 30_000
    result = body_text({"body": {"content": surrogates}}, "body")
    assert result is not None
    assert result[2] is True
    assert len(result[0].encode("utf-8", "surrogatepass")) <= UNIQUE_BODY_BYTES


def _whole_encode(text: str) -> tuple[str, bool]:
    """The formula before #56: encode the whole text, then cut the bytes."""
    encoded = text.encode("utf-8", "surrogatepass")
    if len(encoded) <= UNIQUE_BODY_BYTES:
        return text, False
    return encoded[:UNIQUE_BODY_BYTES].decode("utf-8", "ignore"), True


@pytest.mark.parametrize("unit", ["a", "\u00e9", "\u20ac", "\U0001f600", "\ud800"])
@pytest.mark.parametrize("delta", [-2, -1, 0, 1, 2])
def test_body_text_prefix_encode_matches_whole_encode(unit: str, delta: int) -> None:
    """#56 (b): only a prefix is encoded; the result stays identical at the byte and the character boundary."""
    width = len(unit.encode("utf-8", "surrogatepass"))
    texts = [
        unit * (UNIQUE_BODY_BYTES + delta),  # around the character boundary
        unit * (UNIQUE_BODY_BYTES // width + delta),  # around the byte boundary
        "a" * (UNIQUE_BODY_BYTES - 2 + delta) + unit * 3,  # a wide character straddling the byte boundary
    ]
    for text in texts:
        assert body_text({"body": {"content": text}}, "body") == (
            *_whole_encode(text)[:1],
            "text/plain",
            _whole_encode(text)[1],
            False,
        )
        html = f"<p>{text}</p>"
        converted = body_text({"uniqueBody": {"contentType": "html", "content": html}}, "uniqueBody")
        expected, cut = _whole_encode(html_to_text(html))
        assert converted == (expected, "text/html-converted", cut, False)


@pytest.mark.parametrize("before", range(UNIQUE_BODY_BYTES - 4, UNIQUE_BODY_BYTES + 2))
def test_body_text_prefix_encode_with_surrogate_halves_at_the_boundary(before: int) -> None:
    """#56 (b): "😀" as two adjacent surrogate code points (3 bytes each with surrogatepass) placed across the
    character and the byte boundary gives the same plain-text result as the whole encode."""
    pair = "\ud83d\ude00"
    for text in ("a" * before + pair + "b", "a" * before + pair * 3):
        assert body_text({"body": {"content": text}}, "body") == (
            *_whole_encode(text)[:1],
            "text/plain",
            _whole_encode(text)[1],
            False,
        )


def test_body_text_encodes_only_a_prefix() -> None:
    """#56 (b): a 2 MiB body is not encoded as a whole (the peak stays far below its size)."""
    content = "a" * (2 * 1024 * 1024)
    tracemalloc.start()
    try:
        result = body_text({"body": {"content": content}}, "body")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == ("a" * UNIQUE_BODY_BYTES, "text/plain", True, False)
    assert peak < 512 * 1024, peak


# --- the raw HTML cap before the conversion (#116) ----------------------------------------------------------------

CAP = MAX_TEXT_PART_BYTES
SPANS = "<span></span>" * (CAP // 13 + 1)  # above the cap, no visible text


@pytest.mark.parametrize("char", ["a", "\u00e9", "\u20ac", "\U0001f600", "\ud800"], ids=["1", "2", "3", "4", "lone"])
@pytest.mark.parametrize("over", [-1, 0, 1])
def testcut_html_at_the_byte_cap(char: str, over: int) -> None:
    """The last character ends `over` bytes after the cap: it is kept whole or dropped whole."""
    size = len(char.encode("utf-8", "surrogatepass"))
    head = "a" * (CAP + over - size)
    assert cut_html(head + char) == ((head, True) if over > 0 else (head + char, False))


def testcut_html_many_multibyte_characters() -> None:
    text, cut = cut_html("\u20ac" * CAP)
    assert (text, cut) == ("\u20ac" * (CAP // 3), True)


def _html(content: str) -> tuple[str, bool]:
    result = body_text({"uniqueBody": {"contentType": "html", "content": content}}, "uniqueBody")
    assert result is not None
    assert result[1] == "text/html-converted"
    return result[0].strip(), result[2]


def test_html_above_the_raw_cap_is_cut_and_says_so() -> None:
    assert _html("<p>before</p>" + SPANS + "<p>after</p>") == ("before", True)


def test_html_above_both_caps_is_cut_once_by_the_text_cap() -> None:
    text, cut = _html("a" * (2 * CAP))
    assert (len(text), cut) == (UNIQUE_BODY_BYTES, True)


def _ending_at_cap(head: str, last: str) -> str:
    """HTML in which `last` ends exactly at the cap."""
    fill = CAP - len(head) - len(last)
    return head + "<i></i>" * (fill // 7) + " " * (fill % 7) + last


@pytest.mark.parametrize(
    ("last", "rest"),
    [
        ("<a href='https://example.test/MARK", "MARK'>x</a>"),
        ('<a title="x > MARK', 'MARK">x</a>'),
        ("<!-- MARK", " MARK --> x"),
        ("<div hidden>MARK", "MARK</div>x"),
        ("<div hidden>MARK</d", "iv>x"),
    ],
    ids=["href", "quoted >", "comment", "hidden region", "end tag of a hidden region"],
)
def test_a_cut_inside_markup_shows_no_markup_or_hidden_text(last: str, rest: str) -> None:
    assert _html(_ending_at_cap("<p>before</p>", last) + rest) == ("before", True)


def test_a_cut_inside_an_entity_leaves_a_few_literal_characters() -> None:
    text, cut = _html(_ending_at_cap("<p>before</p>", "&am") + "p;x")
    assert (text.split(), cut) == (["before", "&am"], True)


def test_a_surrogate_above_the_cap_does_not_join_an_end_tag() -> None:
    html = "<p>before</p><div hidden></d\ud800iv>SECRET" + SPANS
    assert _html(html) == ("before", True)


def test_the_converter_gets_at_most_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []

    def spy(html: str, *, cut: bool) -> tuple[str, bool]:
        sizes.append(len(html.encode()))
        return convert_html(html, cut=cut)

    monkeypatch.setattr(graph_thread, "convert_html", spy)
    _html("<p>\u20ac</p>" * 100_000)
    assert len(sizes) == 1
    assert CAP - 3 <= sizes[0] <= CAP


def test_peak_memory_of_a_two_mib_html_body() -> None:
    content = "<p>ab</p>" * (2_097_152 // 9)
    tracemalloc.start()
    try:
        _html(content)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 6 * 1024 * 1024  # 16 MiB when the whole body was converted
