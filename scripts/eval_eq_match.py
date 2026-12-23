"""照合のしきい値(仮説: 90 秒・50 km)を実データで測る。通信なし。**承認後、記録が溜まってから使う。**

    python3 -m scripts.eval_eq_match            # data/usgs_eq と data/earthquakes を読む。何も書かない

しきい値ごとに 一致 / 保留 / 不一致 の件数と、「偶然の一致」の目安を出す。偶然の一致は、USGS の時刻を
±1〜3 時間ずらして同じ照合をしたときの候補ありの割合(ずらせば本物の相手は居ないはず)。余震が続く期間は高めに出る。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

from collector import store, usgs_eq
from collector.eq_match import match, read_phivolcs

SECONDS = (30, 60, 90, 120, 180)
KILOMETRES = (25, 50, 75, 100, 150)
SHIFTS_H = (-3, -2, -1, 1, 2, 3)


def quantiles(values: list[float]) -> str:
    v = sorted(values)
    if not v:
        return "なし"
    return " / ".join(f"{v[min(len(v) - 1, int(len(v) * q))]:.1f}" for q in (0.5, 0.9, 0.95)) + f" / 最大 {v[-1]:.1f}(n={len(v)})"


def shifted(rows: list[dict], hours: int) -> list[dict]:
    def move(s: str) -> str:
        return (datetime.fromisoformat(s) + timedelta(hours=hours)).isoformat()
    return [{**r, "time_utc": move(r["time_utc"])} for r in rows]


def evaluate(usgs: list[dict], phivolcs: list[dict]) -> list[dict]:
    out = []
    for sec in SECONDS:
        for dist in KILOMETRES:
            rows = [r for r in match(usgs, phivolcs, sec, dist) if r["result"] != "pending"]
            chance = [r for h in SHIFTS_H for r in match(shifted(usgs, h), phivolcs, sec, dist) if r["result"] != "pending"]
            out.append({
                "sec": sec, "km": dist, "n": len(rows),
                **{k: sum(r["result"] == k for r in rows) for k in ("matched", "hold", "unmatched")},
                "chance": sum(r["candidates"] > 0 for r in chance) / len(chance) if chance else 0.0,
            })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data", nargs="?", type=Path, default=store.DATA)
    root = ap.parse_args().data
    history = usgs_eq.read_history(root)
    if not history:
        print("未測定: data/usgs_eq に記録が無い(取得元が未承認)")
        return 0
    usgs = [r for rows in history.values() for r in rows]
    phivolcs = read_phivolcs(root, set().union(*map(usgs_eq.around, history)))
    print("秒\tkm\t件数\t一致\t保留\t不一致\t偶然の一致の目安")
    for r in evaluate(usgs, phivolcs):
        print(f"{r['sec']}\t{r['km']}\t{r['n']}\t{r['matched']}\t{r['hold']}\t{r['unmatched']}\t{r['chance']:.1%}")
    wide = [r for r in match(usgs, phivolcs, max(SECONDS), max(KILOMETRES)) if r["result"] == "matched"]
    print("\nいちばん広いしきい値で一致した組の差(中央 / 90% / 95%)")
    for name, field in (("時刻差の絶対値(秒)", "time_diff_s"), ("距離(km)", "distance_km"), ("規模の差の絶対値", "mag_diff")):
        print(f"  {name}: {quantiles([abs(float(r[field])) for r in wide if r[field]])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
