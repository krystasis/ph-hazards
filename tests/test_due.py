"""いつ取りに行ってよいかの判定(collector/due.py)、手元の台帳、失敗と拒否の記録(collector/fetch.py)。通信なし。"""
import email.message
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

from collector import due, fetch, ledger, pagasa_regional, run, verify

EQ, REG, DAM = "phivolcs-eq", "pagasa-regional", "pagasa-flood"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat()


class PlanTest(unittest.TestCase):
    def one(self, key, state, rec=None, **kw):
        (d,) = due.plan(key, state, rec or {}, NOW, **kw)
        return d

    def test_every_source_is_listed_once(self):
        self.assertEqual(list(due.SOURCES), list(run.SOURCES))
        written = {spec[0] for spec in (*verify.CSV.values(), *verify.JSONL.values())}
        self.assertEqual(written, set(due.SOURCES))  # 取得元を足したら verify.py にも場所を足す

    def test_later_of_state_and_ledger_wins(self):
        self.assertTrue(self.one(EQ, {}).ok)
        self.assertTrue(self.one(EQ, {"last_fetch": ago(14)}).ok)
        self.assertFalse(self.one(EQ, {"last_fetch": ago(13)}).ok)
        self.assertFalse(self.one(EQ, {"last_fetch": ago(60)}, {"attempt_at": ago(1)}).ok)   # 台帳だけが知っている試行
        self.assertFalse(self.one(EQ, {"last_fetch": ago(1)}, {"attempt_at": ago(60)}).ok)
        self.assertEqual(self.one(EQ, {}, {"cooldown_until": ago(-60)}).reason, "cooldown")

    def test_force_ignores_interval_but_not_cooldown(self):
        self.assertTrue(self.one(EQ, {"last_fetch": ago(1)}, force=True).ok)
        self.assertFalse(self.one(EQ, {}, {"cooldown_until": ago(-1)}, force=True).ok)

    def test_absurd_future_does_not_block_forever(self):
        self.assertTrue(self.one(EQ, {"last_fetch": ago(-60 * 24 * 400)}).ok)

    def test_regions(self):
        self.assertEqual(len(due.plan(REG, {"last_fetch": ago(20)}, {}, NOW)), 1)            # units が無ければ取得元ごと
        state = {"last_fetch": ago(1), "units": {r: {"last_fetch": ago(1)} for r in pagasa_regional.REGIONS}}
        state["units"]["visprsd"] = {"last_fetch": ago(30), "last_ok": ago(30)}
        got = due.plan(REG, state, {}, NOW)
        self.assertEqual([d.unit for d in got if d.ok], ["visprsd"])
        rec = {"attempt_at": ago(1), "units": {"visprsd": {"attempt_at": ago(1)}}}
        self.assertFalse(any(d.ok for d in due.plan(REG, state, rec, NOW)))
        del state["units"]["ncrprsd"]                                                         # まだ記録の無い地域は対象
        self.assertEqual([d.unit for d in due.plan(REG, state, rec, NOW) if d.ok], ["ncrprsd"])
        state["cooldown_until"] = ago(-60)                                                    # 拒否はホストごと
        self.assertEqual({d.reason for d in due.plan(REG, state, {}, NOW)}, {"cooldown"})

    def test_backoff_is_modest(self):
        mins = lambda key: [due.fail_delay(key, n).total_seconds() / 60 for n in (1, 2, 3, 4, 50)]  # noqa: E731
        self.assertEqual(mins(EQ), [14, 28, 56, 58, 58])
        self.assertEqual(mins(DAM), [170] * 5)

    def test_overdue(self):
        self.assertEqual(due.overdue(EQ, {"last_ok": ago(100)}, NOW), [])
        self.assertEqual(due.overdue(EQ, {"last_ok": ago(200)}, NOW), [(EQ, 200)])
        self.assertEqual(due.overdue(EQ, {"last_ok": ago(200), "last_status": 304, "last_fetch": ago(5)}, NOW), [(EQ, 200)])  # 確認扱いにできない 304
        self.assertEqual(due.overdue(EQ, {}, NOW), [])


class FetchTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.led = self.dir / "ledger"
        for p in (mock.patch.dict(os.environ, {ledger.ENV: str(self.led)}), mock.patch.object(fetch, "STATE_DIR", self.dir / "state")):
            p.start()
            self.addCleanup(p.stop)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def get(self, effect, key=EQ, state=None):
        with mock.patch("urllib.request.urlopen", side_effect=effect) as m:
            try:
                fetch.fetch(key, "http://127.0.0.1:9/", {} if state is None else state, self.now)
            finally:
                self.calls = m.call_count

    def http(self, code, headers=None, body=b""):
        h = email.message.Message()
        for k, v in (headers or {}).items():
            h[k] = v
        return urllib.error.HTTPError("http://x", code, "x", h, io.BytesIO(body))

    def hours(self, key=EQ):
        state, rec = fetch.load_state(key), ledger.read(key)
        self.assertEqual(state["cooldown_until"], rec["cooldown_until"])
        return (datetime.fromisoformat(state["cooldown_until"]) - self.now).total_seconds() / 3600

    def test_refusals(self):
        cases = [(self.http(401), 24), (self.http(403), 24), (self.http(407), 24), (self.http(429), 6),
                 (self.http(429, {"Retry-After": "60"}), 6), (self.http(429, {"Retry-After": "36000"}), 10),
                 (self.http(429, {"Retry-After": format_datetime(self.now + timedelta(hours=9))}), 9),
                 (self.http(429, {"Retry-After": "こわれた値"}), 6),
                 (self.http(503, body=b"<title>Just a moment...</title>"), 24),
                 (urllib.error.URLError(OSError("Tunnel connection failed: 407 auth")), 24)]
        for e, hours in cases:
            with self.subTest(e=str(e), hours=hours):
                for f in self.dir.rglob("*.json"):
                    f.unlink()
                with self.assertRaises(fetch.Blocked):
                    self.get(e)
                self.assertAlmostEqual(self.hours(), hours, delta=0.01)
                self.assertEqual(self.calls, 1)

    def test_refusal_keeps_the_rest_of_the_state(self):
        fetch.save_state("pagasa-ffws", {"last": {"1": {"wl": "2"}}, "last_ok": "x"})
        with self.assertRaises(fetch.Blocked):
            self.get(self.http(403), "pagasa-ffws")                      # 河川は空の state を渡してくる
        self.assertEqual(fetch.load_state("pagasa-ffws")["last"], {"1": {"wl": "2"}})

    def test_failures_wait_without_retrying(self):
        for n, wait in ((1, 14), (2, 28), (3, 56)):
            with self.assertRaises(OSError):
                self.get(self.http(502) if n % 2 else TimeoutError("x"))
            state = fetch.load_state(EQ)
            self.assertEqual((self.calls, state["fails"], ledger.read(EQ)["fails"]), (1, n, n))
            self.assertEqual(datetime.fromisoformat(state["next_ok_at"]) - self.now, timedelta(minutes=wait))
            self.now += timedelta(hours=1)

    def test_attempt_is_written_before_the_request(self):
        def die(*a, **kw):
            rec = json.loads((self.led / f"{EQ}.json").read_text())
            self.assertEqual(rec["attempt_at"], self.now.isoformat())
            raise KeyboardInterrupt                                      # ここで殺された、の代わり
        with self.assertRaises(KeyboardInterrupt):
            self.get(die)
        self.assertFalse(any(d.ok for d in due.plan(EQ, {}, ledger.read(EQ), self.now + timedelta(minutes=13))))

    def test_no_request_when_the_ledger_cannot_be_written(self):
        self.led.write_text("ディレクトリではない")
        with self.assertRaises(OSError):
            self.get(AssertionError("行ってはいけない"))
        self.assertEqual(self.calls, 0)

    def test_broken_ledger_waits_one_interval(self):
        self.led.mkdir()
        (self.led / f"{EQ}.json").write_text('{"attempt_at": ')
        self.assertFalse(any(d.ok for d in due.plan(EQ, {}, ledger.read(EQ), self.now)))
        self.assertTrue(all(d.ok for d in due.plan(EQ, {}, ledger.read(EQ), self.now + timedelta(minutes=16))))


class LedgerMergeTest(unittest.TestCase):
    def test_merge(self):
        rec = {"attempt_at": ago(5), "next_ok_at": ago(-9), "cooldown_until": ago(-60), "last_block": {"reason": "403"}}
        state = {"last_fetch": ago(60), "last_ok": ago(60)}
        self.assertTrue(ledger.merge(state, rec))
        self.assertEqual((state["cooldown_until"], state["last_block"]), (ago(-60), {"reason": "403"}))
        self.assertNotIn("last_attempt", state)
        self.assertFalse(ledger.merge(state, rec))
        self.assertTrue(ledger.merge(state, rec, attempts=True))
        self.assertEqual((state["last_attempt"], state["next_ok_at"], state["last_ok"]), (ago(5), ago(-9), ago(60)))


if __name__ == "__main__":
    unittest.main()
