# PAGASA 地域別ページ(豪雨警報・雷雨注意報)— ソース確認ゲート

| 項目 | 値 |
|---|---|
| key | `pagasa-regional` |
| base_url | https://www.pagasa.dost.gov.ph/regional-forecast/{ncrprsd,nlprsd,slprsd,visprsd,minprsd} |
| 想定層 | http |
| 暫定 tier | green |
| **status** | approved(収集のみ) |
| gate_reviewed_at | 2026-09-21 |
| gate_reviewed_by | Claude(実測)/ 開発者の最終確認待ち |

## robots.txt / 規約
- robots.txt は 404。知的財産法176条(営利利用は事前承認)。

## サイト構造
- 静的 HTML。`<div id="rainfalls">` に豪雨警報、`<div id="thunderstorms">` に雷雨の Advisory / Watch / Information。
  1 件 = 内側の `<div>` 1 つ。本文に対象の州と市町名が列挙される(例: `Bulacan (Meycauayan, Marilao, and Obando)`)。
- 発令なしのときは "As of today, there is no Heavy Rainfall Warning Issued." の 1 文。
  **確かめてあるのは大雨の欄だけ**(2026-09-21 の NCR の実物)。雷雨の欄が「なし」のときの実物は手元に無い(下の「判定」)。
- 「Issued at」の書式が地域で少し違う(コロンの有無、曜日の有無)。どちらも解析できる。
- 2026-09-21 の実測: 9:34 発令の注意報が 10:10 の取得時点で載っていた。注意報の有効時間は 2〜3 時間。

## 判断
- 15 分間隔(最小 14 分)。1 回 5 リクエスト、間を 2 秒空ける。条件付き GET は効かない(動的ページ)。
- 市町名の PSGC への名寄せはサイト側でやる。ここでは本文をそのまま残す。

## 判定(地区 × 種類ごとの結果)— 2026-12-24
`collector/pagasa_regional.py` の `read`。1 地区の失敗で残りの地区を止めない(拒否だけは同じホストなので残りにも行かない)。
始める地区は回ごとに 1 つずらす。5xx・通信断の待ち時間も地区ごと。

| outcome | いつ |
|---|---|
| `issued` | 雷雨と大雨の両方の欄を読めて、どちらかに発表がある |
| `explicit_empty` | 両方の欄があり、どちらも中身が「なし」と言い切る文だけ |
| `unparseable` | 欄が無い / 途中で切れている / **空で「なし」の文も無い** / 本文があるのに読めない / 発表時刻が読めない |
| `unreachable` | 通信断・5xx・404 など。`note` に `HTTP 503` のような短い理由 |
| `blocked` | 403・429・challenge など |

- 取得元全体の `last_ok` は、1 回の中で 5 地区とも `issued` か `explicit_empty` だったときだけ進む。週間予報の失敗では止めない。
- `unparseable` でも読めた発表は `data/advisories` に残す(途中で切れた欄の分だけは残さない。切れた本文が別の発表に見えるため)。
- **確認済み(2026-12-24、ブラウザで 5 地区のページのソースを見た)**: 雷雨の発表が無い地区(その時は ncrprsd と nlprsd)の雷雨の欄は
  `<div>As of today, there is no Thunderstorm Advisory Issued.</div>` の 1 文で、空ではない。大雨の欄は従来どおり
  "As of today, there is no Heavy Rainfall Warning Issued."。テストの「なし」の文はこの実物と同じ。
- 出典の URL は地区から決まる(`BASE` + 地区)。データの行には持たせていない。
- 訂正(同じ番号の出し直し)は本文が違うので別の id になる。`active_ids` から古い id が消え、本体の行は残る。

## 追記: 週間予報(Extended Weather Outlook)— 2026-09-26
- **同じページ・同じ取得から読む**(リクエストは増やさない)。`collector/pagasa_regional.py` の `parse_outlook`。
- 欄の形: 「Extended Weather Outlook」の見出しの後に `Issued at: 09:00 AM, 26 September, 2026`(月の後にカンマがある。
  空白・カンマの有無・「September 26」の順・「Sept」の略記も読む)、続いて `<div class="outlook-item">` が 5 つ
  (曜日 / `<span class="low">25&deg</span>` `<span class="high">33&deg</span>` / Wind Speed / Direction / Coastal Condition、
  空の様子は `<img title="…">`)。
- **静的な欄はその PRSD の既定の州 1 つぶんだけ**。2026-09-26 の実物では NCR = Metro Manila、NL = Ilocos Norte、
  SL = Albay、VIS = Cebu、MIN = Zamboanga City。州を選ぶとページの JS が `let regional = {...}` の州別データで欄を書き換える
  (州の outlook の先頭は 24 時間予報で、残り 5 日が欄に並ぶ)。同じ PRSD でも州で値が大きく違う
  (同じ日に Ilocos Norte 24–32°、Benguet 16–25°)。
- 残し方: `data/outlook/YYYY-MM.jsonl` に 1 地域 × 1 発表で 1 行(追記のみ、`id = <region>:<issued_at>` で重複を落とす)。
  `days` が静的な欄(D1 の `regional_outlook` に入るのはこれだけ)、`provinces` が州別データ
  (`{州のコード: {name, days: [[tmin, tmax, wind, direction, coastal], …]}}`、コードは取得元の表記のまま)。
  州別は D1 の `province_outlook` に入る(発表ごとに全部。`db/export.py` の `outlook_place` で名前を PSGC に当てる:
  Metro Manila → NCR の地域コード `1300000000`、「〜 City」→ その市自身の市コード、それ以外 → 州のコード。
  「, Davao Region」のような後ろの地域名は、市を探す範囲の手がかりにだけ使う)。
- **当たらない名前(D1 に送らない)**: 2026-09-26 の 87 件中 1 件 — `Metro Davao, Davao Region`(minprsd)。
  Davao City 1 市なのか周辺を含むのかが取得元から読めないので、当て推量で市に付けていない。増えたらここに足す。
- 欄が無い・読めないときは記録して続ける(注意報の取得は失敗にしない)。状態の note に「週間予報 n/5」が出る。
- 2026-09-26 の実測: 5 ページとも 09:00 AM 発表、Saturday〜Wednesday の 5 日。

## 本文の読み方(`places/advisory_places.py`)— 2026-12-25
2026-09-21〜12-24 の実物 4,189 件で確かめた。本文は書き換えず、読んだ結果だけを D1 の列に出す。

| 題 | 本文 | 出し方 |
|---|---|---|
| Thunderstorm Watch | MORE LIKELY(全件) | `advisory_cities.status` = watch、`advisory_details.likelihood` = more |
| Thunderstorm Information | LESS LIKELY(全件)。**警報ではない** | status は watch のまま(既存の読み手を壊さない)、likelihood = less。本文に MORE LIKELY が 1 つでもあれば(その文の場所を読めなくても)less にしない |
| Heavy Rainfall Warning | 段階の行(`Orange Warning: …` / `YELLOW WARNING LEVEL: …`)と、別の町を挙げる「Meanwhile, …」の文 | 段階の行の町は status = expected(起きているとは書かれていない)、段階は `levels_json`。「Meanwhile」だけの町に段階は無い。FINAL でないのに段階を読み切れなければ、`advisory_details` の行を**作らない**(下) |
| Rainfall Advisory | 強さは light to moderate 〜 moderate to heavy | 町ごとの強さを `rains_json`(番号)、本文の語を `rain_words_json` |

- NCR の雨の発表は「Light to moderate rains **affecting** Quezon(…)」「**expect** light to moderate rains **over** …」と書く(is / are が無い)。
- 「The above conditions …」は直前の文の強さを引き継ぐ。段階の行の直後など、引き継ぐ文が無ければ空。
- 「Greater Metro Manila Area(Metro Manila, Bulacan, Rizal, Laguna and Cavite)」は NCR の Watch と Information の全件がこの書き方。
  括弧の中の州を 1 つずつ全域として読む。括弧の無い GMMA は範囲を決めつけない(外れとして残す)。
- 州の位置に「〜City」「City of 〜」と書かれた名前は、**同じ名前の州より先に市として引く**(`Gazetteer.named_city`。`#CotabatoCity` は独立市の
  Cotabato City で、`#Cotabato` / `#NorthCotabato` は州)。市が 1 つに決まらなければ外れに残す(`#SamarCity` を Samar 州の全域にしない)。
- **読めない名前は外れに残す**(どれも実物では 0 件。別の場所に付けない・全域に広げない): 省かれた州名と島の名前(`#Davao`・`#Panay`)、
  一部を表す語の付いた州(`portions of #Cebu`・`northern #Cebu`)、括弧の中の、親の州に無い町(その州に属する独立市だけは認める。`_CITY_IN_PROVINCE`)。
- 取得元のひな形の差し込み漏れ(`{EXPECTED INTENSITY} rains`・`{YELLOW HAZARD}`)がまれにある。地名は読み、強さは空にする。
- 場所が 1 つも付かないのは、終わりの知らせ(FINAL)と、地名の書かれていない発表だけ。
- **段階を読み切れない大雨警報**(`levels_unread`): 題が Heavy Rainfall Warning で FINAL でないのに、段階の付いた町が 1 つも無いか、本文が言う警報の色に
  読めた段階より重い物がある発表。`advisory_details` の行を作らないので、サイトは「まだ読んでいない」として題と本文の判定に戻る。実物では 0 件。
  段階の行は「色 + (Heavy) Rainfall(任意)+ Warning + Level(任意)+ `:` か `-`」を読む(Rainfall の入る形と `-` は実物ではまだ見ていない)。

### 分かっている事(直していない)— 2026-12-25
- **州が全域で名指しされた発表では、その州の独立市に町の行が付かない**。PSGC では独立市が州の外にあるため。実物で 482 本・16 市:
  Angeles・Olongapo・Lucena・Iloilo City・Cebu City・Lapu-Lapu・Mandaue・Tacloban・Isabela City・Cagayan de Oro・Iligan・General Santos・Baguio・Butuan・Puerto Princesa・Bacolod。
- PAGASA は括弧の中ではこれらの市を州の町として書くので、州名だけなら市も含むと読むのが自然(書き方からの推定。公式の説明では未確認)。
  サイト側は独立市のページに「州が名指しされ、市は別に書かれていない」と出している。D1 を直接読むときは欠けている。
- 足すと決めても、**Davao City・Zamboanga City・Cotabato City の 3 市は足してはいけない**(いつも `#DavaoCity` のように単独で書かれ、州の括弧の中には 0 回)。
- BARMM の Special Geographic Area の 8 町は、本文に一度も名指しされない。元の町や North Cotabato の全域から推測して付けていない。

### 過去の発表を埋める(未実行。1 回きり、実行は持ち主の判断)
2026-12-25 の再解析より前の発表は、`advisory_cities` と `advisory_summary` が**古い解析のまま D1 に残る**(差分送信は送信位置より新しい行だけ送る)。
`advisory_details` は新しい表なので全件入る。そのため過去の 1,003 件では、明細(`levels_json` / `rains_json` / `whole_json`)と町の行が食い違う
(大半は町の行に町が足りない。94 件は、`#CotabatoCity` を Cotabato 州の全域と読んで付けた町が余っている)。
発令中の発表には関係しない(2026-12-25 より後の発表は新しい解析で入る)。過去の発表のページで町をそろえたいときだけ、次で埋める。

- 送るのは差分だけ: 町の行 17,754(増える町 17,479 + 状態を直す町 275)+ 消す町の行 1,155 + 町が変わる発表の要約 1,003
  (2026-12-24T03:41Z までに送った分の実測。町の数は差し引き +16,324)。
- **減る町・状態の変わる町があれば何も送らずに止まる。例外は 1 つだけ**: 市が単独で名指しされ(`#CotabatoCity`)、前の版が同じ名前の州の全域と
  読んでいた発表の、その州の町(`misread`)。消す町は主キーで DELETE し、状態は新しい読み取りに直す。ほかの州の町が 1 つでも減れば止まる。
- `rows_written` の見込みは索引込みで 4〜5.5 万(未計測。消す行も数える)。1 日の枠をほかと分け合うので、**2 日以上に分ける**(既定は 1 回 2 万まで)。
  この分は `state/d1-usage.json` に数えられない。送る日は、その日の `rows_written` と合わせて無料枠 10 万(アカウント全体)に収まるかを先に見る。

1. 再解析のコードが main に入り、定期の送信が 1 回通った後に、手元の clone を最新にする。
2. 数を見る(通信しない・何も書かない): `python3 -m db.backfill_advisories data`。
   件数が上と大きく違う、または「想定外なので止める」と出たら送らない。
3. 1 日目: `python3 -m db.backfill_advisories data --until <手順 1 の送信の時刻(UTC の ISO)> --send`
   (資格情報は `db.send` と同じ環境変数、または `--via wrangler …`)。最後に出る「続きは --start N」を控える。
4. 翌日(UTC)から: 同じ `--until` に `--start N` を付けて、「全部送った」と出るまで。途中で失敗しても、同じ番号からやり直してよい。
5. 確かめる: `SELECT SUM(n_towns) FROM advisory_summary WHERE issued_at < '2026-12-24T12:00'` を手順 3 の前と終わった後に 1 回ずつ引き、
   増えた数が手順 2 で出た「町の数は差し引き」の数と同じ(読み取りは発表の数だけ)。
