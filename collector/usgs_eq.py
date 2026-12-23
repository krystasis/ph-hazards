"""USGS の地震 GeoJSON フィード(PHIVOLCS の記録との照合用)。docs/sources/usgs-eq.md

**未承認。collector/run.py には登録していない。** run() は文書の status が approved でなければ通信せずに止まる。

- 照合のためだけに使う。地震の件数・規模・警報の元にしない(PHIVOLCS が正)。
- `tsunami_flag` は USGS の tsunami の値をそのまま残した物で、「海域の大きな地震」の印にすぎない。
  津波の有無や警報を表さないので、**保存しても警報に使わない**。
- 版(updated)ごとに 1 行を残す。同じ版の再送は足さない。
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import gate, store
from .fetch import fetch, in_cooldown, load_state, save_state

KEY = "usgs-eq"
_BASE = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/"
FEEDS = {"hour": _BASE + "all_hour.geojson", "day": _BASE + "all_day.geojson"}
MIN_INTERVAL_MIN = 5   # USGS 側のキャッシュは 60 秒。それより短くしても新しい物は来ない
GAP_MIN = 55           # 前回の成功からこれ以上空いたら、直近 1 時間では穴が空くので直近 1 日を取る
PHT = timezone(timedelta(hours=8))

# フィリピン周辺(南, 北, 西, 東)。PHIVOLCS の 2018〜2026 年の震央がほぼ収まる範囲に余白を足した。
BOX = (1.0, 23.0, 116.0, 131.0)

CONTENT = ["time_utc", "lat", "lon", "depth_km", "mag", "mag_type", "type", "status", "place", "net", "ids", "sources", "tsunami_flag"]
FIELDS = ["usgs_id", "updated_utc", *CONTENT, "changed", "first_seen_utc"]


@dataclass
class Parsed:
    rows: list[dict]
    total: int = 0          # フィードに入っていた件数(世界)
    outside: int = 0        # 範囲外
    bad: list[str] = field(default_factory=list)  # 時刻・座標・ID が欠けて使えない物


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _text(v) -> str:
    """欠測は空文字。0 と欠測を混ぜない。"""
    if v is None:
        return ""
    n = _number(v)
    return str(n) if n is not None else " ".join(str(v).split())


def _utc(ms) -> str:
    """UTC のミリ秒 → '2026-12-01T00:00:00.123Z'。float の誤差を避けて整数で割る。"""
    sec, rest = divmod(int(ms), 1000)
    return f"{datetime.fromtimestamp(sec, timezone.utc):%Y-%m-%dT%H:%M:%S}.{rest:03d}Z"


def _list(v) -> str:
    """',us1,at2,' → 'at2|us1'。並びが変わっただけの版を改訂と数えない。"""
    return "|".join(sorted({x.strip() for x in str(v or "").split(",") if x.strip()}))


def in_box(lat: float, lon: float) -> bool:
    s, n, w, e = BOX
    return s <= lat <= n and w <= lon <= e


def parse(text: str) -> Parsed:
    """フィード 1 本。形が違えば ValueError(0 件の正常なフィードと区別する)。"""
    doc = json.loads(text)
    if not isinstance(doc, dict) or doc.get("type") != "FeatureCollection" or not isinstance(doc.get("features"), list):
        raise ValueError("GeoJSON の FeatureCollection ではない")
    out = Parsed([], total=len(doc["features"]))
    for f in doc["features"]:
        p, geometry = f.get("properties") or {}, f.get("geometry") or {}
        eid = str(f.get("id") or "")
        lon, lat, depth = (list(geometry.get("coordinates") or []) + [None] * 3)[:3]
        lat, lon = _number(lat), _number(lon)
        if not eid or lat is None or lon is None or _number(p.get("time")) is None or _number(p.get("updated")) is None:
            out.bad.append(eid or "(id なし)")
            continue
        if not in_box(lat, lon):
            out.outside += 1
            continue
        out.rows.append({
            "usgs_id": eid,
            "updated_utc": _utc(p["updated"]),
            "time_utc": _utc(p["time"]),
            "lat": _text(lat),
            "lon": _text(lon),
            "depth_km": _text(_number(depth)),
            "mag": _text(_number(p.get("mag"))),
            "mag_type": _text(p.get("magType")),
            "type": _text(p.get("type")),
            "status": _text(p.get("status")),
            "place": _text(p.get("place")),
            "net": _text(p.get("net")),
            "ids": _list(p.get("ids")) or eid,
            "sources": _list(p.get("sources")),
            "tsunami_flag": "" if p.get("tsunami") is None else str(p["tsunami"]),
        })
    return out


def month_of(row: dict) -> str:
    """ファイルの月。PHIVOLCS の月別ファイルに合わせてフィリピン時間で分ける。"""
    return datetime.fromisoformat(row["time_utc"]).astimezone(PHT).strftime("%Y-%m")


def aliases(row: dict) -> set[str]:
    """同じ地震を指す ID。代表の ID は後から別の機関の物に替わることがある。"""
    return {row["usgs_id"], *row["ids"].split("|")} - {""}


def group_events(rows: list[dict]) -> list[list[dict]]:
    """版の行を地震ごとにまとめる(ID のどれかが共通なら同じ地震)。各組は updated の古い順。"""
    groups: list[tuple[set[str], list[dict]]] = []
    for r in rows:
        ids, members = aliases(r), [r]
        rest = []
        for g_ids, g_rows in groups:
            if g_ids & ids:
                ids, members = ids | g_ids, g_rows + members
            else:
                rest.append((g_ids, g_rows))
        groups = [*rest, (ids, members)]
    return [sorted(g, key=lambda r: r["updated_utc"]) for _, g in groups]


def read_history(root: Path, months: set[str] | None = None) -> dict[str, list[dict]]:
    """月 → 行。months を省くと全部。"""
    out = {}
    for p in sorted((root / "usgs_eq").glob("*.csv")):
        if months is None or p.stem in months:
            with p.open(newline="", encoding="utf-8") as f:
                out[p.stem] = list(csv.DictReader(f))
    return out


def around(month: str) -> set[str]:
    """前月・当月・翌月。"""
    first = datetime.strptime(month, "%Y-%m")
    return {(first - timedelta(days=1)).strftime("%Y-%m"), month, (first + timedelta(days=32)).strftime("%Y-%m")}


def save(rows: list[dict], root: Path, now: datetime) -> dict[str, int]:
    """版の履歴に足す。戻り値は new / revised / resent / stale の件数。

    - new: 初めての地震 / revised: updated か中身が進んだ版(`changed` に変わった欄。空なら updated だけ動いた)
    - resent: 同じ版の再送 / stale: 手元より古い版(配信側のキャッシュの遅れ)。どちらも足さない
    訂正で発生時刻が月をまたいでも、最初に入れた月のファイルに続けて足す(同じ地震を 2 つのファイルに分けない)。
    """
    count = {"new": 0, "revised": 0, "resent": 0, "stale": 0}
    months = set().union(*(around(month_of(r)) for r in rows)) if rows else set()
    history = read_history(root, months)
    add: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: r["updated_utc"]):
        known = [(m, h) for m, hs in history.items() for h in hs if aliases(h) & aliases(r)]
        if not known:
            kind, month, changed = "new", month_of(r), ""
        else:
            month, last = max(known, key=lambda x: x[1]["updated_utc"])
            diff = [k for k in ["usgs_id", *CONTENT] if last[k] != r[k]]
            changed = "|".join(diff)
            if r["updated_utc"] < last["updated_utc"]:
                kind = "stale"
            elif r["updated_utc"] == last["updated_utc"] and not diff:
                kind = "resent"
            else:
                kind = "revised"
        count[kind] += 1
        if kind in ("new", "revised"):
            row = {**r, "changed": changed, "first_seen_utc": now.isoformat()}
            history.setdefault(month, []).append(row)
            add.setdefault(month, []).append(row)
    for month, part in add.items():
        # updated が同じで中身だけ違う版も消さずに残すため、キーに changed まで入れる。
        store.upsert_csv(root / "usgs_eq" / f"{month}.csv", FIELDS, part, ["usgs_id", "updated_utc", "changed"], ["time_utc", "usgs_id", "updated_utc"])
    return count


def choose_feed(state: dict, now: datetime) -> str:
    """ふだんは直近 1 時間。初回と、成功が 55 分以上空いた後の 1 回だけ直近 1 日。"""
    last = state.get("last_ok")
    return "hour" if last and now - datetime.fromisoformat(last) < timedelta(minutes=GAP_MIN) else "day"


def run(now: datetime, force: bool = False, *, docs: Path | None = None, root: Path | None = None, get=fetch) -> tuple[bool, str]:
    """1 回分。collector/run.py の各取得元と同じ (ok, note) を返す。未承認なら通信も state の更新もせず NotApproved。"""
    gate.require_approved(KEY, docs)
    state = load_state(KEY)
    if in_cooldown(state, now):
        return True, "cooldown"
    last = state.get("last_fetch")
    if not force and last and now - datetime.fromisoformat(last) < timedelta(minutes=MIN_INTERVAL_MIN):
        return True, "not due"
    name = choose_feed(state, now)
    # 検証子(ETag)は URL ごとの物。2 本のフィードで混ぜない。
    marks = state.setdefault("feeds", {})
    state["etag"], state["last_modified"] = (marks.get(name) or [None, None])
    # 失敗しても最小間隔が効くよう、行く前に時刻を残す。
    state["last_fetch"] = now.isoformat()
    save_state(KEY, state)
    resp = get(KEY, FEEDS[name], state, now)
    state["last_status"] = resp.status
    if resp.status == 304:
        note = f"{name}: 304 変更なし"
    else:
        got = parse(resp.text)
        n = save(got.rows, root or store.DATA, now)
        note = (f"{name}: 世界 {got.total} 件、範囲内 {len(got.rows)} 件(新規 {n['new']}、改訂 {n['revised']}、"
                f"再送 {n['resent']}、古い版 {n['stale']})、使えない {len(got.bad)} 件")
        marks[name] = [resp.etag, resp.last_modified]
    state["last_ok"], state["last_note"] = now.isoformat(), note
    save_state(KEY, state)
    return True, note
