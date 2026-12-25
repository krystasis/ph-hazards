"""過去の発表を埋める 1 回きりの手順(db/backfill_advisories.py)。通信しない。D1 の代わりは手元の SQLite。"""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from db import backfill_advisories as B, export, send as d1
from places.advisory_places import city_codes, extract
from places.gazetteer import load

SEEN = ["2026-10-01T00:00:00+00:00", "2026-10-02T00:00:00+00:00", "2026-10-03T00:00:00+00:00", "2026-12-30T00:00:00+00:00"]
TOWNS = ["Pilar, Duero", "Carmen, Jagna, Pilar", "Pilar", "Pilar, Duero"]


def old(texts: dict[str, str]) -> dict[str, dict[str, str]]:
    """前の版の代わり: どの発表も最初の 1 町しか読めていなかった。"""
    return {i: dict(sorted(city_codes(extract(t)).items())[:1]) for i, t in texts.items()}


class Backfill(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        (self.dir / "data" / "advisories").mkdir(parents=True)
        rows = [{"id": f"a{i}", "region": "visprsd", "kind": "rainfall", "title": "t", "issued_at": "2026-10-01T02:00:00+08:00", "first_seen_utc": s,
                 "text": f"Light to moderate rains are expected over #Bohol({t}) within 2 hours."} for i, (s, t) in enumerate(zip(SEEN, TOWNS))]
        f = self.dir / "data" / "advisories" / "2026-10.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.executescript((Path(export.__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        self.found = B.changes(self.dir / "data", old, SEEN[2])

    def execute(self, sql: str) -> int:   # transport の代わり。1 行を 5 と数える
        before = self.con.total_changes
        self.con.execute(sql)
        return (self.con.total_changes - before) * 5

    def test_増えた町と要約だけ(self):
        self.assertEqual([(len(c), s["advisory_id"], s["n_towns"]) for c, s, _, _ in self.found], [(1, "a0", "2"), (2, "a1", "3")])   # a2 は同じ、a3 はまだ送っていない

    def test_途中で止めても続きから同じ結果になる(self):
        with mock.patch.object(B, "ROWS_PER_UNIT", 1):
            units = B.units(self.found, 0)
            self.assertEqual([u.rows for u in units], [2, 3])
            progress = {"next": 0}
            quiet = {"reserve": 0, "log": lambda *a: None}
            self.assertEqual(d1.send(units, self, progress, d1.Usage(None), budget=11, **quiet), "budget")
            self.assertEqual(progress, {"next": 1})
            self.assertEqual(d1.send(B.units(self.found, progress["next"]), self, progress, d1.Usage(None), budget=99, **quiet), "done")
        self.assertEqual(progress, {"next": 2})
        self.assertEqual(self.con.execute("SELECT advisory_id, COUNT(*) FROM advisory_cities GROUP BY 1 ORDER BY 1").fetchall(), [("a0", 1), ("a1", 2)])
        self.assertEqual(self.con.execute("SELECT advisory_id, n_towns FROM advisory_summary ORDER BY 1").fetchall(), [("a0", 2), ("a1", 3)])

    def test_町が減るなら止める(self):
        with self.assertRaises(SystemExit):
            B.changes(self.dir / "data", lambda texts: {i: {"0000000000": "watch"} for i in texts}, SEEN[2])

    def test_市を州の全域と読んだ町だけは消して直す(self):
        g = load()
        city, cotabato = "1908703000", g.cities_in_province("1204700000")
        carmen, other = (next(c.code for c in cotabato if c.name == n) for n in ("Carmen", "Alamada"))
        text = "Rains are expected over #NorthCotabato(Carmen) within 2 hours.\nThe above conditions are being experienced in {} which may persist."
        f = self.dir / "data" / "advisories" / "2026-10.jsonl"
        row = json.loads(f.read_text(encoding="utf-8").splitlines()[0])
        put = lambda head: f.write_text(json.dumps({**row, "text": text.format(head)}) + "\n", encoding="utf-8")  # noqa: E731
        put("#CotabatoCity")
        was = {c.code: "occurring" for c in cotabato}                  # 前の版: Cotabato 州の全域
        found = B.changes(self.dir / "data", lambda texts: {"a0": was}, SEEN[2])
        self.assertEqual((len(found[0][2]), found[0][3]), (len(cotabato) - 1, 2 - len(cotabato)))
        self.con.executemany("INSERT INTO advisory_cities VALUES (?, ?, ?, NULL)", [(i, c, s) for i in ("a0", "b0") for c, s in was.items()])
        for _ in range(2):                                             # 送り直しても同じ
            for s in B.units(found, 0)[0].statements:
                self.con.execute(s)
        rows = lambda i: dict(self.con.execute("SELECT city_code, status FROM advisory_cities WHERE advisory_id = ?", (i,)))  # noqa: E731
        self.assertEqual((rows("a0"), rows("b0")), ({carmen: "expected", city: "occurring"}, was))   # ほかの発表の町は消さない
        with self.assertRaises(SystemExit):                            # 別の州の町が減るなら、いままでどおり止める
            B.changes(self.dir / "data", lambda texts: {"a0": {**was, "0702230000": "watch"}}, SEEN[2])
        put("#Bohol(Pilar)")                                           # 市の名指しが無いのに州の町が減るなら止める
        with self.assertRaises(SystemExit):
            B.changes(self.dir / "data", lambda texts: {"a0": {other: "occurring"}}, SEEN[2])

    def test_既定では送らず何も書かない(self):
        manifest = self.dir / "m.json"
        manifest.write_text(json.dumps({"advisory_summary": {"sent_until": SEEN[2]}}))
        before = sorted((p, p.stat().st_mtime_ns) for p in self.dir.rglob("*"))
        out = io.StringIO()
        with mock.patch.object(B, "old_codes", side_effect=lambda texts, base: old(texts)), contextlib.redirect_stdout(out), \
                mock.patch.object(B, "ApiTransport", side_effect=AssertionError), mock.patch.object(B, "WranglerTransport", side_effect=AssertionError):
            self.assertEqual(B.main([str(self.dir / "data"), "--manifest", str(manifest)]), 0)
        self.assertIn("町の行 3 + 消す町の行 0 + 要約 2(町の数は差し引き +3)", out.getvalue())
        self.assertEqual(sorted((p, p.stat().st_mtime_ns) for p in self.dir.rglob("*")), before)


if __name__ == "__main__":
    unittest.main()
