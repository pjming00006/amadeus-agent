"""Offline tests for host/lib/chat/telegram_format.py (agent Markdown -> Telegram HTML) and
Telegram.send(markdown=True): chunking, the plain-text fallback, buttons. No network.

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import re
import unittest

import support  # noqa: F401  (host/lib on sys.path)
from chat import reply_prefix, telegram_api  # noqa: E402
from chat import telegram_format as tf  # noqa: E402

TAG = re.compile(r"</?(\w+)[^>]*>")


def tags_balanced(html):
    stack = []
    for m in TAG.finditer(html):
        if m.group(0).startswith("</"):
            if not stack or stack.pop() != m.group(1):
                return False
        else:
            stack.append(m.group(1))
    return not stack


def pre_bodies(html):
    return re.findall(r"<pre>(.*?)</pre>", html, re.S)


class InlineTest(unittest.TestCase):
    def html(self, md):
        return tf.to_html(md)

    def test_bold_italic_code_strike_link(self):
        self.assertEqual(self.html("**bold** and __also__"), "<b>bold</b> and <b>also</b>")
        self.assertEqual(self.html("*it* and _it_"), "<i>it</i> and <i>it</i>")
        self.assertEqual(self.html("run `make validate`"), "run <code>make validate</code>")
        self.assertEqual(self.html("~~old~~ new"), "<s>old</s> new")
        self.assertEqual(self.html("[the docs](https://example.com/a?b=1&c=2)"),
                         '<a href="https://example.com/a?b=1&amp;c=2">the docs</a>')

    def test_snake_case_paths_and_lone_stars_stay_literal(self):
        for md in ("my_var_name and other_var", "/srv/agent/_tmp_/x.py", "ls *.py *.md", "2*3*4",
                   "a * b * c", "__init__.py", "~/files/2026-11-28/my_file_.txt"):
            self.assertEqual(self.html(md), md.replace("&", "&amp;"), md)

    def test_markers_inside_code_and_urls_are_untouched(self):
        self.assertEqual(self.html("`**not bold** <x>`"), "<code>**not bold** &lt;x&gt;</code>")
        self.assertEqual(self.html("see https://x.com/a_b_c_d"), "see https://x.com/a_b_c_d")

    def test_url_next_to_code_or_escape_keeps_both(self):
        self.assertEqual(self.html("见https://x.com/，运行`make`"), "见https://x.com/，运行<code>make</code>")
        self.assertEqual(self.html(r"https://en.wikipedia.org/wiki/Foo\_bar ok"),
                         "https://en.wikipedia.org/wiki/Foo_bar ok")
        self.assertEqual(self.html("**https://a.com/x**"), "<b>https://a.com/x</b>")
        self.assertEqual(self.html(r"**https://a.com/x\***"), "<b>https://a.com/x*</b>")
        self.assertEqual(self.html("~~see https://a.com/x~~~"), "<s>see https://a.com/x~</s>")
        self.assertEqual(self.html("https://a.com/x_~_"), "https://a.com/x_~_")
        cell = tf.to_html("| https://a.b/`x` |\n|---|\n| 1 |")
        self.assertNotIn("\x00", cell)
        self.assertIn("https://a.b/x", cell)

    def test_double_stars_in_globs_and_powers_stay_literal(self):
        for md in ("src/**/*.ts and docs/**/*.md", "x**2 + y**2", "a/**/b"):
            self.assertEqual(self.html(md), md, md)
        self.assertEqual(self.html("这是**重点**内容"), "这是<b>重点</b>内容")
        self.assertEqual(self.html("***both***"), "<b><i>both</i></b>")

    def test_heading_keeps_a_hash_in_its_text(self):
        self.assertEqual(self.html("## Notes on C#"), "<b>Notes on C#</b>")
        self.assertEqual(self.html("## Title ##"), "<b>Title</b>")

    def test_escaping(self):
        self.assertEqual(self.html("a < b && c > d"), "a &lt; b &amp;&amp; c &gt; d")
        self.assertEqual(self.html("<b>not a tag</b>"), "&lt;b&gt;not a tag&lt;/b&gt;")

    def test_only_safe_link_schemes(self):
        self.assertEqual(self.html("[x](javascript:alert(1))"), "[x](javascript:alert(1))")
        for scheme in ("data:text/plain,x", "ftp://example.org", "javascript:alert(1)"):
            self.assertNotIn("<a ", self.html(f"[x](<{scheme}>)"))
        for url in ("http://example.org/a_(b)", "mailto:user@example.org", "tg://resolve?domain=test"):
            self.assertEqual(self.html(f"[read]({url})"), f'<a href="{url}">read</a>')

    def test_local_targets_are_labels_except_in_code(self):
        for path in ("</workspace/example/Personal Site Build Brief.md>", "/tmp/Build Brief.md",
                     "docs/Build Brief.md", "./Brief.md", "~/Brief.md", "file:///tmp/Brief.md",
                     r"<C:\docs\Build Brief.md>"):
            self.assertEqual(tf.chunks(f"[Build & review]({path})"), [("Build &amp; review", "Build & review")])
        self.assertEqual(tf.chunks("[`docs[2]`](</tmp/docs[2].md>)"), [("docs[2]", "docs[2]")])
        example = "[Brief](</tmp/Build Brief.md>)"
        self.assertEqual(tf.chunks(f"`{example}`"),
                         [("<code>[Brief](&lt;/tmp/Build Brief.md&gt;)</code>", f"`{example}`")])
        fenced = f"```\n{example}\n```"
        self.assertEqual(tf.chunks(fenced), [("<pre>[Brief](&lt;/tmp/Build Brief.md&gt;)</pre>", fenced)])

    def test_crossing_markers_never_produce_crossing_tags(self):
        out = self.html("**a *b** c* and _x **y_ z**")
        self.assertTrue(tags_balanced(out), out)

    def test_blocks(self):
        out = self.html("# Title\n\n- one\n* two\n1. three\n\n> quoted **x**\n> more")
        self.assertEqual(out, "<b>Title</b>\n\n• one\n• two\n1. three\n\n<blockquote>quoted <b>x</b>\nmore</blockquote>")


class CodeAndTableTest(unittest.TestCase):
    def test_fenced_code_keeps_language_and_escapes(self):
        out = tf.to_html("Look:\n```python\nif a < b and **c**:\n    print('&')\n```\ndone")
        self.assertEqual(out, "Look:\n\n<pre><code class=\"language-python\">if a &lt; b and **c**:\n"
                              "    print('&amp;')</code></pre>\n\ndone")
        self.assertEqual(tf.to_html("```\nx\n```"), "<pre>x</pre>")

    def test_unclosed_fence_runs_to_the_end(self):
        self.assertEqual(tf.to_html("```\nx <y>"), "<pre>x &lt;y&gt;</pre>")

    def test_chinese_table_is_aligned_by_display_width(self):
        md = ("| 名称 | 状态 | Notes |\n"
              "|------|:----:|------:|\n"
              "| **服务器** | ✅ 运行中 | `t4g.small` |\n"
              "| bridge | 停止 | a < b |")
        (body,) = pre_bodies(tf.to_html(md))
        lines = body.replace("&lt;", "<").split("\n")
        self.assertEqual(lines, [
            "名称   │   状态    │     Notes",
            "───────┼───────────┼──────────",
            "服务器 │ ✅ 运行中 │ t4g.small",
            "bridge │   停止    │     a < b",
        ])
        widths = {tf.display_width(line) for line in lines}
        self.assertEqual(widths, {30}, "every row has the same display width")
        self.assertNotIn("**", body)
        self.assertNotIn("`", body)

    def test_display_width(self):
        self.assertEqual(tf.display_width("abc"), 3)
        self.assertEqual(tf.display_width("中文"), 4)
        self.assertEqual(tf.display_width("ＡＢ"), 4)  # fullwidth
        self.assertEqual(tf.display_width("🚀"), 2)
        self.assertEqual(tf.display_width("é"), 1)  # e + combining acute

    def test_wide_table_stays_one_pre(self):
        md = "| " + " | ".join(f"column{i}" for i in range(10)) + " |\n|" + "---|" * 10 + "\n| " + \
             " | ".join("value" for _ in range(10)) + " |"
        out = tf.to_html(md)
        self.assertEqual(len(pre_bodies(out)), 1)
        self.assertEqual(len(pre_bodies(out)[0].split("\n")), 3)

    def test_label_before_a_block_gets_its_own_line(self):
        out = tf.to_html("[codex] | a | b |\n|---|---|\n| 1 | 2 |")
        self.assertTrue(out.startswith("[codex]\n\n<pre>a │ b"), out)
        self.assertEqual(tf.to_html("[codex · alt] **hi** <3"), "[codex · alt] <b>hi</b> &lt;3")
        self.assertEqual(tf.to_html("⏰ t1 · Daily\n\n[codex] # Done"), "⏰ t1 · Daily\n\n[codex]\n\n<b>Done</b>")

    def test_native_level_and_profile_stay_literal_before_markdown(self):
        trace = {"execution": {"requested": {"reasoning_effort": "high"},
                               "effective": {"launch_reasoning_effort": "next_Mode-2", "reasoning_effort": None}}}
        prefix = reply_prefix.for_attempt("main-_alt_", trace)
        label = "[main-_alt_ · next_Mode-2]"
        link = "[details](https://example.org)"
        self.assertEqual(prefix.apply(link), f"{label} {link}")
        self.assertEqual(tf.chunks(prefix.apply(link)),
                         [(f'{label} <a href="https://example.org">details</a>', f"{label} {link}")])
        code = "```py\nx < 2\n```"
        self.assertEqual(tf.to_html(prefix.apply(code)),
                         f'{label}\n\n<pre><code class="language-py">x &lt; 2</code></pre>')
        for table in ("| a | b |\n|---|---|\n| 1 | 2 |", "a | b\n---|---\n1 | 2"):
            self.assertEqual(tf.to_html(prefix.apply(table)), label + "\n\n" + tf.to_html(table))

    def test_table_header_brackets_stay_in_the_cell_with_or_without_a_prefix(self):
        prefix = reply_prefix.Prefix("main", "high")
        for cell in ("[USD] Amount", "[USD]", "[main · high] Amount"):
            with self.subTest(cell=cell):
                table = f"{cell} | Date\n---|---\n10 | Monday"
                html = tf.to_html(table)
                self.assertTrue(html.startswith(f"<pre>{cell} │ Date"), html)
                self.assertEqual(tf.chunks(table), [(html, table)])
                self.assertEqual(tf.chunks(prefix.apply(table)),
                                 [(f"[main · high]\n\n{html}", f"[main · high]\n\n{table}")])

    def test_label_lookalikes_inside_code_and_mid_paragraph_are_untouched(self):
        md = "```toml\n[server]  # main config\n[web] | started\n```"
        self.assertEqual(tf.to_html(md), '<pre><code class="language-toml">[server]  # main config\n'
                                         '[web] | started</code></pre>')
        self.assertEqual(tf.chunks(md)[0][1], md, "the plain fallback is unchanged too")
        self.assertEqual(tf.to_html("intro\n[web] > ok"), "intro\n[web] &gt; ok")


class ChunkTest(unittest.TestCase):
    def test_short_reply_is_one_chunk_with_its_source(self):
        self.assertEqual(tf.chunks("**hi**"), [("<b>hi</b>", "**hi**")])

    def test_never_splits_inside_pre_and_stays_under_limit(self):
        code = "\n".join(f"line {i} <&>" for i in range(60))
        md = "intro **bold**\n\n```\n" + code + "\n```\n\nafter\n\n" + "word " * 300
        parts = tf.chunks(md, 400)
        self.assertGreater(len(parts), 3)
        lines = []
        for html, plain in parts:
            self.assertLessEqual(tf.size(html), 400)
            self.assertTrue(tags_balanced(html), html)
            self.assertEqual(html.count("<pre>"), html.count("</pre>"))
            for body in pre_bodies(html):
                lines += body.split("\n")
        self.assertEqual(lines, [f"line {i} &lt;&amp;&gt;" for i in range(60)], "every code line, once, in order")

    def test_huge_single_line_is_split(self):
        parts = tf.chunks("**" + "x&" * 3000 + "**", 1000)
        self.assertGreater(len(parts), 1)
        for html, _ in parts:
            self.assertLessEqual(tf.size(html), 1000)
            self.assertTrue(tags_balanced(html))

    def test_limit_counts_utf16_units(self):
        for html, _ in tf.chunks("🚀" * 3000, 4000):
            self.assertLessEqual(len(html.encode("utf-16-le")) // 2, 4000)


class CardHtmlTest(unittest.TestCase):
    """card_html(): a card's Markdown (the pinned overview) -> HTML, only **bold** and md_escape()'s escapes."""

    def test_escaped_text_is_exactly_html_escaped(self):
        from chat.notice_format import md_escape
        for text in ["Fix `foo` and `bar`", "a\x00b", "<Hi> & *b* _i_ ~~s~~ [a](b) # 1. - + | > \\ {c} 你好 🙂",
                     "**x** __y__", "`", "\\`a`\\", ""]:
            with self.subTest(text=text):
                self.assertEqual(tf.card_html(md_escape(text)), tf.esc(text))
        self.assertNotEqual(tf.to_html(md_escape("Fix `foo` and `bar`")), tf.esc("Fix `foo` and `bar`"),
                            "to_html reads code spans before escapes: why cards have their own renderer")

    def test_bold_lines_and_unpaired_marks(self):
        self.assertEqual(tf.card_html("📌 **Overview**\n\n**Dev jobs** → none"),
                         "📌 <b>Overview</b>\n\n<b>Dev jobs</b> → none")
        self.assertEqual(tf.card_html("**a** b **"), "<b>a</b> b **")
        self.assertEqual(tf.card_html("1 < 2 & 3"), "1 &lt; 2 &amp; 3")
        self.assertTrue(tags_balanced(tf.card_html("**a ** b **")))


class FakeTelegramAPI(telegram_api.Telegram):
    """Telegram.call records the request; HTML containing `refuse` is answered like Telegram does."""

    def __init__(self, refuse=None):
        super().__init__("TOKEN")
        self.refuse, self.calls = refuse, []

    def call(self, method, **params):
        self.calls.append(params)
        if self.refuse and params.get("parse_mode") == "HTML" and self.refuse in params["text"]:
            return {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}
        return {"ok": True, "result": {"message_id": len(self.calls)}}


class SendTest(unittest.TestCase):
    def test_link_titles_stay_out_of_html_and_plain_destinations(self):
        url = "https://example.org/guide"
        for target in (url, f"<{url}>"):
            for title in ('"Read more"', "'Read more'", "(Read more)", r'"See \"Guide\" (part 1)"'):
                with self.subTest(target=target, title=title):
                    tg = FakeTelegramAPI(refuse="<a ")
                    tg.send(1, f'[Guide]({target} {title}) [Notes](</tmp/My notes.md> "Local")', markdown=True)
                    html, plain = tg.calls
                    self.assertEqual(html["parse_mode"], "HTML")
                    self.assertEqual(html["text"], f'<a href="{url}">Guide</a> Notes')
                    self.assertNotIn("parse_mode", plain)
                    self.assertEqual(plain["text"], f"[Guide]({url}) Notes")

    def test_local_references_without_labels_have_safe_standalone_replies(self):
        for source, label in (("[](</workspace/example/Personal Site Build Brief.md>)", "Local file"),
                              ("![](</workspace/example/Preview Image.png>)", "Local image"),
                              ("![](docs/Preview Image.png)", "Local image")):
            with self.subTest(source=source):
                tg = FakeTelegramAPI(refuse="Local")
                tg.send(1, source, markdown=True)
                html, plain = tg.calls
                self.assertEqual(html["parse_mode"], "HTML")
                self.assertNotIn("parse_mode", plain)
                self.assertEqual([html["text"], plain["text"]], [label, label])
                self.assertEqual(tf.chunks(f"`{source}`"), [(f"<code>{tf.esc(source)}</code>", f"`{source}`")])

    def test_bare_url_endings_move_with_the_url_in_both_send_modes(self):
        for ending in ("_", "~", "*", r"\_", r"\~", r"\*"):
            with self.subTest(ending=ending):
                base = "https://example.org/a"
                url = base + ending[-1]
                prefix = "中" * (telegram_api.TG_LIMIT + 1 - tf.size(url))
                tg = FakeTelegramAPI(refuse="https://")
                tg.send(1, prefix + base + ending, markdown=True)
                self.assertEqual([c["text"] for c in tg.calls], [prefix, url, url])
                self.assertEqual([c.get("parse_mode") for c in tg.calls], ["HTML", "HTML", None])

                # An escape makes just the plain retry too long.
                tg = FakeTelegramAPI(refuse="https://")
                retry_prefix = r"\_" + prefix[2:]
                tg.send(1, retry_prefix + base + ending, markdown=True)
                self.assertEqual([c["text"] for c in tg.calls if "parse_mode" not in c], [retry_prefix, url])

    def test_link_moves_whole_before_rendering_a_long_line(self):
        prefix = "中" * 3996
        link = r"[完整 \[Build\] 🚀](https://github.com/example/docs/blob/main/a\_b/Brief%20v1.md?x=1&y=2)"
        anchor = '<a href="https://github.com/example/docs/blob/main/a_b/Brief%20v1.md?x=1&amp;y=2">完整 [Build] 🚀</a>'
        tg = FakeTelegramAPI()
        tg.send(1, prefix + link + " done", markdown=True)
        self.assertEqual([c["text"] for c in tg.calls], [prefix, anchor + " done"])
        self.assertTrue(all(c.get("parse_mode") == "HTML" for c in tg.calls))

    def test_link_label_spaces_and_bare_urls_are_not_split(self):
        for link, expected in (("[a long label](https://example.org/a)",
                                '<a href="https://example.org/a">a long label</a>'),
                               ("https://example.org/a_b", "https://example.org/a_b")):
            prefix = "🚀" * 1996
            tg = FakeTelegramAPI()
            tg.send(1, prefix + link, markdown=True)
            self.assertEqual([c["text"] for c in tg.calls], [prefix, expected])

    def test_oversized_anchor_keeps_a_url_that_fits_by_itself(self):
        url = "https://example.org/".ljust(telegram_api.TG_LIMIT, "a")
        tg = FakeTelegramAPI()
        tg.send(1, f"[Read]({url})", markdown=True)
        self.assertEqual([c["text"].strip() for c in tg.calls], ["Read", url])

    def test_url_that_only_fits_as_plain_text_stays_whole_after_lead(self):
        url = "https://example.org/?a=1" + "&b=2" * 600
        tg = FakeTelegramAPI()
        tg.send(1, f"[Read]({url})", markdown=True, lead=tf.process_block("Checking"))
        lead, plain = tg.calls
        self.assertIn("Earlier messages", lead["text"])
        self.assertNotIn("parse_mode", plain)
        self.assertEqual(plain["text"], f"Read {url}")

    def test_escaped_link_and_literal_examples_survive_refusal(self):
        tg = FakeTelegramAPI(refuse="<a ")
        example = "[Example](</tmp/Local notes.md>)"
        link = r"[A\&B 文件](<https://example.org/a\_b/文件%20v1.md>)"
        tg.send(1, f"`{example}` {link}\n\n~~~\n{example}\n~~~", markdown=True)
        html, plain = tg.calls
        self.assertIn('<a href="https://example.org/a_b/文件%20v1.md">A&amp;B 文件</a>', html["text"])
        self.assertNotIn("parse_mode", plain)
        self.assertEqual(plain["text"], f"`{example}` [A&B 文件](https://example.org/a_b/文件%20v1.md)\n\n"
                                        f"~~~\n{example}\n~~~")

    def test_plain_retry_of_a_split_reply_keeps_links_and_hides_local_targets(self):
        tg = FakeTelegramAPI(refuse="中")
        prefix = "中" * 3996
        tg.send(1, prefix + "[Brief](</tmp/Build Brief.md>)中" + r"[see](https://example.org/a\_b)", markdown=True)
        self.assertEqual([c["text"] for c in tg.calls if "parse_mode" not in c],
                         [prefix, "Brief中[see](https://example.org/a_b)"])
        self.assertTrue(all("tmp" not in c["text"] for c in tg.calls))

    def test_plain_send_is_unchanged(self):
        tg = FakeTelegramAPI()
        tg.send(1, "**not converted** <x>", reply_to=7)
        (call,) = tg.calls
        self.assertEqual(call["text"], "**not converted** <x>")
        self.assertNotIn("parse_mode", call)
        self.assertEqual(call["reply_parameters"]["message_id"], 7)

    def test_markdown_send_uses_html(self):
        tg = FakeTelegramAPI()
        tg.send(1, "[codex] **done** & ok", reply_to=7, markdown=True)
        (call,) = tg.calls
        self.assertEqual(call["parse_mode"], "HTML")
        self.assertEqual(call["text"], "[codex] <b>done</b> &amp; ok")

    def test_refused_part_is_resent_as_plain_text(self):
        tg = FakeTelegramAPI(refuse="<b>second</b>")
        md = "first part\n\n" + "x " * 1995 + "\n\n**second** part"
        tg.send(1, md, reply_to=7, buttons=[("Go", "go")], markdown=True)
        modes = [c.get("parse_mode") for c in tg.calls]
        self.assertEqual(modes, ["HTML", "HTML", "HTML", None])
        self.assertEqual(tg.calls[3]["text"], "**second** part")
        self.assertIn("reply_parameters", tg.calls[0])
        self.assertNotIn("reply_parameters", tg.calls[3])
        self.assertNotIn("reply_markup", tg.calls[1])
        self.assertIn("reply_markup", tg.calls[2], "the refused HTML try carried the buttons")
        self.assertEqual(tg.calls[3]["reply_markup"], {"inline_keyboard": [[{"text": "Go", "callback_data": "go"}]]})

    def test_buttons_only_on_last_chunk(self):
        tg = FakeTelegramAPI()
        tg.send(1, "\n\n".join(f"para {i} " + "y" * 900 for i in range(10)), buttons=[("A", "a")], markdown=True)
        self.assertGreater(len(tg.calls), 1)
        self.assertEqual([("reply_markup" in c) for c in tg.calls], [False] * (len(tg.calls) - 1) + [True])

    def test_call_returns_telegram_refusal(self):
        import io
        import urllib.error

        def urlopen(req, timeout):
            body = io.BytesIO(json.dumps({"ok": False, "description": "Bad Request: can't parse entities"}).encode())
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, body)

        real = telegram_api.urllib.request.urlopen
        telegram_api.urllib.request.urlopen = urlopen
        try:
            answer = telegram_api.Telegram("TOKEN").call("sendMessage", chat_id=1, text="x")
        finally:
            telegram_api.urllib.request.urlopen = real
        self.assertEqual(answer, {"ok": False, "description": "Bad Request: can't parse entities"})

    def test_call_survives_an_unreadable_error_body(self):
        import http.client
        import urllib.error

        class Body:
            def read(self, *a):
                raise http.client.IncompleteRead(b"")

            def close(self):
                pass

        for body in (Body(), io_bytes(b"[1, 2]"), io_bytes(b"<html>")):
            def urlopen(req, timeout, body=body):
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, body)

            real = telegram_api.urllib.request.urlopen
            telegram_api.urllib.request.urlopen = urlopen
            try:
                answer = telegram_api.Telegram("TOKEN").call("sendMessage", chat_id=1, text="x")
            finally:
                telegram_api.urllib.request.urlopen = real
            self.assertEqual(answer, {"ok": False, "description": "HTTP 502"})


def io_bytes(data):
    import io
    return io.BytesIO(data)


if __name__ == "__main__":
    unittest.main()
