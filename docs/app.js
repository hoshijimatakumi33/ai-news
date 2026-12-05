/* =========================================================
   AI まいにちノート の動き(JavaScript)

   処理の流れ:
   1. data/index.json を読み込み、日付の一覧を作る
   2. 最新の日付の data/YYYY-MM-DD.json を読み込む
   3. 選ばれているタブに合わせて、カードを作って画面に並べる
   4. 日付・タブ・カテゴリー・キーワードが変わったら 3 をやり直す

   安全のための約束(XSS 対策):
   - 外部から来たデータ(記事のタイトルなど)は必ず textContent で入れる
     (innerHTML に入れると、データに含まれたタグやスクリプトが動いてしまうため)
   - リンクは http:// か https:// で始まる URL だけにする
     (「javascript:」などの危険な URL を開かせないため)
   ========================================================= */

'use strict';

/* ----- 定数 ----- */

// localStorage(ブラウザに小さなデータを保存できる仕組み)で使う名前
const STORAGE_READ = 'ai-mainichi-note.read';           // 既読の記事
const STORAGE_FAVS = 'ai-mainichi-note.favorites';      // お気に入りの記事

// source_type ごとのバッジの文字(色は style.css の .badge-xxx で決める)
const SOURCE_LABELS = {
  official: '公式',
  news_ja: '国内ニュース',
  community: 'コミュニティ',
  paper: '論文',
  x: 'X',          // X(旧Twitter)の話題。AINews がまとめたものを AI が要約(いつも未確認)
};

// 記事を表示するタブ(絞り込み・検索を使うタブ)と、そのタブに出す source_type
const ARTICLE_TABS = {
  summary: null,                       // まとめ: source_type ではなく重要度3で選ぶ
  recent: null,                        // 最近: 過去14日分から重要な記事を選ぶ
  news: ['official', 'news_ja'],
  community: ['community'],
  x: ['x'],
  paper: ['paper'],
  favorites: null,                     // お気に入り: localStorage から出す
};

// まとめタブで「新着記事」を出すときの最大件数
const LATEST_LIMIT = 10;

// 「最近」タブで読み込む日数(index.json の新しい日付から数える)
const RECENT_DAYS = 14;
// 「最近」タブで、★3 が1件もない日に代わりに出す記事(★2以上)の最大件数
const RECENT_FALLBACK_LIMIT = 3;

// タブの説明文(ここにあるタブだけ、記事の上に一行の説明を出す)
const TAB_NOTES = {
  recent: `過去${RECENT_DAYS}日分の重要ニュース(★3)を、日付の新しい順にまとめています。★3 がない日は ★2 以上を最大${RECENT_FALLBACK_LIMIT}件出します`,
  x: 'X(旧Twitter)で話題の投稿を、ニュースレター AINews がまとめたものです。未確認の情報を含みます',
};

const WEEKDAYS =['日', '月', '火', '水', '木', '金', '土'];

/* ----- アプリの状態(いま何を表示しているか) ----- */
const state = {
  dates: [],        // index.json の日付一覧(新しい順)
  date: '',         // 表示中の日付
  data: null,       // 表示中の日のデータ
  dataDate: '',     // data が何日のデータか(読み込み中は date と違うことがある)
  tab: 'summary',   // 表示中のタブ
  category: '',     // 絞り込みのカテゴリー(空 = すべて)
  keyword: '',      // 検索キーワード
  // 「最近」タブ用のデータ。画面を開いている間はここにためて、何度も読み込まない
  recent: {
    days: null,       // 読み込んだ日のデータ [{ date, data }, ...](新しい順)。null = まだ読んでいない
    loading: null,    // 読み込み中の Promise(同時に2回読み込まないため)
    failed: false,    // 1日も読み込めなかったとき true
  },
};

/* ----- よく使う画面の部品を先に取り出しておく ----- */
const el = {
  dateSelect: document.getElementById('date-select'),
  tabs: document.querySelectorAll('.tab'),
  notice: document.getElementById('no-ai-notice'),
  tabNote: document.getElementById('tab-note'),
  dateRangeNote: document.getElementById('date-range-note'),
  filterBar: document.getElementById('filter-bar'),
  categorySelect: document.getElementById('category-select'),
  searchInput: document.getElementById('search-input'),
  status: document.getElementById('status'),
  content: document.getElementById('content'),
  toast: document.getElementById('toast'),
};

/* =========================================================
   小さな道具(ヘルパー関数)
   ========================================================= */

/**
 * HTML の要素を作る。文字は必ず textContent で入れる(安全のため)。
 * 例: make('p', 'summary', 'こんにちは') → <p class="summary">こんにちは</p>
 */
function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

/** 値が「中身のある文字列」かどうか */
function hasText(value) {
  return typeof value === 'string' && value.trim() !== '';
}

/** URL が http / https のときだけ、その URL を返す。それ以外は null */
function safeUrl(url) {
  if (!hasText(url)) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return parsed.href;
  } catch (e) {
    // URL として読めない文字列は無視する
  }
  return null;
}

/** "2026-12-05" → "2026年12月5日(土)" */
function formatDate(dateStr) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateStr || '');
  if (!m) return dateStr || '';
  const y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
  // 時差でずれないよう、年・月・日を数字で渡して曜日を求める
  const w = WEEKDAYS[new Date(y, mo - 1, d).getDay()];
  return `${y}年${mo}月${d}日(${w})`;
}

/** ISO 8601 の日時 → "12/5 06:00" のような短い表示。読めなければ空文字 */
function formatDateTime(iso) {
  if (!hasText(iso)) return '';
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${t.getFullYear()}/${t.getMonth() + 1}/${t.getDate()} ${pad(t.getHours())}:${pad(t.getMinutes())}`;
}

/** localStorage からオブジェクトを読む(壊れていたら空にする) */
function loadStore(key) {
  try {
    const raw = localStorage.getItem(key);
    const obj = raw ? JSON.parse(raw) : {};
    return obj && typeof obj === 'object' && !Array.isArray(obj) ? obj : {};
  } catch (e) {
    return {};
  }
}

/** localStorage にオブジェクトを保存する(容量オーバーなどは無視する) */
function saveStore(key, obj) {
  try {
    localStorage.setItem(key, JSON.stringify(obj));
  } catch (e) {
    showToast('保存できませんでした(ブラウザの設定を確認してください)');
  }
}

/** 記事を見分けるための名前(日付をまたいでも重ならないよう、日付と id を組み合わせる) */
function itemKey(item, date) {
  return `${date}:${item.id}`;
}

/** 画面下に短いお知らせを出す */
let toastTimer = null;
function showToast(message) {
  el.toast.textContent = message;
  el.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.toast.hidden = true; }, 2000);
}

/** JSON ファイルを読み込む(毎日更新されるので、古いキャッシュを使わないようにする) */
async function fetchJson(path) {
  const res = await fetch(path, { cache: 'no-cache' });
  if (!res.ok) throw new Error(`${path} を読み込めませんでした(${res.status})`);
  return res.json();
}

/* =========================================================
   既読・お気に入り
   ========================================================= */

/** 記事を既読にする */
function markRead(key) {
  const read = loadStore(STORAGE_READ);
  if (read[key]) return;
  read[key] = Date.now();  // 読んだ時刻を記録
  saveStore(STORAGE_READ, read);
}

/** お気に入りの登録・解除を切り替える。登録時は記事の内容ごと保存する */
function toggleFavorite(item, date) {
  const favs = loadStore(STORAGE_FAVS);
  const key = itemKey(item, date);
  if (favs[key]) {
    delete favs[key];
    saveStore(STORAGE_FAVS, favs);
    showToast('お気に入りから外しました');
    return false;
  }
  // 日付が変わっても見られるように、記事のデータをまるごとコピーして保存する
  favs[key] = { date: date, savedAt: Date.now(), item: Object.assign({}, item) };
  saveStore(STORAGE_FAVS, favs);
  showToast('お気に入りに追加しました');
  return true;
}

/* =========================================================
   カードを作る
   ========================================================= */

/** 記事カードを1枚作る */
function createArticleCard(item, date) {
  const key = itemKey(item, date);
  const isRead = Boolean(loadStore(STORAGE_READ)[key]);
  const isFav = Boolean(loadStore(STORAGE_FAVS)[key]);

  const card = make('article', 'card article');
  if (isRead) card.classList.add('is-read');

  // --- バッジ(情報源の種類・未確認・カテゴリー・重要度) ---
  const badges = make('div', 'badges');
  const label = SOURCE_LABELS[item.source_type];
  if (label) badges.appendChild(make('span', `badge badge-${item.source_type}`, label));
  if (item.unverified === true) badges.appendChild(make('span', 'badge badge-unverified', '未確認'));
  if (hasText(item.category)) badges.appendChild(make('span', 'badge badge-category', item.category));
  const imp = Math.max(1, Math.min(3, Number(item.importance) || 1));
  const stars = make('span', 'importance', '★'.repeat(imp) + '☆'.repeat(3 - imp));
  stars.title = `重要度 ${imp}(3 がいちばん重要)`;
  stars.setAttribute('aria-label', `重要度 ${imp}`);
  badges.appendChild(stars);
  if (isRead) badges.appendChild(make('span', 'badge badge-read', '既読'));
  card.appendChild(badges);

  // --- タイトル(日本語タイトルがあれば大きく、元のタイトルは小さく添える) ---
  if (hasText(item.title_ja)) {
    card.appendChild(make('h3', 'article-title', item.title_ja));
    if (hasText(item.title) && item.title !== item.title_ja) {
      card.appendChild(make('p', 'article-subtitle', item.title));
    }
  } else {
    card.appendChild(make('h3', 'article-title', item.title || '(タイトルなし)'));
  }

  // --- 情報源と日時 ---
  const metaParts = [];
  if (hasText(item.source)) metaParts.push(item.source);
  const published = formatDateTime(item.published);
  if (published) metaParts.push(published);
  if (metaParts.length) card.appendChild(make('p', 'meta', metaParts.join(' ・ ')));

  // --- 要約 ---
  if (hasText(item.summary_ja)) card.appendChild(make('p', 'summary', item.summary_ja));

  // --- かんたん解説(目立たせる) ---
  if (hasText(item.explanation)) {
    const box = make('div', 'explain');
    box.appendChild(make('span', 'explain-label', 'かんたん解説'));
    box.appendChild(make('p', '', item.explanation));
    card.appendChild(box);
  }

  // --- ボタン(元記事を開く・お気に入り) ---
  const actions = make('div', 'card-actions');
  const url = safeUrl(item.url);
  if (url) {
    const link = make('a', 'btn btn-primary', '元記事を読む');
    link.href = url;
    link.target = '_blank';                 // 新しいタブで開く
    link.rel = 'noopener noreferrer';       // 開いた先のページからこのページを操作させない
    // クリック(中ボタンでのクリックも含む)したら既読にする
    const onOpen = () => {
      markRead(key);
      card.classList.add('is-read');
      if (!badges.querySelector('.badge-read')) badges.appendChild(make('span', 'badge badge-read', '既読'));
    };
    link.addEventListener('click', onOpen);
    link.addEventListener('auxclick', onOpen);
    actions.appendChild(link);
  } else {
    actions.appendChild(make('span', 'no-link', 'リンクがありません'));
  }

  const favBtn = make('button', 'btn btn-fav');
  favBtn.type = 'button';
  const setFavLook = (on) => {
    favBtn.textContent = on ? '★ お気に入り' : '☆ お気に入り';
    favBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  };
  setFavLook(isFav);
  favBtn.addEventListener('click', () => {
    const on = toggleFavorite(item, date);
    setFavLook(on);
    // お気に入りタブで外したときは、一覧から消すため描き直す
    if (state.tab === 'favorites') render();
  });
  actions.appendChild(favBtn);

  card.appendChild(actions);
  return card;
}

/** 「今日のまとめ」カード */
function createDigestCard(data) {
  const card = make('section', 'card digest');
  card.appendChild(make('h2', '', `${formatDate(data.date)} のまとめ`));
  card.appendChild(make('p', 'digest-text', data.digest));
  return card;
}

/** 豆知識カード */
function createTipCard(tip) {
  const card = make('article', 'card');
  card.appendChild(make('h3', 'tip-term', tip.term || ''));
  card.appendChild(make('p', 'tip-text', tip.explanation || ''));
  return card;
}

/** プロンプトカード(コピーボタンつき) */
function createPromptCard(p) {
  const card = make('article', 'card');
  card.appendChild(make('h3', 'prompt-title', p.title || 'プロンプト'));
  // <pre> にすると改行がそのまま表示される
  card.appendChild(make('pre', 'prompt-body', p.prompt || ''));

  if (hasText(p.explanation)) {
    const box = make('div', 'explain');
    box.appendChild(make('span', 'explain-label', 'なぜうまくいくの?'));
    box.appendChild(make('p', '', p.explanation));
    card.appendChild(box);
  }

  const actions = make('div', 'card-actions');
  const copyBtn = make('button', 'btn btn-primary', 'コピー');
  copyBtn.type = 'button';
  copyBtn.addEventListener('click', async () => {
    const ok = await copyText(p.prompt || '');
    showToast(ok ? 'コピーしました' : 'コピーできませんでした');
    if (ok) {
      copyBtn.textContent = 'コピーしました';
      setTimeout(() => { copyBtn.textContent = 'コピー'; }, 1500);
    }
  });
  actions.appendChild(copyBtn);
  card.appendChild(actions);
  return card;
}

/** 文字をクリップボードにコピーする。成功したら true */
async function copyText(text) {
  // ふつうは navigator.clipboard を使う(https か localhost でだけ使える)
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (e) {
      // 失敗したら下の古いやり方を試す
    }
  }
  // 古いブラウザ向けの予備: 見えない入力欄に入れて選択し、コピー命令を出す
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    // 見えなくする指定は style.css の .clipboard-helper に書いてある(CSP でインライン style を禁止しているため)
    area.className = 'clipboard-helper';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    return ok;
  } catch (e) {
    return false;
  }
}

/** 何もないときの案内 */
function createEmpty(message) {
  return make('p', 'card empty', message);
}

/* =========================================================
   絞り込み・並べ替え
   ========================================================= */

/** カテゴリーとキーワードで絞り込む */
function applyFilters(list) {
  const kw = state.keyword.trim().toLowerCase();
  return list.filter(({ item }) => {
    if (state.category && item.category !== state.category) return false;
    if (kw) {
      // タイトル(日本語・元)と要約・解説をつなげて、キーワードが含まれるか調べる
      const target = [item.title_ja, item.title, item.summary_ja, item.explanation]
        .filter(hasText).join(' ').toLowerCase();
      if (!target.includes(kw)) return false;
    }
    return true;
  });
}

/** 重要度の高い順 → 新しい順 に並べる */
function sortItems(list) {
  return list.slice().sort((a, b) => {
    const imp = (Number(b.item.importance) || 0) - (Number(a.item.importance) || 0);
    if (imp !== 0) return imp;
    const ta = Date.parse(a.item.published) || 0;
    const tb = Date.parse(b.item.published) || 0;
    return tb - ta;
  });
}

/** 表示中のタブに出す記事を集める({ item, date } の形の配列) */
function collectArticles() {
  if (state.tab === 'favorites') {
    // お気に入りは日付に関係なく、保存した順(新しい順)に出す
    const favs = loadStore(STORAGE_FAVS);
    return Object.values(favs)
      .filter((f) => f && f.item)
      .sort((a, b) => (b.savedAt || 0) - (a.savedAt || 0))
      .map((f) => ({ item: f.item, date: f.date }));
  }

  if (state.tab === 'recent') return collectRecentArticles();

  const items = (state.data && Array.isArray(state.data.items)) ? state.data.items : [];
  // 記事がどの日のものかは「表示中のデータの日付」を使う
  // (読み込み中に state.date だけ先に変わっていても、ずれないようにするため)
  const wrap = (item) => ({ item, date: state.dataDate });

  if (state.tab === 'summary') {
    if (summaryMode() === 'latest') {
      // 新着記事: 新しい順に全部並べる(10件に絞るのは、絞り込みのあとで render が行う)
      return sortByNewest(items.map(wrap));
    }
    return sortItems(items.filter((it) => Number(it.importance) === 3).map(wrap));
  }
  const types = ARTICLE_TABS[state.tab] || [];
  return sortItems(items.filter((it) => types.includes(it.source_type)).map(wrap));
}

/**
 * まとめタブで何を出すかを決める
 * - 'important': 重要ニュース(★3)を出す
 * - 'latest'   : AI 要約なしの日、または★3の記事が0件の日は「新着記事」を出す
 *   (AI なしの日は重要度が AI で付けられていないので、★3 だけだと少なすぎるため)
 */
function summaryMode() {
  const data = state.data;
  if (!data) return 'important';
  const items = Array.isArray(data.items) ? data.items : [];
  const hasImportant = items.some((it) => Number(it.importance) === 3);
  return (data.ai_used === false || !hasImportant) ? 'latest' : 'important';
}

/**
 * 「最近」タブに出す記事を集める({ item, date } の形の配列。日付の新しい順)
 * 1. 日ごとに ★3 の記事を選ぶ。★3 が1件もない日は ★2 以上を最大3件選ぶ
 * 2. 同じ URL の記事が何日にも出ていたら、いちばん新しい日の1件だけ残す
 */
function collectRecentArticles() {
  const days = state.recent.days || [];
  const seen = new Set();   // すでに出した URL(重複を見つけるため)
  const result = [];

  days.forEach(({ date, data }) => {
    const items = Array.isArray(data.items) ? data.items.filter((it) => it && typeof it === 'object') : [];
    const wrap = (item) => ({ item, date });
    let picked = sortItems(items.filter((it) => Number(it.importance) === 3).map(wrap));
    if (picked.length === 0) {
      // ★3 がない日は、★2 以上を重要度の高い順に最大3件
      picked = sortItems(items.filter((it) => Number(it.importance) >= 2).map(wrap))
        .slice(0, RECENT_FALLBACK_LIMIT);
    }
    picked.forEach((entry) => {
      // URL があれば URL で、なければ「日付:id」で同じ記事かどうかを見分ける
      const key = safeUrl(entry.item.url) || `id:${itemKey(entry.item, date)}`;
      if (seen.has(key)) return;   // 新しい日にもう出ている記事は飛ばす
      seen.add(key);
      result.push(entry);
    });
  });
  return result;
}

/**
 * 「最近」タブ用に、新しい順に最大14日分のデータを読み込む(並列で読み込み、失敗した日は飛ばす)。
 * 1回読み込んだら state.recent.days にためておき、2回目からは読み込まない。
 */
function loadRecent() {
  if (state.recent.days) return Promise.resolve();
  if (state.recent.loading) return state.recent.loading;

  const targets = state.dates.slice(0, RECENT_DAYS);
  // Promise.allSettled: 全部の読み込みが終わるまで待つ(一部が失敗しても止まらない)
  state.recent.loading = Promise.allSettled(
    targets.map((date) => {
      // 表示中の日のデータがもうあれば、それを使う(同じファイルをもう一度読まないため)
      if (state.data && state.dataDate === date) return Promise.resolve(state.data);
      return fetchJson(`data/${date}.json`);
    })
  ).then((results) => {
    const days = [];
    results.forEach((r, i) => {
      if (r.status === 'fulfilled' && r.value && typeof r.value === 'object') {
        days.push({ date: targets[i], data: r.value });
      }
    });
    state.recent.days = days;
    state.recent.failed = targets.length > 0 && days.length === 0;
    state.recent.loading = null;
    // 読み込み中に別のタブへ移っていたら、描き直さない
    if (state.tab === 'recent') render();
  });
  return state.recent.loading;
}

/** 新しい順に並べる(日時がない記事は最後) */
function sortByNewest(list) {
  return list.slice().sort((a, b) => {
    const ta = Date.parse(a.item.published) || 0;
    const tb = Date.parse(b.item.published) || 0;
    return tb - ta;
  });
}

/* =========================================================
   画面を描く
   ========================================================= */

function render() {
  const data = state.data;
  const isArticleTab = Object.prototype.hasOwnProperty.call(ARTICLE_TABS, state.tab);

  // タブの選択状態を見た目に反映
  el.tabs.forEach((btn) => {
    btn.setAttribute('aria-selected', btn.dataset.tab === state.tab ? 'true' : 'false');
  });

  // AI 要約なしのお知らせ(お気に入り・最近タブは日付に関係ないので出さない)
  const dateFree = state.tab === 'favorites' || state.tab === 'recent';
  el.notice.hidden = !(data && data.ai_used === false && !dateFree);

  // タブの説明文
  const note = TAB_NOTES[state.tab];
  el.tabNote.textContent = note || '';
  el.tabNote.hidden = !note;

  // 「最近」タブでは日付の選択は関係ないので、選べなくして「(過去14日分)」と出す
  const isRecent = state.tab === 'recent';
  el.dateSelect.disabled = isRecent;
  el.dateRangeNote.hidden = !isRecent;

  // 絞り込みは記事のタブでだけ見せる
  el.filterBar.hidden = !isArticleTab;

  // いったん中身を空にしてから作り直す
  el.content.replaceChildren();
  el.status.textContent = '';

  // --- 最近タブ: まだ読み込んでいなければ読み込みを始める(終わったら loadRecent が描き直す) ---
  if (isRecent && !state.recent.days) {
    if (state.dates.length > 0) {
      el.status.textContent = `過去${RECENT_DAYS}日分を読み込み中…`;
      loadRecent();
    } else {
      el.content.appendChild(createEmpty('データがありません'));
    }
    return;
  }
  if (isRecent && state.recent.failed) {
    renderError('最近のデータを読み込めませんでした。時間をおいて開き直してください。');
    return;
  }

  if (!data && !dateFree) {
    el.content.appendChild(createEmpty('データがありません'));
    return;
  }

  // --- 記事のタブ ---
  if (isArticleTab) {
    // まとめタブは、先頭に「今日のまとめ」と、記事の見出しを出す
    const mode = state.tab === 'summary' ? summaryMode() : '';
    if (state.tab === 'summary') {
      if (hasText(data.digest)) el.content.appendChild(createDigestCard(data));
      // 「重要ニュース」と「新着記事」のどちらを出しているか、見出しで区別する
      const heading = mode === 'latest'
        ? `新着記事(新しい順・最大 ${LATEST_LIMIT} 件)`
        : '今日の重要ニュース(★3)';
      el.content.appendChild(make('h2', 'section-title', heading));
    }

    const all = collectArticles();
    let shown = applyFilters(all);
    // 新着記事は、絞り込んだあとで先頭から最大10件だけにする
    if (mode === 'latest') shown = shown.slice(0, LATEST_LIMIT);
    const filtering = state.category || state.keyword.trim();
    el.status.textContent = (filtering || shown.length < all.length)
      ? `${all.length} 件中 ${shown.length} 件を表示`
      : `${shown.length} 件`;

    if (shown.length === 0) {
      let msg = 'この日の記事はありません';
      if (isRecent) msg = '最近の重要ニュースはありません';
      if (filtering) msg = '条件に合う記事はありません。カテゴリーやキーワードを変えてみてください';
      else if (state.tab === 'favorites') msg = 'お気に入りはまだありません。記事の「☆ お気に入り」を押すと、ここに保存されます';
      el.content.appendChild(createEmpty(msg));
      return;
    }
    let lastDate = '';
    shown.forEach(({ item, date }) => {
      // お気に入りタブでは、どの日の記事かわかるように日付を添える
      if (state.tab === 'favorites') {
        el.content.appendChild(make('p', 'section-title', formatDate(date)));
      }
      // 最近タブでは、日付が変わるところに日付の見出しを入れる
      if (isRecent && date !== lastDate) {
        el.content.appendChild(make('h2', 'day-heading', formatDate(date)));
        lastDate = date;
      }
      el.content.appendChild(createArticleCard(item, date));
    });
    return;
  }

  // --- 豆知識タブ ---
  if (state.tab === 'tips') {
    const tips = Array.isArray(data.tips) ? data.tips : [];
    el.status.textContent = `${tips.length} 件`;
    if (tips.length === 0) {
      el.content.appendChild(createEmpty('この日の豆知識はありません'));
      return;
    }
    tips.forEach((tip) => el.content.appendChild(createTipCard(tip)));
    return;
  }

  // --- プロンプトタブ ---
  if (state.tab === 'prompts') {
    const prompts = Array.isArray(data.prompts) ? data.prompts : [];
    el.status.textContent = `${prompts.length} 件`;
    if (prompts.length === 0) {
      el.content.appendChild(createEmpty('この日のプロンプトはありません'));
      return;
    }
    prompts.forEach((p) => el.content.appendChild(createPromptCard(p)));
  }
}

/** エラーを画面に出す */
function renderError(message) {
  el.content.replaceChildren();
  const card = createEmpty(message);
  card.classList.add('error');
  el.content.appendChild(card);
}

/* =========================================================
   データの読み込み
   ========================================================= */

/** 指定した日のデータを読み込んで表示する */
async function loadDate(date) {
  state.date = date;
  el.dateSelect.value = date;
  el.status.textContent = '読み込み中…';
  try {
    const data = await fetchJson(`data/${date}.json`);
    // 日付を続けて切り替えると、前に頼んだデータが後から届くことがある。
    // 届いた時点で選ばれている日付と違えば、古い結果なので捨てる
    if (state.date !== date) return;
    state.data = data;
    state.dataDate = date;
    render();
  } catch (e) {
    if (state.date !== date) return;  // 古い読み込みの失敗も無視する
    state.data = null;
    state.dataDate = '';
    el.status.textContent = '';
    renderError(`${formatDate(date)} のデータを読み込めませんでした。時間をおいて開き直してください。`);
  }
}

/** 最初に1回だけ動く処理 */
async function init() {
  // --- タブのクリック ---
  el.tabs.forEach((btn) => {
    btn.addEventListener('click', () => {
      state.tab = btn.dataset.tab;
      // 最近タブの読み込みが前回すべて失敗していたら、タブを開き直したときにもう一度読み込む
      // (render の中で読み直すと、失敗→描き直し→読み直し…と止まらなくなるため、ここでだけ行う)
      if (state.tab === 'recent' && state.recent.failed) {
        state.recent.days = null;
        state.recent.failed = false;
      }
      render();
      window.scrollTo({ top: 0 });
    });
  });

  // --- 日付の切り替え ---
  el.dateSelect.addEventListener('change', () => loadDate(el.dateSelect.value));

  // --- カテゴリーの絞り込み ---
  el.categorySelect.addEventListener('change', () => {
    state.category = el.categorySelect.value;
    render();
  });

  // --- キーワード検索(入力するたびに絞り込む) ---
  el.searchInput.addEventListener('input', () => {
    state.keyword = el.searchInput.value;
    render();
  });

  // --- 日付の一覧を読み込む ---
  try {
    const index = await fetchJson('data/index.json');
    state.dates = Array.isArray(index.dates) ? index.dates.filter(hasText) : [];
  } catch (e) {
    // file:// で直接開くと fetch が使えないので、そのことも案内する
    renderError('日付の一覧(data/index.json)を読み込めませんでした。ファイルを直接開いている場合は、Web サーバー経由で開いてください。');
    return;
  }

  if (state.dates.length === 0) {
    renderError('まだデータがありません。');
    return;
  }

  // 日付の選択肢を作る(新しい順。表示は「2026年12月5日(土)」の形)
  state.dates.forEach((d) => {
    const opt = document.createElement('option');
    opt.value = d;
    opt.textContent = formatDate(d);
    el.dateSelect.appendChild(opt);
  });

  // 最初は最新の日付を表示する
  await loadDate(state.dates[0]);
}

init();
