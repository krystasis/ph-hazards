"""取得元(と地域)ごとに「いま取りに行ってよいか」を決める。収集・Mac の入口・Actions の gate が同じこれを使う。

    python3 -m collector.due                     # 判定を 1 行ずつ出す。GITHUB_OUTPUT があれば run= を書く
    python3 -m collector.due --json              # scripts/cycle.py が読む形
    python3 -m collector.due --rev origin/main   # 作業ツリーでなく、そのコミットの state を見る

見るのは state/<key>.json(commit されて共有される)と手元の台帳(collector/ledger.py)の両方で、**遅い方**を採る。
1 つでも対象があれば走る。ほかの取得元が動いていることを理由に見送らない。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import ledger, pagasa_dams, pagasa_ffws, pagasa_regional, pagasa_tcb, phivolcs_eq, phivolcs_volcano
from .store import ROOT

SOURCES: dict[str, int] = {m.KEY: m.MIN_INTERVAL_MIN for m in (
    phivolcs_eq, pagasa_dams, pagasa_regional, pagasa_tcb, pagasa_ffws, phivolcs_volcano)}
UNITS: dict[str, list[str]] = {pagasa_regional.KEY: pagasa_regional.REGIONS}

BACKOFF_CAP_MIN = 58   # 失敗が続くときに延ばす上限(15 分おきの起動で 1 時間に 1 回)。これより長い取得元は元の間隔のまま
OVERDUE_MIN = 180      # 最小間隔に加えて、これだけ成功が無ければ「止まっている」
SANE_AHEAD = timedelta(days=2)  # 時計が狂った記録で永久に止まらないよう、これより先の「次」は無視する(クールダウンは別)


@dataclass(frozen=True)
class Due:
    key: str
    unit: str | None
    ok: bool
    reason: str               # due / not due / cooldown
    next_at: datetime | None


def _time(rec: dict, field: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(rec[field])
    except (KeyError, TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _units(state: dict) -> dict | None:
    """state が地域ごとの記録(units)を持っていればそれ。無ければ取得元ごとに判定する。"""
    u = state.get("units")
    return u if isinstance(u, dict) else None


def _next_at(rec: dict, interval: timedelta, now: datetime) -> list[datetime]:
    tries = [_time(rec, f) for f in ("last_fetch", "last_attempt", "attempt_at")]
    times = [t + interval for t in tries if t] + [t for t in [_time(rec, "next_ok_at")] if t]
    return [t for t in times if t <= now + SANE_AHEAD]


def plan(key: str, state: dict, rec: dict, now: datetime, force: bool = False) -> list[Due]:
    """rec は台帳。force は間隔だけを無視する(クールダウンは無視しない)。"""
    interval = timedelta(minutes=SOURCES.get(key, 0))
    host_cool = [t for t in (_time(state, "cooldown_until"), _time(rec, "cooldown_until")) if t]
    units = _units(state)
    if units is not None and key in UNITS:
        led = rec.get("units", {})
        targets = [(u, units.get(u) or {}, led.get(u) or {}) for u in UNITS[key]]
    else:
        targets = [(None, state, rec)]
    out = []
    for unit, s, r in targets:
        cool = max(host_cool + [t for t in (_time(s, "cooldown_until"), _time(r, "cooldown_until")) if t], default=None)
        wait = max(_next_at(s, interval, now) + _next_at(r, interval, now), default=None)
        if cool and now < cool:
            out.append(Due(key, unit, False, "cooldown", cool))
        elif wait and now < wait and not force:
            out.append(Due(key, unit, False, "not due", wait))
        else:
            out.append(Due(key, unit, True, "due", None))
    return out


def fail_count(state: dict, rec: dict, unit: str | None = None) -> int:
    """これまでに続けて失敗した回数。state と台帳のうち、後に試みた方の記録を信じる。"""
    if unit is not None:
        units = _units(state)
        state = state if units is None else units.get(unit) or {}
        rec = rec.get("units", {}).get(unit) or {}
    s = max((t for t in (_time(state, "last_fetch"), _time(state, "last_attempt")) if t), default=None)
    r = _time(rec, "attempt_at")
    newer = rec if r and (not s or r > s) else state
    return int(newer.get("fails") or 0)


def fail_delay(key: str, fails: int) -> timedelta:
    """fails 回続けて失敗したあと、次まで空ける時間。最小間隔より短くはしない。"""
    base = SOURCES.get(key, 0)
    return timedelta(minutes=max(base, min(base * 2 ** min(max(fails, 1) - 1, 10), BACKOFF_CAP_MIN)))


def overdue(key: str, state: dict, now: datetime) -> list[tuple[str, int | None]]:
    """長く成功していない取得元(地域)。(名前, 最後の成功からの分)。"""
    units = _units(state)
    targets = [(key, state)] if units is None or key not in UNITS else [
        (f"{key}/{u}", units.get(u) or {}) for u in UNITS[key]]
    out = []
    for name, s in targets:
        good = [t for t in [_time(s, "last_ok")] if t]
        if s.get("last_status") == 304 and _time(s, "last_fetch"):
            good.append(_time(s, "last_fetch"))  # 変更なしも成功。last_ok は 200 のときしか進まない
        if good:
            age = int((now - max(good)).total_seconds() // 60)
            if age > SOURCES[key] + OVERDUE_MIN:
                out.append((name, age))
        elif int(s.get("fails") or 0) >= 4 or _time(state, "cooldown_until"):
            out.append((name, None))
    return out


def _load(key: str, rev: str | None) -> dict:
    if rev:
        r = subprocess.run(["git", "show", f"{rev}:state/{key}.json"], capture_output=True, text=True, cwd=ROOT)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    p = ROOT / "state" / f"{key}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def survey(now: datetime, rev: str | None = None) -> dict:
    out = {"run": False, "share": [], "sources": [], "overdue": []}
    for key in SOURCES:
        try:
            state = _load(key, rev)
        except ValueError:
            # 壊れた state は収集側が NG として見せる。黙って見送らない。
            out["run"] = True
            out["sources"].append({"key": key, "unit": None, "ok": True, "reason": "state が読めない", "next_at": None})
            continue
        rec = ledger.read(key)
        for d in plan(key, state, rec, now):
            out["run"] |= d.ok
            out["sources"].append({"key": key, "unit": d.unit, "ok": d.ok, "reason": d.reason,
                                   "next_at": d.next_at.isoformat() if d.next_at else None})
        if ledger.newer_cooldown(state, rec) and now < _time(rec, "cooldown_until"):
            out["share"].append(key)
        out["overdue"] += [{"name": n, "age_min": a} for n, a in overdue(key, state, now)]
    return out


def lines(result: dict) -> list[str]:
    out = []
    for s in result["sources"]:
        name = s["key"] + (f"/{s['unit']}" if s["unit"] else "")
        out.append(f"{name}: {'取りに行く' if s['ok'] else '見送る'}({s['reason']}"
                   + (f"、次は {s['next_at']}" if s["next_at"] else "") + ")")
    out += [f"止まっている: {o['name']}(" + (f"最後の成功から {o['age_min']} 分" if o["age_min"] is not None else "成功の記録なし") + ")"
            for o in result["overdue"]]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rev")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = survey(datetime.now(timezone.utc).replace(microsecond=0), args.rev)
    print(json.dumps(result, ensure_ascii=False) if args.json else "\n".join(lines(result)))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"run={'true' if result['run'] else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
