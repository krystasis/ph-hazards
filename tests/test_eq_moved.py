"""名寄せの直しで市町が変わった過去の地震を、変わった行だけ送る(docs/ops.md §15)。db/eq_moved.json を消すときに一緒に消す。"""
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from db import export
from db.send import SendError, Usage, send
from places.gazetteer import load

ROOT = Path(__file__).resolve().parent.parent
QUAKE_TABLES = export.SOURCE_TABLES["phivolcs-eq"]


class Sqlite:
    def __init__(self, con, fail: str = ""):
        self.con, self.fail, self.sql = con, fail, []

    def execute(self, sql: str) -> int:
        if self.fail and self.fail in sql:
            raise SendError("わざと失敗")
        self.sql.append(sql)
        return max(self.con.execute(sql).rowcount, 0)


class OnlyMoved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """変わった地震のある月と、直近の 2 か月だけの実データ。前の版は、同じデータを直す前の市町で組み立てた物。"""
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.data = Path(tmp.name) / "data"
        (cls.data / "earthquakes").mkdir(parents=True)
        cls.months = {f"{e[:4]}-{e[4:6]}" for e in export.MOVED}
        for m in cls.months | {"2026-11", "2026-12"}:
            (cls.data / "earthquakes" / f"{m}.csv").symlink_to(ROOT / "data" / "earthquakes" / f"{m}.csv")
        cls.new = export.build(cls.data)
        cls.moved = {e: c for e, c in export.MOVED.items() if (e,) in cls.new["earthquakes"]}
        was = {cls.new["earthquakes"][(e,)]["location"]: c for e, c in cls.moved.items()}   # 当て方は文だけで決まる
        now, g = export.resolve, load()
        with mock.patch.object(export, "resolve", lambda s: replace(now(s), city=g.cities.get(was[s])) if s in was else now(s)):
            cls.old = export.build(cls.data)

    def setUp(self):
        self.con, self.manifest = self.database(self.old)

    def database(self, tables):
        con = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(con.close)
        con.executescript((ROOT / "db" / "schema.sql").read_text())
        statements, manifest, _ = export.diff(tables, {})
        for s in statements:
            con.execute(s)
        return con, manifest

    def run_once(self, fail: str = "", max_rows: int = 4000):
        t = Sqlite(self.con, fail)
        units = export.plan(self.new, self.manifest, max_rows)
        return send(units, t, self.manifest, Usage(None), log=lambda *_: None), units, t.sql

    def assertComplete(self):
        want, _ = self.database(self.new)
        for table in QUAKE_TABLES:
            rows = [sorted(map(repr, c.execute(f"SELECT * FROM {table}"))) for c in (self.con, want)]
            self.assertEqual(rows[0], rows[1], table)

    def test_変わった行だけを送り_月は消さない(self):
        changed = {k[0] for k, r in self.new["earthquakes"].items() if r != self.old["earthquakes"][k]}
        self.assertEqual(changed, set(self.moved))      # 表の中身と、実際に変わる行が過不足なく同じ
        outcome, units, sql = self.run_once()
        self.assertEqual(outcome, "done")
        self.assertEqual(sum(u.rows for u in units if u.table == "earthquakes"), len(self.moved))
        self.assertFalse([s for s in sql if s.startswith("DELETE FROM earthquakes")])
        self.assertEqual({u.table for u in units if u.statements},
                         {"earthquakes", "city_quake_stats", "city_quake_years", "city_quake_bands", "city_quake_months"})
        self.assertComplete()

    def test_2_回目は何も送らない(self):
        self.run_once()
        self.assertEqual([s for u in export.plan(self.new, self.manifest) for s in u.statements], [])

    def test_町の行が無くなった集計は消える(self):
        rizal = "SELECT count(*) FROM city_quake_stats WHERE city_code = '0403423000'"   # Laguna の Rizal(全部 Talim Island などだった)
        self.assertEqual(self.con.execute(rizal).fetchone(), (1,))
        _, _, sql = self.run_once()
        self.assertEqual(len([s for s in sql if s.startswith("DELETE FROM city_quake_stats WHERE city_code NOT IN")]), 1)
        self.assertEqual(self.con.execute(rizal).fetchone(), (0,))

    def test_確かめられない月は月ごと入れ直す(self):
        self.manifest["earthquakes"]["months"]["2019-02"] = "x"
        units = {u.key: u for u in export.plan(self.new, self.manifest)}
        n = sum(r["occurred_at"].startswith("2019-02") for r in self.new["earthquakes"].values())
        self.assertEqual(units["earthquakes:2019-02"].rows, n)
        self.assertTrue(units["earthquakes:2019-02"].statements[0].startswith("DELETE FROM earthquakes WHERE occurred_at >= '2019-02-01'"))
        self.assertFalse(units["earthquakes:2019-03"].statements[0].startswith("DELETE"))   # ほかの月は巻き込まない
        self.run_once()
        self.assertComplete()

    def test_移行のデータが無ければ月ごと入れ直す(self):
        with mock.patch.object(export, "MOVED", {}):
            unit = next(u for u in export.plan(self.new, self.manifest) if u.key == "earthquakes:2019-02")
        self.assertTrue(unit.statements[0].startswith("DELETE FROM earthquakes"))

    def test_途中で失敗したら次の回に残りが出る(self):
        outcome, units, _ = self.run_once(fail="'2019-03-")
        self.assertEqual(outcome, "failed")
        keys = [u.key for u in units if u.table == "earthquakes" and u.statements]
        rest = keys[keys.index("earthquakes:2019-03"):]
        self.assertGreater(len(keys), len(rest))
        outcome, units, sql = self.run_once()
        self.assertEqual((outcome, [u.key for u in units if u.statements]), ("done", rest))
        self.assertFalse([s for s in sql if s.startswith("DELETE")])
        self.assertComplete()


if __name__ == "__main__":
    unittest.main()
