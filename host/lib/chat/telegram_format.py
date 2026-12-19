"""Agent Markdown -> Telegram HTML (parse_mode "HTML") for chat replies. Stdlib only, provider-neutral.

chunks(text, limit) -> [(html, plain), ...]: one pair per Telegram message. `html` is always balanced
(only tags this module writes; all other text escaped) and never cuts a block across messages; `plain`
is the same part's Markdown with safe link targets for retry if Telegram refuses the HTML.

Blocks: ``` / ~~~ fences -> <pre> (with <code class="language-x"> when a language is given), GitHub pipe
tables -> an aligned <pre> (display width: CJK/fullwidth/emoji count 2; a ─ rule under the header),
# headings -> a bold line, > quotes -> <blockquote>, everything else a paragraph whose lines keep their
breaks ("- " / "* " / "+ " bullets become "•", numbered lists stay as typed).
Inline: **b** __b__ -> <b>, *i* _i_ -> <i>, ~~s~~ -> <s>, `c` -> <code>, [t](url) -> <a href> (http(s),
mailto, tg only). Bare URLs, snake_case, paths (a/_b_/c, *.py) and lone * stay literal.
"""

import html
import re
import string
from typing import NamedTuple
import unicodedata

from chat import reply_prefix
from chat.notice_format import MD_SPECIAL

PLACEHOLDER = re.compile(r"\x00(\d+)\x00")
BACKSLASH = re.compile(f"\\\\([{MD_SPECIAL}])")  # md_escape()'s escapes
PUNCT_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + "])")
# Recognize whole links on the source line, before escaping or measuring prefixes.
# Prefer a final Markdown title over treating its separating space as part of an unquoted path.
_TITLE = r"""(?:"(?:\\.|[^\\"\n])*"|'(?:\\.|[^\\'\n])*'|\((?:\\.|[^\\()\n])*\))"""
LINK = (r"(?P<image>!)?\[(?P<label>(?:\\.|[^\\\[\]\n]|\[(?:\\.|[^\\\[\]\n])*\])*)\]"
        r"\((?P<target>[ \t]*<(?:\\.|[^\\<>\n])+>|(?:\\.|[^\\()\n]|\((?:\\.|[^\\()\n])*\))+?)"
        rf"(?:(?<![ \t])[ \t]+{_TITLE}[ \t]*)?\)")
# Protect the full URL for splitting, including escapes and possible closing emphasis markers.
_NOT_URL = "\\s<>\"`\\[\\x00\u3000-\u303f\uff00-\uffef"
URL = re.compile(rf"(?i:https?|mailto|tg):(?:{PUNCT_ESCAPE.pattern}|[^{_NOT_URL}\\])+")
URL_CLOSER = re.compile(r"(?<!\\)(?:\*\*?|__?|~~)\Z")
# As before, a matched code span takes precedence over an escape on its opening backtick.
INLINE = re.compile(r"(?P<ticks>`+)(?P<code>.+?)(?P=ticks)|"
                    rf"(?!\\`.+`){PUNCT_ESCAPE.pattern}|{LINK}|(?P<url>{URL.pattern})")
LINK_SCHEMES = ("http://", "https://", "mailto:", "tg:")
OTHER_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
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
# A leading profile prefix would otherwise hide a Markdown block on the same line.
BLOCK_START = re.compile(r"`{3}|~{3}|#{1,6}\s|\||>")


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


def link_target(target):
    """A supported URL, an empty string for local paths, or None for other schemes (keep literal)."""
    target = target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    target = PUNCT_ESCAPE.sub(r"\1", target)
    if target.lower().startswith(LINK_SCHEMES):
        return target.replace(" ", "%20")
    if (not OTHER_SCHEME.match(target) or target.lower().startswith(("file:", "sandbox:"))
            or re.match(r"^[a-zA-Z]:[/\\]", target)):
        return ""
    return None


def link_label(match, url):
    label = inline(match["label"], plain=True)  # Telegram won't take nested tags in an anchor.
    if label.strip():
        return label
    return url or ("Local image" if match["image"] else "Local file")


def fallback(text):
    """Keep source Markdown, including code examples, but never retry a local link destination."""
    def replace(m):
        if m["url"]:
            return PUNCT_ESCAPE.sub(r"\1", m["url"])
        if m["target"] and (url := link_target(m["target"])) is not None:
            if not url or not m["label"].strip():
                return link_label(m, url)
            label = link_label(m, url) if PUNCT_ESCAPE.search(m["label"]) else m["label"]
            return f"[{label}]({url})"
        return m[0]

    return INLINE.sub(replace, text)


def inline(text, plain=False):
    """One line of Markdown -> Telegram HTML, or (plain=True) the same text without the markers."""
    stash = []

    def protect(m):
        suffix = ""
        if m["code"]:
            body = m["code"].strip() or m["code"]
            out = body if plain else f"<code>{esc(body)}</code>"
        elif m["target"] and (url := link_target(m["target"])) is not None:
            label = link_label(m, url)
            out = label if plain else esc(label)
            if url and not plain:
                out = f'<a href="{html.escape(url, quote=True)}">{out}</a>'
        else:
            body = m[0]
            if m["url"] and (closer := URL_CLOSER.search(body)):
                # Expose only a possible closer to EMPHASIS. Without an opener it stays literal.
                body, suffix = body[:closer.start()], closer[0]
            body = PUNCT_ESCAPE.sub(r"\1", body)
            out = body if plain else esc(body)
        stash.append(out)
        return f"\x00{len(stash) - 1}\x00" + suffix

    text = INLINE.sub(protect, text.replace("\x00", ""))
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
    prefix = reply_prefix.match(line)
    if prefix:  # The label is literal even when it contains Markdown emphasis markers.
        return esc(prefix[0]) + inline(line[prefix.end():])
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


def closes_fence(line, mark):
    stripped = line.strip()
    return stripped.startswith(mark) and set(stripped) == {mark[0]}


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
            return "\n".join("> " + fallback(line) for line in lines)
        if self.kind == "code":
            return "```" + self.lang + "\n" + "\n".join(lines) + "\n```"
        return "\n".join(lines if self.kind == "table" else map(fallback, lines))


def parse(text):
    lines = text.replace("\r\n", "\n").replace("\x00", "").split("\n")
    blocks, para, i = [], [], 0

    def flush():
        if para:
            blocks.append(Block("para", list(para), "\n".join(para)))
            para.clear()

    while i < len(lines):
        line = lines[i]
        label = reply_prefix.match(line) if i == 0 or not lines[i - 1].strip() else None
        table = "|" in line and i + 1 < len(lines) and is_separator(lines[i + 1])
        if label:
            body = line[label.end():].lstrip(" ")
            if table or BLOCK_START.match(body):
                flush()
                blocks.append(Block("para", [label[0]], label[0]))
                line = lines[i] = body
        fence = FENCE.match(line)
        if fence:
            flush()
            indent, mark, lang = fence.groups()
            body, j = [], i + 1
            while j < len(lines) and not closes_fence(lines[j], mark):
                body.append(lines[j][len(indent):] if lines[j].startswith(indent) else lines[j])
                j += 1
            blocks.append(Block("code", body, "\n".join(lines[i:j + 1]), lang))
            i = j + 1
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        if table:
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


def split_text(text, fits_piece, pattern=INLINE):
    """Probe only complete spans. A single oversized span goes to the caller intact for literal splitting."""
    if fits_piece(text):
        yield text
        return
    spans = [m.span() for m in pattern.finditer(text)] if pattern else []

    def boundary(pos):
        for start, end in spans:
            if start >= pos:
                break
            if pos < end:
                return start
        return pos

    pos = 0
    while pos < len(text):
        lo, hi = pos, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            end = boundary(mid)
            if end == pos or fits_piece(text[pos:end]):
                lo = mid
            else:
                hi = mid - 1
        cut = boundary(lo)
        if cut == pos:
            cut = lo + 1  # the first span alone is too large
        elif cut < len(text):
            space = text.rfind(" ", pos + (cut - pos) * 3 // 4, cut)
            if space > pos and boundary(space + 1) == space + 1 and fits_piece(text[pos:space + 1]):
                cut = space + 1
        yield text[pos:cut]
        pos = cut


def plain_parts(text, limit, *, escape=False):
    """Split retries by UTF-16 size. Keep a URL whole even when its Markdown wrapper cannot fit."""
    def fits_piece(piece):
        return size(esc(piece) if escape else piece) <= limit

    for part in split_text(text, fits_piece):
        if fits_piece(part):
            yield part
        else:
            for piece in split_text(part, fits_piece, URL):
                yield from split_text(piece, fits_piece, None)


class MessageChunk(NamedTuple):
    html: str | None
    plain: str
    transcript_html: str
    transcript_plain: str


def block_parts(block, limit):
    """Yield delivered text and its transcript spans, including the source separators."""
    if fits(block, None, limit):
        rendered = block.render()
        plain = block.src if block.kind == "code" else fallback(block.src)
        yield "\n\n", MessageChunk(rendered, plain, rendered, plain)
        return
    groups, cur, separator = [], [], "\n\n"
    for line in block.lines:
        if cur and not fits(block, cur + [line], limit):
            groups.append((separator, cur))
            separator = "\n"
            cur = []
        if fits(block, [line], limit):
            cur.append(line)
        else:
            pattern = None if block.kind in ("code", "table") else INLINE
            *full, last = split_text(line, lambda piece: fits(block, [piece], limit), pattern)
            for piece in full:
                groups.append((separator, [piece]))
                separator = ""
            cur = [last]
    if cur:
        groups.append((separator, cur))

    for index, (before, lines) in enumerate(groups):
        rendered, plain = block.render(lines), block.source(lines)
        continued = index + 1 < len(groups) and groups[index + 1][0] == ""
        th, tp = rendered, plain
        # At a cut inside a line, omit only wrappers inserted to send each piece on its own.
        if not before:
            if block.kind == "quote":
                th, tp = th.removeprefix("<blockquote>"), tp.removeprefix("> ")
            elif block.kind in ("code", "table"):
                opening = f'<pre><code class="language-{block.lang}">' if block.lang else "<pre>"
                th = th.removeprefix(opening)
                if block.kind == "code":
                    tp = tp.removeprefix("```" + block.lang + "\n")
            elif block.kind == "heading":
                th = th.removeprefix("<b>")
        if continued:
            if block.kind == "quote":
                th = th.removesuffix("</blockquote>")
            elif block.kind in ("code", "table"):
                th = th.removesuffix("</code></pre>" if block.lang else "</pre>")
                if block.kind == "code":
                    tp = tp.removesuffix("\n```")
            elif block.kind == "heading":
                th = th.removesuffix("</b>")
        yield before, MessageChunk(rendered, plain, th, tp)


def message_chunks(text, limit=4000):
    """Keep both send modes and the text they contribute across transport boundaries."""
    pieces = []
    for block in parse(text):
        for separator, part in block_parts(block, limit):
            if size(part.html) <= limit and balanced(part.html):
                pieces.append(part._replace(transcript_html=separator + part.transcript_html,
                                            transcript_plain=separator + part.transcript_plain))
            else:
                # A link can fit as text even when the anchor or HTML escapes alone would overflow.
                literal = part.plain
                link = INLINE.fullmatch(literal)
                if link and link["target"] and (url := link_target(link["target"])):
                    literal = f'{link["label"]} {url}'
                for plain in plain_parts(literal, limit):
                    rendered = esc(plain)
                    html = rendered if size(rendered) <= limit else None
                    pieces.append(MessageChunk(html, plain, separator + rendered, separator + plain))
                    separator = ""
    out, current, used = [], [], 0
    for part in pieces:
        length = size(part.html) if part.html is not None else 0
        if current and (part.html is None or used + 2 + length > limit):
            out.append(combine_parts(current))
            current, used = [], 0
        if part.html is None:
            out.append(part)
        else:
            used += length + (2 if current else 0)
            current.append(part)
    if current:
        out.append(combine_parts(current))
    if not out:
        plain = text.strip() or "(empty reply)"
        out.append(MessageChunk(esc(plain), plain, esc(plain), plain))
    return out


def combine_parts(parts):
    return MessageChunk("\n\n".join(p.html for p in parts), "\n\n".join(p.plain for p in parts),
                        "".join(p.transcript_html for p in parts), "".join(p.transcript_plain for p in parts))


def chunks(text, limit=4000):
    """Markdown -> [(html, plain), ...], each html under `limit` (UTF-16 units), split between blocks."""
    out = []
    for part in message_chunks(text, limit):
        if part.html is None:  # HTML-only caller, unlike send() which can keep this part intact as plain text.
            out.extend((esc(p), p) for p in plain_parts(part.plain, limit, escape=True))
        else:
            out.append((part.html, part.plain))
    return out


PROCESS_LABEL = "Earlier messages"
PROCESS_CUT = "… older part cut"


def process_tail(source, tail):
    """If the process cap landed inside a link or code block, resume just after it."""
    if not tail:
        return tail
    start = len(source.rstrip("\n")) - len(tail)
    line_start = source.rfind("\n", 0, start) + 1
    # capped_process handles common backtick blocks. Also respect the adapter's tilde and longer fences.
    fence = None
    for line in source[:line_start].split("\n"):
        if fence:
            if closes_fence(line, fence):
                fence = None
        elif opening := FENCE.match(line):
            fence = opening[2]
    if fence:
        for line in source[line_start:].splitlines(keepends=True):
            line_start += len(line)
            if closes_fence(line, fence):
                return source[line_start:].strip("\n")
        return fence + "\n" + tail  # still inside an unfinished example
    line = source[line_start:start] + tail.partition("\n")[0]
    for match in INLINE.finditer(line):
        if match.start() < start - line_start < match.end():
            return tail[match.end() - (start - line_start):].lstrip("\n")
    return tail


def process_block(body, cut=False):
    """An owner chat turn's earlier messages (Markdown, already capped: chat_reply.capped_process) as one part: a
    bold label line, then the messages in an expandable blockquote (Bot API "blockquote expandable"; Telegram
    shows its first lines and the owner taps to open it). Inside it, lines keep their inline formatting; headings
    are bold, quote markers and code fences are dropped (a blockquote can't hold another block). cut: the older
    part was left out, marked on the first line. The part adds nothing to the transcript spans (the bridge keeps
    the joined text, lib/chat/transcript_record.py delivered_text)."""
    lines, retry, fence = [], [], None
    for line in body.split("\n"):
        if fence:
            retry.append(line)
            if closes_fence(line, fence):
                fence = None
            else:
                lines.append(esc(line))
            continue
        if opening := FENCE.match(line):
            retry.append(line)
            fence = opening[2]
            continue
        retry.append(fallback(line))
        heading = HEADING.match(line)
        if heading:
            lines.append(f"<b>{inline(heading.group(1))}</b>")
            continue
        lines.append(paragraph_line(QUOTE.sub("", line, count=1)))
    inner = "\n".join(lines).strip("\n")
    safe = "\n".join(retry)
    if not balanced(inner):
        inner = esc(safe)
    mark = f"<i>{esc(PROCESS_CUT)}</i>\n" if cut else ""
    rendered = f"<b>{esc(PROCESS_LABEL)}</b>\n<blockquote expandable>{mark}{inner}</blockquote>"
    plain = f"{PROCESS_LABEL}\n" + (f"{PROCESS_CUT}\n" if cut else "") + safe
    return MessageChunk(rendered, plain, "", "")


def to_html(text):
    """The whole reply as one HTML string (no length limit)."""
    return "\n\n".join(h for h, _ in chunks(text, limit=1 << 30))


# --- System messages and cards ------------------------------------------------------
# The neutral text (notice(), BUTTON, md_escape(), shorten()...) lives in notice_format.py; this part only
# draws it for Telegram: a notice's first line is bold through a "bold" message entity (nothing to escape),
# and a Markdown card (the pinned overview) becomes HTML with card_html().

CARD_TOKEN = re.compile(f"{BACKSLASH.pattern}|\\*\\*")


def title_entities(text):
    """A bold entity over the message's first line (its title), for sendMessage's "entities"."""
    first = (text or "").split("\n", 1)[0].rstrip()
    n = size(first)
    return [{"type": "bold", "offset": 0, "length": n}] if n else []


def notice_entities(text, detail="", title=True):
    """A literal notice. A missing, truncated or ambiguous range stays fully visible."""
    entities = title_entities(text) if title else []
    if detail and text.count(detail) == 1:
        before, _, after = text.partition(detail)
        if before.endswith("\n") and (not after or after.startswith("\n")):
            entities.append({"type": "expandable_blockquote", "offset": size(before), "length": size(detail)})
    return entities


def card_html(text):
    """A card's Markdown -> Telegram HTML: **bold** -> <b>, md_escape()'s backslash escapes -> the character,
    everything else literal (HTML-escaped, line breaks kept). Unlike to_html(), nothing else is parsed, so
    card_html(md_escape(x)) == html.escape(x, quote=False) for any x (to_html() reads `code` spans before
    escapes and drops NUL). An unpaired ** stays as typed."""
    text = str(text or "")
    tokens = list(CARD_TOKEN.finditer(text))
    pairs = sum(1 for m in tokens if not m.group(1)) // 2 * 2
    out, pos, bold, seen = [], 0, False, 0
    for m in tokens:
        if m.group(1) is None:
            seen += 1
            if seen > pairs:
                continue
        out.append(esc(text[pos:m.start()]))
        if m.group(1) is not None:
            out.append(esc(m.group(1)))
        else:
            out.append("</b>" if bold else "<b>")
            bold = not bold
        pos = m.end()
    out.append(esc(text[pos:]))
    return "".join(out)


# --- Lists ----------------------------------------------------------------------------
# A list of cards (notice_format.py "Lists") too long for one Telegram message is split between cards.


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
