#!/usr/bin/env python3
"""toc_build.py — 印刷された目次ページを、ヘッドレスの Claude Code に JSON へ起こさせる（任意）

usage: toc_build.py PID [PID ...] [--config config.json] [--model sonnet] [--show] [--force]
  1) OCR の XML から目次ページ（「目次」の行から続く、点線・頁番号の多いページ）を探して文字列にする
  2) `claude -p` に渡して [{"t": 見出し, "p": 頁, "lv": 1|2}] を返させる
  3) toc_dir/<書名>.json に保存（ndl_tate_epub.py がこれを見て見出しを立てる）
--show は切り出した文字列を表示するだけ（claude を呼ばない）。
目次の JSON が無くても ndl_tate_epub.py は動く（本文の章番号の並びで見出しを立てる）。
"""
import json, os, re, subprocess, sys, glob
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ndl_tate_epub as E

PROMPT = """以下は、日本語の本の「目次」ページを OCR した文字列です（点線・頁番号・誤字・改行の乱れが混ざっています）。
この本の目次の項目を、順番どおりに JSON だけで返してください。説明やコードブロックは不要です。

形式: [{"t": "見出し", "p": 頁番号(整数。漢数字はアラビア数字に。読めなければ null), "lv": 1 か 2}]

- t は目次に書かれている見出しの文字列。頁番号・点線は除く。章番号（第一章、1、I など）は見出しの一部として残す。
- OCR の明らかな誤字は直してよい（本文の見出しと突き合わせるので、原文の表記に近く）。
- lv: 部・章など大きな区切りは 1、その下の節は 2。区別がなければすべて 1。
- 目次でない部分（奥付・凡例の文・本文の書き出し）は含めない。
- 目次が読み取れない場合は [] を返す。

---
{TEXT}
"""

def toc_text(pid, limit=7000):
    P = E.book_pages(pid)
    fr = sorted(E.toc_frames(P))
    out = ''
    for p in P:
        if p['fr'] in fr:
            out += '\n'.join(l['s'] for l in p['L']) + '\n'
    return out[:limit]

def ask(text, model):
    r = subprocess.run(['claude', '-p', '--model', model, PROMPT.replace('{TEXT}', text)],
                       capture_output=True, text=True, timeout=600)
    m = re.search(r'\[.*\]', r.stdout.strip(), re.S)
    if not m: raise RuntimeError('JSON が返らなかった: ' + r.stdout[:200])
    return json.loads(m.group())

def main():
    a = sys.argv[1:]
    cfg = a[a.index('--config') + 1] if '--config' in a else 'config.json'
    E.load_config(cfg)
    model = a[a.index('--model') + 1] if '--model' in a else 'sonnet'
    show, force = '--show' in a, '--force' in a
    os.makedirs(E.CFG['toc_dir'], exist_ok=True)
    titles = {l.split('\t')[0]: l.split('\t')[1] for l in open(E.CFG['books_tsv'], encoding='utf-8') if '\t' in l}
    for pid in [x for x in a if x.isdigit()]:
        title = titles.get(pid)
        if not title: print(f'台帳に無い {pid}'); continue
        out = os.path.join(E.CFG['toc_dir'], title + '.json')
        if os.path.exists(out) and not force and not show:
            print(f'作成済み {title}'); continue
        t = toc_text(pid)
        if show: print(f'===== {title} ({len(t)}字)\n{t[:1500]}'); continue
        if not t:
            json.dump({'entries': [], 'note': '目次ページが見つからない'}, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            print(f'目次なし {title}'); continue
        try: e = ask(t, model)
        except Exception as ex: print(f'失敗 {title}: {ex}'); continue
        json.dump({'entries': e, 'model': model}, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        print(f'{len(e):3d}項目 {title}')

if __name__ == '__main__':
    main()
