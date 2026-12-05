"""collect.py のテスト(ネットワークにも Gemini にもつながずに動く)

実行方法: python -m unittest
Gemini の代わりに「偽のクライアント」を使い、決まった応答やエラーを返させて、
AI の結果の反映・失敗したときの切り替えが正しく動くかを確かめる。
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta

import collect


# ---------- テスト用の偽物 ----------

class FakeResponse:
    """generate_content の戻り値の代わり(.text だけ持つ)"""
    def __init__(self, text):
        self.text = text


class FakeAPIError(Exception):
    """google.genai の APIError の代わり(.code に HTTP のステータスコードを持つ)"""
    def __init__(self, code):
        super().__init__(f"{code} error")
        self.code = code


class FakeModels:
    """client.models の代わり。answers に書いた順に、応答を返すかエラーを投げる"""
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []  # どのモデルが呼ばれたかの記録

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(answer)


class FakeClient:
    def __init__(self, answers):
        self.models = FakeModels(answers)


def no_sleep(seconds):
    """テストでは本当に待つ必要がないので、何もしない"""


def sample_item(url, source_type="official"):
    source = {"name": "テスト", "source_type": source_type, "limit": 5}
    entry = {"title": "Title " + url, "url": url, "description": "desc", "published": None}
    return collect.make_item(source, entry)


# ---------- テスト本体 ----------

class ApplyAiItemsTest(unittest.TestCase):
    def test_reflects_fields_and_fixes_bad_values(self):
        a = sample_item("https://example.com/a")
        b = sample_item("https://example.com/b", source_type="community")
        c = sample_item("https://example.com/c")
        ai = {"items": [
            {"id": a["id"], "title_ja": "タイトルA", "summary_ja": "要約A", "explanation": "解説A",
             "category": "モデル", "importance": 3, "unverified": False},
            # カテゴリが一覧にない・重要度が範囲外 → 安全な値に直る
            # community なので AI が false と言っても unverified は true のまま
            {"id": b["id"], "title_ja": "タイトルB", "summary_ja": "要約B", "explanation": "解説B",
             "category": "謎のカテゴリ", "importance": 9, "unverified": False},
        ]}
        applied = collect.apply_ai_items([a, b, c], ai)
        self.assertEqual(applied, 2)
        self.assertEqual(a["title_ja"], "タイトルA")
        self.assertEqual(a["category"], "モデル")
        self.assertEqual(a["importance"], 3)
        self.assertFalse(a["unverified"])
        self.assertEqual(b["category"], "その他")
        self.assertEqual(b["importance"], 3)
        self.assertTrue(b["unverified"])
        # AI が返さなかった記事は初期値のまま
        self.assertEqual(c["title_ja"], "")
        self.assertEqual(c["category"], "その他")
        self.assertEqual(c["importance"], 1)

    def test_none_result_changes_nothing(self):
        a = sample_item("https://example.com/a")
        self.assertEqual(collect.apply_ai_items([a], None), 0)
        self.assertEqual(a["summary_ja"], "")


class CallGeminiTest(unittest.TestCase):
    def test_retry_then_next_model(self):
        ok = json.dumps({"items": []})
        # 1つ目のモデル: 429 が (再試行回数+1) 回続く → 2つ目のモデル: 成功
        answers = [FakeAPIError(429)] * (collect.AI_RETRIES + 1) + [ok]
        client = FakeClient(answers)
        result = collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep)
        self.assertEqual(result, {"items": []})
        self.assertEqual(client.models.calls[-1], collect.MODELS[1])

    def test_non_retryable_error_switches_model_immediately(self):
        client = FakeClient([FakeAPIError(404), json.dumps({"items": []})])
        collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep)
        self.assertEqual(client.models.calls, collect.MODELS[:2])

    def test_broken_json_switches_model(self):
        client = FakeClient(["これは JSON ではない", json.dumps({"items": []})])
        self.assertEqual(collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep), {"items": []})

    def test_all_models_fail_returns_none(self):
        client = FakeClient([FakeAPIError(500)] * 100)
        self.assertIsNone(collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep))


class EnrichAndDigestTest(unittest.TestCase):
    def test_enrich_items_with_fake_response(self):
        items = [sample_item(f"https://example.com/{i}") for i in range(3)]
        ai = {"items": [{"id": it["id"], "title_ja": "日本語", "summary_ja": "要約", "explanation": "解説",
                         "category": "研究", "importance": 2, "unverified": False} for it in items]}
        client = FakeClient([json.dumps(ai, ensure_ascii=False)])
        self.assertTrue(collect.enrich_items(client, items, sleep=no_sleep))
        self.assertTrue(all(it["category"] == "研究" for it in items))

    def test_enrich_items_failure_keeps_defaults(self):
        items = [sample_item("https://example.com/x")]
        client = FakeClient([FakeAPIError(500)] * 100)
        self.assertFalse(collect.enrich_items(client, items, sleep=no_sleep))
        self.assertEqual(items[0]["category"], "その他")

    def test_make_digest(self):
        digest = {"digest": "1行目\n2行目", "tips": [{"term": "LLM", "explanation": "説明"}],
                  "prompts": [{"title": "t", "prompt": "p", "explanation": "e"}]}
        client = FakeClient([json.dumps(digest, ensure_ascii=False)])
        result = collect.make_digest(client, [sample_item("https://example.com/a")], sleep=no_sleep)
        self.assertEqual(result, digest)

    def test_make_digest_failure(self):
        client = FakeClient([FakeAPIError(429)] * 100)
        self.assertIsNone(collect.make_digest(client, [sample_item("https://example.com/a")], sleep=no_sleep))


class MergeAndStateTest(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 6, 0, tzinfo=collect.JST)

    def test_merge_without_ai(self):
        items = [sample_item("https://example.com/a"), sample_item("https://example.com/b", "community")]
        data = collect.merge_day(None, items, None, False, "2026-12-05", self.NOW)
        self.assertFalse(data["ai_used"])
        self.assertEqual(data["digest"], "今日集めた記事は 2 件です。")
        self.assertEqual(data["tips"], [])
        self.assertEqual(data["prompts"], [])
        self.assertEqual(data["generated_at"], "2026-12-05T06:00:00+09:00")
        self.assertTrue(data["items"][1]["unverified"])
        # 内部用の _description は保存しない
        self.assertNotIn("_description", data["items"][0])

    def test_merge_second_run_appends_and_keeps_ai_digest(self):
        first = collect.merge_day(None, [sample_item("https://example.com/a")],
                                  {"digest": "AIのまとめ", "tips": [], "prompts": []}, True,
                                  "2026-12-05", self.NOW)
        # 2回目: 1件は重複、1件は新しい。AI なしでも既存の AI まとめは残る
        second = collect.merge_day(first, [sample_item("https://example.com/a"), sample_item("https://example.com/b")],
                                   None, False, "2026-12-05", self.NOW)
        self.assertEqual([it["url"] for it in second["items"]],
                         ["https://example.com/a", "https://example.com/b"])
        self.assertEqual(second["digest"], "AIのまとめ")
        self.assertTrue(second["ai_used"])

    def test_prune_seen(self):
        today = self.NOW.date()
        seen = {"old": (today - timedelta(days=31)).isoformat(),
                "keep": (today - timedelta(days=30)).isoformat(),
                "new": today.isoformat()}
        self.assertEqual(set(collect.prune_seen(seen, today)), {"keep", "new"})

    def test_select_new_entries(self):
        source = {"name": "HN", "source_type": "community", "limit": 2, "keyword_filter": True}
        entries = [
            {"title": "New LLM released", "url": "u1", "description": "", "published": self.NOW},
            {"title": "Cooking recipes", "url": "u2", "description": "", "published": self.NOW},  # AI と無関係
            {"title": "Claude tips", "url": "u3", "description": "", "published": None},
            {"title": "Old GPT news", "url": "u4", "description": "", "published": self.NOW - timedelta(days=5)},
        ]
        picked = collect.select_new_entries(source, entries, {}, set(), self.NOW)
        self.assertEqual([p["url"] for p in picked], ["u1", "u3"])
        # 採用済み(seen)は除かれ、新しい候補で埋め直さない(2回目の実行で増えないように)
        picked2 = collect.select_new_entries(source, entries, {"u1": "2026-12-05"}, set(), self.NOW)
        self.assertEqual([p["url"] for p in picked2], ["u3"])

    def test_update_index(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "index.json")
            collect.update_index(path, "2026-12-04")
            collect.update_index(path, "2026-12-05")
            collect.update_index(path, "2026-12-04")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"dates": ["2026-12-05", "2026-12-04"]})


class UnexpectedResponseTest(unittest.TestCase):
    """AI が想定外の形で返してきても、例外にならないこと(レビュー指摘 1)"""

    def test_items_none(self):
        a = sample_item("https://example.com/a")
        self.assertEqual(collect.apply_ai_items([a], {"items": None}), 0)
        self.assertEqual(collect.apply_ai_items([a], {"items": "文字列"}), 0)
        self.assertEqual(collect.apply_ai_items([a], {}), 0)

    def test_id_is_list_and_bad_elements(self):
        a = sample_item("https://example.com/a")
        ai = {"items": [
            {"id": ["配列の id"], "title_ja": "x"},  # id が配列 → どの記事とも一致しない
            "dict ではない要素",
            None,
            # 文字列項目が文字列でない → 空文字になる
            {"id": a["id"], "title_ja": ["配列"], "summary_ja": 123, "explanation": None,
             "category": ["モデル"], "importance": "高い", "unverified": "yes"},
        ]}
        self.assertEqual(collect.apply_ai_items([a], ai), 1)
        self.assertEqual(a["title_ja"], "")
        self.assertEqual(a["summary_ja"], "")
        self.assertEqual(a["explanation"], "")
        self.assertEqual(a["category"], "その他")
        self.assertEqual(a["importance"], 1)

    def test_numeric_id_matches_by_str(self):
        a = sample_item("https://example.com/a")
        a["id"] = "123"
        self.assertEqual(collect.apply_ai_items([a], {"items": [{"id": 123, "title_ja": "数値id"}]}), 1)
        self.assertEqual(a["title_ja"], "数値id")

    def test_digest_tips_none(self):
        result = collect.apply_ai_digest({"digest": "まとめ", "tips": None, "prompts": "文字列"})
        self.assertEqual(result, {"digest": "まとめ", "tips": [], "prompts": []})

    def test_digest_bad_elements(self):
        result = collect.apply_ai_digest({
            "digest": "まとめ",
            "tips": [None, "x", {"term": 1, "explanation": "説明"}],
            "prompts": [{"title": "t", "prompt": None, "explanation": ["e"]}],
        })
        self.assertEqual(result["tips"], [{"term": "", "explanation": "説明"}])
        self.assertEqual(result["prompts"], [{"title": "t", "prompt": "", "explanation": ""}])

    def test_digest_not_string(self):
        self.assertIsNone(collect.apply_ai_digest({"digest": ["配列"], "tips": [], "prompts": []}))
        self.assertIsNone(collect.apply_ai_digest(["dict ではない"]))


class RunAiTest(unittest.TestCase):
    """AI の処理全体で予期しない例外が起きても、止まらずに AI なしで続くこと(レビュー指摘 2)"""

    def test_unexpected_exception_is_caught(self):
        class BrokenClient:
            @property
            def models(self):
                raise RuntimeError("想定外")

        items = [sample_item("https://example.com/a")]
        used, digest = collect.run_ai(BrokenClient(), items, None, sleep=no_sleep)
        self.assertFalse(used)
        self.assertIsNone(digest)
        self.assertEqual(items[0]["category"], "その他")

    def test_success_with_broken_existing_file(self):
        items = [sample_item("https://example.com/a")]
        ai = {"items": [{"id": items[0]["id"], "title_ja": "t", "summary_ja": "s", "explanation": "e",
                         "category": "研究", "importance": 2, "unverified": False}]}
        digest = {"digest": "まとめ", "tips": [], "prompts": []}
        client = FakeClient([json.dumps(ai), json.dumps(digest)])
        # 既存ファイルの items が配列でなくても止まらない
        used, result = collect.run_ai(client, items, {"items": None}, sleep=no_sleep)
        self.assertTrue(used)
        self.assertEqual(result["digest"], "まとめ")


class FailedModelsTest(unittest.TestCase):
    """失敗したモデルを覚えて、2回目以降は飛ばすこと(レビュー指摘 3)"""

    def test_failed_model_is_skipped_next_time(self):
        ok = json.dumps({"items": []})
        failed = set()
        client = FakeClient([FakeAPIError(404), ok, ok])
        collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep, failed=failed)
        collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep, failed=failed)
        self.assertEqual(failed, {collect.MODELS[0]})
        # 2回目は1つ目のモデルを試さず、2つ目から始まる
        self.assertEqual(client.models.calls, [collect.MODELS[0], collect.MODELS[1], collect.MODELS[1]])

    def test_daily_limit_does_not_wait(self):
        waits = []
        err = FakeAPIError(429)
        err.args = ("429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel",)
        client = FakeClient([err, json.dumps({"items": []})])
        collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=waits.append)
        self.assertEqual(waits, [])  # 1日の上限なので待たない
        self.assertEqual(client.models.calls, collect.MODELS[:2])

    def test_per_day_lowercase(self):
        self.assertTrue(collect.is_daily_limit(Exception("Quota exceeded: requests per day")))
        self.assertFalse(collect.is_daily_limit(Exception("requests per minute")))

    def test_all_failed_stops_remaining_batches_and_digest(self):
        # 45件 = 3バッチ。1バッチ目で全モデルが 404 → 2・3バッチ目とまとめは呼ばない
        items = [sample_item(f"https://example.com/{i}") for i in range(45)]
        client = FakeClient([FakeAPIError(404)] * 100)
        used, digest = collect.run_ai(client, items, None, sleep=no_sleep)
        self.assertFalse(used)
        self.assertIsNone(digest)
        self.assertEqual(client.models.calls, collect.MODELS)  # 4回だけ


class NoRewriteTest(unittest.TestCase):
    """新着0件のときは、その日の JSON・index.json・seen.json を書き換えないこと(レビュー指摘 4)"""

    def test_second_run_without_new_items_keeps_files(self):
        original = collect.collect_all
        try:
            with tempfile.TemporaryDirectory() as d:
                out = os.path.join(d, "data")
                state = os.path.join(d, "seen.json")
                args = ["--no-ai", "--out", out, "--state", state]

                # 1回目: 新着1件
                collect.collect_all = lambda sources, seen, now: ([sample_item("https://example.com/a")], {"テスト": 1})
                collect.main(args)
                files = [os.path.join(out, n) for n in os.listdir(out)] + [state]
                # 更新時刻を過去にずらしておき、書き換えられたら変わるようにする
                for f in files:
                    os.utime(f, (1_000_000_000, 1_000_000_000))

                # 2回目: 新着0件
                collect.collect_all = lambda sources, seen, now: ([], {"テスト": 0})
                collect.main(args)
                for f in files:
                    self.assertEqual(os.path.getmtime(f), 1_000_000_000, f"{f} が書き換えられた")
        finally:
            collect.collect_all = original


class ParseTest(unittest.TestCase):
    def test_parse_rss(self):
        xml = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
        <item><title>Older</title><link>https://e.com/1</link><pubDate>Wed, 03 Dec 2026 00:00:00 GMT</pubDate></item>
        <item><title>Newer &amp; better</title><link>https://e.com/2</link><description>&lt;p&gt;Hi&lt;/p&gt;</description>
        <pubDate>Thu, 04 Dec 2026 15:00:00 GMT</pubDate></item>
        </channel></rss>"""
        entries = collect.parse_rss(xml)
        self.assertEqual(entries[0]["title"], "Newer & better")
        self.assertEqual(entries[0]["description"], "Hi")
        # 15:00 UTC は 日本時間の翌日 0:00
        self.assertEqual(entries[0]["published"].isoformat(), "2026-12-05T00:00:00+09:00")

    def test_parse_hf_papers(self):
        data = json.dumps([
            {"paper": {"id": "2612.00001", "title": "A", "summary": "s", "upvotes": 3,
                       "submittedOnDailyAt": "2026-12-04T10:00:00.000Z"}},
            {"paper": {"id": "2612.00002", "title": "B", "summary": "s", "upvotes": 10,
                       "submittedOnDailyAt": "2026-12-04T10:00:00.000Z"}},
        ]).encode("utf-8")
        entries = collect.parse_hf_papers(data)
        self.assertEqual(entries[0]["url"], "https://huggingface.co/papers/2612.00002")

    def test_encode_url(self):
        self.assertEqual(collect.encode_url("https://qiita.com/tags/生成ai/feed"),
                         "https://qiita.com/tags/%E7%94%9F%E6%88%90ai/feed")
        # すでに変換済みの URL は二重に変換しない
        self.assertEqual(collect.encode_url("https://a.com/?q=%E7"), "https://a.com/?q=%E7")


class XSourceTest(unittest.TestCase):
    """source_type "x"(X 上の話題)は、常に未確認扱いになること"""

    def test_make_item_and_ai_keep_unverified(self):
        x = sample_item("https://x.com/a/status/1", source_type="x")
        self.assertTrue(x["unverified"])
        ai = {"items": [{"id": x["id"], "title_ja": "t", "summary_ja": "s", "explanation": "e",
                         "category": "モデル", "importance": 2, "unverified": False}]}
        collect.apply_ai_items([x], ai)
        self.assertTrue(x["unverified"])

    def test_ai_input_includes_source_type(self):
        items = [sample_item("https://x.com/a/status/1", source_type="x")]
        client = FakeClient([json.dumps({"items": []})])
        prompts = []
        original = client.models.generate_content

        def capture(model, contents, config):
            prompts.append(contents)
            return original(model, contents, config)
        client.models.generate_content = capture
        collect.enrich_items(client, items, sleep=no_sleep)
        self.assertIn('"source_type": "x"', prompts[0])

    def test_desc_max(self):
        source = {"name": "AINews", "source_type": "x", "limit": 5}
        entry = {"title": "t", "url": "u", "description": "あ" * 2000, "published": None, "desc_max": 800}
        self.assertEqual(len(collect.make_item(source, entry)["_description"]), 800)


# AINews の1号分を模した小さな HTML。
# 実物と同じく、セクションの中は「太字だけの段落 = トピック名」+ 箇条書き、の形にしている
AINEWS_HTML = """
<div><p>前書き <a href="https://x.com/intro/status/0">intro</a></p></div>
<hr /><div><h1>AI Twitter Recap</h1></div>
<div><p><b>Topic One</b></p></div>
<div><ul>
  <li><p><b>Release</b>: Model A launched (<a href="https://x.com/alice/status/1?utm_source=latent.space&amp;utm_medium=ainews">@alice</a>).</p>
    <ul><li><p>Nested detail (<a href="https://x.com/bob/status/2">@bob</a>)</p></li></ul></li>
  <li><p>Second bullet</p></li>
</ul></div>
<div><p><b>Topic Two</b></p></div>
<div><ul><li><p>Only a blog link <a href="https://example.com/blog">blog</a></p></li></ul></div>
<div><p><b>Topic Three</b></p></div>
<div><ul><li><p>Also no X link</p></li></ul></div>
<div><h1>AI Reddit Recap</h1></div>
<div><p><b>Reddit topic</b></p></div>
<div><ul><li><p>Should not be included <a href="https://x.com/reddit/status/9">x</a></p></li></ul></div>
"""


class AINewsTest(unittest.TestCase):
    PUB = datetime(2026, 12, 5, 11, 0, tzinfo=collect.JST)
    ISSUE = "https://latent.space/p/ainews-test/"

    def test_topics_from_bold_paragraphs(self):
        entries = collect.ainews_entries("[AINews] Test", self.ISSUE, AINEWS_HTML, self.PUB)
        self.assertEqual([e["title"] for e in entries], ["Topic One", "Topic Two", "Topic Three"])
        # 最初の x.com のリンク(計測用の ?utm_... は取り除く)
        self.assertEqual(entries[0]["url"], "https://x.com/alice/status/1")
        # X のリンクがなければ号の URL。2件目以降は #topic-番号 で区別する
        self.assertEqual(entries[1]["url"], self.ISSUE)
        self.assertEqual(entries[2]["url"], self.ISSUE + "#topic-3")
        # 本文(入れ子の箇条書きも含む)は説明文に入る。次のセクション(Reddit)は含まない
        self.assertIn("Model A launched", entries[0]["description"])
        self.assertIn("Nested detail", entries[0]["description"])
        self.assertNotIn("Reddit", " ".join(e["description"] for e in entries))
        self.assertEqual(entries[0]["published"], self.PUB)

    def test_subheadings_and_long_body(self):
        html_text = ("<h2>AI Twitter Recap</h2><h3>Heading A</h3><p>" + "x" * 2000 + "</p>"
                     "<h3>Heading B</h3><p>see <a href='https://twitter.com/c/status/3'>c</a></p>"
                     "<h2>Next</h2><p>after</p>")
        entries = collect.ainews_entries("t", self.ISSUE, html_text, self.PUB)
        self.assertEqual([e["title"] for e in entries], ["Heading A", "Heading B"])
        self.assertEqual(len(entries[0]["description"]), collect.AINEWS_TOPIC_CHARS)
        self.assertEqual(entries[1]["url"], "https://twitter.com/c/status/3")

    def test_top_level_bullets_without_headings(self):
        # 見出しも太字段落もない号は、最上位の箇条書き1つを1件にする。
        # タイトルは「号のタイトル(トピック 番号)」で、本文は使わない(本文を JSON に保存しないため)
        long_text = "y" * 150
        html_text = ("<h1>AI Twitter Recap</h1><ul><li>First <a href='https://x.com/d/status/4'>d</a>"
                     "<ul><li>child</li></ul></li><li>" + long_text + "</li></ul>")
        entries = collect.ainews_entries("t", self.ISSUE, html_text, self.PUB)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["title"], "t(トピック 1)")
        self.assertEqual(entries[0]["url"], "https://x.com/d/status/4")
        self.assertEqual(entries[1]["title"], "t(トピック 2)")
        # 本文は AI への入力(description)にだけ入る
        self.assertIn("First", entries[0]["description"])
        self.assertIn(long_text, entries[1]["description"])

    def test_no_section_uses_whole_issue(self):
        html_text = "<h1>Something else</h1><p>" + "z" * 3000 + "</p>"
        entries = collect.ainews_entries("[AINews] Issue", self.ISSUE, html_text, self.PUB)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "[AINews] Issue")
        self.assertEqual(entries[0]["url"], self.ISSUE)
        self.assertEqual(len(entries[0]["description"]), collect.AINEWS_ISSUE_CHARS)

    def test_parse_ainews_rss_and_saved_json_has_no_body(self):
        xml = f"""<?xml version="1.0"?>
        <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>t</title>
        <item><title>[AINews] Old</title><link>https://latent.space/p/old/</link>
          <pubDate>Wed, 03 Dec 2026 00:00:00 GMT</pubDate>
          <content:encoded><![CDATA[<h1>AI Twitter Recap</h1><p><b>Old topic</b></p><ul><li>old</li></ul>]]></content:encoded></item>
        <item><title>[AINews] New</title><link>{self.ISSUE}</link>
          <pubDate>Fri, 05 Dec 2026 02:00:00 GMT</pubDate>
          <content:encoded><![CDATA[{AINEWS_HTML}]]></content:encoded></item>
        </channel></rss>""".encode("utf-8")
        entries = collect.parse_ainews(xml)
        # 新しい号が先、号の中はトピックの順
        self.assertEqual([e["title"] for e in entries],
                         ["Topic One", "Topic Two", "Topic Three", "Old topic"])
        self.assertEqual(entries[0]["published"].isoformat(), "2026-12-05T11:00:00+09:00")
        # 保存する JSON には本文(説明文)を入れない
        source = {"name": "AINews(X の話題まとめ)", "source_type": "x", "limit": 10}
        items = [collect.make_item(source, e) for e in entries]
        data = collect.merge_day(None, items, None, False, "2026-12-05", self.PUB)
        saved = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("Model A launched", saved)
        self.assertTrue(all(it["source_type"] == "x" and it["unverified"] for it in data["items"]))


class BackfillTest(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 6, 0, tzinfo=collect.JST)

    def make(self, url, published):
        source = {"name": "テスト", "source_type": "official", "limit": 5}
        return collect.make_item(source, {"title": "T " + url, "url": url, "description": "d",
                                          "published": published})

    def test_group_by_date(self):
        today = self.NOW.date()
        items = [
            self.make("a", self.NOW),
            # 12/3 20:00 UTC = 日本時間 12/4 5:00 → 12/4 のファイル
            self.make("b", datetime(2026, 12, 3, 20, 0, tzinfo=collect.timezone.utc).astimezone(collect.JST)),
            self.make("c", None),                               # 公開日なし → 今日
            self.make("d", self.NOW + timedelta(days=2)),       # 未来の日付 → 今日
            self.make("e", self.NOW - timedelta(days=10)),
        ]
        groups = collect.group_by_date(items, today)
        self.assertEqual({d: [it["url"] for it in v] for d, v in groups.items()},
                         {"2026-12-05": ["a", "c", "d"], "2026-12-04": ["b"], "2026-11-25": ["e"]})

    def test_backfill_sources(self):
        src = [{"name": "G", "url": "https://news.google.com/rss/search?q=生成AI&hl=ja", "type": "rss",
                "source_type": "news_ja", "limit": 5},
               {"name": "O", "url": "https://openai.com/news/rss.xml", "type": "rss",
                "source_type": "official", "limit": 2}]
        result = collect.backfill_sources(src, 14)
        self.assertEqual(result[0]["url"], "https://news.google.com/rss/search?q=生成AI when:14d&hl=ja")
        self.assertEqual([s["limit"] for s in result], [5, 2])  # limit は変えない(日ごとの枠で数える)
        self.assertEqual(src[0]["url"], "https://news.google.com/rss/search?q=生成AI&hl=ja")  # 元の一覧は変えない
        # 取得するときには空白が %20 に変換される
        self.assertIn("%20when:14d", collect.encode_url(result[0]["url"]))

    def test_select_uses_recent_days(self):
        source = {"name": "S", "source_type": "official", "limit": 10}
        entries = [{"title": "t", "url": "old", "description": "", "published": self.NOW - timedelta(days=10)}]
        self.assertEqual(collect.select_new_entries(source, entries, {}, set(), self.NOW), [])
        picked = collect.select_new_entries(source, entries, {}, set(), self.NOW, recent_days=14)
        self.assertEqual([p["url"] for p in picked], ["old"])

    def test_select_backfill_per_day(self):
        # 毎日 3 件ずつ、20 日分の記事(新しい順)。limit 2 なら、窓の 14 日分 × 各日 2 件 = 28 件
        source = {"name": "S", "source_type": "official", "limit": 2}
        entries = [{"title": f"t{d}-{i}", "url": f"u{d}-{i}", "description": "",
                    "published": self.NOW - timedelta(days=d, hours=i)}
                   for d in range(20) for i in range(3)]
        entries.append({"title": "no date", "url": "nodate", "description": "", "published": None})
        picked = collect.select_backfill_entries(source, entries, {}, set(), self.NOW, 14)
        urls = [p["url"] for p in picked]
        self.assertEqual(len(urls), 28)
        self.assertIn("u13-1", urls)       # 13日前(窓の最後の日)は入る
        self.assertNotIn("u14-0", urls)    # 14日前は窓の外
        self.assertNotIn("u0-2", urls)     # 各日 2 件まで
        self.assertNotIn("nodate", urls)   # 公開日なしは今日の分。今日の枠はもう埋まっている
        # 採用済みは除くが、その日の枠を別の記事で埋め直さない
        picked2 = collect.select_backfill_entries(source, entries, {"u1-0": "x"}, set(), self.NOW, 14)
        self.assertEqual(len(picked2), 27)
        self.assertNotIn("u1-2", [p["url"] for p in picked2])

    def test_select_backfill_daily_limit_override(self):
        source = {"name": "AINews", "source_type": "x", "limit": 10, "backfill_daily_limit": 15}
        entries = [{"title": f"t{i}", "url": f"u{i}", "description": "",
                    "published": self.NOW - timedelta(days=1)} for i in range(20)]
        self.assertEqual(len(collect.select_backfill_entries(source, entries, {}, set(), self.NOW, 14)), 15)

    def test_cap_items_drops_oldest_days(self):
        today = self.NOW.date()
        items = [self.make(f"d{d}-{i}", self.NOW - timedelta(days=d)) for d in (3, 0, 1) for i in range(2)]
        kept, dropped = collect.cap_items(items, today, max_items=3)
        self.assertEqual(dropped, 3)
        self.assertEqual([it["url"] for it in kept], ["d0-0", "d0-1", "d1-0"])
        same, none = collect.cap_items(items, today, max_items=10)
        self.assertEqual((len(same), none), (6, 0))

    def test_digest_prompt_uses_day_label(self):
        digest = json.dumps({"digest": "まとめ", "tips": [], "prompts": []}, ensure_ascii=False)
        client = FakeClient([digest])
        prompts = []
        original = client.models.generate_content

        def capture(model, contents, config):
            prompts.append(contents)
            return original(model, contents, config)
        client.models.generate_content = capture
        collect.make_digest(client, [sample_item("https://e.com/a")], sleep=no_sleep, label="この日(2026-12-01)")
        self.assertIn("この日(2026-12-01)の AI ニュースの一覧", prompts[0])
        self.assertNotIn("今日", prompts[0])

    def test_ai_budget_limits_calls(self):
        # 100件 = 5バッチ。上限 3 回なら、3バッチだけ送ってまとめは作らない
        items = [self.make(f"https://e.com/{i}", self.NOW - timedelta(days=i % 7)) for i in range(100)]
        groups = collect.group_by_date(items, self.NOW.date())
        client = FakeClient([json.dumps({"items": []})] * 100)
        used, digests = collect.run_ai_backfill(client, groups, {}, "2026-12-05", sleep=no_sleep, max_calls=3)
        self.assertEqual(len(client.models.calls), 3)
        self.assertEqual(digests, {})

    def test_budget_counts_retries(self):
        budget = collect.AiBudget(2)
        client = FakeClient([FakeAPIError(429)] * 10)
        self.assertIsNone(collect.call_gemini(client, "p", collect.ITEMS_SCHEMA, sleep=no_sleep, budget=budget))
        self.assertEqual(len(client.models.calls), 2)
        self.assertTrue(budget.exhausted())

    def test_digest_only_for_days_with_enough_items(self):
        # 今日: 1件(今日はいつもどおりまとめを作る)、12/4: 5件(作る)、12/3: 4件(作らない)
        items = ([self.make("t0", self.NOW)]
                 + [self.make(f"a{i}", self.NOW - timedelta(days=1)) for i in range(5)]
                 + [self.make(f"b{i}", self.NOW - timedelta(days=2)) for i in range(4)])
        groups = collect.group_by_date(items, self.NOW.date())
        ai = {"items": [{"id": it["id"], "title_ja": "日本語", "summary_ja": "要約", "explanation": "e",
                         "category": "研究", "importance": 2, "unverified": False} for it in items]}
        digest = json.dumps({"digest": "まとめ", "tips": [], "prompts": []}, ensure_ascii=False)
        client = FakeClient([json.dumps(ai, ensure_ascii=False), digest, digest])
        used, digests = collect.run_ai_backfill(client, groups, {}, "2026-12-05", sleep=no_sleep)
        self.assertEqual(sorted(digests), ["2026-12-04", "2026-12-05"])
        self.assertEqual(len(client.models.calls), 3)  # 要約1回 + まとめ2回
        self.assertTrue(all(used.values()))

    def test_main_backfill_writes_files_per_date(self):
        original = collect.collect_all
        calls = []
        try:
            with tempfile.TemporaryDirectory() as d:
                out = os.path.join(d, "data")
                state = os.path.join(d, "seen.json")
                now = datetime.now(collect.JST)
                today = now.date().isoformat()
                past = (now - timedelta(days=3)).date().isoformat()
                # 過去の日のファイルがすでにある(同じ URL の記事は重複させない)
                os.makedirs(out)
                old = collect.merge_day(None, [self.make("https://e.com/dup", now - timedelta(days=3))],
                                        None, False, past, now)
                collect.save_json(os.path.join(out, f"{past}.json"), old)

                def fake_collect(sources, seen, now_, recent_days=collect.RECENT_DAYS, backfill=False):
                    calls.append((sources, recent_days, backfill))
                    return ([self.make("https://e.com/new", now_),
                             self.make("https://e.com/dup", now_ - timedelta(days=3)),
                             self.make("https://e.com/old", now_ - timedelta(days=3))], {"テスト": 3})
                collect.collect_all = fake_collect
                collect.main(["--no-ai", "--backfill", "14", "--out", out, "--state", state])

                self.assertEqual(calls[0][1:], (14, True))
                with open(os.path.join(out, f"{past}.json"), encoding="utf-8") as f:
                    past_data = json.load(f)
                self.assertEqual([it["url"] for it in past_data["items"]],
                                 ["https://e.com/dup", "https://e.com/old"])
                self.assertEqual(past_data["digest"], "この日の記事は 2 件です。")
                with open(os.path.join(out, "index.json"), encoding="utf-8") as f:
                    self.assertEqual(json.load(f), {"dates": [today, past]})
                with open(state, encoding="utf-8") as f:
                    self.assertEqual(set(json.load(f)), {"https://e.com/new", "https://e.com/dup", "https://e.com/old"})
        finally:
            collect.collect_all = original

    def test_backfill_days_must_be_in_range(self):
        with self.assertRaises(SystemExit):
            collect.parse_args(["--backfill", "31"])
        with self.assertRaises(SystemExit):
            collect.parse_args(["--backfill", "-1"])
        with self.assertRaises(SystemExit):
            collect.parse_args(["--backfill", "0"])
        self.assertIsNone(collect.parse_args([]).backfill)
        self.assertEqual(collect.parse_args(["--backfill", "14"]).backfill, 14)


class EchoModels:
    """送られてきた記事の id をそのまま使って要約を返す、偽の Gemini(埋め直しのテスト用)。

    記事の要約の依頼(プロンプトに JSON の記事一覧が入っている)には、全記事ぶんの要約を返し、
    まとめの依頼には決まったまとめを返す。
    """
    def __init__(self):
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        if "記事一覧:\n[" in contents:
            articles = json.loads(contents.split("記事一覧:\n", 1)[1])
            return FakeResponse(json.dumps({"items": [
                {"id": a["id"], "title_ja": "日本語", "summary_ja": "埋めた要約", "explanation": "解説",
                 "category": "研究", "importance": 2, "unverified": False} for a in articles]},
                ensure_ascii=False))
        return FakeResponse(json.dumps({"digest": "AIのまとめ", "tips": [], "prompts": []}, ensure_ascii=False))


class EchoClient:
    def __init__(self):
        self.models = EchoModels()


class FillMissingSummariesTest(unittest.TestCase):
    TODAY = datetime(2026, 12, 5, 6, 0, tzinfo=collect.JST).date()
    NOW = datetime(2026, 12, 5, 6, 0, tzinfo=collect.JST)

    def write_day(self, out, days_ago, items, digest=None, ai_used=False):
        d = (self.TODAY - timedelta(days=days_ago)).isoformat()
        data = collect.merge_day(None, items, None, ai_used, d, self.NOW)
        if digest is not None:
            data["digest"] = digest
        path = os.path.join(out, f"{d}.json")
        collect.save_json(path, data)
        os.utime(path, (1_000_000_000, 1_000_000_000))  # 書き換えられたら更新時刻が変わるようにする
        return path

    @staticmethod
    def read(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def test_only_empty_items_are_filled(self):
        with tempfile.TemporaryDirectory() as out:
            done = sample_item("https://e.com/done")
            done["summary_ja"] = "前からある要約"
            path = self.write_day(out, 0, [done, sample_item("https://e.com/a"), sample_item("https://e.com/b")])
            client = EchoClient()
            filled = collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep)
            self.assertEqual(filled, 2)
            data = self.read(path)
            self.assertEqual([it["summary_ja"] for it in data["items"]], ["前からある要約", "埋めた要約", "埋めた要約"])
            self.assertTrue(data["ai_used"])
            # 記事が5件未満なので、まとめは作り直さない(要約1回だけ)
            self.assertEqual(len(client.models.calls), 1)
            self.assertEqual(data["digest"], "今日集めた記事は 3 件です。")

    def test_max_items_newest_first(self):
        with tempfile.TemporaryDirectory() as out:
            paths = [self.write_day(out, n, [sample_item(f"https://e.com/{n}/{i}") for i in range(30)],
                                    digest="AIのまとめ(既存)") for n in range(3)]
            client = EchoClient()
            filled = collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep)
            self.assertEqual(filled, collect.FILL_MAX_ITEMS)
            self.assertEqual(len(client.models.calls), 3)  # 20件ずつ 3 回
            self.assertTrue(all(it["summary_ja"] for it in self.read(paths[0])["items"]))
            self.assertTrue(all(it["summary_ja"] for it in self.read(paths[1])["items"]))
            # 一番古い日は上限に届いたので手を付けない(ファイルも書き換えない)
            self.assertEqual(os.path.getmtime(paths[2]), 1_000_000_000)

    def test_old_files_outside_window_are_ignored(self):
        with tempfile.TemporaryDirectory() as out:
            path = self.write_day(out, collect.FILL_DAYS, [sample_item("https://e.com/old")])
            client = EchoClient()
            self.assertEqual(collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep), 0)
            self.assertEqual(client.models.calls, [])
            self.assertEqual(os.path.getmtime(path), 1_000_000_000)

    def test_no_change_no_rewrite(self):
        with tempfile.TemporaryDirectory() as out:
            done = sample_item("https://e.com/done")
            done["summary_ja"] = "要約"
            path = self.write_day(out, 0, [done], digest="AIのまとめ", ai_used=True)
            client = EchoClient()
            self.assertEqual(collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep), 0)
            self.assertEqual(client.models.calls, [])
            self.assertEqual(os.path.getmtime(path), 1_000_000_000)

    def test_digest_remade_for_at_most_two_days(self):
        with tempfile.TemporaryDirectory() as out:
            paths = [self.write_day(out, n, [sample_item(f"https://e.com/{n}/{i}") for i in range(5)])
                     for n in range(3)]
            client = EchoClient()
            collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep)
            digests = [self.read(p)["digest"] for p in paths]
            self.assertEqual(digests[:2], ["AIのまとめ", "AIのまとめ"])
            self.assertEqual(digests[2], "この日の記事は 5 件です。")  # 3日目は上限(2日分)を超えるので AI なしのまま
            self.assertTrue(all(self.read(p)["ai_used"] for p in paths))  # 要約は3日分とも付いた
            self.assertEqual(len(client.models.calls), 1 + 2)  # 要約 15件 = 1回 + まとめ 2回

    def test_all_models_failed_stops_immediately(self):
        with tempfile.TemporaryDirectory() as out:
            path = self.write_day(out, 0, [sample_item("https://e.com/a")])
            client = EchoClient()
            filled = collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep,
                                                    failed=set(collect.MODELS))
            self.assertEqual(filled, 0)
            self.assertEqual(client.models.calls, [])
            self.assertEqual(os.path.getmtime(path), 1_000_000_000)

    def test_ai_failure_keeps_file(self):
        with tempfile.TemporaryDirectory() as out:
            path = self.write_day(out, 0, [sample_item("https://e.com/a")])
            client = FakeClient([FakeAPIError(404)] * 100)
            self.assertEqual(collect.fill_missing_summaries(client, out, self.TODAY, sleep=no_sleep), 0)
            self.assertEqual(os.path.getmtime(path), 1_000_000_000)

    def test_is_fallback_digest(self):
        self.assertTrue(collect.is_fallback_digest("今日集めた記事は 76 件です。"))
        self.assertTrue(collect.is_fallback_digest("この日の記事は 5 件です。"))
        self.assertTrue(collect.is_fallback_digest(""))
        self.assertFalse(collect.is_fallback_digest("AI のまとめ\n2行目"))


if __name__ == "__main__":
    unittest.main()
