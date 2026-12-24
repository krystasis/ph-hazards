"""書き出しのキャッシュ(db/cache.py)を使っても、送る SQL と manifest が全件計算と 1 文字も変わらないこと。

どの試験も同じデータと manifest から「キャッシュなし」と「あり」の両方で plan() を作り、丸ごと比べる。
"""
import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collector import phivolcs_eq
from db import cache as cache_mod, export, send
from db.cache import Cache, code_key

TOWNS = ["008 km N 59° E of Kapalong (Davao Del Norte)", "009 km S 14° E of Mondragon (Northern Samar)", "012 km S 10° W of Nowhere (Atlantis)"]
RIVER = ["time_pht", "station_code", "station", "wl_m", "flag", "alert_m", "alarm_m", "critical_m"]
MONTHS = ("2026-08", "2026-09", "2026-10", "2026-11")
CODE = code_key()   # 毎回計算しない


def quake(at: str, mag: float, town: int = 0) -> dict:
    lat, lon = (7.62, 125.77) if town == 0 else (12.44, 124.77)
    return {"event_id": f"{at[:16].replace('-', '').replace(':', '')}_{lat}_{lon}", "datetime_pht": at, "lat": str(lat), "lon": str(lon),
            "depth_km": "17.0", "mag": str(mag), "location": TOWNS[town], "bulletin": "b.html"}


def advisory(i: int, seen: str, region: str = "ncrprsd", towns: str = "#Bohol(SierraBullones, Pilar)") -> dict:
    return {"id": f"{region}:rainfall:{i}", "region": region, "kind": "rainfall", "title": "t", "number": str(i), "issued_at": "2026-11-01T02:00:00+08:00",
            "first_seen_utc": seen, "text": f"Light to Moderate rains are expected over {towns} and #Cebu within the next 2 to 3 hours."}


def outlook(issued: str, tmax: int) -> dict:
    return {"region": "ncrprsd", "issued_at": issued, "days": [{"day_index": 0, "name": "Tuesday", "tmin": 24, "tmax": tmax, "wind": "Moderate"}],
            "provinces": {"x": {"name": "Metro Manila", "days": [[22, tmax, "Moderate", "northeast", "Slight"]]}}}


class CacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.data, self.state, self.folder = self.dir / "data", self.dir / "state", self.dir / "cache"
        for m in MONTHS:
            self.quakes(m, [quake(f"{m}-0{d}T0{d}:00:00+08:00", 2.0 + d / 2, d % 3) for d in range(1, 9)])
            self.river(m, [f"{m}-0{d}T00:00:00+08:00" for d in range(1, 4)])
        self.jsonl("advisories/2026-10", [advisory(1, "2026-10-05T00:00:00+00:00"), advisory(2, "2026-10-06T00:00:00+00:00")])
        self.jsonl("advisories/2026-11", [advisory(3, "2026-11-05T00:00:00+00:00")])
        self.jsonl("outlook/2026-10", [outlook("2026-10-05T05:00:00+08:00", 30)])
        self.jsonl("outlook/2026-11", [outlook("2026-11-05T05:00:00+08:00", 31), outlook("2026-11-06T05:00:00+08:00", 32)])

    # -- データを書く・読む
    def table(self, name: str, fields: list[str], rows: list[dict]):
        p = self.data / f"{name}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)

    def quakes(self, month: str, rows: list[dict]):
        self.table(f"earthquakes/{month}", phivolcs_eq.FIELDS, rows)

    def read(self, name: str) -> list[dict]:
        with (self.data / f"{name}.csv").open(newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def river(self, month: str, times: list[str], level: str = "22.2"):
        self.table(f"river_levels/{month}", RIVER, [{"time_pht": t, "station_code": "1", "station": "Montalban", "wl_m": level} for t in times])

    def jsonl(self, name: str, rows: list[dict]):
        p = self.data / f"{name}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    # -- 書き出す
    def run_plan(self, manifest: dict, cache: Cache | None, max_rows: int | None = None):
        new = json.loads(json.dumps(manifest))
        out = []
        for u in export.plan(export.build(self.data, self.state, cache), manifest, max_rows):
            u.apply(new)
            out.append((u.key, u.table, u.statements, u.rows, u.backlog, u.needs))
        return out, new

    def same(self, manifest: dict, max_rows: int | None = None) -> tuple[list, dict, Cache]:
        """あり・なしで同じことを確かめて、(送る物のある単位, 新しい manifest, 使ったキャッシュ) を返す。"""
        full = self.run_plan(manifest, None, max_rows)
        cache = Cache(self.folder, CODE)
        self.assertEqual(self.run_plan(manifest, cache, max_rows), full)
        return [u for u in full[0] if u[2]], full[1], cache

    def sent(self) -> dict:
        """全部送った後の manifest(キャッシュもできている)。"""
        return self.same({})[1]


class SameResult(CacheTest):
    def test_empty_cache_then_warm_then_nothing_to_send(self):
        units, manifest, cache = self.same({})
        self.assertTrue(units)
        self.assertEqual(cache.hits, 0)
        _, _, cache = self.same({})
        self.assertEqual(cache.misses, 0)
        units, again, _ = self.same(manifest)
        self.assertEqual((units, again), ([], manifest))

    def test_unchanged_files_are_not_computed_again(self):
        manifest = self.sent()
        # 直近 2 か月の地震だけは行ごとの記録を作るために読む。注意報の名寄せと頻度の計算はしない
        with mock.patch.object(export, "city_codes", side_effect=AssertionError), mock.patch.object(export, "outlook_place", side_effect=AssertionError), \
                mock.patch.object(export.rates, "from_points", side_effect=AssertionError), \
                mock.patch.object(export, "quake_rows", wraps=export.quake_rows) as q:
            self.run_plan(manifest, Cache(self.folder, CODE))
        self.assertEqual(q.call_count, export.RECENT_MONTHS)

    def test_new_rows(self):
        manifest = self.sent()
        self.quakes("2026-11", self.read("earthquakes/2026-11") + [quake("2026-11-20T01:00:00+08:00", 5.8)])
        self.river("2026-11", ["2026-11-01T00:00:00+08:00", "2026-11-20T00:00:00+08:00"])
        self.jsonl("advisories/2026-11", [advisory(3, "2026-11-05T00:00:00+00:00"), advisory(4, "2026-11-21T00:00:00+00:00")])
        self.jsonl("outlook/2026-11", [outlook("2026-11-05T05:00:00+08:00", 31), outlook("2026-11-06T05:00:00+08:00", 35)])
        units, _, cache = self.same(manifest)
        rows = {u[0]: u[3] for u in units}
        self.assertEqual((rows["earthquakes:2026-11"], rows["big_quakes"], rows["river_levels"], rows["advisories"], rows["regional_outlook"]), (1, 1, 1, 1, 1))
        self.assertGreater(cache.hits, 0)

    def test_new_month(self):
        manifest = self.sent()
        self.quakes("2026-12", [quake("2026-12-01T01:00:00+08:00", 4.2, 1)])
        self.river("2026-12", ["2026-12-01T00:00:00+08:00"])
        self.jsonl("advisories/2026-12", [advisory(9, "2026-11-30T18:00:00+00:00")])
        _, new, _ = self.same(manifest)
        self.assertEqual(sorted(new["earthquakes"]["rows"]), ["2026-11", "2026-12"])

    def test_past_month_corrected_and_cancelled(self):
        manifest = self.sent()
        for month in ("2026-08", "2026-10"):   # 行ごとの記録が無い月と、ある月
            rows = self.read(f"earthquakes/{month}")
            rows[2]["mag"] = "6.3"
            del rows[4]
            self.quakes(month, rows)
        units, _, _ = self.same(manifest)
        sql = {u[0]: u[2] for u in units}
        self.assertTrue(sql["earthquakes:2026-08"][0].startswith("DELETE FROM earthquakes WHERE occurred_at >="))
        self.assertTrue(sql["earthquakes:2026-10"][-1].startswith("DELETE FROM earthquakes WHERE event_id IN"))

    def test_newest_quakes_cancelled(self):
        """最新の地震が消えると、30 日・24 か月の窓も戻る。"""
        manifest = self.sent()
        self.quakes("2026-11", [])
        self.same(manifest)

    def test_files_gone(self):
        manifest = self.sent()
        for name in ("earthquakes/2026-09.csv", "earthquakes/2026-11.csv", "river_levels/2026-10.csv", "advisories/2026-11.jsonl", "outlook/2026-10.jsonl"):
            (self.data / name).unlink()
        self.same(manifest)
        for p in self.data.rglob("*.*"):
            p.unlink()
        self.same(manifest)

    def test_manifest_behind_or_partial(self):
        _, part, _ = self.same({}, max_rows=8)
        self.assertNotIn("2026-08", part["earthquakes"]["months"])
        self.same(part, max_rows=8)
        behind = self.sent()
        for table in ("river_levels", "advisories", "advisory_cities", "advisory_summary"):
            behind[table] = {"sent_until": "2026-10-05T12:00:00+00:00"}
        behind["earthquakes"]["months"]["2026-08"] = "x"
        behind["regional_outlook"].popitem()
        self.assertGreaterEqual(len(self.same(behind)[0]), 6)


class FallsBackToFull(CacheTest):
    """要約からは同じ結果を言い切れない並び。"""

    def test_quake_in_the_wrong_month_file(self):
        manifest = self.sent()
        moved = {**self.read("earthquakes/2026-10")[3], "mag": "5.9"}
        self.quakes("2026-11", self.read("earthquakes/2026-11") + [moved])
        self.same(manifest)
        self.assertIsInstance(export.build(self.data, self.state, Cache(self.folder, CODE))["earthquakes"], dict)

    def test_same_advisory_in_two_files(self):
        manifest = self.sent()
        self.jsonl("advisories/2026-12", [advisory(2, "2026-12-01T00:00:00+00:00", towns="#Bohol(Pilar)")])
        self.same(manifest)
        self.same({})
        # 後のファイルの方が取得時刻が古い: 勝つのは後の行なので、送信位置より新しい前の行を送ってはいけない
        self.jsonl("advisories/2026-12", [advisory(3, "2026-10-01T00:00:00+00:00")])
        for table in export.ADVISORY:
            manifest[table] = {"sent_until": "2026-10-20T00:00:00+00:00"}
        self.assertEqual([u for u in self.same(manifest)[0] if u[0] in export.ADVISORY], [])

    def test_same_river_and_outlook_keys_in_two_files(self):
        manifest = self.sent()
        self.river("2026-12", ["2026-11-03T00:00:00+08:00", "2026-12-01T00:00:00+08:00"], "99.9")
        self.jsonl("outlook/2026-12", [outlook("2026-11-06T05:00:00+08:00", 40)])
        self.same(manifest)
        units, _, _ = self.same({})
        self.assertEqual({u[0]: u[3] for u in units}["river_levels"], 13)   # 3 × 4 か月 + 新しい 1 行。重なりは二重に送らない


class BrokenCache(CacheTest):
    def damage(self, change):
        files = sorted(self.folder.glob("*.json"))
        self.assertTrue(files)
        for p in files:
            p.write_bytes(change(p.read_bytes()))

    def test_unusable_files_are_ignored_and_rebuilt(self):
        manifest = self.sent()
        self.quakes("2026-11", self.read("earthquakes/2026-11")[:-1])
        for name, change in {"空": lambda b: b"", "途中で切れた": lambda b: b[:len(b) // 2], "別の物": lambda b: b"\xff\xfe\n\x00",
                             "本体だけ違う": lambda b: b.partition(b"\n")[0] + b"\n{}", "別のコード": lambda b: b"0" * 64 + b[64:]}.items():
            with self.subTest(name):
                self.damage(change)
                _, _, cache = self.same(manifest)
                self.assertEqual(cache.hits, 0)
                self.assertEqual(self.same(manifest)[2].misses, 0)   # 作り直してある

    def test_place_that_cannot_be_used(self):
        self.folder.write_text("ディレクトリでない")
        self.same({})
        self.folder.unlink()
        self.folder.mkdir()
        self.folder.chmod(0o500)
        self.addCleanup(self.folder.chmod, 0o700)
        self.same({})
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_code_key_follows_the_code_and_dictionaries(self):
        root = self.dir / "root"
        for name in ("db/export.py", "places/aliases.json", "vendor/psgc/cities.json", "collector/tcb_parse.py"):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("1")
        seen = {code_key(root)}
        for p in sorted(root.rglob("*.*")):
            p.write_text("2")
            seen.add(code_key(root))
        self.assertEqual(len(seen), 5)


class Entrances(CacheTest):
    def test_only_when_the_place_is_given(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop(cache_mod.ENV, None)
            self.assertIsNone(cache_mod.from_env())
            os.environ[cache_mod.ENV] = " "
            self.assertIsNone(cache_mod.from_env())

    def test_send_and_export_use_it(self):
        def text(main, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch("sys.argv", ["x", *args]):
                main()
            return out.getvalue()

        args = (str(self.data), "--state", str(self.state), "--manifest")
        for main, extra in ((lambda: send.main(), ("--dry-run",)), (export.main, ())):
            got = []
            for i, env in enumerate(({cache_mod.ENV: ""}, {cache_mod.ENV: str(self.folder)}, {cache_mod.ENV: str(self.folder)})):
                with mock.patch.dict(os.environ, env):
                    got.append(text(main, *args, str(self.dir / f"m{len(extra)}{i}.json"), *extra))
            self.assertEqual(got[0], got[1])
            self.assertEqual(got[0], got[2])
            self.assertTrue(list(self.folder.glob("earthquakes-*.json")))


if __name__ == "__main__":
    unittest.main()
