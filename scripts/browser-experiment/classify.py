"""Block classification for the browser experiment: does a page look like a bot check / block page?

The verdict is the browser MCP's own detect_block() (host/mcp/servers/browser/browser_core.py), so "blocked" here
means exactly what the MCP would call "Blocked by site". This module only feeds it from page HTML: the title, the
visible text (no script/style) and which of the MCP's marker selectors (BLOCK_MARKERS, WEAK_MARKERS) are present,
matched with a small parser for the selector forms those use (tag, #id, .class, [attr*='value']).

What it returns is metadata only, for the results JSON: blocked or not, a fixed kind code, the marker names and
the matched block phrase (a short piece of a block page, never content). Stdlib only; tests feed it fixture HTML.
"""

import html.parser
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
for _p in (ROOT / "host/lib", ROOT / "host/mcp/servers/browser"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import browser_core  # noqa: E402
import web_rules  # noqa: E402  (host/lib: the block regexes; browser_core imports only what it uses)

HIDDEN = {"script", "style", "noscript", "template", "head", "svg"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
SIMPLE_RE = re.compile(r"^(?P<tag>[a-z][a-z0-9]*)?(?P<id>#[\w-]+)?(?P<cls>(\.[\w-]+)*)"
                       r"(?:\[(?P<attr>[\w-]+)\*=['\"](?P<val>[^'\"]+)['\"]\])?$", re.I)

# Fixed codes for the results (the MCP's reason text can quote a page title; these never do).
KINDS = {
    "Cloudflare bot check": "cloudflare", "PerimeterX bot check": "perimeterx", "DataDome bot check": "datadome",
    "Imperva bot check": "imperva", "Akamai bot check": "akamai", "Amazon CAPTCHA": "amazon-captcha",
    "CAPTCHA": "captcha", "rate limit (HTTP 429)": "rate-limit", "block page (HTTP 403)": "bare-403",
}


def parse_selector(sel):
    """One simple selector -> (tag, id, classes, (attr, value) or None). ValueError for anything else."""
    m = SIMPLE_RE.match(sel.strip())
    if not m or not sel.strip():
        raise ValueError(f"unsupported selector {sel!r}")
    classes = tuple(c for c in (m["cls"] or "").split(".") if c)
    attr = (m["attr"].lower(), m["val"]) if m["attr"] else None
    return ((m["tag"] or "").lower() or None, (m["id"] or "")[1:] or None, classes, attr)


def matches(simple, tag, attrs):
    want_tag, want_id, classes, attr = simple
    if want_tag and tag != want_tag:
        return False
    if want_id and attrs.get("id") != want_id:
        return False
    have = set((attrs.get("class") or "").split())
    if any(c not in have for c in classes):
        return False
    if attr and attr[1] not in (attrs.get(attr[0]) or ""):
        return False
    return True


MARKERS = [(name, [parse_selector(s) for s in sel.split(",")])
           for sel, name in {**browser_core.BLOCK_MARKERS, **browser_core.WEAK_MARKERS}.items()]


class _Page(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.text, self.tags = [], [], []
        self.stack = []  # open tags that hide their text

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, {k.lower(): v or "" for k, v in attrs}))
        if tag in HIDDEN or tag == "title":
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, {k.lower(): v or "" for k, v in attrs}))

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self.stack and self.stack[-1] == "title":
            self.title.append(data)
        elif not any(t in HIDDEN for t in self.stack):
            self.text.append(data)


def extract(page_html):
    """(title, visible text, [(tag, attrs)]) of an HTML document."""
    p = _Page()
    p.feed(page_html or "")
    p.close()
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.text))
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return " ".join("".join(p.title).split()), text, p.tags


def html_markers(tags):
    return sorted({name for name, sels in MARKERS
                   if any(matches(s, tag, attrs) for s in sels for tag, attrs in tags)})


def matched_phrase(title, text):
    for rx, s in ((web_rules.BLOCK_TITLE_RE, title), (web_rules.BLOCK_TEXT_RE, (text or "")[:3000])):
        m = rx.search(s or "")
        if m:
            return m.group(0).lower()
    return None


def kind_of(reason, markers):
    if not reason:
        return None
    if reason in KINDS:
        return KINDS[reason]
    for name in markers:
        if name in KINDS and name != "CAPTCHA":
            return KINDS[name]
    return "block-page"  # BLOCK_TITLE_RE / BLOCK_TEXT_RE: a generic challenge or block page


def classify(status, page_html, dom_markers=(), title=None, text=None):
    """The verdict for one page. dom_markers: names the live DOM matched (browser_core.TEXT_JS); title/text: the
    live page's (innerText) when there is one, else taken from the HTML."""
    h_title, h_text, tags = extract(page_html)
    title = h_title if title is None else title
    text = h_text if text is None else text
    markers = sorted(set(dom_markers) | set(html_markers(tags)))
    reason = browser_core.detect_block(status, title, text, markers)
    return {"blocked": bool(reason), "kind": kind_of(reason, markers), "markers": markers,
            "phrase": matched_phrase(title, text) if reason else None, "text_chars": len(text or "")}
