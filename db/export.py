"""公開側のデータファイルから D1 へ送る SQL を作る。**前回から変わった行だけ**を出す。

D1 の無料枠は 1 日 10 万行の書き込み。月のファイルを毎回丸ごと送ると地震だけで超えるので、
行ごとのハッシュを manifest に持ち、新規と変更だけを INSERT OR REPLACE する。

SQL は `plan()` が「単位(Unit)」に区切って返す。単位は *全部送れたときだけ* manifest を進める
最小のかたまりで、表 1 つか、地震の 1 か月ぶん。途中で失敗しても、送れた単位までは記録が進み、
残りは次の回が送り直す(`db/send.py`)。

    python3 -m db.export data --manifest state/d1-manifest.json --out out.sql
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from places.advisory_places import city_codes, extract
from collector.pagasa_regional import KEY as REGIONAL, PRODUCTS, PROVINCE_DAY, REGIONS
from collector.pagasa_tcb import clean_text as clean_tcb
from collector.tcb_parse import parse as parse_tcb
from places.eq_places import resolve
from places.gazetteer import load as load_gazetteer
from . import rates

MAX_SQL_BYTES = 90_000  # D1 は 1 文 100KB まで

COLUMNS = {
    "earthquakes": ["event_id", "occurred_at", "lat", "lon", "depth_km", "mag", "location",
                    "city_code", "province_code", "distance_km", "bearing", "row_hash"],
    "city_quake_stats": ["city_code", "total", "m4_plus", "max_mag", "max_mag_at", "first_at", "last_at"],
    "big_quakes": ["event_id", "occurred_at", "lat", "lon", "depth_km", "mag", "location", "city_code", "province_code"],
    "city_quake_rates": ["city_code", "radius_km", "since", "until_", "years", "n_m3", "n_m4", "n_m5", "m4_per_year",
                         "p30_m4", "p365_m4", "last_m4_at", "last_m5_at", "m4_by_year"],
    "city_quake_years": ["city_code", "year", "n", "n_m4"],
    "city_quake_bands": ["city_code", "lt3", "m3", "m4", "m5", "latest_30d", "latest_30d_max"],
    "city_quake_months": ["city_code", "month", "n"],
    "daily_quake_counts": ["day", "n", "n_m4"],
    "regional_outlook": ["region", "issued_at", "day_index", "day_name", "tmin", "tmax", "wind", "direction", "coastal"],
    "province_outlook": ["province_code", "issued_at", "day_index", "day_name", "tmin", "tmax", "wind", "direction", "coastal"],
    "advisories": ["id", "region", "kind", "title", "number", "issued_at", "expires_at", "text", "first_seen"],
    "advisory_cities": ["advisory_id", "city_code", "status", "expires_at"],
    "advisory_summary": ["advisory_id", "region", "kind", "status", "issued_at", "expires_at", "n_towns", "towns_json",
                         "provinces_json"],
    "dam_levels": ["dam", "obs_date", "obs_time", "rwl_m", "dev_24h_m", "nhwl_m", "dev_nhwl_m", "rule_curve_m",
                   "dev_rule_curve_m", "gates", "gate_opening_m", "inflow_cms", "outflow_cms"],
    "flood_watch": ["date_pht", "sub_basin", "status"],
    "river_levels": ["station_code", "time_pht", "station", "wl_m", "flag", "alert_m", "alarm_m", "critical_m"],
    "volcano_alert": ["volcano", "date_pht", "alert_level"],
    "cyclone_bulletins": ["sha", "fetched_utc", "text"],
    "cyclone_advisories": ["sha", "name", "category", "issued_at", "next_advisory_at", "par_status", "headline",
                           "center_lat", "center_lon", "movement", "max_wind_kmh", "gust_kmh", "land_hazards_text",
                           "coastal_text", "forecast_json"],
    "cyclone_signals": ["sha", "signal", "area", "area_kind", "province_code", "city_code"],
    "source_status": ["source", "last_ok", "last_fetch", "note"],
    "source_unit_status": ["source", "unit", "product", "outcome", "checked_at", "ok_at", "item_count", "active_json", "note"],
}
KEYS = {
    "earthquakes": ["event_id"], "city_quake_stats": ["city_code"], "city_quake_rates": ["city_code"], "big_quakes": ["event_id"], "advisories": ["id"],
    "advisory_cities": ["city_code", "advisory_id"], "advisory_summary": ["advisory_id"], "dam_levels": ["dam", "obs_date"],
    "flood_watch": ["sub_basin", "date_pht"], "river_levels": ["station_code", "time_pht"],
    "volcano_alert": ["volcano", "date_pht"], "cyclone_bulletins": ["sha"], "source_status": ["source"],
    "source_unit_status": ["source", "unit", "product"],
    "city_quake_years": ["city_code", "year"], "city_quake_bands": ["city_code"], "city_quake_months": ["city_code", "month"],
    "daily_quake_counts": ["day"], "regional_outlook": ["region", "issued_at", "day_index"],
    "province_outlook": ["province_code", "issued_at", "day_index"],
    "cyclone_advisories": ["sha"], "cyclone_signals": ["sha", "signal", "area"],
}
NUMERIC = {"lat", "lon", "depth_km", "mag", "distance_km", "total", "m4_plus", "max_mag", "radius_km", "years",
           "n_m3", "n_m4", "n_m5", "m4_per_year", "p30_m4", "p365_m4", "rwl_m", "dev_24h_m",
           "nhwl_m", "dev_nhwl_m", "rule_curve_m", "dev_rule_curve_m", "wl_m", "alert_m", "alarm_m", "critical_m",
           "alert_level", "year", "n", "lt3", "m3", "m4", "m5", "latest_30d", "latest_30d_max", "day_index", "tmin", "tmax",
           "center_lat", "center_lon", "max_wind_kmh", "gust_kmh", "signal", "n_towns", "item_count"}

# 追記しかされない表は、行ごとのハッシュを持たずに「どこまで送ったか」だけ覚える(manifest を小さく保つ)。
WATERMARK = {"river_levels": "time_pht", "cyclone_bulletins": "fetched_utc", "advisories": None, "advisory_cities": None,
             "advisory_summary": None}
# 取得元 → その取得元が書く表。**送る順**でもある。取得元の時刻(source_status)は、ここに並ぶ表が全部送れた後にだけ進める。
# 地震の本体(earthquakes)は直近の月だけを数え、過去分の積み残しは含めない(含めると時刻が永久に進まない)。
# 取得元・表を足したらここにも足す(tests/test_unit_status.py が漏れを見つける)。
SOURCE_TABLES = {
    REGIONAL: ("advisories", "advisory_cities", "advisory_summary", "regional_outlook", "province_outlook"),
    "pagasa-tcb": ("cyclone_bulletins", "cyclone_advisories", "cyclone_signals"),
    "pagasa-ffws": ("river_levels",),
    "pagasa-flood": ("dam_levels", "flood_watch"),
    "phivolcs-volcano": ("volcano_alert",),
    "phivolcs-eq": ("city_quake_stats", "city_quake_rates", "big_quakes", "city_quake_years", "city_quake_bands",
                    "city_quake_months", "daily_quake_counts", "earthquakes"),
}
OTHER_TABLES = ("hazard_susceptibility",)   # 定期の取得元を持たない表
UNIT_SOURCES = {REGIONAL: [(u, p) for u in REGIONS for p in PRODUCTS]}   # 地区別の記録を持つ取得元と、そろっているべき行
# 集計の表は、元の地震の付け替え(aliases.json の追加など)で行が消えることがある。manifest にあって今回無い行は D1 からも消す。
# 台風の 2 表も、解析の直しで行が消えることがある(シグナルの読み違いを直したときなど)。
DELETE_GONE = {"city_quake_years", "city_quake_bands", "city_quake_months", "cyclone_advisories", "cyclone_signals"}
MONTHS_KEPT = 24   # city_quake_months は最新の地震の月から数えて 24 か月ぶんだけ持つ
BANDS_DAYS = 30    # city_quake_bands.latest_30d の窓
RECENT_MONTHS = 2  # 地震は直近 2 か月だけ行ごとに比べ、それより古い月は月の要約で比べる

# ---- 土地の危険度(UP NOAH、ODbL 1.0)。data/hazard_susceptibility.csv は 1 回きりの手作業で作る(docs/sources/noah.md)。
# 行はほとんど動かないので行ごとのハッシュで比べ、作り直して消えた行は D1 からも消す。
COLUMNS["hazard_susceptibility"] = ["city_code", "layer", "class_high_pct", "class_medium_pct", "class_low_pct",
                                    "label", "source_version", "computed_at"]
KEYS["hazard_susceptibility"] = ["city_code", "layer"]
NUMERIC |= {"class_high_pct", "class_medium_pct", "class_low_pct"}
DELETE_GONE |= {"hazard_susceptibility"}

_HOURS = re.compile(r"(\d+)\s*(?:to\s*(\d+)\s*)?hours?|an\s+hour", re.I)


def _csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]


def _expires(issued_at: str, text: str) -> str:
    """本文に出てくる時間のうち最長を有効時間とみなす。読めなければ 3 時間。"""
    hours = [max(int(a or 1), int(b or 0)) if (a or b) else 1 for a, b in _HOURS.findall(text)]
    if not issued_at:
        return ""
    dt = datetime.fromisoformat(issued_at) + timedelta(hours=max(hours) if hours else 3)
    return dt.isoformat()


def source_status(state: Path) -> dict[tuple, dict]:
    """`state/<key>.json` → 取得元ごとの鮮度(ページの「○時○分現在」)。

    取得元ではないファイル(過去分の進捗、D1 への送信状態)は last_fetch を持たないので外れる。
    """
    rows: dict[tuple, dict] = {}
    if not state.is_dir():
        return rows
    for f in sorted(state.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if not isinstance(d, dict) or "last_fetch" not in d:
            continue
        rows[(f.stem,)] = {"source": f.stem, "last_ok": d.get("last_ok") or "",
                           "last_fetch": d.get("last_fetch") or "", "note": d.get("last_note") or ""}
    return rows


def unit_status(state: Path) -> dict[tuple, dict]:
    """`state/<key>.json` の units → 地区 × 種類の確認記録。まだ 1 度も試していない地区は行にしない。"""
    rows: dict[tuple, dict] = {}
    for source, expected in UNIT_SOURCES.items():
        try:
            units = json.loads((state / f"{source}.json").read_text(encoding="utf-8")).get("units") or {}
        except (ValueError, OSError, AttributeError):
            continue
        for unit, product in expected:
            r = (units.get(unit) or {}).get(product)
            if r:
                ids = r.get("active_ids")
                rows[(source, unit, product)] = {
                    "source": source, "unit": unit, "product": product, "outcome": r["outcome"], "checked_at": r["checked_at"],
                    "ok_at": r.get("ok_at") or "", "item_count": _s(r.get("item_count")),
                    "active_json": "" if ids is None else json.dumps(ids, ensure_ascii=False, separators=(",", ":")),
                    "note": r.get("note") or ""}
    return rows


def build(data: Path, state: Path | None = None) -> dict[str, dict[tuple, dict]]:
    """データファイル → テーブルごとの {主キー: 行}。"""
    t: dict[str, dict[tuple, dict]] = {name: {} for name in COLUMNS}
    state = state if state is not None else data.parent / "state"
    t["source_status"], t["source_unit_status"] = source_status(state), unit_status(state)
    stats: dict[str, dict] = {}

    for f in sorted((data / "earthquakes").glob("*.csv")):
        for r in _csv(f):
            p = resolve(r["location"])
            row = {
                "event_id": r["event_id"], "occurred_at": r["datetime_pht"], "lat": r["lat"], "lon": r["lon"],
                "depth_km": r["depth_km"], "mag": r["mag"], "location": r["location"],
                "city_code": p.city.code if p.city else "", "province_code": p.province.code if p.province else "",
                "distance_km": "" if p.distance_km is None else str(p.distance_km), "bearing": p.bearing,
            }
            row["row_hash"] = _hash(row)
            t["earthquakes"][(row["event_id"],)] = row
            if row["city_code"]:
                s = stats.setdefault(row["city_code"], {"city_code": row["city_code"], "total": 0, "m4_plus": 0,
                                                        "max_mag": 0.0, "max_mag_at": "", "first_at": "9", "last_at": ""})
                mag = float(row["mag"] or 0)
                s["total"] += 1
                s["m4_plus"] += mag >= 4
                if mag > s["max_mag"]:
                    s["max_mag"], s["max_mag_at"] = mag, row["occurred_at"]
                s["first_at"], s["last_at"] = min(s["first_at"], row["occurred_at"]), max(s["last_at"], row["occurred_at"])
    for s in stats.values():
        t["city_quake_stats"][(s["city_code"],)] = {k: str(v) for k, v in s.items()}
    for r in rates.city_rates(t["earthquakes"].values()):
        t["city_quake_rates"][(r["city_code"],)] = r
    for (eid,), row in t["earthquakes"].items():
        if float(row["mag"] or 0) >= rates.BIG_MAG:
            t["big_quakes"][(eid,)] = {c: row[c] for c in COLUMNS["big_quakes"]}
    t["_months_since"] = quake_aggregates(t)
    for f in sorted((data / "outlook").glob("*.jsonl")):
        for o in _jsonl(f):
            for d in o.get("days") or []:
                row = {"region": o["region"], "issued_at": o["issued_at"], "day_index": str(d["day_index"]),
                       "day_name": d.get("name") or "", "tmin": _s(d.get("tmin")), "tmax": _s(d.get("tmax")),
                       "wind": d.get("wind") or "", "direction": d.get("direction") or "", "coastal": d.get("coastal") or ""}
                t["regional_outlook"][(row["region"], row["issued_at"], row["day_index"])] = row
            names = [d.get("name") or "" for d in o.get("days") or []]
            for p in (o.get("provinces") or {}).values():
                code = outlook_place(p.get("name") or "")
                if not code:
                    continue   # 当たらない名前は送らない(docs/sources/pagasa-regional.md に一覧)
                for i, d in enumerate(p.get("days") or []):
                    v = dict(zip(PROVINCE_DAY, d))
                    row = {"province_code": code, "issued_at": o["issued_at"], "day_index": str(i),
                           "day_name": names[i] if i < len(names) else "", "tmin": _s(v.get("tmin")), "tmax": _s(v.get("tmax")),
                           "wind": v.get("wind") or "", "direction": v.get("direction") or "", "coastal": v.get("coastal") or ""}
                    t["province_outlook"][(code, o["issued_at"], str(i))] = row

    for f in sorted((data / "advisories").glob("*.jsonl")):
        for a in _jsonl(f):
            exp = _expires(a.get("issued_at", ""), a["text"])
            seen = a.get("first_seen_utc", "")
            t["advisories"][(a["id"],)] = {
                "_wm": seen,
                "id": a["id"], "region": a["region"], "kind": a["kind"], "title": a.get("title", ""),
                "number": a.get("number", ""), "issued_at": a.get("issued_at", ""), "expires_at": exp,
                "text": a["text"], "first_seen": a.get("first_seen_utc", ""),
            }
            codes = city_codes(extract(a["text"]))
            for code, status in codes.items():
                t["advisory_cities"][(code, a["id"])] = {"_wm": seen, "advisory_id": a["id"], "city_code": code, "status": status, "expires_at": exp}
            t["advisory_summary"][(a["id"],)] = advisory_summary(t["advisories"][(a["id"],)], codes, seen)

    for table, folder, reader in [("dam_levels", "dams", _csv), ("flood_watch", "flood_watch", _csv),
                                  ("river_levels", "river_levels", _csv), ("volcano_alert", "volcano_alert", _csv),
                                  ("cyclone_bulletins", "tcb", _jsonl)]:
        for f in sorted((data / folder).glob("*")):
            for r in reader(f):
                row = {c: str(r.get(c, "")) for c in COLUMNS[table]}
                if table in WATERMARK:
                    row["_wm"] = row[WATERMARK[table]]
                t[table][tuple(row[k] for k in KEYS[table])] = row
    cyclone_tables(data, t)
    hazard_table(data, t)
    return t


def hazard_table(data: Path, t: dict) -> None:
    """data/hazard_susceptibility.csv → hazard_susceptibility(ファイルが無ければ空)。"""
    f = data / "hazard_susceptibility.csv"
    if not f.exists():
        return
    for r in _csv(f):
        row = {c: r.get(c, "") for c in COLUMNS["hazard_susceptibility"]}
        t["hazard_susceptibility"][(row["city_code"], row["layer"])] = row


_STATUS_RANK = {"watch": 0, "expected": 1, "occurring": 2}


def advisory_summary(adv: dict, codes: dict[str, str], seen: str, gaz=None) -> dict:
    """注意報 1 つ → advisory_summary の 1 行(ホームの地図と数。advisory_cities を町の数だけ読まずに済ませる)。

    towns_json は [[lat, lon, city_code, s]](市町コードの順。座標は小数 3 桁 ≒ 100 m、無ければ null。
    s は状態の頭文字 o / e / w)。300 町を名指しする雷雨の注意報で 10 KB ほど。
    """
    g = gaz or load_gazetteer()
    towns, provinces = [], {}
    for code in sorted(codes):
        c = g.cities.get(code)
        lat = round(c.lat, 3) if c and c.lat is not None else None
        lon = round(c.lon, 3) if c and c.lon is not None else None
        towns.append([lat, lon, code, codes[code][0]])
        if c and c.province_code:
            provinces[c.province_code] = provinces.get(c.province_code, 0) + 1
    top = max(codes.values(), key=_STATUS_RANK.__getitem__) if codes else ""
    return {"_wm": seen, "advisory_id": adv["id"], "region": adv["region"], "kind": adv["kind"], "status": top,
            "issued_at": adv["issued_at"], "expires_at": adv["expires_at"], "n_towns": str(len(codes)),
            "towns_json": json.dumps(towns, separators=(",", ":")),
            "provinces_json": json.dumps(dict(sorted(provinces.items())), separators=(",", ":"))}


def cyclone_tables(data: Path, t: dict) -> None:
    """data/tcb → cyclone_advisories / cyclone_signals。

    本文が同じ公報(月をまたいで取り直した物など)は、先に取れた行の sha だけを使う。
    """
    seen: set[str] = set()
    rows = [r for f in sorted((data / "tcb").glob("*.jsonl")) for r in _jsonl(f)]
    for r in sorted(rows, key=lambda r: r.get("fetched_utc", "")):
        text = clean_tcb(r["text"])
        if text in seen:
            continue
        seen.add(text)
        a = parse_tcb(text)
        sha = r["sha"]
        row = {c: _s(a.get(c)) for c in COLUMNS["cyclone_advisories"] if c not in ("sha", "forecast_json")}
        row["sha"] = sha
        row["forecast_json"] = json.dumps(a["forecast_positions"], ensure_ascii=False) if a["forecast_positions"] else ""
        t["cyclone_advisories"][(sha,)] = row
        for sg in a["signals"]:
            srow = {"sha": sha, "signal": str(sg["signal"]), "area": sg["area"], "area_kind": sg["area_kind"],
                    "province_code": sg["province_code"] or "", "city_code": sg["city_code"] or ""}
            t["cyclone_signals"][(sha, srow["signal"], srow["area"])] = srow


def outlook_place(name: str, gaz=None) -> str:
    """週間予報の州別データの名前 → province_outlook.province_code。当たらなければ空。

    - 「Metro Manila」→ NCR の地域コード 1300000000(NCR の市町は州を持たないので、サイトは地域コードで引く)
    - 「Zamboanga City」「Isabela City」のような市 → その市自身の PSGC 市コード(州の Isabela に当てない)
    - それ以外 → 州のコード。MIN の「Davao del Sur, Davao Region」のような「, 地域名」は地域の手がかりに使う
    """
    g = gaz or load_gazetteer()
    head, _, tail = name.partition(",")
    head = head.strip()
    region = g.region_code(tail) if tail.strip() else None
    if g.region_code(head) == "1300000000":
        return "1300000000"
    low = head.lower()
    if low.endswith(" city") or low.startswith("city of "):
        c = g.city(head, region_code=region)
        return c.code if c else ""
    p = g.province(head)
    if p:
        return p.code
    c = g.city(head, region_code=region)   # 市と書かれていない独立市(「Angeles」など)
    return c.code if c else ""


def _s(v) -> str:
    return "" if v is None else str(v)


def _month_add(month: str, k: int) -> str:
    y, m = map(int, month.split("-"))
    i = y * 12 + (m - 1) + k
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def quake_aggregates(t: dict) -> str:
    """地震の表から、市町ページと全国の欄が読む小さな集計を作る。city_quake_months の下限の月を返す。

    - 対象は city_quake_stats と同じ(基準点の市町が付いた地震、全マグニチュード)。
    - 年・月・日はすべて PHT(occurred_at は +08:00 で持っているので先頭を切るだけ)。
    - 「直近 30 日」「直近 24 か月」の基準は **手元の最新の地震**(実行した時刻ではない)。
      取得が止まっても窓が空に向かって滑らない。
    """
    rows = list(t["earthquakes"].values())
    if not rows:
        return ""
    newest = max(r["occurred_at"] for r in rows)
    since_30d = (datetime.fromisoformat(newest) - timedelta(days=BANDS_DAYS)).isoformat()
    months_since = _month_add(newest[:7], -(MONTHS_KEPT - 1))
    years: dict[tuple, list[int]] = {}
    months: dict[tuple, int] = {}
    bands: dict[str, dict] = {}
    days: dict[str, list[int]] = {}
    for r in rows:
        mag = float(r["mag"] or 0)
        at = r["occurred_at"]
        dd = days.setdefault(at[:10], [0, 0])
        dd[0] += 1
        dd[1] += mag >= 4
        code = r["city_code"]
        if not code:
            continue
        y = years.setdefault((code, at[:4]), [0, 0])
        y[0] += 1
        y[1] += mag >= 4
        if at[:7] >= months_since:
            months[(code, at[:7])] = months.get((code, at[:7]), 0) + 1
        b = bands.setdefault(code, {"city_code": code, "lt3": 0, "m3": 0, "m4": 0, "m5": 0, "latest_30d": 0, "latest_30d_max": None})
        b["lt3" if mag < 3 else "m3" if mag < 4 else "m4" if mag < 5 else "m5"] += 1
        if at > since_30d:
            b["latest_30d"] += 1
            b["latest_30d_max"] = mag if b["latest_30d_max"] is None else max(b["latest_30d_max"], mag)
    for (code, year), (n, n4) in years.items():
        t["city_quake_years"][(code, year)] = {"city_code": code, "year": year, "n": str(n), "n_m4": str(n4)}
    for (code, month), n in months.items():
        t["city_quake_months"][(code, month)] = {"city_code": code, "month": month, "n": str(n)}
    for code, b in bands.items():
        t["city_quake_bands"][(code,)] = {k: _s(v) for k, v in b.items()}
    # 全国の日ごとの件数は、記録の最初の日から最後の日まで **0 件の日も含めて** 1 日 1 行(日の範囲で引いて穴が無いように)。
    day, last = datetime.fromisoformat(min(days) + "T00:00:00"), max(days)
    while (key := day.strftime("%Y-%m-%d")) <= last:
        n, n4 = days.get(key, [0, 0])
        t["daily_quake_counts"][(key,)] = {"day": key, "n": str(n), "n_m4": str(n4)}
        day += timedelta(days=1)
    return months_since


def _hash(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _lit(col: str, v: str) -> str:
    if v == "" or v is None:
        return "NULL"
    if col in NUMERIC and re.fullmatch(r"-?\d+(\.\d+)?", str(v)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def _emit(table: str, changed: list[dict], statements: list[str]) -> None:
    cols = COLUMNS[table]
    head = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES\n"
    buf: list[str] = []
    size = len(head)
    for r in changed:
        tup = "(" + ", ".join(_lit(c, r.get(c, "")) for c in cols) + ")"
        if buf and size + len(tup.encode()) + 2 > MAX_SQL_BYTES:
            statements.append(head + ",\n".join(buf) + ";")
            buf, size = [], len(head)
        buf.append(tup)
        size += len(tup.encode()) + 2
    if buf:
        statements.append(head + ",\n".join(buf) + ";")


class Unit:
    """D1 へ送る 1 かたまり。**全部送り切れたときだけ** manifest を進める。

    途中で失敗した単位は manifest に反映しない。中身は INSERT OR REPLACE か
    「範囲 DELETE → 入れ直し」なので、次の回に丸ごと送り直して構わない。
    """

    __slots__ = ("key", "table", "statements", "rows", "backlog", "needs", "_patch")

    def __init__(self, key: str, table: str, statements: list[str], rows: int, patch, backlog: bool = False,
                 needs: tuple[str, ...] = ()):
        self.key = key              # ログに出す名前。"earthquakes:2026-08" など
        self.table = table
        self.statements = statements
        self.rows = rows            # 送る行数(D1 が数える rows_written とは別物。索引のぶん増える)
        self.backlog = backlog      # 過去分の積み残し。新しいデータより後ろに置き、上限も別にする
        self.needs = needs          # 先に送れていなければならない単位の key。1 つでも欠けたら、この単位は送らない(db/send.py)
        self._patch = patch

    def apply(self, manifest: dict) -> None:
        self._patch(manifest)


def _watermark_unit(table: str, tables: dict, manifest: dict) -> Unit:
    """追記だけの表: 送信位置より新しい行だけ。"""
    wm = (manifest.get(table) or {}).get("sent_until", "")
    fresh = sorted((r for r in (tables.get(table) or {}).values() if r["_wm"] > wm), key=lambda r: r["_wm"])
    statements: list[str] = []
    _emit(table, fresh, statements)
    until = max([wm] + [r["_wm"] for r in fresh])

    def patch(m: dict) -> None:
        m.setdefault(table, {})["sent_until"] = until

    return Unit(table, table, statements, len(fresh), patch)


def _delete_keys(table: str, gone: list[str], statements: list[str]) -> None:
    """manifest の鍵("a|b")で行を消す。主キーの等号の OR なので主キーで引ける。"""
    cols = KEYS[table]
    for i in range(0, len(gone), 200):
        conds = [" AND ".join(f"{c} = {_lit(c, v)}" for c, v in zip(cols, g.split("|"))) for g in gone[i:i + 200]]
        statements.append(f"DELETE FROM {table} WHERE " + " OR ".join(f"({c})" for c in conds) + ";")


def _rowhash_unit(table: str, tables: dict, manifest: dict) -> Unit:
    """小さな表: 行ごとにハッシュを比べる。

    city_quake_months は窓(最新の地震の月から 24 か月)の外の月を送らない。窓が動いた回(月に 1 回)だけ、
    同じ単位の先頭に「下限より古い月を消す」DELETE を 1 本入れる(下限は manifest の `_since` に覚える)。
    毎回入れないのは、主キーの先頭が city_code なので月だけの範囲 DELETE は表を舐めるから(15 分ごとに舐めない)。
    """
    old = manifest.get(table) or {}
    rows = tables.get(table) or {}   # 古いテストの fixture など、表が無い入力も通す
    now = {"|".join(k): _hash(r) for k, r in rows.items()}
    pick = [rows[k] for k in rows if old.get("|".join(k)) != now["|".join(k)]]
    statements: list[str] = []
    since = ""
    if table == "city_quake_months" and (since := tables.get("_months_since") or ""):
        if old.get("_since") != since:
            statements.append(f"DELETE FROM city_quake_months WHERE month < {_lit('month', since)};")
        now["_since"] = since
    gone: list[str] = []
    if table in DELETE_GONE:
        gone = [k for k in old if not k.startswith("_") and k not in now and not (since and k.split("|")[-1] < since)]
        _delete_keys(table, gone, statements)
    _emit(table, pick, statements)

    def patch(m: dict) -> None:
        m[table] = now

    return Unit(table, table, statements, len(pick) + len(gone), patch)


def _eq_units(tables: dict, manifest: dict, max_rows: int | None) -> list[Unit]:
    """地震: 月ごとに 1 単位。直近の月が先、過去分は **新しい月から**。

    サイトに出て嬉しいのは新しい月なので、積み残しは古い方からではなく新しい方から埋める。
    max_rows は過去分だけにかかる(直近の月は必ず送る。新しい地震を積み残しで待たせない)。
    """
    old = manifest.get("earthquakes") or {}
    old_months = old.get("months") or {}
    old_rows_all = old.get("rows") or {}
    by_month: dict[str, dict[str, dict]] = {}
    for (eid,), r in tables["earthquakes"].items():
        by_month.setdefault(r["occurred_at"][:7], {})[eid] = r
    months = sorted(by_month, reverse=True)
    recent = set(months[:RECENT_MONTHS])

    fresh: list[Unit] = []
    older: list[Unit] = []
    budget = max_rows if max_rows is not None else 10 ** 9
    stopped = took = False   # 過去分の上限に当たったら、そこから古い月は次の回に回す
    for month in months:
        rows = by_month[month]
        digest = hashlib.sha256("".join(sorted(r["row_hash"] for r in rows.values())).encode()).hexdigest()[:16]
        old_rows = old_rows_all.get(month)
        statements: list[str] = []
        pick: list[dict] = []
        gone: list[str] = []
        if old_months.get(month) == digest:
            pass                     # 変わっていない
        elif old_rows is not None:   # 行ごとに比べられる月
            pick = [r for eid, r in rows.items() if old_rows.get(eid) != r["row_hash"]]
            gone = [eid for eid in old_rows if eid not in rows]
        else:                        # 初めての月、または古い月が後から直された → 月ごと送り直す
            pick = list(rows.values())
            if old_months.get(month):
                # 行ごとの記録が無い月は、消えた行を見つけられない。月の範囲を消してから入れ直す。
                # この DELETE は同じ単位に入れる(途中で落ちても manifest は進まないので、次の回がやり直す)。
                y, m = map(int, month.split("-"))
                nxt = f"{y + (m == 12):04d}-{(m % 12) + 1:02d}"
                statements.append(f"DELETE FROM earthquakes WHERE occurred_at >= '{month}-01' AND occurred_at < '{nxt}-01';")
        _emit("earthquakes", sorted(pick, key=lambda r: r["occurred_at"]), statements)
        for i in range(0, len(gone), 200):  # 取得元が取り消した地震は D1 からも消す
            ids = ", ".join(_lit("event_id", g) for g in gone[i:i + 200])
            statements.append(f"DELETE FROM earthquakes WHERE event_id IN ({ids});")

        keep = {eid: r["row_hash"] for eid, r in rows.items()} if month in recent else None

        def patch(m: dict, month=month, digest=digest, keep=keep) -> None:
            eq = m.setdefault("earthquakes", {})
            eq.setdefault("months", {})[month] = digest
            kept = eq.setdefault("rows", {})
            if keep is None:  # 直近でなくなった月は、行ごとの記録を捨てて manifest を小さく保つ
                kept.pop(month, None)
            else:
                kept[month] = keep

        unit = Unit(f"earthquakes:{month}", "earthquakes", statements, len(pick) + len(gone), patch,
                    backlog=month not in recent)
        if month in recent:
            fresh.append(unit)
        elif not unit.rows:          # 送る物が無い月(掃除だけ)は上限に関係なく進めてよい
            older.append(unit)
        elif stopped:
            continue
        elif unit.rows > budget and took:
            stopped = True           # 穴を空けて古い月に飛ばない。新しい月から順に詰める
        else:
            budget -= unit.rows      # 1 か月が上限より大きくても、最初の 1 か月は送る(進まなくなるため)
            took = True
            older.append(unit)
    return fresh + older


UNIT_STATUS_DDL = """CREATE TABLE IF NOT EXISTS source_unit_status (
  source TEXT NOT NULL, unit TEXT NOT NULL, product TEXT NOT NULL, outcome TEXT NOT NULL,
  checked_at TEXT NOT NULL, ok_at TEXT NOT NULL, item_count INTEGER, active_json TEXT, note TEXT,
  PRIMARY KEY (source, unit, product)
) WITHOUT ROWID;"""


def _upsert(table: str, rows: list[dict], clock: str) -> str:
    """時刻の行。D1 にある行より clock が新しいか同じときだけ上書きする(古い実行が遅れて着いても巻き戻さない)。

    例外は、時計の狂った実行が未来の時刻を書いてしまったとき(1 日より先)。守ると二度と直せないので上書きする。
    """
    cols, keys = COLUMNS[table], KEYS[table]
    empty = {"checked_at", "ok_at"} if table == "source_unit_status" else set()   # NOT NULL の列は '' のまま送る
    vals = ",\n".join("(" + ", ".join("''" if c in empty and not r[c] else _lit(c, r[c]) for c in cols) + ")" for r in rows)
    sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in keys)
    return (f"INSERT INTO {table} ({', '.join(cols)}) VALUES\n{vals}\nON CONFLICT ({', '.join(keys)}) DO UPDATE SET {sets}\n"
            f"WHERE coalesce(excluded.{clock}, '') >= coalesce({table}.{clock}, '')\n"
            f"   OR {table}.{clock} > strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', '+1 day');")


def _status_unit(key: str, sources: list[str], tables: dict, manifest: dict, needs: tuple[str, ...]) -> Unit:
    old = manifest.get("source_status") or {}
    rows = {s: tables["source_status"][(s,)] for s in sources if (s,) in (tables.get("source_status") or {})}
    now = {s: _hash(r) for s, r in rows.items()}
    pick = [r for s, r in rows.items() if old.get(s) != now[s]]

    def patch(m: dict) -> None:
        m.setdefault("source_status", {}).update(now)

    return Unit(key, "source_status", [_upsert("source_status", pick, "last_fetch")] if pick else [], len(pick), patch, needs=needs)


def _unit_status_unit(source: str, tables: dict, manifest: dict, needs: tuple[str, ...]) -> Unit:
    """地区別の記録。**いつも全行を 1 文で**送る(一部だけ新しい・一部だけ無い、を D1 に作らない)。

    先頭で表を作るので、スキーマの当て忘れで送信が止まり続けない。全行そろうまでは何も送らない。
    """
    rows = [r for (s, _, _), r in (tables.get("source_unit_status") or {}).items() if s == source]
    digest = hashlib.sha256("".join(_hash(r) for r in rows).encode()).hexdigest()[:16]
    send = len(rows) == len(UNIT_SOURCES[source]) and (manifest.get("source_unit_status") or {}).get(source) != digest

    def patch(m: dict) -> None:
        if send:
            m.setdefault("source_unit_status", {})[source] = digest

    statements = [UNIT_STATUS_DDL, _upsert("source_unit_status", rows, "checked_at")] if send else []
    return Unit(f"source_unit_status:{source}", "source_unit_status", statements, len(rows) if send else 0, patch, needs=needs)


def plan(tables: dict, manifest: dict, max_rows: int | None = None, unit_status: bool = True) -> list[Unit]:
    """送る単位を、送る順に並べて返す。

    取得元ごとに「データ本体 → その取得元の時刻」。地震(直近の月)まで終わったら地区別の記録、最後に過去分の地震(新しい月から)。
    時刻は本体が全部送れた後にしか進まないので、途中で止まっても D1 の時刻が中身より新しくならない。
    地区別の記録を最後にまとめるのは、後から足したこの表の失敗で、ほかの取得元を止めないため。
    unit_status=False なら地区別の記録を送らない(manifest も触らない)。ほかの表には影響しない。
    """
    eq = _eq_units(tables, manifest, max_rows)
    units: list[Unit] = []
    needs: dict[str, tuple[str, ...]] = {}
    for source, names in SOURCE_TABLES.items():
        body: list[Unit] = []
        for t in names:
            if t == "earthquakes":
                body += [u for u in eq if not u.backlog]
            else:
                body.append((_watermark_unit if t in WATERMARK else _rowhash_unit)(t, tables, manifest))
        needs[source] = tuple(u.key for u in body)
        units += [*body, _status_unit(f"source_status:{source}", [source], tables, manifest, needs[source])]
    units += [_rowhash_unit(t, tables, manifest) for t in OTHER_TABLES]
    # SOURCE_TABLES に無い取得元の時刻は、何に依存するか分からないので、新しいデータが全部送れた後に送る。
    rest = [s for (s,) in tables.get("source_status") or {} if s not in SOURCE_TABLES]
    if rest:
        units.append(_status_unit("source_status", rest, tables, manifest, tuple(u.key for u in units)))
    if unit_status:
        units += [_unit_status_unit(s, tables, manifest, needs[s]) for s in UNIT_SOURCES]
    return units + [u for u in eq if u.backlog]


def diff(tables: dict, manifest: dict, max_rows: int | None = None) -> tuple[list[str], dict, dict[str, int]]:
    """変わった行だけの SQL、新しい manifest、テーブルごとの行数を返す(全部送れた前提)。

    max_rows を渡すと、過去分の地震はその行数まで(初回投入を数日に分けるため)。
    実際の送信は `db/send.py` が `plan()` の単位ごとに行い、送れた分だけ manifest を進める。
    """
    statements: list[str] = []
    counts: dict[str, int] = {t: 0 for t in COLUMNS}
    new: dict = json.loads(json.dumps(manifest))
    for u in plan(tables, manifest, max_rows):
        statements += u.statements
        counts[u.table] += u.rows
        u.apply(new)
    return statements, new, counts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--manifest", default="state/d1-manifest.json")
    ap.add_argument("--out", default="-")
    ap.add_argument("--max-rows", type=int, default=None, help="地震の行数の上限(過去分の初回投入を数日に分ける)")
    ap.add_argument("--state", default="state", help="取得元の鮮度(source_status)を読む場所")
    args = ap.parse_args()
    mpath = Path(args.manifest)
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
    statements, new_manifest, counts = diff(build(Path(args.data), Path(args.state)), manifest, args.max_rows)
    sql = "\n".join(statements)
    print(sql) if args.out == "-" else Path(args.out).write_text(sql + "\n")
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(new_manifest, sort_keys=True))
    print("-- " + json.dumps(counts), flush=True) if args.out != "-" else None


if __name__ == "__main__":
    main()
