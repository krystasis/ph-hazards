"""PHIVOLCS と USGS の地震の記録の照合(通信なし)。docs/sources/usgs-eq.md

    python3 -m collector.eq_match            # data/usgs_eq と data/earthquakes から data/eq_crosscheck/YYYY-MM.csv を作る

- 結果は別の表に置くだけ。`data/earthquakes/` を書き換えない。USGS の記録を地震の件数に足さない。
- 「時刻差 90 秒以内・距離 50 km 以内」は**仮説**(実データで未測定。scripts/eval_eq_match.py で確かめる)。
- 1 対 1 に決まらなければ `hold`。近い方を勝手に選ばない。
"""
from __future__ import annotations

import argparse
import csv
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import store, usgs_eq

MAX_SEC = 90.0
MAX_KM = 50.0

FIELDS = [
    "usgs_id", "result", "candidates", "candidate_ids", "rule",
    "usgs_time_utc", "usgs_lat", "usgs_lon", "usgs_depth_km", "usgs_mag", "usgs_mag_type", "usgs_status",
    "usgs_ids", "usgs_updated_utc", "usgs_versions",
    "phivolcs_event_id", "phivolcs_time_pht", "phivolcs_time_precision", "phivolcs_lat", "phivolcs_lon",
    "phivolcs_depth_km", "phivolcs_mag", "phivolcs_bulletin",
    "time_diff_s", "distance_km", "mag_diff",
]

_SEC = re.compile(r"(\d{4})_(\d{4})_(\d{6})(?=[_.B])")


@dataclass
class Quake:
    """照合に使う形に直した PHIVOLCS の 1 行。発生時刻は [start, start + width) のどこか。"""
    row: dict
    start: datetime
    width: float   # 秒。0 = 秒まで分かる、60 = 分まで
    lat: float
    lon: float


def km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """大円距離(半径 6371 km の球)。"""
    a, b = math.radians(lat1), math.radians(lat2)
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def phivolcs(row: dict) -> Quake | None:
    """表の時刻は分まで(秒は切り捨て)。リンク先のファイル名に UTC の秒があり、分が表と一致するときだけ秒を使う。"""
    try:
        lat, lon = float(row["lat"]), float(row["lon"])
        start, width = datetime.fromisoformat(row["datetime_pht"]), 60.0
    except ValueError:
        return None
    m = _SEC.search(row.get("bulletin", "").rsplit("/", 1)[-1])
    if m:
        try:
            exact = datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            exact = None
        if exact and exact.replace(second=0) == start:
            start, width = exact, 0.0
    return Quake(row, start, width, lat, lon)


def time_diff(usgs: datetime, q: Quake) -> float:
    """USGS − PHIVOLCS(秒)。分までしか分からない記録は、その 1 分間のどこかとみなし、中に入れば 0。"""
    d = (usgs - q.start).total_seconds()
    return d if d < 0 else max(0.0, d - q.width)


def match(usgs_rows: list[dict], phivolcs_rows: list[dict], max_sec: float = MAX_SEC, max_km: float = MAX_KM) -> list[dict]:
    """USGS の地震 1 つにつき 1 行。usgs_rows は版の履歴(最新の版で照合する)。

    matched = 互いに唯一の候補 / hold = どちらかの側に候補が複数 / unmatched = 候補なし /
    pending = PHIVOLCS の記録がまだその時刻まで届いていない(「載っていない」とは言えない)
    """
    quakes = [q for q in map(phivolcs, phivolcs_rows) if q]
    covered = max((q.start for q in quakes), default=None)
    events = []
    for versions in usgs_eq.group_events(usgs_rows):
        u = versions[-1]
        if u["type"] != "earthquake" or u["status"] == "deleted":
            continue
        at = datetime.fromisoformat(u["time_utc"])
        near = []
        for i, q in enumerate(quakes):
            dt = time_diff(at, q)
            if abs(dt) <= max_sec:
                d = km(float(u["lat"]), float(u["lon"]), q.lat, q.lon)
                if d <= max_km:
                    near.append((i, dt, d))
        events.append((u, len(versions), at, near))
    claimed: dict[int, int] = {}
    for _, _, _, near in events:
        for i, _, _ in near:
            claimed[i] = claimed.get(i, 0) + 1

    out = []
    for u, versions, at, near in events:
        if not near:
            result = "unmatched" if covered and at <= covered else "pending"
        elif len(near) == 1 and claimed[near[0][0]] == 1:
            result = "matched"
        else:
            result = "hold"
        row = {f: "" for f in FIELDS} | {
            "usgs_id": u["usgs_id"], "result": result, "candidates": len(near),
            "candidate_ids": "|".join(quakes[i].row["event_id"] for i, _, _ in near),
            "rule": f"{max_sec:g}s/{max_km:g}km",
            "usgs_time_utc": u["time_utc"], "usgs_lat": u["lat"], "usgs_lon": u["lon"], "usgs_depth_km": u["depth_km"],
            "usgs_mag": u["mag"], "usgs_mag_type": u["mag_type"], "usgs_status": u["status"], "usgs_ids": u["ids"],
            "usgs_updated_utc": u["updated_utc"], "usgs_versions": versions,
        }
        if result == "matched":
            i, dt, d = near[0]
            q = quakes[i]
            row |= {
                "phivolcs_event_id": q.row["event_id"], "phivolcs_time_pht": q.row["datetime_pht"],
                "phivolcs_time_precision": "min" if q.width else "sec",
                "phivolcs_lat": q.row["lat"], "phivolcs_lon": q.row["lon"], "phivolcs_depth_km": q.row["depth_km"],
                "phivolcs_mag": q.row["mag"], "phivolcs_bulletin": q.row["bulletin"],
                "time_diff_s": f"{dt:.1f}", "distance_km": f"{d:.1f}",
                "mag_diff": f"{float(u['mag']) - float(q.row['mag']):.1f}" if u["mag"] and q.row["mag"] else "",
            }
        out.append(row)
    return out


def read_phivolcs(root: Path, months: set[str]) -> list[dict]:
    rows = []
    for m in sorted(months):
        p = root / "earthquakes" / f"{m}.csv"
        if p.exists():
            with p.open(newline="", encoding="utf-8") as f:
                rows += csv.DictReader(f)
    return rows


def build(root: Path) -> dict[str, dict[str, int]]:
    """履歴のある月をすべて作り直す(導出物なので丸ごと置き換える)。月 → 結果ごとの件数を返す。

    候補の取り合いが月の境界でも正しく分かるよう、前後の月も一緒に照合してから、その月の分だけを書く。
    """
    history = usgs_eq.read_history(root)
    summary = {}
    for month in history:
        near = usgs_eq.around(month)
        usgs = [r for m in sorted(near) for r in history.get(m, [])]
        own = {r["usgs_id"] for r in history[month]}
        rows = [r for r in match(usgs, read_phivolcs(root, near)) if r["usgs_id"] in own]
        store.replace_csv(root / "eq_crosscheck" / f"{month}.csv", FIELDS, rows, ["usgs_time_utc", "usgs_id"], min_ratio=0)
        summary[month] = {k: sum(r["result"] == k for r in rows) for k in ("matched", "hold", "unmatched", "pending")}
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="PHIVOLCS と USGS の照合(通信なし)")
    ap.add_argument("data", nargs="?", type=Path, default=store.DATA)
    summary = build(ap.parse_args().data)
    for month, n in summary.items():
        print(month, n)
    if not summary:
        print("data/usgs_eq が無い(未承認のため、まだ取得していない)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
