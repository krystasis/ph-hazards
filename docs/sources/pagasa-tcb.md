# PAGASA 台風公報 — ソース確認ゲート

| 項目 | 値 |
|---|---|
| key | `pagasa-tcb` |
| base_url | https://www.pagasa.dost.gov.ph/tropical-cyclone/severe-weather-bulletin |
| 想定層 | http |
| 暫定 tier | green |
| **status** | approved(収集のみ) |
| gate_reviewed_at | 2026-09-21 |
| gate_reviewed_by | Claude(実測)/ 開発者の最終確認待ち |

## サイト構造
- 静的 HTML。発令なしのときは "No Active Tropical Cyclone within the Philippine Area of Responsibility"。
- 発令が終わった後しばらく(1 週間)は、ページが過去の PDF の一覧(「TCB#1_queenie.pdf」…)だけになる。公報の題・発表時刻が無いので
  本文として保存しない(`tcb_parse.not_bulletin`。「発令なし」と同じ扱いで、`last_note` に理由を足す)。2026-09-27〜30 に 2 行誤って入れ、消した。
- 発令中は台風ごとのタブ(`tab-pane`)。1 タブ = 1 公報。2026-09-24〜27 の Typhoon "Queenie"(14 公報)で実物を見た。
  中身は題(「Typhoon "Queenie"」)→ 発表時刻「Issued at 11:00 am, 27 September 2026」→「(Valid for broadcast until the next advisory
  to be issued at 5:00 PM today)」→ 全部大文字の見出し → HAZARDS AFFECTING LAND AREAS / COASTAL WATERS / TRACK AND INTENSITY OUTLOOK
  → 「Location of Eye/center」「Movement」「Strength」「Forecast Position」「Wind Signal」の欄 → 定型の注意文 → 過去の PDF の一覧。
- ページには HTML コメントでふさいだ部分がある(「TOS」ボタン、「Tropical Cyclone: ALERT」、有効時刻の行の 2 つ目、ページ送り)。
  参考: コミュニティ製の解析器(github.com/edwardguevarra/bagyo-api は PSGC コード付き JSON)。

## 残し方(`collector/pagasa_tcb.py`、`data/tcb/YYYY-MM.jsonl`)
- 本文は **文言を変えずに** 整えて残す: HTML コメントを消してから文字にする。過去の PDF の一覧から後ろは落とす
  (公報が同じでも一覧だけ伸びるので、残すと同じ公報が 2 行になる)。
- `sha` = 整えた本文の sha256 の先頭 16 桁。**2026-09-27 より前に入った行(Queenie の分)は、`collector/tcb_clean.py` で
  本文だけ整え、sha は最初に入れたときの物のまま**(D1 の `cyclone_bulletins` と sha で突き合わせられるように)。
  整えた本文が同じ行は最初の 1 行だけ残した(18 行 → 14 行。4 行は過去の PDF の一覧が伸びただけの重複)。
  取り直した公報が古い sha の行と重ならないよう、収集は追記の前に本文そのものでも比べる。
- D1 の `cyclone_bulletins` は追記だけの表なので、整える前の本文と重複 4 行が残っている(sha は jsonl と同じ)。

## 構造化(`collector/tcb_parse.py` → D1 の `cyclone_advisories` / `cyclone_signals`、`db/export.py`)
- 公報 1 つにつき `cyclone_advisories` 1 行: name / category / issued_at / next_advisory_at(「today / tomorrow」は発表日から)/
  headline / par_status / 中心の緯度経度 / movement / 最大風速・最大瞬間風速(km/h)/ 陸・沿岸の本文 / 予報位置(JSON)。
  本文に無い値は NULL(作らない)。本文が同じ公報は先に取れた行の sha を使う。
- `par_status`(上から順に最初に当たった物):
  1. 中心の位置の文に「(OUTSIDE PAR)」、または見出しに「EXITED / HAS LEFT」→ 見出しか進路の見通しに「expected / forecast / likely /
     about to enter」があれば `entering`、無ければ `outside`
  2. 見出しに「ABOUT TO EXIT / EXITING / ABOUT TO LEAVE / LEAVING」→ `exiting`
  3. 中心の位置の文がある → `inside`(PAGASA は領域の外の位置に必ず「(OUTSIDE PAR)」を付ける)
  4. それ以外 → `unknown`
- 予報位置の `outside_par` は、その行に「(OUTSIDE PAR)」があるかどうか。
- Queenie の実物で取れた物: 14 公報すべてで name / category / issued_at / next_advisory_at / 見出し / 中心 / 動き / 風速 / 予報位置。
  2026-09-24 23:00 の公報は経度が「132. °E」と書かれている(132.0 として読む)。2026-09-26 11:00 の公報は陸の欄に沿岸の文が
  そのまま入っている(PAGASA 側の書き間違い。直さずに残す)。

### シグナル(`cyclone_signals` / `cyclone_signal_status`)
Queenie は全公報が「No Tropical Cyclone Wind Signal」。初めてシグナルが出たのは 2026-10 の Rosal(17 公報のうち 16、10-20 11:00〜10-24 05:00)で、
読み方はこの実物で確かめた(`tests/fixtures/pagasa_tcb_rosal_signals.txt`)。
- 実物の欄の並び: 「(Areas with TCWS)」→ 段ごとに「Tropical Cyclone Wind Signal no.」「Affected Areas」、Luzon / Visayas / Mindanao と地域
  (無い島は「-」)、「Meteorological Condition」(風速の範囲)、「Impact of the Wind」「Precautionary Measures」「What To Do」。強い段が先。
- **見出しに段階の番号が無い**(「no.」で切れる)。番号は画像で出ていて、本文にするときにタグごと落ちたと見られるが、元の HTML を残していないので未確認。
- 段階は次の順で決め、どれで決めたかを `basis` に残す:
  1. `printed` — 本文の番号(「TCWS No. 3」など。実物ではまだ見ていない)。風速から決めた段階と食い違えば、その段は読まない
  2. `image` — 見出しの画像の src / alt / title の番号(「tcws_2」など。**推測に備えた物で未確認**)。同じく食い違えば読まない。「tcws-2x」のような解像度は番号としない
  3. `wind_range` — 風速の範囲。PAGASA の定義(1: 39–61、2: 62–88、3: 89–117、4: 118–184、5: 185 以上 km/h)と両端が一致するときだけ。
     「greater than 62 km/h and up to 88 km/h」は 62–88 と読む。一致しなければ段階なし(近い段階に寄せない)
- これからの公報は、番号の無い見出しの前後のタグを `signal_html`(段ごとに 1 つ)として jsonl に残す。本文と `sha` には混ぜない。
  **次にシグナルが出たら、これで番号の出し方を確かめる。**
- `cyclone_signal_status`(1 公報 1 行)が、行が 0 のときの「シグナルなし」と「読めない」を分ける: `none`(欄の全体が「No Tropical Cyclone Wind Signal」の 1 文だけ。
  後ろに付いてよいのは in effect / hoisted / at this time と句点だけで、「in effect over Visayas」や次の文があれば `unreadable`)/ `read` /
  `partial`(読めない段か、場所に当たらない名前がある)/ `unreadable`。**「シグナルなし」と言ってよいのは `none` だけ。**
- 見張り(`collector/run.py`): 新しい公報でシグナルの行が読めたら「[pagasa-tcb] ★ シグナル N 行を解析…」、読み切れなければ
  「★ シグナルの欄を読み切れない公報 N 件」が出る。前者は**初めての回だけ**、後者は**台風ごとに初めての回だけ**
  その実行が 0 以外で終わり、`state/pagasa-tcb.json` の `signals_seen_first`(時刻)/ `signals_unread_first`({台風の名前: 時刻})に残る(以後は緑)。
- 地域は括弧の外のコンマと「and」「including」で区切る(「the northern and central portions of」の and は区切らない)。
  - 州名 → `province`(Metro Manila は province_code に地域コード 1300000000。province_outlook と同じ)
  - 「the northern portion of X (Town1, Town2)」→ X の `portion` の行 + 括弧の中の町ごとに `city` の行(X の中で市町コードを当てる)
  - 「the rest of X」→ X の `portion` の行。意味は「X のうち、より高い段階に名前が出ていない町すべて」
  - 「Babuyan Islands」「Polillo Islands」などの島々 → 属する州の `portion`(`ISLAND_GROUPS` に手で持つ)。Babuyan Islands は 1 つの町(Calayan)に
    収まるので `city_code` も付ける(`ISLAND_TOWNS`。Fuga だけは Aparri)。括弧の中の「Babuyan Is.」「Camiguin Is.」などは `places/aliases.json`
  - 「The rest of Babuyan Islands」→ `portion` で **`province_code` は空**(州の残り全部ではない。下の「the rest of」の決まりに掛けない)
  - 「mainland Cagayan」→ `province`(Calayan も含む形になる。実物では Babuyan Islands がいつも同じか強い段階で一緒に出ている)
  - 州でない名前 → 全国で一意な市町なら `city`。当たらなければ `portion` でコードは空
- 括弧の付いた州の一部は、括弧の中の市町を `cyclone_signal_parts` にも置く(下)。
- 市町ページでの段階 = その公報の「city_code が一致する行」「province_code が一致する `province` の行」
  「province_code が一致し area が "the rest of" で始まる `portion` の行」の signal の最大。
  それ以外の `portion` の行(括弧の無い「the southern portion of X」など)は「州の一部に発令」としてだけ出せる。

### 括弧の中の町(`cyclone_signal_parts`、2026-12-25 追加)
`cyclone_signals` だけでは、「the northern portion of Cagayan (Santa Ana, Gonzaga)」の町(その一部の町)と、「Polillo Islands and General Nakar」の
General Nakar(別に書かれた町)が区別できない。括弧の付いた `portion` の行ごとに 1 行、同じ (sha, signal, area) で
`towns_json`(括弧の中の市町コード)と `closed` を持つ。

保存してある 33 公報のうち、シグナルの出た 16 公報(Rosal だけ)で数えた。括弧は 36 個(違う文は 13 通り)で、全部「<方角> portion(s) of X (…)」の後ろ:

| 書き方 | 数 | 例 | closed |
|---|---|---|---|
| 州の一部 + 町の名前だけの列 | 26 | `the northern portion of Apayao (Calanasan, Luna, Santa Marcela, Flora, Pudtol)` | 1 |
| 島々の一部 + 島の名前の列 | 10 | `the northeastern portion of Babuyan Islands (Babuyan Is.)` | 0 |
| 括弧の中に including / particularly / such as / etc など | 0 | (見ていない) | 0 |
| 括弧の無い州の一部 | 0 | (見ていない) | 行なし |

ほかに括弧の無い「Babuyan Islands」4、「The rest of Babuyan Islands」7(行なし)。「including」は括弧の外に 3 回(`Cagayan including Babuyan Islands` が 2、
`… (…, Lasam) including Babuyan Islands` が 1)で、後ろの島々は別の行になる。「the rest of <州>」と「Polillo Islands」は、シグナルの欄の実物には無い。

**PAGASA が「括弧の町で全部」と明記した文は、保存した本文の中に無い。** 全部と読むのは次からの推定で、台風 1 つの実物しか無い:
- 同じ「the northeastern portion of Isabela」に、8 町の公報と 6 町の公報がある。範囲を決めているのは方角の語でなく括弧の列。
- 17 町まで省かずに並べている。「northern portion of Cagayan」の 17 町は、北から順に並べた町(別に書かれた Calayan を除く)の先頭 17 とちょうど同じ。
  Ilocos Norte の 9 町と Apayao の 5 町も、北側の町が抜けずに並ぶ(PSGC の代表点で比べた)。
- 例だと示す語が 1 つも無い。

`closed = 1` の条件(`tcb_parse._listed` と `read_signals`。1 つでも外れたら 0):
- 親が「<方角> portion(s) of <州>」(島々・「the rest of」・Metro Manila ではない)
- 括弧の中の名前が全部、その州の町(か、近くの独立市)の名前とそのまま一致する。綴りの近さで当てた物、島の名前、隣の州の同名の町は外す。
  例を示す語は町の名前に当たらないので、ここで外れる
- 括弧の中に括弧が無い。同じ段に同じ書き方の一部が 2 回出ていない
- 公報の全部が読めている(`cyclone_signal_status` が `read`)

読み手の決まり: **行が無い・`closed = 0` は「分からない」**。`closed = 1` で `towns_json` に無い町だけを「この一部に入らない」と言ってよい。
次の台風の公報で例を示す書き方や、括弧に無い町が後で同じ一部と書かれる例を見たら、条件を見直す。

## 判断
- 30 分間隔(最小 29 分)。公報の発表は 3〜6 時間ごと。
