"""Compares `convert_html` with headless Chrome on generated documents (#13).

For each set it prints how often hidden text is shown, how often visible text is lost, how many of these documents
carry the `uncertain` flag, and how many correct documents carry it as well. The documents are synthetic and provoke
malformed nesting on purpose: the shares say nothing about real mail. The generators are also used by
tests/unit/test_html_nesting.py. Run on demand (needs Google Chrome):

    PYTHONPATH=src uv run python scripts/html_browser_check.py --chrome google-chrome
"""

import argparse
import json
import random
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

from mcp_hub.sanitize import convert_html

SEED = 20261222
CHUNK = 5_000
MARKER = re.compile(r"T\d+")
HIDING = (" hidden", " style='display:none'", ' style="color:red; visibility : hidden"', ' style="DISPLAY:NONE"')
PHRASING = ("span", "b", "a", "font", "i", "strong", "em", "label", "u", "small", "x-foo")
BLOCKS = ("div", "p", "h1", "h2", "section", "center", "blockquote", "pre")
COMMON = ("div", "span", "p", "td", "tr", "li", "b", "a", "font", "table", "ul", "button", "object")
SAME_NAME = ("div", "span", "b", "a", "p", "li", "td", "form", "font", "x-foo")
BROAD = (*COMMON, *PHRASING, *BLOCKS, "form", "ol", "dl", "dt", "dd", "tbody", "thead", "th", "caption", "nav")
BROAD += ("article", "figure", "details", "summary", "marquee", "template", "body", "h3", "address", "fieldset", "main")
BROAD += ("textarea", "br", "img", "hr", "head", "style", "code", "sub", "sup", "nobr")
# A browser closes an open p at the start of one of these.
CLOSES_P = {*BLOCKS, "table", "ul", "dl", "form"}
Tokens = list[str]  # start tags, end tags and text, in document order


class Builder:
    """Well-formed HTML: every element closed, nested as the content model allows. T<n> marks each text."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.texts = 0

    def text(self) -> str:
        self.texts += 1
        return f" T{self.texts} "

    def element(self, name: str, content: Tokens, hiding: float = 0.15) -> Tokens:
        attrs = self.rng.choice(HIDING) if self.rng.random() < hiding else ""
        return [f"<{name}{attrs}>", *content, f"</{name}>"]

    def phrasing(self, depth: int, banned: frozenset[str] = frozenset()) -> Tokens:
        tokens: Tokens = []
        for _ in range(self.rng.randint(1, 3)):
            roll = self.rng.random()
            if roll < 0.55 or depth <= 0:
                tokens.append(self.text())
            elif roll < 0.62:
                tokens.append(self.rng.choice(("<br>", "<img src='x' alt=''>", "<br/>", "<!-- note -->")))
            else:
                name = self.rng.choice(PHRASING)
                if name not in banned:
                    inner = banned | {name} if name == "a" else banned
                    tokens += self.element(name, self.phrasing(depth - 1, inner))
        return tokens or [self.text()]

    def flow(self, depth: int) -> Tokens:
        tokens: Tokens = []
        for _ in range(self.rng.randint(1, 3)):
            roll = self.rng.random()
            if depth <= 0 or roll < 0.25:
                tokens += self.phrasing(1)
            elif roll < 0.55:
                name = self.rng.choice(BLOCKS)
                plain = name in {"p", "h1", "h2", "pre"}
                tokens += self.element(name, self.phrasing(2) if plain else self.flow(depth - 1))
            elif roll < 0.62:
                tokens += self.element("span", self.element("div", self.flow(depth - 1)))
            elif roll < 0.82:
                tokens += self.table(depth - 1)
            elif roll < 0.92:
                items = [self.element("li", self.flow(depth - 1)) for _ in range(self.rng.randint(1, 3))]
                tokens += self.element("ul", [token for item in items for token in item])
            elif roll < 0.96:
                pair = self.element("dt", self.phrasing(1)) + self.element("dd", self.flow(depth - 1))
                tokens += self.element("dl", pair)
            else:
                tokens += ["<style>", "p { color: red }", "</style>"]
        return tokens

    def table(self, depth: int) -> Tokens:
        rows: Tokens = []
        for _ in range(self.rng.randint(1, 2)):
            cells = [self.element("td", self.flow(depth - 1)) for _ in range(self.rng.randint(1, 2))]
            rows += self.element("tr", [token for cell in cells for token in cell])
        return self.element("table", self.element("tbody", rows, 0.03) if self.rng.random() < 0.6 else rows)

    def page(self, body: Tokens) -> Tokens:
        head: Tokens = []
        if self.rng.random() < 0.5:
            head = ["<head>", "<title>", "Title", "</title>", "<style>", ".x{}", "</style>", "</head>"]
        opening = self.rng.choice(("", "<!doctype html>"))
        return [opening, "<html>", *head, "<body>", *body, "</body>", "</html>", "\n"]


def _name(tag: str) -> str:
    return re.sub(r"[</>].*|\s.*", "", tag.lstrip("</"))


def _omit_end_tags(rng: random.Random, tokens: Tokens) -> Tokens:
    """Drops end tags that the HTML standard allows to omit."""
    kept: Tokens = []
    for token, following in zip(tokens, [*tokens[1:], ""], strict=True):
        if token in {"</li>", "</td>", "</tr>", "</dd>"} and rng.random() < 0.6:
            continue
        opens_block = following.startswith("<") and not following.startswith("</") and _name(following) in CLOSES_P
        ends_block = following.startswith("</") and _name(following) not in PHRASING
        if token == "</p>" and (opens_block or ends_block) and rng.random() < 0.6:
            continue
        kept.append(token)
    return kept


def well_formed(rng: random.Random) -> str:
    builder = Builder(rng)
    return "".join(builder.page(builder.flow(4)))


def omitted_end_tags(rng: random.Random) -> str:
    builder = Builder(rng)
    return "".join(_omit_end_tags(rng, builder.page(builder.flow(4))))


def one_end_tag_off(rng: random.Random) -> str:
    """A well-formed document with one end tag moved or dropped."""
    builder = Builder(rng)
    tokens = builder.flow(4)
    ends = [index for index, token in enumerate(tokens) if token.startswith("</")]
    if ends:
        token = tokens.pop(rng.choice(ends))
        if rng.random() < 0.5:
            tokens.insert(rng.randint(0, len(tokens)), token)
    return "".join(builder.page([*tokens, builder.text()]))


def mail_like(rng: random.Random) -> str:
    """A newsletter layout with a hidden preheader that is a cut excerpt or has a missing end tag."""
    builder = Builder(rng)
    holder = rng.choice(("span", "div", "p", "td", "font", "table", "a"))
    excerpt = builder.flow(2)
    if rng.random() < 0.6:
        excerpt = excerpt[: rng.randint(1, len(excerpt))]
    if rng.random() < 0.3:
        excerpt = _omit_end_tags(rng, excerpt)
    preheader = [f"<{holder}{rng.choice(HIDING)}>", *excerpt, *([f"</{holder}>"] if rng.random() < 0.85 else [])]
    rows = [["<tr>", "<td>", *builder.flow(1), "</td>", "</tr>"] for _ in range(rng.randint(1, 3))]
    layout = ["<table>", "<tr>", *([] if holder == "td" else ["<td>"]), *preheader]
    layout += ["</td>", "</tr>", *[token for row in rows for token in row], "</table>"]
    if rng.random() < 0.4 and holder != "td":
        layout = [*preheader, "<table>", *[token for row in rows for token in row], "</table>"]
    return "".join(builder.page([*layout, "<p>", builder.text(), "</p>"]))


def _soup(rng: random.Random, names: tuple[str, ...], slash: float = 0.0) -> str:
    builder = Builder(rng)
    parts: Tokens = [rng.choice(("", "<!doctype html>"))]
    opened: list[str] = []
    for _ in range(rng.randint(5, 25)):
        roll = rng.random()
        name = rng.choice(names)
        if roll < 0.35:
            parts.append(builder.text())
        elif roll < 0.75:
            attrs = rng.choice(HIDING) if roll < 0.47 else ""
            parts.append(f"<{name}{attrs}{'/' if rng.random() < slash else ''}>")
            opened.append(name)
        elif opened and rng.random() < 0.75:
            parts.append(f"</{opened.pop(-1 if rng.random() < 0.7 else rng.randrange(len(opened)))}>")
        else:
            parts.append(f"</{name}>")
    return "".join([*parts, builder.text()])


def mixed(rng: random.Random) -> str:
    return _soup(rng, COMMON, slash=0.1)


def same_name(rng: random.Random) -> str:
    name = rng.choice(SAME_NAME)
    return _soup(rng, (name, name, name, "form", rng.choice(BLOCKS), rng.choice(COMMON)))


def broad(rng: random.Random) -> str:
    return _soup(rng, BROAD, slash=0.05)


SETS: dict[str, tuple[Callable[[random.Random], str], int]] = {
    "well-formed": (well_formed, 20_000),
    "omitted end tags": (omitted_end_tags, 20_000),
    "one end tag off": (one_end_tag_off, 20_000),
    "mail-like": (mail_like, 20_000),
    "same name and form": (same_name, 20_000),
    "mixed": (mixed, 20_000),
    "broad": (broad, 40_000),
}


def documents(kind: str, count: int | None = None) -> Iterator[str]:
    generate, default = SETS[kind]
    for index in range(default if count is None else count):
        yield generate(random.Random(f"{SEED}/{kind}/{index}"))  # noqa: S311 - deterministic test data


# The rule of spec 080 §5.3 rule 2, applied to the tree that Chrome builds.
PAGE = """<!doctype html><script id="d" type="application/json">%s</script><pre id="o"></pre><script>
const dropped = new Set(["script", "style", "head", "template", "noscript", "svg", "iframe", "object"]);
const hides = (e) => {
  const style = (e.getAttribute("style") || "").toLowerCase().replace(/\\s+/g, "");
  return dropped.has(e.localName) || e.hasAttribute("hidden") || style.includes("display:none")
    || style.includes("visibility:hidden");
};
const data = document.getElementById("d");
const seen = JSON.parse(data.textContent).map((html) => {
  const doc = new DOMParser().parseFromString(html, "text/html");
  const walker = doc.createTreeWalker(doc, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
    (n) => n.nodeType === 1 && hides(n) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT);
  let text = "";
  while (walker.nextNode()) if (walker.currentNode.nodeType === 3) text += walker.currentNode.data + " ";
  return (text.match(/T\\d+/g) || []).join(" ");
});
data.remove();
document.getElementById("o").textContent = seen.join("|");
</script>"""


def browser_texts(chrome: str, html: list[str]) -> list[set[str]]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        page = Path(directory) / "page.html"
        page.write_text(PAGE.replace("%s", json.dumps(html).replace("<", "\\u003c")), encoding="utf-8")
        command = [chrome, "--headless", "--disable-gpu", f"--user-data-dir={directory}/profile", "--dump-dom"]
        dumped = subprocess.run([*command, page.as_uri()], check=True, capture_output=True, text=True, timeout=300)
    found = re.search(r'<pre id="o">(.*?)</pre>', dumped.stdout, re.DOTALL)
    texts = [set(MARKER.findall(text)) for text in found.group(1).split("|")] if found else []
    if len(texts) != len(html):
        raise RuntimeError("no complete answer from the browser")
    return texts


def compare(chrome: str, kind: str, count: int | None, list_missed: int) -> Counter[str]:
    result: Counter[str] = Counter()
    pending = list(enumerate(documents(kind, count)))
    missed: dict[str, list[int]] = {"shown": [], "lost": [], "flagged but equal": []}
    for start in range(0, len(pending), CHUNK):
        chunk = pending[start : start + CHUNK]
        for (index, html), wanted in zip(chunk, browser_texts(chrome, [html for _, html in chunk]), strict=True):
            text, uncertain = convert_html(html)
            got = set(MARKER.findall(text))
            shown, lost = bool(got - wanted), bool(wanted - got)
            flag = "flagged" if uncertain else "unflagged"
            result["documents"] += 1
            result[f"all {flag}"] += 1
            result[f"shown {flag}"] += shown
            result[f"lost {flag}"] += lost
            result[f"equal {flag}"] += not (shown or lost)
            if uncertain != (shown or lost):
                missed["shown" if shown else "lost" if lost else "flagged but equal"].append(index)
    for name, indexes in missed.items():
        if list_missed and indexes:
            print(f"  {kind}: {name}: {indexes[:list_missed]}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare the HTML converter and its flag with headless Chrome.")
    parser.add_argument("--chrome", default="google-chrome")
    parser.add_argument("--count", type=int, help="documents per set instead of the default")
    parser.add_argument("--list", type=int, default=0, metavar="N", help="print the index of up to N misjudged documents")
    parser.add_argument("--show", nargs=2, metavar=("SET", "INDEX"), help="print one generated document and stop")
    args = parser.parse_args()
    if args.show:
        print(SETS[args.show[0]][0](random.Random(f"{SEED}/{args.show[0]}/{args.show[1]}")))  # noqa: S311
        return 0
    print("| Set | Documents | Hidden text shown (flagged) | Visible text lost (flagged) | Correct (flagged) |")
    print("|---|---|---|---|---|")
    for kind in SETS:
        r = compare(args.chrome, kind, args.count, args.list)
        cells = [f"{r[f'{c} flagged'] + r[f'{c} unflagged']} ({r[f'{c} flagged']})" for c in ("shown", "lost", "equal")]
        print(f"| {kind} | {r['documents']} | {' | '.join(cells)} |", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
