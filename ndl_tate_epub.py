#!/usr/bin/env python3
"""ndl_tate_epub.py — 国会図書館の縦書き本の OCR 結果から、読める EPUB を作る

usage:
  ndl_tate_epub.py PID [PID ...] [--config config.json] [--out DIR]
  ndl_tate_epub.py --list pids.txt [--config config.json]

入力（場所は config.json で指定）:
  - NDLOCR-Lite の XML（コマごとに1ファイル。ファイル名の末尾がコマ番号: c001.xml など）
  - 印刷用 PDF（挿絵と表紙の切り出し用。無くても本文は作れる）
  - 書誌の台帳 TSV: PID<TAB>書名<TAB>著者欄<TAB>出版社<TAB>出版年
      著者欄は「〇〇 著 / △△ 訳」の形にすると、著者と訳者が分かれる
  - 任意: 印刷目次の JSON（toc_dir/<書名>.json。toc_build.py で作れる）

OCR の文字列ではなく、XML の行の座標から組む:
  - 行の頭の下がり・行末の余り・列の間隔から、散文／詩／戯曲をページごとに見分ける
  - 本文の始まりを決め、その前（扉・献辞など）を「扉・前付け」として別の章にする
  - 印刷目次 → 章番号の並び、の順で見出しを立て、見出しごとに別ファイルにする
  - OCR が「図版」とした領域を PDF から切り出して入れる
  - 1コマ目の本の写真に書名の帯を重ねて表紙にする
  - 著者／編者／訳者を分け、シリーズ・巻数を入れる

注意:
  - 個人向けデジタル化資料送信サービスの資料は再配布できない。作った EPUB は自分で読むだけにする。
  - 印刷用 PDF には利用者の氏名・番号・日時の透かしが入る。config.json の watermark_patterns に
    自分の氏名と利用者番号を書くこと。書き忘れると本文に残る（できた EPUB は毎回確かめて、残っていれば報告する）。
  - 横書きの本は扱わない（見送る）。
必要なもの: Python 3.9+, Pillow, pandoc 3+, poppler (pdftoppm), 明朝体のフォント
"""
import os, re, sys, glob, html, json, shutil, subprocess, tempfile, zipfile, unicodedata, statistics as st, colorsys, hashlib
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from difflib import SequenceMatcher

# ---------------------------------------------------------------- 設定
DEFAULTS = {
    'ocr_dir': '.',                 # OCR の XML の置き場
    'ocr_glob': '{pid}/*.xml',      # ocr_dir からの相対。{pid} が PID に置き換わる
    'pdf_dir': '.',                 # 印刷用 PDF の置き場
    'pdf_glob': '{pid}*.pdf',       # 分冊ならファイル名の末尾を「_開始コマ-終了コマ.pdf」にする
    'books_tsv': 'books.tsv',
    'toc_dir': '_toc',
    'out_dir': 'epub',
    'font': '/System/Library/Fonts/ヒラギノ明朝 ProN.ttc',   # Linux なら Noto Serif CJK など
    'watermark_patterns': [],       # 例: ["山田\\s*太郎", "A1234567"]（自分の氏名と利用者番号）
}
CFG = dict(DEFAULTS)

def load_config(path):
    base = os.path.dirname(os.path.abspath(path))
    c = json.load(open(path, encoding='utf-8'))
    for k, v in c.items():
        if k.endswith('_dir') or k in ('books_tsv',):
            v = os.path.join(base, os.path.expanduser(v))
        CFG[k] = v

_WM = None
def wmark():
    """透かしの行: 設定の氏名・番号と、透かしの日時（2026/12/17 のような形）"""
    global _WM
    if _WM is None:
        pats = list(CFG['watermark_patterns']) + [r'20[23]\d\s*/\s*\d{1,2}\s*/']
        _WM = re.compile('|'.join(f'(?:{p})' for p in pats))
    return _WM

END = tuple('。」』）)！？!?…―─〉》】')
JPC = re.compile(r'[぀-ヿ一-鿿]')
LABEL = re.compile(r'^[A-Z]{1,3}\s?\d{2,4}(-[A-Z0-9]+)?$|^\*?\d{2}[A-Z]\d{4,}\*?$|^\d{1,3}(\.\d+)?$')   # 図書館ラベル

# ---------------------------------------------------------------- 見出し（印刷目次 → 章番号の並び）
HMARK = '\x01'   # 目次から立てた見出しの印
PUNCT = re.compile(r'[\s#・、。，,．.:：;；「」『』（）()〔〕［］\[\]〈〉《》“”"\'‘’—―\-－‥…!！?？=＝/／〃]')

def _norm(x):
    return PUNCT.sub('', unicodedata.normalize('NFKC', x))

def apply_toc(s, title, report):
    """印刷目次（_toc/<書名>.json、toc_build.py が作る）の項目を本文で探し、そこに見出しを立てる。
    見つかった項目が3つ未満なら何もしない（従来の見出し判定に任せる）。"""
    jp = os.path.join(CFG['toc_dir'], title + '.json')
    if not os.path.exists(jp):
        return s, False
    ents = [e for e in json.load(open(jp, encoding='utf-8')).get('entries', []) if _norm(e.get('t', ''))]
    if not ents:
        return s, False
    # 目次が頁順に並んでいない（巻の一覧の後に各巻の章、など）ときは頁順に並べ直す
    pg = [e.get('p') for e in ents if isinstance(e.get('p'), int)]
    if len(pg) >= 4 and sum(1 for a, b in zip(pg, pg[1:]) if b < a) >= 2:
        last = 0; keyed = []
        for n, e in enumerate(ents):
            if isinstance(e.get('p'), int): last = e['p']
            keyed.append((last, n, e))
        ents = [e for _, _, e in sorted(keyed)]
        # 同じ頁の「第一巻」と「第一巻 第一章」のような重複は残してよい（見つからない方は飛ばされる）
    blocks = [x.strip() for x in s.split('\n\n') if x.strip()]
    N = len(blocks); NB = [_norm(b) for b in blocks]
    keys = [_norm(e['t']) for e in ents]
    alt = [re.sub(r'^(第?[0-9一二三四五六七八九十百IVXⅠ-Ⅻ]+[章部篇節編話巻]?)', '', k) for k in keys]   # 番号を落とした形
    # 目次ページ自体のブロック（項目名を2つ以上含む・前 30% まで）の後ろから探す
    start = 0; lasthit = None
    for i in range(int(N * 0.3)):
        hits = sum(1 for k in keys if len(k) >= 2 and k in NB[i])
        if hits >= min(3, max(2, len(keys) // 2)) or re.search(r'目\s*次', blocks[i][:40]):
            start = i + 1; lasthit = i
        elif lasthit is not None and i - lasthit > 30:
            break          # 目次ページが終わって本文に入った
    ps = [e.get('p') for e in ents if isinstance(e.get('p'), int)]
    lo, hi = (min(ps), max(ps)) if len(ps) >= 3 and max(ps) > min(ps) else (None, None)
    def score(k, nb):
        if len(k) <= 2:
            return 1.0 if nb == k else 0.0
        r = SequenceMatcher(None, k, nb[:len(k)]).ratio()
        if len(nb) <= len(k) * 1.5 + 4:
            r = max(r, SequenceMatcher(None, k, nb).ratio())
        return r
    def _match(use_pages):
            marks = {}; cur = start
            for e, k, ka in zip(ents, keys, alt):
              for k in ([k, ka] if ka != k and len(ka) >= 3 else [k]):
                thr = 0.86 if len(k) <= 5 else 0.78
                end = min(N, cur + max(40, int(N * 0.3))) if use_pages != 'all' else N; beg = cur
                if use_pages is True and lo is not None and isinstance(e.get('p'), int):
                    est = start + (e['p'] - lo) / (hi - lo + 1) * (N - start)
                    end = min(N, max(cur + 20, int(est + N * 0.2)))    # 頁から見込んだ位置の前後だけを探す
                    beg = max(cur, min(int(est - N * 0.2), end - 20))
                best = None
                for j in range(beg, end):
                    if best is not None and j > best[0] + 3: break   # 段落頭の一致のすぐ後に短い見出しが無ければそれを採る
                    if j in marks: continue
                    sc = score(k, NB[j])
                    if sc < thr: continue
                    short = len(NB[j]) <= len(k) + 12 or blocks[j].startswith('#')
                    if short: best = (j, True); break
                    if best is None: best = (j, False)
                if best is None: continue
                j, short = best
                marks[j] = (e, short, k); cur = j + 1
                break
            return marks
    # 頁で範囲を絞る／近くだけ探す／最後まで探す、のうち多く見つかったものを採る
    marks = max((_match(True), _match(False), _match('all')), key=len)
    found = {id(m[0]) for m in marks.values()}
    pre = {}   # 本文に見出しが取れていない大見出し: 配下の最初の見出しの直前に補う
    for a, e in enumerate(ents):
        if id(e) in found or e.get('lv') == 2: continue
        for e2 in ents[a+1:]:
            if e2.get('lv') != 2: break
            if id(e2) in found:
                j = next(j for j, m in marks.items() if m[0] is e2)
                pre.setdefault(j, []).append(e); break
    nmark = len(marks) + sum(map(len, pre.values()))
    if nmark < 3 and not (len(ents) <= 8 and nmark >= 1):
        report.append(f'目次 {len(ents)}項目中 {nmark}件しか本文で見つからず、使わない')
        return s, False
    out = []
    for i, b in enumerate(blocks):
        for e in pre.get(i, []):
            out.append(HMARK + '## ' + e['t'].strip())
        if i in marks:
            e, short, k = marks[i]
            h = HMARK + ('### ' if e.get('lv') == 2 else '## ') + e['t'].strip()
            out.append(h)
            if not short:          # 段落の頭に見出しがくっついている: その分を落として残す
                n = 0; cut = 0
                for ci, ch in enumerate(b):
                    if _norm(ch): n += 1
                    if n >= len(k): cut = ci + 1; break
                rest = b[cut:].strip()
                if rest: out.append(rest)
            continue
        if b.startswith('#') and not b.startswith('# '):
            b = b.lstrip('#').strip()      # 目次に無い見出しは本文に戻す
        out.append(b)
    report.append(f'目次 {len(ents)}項目中 {nmark}件を本文で見つけて見出しにした')
    return '\n\n'.join(out) + '\n', True

KAN = {c: i for i, c in enumerate('〇一二三四五六七八九', 0)}
def _kan2int(x):
    x = x.replace('○', '〇')
    if x.isdigit(): return int(x)
    if re.fullmatch(r'[IVXⅠ-Ⅻ]+', x):
        R = {'I':1,'V':5,'X':10}; x = unicodedata.normalize('NFKC', x); v = 0
        for a, b in zip(x, x[1:] + ' '):
            v += -R[a] if R.get(b, 0) > R[a] else R[a]
        return v
    if not re.fullmatch(r'[〇一二三四五六七八九十百]+', x): return None
    if '百' in x or '十' in x:
        v = 0; m = re.fullmatch(r'(?:([一二三四五六七八九])?百)?(?:([一二三四五六七八九])?十)?([一二三四五六七八九])?', x)
        if not m: return None
        h, t, o = m.groups()
        return (KAN[h] if h else 1) * 100 * ('百' in x) + (KAN[t] if t else 1) * 10 * ('十' in x) + (KAN[o] if o else 0)
    v = 0
    for c in x: v = v * 10 + KAN[c]
    return v

CHAP = re.compile(r'^#*\s*(第\s*([0-9〇○一二三四五六七八九十百]+)\s*([章部篇編話])|([0-9]{1,3}|[〇一二三四五六七八九十]{1,4}|[IVXⅠ-Ⅻ]{1,5}))(?:\s*[.．]?\s*(.{0,30}))?$')

def number_toc(s, report, sub=False):
    """本文の章番号（第一章・一・1・I など、短い独立ブロック）の並びから見出しを立てる。
    番号の種類ごとに 1 から増えていく最長の並びを採り、3つ以上なら使う。"""
    blocks = [x.strip() for x in s.split('\n\n') if x.strip()]
    cands = {}
    for i, b in enumerate(blocks):
        if b.startswith(HMARK) or len(b) > 34 or '★' in b or i > len(blocks) * 0.97: continue
        m = CHAP.match(b)
        if not m: continue
        if m.group(1).startswith('#') or m.group(2):
            kind, v = ('第' + m.group(3)) if m.group(2) else 'h', _kan2int(m.group(2) or m.group(4))
        else:
            raw = m.group(4); v = _kan2int(raw); rest = (m.group(5) or '')
            # 「一巻、五三頁」「三日から」のような地の文の断片を除く
            if rest and (re.match(r'[年月日頁巻号回〕)）、,.・〇一二三四五六七八九十百千万0-9%]', rest) or '。' in rest
                         or (re.match(r'[〇一二三四五六七八九十]', raw) and not re.match(r'\s', b[len(b.lstrip('#').strip()) and b.find(raw)+len(raw):][:1] or ' ') and len(rest) > 0)):
                continue
            kind = 'kan' if re.match(r'[〇一二三四五六七八九十]', raw) else ('rom' if re.match(r'[IVXⅠ-Ⅻ]', raw) else 'ara')
        if v is None or v == 0: continue
        cands.setdefault(kind, []).append((i, v))
    def longest(lst):
        # 1〜3 から始まり、番号が 1〜3 ずつ増える最長の並び（OCR の取りこぼしを許す）
        best = []
        for a, (i0, v0) in enumerate(lst):
            if v0 > 3: continue
            seq = [(i0, v0)]
            for i, v in lst[a+1:]:
                if 1 <= v - seq[-1][1] <= 3: seq.append((i, v))
            if len(seq) > len(best): best = seq
        return best
    big = []; small = []
    for kind, lst in cands.items():
        seq = longest(lst)
        if kind in ('第部', '第篇', '第編'):
            if len(seq) >= 2 and len(seq) > len(big): big = seq
            continue
        # 部ごとに 1 から振り直す本: 重ならない並びを長い順に足していく
        runs = []; rest = list(lst)
        while True:
            seq = longest(rest)
            if len(seq) < (3 if not runs else 4): break
            a, b = seq[0][0], seq[-1][0]
            if all(b < r[0][0] or a > r[-1][0] for r in runs): runs.append(seq)
            used = {i for i, _ in seq}; rest = [x for x in rest if x[0] not in used]
        cand = sorted(x for r in runs for x in r)
        if len(cand) > len(small): small = cand
    if len(small) < 3: small = []
    if not small and len(big) < 3: big = []
    best = sorted(big + small)
    lv1 = {i for i, _ in big} if small else set()
    if len(best) < 3:
        return s, False
    idx = {i for i, _ in best}
    out = []
    for i, b in enumerate(blocks):
        if i in idx:
            h = re.sub(r'\s*[(（][0-9]+[)）].*$', '', b.lstrip('#').strip())                  # 後ろに付いた注
            h = re.sub(r'(\s*[0-9]*\s*[abｂ]\s*[0-9l]{1,2}\s*)+$|\s*[0-9]+\s*[ab]$|\s*l?a$', '', h)   # ベッカー番号
            out.append(HMARK + ('### ' if sub or (lv1 and i not in lv1) else '## ') + h)
        else:
            out.append(b.lstrip('#').strip() if b.startswith('#') and not b.startswith('# ') else b)
    report.append(f'章番号の並び {len(best)}個を見出しにした')
    return '\n\n'.join(out) + '\n', True

def build_headings(s, title, report):
    """目次を立てる: 印刷目次（_toc/*.json）→ だめなら本文の章番号の並び"""
    s, used = apply_toc(s, title, report)
    if not used:
        s, used = number_toc(s, report)
    elif re.search(r'目次 [1-8]項目中', report[-1]):
        s, _ = number_toc(s, report, sub=True)   # 作品名だけの目次（合本）: 作品の中の章を下の階層に
    return s


# ---------------------------------------------------------------- OCR の読み込み
def load_page(f):
    pg = ET.parse(f).getroot().find('PAGE')
    W, H = int(pg.get('WIDTH')), int(pg.get('HEIGHT'))
    L = []
    for ln in pg.iter('LINE'):
        t = ln.get('TYPE'); s = (ln.get('STRING') or '').strip()
        if (not s or t in ('ノンブル', '柱', 'ルビ') or wmark().search(s)
                or len(re.findall(r'\d', s)) >= 8 and not JPC.search(s)):        # 崩れた透かしの日時
            continue
        x, y, w, h = (int(ln.get(k)) for k in ('X', 'Y', 'WIDTH', 'HEIGHT'))
        L.append(dict(t=t, s=s, x=x, y=y, w=w, h=h, o=int(ln.get('ORDER', 0)), v=h > w * 1.3 or (len(s) == 1 and h >= w)))
    L.sort(key=lambda l: l['o'])
    F = []
    for b in pg.iter('BLOCK'):
        if b.get('TYPE') != '図版' or float(b.get('CONF', 0)) < 0.5: continue
        x, y, w, h = (int(b.get(k)) for k in ('X', 'Y', 'WIDTH', 'HEIGHT'))
        if w * h < 0.015 * W * H or y > 0.9 * H: continue
        F.append(dict(x=x, y=y, w=w, h=h))
    return W, H, L, F

def load_page_json(f):
    """古い NDLOCR-Lite の JSON 出力（柱・ノンブル・図版の区別が無い）を load_page と同じ形にする"""
    d = json.load(open(f, encoding='utf-8'))
    W, H = int(d['imginfo']['img_width']), int(d['imginfo']['img_height'])
    R = []
    for i, ln in enumerate(l for b in d['contents'] for l in b):
        s = (ln.get('text') or '').strip()
        if not s or wmark().search(s) or len(re.findall(r'\d', s)) >= 8 and not JPC.search(s): continue
        xs = [q[0] for q in ln['boundingBox']]; ys = [q[1] for q in ln['boundingBox']]
        x, y = min(xs), min(ys); w, h = max(xs) - x, max(ys) - y
        R.append(dict(t='本文', s=s, x=x, y=y, w=w, h=h, o=i, v=h > w * 1.3 or (len(s) == 1 and h >= w)))
    long_ = [l for l in R if len(l['s']) >= 10]
    if len(long_) >= 4:                       # 版面の外（天・地の余白）にある短い行は柱かノンブル
        vert = sum(l['v'] for l in long_) >= len(long_) / 2
        if vert:
            top = st.median(l['y'] for l in long_); bot = st.median(l['y'] + l['h'] for l in long_)
            tol = 0.01 * H
            R = [l for l in R if not (len(l['s']) <= 20 and (l['y'] + l['h'] < top - tol or l['y'] > bot + tol))]
        else:
            top = min(l['y'] for l in long_); bot = max(l['y'] + l['h'] for l in long_)
            R = [l for l in R if not (len(l['s']) <= 20 and (l['y'] + l['h'] <= top or l['y'] >= bot))]
    return W, H, R, []

def jp_ratio(L):
    s = ''.join(l['s'] for l in L)
    return len(JPC.findall(s)) / max(1, len(re.sub(r'\s', '', s)))

def near_min(v, tol):
    v = sorted(v)
    for i, a in enumerate(v):
        if sum(1 for b in v if abs(b - a) <= tol) >= 2: return a
    return v[0]

def near_max(v, tol):
    return -near_min([-a for a in v], tol)

# ---------------------------------------------------------------- 1ページの行を読む
def analyze(fr, W, H, L, F, book):
    """行に ind（頭の下がり・字数）、short（行末の余り）、gap（前の列との間隔・列数）、mode を付ける"""
    # 図版の中の行（写真の中の文字・ゴミ）を落とす
    def inside(l, f):
        cx, cy = l['x'] + l['w'] / 2, l['y'] + l['h'] / 2
        return f['x'] - 20 <= cx <= f['x'] + f['w'] + 20 and f['y'] - 20 <= cy <= f['y'] + f['h'] + 20
    L = [l for l in L if not any(inside(l, f) for f in F)]
    for l in L:
        l['half'] = 0 if l['x'] + l['w'] / 2 > W / 2 else 1
    # 半ページが英字のゴミばかり（手書き原稿・写真の口絵）→ その半ページを画像にする
    for hf in (0, 1):
        HL = [l for l in L if l['half'] == hf]
        if len(HL) >= 3 and jp_ratio(HL) < 0.25 and book['jp']:
            x0 = min(l['x'] for l in HL); x1 = max(l['x'] + l['w'] for l in HL)
            y0 = min(l['y'] for l in HL); y1 = max(l['y'] + l['h'] for l in HL)
            pad = 0.04 * W
            lo, hi = (W / 2, W) if hf == 0 else (0, W / 2)
            F.append(dict(x=max(lo, x0 - pad), y=max(0, y0 - pad), w=min(hi, x1 + pad) - max(lo, x0 - pad),
                          h=min(0.93 * H, y1 + pad) - max(0, y0 - pad), garbage=True, half=hf))
            L = [l for l in L if l['half'] != hf]
    V = [l for l in L if l['v'] and l['t'] in ('本文', 'キャプション', 'タイトル本文')]
    out = []
    groups = defaultdict(list)
    if V:
        thick = st.median(l['w'] for l in V)
        for hf in (0, 1):
            ss = sorted(l['y'] for l in V if l['half'] == hf)
            if not ss: continue
            tiers = [[ss[0], ss[0]]]
            for y in ss[1:]:
                if y - tiers[-1][1] > 8 * thick: tiers.append([y, y])
                else: tiers[-1][1] = y
            for l in V:
                if l['half'] != hf: continue
                l['tier'] = next((i for i, (a, b) in enumerate(tiers) if a - 1 <= l['y'] <= b + 1), 0)
                l['ntier'] = len(tiers)
                groups[(hf, l['tier'])].append(l)
    for key, G in groups.items():
        body = [l for l in G if l['t'] != 'タイトル本文'] or G
        cs = st.median([l['h'] / len(l['s']) for l in body if len(l['s']) >= 6] or [st.median(l['w'] for l in body) * 0.9])
        top = near_min([l['y'] for l in body], 0.3 * cs)
        bot = near_max([l['y'] + l['h'] for l in body], 0.5 * cs)
        LB = book['colen'].get(G[0]['ntier'])
        # 行末が地でそろっている（散文の行が下まで届いている）なら測り直さない。章の頭のページは天が下がっているので
        # 列が短く見えるだけで、詩と判定されて行ごとに改行されてしまう
        aligned = sum(1 for l in body if abs(l['y'] + l['h'] - bot) <= 0.5 * cs) >= 0.5 * len(body)
        if LB and bot - top < 0.85 * LB and len(body) >= 3 and not aligned:
            bot = top + LB                       # 詩のページ: どの行も下まで届かない。本全体の字詰めで測る
        xs = [l['x'] for l in body]
        diffs = [a - b for a, b in zip(xs, xs[1:]) if 0 < a - b < 3 * st.median(l['w'] for l in body)]
        pitch = st.median(diffs) if diffs else st.median(l['w'] for l in body) * 1.6
        prev = None
        for l in G:
            l['cs'] = cs
            l['ind'] = (l['y'] - top) / cs
            l['short'] = (bot - (l['y'] + l['h'])) > 1.5 * cs
            l['gap'] = (prev['x'] - l['x']) / pitch if prev else 9
            l['col'] = bot - top
            prev = l
        n = len(body)
        mode = 'p'
        if n >= 4:
            sh = [l for l in body if l['short']]
            shf = len(sh) / n
            endf = sum(1 for l in sh if l['s'].endswith(END)) / max(1, len(sh))
            cont = [b for a, b in zip(body, body[1:]) if not a['short'] and b['gap'] < 1.5]
            contind = sum(1 for l in cont if l['ind'] >= 0.3) / max(1, len(cont))
            ind0 = sum(1 for l in body if l['ind'] < 0.3)
            if shf >= 0.5 and endf < 0.5:
                mode = 'v'
            elif len(cont) >= 3 and ind0 >= 2 and sum(1 for l in cont if 0.3 <= l['ind'] < 1.4) / len(cont) >= 0.6:
                mode = 'd'                       # 2行目以降が1字弱下がる（ぶら下げ）: 台詞
        for l in G: l['mode'] = mode
        for l in G:   # 版面の外（天より上・地より下）にある短い行は柱・ノンブル: 落とす
            if len(l['s']) <= 24 and (l['y'] + l['h'] <= top + 0.5 * cs or l['y'] > bot + cs): l['mode'] = 'drop'
    # 横書きの行（英文の版権表示・キャプションなど）
    for l in L:
        if not l['v']:
            l.update(mode='h', ind=0, short=True, gap=9, cs=l['h'])
    for l in L:
        l['fr'] = fr
    return [l for l in L if 'mode' in l and l['mode'] != 'drop'], F

# ---------------------------------------------------------------- 本全体
def book_pages(pid):
    pat = os.path.join(CFG['ocr_dir'], CFG['ocr_glob'].format(pid=pid))
    xs = sorted(glob.glob(pat))
    if not xs and pat.endswith('.xml'):       # 古い NDLOCR-Lite は JSON しか出さない
        xs = sorted(glob.glob(pat[:-4] + '.json'))
    P = []
    for f in xs:
        fr = int(re.search(r'(\d+)\.(xml|json)$', f).group(1))
        W, H, L, F = (load_page_json if f.endswith('.json') else load_page)(f)
        P.append(dict(fr=fr, W=W, H=H, L=L, F=F))
    return P

def colen_stats(P):
    """散文のページの列の長さ（天から地まで）を段数ごとに求める"""
    by = defaultdict(list)
    for p in P:
        V = [l for l in p['L'] if l['v'] and l['t'] == '本文']
        if len(V) < 10: continue
        for hf in (0, 1):
            HV = [l for l in V if (l['x'] + l['w'] / 2 > p['W'] / 2) == (hf == 0)]
            if len(HV) < 10: continue
            ys = [l['y'] for l in HV]; ye = [l['y'] + l['h'] for l in HV]
            thick = st.median(l['w'] for l in HV)
            tiers = 1 + sum(1 for a, b in zip(sorted(ys), sorted(ys)[1:]) if b - a > 8 * thick)
            if tiers == 1:
                by[1].append(max(ye) - min(ys))
            else:
                by[tiers].append((max(ye) - min(ys)) / tiers)
    return {k: st.median(v) for k, v in by.items() if len(v) >= 3}

def is_toc_page(L):
    T = [l['s'] for l in L]
    if not T: return False
    lead = sum(1 for s in T if re.search(r'[…‥·・.]{3,}|…', s) or re.search(r'[〇一二三四五六七八九十0-9]{1,3}$', s) and len(s) > 6)
    return lead >= max(3, 0.3 * len(T))

# ---------------------------------------------------------------- 行をブロックに組む
def jn(a, b):
    if a and b and re.match(r'[A-Za-z0-9,.;:]', a[-1]) and re.match(r'[A-Za-z0-9(]', b[0]):
        return (a[:-1] + b) if a.endswith('-') else a + ' ' + b
    return a + b

def build_blocks(P, book):
    B = []          # dict(k=種別, s=本文, lines=[...], spk=役名, fr=コマ, img=...)
    cur = None; last = None
    speakers = book['speakers']
    def close():
        nonlocal cur
        if cur: B.append(cur)
        cur = None
    pending_fig = []
    for p in P:
        fr = p['fr']
        figs = sorted(p['F'], key=lambda f: -(f['x'] + f['w'] / 2))   # 右から（縦書きの読み順）
        lines = p['A']
        def flush_figs(upto_x=None):
            nonlocal figs
            keep = []
            for f in figs:
                if upto_x is None or f['x'] + f['w'] / 2 > upto_x:
                    pending_fig.append(dict(k='fig', fr=fr, box=f))
                else:
                    keep.append(f)
            figs = keep
        for l in lines:
            if figs and l['v']:
                before = len(figs)
                flush_figs(l['x'] + l['w'] / 2)
            s = l['s']
            if pending_fig and (cur is None or cur['k'] != 'p' or last is None or last.get('short') or l['ind'] >= 0.5):
                close(); B.extend(pending_fig); pending_fig.clear()
            if l['t'] == 'タイトル本文' and len(s) <= 40 and JPC.search(s):
                if cur and cur['k'] == 'h' and last and last.get('t') == 'タイトル本文' and last['fr'] == fr:
                    cur['s'] += ' ' + s
                else:
                    close(); cur = dict(k='h', s=s, fr=fr)
                last = l; continue
            if l['t'] == 'キャプション' and (len(JPC.findall(s)) < 2 and len(s) < 8 or LABEL.match(s)):
                continue
            m = l['mode']
            newpage = last is not None and last['fr'] != fr
            if m == 'h':
                close(); cur = dict(k='hz', s=s, fr=fr)      # 横組みの行は1行ずつ（扉の題名などを混ぜない）
            elif m == 'v':
                if cur is None or cur['k'] != 'v' or l['gap'] > 1.6 or newpage:
                    close(); cur = dict(k='v', lines=[s], fr=fr)
                elif last is not None and not last['short'] and l['ind'] >= 0.6:
                    cur['lines'][-1] += s                     # 長い詩行の折り返し
                else:
                    cur['lines'].append(s)
            elif m == 'd':
                if l['ind'] >= 1.4:
                    if cur and cur['k'] == 'sd' and not (last and last['short']): cur['s'] = jn(cur['s'], s)
                    else: close(); cur = dict(k='sd', s=s, fr=fr)
                elif l['ind'] < 0.3:
                    close()
                    spk, rest = split_speaker(s, speakers)
                    cur = dict(k='sp', spk=spk, s=rest, fr=fr) if spk else dict(k='sd' if s.endswith('。') and len(s) < 12 else 'p', s=s, fr=fr)
                else:
                    if cur and cur['k'] in ('sp', 'p', 'sd'): cur['s'] = jn(cur['s'], s)
                    else: close(); cur = dict(k='p', s=s, fr=fr)
            elif book['drama'] and cur and cur['k'] in ('sp', 'sd') and last is not None and not last.get('short') and 0.3 <= l['ind'] < 1.4 + (cur['k'] == 'sd') * 2:
                cur['s'] = jn(cur['s'], s)          # 台詞・ト書きがページや段をまたいで続く
            elif book['drama'] and l['ind'] < 0.5 and split_speaker(s, speakers, strict=True)[0]:
                close(); spk, rest = split_speaker(s, speakers, strict=True)
                cur = dict(k='sp', spk=spk, s=rest, fr=fr)
            else:   # 散文
                pind = last['ind'] if last is not None and last.get('mode') == 'p' and not newpage else 0
                brk = (cur is None or cur['k'] not in ('p',) or l['ind'] - pind >= 0.5 or 1.8 < l['gap'] < 8
                       or (last is not None and last.get('short') and last.get('mode') != 'h'))
                if not brk and l['ind'] < pind - 0.5 and cur.get('cls') == 'q':
                    brk = True                       # 引用が終わって地の文に戻った
                if l['ind'] >= 4 and len(s) <= 20:   # 大きく下げた短い行（小見出し・署名など）
                    close(); cur = dict(k='p', s=s, fr=fr, cls='c'); close(); last = dict(l, short=True); continue
                if brk: close(); cur = dict(k='p', s=s, fr=fr, cls='q' if l['ind'] >= 1.5 else None)
                else: cur['s'] = jn(cur['s'], s)
            last = l
        flush_figs()
    close(); B.extend(pending_fig)
    return B

def split_speaker(s, speakers, strict=False):
    m = re.match(r'^(\S{1,12}?)[\s　]+(.+)$', s)
    if m and m.group(1) in speakers: return m.group(1), m.group(2)
    for sp in sorted(speakers, key=len, reverse=True):
        if s.startswith(sp) and len(s) > len(sp) and not (strict and s[len(sp)] in 'はがのをにともへやで、。」'):
            return sp, s[len(sp):].lstrip('　 ')
    if strict: return None, s
    if m and len(m.group(1)) <= 8 and JPC.search(m.group(1)) and not re.search(r'[。、]', m.group(1)):
        return m.group(1), m.group(2)
    if s in speakers: return s, ''
    return None, s

def learn_speakers(P):
    """戯曲のページで天から始まる行の頭（空白の前）を数え、3回以上出るものを役名とする"""
    c = defaultdict(int)
    for p in P:
        for l in p['A']:
            if l['mode'] == 'd' and l['ind'] < 0.3:
                m = re.match(r'^(\S{1,10}?)[\s　(（]', l['s'])
                if m and not re.search(r'[。、」]', m.group(1)): c[m.group(1)] += 1
    return {k for k, v in c.items() if v >= 3}

# ---------------------------------------------------------------- 見出し（目次）と本文の始まり
def text_of(b):
    if b['k'] == 'v': return '\n'.join(b['lines'])
    if b['k'] == 'sp': return b['spk'] + '　' + b['s']
    if b['k'] == 'fig': return '\x02fig%d' % id(b)
    if b['k'] == 'h': return '## ' + b['s']
    return b['s']

def headings(B, title, report):
    texts = [text_of(b) for b in B]
    s = '\n\n'.join(t.replace('\n\n', '\n') for t in texts) + '\n'
    s2 = build_headings(s, title, report)
    idx = defaultdict(deque)
    for i, t in enumerate(texts): idx[t.strip()].append(i)
    out = []; lastfr = B[0]['fr'] if B else 0
    for blk in [x.strip() for x in s2.split('\n\n') if x.strip()]:
        if blk.startswith(HMARK):
            lv = 2 if blk[1:].startswith('### ') else 1
            out.append(dict(k='H', lv=lv, s=blk[1:].lstrip('#').strip(), fr=lastfr)); continue
        if idx.get(blk):
            i = idx[blk].popleft(); b = dict(B[i])
            if b['k'] == 'h': b = dict(k='p', s=b['s'], fr=b['fr'], cls='c')   # 目次に無い見出しは本文に戻す
            out.append(b); lastfr = b['fr']; continue
        t = blk.lstrip('#').strip()
        out.append(dict(k='p', s=t, fr=lastfr, cls='c' if blk.startswith('#') else None))
    # 取りこぼした目次項目: 本文に「その語句だけの行」がちょうどあれば、そこを見出しにする
    # （印刷目次の頁番号が OCR で崩れていると、md2epub の照合は並べ替えを誤って取りこぼす）
    jp = os.path.join(CFG['toc_dir'], title + '.json')
    if os.path.exists(jp):
        ents = json.load(open(jp, encoding='utf-8')).get('entries', [])
        have = {_norm(b['s']) for b in out if b['k'] == 'H'}
        added = 0
        for e in ents:
            k = _norm(e.get('t', ''))
            ka = re.sub(r'^(第?[0-9一二三四五六七八九十百IVXⅠ-Ⅻ]+[章部篇節編話巻]?)', '', k)
            if len(k) < 2 or k in have: continue
            for i, b in enumerate(out):
                if b['k'] in ('p', 'hz', 'v') and _norm(text_of(b)).lstrip('#') in (k, ka) and (len(k) >= 2):
                    out[i] = dict(k='H', lv=2 if e.get('lv') == 2 else 1, s=e['t'].strip(), fr=b['fr']); have.add(k); added += 1
                    break
        if added: report.append(f'目次の語句だけの行から見出しを{added}個補った')
    # 見出しの位置のコマを後ろのブロックから決め直す（見出しは次のブロックと同じコマにある）
    for i in range(len(out) - 2, -1, -1):
        if out[i]['k'] == 'H': out[i]['fr'] = out[i + 1]['fr']
    return out

def toc_frames(P):
    n = len(P); toc = set()
    early = P[: max(6, int(n * 0.3))]
    i0 = next((i for i, p in enumerate(early) if any(len(l['s']) <= 16 and re.search(r'目\s*次$', l['s'].strip()) for l in p['L'])), None)
    if i0 is None:
        i0 = next((i for i, p in enumerate(P[: max(4, int(n * 0.15))]) if is_toc_page(p['L'])), None)
    if i0 is not None:
        toc.add(P[i0]['fr'])
        for p in P[i0 + 1:]:                 # 目次の続きのページ（点線の項目が多い）
            if not is_toc_page(p['L']): break
            toc.add(p['fr'])
    return toc

def body_start(P, B, toc):
    """本文が始まるコマ: 目次ページの後で、本文の行が6行以上あるページ。見出しがそれより前にあればそこ"""
    n = len(P)
    after = max(toc) if toc else 2
    start = None
    for p in P:
        if p['fr'] <= max(2, after): continue
        body = [l for l in p['A'] if l['t'] == '本文' and l['mode'] != 'h']
        if len(body) >= 6 and not is_toc_page(p['L']):
            start = p['fr']; break
    if start is None: start = P[min(2, n - 1)]['fr']
    firsth = next((b['fr'] for b in B if b['k'] == 'H'), None)
    if firsth is not None and max(2, after) < firsth < start: start = firsth
    return start

# ---------------------------------------------------------------- 画像
class Pdf:
    def __init__(self, title, pid):
        self.files = []
        for f in glob.glob(os.path.join(CFG['pdf_dir'], CFG['pdf_glob'].format(pid=pid)), recursive=True):
            m = re.search(r'(\d+)-(\d+)\.pdf$', f)      # 分冊: ファイル名の末尾が「開始コマ-終了コマ」
            if m: self.files.append((int(m.group(1)), int(m.group(2)), f))
            else: self.files.append((1, 10 ** 6, f))      # 1冊が1ファイル
        if len(self.files) > 1 and any(b == 10 ** 6 for a, b, f in self.files):
            # 範囲の付いていない分冊（ブラウザが付けた「〜 (1).pdf」「〜_1.pdf」など）は、名前の順につないで
            # ページ数から範囲を決める
            def order(f):
                b = os.path.basename(f); m1 = re.search(r' \((\d+)\)\.pdf$', b); m2 = re.search(r'_(\d+)\.pdf$', b)
                return (0, 0, b) if not (m1 or m2) else (1, int(m1.group(1)), b) if m1 else (2, int(m2.group(1)), b)
            fs = sorted({f for a, b, f in self.files}, key=order); self.files = []; a = 1
            for f in fs:
                r = subprocess.run(['pdfinfo', f], capture_output=True, text=True)
                m = re.search(r'^Pages:\s+(\d+)', r.stdout, re.M)
                if not m: continue
                n = int(m.group(1)); self.files.append((a, a + n - 1, f)); a += n
        self.cache = {}
    def page(self, fr, dpi):
        for a, b, f in self.files:
            if a <= fr <= b:
                key = (fr, dpi)
                if key not in self.cache:
                    out = os.path.join(self.tmp, f'r{fr}_{dpi}')
                    subprocess.run(['pdftoppm', '-f', str(fr - a + 1), '-l', str(fr - a + 1), '-r', str(dpi), '-jpeg', '-singlefile', f, out], check=True)
                    self.cache[key] = out + '.jpg'
                return self.cache[key]
        return None

def save_img(im, path):
    from PIL import ImageStat
    hsv = im.convert('HSV'); sat = ImageStat.Stat(hsv.split()[1]).mean[0]
    if sat < 25: im = im.convert('L')
    im.thumbnail((1400, 1800))
    im.save(path, quality=78)

def crop_fig(pdf, fr, W, H, box, path):
    from PIL import Image
    pth = pdf.page(fr, 100)
    if not pth: return False
    im = Image.open(pth); k = im.width / W
    x0, y0 = box['x'] * k, box['y'] * k
    x1, y1 = (box['x'] + box['w']) * k, min((box['y'] + box['h']) * k, 0.935 * im.height)
    if x1 - x0 < 40 or y1 - y0 < 40: return False
    save_img(im.crop((int(x0), int(y0), int(x1), int(y1))), path)
    return True

PALETTE = ['#7a2e2e', '#2e4a7a', '#2e6a4a', '#5a3e7a', '#7a5a2e', '#2e2e2e', '#4a6a7a', '#6a2e5a']

def make_cover(pdf, title, auth, series, path, report):
    from PIL import Image, ImageDraw, ImageFont, ImageStat
    color = PALETTE[int(hashlib.md5((series or auth or title).encode()).hexdigest(), 16) % len(PALETTE)]
    CW, CH = 1200, 1700
    def is_chart(ph):
        # 撮影用の色見本（カラーチャート）: 彩度の高い色がはっきり離れた色相で4つ以上、それぞれまとまった面積で写っている
        hsv = ph.convert('RGB').resize((120, 170)).convert('HSV'); cnt = [0] * 12
        for hh, ss, vv in hsv.getdata():
            if ss > 100 and vv > 80: cnt[hh * 12 // 256] += 1
        on = [c > 0.005 * 120 * 170 for c in cnt]
        return sum(1 for k in range(12) if on[k] and not on[k - 1]) >= 4 if not all(on) else False
    def grab(fr):
        pth = pdf.page(fr, 60) if pdf.files else None
        if not pth: return None
        im = Image.open(pth).convert('RGB'); w, h = im.size
        # 背景（撮影台）の色: 右上の隅。右側に色見本・グレースケールが並んで写っていると右上が撮影台にならないので、
        # 取れなければ左上の隅でもう一度。それでも取れなければ、撮影台の灰色に近い淡い色の表紙のために差の閾値を下げる
        for thr in (45, 25):
            for box in ((.92, .03, .99, .15), (.005, .01, .04, .06)):
                bg = ImageStat.Stat(im.crop((int(w * box[0]), int(h * box[1]), int(w * box[2]), int(h * box[3])))).mean
                ph = grab_bg(im, bg, thr)
                if ph is not None: return ph
        return None
    def grab_bg(im, bg, thr):
        w, h = im.size; px = im.load()
        def diff(x, y):
            c = px[x, y]; return sum(abs(c[i] - bg[i]) for i in range(3)) > thr
        ys = range(int(h * .08), int(h * .88), 6)
        cols = [sum(diff(x, y) for y in ys) / len(ys) > 0.7 for x in range(0, w)]
        runs = []; a = None
        for x, c in enumerate(cols + [False]):
            if c and a is None: a = x
            if not c and a is not None: runs.append((a, x)); a = None
        # 表紙の枠線など数列だけ背景に近い色の列があると、表紙が細切れになって縦横比で落ちる。
        # 切れ目が 6 列以内で、両側の列の平均色が近ければつなぐ（撮影台の暗い縁と表紙のように色が違えばつながない）
        def colmean(x):
            cs = [px[x, y] for y in ys]; return [sum(c[i] for c in cs) / len(cs) for i in range(3)]
        def merge(rs, by_color):
            out = []
            for r in [r for r in rs if r[1] - r[0] > 4]:      # 枠線そのもの（数列の濃い線）は捨ててから
                if out and r[0] - out[-1][1] <= 6:
                    if not by_color:
                        out[-1] = (out[-1][0], r[1]); continue
                    a0 = colmean(max(out[-1][1] - 3, out[-1][0])); b0 = colmean(min(r[0] + 3, r[1] - 1))
                    if sum(abs(a0[i] - b0[i]) for i in range(3)) < 40:
                        out[-1] = (out[-1][0], r[1]); continue
                out.append(r)
            return [r for r in out if r[1] - r[0] > w * .12]
        # 色でつないで取れなければ、色を見ずにつないでもう一度（枠と地の色が違う二色の表紙）
        for cand in (merge(runs, True), merge(runs, False)):
            for x0, x1 in cand:                                 # 左から順に。色見本が写っていれば飛ばす
                if x0 >= w * .6: break
                xs = range(x0 + 5, x1 - 5, 6)
                rows = [sum(diff(x, y) for x in xs) / len(xs) > 0.7 for y in range(int(h * .94))]
                ry = [y for y, c in enumerate(rows) if c]
                if ry:
                    y0, y1 = ry[0], ry[-1]
                    ar = (y1 - y0) / max(1, x1 - x0)
                    if 1.1 < ar < 1.8 and (x1 - x0) > w * .18:
                        c = im.crop((x0, y0, x1, y1))
                        if not is_chart(c): return c
        return None
    photo = None; pfr = 1
    for fr in (1, 2, 3):                # 1コマ目が色見本だけのことがある
        ph = grab(fr)
        if ph is None: break
        if is_chart(ph): continue
        photo = ph; pfr = fr; break
    cov = Image.new('RGB', (CW, CH), color)
    if photo:
        photo = photo.resize((CW, CH))
        cov.paste(photo, (0, 0)); report.append(f'表紙: {pfr}コマ目の写真＋書名の帯' + ('（1コマ目は色見本）' if pfr > 1 else ''))
    else:
        report.append('表紙: 写真が取れず文字だけ')
    d = ImageDraw.Draw(cov, 'RGBA')
    band_y = int(CH * .56) if photo else int(CH * .22)
    band_h = int(CH * .34) if photo else int(CH * .56)
    if photo:
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
        d.rectangle((0, band_y, CW, band_y + band_h), fill=(r, g, b, 225))
    def font(sz, idx=1):
        try: return ImageFont.truetype(CFG['font'], sz, index=idx)
        except Exception: return ImageFont.truetype(CFG['font'], sz)
    def wrap(text, f, maxw):
        out = ['']
        for tok in re.findall(r'\s+|[^\s・]+・?|・', text):      # 空白と「・」の後ろで折る。入らない語だけ字の途中で折る
            if d.textlength(out[-1] + tok, font=f) <= maxw: out[-1] += tok; continue
            if tok.strip() == '': out.append(''); continue
            if out[-1].strip(): out.append('')
            for ch in tok:
                if d.textlength(out[-1] + ch, font=f) > maxw: out.append(ch)
                else: out[-1] += ch
        return [x.strip() for x in out if x.strip()]
    main, sub = title, ''
    mm = re.match(r'^(.*?)([：:（(].*)$', title)
    if mm and len(mm.group(1)) >= 2: main, sub = mm.group(1), mm.group(2).strip('：:')
    for sz in (130, 116, 104, 92, 82, 72, 64):
        ft = font(sz); lines = wrap(main, ft, CW - 140)
        if len(lines) <= 3: break
    y = band_y + 60
    for ln in lines:
        d.text(((CW - d.textlength(ln, font=ft)) / 2, y), ln, font=ft, fill='white'); y += int(sz * 1.25)
    if sub:
        fs = font(46, 0)
        for ln in wrap(sub, fs, CW - 160)[:2]:
            d.text(((CW - d.textlength(ln, font=fs)) / 2, y), ln, font=fs, fill=(255, 255, 255, 230)); y += 60
    fa = font(52, 0)
    au = auth if len(auth) < 30 else auth[:29] + '…'
    d.text(((CW - d.textlength(au, font=fa)) / 2, band_y + band_h - 95), au, font=fa, fill='white')
    cov.save(path, quality=85)

# ---------------------------------------------------------------- メタデータ
ROLE = {'著': 'aut', '作': 'aut', '原作': 'aut', '共著': 'aut', '文': 'aut', '詩': 'aut', '編': 'edt', '編著': 'edt', '監修': 'edt', '編集': 'edt',
        '訳': 'trl', '編訳': 'trl', '共訳': 'trl', '訳編': 'trl', '訳・解説': 'trl', '画': 'ill', '絵': 'ill', '写真': 'pht'}

def kata2hira(s):
    return ''.join(chr(ord(c) - 0x60) if 'ァ' <= c <= 'ヶ' else c for c in s)

def file_as(name):
    n = re.sub(r'^([A-Za-z]\.\s*)+', '', name).strip()
    if re.fullmatch(r'[ァ-ヶー・＝=\s.]+', n):
        parts = [x for x in re.split(r'[・＝=\s]+', n) if x]
        if len(parts) >= 2: return kata2hira(parts[-1] + ' ' + ' '.join(parts[:-1]))
        return kata2hira(n)
    return None

def parse_people(auth):
    out = []
    for part in [x.strip() for x in auth.split(' / ') if x.strip()]:
        m = re.match(r'^(.*?)\s+([^\s]+)$', part)
        names, role = (m.group(1), m.group(2)) if m and m.group(2) in ROLE else (part, '著')
        for n in re.split(r'\s*[,，、]\s*', re.sub(r'\s*ほか$', '', names)):
            if n: out.append((n.strip(), ROLE.get(role, 'aut')))
    if out and not any(r == 'aut' for _, r in out):
        out[0] = (out[0][0], 'aut')
    return out

def series_of(title):
    m = re.match(r'^(.+?)\s+(?:第\s*)?([0-9０-９]+|[一二三四五六七八九十]+|上|中|下)\s*(?:巻|冊|部)?(?:\s+.*)?$', title)
    if not m: return None, None
    v = m.group(2)
    pos = {'上': 1, '中': 2, '下': 3}.get(v) or _kan2int(unicodedata.normalize('NFKC', v))
    return m.group(1).strip(), pos

# ---------------------------------------------------------------- HTML → EPUB
CSS = """html{writing-mode:vertical-rl;-epub-writing-mode:vertical-rl;-webkit-writing-mode:vertical-rl}
body{font-family:serif;line-height:1.8}
p{text-indent:1em;margin:0}
h1{font-size:1.35em;font-weight:bold;margin:0 0 0 2em}
h2{font-size:1.15em;font-weight:bold;margin:0 0 0 1.5em}
p.c{text-indent:0;padding-inline-start:3em;-webkit-padding-start:3em}
div.v{margin-block-end:1.2em;-webkit-margin-after:1.2em}
div.v p{text-indent:0}
div.sp p{text-indent:-1em;padding-inline-start:1em;-webkit-padding-start:1em}
span.spk{font-weight:bold}
div.sd p{text-indent:0;padding-inline-start:2.5em;-webkit-padding-start:2.5em;font-size:.92em;color:#333}
div.fm p{text-indent:0;margin-block-end:.4em;-webkit-margin-after:.4em}
div.hz p{text-indent:0;font-size:.85em}
div.fig{text-align:center;margin:1em 0}
div.fig img{max-width:100%;max-height:95vh}
p.q{text-indent:0;padding-inline-start:2em;-webkit-padding-start:2em;font-size:.95em}
div.colophon p{text-indent:0;font-size:.85em}
"""

def esc(s):
    s = html.escape(s, quote=False)
    return re.sub(r'(?<=[^\x00-\x7f])[!?]+|[!?]+(?=[^\x00-\x7f])', lambda m: m.group().replace('!', '！').replace('?', '？'), s)

def render(blocks, imgs):
    H = []
    for b in blocks:
        k = b['k']
        if k == 'H':
            render.n = getattr(render, 'n', 0) + 1
            H.append(f'<h{b["lv"]} id="s{render.n:03d}">{esc(b["s"])}</h{b["lv"]}>')   # 飛び先の名前は英数字に
        elif k == 'v': H.append('<div class="v"><p>' + '<br/>'.join(esc(x) for x in b['lines']) + '</p></div>')
        elif k == 'sp': H.append(f'<div class="sp"><p><span class="spk">{esc(b["spk"])}</span>　{esc(b["s"])}</p></div>')
        elif k == 'sd': H.append(f'<div class="sd"><p>{esc(b["s"])}</p></div>')
        elif k == 'hz': H.append(f'<div class="hz"><p>{esc(b["s"])}</p></div>')
        elif k == 'fm': H.append('<div class="fm">' + ''.join(f'<p>{esc(x)}</p>' for x in b['lines']) + '</div>')
        elif k == 'fig':
            if id(b) in imgs: H.append(f'<div class="fig"><img src="{imgs[id(b)]}" alt="図版"/></div>')
        elif k == 'raw': H.append(b['html'])
        else:
            c = f' class="{b["cls"]}"' if b.get('cls') in ('c', 'q') else ''
            H.append(f'<p{c}>{esc(b["s"])}</p>')
    return '\n'.join(H)

def build(pid, outdir, report):
    meta = next((l.rstrip('\n').split('\t') for l in open(CFG['books_tsv'], encoding='utf-8') if l.split('\t')[0] == pid), None)
    if meta is None: raise SystemExit(f'{pid}: 書誌の台帳に無い')
    _, title, auth, pub, yr = (meta + [''] * 5)[:5]
    P = book_pages(pid)
    allL = [l for p in P for l in p['L']]
    book = dict(jp=jp_ratio(allL) > 0.5, colen=colen_stats(P), speakers=set())
    if sum(1 for l in allL if l['v']) < len(allL) / 2:
        raise SystemExit(f'{pid} {title}: 横書きの本はまだ扱わない（md2epub.py を使う）')
    for p in P:
        p['A'], p['F'] = analyze(p['fr'], p['W'], p['H'], p['L'], p['F'], book)
    tp = [p for p in P if len(p['A']) >= 6]
    dp = sum(1 for p in tp if sum(1 for l in p['A'] if l['mode'] == 'd') > len(p['A']) / 2)
    book['drama'] = dp >= 0.25 * len(tp)
    if not book['drama']:                  # 戯曲のページが少ない本: 引用などの誤判定とみなして散文に戻す
        for p in P:
            for l in p['A']:
                if l['mode'] == 'd': l['mode'] = 'p'
    book['speakers'] = learn_speakers(P)
    modes = defaultdict(int)
    for p in P:
        for l in p['A']: modes[l['mode']] += 1
    report.append('行の種類 ' + ' '.join(f'{k}:{v}' for k, v in sorted(modes.items())) + (f' 役名{len(book["speakers"])}' if book['speakers'] else ''))
    B = build_blocks(P, book)
    tocfr = toc_frames(P)
    B = [b for b in B if b['fr'] > max(tocfr | {2})]   # 目次ページとそれより前（扉・書名の一覧）は見出し探しの邪魔なので外す（前付けは別に組む）
    B = headings(B, title, report)
    start = body_start(P, B, tocfr)
    # 前付け: 本文より前のコマ（1〜2コマ目の表紙・見返しと目次ページは除く）を行ごとに
    fm = []
    for p in P:
        if p['fr'] >= start: break
        if p['fr'] <= 2 or p['fr'] in tocfr: continue
        ls = [l['s'] for l in p['A'] if not (l['t'] == 'キャプション' and LABEL.match(l['s']))]
        if ls: fm.append(dict(k='fm', lines=ls, fr=p['fr']))
        for f in p['F']:
            if f.get('garbage') or f['w'] * f['h'] >= 0.06 * p['W'] * p['H']:   # 小さいのは蔵書印・バーコード
                fm.append(dict(k='fig', fr=p['fr'], box=f))
    body = [b for b in B if b['fr'] >= start]
    fh = next((i for i, b in enumerate(body) if b['k'] == 'H'), None)
    if fh is not None and 0 < fh <= 15:
        body.insert(0, body.pop(fh))        # 本文の頭の少し後に最初の見出し（人物表・題辞の後など）: 見出しを頭へ
    if not body or body[0]['k'] != 'H':
        body.insert(0, dict(k='H', lv=1, s='本文', fr=start))
    nh = sum(1 for b in body if b['k'] == 'H')
    report.append(f'本文はコマ{start}から・前付け{len(fm)}ページ・目次ページ{sorted(tocfr)}を除外・見出し{nh}')
    series, pos = series_of(title)
    people = parse_people(auth)
    if not any(r == 'trl' for _, r in people):          # 訳者が台帳に無い: 扉の「〜訳」の行から取る
        for b in fm:
            for x in b.get('lines', []):
                m = re.fullmatch(r'([一-鿿ぁ-んァ-ヶー・、\s]{2,30}?)\s*(共訳|訳)', x.strip())
                if m:
                    names = [n for n in re.split(r'[・、\s]+', m.group(1)) if n] if re.search(r'[一-鿿]', m.group(1)) else [m.group(1)]
                    people += [(n, 'trl') for n in names if 2 <= len(n) <= 8]
                    break
            if any(r == 'trl' for _, r in people): break
    auts = [n for n, r in people if r == 'aut']
    with tempfile.TemporaryDirectory() as T:
        pdf = Pdf(title, pid); pdf.tmp = T
        os.makedirs(f'{T}/img')
        imgs = {}; nf = 0
        Wd = {p['fr']: (p['W'], p['H']) for p in P}
        for b in fm + body:
            if b['k'] == 'fig':
                nf += 1; rel = f'img/f{b["fr"]:03d}_{nf}.jpg'
                if crop_fig(pdf, b['fr'], *Wd[b['fr']], b['box'], f'{T}/{rel}'): imgs[id(b)] = rel
        report.append(f'挿絵 {len(imgs)}枚' + ('' if pdf.files else '（書庫に PDF が無い）'))
        render.n = 0                      # 見出しの id は本ごとに s001 から
        doc = []
        if fm:
            doc.append('<h1 id="front">扉・前付け</h1>'); doc.append(render(fm, imgs))
        doc.append(render(body, imgs))
        doc.append('<h1 id="about">この電子版について</h1><div class="colophon">' +
                   f'<p>{esc(title)}　{esc(auth)}（{esc(pub)}, {esc(yr)}）</p>'
                   f'<p>国立国会図書館デジタルコレクション（個人送信）の印刷用PDFからOCR（NDLOCR-Lite）で作成。OCRの誤りを含む。</p>'
                   f'<p>https://dl.ndl.go.jp/pid/{pid}</p></div>')
        open(f'{T}/book.html', 'w', encoding='utf-8').write(
            '<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"/><title>%s</title></head><body>\n%s\n</body></html>' % (esc(title), '\n'.join(doc)))
        open(f'{T}/book.css', 'w', encoding='utf-8').write(CSS)
        make_cover(pdf, title, '・'.join(auts[:2]) or auth.split(' / ')[0], series, f'{T}/cover.jpg', report)
        md = {'title': title, 'lang': 'ja', 'date': str(yr), 'publisher': pub, 'identifier': f'urn:ndl:pid:{pid}',
              'page-progression-direction': 'rtl', 'cover-image': f'{T}/cover.jpg',
              'creator': [dict(role=r, text=n, **({'file-as': file_as(n)} if file_as(n) else {})) for n, r in people if r == 'aut'],
              'contributor': [dict(role=r, text=n) for n, r in people if r != 'aut']}
        if not md['contributor']: del md['contributor']
        if series and pos:
            md['belongs-to-collection'] = series; md['group-position'] = pos
        open(f'{T}/meta.yaml', 'w', encoding='utf-8').write('---\n' + json.dumps(md, ensure_ascii=False) + '\n---\n')
        out = os.path.join(outdir, re.sub(r'[\\/:*?"<>|]', '_', title) + '.epub')   # .md・旧 EPUB と同じファイル名
        subprocess.run(['pandoc', f'{T}/book.html', '-f', 'html', '-o', out, '--css', f'{T}/book.css',
                        '--metadata-file', f'{T}/meta.yaml', '--toc', '--toc-depth=2', '--split-level=2',
                        '--resource-path', T], check=True, cwd=T)
        fix_opf(out, series, pos)
    report.append(f'{os.path.getsize(out) // 1024}KB')
    return out

def fix_opf(path, series, pos):
    """calibre 形式のシリーズ情報も入れる（belongs-to-collection を読まないアプリ向け）"""
    if not series: return
    z = zipfile.ZipFile(path); items = [(i, z.read(i.filename)) for i in z.infolist()]; z.close()
    tmp = path + '.tmp'
    with zipfile.ZipFile(tmp, 'w') as w:
        for i, data in items:
            if i.filename.endswith('.opf'):
                s = data.decode()
                add = f'<meta name="calibre:series" content="{html.escape(series)}" />\n<meta name="calibre:series_index" content="{pos}" />\n'
                s = s.replace('</metadata>', add + '</metadata>', 1); data = s.encode()
            w.writestr(i, data, compress_type=zipfile.ZIP_STORED if i.filename == 'mimetype' else zipfile.ZIP_DEFLATED)
    os.replace(tmp, path)

def check(path):
    """出来た EPUB に透かしが残っていないか"""
    z = zipfile.ZipFile(path); hit = []
    for n in z.namelist():
        if n.endswith('.xhtml'):
            for m in wmark().finditer(z.read(n).decode('utf-8', 'replace')): hit.append((n, m.group()))
    return hit

if __name__ == '__main__':
    a = sys.argv[1:]
    cfg = a[a.index('--config') + 1] if '--config' in a else ('config.json' if os.path.exists('config.json') else None)
    if cfg: load_config(cfg)
    elif not os.environ.get('NDL_NO_CONFIG'):
        sys.exit('config.json が無い。config.example.json を写して書き換える（透かしの氏名・番号を忘れずに）')
    if not CFG['watermark_patterns']:
        print('注意: watermark_patterns が空。氏名・利用者番号の透かしが本文に残る', file=sys.stderr)
    outdir = a[a.index('--out') + 1] if '--out' in a else CFG['out_dir']
    os.makedirs(outdir, exist_ok=True)
    pids = [x for x in a if x.isdigit()]
    if '--list' in a: pids += open(a[a.index('--list') + 1]).read().split()
    n = dict(OK=0, SKIP=0, FAIL=0)
    for pid in pids:
        rep = []
        try:
            out = build(pid, outdir, rep)
            leak = check(out)
            if leak: rep.append(f'透かしが残っている: {leak[:3]}')
            print('OK', pid, out, *rep, sep='\n  ', flush=True); n['OK'] += 1
        except SystemExit as e:
            print('SKIP', pid, e, flush=True); n['SKIP'] += 1
        except Exception as e:
            import traceback
            print('FAIL', pid, repr(e), traceback.format_exc()[-600:], flush=True); n['FAIL'] += 1
    print(' '.join(f'{k} {v}' for k, v in n.items()))
