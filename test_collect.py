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


if __name__ == "__main__":
    unittest.main()
