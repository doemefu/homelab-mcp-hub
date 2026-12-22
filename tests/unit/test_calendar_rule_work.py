"""Work the occurrence bound alone does not see (#16): rules that never match, and overrides that make the expansion
library iterate the master again."""

import logging
import random
import time
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

import dateutil.rrule
import icalendar
import pytest

from mcp_hub.providers import caldav
from mcp_hub.providers.caldav import MAX_REPEATED_ITERATIONS, ObjectSkippedError, SlowObjectCache
from tests.unit.test_calendar_iterations import _random_rule
from tests.unit.test_calendar_limits import END, NO_MATCH, START, ZURICH, obj, run, skipped, source_for, stamp
from tests.unit.test_calendar_zone_rules import OUTLOOK_RULE

# --- rules that cannot match ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("count", ["", ";COUNT=1", ";UNTIL=20270101T000000Z"], ids=["open", "count", "until"])
@pytest.mark.parametrize(
    "rule",
    [
        *NO_MATCH,
        "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=YEARLY;BYWEEKNO=30;BYMONTH=1",
        "FREQ=YEARLY;BYDAY=MO;BYSETPOS=60",
        "FREQ=MONTHLY;INTERVAL=12;BYMONTH=3",  # DTSTART is in October
    ],
)
def test_rules_that_never_match_are_refused(rule: str, count: str) -> None:
    started = time.thread_time()
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(f"RRULE:{rule}{count}"))
    assert caught.value.reason == "rule_refused"
    assert caught.value.remember is True
    assert time.thread_time() - started < 2.0  # generous guard: at most ~0.3 s here, up to 3.2 s before


@pytest.mark.parametrize(
    ("rule", "start"),
    [
        ("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29;BYDAY=MO", "20260101T100000Z"),  # every 28 years
        ("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29", "18960301T100000Z"),  # next leap day after 1896: 1904
        ("FREQ=YEARLY", "20240229T100000Z"),
        ("FREQ=YEARLY;BYWEEKNO=53", "20210201T100000Z"),
        ("FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13", "20260101T100000Z"),
        ("FREQ=MONTHLY;BYDAY=5MO", "20260101T100000Z"),
        ("FREQ=WEEKLY;BYDAY=SU;UNTIL=20260102T000000Z", "20260101T100000Z"),  # ends before its first match
        ("FREQ=DAILY;COUNT=0", "20260101T100000Z"),
        ("FREQ=YEARLY", "00010101T100000Z"),
        ("FREQ=YEARLY", "99000101T100000Z"),
    ],
)
def test_rare_but_real_rules_pass_the_match_probe(rule: str, start: str) -> None:
    run(obj(f"RRULE:{rule}", start=start))  # no ObjectSkippedError


def test_the_match_probe_agrees_with_dateutil_at_the_real_start() -> None:
    """No false refusal: whenever dateutil finds an occurrence from the real DTSTART, the probe finds one too, and a
    rule the real iteration runs through to the year 9999 without a match is refused. Yearly and monthly rules are
    always walked to the end; the others are left undecided after 0.05 s."""
    rng = random.Random(20261221)  # noqa: S311 - a seeded generator for reproducible test rules
    outcomes: Counter[str] = Counter()
    for _ in range(250):
        text, start = _random_rule(rng)
        seconds = 30.0 if text.startswith(("FREQ=YEARLY", "FREQ=MONTHLY")) else 0.05
        text = ";".join(part for part in text.split(";") if not part.startswith(("COUNT", "UNTIL")))
        try:
            real = dateutil.rrule.rrulestr(text, dtstart=start)
            found = caldav._with_cpu_deadline(lambda real=real: next(iter(real), None), seconds, time.thread_time)
        except caldav._ExpansionTooSlow:
            outcomes["undecided"] += 1
            continue
        except Exception:
            outcomes["invalid"] += 1
            assert caldav._can_match(text, start) is True  # left to the expansion, which fails on it
            continue
        outcomes["match" if found else "never"] += 1
        assert caldav._can_match(text, start) is (found is not None), (text, start)
    assert outcomes["match"] >= 80
    assert outcomes["never"] >= 10


def test_a_rule_that_never_matches_is_probed_once_per_process(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    probes: list[str] = []
    original = caldav._can_match

    def spy(text: str, start: date) -> bool:
        probes.append(text)
        return original(text, start)

    monkeypatch.setattr(caldav, "_can_match", spy)
    source = source_for(obj("RRULE:FREQ=MONTHLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1"), slow_objects=SlowObjectCache())
    with caplog.at_level(logging.WARNING, logger="mcp_hub"):
        pages = [source.events(START, END, ZURICH, ZURICH) for _ in range(2)]
    assert [page.skipped for page in pages] == [1, 1]
    assert len(probes) == 1
    assert [line["outcome"] for line in skipped(caplog)] == ["rule_refused"] * 2


def test_other_refusals_are_not_remembered() -> None:
    cache = SlowObjectCache()
    source_for(obj("RRULE:FREQ=SECONDLY"), slow_objects=cache).events(START, END, ZURICH, ZURICH)
    assert len(cache) == 0


@pytest.mark.parametrize(("start", "end", "matches"), [("20260105", "20260104", False), ("20260106", "20260105", True)])
def test_the_probe_starts_where_the_library_starts(start: str, end: str, matches: bool) -> None:
    # With DTEND before DTSTART the library iterates from DTEND; only a Monday there ever matches this rule.
    raw = obj("RRULE:FREQ=DAILY;INTERVAL=7;BYDAY=MO", start=f"{start}T100000Z")
    raw = raw.replace(f"DTEND:{start}".encode(), f"DTEND:{end}".encode())
    if matches:
        run(raw)
        return
    with pytest.raises(ObjectSkippedError) as caught:
        run(raw)
    assert caught.value.reason == "rule_refused"


def test_a_rule_part_has_at_most_366_values() -> None:
    run(obj("RRULE:FREQ=YEARLY;BYYEARDAY=" + ",".join(map(str, range(1, 367)))))
    run(obj("RRULE:FREQ=YEARLY;BYSETPOS=" + ",".join(["1"] * 366)))
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj("RRULE:FREQ=YEARLY;BYSETPOS=" + ",".join(["1"] * 367)))
    assert caught.value.reason == "rule_refused"


@pytest.mark.parametrize("count", ["", ";COUNT=9"])
def test_the_bound_counts_every_listed_position(count: str) -> None:
    positions = ",".join(map(str, range(1, 367)))
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj(f"RRULE:FREQ=DAILY;BYSETPOS={positions}{count}", start="19900101T100000Z"))
    assert caught.value.reason == "rule_refused"
    run(obj("RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE;BYSETPOS=1,2;COUNT=5", start="19500102T100000Z"))
    run(obj("RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1", start="19900131T100000Z"))


def zone(rule: str, *starts: str) -> bytes:
    begin = "".join(f"DTSTART:{start}\r\n" for start in starts or ("16010101T030000",))
    lines = (
        f"BEGIN:VTIMEZONE\r\nTZID:Custom/Work\r\nBEGIN:STANDARD\r\n{begin}TZOFFSETFROM:+0200\r\n"
        f"TZOFFSETTO:+0100\r\nRRULE:{rule}\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\nBEGIN:VEVENT"
    )
    return obj().replace(b"BEGIN:VEVENT", lines.encode(), 1)


def test_a_zone_rule_that_never_matches_is_refused() -> None:
    run(zone(OUTLOOK_RULE))
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30;COUNT=1"))
    assert caught.value.reason == "rule_refused"


def test_the_zone_probe_uses_the_last_start_as_dateutil_does() -> None:
    first, thirtieth = "19700101T000000", "19700130T000000"
    run(zone("FREQ=YEARLY;BYMONTH=2;COUNT=1", thirtieth, first))
    with pytest.raises(ObjectSkippedError) as caught:
        run(zone("FREQ=YEARLY;BYMONTH=2;COUNT=1", first, thirtieth))  # 30 February
    assert caught.value.reason == "rule_refused"


# --- overrides that repeat the master iteration --------------------------------------------------------------------


def override(rid: datetime, *, own: str = "EXDATE:20300101T000000Z\r\n", sequence: int = 0, param: str = "") -> str:
    return (
        "BEGIN:VEVENT\r\nUID:limit@example.test\r\nDTSTAMP:20260901T000000Z\r\n"
        f"RECURRENCE-ID{param}:{stamp(rid)}\r\nDTSTART:{stamp(rid + timedelta(hours=2))}\r\n"
        f"SEQUENCE:{sequence}\r\n{own}SUMMARY:Moved\r\nEND:VEVENT\r\n"
    )


def series(rule: str, first: datetime, overrides: list[str]) -> bytes:
    raw = obj(f"RRULE:{rule}", "SEQUENCE:5", start=stamp(first)).decode()
    return raw.replace("END:VCALENDAR", "".join(overrides) + "END:VCALENDAR").encode()


@pytest.fixture
def iterated(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """[occurrences the expansion library iterated], without the walks of the hub's own screen"""
    total = [0]
    instances = caldav._instances

    def expanding(*args: Any, **kwargs: Any) -> list[caldav.RawEvent]:
        total[0] = 0
        return instances(*args, **kwargs)

    monkeypatch.setattr(caldav, "_instances", expanding)
    original = dateutil.rrule.rrule._iter

    def counting(self: Any) -> Iterator[datetime]:
        for occurrence in original(self):
            total[0] += 1
            yield occurrence

    monkeypatch.setattr(dateutil.rrule.rrule, "_iter", counting)
    return total


def bounds(raw: bytes) -> tuple[int, int]:
    """(bound of the master iteration to the window end, bound of the repeated ones)."""
    components = icalendar.Calendar.from_ical(raw).walk("VEVENT")
    [rule] = [c["RRULE"] for c in components if "RRULE" in c]
    start = components[0].decoded("DTSTART").replace(tzinfo=None)
    shift = caldav._query_shift(components)
    window_end = END.date() + timedelta(days=2)
    return (
        caldav.iteration_bound(rule, start.date(), window_end + shift),
        caldav._repeated_iterations(components, (rule, rule.to_ical().decode(), start), shift),
    )


@pytest.mark.parametrize("rule", ["FREQ=DAILY", "FREQ=WEEKLY;BYDAY=TU,FR", "FREQ=DAILY;BYHOUR=7,19;BYMINUTE=0,30"])
def test_the_repeated_iterations_are_never_underestimated(rule: str, iterated: list[int]) -> None:
    first = datetime(2025, 1, 7, 7)
    raw = series(rule, first, [override(first + timedelta(weeks=i)) for i in range(40)])
    main, repeated = bounds(raw)
    run(raw)
    assert iterated[0] > main  # the master really was iterated again
    assert iterated[0] <= main + repeated


@pytest.mark.parametrize(
    "extra",
    [{"own": ""}, {"sequence": 5}, {"sequence": 6}],
    ids=["no-own-dates", "same-sequence", "higher-sequence"],
)
def test_overrides_the_library_does_not_check_cost_nothing(extra: dict[str, Any], iterated: list[int]) -> None:
    first = datetime(2025, 1, 7, 7)
    raw = series("FREQ=DAILY", first, [override(first + timedelta(weeks=i), **extra) for i in range(40)])
    main, repeated = bounds(raw)
    assert repeated == 0
    run(raw)
    assert 0 < iterated[0] <= main


def test_a_weekly_series_with_600_such_overrides_passes() -> None:
    first = datetime(2024, 1, 2, 10)
    raw = series("FREQ=WEEKLY", first, [override(first + timedelta(weeks=i)) for i in range(600)])
    assert bounds(raw)[1] <= MAX_REPEATED_ITERATIONS
    assert len(run(raw)) == 4


@pytest.mark.parametrize(
    ("rule", "first", "count"),
    [
        ("FREQ=DAILY", datetime(2010, 1, 1, 10), 100),
        ("FREQ=YEARLY", datetime(1604, 1, 1, 10), 100),
        # COUNT caps the occurrences, not the periods walked between two of them.
        ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;BYDAY=MO;COUNT=1", datetime(1900, 1, 1, 10), 100),
    ],
    ids=["daily", "yearly", "sparse-with-count"],
)
def test_too_many_repeated_iterations_are_refused(rule: str, first: datetime, count: int) -> None:
    raw = series(rule, first, [override(datetime(2026, 1, 1, 10) + timedelta(days=i)) for i in range(count)])
    with pytest.raises(ObjectSkippedError) as caught:
        run(raw)
    assert caught.value.reason == "rule_refused"


@pytest.mark.parametrize("cap", ["", ";COUNT=1", ";UNTIL=20160401T000000Z"], ids=["open", "count", "until"])
def test_each_repeated_walk_is_counted_to_the_next_match(cap: str) -> None:
    # Leap days on a Monday: 2016, then 2044.
    rule = f"FREQ=DAILY;BYMONTH=2;BYMONTHDAY=29;BYDAY=MO{cap}"
    first = datetime(2016, 3, 1)
    few, many = (
        series(rule, first, [override(first + timedelta(days=1, seconds=i)) for i in range(n)]) for n in (10, 300)
    )
    run(few)
    with pytest.raises(ObjectSkippedError) as caught:
        run(many)
    assert caught.value.reason == "rule_refused"


def test_one_override_in_the_far_future_is_counted_to_its_recurrence_id() -> None:
    raw = series("FREQ=DAILY", datetime(2026, 1, 1, 10), [override(datetime(9000, 1, 1, 10))])
    with pytest.raises(ObjectSkippedError) as caught:
        run(raw)
    assert caught.value.reason == "rule_refused"


def test_repeated_recurrence_dates_are_counted() -> None:
    first = datetime(2024, 1, 1, 10)
    dates = ",".join(stamp(first + timedelta(days=i)) for i in range(1000))
    raw = obj(f"RDATE:{dates}", "SEQUENCE:5", start=stamp(first)).decode()
    few, many = (
        raw.replace("END:VCALENDAR", "".join(override(first + timedelta(days=i)) for i in range(n)) + "END:VCALENDAR")
        for n in (150, 250)
    )
    run(few.encode())
    with pytest.raises(ObjectSkippedError) as caught:
        run(many.encode())
    assert caught.value.reason == "rule_refused"


def test_a_this_and_future_override_moves_the_end_of_the_iteration() -> None:
    first = datetime(2026, 1, 1, 10)
    param = ";RANGE=THISANDFUTURE"
    assert run(series("FREQ=DAILY", first, [override(datetime(2026, 11, 1, 10), own="", param=param)]))
    moved = override(datetime(9000, 1, 1, 10), own="", param=param).replace("DTSTART:9000", "DTSTART:2026")
    with pytest.raises(ObjectSkippedError) as caught:
        run(series("FREQ=DAILY", first, [moved]))
    assert caught.value.reason == "rule_refused"


@pytest.mark.parametrize("move", ["other-override", "end-before-start"])
def test_the_shift_is_the_one_the_library_uses(move: str) -> None:
    hours = ",".join(map(str, range(24)))
    ranged = override(datetime(2026, 3, 2), own="", param=";RANGE=THISANDFUTURE")
    if move == "other-override":  # the library takes the highest SEQUENCE of one RECURRENCE-ID
        moved = [ranged, override(datetime(2026, 3, 2), own="", sequence=6).replace("DTSTART:2026", "DTSTART:1926")]
    else:
        moved = [ranged.replace("SEQUENCE", "DTEND:19260302T000000Z\r\nSEQUENCE")]
    with pytest.raises(ObjectSkippedError) as caught:
        run(series(f"FREQ=DAILY;BYHOUR={hours}", datetime(2026, 3, 1), moved))
    assert caught.value.reason == "rule_refused"


def test_an_end_before_the_start_counts_from_the_end() -> None:
    # The library swaps the two and iterates from DTEND.
    raw = obj("RRULE:FREQ=YEARLY;BYYEARDAY=1", start="20261020T100000Z").replace(b"DTEND:2026", b"DTEND:1604")
    with pytest.raises(ObjectSkippedError) as caught:
        run(raw)
    assert caught.value.reason == "rule_refused"


# --- long rule lines, many THISANDFUTURE overrides, long BYMONTHDAY lists ------------------------------------------


def values(count: int) -> str:
    return ",".join(["1"] * count)


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What reached icalendar's parsers."""
    calls: list[str] = []

    def parser(*_: object) -> None:
        calls.append("parsed")
        raise AssertionError("parsed")

    monkeypatch.setattr(icalendar.Calendar, "from_ical", parser)
    monkeypatch.setattr(icalendar.vRecur, "from_ical", parser)
    return calls


LONG = f"FREQ=YEARLY;BYSETPOS={values(5126)}"  # 5,125 commas


@pytest.mark.parametrize(
    "raw",
    [
        obj(f"RRULE:{LONG}"),
        obj(f"rrule;X-P=1:{LONG}"),
        obj(f"EXRULE:{LONG}"),
        obj(f"RRULE :{LONG}"),  # icalendar ignores whitespace in and around a name
        obj(f"RR ULE\u00a0:{LONG}"),
        obj(f"RRULE:{LONG}").replace(b"BYSETPOS=1,", b"BYSETPOS=1,\r\n "),
        obj(f"RRULE:{LONG}").replace(b"RRULE", b"RR\r\n ULE"),
        obj(*[f"RRULE:FREQ=YEARLY;BYSETPOS={values(2000)}"] * 3),  # the lines of one object count together
        zone(LONG),
    ],
    ids=["event", "lower-case", "exrule", "space", "inner-space", "folded", "folded-name", "several-lines", "zone"],
)
def test_long_rule_lines_are_refused_before_parsing(raw: bytes, parsed: list[str]) -> None:
    with pytest.raises(ObjectSkippedError) as caught:
        run(raw)
    assert caught.value.reason == "rule_refused"
    assert parsed == []


def test_rule_lines_up_to_the_comma_limit_are_parsed() -> None:
    days = ",".join(map(str, range(1, 367)))
    run(obj(f"RRULE:FREQ=YEARLY;BYYEARDAY={days}"))
    assert caldav._prescreen(obj(f"RRULE:FREQ=YEARLY;BYSETPOS={values(5124)}"))  # 5,123 commas and one semicolon
    run(obj("SUMMARY:" + values(6000)))  # only rule lines count


def ranged(first: datetime, step: timedelta, count: int) -> list[str]:
    param = ";RANGE=THISANDFUTURE"
    return [override(first + step * i, own="", param=param) for i in range(count)]


@pytest.mark.parametrize(
    ("rule", "step"), [("FREQ=WEEKLY", timedelta(weeks=5)), ("FREQ=DAILY", timedelta(days=30))], ids=["weekly", "daily"]
)
def test_a_long_series_with_dozens_of_this_and_future_overrides_passes(rule: str, step: timedelta) -> None:
    first = datetime(2021, 1, 5, 10)
    assert run(series(rule, first, ranged(first, step, 48)))


def test_at_most_100_this_and_future_overrides() -> None:
    first = datetime(2025, 1, 7, 10)
    assert run(series("FREQ=DAILY", first, ranged(first, timedelta(days=1), 100)))
    with pytest.raises(ObjectSkippedError) as caught:
        run(series("FREQ=DAILY", first, ranged(first, timedelta(days=1), 101)))
    assert caught.value.reason == "too_many_components"
    plain = [override(first + timedelta(days=i), own="") for i in range(101)]
    assert run(series("FREQ=DAILY", first, plain))  # other overrides do not count


def test_bymonthday_has_at_most_62_values() -> None:
    days = [*range(1, 32), *range(-31, 0)]
    run(obj("RRULE:FREQ=MONTHLY;BYMONTHDAY=" + ",".join(map(str, days))))
    with pytest.raises(ObjectSkippedError) as caught:
        run(obj("RRULE:FREQ=MONTHLY;BYMONTHDAY=" + ",".join(map(str, [*days, 1]))))
    assert caught.value.reason == "rule_refused"
