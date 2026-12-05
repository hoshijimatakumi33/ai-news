"""AI ニュース収集スクリプト

処理の流れ:
  1. sources.py の情報源(RSS / Hugging Face Daily Papers)を1つずつ取得する
  2. すでに採用した記事(state/seen.json)や古い記事を除き、新着だけを残す
  3. GEMINI_API_KEY があれば、Gemini で日本語の要約・解説・分類と「今日のまとめ」を作る
  4. docs/data/YYYY-MM-DD.json と docs/data/index.json に保存する(表示用ページが読む)

使い方:
  python collect.py                 … 通常の実行(キーがあれば AI を使う)
  python collect.py --no-ai         … AI を使わずに集めるだけ
  python collect.py --backfill 14   … 過去14日分をさかのぼって集め、公開日ごとのファイルに振り分ける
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
from html.parser import HTMLParser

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

# AINews(X の話題まとめ)まわり
AINEWS_SECTION = "ai twitter recap"   # X の投稿をまとめたセクションの見出し(小文字で比べる)
AINEWS_TOPIC_CHARS = 800              # トピック1件ぶんの説明文(AI への入力)の最大文字数
AINEWS_ISSUE_CHARS = 1500             # セクションが見つからず号全体を1件にするときの最大文字数
X_HOSTS = {"x.com", "twitter.com"}    # X(旧 Twitter)の投稿リンクとみなすホスト名

# この source_type の記事は、AI の判定にかかわらず常に「未確認」扱いにする
# community = 掲示板など、x = X(旧 Twitter)上の投稿・話題
ALWAYS_UNVERIFIED = {"community", "x"}

# さかのぼり収集(--backfill)まわり
BACKFILL_MAX_DAYS = 30        # さかのぼれる最大日数(seen.json の保存期間 30 日に合わせる)
BACKFILL_MAX_ITEMS = 500     # 1回のさかのぼりで集める記事の合計の上限(超えたら古い日から削る)
# 1回のさかのぼりで Gemini を呼ぶ回数の上限(無料枠の1日の回数制限への配慮)。
# 目安: 500件なら 要約 25 回(20件ずつ)+ 日ごとのまとめ 最大15 回 + 再試行の余裕 ≒ 50 回。
# 無料枠の回数が足りないときは、この数を小さくする(超えた分の記事は AI なしで保存される)
BACKFILL_AI_MAX_CALLS = 50
BACKFILL_DIGEST_MIN_ITEMS = 5 # 過去の日は、記事がこの件数以上ある日だけまとめ等を作る

# AI 関連
AI_BATCH_SIZE = 20      # 1リクエストでまとめて処理する記事の数
# 要約の埋め直し(AI キー登録前や AI が失敗した日に保存された、要約のない記事を後から埋める)
FILL_DAYS = 7           # 直近この日数分のファイルを見る(今日を含む)
FILL_MAX_ITEMS = 60     # 1回の実行で埋める記事の最大数(20件ずつなので 3 回の呼び出し)
FILL_MAX_DIGESTS = 2    # 1回の実行で「まとめ」を作り直す最大の日数
FILL_DIGEST_MIN_ITEMS = 5  # まとめを作り直すのは、記事がこの件数以上ある日だけ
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


def squash(text):
    """空白(改行・タブを含む)を1つにまとめ、前後の空白を削る"""
    return re.sub(r"\s+", " ", text or "").strip()


def is_x_url(url):
    """X(旧 Twitter)の URL かどうか(www. や mobile. が付いていても判定する)"""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    for prefix in ("www.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host in X_HOSTS


def clean_x_url(url):
    """X の URL から ?utm_source=... などのクエリと #... を取り除く。

    AINews のリンクには計測用のパラメータが付いているが、投稿を開くのには不要。
    取り除いておくと、同じ投稿が別の号に出てきたときも同じ URL として重複を除ける。
    """
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


class AINewsParser(HTMLParser):
    """AINews の1号分の HTML から、「AI Twitter Recap」セクションのトピックを取り出す。

    標準ライブラリの HTMLParser は、HTML を先頭から読みながら
      「開始タグ」→ handle_starttag、「文字」→ handle_data、「終了タグ」→ handle_endtag
    を順に呼び出してくれる。ここでは、いまどの要素の中にいるかを覚えながら文字を振り分ける。

    トピックの区切り方は2通りを同時に集めておき、あとで使う方を決める:
      - marker_topics: セクション内の小見出し(h2 など)か、「全体が太字だけの段落」で区切る
                       (実際の AINews は <p><b>トピック名</b></p> の後に箇条書きが続く形)
      - li_topics    : 最上位の箇条書き(<li>)1つを1トピックにする(小見出しがない号のための予備)
    セクションは、同じかより大きい見出し(例: 次の h1「AI Reddit Recap」)が来たら終わり。
    """

    HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
    LISTS = {"ul", "ol"}
    BOLDS = {"b", "strong"}

    def __init__(self):
        super().__init__(convert_charrefs=True)  # &amp; などは文字に戻した状態で受け取る
        self.found = False          # セクションが見つかったか
        self.in_section = False     # いまセクションの中にいるか
        self.ended = False          # セクションを読み終えたか(2回目の見出しには反応しない)
        self.section_level = 0      # セクションの見出しの大きさ(h1 なら 1)
        self.heading_level = 0      # 見出しタグの中にいるあいだ、その大きさ(外なら 0)
        self.heading_text = []
        self.heading_links = []
        self.list_depth = 0         # 箇条書き(ul/ol)の入れ子の深さ
        self.in_p = False           # 箇条書きの外の段落 <p> の中にいるか
        self.p_text, self.p_bold, self.p_links = [], [], []
        self.bold_depth = 0         # <b>/<strong> の中にいるか(入れ子の数)
        self.marker_topics = []
        self.li_topics = []
        self.all_text = []          # 号全体の文字(セクションが見つからないとき用)

    @staticmethod
    def _new_topic(title="", links=None):
        return {"title": title, "body": [], "links": list(links or [])}

    def handle_starttag(self, tag, attrs):
        if tag in self.HEADINGS:
            self.heading_level = int(tag[1])
            self.heading_text, self.heading_links = [], []
            return
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._add_link(href)
            return
        if not self.in_section:
            return
        if tag in self.LISTS:
            self.list_depth += 1
        elif tag == "li" and self.list_depth == 1:
            self.li_topics.append(self._new_topic())   # 最上位の箇条書きが始まった
        elif tag == "p" and self.list_depth == 0:
            self.in_p = True
            self.p_text, self.p_bold, self.p_links = [], [], []
        elif tag in self.BOLDS:
            self.bold_depth += 1
        elif tag == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag):
        if tag in self.HEADINGS and self.heading_level:
            level = self.heading_level
            self.heading_level = 0
            self._on_heading(level, squash(" ".join(self.heading_text)), self.heading_links)
            return
        if not self.in_section:
            return
        if tag in self.LISTS:
            self.list_depth = max(0, self.list_depth - 1)
        elif tag == "p" and self.in_p:
            self._finish_paragraph()
        elif tag in self.BOLDS:
            self.bold_depth = max(0, self.bold_depth - 1)

    def handle_data(self, data):
        self.all_text.append(data)
        if self.heading_level:
            self.heading_text.append(data)
            return
        if not self.in_section:
            return
        if self.in_p:
            # 段落の中の文字は、段落が終わるまでためておく(太字だけの段落かを後で判定するため)
            self.p_text.append(data)
            if self.bold_depth:
                self.p_bold.append(data)
        elif self.marker_topics:
            self.marker_topics[-1]["body"].append(data)
        if self.list_depth >= 1 and self.li_topics:
            self.li_topics[-1]["body"].append(data)

    def _add_link(self, href):
        """リンクを、いま読んでいる場所(見出し・段落・トピック)に記録する"""
        if self.heading_level:
            self.heading_links.append(href)
            return
        if not self.in_section:
            return
        if self.in_p:
            self.p_links.append(href)
        elif self.marker_topics:
            self.marker_topics[-1]["links"].append(href)
        if self.list_depth >= 1 and self.li_topics:
            self.li_topics[-1]["links"].append(href)

    def _on_heading(self, level, text, links):
        """見出しを読み終えたときの処理"""
        if not self.in_section:
            if not self.ended and AINEWS_SECTION in text.lower():
                self.found = self.in_section = True
                self.section_level = level
            return
        if level <= self.section_level:
            # 同じかより大きい見出し = 次のセクションが始まった
            if self.in_p:
                self._finish_paragraph()
            self.in_section = False
            self.ended = True
        else:
            self.marker_topics.append(self._new_topic(text, links))  # 小見出し = 新しいトピック

    def _finish_paragraph(self):
        """箇条書きの外の段落を読み終えたとき。太字だけなら新しいトピックの見出しとして扱う"""
        self.in_p = False
        text = squash(" ".join(self.p_text))
        bold = squash(" ".join(self.p_bold))
        if text and re.sub(r"\s", "", text) == re.sub(r"\s", "", bold):
            self.marker_topics.append(self._new_topic(text, self.p_links))
        elif self.marker_topics:
            topic = self.marker_topics[-1]
            topic["body"].append(" ".join(self.p_text))
            topic["links"].extend(self.p_links)

    def topics(self):
        """取り出したトピックを返す。小見出し・太字段落で区切れたらそれを、なければ箇条書き単位を使う"""
        result = []
        for t in self.marker_topics or self.li_topics:
            body = squash(" ".join(t["body"]))
            title = squash(t["title"])
            if title or body:
                result.append({"title": title, "body": body, "links": t["links"]})
        return result


def ainews_entries(issue_title, issue_url, html_text, published):
    """AINews の1号分を、共通の形の記事(トピックごと)のリストに変換する。

    - title: トピックの見出し(なければ「号のタイトル(トピック 番号)」)
             本文の一部をタイトルにすると、本文が JSON に保存されて画面に出てしまうので使わない
    - url  : トピック内の最初の x.com / twitter.com のリンク(なければ号の URL)
    - description: トピックの本文(AI への入力用。保存はしない)
    セクションが見つからない号は、号全体を1件として扱う。
    """
    parser = AINewsParser()
    parser.feed(html_text or "")
    parser.close()
    topics = parser.topics() if parser.found else []
    if not topics:
        return [{
            "title": issue_title,
            "url": issue_url,
            "description": squash(" ".join(parser.all_text))[:AINEWS_ISSUE_CHARS],
            "desc_max": AINEWS_ISSUE_CHARS,
            "published": published,
        }]

    entries = []
    used = set()  # この号の中で使った URL(同じ URL の記事が2つできないように)
    for i, t in enumerate(topics, start=1):
        title = t["title"] or f"{issue_title}(トピック {i})"
        url = ""
        for link in t["links"]:
            if is_x_url(link) and clean_x_url(link) not in used:
                url = clean_x_url(link)
                break
        if not url:
            # X のリンクがないトピックは号の URL。2件目以降は #topic-番号 を付けて区別する
            url = issue_url if issue_url not in used else f"{issue_url}#topic-{i}"
        used.add(url)
        entries.append({
            "title": title,
            "url": url,
            "description": t["body"][:AINEWS_TOPIC_CHARS],
            "desc_max": AINEWS_TOPIC_CHARS,
            "published": published,
        })
    return entries


def parse_ainews(data):
    """Latent Space の AINews の RSS を、共通の形(トピックごとの記事)に変換する。

    各号は本文全体が RSS の content:encoded に入っているので、それを AINewsParser で読む。
    並びは「新しい号が先・号の中はトピックの順」。
    """
    feed = feedparser.parse(data)
    entries = []
    for e in feed.entries:
        url = (e.get("link") or "").strip()
        title = clean_text(e.get("title"))
        if not url or not title:
            continue
        contents = e.get("content") or []
        html_text = contents[0].get("value", "") if contents else (e.get("summary") or "")
        published = struct_to_jst(e.get("published_parsed") or e.get("updated_parsed"))
        entries.extend(ainews_entries(title, url, html_text, published))
    # 号の新しい順に並べる。sort は「安定」なので、同じ号の中のトピックの順番は崩れない
    dated = [x for x in entries if x["published"]]
    undated = [x for x in entries if not x["published"]]
    dated.sort(key=lambda x: x["published"], reverse=True)
    return dated + undated


def fetch_source(source):
    """1つの情報源を取得して、記事のリストを返す(失敗したら例外を投げる)"""
    data = fetch_bytes(source["url"])
    if source["type"] == "hf_papers":
        return parse_hf_papers(data)
    if source["type"] == "ainews":
        return parse_ainews(data)
    return parse_rss(data)


def select_new_entries(source, entries, seen, used_urls, now, recent_days=RECENT_DAYS):
    """1つの情報源の記事から、採用するものを最大 limit 件選ぶ。

    手順:
      1. 対象外の記事を除く
         - 公開日が分かっていて、recent_days 日(通常は RECENT_DAYS 日)より古い記事(OpenAI のように過去記事が全部入っているフィード対策)
         - keyword_filter が True の情報源で、AI 関連のキーワードを含まない記事
      2. 残りの「先頭(新しい順・hf_papers は upvotes 順)の limit 件」を候補にする
      3. 候補から、採用済みの記事を除く
         - seen.json にある(前回までに採用した)記事
         - 今回の実行で、別の情報源からすでに採用した記事(Qiita の複数タグなど)

    先に limit 件に絞ってから採用済みを除くのがポイント。
    逆にすると、同じ日に2回実行したとき「採用済みの次の記事」を limit 件ずつ拾ってしまい、
    実行するたびに古い記事が少しずつ増えてしまう。
    """
    oldest = now - timedelta(days=recent_days)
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
        # community(掲示板など)と x(X 上の投稿)は噂や個人の意見が多いので、最初から「未確認」扱い
        "unverified": source["source_type"] in ALWAYS_UNVERIFIED,
        "importance": 1,
        # AI に渡すための説明文。保存するときには取り除く
        # (AINews のトピックのように、情報源側で長さを決めている記事は desc_max を使う)
        "_description": entry["description"][:entry.get("desc_max", DESC_MAX_CHARS)],
    }


def select_backfill_entries(source, entries, seen, used_urls, now, days):
    """さかのぼり収集用: 1つの情報源の記事から、公開日(JST)の日ごとに最大 limit 件ずつ選ぶ。

    通常の select_new_entries は「新しい順の上位 limit 件」なので、さかのぼっても直近の数日に
    記事が集中してしまう。ここでは日ごとに枠を設けて、days 日分に広がるようにする。

    手順:
      1. 記事を前から(新しい順・hf_papers は upvotes 順)見ていく
      2. 公開日が窓(今日を含めて days 日)の外の記事は除く。公開日がない記事は今日の分にする
      3. その日の枠(limit 件。source に backfill_daily_limit があればそれ)が埋まっていたら飛ばす
      4. 枠に入った記事から、採用済み(seen・今回ほかの情報源で採用)のものを除く
    select_new_entries と同じく、枠を数えてから採用済みを除く(2回実行しても古い記事が増えないように)。
    """
    today = now.date()
    first_day = today - timedelta(days=days - 1)  # 窓の最初の日(days=14 なら今日を含めて14日分)
    daily_limit = source.get("backfill_daily_limit", source.get("limit", 5))
    per_day = {}  # 日付 → その日に枠を使った件数
    selected = []
    for e in entries:
        if e["published"]:
            day = min(e["published"].date(), today)  # 未来の日付は今日として扱う
            if day < first_day:
                continue
        else:
            day = today
        if source.get("keyword_filter") and not AI_KEYWORDS.search(e["title"]):
            continue
        if per_day.get(day, 0) >= daily_limit:
            continue  # この日の枠は埋まっている
        per_day[day] = per_day.get(day, 0) + 1
        url = e["url"]
        if url in seen or url in used_urls:
            continue
        used_urls.add(url)
        selected.append(make_item(source, e))
    return selected


def collect_all(sources, seen, now, recent_days=RECENT_DAYS, backfill=False):
    """全情報源を取得する。1つが失敗しても止めずに次へ進む

    recent_days: 公開日がこの日数より古い記事は採用しない
    backfill   : True なら、さかのぼり用の選び方(日ごとに limit 件)で、recent_days 日分を集める
    """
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
        if backfill:
            picked = select_backfill_entries(source, entries, seen, used_urls, now, recent_days)
        else:
            picked = select_new_entries(source, entries, seen, used_urls, now, recent_days)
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
下の JSON は集めた記事の一覧です(id・タイトル・説明文・情報源・情報源の種類)。
すべての記事について、次の項目を作ってください。id は入力の値をそのまま使ってください。
- title_ja: 日本語のタイトル(元が日本語ならそのままでよい)
- summary_ja: 日本語の要約を2〜3文で
- explanation: 初心者向けのひとこと解説。専門用語はかみ砕いて、「何がうれしいのか」がわかるように1〜2文で
- category: {categories} のどれか1つ
- importance: 1〜3(3 = 多くの人に影響する大きなニュース、1 = 細かい話題)
- unverified: 噂・リーク・未確認の情報なら true、公式発表や確かな事実なら false
説明文が短い・空の記事は、タイトルから分かる範囲で書き、推測で事実を足さないでください。
source_type が "x" の記事は、X(旧 Twitter)上の投稿をまとめた話題です。
個人の意見や未確認の情報を含むので unverified は true にし、要約では「X で話題」であることが分かるように書いてください。

記事一覧:
{articles}
"""

DIGEST_PROMPT = """あなたは AI ニュースを日本語で紹介する編集者です。
読者は「AI を学び始めて2週間」の初心者です。
下は{day}の AI ニュースの一覧です。これをもとに、次の3つを作ってください。
- digest: {day}のまとめ。改行で区切って5行程度。特に大事な話題から順に、やさしい言葉で
- tips: {day}の記事に関係する AI の豆知識・用語解説を3つ(term = 用語、explanation = 初心者向けの説明)
- prompts: すぐ使えるおすすめプロンプトを3つ(title = 用途、prompt = そのまま貼れるプロンプト本文、explanation = なぜうまくいくのか)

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


class AiBudget:
    """Gemini を呼んでよい回数の上限を数える係。

    さかのぼり収集では記事が多く、無料枠の1日の回数制限を使い切ってしまうおそれがあるので、
    1回の実行で実際に API へ送るリクエスト(再試行も1回と数える)の数に上限を設ける。
    """

    def __init__(self, max_calls):
        self.max_calls = max_calls
        self.used = 0
        self.warned = False  # 「上限に達した」のログを1回だけ出すための目印

    def exhausted(self):
        return self.used >= self.max_calls

    def take(self):
        """1回ぶん使う。上限に達していたら False を返す(呼び出してはいけない)"""
        if self.exhausted():
            if not self.warned:
                log(f"[AI] 呼び出し回数の上限({self.max_calls} 回)に達しました。残りは AI なしで保存します")
                self.warned = True
            return False
        self.used += 1
        return True


def budget_exhausted(budget):
    """回数の上限が設定されていて、使い切っているかどうか"""
    return budget is not None and budget.exhausted()


def all_models_failed(failed, models=MODELS):
    """すべてのモデルが「使えない」と記録されたかどうか"""
    return failed is not None and all(m in failed for m in models)


def call_gemini(client, prompt, schema, models=MODELS, sleep=time.sleep, failed=None, budget=None):
    """Gemini に1回質問して、返ってきた JSON を dict で返す。

    - 429 などの一時的なエラーは、AI_RETRY_WAIT 秒待って同じモデルで再試行する
    - 1日の上限のエラーは、待っても回復しないので待たずに次のモデルへ
    - 再試行してもだめ、またはモデルが使えないエラーなら、次のモデルに切り替える
    - 全部のモデルがだめなら None を返す(例外は投げない。スクリプトを止めないため)

    failed: 使えなかったモデル名を入れておく集合(set)。複数回の呼び出しで同じ集合を渡すと、
            一度失敗したモデルを2回目以降は飛ばすので、無駄な待ち時間とリクエストを減らせる。
    budget: AiBudget(省略可)。リクエストを送る前に1回ぶん使い、上限に達していたら None を返す。
    """
    if failed is None:
        failed = set()
    config = make_config(schema)
    for model in models:
        if model in failed:
            continue  # 前の呼び出しで使えなかったモデルは試さない
        for attempt in range(AI_RETRIES + 1):
            if budget is not None and not budget.take():
                return None  # 回数の上限に達したので、これ以上は送らない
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
        # community・x の記事は、AI が「確かな情報」と判定しても未確認のままにする
        item["unverified"] = bool(r.get("unverified")) or item["source_type"] in ALWAYS_UNVERIFIED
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


def enrich_items(client, items, sleep=time.sleep, failed=None, budget=None):
    """新着記事を AI_BATCH_SIZE 件ずつ Gemini に送り、要約などを書き込む。

    1件でも反映できたら True を返す。
    failed: call_gemini と共有する「使えなかったモデル」の集合。
    budget: AiBudget(省略可)。上限に達したら、残りのバッチは送らない。
    """
    if failed is None:
        failed = set()
    any_applied = False
    for start in range(0, len(items), AI_BATCH_SIZE):
        if all_models_failed(failed):
            # 全モデルが使えないとわかったら、残りのバッチは送らない(待ち時間とリクエストの無駄を防ぐ)
            log("[AI] 使えるモデルが残っていないので、残りの記事は AI なしにします")
            break
        if budget_exhausted(budget):
            log(f"[AI] 回数の上限に達したので、{start + 1} 件目以降は AI なしにします")
            break
        batch = items[start:start + AI_BATCH_SIZE]
        if start > 0:
            sleep(AI_INTERVAL)  # 続けて送ると回数制限に当たりやすいので、少し間をあける
        articles = [
            {"id": it["id"], "title": it["title"], "description": it.get("_description", ""),
             "source": it["source"], "source_type": it["source_type"]}
            for it in batch
        ]
        prompt = ITEMS_PROMPT.format(
            categories="/".join(CATEGORIES),
            articles=json.dumps(articles, ensure_ascii=False, indent=1),
        )
        log(f"[AI] 記事 {start + 1}〜{start + len(batch)} 件目を要約中…")
        result = call_gemini(client, prompt, ITEMS_SCHEMA, sleep=sleep, failed=failed, budget=budget)
        applied = apply_ai_items(batch, result)
        log(f"[AI] {applied}/{len(batch)} 件に反映しました")
        any_applied = any_applied or applied > 0
    return any_applied


def make_digest(client, items, sleep=time.sleep, failed=None, budget=None, label="今日"):
    """その日の記事全体から、まとめ・豆知識・おすすめプロンプトを作る。失敗したら None

    failed: call_gemini と共有する「使えなかったモデル」の集合。
    budget: AiBudget(省略可)。上限に達していたら呼ばずに None を返す。
    label : プロンプトとログに入れる日付の言い方。今日は「今日」、さかのぼりの過去の日は
            「この日(2026-12-01)」のようにして、過去の日のまとめでも文章が自然になるようにする
    """
    if all_models_failed(failed):
        log("[AI] 使えるモデルが残っていないので、まとめは AI なしにします")
        return None
    if budget_exhausted(budget):
        log(f"[AI] 回数の上限に達したので、{label}のまとめは AI なしにします")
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
    log(f"[AI] {label}のまとめを作成中…")
    result = call_gemini(client, DIGEST_PROMPT.format(day=label, articles="\n".join(lines)), DIGEST_SCHEMA,
                         sleep=sleep, failed=failed, budget=budget)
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

def fallback_digest(count, is_today=True):
    """AI を使わない・失敗したときのまとめ文(さかのぼりで作った過去の日は言い方を変える)"""
    if is_today:
        return f"今日集めた記事は {count} 件です。"
    return f"この日の記事は {count} 件です。"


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
        digest, tips, prompts = fallback_digest(len(merged), date_str == now.date().isoformat()), [], []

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

def run_ai(client, items, existing, sleep=time.sleep, failed=None):
    """AI の処理(記事ごとの要約 → 今日のまとめ)をまとめて行う。

    戻り値: (記事に AI の結果を反映できたか, まとめの dict または None)
    途中で想定外の例外が起きても、ここで受け止めて AI なしの結果で続けられるようにする。
    ログには例外の型名だけを出す(エラー文に API キーなどが含まれる可能性をなくすため)。
    """
    ai_items_used, ai_digest = False, None
    # 使えなかったモデル。要約とまとめ(と後の埋め直し)で共有して、同じモデルを何度も試さない
    if failed is None:
        failed = set()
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


# ---------------------------------------------------------------------------
# さかのぼり収集(--backfill)
# ---------------------------------------------------------------------------

def add_google_news_when(url, days):
    """Google ニュースの検索 RSS の q に " when:14d" のような期間指定を足す。

    通常の検索 RSS は新しい記事が中心なので、過去 days 日分が取れるように期間を指定する。
    (空白は、取得するときに encode_url で %20 に変換される)
    """
    return re.sub(r"([?&]q=)([^&#]*)", lambda m: f"{m.group(1)}{m.group(2)} when:{days}d", url, count=1)


def backfill_sources(sources, days):
    """さかのぼり用に、情報源の一覧をコピーして Google ニュースの URL に期間を足す(元の SOURCES は変えない)

    件数の枠は select_backfill_entries が「日ごとに limit 件」で決めるので、limit は変えない。
    """
    result = []
    for source in sources:
        s = dict(source)
        if "news.google.com/rss/search" in s["url"]:
            s["url"] = add_google_news_when(s["url"], days)
        result.append(s)
    return result


def item_date(item, today):
    """記事を入れる日付を決める(公開日を JST にした日付。公開日がない・未来の日付なら今日)"""
    dt = iso_to_jst(item.get("published"))
    if dt is None:
        return today
    return min(dt.date(), today)


def group_by_date(items, today):
    """記事を「入れる日付("YYYY-MM-DD")→ 記事のリスト」の dict に振り分ける"""
    groups = {}
    for it in items:
        groups.setdefault(item_date(it, today).isoformat(), []).append(it)
    return groups


def cap_items(items, today, max_items=BACKFILL_MAX_ITEMS):
    """記事が max_items 件を超えたら、古い日の記事から削って max_items 件にする。

    戻り値: (残した記事のリスト, 削った件数)。同じ日の中では、元の順番(情報源の順)を保つ。
    """
    if len(items) <= max_items:
        return items, 0
    # 日付の新しい順に並べ替える(sort は安定なので、同じ日の中の順番は変わらない)
    ordered = sorted(items, key=lambda it: item_date(it, today), reverse=True)
    return ordered[:max_items], len(items) - max_items


def existing_items(existing):
    """その日の既存ファイルの items を、形が崩れていても安全にリストで返す"""
    old = existing.get("items") if isinstance(existing, dict) else None
    return old if isinstance(old, list) else []


def run_ai_backfill(client, groups, existing_by_date, today_str, sleep=time.sleep,
                    max_calls=BACKFILL_AI_MAX_CALLS):
    """さかのぼり収集の AI 処理。

    1. 全部の記事を(新しい日から順に)AI_BATCH_SIZE 件ずつ要約する
    2. まとめ・豆知識・プロンプトは、記事が BACKFILL_DIGEST_MIN_ITEMS 件以上ある日だけ作る
       (今日のファイルは通常の実行と同じく、件数にかかわらず作る)
    Gemini を呼ぶ回数は max_calls 回まで。超えたら残りは AI なしにする。

    戻り値: (日付 → 記事に AI の結果を反映できたか, 日付 → まとめの dict)
    """
    budget = AiBudget(max_calls)
    failed = set()
    dates = sorted(groups, reverse=True)  # 新しい日(画面で最初に見る日)から先に AI を使う
    used_by_date = {d: False for d in dates}
    digests = {}
    log(f"[AI] さかのぼり収集: Gemini の呼び出しは最大 {max_calls} 回までにします")
    try:
        all_items = [it for d in dates for it in groups[d]]
        enrich_items(client, all_items, sleep=sleep, failed=failed, budget=budget)
        for d in dates:
            used_by_date[d] = any(it.get("title_ja") or it.get("summary_ja") for it in groups[d])
        for d in dates:
            day_items = existing_items(existing_by_date.get(d)) + groups[d]
            if d != today_str and len(day_items) < BACKFILL_DIGEST_MIN_ITEMS:
                log(f"[AI] {d} は記事が {len(day_items)} 件なので、まとめは作りません")
                continue
            if budget.exhausted() or all_models_failed(failed):
                log("[AI] これ以上 AI を使えないので、残りの日のまとめは AI なしにします")
                break
            sleep(AI_INTERVAL)
            digests[d] = make_digest(client, day_items, sleep=sleep, failed=failed,
                                     budget=budget, label="今日" if d == today_str else f"この日({d})")
    except Exception as e:
        log(f"[AI] 予期しないエラー({type(e).__name__})。AI なしの結果で続けます")
    log(f"[AI] Gemini を呼んだ回数: {budget.used} 回(上限 {max_calls} 回)")
    return used_by_date, digests


def run_backfill(args, now, raw_seen, seen, sleep=time.sleep):
    """過去 args.backfill 日分の記事を集め、公開日ごとの JSON ファイルに振り分けて保存する"""
    days = args.backfill
    today = now.date()
    today_str = today.isoformat()
    log(f"さかのぼり収集: 過去 {days} 日分(情報源ごと・公開日ごとに limit 件まで。合計の上限 {BACKFILL_MAX_ITEMS} 件)")

    # 1. 全情報源から集める(公開日が days 日以内のもの。日ごとに limit 件まで)
    items, counts = collect_all(backfill_sources(SOURCES, days), seen, now, recent_days=days, backfill=True)
    log(f"新着: {len(items)} 件")
    items, dropped = cap_items(items, today)
    if dropped:
        log(f"合計の上限 {BACKFILL_MAX_ITEMS} 件を超えたので、古い日の記事を {dropped} 件削りました(削った記事は採用済みにしません)")

    # 2. 公開日(JST)ごとに振り分ける
    groups = group_by_date(items, today)
    for d in sorted(groups, reverse=True):
        log(f"  {d}: {len(groups[d])} 件")
    paths = {d: os.path.join(args.out, f"{d}.json") for d in groups}
    existing_by_date = {d: load_json(paths[d], None) for d in groups}

    # 3. AI で要約など
    used_by_date, digests = {}, {}
    client = None if args.no_ai else make_client()
    if client is None:
        log("[AI] 使いません(--no-ai が指定されたか、GEMINI_API_KEY がありません)")
    elif items:
        used_by_date, digests = run_ai_backfill(client, groups, existing_by_date, today_str, sleep=sleep)
    else:
        log("[AI] 新着がないので呼び出しません")

    # 4. 日付ごとに保存する(記事が増えた日のファイルだけ書き換える。既存の記事とは URL で重複を除く)
    index_path = os.path.join(args.out, "index.json")
    for d in sorted(groups):
        data = merge_day(existing_by_date[d], groups[d], digests.get(d), used_by_date.get(d, False), d, now)
        save_json(paths[d], data)
        update_index(index_path, d)
        log(f"保存しました: {paths[d]}(合計 {len(data['items'])} 件)")

    # 5. 採用した URL を記録する(通常の実行と同じく、記録する日付は実行した日)
    for it in items:
        seen[it["url"]] = today_str
    if seen != raw_seen:
        save_json(args.state, seen)

    for name, n in counts.items():
        log(f"  {name}: {n} 件")
    return 0


# ---------------------------------------------------------------------------
# 要約の埋め直し(通常の実行のついでに、要約のない過去の記事を少しずつ埋める)
# ---------------------------------------------------------------------------

# AI なしのときのまとめ文(fallback_digest が作る文)にあてはまる形
FALLBACK_DIGEST_RE = re.compile(r"^(今日集めた記事は|この日の記事は) \d+ 件です。$")


def is_fallback_digest(digest):
    """まとめが AI なしの文(または空)のままかどうか"""
    text = as_text(digest)
    return not text or bool(FALLBACK_DIGEST_RE.match(text))


def can_fill(item):
    """埋め直しの対象にできる記事か(要約が空で、AI に送るのに必要な項目がそろっている)"""
    return (isinstance(item, dict) and not as_text(item.get("summary_ja"))
            and isinstance(item.get("id"), str) and as_text(item.get("title"))
            and isinstance(item.get("source"), str) and isinstance(item.get("source_type"), str))


def fill_missing_summaries(client, out_dir, today, sleep=time.sleep, failed=None,
                           days=FILL_DAYS, max_items=FILL_MAX_ITEMS, max_digests=FILL_MAX_DIGESTS):
    """直近 days 日分のファイルから summary_ja が空の記事を集めて AI で要約し、ファイルに書き戻す。

    1. 新しい日から順に、要約のない記事を最大 max_items 件集める
    2. enrich_items(通常の要約と同じ関数)で 20 件ずつ要約する
    3. 要約が付いた日は ai_used を true にする
    4. まとめが AI なしの文のままで、記事が FILL_DIGEST_MIN_ITEMS 件以上あり、要約付きの記事がある日は、
       まとめ(digest/tips/prompts)を作り直す(最大 max_digests 日分。新しい日から)
    5. 中身が変わったファイルだけ保存する

    failed: 使えなかったモデルの集合(通常の要約と共有する)。全モデルが使えなければすぐやめる。
    戻り値: 要約を付けた記事の数
    """
    if failed is None:
        failed = set()
    if all_models_failed(failed):
        log("[AI] 埋め直し: 使えるモデルが残っていないので行いません")
        return 0

    # 1. 対象のファイルを読み、要約のない記事を集める
    files = {}    # 日付 → (パス, データ)
    targets = []  # (日付, 記事) のリスト。記事はファイルのデータの中の dict そのもの(書き換えるとデータも変わる)
    for n in range(days):
        d = (today - timedelta(days=n)).isoformat()
        path = os.path.join(out_dir, f"{d}.json")
        data = load_json(path, None)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            continue
        files[d] = (path, data)
        for it in data["items"]:
            if len(targets) >= max_items:
                break
            if can_fill(it):
                targets.append((d, it))

    changed = set()  # 書き換える日付
    filled = 0
    if targets:
        log(f"[AI] 埋め直し: 要約のない記事 {len(targets)} 件を要約します(上限 {max_items} 件)")
        items = [it for _, it in targets]
        enrich_items(client, items, sleep=sleep, failed=failed)
        for d, it in targets:
            if as_text(it.get("summary_ja")):
                filled += 1
                changed.add(d)
                files[d][1]["ai_used"] = True  # 要約が付いた記事がある日は「AI 要約あり」にする
        log(f"[AI] 埋め直し: {filled} 件に要約を付けました")
    else:
        log("[AI] 埋め直し: 要約のない記事はありません")

    # 4. AI なしのままのまとめを作り直す(新しい日から最大 max_digests 日分)
    remade = 0
    for d in sorted(files, reverse=True):
        if remade >= max_digests or all_models_failed(failed):
            break
        path, data = files[d]
        day_items = [it for it in data["items"] if isinstance(it, dict)]
        if (not is_fallback_digest(data.get("digest")) or len(day_items) < FILL_DIGEST_MIN_ITEMS
                or not any(as_text(it.get("summary_ja")) for it in day_items)):
            continue
        sleep(AI_INTERVAL)
        label = "今日" if d == today.isoformat() else f"この日({d})"
        remade += 1  # 失敗しても1回と数える(同じ日で何度も呼ばないように)
        result = make_digest(client, day_items, sleep=sleep, failed=failed, label=label)
        if result:
            data["digest"], data["tips"], data["prompts"] = result["digest"], result["tips"], result["prompts"]
            data["ai_used"] = True
            changed.add(d)
            log(f"[AI] 埋め直し: {d} のまとめを作り直しました")

    # 5. 変わったファイルだけ保存する
    for d in sorted(changed):
        path, data = files[d]
        save_json(path, data)
        log(f"[AI] 埋め直し: 保存しました: {path}")
    return filled


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="AI ニュースを集めて docs/data に JSON で保存します")
    p.add_argument("--no-ai", action="store_true", help="GEMINI_API_KEY があっても AI を使わない")
    p.add_argument("--out", default=DEFAULT_OUT, help="出力先のフォルダ(既定: docs/data)")
    p.add_argument("--state", default=DEFAULT_STATE, help="seen.json の場所(既定: state/seen.json)")
    p.add_argument("--backfill", type=int, default=None, metavar="日数",
                   help=f"過去この日数分をさかのぼって集める(1〜{BACKFILL_MAX_DAYS})")
    args = p.parse_args(argv)
    # 指定されたときだけ範囲を確かめる(0 や負の数もエラーにする。省略時は None = 通常の実行)
    if args.backfill is not None and not 1 <= args.backfill <= BACKFILL_MAX_DAYS:
        p.error(f"--backfill は 1〜{BACKFILL_MAX_DAYS} の日数で指定してください")
    return args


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

    # さかのぼり収集のときは、別の流れ(公開日ごとのファイルに振り分ける)で処理する
    if args.backfill is not None:
        return run_backfill(args, now, raw_seen, seen)

    # 2. 全情報源から新着を集める
    items, counts = collect_all(SOURCES, seen, now)
    log(f"新着: {len(items)} 件")

    # 3. AI で要約など(キーがあり、--no-ai でなく、新着があるときだけ)
    day_path = os.path.join(args.out, f"{date_str}.json")
    existing = load_json(day_path, None)
    ai_items_used, ai_digest = False, None
    failed = set()  # 使えなかったモデル。今日の要約と、最後の埋め直しで共有する
    client = None if args.no_ai else make_client()
    if client is None:
        log("[AI] 使いません(--no-ai が指定されたか、GEMINI_API_KEY がありません)")
    elif items:
        ai_items_used, ai_digest = run_ai(client, items, existing, failed=failed)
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

    # 5. 要約のない過去の記事を少しずつ埋める(AI が使えるときだけ。失敗しても収集の結果には影響させない)
    if client is not None:
        try:
            if items:
                time.sleep(AI_INTERVAL)  # 直前に今日の要約で AI を呼んだので、少し間をあける
            fill_missing_summaries(client, args.out, today, failed=failed)
        except Exception as e:
            log(f"[AI] 埋め直しで予期しないエラー({type(e).__name__})。今回は埋め直しをやめます")
    return 0


if __name__ == "__main__":
    sys.exit(main())
