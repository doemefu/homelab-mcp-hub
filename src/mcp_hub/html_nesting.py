"""Whether the hidden regions of `sanitize.convert_html` can be trusted (spec 080 §5.3 rule 2, #13).

The converter finds the end of a hidden region by counting tags of one name. That is right for well-formed HTML; in
malformed HTML a browser may end the hidden element elsewhere. This check follows the open elements inside a hidden
region and reports `uncertain` as soon as the nesting leaves the shapes for which both agree. It never changes the
text. It is not an HTML parser: it can miss a difference, and it can report one where there is none."""

from typing import Final

MAX_DEPTH: Final = 512  # open elements followed inside one region; anything deeper is uncertain
_NO_P: Final = -1  # no open p that a block start tag would close
_OUTER_P: Final = -2  # that p is open outside the region

_HEADINGS: Final = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_CELLS: Final = frozenset({"td", "th"})
_SECTIONS: Final = frozenset({"tbody", "thead", "tfoot"})
_TABLE_PARTS: Final = _SECTIONS | {"table", "tr"}
_NEEDS_TABLE: Final = _SECTIONS | _CELLS | {"tr", "caption", "colgroup"}
# A start tag of one of these closes an open p.
_CLOSES_P: Final = _HEADINGS | frozenset(
    {
        "address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div", "dl", "fieldset",
        "figcaption", "figure", "footer", "form", "header", "hgroup", "listing", "main", "menu", "nav", "ol", "p",
        "pre", "search", "section", "summary", "ul",
    }
)  # fmt: skip
_SCOPES: Final = _CELLS | {"table", "caption", "button", "object", "applet", "marquee", "template"}
_IMPLIED: Final = frozenset({"p", "li", "dd", "dt"})  # their end tags may be omitted
_IMPLIED_IN_TABLE: Final = _IMPLIED | _NEEDS_TABLE
# End tags that close open elements with an omitted end tag. Any other end tag must match the innermost element.
_BLOCK_ENDS: Final = _CLOSES_P | _SCOPES | _TABLE_PARTS | {"li", "dd", "dt"}
_NOT_NESTED: Final = frozenset({"a", "nobr", "button", "form"})  # a second one closes, or is dropped for, the first
_FOREIGN: Final = frozenset({"svg", "math"})
_HTML_IN_SVG: Final = frozenset({"foreignobject", "desc"})  # HTML is allowed inside these
# HTML start tags that end an svg or math element (HTML standard, "parsing main inFOREIGN"; font is left out).
_BREAKOUT: Final = _HEADINGS | frozenset(
    {
        "b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl", "dt", "em", "embed", "head", "hr",
        "i", "img", "li", "listing", "menu", "meta", "nobr", "ol", "p", "pre", "ruby", "s", "small", "span", "strong",
        "strike", "sub", "sup", "table", "tt", "u", "ul", "var",
    }
)  # fmt: skip
_ALLOWED_IN_TABLE: Final = frozenset({"style", "script", "template"})
_RAW_ROOTS: Final = frozenset(  # their content is text, not markup
    {"script", "style", "iframe", "noscript", "textarea", "title", "xmp", "noembed", "noframes"}
)
_DOCUMENT: Final = frozenset({"html", "body"})
_BEFORE_BODY: Final = frozenset({"html", "head", "meta", "link", "base", "title"})
_OPTIONAL_END: Final = _IMPLIED | _NEEDS_TABLE | _DOCUMENT | {"head"}
# Start tag: the open elements it closes, and the elements it must then be placed in.
_PLACEMENT: Final[dict[str, tuple[frozenset[str], frozenset[str]]]] = {
    "li": (_IMPLIED, frozenset({"ul", "ol", "menu", "dir"})),
    "dd": (_IMPLIED, frozenset({"dl", "div"})),
    "dt": (_IMPLIED, frozenset({"dl", "div"})),
    "td": (_IMPLIED | _CELLS, _TABLE_PARTS),
    "th": (_IMPLIED | _CELLS, _TABLE_PARTS),
    "tr": (_IMPLIED | _CELLS | {"tr", "caption", "colgroup"}, _SECTIONS | {"table"}),
    **dict.fromkeys(_SECTIONS | {"caption", "colgroup"}, (_IMPLIED_IN_TABLE, frozenset({"table"}))),
}


class NestingCheck:
    """Bounded state: at most `MAX_DEPTH` open elements, and nothing is followed any more once `uncertain` is set."""

    __slots__ = (
        "_body_closed", "_implied_p", "_once", "_open", "_outer_once", "_outer_p", "_p", "_root", "_started",
        "_tables", "uncertain",
    )  # fmt: skip

    def __init__(self) -> None:
        self.uncertain = False
        self._open: list[tuple[str, int]] = []  # inside the region: (tag, the value of `_p` before it)
        self._once: set[str] = set()  # those of `_NOT_NESTED` and `_HTML_IN_SVG` that are open
        self._root = ""  # tag of the hidden element
        self._p = _NO_P  # index in `_open` of the p that a block start tag would close
        self._implied_p = False  # such a p was closed, so its own end tag may still follow
        self._outer_p = False  # state outside the region
        self._outer_once: set[str] = set()
        self._tables = 0
        self._started = False  # the body has begun
        self._body_closed = False

    def visible_start(self, tag: str) -> None:
        if tag == "p":
            self._outer_p = True
        elif tag in _CLOSES_P or tag in _SCOPES:
            self._outer_p = False
        if tag == "table":
            self._tables += 1
        elif tag in _NOT_NESTED:
            self._outer_once.add(tag)
        if tag not in _BEFORE_BODY:
            self._started = True

    def visible_end(self, tag: str) -> None:
        if tag in _BLOCK_ENDS:
            self._outer_p = False
        if tag == "table":
            self._tables = max(self._tables - 1, 0)
        else:
            self._outer_once.discard(tag)

    def visible_text(self, data: str) -> None:
        if self._started and not self._body_closed:
            return
        if data.strip():
            self._started = True
            self.uncertain |= self._body_closed  # a browser keeps a hidden body open to the end of the document

    def open_region(self, tag: str) -> None:
        """The hidden element itself."""
        if self.uncertain:
            return
        if (
            (tag in _NEEDS_TABLE and not self._tables)  # a browser drops this tag
            or (tag == "form" and "form" in self._outer_once)  # and this one
            or (tag in _DOCUMENT and self._started)  # and hides the whole document for this one
        ):
            self.uncertain = True
            return
        if tag in _CLOSES_P:
            self._outer_p = False
        self._open, self._once, self._root, self._implied_p = [], set(), tag, False
        self._p = _OUTER_P if self._outer_p else _NO_P
        self._push(tag)

    def close_region(self, *, implied: bool = False) -> None:
        """The converter ended the region; `implied`: a head that ends where the body starts."""
        if self._open and not implied:
            self.uncertain = True
        self._open = []
        self._body_closed |= self._root in _DOCUMENT

    def start(self, tag: str, *, hiding: bool = False, void: bool = False, self_closing: bool = False) -> None:
        """A start tag inside the region. A `hiding` body or html tag hides the whole document in a browser, wherever
        it stands; without a hiding attribute it is ignored."""
        foreign = self._root in _FOREIGN and not self._once & _HTML_IN_SVG
        if (hiding and tag in _DOCUMENT and self._root not in _DOCUMENT) or (foreign and tag in _BREAKOUT):
            self.uncertain = True
        if self.uncertain or void or (foreign and self_closing) or self._root in _RAW_ROOTS:
            return
        if not self._open or self._breaks_nesting(tag):
            self.uncertain = True
            return
        if tag in _CLOSES_P and self._p >= 0:
            self._pop()
            self._implied_p = True
        self._push(tag)

    def end(self, tag: str) -> None:
        """An end tag inside the region (no void element)."""
        if self.uncertain or (self._root in _RAW_ROOTS and tag != self._root):
            return
        if self._open and self._open[-1][0] != tag:
            if tag == "p" and self._p == _NO_P and self._implied_p:
                self._implied_p = False
                return
            if tag in _BLOCK_ENDS:
                self._close_implied(_IMPLIED_IN_TABLE if tag in _TABLE_PARTS else _IMPLIED, until=tag)
        if not self._open or self._open[-1][0] != tag:
            self.uncertain = True
            return
        self._pop()

    def text(self, data: str) -> None:
        """Text inside the region: a browser moves text out of a hidden table or head."""
        if self.uncertain or (self._open and self._open[-1][0] not in _TABLE_PARTS and self._root != "head"):
            return
        if data.strip() and (not self._open or self._open[-1][0] == "head" or self._only_table_parts()):
            self.uncertain = True

    def finish(self, *, cut: bool) -> None:
        """End of the document inside the region: an end tag is missing, unless the document itself was cut."""
        if not self._open or not (cut or self._root in _OPTIONAL_END):
            self.uncertain = True

    def _breaks_nesting(self, tag: str) -> bool:
        placement = _PLACEMENT.get(tag)
        if placement is not None:
            self._close_implied(placement[0])
            return self._open[-1][0] not in placement[1]
        top = self._open[-1][0]
        if tag in self._once or tag in self._outer_once or (tag in _HEADINGS and top in _HEADINGS):
            return True
        if top in _TABLE_PARTS and (tag == "table" or (tag not in _ALLOWED_IN_TABLE and self._only_table_parts())):
            return True
        if tag == "table":  # closes a p or not, depending on the doctype
            return self._p in (0, _OUTER_P)
        # Harmless only when that p is the innermost element and not the hidden element itself.
        return tag in _CLOSES_P and self._p != _NO_P and not 0 < self._p == len(self._open) - 1

    def _only_table_parts(self) -> bool:
        return all(tag in _TABLE_PARTS for tag, _ in self._open)

    def _close_implied(self, tags: frozenset[str], until: str = "") -> None:
        while len(self._open) > 1 and self._open[-1][0] in tags and self._open[-1][0] != until:
            self._pop()

    def _push(self, tag: str) -> None:
        if len(self._open) >= MAX_DEPTH:
            self.uncertain = True
            return
        self._open.append((tag, self._p))
        if tag == "p":
            self._p = len(self._open) - 1
        elif tag in _SCOPES:
            self._p = _NO_P
        if tag in _NOT_NESTED or tag in _HTML_IN_SVG:
            self._once.add(tag)

    def _pop(self) -> None:
        tag, self._p = self._open.pop()
        self._once.discard(tag)
