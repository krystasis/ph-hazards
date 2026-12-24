"""2026-09-21 に実際に出た注意報の文で、名寄せを確かめる。  python3 -m unittest discover -s tests"""
import json
import unittest
from pathlib import Path

from places.advisory_places import city_codes, details, extract, rain_scale
from places.eq_places import resolve
from places.gazetteer import key, load

NCR = ("Moderate to heavy rainshowers with lightning and strong winds are expected over Bataan (Limay, Mariveles, Pilar, and Orion), "
       "Cavite (Tagaytay, Trece Martires, General Emilio Aguinaldo, Gen. Mariano Alvarez, and Dasmarinas), "
       "Metro Manila (Quezon City, Caloocan, Marikina, and Pasig), Pampanga (Porac, Mabalacat, and Angeles), "
       "Rizal (Rodriguez, San Mateo, and Antipolo), Tarlac (Capas, San Jose, and Bamban), and Zambales (Iba) within the next 2 hours.\n\n"
       "The above condition is affecting Cavite (Naic, Maragondon, and Ternate) which may persist within 2 hours.")
VIS = ("Moderate to Heavy rainshowers with lightning and strong winds are expected over #Bohol(SierraBullones, Pilar, Duero) and #Cebu(CebuCity) "
       "within the next 30 minutes to an hour.\n\nThe above conditions are being experienced in #Bohol(Carmen, GarciaHernandez and Jagna) "
       "which may persist within 1 to 2 hours and may affect nearby areas.")
WATCH = "Thunderstorm is MORE LIKELY to develop over #DavaoCity, #DavaoDelNorte, #DavaoDeOro, #Camiguin and #LanaoDelNorte within 12 hours."
REGION = "Thunderstorm is MORE LIKELY to develop over #BicolRegion within 12 hours."


def names(areas, status=None):
    return {(a.province.name if a.province else a.region_code, c.name) for a in areas if status in (None, a.status) for c in a.cities}


class Keys(unittest.TestCase):
    def test_variants_share_a_key(self):
        self.assertEqual(key("#SierraBullones"), key("Sierra Bullones"))
        self.assertEqual(key("CebuCity"), key("City of Cebu"))
        self.assertEqual(key("Dasmarinas"), key("City of Dasmariñas"))
        self.assertEqual(key("Gen. Mariano Alvarez"), key("General Mariano Alvarez"))


class Advisories(unittest.TestCase):
    def test_ncr_style(self):
        areas = extract(NCR)
        self.assertEqual([u for a in areas for u in a.unmatched], [])
        got = names(areas)
        self.assertIn(("Cavite", "City of Trece Martires"), got)
        self.assertIn(("Cavite", "Gen. Mariano Alvarez"), got)
        self.assertIn(("Tarlac", "San Jose"), got)              # 全国に 9 つある San Jose のうち Tarlac の物
        self.assertIn(("Pampanga", "City of Angeles"), got)      # PSGC では州の外の独立市
        self.assertIn(("1300000000", "Quezon City"), got)        # Metro Manila は地域として引く
        san_jose = next(c for a in areas for c in a.cities if c.name == "San Jose")
        self.assertEqual(load().provinces[san_jose.province_code].name, "Tarlac")
        self.assertEqual({c for _, c in names(areas, "occurring")}, {"Naic", "Maragondon", "Ternate"})

    def test_hashtag_style(self):
        areas = extract(VIS)
        self.assertEqual([u for a in areas for u in a.unmatched], [])
        self.assertEqual({c for _, c in names(areas, "expected")}, {"Sierra Bullones", "Pilar", "Duero", "City of Cebu"})
        self.assertEqual({c for _, c in names(areas, "occurring")}, {"Carmen", "Garcia Hernandez", "Jagna"})
        pilar = next(c for a in areas for c in a.cities if c.name == "Pilar")
        self.assertEqual(load().provinces[pilar.province_code].name, "Bohol")  # Bataan の Pilar ではない

    def test_watch_whole_provinces(self):
        areas = extract(WATCH)
        self.assertEqual([u for a in areas for u in a.unmatched], [])
        self.assertEqual({a.province.name for a in areas if a.whole}, {"Davao del Norte", "Davao de Oro", "Camiguin", "Lanao del Norte"})
        self.assertIn("City of Davao", {c.name for a in areas for c in a.cities})
        self.assertTrue(all(a.likelihood == "MORE" for a in areas))
        self.assertGreater(len(city_codes(areas)), 40)

    def test_region(self):
        areas = extract(REGION)
        self.assertEqual((areas[0].region_code, areas[0].whole), ("0500000000", True))
        self.assertGreater(len(city_codes(areas)), 100)

    def test_no_place_sentence(self):
        self.assertEqual(extract("All are advised to take precautionary measures. Keep monitoring for updates."), [])


class EarthquakeLocations(unittest.TestCase):
    def check(self, location, town, province, km):
        p = resolve(location)
        self.assertEqual((p.city.name if p.city else None, p.province.name if p.province else None, p.distance_km), (town, province, km))

    def test_real_strings(self):
        self.check("005 km S 24° E of Kalamansig (Sultan Kudarat)", "Kalamansig", "Sultan Kudarat", 5)
        self.check("094 km S 79° E of Sarangani Island (Municipality Of Sarangani) (Davao Occidental)", "Sarangani", "Davao Occidental", 94)
        self.check("0 33 km S 84° E of General Luna (Surigao Del Norte)", "General Luna", "Surigao del Norte", 33)  # 距離の打ち間違い
        self.check("021 km S 84° E of Remedios Romualdez (Agusan Del Norte)", "Remedios T. Romualdez", "Agusan del Norte", 21)
        self.check("082m N 29° E of Palapag (Northern Samar)", "Palapag", "Northern Samar", 82)  # 2018 年の書式
        self.check("037 km N 80° E of Baculin (Davao Oriental)", "Baganga", "Davao Oriental", 37)  # aliases.json



class Summary(unittest.TestCase):
    """advisory_summary(ホームの地図用の 1 注意報 1 行)は advisory_cities と同じ町・同じ状態を持つ。"""

    def test_advisory_cities_と同じ町(self):
        from db.export import advisory_summary
        codes = city_codes(extract(NCR))
        adv = {"id": "a1", "region": "ncrprsd", "kind": "thunderstorm", "issued_at": "2026-09-21T14:00:00+08:00",
               "expires_at": "2026-09-21T16:00:00+08:00"}
        row = advisory_summary(adv, codes, "2026-09-21T06:00:00+00:00")
        towns = json.loads(row["towns_json"])
        self.assertEqual(row["n_towns"], str(len(codes)))
        self.assertEqual({t[2]: t[3] for t in towns}, {c: s[0] for c, s in codes.items()})
        self.assertEqual(row["status"], "occurring")                       # Naic などが occurring
        self.assertTrue(all(t[0] is not None and round(t[0], 3) == t[0] for t in towns))
        self.assertEqual(sum(json.loads(row["provinces_json"]).values()), len(codes))
        self.assertEqual(row["_wm"], "2026-09-21T06:00:00+00:00")

    def test_町が無い注意報(self):
        from db.export import advisory_summary
        row = advisory_summary({"id": "a2", "region": "minprsd", "kind": "rainfall", "issued_at": "", "expires_at": ""}, {}, "x")
        self.assertEqual((row["n_towns"], row["towns_json"], row["provinces_json"], row["status"]), ("0", "[]", "{}", ""))


FIXTURE = Path(__file__).parent / "fixtures" / "pagasa_advisories.jsonl"   # 実物の発表(2026-09〜12)
REAL = {r["case"]: r for r in map(json.loads, FIXTURE.read_text(encoding="utf-8").splitlines())}
NCR_CODE = "1300000000"


class RealAdvisories(unittest.TestCase):
    def read(self, case: str):
        areas = extract(REAL[case]["text"])
        self.assertEqual([u for a in areas for u in a.unmatched], [])
        return areas, city_codes(areas), details(areas)

    def code(self, province: str, town: str) -> str:
        g = load()
        return g.city(town, g.province(province)).code

    def test_可能性は低い(self):
        for case in ("info_ncr", "info_vis"):
            _, codes, d = self.read(case)
            self.assertEqual(set(codes.values()), {"watch"})          # 既存の値は変えない
            self.assertEqual(d["likelihood"], "less")
        self.assertEqual(self.read("watch_ncr")[2]["likelihood"], "more")
        self.assertEqual(self.read("rain_affecting")[2]["likelihood"], "")

    def test_低いと言う文のほかに雨の文があれば_less_にしない(self):
        text = REAL["info_ncr"]["text"] + "\nModerate to heavy rains are expected over Rizal within 2 hours."
        self.assertEqual(details(extract(text))["likelihood"], "")

    def test_Greater_Metro_Manila_Area_は括弧の中の州(self):
        g = load()
        _, codes, d = self.read("watch_ncr")
        want = {c.code for c in g.cities_in_region(NCR_CODE)}
        whole = {NCR_CODE}
        for name in ("Bulacan", "Rizal", "Laguna", "Cavite"):
            want |= {c.code for c in g.cities_in_province(g.province(name).code)}
            whole.add(g.province(name).code)
        self.assertEqual(set(codes), want)
        self.assertEqual(set(d["whole"]), whole)
        # 括弧の列挙が無ければ範囲を決めつけない
        areas = extract("Thunderstorm is MORE LIKELY to develop over Greater Metro Manila Area within 12 hours.")
        self.assertEqual((city_codes(areas), areas[0].unmatched), ({}, ["Greater Metro Manila Area"]))

    def test_段階の行(self):
        g = load()
        _, codes, d = self.read("warning_slp")
        for name, level in (("Camarines Norte", "orange"), ("Albay", "orange"), ("Sorsogon", "yellow"), ("Catanduanes", "yellow")):
            for c in g.cities_in_province(g.province(name).code):
                self.assertEqual((d["levels"][c.code], codes[c.code]), (level, "expected"))
                self.assertNotIn(c.code, d["rains"])                  # 段階の行に雨の強さは書かれていない
        batuan = self.code("Masbate", "Batuan")                       # 「The above conditions」= 直前の文の強さ
        self.assertEqual((codes[batuan], d["rains"][batuan], batuan in d["levels"]), ("occurring", 3, False))
        self.assertEqual(self.read("warning_red")[2]["levels"][self.code("Camarines Norte", "Daet")], "red")

    def test_NCR_の大雨警報(self):
        g = load()
        _, codes, d = self.read("warning_ncr")
        self.assertEqual(d["levels"][self.code("Rizal", "Tanay")], "orange")
        self.assertEqual(d["levels"][self.code("Bulacan", "Norzagaray")], "yellow")
        manila = {c.code for c in g.cities_in_region(NCR_CODE)}       # 「Meanwhile, light to moderate … rains affecting Metro Manila」
        self.assertEqual({codes[c] for c in manila}, {"occurring"})
        self.assertEqual({d["rains"][c] for c in manila}, {2})
        self.assertFalse(manila & set(d["levels"]))
        _, codes, d = self.read("warning_expect")                     # 「Meanwhile, expect light to moderate … over Bataan」
        bataan = {c.code for c in g.cities_in_province(g.province("Bataan").code)}
        self.assertEqual({(codes[c], d["rains"][c]) for c in bataan}, {("expected", 2)})

    def test_終わりの知らせの雨は読まない(self):
        self.assertEqual(self.read("warning_final")[1], {})           # 「was observed over Quezon for the past 1 hour」

    def test_弱い雨の発表(self):
        _, codes, d = self.read("rain_affecting")
        self.assertEqual((len(codes), set(codes.values()), set(d["rains"].values())), (3, {"occurring"}, {1}))
        self.assertEqual(d["rain_words"], {1: "Light to moderate"})

    def test_注意報だけの別名(self):
        g = load()
        areas, codes, _ = self.read("siargao")
        got = {c.name for a in areas if a.province and a.province.name == "Surigao del Norte" for c in a.cities}
        self.assertLessEqual({"Burgos", "Dapa", "Del Carmen", "General Luna", "Pilar", "San Benito", "San Isidro", "Santa Monica"}, got)
        self.assertIn("1102317000", codes)                            # Island Garden City of Samal
        self.assertIn("0990101000", self.read("isabela")[1])          # Basilan 島の Isabela(Negros Occidental ではない)
        self.assertIsNone(g.city("Bumbaran", g.province("Lanao del Sur")))   # 地震の場所の付け方は変えない

    def test_状態の違う文の強さを混ぜない(self):
        d = details(extract("Heavy to intense rains are expected over #Bohol(Pilar) within 2 hours.\n"
                            "Light to moderate rains are being experienced in #Bohol(Pilar) which may persist within 1 hour."))
        self.assertEqual(set(d["rains"].values()), {1})

    def test_知らない言い回しに番号を付けない(self):
        self.assertEqual((rain_scale("Light to Moderate to at times Heavy"), rain_scale("{EXPECTED INTENSITY}"), rain_scale("moderate to torrential")), (2, 0, 0))
        areas = extract("{EXPECTED INTENSITY} rains are expected over #Bohol(Pilar).\n\nThe above conditions are being experienced in #Bohol(Duero).")
        self.assertEqual((len(city_codes(areas)), details(areas)["rains"]), (2, {}))


class Details(unittest.TestCase):
    def test_表は送信の単位が自分で作る(self):
        import sqlite3
        from db import export
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript((Path(export.__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        shape = lambda: con.execute("SELECT sql FROM sqlite_master WHERE name = 'advisory_details'").fetchone()[0].split()  # noqa: E731
        want = shape()
        con.execute("DROP TABLE advisory_details")
        rows = {(c,): export.advisory_details(r["id"], details(extract(r["text"])), f"2026-12-{i + 1:02d}") for i, (c, r) in enumerate(REAL.items())}
        manifest: dict = {}
        unit = export._watermark_unit("advisory_details", {"advisory_details": rows}, manifest)
        con.executescript("\n".join(unit.statements))
        unit.apply(manifest)
        self.assertEqual(shape(), want)
        self.assertEqual(export._watermark_unit("advisory_details", {"advisory_details": rows}, manifest).statements, [])
        one = lambda case, cols: con.execute(f"SELECT {cols} FROM advisory_details WHERE advisory_id = ?", (REAL[case]["id"],)).fetchone()  # noqa: E731
        self.assertEqual(one("info_ncr", "likelihood, level, rain, levels_json"), ("less", None, None, "{}"))
        daet = RealAdvisories().code("Camarines Norte", "Daet")
        self.assertEqual(one("warning_red", f"level, json_extract(levels_json, '$.\"{daet}\"')"), ("red", "red"))
        self.assertEqual(one("rain_affecting", "rain, typeof(rain), rain_words_json"), (1, "integer", '{"1":"Light to moderate"}'))


if __name__ == "__main__":
    unittest.main()
