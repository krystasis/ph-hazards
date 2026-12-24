"""手元の台帳。「いつ取りに行ったか」「いつまで行ってはいけないか」を、その場で消えない所へ書く。

state/<key>.json は commit されて初めて残る。取得の直後に止められると、拒否された事実も取りに行った事実も
作業領域ごと消え、次の回が同じ取得元へすぐ行き直してしまう。そこで、リクエストの前と結果が分かった直後に
ここへ書く(tmp に書いて rename。書けなければ取りに行かない)。

置き場は環境変数 PH_HAZARDS_LEDGER(予備は clone の logs/ledger)。無ければリポジトリの logs/ledger。
etag は入れない: データを commit できなかった回の etag を覚えると、次が 304 になって取りこぼす。

    python3 -m collector.ledger     # 台帳の時刻を state に写す(データを捨てた回が、拒否と試行の記録だけ残すため)
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .store import ROOT, write_atomic

ENV = "PH_HAZARDS_LEDGER"


def directory() -> Path:
    return Path(os.environ.get(ENV) or ROOT / "logs" / "ledger")


def read(key: str) -> dict:
    """読めないときは「そのファイルが書かれた時刻に取りに行った」とみなす(分からないなら間隔ぶん待つ)。"""
    p = directory() / f"{key}.json"
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(rec, dict):
            return rec
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    try:
        at = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).replace(microsecond=0)
    except OSError:
        at = datetime.now(timezone.utc).replace(microsecond=0)
    return {"attempt_at": at.isoformat()}


def _write(key: str, rec: dict) -> None:
    write_atomic(directory() / f"{key}.json", json.dumps(rec, ensure_ascii=False, indent=2, sort_keys=True) + "\n", sync=True)


def _targets(rec: dict, unit: str | None) -> list[dict]:
    """取得元の欄と、(あれば)地域の欄。"""
    return [rec] if unit is None else [rec, rec.setdefault("units", {}).setdefault(unit, {})]


def attempt(key: str, now: datetime, next_ok: datetime, unit: str | None = None) -> None:
    """リクエストの前に呼ぶ。ここから先で止められても、next_ok までは行き直さない。"""
    rec = read(key)
    for t in _targets(rec, unit):
        t["attempt_at"], t["next_ok_at"] = now.isoformat(), next_ok.isoformat()
    _write(key, rec)


def success(key: str, unit: str | None = None) -> None:
    rec = read(key)
    for t in _targets(rec, unit):
        t.pop("fails", None)
        t.pop("last_error", None)
    _write(key, rec)


def failure(key: str, fails: int, next_ok: datetime, detail: str, unit: str | None = None) -> None:
    rec = read(key)
    for t in _targets(rec, unit):
        t.update(fails=fails, next_ok_at=next_ok.isoformat(), last_error=detail)
    _write(key, rec)


def block(key: str, until: datetime, last_block: dict) -> None:
    """拒否。取得元(ホスト)ごと止めるので、地域には分けない。"""
    rec = read(key)
    rec.update(cooldown_until=until.isoformat(), last_block=last_block)
    _write(key, rec)


def newer_cooldown(state: dict, rec: dict) -> bool:
    """台帳だけが知っている(まだ commit で共有されていない)クールダウンがあるか。"""
    mine, shared = rec.get("cooldown_until"), state.get("cooldown_until")
    return bool(mine) and (not shared or datetime.fromisoformat(mine) > datetime.fromisoformat(shared))


def merge(state: dict, rec: dict, attempts: bool = False) -> bool:
    """台帳の記録を state に写す。変わったら True。attempts=True なら取りに行った時刻と失敗の数も写す。"""
    before = json.dumps(state, sort_keys=True)
    if newer_cooldown(state, rec):
        state["cooldown_until"] = rec["cooldown_until"]
        if rec.get("last_block"):
            state["last_block"] = rec["last_block"]
    if attempts:
        pairs = [(state, rec)]
        if isinstance(state.get("units"), dict):
            pairs += [(state["units"].setdefault(u, {}), r) for u, r in rec.get("units", {}).items()]
        for s, r in pairs:
            at = r.get("attempt_at")
            seen = max((s[f] for f in ("last_fetch", "last_attempt") if s.get(f)), default="")
            if at and (not seen or datetime.fromisoformat(at) > datetime.fromisoformat(seen)):
                s["last_attempt"] = at
                for f in ("fails", "next_ok_at", "last_error"):
                    if r.get(f):
                        s[f] = r[f]
    return json.dumps(state, sort_keys=True) != before


def share(keys, attempts: bool = False) -> list[str]:
    """state/<key>.json に写して、変えた key を返す。"""
    from .fetch import load_state, save_state
    done = []
    for key in keys:
        state = load_state(key)
        if merge(state, read(key), attempts):
            save_state(key, state)
            done.append(key)
    return done


if __name__ == "__main__":
    from .due import SOURCES
    print("台帳から state へ写した:", "・".join(share(SOURCES, attempts=True)) or "なし")
    sys.exit(0)
