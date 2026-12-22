"""Read-only CalDAV adapter (spec 080 rev. 4.4 §5.2 get_events, §5.4, §6.1, D58).

Discovery (principal -> calendar home -> calendars) and one calendar-query REPORT per calendar, all through httpx2
with the credential-destination rule, read as streams capped at 5 MiB; expansion on the client with
recurring-ical-events. Blocking; the tool layer runs it through providers.base.run_blocking. Returns unsanitised text.

This is the only module that imports icalendar, recurring-ical-events or dateutil (a unit test enforces it). `expand()`
is the single guarded entry point for parsing and expanding one calendar object (pre-screen, rule screen, per-object
time-zone isolation, CPU deadline, caps; spec 080 rev. 4.5 D62); the ICS-feed adapter of a later story must use it.
"""

import hashlib
import logging
import re
import sys
import threading
import time as clocks
import warnings
import xml.etree.ElementTree as ET
import xml.parsers.expat
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from types import FrameType
from typing import Any, Final, Literal, NoReturn, cast
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import dateutil.rrule
import httpx2
import icalendar
import recurring_ical_events
import recurring_ical_events.series.rrule as _library_rrule
from icalendar.error import GloballyUniqueTZIDGuessed
from icalendar.timezone import tzp
from recurring_ical_events.adapters.event import EventAdapter

from mcp_hub.logging import log_event
from mcp_hub.providers.base import MAX_HTTP_RESPONSE_BYTES, PROVIDER_TIMEOUT_SECONDS, ProviderError, read_capped
from mcp_hub.sanitize import FIELD_LIMITS, validate_timezone

_DAV: Final = "{DAV:}"
_CALDAV: Final = "{urn:ietf:params:xml:ns:caldav}"
REPLACEMENT_CHARACTER: Final = "\ufffd"
_XML_FORBIDDEN: Final = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
MAX_XML_DEPTH: Final = 32  # a multistatus is about 8 levels deep
MAX_XML_ELEMENTS: Final = 100_000  # per response (spec 080 rev. 4.5, review 19 F2)
_XML_ENCODING: Final = re.compile(rb"\s*<\?xml[^>]*?encoding\s*=\s*[\"']([A-Za-z0-9._-]+)[\"']")
RAW_TEXT_FACTOR: Final = 4  # third-party text is cut to 4x its output field limit at extraction (worker thread)
_WIDEN: Final = timedelta(days=1)  # query and expansion window widened on both sides (spec 080 rev. 4.4 §5.4)
# Bounded expansion (spec 080 rev. 4.5 D62). Each calendar object is screened before the expansion library sees it,
# expanded under a CPU deadline, and the whole call is capped by instance counts and a cooperative time budget.
ALLOWED_FREQUENCIES: Final = frozenset({"YEARLY", "MONTHLY", "WEEKLY", "DAILY"})
MAX_RECURRENCE_DATES: Final = 1000  # RDATE values and EXDATE values, each counted per object
MAX_OBJECT_BYTES: Final = 1024 * 1024  # the lines of one calendar object that are read, as they are parsed
MAX_RAW_OBJECT_BYTES: Final = 4 * MAX_OBJECT_BYTES  # raw object, refused before any regex runs on it
# Lines that are read, per object: icalendar builds an object of one to two KiB for each, whatever its length. 999
# overrides with a dozen properties each are about 12,000.
MAX_LINES_PER_OBJECT: Final = 20_000
# Lines inside VTIMEZONEs cost more: icalendar may parse the object twice, and each zone is written out and read again.
# 1,000 zone sub-components of six or seven lines fit.
MAX_ZONE_LINES: Final = 8_000
MAX_COMPONENTS_PER_OBJECT: Final = 1000  # VEVENT components (master and overrides) per object
MAX_TIMEZONES_PER_OBJECT: Final = 20  # VTIMEZONE components per object (real objects carry one to three)
_ORDINAL_DAY: Final = re.compile(r"^\s*[+-]?\d")  # BYDAY entry with an ordinal, e.g. 1MO, -1FR
# BYHOUR lists are allowed (<= 24 a day) and BYSECOND has one value. With a BYMINUTE list the times of day (BYHOUR
# count x BYMINUTE count) are held to the same 24, so no rule puts more instances into the window than BYHOUR can.
MAX_TIMES_PER_DAY: Final = 24
# Values per rule part. The longest useful list has one value per day of a year.
MAX_RULE_PART_VALUES: Final = 366
MAX_MONTH_DAYS: Final = 62  # BYMONTHDAY: 1 to 31 and -1 to -31; dateutil searches the list for every day
# The library searches the RANGE=THISANDFUTURE overrides for every occurrence: the work is their product.
MAX_THIS_AND_FUTURE_OVERRIDES: Final = 100
EARLIEST_START: Final = date(1900, 1, 1)  # only for DAILY and WEEKLY rules (iterated from DTSTART)
# dateutil keeps every occurrence it iterates from DTSTART (60-90 bytes each) and the CPU deadline does not bound
# memory: a rule whose estimated occurrences up to the window end exceed this is refused before expansion.
MAX_ITERATED_OCCURRENCES: Final = 20_000
# Master occurrences iterated again for overrides (see _repeated_iterations), summed over the object. Leaves room for
# a weekly series with 600 such overrides (about 180,000); about 0.3-0.8 s CPU on a laptop.
MAX_REPEATED_ITERATIONS: Final = 200_000
# dateutil looks at every day of a yearly or monthly period, so such a period costs about that many daily ones.
_PERIOD_COST: Final = {"YEARLY": 20, "MONTHLY": 4, "WEEKLY": 1, "DAILY": 1}
# Only RFC 5545 rule parts (dateutil also understands BYEASTER and others the bound does not model), and only where
# RFC 5545 allows them for the frequency (second confirmation pass of PR #11, E1/E2).
RFC5545_RULE_PARTS: Final = frozenset(
    {
        "FREQ",
        "UNTIL",
        "COUNT",
        "INTERVAL",
        "BYSECOND",
        "BYMINUTE",
        "BYHOUR",
        "BYDAY",
        "BYMONTHDAY",
        "BYYEARDAY",
        "BYWEEKNO",
        "BYMONTH",
        "BYSETPOS",
        "WKST",
    }
)
# icalendar parses and serialises every listed value before a part can be counted, so the commas and semicolons of all
# RRULE and EXRULE lines of one object are limited before parsing: every part of one rule at its longest.
MAX_RULE_SEPARATORS: Final = len(RFC5545_RULE_PARTS) * MAX_RULE_PART_VALUES
_PARTS_NOT_ALLOWED: Final = {
    "DAILY": frozenset({"BYWEEKNO", "BYYEARDAY"}),
    "WEEKLY": frozenset({"BYWEEKNO", "BYYEARDAY", "BYMONTHDAY"}),
    "MONTHLY": frozenset({"BYWEEKNO", "BYYEARDAY"}),
    "YEARLY": frozenset(),
}
_EARLY_START_FREQUENCIES: Final = frozenset({"DAILY", "WEEKLY"})
# Rules inside a VTIMEZONE (PR #15 review F1). icalendar builds every VTIMEZONE whose TZID zoneinfo does not know
# while it parses the object, with dateutil's tzical, which compiles each STANDARD/DAYLIGHT rule with the occurrence
# cache on; every UTC-offset lookup then iterates that rule from the sub-component's DTSTART. Real zones change at
# most twice a year: one month, one weekday (-1SU, 2SU, SU) and at most a week of month days.
ZONE_RULE_PARTS: Final = frozenset({"FREQ", "INTERVAL", "BYMONTH", "BYDAY", "BYMONTHDAY", "UNTIL", "COUNT", "WKST"})
MAX_ZONE_MONTH_DAYS: Final = 7  # BYMONTHDAY=8,9,10,11,12,13,14;BYDAY=SU, older generators' "second Sunday"
MAX_ZONE_RECURRENCE_DATES: Final = 200  # RDATE values per VTIMEZONE; they also count towards MAX_RECURRENCE_DATES
MAX_INSTANCES_PER_OBJECT: Final = 1000
MAX_INSTANCES_PER_CALL: Final = 2000  # per account and call
# Thread CPU time per object (parse, screening, expansion). 4 s rather than 2 s: the cluster's slowest nodes are
# several times slower than a laptop, and an extreme but legitimate series must not be skipped there (D62).
OBJECT_CPU_SECONDS: Final = 4.0
CLOCK_SAMPLE_EVENTS: Final = 64  # the trace hook reads the CPU clock every 64 call events (cuts its overhead)
EXPANSION_BUDGET_SECONDS: Final = 5.0  # monotonic, per account and call, checked between objects
SLOW_OBJECT_CACHE_SIZE: Final = 1000
# REPORT bodies held per account and call (discovery bodies have their own 5 MiB cap and do not count). Calendars are
# fetched sequentially in path order; the cap drops whole calendars from the end of that order (D62).
MAX_REPORT_BYTES_PER_CALL: Final = 5 * 1024 * 1024  # one maximal response uses the whole budget
# icalendar's own unfold rule (parser.content_line.UFOLD), so the pre-screen sees exactly what the parser sees.
# The repetition is possessive (same matches): a backtracking `*` kept state per blank line, ~290 MB on 4.6 MiB.
_UNFOLD: Final = re.compile(rb"(?:(?<!\n)\r\n|(?<![\r\n])\n)(?:\r?\n)*+[ \t]")
_LINE: Final = re.compile(rb"[^\r\n]+")
_RECURRING_SEARCH: Final = re.compile(rb"(?im)^(?:RRULE|RDATE)[;:]")
# Parameters may be quoted and contain ":" or ";" (icalendar splits at the first unquoted colon).
_BEGIN_VEVENT: Final = re.compile(rb'(?i)^BEGIN(?:;(?:[^;:"]|"[^"]*+")*+)*+:VEVENT[ \t]*$')
_BEGIN_VTIMEZONE: Final = re.compile(rb'(?i)^BEGIN(?:;(?:[^;:"]|"[^"]*+")*+)*+:VTIMEZONE[ \t]*$')
# Characters str.splitlines() treats as line boundaries besides CR and LF (review of PR #15, G1). The hub and icalendar
# split lines on CR/LF only, dateutil's tzical with str.splitlines(): such a character inside a value would be one
# line to the screens and two to dateutil. Calendar data is UTF-8 (encoded from the XML text), so each is one fixed
# byte sequence; a test derives the set from Python itself.
LINE_BOUNDARIES: Final = "".join(map(chr, (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)))
_LINE_BOUNDARIES_UTF8: Final = tuple(c.encode() for c in LINE_BOUNDARIES)
_PROPERTY_NAME: Final = re.compile(rb"[^;:]*")
_PROPERTY_VALUE: Final = re.compile(rb'[^;:]*(?:;(?:[^;:"]|"[^"]*+")*+)*+:(.*)')  # after the first unquoted colon
_ZONE_START: Final = re.compile(rb"\s*(\d{4})(\d{2})(\d{2})")
# icalendar builds an object for every property and parameter, and the VALUE parameter chooses its parser: a long value
# list costs memory far above the object's size, which the CPU deadline does not bound. So only the properties the hub,
# recurring-ical-events or the time-zone builder read are parsed, each with these VALUE types at most.
_DATE_TYPES: Final = frozenset({"DATE", "DATE-TIME"})
_TEXT_TYPE: Final = frozenset({"TEXT"})
_ADDRESS_TYPE: Final = frozenset({"CAL-ADDRESS"})
_OFFSET_TYPE: Final = frozenset({"UTC-OFFSET"})
_RULE_TYPE: Final = frozenset({"RECUR"})
_KEPT_PROPERTIES: Final = {
    "CALSCALE": _TEXT_TYPE,  # recurring-ical-events refuses a non-Gregorian calendar
    "UID": _TEXT_TYPE,
    "DTSTART": _DATE_TYPES,
    "DTEND": _DATE_TYPES,
    "RECURRENCE-ID": _DATE_TYPES,
    "DURATION": frozenset({"DURATION"}),
    "RRULE": _RULE_TYPE,
    "EXRULE": _RULE_TYPE,  # kept so that it is refused
    "RDATE": _DATE_TYPES | {"PERIOD"},
    "EXDATE": _DATE_TYPES,
    "SEQUENCE": frozenset({"INTEGER"}),
    "STATUS": _TEXT_TYPE,
    "SUMMARY": _TEXT_TYPE,
    "LOCATION": _TEXT_TYPE,
    "DESCRIPTION": _TEXT_TYPE,
    "ORGANIZER": _ADDRESS_TYPE,
    "ATTENDEE": _ADDRESS_TYPE,  # counted
    "TZID": _TEXT_TYPE,
    "TZNAME": _TEXT_TYPE,
    "TZOFFSETFROM": _OFFSET_TYPE,
    "TZOFFSETTO": _OFFSET_TYPE,
    # x_wr_timezone, called by recurring-ical-events, moves UTC and floating times into this zone
    "X-WR-TIMEZONE": _TEXT_TYPE,
}
# Text and people: a line of these that cannot be read is left out. Any other kept line, and BEGIN and END, can change
# the times or the structure, so the object is refused instead.
_LENIENT_PROPERTIES: Final = frozenset({"SUMMARY", "LOCATION", "DESCRIPTION", "ORGANIZER", "ATTENDEE"})
# The components icalendar registers. Every other name is written as one fixed name: icalendar creates and keeps a
# class for each new name. Names are compared in upper case as text, as icalendar does.
_COMPONENT_NAMES: Final = frozenset(
    {
        "VCALENDAR",
        "VEVENT",
        "VTIMEZONE",
        "STANDARD",
        "DAYLIGHT",
        "VALARM",
        "VTODO",
        "VJOURNAL",
        "VFREEBUSY",
        "VAVAILABILITY",
        "AVAILABLE",
    }
)
_OTHER_COMPONENT: Final = b"X-UNREAD"
# The parameters that are read, besides VALUE; all others are dropped.
_KEPT_PARAMETERS: Final = {
    **dict.fromkeys(("DTSTART", "DTEND", "RDATE", "EXDATE"), frozenset({"TZID"})),
    "RECURRENCE-ID": frozenset({"TZID", "RANGE"}),
    "ORGANIZER": frozenset({"CN"}),
}
MAX_NAME_BYTES: Final = 64
_CONTENT_LINE: Final = re.compile(rb'([^;:]*+)((?:;(?:[^;:"]|"[^"]*+")*+)*+):(.*)')  # name, parameters, value
_PARAMETER: Final = re.compile(rb';((?:[^;:"]|"[^"]*+")*+)')
MAX_PARAMETER_BYTES: Final = 1024  # TZID and CN; time-zone names are short and a shown name is 200 characters
_PARAMETER_CONTROLS: Final = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")  # icalendar cannot read a line with one
_UNQUOTED_COMMA: Final = re.compile(rb'(?:[^",\\]|"[^"]*+"|\\.)*+,')  # icalendar reads a list there


@dataclass(frozen=True, slots=True)
class RawEvent:
    calendar_href: str
    calendar_name: str | None
    uid: str
    recurrence_id: str
    all_day: bool
    start: datetime | date  # timed: aware, in the requested zone; all-day: date
    end: datetime | date  # all-day: exclusive date
    sort_key: datetime
    recurring: bool
    status: Literal["confirmed", "tentative"]
    attendee_count: int
    title: str | None
    location: str | None
    description: str | None
    organizer_name: str | None
    organizer_address: str | None
    original_timezone: str | None


class _RefusedError(Exception):
    pass


def _refuse(*_: object) -> NoReturn:
    raise _RefusedError


def _clark(name: str) -> str:
    return "{" + name if "}" in name else name  # expat "ns}local" -> ElementTree "{ns}local"


def _parse(raw: bytes) -> ET.Element:
    builder = ET.TreeBuilder()
    parser = xml.parsers.expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _refuse
    depth = elements = 0

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, elements
        depth, elements = depth + 1, elements + 1
        if depth > MAX_XML_DEPTH or elements > MAX_XML_ELEMENTS:  # a 5 MiB body could build a tree of ~600 MB
            raise _RefusedError
        builder.start(_clark(name), {_clark(key): value for key, value in attrs.items()})

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(_clark(name))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.Parse(raw, True)
    return builder.close()


def _declares_utf8(raw: bytes) -> bool:
    """UTF-8 by declaration or by default (no UTF-16/32 byte-order mark, no other declared encoding)."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return False
    declared = _XML_ENCODING.match(raw.removeprefix(b"\xef\xbb\xbf"))
    return declared is None or declared.group(1).lower() in (b"utf-8", b"utf8")


def _repaired(raw: bytes) -> bytes | None:
    """The UTF-8 document with invalid bytes and XML 1.0-forbidden code points (C0 controls except TAB, LF and CR;
    U+FFFE; U+FFFF) replaced by U+FFFD, or None when it is not UTF-8 or nothing needs repair."""
    if not _declares_utf8(raw):
        return None
    fixed = _XML_FORBIDDEN.sub(REPLACEMENT_CHARACTER, raw.decode("utf-8", "replace")).encode("utf-8")
    return fixed if fixed != raw else None


def parse_xml(raw: bytes, *, account: str | None = None) -> ET.Element:
    """Stdlib-only hardened parse (D58): expat itself refuses any DOCTYPE and any entity declaration, whatever the
    document encoding (UTF-16 included); parameter entities are never parsed; no external resource is ever fetched;
    depth and element count are bounded. The tree is built with ElementTree's TreeBuilder.

    A UTF-8 document that is not well-formed only because of invalid bytes or XML-forbidden characters is repaired
    (U+FFFD) and parsed exactly once more by the same refusing parser, so one broken object does not cost the whole
    calendar (spec 080 rev. 4.5, review 19 F4). A refusal is never retried; other encodings get no retry."""
    try:
        return _parse(raw)
    except _RefusedError:
        raise ProviderError("upstream_error", "XmlRefused") from None
    except (xml.parsers.expat.ExpatError, AssertionError):
        repaired = _repaired(raw)
    if repaired is not None:
        try:
            tree = _parse(repaired)
        except (_RefusedError, xml.parsers.expat.ExpatError, AssertionError):
            pass
        else:
            if account is not None:
                log_event(_log, logging.WARNING, "xml_encoding_repaired", account=account, capability="calendar")
            return tree
    raise ProviderError("upstream_error", "XmlRefused")


def parse_multistatus(raw: bytes, *, account: str | None = None) -> list[bytes]:
    """calendar-data of every propstat with status 200."""
    found = []
    for propstat in parse_xml(raw, account=account).iter(f"{_DAV}propstat"):
        if " 200 " not in f"{propstat.findtext(f'{_DAV}status', '')} ":
            continue
        data = propstat.find(f"{_DAV}prop/{_CALDAV}calendar-data")
        if data is not None and data.text:
            found.append(data.text.encode())
    return found


def _aware(value: datetime, floating: ZoneInfo) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=floating)


def _zone_name(value: date) -> str | None:
    """ "UTC" for a UTC DTSTART, null for floating times; otherwise a validated IANA name (spec 080 §5.2)."""
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    if value.tzinfo is UTC or (value.utcoffset() == timedelta(0) and value.tzname() == "UTC"):
        return "UTC"
    return validate_timezone(getattr(value.tzinfo, "key", None))


def _end(component: icalendar.Event, begin: date) -> date:
    if "DTEND" in component:
        return cast(date, component.decoded("DTEND"))
    if "DURATION" in component:
        return cast(date, begin + component.decoded("DURATION"))
    return begin if isinstance(begin, datetime) else begin + timedelta(days=1)


def _first(component: icalendar.cal.Component, name: str) -> object:
    """The first value of a property that may repeat (two SUMMARY lines give a list, review 19 F7)."""
    value = component.get(name)
    return value[0] if isinstance(value, list) and value else value


def _cut(value: object, field: str) -> str:
    """str(value), at most RAW_TEXT_FACTOR x the output field limit: the tool layer never cleans more than that."""
    return str(value)[: RAW_TEXT_FACTOR * FIELD_LIMITS[field]]


def _text(component: icalendar.Event, name: str, field: str, strings: dict[int, tuple[object, str]]) -> str | None:
    """The property as str, cut before it is shared. Instances of one object share the library's value objects;
    converting each only once keeps memory at the object's size instead of size x instances (D62 E)."""
    value = _first(component, name)
    if value is None:
        return None
    known = strings.get(id(value))
    if known is None:
        known = strings[id(value)] = (value, _cut(value, field))  # the value is kept alive, so its id stays unique
    return known[1]


def _overlaps(low: datetime, high: datetime, start: datetime, end: datetime) -> bool:
    return low < end and (high > start or (high == low and low >= start))  # zero-length at `from` counts


class ObjectSkippedError(Exception):
    """A calendar object the hub does not expand; `reason` is a fixed outcome for the log (spec 080 rev. 4.5 D62).
    `remember`: finding out cost noticeable CPU and does not depend on the window, so the digest is kept."""

    def __init__(self, reason: str, *, remember: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.remember = remember


class _ExpansionTooSlow(BaseException):
    """Raised by the trace hook. A BaseException, so no `except Exception` inside icalendar, recurring-ical-events or
    dateutil can swallow it; caught only at the per-object boundary in `_expand_object`."""


@dataclass(frozen=True, slots=True)
class CalendarPage:
    events: list[RawEvent]
    truncated: bool  # a cap or the time budget stopped the expansion
    skipped: int = 0  # calendar objects left out (one calendar_object_skipped line each)


class SlowObjectCache:
    """Digests of objects that hit the CPU deadline or hold a rule that never matches, with that skip reason, so a
    hostile object costs its CPU once per process, not on every call. Bounded, oldest first out, in memory only; holds
    SHA-256 digests of the raw calendar data and the fixed reason, nothing else."""

    def __init__(self, size: int = SLOW_OBJECT_CACHE_SIZE) -> None:
        self._size = size
        self._digests: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    def add(self, digest: str, reason: str = "expansion_too_slow") -> None:
        with self._lock:
            self._digests[digest] = reason
            while len(self._digests) > self._size:
                self._digests.popitem(last=False)

    def reason(self, digest: str) -> str | None:
        with self._lock:
            return self._digests.get(digest)

    def __contains__(self, digest: object) -> bool:
        with self._lock:
            return digest in self._digests

    def __len__(self) -> int:
        with self._lock:
            return len(self._digests)


SLOW_OBJECTS: Final = SlowObjectCache()


def ignore_icalendar_tzid_guess_warnings() -> None:
    """icalendar warns once per distinct "globally unique" TZID text (e.g. "/vendor/Europe/Zurich") that it maps to an
    IANA zone; with third-party content that would grow the warnings registry and the log per TZID (delta review D7).
    Narrow: this category only, which icalendar defines and raises for exactly this case. No module pattern: the
    warning is raised with stacklevel=3, so it is attributed to whichever module called into icalendar. Installed at
    import, i.e. at start-up; an "ignore" filter also keeps the warnings registry from growing."""
    warnings.filterwarnings("ignore", category=GloballyUniqueTZIDGuessed)


ignore_icalendar_tzid_guess_warnings()
# icalendar caches every VTIMEZONE whose TZID zoneinfo does not know in one process-wide map, first writer wins and
# never evicted: one object could shift another object's (or account's) events, and unique TZIDs grow it without
# bound. Each object is therefore parsed and expanded alone, with that cache emptied before and after (spec 080
# rev. 4.5 D62, "time-zone definitions are isolated per calendar object"). Held for one object only, never across
# network I/O; the CPU deadline inside bounds how long it is held.
EXPANSION_LOCK: Final = threading.Lock()


DATEUTIL_RRULESTR: Final = dateutil.rrule.rrulestr  # the original, before the guard is installed
_UNTIL_VALUE: Final = re.compile(r"UNTIL=\d{8}(?:T\d{6}Z?)?")
_NEGATIVE_COUNT: Final = re.compile(r"COUNT=-\d+")


class RuleNotApprovedError(BaseException):
    """Raised when dateutil is about to evaluate rule text the screens did not approve for this object. A
    BaseException, so icalendar's `except ValueError` retry when it builds a zone and any `except Exception` in the
    libraries cannot swallow it; caught only at the per-object boundary in `_expand_object`."""


def canonical_rule(text: str) -> tuple[str, ...]:
    """A rule's parts as dateutil reads them: upper case, in any order. recurring-ical-events re-formats a date or
    date-time UNTIL and moves it to the end, and drops negative COUNT parts, so those compare as such."""
    parts = []
    for part in text.upper().split(";"):
        if not part or _NEGATIVE_COUNT.fullmatch(part):
            continue
        parts.append("UNTIL" if _UNTIL_VALUE.fullmatch(part) else part)
    return tuple(sorted(parts))


def check_rule_text(text: str, approved: set[tuple[str, ...]], *, multi_line: bool) -> None:
    """Raise RuleNotApprovedError unless every rule dateutil would read from `text` was approved by the screens
    (review of PR #15, G1, runtime guard). Reads the text as dateutil's rrulestr does: upper case; a single rule is
    split on any whitespace, the multi-line form (time zones) with str.splitlines() and continuation lines joined; a
    line without a colon is a rule. Besides approved RRULE lines a zone may only hold DTSTART, RDATE and EXDATE."""
    upper = text.upper()
    if multi_line:
        lines: list[str] = []
        for raw_line in upper.splitlines():
            line = raw_line.rstrip()
            if line and lines and line[0] == " ":
                lines[-1] += line[1:]
            elif line:
                lines.append(line)
    else:
        lines = upper.split()
        if len(lines) != 1:
            raise RuleNotApprovedError
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon:
            name, value = "RRULE", line
        name = name.split(";")[0]
        if name == "RRULE":
            if canonical_rule(value) not in approved:
                raise RuleNotApprovedError
        elif not multi_line or name not in ("DTSTART", "RDATE", "EXDATE"):
            raise RuleNotApprovedError


def _rruleset_without_cache(*args: Any, **kwargs: Any) -> dateutil.rrule.rruleset:
    return dateutil.rrule.rruleset(*args, **{**kwargs, "cache": False})


def _isolated[T](func: Callable[[], T], approved: set[tuple[str, ...]]) -> T:
    """One object at a time, with an empty time-zone cache, without dateutil's occurrence cache for event rules, and
    with dateutil evaluating only rule text in `approved` (filled by the screens while `func` runs).

    recurring-ical-events builds its rules with rrulestr(..., cache=True) and rruleset(cache=True), so dateutil keeps
    every occurrence it iterates from DTSTART (60-90 bytes each): memory, not only CPU, grew with old or dense rules.
    The hub swaps those two names in the library module for cache=False versions while it holds the lock, and puts
    the originals back on every exit path; results are identical, memory stays flat and only CPU grows, which the
    deadline bounds (second confirmation pass of PR #11). A test pins the patch point for the pinned library.

    The guard (review of PR #15, G1) sits at both places rule text enters dateutil: that same name for event rules,
    and `dateutil.rrule.rrulestr`, which dateutil's tzical looks up on the module when icalendar builds a zone (its
    rules keep the cache: without it legitimate Outlook series reached the CPU limit). Tests pin both patch points."""

    def event_rule(text: str, **kwargs: Any) -> Any:
        check_rule_text(text, approved, multi_line=bool(kwargs.get("unfold") or kwargs.get("compatible")))
        return DATEUTIL_RRULESTR(text, **{**kwargs, "cache": False})

    def zone_rules(text: str, **kwargs: Any) -> Any:
        check_rule_text(text, approved, multi_line=bool(kwargs.get("unfold") or kwargs.get("compatible")))
        return DATEUTIL_RRULESTR(text, **kwargs)

    with EXPANSION_LOCK:
        tzp.use_zoneinfo()  # public API: a fresh, empty time-zone cache
        original_rrulestr, original_rruleset = _library_rrule.rrulestr, _library_rrule.rruleset
        _library_rrule.rrulestr = event_rule  # same call shape
        _library_rrule.rruleset = _rruleset_without_cache  # same call shape
        dateutil.rrule.rrulestr = zone_rules
        try:
            return func()
        finally:
            _library_rrule.rrulestr, _library_rrule.rruleset = original_rrulestr, original_rruleset
            dateutil.rrule.rrulestr = DATEUTIL_RRULESTR
            tzp.use_zoneinfo()  # every exit path: normal, library error, refusal, injected deadline


def _values(value: object) -> list[object]:
    return value if isinstance(value, list) else ([] if value is None else [value])


def _date_count(component: icalendar.cal.Component, name: str) -> int:
    return sum(len(getattr(value, "dts", [value])) for value in _values(component.get(name)))


def _normalise_line_boundaries(ics: bytes) -> bytes:
    """Every LINE_BOUNDARIES character replaced by a space (review of PR #15, G1)."""
    for boundary in _LINE_BOUNDARIES_UTF8:  # not re.sub: it keeps a piece per match, about 90 bytes each
        ics = ics.replace(boundary, b" ")
    return ics


def _unfold(ics: bytes) -> bytes:
    """The text with folded lines joined; written into one buffer, for the same reason."""
    unfolded, view, done = bytearray(), memoryview(ics), 0
    for fold in _UNFOLD.finditer(ics):
        unfolded += view[done : fold.start()]
        done = fold.end()
    unfolded += view[done:]
    return bytes(unfolded)


def _name(raw: bytes) -> str:
    """A property or parameter name as icalendar reads it: any case, whitespace in and around it ignored. A name
    longer than any that is read counts as unknown, before it is split."""
    raw = raw.translate(None, b" \t")
    if len(raw) > MAX_NAME_BYTES:
        return ""
    return "".join(raw.decode("utf-8", "replace").split()).upper()


def _component_name(value: bytes) -> bytes:
    """The name a BEGIN or END line is written with."""
    value = value.strip()
    name = value.decode("utf-8", "replace").strip().upper() if len(value) <= MAX_NAME_BYTES else ""
    return name.encode() if name in _COMPONENT_NAMES else _OTHER_COMPONENT


def _parameter(key: str, value: bytes) -> bytes | None:
    """A kept TZID, CN or RANGE value as it is written, or None to leave it out. Inside quotes icalendar gives a
    backslash, ":" and ";" no structural meaning, so the value of the line starts where the hub sees it start."""
    text = value.replace(b'"', b"")
    if key == "RANGE":  # recurring-ical-events compares for equality with this one word
        return text if text == b"THISANDFUTURE" else None
    unusable = len(text) > MAX_PARAMETER_BYTES or _PARAMETER_CONTROLS.search(text) is not None
    if key == "TZID":  # left out or changed, it would move the time
        if unusable or text.endswith(b"\\") or _UNQUOTED_COMMA.match(value):
            raise ObjectSkippedError("rule_refused")
    elif unusable:
        return None
    return b'"' + text + b'"'


def _read_line(line: bytes) -> tuple[str, bytes] | None:
    """(name, the line as it is parsed) for a line that is read, else None. The line is written anew with a plain name
    and only the parameters that are read, so the screens and the parsers cannot read it differently."""
    name = _name(cast(re.Match[bytes], _PROPERTY_NAME.match(line)).group(0))
    boundary = name in ("BEGIN", "END")
    allowed = _KEPT_PROPERTIES.get(name)
    if allowed is None and not boundary:
        return None
    lenient = name in _LENIENT_PROPERTIES
    content = _CONTENT_LINE.fullmatch(line)
    if content is None:
        # A bare word (badly folded text) is left out. A series must not silently become a single event.
        if name in ("RRULE", "EXRULE") or (not lenient and (b";" in line or b":" in line)):
            raise ObjectSkippedError("rule_refused")
        return None
    if boundary:  # never left out: the nesting would change
        return name, name.encode() + b":" + _component_name(content.group(3))
    if name == "ORGANIZER" and content.group(2).endswith(b"\\"):
        return None  # icalendar escapes the colon there, so the address would be cut in another place
    written: dict[str, bytes] = {}  # one per parameter, the last one, as icalendar reads a repeated one
    for parameter in _PARAMETER.finditer(content.group(2)):
        raw = parameter.group(1)
        # A backslash before ";" or ":" escapes it for icalendar, so the line would be split elsewhere.
        if not lenient and raw.endswith(b"\\"):
            raise ObjectSkippedError("rule_refused")
        key, separator, value = raw.partition(b"=")
        key_name, value = _name(key), value.strip()
        if key_name == "VALUE":  # a type the property cannot have is left out: its default parser applies
            value_type = value.decode("utf-8", "replace").strip('" \t').upper()
            passed = value_type.encode() if value_type in cast(frozenset[str], allowed) else None
        elif key_name in _KEPT_PARAMETERS.get(name, ()):
            if key_name == "TZID" and not separator:  # not the same as an empty one: the line is damaged
                raise ObjectSkippedError("rule_refused")
            passed = _parameter(key_name, value)
        else:
            continue
        if passed is None:
            written.pop(key_name, None)
        else:
            written[key_name] = passed
    head = b"".join(b";" + key.encode() + b"=" + value for key, value in written.items())
    return name, name.encode() + head + b":" + content.group(3)


def _prescreen(ics: bytes) -> bytes:
    """Cheap checks on the object before icalendar parses it (spec 080 rev. 4.5 D62 A); returns the unfolded text of
    the properties that are read, which is what gets parsed. Lines are processed one at a time and the work stops as
    soon as the kept text passes MAX_OBJECT_BYTES or MAX_LINES_PER_OBJECT. Values are counted by their separators."""
    if len(ics) > MAX_RAW_OBJECT_BYTES:
        raise ObjectSkippedError("object_too_large")
    ics = ics.removeprefix(b"\xef\xbb\xbf")  # one byte-order mark, which icalendar ignores as well
    ics = _normalise_line_boundaries(ics)  # before anything reads it; the result is also what gets parsed
    kept = bytearray()
    lines = vevents = vtimezones = rdates = exdates = rule_separators = 0
    zone_depth = 0  # open components from a VTIMEZONE on
    for match in _LINE.finditer(_unfold(ics)):
        raw = match.group(0)
        found = _read_line(raw)
        if found is None:
            # In a time zone a line without a colon may be the rest of a damaged rule, which would change times.
            if zone_depth and b":" not in raw and raw.strip():
                raise ObjectSkippedError("rule_refused")
            continue
        name, line = found
        kept += line + b"\r\n"
        lines += 1
        if len(kept) > MAX_OBJECT_BYTES or lines > MAX_LINES_PER_OBJECT:
            raise ObjectSkippedError("object_too_large")
        if zone_depth and name in ("BEGIN", "END"):
            zone_depth += 1 if name == "BEGIN" else -1
        elif _BEGIN_VTIMEZONE.match(line):
            zone_depth = 1
        if _BEGIN_VEVENT.match(line):
            vevents += 1
        elif _BEGIN_VTIMEZONE.match(line):
            vtimezones += 1
        elif name == "RDATE":
            rdates += line.count(b",") + 1
        elif name == "EXDATE":
            exdates += line.count(b",") + 1
        elif name in ("RRULE", "EXRULE"):
            rule_separators += line.count(b",") + line.count(b";")
    if vevents > MAX_COMPONENTS_PER_OBJECT or vtimezones > MAX_TIMEZONES_PER_OBJECT:
        raise ObjectSkippedError("too_many_components")
    if max(rdates, exdates) > MAX_RECURRENCE_DATES:
        raise ObjectSkippedError("too_many_dates")
    if rule_separators > MAX_RULE_SEPARATORS:
        raise ObjectSkippedError("rule_refused")
    return bytes(kept)


def _zone_rule_parts(text: str) -> dict[str, list[str]]:
    """The parts of a rule by name, with their comma-separated values; a repeated or unknown part refuses."""
    parts: dict[str, list[str]] = {}
    for part in text.split(";"):
        if not part.strip():
            continue
        name, _, values = part.partition("=")
        name = name.strip().upper()
        if name in parts or name not in ZONE_RULE_PARTS:
            raise ObjectSkippedError("rule_refused")
        parts[name] = [value.strip().upper() for value in values.split(",")]
    return parts


def _zone_rule(value: bytes) -> icalendar.vRecur:
    """The rule of a VTIMEZONE sub-component if it has the shape real zones use, else refuses. Checked on the raw
    value and on icalendar's serialisation of it, which is the text dateutil evaluates."""
    text = value.decode("utf-8", "replace")
    try:
        rule = cast(icalendar.vRecur, icalendar.vRecur.from_ical(text))
    except ValueError:
        raise ObjectSkippedError("rule_refused") from None
    for parts in (_zone_rule_parts(text), _zone_rule_parts(cast(Callable[[], bytes], rule.to_ical)().decode())):
        if (
            parts.get("FREQ") != ["YEARLY"]
            or parts.get("INTERVAL", ["1"]) != ["1"]
            or len(parts.get("BYMONTH", [])) != 1
            or len(parts.get("BYDAY", [""])) != 1
            or len(parts.get("BYMONTHDAY", [])) > MAX_ZONE_MONTH_DAYS
            or any(len(parts.get(name, [""])) != 1 for name in ("UNTIL", "COUNT", "WKST"))
        ):
            raise ObjectSkippedError("rule_refused")
    return rule


@dataclass(slots=True)
class _ZoneComponent:
    rules: list[icalendar.vRecur] = field(default_factory=list)
    start: date | None = None  # the earliest DTSTART
    last_start: date = date.min  # the last DTSTART, which is the one dateutil uses


def zone_iteration_bound(rule: icalendar.vRecur, start: date, end: date = date.max) -> int:
    """Upper bound of the occurrences of a screened zone rule (yearly, one month) from DTSTART up to `end`. A
    UTC-offset lookup iterates up to the looked-up time, which an event may place in the year 9999, hence the default.
    Per year the month holds one ordinal weekday (-1SU), at most five of one weekday (SU), or the listed month days
    that can fall on one weekday: days 7 apart, counted for positive and negative days separately (8,...,14 and SU:
    one). A property test compares it with dateutil."""
    last_year = end.year
    for until in _values(rule.get("UNTIL")):
        day = until.date() if isinstance(until, datetime) else until
        if isinstance(day, date):
            last_year = min(last_year, day.year + 1)  # a year of slack for UTC vs. local dates
    years = max(1, last_year - start.year + 1)
    ordinals, weekdays = _byday_entries(rule)
    month_days = [int(cast(int, value)) for value in _values(rule.get("BYMONTHDAY"))]
    if ordinals:
        per_year = 1
    elif weekdays and month_days:
        per_year = sum(
            max(Counter(day % 7 for day in group).values(), default=0)
            for group in ([day for day in month_days if day > 0], [day for day in month_days if day < 0])
        )
    elif weekdays:
        per_year = 5
    else:
        per_year = len(month_days) or 1  # without BYMONTHDAY the day of DTSTART
    bound = years * per_year
    counts = _values(rule.get("COUNT"))
    if counts:
        bound = min(bound, cast(int, counts[0]))
    return max(1, bound)


def _uncapped_rule(text: str, start: date, years: int = 0) -> Iterator[datetime]:
    """The occurrences of the rule without COUNT and UNTIL, from `start` moved by `years`."""
    kept = [part for part in text.split(";") if part.split("=", 1)[0].strip().upper() not in ("COUNT", "UNTIL")]
    begin = datetime.combine(start, start.time() if isinstance(start, datetime) else time())
    return iter(DATEUTIL_RRULESTR(";".join(kept), dtstart=begin.replace(year=begin.year + years)))


def _can_match(text: str, start: date) -> bool:
    """Whether dateutil finds an occurrence of the rule in the 400 years after `start`. Without one it would iterate up
    to the year 9999 on every call, whatever COUNT or UNTIL say: both end the iteration only at an occurrence.

    The Gregorian calendar repeats every 400 years (146,097 days, 20,871 whole weeks), so the rule is asked for its
    first occurrence from the same day 400 x n years later, in 9200-9599, where dateutil's own end (9999) stops the walk
    after 400-799 years. For a rule that matches this is the walk the expansion does anyway."""
    try:
        return next(_uncapped_rule(text, start, (9599 - start.year) // 400 * 400), None) is not None
    except Exception:  # dateutil cannot evaluate the rule: the expansion fails on it and the object is skipped there
        return True


def _zone_iterations(components: list[_ZoneComponent]) -> int:
    # A DTSTART that cannot be read counts from the year 1, which still bounds the iteration from above.
    return sum(zone_iteration_bound(rule, c.start or date.min) for c in components for rule in c.rules)


def _screen_zones(text: bytes) -> set[tuple[str, ...]]:
    """Refuse VTIMEZONE rules outside the shape real zones use, before icalendar parses the object and builds the
    zones (spec 080 rev. 4.5 D62 B, PR #15 review F1). Works on the pre-screened text, which is what icalendar
    parses: every component nested in a VTIMEZONE (STANDARD, DAYLIGHT or anything else) holds at most one RRULE of
    that shape and no EXRULE; RDATE values are limited per VTIMEZONE; sub-components count towards the component
    limit; and the rules of one VTIMEZONE together are held to the iteration limit up to the year 9999, the farthest
    a lookup can reach. Every VTIMEZONE is screened, including those icalendar never builds because zoneinfo knows
    the TZID. Returns the approved rules (canonical_rule) for the runtime guard."""
    approved: set[tuple[str, ...]] = set()
    open_components: list[_ZoneComponent] = []  # the VTIMEZONE itself, then the components nested in it
    closed: list[_ZoneComponent] = []
    sub_components = rdates = zone_lines = 0
    for match in _LINE.finditer(text):
        line = match.group(0)
        if not open_components:
            if _BEGIN_VTIMEZONE.match(line):
                open_components, closed, rdates = [_ZoneComponent()], [], 0
                zone_lines += 1
            continue
        zone_lines += 1
        if zone_lines > MAX_ZONE_LINES:
            raise ObjectSkippedError("object_too_large")
        name = cast(re.Match[bytes], _PROPERTY_NAME.match(line)).group(0).strip().upper()
        if name == b"BEGIN":
            open_components.append(_ZoneComponent())
            sub_components += 1
            if sub_components > MAX_COMPONENTS_PER_OBJECT:
                raise ObjectSkippedError("too_many_components")
        elif name == b"END":
            closed.append(open_components.pop())
            # icalendar builds a zone when its END line arrives; a VTIMEZONE left open is never built.
            if not open_components:
                if _zone_iterations(closed) > MAX_ITERATED_OCCURRENCES:
                    raise ObjectSkippedError("rule_refused")
                for c in closed:
                    texts = [cast(Callable[[], bytes], rule.to_ical)().decode() for rule in c.rules]
                    if not all(_can_match(text, c.last_start) for text in texts):
                        raise ObjectSkippedError("rule_refused", remember=True)
        elif name in (b"RRULE", b"EXRULE", b"RDATE", b"DTSTART"):
            content = _PROPERTY_VALUE.fullmatch(line)
            if content is None or name == b"EXRULE":
                raise ObjectSkippedError("rule_refused")
            component = open_components[-1]
            if name == b"RRULE":
                if component.rules:
                    raise ObjectSkippedError("rule_refused")
                rule = _zone_rule(content.group(1))
                component.rules.append(rule)
                approved.add(canonical_rule(cast(Callable[[], bytes], rule.to_ical)().decode()))
            elif name == b"RDATE":
                rdates += line.count(b",") + 1
                if rdates > MAX_ZONE_RECURRENCE_DATES:
                    raise ObjectSkippedError("too_many_dates")
            else:
                found = _ZONE_START.match(content.group(1))
                try:
                    begin = date(*map(int, found.groups())) if found else date.min
                except ValueError:
                    begin = date.min
                component.start = begin if component.start is None else min(component.start, begin)
                component.last_start = begin
    return approved


def _count(rule: icalendar.vRecur, part: str) -> int:
    return len(_values(rule.get(part)))


def _byday_entries(rule: icalendar.vRecur) -> tuple[int, int]:
    """(entries with an ordinal such as 1MO or -1FR, plain weekdays)."""
    ordinals = sum(1 for value in _values(rule.get("BYDAY")) if _ORDINAL_DAY.match(str(value)))
    return ordinals, _count(rule, "BYDAY") - ordinals


def iteration_bound(rule: icalendar.vRecur, start: date, window_end: date, *, capped: bool = True) -> int:
    """Upper bound of the occurrences the expansion library iterates from DTSTART up to the window end (spec 080
    rev. 4.5 D62, confirmation review C1). Deliberately conservative: periods are rounded up and each period counts
    the most occurrences its BY lists allow. A property test compares it with dateutil. COUNT and
    UNTIL end the iteration only at an occurrence; `capped=False` leaves them out to bound the periods walked."""
    end = window_end
    for until in _values(rule.get("UNTIL")) if capped else []:
        day = until.date() if isinstance(until, datetime) else until
        if isinstance(day, date):
            end = min(end, day + timedelta(days=1))  # a day of slack for UTC vs. local dates
    freq = str(_values(rule.get("FREQ"))[0]).upper()
    if end < start:
        periods = 1
    elif freq == "YEARLY":
        periods = end.year - start.year + 1
    elif freq == "MONTHLY":
        periods = (end.year - start.year) * 12 + end.month - start.month + 1
    elif freq == "WEEKLY":
        periods = (end - start).days // 7 + 2
    else:
        periods = (end - start).days + 1
    intervals = _values(rule.get("INTERVAL"))
    interval = cast(int, intervals[0]) if intervals else 1
    periods = -(-periods // interval)
    ordinals, weekdays = _byday_entries(rule)
    if freq == "YEARLY":
        if any(_count(rule, part) for part in ("BYWEEKNO", "BYYEARDAY")):
            per_period = 366
        elif (
            ordinals or weekdays
        ):  # an ordinal day once per listed month (or year), a weekday <= 5 per month / 53 a year
            if _count(rule, "BYMONTH"):
                per_period = min(366, _count(rule, "BYMONTH") * (ordinals + 5 * weekdays))
            else:
                per_period = min(366, ordinals + 53 * weekdays)
        else:  # BYMONTHDAY without BYMONTH applies to all twelve months
            months = _count(rule, "BYMONTH") or (12 if _count(rule, "BYMONTHDAY") else 1)
            per_period = min(366, months * max(1, _count(rule, "BYMONTHDAY")))
    elif freq == "MONTHLY":
        per_period = (
            min(31, ordinals + 5 * weekdays) if ordinals or weekdays else min(31, max(1, _count(rule, "BYMONTHDAY")))
        )
    elif freq == "WEEKLY":
        per_period = min(7, max(1, _count(rule, "BYDAY")))
    else:
        per_period = 1
    # dateutil's times of a day are the product of the three sets; BYSECOND carries at most one value.
    bound = periods * per_period * max(1, _count(rule, "BYHOUR")) * max(1, _count(rule, "BYMINUTE"))
    counts = _values(rule.get("COUNT"))
    # The library drops a negative COUNT and iterates on, so a non-positive one does not cap the bound.
    if capped and counts and cast(int, counts[0]) > 0:
        bound = min(bound, cast(int, counts[0]))
    positions = _count(rule, "BYSETPOS")
    if positions > 1:  # each listed position is looked up in every period
        bound = max(bound, periods * positions)
    return max(1, bound)


def _day(value: date) -> date:
    return value.date() if isinstance(value, datetime) else value


def _query_shift(components: list[icalendar.cal.Component]) -> timedelta:
    """How far the library iterates past the window end: with a RANGE=THISANDFUTURE override it widens every query by
    the time instances were moved back. The largest move of any override, because the library may take it from another
    override with the same RECURRENCE-ID."""
    overrides = [EventAdapter(c) for c in components if "RECURRENCE-ID" in c]
    if not any(override.this_and_future for override in overrides):
        return timedelta(0)
    moved = cast(timedelta, max(override.extend_query_span_by[1] for override in overrides))
    return moved + timedelta(days=1)


def _repeated_iterations(
    components: list[icalendar.cal.Component], master: tuple[icalendar.vRecur, str, date] | None, shift: timedelta
) -> int:
    """Upper bound of the work repeated for overrides, in daily periods: for each one with recurrence properties of its
    own and a SEQUENCE below the master's, the library walks the master's dates and rule from the start to the first
    occurrence after the override's RECURRENCE-ID (Series.skip_core_modification). `master` is the rule, its text and
    its start."""
    masters = [c for c in components if "RECURRENCE-ID" not in c]
    sequence = max((c.get("SEQUENCE", -1) for c in masters), default=-1)
    ends = sorted(
        _day(c.decoded("RECURRENCE-ID")) + shift + timedelta(days=2)
        for c in components
        if "RECURRENCE-ID" in c and {"RRULE", "RDATE", "EXDATE"} & set(c) and c.get("SEQUENCE", -1) < sequence
    )
    dates = len(ends) * (1 + sum(_date_count(c, "RDATE") for c in masters))
    if master is None or not ends:
        return dates
    rule, text, start = master
    cost = _PERIOD_COST[str(_values(rule.get("FREQ"))[0]).upper()]

    def work(end: date) -> int:
        return cost * iteration_bound(rule, _day(start), end, capped=False)

    total = dates + sum(map(work, ends))
    if total > MAX_REPEATED_ITERATIONS:  # refused without walking the rule
        return total
    total, stop, occurrences = dates, date.min, _uncapped_rule(text, start)
    for end in ends:  # one walk over the rule for all of them
        while stop <= end and stop != date.max:
            found = next(occurrences, None)
            stop = found.date() if found is not None else date.max
        total += work(stop)
    return total


def _screen(calendar: icalendar.Calendar, window_end: date) -> set[tuple[str, ...]]:
    """Refuse shapes whose expansion cost is unbounded, by inspection only, before the expansion library runs: with
    FREQ at least daily and at most 24 times of day, a rule yields at most a few hundred instances in a widened 31-day
    window (spec 080 rev. 4.5 D62 B). One object holds one series: one UID (one per CalDAV resource,
    RFC 4791 §4.1) and at most one component with an RRULE (the master; overrides never carry one). Returns the
    approved rules (canonical_rule of the exact text the expansion library hands to dateutil) for the runtime guard."""
    approved: set[tuple[str, ...]] = set()
    components = calendar.walk("VEVENT")
    # The raw counts again, on the parsed object (belt and braces, delta review D4).
    if len(components) > MAX_COMPONENTS_PER_OBJECT or len(calendar.walk("VTIMEZONE")) > MAX_TIMEZONES_PER_OBJECT:
        raise ObjectSkippedError("too_many_components")
    rdates = sum(_date_count(c, "RDATE") for c in components)
    exdates = sum(_date_count(c, "EXDATE") for c in components)
    if max(rdates, exdates) > MAX_RECURRENCE_DATES:
        raise ObjectSkippedError("too_many_dates")
    if len({str(c.get("UID", "")) for c in components}) > 1 or sum("RRULE" in c for c in components) > 1:
        raise ObjectSkippedError("rule_refused")
    if sum(EventAdapter(c).this_and_future for c in components if "RECURRENCE-ID" in c) > MAX_THIS_AND_FUTURE_OVERRIDES:
        raise ObjectSkippedError("too_many_components")
    shift = _query_shift(components)
    master: tuple[icalendar.vRecur, str, date] | None = None
    for component in components:
        rules = _values(component.get("RRULE"))
        if len(rules) > 1 or "EXRULE" in component:
            raise ObjectSkippedError("rule_refused")
        for rule in rules:
            if not isinstance(rule, icalendar.vRecur):  # icalendar could not parse it (e.g. INTERVAL=x)
                raise ObjectSkippedError("rule_refused")
            intervals = _values(rule.get("INTERVAL"))
            if any(not isinstance(value, int) or value < 1 for value in intervals):  # INTERVAL=0 never terminates
                raise ObjectSkippedError("rule_refused")
            frequencies = {str(value).upper() for value in _values(cast(dict[str, object], rule).get("FREQ"))}
            if len(frequencies) != 1 or not frequencies <= ALLOWED_FREQUENCIES:
                raise ObjectSkippedError("rule_refused")
            # The part names of the exact string recurring-ical-events hands to dateutil (rrule.to_ical()).
            received = cast(Callable[[], bytes], rule.to_ical)().decode()
            names = [part.split("=", 1)[0].strip().upper() for part in received.split(";") if part]
            if len(set(names)) != len(names) or not set(names) <= RFC5545_RULE_PARTS:
                raise ObjectSkippedError("rule_refused")
            if set(names) & _PARTS_NOT_ALLOWED[next(iter(frequencies))]:
                raise ObjectSkippedError("rule_refused")
            parts = cast(dict[str, object], rule)
            hours, minutes, seconds = (len(_values(parts.get(part))) for part in ("BYHOUR", "BYMINUTE", "BYSECOND"))
            if seconds > 1 or (minutes > 1 and max(1, hours) * minutes > MAX_TIMES_PER_DAY):
                raise ObjectSkippedError("rule_refused")
            too_long = any(len(_values(values)) > MAX_RULE_PART_VALUES for values in parts.values())
            if too_long or len(_values(parts.get("BYMONTHDAY"))) > MAX_MONTH_DAYS:
                raise ObjectSkippedError("rule_refused")
            if "DTSTART" in component:
                begin = cast(date, EventAdapter(component).start)  # DTEND, if a broken object puts it before DTSTART
                first = _day(begin)
                # Only daily and weekly rules are held to 1900; yearly birthdays from 1604 (Apple's year-less
                # birthdays) and old monthly series stay cheap and are bounded by the estimate below.
                if frequencies & _EARLY_START_FREQUENCIES and first < EARLIEST_START:
                    raise ObjectSkippedError("start_out_of_range")
                if iteration_bound(rule, first, window_end + shift) > MAX_ITERATED_OCCURRENCES:
                    raise ObjectSkippedError("rule_refused")
                if not _can_match(received, begin):
                    raise ObjectSkippedError("rule_refused", remember=True)
                master = (rule, received, begin)
            approved.add(canonical_rule(received))
    if _repeated_iterations(components, master, shift) > MAX_REPEATED_ITERATIONS:
        raise ObjectSkippedError("rule_refused")
    return approved


def _with_cpu_deadline[T](func: Callable[[], T], seconds: float, cpu_clock: Callable[[], float]) -> T:
    """Run `func` in this thread with a call-level trace hook that raises once `seconds` of thread CPU time are used.

    Why a trace hook (spec 080 rev. 4.5 D62 §1a): dateutil's rrule iterates from DTSTART and loops without yielding
    for rules that never match, so neither instance caps nor checks between objects bound one object's CPU time, and
    a worker thread cannot be killed. The hook sees every Python call of the expansion and stops it. It is
    thread-local, CPython-specific and replaces a debugger's or coverage tool's trace function while it runs (the
    previous one is restored on every path). A library layer that catches the injected BaseException also removes
    the hook (CPython drops a raising trace function), so the CPU time is read once more after the call on every path.
    The clock is read every CLOCK_SAMPLE_EVENTS call events: reading it on every event (a syscall per generator
    resume) made a 600-override series cost 0.45 s instead of 0.30 s and a normal object 0.73 ms instead of 0.54 ms
    (0.12 s / 0.31 ms without the hook); a no-match rule is still stopped at 2.0 s.
    Rejected alternative: a killable subprocess per expansion (memory in a
    320 Mi pod, start-up cost per call)."""
    deadline = cpu_clock() + seconds
    previous = sys.gettrace()
    events = 0

    def hook(frame: FrameType, event: str, arg: object) -> None:
        nonlocal events
        events += 1
        if events >= CLOCK_SAMPLE_EVENTS:
            events = 0
            if cpu_clock() > deadline:
                raise _ExpansionTooSlow  # CPython removes a raising trace function; `finally` restores the previous
        return None  # call events only, no line tracing

    sys.settrace(hook)
    try:
        result = func()
    except Exception:
        if cpu_clock() > deadline:  # the injected exception was swallowed and turned into another one
            raise _ExpansionTooSlow from None
        raise
    finally:
        sys.settrace(previous)  # never threading.settrace: that would reach every new thread
    if cpu_clock() > deadline:  # the injected exception was swallowed and the call still returned
        raise _ExpansionTooSlow
    return result


def _expand_object(
    ics: bytes,
    *,
    href: str,
    name: str | None,
    start: datetime,
    end: datetime,
    zone: ZoneInfo,
    floating: ZoneInfo,
    cpu_seconds: float,
    cpu_clock: Callable[[], float],
) -> tuple[list[RawEvent], bool]:
    """The object's instances sorted by start, at most MAX_INSTANCES_PER_OBJECT, and whether that cap cut them."""

    window_end = (end + _WIDEN).astimezone(UTC).date() + timedelta(days=1)
    approved: set[tuple[str, ...]] = set()  # the rule text dateutil may evaluate for this object

    def work() -> list[RawEvent]:
        text = _prescreen(ics)
        approved.update(_screen_zones(text))  # icalendar builds the zones while it parses
        calendar = icalendar.Calendar.from_ical(text)
        approved.update(_screen(calendar, window_end))
        return _instances(calendar, href=href, name=name, start=start, end=end, zone=zone, floating=floating)

    try:  # lock outside, hook inside
        found = _isolated(lambda: _with_cpu_deadline(work, cpu_seconds, cpu_clock), approved)
    except _ExpansionTooSlow:
        raise ObjectSkippedError("expansion_too_slow", remember=True) from None
    except RuleNotApprovedError:
        raise ObjectSkippedError("rule_refused") from None
    found.sort(key=lambda event: event.sort_key)
    return found[:MAX_INSTANCES_PER_OBJECT], len(found) > MAX_INSTANCES_PER_OBJECT


def expand(
    ics: bytes,
    *,
    href: str,
    name: str | None,
    start: datetime,
    end: datetime,
    zone: ZoneInfo,
    floating: ZoneInfo,
    cpu_seconds: float = OBJECT_CPU_SECONDS,
    cpu_clock: Callable[[], float] = clocks.thread_time,
) -> list[RawEvent]:
    """Every instance of one calendar object overlapping [start, end): RRULE, RDATE, EXDATE and overrides expanded,
    cancelled ones omitted; timed events in `zone`, floating times placed in `floating`, all-day events as dates.
    Raises ObjectSkippedError for refused shapes and objects that exceed the CPU deadline (spec 080 rev. 4.5 D62)."""
    found, _ = _expand_object(
        ics,
        href=href,
        name=name,
        start=start,
        end=end,
        zone=zone,
        floating=floating,
        cpu_seconds=cpu_seconds,
        cpu_clock=cpu_clock,
    )
    return found


def _recurring(ics: bytes) -> bool:
    """RRULE or RDATE present (folded lines joined); decides only the expansion order, so a property name that
    appears inside a text value merely moves that object back."""
    if len(ics) > MAX_RAW_OBJECT_BYTES:
        return False  # refused by the pre-screen anyway; no regex on it
    return _RECURRING_SEARCH.search(_unfold(ics)) is not None


def _instances(
    calendar: icalendar.Calendar,
    *,
    href: str,
    name: str | None,
    start: datetime,
    end: datetime,
    zone: ZoneInfo,
    floating: ZoneInfo,
) -> list[RawEvent]:
    recurring_uids = {
        str(c.get("UID", "")) for c in calendar.walk("VEVENT") if {"RRULE", "RDATE", "RECURRENCE-ID"} & set(c)
    }
    # A cancelled master cancels the whole series, its overrides included (review 19 F11).
    cancelled_uids = {
        str(c.get("UID", ""))
        for c in calendar.walk("VEVENT")
        if "RECURRENCE-ID" not in c and str(c.get("STATUS", "")).upper() == "CANCELLED"
    }
    # A broken series raises, so the caller skips this object and logs calendar_object_skipped (spec 080 §10.2).
    query = recurring_ical_events.of(calendar, skip_bad_series=False)
    events: list[RawEvent] = []
    strings: dict[int, tuple[object, str]] = {}
    for component in query.between(start.astimezone(UTC) - _WIDEN, end.astimezone(UTC) + _WIDEN):
        if component.name != "VEVENT" or str(component.get("STATUS", "CONFIRMED")).upper() == "CANCELLED":
            continue
        if str(component.get("UID", "")) in cancelled_uids:
            continue
        begin = cast(date, component.decoded("DTSTART"))
        finish = _end(component, begin)
        all_day = not isinstance(begin, datetime)
        shown_start: datetime | date
        shown_end: datetime | date
        if all_day:
            low, high = datetime.combine(begin, time(), zone), datetime.combine(finish, time(), zone)
            shown_start, shown_end = begin, finish
        else:
            low, high = _aware(cast(datetime, begin), floating), _aware(cast(datetime, finish), floating)
            shown_start, shown_end = low.astimezone(zone), high.astimezone(zone)
        if not _overlaps(low, high, start, end):
            continue
        recurrence = component.get("RECURRENCE-ID")
        rid = recurrence.dt if recurrence is not None else begin
        if isinstance(rid, datetime) and rid.tzinfo is not None:
            rid = rid.astimezone(UTC)
        organizer = cast(icalendar.vCalAddress | None, _first(component, "ORGANIZER"))
        attendees = component.get("ATTENDEE")
        uid = str(component.get("UID", ""))
        events.append(
            RawEvent(
                calendar_href=href,
                calendar_name=name,
                uid=uid,
                recurrence_id=rid.isoformat(),
                all_day=all_day,
                start=shown_start,
                end=shown_end,
                sort_key=low.astimezone(UTC),
                recurring=uid in recurring_uids,
                status="tentative" if str(component.get("STATUS", "")).upper() == "TENTATIVE" else "confirmed",
                attendee_count=len(attendees) if isinstance(attendees, list) else int(attendees is not None),
                title=_text(component, "SUMMARY", "title", strings),
                location=_text(component, "LOCATION", "location", strings),
                description=_text(component, "DESCRIPTION", "description", strings),
                organizer_name=(
                    _cut(organizer.params["CN"], "organizer_name")
                    if organizer is not None and "CN" in organizer.params
                    else None
                ),
                organizer_address=(
                    _cut(re.sub(r"(?i)^mailto:", "", str(organizer)), "address") if organizer is not None else None
                ),
                original_timezone=None if all_day else _zone_name(begin),
            )
        )
    return events


_NS: Final = 'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"'
PRINCIPAL_BODY: Final = (
    f'<?xml version="1.0" encoding="utf-8"?><D:propfind {_NS}><D:prop><D:current-user-principal/></D:prop></D:propfind>'
)
HOME_BODY: Final = (
    f'<?xml version="1.0" encoding="utf-8"?><D:propfind {_NS}><D:prop><C:calendar-home-set/></D:prop></D:propfind>'
)
LIST_BODY: Final = (
    f'<?xml version="1.0" encoding="utf-8"?><D:propfind {_NS}><D:prop><D:resourcetype/><D:displayname/>'
    "<C:supported-calendar-component-set/></D:prop></D:propfind>"
)
REPORT_BODY: Final = (
    f'<?xml version="1.0" encoding="utf-8"?><C:calendar-query {_NS}>'
    "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
    '<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">'
    '<C:time-range start="{start}" end="{end}"/>'
    "</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>"
)
_ICLOUD_HOST: Final = "caldav.icloud.com"
_ICLOUD_PARTITION: Final = re.compile(r"^p[0-9]{1,3}-caldav\.icloud\.com$")  # ASCII digits only
_MAX_REDIRECTS: Final = 3
_REDIRECTS: Final = frozenset({301, 302, 307, 308})
_log = logging.getLogger("mcp_hub.providers.caldav")

ClientFactory = Callable[[str, str, float], httpx2.Client]


@dataclass(frozen=True, slots=True)
class CalendarRef:
    href: str
    name: str | None


_DEFAULT_PORTS: Final = {"https": 443, "http": 80}


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) with the scheme's default port filled in; None when the URL has no usable host or port."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:  # e.g. "+443" or "443.evil.example": refused, never guessed
        return None
    if not parts.hostname or parts.scheme not in _DEFAULT_PORTS:
        return None
    return parts.scheme, parts.hostname, port if port is not None else _DEFAULT_PORTS[parts.scheme]


def allowed_host(configured: str, target: str) -> bool:
    """Credentials go only to the configured scheme/host/port, or - for iCloud - to its pNN-caldav partition hosts
    on port 443 (spec 080 rev. 4.4 §6.1, D58). Checked before every request, including redirects and discovered
    hrefs. An explicit default port equals no port (iCloud returns absolute hrefs with ":443"); any other port must
    match the configured one. The registry only accepts https URLs, so targets are https in production."""
    a, b = _origin(configured), _origin(target)
    if a is None or b is None or a[0] != b[0]:
        return False
    if a == b:
        return True
    return a[:2] == ("https", _ICLOUD_HOST) and b[2] == 443 and bool(_ICLOUD_PARTITION.fullmatch(b[1]))


class _OverBudgetError(Exception):
    """A REPORT body would exceed the remaining byte budget of the call (not the 5 MiB per-response cap)."""


def _read_within(chunks: Iterable[bytes], budget: int) -> bytes:
    """The body if it fits `budget`; beyond it the bytes are dropped and the rest drained without storing, up to
    the 5 MiB per-response cap, only to tell `too_large` (one response too big) from the call's byte budget."""
    buffer = bytearray()
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > MAX_HTTP_RESPONSE_BYTES:
            raise ProviderError("too_large", "ResponseTooLarge")
        if total <= budget:
            buffer += chunk
        elif buffer:
            buffer = bytearray()  # never parse a partial multistatus
    if total > budget:
        raise _OverBudgetError
    return bytes(buffer)


def default_client(username: str, password: str, timeout: float) -> httpx2.Client:
    return httpx2.Client(auth=(username, password), timeout=timeout, trust_env=False, follow_redirects=False)


def _provider_error(exc: Exception) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    cause = type(exc).__name__
    if isinstance(exc, TimeoutError | httpx2.TimeoutException):
        return ProviderError("upstream_timeout", cause)
    if isinstance(exc, OSError | httpx2.TransportError):
        return ProviderError("unreachable", cause)
    return ProviderError("upstream_error", cause)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _href(element: ET.Element | None, base: str) -> str | None:
    node = element.find(f"{_DAV}href") if element is not None else None
    return urljoin(base, node.text.strip()) if node is not None and node.text else None


class CalDavCalendarSource:
    def __init__(
        self,
        account_id: str,
        *,
        url: str,
        username: str,
        password: str,
        include: Literal["all"] | list[str],
        timeout: float = PROVIDER_TIMEOUT_SECONDS,
        client_factory: ClientFactory = default_client,
        clock: Callable[[], float] = clocks.monotonic,
        cpu_clock: Callable[[], float] = clocks.thread_time,
        slow_objects: SlowObjectCache = SLOW_OBJECTS,
    ) -> None:
        self._account, self._url, self._include = account_id, url, include
        self._username, self._password, self._timeout = username, password, timeout
        self._factory = client_factory
        self._clock, self._cpu_clock, self._slow_objects = clock, cpu_clock, slow_objects
        self._deadline = float("inf")  # set per call; no new request after it (review 19 F12)

    def _client(self) -> httpx2.Client:
        self._deadline = self._clock() + self._timeout
        return self._factory(self._username, self._password, self._timeout)

    def _request(
        self, client: httpx2.Client, method: str, url: str, body: str, depth: str, budget: int | None = None
    ) -> tuple[str, bytes]:
        """One DAV request; follows at most 3 redirects by hand, each target checked with allowed_host first."""
        for _ in range(_MAX_REDIRECTS + 1):
            if self._clock() > self._deadline:  # the caller has given up: stop sending
                raise ProviderError("upstream_timeout", "CallDeadline")
            if not allowed_host(self._url, url):
                raise ProviderError("upstream_error", "ForeignHost")
            # Uncompressed bodies only: the 5 MiB cap must apply before any decoding (review 19 F3).
            headers = {"Depth": depth, "Content-Type": "application/xml; charset=utf-8", "Accept-Encoding": "identity"}
            with client.stream(method, url, content=body.encode(), headers=headers) as response:
                if response.status_code in _REDIRECTS and "location" in response.headers:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code in (401, 403):
                    raise ProviderError("auth_expired", "HttpUnauthorized")
                if response.status_code != 207:
                    raise ProviderError("upstream_error", "UnexpectedStatus")
                if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                    raise ProviderError("upstream_error", "ContentEncoding")
                if budget is not None:
                    return url, _read_within(response.iter_bytes(), budget)
                return url, read_capped(response.iter_bytes())
        raise ProviderError("upstream_error", "TooManyRedirects")

    def _principal(self, client: httpx2.Client) -> str:
        base, raw = self._request(client, "PROPFIND", self._url, PRINCIPAL_BODY, "0")
        principal = _href(parse_xml(raw, account=self._account).find(f".//{_DAV}current-user-principal"), base)
        if principal is None:
            raise ProviderError("upstream_error", "NoPrincipal")
        return principal

    def _calendars(self, client: httpx2.Client) -> list[CalendarRef]:
        principal = self._principal(client)
        base, raw = self._request(client, "PROPFIND", principal, HOME_BODY, "0")
        home = _href(parse_xml(raw, account=self._account).find(f".//{_CALDAV}calendar-home-set"), base)
        if home is None:
            raise ProviderError("upstream_error", "NoCalendarHome")
        base, raw = self._request(client, "PROPFIND", home, LIST_BODY, "1")
        found = []
        for response in parse_xml(raw, account=self._account).iter(f"{_DAV}response"):
            href = _href(response, base)
            if href is None or response.find(f".//{_DAV}resourcetype/{_CALDAV}calendar") is None:
                continue
            components = response.find(f".//{_CALDAV}supported-calendar-component-set")
            if components is not None and not any(
                comp.get("name", "").upper() == "VEVENT" for comp in components.iter(f"{_CALDAV}comp")
            ):
                continue  # task-only list: no REPORT spent on it; kept when the property is absent
            name = response.findtext(f".//{_DAV}displayname")
            found.append(CalendarRef(href=href, name=_cut(name.strip(), "calendar_name") if name else None))
        return found

    def check(self) -> None:
        """Status check (spec 080 §7.4): one PROPFIND for current-user-principal."""
        try:
            with self._client() as client:
                self._principal(client)
        except Exception as exc:
            raise _provider_error(exc) from None

    def calendars(self) -> list[CalendarRef]:
        try:
            with self._client() as client:
                return self._calendars(client)
        except Exception as exc:
            raise _provider_error(exc) from None

    def events(self, start: datetime, end: datetime, zone: ZoneInfo, floating: ZoneInfo) -> CalendarPage:
        try:
            with self._client() as client:
                selected = [c for c in self._calendars(client) if self._include == "all" or c.name in self._include]
                selected.sort(key=lambda calendar: urlsplit(calendar.href).path)  # the byte cap cuts from the end
                body = REPORT_BODY.format(start=_stamp(start - _WIDEN), end=_stamp(end + _WIDEN))
                objects: list[tuple[CalendarRef, bytes]] = []
                remaining = MAX_REPORT_BYTES_PER_CALL
                stopped: str | None = None
                for calendar in selected:  # sequential: the byte accounting needs no locking
                    try:
                        _, raw = self._request(client, "REPORT", calendar.href, body, "1", budget=remaining)
                    except _OverBudgetError:
                        stopped = "byte_cap"  # this calendar is dropped whole; no further calendar is requested
                        break
                    remaining -= len(raw)
                    objects += [(calendar, ics) for ics in parse_multistatus(raw, account=self._account)]
            return self._expand_all(objects, start, end, zone, floating, stopped=stopped)
        except Exception as exc:
            raise _provider_error(exc) from None

    def _expand_all(
        self,
        objects: list[tuple[CalendarRef, bytes]],
        start: datetime,
        end: datetime,
        zone: ZoneInfo,
        floating: ZoneInfo,
        stopped: str | None = None,
    ) -> CalendarPage:
        """Single events first, recurring objects after them, so a hostile series cannot crowd out single events;
        stops at MAX_INSTANCES_PER_CALL or EXPANSION_BUDGET_SECONDS (spec 080 rev. 4.5 D62)."""
        objects = sorted(objects, key=lambda pair: _recurring(pair[1]))  # stable: response order kept otherwise
        events: list[RawEvent] = []
        skipped = 0
        started = self._clock()
        for calendar, ics in objects:
            if self._clock() - started > EXPANSION_BUDGET_SECONDS:
                stopped = stopped or "time_budget"
                break
            digest = hashlib.sha256(ics).hexdigest()
            if (known := self._slow_objects.reason(digest)) is not None:
                self._skipped(outcome=known)
                skipped += 1
                continue
            try:  # one broken or refused calendar object never fails the account (spec 080 §10.2)
                found, cut = _expand_object(
                    ics,
                    href=calendar.href,
                    name=calendar.name,
                    start=start,
                    end=end,
                    zone=zone,
                    floating=floating,
                    cpu_seconds=OBJECT_CPU_SECONDS,
                    cpu_clock=self._cpu_clock,
                )
            except ObjectSkippedError as exc:
                if exc.remember:
                    self._slow_objects.add(digest, exc.reason)
                self._skipped(outcome=exc.reason)
                skipped += 1
                continue
            except Exception as exc:
                self._skipped(exception=type(exc).__name__)
                skipped += 1
                continue
            if cut:
                stopped = stopped or "instance_cap"
            room = MAX_INSTANCES_PER_CALL - len(events)
            if len(found) > room:
                events += found[:room]
                stopped = stopped or "instance_cap"
                break
            events += found
        if stopped is not None:
            log_event(
                _log,
                logging.INFO,
                "expansion_stopped",
                account=self._account,
                capability="calendar",
                outcome=stopped,
                result_count=len(events),
            )
        return CalendarPage(events=events, truncated=stopped is not None, skipped=skipped)

    def _skipped(self, **fields: str) -> None:
        log_event(
            _log, logging.WARNING, "calendar_object_skipped", account=self._account, capability="calendar", **fields
        )
