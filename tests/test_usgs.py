"""USGS フィードの解析と PHIVOLCS との照合。

**入力は全部合成。** 公開されている仕様(GeoJSON Summary Format)の欄に合わせて手で作った物で、実在の地震ではない。
"""
import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collector import eq_match, gate, run, usgs_eq
from collector.fetch import Response
from scripts import eval_eq_match

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def ms(iso: str) -> int:
    return round(datetime.fromisoformat(iso).timestamp() * 1000)


def feature(eid="us_syn1", time="2026-12-23T04:00:30Z", updated="2026-12-23T04:20:00Z", lon=121.0, lat=14.0, depth=10.0, **props):
    p = {"mag": 5.1, "place": "SYNTHETIC", "time": ms(time), "updated": ms(updated), "status": "automatic", "tsunami": 0,
         "net": "us", "code": eid[2:], "ids": f",{eid},", "sources": ",us,", "magType": "mb", "type": "earthquake"} | props
    return {"type": "Feature", "id": eid, "properties": p, "geometry": {"type": "Point", "coordinates": [lon, lat, depth]}}


def feed(*features) -> str:
    return json.dumps({"type": "FeatureCollection", "metadata": {"title": "SYNTHETIC", "status": 200}, "features": list(features)})


def rows(*features) -> list[dict]:
    return usgs_eq.parse(feed(*features)).rows


def ph(when="2026-12-23T12:00:00+08:00", lat="14.0", lon="121.0", mag="5.0", bulletin="x/2026_1223_0400_B1.html") -> dict:
    return {"event_id": f"{when[:16]}_{lat}_{lon}", "datetime_pht": when, "lat": lat, "lon": lon, "depth_km": "10.0",
            "mag": mag, "location": "SYNTHETIC", "bulletin": bulletin}


LATER = ph(when="2026-12-23T19:00:00+08:00", lat="7.0", lon="126.0", bulletin="x/later.html")  # 記録がここまで届いている印


class Parse(unittest.TestCase):
    def test_fields(self):
        r = rows(feature(time="2026-12-23T04:00:30.123Z", ids=",us_syn1,at_syn,", sources=",us,at,", tsunami=1))[0]
        self.assertEqual(r["time_utc"], "2026-12-23T04:00:30.123Z")
        self.assertEqual((r["lat"], r["lon"], r["depth_km"], r["mag"]), ("14.0", "121.0", "10.0", "5.1"))
        self.assertEqual((r["ids"], r["sources"], r["tsunami_flag"]), ("at_syn|us_syn1", "at|us", "1"))

    def test_missing_is_blank_and_zero_is_zero(self):
        self.assertEqual([(r["mag"], r["depth_km"], r["mag_type"]) for r in rows(feature(mag=None, magType=None, depth=None))], [("", "", "")])
        self.assertEqual([(r["mag"], r["depth_km"]) for r in rows(feature(mag=0, depth=0))], [("0.0", "0.0")])

    def test_unusable_and_outside_are_counted_separately(self):
        got = usgs_eq.parse(feed(feature(), feature("tokyo", lat=35.7, lon=139.7), feature("notime", time="2026-12-23T04:00:30Z") | {
            "properties": {"time": None, "updated": 1}}, feature("nogeo") | {"geometry": None}))
        self.assertEqual((got.total, len(got.rows), got.outside, got.bad), (4, 1, 1, ["notime", "nogeo"]))

    def test_box_edges(self):
        self.assertTrue(usgs_eq.in_box(1.0, 116.0) and usgs_eq.in_box(23.0, 131.0))
        self.assertFalse(usgs_eq.in_box(0.99, 121.0) or usgs_eq.in_box(14.0, 131.01))

    def test_empty_feed_is_fine_but_broken_feed_is_an_error(self):
        self.assertEqual(rows(), [])
        for bad in ("<html>", "{}", "[]"):
            with self.assertRaises(ValueError):
                usgs_eq.parse(bad)

    def test_month_is_philippine_time(self):
        self.assertEqual(usgs_eq.month_of(rows(feature(time="2026-11-30T15:59:59.999Z"))[0]), "2026-11")
        self.assertEqual(usgs_eq.month_of(rows(feature(time="2026-11-30T16:00:00Z"))[0]), "2026-12")
        self.assertEqual(usgs_eq.around("2026-12"), {"2026-11", "2026-12", "2027-01"})


class Revisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def save(self, *features):
        n = usgs_eq.save(rows(*features), self.root, NOW)
        return tuple(n[k] for k in ("new", "revised", "resent", "stale"))

    def stored(self) -> dict[str, list[dict]]:
        return usgs_eq.read_history(self.root)

    def test_resend_revision_and_stale(self):
        self.assertEqual(self.save(feature()), (1, 0, 0, 0))
        self.assertEqual(self.save(feature()), (0, 0, 1, 0))
        new = feature(updated="2026-12-23T05:00:00Z", mag=5.3, status="reviewed")
        self.assertEqual(self.save(new), (0, 1, 0, 0))
        self.assertEqual(self.save(new), (0, 0, 1, 0))
        self.assertEqual(self.save(feature()), (0, 0, 0, 1))  # 古い版が後から届いても戻さない
        got = self.stored()["2026-12"]
        self.assertEqual([(r["mag"], r["changed"]) for r in got], [("5.1", ""), ("5.3", "mag|status")])

    def test_reordered_ids_are_not_a_change(self):
        self.save(feature(ids=",us_syn1,at_syn,"))
        self.assertEqual(self.save(feature(ids=",at_syn,us_syn1,")), (0, 0, 1, 0))

    def test_changed_content_with_same_updated_is_kept(self):
        self.save(feature())
        self.assertEqual(self.save(feature(mag=5.2)), (0, 1, 0, 0))
        self.assertEqual(len(self.stored()["2026-12"]), 2)

    def test_preferred_id_change_is_the_same_event(self):
        self.save(feature("at_syn", ids=",at_syn,"))
        self.assertEqual(self.save(feature("us_syn1", ids=",at_syn,us_syn1,", updated="2026-12-23T05:00:00Z")), (0, 1, 0, 0))
        self.assertEqual([len(g) for g in usgs_eq.group_events(self.stored()["2026-12"])], [2])

    def test_time_correction_across_month_stays_in_one_file(self):
        self.save(feature(time="2026-11-30T15:59:59Z", updated="2026-11-30T16:20:00Z"))
        self.assertEqual(self.save(feature(time="2026-11-30T16:00:01Z", updated="2026-11-30T17:00:00Z")), (0, 1, 0, 0))
        self.assertEqual({m: len(r) for m, r in self.stored().items()}, {"2026-11": 2})


class Match(unittest.TestCase):
    def one(self, usgs, *phivolcs):
        got = eq_match.match(rows(usgs), [*phivolcs, LATER])
        self.assertEqual(len(got), 1)
        return got[0]

    def test_match_across_time_zones(self):
        r = self.one(feature(), ph())  # 04:00:30 UTC = 12:00:30 PHT
        self.assertEqual((r["result"], r["time_diff_s"], r["distance_km"], r["mag_diff"]), ("matched", "0.0", "0.0", "0.1"))
        self.assertEqual((r["phivolcs_event_id"], r["phivolcs_time_precision"]), (ph()["event_id"], "min"))

    def test_time_threshold_with_minute_precision(self):
        # 記録は 12:00:00〜12:01:00 のどこか。そこからの差で測る。
        for t, want in (("2026-12-23T04:02:30Z", "matched"), ("2026-12-23T04:02:31Z", "unmatched"),
                        ("2026-12-23T03:58:30Z", "matched"), ("2026-12-23T03:58:29Z", "unmatched")):
            self.assertEqual(self.one(feature(time=t), ph())["result"], want, t)

    def test_seconds_from_bulletin_name_only_when_it_agrees(self):
        r = self.one(feature(), ph(bulletin="x/2026_1223_040010_B2.html"))
        self.assertEqual((r["phivolcs_time_precision"], r["time_diff_s"]), ("sec", "20.0"))
        r = self.one(feature(), ph(bulletin="x/2026_1223_041510_B2.html"))
        self.assertEqual((r["phivolcs_time_precision"], r["time_diff_s"]), ("min", "0.0"))

    def test_distance_threshold(self):
        self.assertAlmostEqual(eq_match.km(14, 121, 15, 121), 111.19, places=1)
        self.assertEqual(self.one(feature(lat=14.44), ph())["result"], "matched")    # 48.9 km
        self.assertEqual(self.one(feature(lat=14.46), ph())["result"], "unmatched")  # 51.1 km

    def test_two_phivolcs_candidates_are_held(self):
        r = self.one(feature(), ph(), ph(when="2026-12-23T12:01:00+08:00", lat="14.1"))
        self.assertEqual((r["result"], r["candidates"], r["phivolcs_event_id"], r["mag_diff"]), ("hold", 2, "", ""))
        self.assertEqual(len(r["candidate_ids"].split("|")), 2)

    def test_two_usgs_events_claiming_one_record_are_held(self):
        got = eq_match.match(rows(feature("us_a"), feature("us_b", time="2026-12-23T04:01:10Z")), [ph(), LATER])
        self.assertEqual([r["result"] for r in got], ["hold", "hold"])

    def test_pending_until_phivolcs_catches_up(self):
        self.assertEqual(eq_match.match(rows(feature()), [ph(when="2026-12-23T11:00:00+08:00")])[0]["result"], "pending")
        self.assertEqual(eq_match.match(rows(feature()), [])[0]["result"], "pending")
        self.assertEqual(self.one(feature())["result"], "unmatched")

    def test_missing_magnitude_still_matches(self):
        r = self.one(feature(mag=None), ph())
        self.assertEqual((r["result"], r["usgs_mag"], r["mag_diff"]), ("matched", "", ""))
        self.assertEqual(self.one(feature(), ph(mag=""))["mag_diff"], "")

    def test_latest_version_is_used_and_counted(self):
        got = eq_match.match(rows(feature(lat=16.0), feature(updated="2026-12-23T05:00:00Z")), [ph(), LATER])
        self.assertEqual([(r["result"], r["usgs_versions"]) for r in got], [("matched", 2)])

    def test_non_earthquake_and_deleted_are_ignored(self):
        self.assertEqual(eq_match.match(rows(feature(type="quarry blast"), feature("us_x", status="deleted")), [ph(), LATER]), [])

    def test_tsunami_flag_is_not_carried_into_the_crosscheck(self):
        self.assertFalse([f for f in eq_match.FIELDS if "tsunami" in f])


class Build(unittest.TestCase):
    def test_month_boundary_and_phivolcs_file_is_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "earthquakes").mkdir()
            # USGS では 11 月(PHT)の最後の秒、PHIVOLCS では 12 月の最初の分
            for month, r in (("2026-12", ph(when="2026-12-01T00:00:00+08:00", bulletin="x/a.html")), ("2026-11", ph(when="2026-11-02T00:00:00+08:00"))):
                with (root / "earthquakes" / f"{month}.csv").open("w", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=list(r))
                    w.writeheader()
                    w.writerow(r)
            before = {p.name: p.read_bytes() for p in (root / "earthquakes").iterdir()}
            usgs_eq.save(rows(feature(time="2026-11-30T15:59:58Z")), root, NOW)
            self.assertEqual(eq_match.build(root)["2026-11"]["matched"], 1)
            first = (root / "eq_crosscheck" / "2026-11.csv").read_bytes()
            eq_match.build(root)
            self.assertEqual((root / "eq_crosscheck" / "2026-11.csv").read_bytes(), first)
            self.assertEqual({p.name: p.read_bytes() for p in (root / "earthquakes").iterdir()}, before)


class Evaluate(unittest.TestCase):
    def test_grid(self):
        got = {(r["sec"], r["km"]): r for r in eval_eq_match.evaluate(rows(feature(lat=14.6)), [ph(), LATER])}  # 66.7 km
        self.assertEqual((got[90, 50]["unmatched"], got[90, 75]["matched"], got[90, 75]["chance"]), (1, 1, 0.0))


class Gate(unittest.TestCase):
    def doc(self, d: str, status: str) -> Path:
        (Path(d) / "usgs-eq.md").write_text(f"| 項目 | 値 |\n|---|---|\n| **status** | {status} |\n", encoding="utf-8")
        return Path(d)

    def test_repository_documents(self):
        for key in ("usgs-eq", "ecmwf-open-data", "nasa-imerg", "phivolcs-tsunami", "panahon-heat", "pagasa-heat-index"):
            self.assertTrue(gate.status_of(key), key)
            with self.assertRaises(gate.NotApproved, msg=key):
                gate.require_approved(key)
            self.assertNotIn(key, run.SOURCES)
        gate.require_approved("phivolcs-eq")

    def test_only_approved_passes(self):
        with tempfile.TemporaryDirectory() as d:
            gate.require_approved("usgs-eq", self.doc(d, "**approved(収集のみ)**"))
            for s in ("review(未承認。取らない)", "未 approved", "not approved", ""):
                with self.assertRaises(gate.NotApproved, msg=s):
                    gate.require_approved("usgs-eq", self.doc(d, s))
            with self.assertRaises(gate.NotApproved):
                gate.require_approved("no-such-source", Path(d))

    def test_unapproved_run_never_touches_the_network_or_state(self):
        get = mock.Mock()
        with mock.patch.object(usgs_eq, "save_state") as save, self.assertRaises(gate.NotApproved):
            usgs_eq.run(NOW, force=True, get=get)
        get.assert_not_called()
        save.assert_not_called()

    def test_approved_run_picks_feed_and_interval(self):
        state, calls = {}, []

        def get(key, url, st, now):
            calls.append((url.rsplit("/", 1)[-1], st.get("etag")))
            return Response(200, feed(feature()), "tag-" + str(len(calls)), None)

        with tempfile.TemporaryDirectory() as d, mock.patch.object(usgs_eq, "load_state", lambda k: state), \
                mock.patch.object(usgs_eq, "save_state", lambda k, s: None):
            docs = self.doc(d, "approved")
            notes = [usgs_eq.run(NOW + timedelta(minutes=m), docs=docs, root=Path(d), get=get)[1] for m in (0, 3, 5, 10, 90, 95)]
        # 初回は 1 日分、以後 1 時間分、80 分空いた後だけ 1 日分を 1 回。検証子は URL ごと。
        self.assertEqual(calls, [("all_day.geojson", None), ("all_hour.geojson", None), ("all_hour.geojson", "tag-2"),
                                 ("all_day.geojson", "tag-1"), ("all_hour.geojson", "tag-3")])
        self.assertEqual(notes[1], "not due")


if __name__ == "__main__":
    unittest.main()
