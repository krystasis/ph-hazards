"""2026-12-25 の再解析より前に送った発表の `advisory_cities` と `advisory_summary` を埋める。**1 回きりの手作業用**。

    python3 -m db.backfill_advisories data                      # 何をどれだけ送るかを出すだけ(既定。通信しない・何も書かない)
    python3 -m db.backfill_advisories data --send --start 0     # D1 へ送る。持ち主の判断で

いつ・なぜ・手順は docs/sources/pagasa-regional.md「過去の発表を埋める」。定期の送信(db/send.py)からは呼ばない。

- 再解析の前のコード(--base の places/ と vendor/)を git から一時フォルダに取り出し、同じ本文を両方で読んで比べる。
  送るのは、増えた町の行と、町が変わった発表の要約だけ。減る町・状態の変わる町があれば想定外なので、何も送らずに止まる。
- 文は INSERT OR REPLACE だけ。途中で止まっても、同じ所から送り直してよい。
- 発表は古い順に並べ、ROWS_PER_UNIT 行ごとに区切る。1 回に書く量は --max-written まで。続きは最後に出る --start の番号から。
- `state/` には何も書かない。だから**定期の送信の 1 日の上限(state/d1-usage.json)には数えられない**。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from .cache import sources
from .export import Unit, _emit, advisory_rows
from .send import ENV_KEYS, ApiTransport, Usage, WranglerTransport, send

ROOT = Path(__file__).resolve().parent.parent
BASE = "6fe18f944"        # 再解析の直前の版
ROWS_PER_UNIT = 500
MAX_WRITTEN = 20_000      # 1 回に書いてよい rows_written
# 前の版の places で本文を読む(標準入力: id → 本文、標準出力: id → {市町コード: 状態})
_READ = ("import json, sys; from places.advisory_places import city_codes, extract; "
         "print(json.dumps({i: city_codes(extract(t)) for i, t in json.load(sys.stdin).items()}))")


def old_codes(texts: dict[str, str], base: str) -> dict[str, dict[str, str]]:
    tar = subprocess.run(["git", "-C", str(ROOT), "archive", base, "places", "vendor"], capture_output=True, check=True).stdout
    with tempfile.TemporaryDirectory() as d:
        tarfile.open(fileobj=io.BytesIO(tar)).extractall(d, filter="data")
        p = subprocess.run([sys.executable, "-c", _READ], cwd=d, input=json.dumps(texts), capture_output=True, text=True, check=True)
    return json.loads(p.stdout)


def changes(data: Path, old, until: str) -> list[tuple[list[dict], dict]]:
    """町が変わった発表ごとの (増えた町の行, 要約の行)。古い順。old(id → 本文) は前の版の読み取りを返す関数。"""
    t: dict[str, dict] = {"advisories": {}, "advisory_cities": {}, "advisory_summary": {}}
    for f in sources(data / "advisories", "*.jsonl"):
        rows = advisory_rows(f)
        for table in t:
            t[table].update(rows[table])
    sent = {i: a for (i,), a in t["advisories"].items() if a["_wm"] <= until}
    before = old({i: a["text"] for i, a in sent.items()})
    towns: dict[str, list[dict]] = {}
    for r in t["advisory_cities"].values():
        towns.setdefault(r["advisory_id"], []).append(r)
    out = []
    for i in sorted(sent, key=lambda i: (sent[i]["_wm"], i)):
        now, was = {r["city_code"]: r["status"] for r in towns.get(i, [])}, before[i]
        if any(now.get(c) != s for c, s in was.items()):
            raise SystemExit(f"{i}: 減る町か、状態の変わる町がある。想定外なので止める(何も送っていない)")
        if len(now) > len(was):
            out.append(([r for r in towns[i] if r["city_code"] not in was], t["advisory_summary"][(i,)]))
    return out


def units(found: list[tuple[list[dict], dict]], start: int) -> list[Unit]:
    """start 番目の発表から、ROWS_PER_UNIT 行をめどに区切る。1 つの発表の町と要約は同じ単位に入れる。"""
    out: list[Unit] = []
    i = start
    while i < len(found):
        cities: list[dict] = []
        summaries: list[dict] = []
        while i < len(found) and (not summaries or len(cities) + len(found[i][0]) <= ROWS_PER_UNIT):
            cities += found[i][0]
            summaries.append(found[i][1])
            i += 1
        statements: list[str] = []
        _emit("advisory_cities", cities, statements)
        _emit("advisory_summary", summaries, statements)
        out.append(Unit(f"backfill:{i}/{len(found)}", "advisory_cities", statements, len(cities) + len(summaries),
                        lambda m, i=i: m.update(next=i), backlog=True))   # 過去分の扱い = 上限をはみ出す前に止まる
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data", nargs="?", default="data")
    ap.add_argument("--send", action="store_true", help="D1 へ送る(付けなければ数を出すだけ)")
    ap.add_argument("--start", type=int, default=0, help="何番目の発表から送るか(前の回の最後に出た番号)")
    ap.add_argument("--until", help="first_seen がこの時刻(UTC の ISO)までの発表だけ。既定は定期の送信が送り終えた所")
    ap.add_argument("--base", default=BASE, help="再解析の前の版(git の commit)")
    ap.add_argument("--manifest", default="state/d1-manifest.json", help="読むだけ")
    ap.add_argument("--max-written", type=int, default=MAX_WRITTEN, help="1 回に書いてよい rows_written")
    ap.add_argument("--via", choices=("api", "wrangler"), default="api")
    ap.add_argument("--wrangler-bin", default=os.environ.get("D1_WRANGLER_BIN"))
    ap.add_argument("--wrangler-cwd", default=os.environ.get("D1_WRANGLER_CWD"))
    ap.add_argument("--database", default=os.environ.get("D1_DATABASE_NAME", "ph-hazards"))
    args = ap.parse_args(argv)

    until = args.until or json.loads(Path(args.manifest).read_text())["advisory_summary"]["sent_until"]
    found = changes(Path(args.data), lambda texts: old_codes(texts, args.base), until)
    todo = units(found, args.start)
    n = sum(len(c) for c, _ in found[args.start:])
    print(f"{until} までに送った発表のうち町が増えるのは {len(found)} 件。{args.start} 番目から: 町の行 {n} + 要約 {len(found[args.start:])}、"
          f"{len(todo)} 単位 / {sum(len(u.statements) for u in todo)} 文")
    if not args.send:
        print("見ただけ。送るには --send")
        return 0

    if args.via == "wrangler":
        if not args.wrangler_bin or not args.wrangler_cwd:
            print("--wrangler-bin と --wrangler-cwd が要る")
            return 2
        transport = WranglerTransport(args.wrangler_bin, args.wrangler_cwd, args.database)
    else:
        env = [os.environ.get(k, "") for k in ENV_KEYS]
        if not all(env):
            print("認証情報が無いので送らない(" + "・".join(ENV_KEYS) + ")")
            return 2
        transport = ApiTransport(*env)
    progress = {"next": args.start}
    outcome = send(todo, transport, progress, Usage(None), budget=args.max_written, reserve=0)
    print("全部送った" if progress["next"] >= len(found) else f"続きは --start {progress['next']}(--until {until} も同じ値で)")
    return 1 if outcome == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
