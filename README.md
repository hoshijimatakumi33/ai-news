# AI ニュース(ai-news)

毎朝、AI に関するニュース・ブログ・論文を自動で集めて、日本語の要約や初心者向けの解説をつけて Web ページで見られるようにするアプリです。

- 集める先: OpenAI・Google・Anthropic などの公式ブログ、日本語のニュースや技術記事(ITmedia・Zenn・Qiita など)、Hacker News などのコミュニティ、X(旧 Twitter)で話題の投稿(AINews 経由)、論文(Hugging Face Daily Papers・arXiv)
- Gemini(Google の AI)で、記事ごとに「日本語タイトル・要約・ひとこと解説・カテゴリ・重要度・未確認かどうか」をつけます
- その日の記事全体から「今日のまとめ」「AI の豆知識」「すぐ使えるおすすめプロンプト」も作ります
- GitHub Actions(GitHub 上でプログラムを自動実行するしくみ)で毎朝 6:00(日本時間)に動き、GitHub Pages(GitHub の無料 Web 公開機能)で見られます

## 仕組み(処理の流れ)

```
[毎朝 6:00] GitHub Actions が collect.py を実行
   │
   ├─ 1. sources.py の情報源を1つずつ取得(1つ失敗しても次へ進む)
   │
   ├─ 2. 新着だけを残す
   │     ・state/seen.json に記録された「採用済み URL」は除く(30日たった記録は消す)
   │     ・公開日が分かる記事は、直近3日以内のものだけ
   │     ・情報源ごとに limit 件まで。同じ URL の記事は1つにまとめる
   │     ・Hacker News は AI 関連のキーワードを含む記事だけ
   │     ・AINews は「AI Twitter Recap」のトピック1つを1件として扱う
   │
   ├─ 3. Gemini で要約・解説(GEMINI_API_KEY があるときだけ)
   │     ・20件ずつまとめて1回のリクエストで処理(回数制限に配慮して間をあける)
   │     ・失敗したら少し待って再試行 → だめなら別のモデルに切り替え
   │     ・全部だめでも止まらず、AI なしの結果で保存する
   │
   ├─ 4. docs/data/YYYY-MM-DD.json と docs/data/index.json に保存
   │
   ├─ 4'. 要約の埋め直し(AI が使えるときだけ)
   │     ・直近7日分のファイルから、要約のない記事を新しい日から最大60件まで要約して書き戻す
   │     ・まとめが AI なしの文のままの日(記事5件以上)は、まとめも作り直す(1回に2日分まで)
   │     ・件数は collect.py の FILL_DAYS / FILL_MAX_ITEMS / FILL_MAX_DIGESTS で変えられる
   │
   └─ 5. 変化があれば、github-actions[bot] としてコミット・プッシュ
            ↓
      GitHub Pages が docs/ を公開 → docs/index.html が JSON を読んで表示
```

## ファイル構成

| パス | 役割 |
|------|------|
| `collect.py` | 収集スクリプト本体(取得 → 新着判定 → AI 要約 → 保存) |
| `sources.py` | 情報源の一覧(URL・種類・採用する件数など) |
| `test_collect.py` | `collect.py` のテスト(ネットにも Gemini にもつながずに動く) |
| `requirements.txt` | 必要な Python ライブラリ(feedparser、google-genai) |
| `.github/workflows/daily.yml` | GitHub Actions の設定(毎朝の自動実行) |
| `docs/index.html` ほか | 表示用の Web ページ(GitHub Pages で公開する) |
| `docs/data/index.json` | データがある日付の一覧(新しい順) |
| `docs/data/YYYY-MM-DD.json` | その日のニュース(まとめ・豆知識・プロンプト・記事一覧) |
| `state/seen.json` | 採用済みの記事 URL と採用した日付(同じ記事を2回出さないための記録) |

## 手元での動かし方

Python 3.13 を使います。

```
pip install -r requirements.txt

# AI を使わずに集める(API キーがなくても動く)
python collect.py --no-ai

# 表示用ページを手元で開く → ブラウザで http://localhost:8000
python -m http.server -d docs
```

その他のオプション:

| オプション | 意味 |
|------------|------|
| `--no-ai` | GEMINI_API_KEY が設定されていても AI を使わない |
| `--backfill 日数` | 過去この日数分(1〜30)をさかのぼって集める(下の「さかのぼり収集」を参照) |
| `--out フォルダ` | 出力先を `docs/data` 以外にする(試しに動かすとき用) |
| `--state ファイル` | `seen.json` の場所を変える(試しに動かすとき用) |

本物のデータを汚さずに試したいときは、次のように別の場所へ出力します。

```
python collect.py --no-ai --out tmp/data --state tmp/seen.json
```

AI を使う場合は、環境変数 `GEMINI_API_KEY` に API キーを設定してから `python collect.py` を実行します(キーはコードやファイルに書かないこと)。

テストの実行:

```
python -m unittest
```

## X(旧 Twitter)の話題の取り方

X の投稿は、直接は集めていません。

- X の API(プログラムから投稿を読むための窓口)は有料で、無料では読み取りがほとんどできない
- 規約で、API を使わない自動の読み取り(スクレイピング)が禁止されている

そのかわりに、Latent Space が平日に毎日出している英語のニュースレター「AINews」の RSS(https://latent.space/feeds/news.xml)を使っています。
AINews の各号には「AI Twitter Recap」というセクションがあり、X 上の AI 関係の投稿がトピックごとにまとめられています。

- `collect.py` は、このセクションをトピックごとに分けて、1トピック = 1記事にします(`source_type` は `"x"`)
- 記事のリンクは、そのトピックの中で最初に出てくる X の投稿(x.com)です。なければ AINews の号のページです
- X の投稿は個人の意見や未確認の情報を含むので、**常に「未確認」扱い**にしています
- 著作権に配慮して、AINews の本文は Gemini への入力にだけ使い、画面や JSON には保存しません(表示するのは Gemini の日本語要約とリンクだけ)
- セクションが見つからない号は、号全体を1件として扱います

## さかのぼり収集(過去のニュースをまとめて集める)

ふだんは「直近3日以内の新着」だけを集めますが、`--backfill 日数` を付けると、公開日が過去その日数以内の記事を集めます。

- 各記事は、公開日(日本時間)の日付のファイル `docs/data/YYYY-MM-DD.json` に入ります(公開日が分からない記事は今日のファイル)。すでにファイルがある日は、URL で重複を除いて追加します
- 件数は「情報源ごと・公開日ごとに limit 件まで」です(例: ITmedia AI+ は各日 8 件まで)。こうすることで、記事が直近の数日に偏らず、さかのぼった日数分に広がります
- AINews は1号 = 1日で、1号に最大 15 トピックほどあるので、1日 15 件まで取ります(`sources.py` の `backfill_daily_limit`)
- 1回のさかのぼりで集める記事は合計 500 件までです。超えたら古い日の記事から削ります
- Google ニュースは検索に期間(` when:14d` など)を付けて、過去の記事も取れるようにします
- Hugging Face Daily Papers は、その日の論文しか返さないので、過去の日の分は取れません
- AI の要約はすべての記事に対して行います(20件ずつ)。「まとめ・豆知識・プロンプト」は、記事が5件以上ある日だけ作ります(今日のファイルはいつもどおり作ります)
- Gemini の無料枠を使い切らないように、1回のさかのぼりで Gemini を呼ぶのは **50 回まで** にしています(`collect.py` の `BACKFILL_AI_MAX_CALLS` で変えられます)。新しい日の記事から順に要約し、上限を超えた分の記事は AI なしで保存されます(ログに「呼び出し回数の上限」と表示されます)
- 過去の日のまとめは「この日(2026-12-01)のまとめ」のように、その日のこととして作ります

**GitHub Actions で実行する方法**: 「Actions」タブ →「daily-collect」→「Run workflow」を押し、`backfill_days` の欄に `14` を入れて「Run workflow」を押します(空のままなら、ふだんどおりの実行になります)。

手元で試すとき(本物のデータを汚さないよう、別の場所に出力する):

```
python collect.py --no-ai --backfill 14 --out tmp/data --state tmp/seen.json
```

## GitHub での設定手順

1. このフォルダを GitHub のリポジトリにプッシュする
2. **API キーを登録する**: リポジトリの「Settings」→「Secrets and variables」→「Actions」→「New repository secret」で、名前 `GEMINI_API_KEY`、値に Gemini の API キーを入れて保存する
   (Secrets に入れた値は、ワークフローのログにも `***` と伏せて表示されます)
3. **Web ページを公開する**: 「Settings」→「Pages」で、Source を「Deploy from a branch」、Branch を `main`・フォルダを `/docs` にして保存する
4. **動作確認**: 「Actions」タブ →「daily-collect」→「Run workflow」で手動実行し、`docs/data` にコミットが増えることを確かめる
5. 以後は毎朝 6:00(日本時間)ごろに自動で実行されます(GitHub の混み具合で遅れることがあります)

## 注意

- **未確認の情報を含みます**。Hacker News などのコミュニティ由来の記事と、X の話題(AINews)は、常に「未確認」として扱っています。AI の要約にも間違いが含まれることがあるので、大事な情報は元の記事で確かめてください
- **Gemini の無料枠では、送った内容が Google のサービス改善に使われる場合があります**。このアプリが送るのは公開されている記事のタイトルと説明文だけですが、個人的な情報を送らないように注意してください
- 無料枠には1分・1日あたりの回数制限があります。回数制限に当たった場合は、待って再試行 → 別のモデルに切り替え → それでもだめなら AI なしで保存、の順に動きます
- 一部の情報源(Anthropic・Mistral)は、公式の RSS がないため第三者が作っているフィードを使っています
- 同じ日に2回実行すると、その日のファイルに新しい記事が追加されます(重複はしません)
