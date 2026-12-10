"""Agent Markdown -> Telegram HTML (parse_mode "HTML") for chat replies. Stdlib only, provider-neutral.

chunks(text, limit) -> [(html, plain), ...]: one pair per Telegram message. `html` is always balanced
(only tags this module writes; all other text escaped) and never cuts a block across messages; `plain`
is the original Markdown of the same part, which Telegram.send() resends if the HTML is refused.

Blocks: ``` / ~~~ fences -> <pre> (with <code class="language-x"> when a language is given), GitHub pipe
tables -> an aligned <pre> (display width: CJK/fullwidth/emoji count 2; a ─ rule under the header),
# headings -> a bold line, > quotes -> <blockquote>, everything else a paragraph whose lines keep their
breaks ("- " / "* " / "+ " bullets become "•", numbered lists stay as typed).
Inline: **b** __b__ -> <b>, *i* _i_ -> <i>, ~~s~~ -> <s>, `c` -> <code>, [t](url) -> <a href> (http(s),
mailto, tg only). Bare URLs, snake_case, paths (a/_b_/c, *.py) and lone * stay literal.
"""

import html
import re
import unicodedata

PLACEHOLDER = re.compile(r"\x00(\d+)\x00")
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
BACKSLASH = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~>])")
LINK = re.compile(r"\[([^\[\]\n]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)")
# Ends before placeholders (\x00), CJK/fullwidth punctuation and trailing *_~ (so **https://…** is still bold).
_NOT_URL = "\\s<>\"\\x00\u3000-\u303f\uff00-\uffef"
URL = re.compile(f"(?:https?|mailto|tg):[^{_NOT_URL}]*[^{_NOT_URL}*_~]")
LINK_SCHEMES = ("http://", "https://", "mailto:", "tg:")
# Applied in this order to escaped text. Single-char markers need a non-word, non-path neighbour
# outside (so snake_case, a/_b_/c and 2*3*4 stay literal) and a non-space one inside (lone * bullets).
EMPHASIS = [
    # ** never touches a path separator, nor sits between two ASCII alphanumerics (src/**/*.ts, x**2);
    # CJK neighbours are fine (bold between two CJK characters, see tests/test_telegram_format.py).
    ("b", re.compile(r"(?<![*/\\])(?:(?<![A-Za-z0-9])\*\*|\*\*(?![A-Za-z0-9]))(?=[^\s/\\])(.+?)"
                     r"(?<=[^\s/\\])(?:\*\*(?![A-Za-z0-9])|(?<![A-Za-z0-9])\*\*)(?![*/\\])")),
    ("b", re.compile(r"(?<![\w/\\])__(?=\S)(.+?)(?<=\S)__(?![\w/\\]|\.\w)")),
    ("s", re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")),
    ("i", re.compile(r"(?<![\w*/\\])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*/\\])")),
    ("i", re.compile(r"(?<![\w/\\])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w/\\]|\.\w)")),
]
TAG = re.compile(r"<(/?)(\w+)[^>]*>")
ALLOWED_TAGS = {"b", "i", "s", "code", "pre", "a", "blockquote"}

FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([\w+#.-]*)[^`]*$")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
QUOTE = re.compile(r"^\s*> ?")
BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
TASK = re.compile(r"^\[([ xX])\]\s+")
RULE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
SEP_CELL = re.compile(r"\s*:?-+:?\s*")
CELL_SPLIT = re.compile(r"(?<!\\)\|")
# "[codex] ```..." / "[codex] | a |": labeled() puts the agent label in front of the reply's first
# line, which would hide a block that starts there. Such a label gets its own line (only at the start
# of a block outside code, so "[server]  # comment" inside a fence stays as it is).
LABEL = re.compile(r"^(\[[^\[\]\n]{1,80}\]) +(?=`{3}|~{3}|#{1,6}\s|\||>)")


def size(text):
    """Telegram counts message length in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def esc(text):
    return html.escape(text, quote=False)


# --- Width ----------------------------------------------------------------------


def char_width(ch):
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F") or 0x1F000 <= ord(ch) <= 0x1FAFF:
        return 2
    return 1


def display_width(text):
    """Monospace columns: CJK/fullwidth and emoji 2, combining marks 0 (U+FE0F makes the symbol before it 2)."""
    width, prev = 0, ""
    for ch in text:
        if ch == "️" and prev and char_width(prev) == 1:
            width += 1
        width += char_width(ch)
        prev = ch
    return width


# --- Inline ---------------------------------------------------------------------


def balanced(fragment):
    stack = []
    for m in TAG.finditer(fragment):
        closing, name = m.group(1), m.group(2)
        if name not in ALLOWED_TAGS:
            return False
        if not closing:
            stack.append(name)
        elif not stack or stack.pop() != name:
            return False
    return not stack


def inline(text, plain=False):
    """One line of Markdown -> Telegram HTML, or (plain=True) the same text without the markers."""
    stash, raw = [], []  # rendered and plain text of each protected span

    def keep(out, text):
        stash.append(out)
        raw.append(text)
        return f"\x00{len(stash) - 1}\x00"

    def code(m):
        body = m.group(2).strip() or m.group(2)
        return keep(body if plain else f"<code>{esc(body)}</code>", body)

    def link(m):
        label, url = PLACEHOLDER.sub(lambda p: raw[int(p.group(1))], m.group(1)), m.group(2)
        if not url.lower().startswith(LINK_SCHEMES) or "\x00" in url:
            whole = PLACEHOLDER.sub(lambda p: raw[int(p.group(1))], m.group(0))
            return keep(whole if plain else esc(whole), whole)
        label = inline(label, plain=True)  # Telegram won't take code etc. inside a link: keep it simple
        return keep(label if plain else f'<a href="{html.escape(url, quote=True)}">{esc(label)}</a>', label)

    text = text.replace("\x00", "")
    text = CODE_SPAN.sub(code, text)
    text = BACKSLASH.sub(lambda m: keep(m.group(1) if plain else esc(m.group(1)), m.group(1)), text)
    text = LINK.sub(link, text)
    text = URL.sub(lambda m: keep(m.group(0) if plain else esc(m.group(0)), m.group(0)), text)
    if not plain:
        text = esc(text)
    for tag, pattern in EMPHASIS:
        def wrap(m, tag=tag):
            inner = m.group(1)
            if plain:
                return inner
            return f"<{tag}>{inner}</{tag}>" if balanced(inner) else m.group(0)
        text = pattern.sub(wrap, text)
    return PLACEHOLDER.sub(lambda m: stash[int(m.group(1))], text)


def paragraph_line(line):
    if RULE.match(line):
        return "──────────"
    m = BULLET.match(line)
    if m:
        indent, rest = m.groups()
        task = TASK.match(rest)
        if task:
            return f"{indent}{'☑' if task.group(1) != ' ' else '☐'} {inline(rest[task.end():])}"
        return f"{indent}• {inline(rest)}"
    return inline(line)


# --- Tables ---------------------------------------------------------------------


def split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in CELL_SPLIT.split(s)]


def is_separator(line):
    return "|" in line and "-" in line and all(SEP_CELL.fullmatch(c) for c in split_row(line))


def render_table(header, sep, body):
    """Pipe-table lines -> aligned plain-text lines (for a <pre>)."""
    rows = [[inline(c, plain=True).replace("\t", " ") for c in split_row(r)] for r in [header, *body]]
    aligns = []
    for c in split_row(sep):
        c = c.strip()
        aligns.append("c" if c.startswith(":") and c.endswith(":") else "r" if c.endswith(":") else "l")
    ncols = max(len(r) for r in rows)
    rows = [r + [""] * (ncols - len(r)) for r in rows]
    aligns += ["l"] * (ncols - len(aligns))
    widths = [max(display_width(r[i]) for r in rows) for i in range(ncols)]

    def pad(cell, width, align):
        gap = width - display_width(cell)
        if align == "r":
            return " " * gap + cell
        if align == "c":
            return " " * (gap // 2) + cell + " " * (gap - gap // 2)
        return cell + " " * gap

    lines = [" │ ".join(pad(c, widths[i], aligns[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    lines.insert(1, "─┼─".join("─" * w for w in widths))
    return lines


# --- Blocks ---------------------------------------------------------------------


class Block:
    def __init__(self, kind, lines, src, lang=""):
        self.kind, self.lines, self.src, self.lang = kind, lines, src, lang

    def render(self, lines=None):
        lines = self.lines if lines is None else lines
        if self.kind == "para":
            return "\n".join(paragraph_line(line) for line in lines)
        if self.kind == "heading":
            return "\n".join(f"<b>{inline(line)}</b>" for line in lines)
        if self.kind == "quote":
            return "<blockquote>" + "\n".join(inline(line) for line in lines) + "</blockquote>"
        body = esc("\n".join(lines)) or " "
        if self.lang:
            return f'<pre><code class="language-{self.lang}">{body}</code></pre>'
        return f"<pre>{body}</pre>"

    def source(self, lines):
        """Plain fallback text for a part of this block."""
        if self.kind == "quote":
            return "\n".join("> " + line for line in lines)
        if self.kind == "code":
            return "```" + self.lang + "\n" + "\n".join(lines) + "\n```"
        return "\n".join(lines)


def parse(text):
    lines = text.replace("\r\n", "\n").replace("\x00", "").split("\n")
    blocks, para, i = [], [], 0

    def flush():
        if para:
            blocks.append(Block("para", list(para), "\n".join(para)))
            para.clear()

    while i < len(lines):
        line = lines[i]
        label = LABEL.match(line) if i == 0 or not lines[i - 1].strip() else None
        if label:
            flush()
            blocks.append(Block("para", [label.group(1)], label.group(1)))
            line = lines[i] = line[label.end():]
        fence = FENCE.match(line)
        if fence:
            flush()
            indent, mark, lang = fence.groups()
            body, j = [], i + 1
            while j < len(lines) and not (lines[j].strip().startswith(mark[0] * len(mark))
                                          and set(lines[j].strip()) == {mark[0]}):
                body.append(lines[j][len(indent):] if lines[j].startswith(indent) else lines[j])
                j += 1
            blocks.append(Block("code", body, "\n".join(lines[i:j + 1]), lang))
            i = j + 1
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and is_separator(lines[i + 1]):
            flush()
            j = i + 2
            while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                j += 1
            blocks.append(Block("table", render_table(line, lines[i + 1], lines[i + 2:j]), "\n".join(lines[i:j])))
            i = j
            continue
        heading = HEADING.match(line)
        if heading and not RULE.match(line):
            flush()
            blocks.append(Block("heading", [heading.group(1)], line))
            i += 1
            continue
        if QUOTE.match(line):
            flush()
            j = i
            while j < len(lines) and QUOTE.match(lines[j]):
                j += 1
            blocks.append(Block("quote", [QUOTE.sub("", x, count=1) for x in lines[i:j]], "\n".join(lines[i:j])))
            i = j
            continue
        para.append(line)
        i += 1
    flush()
    return blocks


# --- Chunks ---------------------------------------------------------------------


def fits(block, lines, limit):
    return size(block.render(lines)) <= limit


def split_line(block, line, limit):
    """A single line whose rendering is over the limit -> pieces that each fit."""
    pieces = []
    while line:
        if fits(block, [line], limit):
            pieces.append(line)
            break
        lo, hi = 1, len(line) - 1
        while lo < hi:  # largest prefix that fits
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if fits(block, [line[:mid]], limit) else (lo, mid - 1)
        cut = line.rfind(" ", lo * 3 // 4, lo)
        cut = cut + 1 if cut > 0 else lo
        while cut > 1 and not fits(block, [line[:cut]], limit):
            cut -= 1
        pieces.append(line[:cut])
        line = line[cut:]
    return pieces


def parts(block, limit):
    """(html, plain) parts of one block, each within the limit; an oversized block is split by
    lines (then within a line), each part closing and reopening the block's tags."""
    if fits(block, None, limit):
        return [(block.render(), block.src)]
    groups, cur = [], []
    for line in block.lines:
        if cur and not fits(block, cur + [line], limit):
            groups.append(cur)
            cur = []
        if fits(block, [line], limit):
            cur.append(line)
        else:
            *full, last = split_line(block, line, limit)
            groups.extend([p] for p in full)
            cur = [last]
    if cur:
        groups.append(cur)
    return [(block.render(g), block.source(g)) for g in groups]


def escaped_parts(text, limit):
    """Plain text as escaped HTML parts (used only if a rendering came out unbalanced)."""
    out = []
    while text:
        n = min(len(text), limit // 5 or 1)  # "&amp;" is the longest escape
        out.append((esc(text[:n]), text[:n]))
        text = text[n:]
    return out


def chunks(text, limit=4000):
    """Markdown -> [(html, plain), ...], each html under `limit` (UTF-16 units), split between blocks."""
    pieces = []
    for block in parse(text):
        for h, s in parts(block, limit):
            pieces.extend([(h, s)] if balanced(h) else escaped_parts(s, limit))
    out, cur_h, cur_s = [], [], []
    for h, s in pieces:
        if cur_h and size("\n\n".join([*cur_h, h])) > limit:
            out.append(("\n\n".join(cur_h), "\n\n".join(cur_s)))
            cur_h, cur_s = [], []
        cur_h.append(h)
        cur_s.append(s)
    if cur_h:
        out.append(("\n\n".join(cur_h), "\n\n".join(cur_s)))
    return out or [(esc(text.strip()) or "(empty reply)", text.strip() or "(empty reply)")]


def to_html(text):
    """The whole reply as one HTML string (no length limit)."""
    return "\n\n".join(h for h, _ in chunks(text, limit=1 << 30))


# --- System messages --------------------------------------------------------------
# Everything the system itself sends (not the agents' replies) follows one format:
#   <emoji> <Short title>          first line, bold (a "bold" message entity: nothing to escape)
#   Label: value                   details, one per line, the same label names everywhere
#   Free text                      (optional) one short sentence per line
# Buttons are short English Title Case verbs without emoji (BUTTON); after a tap the message gets
# "<emoji> <Result>" appended (✅ Confirmed, 🗑 Discarded...). The wake-bot Lambda can't import host
# code: terraform/modules/wake-bot/src/tgfmt.py mirrors this section (keep the two in step).

BUTTON = {
    "confirm": "Confirm", "cancel": "Cancel", "send": "Send", "discard": "Discard", "apply": "Apply", "share": "Share",
    "approve": "Approve",
    "wait": "Wait", "stay": "Stay in Previous", "new_conversation": "New Conversation", "retry": "Retry", "release": "Release",
    "new_summary": "New + Summary",
    "ignore": "Ignore", "capabilities": "View Capabilities",
}


def sync_button(number):
    """The PR conflicts card's button for one PR (lib/devjobs/pr_sync.py)."""
    return f"Sync #{number}"


def continue_button(who):
    """The usage-limit fallback offer's button (who: an agent label, kept as written)."""
    return f"Continue with {who}"


def notice(head, *lines):
    """head ("<emoji> <Title>") + detail lines: strings, or (label, value) pairs shown as "Label: value".
    None, "" and pairs whose value is None or "" are left out."""
    out = [head]
    for line in lines:
        if isinstance(line, tuple):
            label, value = line
            if value not in (None, ""):
                out.append(f"{label}: {value}")
        elif line:
            out.append(line)
    return "\n".join(out)


def title_entities(text):
    """A bold entity over the message's first line (its title), for sendMessage's "entities"."""
    first = (text or "").split("\n", 1)[0].rstrip()
    n = size(first)
    return [{"type": "bold", "offset": 0, "length": n}] if n else []


def md_escape(text):
    """Literal text inside Markdown sent with markdown=True (e.g. a task's summary in a title)."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~>])", r"\\\1", str(text))


# --- Lists (/jobs, /tasks) ------------------------------------------------------------
# One card per item, cards separated by a blank line (docs/STYLE.md "Lists"). Titles are shown in full;
# only very long ones are cut, at a word boundary. A list too long for one message is split between cards.

TITLE_MAX = 200


def shorten(text, limit=TITLE_MAX):
    """text on one line; over `limit` characters it is cut at the last word boundary with "…"."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit - 1]
    return cut.rstrip(" ,;:·-") + "…"


def compact_duration(seconds):
    """"45s", "26m", "1h12m", "2d3h" (None for a missing or negative value)."""
    if seconds is None or seconds < 0:
        return None
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"


def split_messages(text, limit=4000):
    """Plain text -> Telegram-sized parts, split between blocks (blank lines), then lines, never mid-card
    unless one card alone is over the limit."""
    text = text.strip()
    if size(text) <= limit:
        return [text] if text else []
    out, cur = [], ""
    for block in text.split("\n\n"):
        for unit in ([block] if size(block) <= limit else _split_long(block, limit)):
            joined = f"{cur}\n\n{unit}" if cur else unit
            if size(joined) <= limit:
                cur = joined
            else:
                out.append(cur)
                cur = unit
    if cur:
        out.append(cur)
    return out


def _split_long(block, limit):
    out, cur = [], ""
    for line in block.split("\n"):
        while size(line) > limit:  # a single line over the limit: hard cut
            n = limit
            while size(line[:n]) > limit:
                n -= 1
            out, cur = out + ([cur] if cur else []) + [line[:n]], ""
            line = line[n:]
        joined = f"{cur}\n{line}" if cur else line
        if size(joined) <= limit:
            cur = joined
        else:
            out.append(cur)
            cur = line
    return out + ([cur] if cur else [])
