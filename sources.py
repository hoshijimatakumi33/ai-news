# AI ニュース収集の情報源一覧
#
# 各要素(dict)の意味:
#   name        : 画面やログに出す表示名
#   url         : 取得先の URL
#   type        : "rss" = feedparser で読める RSS/Atom
#                 "hf_papers" = Hugging Face daily papers の JSON API
#                 "ainews" = Latent Space の AINews(RSS)。各号の「AI Twitter Recap」セクションを
#                            トピックごとに分けて、1トピック = 1記事として扱う
#   source_type : "official"  = 企業・研究所の公式ブログ
#                 "news_ja"   = 日本語のニュース・技術記事
#                 "community" = 掲示板・ソーシャルニュース(未確認情報を含む)
#                 "paper"     = 論文
#                 "x"         = X(旧 Twitter)上の話題(個人の投稿が元なので、常に未確認扱い)
#   limit       : 1回の収集で採用する最大件数
#   keyword_filter : (省略可)True にすると、タイトルに AI 関連のキーワードを含む記事だけを採用する
#   backfill_daily_limit : (省略可)さかのぼり収集(--backfill)のとき、公開日1日あたりに採用する最大件数。
#                          省略すると limit と同じ
#
# 2026-12-05 に手元で取得し、1件以上エントリーが返ったものだけを載せている。
# limit の合計は 95 件だが、公式ブログは1日に数件しか更新されないため、
# 新しい記事だけを採用すれば実際の件数は1日 60〜80 件ほどに収まる見込み。
#
# 注意:
# - DeepMind のフィードは、要求していなくても gzip 圧縮で返ってくる。
#   urllib で自分で取得する場合は gzip を展開してから feedparser に渡すこと
#   (feedparser.parse(url) に URL を直接渡す場合は自動で展開される)。
# - Reddit(r/LocalLLaMA など)は手元でも 404 / 429 で取得できなかったため載せていない。
# - hnrss.org(Hacker News のキーワード検索 RSS)は確認時に 502 / タイムアウトだったため、
#   代わりに Hacker News 公式のトップページ RSS を使っている。
# - X(旧 Twitter)は、API が有料で規約上もスクレイピング(自動での読み取り)が禁止されているため直接は取らない。
#   代わりに、X の AI 関連の投稿を毎日(平日)まとめている Latent Space の「AINews」の RSS を使う。

SOURCES = [
    # ---------- 公式ブログ(official) ----------
    # OpenAI の公式ニュース(過去記事も全部入っているので、新しい順に limit 件だけ使う)
    {"name": "OpenAI 公式", "url": "https://openai.com/news/rss.xml", "type": "rss", "source_type": "official", "limit": 5},
    # Google 公式ブログの AI カテゴリ(Gemini などの発表)
    {"name": "Google AI ブログ", "url": "https://blog.google/technology/ai/rss/", "type": "rss", "source_type": "official", "limit": 5},
    # Google DeepMind の研究ブログ(gzip 圧縮で返るので注意)
    {"name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml", "type": "rss", "source_type": "official", "limit": 5},
    # Anthropic のニュース(公式 RSS がないため、第三者が公式ページから1時間ごとに自動生成しているフィード)
    {"name": "Anthropic ニュース(非公式フィード)", "url": "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_news.xml", "type": "rss", "source_type": "official", "limit": 5},
    # Anthropic の技術ブログ Engineering(同じく第三者が自動生成しているフィード)
    {"name": "Anthropic Engineering(非公式フィード)", "url": "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_engineering.xml", "type": "rss", "source_type": "official", "limit": 2},
    # Mistral AI のニュース(公式 RSS がないため、第三者が自動生成しているフィード)
    {"name": "Mistral AI(非公式フィード)", "url": "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_mistral.xml", "type": "rss", "source_type": "official", "limit": 3},
    # Hugging Face の公式ブログ(新しいモデルやライブラリの紹介)
    {"name": "Hugging Face ブログ", "url": "https://huggingface.co/blog/feed.xml", "type": "rss", "source_type": "official", "limit": 3},
    # Microsoft Research のブログ(AI 以外の研究も少し含む)
    {"name": "Microsoft Research", "url": "https://www.microsoft.com/en-us/research/feed/", "type": "rss", "source_type": "official", "limit": 2},

    # ---------- 日本語ニュース・技術記事(news_ja) ----------
    # ITmedia AI+(日本語の AI ニュースサイト)
    {"name": "ITmedia AI+", "url": "https://rss.itmedia.co.jp/rss/2.0/aiplus.xml", "type": "rss", "source_type": "news_ja", "limit": 8},
    # Google ニュースで「生成AI」を検索した結果(新聞・Web メディアの記事をまとめて取れる)
    {"name": "Google ニュース「生成AI」", "url": "https://news.google.com/rss/search?q=生成AI&hl=ja&gl=JP&ceid=JP:ja", "type": "rss", "source_type": "news_ja", "limit": 5},
    # Zenn の「AI」トピック(エンジニアの技術記事)
    {"name": "Zenn: AI", "url": "https://zenn.dev/topics/ai/feed", "type": "rss", "source_type": "news_ja", "limit": 4},
    # Zenn の「LLM」トピック
    {"name": "Zenn: LLM", "url": "https://zenn.dev/topics/llm/feed", "type": "rss", "source_type": "news_ja", "limit": 4},
    # Zenn の「Claude」トピック
    {"name": "Zenn: Claude", "url": "https://zenn.dev/topics/claude/feed", "type": "rss", "source_type": "news_ja", "limit": 3},
    # Zenn の「ChatGPT」トピック
    {"name": "Zenn: ChatGPT", "url": "https://zenn.dev/topics/chatgpt/feed", "type": "rss", "source_type": "news_ja", "limit": 3},
    # Qiita の「AI」タグ(フィードには最新の数件しか入っていない)
    {"name": "Qiita: AI", "url": "https://qiita.com/tags/ai/feed", "type": "rss", "source_type": "news_ja", "limit": 3},
    # Qiita の「生成AI」タグ
    {"name": "Qiita: 生成AI", "url": "https://qiita.com/tags/生成ai/feed", "type": "rss", "source_type": "news_ja", "limit": 3},
    # Qiita の「プロンプトエンジニアリング」タグ(生成AI タグと同じ記事が重なることがある)
    {"name": "Qiita: プロンプトエンジニアリング", "url": "https://qiita.com/tags/プロンプトエンジニアリング/feed", "type": "rss", "source_type": "news_ja", "limit": 2},

    # ---------- コミュニティ(community) ----------
    # Hacker News のトップページ(AI 以外の話題も混ざるので、使う側で AI 関連だけに絞るとよい)
    # keyword_filter: True … collect.py がタイトルに AI 関連のキーワードを含む記事だけを採用する
    {"name": "Hacker News トップ", "url": "https://news.ycombinator.com/rss", "type": "rss", "source_type": "community", "limit": 4, "keyword_filter": True},
    # Lobsters(技術系ソーシャルニュース)の「ai」タグ
    {"name": "Lobsters: AI", "url": "https://lobste.rs/t/ai.rss", "type": "rss", "source_type": "community", "limit": 4},

    # ---------- X の話題(x) ----------
    # Latent Space の AINews。X の AI 関係のアカウントの投稿をトピックごとにまとめた英語のニュースレター(平日のみ)
    # 本文は AI への入力にだけ使い、画面・JSON には出さない(表示は Gemini の日本語要約とリンクだけ)
    # 1号(= 1日)のトピックは多くて15件ほどあるので、さかのぼるときは1日15件まで取って号の全トピックを入れる
    {"name": "AINews(X の話題まとめ)", "url": "https://latent.space/feeds/news.xml", "type": "ainews", "source_type": "x", "limit": 10, "backfill_daily_limit": 15},

    # ---------- 論文(paper) ----------
    # Hugging Face の Daily Papers(人が選んで投稿した注目論文。JSON API)
    {"name": "Hugging Face Daily Papers", "url": "https://huggingface.co/api/daily_papers", "type": "hf_papers", "source_type": "paper", "limit": 8},
    # arXiv の cs.CL(自然言語処理)分野の新着論文(1日に100件以上あるので少なめに採用)
    {"name": "arXiv cs.CL", "url": "https://rss.arxiv.org/rss/cs.CL", "type": "rss", "source_type": "paper", "limit": 4},
]
