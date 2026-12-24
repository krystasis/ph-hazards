# NASA GPM IMERG Early(衛星推定雨量の履歴)— ソース確認ゲート

| 項目 | 値 |
|---|---|
| key | `nasa-imerg` |
| base_url | 未定(GES DISC か PPS のどちらか。下の比較) |
| 提供者 | NASA(GPM。配布は GES DISC と PPS) |
| 役割 | **推定**(衛星からの推定雨量の履歴。雨量計の観測でも警報でもない) |
| 想定層 | 非公開側の別環境で切り出す |
| 暫定 tier | yellow(認証が要る) |
| **status** | **review(未承認。取らない)** |
| gate_reviewed_at | 2026-12-23 |
| gate_reviewed_by | Claude(文書の確認のみ。データは未取得)/ 持ち主の承認待ち |

## 利用条件(確認できた事実)
- GPM / TRMM のデータは全レベルが自由に使える("GPM and TRMM data are freely available at all levels")。使うときは出典を示す。[1]
- GPM の方針のページは商用利用に触れていない。[1] AWS の登録簿では IMERG Early の License が CC BY 4.0。[2]
- NASA Earthdata の利用指針のページは **403 で読めなかった**。別の経路では追っていない。**商用利用の可否の原文は未確認**とする。

## 認証
- PPS(準リアルタイムの GeoTIFF): 使う前にメールアドレスの登録が要る。[3][4]
- AWS にある写しは Controlled Access で、GES DISC の一時的な鍵が要る。[2]
- GES DISC から直接取るときの Earthdata Login の要否を明記した公式ページは読めていない。上の事実と公式フォーラムの案内(検索結果の要旨)から、
  **要ると見込む(推測)。**
- Earthdata のトークンは 60 日で切れ、同時に 2 つまで。[5]

### 鍵の置き場(登録するなら)
- 公開リポジトリのファイル・ログ・コミットには置かない。登録したメールアドレスは PPS では認証そのものになり得るので、同じ扱いにする。

| 置き場 | 評価 |
|---|---|
| **非公開側の実行環境の秘密の保管場所(推奨)** | ECMWF と同じ切り出し環境にまとめられる。公開側に鍵が要らない |
| このリポジトリの Actions の secrets | 外からのプルリクエストには渡らないが、公開リポジトリの収集に認証つきの取得元が混ざる。60 日ごとの更新の失敗が収集全体の赤になる |
| 認証なしの写しを探す | しない(出所と条件があいまいになる) |

## 形式と更新
- Early は観測からおよそ 4 時間後。[6][7] 実際の遅れの分布は未測定。Late は約 14 時間、Final は数か月。[6]
- 半時間ごと、0.1 度。[3][8] 版は V07。

| | GES DISC(`GPM_3IMERGHHE`) | PPS の GIS 版 |
|---|---|---|
| 形式 | HDF5(検索結果の要旨。実物は未確認) | GeoTIFF(2 バイト)+ WorldFile を zip に入れた物 [3][4] |
| 単位 | 降水強度 mm/h [8] | 積算 mm の 10 倍の整数(30 分・3 時間・1 日)[3] |
| 認証 | Earthdata Login(見込み) | メール登録 |
| 標準ライブラリで読めるか | 現実的でない | 非圧縮か Deflate の TIFF なら読める見込み。圧縮方式は未確認 |

- **単位の罠:** HDF5 は強度(mm/h)、GIS 版は積算(mm × 10)。半時間の積算 = 強度 × 0.5。取り違えると 2 倍・5 倍・10 倍ずれる。
- 欠測値は資料で食い違う(GIS 版は 29999、別の製品は -9999.9。どちらも検索結果の要旨)。**実物の見出しで確かめるまで未確認。**
- 60 度より低い緯度では赤外の推定も使う。[6] フィリピンはこの範囲に入る。

### 選択肢
- **推奨: PPS の GIS 版(30 分)を非公開側で切り出す。** 3 時間・24 時間は、欠けた区間を数えるために 30 分の物から自分で足す(出来合いの集計では欠けが見えない)。
- まず過去 24 時間だけを持つ。履歴の取り直しは別に承認を取る。

### 量の見積もり(計算値。実測ではない)
- 全球 0.1 度 = 3600 × 1800。2 バイトで約 13 MB / 枚(圧縮前)。48 枚 / 日で圧縮前 約 620 MB。
- 切り出し後(緯度 4〜22 度・経度 116〜128 度 = 180 × 120 = 21,600 点): 2 バイト整数で約 43 KB / 枚、約 2 MB / 日。

## 使い方の決まり
- 「衛星からの推定」と、対象の時間帯・遅れを必ず書く。**現在の雨や警報には転用しない。** 雨が無い・安全、とは書かない。
- 欠測は null。0 mm と区別する。集計には欠けた区間の数を付ける。
- Early は後から作り直されることがある前提で版を残す(作り直しの頻度は未確認)。Early・Late・Final を 1 つの列に混ぜない。

## 出典表記(案)
- "Satellite precipitation estimates: NASA GPM IMERG Early Run V07 (NASA/GSFC)." とデータの DOI https://doi.org/10.5067/GPM/IMERG/3B-HH-E/07 、参照日。
  PPS の GIS 版を使うなら、その版の DOI に替える(1 日の物は 10.25966/nqpb-cf56。[4] 30 分の物は未確認)。

## robots.txt(2026-12-23)
- gpm.nasa.gov は管理・検索などの画面だけを禁止、待ち時間の指定なし。データの配信口(GES DISC / PPS)の robots は未確認。

## 頻度・障害時・停止・既存への影響
- 頻度の上限の数値は見つけていない。案は 30 分ごとに新しい 1 枚だけ、または 3 時間ごとに 6 枚まとめて。同時 1 接続。
- 401 / 403 / 429 は停止と記録。認証が切れたら人が更新する。自動で登録し直さない。
- 止め方: 切り出しのジョブを止め、静的ファイルを外し、トークンを失効させる。公開側の収集・D1 には影響しない。

## 未確認の点
- 商用利用の原文、直接取得の認証、HDF5 と GeoTIFF の実物(欠測値・圧縮・並び)、頻度の上限、遅れの分布、作り直しの頻度。

## 持ち主に判断してほしい点
1. 登録(PPS か Earthdata)をするか。登録は持ち主本人が行う。
2. 広告などの収入があるサイトで使ってよいか、NASA 側の原文を持ち主が読むか問い合わせるか。
3. 鍵を非公開側だけに置く方針でよいか。

## 読んだ URL(2026-12-23)
- [1] https://gpm.nasa.gov/data/policy
- [2] https://registry.opendata.aws/nasa-gpm3imerghhe
- [3] https://gpm.nasa.gov/data/directory/imerg-early-run-pps-near-real-time-gis
- [4] https://pps.gsfc.nasa.gov/Documents/V07/doi/3IMERGHH_EARLY_GIS_1DAY_V07.html
- [5] https://urs.earthdata.nasa.gov/documentation/for_users/user_token
- [6] https://gpm.nasa.gov/data/imerg
- [7] https://gpm.nasa.gov/resources/faq/what-determines-latency-imerg
- [8] https://gpm.nasa.gov/data/faq
- 403: https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/data-use-guidance
