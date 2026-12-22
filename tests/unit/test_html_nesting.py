"""The `uncertain` flag of `convert_html` (#13): false for well-formed documents, true where the hidden regions of the
converter and a browser can differ. How often it is right on generated documents is measured against headless Chrome
by scripts/html_browser_check.py; the expected values below follow a browser."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from mcp_hub.html_nesting import MAX_DEPTH, NestingCheck
from mcp_hub.sanitize import convert_html, html_to_text


def _script() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "html_browser_check.py"
    spec = importlib.util.spec_from_file_location("html_browser_check", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_well_formed_documents_are_not_flagged() -> None:
    for html in _script().documents("well-formed", 3_000):
        assert not convert_html(html)[1], html


@pytest.mark.parametrize(
    "html",
    [
        "",
        "plain text",
        "<p>no hidden element</b></div><p>malformed, but nothing is hidden",
        "<html><head><title>T</title><style>p{}</style></head><body><p>Hello</p></body></html>\n",
        "<head><meta charset='utf-8'><title>T</title><body><p>Hello",  # the end tag of head may be omitted
        "<div style='display:none'>PREHEADER&nbsp;&zwnj;</div><table><tr><td>Hello</td></tr></table>",
        "<table><tr><td><span style='display:none'>PRE</span>Hello</td></tr></table>",
        "<table><tr style='display:none'><td>x</td></tr><tr><td>Hello</td></tr></table>",
        "<div hidden><table><tr><td>a<td>b<tr><td>c</table><ul><li>a<li>b</ul><p>a<p>b</div>Hello",  # omitted end tags
        "<span style='display:none'><table><tr><td><p>x</td></tr></table></span><p>Hello</p>",
        "<span style='display:none'><ul><li>x<li>x</ul></span><p>Hello</p>",
        "<form style='display:none'><p>x <input type='radio'></form><p>Hello</p>",
        "<div hidden><p>a<div>b</div></p></div>Hello",  # the p ends before the inner div; harmless
        "<div hidden><!-- <b> --><br><img src='x'><script>'</div>'</script></div>Hello",
        "<svg viewBox='0 0 1 1'><g><path d='M0'/></g></svg>Hello",
        "<svg><desc>x</desc><foreignObject><div><p>x</p><br/></div></foreignObject><path d='M0'/></svg>Hello",
        "<noscript><p>x</noscript>Hello",
        "<body hidden><p>x</p></body></html>\n",
        "<html hidden><head></head><body hidden>x</body></html>\n",
        "<div hidden><html><head><title>T</title></head><body>x</body></html></div>Hello",  # a quoted document
        "<a href='#'>z</a><span hidden>x<a href='#'>y</a></span>Hello",
        "<!doctype html>\n<html><head><title>T</title></head>\n<body style='display:none'>\n<p>x</p></body></html>",
        "<p hidden>x",  # the end tag of p may be omitted
        "<div hidden>" + "<div>" * 100 + "x" + "</div>" * 100 + "</div>Hello",
    ],
)
def test_agreeing_documents_are_not_flagged(html: str) -> None:
    assert not convert_html(html)[1]


@pytest.mark.parametrize(
    "html",
    [
        # An end tag inside the hidden element is missing, misplaced or out of scope.
        "<div hidden>x",
        "<div hidden><span>x</div>y",
        "<span hidden><div>x</span>y</div>",
        "<span hidden><p>x</span>y",
        "<span hidden><p>a<table></span>y",
        "<b hidden><div>x</b>y</div>",
        "<a style='display:none'><p>x</a>y</p>",
        "<li hidden><ul></li>y</ul></li>z",
        "<form hidden><div></form>y</div>",
        "<table><tr><td><span hidden>x</td><td>y</td></tr></table>",
        "<table><tr><td><span style='display:none'><p>x</p><p>x...</span></td></tr><tr><td>y</td></tr></table>",
        "<span style='display:none'><h1>x</h2></span><p>y</p>",
        "<table><tr><td><span style='display:none'>x<p/></span></td></tr><tr><td>y</td></tr></table>",
        # The hidden element ends at an implied end tag.
        "<p hidden>x<p>y</p>z",
        "<p hidden><div>y</div></p>z",
        "<p>a<span hidden>x<div>y</div></span>z",
        "<ul><li hidden>x<li>y</ul>",
        "<table><tr><td hidden>x<td>y</tr></table>",
        # The browser drops the hidden tag, or moves content out of the hidden element.
        "<div><td hidden>y</td></div>",
        "<form><form hidden>y</form></form>",
        "<table hidden><tr>y</tr></table>",
        "<table hidden><tr><td>x</td></tr><div>y</div></table>",
        "<a hidden><a>x</a>y</a>",
        "<head>y</head>",
        # A hidden body stays hidden after its end tag.
        "<body hidden>x</body>y",
        # A hidden body that comes late hides the text before it as well.
        "<p>y</p><body hidden>x",
        "y<html hidden>x",
        "<div hidden>x<body hidden></body></div>y",
        "<div hidden>x<html style='display:none'></html></div>y",
        # HTML inside svg ends the svg.
        "<svg><body hidden/></svg>y",
        "<svg><p>y</p></svg>",
        "<svg><g/><div/>y</svg>",
        "<svg><img src='x'/>y</svg>",
        # An element outside that the browser closes, together with the hidden element, at the inner start tag.
        "<a href='#'>z<span hidden>x<a href='#'>y</a></span></a>",
        "<button>z<span hidden>x<button>y</button></span></button>",
        # The converter gives up and hides the rest.
        "<div hidden><select><option>x</select></div>y",
        "<script><!--<script></script>x</script>-->y",
        "<div hidden>" + "<b>" * MAX_DEPTH + "x" + "</b>" * MAX_DEPTH + "</div>y",
    ],
)
def test_malformed_hidden_elements_are_flagged(html: str) -> None:
    assert convert_html(html)[1]


def test_a_cut_document_is_not_flagged_for_its_missing_end() -> None:
    html = "<p>Hello</p><style>p { color: r"
    assert convert_html(html, cut=True) == (html_to_text(html), False)
    assert convert_html(html)[1]
    assert convert_html("<span hidden><div>x</span>y", cut=True)[1]  # wrong before the cut


def test_state_is_bounded() -> None:
    check = NestingCheck()
    check.open_region("div")
    for _ in range(MAX_DEPTH * 3):
        check.start("b")
    assert check.uncertain
    assert len(check._open) == MAX_DEPTH
