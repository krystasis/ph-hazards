# USGS 地震 GeoJSON フィード(照合用)— ソース確認ゲート

| 項目 | 値 |
|---|---|
| key | `usgs-eq` |
| base_url | https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/ |
| 提供者 | 米国地質調査所(USGS) |
| 役割 | **照合**(PHIVOLCS の地震記録と突き合わせる。件数・規模・警報の元にしない) |
| 想定層 | http |
| 暫定 tier | green |
| **status** | **review(未承認。取らない)** |
| gate_reviewed_at | 2026-12-23 |
| gate_reviewed_by | Claude(文書の確認のみ。フィード本体は未取得)/ 持ち主の承認待ち |

## 利用条件(確認できた事実)
- USGS が作成したデータと情報は米国のパブリックドメイン。適切なクレジットを求めている(例 "Credit: U.S. Geological Survey")。[1]
- サイトの全部がパブリックドメインではない。第三者の素材は権利者の物で、通常は表示がある。USGS のロゴ(identifier)は商標。[1]
- 自動処理は、検索 API ではなくリアルタイムの GeoJSON フィードを使うよう案内されている。[3]
- 認証は要らない(仕様書に鍵の記載が無い)。[2]
- 解釈: 保存・再配布・商用利用は、USGS 作成の記録については妨げる条項を見つけていない。フィードには他機関が寄与した記録も入る
  (`net` / `sources`)。**他機関の記録の扱いは未確認**なので、寄与機関の欄を消さずに残す。

## robots.txt(2026-12-23)
- https://earthquake.usgs.gov/robots.txt は 404 = 制限の明示なし。

## 頻度と更新
- 7 日以内の GeoJSON フィードは 1 分、30 日のフィードは 15 分のキャッシュ。[2][4] 1 分より短く取りに行っても新しい物は来ない。
- 米国外の地震は、載るまで平均およそ 20 分。[4]
- 429 を返す制限が 2022 年に入ったという告知がある。数値の上限は書かれていない。**告知の本文は 503 で開けず、検索結果の要旨だけで見た。**[5]
- 案は「直近 1 時間(`all_hour`)を 5 分ごとに 1 本、初回と 55 分以上空いた後だけ直近 1 日(`all_day`)を 1 回」。1 日 288 本以下で、
  1 分のキャッシュ間隔より十分に長い。
- ただし既存の実行の周期は 15 分なので、そこに載せれば**実際は 15 分ごと(1 日 96 本前後)**になる。照合に即時性は要らないので、
  新しいスケジュールは作らず 15 分に相乗りするのを勧める。
- **この案の弱点(推測。承認後に測る):** フィードの窓が発生時刻で決まるなら、直近 1 時間のフィードでは、載るのが 1 時間より遅れた地震と、
  発生から 1 時間を過ぎた後の改訂を取りこぼす。改訂履歴を残す目的なら、直近 1 日を 6 時間ごとに 1 回足すのが素直。採否は持ち主の判断。

## 形式(仕様書の記載)[2][6]
- `FeatureCollection`。座標は 経度・緯度・深さ(km)の順。`time` / `updated` は UTC のミリ秒。
- `id` は代表の ID、`ids` は同じ地震に結び付いた ID の一覧。代表が替わることがあり得るので、`ids` のどれかが共通なら同じ地震とみなす。
- `status` は人の確認を経たか。
- `tsunami` は「海域の大きな地震なら 1、それ以外は 0」("This flag is set to "1" for large events in oceanic regions and "0" otherwise.")。[6]
  **津波の有無や警報ではない。`tsunami_flag` として保存しても、警報・注意の表示・通知に使わない。照合の表にも出さない。**

## 残し方(実装済み・合成データで試験済み・未登録)
- `collector/usgs_eq.py` → `data/usgs_eq/YYYY-MM.csv`。1 行 = 1 版。`updated_utc` が進むか中身が変わった版だけ足す。`changed` に変わった欄。
  同じ版の再送と、手元より古い版は足さない。月はフィリピン時間(PHIVOLCS のファイルに合わせる)。
- 範囲は緯度 1〜23 度、経度 116〜131 度。PHIVOLCS の 2018〜2026 年の震央(緯度 1.73〜21.98 度、経度は外れ値を除き 118〜129 度)に余白を足した。
- 数値の欠測は空文字。0 にしない。ID・発生時刻・更新時刻・震央のどれかが無い物は使わず、件数を記録に出す。
- フィードから消えた(取り消された)地震は、消えたことだけでは分からない。**取り消しの追い方は未対応。**
- `run()` はこの文書の status が `approved` で始まらなければ、通信も state の更新もせずに止まる(`collector/gate.py`)。`collector/run.py` には登録していない。

## 照合(`collector/eq_match.py` → `data/eq_crosscheck/YYYY-MM.csv`)
- **仮説: 時刻差 90 秒以内かつ距離 50 km 以内。精度は未測定。**
- USGS の地震 1 つにつき 1 行。`matched`(互いに唯一の候補)/ `hold`(どちらかの側に候補が複数。近い方を選ばない)/ `unmatched`(候補なし)/
  `pending`(PHIVOLCS の記録がまだその時刻に届いていない)。
- 双方の ID・時刻・位置・規模、時刻差、距離、規模の差、USGS の版の数、使ったしきい値を残す。版の中身は `data/usgs_eq/`、PHIVOLCS 側の版は `bulletin` と git の履歴。
- PHIVOLCS の表の時刻は分まで。ファイル名に秒がある行(2018〜2026 年の 140,482 行のうち 4,679 行)では、4,671 行で表の分と一致し、
  秒は切り捨てだった。分までの記録は「その 1 分間のどこか」として差を測る(中に入れば 0 秒)。
- **`data/earthquakes/` は書き換えない。USGS の記録を件数に足さない。規模・警報を上書きしない。** D1 には送らない。
- USGS に無いことは「誤報」を意味しない(USGS は小さな地震を載せないことが多い)。逆も同じ。

### 仮説の測り方(承認後)
1. 7 日以上ためる。件数が 50 に満たなければ延ばす(1 週間の M4 以上は PHIVOLCS で 10〜20 件ほど)。
2. `python3 -m collector.eq_match`、`python3 -m scripts.eval_eq_match`(どちらも通信なし)。しきい値ごとの一致・保留・不一致と、
   時刻をずらした照合による「偶然の一致」の目安が出る。
3. `hold` の全件と `matched` の 20 件を人が見る。誤った一致が 1 件でもあれば、しきい値を狭めて測り直す。
4. 結果(件数・期間・採ったしきい値)をこのファイルに書く。

## 出典表記(案)
- "Earthquake cross-check data: U.S. Geological Survey (USGS)." ロゴは使わない。USGS が推奨・保証しているように見せない。

## 障害時・停止・既存への影響
- 403 / 429 / challenge は `collector/fetch.py` の決まりどおり停止と記録。5xx・通信断は次の周期まで待つ。形が違う応答は例外にし、`last_ok` を進めない。
- 止め方: この文書の status を `hold` に戻す(次の回から通信しない)、または `SOURCES` から外す。既存の取得元には影響しない。
- 照合は別ファイルなので、消しても既存の表示・件数は変わらない。
- `state/usgs-eq.json` ができると、`db/export.py` が `state/*.json` を全部読むため **D1 の `source_status` に 1 行増える**。試用中に
  D1 へ何も送らないなら、統合時に除外が要る。

## 未確認の点
- フィード本体の実物(取っていない)。`fetch()` が付ける `Accept: text/html` で JSON が返るか。1 回の大きさ。
- 運用方針のページ(https://earthquake.usgs.gov/earthquakes/feed/policy.php、仕様書からのリンク先)は 404 で読めなかった。
- 429 の数値の上限、他機関が寄与した記録の権利。

## 持ち主に判断してほしい点
1. 照合用としての取得を承認するか(承認するなら status を書き換える)。
2. 周期: 既存の 15 分に相乗りか、5 分の別枠か。直近 1 日を 6 時間ごとに足すか。
3. 試用中、D1 の `source_status` に行が増えるのを許すか。

## 読んだ URL(2026-12-23)
- [1] https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits
- [2] https://earthquake.usgs.gov/earthquakes/feed/v1.0/geojson.php
- [3] https://earthquake.usgs.gov/fdsnws/event/1/
- [4] https://www.usgs.gov/faqs/how-quickly-earthquake-information-posted-usgs-website-and-sent-out-earthquake-notification
- [5] https://geohazards.usgs.gov/pipermail/realtime-feeds/2022-January/000028.html(503。検索結果の要旨のみ)
- [6] https://earthquake.usgs.gov/data/comcat/data-eventterms.php
