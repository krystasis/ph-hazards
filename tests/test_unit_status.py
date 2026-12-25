"""D1 に出る時刻とデータ本体が必ず同じ版を指すこと。取得(偽の応答)→ 確定(検証)→ 送信(手元の SQLite)を通しで確かめる。

通信はしない。D1 の代わりに db/schema.sql を当てた SQLite へ、db/send.py が作る文をそのまま流す。
"""
import contextlib
import email.message
import io
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collector import due, fetch, ledger, pagasa_regional as R, phivolcs_eq, run, verify
from db import export, send as d1

FIX = Path(__file__).parent / "fixtures"
REPO = Path(__file__).parent.parent
KEY, NCR, EQ = R.KEY, "ncrprsd", phivolcs_eq.KEY
START = datetime(2026, 9, 26, 1, 40, tzinfo=timezone.utc)     # 9:40 AM PHT
NONE = {"rainfalls": "As of today, there is no Heavy Rainfall Warning Issued.",
        "thunderstorms": "As of today, there is no Thunderstorm Advisory Issued."}
OUTLOOK = {r: (FIX / f"pagasa_outlook_{r}.html").read_text(encoding="utf-8") for r in R.REGIONS}
# サイト(src/sql.ts の regionalUnits)と同じ照合: 一覧の id が本体と要約に実在する数
SITE_SQL = """SELECT u.unit, u.outcome, u.checked_at, u.ok_at, u.item_count, u.active_json,
  (SELECT COUNT(*) FROM json_each(u.active_json) j JOIN advisories a ON a.id = j.value) AS bodies,
  (SELECT COUNT(*) FROM json_each(u.active_json) j JOIN advisory_summary s ON s.advisory_id = j.value) AS summaries
  FROM source_unit_status u WHERE u.source = 'pagasa-regional' AND u.product = 'advisories' LIMIT 8"""


def advisory(no: int, towns: str = "Meycauayan, Marilao, and Obando", at: str = "9:34 AM, 26 September 2026(Saturday)") -> str:
    return (f"Thunderstorm Advisory No. {no} #NCR_PRSD<br />\nIssued at: {at}<br />\n<br />\nModerate to heavy rainshowers with lightning "
            f"and strong winds are expected over Bulacan ({towns}) within the next 2 hours.")


def page(region: str = NCR, *storms: str, rain: str = NONE["rainfalls"], outlook: bool = True) -> str:
    divs = "\n".join(f"<div>{s}</div>" for s in storms or (NONE["thunderstorms"],))
    return (f'<html><div id="rainfalls">\n<div>{rain}</div>\n</div><div id="thunderstorms">\n{divs}\n</div>'
            + (OUTLOOK[region] if outlook else "") + "</html>")


def http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x", code, "x", email.message.Message(), None)


class Reply(io.BytesIO):
    def __init__(self, text: str, headers: dict):
        super().__init__(text.encode())
        self.headers = email.message.Message()
        for k, v in headers.items():
            self.headers[k] = v


class Sqlite:
    """D1 の代わり。fail に当たる文で失敗する(その文は書かれない)。戻り値は変わった行数(索引の分は数えない)。"""

    def __init__(self, con):
        self.con, self.fail, self.sent = con, None, []

    def execute(self, sql: str) -> int:
        if self.fail and re.search(self.fail, sql):
            raise d1.SendError("わざと失敗")
        before = self.con.total_changes
        self.con.execute(sql)
        self.con.commit()
        self.sent.append(sql)
        return self.con.total_changes - before


class Case(unittest.TestCase):
    schema = True

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.data, self.state = self.dir / "data", self.dir / "state"
        self.now, self.pages, self.asked, self.headers = START, {r: page(r) for r in R.REGIONS}, [], {}
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        if self.schema:
            self.con.executescript((REPO / "db" / "schema.sql").read_text(encoding="utf-8"))
        self.d1, self.manifest, self.usage = Sqlite(self.con), {}, d1.Usage(None)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        for p in (mock.patch.dict(os.environ, {ledger.ENV: str(self.dir / "ledger")}), mock.patch.object(fetch, "STATE_DIR", self.state),
                  mock.patch.object(run, "DATA", self.data), mock.patch.object(verify, "ROOT", self.dir),
                  mock.patch.object(run, "PAUSE_SEC", 0), mock.patch("os.fsync"), mock.patch("urllib.request.urlopen", side_effect=self.open)):
            p.start()
            self.addCleanup(p.stop)

    def open(self, req, **kw):
        what = req.full_url.rsplit("/", 1)[-1] if "regional-forecast" in req.full_url else EQ
        self.asked.append(what)
        self.conditional = bool(req.get_header("If-none-match") or req.get_header("If-modified-since"))
        got = self.pages[what]
        if isinstance(got, BaseException):
            raise got
        return Reply(got, self.headers.get(what, {}))

    # -- 1 回分: 取得 → 確定(検証)
    def collect(self, minutes: int = 15, fn=run.run_regional, key: str = KEY):
        self.now += timedelta(minutes=minutes)
        old = fetch.load_state(key)
        try:
            return fn(self.now, False)
        finally:
            f = self.state / f"{key}.json"
            self.assertIsNone(verify._check(f"state/{key}.json", f.read_bytes(), json.dumps(old).encode()))

    # -- 送信
    def units(self, **kw) -> list:
        return export.plan(export.build(self.data, self.state), self.manifest, **kw)

    def send(self, fail: str | None = None, units=None, manifest=None, **kw) -> str:
        self.d1.fail = fail
        return d1.send(self.units() if units is None else units, self.d1, self.manifest if manifest is None else manifest,
                       self.usage, log=lambda *a: None, **kw)

    # -- 見る
    def site(self) -> dict[str, dict]:
        cur = self.con.execute(SITE_SQL)
        names = [c[0] for c in cur.description]
        return {r[0]: dict(zip(names, r)) for r in cur}

    def status(self, key: str = KEY):
        return self.con.execute("SELECT last_ok, last_fetch FROM source_status WHERE source = ?", (key,)).fetchone()

    def unit(self, region: str = NCR, product: str = "advisories") -> dict:
        return fetch.load_state(KEY)["units"][region][product]

    def dump(self) -> list:
        return list(self.con.iterdump())

    def consistent(self, region: str = NCR) -> dict:
        """D1 の地区の行・本体・要約が同じ版を指している。"""
        u = self.site()[region]
        n = len(json.loads(u["active_json"]))
        self.assertEqual((u["item_count"], u["bodies"], u["summaries"]), (n, n, n), u)
        return u


class OneRegion(Case):
    """まず 1 地区(ncrprsd)で通しで。検証済みの版にだけ切り替わり、途中の失敗では直前の確定版を保つ。"""

    def test_switches_only_to_a_complete_version(self):
        self.pages[NCR] = page(NCR, advisory(14))
        self.assertTrue(self.collect()[0])
        self.assertEqual(self.send(), "done")
        first, t1 = self.consistent(), self.now.isoformat()
        self.assertEqual((first["outcome"], first["ok_at"], first["item_count"]), ("issued", t1, 1))
        self.assertEqual(self.status(), (t1, t1))

        self.pages[NCR] = page(NCR, advisory(15, "Marilao and Obando", "9:50 AM, 26 September 2026(Saturday)"))   # 次の版
        self.assertTrue(self.collect()[0])
        t2 = self.now.isoformat()
        for table in ("advisories", "advisory_cities", "advisory_summary"):          # 本体のどこで止まっても
            with self.subTest(table=table):
                self.assertEqual(self.send(fail=f"INTO {table} "), "failed")
                self.assertEqual(self.consistent(), first)                           # 地区の行は直前の確定版のまま
                self.assertEqual(self.status(), (t1, t1))
        self.assertEqual(self.send(fail="source_unit_status"), "failed")             # 本体と取得元の時刻は送れ、地区の行だけ残った
        self.assertEqual((self.consistent()["ok_at"], self.status()), (t1, (t2, t2)))

        self.assertEqual(self.send(), "done")                                        # 次の回が続きを送って一致する
        now = self.consistent()
        self.assertEqual((now["ok_at"], now["item_count"], self.status()), (t2, 1, (t2, t2)))
        (new,) = json.loads(now["active_json"])
        self.assertIn(":15:", new)
        self.assertEqual([new], self.unit()["active_ids"])
        body = self.con.execute("SELECT a.first_seen, a.expires_at, s.expires_at, s.n_towns, (SELECT COUNT(*) FROM advisory_cities c "
                                "WHERE c.advisory_id = a.id) FROM advisories a JOIN advisory_summary s ON s.advisory_id = a.id WHERE a.id = ?", (new,)).fetchone()
        self.assertEqual(body, (t2, "2026-09-26T11:50:00+08:00", "2026-09-26T11:50:00+08:00", 2, 2))


class Send(Case):
    def test_same_version_again_changes_nothing(self):
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        units = self.units()
        self.send(units=units)
        before = self.dump()
        self.assertEqual(self.send(), "done")                    # 送る物が無い
        self.assertEqual([u.key for u in self.units() if u.statements], [])
        n = self.usage.rows_written
        self.assertEqual(self.send(units=units, manifest={}), "done")   # manifest を残せず、丸ごと送り直した
        self.assertEqual(self.dump(), before)
        self.assertGreater(self.usage.rows_written, n)

    def test_quiet_run_writes_eleven_rows(self):
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        self.send()
        self.collect()
        before = self.usage.rows_written
        self.send()
        self.assertEqual(self.usage.rows_written - before, 11)   # 地区別 10 + 取得元 1(索引の無い表なので D1 でも同じ数の見込み)

    def test_budget_stops_the_clock_too(self):
        self.collect()
        self.send()
        t1 = self.now.isoformat()
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        for room in (0, 1, 2):                                   # 本体の 1 つ目・2 つ目・3 つ目の手前で予算が尽きる
            self.usage.rows_written = 0
            self.assertEqual(self.send(budget=room, reserve=0), "budget")
            self.assertEqual((self.status(), self.consistent()["ok_at"], self.consistent()["outcome"]), ((t1, t1), t1, "explicit_empty"))
        self.assertEqual(self.send(), "done")
        self.assertEqual(self.consistent()["ok_at"], self.now.isoformat())

    def test_budget_exit_code_is_zero_and_failure_is_not(self):
        self.collect()
        args = [str(self.data), "--state", str(self.state), "--manifest", str(self.dir / "m.json"), "--usage", str(self.dir / "u.json")]
        with mock.patch.dict(os.environ, {k: "dummy-value" for k in d1.ENV_KEYS}), mock.patch.object(d1, "ApiTransport", return_value=self.d1):
            self.assertEqual(d1.main(args + ["--budget", "0"]), 0)
            self.assertIsNone(self.status())
            self.d1.fail = "INTO regional_outlook"
            self.assertEqual(d1.main(args), 1)
            self.assertIsNone(self.status())
            self.d1.fail = None
            self.assertEqual(d1.main(args), 0)
        self.assertEqual(self.status()[0], self.now.isoformat())

    def test_other_sources_move_on_their_own(self):
        """地震が送れなくても、先に全部送れた地域発表の時刻は進む。地震の時刻は進まない。"""
        self.pages[EQ] = (FIX / "phivolcs_eq.html").read_text(encoding="utf-8")
        self.collect()
        self.collect(0, run.run_eq, EQ)
        self.assertEqual(self.send(fail="INTO earthquakes"), "failed")
        self.assertEqual((self.status()[0], self.status(EQ)), (self.now.isoformat(), None))
        self.assertEqual(self.send(), "done")
        self.assertEqual(self.status(EQ)[0], self.now.isoformat())

    def test_backlog_does_not_hold_the_clock(self):
        self.pages[EQ] = (FIX / "phivolcs_eq.html").read_text(encoding="utf-8")
        self.collect(0, run.run_eq, EQ)
        new = next((self.data / "earthquakes").glob("*.csv"))
        for month in ("2026-08", "2026-07", "2026-06"):
            (new.parent / f"{month}.csv").write_text(
                new.read_text().replace(new.stem, month).replace("202609", month.replace("-", "")), encoding="utf-8")
        units = self.units()
        self.assertTrue([u for u in units if u.backlog and u.statements])
        self.usage.rows_written = 50
        self.assertEqual(self.send(units=units, budget=10 ** 6, reserve=10 ** 6), "budget")   # 過去分だけ止まる
        self.assertEqual(self.status(EQ)[0], self.now.isoformat())

    def test_needs_hold_even_if_the_order_changes(self):
        self.collect()
        self.send(units=[u for u in reversed(self.units()) if u.needs])
        self.assertEqual((self.status(), self.site()), (None, {}))

    def test_late_old_run_does_not_rewind(self):
        self.collect()
        old = self.units()                                       # 送る前に眠った実行
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        self.send()
        before = self.dump()
        self.assertEqual(self.send(units=old, manifest={}), "done")
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.consistent()["item_count"], 1)

    def test_past_the_deadline_nothing_is_written(self):
        """本体の表(月ごと入れ直す地震など)も、期限の切れた実行からは書かない。"""
        self.collect()
        with mock.patch.dict(os.environ, {"PH_HAZARDS_DEADLINE": str(time.time() - 1)}):
            self.assertEqual(self.send(), "failed")
        self.assertEqual((self.d1.sent, self.status()), ([], None))

    def test_a_wrong_clock_does_not_freeze_the_row(self):
        self.collect()
        self.send()
        self.con.execute("UPDATE source_status SET last_fetch = '2099-01-01T00:00:00+00:00'")
        self.con.execute("UPDATE source_unit_status SET checked_at = '2099-01-01T00:00:00+00:00'")
        self.collect()
        self.send()
        self.assertEqual((self.status()[1], self.site()[NCR]["checked_at"]), (self.now.isoformat(),) * 2)

    def test_switch_stops_only_the_unit_rows(self):
        self.collect()
        with_, without = ([u.key for u in self.units(unit_status=on) if u.statements] for on in (True, False))
        self.assertEqual([k for k in with_ if k not in without], [f"source_unit_status:{KEY}"])
        self.assertEqual(self.send(units=self.units(unit_status=False)), "done")
        self.assertEqual((self.site(), self.status()[0]), ({}, self.now.isoformat()))
        self.assertNotIn("source_unit_status", self.manifest)
        for value, count in (("off", 0), ("0", 0), ("", 1), ("on", 1)):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"D1_UNIT_STATUS": value}), contextlib.redirect_stdout(out):
                d1.main([str(self.data), "--state", str(self.state), "--manifest", str(self.dir / "none.json"), "--dry-run"])
            self.assertEqual(out.getvalue().count("source_unit_status"), count, value)


class LateTables(Case):
    """後から足した表(LATE_TABLES)は、失敗しても・止めても、ほかの表と時刻を止めない。"""

    TABLES = ("advisory_details", "cyclone_signal_status", "cyclone_signal_parts")

    def setUp(self):
        super().setUp()
        self.pages[NCR] = page(NCR, advisory(14))
        self.pages[EQ] = (FIX / "phivolcs_eq.html").read_text(encoding="utf-8")
        self.collect()
        self.collect(0, run.run_eq, EQ)
        (self.data / "tcb").mkdir()
        (self.data / "tcb" / "2026-10.jsonl").write_bytes((REPO / "data" / "tcb" / "2026-10.jsonl").read_bytes())

    def count(self, table: str) -> int:
        return self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_failure_holds_nothing_else(self):
        keys = [u.key for u in self.units() if not u.backlog]
        self.assertEqual(tuple(keys[-3:]), self.TABLES)
        self.assertEqual(self.send(fail="INTO advisory_details"), "failed")
        self.assertEqual((self.status()[0], self.status(EQ)[0], self.consistent()["ok_at"]), (self.now.isoformat(),) * 3)
        self.assertGreater(min(map(self.count, ("cyclone_signals", "earthquakes", "province_outlook"))), 0)
        self.assertEqual([self.count(t) for t in self.TABLES], [0, 0, 0])
        self.assertEqual(self.send(), "done")                    # 次の回は残りだけ送る
        self.assertEqual([self.count(t) for t in self.TABLES], [1, self.count("cyclone_advisories"), 36])
        self.assertEqual([u.key for u in self.units() if u.statements], [])

    def test_switches(self):
        every = [u.key for u in self.units() if u.statements]
        for table in self.TABLES:
            self.assertEqual([u.key for u in self.units(skip=frozenset({table})) if u.statements], [k for k in every if k != table])
            out = io.StringIO()
            with mock.patch.dict(os.environ, {f"D1_{table.upper()}": "off"}), contextlib.redirect_stdout(out):
                d1.main([str(self.data), "--state", str(self.state), "--manifest", str(self.dir / "none.json"), "--dry-run"])
            self.assertEqual([t in out.getvalue() for t in self.TABLES], [t != table for t in self.TABLES])
        self.assertEqual(self.send(units=self.units(skip=frozenset(self.TABLES))), "done")
        self.assertFalse(set(self.TABLES) & set(self.manifest))
        self.assertEqual(self.send(), "done")                    # 戻せば、止めていた間の分も送る
        self.assertEqual([self.count(t) for t in self.TABLES], [1, self.count("cyclone_advisories"), 36])


class WithoutTable(Case):
    """本番の D1 にまだ表が無い(スキーマを当て忘れた)とき。"""

    def setUp(self):
        super().setUp()
        self.want = self.con.execute("SELECT sql FROM sqlite_master WHERE name = 'source_unit_status'").fetchone()[0]
        self.con.execute("DROP TABLE source_unit_status")

    def test_makes_its_own_table(self):
        self.collect()
        self.assertEqual(self.send(), "done")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM source_unit_status").fetchone()[0], 10)
        made = self.con.execute("SELECT sql FROM sqlite_master WHERE name = 'source_unit_status'").fetchone()[0]
        self.assertEqual(made.split(), self.want.split())        # db/schema.sql と同じ形
        self.con.execute("DROP TABLE source_unit_status")        # 切り戻して、また入れたとき: 次の確認で 10 行とも戻る
        self.pages[NCR] = http(503)
        self.collect()
        self.assertEqual(self.send(), "done")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM source_unit_status").fetchone()[0], 10)

    def test_first_rows_go_together(self):
        self.pages["slprsd"] = http(403)                         # 3 地区目で拒否。残り 2 地区はまだ 1 度も試していない
        with self.assertRaises(fetch.Blocked):
            self.collect()
        self.assertEqual(self.send(), "done")
        self.assertFalse([s for s in self.d1.sent if "source_unit_status" in s])


class Regions(Case):
    def setUp(self):
        super().setUp()
        self.pages[NCR], self.pages["visprsd"] = page(NCR, advisory(14)), page("visprsd", advisory(3), advisory(4))
        self.collect()
        self.send()
        self.t1, self.before = self.now.isoformat(), self.site()

    def check_partial(self, outcome: str, expect_ok: bool = False):
        ok, note = self.collect()
        self.assertEqual(ok, expect_ok)
        self.assertRegex(note, r"^4/5 ページ")
        self.assertIn(f"visprsd({outcome}", note)
        self.assertEqual(self.send(), "done")
        got, t2 = self.site(), self.now.isoformat()
        for r in R.REGIONS:
            if r == "visprsd":
                self.assertEqual(got[r], {**self.before[r], "outcome": outcome, "checked_at": t2})   # 件数 2 も一覧も直前のまま
                self.assertEqual((got[r]["ok_at"], got[r]["item_count"]), (self.t1, 2))
            else:
                self.assertEqual((got[r]["ok_at"], got[r]["checked_at"]), (t2, t2))
        self.assertEqual(self.status(), (self.t1, t2))          # 取得元全体の確認は進まない

    def test_unreachable(self):
        for e in (http(503), TimeoutError("x")):
            with self.subTest(e=repr(e)):
                self.pages["visprsd"] = e
                self.check_partial("unreachable")
                self.assertEqual(self.unit("visprsd", "outlook")["outcome"], "unreachable")
                self.setUp()

    def test_unparseable(self):
        good = self.pages["visprsd"]
        rain = f"<div>{NONE['rainfalls']}</div>"
        cases = {"欄が無い": good.replace('id="thunderstorms"', 'id="storms"'),
                 "欄が空": page("visprsd", " "),
                 "もう片方が空": good.replace(rain, ""),
                 "読めない本文": page("visprsd", "Please refer to our social media pages for the latest thunderstorm bulletins."[:39]),
                 "時刻の無い本文": page("visprsd", advisory(5).replace("Issued at", "Posted")),
                 "なし + 続き": page("visprsd", NONE["thunderstorms"] + " However, light rain is expected over Cebu within 2 hours."),
                 "途中で切れた": good[:good.index("Moderate to heavy") + 60],
                 "別のページ": "<html>Service temporarily unavailable</html>"}
        for name, text in cases.items():
            with self.subTest(name):
                self.pages["visprsd"] = text
                self.check_partial("unparseable")
                self.setUp()

    def test_crash_in_one_region_does_not_stop_the_rest(self):
        real = R.read
        with mock.patch.object(R, "read", side_effect=lambda p, r: 1 / 0 if r == "visprsd" else real(p, r)):
            self.check_partial("unparseable")

    def test_outlook_failure_keeps_the_advisories(self):
        self.pages["visprsd"] = page("visprsd", advisory(3), advisory(4), outlook=False)
        ok, note = self.collect()
        self.assertTrue(ok)
        self.assertRegex(note, r"^5/5 ページ.*週間予報 4/5")
        self.send()
        self.assertEqual(self.status()[0], self.now.isoformat())
        rows = dict(self.con.execute("SELECT unit, outcome || ' ' || ok_at FROM source_unit_status WHERE product = 'outlook'"))
        self.assertEqual(rows["visprsd"], f"unparseable {self.t1}")
        self.assertEqual(rows[NCR], f"issued {self.now.isoformat()}")
        want = self.con.execute("SELECT active_json FROM source_unit_status WHERE product = 'outlook' AND unit = 'visprsd'").fetchone()[0]
        self.assertEqual(json.loads(want), ["visprsd:2026-09-26T09:00:00+08:00"])
        self.assertTrue(self.con.execute("SELECT 1 FROM regional_outlook WHERE region || ':' || issued_at = ?", json.loads(want)).fetchone())

    def test_refusal_stops_the_host(self):
        self.asked.clear()
        self.pages["slprsd"] = http(403)                         # この回は nlprsd から
        with self.assertRaises(fetch.Blocked):
            self.collect()
        self.assertEqual(self.asked, ["nlprsd", "slprsd"])
        state = fetch.load_state(KEY)
        self.assertIn("cooldown_until", state)
        self.assertRegex(state["last_note"], r"^1/5 ページ")
        self.assertEqual(state["last_ok"], self.t1)
        self.assertEqual([self.unit(r)["outcome"] for r in ("nlprsd", "slprsd", "visprsd")], ["explicit_empty", "blocked", "issued"])
        self.assertEqual((self.unit("visprsd")["checked_at"], self.unit("slprsd")["ok_at"]), (self.t1, self.t1))   # 行っていない地区は触らない
        self.assertEqual(self.collect(), (True, "cooldown"))
        self.assertEqual(len(self.asked), 2)

    def test_start_rotates_and_only_due_regions_are_fetched(self):
        starts = [self.asked[0]]
        for _ in range(5):
            self.asked.clear()
            self.collect()
            self.assertEqual(sorted(self.asked), sorted(R.REGIONS))
            starts.append(self.asked[0])
        self.assertEqual(starts, [*R.REGIONS, NCR])
        self.asked.clear()
        self.pages["slprsd"] = KeyboardInterrupt()               # 途中で殺された回(state は捨てられ、台帳だけ残る)
        kept = {p: p.read_bytes() for p in self.state.glob("*.json")}
        with self.assertRaises(KeyboardInterrupt):
            self.collect()
        for p, raw in kept.items():
            p.write_bytes(raw)
        self.assertEqual(self.asked, ["nlprsd", "slprsd"])
        self.asked.clear()
        self.pages["slprsd"] = page("slprsd")
        last_ok = fetch.load_state(KEY)["last_ok"]
        self.assertTrue(self.collect(5)[0])
        self.assertEqual(self.asked, ["visprsd", "minprsd", NCR])       # もう行った 2 地区には間隔の内側で行き直さない
        self.assertEqual(fetch.load_state(KEY)["last_ok"], last_ok)     # 5 地区そろった回ではない
        self.collect(15)
        self.assertEqual(fetch.load_state(KEY)["last_ok"], self.now.isoformat())

    def test_failed_region_waits_longer_without_holding_the_others(self):
        self.pages["visprsd"] = http(503)
        asked = []
        for _ in range(4):
            self.asked.clear()
            self.collect()
            asked.append("visprsd" in self.asked)
            self.assertEqual(len(self.asked), 4 + asked[-1])
        self.assertEqual(asked, [True, True, False, True])       # 14 分 → 28 分と延ばす。ほかの 4 地区は毎回
        self.assertEqual(due.overdue(KEY, fetch.load_state(KEY), self.now + timedelta(minutes=150)), [("pagasa-regional/visprsd", 210)])


class Meaning(Case):
    def test_explicit_empty(self):
        self.collect()
        self.send()
        u = self.consistent()
        self.assertEqual((u["outcome"], u["item_count"], u["active_json"]), ("explicit_empty", 0, "[]"))

    def test_never_confirmed_is_not_zero(self):
        self.pages[NCR] = http(503)
        self.collect()
        self.send()
        u = self.site()[NCR]
        self.assertEqual((u["outcome"], u["ok_at"], u["item_count"], u["active_json"]), ("unreachable", "", None, None))

    def test_expiry_does_not_depend_on_the_check(self):
        """9:34 発表・2 時間 → 11:34 ちょうどに切れる。確認の時刻が進んでも、期限も「掲載中」も変わらない。"""
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        self.send()
        active = lambda at: self.con.execute("SELECT COUNT(*) FROM advisory_summary WHERE expires_at > ?", (at,)).fetchone()[0]  # noqa: E731
        for _ in range(2):
            self.assertEqual([active(f"2026-09-26T{t}+08:00") for t in ("11:33:59", "11:34:00", "11:34:01")], [1, 0, 0])
            self.collect(150)                                    # 期限が過ぎてもページに載ったまま
            self.send()
        self.assertEqual((self.consistent()["outcome"], self.consistent()["item_count"]), ("issued", 1))

    def test_correction_with_the_same_number(self):
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        self.send()
        (old,) = self.unit()["active_ids"]
        self.pages[NCR] = page(NCR, advisory(14, "Meycauayan and Obando"))
        self.collect()
        self.send()
        (new,) = json.loads(self.consistent()["active_json"])
        self.assertNotEqual(new, old)
        self.assertEqual({r[0] for r in self.con.execute("SELECT id FROM advisories")}, {old, new})   # 本体は追記のまま
        self.assertEqual(self.unit()["changed_at"], self.now.isoformat())

    def test_real_page(self):
        got = R.read((FIX / "pagasa_regional_ncr.html").read_text(encoding="utf-8"), NCR)
        self.assertEqual((got.outcome, len(got.items), got.note), ("issued", 1, ""))
        self.assertEqual(got.items, R.parse((FIX / "pagasa_regional_ncr.html").read_text(encoding="utf-8"), NCR))


class NotModified(Case):
    def setUp(self):
        super().setUp()
        self.pages[EQ] = (FIX / "phivolcs_eq.html").read_text(encoding="utf-8")
        self.headers[EQ] = {"ETag": '"a"', "Last-Modified": "Mon, 21 Sep 2026 03:42:54 GMT"}

    def go(self):
        return self.collect(15, run.run_eq, EQ)

    def test_confirms_without_touching_the_data(self):
        self.assertTrue(self.go()[0])
        self.send()
        t1, csv = self.now.isoformat(), {p: p.read_bytes() for p in self.data.rglob("*.csv")}
        self.pages[EQ] = http(304)
        self.assertTrue(self.go()[0])
        self.assertTrue(self.conditional)
        st = fetch.load_state(EQ)
        self.assertEqual((st["last_ok"], st["last_changed"], st["etag"]), (self.now.isoformat(), t1, '"a"'))
        self.assertEqual({p: p.read_bytes() for p in self.data.rglob("*.csv")}, csv)
        self.assertEqual([u.key for u in self.units() if u.statements], [f"source_status:{EQ}"])   # 本体は 1 行も動かない
        self.send()
        self.assertEqual(self.status(EQ)[0], self.now.isoformat())

    def test_without_data_it_is_not_a_confirmation(self):
        self.go()
        t1 = self.now.isoformat()
        for p in (self.data / "earthquakes").glob("*.csv"):
            p.unlink()
        good, self.pages[EQ] = self.pages[EQ], http(304)
        self.assertFalse(self.go()[0])
        self.assertEqual(fetch.load_state(EQ)["last_ok"], t1)
        self.pages[EQ] = good
        self.assertTrue(self.go()[0])                            # 次は検証子を付けずに全文を取り直す
        self.assertFalse(self.conditional)
        self.assertEqual(fetch.load_state(EQ)["last_ok"], self.now.isoformat())

    def test_without_validators_it_is_a_failure(self):
        self.headers.clear()
        self.go()
        t1 = self.now.isoformat()
        self.pages[EQ] = http(304)
        with self.assertRaises(urllib.error.HTTPError):
            self.go()
        st = fetch.load_state(EQ)
        self.assertEqual((st["last_ok"], st["fails"]), (t1, 1))


class Registered(unittest.TestCase):
    def test_every_source_and_table_has_a_place(self):
        self.assertEqual(set(export.SOURCE_TABLES), set(due.SOURCES))
        listed = [t for names in export.SOURCE_TABLES.values() for t in names] + list(export.OTHER_TABLES) + list(export.LATE_TABLES)
        self.assertEqual(sorted(listed), sorted(set(export.COLUMNS) - {"source_status", "source_unit_status"}))
        self.assertEqual({s: [u for u, _ in rows[::len(R.PRODUCTS)]] for s, rows in export.UNIT_SOURCES.items()}, due.UNITS)


class Verify(Case):
    def test_catches_claims_that_do_not_hold(self):
        self.pages[NCR] = page(NCR, advisory(14))
        self.collect()
        good = fetch.load_state(KEY)
        at = lambda minutes: (self.now + timedelta(minutes=minutes)).isoformat()  # noqa: E731
        bad = {"本体の無い id": dict(active_ids=["ncrprsd:thunderstorm:x"]), "件数の食い違い": dict(item_count=0),
               "0 件なのに issued": dict(active_ids=[], item_count=0), "知らない outcome": dict(outcome="ok"),
               "試した時刻と違う": dict(checked_at=at(15)), "取れていないのに確認時刻が動いた": dict(outcome="unreachable", ok_at=at(15), checked_at=at(15)),
               "取れていないのにゼロ件": dict(outcome="unreachable", checked_at=at(15), active_ids=[], item_count=0)}
        check = lambda new: verify._check(f"state/{KEY}.json", json.dumps(new).encode(), json.dumps(good).encode())  # noqa: E731
        self.assertIsNone(check(good))
        for name, change in bad.items():
            new = json.loads(json.dumps(good))
            new["units"][NCR]["advisories"].update(change)
            with self.subTest(name):
                self.assertTrue(check(new))
        del good["units"][NCR]["outlook"]["ok_at"]
        with self.assertRaises(LookupError):                     # problems() が「読めない」として扱う
            check(good)


if __name__ == "__main__":
    unittest.main()
