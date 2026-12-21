"""The scenario builders of scripts/memory_probe.py for search_messages (WP13d, T8): the fakes are what the memory gate
measures, so their shape is pinned (hit counts, hostile sizes, cap and window); and the gate's decision (#84)."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

from mcp_hub.providers import base, caldav, deadline, imap, imap_thread
from mcp_hub.providers.graph import MAX_LIST_RESPONSE_BYTES
from mcp_hub.providers.imap_session import MAX_SEARCH_CANDIDATES
from mcp_hub.tools.common import parse_timestamp
from mcp_hub.tools.mail import window_start


def _load() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "memory_probe.py"
    spec = importlib.util.spec_from_file_location("memory_probe", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def probe() -> ModuleType:
    return _load()


def test_search_answers_one_hit_above_the_cap_in_every_searched_folder(probe: ModuleType) -> None:
    server = probe.search_server()
    client = server.client()
    for name in ("INBOX", "Sent Messages", "Archive"):
        client.select_folder(name, readonly=True)
        assert len(client.search(b"NOT DRAFT TEXT alpha")) == probe.SEARCH_HITS == MAX_SEARCH_CANDIDATES + 1
        literal = client._raw_command_untagged(b"SEARCH", [b"CHARSET", b"UTF-8", b"TEXT", "größe".encode()], uid=True)
        assert len(literal[0].split()) == probe.SEARCH_HITS


def test_search_query_has_three_words_one_non_ascii(probe: ModuleType) -> None:
    words = probe.SEARCH_QUERY.split(" ")
    assert len(words) == 3
    assert [w.isascii() for w in words] == [True, True, False]


def test_search_candidate_rows_are_hostile_and_the_chosen_items_heavy(probe: ModuleType) -> None:
    inbox = probe.search_messages_of(True)
    bulk = probe.search_messages_of(False)
    assert len(inbox) == len(bulk) == probe.SEARCH_HITS
    assert max(len(m.headers or b"") for m in bulk.values()) > 8000  # about 8 KiB, cut by the candidate FETCH
    heavy = [m for m in inbox.values() if len(m.headers or b"") > 64 * 1024]
    assert len(heavy) == probe.SEARCH_CHOSEN
    assert all(len(m.text) >= 4096 for m in heavy)
    newest_real = min(m.internaldate for m in heavy if m.internaldate is not None)
    assert newest_real > max(m.internaldate for m in bulk.values() if m.internaldate is not None)
    assert newest_real > datetime.now(UTC) - timedelta(days=30)


def test_search_fetch_builds_a_structure_of_the_configured_parts(probe: ModuleType) -> None:
    server = probe.search_server()
    client = server.client()
    client.select_folder("INBOX", readonly=True)
    rows = client.fetch([probe.SEARCH_HITS], ["BODYSTRUCTURE"])
    structure = rows[probe.SEARCH_HITS][b"BODYSTRUCTURE"]
    assert len(structure[0]) == probe.STRUCTURE_PARTS - 1


def test_list_window_is_accepted_today(probe: ModuleType) -> None:
    assert window_start(parse_timestamp(probe.list_since(), "since"), datetime.now(UTC))


def _get(probe: ModuleType, transport: httpx2.MockTransport, path: str, **params: str) -> httpx2.Response:
    with httpx2.Client(transport=transport, base_url="https://graph.microsoft.com/v1.0") as client:
        return client.get(path, params=params)


def test_search_graph_refuses_the_first_search_and_answers_the_halved_one_within_the_cap(probe: ModuleType) -> None:
    transport = probe.search_graph_transport()
    first = _get(probe, transport, "/me/messages", **{"$top": "100"})
    assert len(first.content) > MAX_LIST_RESPONSE_BYTES  # the hub refuses it as too_large
    retry = _get(probe, transport, "/me/messages", **{"$top": "50"})
    assert 0.9 * MAX_LIST_RESPONSE_BYTES < len(retry.content) <= MAX_LIST_RESPONSE_BYTES
    assert len(json.loads(retry.content)["value"]) >= 50


def test_search_graph_folder_lists_are_full_and_move_below_the_bound(probe: ModuleType) -> None:
    transport = probe.search_graph_transport()
    folder = probe.SEARCH_GRAPH_IDS["archive"]
    path = f"/me/mailFolders/{folder}/messages"
    first = _get(probe, transport, path, **{"$top": "101"})
    values = json.loads(first.content)["value"]
    assert len(values) == probe.SEARCH_GRAPH_ITEMS
    assert 0.9 * MAX_LIST_RESPONSE_BYTES < len(first.content) <= MAX_LIST_RESPONSE_BYTES
    assert {v["parentFolderId"] for v in values} == {folder}
    frontier = min(v["receivedDateTime"] for v in values)
    second = _get(probe, transport, path, **{"$top": "101", "$filter": f"receivedDateTime lt {frontier}"})
    assert max(v["receivedDateTime"] for v in json.loads(second.content)["value"]) < frontier


def test_search_graph_answers_the_three_folders_of_all_and_no_other(probe: ModuleType) -> None:
    transport = probe.search_graph_transport()
    found = {name: _get(probe, transport, f"/me/mailFolders/{name}").status_code for name in probe.GRAPH_WELL_KNOWN}
    assert {n for n, code in found.items() if code == 200} == {"inbox", "sentitems", "archive"}


MIB = 2**20
EVENTS = "low 0, high 0, max 0, oom 0, oom_kill 0, oom_group_kill 0"


def _round(probe: ModuleType, **changes: Any) -> Any:
    full = {"searches": ((50, ("result_cap",), ()),) * 4, "calendar": (42, 0, 0), "structures": 200, "bodies": 200}
    return probe.SearchRound(**(full | changes))


def _failures(probe: ModuleType, done: Any, peak: str = str(241 * MIB), events: str = EVENTS) -> list[str]:
    found: list[str] = probe.gate_failures([_round(probe), done], peak, events, max_mib=290, searches=4)
    return found


def test_gate_passes_on_full_rounds_up_to_the_limit(probe: ModuleType) -> None:
    assert _failures(probe, _round(probe)) == []
    assert _failures(probe, _round(probe), peak=str(290 * MIB)) == []


@pytest.mark.parametrize(
    ("peak", "events"),
    [
        (str(290 * MIB + 1), EVENTS),
        ("n/a", EVENTS),
        ("", EVENTS),
        (str(241 * MIB), EVENTS.replace("oom_kill 0", "oom_kill 1")),
        (str(241 * MIB), "n/a"),
        (str(241 * MIB), "oom_group_kill 0"),
    ],
    ids=["above", "peak-unreadable", "peak-empty", "oom-kill", "events-unreadable", "oom-kill-missing"],
)
def test_gate_fails_on_the_memory_figures(probe: ModuleType, peak: str, events: str) -> None:
    assert len(_failures(probe, _round(probe), peak, events)) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"searches": ((50, (), ()),) * 3 + ((49, (), ()),)},
        {"searches": ((50, (), ()),) * 3 + ((50, ("time_limit",), ()),)},
        {"searches": ((50, (), ()),) * 3 + ((50, (), ("upstream_timeout",)),)},
        {"searches": ((50, (), ()),) * 3},
        {"structures": 198},
        {"bodies": 198},
        {"calendar": None},
        {"calendar": (41, 0, 0)},
        {"calendar": (42, 1, 0)},
        {"calendar": (42, 0, 1)},
    ],
    ids=[
        "items",
        "time-limit",
        "account-error",
        "search-missing",
        "structures",
        "bodies",
        "calendar-missing",
        "events",
        "skipped",
        "calendar-error",
    ],
)
def test_gate_fails_when_a_round_did_less_than_the_full_work(probe: ModuleType, changes: dict[str, Any]) -> None:
    assert len(_failures(probe, _round(probe, **changes))) == 1


def test_gate_fails_without_a_round(probe: ModuleType) -> None:
    assert probe.gate_failures([], str(MIB), EVENTS, max_mib=290, searches=4) == ["no round ran"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--calls", "0"],
        ["--accounts", "0"],
        ["--parallel", "0"],
        ["--time-scale", "0"],
        ["--accounts", "1", "--max-peak-mib", "290"],
        ["--accounts", "2", "--max-peak-mib", "290"],  # without the calendar scenario
    ],
)
def test_arguments_that_would_measure_too_little_are_refused(
    probe: ModuleType, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["memory_probe.py", "--scenario", "search", *arguments])
    with pytest.raises(SystemExit) as stopped:
        probe.main()
    assert stopped.value.code == 2


def test_served_structures_and_bodies_are_counted(probe: ModuleType) -> None:
    client = probe.search_server().client()
    client.select_folder("INBOX", readonly=True)
    structures, bodies = probe.SERVED.structures, probe.SERVED.bodies
    uids = [probe.SEARCH_HITS - 1, probe.SEARCH_HITS]
    client.fetch(uids, ["BODYSTRUCTURE", "BODY.PEEK[HEADER.FIELDS (SUBJECT)]<0.2048>"])
    client.fetch(uids, ["BODY.PEEK[1]<0.4096>"])
    assert (probe.SERVED.structures - structures, probe.SERVED.bodies - bodies) == (2, 2)


def test_time_scale_reaches_the_values_the_hub_uses(probe: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The effective values, not the constants: some are bound by name or as default arguments at import."""
    for module, name in (
        (deadline, "SOFT_STOP_SECONDS"),
        (base, "PROVIDER_TIMEOUT_SECONDS"),
        (imap, "BODY_RESERVE_SECONDS"),
        (imap_thread, "BODY_RESERVE_SECONDS"),
        (caldav, "EXPANSION_BUDGET_SECONDS"),
        (caldav, "OBJECT_CPU_SECONDS"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))  # restored after the test
    probe.scale_time_limits(10)
    call = deadline.CallDeadline.start(lambda: 0.0)
    assert (call.soft_seconds, call.hard_seconds) == (160.0, 200.0)
    mailbox = probe.search_factory("icloud")
    for elapsed, spent in ((119.0, False), (121.0, True)):
        mailbox._deadline = deadline.CallDeadline(0.0, 160.0, 200.0, lambda now=elapsed: now)
        assert mailbox._reserve_spent() is spent
    assert probe.source("icloud", "nonascii-240k", 1)._timeout == 200.0
    assert (caldav.EXPANSION_BUDGET_SECONDS, caldav.OBJECT_CPU_SECONDS) == (50.0, 40.0)
