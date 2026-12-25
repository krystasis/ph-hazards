-- D1(SQLite)のスキーマ。すべての問い合わせがインデックスで引けることを前提にする
-- (D1 の無料枠は「走査した行数」で数える。全件走査が 1 本あるだけで 1 日の上限に届く)。

CREATE TABLE IF NOT EXISTS earthquakes (
  event_id      TEXT PRIMARY KEY,        -- 発生時刻(分)+ 緯度 + 経度
  occurred_at   TEXT NOT NULL,           -- ISO 8601、+08:00
  lat           REAL, lon REAL, depth_km REAL, mag REAL,
  location      TEXT NOT NULL,           -- 取得元の表記そのまま
  city_code     TEXT,                    -- 基準点の市町(震央の市町ではない)
  province_code TEXT,
  distance_km   INTEGER,
  bearing       TEXT,
  row_hash      TEXT NOT NULL            -- 内容が変わった行だけ書くための目印
);
CREATE INDEX IF NOT EXISTS eq_city_time ON earthquakes (city_code, occurred_at DESC);
CREATE INDEX IF NOT EXISTS eq_prov_time ON earthquakes (province_code, occurred_at DESC);
CREATE INDEX IF NOT EXISTS eq_time      ON earthquakes (occurred_at DESC);

-- 市町ごとの集計。ページはここを 1 行読む(13 万件を数え直さない)。
CREATE TABLE IF NOT EXISTS city_quake_stats (
  city_code TEXT PRIMARY KEY,
  total INTEGER NOT NULL, m4_plus INTEGER NOT NULL,
  max_mag REAL, max_mag_at TEXT, first_at TEXT, last_at TEXT
);

CREATE TABLE IF NOT EXISTS advisories (
  id         TEXT PRIMARY KEY,
  region     TEXT NOT NULL,              -- ncrprsd / nlprsd / slprsd / visprsd / minprsd
  kind       TEXT NOT NULL,              -- thunderstorm / rainfall
  title      TEXT NOT NULL,
  number     TEXT,
  issued_at  TEXT,
  expires_at TEXT,                       -- 本文の「within the next 2 hours」などから。読めなければ issued_at + 3 時間
  text       TEXT NOT NULL,              -- 公式の文言。書き換えない
  first_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS adv_expires ON advisories (expires_at);

CREATE TABLE IF NOT EXISTS advisory_cities (
  advisory_id TEXT NOT NULL,
  city_code   TEXT NOT NULL,
  status      TEXT NOT NULL,             -- watch / expected / occurring。「可能性は低い」の発表も watch(advisory_details.likelihood で見分ける)
  expires_at  TEXT,                      -- advisories と同じ値。市町ページが結合なしで「発令中」を引くため
  PRIMARY KEY (city_code, advisory_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS advc_city_expires ON advisory_cities (city_code, expires_at DESC);

CREATE TABLE IF NOT EXISTS dam_levels (
  dam TEXT NOT NULL, obs_date TEXT NOT NULL, obs_time TEXT,
  rwl_m REAL, dev_24h_m REAL, nhwl_m REAL, dev_nhwl_m REAL, rule_curve_m REAL, dev_rule_curve_m REAL,
  gates TEXT, gate_opening_m TEXT, inflow_cms TEXT, outflow_cms TEXT,
  PRIMARY KEY (dam, obs_date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS flood_watch (
  date_pht TEXT NOT NULL, sub_basin TEXT NOT NULL, status TEXT NOT NULL,
  PRIMARY KEY (sub_basin, date_pht)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS river_levels (
  station_code TEXT NOT NULL, time_pht TEXT NOT NULL, station TEXT NOT NULL,
  wl_m REAL, flag TEXT, alert_m REAL, alarm_m REAL, critical_m REAL,
  PRIMARY KEY (station_code, time_pht)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS volcano_alert (
  volcano TEXT NOT NULL, date_pht TEXT NOT NULL, alert_level INTEGER NOT NULL,
  PRIMARY KEY (volcano, date_pht)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cyclone_bulletins (
  sha TEXT PRIMARY KEY, fetched_utc TEXT NOT NULL, text TEXT NOT NULL
);

-- 取得元ごとの鮮度。ページの「○時○分現在」と、外形監視が読む。
-- その取得元のデータ本体が全部送れた後にだけ進む。古い実行が遅れて着いても last_fetch は戻らない(db/export.py)。
CREATE TABLE IF NOT EXISTS source_status (
  source TEXT PRIMARY KEY, last_ok TEXT, last_fetch TEXT, note TEXT
) WITHOUT ROWID;

-- 地区 × 種類ごとの確認記録(いまは pagasa-regional の 5 地区 × advisories / outlook)。最新の 1 行だけ。履歴は state/<key>.json の git 履歴。
-- outcome: issued = 発表あり / explicit_empty = ページが「発表なし」と明示 / unreachable = 取得不能 / unparseable = 解析不能 / blocked = 拒否。
--   後ろの 3 つのとき ok_at・item_count・active_json は**最後に確認できた値**のまま(ゼロ件・解除という意味ではない)。
-- 時刻は UTC の ISO 8601。1 度も確認できていなければ ok_at は ''、item_count と active_json は NULL。
-- active_json は ok_at の時点でページに載っていた発表の id の JSON 配列。advisories.id と同じ値(outlook は '<region>:<issued_at>' 1 つ)。
-- 出典の URL は https://www.pagasa.dost.gov.ph/regional-forecast/<unit>。
-- この表だけは、送信の単位が自分で CREATE する(db/export.py の UNIT_STATUS_DDL と同じ形に保つ。理由と切り戻しは docs/ops.md §12)。
CREATE TABLE IF NOT EXISTS source_unit_status (
  source TEXT NOT NULL, unit TEXT NOT NULL, product TEXT NOT NULL, outcome TEXT NOT NULL,
  checked_at TEXT NOT NULL, ok_at TEXT NOT NULL, item_count INTEGER, active_json TEXT, note TEXT,
  PRIMARY KEY (source, unit, product)
) WITHOUT ROWID;

-- 市町ごとの地震の頻度(50 km 圏、ベースレート)。「予知」ではなく「この土地はどれくらい揺れる場所か」。
-- 完全性の都合で M3.0 以上だけを数える(M1〜2 は年によって取りこぼしが違う)。
CREATE TABLE IF NOT EXISTS city_quake_rates (
  city_code      TEXT PRIMARY KEY,
  radius_km      INTEGER NOT NULL,
  since          TEXT NOT NULL,           -- 数え始めの日
  until_         TEXT NOT NULL,           -- 数え終わりの日
  years          REAL NOT NULL,
  n_m3           INTEGER NOT NULL,
  n_m4           INTEGER NOT NULL,
  n_m5           INTEGER NOT NULL,
  m4_per_year    REAL NOT NULL,
  p30_m4         REAL NOT NULL,           -- 30 日以内に M4.0+ が 1 回以上ある確率(ポアソン近似、0..1)
  p365_m4        REAL NOT NULL,
  last_m4_at     TEXT,                    -- 最後の M4.0+ の発生時刻
  last_m5_at     TEXT,
  m4_by_year     TEXT NOT NULL            -- JSON {"2018": n, …}(傾向の折れ線用)
) WITHOUT ROWID;

-- M5.5 以上だけの小さな写し(2018 年〜、数百行)。「直近に大きい地震があったか」を、13 万行の表を走査せずに引くため。
CREATE TABLE IF NOT EXISTS big_quakes (
  event_id      TEXT PRIMARY KEY,
  occurred_at   TEXT NOT NULL,
  lat REAL, lon REAL, depth_km REAL, mag REAL,
  location      TEXT NOT NULL,
  city_code     TEXT,
  province_code TEXT
);
CREATE INDEX IF NOT EXISTS bigq_time ON big_quakes (occurred_at DESC);

-- 市町ページの地震の記録(city_quake_stats と同じ対象: 基準点の市町が付いた地震、全マグニチュード)。年・月・日は PHT。
CREATE TABLE IF NOT EXISTS city_quake_years (
  city_code TEXT, year INTEGER, n INTEGER, n_m4 INTEGER,  -- n_m4 = M4.0 以上
  PRIMARY KEY (city_code, year)
) WITHOUT ROWID;

-- マグニチュードの帯 <3.0 / 3.0–3.9 / 4.0–4.9 / 5.0+。latest_30d は手元の最新の地震までの 30 日(実行時刻ではない)。
CREATE TABLE IF NOT EXISTS city_quake_bands (
  city_code TEXT PRIMARY KEY,
  lt3 INTEGER, m3 INTEGER, m4 INTEGER, m5 INTEGER,
  latest_30d INTEGER, latest_30d_max REAL                  -- 30 日に 0 件なら latest_30d_max は NULL
) WITHOUT ROWID;

-- 直近 24 か月(最新の地震の月を含む)だけ。0 件の月は行が無い。窓から出た月は、窓が動いた回に
-- 書き出し側が「month < 下限」の DELETE を同じ単位で送って消す(db/export.py の _rowhash_unit)。
CREATE TABLE IF NOT EXISTS city_quake_months (
  city_code TEXT, month TEXT, n INTEGER,                  -- month = 'YYYY-MM'
  PRIMARY KEY (city_code, month)
) WITHOUT ROWID;

-- 全国の日ごとの件数(PHT の日付)。記録の最初の日から最後の日まで、0 件の日も 1 行ある。
CREATE TABLE IF NOT EXISTS daily_quake_counts (
  day TEXT PRIMARY KEY, n INTEGER, n_m4 INTEGER           -- day = 'YYYY-MM-DD'
) WITHOUT ROWID;

-- PAGASA 地域別ページの週間予報(Extended Weather Outlook)。発表ごとに全部残す。
-- region は ncrprsd などの PRSD。中身はそのページの**既定の州 1 つぶん**(docs/sources/pagasa-regional.md)。
-- day_index 0 = 欄の先頭の日(day_name が曜日。2026-09-26 の実物では発表日と同じ曜日)。tmin / tmax は ℃、wind / direction / coastal は取得元の表記そのまま。
CREATE TABLE IF NOT EXISTS regional_outlook (
  region TEXT, issued_at TEXT, day_index INTEGER, day_name TEXT,
  tmin INTEGER, tmax INTEGER, wind TEXT, direction TEXT, coastal TEXT,
  PRIMARY KEY (region, issued_at, day_index)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS outlook_region_issued ON regional_outlook (region, issued_at DESC);

-- 週間予報の州別(地域別ページに埋め込まれた州ごとのデータ。regional_outlook の欄は既定の州 1 つぶんだけ)。発表ごとに全部残す。
-- province_code: 州の PSGC コード。Metro Manila は NCR の地域コード 1300000000、独立市(Zamboanga City など)は
-- その市自身の PSGC 市コード。市町ページは「市町の province_code」か「市町自身のコード」のどちらかで引く。
-- 名前が当たらない州は送らない(docs/sources/pagasa-regional.md)。day_name は同じ発表の regional_outlook と同じ並び。
CREATE TABLE IF NOT EXISTS province_outlook (
  province_code TEXT, issued_at TEXT, day_index INTEGER, day_name TEXT,
  tmin INTEGER, tmax INTEGER, wind TEXT, direction TEXT, coastal TEXT,
  PRIMARY KEY (province_code, issued_at, day_index)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS poutlook_prov_issued ON province_outlook (province_code, issued_at DESC);

-- ホームの全国地図と「いま発令中」の数のための、注意報 1 つ 1 行の要約。advisory_cities(1 町 1 行)を
-- 発令中の数だけ読むと、山の時刻で数千行になる(D1 の無料枠は走査した行数で数える)。ここは発令中の注意報の数だけ。
-- towns_json は [[lat, lon, "city_code", "s"], …](座標は小数 3 桁、無ければ null。s は o=occurring / e=expected / w=watch)。
-- provinces_json は {"州コード": 町の数}。中身は advisory_cities と同じ名寄せ(places/advisory_places.py)から作る。
-- 注意報は出た後に変わらないので、advisories と同じく追記だけ(db/export.py の WATERMARK)。
CREATE TABLE IF NOT EXISTS advisory_summary (
  advisory_id    TEXT PRIMARY KEY,
  region         TEXT NOT NULL,
  kind           TEXT NOT NULL,
  status         TEXT,                   -- 町の中で一番強い状態(occurring > expected > watch)。町が無ければ NULL
  issued_at      TEXT,
  expires_at     TEXT,                   -- advisories と同じ値
  n_towns        INTEGER NOT NULL,
  towns_json     TEXT NOT NULL,
  provinces_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS advs_expires ON advisory_summary (expires_at);

-- 注意報 1 つ 1 行。本文から読んだ物のうち、advisory_cities / advisory_summary の status(watch / expected / occurring)に
-- 入らない物(places/advisory_places.py の details)。既存の 2 表の値の意味は変えていない。advisory_id で結ぶ。
-- **行が無い発表は「まだ読んでいない」**(題と本文で見分ける)。行があって値が空なら「本文に書かれていない」。
-- 大雨警報(題が Heavy Rainfall Warning で FINAL でない物)の段階を読み切れなければ、行を作らない(levels_unread)。
-- つまり行がある大雨警報の level が NULL なのは FINAL だけ。
--   likelihood      = more(MORE LIKELY)/ less(LESS LIKELY だけの発表 = 警報ではない。町の行の status は watch のまま。
--                     本文に MORE LIKELY があれば less にしない)/ NULL
--   level           = 大雨警報の一番重い段階 yellow / orange / red。段階の行が無ければ NULL
--   rain            = 町の中で一番強い雨の番号。1 light to moderate / 2 light to moderate + 時々 heavy / 3 moderate + 時々 heavy /
--                     4 moderate to heavy / 5 heavy / 6 heavy to intense / 7 intense to torrential。書かれていない・知らない言い回しは NULL
--   whole_json      = 全域で名指しされた州・地域のコードの配列(Metro Manila は 1300000000)。独立市は州の全域に入れていない
--   levels_json     = {"市町コード": "yellow"}。大雨警報でも、ここに無い町は「Meanwhile, …」の弱い雨の文だけに出た町
--   rains_json      = {"市町コード": 番号}。その町の status を決めた文の強さ。段階の行だけに出た町は入らない
--   rain_words_json = {"番号": "本文の語"}
-- 町 1 つ: json_extract(levels_json, '$."<市町コード>"')。
-- 追記だけ。この表は、送信の単位が自分で CREATE する(db/export.py の SELF_MADE と同じ形に保つ)。
CREATE TABLE IF NOT EXISTS advisory_details (
  advisory_id TEXT PRIMARY KEY, likelihood TEXT, level TEXT, rain INTEGER,
  whole_json TEXT NOT NULL, levels_json TEXT NOT NULL, rains_json TEXT NOT NULL, rain_words_json TEXT NOT NULL
) WITHOUT ROWID;

-- 台風公報の構造化(collector/tcb_parse.py、docs/sources/pagasa-tcb.md)。1 公報 1 行。sha は cyclone_bulletins.sha と同じ。
-- 時刻は +08:00 の ISO。本文に無い値は NULL(作らない)。par_status は inside / exiting / outside / entering / unknown。
-- forecast_json は [{"at", "text", "outside_par"}] の JSON。台風が終わっても行は残るので、「いま発令中か」は
-- issued_at / next_advisory_at と source_status('pagasa-tcb') の note(「発令なし」)で決める。
CREATE TABLE IF NOT EXISTS cyclone_advisories (
  sha TEXT PRIMARY KEY, name TEXT, category TEXT, issued_at TEXT, next_advisory_at TEXT, par_status TEXT,
  headline TEXT, center_lat REAL, center_lon REAL, movement TEXT, max_wind_kmh INTEGER, gust_kmh INTEGER,
  land_hazards_text TEXT, coastal_text TEXT, forecast_json TEXT
);
CREATE INDEX IF NOT EXISTS cyca_issued ON cyclone_advisories (issued_at DESC);

-- 公報ごとの風のシグナル。**行が無いことは「シグナルなし」を意味しない**(cyclone_signal_status を見る)。area は本文の書き方のまま。area_kind:
--   province = 州全体(Metro Manila は province_code に地域コード 1300000000)
--   city     = 括弧の中などに名前が出た市町(city_code。当たらなければ NULL)
--   portion  = 州の一部(「the northern portion of X」「the rest of X」「Babuyan Islands」)。province_code は X
--              1 つの町に収まる島々は city_code も入る。「The rest of Babuyan Islands」のような「島々の残り」は
--              州の残り全部ではないので province_code を NULL にする
-- 市町の段階 = その公報で「city_code が一致する行」「province_code が一致する province の行」
--   「province_code が一致し area が 'the rest of' で始まる portion の行」の signal の最大。
CREATE TABLE IF NOT EXISTS cyclone_signals (
  sha TEXT, signal INTEGER, area TEXT, area_kind TEXT, province_code TEXT, city_code TEXT,
  PRIMARY KEY (sha, signal, area)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS cycs_prov ON cyclone_signals (province_code, sha);
CREATE INDEX IF NOT EXISTS cycs_city ON cyclone_signals (city_code, sha);

-- 公報ごとに、シグナルの欄を読めたか。1 公報 1 行(cyclone_advisories と同じ sha)。status:
--   none       = 欄の全体が「No Tropical Cyclone Wind Signal」の 1 文だけ。**「シグナルなし」と言ってよいのはこれだけ**
--   read       = 全部の段の段階と地域が読め、全部の地域が市町か州に当たった
--   partial    = 一部だけ読めた(読めない段がある、または場所に当たらない名前が unplaced 個ある)
--   unreadable = シグナルの段があるのに読めない、または欄が無い・知らない書き方
-- 行そのものが無い公報は「分からない」。
-- basis は段階の決め方: printed = 本文の番号 / image = 見出しの画像の名前 / wind_range = 風速の範囲を PAGASA の定義と突き合わせた / mixed。
-- detail_json は段ごとの [{"signal", "basis", "wind", "areas"}](読めない段は signal が null、wind は本文の範囲)。
-- この表は、送信の単位が自分で CREATE する(db/export.py の SELF_MADE と同じ形に保つ)。
CREATE TABLE IF NOT EXISTS cyclone_signal_status (
  sha TEXT PRIMARY KEY, status TEXT NOT NULL, basis TEXT, blocks INTEGER, blocks_read INTEGER, unplaced INTEGER, detail_json TEXT
) WITHOUT ROWID;

-- 括弧の付いた「州の一部」の行(「the northern portion of Cagayan (Santa Ana, Gonzaga)」)ごとに、括弧の中の市町。
-- (sha, signal, area) は cyclone_signals の**親の行**(area_kind = portion)と同じ値。
--   towns_json = 括弧の中の市町コードの配列。同じ段に別に書かれた町(「Polillo Islands and General Nakar」の General Nakar)は入らない
--   closed     = 1: 括弧の中が州の町の名前だけの列で、**その町で全部と読める**。ここに無い町はこの一部に入らない
--                0: 分からない(島の名前・当たらない名前・例を示す語・括弧の中の括弧・読み切れていない公報)。towns_json は「少なくとも」
-- **行が無い = 分からない**(括弧の無い一部、まだ送っていない公報)。closed = 0 と同じに扱う。
-- 「全部と読める」は書き方からの推定で、PAGASA が全部と明記しているわけではない(docs/sources/pagasa-tcb.md)。
-- この表は、送信の単位が自分で CREATE する(db/export.py の SELF_MADE と同じ形に保つ)。
CREATE TABLE IF NOT EXISTS cyclone_signal_parts (
  sha TEXT, signal INTEGER, area TEXT, closed INTEGER NOT NULL, towns_json TEXT NOT NULL,
  PRIMARY KEY (sha, signal, area)
) WITHOUT ROWID;

-- ================================================================
-- 土地の危険度(UP NOAH の洪水 100 年・土砂・高潮 SSA4、ODbL 1.0)。docs/sources/noah.md
-- ================================================================
-- 市町(PSGC)× 層で 1 行。data/hazard_susceptibility.csv をそのまま入れる(1 回きりの手作業で作る表。定期の更新は無い)。
-- layer は flood_100yr / landslide / storm_surge。class_*_pct は町の面積のうちその級の割合(%)、label は high / medium / low / none。
-- 州にその層の図が無い町は行が無い(ページは「not mapped」)。市町ページは city_code の主キーの先頭で引く(最大 3 行)。
CREATE TABLE IF NOT EXISTS hazard_susceptibility (
  city_code TEXT, layer TEXT,
  class_high_pct REAL, class_medium_pct REAL, class_low_pct REAL,
  label TEXT, source_version TEXT, computed_at TEXT,
  PRIMARY KEY (city_code, layer)
) WITHOUT ROWID;
