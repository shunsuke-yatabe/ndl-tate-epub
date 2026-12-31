# ndl-tate-epub

国立国会図書館の「個人向けデジタル化資料送信サービス」（個人送信）で読める**縦書きの本**を、
[NDLOCR-Lite](https://github.com/ndl-lab/ndlocr-lite) の OCR 結果から、電子書籍リーダーで読める EPUB にする変換器です。

*English summary: converts vertically typeset Japanese books from the National Diet Library's
individual digital transmission service into readable EPUB 3 (vertical writing), using the line
coordinates in NDLOCR-Lite's XML output. For personal reading only; the source material may not be redistributed.*

OCR の文字列をそのままつなぐのではなく、XML にある**行の座標**から組みます。そのため、次のことができます。

- 散文の段落、詩の行と連、戯曲の台詞（役名）とト書きを、ページごとに見分けて崩さずに残す
- 扉・前付けと本文の書き出しを分ける
- 目次から各章の頭に飛べるようにする（印刷目次の JSON があればそれに合わせる）
- 挿絵を印刷用 PDF から切り出して入れる
- 本の写真に書名の帯を重ねた表紙を付ける（色見本や枠線のある表紙にも対応）
- 著者・編者・訳者を分け、シリーズと巻数を入れる

仕組みの詳細と、しきい値を決めた経緯は [指示書.md](指示書.md) にあります。
コーディングエージェントに読ませて、別の言語や環境で作り直させることもできます。

## 大事なこと

- **作った EPUB は自分で読むためだけに使ってください。** 個人送信の資料は再配布できません。
- **印刷用 PDF の各ページには、利用者の氏名・利用者番号・日時の透かしが入っています。**
  OCR はこれも読み取るので、`config.json` の `watermark_patterns` に自分の氏名と利用者番号を正規表現で書いてください。
  - 日時の透かしは、設定しなくても消えます。
  - 出来上がった EPUB の本文に透かしが残っていると、本ごとに「透かしが残っている」と表示されます。
- 扱うのは縦書きの本だけです。横書きの本（数学・理工書など）は `SKIP` と表示して見送ります。

## 必要なもの

| もの | 用途 |
|---|---|
| Python 3.9 以上と Pillow（`pip install pillow`） | 本体 |
| [pandoc](https://pandoc.org/) 3 以上 | EPUB の書き出し |
| poppler（`pdftoppm`・`pdfinfo`） | PDF から画像を作る |
| 明朝体のフォント | 表紙の文字。macOS はヒラギノ明朝が既定。Linux では `font` に Noto Serif CJK などのパスを書く |
| [NDLOCR-Lite](https://github.com/ndl-lab/ndlocr-lite) | OCR（このリポジトリには含みません） |
| 任意: [Claude Code](https://docs.claude.com/en/docs/claude-code/overview)（`claude` コマンド） | 印刷目次を JSON に起こす `toc_build.py` だけが使う |

## 全体の流れ

```
個人送信で印刷用PDFを保存 → ページ画像にする → NDLOCR-Lite で XML → （任意）目次の JSON → EPUB
```

### 1. 印刷用 PDF を保存する

個人送信のビューアの「印刷」から PDF を保存します。一度に出せるコマ数に上限があるので、長い本は分けて保存します。
分けたときは、ファイル名の末尾を `_c001-100.pdf`・`_c101-200.pdf` のように「開始コマ-終了コマ」にしてください。
範囲の付いていない分冊（ブラウザが付けた `〜 (1).pdf` や `〜_1.pdf`）は、名前の順につないで、ページ数から範囲を決めます。

### 2. ページ画像にして OCR する

画像のファイル名の末尾をコマ番号にします（`c001.jpg` など）。NDLOCR-Lite の出力（`c001.xml`）も同じ名前になります。

```sh
PID=1234567; mkdir -p $PID/img $PID/out
for f in digidepo_${PID}_c*.pdf; do                       # 分冊ごとに、ファイル名の開始コマから番号を振る
  start=$(echo "$f" | sed -E 's/.*_c0*([0-9]+)-[0-9]+\.pdf/\1/')
  n=$(pdfinfo "$f" | awk '/^Pages/{print $2}')
  for ((i=1; i<=n; i++)); do
    pdftoppm -f $i -l $i -r 200 -jpeg -singlefile "$f" $(printf "%s/img/c%03d" $PID $((start+i-1)))
  done
done
ndlocr-lite --sourcedir $PID/img --output $PID/out        # モデルの指定は NDLOCR-Lite の README に従う
```

XML が無く、古い版の JSON 出力（`c001.json`）だけがある本も読めます。
ただし JSON には柱・ノンブル・図版の区別が無いので、版面の外の短い行を柱・ノンブルとして落とし、挿絵は入りません。

### 3. 設定ファイルと書誌の台帳を用意する

```sh
cp config.example.json config.json      # 置き場所と透かしを書き換える
cp books.example.tsv books.tsv          # PID<TAB>書名<TAB>著者欄<TAB>出版社<TAB>出版年
```

`books.tsv` の著者欄を「フランツ・カフカ 著 / 山田太郎 訳」の形にすると、著者と訳者が分かれます
（役割の語は 著・作・編・監修・訳・編訳・画・写真 などを見分けます）。
書名が「〇〇 第1」「〇〇 2」「〇〇 上」のように空白のあとに巻数で終わっていれば、シリーズ名と巻数を EPUB に入れます。

`config.json` の項目:

| 項目 | 意味 | 例 |
|---|---|---|
| `ocr_dir` | OCR 結果を置いた場所 | `~/ndl/ocr` |
| `ocr_glob` | `ocr_dir` から XML への相対パス。`{pid}` が PID に置き換わる | `{pid}/out/*.xml` |
| `pdf_dir` | 印刷用 PDF を置いた場所 | `~/ndl/pdf` |
| `pdf_glob` | `pdf_dir` から PDF への相対パス（`**` 可） | `**/*{pid}*.pdf` |
| `books_tsv` | 書誌の台帳 | `books.tsv` |
| `toc_dir` | 印刷目次の JSON を置く場所 | `_toc` |
| `out_dir` | EPUB の出力先 | `epub` |
| `font` | 表紙に使う明朝体のフォント | `/System/Library/Fonts/ヒラギノ明朝 ProN.ttc` |
| `watermark_patterns` | 透かしの氏名・利用者番号（正規表現のリスト） | `["山田\\s*太郎", "A1234567"]` |

### 4. （任意）印刷目次を JSON に起こす

```sh
./toc_build.py 1234567 --show     # 目次ページの切り出しだけ確かめる（claude を呼ばない）
./toc_build.py 1234567            # toc_dir/<書名>.json を作る
```

OCR から目次ページを探し、ヘッドレスの Claude Code（`claude -p`）に項目と頁番号を JSON で返させます。
JSON が無くても EPUB は作れます。その場合は本文の章番号（「第一章」「一」など）の並びで見出しを立てます。

### 5. EPUB を作る

```sh
./ndl_tate_epub.py 1234567 2345678              # PID を並べる
./ndl_tate_epub.py --list pids.txt              # 1行1PID のファイルから
./ndl_tate_epub.py 1234567 --config my.json --out ~/Books   # 設定ファイルと出力先を指定
```

出力は `out_dir/<書名>.epub` です。本ごとに次のような報告が出て、最後に `OK n SKIP n FAIL n` が出ます。

```
OK
  1234567
  epub/変身.epub
  行の種類 d:0 h:12 p:2034 v:40            ← 行数。d 台詞 / h 横組み / p 散文 / v 詩（戯曲なら役名の数も出る）
  目次 24項目中 22件を本文で見つけて見出しにした
  本文はコマ7から・前付け3ページ・目次ページ[5, 6]を除外・見出し22
  挿絵 3枚
  表紙: 1コマ目の写真＋書名の帯
  812KB
```

印刷用 PDF が無くても本文は作れます。その場合、挿絵は入らず、表紙は文字だけになります。

## 試してから流す

全冊を流す前に、性質の違う本（詩集・戯曲集・挿絵の多い本・普通の散文）を数冊作り、実際にリーダーで開いて確かめてください。
見るところは、段落の切れ目、詩の行、台詞の役名、章への飛び先、挿絵、表紙です。
しきい値の意味と、外れたときの直し方は [指示書.md](指示書.md) の §3 と §5 にあります。

## できないこと・苦手なこと

- 横書きの本（数学・理工書など）は見送ります
- OCR の誤字はそのまま残ります（直しません）。ルビは本文から落とします
- 目次の項目が本文に見つからなければ、その見出しは立ちません（報告に「目次 n項目中 m件」と出ます）
- 判定はしきい値によるので、本によっては散文が詩に、台詞が散文になることがあります。直し方は指示書.md の §5

## ライセンス

MIT License（[LICENSE](LICENSE)）。対象はこのリポジトリのコードと文書だけです。変換する資料の権利とは関係ありません。
