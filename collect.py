"""AI ニュース収集スクリプト

処理の流れ:
  1. sources.py の情報源(RSS / Hugging Face Daily Papers)を1つずつ取得する
  2. すでに採用した記事(state/seen.json)や古い記事を除き、新着だけを残す
  3. GEMINI_API_KEY があれば、Gemini で日本語の要約・解説・分類と「今日のまとめ」を作る
  4. docs/data/YYYY-MM-DD.json と docs/data/index.json に保存する(表示用ページが読む)

使い方:
  python collect.py                 … 通常の実行(キーがあれば AI を使う)
  python collect.py --no-ai         … AI を使わずに集めるだけ
  python collect.py --out DIR       … 出力先を docs/data 以外にする(テスト用)
  python collect.py --state FILE    … seen.json の場所を変える(テスト用)
"""

import argparse
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone

import feedparser

from sources import SOURCES

# ---------------------------------------------------------------------------
# 設定値
# ---------------------------------------------------------------------------

# 日本時間(JST = UTC+9)。zoneinfo は Windows だと tzdata が別途必要になるため、
# 固定の +9 時間で表す(日本は夏時間がないのでこれで正しい)
JST = timezone(timedelta(hours=9))

USER_AGENT = "ai-news-bot/1.0"
TIMEOUT = 15            # 1つの情報源を取りに行くときの待ち時間の上限(秒)
RECENT_DAYS = 3         # 公開日が分かる記事は、直近この日数以内のものだけ採用する
SEEN_KEEP_DAYS = 30     # seen.json の記録を残す日数(これより古い記録は消す)
DESC_MAX_CHARS = 500    # AI に渡す説明文の最大文字数(長すぎると料金・回数制限に響く)

# AI 関連
AI_BATCH_SIZE = 20      # 1リクエストでまとめて処理する記事の数
AI_INTERVAL = 5         # リクエストとリクエストの間に待つ秒数(無料枠の回数制限への配慮)
AI_RETRY_WAIT = 20      # 429(回数制限)などのとき、再試行までに待つ秒数
AI_RETRIES = 2          # 1つのモデルで再試行する回数
# 上から順に試し、だめなら次のモデルへ切り替える(gemini-chat/chat.py と同じ並び)
MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
]
CATEGORIES = ["モデル", "ツール・サービス", "使い方・プロンプト", "研究", "業界・ビジネス", "その他"]

# このファイルがあるフォルダ。既定の出力先などはここを基準にする
# (どのフォルダから実行しても同じ場所に出力されるようにするため)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(BASE_DIR, "docs", "data")
DEFAULT_STATE = os.path.join(BASE_DIR, "state", "seen.json")

# Hacker News など AI 以外の話題も混ざる情報源で、タイトルを絞り込むためのキーワード。
# \b は「単語の区切り」。"AI" が "SAID" の一部に反応しないようにするために付けている
AI_KEYWORDS = re.compile(
    r"\b(AI|A\.I\.|AGI|LLMs?|GPT[-\w.]*|ChatGPT|Claude|Gemini|OpenAI|Anthropic|DeepMind|"
    r"Mistral|Llama|Qwen|DeepSeek|Copilot|Hugging ?Face|machine learning|deep learning|"
    r"neural|transformers?|chatbots?|RAG|diffusion|fine-?tun\w*|inference|embeddings?|"
    r"prompts?|AI agents?|agentic|language models?)\b",
    re.IGNORECASE,
)


def log(msg):
    """進み具合を表示する(GitHub Actions のログにも残る)"""
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# 取得まわり
# ---------------------------------------------------------------------------

def encode_url(url):
    """日本語を含む URL(Google ニュース・Qiita)を、%XX の形に変換する。

    safe に書いた記号は URL の区切りとして意味があるので変換しない。
    % も入れておくと、すでに変換済みの URL を二重に変換しない。
    """
    return urllib.parse.quote(url, safe=":/?&=+%#")


def fetch_bytes(url):
    """URL の中身をバイト列で取得する。gzip / deflate で圧縮されていれば展開して返す。"""
    req = urllib.request.Request(
        encode_url(url),
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
        data = res.read()
        encoding = (res.headers.get("Content-Encoding") or "").lower()
    # DeepMind のように、頼んでいなくても gzip で返すサーバーがあるため、
    # ヘッダーだけでなく先頭の2バイト(gzip の目印 1f 8b)でも判定する
    if "gzip" in encoding or data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif "deflate" in encoding:
        data = zlib.decompress(data)
    return data


def clean_text(text):
    """HTML タグを取り除き、&amp; などを元の文字に戻し、空白を1つにまとめる"""
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def make_id(url):
    """URL から記事 ID を作る(同じ URL なら必ず同じ ID になる)"""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def struct_to_jst(st):
    """feedparser の日付(UTC の time.struct_time)を JST の datetime に変換する"""
    if not st:
        return None
    try:
        return datetime(*st[:6], tzinfo=timezone.utc).astimezone(JST)
    except (TypeError, ValueError):
        return None


def iso_to_jst(text):
    """"2026-12-04T10:00:00.000Z" のような文字列を JST の datetime に変換する"""
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST)


def parse_rss(data):
    """RSS / Atom のバイト列を、共通の形(dict のリスト)に変換する"""
    feed = feedparser.parse(data)
    entries = []
    for e in feed.entries:
        url = (e.get("link") or "").strip()
        title = clean_text(e.get("title"))
        if not url or not title:
            continue
        published = struct_to_jst(e.get("published_parsed") or e.get("updated_parsed"))
        entries.append({
            "title": title,
            "url": url,
            "description": clean_text(e.get("summary") or e.get("description")),
            "published": published,
        })
    # 新しい順に並べる(公開日が分からない記事は、元の順番のまま後ろへ)
    dated = [x for x in entries if x["published"]]
    undated = [x for x in entries if not x["published"]]
    dated.sort(key=lambda x: x["published"], reverse=True)
    return dated + undated


def parse_hf_papers(data):
    """Hugging Face Daily Papers の JSON を、共通の形に変換する(upvotes の多い順)"""
    papers = json.loads(data.decode("utf-8"))
    entries = []
    for p in papers:
        paper = p.get("paper") or {}
        pid = paper.get("id")
        title = clean_text(paper.get("title") or p.get("title"))
        if not pid or not title:
            continue
        entries.append({
            "title": title,
            "url": f"https://huggingface.co/papers/{pid}",
            "description": clean_text(paper.get("summary") or p.get("summary")),
            # Daily Papers に載った日を公開日として扱う
            "published": iso_to_jst(paper.get("submittedOnDailyAt") or p.get("publishedAt")),
            "upvotes": paper.get("upvotes") or 0,
        })
    entries.sort(key=lambda x: x["upvotes"], reverse=True)
    return entries


def fetch_source(source):
    """1つの情報源を取得して、記事のリストを返す(失敗したら例外を投げる)"""
    data = fetch_bytes(source["url"])
    if source["type"] == "hf_papers":
        return parse_hf_papers(data)
    return parse_rss(data)


def select_new_entries(source, entries, seen, used_urls, now):
    """1つの情報源の記事から、採用するものを最大 limit 件選ぶ。

    手順:
      1. 対象外の記事を除く
         - 公開日が分かっていて、RECENT_DAYS 日より古い記事(OpenAI のように過去記事が全部入っているフィード対策)
         - keyword_filter が True の情報源で、AI 関連のキーワードを含まない記事
      2. 残りの「先頭(新しい順・hf_papers は upvotes 順)の limit 件」を候補にする
      3. 候補から、採用済みの記事を除く
         - seen.json にある(前回までに採用した)記事
         - 今回の実行で、別の情報源からすでに採用した記事(Qiita の複数タグなど)

    先に limit 件に絞ってから採用済みを除くのがポイント。
    逆にすると、同じ日に2回実行したとき「採用済みの次の記事」を limit 件ずつ拾ってしまい、
    実行するたびに古い記事が少しずつ増えてしまう。
    """
    oldest = now - timedelta(days=RECENT_DAYS)
    candidates = []
    for e in entries:
        if e["published"] and e["published"] < oldest:
            continue
        if source.get("keyword_filter") and not AI_KEYWORDS.search(e["title"]):
            continue
        candidates.append(e)
    candidates = candidates[:source.get("limit", 5)]

    selected = []
    for e in candidates:
        url = e["url"]
        if url in seen or url in used_urls:
            continue
        used_urls.add(url)
        selected.append(make_item(source, e))
    return selected


def make_item(source, entry):
    """出力用の記事データを作る。AI で埋める欄は、AI なしのときの初期値にしておく"""
    return {
        "id": make_id(entry["url"]),
        "title": entry["title"],
        "title_ja": "",
        "url": entry["url"],
        "source": source["name"],
        "source_type": source["source_type"],
        "published": entry["published"].isoformat() if entry["published"] else "",
        "summary_ja": "",
        "explanation": "",
        "category": "その他",
        # community(掲示板など)は噂や個人の意見が多いので、最初から「未確認」扱い
        "unverified": source["source_type"] == "community",
        "importance": 1,
        # AI に渡すための説明文。保存するときには取り除く
        "_description": entry["description"][:DESC_MAX_CHARS],
    }


def collect_all(sources, seen, now):
    """全情報源を取得する。1つが失敗しても止めずに次へ進む"""
    items = []
    used_urls = set()
    counts = {}
    for source in sources:
        try:
            entries = fetch_source(source)
        except Exception as e:  # ネットワークエラー・形式の違いなど、何があっても次へ進む
            log(f"[失敗] {source['name']}: {type(e).__name__}: {e}")
            counts[source["name"]] = 0
            continue
        picked = select_new_entries(source, entries, seen, used_urls, now)
        counts[source["name"]] = len(picked)
        log(f"[取得] {source['name']}: {len(entries)} 件中 {len(picked)} 件を採用")
        items.extend(picked)
    return items, counts


# ---------------------------------------------------------------------------
# seen.json(採用済み URL の記録)
# ---------------------------------------------------------------------------

def load_json(path, default):
    """JSON ファイルを読む。ファイルがない・壊れているときは default を返す"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError) as e:
        log(f"[注意] {path} を読めませんでした({e})。空として扱います")
        return default


def save_json(path, data):
    """JSON ファイルを保存する。

    いったん .tmp に書いてから置き換えるので、途中で止まっても元のファイルが壊れない。
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def prune_seen(seen, today):
    """SEEN_KEEP_DAYS 日より古い記録を消す(ファイルが大きくなり続けないように)"""
    limit = (today - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    # 日付は "YYYY-MM-DD" の文字列なので、文字列のまま大小比較できる
    return {url: d for url, d in seen.items() if isinstance(d, str) and d >= limit}


# ---------------------------------------------------------------------------
# Gemini まわり
# ---------------------------------------------------------------------------

# 記事ごとの要約・解説を返させるための形(response_schema)。
# 形を決めておくと、Gemini が必ずこの形の JSON で返してくれる
ITEMS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "STRING"},
                    "title_ja": {"type": "STRING"},
                    "summary_ja": {"type": "STRING"},
                    "explanation": {"type": "STRING"},
                    "category": {"type": "STRING", "enum": CATEGORIES},
                    "importance": {"type": "INTEGER"},
                    "unverified": {"type": "BOOLEAN"},
                },
                "required": ["id", "title_ja", "summary_ja", "explanation",
                             "category", "importance", "unverified"],
            },
        },
    },
    "required": ["items"],
}

# 今日のまとめ・豆知識・おすすめプロンプトを返させるための形
DIGEST_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "digest": {"type": "STRING"},
        "tips": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "term": {"type": "STRING"},
                    "explanation": {"type": "STRING"},
                },
                "required": ["term", "explanation"],
            },
        },
        "prompts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "prompt": {"type": "STRING"},
                    "explanation": {"type": "STRING"},
                },
                "required": ["title", "prompt", "explanation"],
            },
        },
    },
    "required": ["digest", "tips", "prompts"],
}

ITEMS_PROMPT = """あなたは AI ニュースを日本語で紹介する編集者です。
読者は「AI を学び始めて2週間」の初心者です。
下の JSON は今日集めた記事の一覧です(id・タイトル・説明文・情報源)。
すべての記事について、次の項目を作ってください。id は入力の値をそのまま使ってください。
- title_ja: 日本語のタイトル(元が日本語ならそのままでよい)
- summary_ja: 日本語の要約を2〜3文で
- explanation: 初心者向けのひとこと解説。専門用語はかみ砕いて、「何がうれしいのか」がわかるように1〜2文で
- category: {categories} のどれか1つ
- importance: 1〜3(3 = 多くの人に影響する大きなニュース、1 = 細かい話題)
- unverified: 噂・リーク・未確認の情報なら true、公式発表や確かな事実なら false
説明文が短い・空の記事は、タイトルから分かる範囲で書き、推測で事実を足さないでください。

記事一覧:
{articles}
"""

DIGEST_PROMPT = """あなたは AI ニュースを日本語で紹介する編集者です。
読者は「AI を学び始めて2週間」の初心者です。
下は今日集めた AI ニュースの一覧です。これをもとに、次の3つを作ってください。
- digest: 今日のまとめ。改行で区切って5行程度。特に大事な話題から順に、やさしい言葉で
- tips: 今日の記事に関係する AI の豆知識・用語解説を3つ(term = 用語、explanation = 初心者向けの説明)
- prompts: 今日からすぐ使えるおすすめプロンプトを3つ(title = 用途、prompt = そのまま貼れるプロンプト本文、explanation = なぜうまくいくのか)

記事一覧:
{articles}
"""


def make_config(schema):
    """Gemini に「この形の JSON で返して」と頼むための設定を作る"""
    from google.genai import types  # AI を使わないときは読み込まなくて済むよう、ここで import する
    return types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0.3,  # 低めにして、要約がぶれにくいようにする
    )


def is_retryable(error):
    """少し待てば成功しそうなエラー(回数制限・混雑)かどうかを判定する"""
    code = getattr(error, "code", None)
    if code in (429, 500, 502, 503, 504):
        return True
    text = str(error)
    return any(k in text for k in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "timed out"))


def is_daily_limit(error):
    """1日あたりの上限に達したエラーかどうか。

    1日の上限は数秒〜数十秒待っても回復しないので、待たずに次のモデルへ切り替えるために判定する。
    (Gemini の 429 エラー文には "GenerateRequestsPerDayPerProjectPerModel" のような名前が入る)
    """
    text = str(error)
    return "PerDay" in text or "per day" in text.lower()


def all_models_failed(failed, models=MODELS):
    """すべてのモデルが「使えない」と記録されたかどうか"""
    return failed is not None and all(m in failed for m in models)


def call_gemini(client, prompt, schema, models=MODELS, sleep=time.sleep, failed=None):
    """Gemini に1回質問して、返ってきた JSON を dict で返す。

    - 429 などの一時的なエラーは、AI_RETRY_WAIT 秒待って同じモデルで再試行する
    - 1日の上限のエラーは、待っても回復しないので待たずに次のモデルへ
    - 再試行してもだめ、またはモデルが使えないエラーなら、次のモデルに切り替える
    - 全部のモデルがだめなら None を返す(例外は投げない。スクリプトを止めないため)

    failed: 使えなかったモデル名を入れておく集合(set)。複数回の呼び出しで同じ集合を渡すと、
            一度失敗したモデルを2回目以降は飛ばすので、無駄な待ち時間とリクエストを減らせる。
    """
    if failed is None:
        failed = set()
    config = make_config(schema)
    for model in models:
        if model in failed:
            continue  # 前の呼び出しで使えなかったモデルは試さない
        for attempt in range(AI_RETRIES + 1):
            try:
                res = client.models.generate_content(model=model, contents=prompt, config=config)
                return json.loads(res.text)
            except json.JSONDecodeError as e:
                # 形のおかしい JSON が返ってきた。モデル自体は動いているので failed には入れず、
                # 今回の質問だけ次のモデルに任せる
                log(f"  [AI] {model}: JSON として読めませんでした({e})。次のモデルを試します")
                break
            except Exception as e:
                if is_retryable(e) and not is_daily_limit(e) and attempt < AI_RETRIES:
                    log(f"  [AI] {model}: 一時的なエラー({type(e).__name__})。{AI_RETRY_WAIT} 秒待って再試行します")
                    sleep(AI_RETRY_WAIT)
                    continue
                reason = "1日の上限" if is_daily_limit(e) else type(e).__name__
                log(f"  [AI] {model}: 使えませんでした({reason})。次のモデルを試します")
                failed.add(model)
                break
    return None


def apply_ai_items(items, ai_result):
    """Gemini が返した記事ごとの結果を、id で対応させて記事データに書き込む。

    返ってきた値が想定外(カテゴリが一覧にない・重要度が範囲外など)でも、
    安全な値に直してから書き込む。反映できた件数を返す。
    """
    if not isinstance(ai_result, dict):
        return 0
    results = ai_result.get("items")
    if not isinstance(results, list):
        return 0  # items が null や文字列など、配列でなければ何も反映しない
    by_id = {}
    for r in results:
        if not isinstance(r, dict):
            continue  # 要素が dict でなければ飛ばす
        # id は str() にしてから比べる(数値や配列で返ってきても例外にしないため)
        by_id[str(r.get("id"))] = r
    applied = 0
    for item in items:
        r = by_id.get(str(item["id"]))
        if not r:
            continue  # AI が返し忘れた記事は、AI なしの初期値のまま
        item["title_ja"] = as_text(r.get("title_ja"))
        item["summary_ja"] = as_text(r.get("summary_ja"))
        item["explanation"] = as_text(r.get("explanation"))
        category = r.get("category")
        item["category"] = category if category in CATEGORIES else "その他"
        try:
            importance = int(r.get("importance", 1))
        except (TypeError, ValueError):
            importance = 1
        item["importance"] = min(3, max(1, importance))  # 1〜3 の範囲に収める
        # community の記事は、AI が「確かな情報」と判定しても未確認のままにする
        item["unverified"] = bool(r.get("unverified")) or item["source_type"] == "community"
        applied += 1
    return applied


def apply_ai_digest(ai_result):
    """Gemini が返したまとめ・豆知識・プロンプトを、保存用の形に整える。形がおかしければ None"""
    if not isinstance(ai_result, dict):
        return None
    digest = as_text(ai_result.get("digest"))
    if not digest:
        return None
    # tips / prompts が配列でなければ(null など)、空の配列として扱う
    raw_tips = ai_result.get("tips")
    raw_prompts = ai_result.get("prompts")
    tips = [
        {"term": as_text(t.get("term")), "explanation": as_text(t.get("explanation"))}
        for t in (raw_tips if isinstance(raw_tips, list) else []) if isinstance(t, dict)
    ]
    prompts = [
        {"title": as_text(p.get("title")), "prompt": as_text(p.get("prompt")),
         "explanation": as_text(p.get("explanation"))}
        for p in (raw_prompts if isinstance(raw_prompts, list) else []) if isinstance(p, dict)
    ]
    return {"digest": digest, "tips": tips, "prompts": prompts}


def as_text(value):
    """文字列ならそのまま(前後の空白は削る)、それ以外(None・数値・配列など)は空文字にする"""
    return value.strip() if isinstance(value, str) else ""


def enrich_items(client, items, sleep=time.sleep, failed=None):
    """新着記事を AI_BATCH_SIZE 件ずつ Gemini に送り、要約などを書き込む。

    1件でも反映できたら True を返す。
    failed: call_gemini と共有する「使えなかったモデル」の集合。
    """
    if failed is None:
        failed = set()
    any_applied = False
    for start in range(0, len(items), AI_BATCH_SIZE):
        if all_models_failed(failed):
            # 全モデルが使えないとわかったら、残りのバッチは送らない(待ち時間とリクエストの無駄を防ぐ)
            log("[AI] 使えるモデルが残っていないので、残りの記事は AI なしにします")
            break
        batch = items[start:start + AI_BATCH_SIZE]
        if start > 0:
            sleep(AI_INTERVAL)  # 続けて送ると回数制限に当たりやすいので、少し間をあける
        articles = [
            {"id": it["id"], "title": it["title"], "description": it.get("_description", ""),
             "source": it["source"]}
            for it in batch
        ]
        prompt = ITEMS_PROMPT.format(
            categories="/".join(CATEGORIES),
            articles=json.dumps(articles, ensure_ascii=False, indent=1),
        )
        log(f"[AI] 記事 {start + 1}〜{start + len(batch)} 件目を要約中…")
        result = call_gemini(client, prompt, ITEMS_SCHEMA, sleep=sleep, failed=failed)
        applied = apply_ai_items(batch, result)
        log(f"[AI] {applied}/{len(batch)} 件に反映しました")
        any_applied = any_applied or applied > 0
    return any_applied


def make_digest(client, items, sleep=time.sleep, failed=None):
    """その日の記事全体から、まとめ・豆知識・おすすめプロンプトを作る。失敗したら None

    failed: call_gemini と共有する「使えなかったモデル」の集合。
    """
    if all_models_failed(failed):
        log("[AI] 使えるモデルが残っていないので、まとめは AI なしにします")
        return None
    # 既存のファイルから読んだ記事は形が崩れている可能性もあるので、dict だけを使う
    items = [it for it in items if isinstance(it, dict)]

    def importance_of(it):
        value = it.get("importance", 1)
        return value if isinstance(value, int) else 1

    # 重要度の高い順に並べ、多すぎる場合は上位だけ渡す(入力が長くなりすぎないように)
    ranked = sorted(items, key=importance_of, reverse=True)[:60]
    lines = []
    for it in ranked:
        title = as_text(it.get("title_ja")) or as_text(it.get("title"))
        summary = as_text(it.get("summary_ja")) or as_text(it.get("_description"))[:200]
        lines.append(f"- [{it.get('category', 'その他')}/重要度{importance_of(it)}] {title}: {summary}")
    log("[AI] 今日のまとめを作成中…")
    result = call_gemini(client, DIGEST_PROMPT.format(articles="\n".join(lines)), DIGEST_SCHEMA,
                         sleep=sleep, failed=failed)
    return apply_ai_digest(result)


def make_client():
    """GEMINI_API_KEY があれば Gemini のクライアントを作る。なければ None"""
    api_key = os.environ.get("GEMINI_API_KEY")  # キーの値は表示しない
    if not api_key:
        return None
    try:
        from google import genai
        return genai.Client(api_key=api_key)
    except Exception as e:
        log(f"[注意] Gemini の準備に失敗しました({type(e).__name__})。AI なしで続けます")
        return None


# ---------------------------------------------------------------------------
# 出力
# ---------------------------------------------------------------------------

def fallback_digest(count):
    """AI を使わない・失敗したときのまとめ文"""
    return f"今日集めた記事は {count} 件です。"


def strip_private(item):
    """保存しない内部用の項目(_ で始まるもの)を取り除く"""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def merge_day(existing, new_items, ai_digest, ai_items_used, date_str, now):
    """その日のデータに新しい記事を足す。

    - 同じ日に2回実行したときは、既存の items の後ろに新しい items を足す(URL で重複除外)
    - digest / tips / prompts は、新しく AI で作れたときだけ更新する
    - AI のまとめがない場合は、件数を書いた簡単なまとめにする(既存の AI のまとめは残す)
    """
    data = existing if isinstance(existing, dict) else {}
    old_items = data.get("items", []) if isinstance(data.get("items"), list) else []
    known = {it.get("url") for it in old_items}
    merged = old_items + [strip_private(it) for it in new_items if it["url"] not in known]

    old_ai_digest = bool(data.get("ai_used")) and bool(data.get("digest"))
    if ai_digest:
        digest, tips, prompts = ai_digest["digest"], ai_digest["tips"], ai_digest["prompts"]
    elif old_ai_digest:
        digest, tips, prompts = data["digest"], data.get("tips", []), data.get("prompts", [])
    else:
        digest, tips, prompts = fallback_digest(len(merged)), [], []

    return {
        "date": date_str,
        "generated_at": now.isoformat(timespec="seconds"),
        # 一度でも AI を使えていれば true(画面側で「AI 要約あり」の表示に使う想定)
        "ai_used": bool(ai_digest) or ai_items_used or bool(data.get("ai_used")),
        "digest": digest,
        "tips": tips,
        "prompts": prompts,
        "items": merged,
    }


def update_index(index_path, date_str):
    """index.json に日付を足す(新しい順・重複なし)"""
    index = load_json(index_path, {"dates": []})
    old_dates = index.get("dates") if isinstance(index, dict) else None
    old_dates = old_dates if isinstance(old_dates, list) else []
    dates = {d for d in old_dates if isinstance(d, str)}
    dates.add(date_str)
    # "YYYY-MM-DD" は文字列の並びがそのまま日付の並びになるので、文字列で並べ替えられる
    new_index = {"dates": sorted(dates, reverse=True)}
    if new_index != index:  # 中身が変わらなければ書き換えない(無駄なコミットを防ぐ)
        save_json(index_path, new_index)


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------

def run_ai(client, items, existing, sleep=time.sleep):
    """AI の処理(記事ごとの要約 → 今日のまとめ)をまとめて行う。

    戻り値: (記事に AI の結果を反映できたか, まとめの dict または None)
    途中で想定外の例外が起きても、ここで受け止めて AI なしの結果で続けられるようにする。
    ログには例外の型名だけを出す(エラー文に API キーなどが含まれる可能性をなくすため)。
    """
    ai_items_used, ai_digest = False, None
    failed = set()  # 使えなかったモデル。要約とまとめで共有して、同じモデルを何度も試さない
    try:
        ai_items_used = enrich_items(client, items, sleep=sleep, failed=failed)
        sleep(AI_INTERVAL)
        # まとめは、その日の既存の記事も含めた全体をもとに作る
        old_items = existing.get("items") if isinstance(existing, dict) else None
        old_items = old_items if isinstance(old_items, list) else []
        ai_digest = make_digest(client, old_items + items, sleep=sleep, failed=failed)
    except Exception as e:
        log(f"[AI] 予期しないエラー({type(e).__name__})。AI なしの結果で続けます")
    return ai_items_used, ai_digest


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="AI ニュースを集めて docs/data に JSON で保存します")
    p.add_argument("--no-ai", action="store_true", help="GEMINI_API_KEY があっても AI を使わない")
    p.add_argument("--out", default=DEFAULT_OUT, help="出力先のフォルダ(既定: docs/data)")
    p.add_argument("--state", default=DEFAULT_STATE, help="seen.json の場所(既定: state/seen.json)")
    return p.parse_args(argv)


def main(argv=None):
    # Windows のコンソールでも、記事タイトルの絵文字などで止まらないようにする
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    args = parse_args(argv)
    now = datetime.now(JST)
    today = now.date()
    date_str = today.isoformat()
    log(f"=== AI ニュース収集 {now.isoformat(timespec='seconds')} ===")

    # 1. 採用済みの記録を読み、古い記録を消す
    raw_seen = load_json(args.state, {})
    if not isinstance(raw_seen, dict):
        raw_seen = {}
    seen = prune_seen(raw_seen, today)

    # 2. 全情報源から新着を集める
    items, counts = collect_all(SOURCES, seen, now)
    log(f"新着: {len(items)} 件")

    # 3. AI で要約など(キーがあり、--no-ai でなく、新着があるときだけ)
    day_path = os.path.join(args.out, f"{date_str}.json")
    existing = load_json(day_path, None)
    ai_items_used, ai_digest = False, None
    client = None if args.no_ai else make_client()
    if client is None:
        log("[AI] 使いません(--no-ai が指定されたか、GEMINI_API_KEY がありません)")
    elif items:
        ai_items_used, ai_digest = run_ai(client, items, existing)
    else:
        log("[AI] 新着がないので呼び出しません")

    # 4. 保存する
    if not items and isinstance(existing, dict):
        # 新着0件で、その日のファイルがすでにあるときは書き換えない
        # (generated_at だけが変わって、意味のないコミットができるのを防ぐ)
        data = existing
        log(f"新着がないので {day_path} は更新しません")
    else:
        data = merge_day(existing, items, ai_digest, ai_items_used, date_str, now)
        save_json(day_path, data)
        log(f"保存しました: {day_path}")
    update_index(os.path.join(args.out, "index.json"), date_str)

    # 保存に成功してから「採用済み」として記録する(途中で失敗したら次回また拾えるように)
    for it in items:
        seen[it["url"]] = date_str
    if seen != raw_seen:  # 中身が変わらなければ書き換えない(無駄なコミットを防ぐ)
        save_json(args.state, seen)

    total = len(data.get("items", [])) if isinstance(data.get("items"), list) else 0
    log(f"この日の記事は合計 {total} 件")
    for name, n in counts.items():
        log(f"  {name}: {n} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
