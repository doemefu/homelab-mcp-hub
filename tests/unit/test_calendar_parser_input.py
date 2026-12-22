"""What reaches the parsers: only the properties and parameters the hub or the expansion library reads, each written
so that icalendar reads it as the hub does."""

import contextlib
import random
import tracemalloc
from typing import Any

import icalendar
import pytest
from icalendar.parser.content_line import UFOLD, Contentline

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
    ("line", "written"),
    [
        ("SUMMARY;VALUE=RECUR:FREQ=DAILY", "SUMMARY:FREQ=DAILY"),
        ('SUMMARY;value="recur":FREQ=DAILY', "SUMMARY:FREQ=DAILY"),
        ("SUMMARY; VA LUE = RECUR :FREQ=DAILY", "SUMMARY:FREQ=DAILY"),
        ("SUMMARY;VALUE=TEXT;VALUE=RECUR:FREQ=DAILY", "SUMMARY:FREQ=DAILY"),
        ("SUMMARY;VALUE=RECUR;VALUE=TEXT:FREQ=DAILY", "SUMMARY;VALUE=TEXT:FREQ=DAILY"),
        ("SUMMARY;VALUE=TEXT,RECUR:a", "SUMMARY:a"),
        ("SUM MARY;VALUE=CATEGORIES:a", "SUMMARY:a"),
        ("DESCRIPTION;VALUE=PERIOD:a", "DESCRIPTION:a"),
        ("UID;VALUE=DATE-TIME-LIST:a", "UID:a"),
        ("ORGANIZER;VALUE=ADR:a", "ORGANIZER:a"),
        ("STATUS;VALUE=N:a", "STATUS:a"),
        ("DURATION;VALUE=TEXT:PT1H", "DURATION:PT1H"),
        ("SEQUENCE;VALUE=RECUR:FREQ=DAILY", "SEQUENCE:FREQ=DAILY"),
        ("RRULE;VALUE=TEXT:FREQ=DAILY", "RRULE:FREQ=DAILY"),
        ("RECURRENCE-ID;VALUE=TEXT:20261005T100000Z", "RECURRENCE-ID:20261005T100000Z"),
    ],
)
def test_a_value_type_a_property_cannot_have_is_left_out(line: str, written: str) -> None:
    found = caldav._read_line(line.encode())
    assert found is not None
    assert found[1] == written.encode()


def test_an_unknown_value_type_does_not_cost_the_event() -> None:
    [event] = run(obj("ATTENDEE;VALUE=URI:mailto:a@example.test", "RRULE;VALUE=X-OTHER:FREQ=DAILY;COUNT=1"))
    assert (event.start.isoformat(), event.attendee_count) == ("2026-10-20T12:00:00+02:00", 1)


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
    assert b'RECURRENCE-ID;RANGE=THISANDFUTURE;TZID="Europe/Zurich":20261005T120000' in parsed[0]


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


def test_20000_lines_are_read_and_unread_lines_do_not_count(parsed: list[bytes]) -> None:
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


# --- every written line is read by icalendar as the hub reads it ------------------------------------------------------

_PIECES = [
    *["\\", "\\\\", "\\:", "\\;", '"', ";", ":", ",", "=", "^", "%", "2C", " ", "\t"],
    *["\x00", "\x01", "\x1f", "\x7f", "a", "B", "n", "\u00e9", "\u00a0", "TEXT", "DATE", "THISANDFUTURE"],
]
_KEYS = ["TZID", "CN", "cn", " tz id ", "RANGE", "VALUE", "X-P", ""]


def _odd(chooser: random.Random, most: int) -> str:
    return "".join(chooser.choice(_PIECES) for _ in range(chooser.randrange(most + 1)))


def test_icalendar_reads_every_written_line_as_the_hub_does() -> None:
    chooser = random.Random(20261222)  # noqa: S311  (fixed seed, test input only)
    names = [*caldav._KEPT_PROPERTIES, "BEGIN", "END"]
    checked = with_parameters = 0
    for _ in range(40_000):
        name = chooser.choice(names)
        if chooser.random() < 0.2:
            name = f"{name[:2].lower()} {name[2:]}\t"
        parameters = ""
        for _ in range(chooser.randrange(4)):
            value = _odd(chooser, 5)
            if chooser.random() < 0.4:
                value = f'"{value}"'
            parameters += f";{chooser.choice(_KEYS)}={value}"
        line = f"{name}{parameters}:{_odd(chooser, 8)}"
        try:
            found = caldav._read_line(line.encode())
        except ObjectSkippedError:
            continue
        if found is None:
            continue
        intended = caldav._CONTENT_LINE.fullmatch(found[1])
        assert intended is not None, line
        keys = {m.group(1).partition(b"=")[0].decode() for m in caldav._PARAMETER.finditer(intended.group(2))}
        read_name, read_parameters, read_value = Contentline(found[1].decode()).raw_parts()
        assert read_name == found[0], line
        assert set(read_parameters) == keys, line
        for parameter in caldav._PARAMETER.finditer(intended.group(2)):
            key, _, value = parameter.group(1).decode().partition("=")
            text = value.strip('"')
            assert isinstance(read_parameters[key], str), line
            if key in ("VALUE", "RANGE") or not ("\\" in text or "^" in text):  # those are unescaped
                assert read_parameters[key] == text, line
        assert read_value == intended.group(3).decode(), line
        checked += 1
        with_parameters += bool(keys)
    assert checked > 5_000
    assert with_parameters > 1_000


@pytest.mark.parametrize(
    ("parameter", "shown"),
    [
        ("CN=Doe\\, Jane", "Doe, Jane"),
        ("CN=Doe, Jane", "Doe, Jane"),
        ('CN="Doe, Jane"', "Doe, Jane"),
        ('CN="Doe\\, Jane"', "Doe, Jane"),
        ("CN=EXAMPLE\\jane", "EXAMPLE\\jane"),
        ('CN="EXAMPLE\\jane"', "EXAMPLE\\jane"),
        ('CN="Jane\\"', "Jane\\"),
    ],
)
def test_names_with_commas_and_backslashes_are_shown(parameter: str, shown: str) -> None:
    [found] = run(obj(f"ORGANIZER;{parameter}:mailto:jane@example.test"))
    assert (found.organizer_name, found.organizer_address) == (shown, "jane@example.test")


@pytest.mark.parametrize("name", ["a" * 1025, "Ja\x01ne"], ids=["too-long", "control-character"])
def test_a_name_that_cannot_be_passed_on_is_left_out(name: str) -> None:
    [found] = run(obj(f"ORGANIZER;CN={name}:mailto:jane@example.test"))
    assert (found.organizer_name, found.organizer_address) == (None, "jane@example.test")


def test_a_parameter_cannot_move_where_the_value_starts(parsed: list[bytes]) -> None:
    [found] = run(obj("ORGANIZER;CN=a\\\\:;VALUE=RECUR:FREQ=YEARLY;BYSETPOS=1,1"))
    assert (found.organizer_name, found.organizer_address) == (None, None)
    assert b"ORGANIZER" not in parsed[0]


@pytest.mark.parametrize(
    "line",
    [
        "DTSTART;TZID=a\\\\:;VALUE=DATE-TIME-LIST:20261020,20261020",
        "DTSTART;TZID=a\\;b:20261020T100000",
        'DTSTART;TZID="a\\":20261020T100000',
        "DTSTART;X-P=a\\;TZID=Europe/London:20261020T100000",
        "DTSTART;TZID=Europe/Zurich,Europe/London:20261020T100000",
        f"DTSTART;TZID={'a' * 1025}:20261020T100000",
        "EXDATE;TZID=a\x01:20261020T100000",
        "DTSTART;TZID:20261020T100000",
        "EXDATE;TZID:20261020T100000",
    ],
)
def test_a_time_zone_name_that_cannot_be_passed_on_refuses_the_object(line: str, parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(line))
    assert caught.value.reason == "rule_refused"
    assert parsed == []


@pytest.mark.parametrize(
    ("parameter", "written"),
    [
        ("RANGE=THISANDFUTURE", b"RECURRENCE-ID;RANGE=THISANDFUTURE:"),
        ('RANGE="THISANDFUTURE"', b"RECURRENCE-ID;RANGE=THISANDFUTURE:"),
        ("RANGE=thisandfuture", b"RECURRENCE-ID:"),
        ("RANGE=THISANDFUTURE;RANGE=OTHER", b"RECURRENCE-ID:"),
    ],
)
def test_only_the_range_the_library_acts_on_is_written(parameter: str, written: bytes) -> None:
    found = caldav._read_line(f"RECURRENCE-ID;{parameter}:20261020T100000Z".encode())
    assert found == ("RECURRENCE-ID", written + b"20261020T100000Z")


@pytest.mark.parametrize(
    "line",
    [
        'STATUS;X-A="a:CANCELLED',
        'DTSTART;X-A="a:20261020T100000Z',
        'EXDATE;X-A="a:20261020T100000Z',
        'RECURRENCE-ID;X-A="a:20261020T100000Z',
        'UID;X-A="a:b',
        'X-WR-TIMEZONE;X-A="a:Europe/Zurich',
        'BEGIN;X-A="a:VALARM',
        'END;X-A="a:VEVENT',
    ],
)
def test_an_unreadable_line_that_matters_refuses_the_object(line: str, parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(line))
    assert caught.value.reason == "rule_refused"
    assert parsed == []


def test_an_unreadable_date_line_in_a_time_zone_refuses_the_object() -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone_object('RDATE;VALUE="DATE-TIME:19810329T020000'))
    assert caught.value.reason == "rule_refused"


@pytest.mark.parametrize(
    "lines",
    [["RRULE:FREQ=YEARLY;BYMONTH=10;", "BYDAY=-1SU"], ["TZNAME"], ["X-A;B"]],
    ids=["split-rule", "bare-word", "parameters-only"],
)
def test_a_line_without_a_colon_in_a_time_zone_refuses_the_object(lines: list[str], parsed: list[bytes]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone_object(*lines))
    assert caught.value.reason == "rule_refused"
    assert parsed == []


def test_blank_lines_in_a_time_zone_and_bare_words_after_it_are_left_out() -> None:
    raw = zone_object("", "").replace(b"SUMMARY:", b"STATUS\r\nSUMMARY:")
    assert run(raw) == run(obj())


@pytest.mark.parametrize("line", ["STATUS", "Uid", 'DESCRIPTION;X-A="a:b', 'ATTENDEE;X-A="a:b'])
def test_a_bare_word_or_an_unreadable_text_line_is_left_out(line: str) -> None:
    assert run(obj(line)) == run(obj())


def test_component_names_are_written_in_one_form(parsed: list[bytes]) -> None:
    run(obj("begin : x-one", "END:x-one", "BEGIN: valarm ", "END:VAlarm"))
    for written in (b"BEGIN:X-UNREAD\r\nEND:X-UNREAD", b"BEGIN:VALARM\r\nEND:VALARM"):
        assert written in parsed[0]


def test_new_component_names_leave_nothing_behind() -> None:
    run(obj("BEGIN:X-FIRST", "END:X-FIRST"))
    size = len(icalendar.Calendar._get_component_factory())
    run(obj("BEGIN:X-SECOND", "END:X-SECOND"))
    assert len(icalendar.Calendar._get_component_factory()) == size


DOTLESS = "BEGIN:VT\u0131MEZONE".encode()  # upper-cases to VTIMEZONE as text, not as bytes


def test_time_zones_are_counted_however_their_name_is_spelled(parsed: list[bytes]) -> None:
    zones = b"".join(DOTLESS + f"\r\nTZID:Custom/{n}\r\nEND:VTIMEZONE\r\n".encode() for n in range(21))
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj().replace(b"BEGIN:VEVENT", zones + b"BEGIN:VEVENT", 1))
    assert caught.value.reason == "too_many_components"
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone_object(*["TZNAME:a"] * 7_993).replace(b"BEGIN:VTIMEZONE", DOTLESS))
    assert caught.value.reason == "object_too_large"
    assert parsed == []


def test_a_byte_order_mark_is_ignored() -> None:
    assert run(b"\xef\xbb\xbf" + obj()) == run(obj())


def test_a_padded_property_name_is_read() -> None:
    padded = "EXDATE" + " " * 60 + ":20261021T100000Z"
    events = run(obj("RRULE:FREQ=DAILY;COUNT=3", padded))
    assert [event.start.date().isoformat() for event in events] == ["2026-10-20", "2026-10-22"]


# --- ordinary objects -------------------------------------------------------------------------------------------------


def calendar(*lines: str) -> bytes:
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *lines, "END:VCALENDAR", ""]).encode()


def starts(raw: bytes) -> list[str]:
    return [event.start.isoformat() for event in run(raw)]


def zone(tzid: str, standard: str = "+0100", daylight: str = "+0200") -> list[str]:
    return [
        "BEGIN:VTIMEZONE",
        f"TZID:{tzid}",
        "BEGIN:STANDARD",
        "DTSTART:16010101T030000",
        f"TZOFFSETFROM:{daylight}",
        f"TZOFFSETTO:{standard}",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10",
        "END:STANDARD",
        "BEGIN:DAYLIGHT",
        "DTSTART:16010101T020000",
        f"TZOFFSETFROM:{standard}",
        f"TZOFFSETTO:{daylight}",
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
        "END:DAYLIGHT",
        "END:VTIMEZONE",
    ]


def test_an_apple_style_event() -> None:
    [event] = run(
        calendar(
            "CALSCALE:GREGORIAN",
            *zone("Europe/Zurich"),
            "BEGIN:VEVENT",
            "UID:apple@example.test",
            "DTSTART;TZID=Europe/Zurich:20261020T100000",
            "DTEND;TZID=Europe/Zurich:20261020T110000",
            "SUMMARY:Lunch",
            "LOCATION:Room 1\\, Floor 2",
            'X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-TITLE="Room; 1":geo:47.0,8.0',
            "ORGANIZER;CN=Jane Doe;EMAIL=jane@example.test:mailto:jane@example.test",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "DESCRIPTION:Reminder",
            "TRIGGER;VALUE=DURATION:-PT15M",
            "END:VALARM",
            "END:VEVENT",
        )
    )
    assert event.start.isoformat() == "2026-10-20T10:00:00+02:00"
    assert (event.title, event.location, event.organizer_name) == ("Lunch", "Room 1, Floor 2", "Jane Doe")


@pytest.mark.parametrize(
    ("wr_zone", "start", "expected"),
    [
        (  # UTC times repeat in the calendar's zone
            "Europe/Zurich",
            "20261020T080000Z",
            ["2026-10-20T10:00:00+02:00", "2026-10-27T10:00:00+01:00", "2026-11-03T10:00:00+01:00"],
        ),
        (  # floating times are read in the calendar's zone
            "America/New_York",
            "20261020T100000",
            ["2026-10-20T16:00:00+02:00", "2026-10-27T15:00:00+01:00", "2026-11-03T16:00:00+01:00"],
        ),
    ],
    ids=["utc", "floating"],
)
def test_a_google_style_series_follows_the_calendar_time_zone(wr_zone: str, start: str, expected: list[str]) -> None:
    raw = calendar(
        "CALSCALE:GREGORIAN",
        f"X-WR-TIMEZONE:{wr_zone}",
        "BEGIN:VEVENT",
        "UID:google@example.test",
        f"DTSTART:{start}",
        "DURATION:PT1H",
        "RRULE:FREQ=WEEKLY;COUNT=3",
        "ORGANIZER;CN=jane@example.test:mailto:jane@example.test",
        "ATTENDEE;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:a@example.test",
        "END:VEVENT",
    )
    assert starts(raw) == expected


def test_an_exchange_style_series_with_an_exclusion_and_a_moved_instance() -> None:
    tzid = "Customized Time Zone"  # offsets unlike the floating zone's: a lost TZID shows
    raw = calendar(
        *zone(tzid, "-0500", "-0400"),
        "BEGIN:VEVENT",
        "UID:exchange@example.test",
        'ORGANIZER;CN="Doe, Jane":MAILTO:jane@example.test',
        "SUMMARY;LANGUAGE=en-US:Planning",
        f"DTSTART;TZID={tzid}:20261020T100000",
        f"DTEND;TZID={tzid}:20261020T110000",
        "RRULE:FREQ=WEEKLY;COUNT=3;BYDAY=TU",
        f"EXDATE;TZID={tzid}:20261027T100000",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:exchange@example.test",
        f"RECURRENCE-ID;TZID={tzid}:20261103T100000",
        f"DTSTART;TZID={tzid}:20261103T140000",
        f"DTEND;TZID={tzid}:20261103T150000",
        "SUMMARY;LANGUAGE=en-US:Planning",
        "END:VEVENT",
    )
    assert starts(raw) == ["2026-10-20T16:00:00+02:00", "2026-11-03T20:00:00+01:00"]


def test_a_quoted_time_zone_display_name_keeps_its_zone() -> None:
    raw = calendar(
        *zone("(UTC+01:00) Amsterdam\\, Berlin\\, Bern", "+0500", "+0600"),
        "BEGIN:VEVENT",
        "UID:display-name@example.test",
        'DTSTART;TZID="(UTC+01:00) Amsterdam, Berlin, Bern":20261020T100000',
        "DURATION:PT1H",
        "END:VEVENT",
    )
    assert starts(raw) == ["2026-10-20T06:00:00+02:00"]


def test_a_time_zone_name_with_a_backslash_keeps_its_zone() -> None:
    tzid = "Corp\\Berlin"
    raw = calendar(
        "BEGIN:VTIMEZONE",
        f"TZID:{tzid}",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0500",
        "TZOFFSETTO:+0500",
        "END:STANDARD",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        "UID:corp@example.test",
        f"DTSTART;TZID={tzid}:20261020T100000",
        "DURATION:PT1H",
        "END:VEVENT",
    )
    assert starts(raw) == ["2026-10-20T07:00:00+02:00"]
