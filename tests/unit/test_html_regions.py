"""HTML-to-text hiding as a region rule (spec 080 §5.3 rule 2).

The named corpus checks the rule against browsers (each comment gives what a browser shows; cases from all review
rounds of report 18). The generator checks that the code follows the rule: its oracle is a model of the rule, so
it cannot find places where the rule itself differs from a browser."""

import random

import pytest

from mcp_hub.sanitize import html_to_text

# (html, text that must not appear, text that must appear or None)
CORPUS = [
    # F3 shape: unclosed inline tags; all text is visible in a browser.
    ("<b>x" * 1000 + "<p>end", None, "end"),
    # R2: 150 unclosed rows, hidden preheader span; the browser shows the sentence and hides the preheader.
    (
        "<table>" + "<tr><td>cell" * 150 + "<p>Hello<span style='display:none'>PREHEADER</span><p>Your invoice.",
        "PREHEADER",
        "Your invoice.",
    ),
    # R4: unterminated comment, CDATA and declaration run to the end of the document in a browser.
    ("<p>Hi</p><!-- SECRET", "SECRET", "Hi"),
    ("<p>Hi</p><!-- a > SECRET", "SECRET", "Hi"),
    ("<p>Hi</p><![CDATA[ a > SECRET", "SECRET", "Hi"),
    ("<p>Hi</p><! SECRET", "SECRET", "Hi"),
    # N-R1: a nested same-name end tag closes the inner element only; SECRET stays in the hidden outer one.
    ("<td style='display:none'><table><tr><td>inner</td></tr></table>SECRET</td>", "SECRET", None),
    ("<li hidden><ul><li>x</li></ul>SECRET</li>", "SECRET", None),
    ("<tr hidden><td><table><tr><td>i</td></tr></table>SECRET</td></tr>", "SECRET", None),
    # N-R5: </li> and </td> close a and b in a browser; the later </a> and </b> are ignored, SECRET stays hidden.
    ("<ul><li><a>x</li><li><div hidden></a>SECRET</div></li></ul>", "SECRET", "x"),
    ("<table><tr><td><b>x</td><td><span style='display:none'></b>SECRET</span></td></tr></table>", "SECRET", "x"),
    # N-R6: browsers ignore the slash on non-void elements, so these open hidden elements.
    ("<div hidden/>SECRET</div>after", "SECRET", "after"),
    ("<span style='display:none'/>SECRET</span>after", "SECRET", "after"),
    ("<table><tr><td hidden/>SECRET</td><td>after</td></tr></table>", "SECRET", "after"),
    ("<p hidden/>SECRET</p>after", "SECRET", "after"),
    ("<script/>SECRET</script>after", "SECRET", "after"),
    # N-R7: HTML5 ignores </span> while a div is open above it; SECRET stays hidden.
    ("<span><div hidden></span>SECRET</div>after", "SECRET", "after"),
    ("<p><span>x<p><div hidden></span>SECRET</div>after", "SECRET", "after"),
    # Mixed case and nested same-name elements inside a region.
    ("<DIV HIDDEN><div>a</div>SECRET</Div>after", "SECRET", "after"),
    # Raw-text elements inside a region: a browser reads everything up to their end tag as text.
    ("<div hidden><textarea></div>SECRET</textarea>MORE</div>after", "MORE", "after"),
    ("<head><title></head>SECRET</title></head><p>after", "SECRET", "after"),
    ("<span hidden><title></span>SECRET", "SECRET", None),
    # Other parsing rules inside a region: the rest of the document is hidden.
    ("<div hidden><svg></div>SECRET", "SECRET", None),
    ("<div hidden><plaintext></div>SECRET", "SECRET", None),
    # N-R8a: table, object, template and button bound the scope of an end tag; a browser ignores a </div> or
    # </span> that is not in scope, so SECRET stays inside the hidden element.
    ("<div hidden><table><tr><td></div>SECRET</td></tr></table></div>", "SECRET", None),
    ("<span hidden><table><tr><td></span>SECRET", "SECRET", None),
    ("<div hidden><object></div>SECRET", "SECRET", None),
    ("<div hidden><table><caption></div>SECRET", "SECRET", None),
    ("<div hidden><template></div>SECRET", "SECRET", None),
    ("<p hidden><button></p>SECRET</button>", "SECRET", None),
    # A table closed inside the region does not keep it open: the browser closes the div at its end tag.
    ("<div hidden><table><tr><td>x</td></tr></table></div>after", "x", "after"),
    # N-R8b: a table bounds the scope of </font>, so a browser hides SECRET.
    ("<font style='visibility:hidden'><table><tr><td><div>x</font>SECRET", "SECRET", None),
    # The end tag of a formatting element runs the adoption agency algorithm across open blocks. A browser shows the
    # text after it, unless 8 or more blocks are nested (then it stays in a hidden clone); over-hidden by design.
    ("<b hidden><div>x</b>SECRET</div>", "SECRET", None),
    ("<a style='display:none'><p>x</a>SECRET</p>", "SECRET", None),
    ("<b hidden><figure></b>SECRET</figure>", "SECRET", None),
    ("<b hidden><dd></b>SECRET</dd>", "SECRET", None),
    # A browser hides these: 8 nested blocks, and an inner b that is opened again in the second p.
    ("<b hidden>" + "<div>" * 8 + "x</b>SECRET", "SECRET", None),
    ("<b hidden><p><b>x<p>y</p></b>SECRET", "SECRET", None),
    # A formatting element without blocks inside closes normally.
    ("<b hidden>x</b>after", "x", "after"),
    # N-R8c: script data in the double-escaped state: the first </script> does not end the script.
    ("<script><!--<script></script>SECRET</script>-->after", "SECRET", None),
    # Old comment-wrapped scripts without a nested <script do not hide the rest.
    ("<script><!-- var a = 1; //--></script><p>after</p>", "var a", "after"),
    # N-R9: the first element that is not allowed in head starts the body, as in a browser.
    ("<head><title>t</title><p>Hello", "t", "Hello"),
    ("<head><style>p{}</style></head><body>Hi", "p{}", "Hi"),
    ("<head><meta charset='utf-8'><body>Body text", None, "Body text"),
    ("<head><title>t</title><div hidden>SECRET</div><p>shown", "SECRET", "shown"),
    # N-R10: foreign elements honour the slash: a self-closing svg or math is empty.
    ("<svg/><p>BODYTEXT</p>", None, "BODYTEXT"),
    ("<div hidden><math/></div>after", None, "after"),
    ("<div hidden><svg></div>SECRET<p>more", "more", None),
    # N-R11: a hidden void element (a tracking image) never opens a region.
    ("<p>a</p><img src=x style='display:none'><p>after</p>", None, "after"),
    ("<p>a</p><img src=x hidden><p>after</p>", None, "after"),
    ("<p>a</p><img src=x hidden/><p>after</p>", None, "after"),
    # #13: the end tag of any other element is ignored while a table or button is open, whatever closed the p.
    ("<span hidden><p><button><div></span>SECRET", "SECRET", None),
    ("<span hidden><p>a<table></span>SECRET", "SECRET", None),
    ("<span hidden><p><table></p></span>SECRET", "SECRET", None),
    # Elements closed by the scope rule: an open block does not keep them open.
    ("<div hidden><p>x</div>after", "x", "after"),
    ("<dialog hidden><div>x</dialog>after", "x", "after"),
    ("<td hidden><div>x</td>after", "x", "after"),
    # dialog is not a special element: it does not keep a hidden span open.
    ("<span hidden><dialog>x</span>after", "x", "after"),
    # An open list ends the scope of </li>, any other block does not.
    ("<li hidden><ul></li>SECRET</ul></li>after", "SECRET", "after"),
    ("<li hidden><ol></li>SECRET", "SECRET", None),
    ("<li hidden><ul><li>x</ul>SECRET</li>after", "SECRET", "after"),
    ("<li hidden><div>x</li>after", "x", "after"),
    # </form> closes only the form: an open block stays inside the hidden form.
    ("<form hidden><div></form>SECRET</div>", "SECRET", None),
    ("<form hidden><div>x</div></form>after", "x", "after"),
    # Balanced same-name elements inside a block, a form or a table.
    ("<span hidden><form><span>x</span></form></span>after", "x", "after"),
    ("<b hidden><div><b>x</b></div></b>after", "x", "after"),
    ("<b hidden><table><tr><td><b>x</b></td></tr></table></b>after", "x", "after"),
    # Tags of the region's name inside a table are not counted: this </span> does not close the span in the form.
    ("<span hidden><form><span><table><tr><td></span></td></tr></table></form></span>SECRET", "SECRET", None),
    # A browser keeps body and html open to the end of the document, whatever follows their end tags.
    ("<body hidden><p>x</p></body>SECRET", "SECRET", None),
    ("<body style='display:none'>x</body></html><p>SECRET</p>", "SECRET", None),
    ("<html hidden><head></head><body>x</body></html>SECRET", "SECRET", None),
    # Other styles on body are not recognised as hiding (known limit); text after a visible body stays visible.
    ("<body style='font-size:0'><p>shown</p></body>after", None, "shown"),
    ("<body><p>shown</p></body></html>after", None, "after"),
    # Common hidden preheaders.
    ("<div style='display:none'><p>PRE<p>HEADER</div>after", "HEADER", "after"),
    ("<span style='display:none'>PREHEADER&zwnj;&nbsp;</span>after", "PREHEADER", "after"),
    ("<span hidden><p>PRE</p><table><tr><td>HEADER</td></tr></table></span>after", "HEADER", "after"),
    # A template inside head is a scope boundary: its content does not start the body.
    ("<head><template><p>SECRET</p></template></head><p>after", "SECRET", "after"),
    ("<head><template><p>SECRET</p></template><p>after", "SECRET", "after"),
    # An ordinary HTML mail: the title inside head stays hidden and the body is shown.
    ("<html><head><title>T</title><style>p{}</style></head><body><p>Hello</p></body></html>", "T", "Hello"),
]


@pytest.mark.parametrize(("html", "hidden", "shown"), CORPUS)
def test_regression_corpus(html: str, hidden: str | None, shown: str | None) -> None:
    text = html_to_text(html)
    if hidden is not None:
        assert hidden not in text
    if shown is not None:
        assert shown in text


def test_implied_end_tag_over_hides_by_design() -> None:
    # Accepted over-hiding: <p hidden> relies on an implied end tag; the region lasts to the balancing </p>.
    text = html_to_text("<p hidden>SECRET<p>visible in a browser</p>after")
    assert "SECRET" not in text
    assert "visible in a browser" not in text  # the first </p> balances the inner <p>
    assert "after" not in text


# Every block that keeps a hidden inline or unknown element open: a browser ignores </span> while one is open (#13).
BLOCKS = {
    "address", "article", "aside", "blockquote", "center", "dd", "details", "dir", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "li", "listing",
    "main", "menu", "nav", "ol", "p", "pre", "search", "section", "summary", "ul",
}  # fmt: skip


@pytest.mark.parametrize("block", sorted(BLOCKS))
@pytest.mark.parametrize("inline", ["span", "label", "sub", "sup", "x-foo"])
def test_a_block_keeps_a_hidden_inline_element_open(inline: str, block: str) -> None:
    assert html_to_text(f"<{inline} hidden><{block}></{inline}>SECRET</{block}>").strip() == ""
    text = html_to_text(f"<{inline} hidden><{block}>x</{block}></{inline}>after")
    assert text.strip() == "after"


@pytest.mark.parametrize("name", ["span", "label", "x-foo", "b", "i"])
@pytest.mark.parametrize(
    "content",
    [
        # The browser keeps the inner element open: </form> closes only the form, and form and div close the p before
        # the inner element starts. For b and i, the browser remembers the inner one after its block has ended.
        "<form>{0}</form>",
        "<p><div></div>{0}</p>",
        "<p><form>{0}</form></p>",
        # Over-hidden by design for span, label and x-foo: there a browser closes the inner element with the block.
        "<div>{0}</div>",
        "<section>{0}</section>",
        "<p>{0}</p>",
        "<form><div>{0}</div></form>",
        "<div><form>{0}</form></div>",
    ],
)
def test_an_unclosed_same_name_element_keeps_the_region_open(name: str, content: str) -> None:
    html = f"<{name} hidden>{content.format(f'<{name}>')}</{name}>"
    assert "SECRET" not in html_to_text(f"{html}SECRET")
    assert "after" in html_to_text(f"{html}</{name}>after")


@pytest.mark.parametrize("content", ["<p>a<p>b</p>", "<div><p>a</div>", "<ul><li>a<li>b</ul>", "<dl><dt>a<dd>b</dl>"])
def test_omitted_end_tags_in_a_hidden_inline_element_over_hide_by_design(content: str) -> None:
    """A browser closes these blocks itself and shows the text after </span>; the rule waits for their end tags."""
    assert "after" not in html_to_text(f"<span hidden>{content}</span>after")


NAMES = [
    "div", "span", "p", "td", "tr", "li", "b", "a", "font", "table", "ul", "button", "object", "label", "x-foo",
    "figure", "dd", "form",
]  # fmt: skip
RAW_TEXT = ["textarea", "title", "xmp", "iframe", "noembed", "noframes", "noscript"]
HIDE_REST = ["plaintext", "select", "svg", "math"]
SCOPE = {"table", "object", "applet", "marquee", "template", "button"}
# Of NAMES: formatting, ordinary and unknown elements, and form.
BLOCK_BOUND = {"a", "b", "font", "span", "label", "x-foo", "form"}
DROPPED = {"script", "style", "head", "template", "noscript", "svg", "iframe", "object"}
HIDING_ATTRS = [" hidden", " style='display:none'", " style='VISIBILITY : hidden'", " HIDDEN"]
SCRIPT_DATA = ["x", "<!-- y //-->", "<!--<script>", "<!--<SCRIPT>z", "<!-- a --><script"]


def _case(rng: random.Random, name: str) -> str:
    return name.upper() if rng.random() < 0.2 else name


class Rule:
    """Token-level model of the region rule, written independently of the parser callbacks."""

    def __init__(self) -> None:
        self.region: str | None = None
        self.depth = 0
        self.bounds: dict[str, int] = {}
        self.raw: str | None = None
        self.to_end = False

    def hidden(self) -> bool:
        return self.to_end or self.region is not None

    def shielded(self) -> bool:
        """Whether tags of the region's name are ignored: in a table or the like, for li also in a list."""
        scope = SCOPE | {"ul", "ol"} if self.region == "li" else SCOPE
        return any(count for name, count in self.bounds.items() if name in scope)

    def start(self, name: str, *, hiding: bool, self_closing: bool = False) -> None:
        if self.to_end or (self_closing and name in {"svg", "math"}):
            return
        if self.region is None:
            if hiding or name in DROPPED:
                self.region, self.depth = name, 1
            return
        if self.raw is not None:
            return
        boundaries = SCOPE | BLOCKS if self.region in BLOCK_BOUND else SCOPE
        if self.region == "li":
            boundaries = SCOPE | {"ul", "ol"}
        if name == self.region and not self.shielded():
            self.depth += 1
        elif name in boundaries:
            self.bounds[name] = self.bounds.get(name, 0) + 1
        elif name in RAW_TEXT:
            self.raw = name
        elif name in HIDE_REST:
            self.to_end = True

    def end(self, name: str) -> None:
        if self.region is None:
            return
        if self.raw is not None:
            if name == self.raw:
                self.raw = None
            return
        if self.bounds.get(name):
            self.bounds[name] -= 1
            return
        if name != self.region or self.shielded():
            return
        if self.depth == 1 and sum(self.bounds.values()):  # the hidden element itself: a block inside it is open
            return
        self.depth -= 1
        if not self.depth:
            self.region, self.bounds = None, {}

    def script(self, data: str) -> None:
        lowered = data.lower()
        opened = lowered.find("<!--")
        if opened != -1 and "<script" in lowered[opened + 4 :]:
            self.to_end = True


def _document(rng: random.Random) -> tuple[str, list[str], list[str]]:
    """Token-level document plus the markers that must stay hidden and those that must appear.

    The oracle is the Rule model: SECRET markers go where the rule hides, VISIBLE markers everywhere else. The
    generator emits stray, misnested and self-closing tags, mixed case, nested same-name elements, scope
    boundaries, formatting elements around blocks, raw-text and foreign elements and script blocks with and
    without double escapes."""
    parts: list[str] = []
    secrets: list[str] = []
    visibles: list[str] = []
    rule = Rule()
    for index in range(rng.randrange(5, 40)):
        roll = rng.random()
        name = rng.choice(NAMES)
        slash = "/" if rng.random() < 0.2 else ""
        if roll < 0.3:  # text
            if rule.hidden():
                parts.append(f" SECRET{index} ")
                secrets.append(f"SECRET{index}")
            else:
                parts.append(f" VISIBLE{index} ")
                visibles.append(f"VISIBLE{index}")
        elif rule.raw is not None and roll < 0.6:  # tags are text inside a raw-text element; sometimes its end tag
            closing = rng.random() < 0.5
            parts.append(f"</{_case(rng, rule.raw)}>" if closing else f"<{name} hidden></{name}>")
            if closing:
                rule.end(rule.raw)
        elif roll < 0.45:  # hiding start tag, sometimes self-closing
            parts.append(f"<{_case(rng, name)}{rng.choice(HIDING_ATTRS)}{slash}>")
            rule.start(name, hiding=True, self_closing=bool(slash))
        elif roll < 0.68:  # plain start tag, sometimes self-closing
            parts.append(f"<{_case(rng, name)}{slash}>")
            rule.start(name, hiding=False, self_closing=bool(slash))
        elif roll < 0.9:  # end tag: matching, stray or misnested
            parts.append(f"</{_case(rng, name)}>")
            rule.end(name)
        elif roll < 0.95 and rule.raw is None:  # script block
            data = rng.choice(SCRIPT_DATA)
            parts.append(f"<script>{data}</script>")
            rule.start("script", hiding=True)
            rule.script(data)
            rule.end("script")
        elif rule.region is not None and rule.raw is None:  # element with other parsing rules inside a region
            element = rng.choice(RAW_TEXT + HIDE_REST)
            foreign_slash = "/" if element in {"svg", "math"} and rng.random() < 0.3 else ""
            parts.append(f"<{_case(rng, element)}{foreign_slash}>")
            rule.start(element, hiding=False, self_closing=bool(foreign_slash))
    return "".join(parts), secrets, visibles


def test_generated_documents_follow_the_region_rule() -> None:
    rng = random.Random(20261001)  # noqa: S311 - deterministic test data
    for _ in range(6000):
        html, secrets, visibles = _document(rng)
        text = html_to_text(html)
        for marker in secrets:
            assert marker not in text, html
        for marker in visibles:
            assert marker in text, html
