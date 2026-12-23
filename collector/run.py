"""1 回分の収集。`python -m collector.run [--only KEY] [--force]`

取得元ごとに独立して動く。1 つが拒否されても他は続ける。解析が 0 件なら etag を進めず、
終了コードを 1 にして GitHub Actions 上で赤く見せる(レイアウト変更の合図)。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone

from . import due, ledger, pagasa_dams, pagasa_ffws, pagasa_regional, pagasa_tcb, phivolcs_eq, phivolcs_volcano, tcb_parse
from .fetch import Blocked, Stopped, fetch, load_state, save_state
from .store import DATA, append_jsonl, replace_csv, upsert_csv

PHT = timezone(timedelta(hours=8))
PAUSE_SEC = 2  # 同じホストへ続けて行くときの間隔


def _skip(key: str, state: dict, now: datetime, force: bool) -> str | None:
    """見送るなら理由(cooldown / not due)、取りに行くなら None。判定は collector/due.py(state と手元の台帳の両方を見る)。

    state に地域ごとの記録(units)があれば、1 つでも対象の地域があれば None。
    """
    todo = due.plan(key, state, ledger.read(key), now, force)
    return None if any(d.ok for d in todo) else todo[0].reason


def _finish(key: str, state: dict, now: datetime, resp, ok: bool, note: str) -> None:
    state["last_fetch"] = now.isoformat()
    state["last_status"] = resp.status
    state["last_note"] = note
    if ok and resp.status == 200:
        state["etag"], state["last_modified"] = resp.etag, resp.last_modified
        state["last_ok"] = now.isoformat()
    for f in ("last_attempt", "fails", "next_ok_at", "last_error"):  # 失敗が続いていた間の記録(fetch.py)
        state.pop(f, None)
    save_state(key, state)


def save_eq_months(rows: list[dict]) -> tuple[int, bool]:
    """ページは月の全件を載せているので、月ごとのファイルを丸ごと置き換える。"""
    changed, ok = 0, True
    for month in sorted({phivolcs_eq.month_of(r) for r in rows}):
        part = [r for r in rows if phivolcs_eq.month_of(r) == month]
        n, fine = replace_csv(DATA / "earthquakes" / f"{month}.csv", phivolcs_eq.FIELDS, part, ["datetime_pht", "event_id"])
        changed, ok = changed + n, ok and fine
    return changed, ok


def run_eq(now, force) -> tuple[bool, str]:
    key, state = phivolcs_eq.KEY, load_state(phivolcs_eq.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    resp = fetch(key, phivolcs_eq.URL, state, now)
    if resp.status == 304:
        _finish(key, state, now, resp, True, "304")
        return True, "304 変更なし"
    rows = phivolcs_eq.parse(resp.text)
    changed, ok = save_eq_months(rows)
    ok = ok and len(rows) > 0
    note = f"{len(rows)} 行を解析、{changed} 行を更新" + ("" if ok else "(行数が急減。書かずに止めた)")
    _finish(key, state, now, resp, ok, note)
    return ok, note


def run_dams(now, force) -> tuple[bool, str]:
    key, state = pagasa_dams.KEY, load_state(pagasa_dams.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    resp = fetch(key, pagasa_dams.URL, state, now)
    if resp.status == 304:
        _finish(key, state, now, resp, True, "304")
        return True, "304 変更なし"
    today = now.astimezone(PHT).date()
    dams, watch = pagasa_dams.parse(resp.text, today)
    changed = 0
    for year in sorted({d["obs_date"][:4] for d in dams}):
        part = [d for d in dams if d["obs_date"][:4] == year]
        changed += upsert_csv(DATA / "dams" / f"{year}.csv", pagasa_dams.DAM_FIELDS, part, ["dam", "obs_date"], ["obs_date", "dam"])
    changed += upsert_csv(DATA / "flood_watch" / f"{today.year}.csv", pagasa_dams.WATCH_FIELDS, watch, ["date_pht", "sub_basin"], ["date_pht", "sub_basin"])
    ok = len(dams) > 0
    note = f"ダム {len(dams)} 行、流域 {len(watch)} 行を解析、{changed} 行を更新"
    _finish(key, state, now, resp, ok, note)
    return ok, note


def save_outlook(page: str, region: str, now: datetime) -> int | None:
    """週間予報を 1 件残す(注意報と同じ取得から読む)。新規なら 1、既出なら 0、読めなければ None。

    欄が無い・読めないときは記録だけして続ける。週間予報のせいで注意報の取得を失敗にしない。
    """
    try:
        o = pagasa_regional.parse_outlook(page, region)
        if not o:
            print(f"[{pagasa_regional.KEY}] {region}: 週間予報の欄が見つからない / 読めない(続ける)")
            return None
        o["first_seen_utc"] = now.isoformat()
        return append_jsonl(DATA / "outlook" / f"{o['issued_at'][:7]}.jsonl", [o], "id")
    except Exception as e:  # noqa: BLE001 — 週間予報は付け足し。ここで落とさない
        print(f"[{pagasa_regional.KEY}] {region}: 週間予報で失敗 {e!r}(続ける)")
        return None


def run_regional(now, force) -> tuple[bool, str]:
    key, state = pagasa_regional.KEY, load_state(pagasa_regional.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    fallback = now.astimezone(PHT).isoformat()
    total = fresh = pages_ok = 0
    outlook_ok = outlook_new = 0
    resp = None
    for region in pagasa_regional.REGIONS:
        resp = fetch(key, pagasa_regional.BASE + region, {}, now, unit=region)  # 動的ページなので条件付き GET は使わない
        # タブの入れ物(#thunderstorms)が見つからなければレイアウトが変わっている。
        if 'id="thunderstorms"' in resp.text and 'id="rainfalls"' in resp.text:
            pages_ok += 1
        items = pagasa_regional.parse(resp.text, region)
        for it in items:
            it["first_seen_utc"] = now.isoformat()
        total += len(items)
        for month in sorted({pagasa_regional.month_of(i, fallback) for i in items}):
            part = [i for i in items if pagasa_regional.month_of(i, fallback) == month]
            fresh += append_jsonl(DATA / "advisories" / f"{month}.jsonl", part, "id")
        got = save_outlook(resp.text, region, now)
        if got is not None:
            outlook_ok, outlook_new = outlook_ok + 1, outlook_new + got
        time.sleep(PAUSE_SEC)
    ok = pages_ok == len(pagasa_regional.REGIONS)
    note = (f"{pages_ok}/{len(pagasa_regional.REGIONS)} ページ、発令中 {total} 件、新規 {fresh} 件、"
            f"週間予報 {outlook_ok}/{len(pagasa_regional.REGIONS)}(新規 {outlook_new})")
    _finish(key, state, now, resp, ok, note)
    return ok, note


def save_tcb(page: str, now: datetime, stored: list[dict] | None = None,
             rejected: list[str] | None = None) -> tuple[int, int]:
    """発令中の公報を月のファイルに足す。(発令中の件数, 新しく足した件数) を返す。stored を渡すと足した行をそこへ入れる。

    公報として成立していない本文(発令終了後の PDF の一覧など。tcb_parse.not_bulletin)は保存せず、数にも入れない
    (「発令なし」と同じ扱い)。rejected を渡すと、はじいた理由をそこへ入れる。
    """
    snaps = []
    for s in pagasa_tcb.parse_all(page):
        why = tcb_parse.not_bulletin(tcb_parse.parse(s["text"]))
        if why:
            if rejected is not None:
                rejected.append(why)
        else:
            snaps.append(s)
    if not snaps:
        return 0, 0
    path = DATA / "tcb" / f"{now.astimezone(PHT).strftime('%Y-%m')}.jsonl"
    # 整える前に入った行は sha が本文と合わない(pagasa_tcb.py の説明)。本文そのものでも重なりを見る。
    have = {json.loads(ln)["text"] for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()} if path.exists() else set()
    fresh = [dict(s, fetched_utc=now.isoformat()) for s in snaps if s["text"] not in have]
    n = append_jsonl(path, fresh, "sha")
    if stored is not None and n:
        stored.extend(fresh)
    return len(snaps), n


SIGNAL_LINE = "[pagasa-tcb] ★ シグナル {n} 行を解析(書式は実物未確認 — docs/sources/pagasa-tcb.md を見て突き合わせる)"


def signal_watch(stored: list[dict], state: dict, now: datetime) -> tuple[int, bool]:
    """新しく足した公報のシグナルの行数と、「シグナルを見たのが初めてか」を返す。

    シグナルの読み方(collector/tcb_parse.py)は実物で確かめていない。行が出たら目に付く 1 行を出し、
    **初めて出た回だけ**赤くする(state の signals_seen_first に時刻を残す。2 回目からは緑のまま)。
    """
    n = sum(len(tcb_parse.parse(pagasa_tcb.clean_text(r["text"]))["signals"]) for r in stored)
    if not n:
        return 0, False
    first = not state.get("signals_seen_first")
    if first:
        state["signals_seen_first"] = now.isoformat()
    return n, first


def run_tcb(now, force) -> tuple[bool, str]:
    key, state = pagasa_tcb.KEY, load_state(pagasa_tcb.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    resp = fetch(key, pagasa_tcb.URL, {}, now)
    ok = "Tropical Cyclone" in resp.text
    stored: list[dict] = []
    rejected: list[str] = []
    active, fresh = save_tcb(resp.text, now, stored, rejected)
    note = "発令なし" if not active else f"公報あり{f'({active} 件)' if active > 1 else ''}、新規 {fresh} 件"
    if rejected:
        note += f"(公報でない本文 {len(rejected)} 件を保存せず: {rejected[0]})"
    first = False
    try:
        signals, first = signal_watch(stored, state, now)
    except Exception as e:  # noqa: BLE001 — 解析の失敗で公報の保存を止めない(本文は残っている)
        print(f"[{key}] ★ シグナルの解析に失敗: {e!r}(docs/sources/pagasa-tcb.md)")
        signals = 0
    if signals:
        print(SIGNAL_LINE.format(n=signals))
        note += f"、シグナル {signals} 行{'(初めて。書式を突き合わせる)' if first else ''}"
    _finish(key, state, now, resp, ok, note)
    return ok and not first, note


def run_ffws(now, force) -> tuple[bool, str]:
    key, state = pagasa_ffws.KEY, load_state(pagasa_ffws.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    at = pagasa_ffws.slot(now.astimezone(PHT))
    resp = fetch(key, pagasa_ffws.URL, {}, now, form={"ymdhm": at.strftime("%Y%m%d%H%M")})
    rows = pagasa_ffws.parse(resp.text, at)
    # 値が動いた観測所だけ残す(動かなくても 1 時間に 1 行)。リポジトリを膨らませないため。
    last: dict = state.setdefault("last", {})
    keep = []
    for r in rows:
        prev = last.get(r["station_code"])
        stale = not prev or now - datetime.fromisoformat(prev["at"]) >= timedelta(minutes=pagasa_ffws.KEEPALIVE_MIN)
        if stale or prev["wl"] != r["wl_m"] + r["flag"]:
            keep.append(r)
            last[r["station_code"]] = {"wl": r["wl_m"] + r["flag"], "at": now.isoformat()}
    changed = upsert_csv(DATA / "river_levels" / f"{at:%Y-%m}.csv", pagasa_ffws.FIELDS, keep, ["time_pht", "station_code"], ["time_pht", "station_code"])
    ok = len(rows) > 0
    note = f"{len(rows)} 観測所、{changed} 行を追加"
    _finish(key, state, now, resp, ok, note)
    return ok, note


def run_volcano(now, force) -> tuple[bool, str]:
    key, state = phivolcs_volcano.KEY, load_state(phivolcs_volcano.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    resp = fetch(key, phivolcs_volcano.URL, {}, now)
    today = now.astimezone(PHT).date()
    rows = phivolcs_volcano.parse(resp.text, today)
    changed = upsert_csv(DATA / "volcano_alert" / f"{today.year}.csv", phivolcs_volcano.FIELDS, rows, ["date_pht", "volcano"], ["date_pht", "volcano"])
    ok = len(rows) > 0
    note = f"{len(rows)} 火山、{changed} 行を更新"
    _finish(key, state, now, resp, ok, note)
    return ok, note


SOURCES = {
    phivolcs_eq.KEY: run_eq,
    pagasa_dams.KEY: run_dams,
    pagasa_regional.KEY: run_regional,
    pagasa_tcb.KEY: run_tcb,
    pagasa_ffws.KEY: run_ffws,
    phivolcs_volcano.KEY: run_volcano,
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=sorted(SOURCES))
    ap.add_argument("--force", action="store_true", help="最小間隔を無視する(クールダウンは無視しない)")
    args = ap.parse_args()

    now = datetime.now(timezone.utc).replace(microsecond=0)
    failed = False
    for key, fn in SOURCES.items():
        if args.only and key != args.only:
            continue
        try:
            ok, note = fn(now, args.force)
        except Stopped as e:  # 実行権の期限切れ・親が居ない。残りの取得元にも行かない
            print(f"[{key}] NG — 中断: {e}")
            failed = True
            break
        except Blocked as e:
            ok, note = False, f"停止: {e}"  # 初回は赤で気づけるようにする。以後はクールダウン中として緑。
        except Exception as e:  # noqa: BLE001 — 1 つの失敗で他の取得元を止めない
            ok, note = False, f"失敗: {e!r}"
        print(f"[{key}] {'ok' if ok else 'NG'} — {note}")
        failed |= not ok
        time.sleep(PAUSE_SEC)
    # 前の回が commit の前に止められていると、拒否の記録は手元の台帳にしか無い。state に写して共有する。
    if shared := ledger.share(SOURCES):
        print("手元の台帳にだけあったクールダウンを state に写した: " + "・".join(shared))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
