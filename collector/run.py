"""1 回分の収集。`python -m collector.run [--only KEY] [--force]`

取得元ごとに独立して動く。1 つが拒否されても他は続ける。解析が 0 件なら etag を進めず、
終了コードを 1 にして GitHub Actions 上で赤く見せる(レイアウト変更の合図)。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


FAILURE_FIELDS = ("last_attempt", "fails", "next_ok_at", "last_error")  # 失敗が続いていた間の記録(fetch.py)


def _finish(key: str, state: dict, now: datetime, resp, ok: bool, note: str, changed: bool = False) -> None:
    """応えがあった回の記録。

    last_ok = 最後に**確認**できた時刻(304 も含む)。last_changed = 最後に**内容が変わった**時刻(304 では動かない)。
    """
    state["last_fetch"] = now.isoformat()
    state["last_status"] = resp.status
    state["last_note"] = note
    if ok:
        state["last_ok"] = now.isoformat()
        if resp.status == 200:
            state["etag"], state["last_modified"] = resp.etag, resp.last_modified
        if changed:
            state["last_changed"] = now.isoformat()
    for f in FAILURE_FIELDS:
        state.pop(f, None)
    save_state(key, state)


def _unchanged(key: str, state: dict, now: datetime, resp, held: list[Path]) -> tuple[bool, str]:
    """304。前に確定したデータ(held)が手元にあるときだけ「確認できた」とする。データと発表時刻には触らない。

    検証子を送っていない 304 は、ここに来る前に fetch() が失敗として扱う。
    """
    ok = bool(held) and all(p.is_file() and p.stat().st_size for p in held)
    if not ok:
        state.pop("etag", None)            # 次の回は無条件で取り直す
        state.pop("last_modified", None)
    note = "304 変更なし" if ok else "304 だが、対応するデータが手元に無い(次は全文を取り直す)"
    _finish(key, state, now, resp, ok, note)
    return ok, note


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
        return _unchanged(key, state, now, resp, sorted((DATA / "earthquakes").glob("*.csv"))[-1:])
    rows = phivolcs_eq.parse(resp.text)
    changed, ok = save_eq_months(rows)
    ok = ok and len(rows) > 0
    note = f"{len(rows)} 行を解析、{changed} 行を更新" + ("" if ok else "(行数が急減。書かずに止めた)")
    _finish(key, state, now, resp, ok, note, changed > 0)
    return ok, note


def run_dams(now, force) -> tuple[bool, str]:
    key, state = pagasa_dams.KEY, load_state(pagasa_dams.KEY)
    if why := _skip(key, state, now, force):
        return True, why
    resp = fetch(key, pagasa_dams.URL, state, now)
    if resp.status == 304:
        return _unchanged(key, state, now, resp, sorted((DATA / "dams").glob("*.csv"))[-1:])
    today = now.astimezone(PHT).date()
    dams, watch = pagasa_dams.parse(resp.text, today)
    changed = 0
    for year in sorted({d["obs_date"][:4] for d in dams}):
        part = [d for d in dams if d["obs_date"][:4] == year]
        changed += upsert_csv(DATA / "dams" / f"{year}.csv", pagasa_dams.DAM_FIELDS, part, ["dam", "obs_date"], ["obs_date", "dam"])
    changed += upsert_csv(DATA / "flood_watch" / f"{today.year}.csv", pagasa_dams.WATCH_FIELDS, watch, ["date_pht", "sub_basin"], ["date_pht", "sub_basin"])
    ok = len(dams) > 0
    note = f"ダム {len(dams)} 行、流域 {len(watch)} 行を解析、{changed} 行を更新"
    _finish(key, state, now, resp, ok, note, changed > 0)
    return ok, note


def _read_outlook(page: str, region: str, now: datetime) -> tuple[str, int] | None:
    """週間予報を 1 件残して (発表の id, 新規なら 1) を返す。欄が無い・読めないときは None。"""
    try:
        o = pagasa_regional.parse_outlook(page, region)
        if not o:
            print(f"[{pagasa_regional.KEY}] {region}: 週間予報の欄が見つからない / 読めない(続ける)")
            return None
        o["first_seen_utc"] = now.isoformat()
        return o["id"], append_jsonl(DATA / "outlook" / f"{o['issued_at'][:7]}.jsonl", [o], "id")
    except Exception as e:  # noqa: BLE001 — 週間予報は付け足し。ここで落とさない
        print(f"[{pagasa_regional.KEY}] {region}: 週間予報で失敗 {e!r}(続ける)")
        return None


def save_outlook(page: str, region: str, now: datetime) -> int | None:
    """週間予報を 1 件残す(注意報と同じ取得から読む)。新規なら 1、既出なら 0、読めなければ None。

    欄が無い・読めないときは記録だけして続ける。週間予報のせいで注意報の取得を失敗にしない。
    """
    got = _read_outlook(page, region, now)
    return got[1] if got else None


def _save_advisories(items: list[dict], now: datetime) -> int:
    fallback = now.astimezone(PHT).isoformat()
    for it in items:
        it["first_seen_utc"] = now.isoformat()
    fresh = 0
    for month in sorted({pagasa_regional.month_of(i, fallback) for i in items}):
        part = [i for i in items if pagasa_regional.month_of(i, fallback) == month]
        fresh += append_jsonl(DATA / "advisories" / f"{month}.jsonl", part, "id")
    return fresh


def _record(unit: dict, product: str, now: datetime, outcome: str, ids: list[str] = (), note: str = "") -> None:
    """地区 × 種類の結果を残す(D1 の source_unit_status の元)。

    確認できなかった回は outcome と checked_at だけを変え、ok_at・件数・一覧は最後に確認できた値のまま。
    取れなかったことを 0 件や解除に変えないため。1 度も確認できていなければ件数は null。
    """
    rec = unit.setdefault(product, {"ok_at": "", "item_count": None, "active_ids": None})
    at = now.isoformat()
    if outcome in pagasa_regional.CONFIRMED:
        if rec["active_ids"] != list(ids):
            rec["changed_at"] = at
        rec.update(ok_at=at, item_count=len(ids), active_ids=list(ids))
    rec.update(outcome=outcome, checked_at=at, note=note)


def _why(e: Exception) -> str:
    """公開される記録に残す短い理由(手元のパスなどが混ざらないよう、例外の本文は入れない)。"""
    return f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__


def run_regional(now, force) -> tuple[bool, str]:
    """5 地区を独立に取る。1 地区の失敗で残りを止めない。拒否だけは同じホストなので残りにも行かない。"""
    key, regions = pagasa_regional.KEY, pagasa_regional.REGIONS
    state = load_state(key)
    todo = due.plan(key, state, ledger.read(key), now, force)
    if not any(d.ok for d in todo):
        return True, todo[0].reason
    wanted = {d.unit for d in todo if d.ok}
    # 毎回同じ地区が最後にならないよう、始める地区を回ごとに 1 つずらす。
    first = regions.index(state["next_unit"]) if state.get("next_unit") in regions else 0
    state["next_unit"] = regions[(first + 1) % len(regions)]
    state["units"] = {r: (state.get("units") or {}).get(r) or {} for r in regions}
    save_state(key, state)     # fetch() の失敗の記録は、保存済みの units に足される

    confirmed, failed, stop, answered = set(), [], None, None
    total = fresh = outlook_ok = outlook_new = tried = 0
    for region in regions[first:] + regions[:first]:
        if None not in wanted and region not in wanted:
            continue
        if tried:
            time.sleep(PAUSE_SEC)
        resp = None
        outcome = "unreachable"
        try:
            resp = fetch(key, pagasa_regional.BASE + region, {}, now, unit=region)  # 動的ページなので条件付き GET は使わない
        except Stopped as e:
            stop = e
            break
        except Blocked as e:
            stop, outcome, note = e, "blocked", "取得元に拒否された"
        except Exception as e:  # noqa: BLE001 — 通信断など。ほかの地区は続ける
            note = _why(e)
            print(f"[{key}] {region}: 取得できない {e!r}(ほかの地区は続ける)")
        tried += 1
        state = load_state(key)     # fetch() が失敗・拒否を書き足していることがある
        unit = state["units"][region]
        if resp is None:
            for product in pagasa_regional.PRODUCTS:
                _record(unit, product, now, outcome, note=note)
        else:
            answered = resp
            for f in FAILURE_FIELDS:
                unit.pop(f, None)
            unit.update(last_fetch=now.isoformat(), last_status=resp.status)
            ids: list[str] = []
            try:
                got = pagasa_regional.read(resp.text, region)
                outcome, note, ids = got.outcome, got.note, [i["id"] for i in got.items]
                fresh += _save_advisories(got.items, now)
                total += len(ids)
            except Exception as e:  # noqa: BLE001 — 解析・保存の失敗。確認できたことにしない
                outcome, note = "unparseable", _why(e)
                print(f"[{key}] {region}: 読み取りに失敗 {e!r}(ほかの地区は続ける)")
            _record(unit, "advisories", now, outcome, ids, note)
            if outcome in pagasa_regional.CONFIRMED:
                unit["last_ok"] = now.isoformat()   # collector/due.py が「長く成功していない地区」を見る
                confirmed.add(region)
            week = _read_outlook(resp.text, region, now)
            if week:
                outlook_ok, outlook_new = outlook_ok + 1, outlook_new + week[1]
            _record(unit, "outlook", now, *(("issued", [week[0]]) if week else ("unparseable", [], "欄が無いか読めない")))
        if outcome not in pagasa_regional.CONFIRMED:
            failed.append(f"{region}({outcome}{': ' + note if note else ''})")
        save_state(key, state)
        if stop:
            break

    if tried:
        ok = len(confirmed) == len(regions)     # 取得元としての確認は、この回に 5 地区とも確認できたときだけ
        note = (f"{len(confirmed)}/{len(regions)} ページ、発令中 {total} 件、新規 {fresh} 件、"
                f"週間予報 {outlook_ok}/{len(regions)}(新規 {outlook_new})")
        if failed:
            note += "、確認できず: " + "・".join(failed)
        state = load_state(key)
        state.update(last_fetch=now.isoformat(), last_note=note)
        if answered:
            state["last_status"] = answered.status
            for f in FAILURE_FIELDS:
                state.pop(f, None)
        if ok:
            state["last_ok"] = now.isoformat()
        if fresh or outlook_new:
            state["last_changed"] = now.isoformat()
        save_state(key, state)
    if stop:
        raise stop
    return not failed, note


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


SIGNAL_LINE = "[pagasa-tcb] ★ シグナル {n} 行を解析(段階の番号の取り方は docs/sources/pagasa-tcb.md)"
UNREAD_LINE = "[pagasa-tcb] ★ シグナルの欄を読み切れない公報 {n} 件(docs/sources/pagasa-tcb.md を見て書式を突き合わせる)"


def signal_watch(stored: list[dict], state: dict, now: datetime) -> tuple[int, bool]:
    """新しく足した公報のシグナルの行数と、「シグナルを見たのが初めてか」を返す。

    行が出たら目に付く 1 行を出し、**初めて出た回だけ**赤くする(state の signals_seen_first に時刻を残す。2 回目からは緑のまま)。
    番号の見出しのタグ(signal_html)が残る初めての公報を、人が突き合わせるため。
    """
    n = sum(len(_parse_tcb(r)["signals"]) for r in stored)
    if not n:
        return 0, False
    first = not state.get("signals_seen_first")
    if first:
        state["signals_seen_first"] = now.isoformat()
    return n, first


def _parse_tcb(r: dict) -> dict:
    return tcb_parse.parse(pagasa_tcb.clean_text(r["text"]), signal_html=r.get("signal_html"))


def signal_unread(stored: list[dict], state: dict, now: datetime) -> tuple[int, bool]:
    """新しく足した公報のうちシグナルの欄を読み切れなかった数と、「その台風で初めてか」。**台風ごとに**初めての回だけ赤くする
    (state の signals_unread_first に {台風の名前: 時刻} を残す。1 度きりにすると、次に書式が変わったときに気付けない)。

    行が 0 のまま黙って緑で通ると、書式が変わったことに気付けない(2026-10 の Rosal がそうだった)。
    """
    unread = [a["name"] or "?" for a in map(_parse_tcb, stored) if a["signal_status"]["status"] in ("partial", "unreadable")]
    if not unread:
        return 0, False
    seen = state.setdefault("signals_unread_first", {})
    new = set(unread) - set(seen)
    seen.update(dict.fromkeys(sorted(new), now.isoformat()))
    return len(unread), bool(new)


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
        unread, first_unread = signal_unread(stored, state, now)
    except Exception as e:  # noqa: BLE001 — 解析の失敗で公報の保存を止めない(本文は残っている)
        print(f"[{key}] ★ シグナルの解析に失敗: {e!r}(docs/sources/pagasa-tcb.md)")
        signals, unread, first_unread = 0, 0, False
    if signals:
        print(SIGNAL_LINE.format(n=signals))
        note += f"、シグナル {signals} 行{'(初めて。書式を突き合わせる)' if first else ''}"
    if unread:
        print(UNREAD_LINE.format(n=unread))
        note += f"、シグナルを読み切れない公報 {unread} 件"
    _finish(key, state, now, resp, ok, note, fresh > 0)
    return ok and not first and not first_unread, note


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
    _finish(key, state, now, resp, ok, note, changed > 0)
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
    _finish(key, state, now, resp, ok, note, changed > 0)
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
