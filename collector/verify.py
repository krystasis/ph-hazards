"""commit する前に、収集が書いた物を確かめる(通信なし。変わったファイルだけ見るので 1 秒かからない)。

    python3 -m collector.verify                 # 変更を HEAD と比べる。だめな物があれば 1
    python3 -m collector.verify --base origin/main
    python3 -m collector.verify --revert        # だめな取得元のファイルだけ元に戻す(戻したら 1 のまま)
    python3 -m collector.verify --revert-all    # 収集器の外のファイルも戻す・消す(使い捨ての作業ツリー専用。予備と Actions が使う)

1 つの取得元の壊れた出力で、ほかの取得元の分まで捨てない。戻すときは取得元ごと(データと state を一緒に)戻し、
取りに行った時刻と拒否の記録だけを手元の台帳から state に写す。
収集器の外のファイル(編集中のコードなど)は、--revert では報告だけして触らない。

見ること: 変更が収集器の書く場所(data/ と state/)に限られる / 消えたファイルが無い / state の JSON が読め、
クールダウンが短くなっていない / 地区別の記録(units)が辻褄の合う形で、指している発表が data/ に実在する / CSV のヘッダと列数が合い、行が急に減っていない / JSONL は追記だけで、足した行が読める。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import subprocess
import sys
from datetime import datetime

from . import ledger, pagasa_dams, pagasa_ffws, pagasa_regional, phivolcs_eq, phivolcs_volcano
from .due import SOURCES
from .store import ROOT

# 場所 → (取得元, CSV の列 / JSONL の id 欄, 行数が元のこの割合を下回ったら異常)
CSV = {
    "data/earthquakes/": (phivolcs_eq.KEY, phivolcs_eq.FIELDS, 0.95),  # 取得元の訂正・削除に追従する(store.replace_csv と同じ幅)
    "data/dams/": (pagasa_dams.KEY, pagasa_dams.DAM_FIELDS, 1.0),
    "data/flood_watch/": (pagasa_dams.KEY, pagasa_dams.WATCH_FIELDS, 1.0),
    "data/river_levels/": (pagasa_ffws.KEY, pagasa_ffws.FIELDS, 1.0),
    "data/volcano_alert/": (phivolcs_volcano.KEY, phivolcs_volcano.FIELDS, 1.0),
}
JSONL = {
    "data/advisories/": ("pagasa-regional", "id"),
    "data/outlook/": ("pagasa-regional", "id"),
    "data/tcb/": ("pagasa-tcb", "sha"),
}


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def _names(raw: bytes) -> list[str]:
    return [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]


def changed(base: str) -> tuple[list[str], set[str]]:
    """(base と違うファイル, そのうち base に無い物)。"""
    tracked = _names(_git("diff", "--name-only", "--no-renames", "-z", base))
    new = _names(_git("ls-files", "--others", "--exclude-standard", "-z"))
    known = set(_names(_git("ls-tree", "-r", "--name-only", "-z", base)))
    paths = sorted({*tracked, *new})
    return paths, {p for p in paths if p not in known}


def owner(path: str) -> str | None:
    """そのファイルを書く取得元。収集器が書かない場所なら None。"""
    for prefix, spec in {**CSV, **JSONL}.items():
        if path.startswith(prefix):
            return spec[0]
    key = path[len("state/"):-len(".json")] if path.startswith("state/") and path.endswith(".json") else None
    return key if key in SOURCES else None


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline=""), strict=True))


UNIT_DATA = {"advisories": "data/advisories", "outlook": "data/outlook"}   # 地区別の記録の id が指す本体
OUTCOMES = {*pagasa_regional.CONFIRMED, "unreachable", "unparseable", "blocked"}


def _missing(ids: set[str], folder: str) -> set[str]:
    """data/ に本体が無い id。新しい月から見て、そろったら止める。"""
    for f in sorted((ROOT / folder).glob("*.jsonl"), reverse=True):
        if not ids:
            break
        with f.open(encoding="utf-8") as lines:
            ids = ids - {json.loads(ln)["id"] for ln in lines if ln.strip()}
    return ids


def _check_units(new: dict, old: dict) -> str | None:
    """地区 × 種類の記録。D1 に出る時刻はここから作るので、確認していない物が確認済みに見えないことを確かめる。"""
    listed: dict[str, set[str]] = {}
    for unit, rec in new.items():
        for product in pagasa_regional.PRODUCTS:
            r, was = rec.get(product), (old.get(unit) or {}).get(product) or {}
            if r is None:
                if was:
                    return f"{unit}/{product} の記録が消えた"
                continue
            name, ids, ok = f"{unit}/{product}", r["active_ids"], r["outcome"] in pagasa_regional.CONFIRMED
            if r["outcome"] not in OUTCOMES:
                return f"{name} の outcome が決まりに無い"
            if (ids is None) != (not r["ok_at"]) or r["item_count"] != (None if ids is None else len(set(ids))):
                return f"{name} の件数と一覧が合わない"
            if ok and (r["ok_at"] != r["checked_at"] or (r["outcome"] == "explicit_empty") != (not ids)):
                return f"{name} の結果と時刻・件数が合わない"
            if not ok and was and (r["ok_at"], r["item_count"], ids) != (was["ok_at"], was["item_count"], was["active_ids"]):
                return f"{name} は確認できていないのに、最後に確認できた値が変わった"
            listed.setdefault(product, set()).update(ids or [])
    for product, ids in listed.items():
        if gone := _missing(ids, UNIT_DATA[product]):
            return f"{product} の本体が無い: {sorted(gone)[0]}"
    return None


def _check(path: str, new: bytes, old: bytes | None) -> str | None:
    text = new.decode("utf-8")
    if path.startswith("state/"):
        d = json.loads(text)
        if not isinstance(d, dict):
            return "state が辞書でない"
        before = json.loads(old) if old else {}
        was = before.get("cooldown_until")
        if was and (not d.get("cooldown_until") or datetime.fromisoformat(d["cooldown_until"]) < datetime.fromisoformat(was)):
            return "クールダウンの記録が消えたか短くなった"
        return _check_units(d["units"], before.get("units") or {}) if "units" in d else None
    if not text.endswith("\n"):
        return "最後の行が途中で切れている"
    for prefix, (_, fields, ratio) in CSV.items():
        if path.startswith(prefix):
            rows = _rows(text)
            if rows[0] != fields:
                return "CSV のヘッダが違う"
            bad = next((i for i, r in enumerate(rows, 1) if len(r) != len(fields)), None)
            if bad:
                return f"CSV の {bad} 行目の列数が違う"
            before = len(_rows(old.decode("utf-8"))) - 1 if old else 0
            if len(rows) - 1 < before * ratio:
                return f"行が減った({before} → {len(rows) - 1})"
            return None
    id_field = next(spec[1] for prefix, spec in JSONL.items() if path.startswith(prefix))
    if old and not new.startswith(old):
        return "追記だけのはずのファイルの既存部分が変わった"
    for line in text[len(old.decode("utf-8")) if old else 0:].splitlines():
        if not json.loads(line).get(id_field):
            return f"{id_field} の無い行がある"
    return None


def problems(base: str = "HEAD") -> dict[str, str]:
    """だめなファイル → 理由。"""
    out = {}
    paths, added = changed(base)
    for path in paths:
        f = ROOT / path
        if not owner(path):
            out[path] = "収集器が書く場所ではない"
        elif not f.is_file() or f.is_symlink():
            out[path] = "ファイルが消えた"
        else:
            try:
                why = _check(path, f.read_bytes(), None if path in added else _git("show", f"{base}:{path}"))
            except (ValueError, LookupError, AttributeError, TypeError, csv.Error) as e:
                why = f"読めない: {e!r}"[:160]
            if why:
                out[path] = why
    return out


def revert(base: str, bad: dict[str, str], outside: bool = False) -> list[str]:
    """だめなファイルと、同じ取得元が書いたほかのファイルを base に戻す。戻した取得元を返す。

    収集器の外のファイルは人の物かもしれないので触らない。outside=True(使い捨ての作業ツリー)のときだけ一緒に戻す。
    """
    keys = {owner(p) for p in bad} - {None}
    paths, added = changed(base)
    for path in paths:
        if owner(path) not in keys and not (outside and path in bad):
            continue
        if path in added:
            subprocess.run(["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", path], cwd=ROOT, check=True)
            (ROOT / path).unlink(missing_ok=True)
        else:
            _git("checkout", "-q", base, "--", path)
    ledger.share(sorted(keys), attempts=True)
    return sorted(keys)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="HEAD")
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--revert", action="store_true")
    how.add_argument("--revert-all", action="store_true")
    args = ap.parse_args()
    bad = problems(args.base)
    for path, why in bad.items():
        print(f"検証 NG: {path} — {why}")
    if bad and (args.revert or args.revert_all):
        print("元に戻した取得元:", "・".join(revert(args.base, bad, outside=args.revert_all)) or "なし(収集器の外のファイルだけ)")
        left = [] if args.revert_all else [p for p in bad if not owner(p)]
        if left:
            print("触っていない(収集器の外のファイル):", "・".join(left))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
