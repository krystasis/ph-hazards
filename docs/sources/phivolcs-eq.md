# PHIVOLCS 地震情報 — ソース確認ゲート

| 項目 | 値 |
|---|---|
| key | `phivolcs-eq` |
| base_url | https://earthquake.phivolcs.dost.gov.ph/ |
| 想定層 | http |
| 暫定 tier | green |
| **status** | approved(収集のみ) |
| gate_reviewed_at | 2026-09-21 |
| gate_reviewed_by | Claude(実測)/ 開発者の最終確認待ち |

## robots.txt(実測日: 2026-09-21)
- 404(robots.txt 自体が無い)= 制限の明示なし。

## 利用規約(ToS)
- サイト上に自動取得を禁じる条項は見つけていない(未精査)。
- 知的財産法(RA 8293)176条: 政府著作物に著作権は無いが、**営利利用には当該機関の事前承認が要る**。
  営利で再利用する場合は、先に PHIVOLCS の承認を取る。

## 公式フィード / API
- 無い。当月の全件が 1 ページの静的 HTML(約 2.4MB、gzip あり)。

## bot検知の強度・サイト構造
- nginx。`ETag` と `Last-Modified` を返す → 条件付き GET で、変更が無ければ 304(本文なし)。
- 証明書の中間 CA(GlobalSign RSA OV SSL CA 2018)をサーバーが送ってこない。検証は切らず、中間証明書を同梱。
- 行 = 1 地震。1 列目のリンク先(速報ページ)のファイル名が ID になる。
  `2026_0921_0058_B1.html` = UTC 00:58 の地震の速報 1 版。同じ分に別の地震があると秒まで付く(`2026_0920_201041`)。
  `_B1` → `_B2` は版の差し替えなので、接尾辞を外した部分を event_id にして上書きする。
- M1.7 程度の小さな地震まで載る(USGS 系の世界版サイトとの違い)。

## 判断
- 15 分間隔(最小 14 分)。1 回 1 リクエスト。304 のときは転送量ほぼゼロ。
- 過去分(月別ページ)は未確認。取り込む前にこのファイルへ構造と間隔を追記する。

## 過去分(月別ページ)— 2026-09-21 追記
- `EQLatest-Monthly/<年>/<年>_<月名>.html`。2018-01 から先月まで、トップページからリンクされている。1 か月 0.5〜4MB。
- 構造は当月ページと同じで、同じ解析が通る(2018-01 と 2026-08 で実測)。
- **リンク先のファイル名は ID に使えない。** 2018-01 では 8 件の別々の地震が同じリンク(`2017_1231_1556_B1.html`)を共有していた。
  event_id は「発生時刻(分)+ 緯度 + 経度」から作る。
- ページは月の全件を載せているので、月ごとのファイルは毎回その内容で置き換える(訂正・削除に追従)。
  行数が 5% を超えて減ったら途中で切れたページとみなし、書かずに赤にする。
- 取り込みは `collector/backfill_eq.py` で 1 回だけ。月ごとに 1 リクエスト、20 秒空ける。済んだ月は二度と取らない。

## 基準点の町の当て方 — 2026-12-25 に全件を点検
「003 km N 07° W of Cordoba (Cebu)」の町を PSGC の市町に当てる(`places/eq_places.py`)。原則は注意報と同じで、
**読めない基準点は別の町に付けず、`city_code` を空にする**。

- 点検: 140,580 件・1,971 通りの書き方。当てた町の名前と州を文と比べ、さらに **震央から距離と方角を逆にたどった点**(取得元の基準点)を、
  当てた町の中心・正しい綴りで書かれた行の基準点と比べた。
- 見つけた誤りは 11 通り・106 件。原因は 2 つ。
  1. **州の位置の名前を町としても引いていた**(105 件)。町が読めないと州と同じ名前の町に付いた。`(Dinagat)` は州名(Dinagat Islands)と一致せず、町の Dinagat に付いた。
  2. 州が書き間違いのとき、近くの州の同じ名前の町から近い方を選んでいた(1 件、Looc)。

| 基準点 | 件数 | 前 | 後 |
|---|---|---|---|
| Loreto / San Jose / Cagdiano (Dinagat) | 56 / 17 / 7 | Dinagat | Loreto / San Jose / Cagdianao(Dinagat Islands) |
| Talim Island (Rizal) | 15 | Laguna の Rizal | 空(島は Binangonan と Cardona に分かれる) |
| Taal Volcano Island (San Nicolas / Talisay) (Batangas) | 4 | Batangas City | 空(2 つの町が書かれている) |
| Polilio (Quezon) | 2 | Quezon の Quezon | Polillo |
| Cordoba (Cebu) | 1 | Cebu City | Cordova |
| Loob (Batangas) | 1 | Batangas City | Lobo |
| Mahalpag (Leyte) | 1 | Leyte の Leyte | Mahaplag |
| Montalban (Rizal) | 1 | Laguna の Rizal | Rodriguez(旧名) |
| Looc (Oriental Mindoro) | 1 | Romblon の Looc | 空(基準点は Occidental Mindoro の Looc と同じだが、文だけでは決められない) |

- 正しいと確かめて変えなかった物: Baculin (Davao Oriental) 42 件 → Baganga(バランガイ。基準点は町の中心から約 15 km 南)、Bacon (Sorsogon) 6 件 → Sorsogon City(旧町)、
  州の書き間違い(Governor Generoso (Davao Occidental) など)と、Dinagat が Surigao del Norte だった頃の書き方。
- 過去の行は、変わった 106 行だけを D1 へ送った(docs/ops.md §15。2026-12-25 に送信済み)。
- `province_code` は変えていない。「(Dinagat)」「(Maguindanao)」のような短い・古い州名では空のまま。

### 「〜 City」と書かれた市 — 2026-12-25 に追加
`gazetteer.city()` は名前から「City」を落として引くので、書かれた州から遠い市・別の地域の市・同名の町がある市は当たらず、空になっていた。
地震の入口(`places/eq_places.py`)だけで、それで当たらず **「〜 City」「City Of 〜」と書かれていて、その名前の市が全国に 1 つだけのとき**はその市に当てる
(`named_city()`)。`gazetteer.city()` は変えていないので、注意報・台風・週間予報の名寄せは変わらない。

- 全 140,599 件の前後を比べ、変わったのは 9 件だけ(全部、空 → 市。当て先が変わった行・空になった行は 0)。過去の行はこの 9 行だけを送る(`db/eq_moved.json`)。

| 基準点 | 件数 | 後 | 逆算した基準点 |
|---|---|---|---|
| Zamboanga City / City Of Zamboanga (Zamboanga Del Sur) | 3 / 3 | City of Zamboanga | 6.90, 122.08(6 件とも 2 km 以内にそろう) |
| City Of Isabela (Basilan) | 2 | City of Isabela | 6.71, 121.98(PSGC の座標から 6.5 km) |
| City Of Santiago | 1 | City of Santiago | 16.70, 121.56(PSGC の座標から 2.8 km) |

- Zamboanga の基準点は PSGC の座標(7.16, 122.16。広い市域の中ほど)から約 30 km 南西にあるが、前から当たっていた州なしの「City Of Zamboanga」4 件の基準点と同じ場所。
- 同じ名前の市が 2 つあって州も無い「Naga City」「San Fernando City」は当てない。「Isabela (Basilan)」のように市と書かれていない名前もこれでは当てない。

### 分かっている外れ(2026-12-25、`city_code` は空のまま)
外れは 223 件(最初の点検の後は 232 件)。下は基準点の位置か名前から当て先の見当が付く主な物。足すと過去の行が変わるので、別の変更でまとめて足す(そのとき `db/eq_moved.json` も作る)。

| 書き方 | 件数 | 見当 |
|---|---|---|
| Senator Ninoy Aquino (Sultan Kudarat) | 47 | Sen. Ninoy Aquino(基準点は 13 km ずれる) |
| Bumbaran (Lanao Del Sur) | 21 | Amai Manabilang(改名後) |
| Licuan / Licuan (Abra) | 17 | Licuan-Baay |
| San Jose De Buenavista (Antique)(綴り違い 1 を含む) | 14 | San Jose |
| Banguingui (Sulu) | 10 | Tongkil(改名前の名前。PSGC のデータは Tongkil) |
| General Salipada K. Pendatun (Maguindanao Del Sur) | 9 | Gen. S.K. Pendatun |
| Hinoba | 6 | Hinoba-an(取得元の文が途中で切れている) |
| Pandan (Cataduanes) | 5 | Catanduanes の Pandan |
| City Of Ozamis / Ozamis City (Misamis Occidental) | 4 | City of Ozamiz |
| Parang (Maguindanao) | 4 | Maguindanao del Norte の Parang |
| San Isidro (Agusan Del Sur) | 4 | 不明(Trento の近く) |
