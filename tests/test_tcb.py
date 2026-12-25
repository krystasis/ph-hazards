"""台風公報。実物は 2026-09-24〜27 の Typhoon "Queenie"(data/tcb/2026-09.jsonl)。

- pagasa_tcb_queenie.html: 2026-09-27 17:00 の公報のページ(実物の切り抜き。コメントアウトされた HTML を含む)
- pagasa_tcb_queenie_2026-09-27T11.txt: 2026-09-27 11:00 の公報の本文(実物を整えた物)
- pagasa_tcb_rosal_signals.txt: 2026-10 の Rosal の公報 3 つのシグナルの欄(実物。各段の説明は「Impact of the Wind」の 1 行目で切った)。
  見出しに段階の番号が無い
- pagasa_tcb_signals_SYNTHETIC.txt: **SYNTHETIC(手で作った物)**。番号が文字で出る書き方と、実物に無い地域の書き方を確かめる
"""
import json
import re
import tempfile
import unittest
from pathlib import Path

from collector import pagasa_tcb as T
from collector import tcb_clean, tcb_parse
from places.advisory_places import _CITY_IN_PROVINCE
from places.gazetteer import load

FIX = Path(__file__).parent / "fixtures"
DATA = Path(__file__).parent.parent / "data" / "tcb" / "2026-09.jsonl"

# 整える前の行(2026-09-27 17:00 の公報。取得したままの本文の頭と尻)
LEGACY_HEAD = ('Typhoon "Queenie"\n\nTOS\n\n-->\n\nTyphoon "Queenie"\n\nTropical Cyclone: ALERT -->\n\n'
               "Issued at 05:00 pm, 27 September 2026\n"
               "(Valid for broadcast until the next advisory to be issued at 5:00 AM tomorrow) -->\n"
               "(Valid for broadcast until the next advisory to be issued at 5:00 AM tomorrow)\n\n")


def fix(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class Collect(unittest.TestCase):
    def test_page_is_stored_clean(self):
        items = T.parse_all(fix("pagasa_tcb_queenie.html"))
        self.assertEqual(len(items), 1)
        text = items[0]["text"]
        for junk in ("-->", "TOS", "ALERT", "Previous", "Bulletin Archive", "TCB#"):
            self.assertNotIn(junk, text)
        self.assertEqual(text.count("(Valid for broadcast"), 1)
        self.assertTrue(text.startswith('Typhoon "Queenie"\n\nIssued at 05:00 pm, 27 September 2026\n'))
        self.assertIn("QUEENIE HAS EXITED THE PHILIPPINE AREA OF RESPONSIBILITY.", text)
        self.assertEqual(items[0]["sha"], T.sha_of(text))
        self.assertEqual(T.parse(fix("pagasa_tcb_queenie.html")), items[0])

    def test_legacy_row_cleans_to_the_same_text(self):
        """整える前の行を tcb_clean で整えると、同じページを今の収集器で読んだ本文と一致する。"""
        page_text = T.parse_all(fix("pagasa_tcb_queenie.html"))[0]["text"]
        body = page_text.split("\n\n", 3)[3]   # 「QUEENIE HAS EXITED …」から後ろ
        legacy = LEGACY_HEAD + body + "\n\nTropical Cyclone Bulletin Archive\n\nTCB#1_queenie.pdf\n\nPrevious Next\n-->"
        self.assertEqual(T.clean_text(legacy), page_text)
        self.assertEqual(T.clean_text(page_text), page_text)   # 何度かけても同じ

    def test_two_cyclones_two_bulletins(self):
        page = fix("pagasa_tcb_queenie.html")
        a, b = page.index('<div role="tabpanel"'), page.index("We always find ways")
        pane = page[a:b]
        second = pane.replace("Queenie", "Rolly").replace("QUEENIE", "ROLLY").replace('id="tcwb-1"', 'id="tcwb-2"')
        items = T.parse_all(page[:a] + pane + second + page[b:])
        self.assertEqual([i["text"].split("\n")[0] for i in items], ['Typhoon "Queenie"', 'Typhoon "Rolly"'])

    def test_clean_file_dedupes_and_keeps_sha(self):
        rows = [{"fetched_utc": "2026-09-27T09:39:04+00:00", "sha": "old1",
                 "text": LEGACY_HEAD + "X\n\nTropical Cyclone Bulletin Archive\n\nTCB#13_queenie.pdf\n\nPrevious Next\n-->"},
                {"fetched_utc": "2026-09-27T10:09:04+00:00", "sha": "old2",
                 "text": LEGACY_HEAD + "X\n\nTropical Cyclone Bulletin Archive\n\nTCB#13_queenie.pdf\nTCB#14_queenie.pdf\n\nPrevious Next\n-->"}]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "2026-09.jsonl"
            p.write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertEqual(tcb_clean.clean_file(p), (2, 1))
            out = [json.loads(ln) for ln in p.read_text().splitlines()]
            self.assertEqual(out[0]["sha"], "old1")
            self.assertNotIn("-->", out[0]["text"])
            self.assertEqual(tcb_clean.clean_file(p), (1, 1))


class Parse(unittest.TestCase):
    def test_real_bulletin(self):
        a = tcb_parse.parse(fix("pagasa_tcb_queenie_2026-09-27T11.txt"))
        self.assertEqual((a["name"], a["category"]), ("Queenie", "Typhoon"))
        self.assertEqual(a["issued_at"], "2026-09-27T11:00:00+08:00")
        self.assertEqual(a["next_advisory_at"], "2026-09-27T17:00:00+08:00")
        self.assertEqual(a["headline"], "QUEENIE FURTHER INTENSIFIES AND IS ABOUT TO EXIT THE PHILIPPINE AREA OF RESPONSIBILITY.")
        self.assertEqual(a["par_status"], "exiting")
        self.assertTrue(a["center_text"].startswith("The center of the eye of Typhoon QUEENIE was estimated"))
        self.assertEqual((a["center_lat"], a["center_lon"]), (24.9, 127.6))
        self.assertEqual(a["movement"], "Moving North Northeastward at 10 km/h")
        self.assertEqual((a["max_wind_kmh"], a["gust_kmh"]), (150, 185))
        self.assertEqual(a["forecast_positions"][0]["at"], "2026-09-27T20:00:00+08:00")
        self.assertEqual([f["outside_par"] for f in a["forecast_positions"]], [True, True, True])
        self.assertTrue(a["coastal_text"].startswith("24-Hour Sea Condition Outlook"))
        self.assertIsNotNone(a["land_hazards_text"])
        self.assertEqual(a["signals"], [])   # 「No Tropical Cyclone Wind Signal」

    def test_all_real_bulletins(self):
        """2026-09 の実物全部。発表時刻・強さ・位置が本文どおりに取れる。"""
        got = {}
        for ln in DATA.read_text(encoding="utf-8").splitlines():
            a = tcb_parse.parse(json.loads(ln)["text"])
            got[a["issued_at"]] = (a["category"], a["par_status"], a["max_wind_kmh"], a["center_lat"], a["center_lon"])
            self.assertEqual(a["name"], "Queenie")
            self.assertTrue(a["headline"] and a["movement"] and a["forecast_positions"])
            self.assertEqual(a["signals"], [])
        self.assertEqual(len(got), 14)
        self.assertEqual(got["2026-09-24T11:00:00+08:00"], ("Tropical Storm", "inside", 75, 17.8, 134.1))
        self.assertEqual(got["2026-09-24T23:00:00+08:00"][4], 132.0)   # 本文は「132. °E」
        self.assertEqual(got["2026-09-25T23:00:00+08:00"][:3], ("Severe Tropical Storm", "inside", 95))
        self.assertEqual(got["2026-09-26T23:00:00+08:00"][:3], ("Typhoon", "inside", 120))
        self.assertEqual(got["2026-09-27T17:00:00+08:00"], ("Typhoon", "outside", 155, 25.6, 128.5))

    def test_missing_values_are_none(self):
        a = tcb_parse.parse('Typhoon "X"\n\nsomething else entirely')
        self.assertEqual((a["name"], a["category"]), ("X", "Typhoon"))
        for k in ("issued_at", "next_advisory_at", "center_lat", "max_wind_kmh", "movement", "headline"):
            self.assertIsNone(a[k])
        self.assertEqual((a["par_status"], a["forecast_positions"], a["signals"]), ("unknown", [], []))

    def test_par_status_rules(self):
        f = tcb_parse.par_status
        self.assertEqual(f("X HAS ENTERED THE PHILIPPINE AREA OF RESPONSIBILITY", "at 500 km East (15.0 °N, 130.0 °E )", ""), "inside")
        self.assertEqual(f("X IS ABOUT TO EXIT THE PHILIPPINE AREA OF RESPONSIBILITY", "at 700 km (24.9 °N, 127.6 °E )", ""), "exiting")
        self.assertEqual(f("X HAS EXITED THE PHILIPPINE AREA OF RESPONSIBILITY.", "(OUTSIDE PAR) (25.6 °N, 128.5 °E )", ""), "outside")
        self.assertEqual(f("X CONTINUES TO MOVE WESTWARD", "1,500 km East of Mindanao (OUTSIDE PAR)",
                           "X is forecast to enter the PAR tomorrow."), "entering")
        self.assertEqual(f(None, None, None), "unknown")


class Signals(unittest.TestCase):
    """番号が文字で出る書き方(SYNTHETIC)。"""

    def setUp(self):
        text = fix("pagasa_tcb_signals_SYNTHETIC.txt")
        self.rows = tcb_parse.parse_signals(text.split("Wind Signal", 1)[1])
        self.by = {(r["signal"], r["area"]): r for r in self.rows}

    def test_portion_with_towns(self):
        p = self.by[(3, "The northern portion of mainland Cagayan")]
        self.assertEqual((p["area_kind"], p["province_code"], p["city_code"]), ("portion", "0201500000", None))
        towns = [r["area"] for r in self.rows if r["signal"] == 3 and r["area_kind"] == "city"]
        self.assertEqual(towns, ["Santa Ana", "Gonzaga", "Aparri", "Buguey"])
        self.assertEqual(self.by[(3, "Santa Ana")]["city_code"], "0201523000")   # Cagayan の Santa Ana(Pampanga ではない)
        self.assertEqual(self.by[(1, "Casiguran")]["province_code"], "0307700000")  # Aurora の Casiguran(Sorsogon ではない)

    def test_rest_and_provinces(self):
        self.assertEqual(self.by[(2, "the rest of Cagayan")]["area_kind"], "portion")
        self.assertEqual(self.by[(2, "Batanes")]["area_kind"], "province")
        self.assertEqual(self.by[(2, "the northern and central portions of Isabela")]["province_code"], "0203100000")
        self.assertEqual(self.by[(2, "Ilagan City")]["city_code"], "0203114000")
        self.assertEqual(self.by[(1, "Metro Manila")]["province_code"], "1300000000")
        self.assertEqual(self.by[(1, "Dinagat Islands")]["area_kind"], "province")
        self.assertEqual(self.by[(3, "Babuyan Islands")]["province_code"], "0201500000")

    def test_descriptors_and_island_heads_are_not_places(self):
        areas = {r["area"] for r in self.rows}
        for word in ("Luzon", "Visayas", "Mindanao", "Wind threat", "Strong winds", "36 hours"):
            self.assertFalse(any(word.lower() in a.lower() for a in areas), word)
        self.assertEqual(len(self.rows), 29)
        self.assertTrue(all(r["province_code"] for r in self.rows))

    def test_no_signal(self):
        self.assertEqual(tcb_parse.parse_signals("No Tropical Cyclone Wind Signal"), [])
        self.assertEqual(tcb_parse.parse_signals(""), [])


class CityNames(unittest.TestCase):
    """市の名前の書き方。同じ名前の町や州が別にある市(Quezon City・San Juan City など)も、その市に当たること。"""
    NCR = "1300000000"

    @classmethod
    def setUpClass(cls):
        cls.g = load()
        cls.ncr = cls.g.cities_in_region(cls.NCR)
        # 独立市 → 公報で親に書かれる州。Zamboanga City はどの州にも書かれない(単独で書かれる)
        cls.huc = [(cls.g.cities[c], cls.g.provinces[p].name) for c, p in _CITY_IN_PROVINCE.items()]

    @staticmethod
    def forms(c):
        bare = re.sub(r"^City of | City$", "", c.name)
        if c.level != "City":   # Pateros は町
            return [bare, bare.upper()]
        return [bare, f"{bare} City", f"City of {bare}", f"{bare} City".upper(), c.name.upper()]

    def signal(self, text):
        return tcb_parse.read_signals(f"Signal No. 1\n{text}")

    def test_NCRの17市町を括弧の中の書き方で引く(self):
        self.assertEqual(len(self.ncr), 17)
        for c in self.ncr:
            for name in self.forms(c):
                for head in ("the northern portion of Metro Manila", "the rest of Metro Manila", "Metro Manila"):
                    with self.subTest(name=name, head=head):
                        rows, st = self.signal(f"{head} ({name})")
                        self.assertEqual([(r["province_code"], r["city_code"]) for r in rows if r["area_kind"] == "city"], [(self.NCR, c.code)])
                        self.assertEqual(st["unplaced"], 0)

    def test_独立市を親の州の括弧の中で引く(self):
        self.assertEqual(len(self.huc), 17)
        for c, prov in self.huc:
            for name in self.forms(c)[1:]:
                with self.subTest(name=name, prov=prov):
                    rows, _ = self.signal(f"the northern portion of {prov} ({name})")
                    self.assertEqual([r["city_code"] for r in rows if r["area_kind"] == "city"], [c.code])

    def test_単独で書かれた市は同じ名前の州ではない(self):
        for c in [c for c in self.ncr if c.level == "City"] + [c for c, _ in self.huc] + [self.g.cities["0931700000"]]:
            for name in self.forms(c)[1:]:
                with self.subTest(name=name):
                    rows, _ = self.signal(name)
                    self.assertEqual([(r["area_kind"], r["city_code"]) for r in rows], [("city", c.code)])

    def test_レビューで見つかった文(self):
        rows, st = self.signal("the northern portion of Metro Manila (Caloocan City, Quezon City, San Juan City), Quezon, Cebu")
        self.assertEqual([(r["area"], r["province_code"], r["city_code"]) for r in rows], [
            ("the northern portion of Metro Manila", self.NCR, None), ("Caloocan City", self.NCR, "1380100000"),
            ("Quezon City", self.NCR, "1381300000"), ("San Juan City", self.NCR, "1381400000"),
            ("Quezon", "0405600000", None), ("Cebu", "0702200000", None)])   # City の付かない名前は州のまま
        self.assertEqual(st["status"], "read")

    def test_決まらない市は州に広げない(self):
        rows, st = self.signal("Naga City")   # Camarines Sur と Cebu にある
        self.assertEqual([(r["province_code"], r["city_code"]) for r in rows], [(None, None)])
        self.assertEqual(st["unplaced"], 1)


ROSAL = Path(__file__).parent.parent / "data" / "tcb" / "2026-10.jsonl"
CAGAYAN, CALAYAN = "0201500000", "0201509000"


def rosal(issued: str) -> str:
    """実物の切り抜きから、発表時刻が一致する公報のシグナルの欄。"""
    parts = dict(p.split("\n", 1) for p in fix("pagasa_tcb_rosal_signals.txt").split("=== ")[1:])
    return parts[issued].split("Wind Signal", 1)[1]


def town_level(rows: list[dict], code: str, prov: str) -> int | None:
    """市町の段階の決まり(db/schema.sql の cyclone_signals の説明)。"""
    return max((r["signal"] for r in rows if r["city_code"] == code or (r["province_code"] == prov and (
        r["area_kind"] == "province" or (r["area_kind"] == "portion" and r["area"].lower().startswith("the rest of"))))), default=None)


class RealSignals(unittest.TestCase):
    """2026-10 の Rosal の実物。"""

    def test_番号の無い見出しは風速で段階を決める(self):
        rows, st = tcb_parse.read_signals(rosal("11:00 am, 21 October 2026"))
        self.assertEqual([r["area"] for r in rows if r["signal"] == 2], ["Batanes"])
        self.assertEqual([(r["area"], r["area_kind"], r["province_code"], r["city_code"]) for r in rows if r["signal"] == 1][:3], [
            ("Cagayan", "province", CAGAYAN, None), ("Babuyan Islands", "portion", CAGAYAN, CALAYAN),   # 「Cagayan including Babuyan Islands」
            ("the eastern portion of Isabela", "portion", "0203100000", None)])
        self.assertEqual((st["status"], st["basis"], st["blocks"], st["blocks_read"], st["unplaced"]), ("read", "wind_range", 2, 2, 0))
        self.assertEqual([(d["signal"], d["wind"], d["areas"]) for d in st["detail"]], [(2, "62-88", 1), (1, "39-61", 23)])

    def test_島々の残りは州の残りではない(self):
        rows, _ = tcb_parse.read_signals(rosal("11:00 pm, 22 October 2026"))
        by = {(r["signal"], r["area"]): r for r in rows}
        for name in ("Babuyan Is", "Panuitan Is", "Calayan Is", "Camiguin Is"):   # Camiguin 州ではない
            self.assertEqual(by[(2, name)]["city_code"], CALAYAN)
        rest = by[(1, "The rest of Babuyan Islands")]
        self.assertEqual((rest["area_kind"], rest["province_code"], rest["city_code"]), ("portion", None, CALAYAN))
        self.assertEqual(by[(1, "mainland Cagayan")]["area_kind"], "province")
        # 島々の残りが強い段階でも、本土の町に広がらない
        up, _ = tcb_parse.read_signals("Signal No. 2\nThe rest of Babuyan Islands\nSignal No. 1\nmainland Cagayan")
        self.assertEqual((town_level(up, CALAYAN, CAGAYAN), town_level(up, "0201505000", CAGAYAN)), (2, 1))

    def test_括弧の後の_including(self):
        rows, st = tcb_parse.read_signals(rosal("05:00 pm, 23 October 2026"))
        self.assertEqual(st["status"], "read")
        self.assertEqual([(r["area"], r["province_code"]) for r in rows if r["area_kind"] == "portion"], [
            ("The northern portion of Cagayan", CAGAYAN), ("Babuyan Islands", CAGAYAN),
            ("the northern portion of Ilocos Norte", "0102800000"), ("the northern portion of Apayao", "1408100000")])
        self.assertEqual(sum(r["area_kind"] == "city" for r in rows), 31)
        self.assertEqual(town_level(rows, "0201529000", CAGAYAN), None)   # Tuguegarao は挙がっていない

    def test_手元の全公報(self):
        got = {}
        for ln in ROSAL.read_text(encoding="utf-8").splitlines():
            a = tcb_parse.parse(json.loads(ln)["text"])
            if a["name"] != "Rosal":
                continue
            st = a["signal_status"]
            got[a["issued_at"][5:13]] = (st["status"], [(d["signal"], d["areas"]) for d in st["detail"]])
            self.assertFalse([r for r in a["signals"] if not r["city_code"] and (r["area_kind"] == "city" or not r["province_code"])])
            self.assertFalse([r for r in a["signals"] if r["area"] in ("-", "Luzon", "Visayas", "Mindanao", "Affected Areas")])
        self.assertEqual(len(got), 17)
        self.assertEqual(got.pop("10-24T11"), ("none", []))
        self.assertEqual({s for s, _ in got.values()}, {"read"})
        self.assertEqual(got["10-20T11"][1], [(1, 31)])
        self.assertEqual(got["10-22T17"][1], [(2, 3), (1, 11)])
        self.assertEqual(got["10-24T05"][1], [(1, 1)])


class SameNames(unittest.TestCase):
    """町と、地域・州・島の名前が同じ物(SYNTHETIC)。町より広い場所かもしれない名前を、町だけの発令と読まない。"""

    @classmethod
    def setUpClass(cls):
        cls.g = load()

    def read(self, text):
        rows, st = tcb_parse.read_signals(f"Signal No. 2\n{text}")
        return [(r["area"], r["area_kind"], r["province_code"], r["city_code"]) for r in rows], st["status"]

    def test_地域と町のどちらか決まらない名前は場所不明(self):
        for name in ("Caraga", "CARAGA", "Caraga Region", "Dinagat", "Davao", "Zamboanga", "Surigao", "Panay", "Samal", "Samal City", "Panaon", "Batan"):
            with self.subTest(name=name):
                self.assertEqual(self.read(name), ([(name, "portion", None, None)], "partial"))
        self.assertEqual(self.read("Caraga and Davao Oriental")[1], "partial")
        for name, prov in {"Caraga": "Davao Oriental", "Dinagat": "Dinagat Islands", "Davao": "Davao del Sur", "Surigao": "Surigao del Norte",
                           "Zamboanga": "Zamboanga del Sur", "Panay": "Capiz", "Samal": "Bataan", "Panaon": "Misamis Occidental", "Batan": "Aklan"}.items():
            for text in (f"{name}, {prov}", f"Surigao del Sur, {name}, {prov}, Bohol"):   # 地域と州の並びかもしれない
                with self.subTest(text=text):
                    rows, status = self.read(text)
                    self.assertIn((name, "portion", None, None), rows)
                    self.assertEqual(status, "partial")

    def test_括弧で州が付いていれば町(self):
        town = ("Caraga", "city", "1102500000", "1102504000")
        for text in ("Caraga (Davao Oriental)", "Davao Oriental (Caraga, Manay)", "the southern portion of Davao Oriental (Caraga)"):
            with self.subTest(text=text):
                rows, status = self.read(text)
                self.assertIn(town, rows)
                self.assertEqual(status, "read")
        for text in ("Caraga, Davao del Sur", "Caraga (Surigao del Norte, Surigao del Sur)"):
            self.assertEqual(self.read(text)[1], "partial", text)
        self.assertEqual(self.read("Davao City, Surigao City, Zamboanga City")[1], "read")

    def test_州と同じ名前の町は州の全体と読む(self):
        same = {p.name: p.code for p in self.g.provinces.values() if "(" not in p.name and p.code != "1999900000"
                and tcb_parse._key(p.name) in self.g.cities_by_key}
        self.assertEqual(len(same), 20)
        for name, code in same.items():
            with self.subTest(name=name):
                self.assertEqual(self.read(name), ([(name, "province", code, None)], "read"))

    def test_同じ段の同じ名前の町と州を両方残す(self):
        town = "the northern portion of Nueva Vizcaya (Quezon, Solano)"
        rows, _ = self.read(f"{town}, Quezon")   # 町が先でも、州の全体の行が消えない
        self.assertIn(("Quezon", "province", "0405600000", None), rows)
        self.assertIn(("Quezon, Nueva Vizcaya", "city", "0205000000", "0205011000"), rows)
        self.assertCountEqual(self.read(f"Quezon, {town}")[0], rows)
        rows, status = self.read("the southern portion of Davao Oriental (Caraga), Caraga")
        self.assertIn(("Caraga", "portion", None, None), rows)
        self.assertIn(("Caraga, Davao Oriental", "city", "1102500000", "1102504000"), rows)
        self.assertEqual(status, "partial")
        self.assertEqual(len(self.read("Baguio City, Baguio City")[0]), 1)

    def test_島々の表に町と同じ名前を置かない(self):
        self.assertFalse(set(tcb_parse.ISLAND_GROUPS) & set(self.g.cities_by_key))
        self.assertLessEqual(set(tcb_parse.ISLAND_TOWNS), set(tcb_parse.ISLAND_GROUPS))
        for k, prov in tcb_parse.ISLAND_GROUPS.items():
            self.assertTrue(k.endswith(("island", "islands")), k)
            p = self.g.province(prov)
            self.assertIsNotNone(p, k)
            if k in tcb_parse.ISLAND_TOWNS:
                self.assertIsNotNone(tcb_parse._island_town(k, p, self.g), k)
        for k in tcb_parse.WIDER_ISLANDS:   # 町が 1 つに決まる名前だけ(決まらなければ元から場所不明)
            self.assertIsNotNone(self.g.city(k), k)

    def test_島々と同じ名前の町(self):
        self.assertEqual(self.read("Cuyo"), ([("Cuyo", "city", "1705300000", "1705310000")], "read"))
        self.assertEqual(self.read("Cuyo Islands"), ([("Cuyo Islands", "portion", "1705300000", None)], "read"))
        self.assertEqual(self.read("Lubang Islands"), ([("Lubang Islands", "portion", "1705100000", None)], "read"))   # Lubang と Looc
        self.assertEqual(self.read("the rest of Bucas Grande Islands"), ([("the rest of Bucas Grande Islands", "portion", None, "1606723000")], "read"))
        self.assertEqual(self.read("the rest of Polillo Islands"), ([("the rest of Polillo Islands", "portion", None, None)], "partial"))   # Quezon の残り全部ではない

    def test_and_で並んだ島々(self):
        for text, want in {
                "Ticao and Burias Islands": [("Ticao Islands", "portion", "0504100000", None), ("Burias Islands", "portion", "0504100000", None)],
                "Siargao and Bucas Grande Islands": [("Siargao Islands", "portion", "1606700000", None), ("Bucas Grande Islands", "portion", "1606700000", "1606723000")],
                "Bantayan and Camotes Islands": [("Bantayan Islands", "portion", "0702200000", None), ("Camotes Islands", "portion", "0702200000", None)],
                "Dinagat and Siargao Islands": [("Dinagat Islands", "province", "1608500000", None), ("Siargao Islands", "portion", "1606700000", None)],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.read(text), (want, "read"))
        self.assertEqual(self.read("Catanduanes and Burias Islands")[0][0], ("Catanduanes", "province", "0502000000", None))

    def test_州の別の書き方(self):
        for name, code in {"Quezon Province": "0405600000", "Mt. Province": "1404400000", "Mountain Province": "1404400000"}.items():
            self.assertEqual(self.read(name), ([(name, "province", code, None)], "read"))
        rows, status = self.read("Batanes, northern Cagayan (Aparri), and northern and central Isabela")
        self.assertEqual((rows[1:], status), ([
            ("northern Cagayan", "portion", CAGAYAN, None), ("Aparri", "city", CAGAYAN, "0201505000"),
            ("northern and central Isabela", "portion", "0203100000", None)], "read"))
        self.assertEqual(self.read("Northern Samar, Southern Leyte, South Cotabato")[0], [
            ("Northern Samar", "province", "0804800000", None), ("Southern Leyte", "province", "0806400000", None),
            ("South Cotabato", "province", "1206300000", None)])
        for name in ("Southern Samar", "Northern Leyte", "Southern Cotabato", "Northern Cagayan Valley", "Eastern Quezon City"):
            self.assertEqual(self.read(name), ([(name, "portion", None, None)], "partial"))


class SignalLevel(unittest.TestCase):
    HEAD = "Tropical Cyclone Wind Signal no.\n\nAffected Areas\n\nLuzon\n\nBatanes\n\nMeteorological Condition\n\n"

    def test_定義と一致する範囲だけ(self):
        f = lambda s: tcb_parse.wind_level(s)[0]  # noqa: E731
        self.assertEqual([f(f"Winds of {w} may be expected") for w in (
            "39-61 km/h", "39 to 61 km/h", "greater than 62 km/h and up to 88 km/h", "greater than 89 km/h up to 117 km/h", "118–184 km/h",
            "185 km/h or higher", "greater than 185 km/h", "at least 185 km/h")], [1, 1, 2, 3, 4, 5, 5, 5])
        for w in ("30-60 km/h", "61-120 km/h", "greater than 171 km/h up to 220 km/h", "39-60 km/h", "60 km/h or higher", "strong"):
            self.assertIsNone(f(f"Winds of {w} may be expected"), w)
        self.assertIsNone(f("Winds of 39-61 km/h, then 62-88 km/h"))   # 2 種類あれば決めない

    def test_読めない段はシグナルなしと区別する(self):
        rows, st = tcb_parse.read_signals(self.HEAD + "Winds of 30-60 km/h may be expected")
        self.assertEqual((rows, st["status"], st["basis"], st["blocks"], st["blocks_read"]), ([], "unreadable", None, 1, 0))
        self.assertEqual(st["detail"], [{"signal": None, "basis": None, "wind": "30-60", "areas": 0}])
        self.assertEqual(tcb_parse.read_signals("No Tropical Cyclone Wind Signal")[1]["status"], "none")
        for unknown in ("", "Signals are raised over Batanes"):
            self.assertEqual(tcb_parse.read_signals(unknown)[1]["status"], "unreadable")
        for whole in ("No Tropical Cyclone\n Wind Signal.", "NO TROPICAL CYCLONE WIND SIGNAL HOISTED AT THIS TIME",
                      "No Tropical Cyclone Wind Signal is in effect at this time.", "No Tropical Cyclone Wind Signals are in effect"):
            self.assertEqual(tcb_parse.read_signals(whole)[1]["status"], "none", whole)
        for part in ("Wind Signal 2\nBatanes\n62–88 km/h\nNo Tropical Cyclone Wind Signal is in effect over Visayas",
                     "No Tropical Cyclone Wind Signal\nHowever TCWS may be raised over Batanes",
                     "No Tropical Cyclone Wind Signal is in effect over Visayas", "No Tropical Cyclone Wind Signal No. 3 areas",
                     "Luzon\nBatanes\nVisayas\nNo Tropical Cyclone Wind Signal"):
            self.assertEqual(tcb_parse.read_signals(part), ([], {"status": "unreadable", "basis": None, "blocks": 0, "blocks_read": 0, "unplaced": 0, "detail": []}), part)
        rows, st = tcb_parse.read_signals(self.HEAD + "Winds of 62-88 km/h\n" + self.HEAD + "Winds of 30-60 km/h")
        self.assertEqual((len(rows), st["status"]), (1, "partial"))
        rows, st = tcb_parse.read_signals("TCWS No. 1\nBatanes and Atlantis")
        self.assertEqual((len(rows), st["status"], st["basis"], st["unplaced"]), (2, "partial", "printed", 1))

    def test_本文の番号と風速が食い違う段は読まない(self):
        block = "TCWS No. {}\nBatanes\nMeteorological Condition\nWinds of {} km/h may be expected\n"
        rows, st = tcb_parse.read_signals(block.format(2, "62-88") + block.format(1, "89-117"))
        self.assertEqual(([(r["signal"], r["area"]) for r in rows], st["status"], st["blocks_read"]), ([(2, "Batanes")], "partial", 1))
        self.assertEqual(st["detail"][1], {"signal": None, "basis": None, "wind": "89-117", "areas": 0})
        self.assertEqual(tcb_parse.read_signals(block.format(1, "89-117"))[1]["status"], "unreadable")
        for wind in ("39-61", "30-60"):   # 一致する / 風速から段階が決まらない(食い違いとは言えない)
            self.assertEqual(tcb_parse.read_signals(block.format(1, wind))[1]["status"], "read", wind)

    def test_画像の解像度を番号と読まない(self):
        f = lambda src: tcb_parse.image_level(f'<img src="/img/{src}">')  # noqa: E731
        self.assertEqual([f(s) for s in ("tcws-2x.png", "tcws-1.5x.png", "signal2x.png", "tcws-12.png", "signal-1a2b.png", "tcws@2x.png")], [None] * 6)
        self.assertEqual([f(s) for s in ("signal_3@2x.png", "tcws_3-2x.png", "tcws-2.png", "TCWS No. 4.png", "signal5")], [3, 3, 2, 4, 5])

    def test_画像の名前から番号を取る(self):
        """SYNTHETIC: 実物の HTML は手元に無い。番号が画像だという推測に備えた物。"""
        def page(img: str) -> str:
            panel = (f'(Areas with TCWS)\n<div class="signal-no col-md-2">Tropical Cyclone Wind Signal no.<br/>\n {img}</div>\n<div>Affected Areas\n</div>'
                     "<div>Luzon</div>\n<p>Batanes</p>\n<div>Meteorological Condition</div>\n<p>Winds of 39-61 km/h may be expected</p>")
            return fix("pagasa_tcb_queenie.html").replace("<span>No Tropical Cyclone Wind Signal</span>", panel)

        def read(item: dict) -> dict:
            return tcb_parse.parse(item["text"], signal_html=item.get("signal_html"))["signal_status"]
        with_img, plain = (T.parse_all(page(i))[0] for i in ('<img class="x" src="/img/tcws_1.png">', ""))
        self.assertEqual((with_img["sha"], with_img["text"]), (plain["sha"], plain["text"]))   # 本文と sha には混ぜない
        self.assertTrue(with_img["signal_html"][0].startswith('<img class="x" src="/img/tcws_1.png">'))
        self.assertEqual((read(with_img)["status"], read(with_img)["basis"]), ("read", "image"))
        self.assertEqual(read(plain)["basis"], "wind_range")
        clash = T.parse_all(page('<img src="/img/tcws_3.png">'))[0]   # 風速と食い違えば読まない
        self.assertEqual(read(clash)["status"], "unreadable")
        self.assertNotIn("signal_html", T.parse_all(page("<b>1</b>"))[0])                       # 番号が文字なら要らない
        self.assertEqual(read(T.parse_all(page("<b>1</b>"))[0])["basis"], "printed")
        self.assertNotIn("signal_html", T.parse_all(fix("pagasa_tcb_queenie.html"))[0])         # シグナルなし


class Export(unittest.TestCase):
    def test_読めたかどうかの表は自分で作られる(self):
        """本番の D1 に表が無くても送れる。形は db/schema.sql と同じ。"""
        import sqlite3
        from db import export
        t = {name: {} for name in export.COLUMNS}
        export.cyclone_tables(ROSAL.parent.parent, t)
        self.assertEqual(set(t["cyclone_signal_status"]), set(t["cyclone_advisories"]))
        self.assertFalse({(k[0],) for k in t["cyclone_signals"]} - set(t["cyclone_signal_status"]))
        con = sqlite3.connect(":memory:")
        con.executescript((Path(export.__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        shape = lambda: con.execute("SELECT sql FROM sqlite_master WHERE name = 'cyclone_signal_status'").fetchone()[0].split()  # noqa: E731
        want = shape()
        self.addCleanup(con.close)
        con.execute("DROP TABLE cyclone_signal_status")
        manifest: dict = {}
        for table in (*export.SOURCE_TABLES["pagasa-tcb"][1:], "cyclone_signal_status"):
            u = export._rowhash_unit(table, t, manifest)
            con.executescript("\n".join(u.statements))
            u.apply(manifest)
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], len(t[table]))
            self.assertEqual(export._rowhash_unit(table, t, manifest).statements, [])   # 変わらなければ何も送らない
        self.assertEqual(shape(), want)


class Save(unittest.TestCase):
    def test_same_bulletin_is_not_added_twice(self):
        from datetime import datetime, timezone
        from unittest import mock
        from collector import run
        page = fix("pagasa_tcb_queenie.html")
        now = datetime(2026, 9, 27, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, "DATA", Path(d)):
            # 整える前に入った行(sha は古いまま、本文は tcb_clean 済み)があれば、sha が違っても足さない
            old = {"fetched_utc": "2026-09-27T09:39:04+00:00", "sha": "4b157e4d5f65bcab", "text": T.parse_all(page)[0]["text"]}
            (Path(d) / "tcb").mkdir()
            (Path(d) / "tcb" / "2026-09.jsonl").write_text(json.dumps(old) + "\n")
            self.assertEqual(run.save_tcb(page, now), (1, 0))
            self.assertEqual(run.save_tcb("<html>No Active Tropical Cyclone</html>", now), (0, 0))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, "DATA", Path(d)):
            self.assertEqual(run.save_tcb(page, now), (1, 1))
            self.assertEqual(run.save_tcb(page, now), (1, 0))


# 発令終了後(Queenie が PAR を出た後)のページの本文。2026-09-27T23:50Z と 09-30T20:20Z に誤って保存された実物(470 文字)
ARCHIVE_ONLY = ("\n\n".join(f"TCB#{i}_queenie.pdf" for i in range(1, 15)) + "\n\nNote: This archive of previously issued "
                "bulletins for a particular tropical cyclone will remain available on this website within one (1) calendar week "
                "only from the termination of bulletin issuances.")


class ArchiveOnlyPage(unittest.TestCase):
    """発令が終わると、ページは過去の PDF の一覧だけになる。公報として保存しない(発令なしと同じ扱い)。"""

    PAGE = ('<html><div class="article-content"><div role="tabpanel" class="tab-pane active" id="tcwb-1">'
            + "".join(f"\n<p>{ln}</p>\n" for ln in ARCHIVE_ONLY.split("\n\n")) + "</div></div><footer></footer></html>")

    def test_実物の本文(self):
        self.assertEqual(len(ARCHIVE_ONLY), 470)
        self.assertEqual(T.sha_of(ARCHIVE_ONLY), "b876945f938d5b5c")
        self.assertEqual([i["text"] for i in T.parse_all(self.PAGE)], [ARCHIVE_ONLY])   # 抜き出しまでは通ってしまう
        self.assertIsNotNone(tcb_parse.not_bulletin(tcb_parse.parse(ARCHIVE_ONLY)))

    def test_本物の公報は通す(self):
        for ln in DATA.read_text(encoding="utf-8").splitlines():
            self.assertIsNone(tcb_parse.not_bulletin(tcb_parse.parse(json.loads(ln)["text"])))

    def test_保存しない(self):
        from datetime import datetime, timezone
        from unittest import mock
        from collector import run
        now = datetime(2026, 9, 30, 20, 20, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, "DATA", Path(d)):
            rejected: list[str] = []
            self.assertEqual(run.save_tcb(self.PAGE, now, [], rejected), (0, 0))
            self.assertFalse((Path(d) / "tcb").exists())
            self.assertEqual(len(rejected), 1)

    def test_run_tcb_は発令なし扱いで緑(self):
        from datetime import datetime, timezone
        from unittest import mock
        from collector import run
        now = datetime(2026, 9, 30, 20, 20, tzinfo=timezone.utc)
        resp = mock.Mock(text=self.PAGE + "Tropical Cyclone", status=200, etag="", last_modified="")
        saved = {}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(run, "DATA", Path(d)), \
             mock.patch.object(run, "fetch", return_value=resp), \
             mock.patch.object(run, "load_state", side_effect=lambda k: dict(saved)), \
             mock.patch.object(run, "save_state", side_effect=lambda k, st: saved.update(st)):
            ok, note = run.run_tcb(now, True)
            self.assertFalse((Path(d) / "tcb").exists())
        self.assertTrue(ok)
        self.assertTrue(note.startswith("発令なし(公報でない本文 1 件を保存せず"), note)
        self.assertEqual(saved["last_note"], note)


class SignalWatch(unittest.TestCase):
    """シグナルの行が出たら目立つ 1 行を出し、初めての回だけ赤くする(collector/run.py の signal_watch)。"""

    def setUp(self):
        from datetime import datetime, timezone
        self.now = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
        base = fix("pagasa_tcb_queenie_2026-09-27T11.txt")
        self.quiet = {"sha": "q", "text": base}
        # 実物の本文のシグナル欄を、手で作った欄に差し替えた物(SYNTHETIC)
        head, _, _ = base.partition("Wind Signal")
        self.loud = {"sha": "s", "text": head + fix("pagasa_tcb_signals_SYNTHETIC.txt").split("\n", 1)[1]}

    def test_シグナルが無ければ何もしない(self):
        from collector import run
        state = {}
        self.assertEqual(run.signal_watch([self.quiet], state, self.now), (0, False))
        self.assertEqual(run.signal_watch([], state, self.now), (0, False))
        self.assertNotIn("signals_seen_first", state)

    def test_初めての回だけ赤_以後は緑(self):
        from collector import run
        state = {}
        n, first = run.signal_watch([self.loud], state, self.now)
        self.assertGreater(n, 5)
        self.assertTrue(first)
        self.assertEqual(state["signals_seen_first"], self.now.isoformat())
        n2, first2 = run.signal_watch([self.loud], state, self.now)
        self.assertEqual((n2, first2), (n, False))
        self.assertEqual(state["signals_seen_first"], self.now.isoformat())

    def test_読み切れない公報は台風ごとに初めての回だけ赤(self):
        from collector import run
        head, _, _ = self.quiet["text"].partition("Wind Signal")
        bad = {"sha": "u", "text": head + "Wind Signal\n\nTropical Cyclone Wind Signal no.\n\nAffected Areas\n\nBatanes"}
        state = {}
        self.assertEqual(run.signal_unread([self.quiet, self.loud], state, self.now), (0, False))
        self.assertEqual(run.signal_unread([bad], state, self.now), (1, True))
        self.assertEqual(run.signal_unread([bad], state, self.now), (1, False))
        self.assertEqual(state["signals_unread_first"], {"Queenie": self.now.isoformat()})
        nxt = {"sha": "v", "text": bad["text"].replace("Queenie", "Tomas")}            # 次の台風でまた読めない
        self.assertEqual(run.signal_unread([bad, nxt], state, self.now), (2, True))
        self.assertEqual(run.signal_unread([bad, nxt], state, self.now), (2, False))
        self.assertEqual(run.signal_watch([bad], state, self.now), (0, False))

    def test_run_tcb_の終了コード(self):
        from unittest import mock
        from collector import run
        page = "<html>Tropical Cyclone</html>"
        resp = mock.Mock(text=page, status=200, etag="", last_modified="")
        saved = {}
        with mock.patch.object(run, "fetch", return_value=resp), \
             mock.patch.object(run, "load_state", side_effect=lambda k: dict(saved)), \
             mock.patch.object(run, "save_state", side_effect=lambda k, st: saved.update(st)), \
             mock.patch.object(run, "save_tcb", side_effect=lambda p, now, stored, rejected=None: (stored.append(self.loud), (1, 1))[1]), \
             mock.patch("builtins.print") as out:
            ok, note = run.run_tcb(self.now, True)
            self.assertFalse(ok)                                   # 初めて → 赤
            self.assertIn("★ シグナル", out.call_args_list[0].args[0])
            ok2, _ = run.run_tcb(self.now, True)
            self.assertTrue(ok2)                                   # 2 回目 → 緑
        self.assertIn("signals_seen_first", saved)
        self.assertIn("シグナル", note)
