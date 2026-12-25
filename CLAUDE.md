# CLAUDE.md — ph-hazards

フィリピンの天気・災害の公開データを集めて残す収集器。このリポジトリは公開。
計画や判断のメモはここに置かない(手元の別ファイルにある)。トークンや各種 ID を直書きしない(Actions の secrets に入れる)。

## 決まり
- 有料の API・有料プランを足さない。
- 取得元は `docs/sources/<key>.md` に robots / 規約 / 取り方を書いてから向ける。status が approved 以外の物は取らない。
- 拒否(401 / 403 / 407 / 429 / challenge)は即停止 + `state/<key>.json` と手元の台帳に記録 + クールダウン(`collector/fetch.py`)。回避は書かない。
  5xx・通信断も同じ回の中でやり直さず、次に行ってよい時刻まで待つ。いつ行ってよいかの判定は `collector/due.py` だけに書く。
  GitHub の IP が拒否されたら、その取得元は止めたままにする。
- TLS の検証は切らない。PHIVOLCS は中間証明書を送ってこないので、公開されている中間証明書を
  `collector/certs/` に同梱している(GlobalSign の 2 枚。期限は 2028-11-21 と、もう 1 枚は `openssl x509 -enddate` で確認。切れる前に差し替える)。河川水位のホストも同じ事情。
- 個人名・連絡先は保存しない(今の取得元には含まれない)。
- 依存は標準ライブラリだけ(Actions で pip install しない)。

## 定期実行の例外
**収集の登録上の正は GitHub Actions(`.github/workflows/collect.yml`)。** 手元のマシンの停電・回線断に左右されないようにするため。
ただし GitHub の schedule は実測で 1 日 4〜7 回しか発火しないので、15 分間隔は Mac の予備(`scripts/fallback_collect.sh`、launchd、
予備専用 clone `~/Library/Application Support/ph-hazards-fallback`)が実質担っている。両方の役割と故障の抜け方は `docs/ops.md`。

- 予備は clone 本体に触らず、回ごとに一時の作業ツリーで収集 → 検証 → push する(`scripts/cycle.py`)。Actions と同時に取らないのは
  origin の `refs/collect/lease`(`scripts/lease.py`)。origin を確かめられなければ取りに行かない。
- **取得元や書き出すファイルを足すときは `collector/due.py` と `collector/verify.py` にも足す**(無いと commit の前に戻される)。
- `scripts/cycle.py`・`scripts/lease.py` を変えても予備には自動で入らない(clone で `git pull --ff-only`)。`collector/` と `db/` は自動で入る。

## 場所の名寄せと D1 への書き出し
- `vendor/psgc/` — PSGC の地域・州・市町(PyPI `psgc`、MIT)。四半期に 1 回差し替える。
- `places/` — 注意報の本文と地震の location を PSGC の市町コードに当てる。外れた名前は `places/aliases.json` に手で足す。
  注意報にだけ出る書き方は `"used_for": "advisories"` を付ける(付けないと地震の場所の付け方も変わり、過去の月を D1 へ送り直すことになる)。
- `db/schema.sql` — D1 のスキーマ。問い合わせは全部インデックスで引ける形にする(D1 の無料枠は走査した行数で数える)。
- `db/export.py` — **前回から変わった行だけ**の SQL を作る。月のファイルを丸ごと送らない(1 日 10 万行の上限を超える)。
  `plan()` が SQL を「単位」に区切る(表 1 つ、または地震の 1 か月)。単位は *全部送れたときだけ* manifest を進める最小のかたまり。
- `db/cache.py` — 変わっていないファイルの計算を省くキャッシュ。予備だけが使う(clone の `logs/export-cache/`、消してよい。`docs/ops.md` §11)。
  **送る SQL はキャッシュの有無で変わらない**のが決まり。`build()` に表や計算を足したら `tests/test_export_cache.py` で両方を比べる。
- `db/send.py` — その単位を D1 へ送る。下の決まりを守る。
- `db/verify_local.py` — 手元の SQLite でスキーマ・差分・削除の追従・問い合わせ計画を確かめる。
- `db/prsd_regions.json` — PSGC の地域(割れている地域は州)→ PRSD。`python3 -m db.prsd_regions data` で注意報から作り直す。

### D1 へ送るときの決まり(`db/send.py`)
- **送れた分だけ manifest を進める。** 途中で失敗したらそこで止めて 0 以外で終わる(Actions が赤くなる)。
  文は INSERT OR REPLACE か「範囲 DELETE → 入れ直し」なので、次の回が同じ単位を丸ごと送り直せばよい。
- **1 日の書き込み上限**は `state/d1-usage.json`(UTC の日付ごと)。数えるのは **API が返した `rows_written`**(索引の更新も入るので、送った行数より多い)。
  既定 6 万行。無料枠 10 万行は **アカウント全体で** もう 1 つのアプリと共有なので、残りは空けておく。
  上限に当たって止めるのは失敗ではない(0 で終わる)。上限の内側にさらに `--reserve`(既定 1 万)を空け、過去分の積み残しはそこまでで止める。
- **送る順**は「取得元ごとに データ本体 → その取得元の時刻(`source_status`)」、地震は直近 2 か月までを本体とし、続けて地区別の記録
  (`source_unit_status`)、後から足した表(`LATE_TABLES`: `advisory_details`・`cyclone_signal_status`・`cyclone_signal_parts`)、最後に過去分の地震(新しい月から)。新しいデータを過去分の積み残しで待たせない。
- **時刻は本体の後にだけ進める。** 取得元 → 表の対応は `db/export.py` の `SOURCE_TABLES`。本体の単位が 1 つでも失敗・予算切れなら、
  その取得元の時刻は送らない(`Unit.needs`)。取得元や表を足したらここにも足す(漏れは `tests/test_unit_status.py` が見つける)。
- **時刻は巻き戻さない。** 時刻の 2 表だけは INSERT OR REPLACE でなく、D1 の行より新しいか同じときだけ上書きする UPSERT。
  本体の表は、実行権の期限(`PH_HAZARDS_DEADLINE`)を過ぎた実行に書かせないことで守る。
- `source_unit_status` は **10 行(5 地区 × 2 種類)をいつも一緒に**送り、表も自分で作る。止めるスイッチは `D1_UNIT_STATUS=off`(`docs/ops.md` §12)。
  `LATE_TABLES` の表も同じ形で止まる(`D1_ADVISORY_DETAILS=off` / `D1_CYCLONE_SIGNAL_STATUS=off` / `D1_CYCLONE_SIGNAL_PARTS=off`。§13・§16)。
- 過去分の地震(13.5 万件)は 1 回 `--eq-rows`(既定 4000)行ずつ。日々の上限に当たるまで詰め、残りは翌日に回す。
- トークン・アカウント ID・データベース ID は出力しない。Actions の secrets は
  `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID` / `D1_DATABASE_ID`。1 つでも無ければ送信を飛ばして 0 で終わる(フォークでも動くように)。
- 手元から送るときは wrangler 経由(`--via wrangler --wrangler-bin … --wrangler-cwd …`)。場所は既定を持たない。

## 動かし方
    python3 -m unittest discover -s tests     # 実ページの切り抜きで解析を確認(通信なし)
    SKIP_SLOW=1 python3 -m unittest discover -s tests   # 止まり方の再現(tests/test_cycle.py、全体の時間の大半)を飛ばす。commit 前は全部流す
    python3 -m collector.run                  # 1 回分(各取得元の最小間隔を守る)
    python3 -m collector.run --only phivolcs-eq --force
    python3 -m collector.due                  # 取得元ごとに、いま取りに行ってよいか
    python3 -m collector.verify               # 収集が書いた物の検証(commit の前に自動でも走る)
    python3 -m db.verify_local data               # D1 へ送る内容を手元の SQLite で検証
    python3 -m db.send data --dry-run             # 今回送る単位を見るだけ
    python3 -m db.send data                       # D1 へ送る(secrets が無ければ何もしない)
    python3 -m scripts.report_places data/advisories
    python3 -m collector.backfill_eq          # 過去分の地震(1 回だけ。済んだ月は取らない)

## データ
- `data/earthquakes/YYYY-MM.csv` — event_id で上書き(速報→確報の差し替えに追従)
- `data/dams/YYYY.csv`、`data/flood_watch/YYYY.csv`
- `data/advisories/YYYY-MM.jsonl` — 雷雨注意報・豪雨警報の本文(市町名つき)。追記のみ
- `data/outlook/YYYY-MM.jsonl` — 地域別ページの週間予報(1 地域 × 1 発表で 1 行、追記のみ)。静的な欄は既定の州 1 つぶん、州別は `provinces`
- `data/river_levels/YYYY-MM.csv` — 河川水位(10 分値)。値が動いたときと 1 時間ごとだけ残す
- `data/volcano_alert/YYYY.csv` — 火山の警戒レベル(1 日 1 行)
- `data/tcb/YYYY-MM.jsonl` — 台風公報の本文(整えた物)。発令中のみ。構造化は `collector/tcb_parse.py`。
  シグナルの段階は本文に番号が無いので風速の範囲から決める。行が 0 でも「シグナルなし」とは限らない(`cyclone_signal_status`。docs/sources/pagasa-tcb.md)
- `data/hazard_susceptibility.csv` — 市町 × 層(洪水 100 年・土砂・高潮 SSA4)の危険度の面積率と区分。UP NOAH から非公開側で 1 回きりに作る派生物、ODbL(`.LICENSE`、docs/sources/noah.md)
- `state/<key>.json` — etag、最終取得、クールダウン、続けて失敗した数と次に行ってよい時刻。Actions には永続ディスクが無いのでコミットする。
  `last_ok` = 最後に**確認**できた時刻(304 を含む。ただし検証子を送っていて、対応するデータが手元にあるときだけ)、`last_changed` = 最後に**内容が変わった**時刻
- `state/pagasa-regional.json` の `units` — 地区 × 種類(`advisories` / `outlook`)の結果。`outcome` は `issued` / `explicit_empty` /
  `unreachable` / `unparseable` / `blocked`。後ろの 3 つでは `ok_at`・`item_count`・`active_ids` を**最後に確認できた値のまま残す**
  (確認できないことをゼロ件や解除にしない)。履歴はこのファイルの git 履歴で読む。D1 には最新の 1 行だけ
