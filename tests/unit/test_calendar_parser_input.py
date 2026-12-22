"""What reaches the parsers: only the properties and parameters the hub or the expansion library reads, each with a
value type it can have."""

import contextlib
import tracemalloc
from typing import Any

import icalendar
import pytest
from icalendar.parser.content_line import UFOLD

from mcp_hub.providers import caldav
from mcp_hub.providers.caldav import ObjectSkippedError
from tests.unit.test_calendar_limits import obj, run


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The texts that reached icalendar's parser."""
    texts: list[bytes] = []
    original = icalendar.Calendar.from_ical

    def spy(text: bytes, *args: Any, **kwargs: Any) -> Any:
        texts.append(text)
        return original(text, *args, **kwargs)

    monkeypatch.setattr(icalendar.Calendar, "from_ical", spy)
    return texts


@pytest.mark.parametrize(
    "line",
    [
        "X-A:1,2,3",
        "X-A;VALUE=RECUR:FREQ=YEARLY;BYSETPOS=1,1",
        "CATEGORIES:a,b,c",
        "RESOURCES:a,b,c",
        "FREEBUSY:19970308T160000Z/PT8H30M",
        "COMMENT:a",
        "ATTACH:https://files.example.test/agenda.pdf",
        "A.SUMMARY:grouped",
        "no colon here",
    ],
)
def test_properties_the_hub_never_reads_are_not_parsed(line: str, parsed: list[bytes]) -> None:
    assert run(obj(line)) == run(obj())
    assert parsed[0] == parsed[1]


def test_unread_parameters_are_not_parsed(parsed: list[bytes]) -> None:
    [found] = run(
        obj(
            'ORGANIZER;X-P=a,b,c;CN="Doe, Jane: A";DIR="https://example.test":mailto:jane@example.test',
            "ATTENDEE;PARTSTAT=ACCEPTED;MEMBER=a,b:mailto:a@example.test",
            'LOCATION;ALTREP="data:text/html,x;y";LANGUAGE=en:Room 1',
        )
    )
    assert (found.organizer_name, found.location, found.attendee_count) == ("Doe, Jane: A", "Room 1", 1)
    for unread in (b"X-P", b"DIR", b"PARTSTAT", b"MEMBER", b"ALTREP", b"LANGUAGE"):
        assert unread not in parsed[0]
    assert b'ORGANIZER;CN="Doe, Jane: A":mailto:jane@example.test' in parsed[0]


@pytest.mark.parametrize(
    "line",
    [
        "SUMMARY;VALUE=RECUR:FREQ=DAILY",
        'SUMMARY;value="recur":FREQ=DAILY',
        "SUMMARY; VA LUE = RECUR :FREQ=DAILY",
        "SUMMARY;VALUE=TEXT;VALUE=RECUR:FREQ=DAILY",
        "SUMMARY;VALUE=RECUR;VALUE=TEXT:FREQ=DAILY",
        "SUMMARY;VALUE=TEXT,RECUR:a",
        "SUM MARY;VALUE=CATEGORIES:a",
        "DESCRIPTION;VALUE=PERIOD:a",
        "UID;VALUE=DATE-TIME-LIST:a",
        "ORGANIZER;VALUE=ADR:a",
        "STATUS;VALUE=N:a",
        "DURATION;VALUE=TEXT:PT1H",
        "SEQUENCE;VALUE=RECUR:FREQ=DAILY",
        "RRULE;VALUE=TEXT:FREQ=DAILY",
        "RECURRENCE-ID;VALUE=TEXT:20261005T100000Z",
    ],
)
def test_a_value_type_a_property_cannot_have_is_refused_before_parsing(line: str, parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(line))
    assert caught.value.reason == "rule_refused"
    assert parsed == []


@pytest.mark.parametrize(
    "lines",
    [
        ["LOCATION;VALUE=TEXT:a", "DESCRIPTION;VALUE=TEXT:b", "SEQUENCE;VALUE=INTEGER:1"],
        ["ORGANIZER;VALUE=CAL-ADDRESS:mailto:a@example.test"],
        ['RRULE;VALUE="RECUR":FREQ=DAILY;COUNT=2', "EXDATE;VALUE=DATE-TIME:20261006T100000Z"],
    ],
)
def test_a_value_type_a_property_can_have_is_accepted(lines: list[str]) -> None:
    assert run(obj(*lines))


def test_time_zone_dates_and_ranges_keep_their_parameters(parsed: list[bytes]) -> None:
    run(obj('X-KEPT;TZID="a":b', "RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=Europe/Zurich;X-A=1:20261005T120000"))
    assert b"RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=Europe/Zurich:20261005T120000" in parsed[0]


def test_property_names_are_read_as_icalendar_reads_them() -> None:
    zone = (
        "BEGIN:VTIMEZONE\r\nTZ ID:Custom/Work\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\n"
        "DT START:19700130T000000\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=2;COUNT=1\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\nBEGIN:VEVENT"
    )
    with pytest.raises(ObjectSkippedError) as caught:  # 30 February, as with two plain DTSTART lines
        run(obj().replace(b"BEGIN:VEVENT", zone.encode(), 1))
    assert caught.value.reason == "rule_refused"


def test_semicolons_of_rule_lines_count_like_commas(parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj("RRULE:FREQ=DAILY" + ";X" * 5200))
    assert caught.value.reason == "rule_refused"
    assert parsed == []


def test_every_property_read_from_a_component_is_kept() -> None:
    names = (
        "UID DTSTART DTEND DURATION RRULE EXRULE RDATE EXDATE RECURRENCE-ID SEQUENCE STATUS SUMMARY LOCATION "
        "DESCRIPTION ORGANIZER ATTENDEE CALSCALE TZID TZNAME TZOFFSETFROM TZOFFSETTO"
    )
    for name in names.split():
        assert name in caldav._KEPT_PROPERTIES


def test_a_rule_line_without_a_readable_value_is_refused_not_dropped() -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj('RRULE;X-A="a:FREQ=DAILY'))
    assert caught.value.reason == "rule_refused"
    assert run(obj('ORGANIZER;CN=a"b:mailto:a@example.test'))  # any other such line is left out, as icalendar does


@pytest.mark.parametrize("line", ["SUMMARY:1", "ATTENDEE:a", "DTEND:", "BEGIN:A\r\nEND:A"])
def test_an_object_with_too_many_lines_is_refused_before_parsing(line: str, parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(*[line] * 20_001))
    assert caught.value.reason == "object_too_large"
    assert parsed == []


def test_25000_lines_are_read_and_unread_lines_do_not_count(parsed: list[bytes]) -> None:
    used = len(caldav._prescreen(obj()).splitlines())
    attendees = ["ATTENDEE:mailto:a@example.test"] * (20_000 - used)
    [found] = run(obj(*attendees, *["X-A:1"] * 30_000))
    assert found.attendee_count == len(attendees)


def zone_object(*lines: str) -> bytes:
    zone = [
        "BEGIN:VTIMEZONE",
        "TZID:Custom/Work",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0100",
        "TZOFFSETTO:+0100",
        *lines,
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
    return obj().replace(b"BEGIN:VEVENT", "\r\n".join([*zone, "BEGIN:VEVENT"]).encode(), 1)


def test_time_zones_hold_at_most_8000_lines(parsed: list[bytes]) -> None:
    assert run(zone_object(*["TZNAME:a"] * 7_992))  # 8,000 lines with the eight around them
    parsed.clear()
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone_object(*["TZNAME:a"] * 7_993))
    assert caught.value.reason == "object_too_large"
    assert parsed == []


@pytest.mark.parametrize("piece", ["\r\n ", "\x0b", "\u2028"], ids=["folds", "line-tabulation", "line-separator"])
def test_folds_and_separators_do_not_multiply_the_memory(piece: str) -> None:
    raw = obj("SUMMARY:a" + piece * (3_000_000 // len(piece.encode())))
    for call in (caldav._recurring, caldav._prescreen):
        tracemalloc.start()
        try:
            with contextlib.suppress(ObjectSkippedError):
                call(raw)
            assert tracemalloc.get_traced_memory()[1] < 20 * 1024 * 1024
        finally:
            tracemalloc.stop()


@pytest.mark.parametrize("fold", ["\r\n ", "\n\t", "\r\n\r\n ", "\n\n\r\n "])
def test_unfolding_matches_icalendar(fold: str) -> None:
    text = f"a{fold}b\r\nc{fold}{fold}d{fold}"
    assert caldav._unfold(text.encode()).decode() == UFOLD.sub("", text)
