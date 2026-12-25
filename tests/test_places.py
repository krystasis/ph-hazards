"""2026-09-21 に実際に出た注意報の文で、名寄せを確かめる。  python3 -m unittest discover -s tests"""
import json
import unittest
from collections import Counter
from pathlib import Path

from places.advisory_places import city_codes, details, extract, levels_unread, rain_scale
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


def read_details(text):
    return details(extract(text), text)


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


class CityHeadings(unittest.TestCase):
    """州の位置に書かれた「〜City」は市。同じ名前の州の全域と読まない(key() は City を落とす)。"""

    def read(self, heads: str):
        text = f"Moderate to heavy rainshowers are expected over {heads} within 2 hours."
        areas = extract(text)
        self.assertEqual([u for a in areas for u in a.unmatched], [], heads)
        return city_codes(areas), details(areas, text)["whole"]

    def test_同じ名前の州がある市(self):
        for head, want in (("CotabatoCity", "City of Cotabato"), ("IsabelaCity", "City of Isabela"), ("CebuCity", "City of Cebu"), ("IloiloCity", "City of Iloilo"),
                           ("MasbateCity", "City of Masbate"), ("TarlacCity", "City of Tarlac"), ("QuezonCity", "Quezon City")):
            base = head[:-4]
            for form in (f"#{head}", f"{base} City", f"{base.upper()} CITY", f"City of {base}", f"#CityOf{base}", f"#Cityof{base}", f"portions of #{head}"):
                codes, whole = self.read(form)
                self.assertEqual(([load().cities[c].name for c in codes], whole), ([want], []), form)

    def test_City_の付かない名前は州(self):
        g = load()
        for head, code in (("Cotabato", "1204700000"), ("NorthCotabato", "1204700000"), ("Isabela", "0203100000"), ("Cebu", "0702200000"),
                           ("Iloilo", "0603000000"), ("Masbate", "0504100000"), ("Tarlac", "0306900000"), ("Quezon", "0405600000")):
            codes, whole = self.read(f"#{head}")
            self.assertEqual((set(codes), whole), ({c.code for c in g.cities_in_province(code)}, [code]), head)

    def test_1_つに決まらない名前は捨てない(self):
        self.assertIsNone(load().named_city("San Fernando City"))       # La Union と Pampanga
        self.assertEqual(extract("Rains are expected over #SanFernandoCity within 2 hours.")[0].unmatched, ["SanFernandoCity"])
        self.assertIsNone(load().named_city("City"))
        codes, whole = self.read("#CebuCity(Argao)")                    # 括弧の中の町も残す
        self.assertEqual(({load().cities[c].name for c in codes}, whole), ({"City of Cebu", "Argao"}, []))
        codes, whole = self.read("Greater Metro Manila Area(Quezon City and Rizal)")
        self.assertEqual((load().named_city("Quezon City").code in codes, whole), (True, ["0405800000"]))

    def test_実物の見出し(self):
        g = load()
        cotabato = {c.code for c in g.cities_in_province("1204700000")}
        city = g.named_city("CotabatoCity").code
        # minprsd 2026-09-21 23:00 No. 7 の切り抜き。North Cotabato は 8 町だけ
        codes, whole = self.read("#MaguindanaoDelNorte(DatuOdinSinsuat, SultanKudarat, Upi, Talitay, Kabuntalan, NorthernKabuntalan), #CotabatoCity, #MaguindanaoDelSur, "
                                 "#NorthCotabato(Tulunan, M'Lang, CityOfKidapawan, Makilala, Kabacan, Matalam, Pikit, Midsayap)")
        self.assertEqual((city in codes, len(cotabato & set(codes)), whole), (True, 8, ["1908800000"]))
        # 州と市の両方が単独で名指しされた形: 州の全域は残る
        codes, whole = self.read("#NorthCotabato, #CotabatoCity and #ZamboangaCity")
        self.assertEqual((set(codes), whole), (cotabato | {city, g.named_city("ZamboangaCity").code}, ["1204700000"]))


class UnreadableHeadings(unittest.TestCase):
    """実物にはまだ無い書き方。読めない名前は外れに残し、別の場所に付けたり全域に広げたりしない。"""

    def read(self, heads: str):
        areas = extract(f"Moderate to heavy rainshowers are expected over {heads} within 2 hours.")
        return sorted(load().cities[c].name for c in city_codes(areas)), [u for a in areas for u in a.unmatched]

    def test_省かれた州名は市や町にしない(self):
        for name in ("Davao", "Zamboanga", "Surigao", "Agusan", "Lanao", "Misamis", "Negros", "Mindoro", "Camarines", "Ilocos", "Maguindanao",
                     "Panay", "Dinagat", "Mindanao", "Visayas", "Luzon"):
            self.assertEqual(self.read(f"#{name}"), ([], [name]), name)
        for name in ("Samar", "Leyte", "Cotabato"):                      # 語幹だけの名前の州がある物は州
            self.assertEqual([(a.province.name, a.whole) for a in extract(f"Rains are expected over #{name} within 2 hours.")], [(name, True)])
        self.assertEqual(self.read("#DavaoCity, #ZamboangaCity and #Angeles"), (["City of Angeles", "City of Davao", "City of Zamboanga"], []))

    def test_市の無い_City_は州にしない(self):
        for name in ("SamarCity", "Samar City", "CityOfSamar", "City of Bohol", "LeyteCity"):
            self.assertEqual(self.read(f"#{name}"), ([], [name]), name)
        self.assertEqual(self.read("Greater Metro Manila Area(Rizal City)"), ([], ["Rizal City"]))

    def test_一部は全域にしない(self):
        for head in ("portions of #Cebu", "portion of Cebu", "rest of #Cebu", "northern #Cebu", "northern portion of #Cebu", "eastern #Samar",
                     "southern #Leyte", "portions of Metro Manila"):
            self.assertEqual(self.read(head), ([], [head]), head)
        self.assertEqual(self.read("the rest of #Cebu"), ([], ["the rest of #Cebu"]))
        self.assertEqual(self.read("portions of Greater Metro Manila Area(Metro Manila and Rizal)"), ([], ["Metro Manila", "Rizal"]))
        self.assertEqual(self.read("portions of #Cebu(Argao)"), (["Argao"], []))       # 町が書かれていれば、その町
        for text in ("Rains are expected over #Cebu within 2 hours.", "Rains are being experienced in #Cebu which may persist.",
                     "Rains are expected over the #Cebu within 2 hours."):
            self.assertEqual([(a.province.name, a.whole) for a in extract(text)], [("Cebu", True)], text)

    def test_括弧の中は隣の州の町にしない(self):
        self.assertEqual(self.read("#Sorsogon(SanJose, Bulan)"), (["Bulan"], ["SanJose"]))
        self.assertEqual(self.read("#DavaoDelNorte(DavaoCity)"), ([], ["DavaoCity"]))

    def test_独立市は属する州の括弧の中で読む(self):
        from places.advisory_places import _CITY_IN_PROVINCE
        g = load()
        outside = {c.code for c in g.cities.values() if "(" in g.provinces[c.province_code].name and c.region_code != "1300000000"}
        self.assertEqual(set(_CITY_IN_PROVINCE), outside - {g.named_city("ZamboangaCity").code})                # PSGC を差し替えて独立市が増えたら、ここで気づく
        for city, prov in _CITY_IN_PROVINCE.items():
            name = g.cities[city].name
            self.assertEqual(self.read(f"#{g.provinces[prov].name}({name})"), ([name], []), name)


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



class EarthquakeReferencePoints(unittest.TestCase):
    """基準点の町を、別の町に付けない(2026-12-25 に全件 140,580 行を点検。docs/sources/phivolcs-eq.md)。"""

    def city(self, ref):
        c = resolve(f"003 km N 07° W of {ref}").city
        return c and (c.name, c.code)

    def test_州と同じ名前の町に付けない(self):
        for ref in ("Talim Island (Rizal)", "Taal Volcano Island (San Nicolas / Talisay) (Batangas)",
                    "Nowhere (Cebu)", "Nowhere (Quezon)", "Nowhere (Leyte)", "Nowhere (Dinagat)", "Nowhere (Dinagat Islands)"):
            self.assertIsNone(self.city(ref), ref)

    def test_綴りの違いと旧名は書かれた州の町(self):
        for ref, code in {"Cordoba (Cebu)": "0702220000", "Polilio (Quezon)": "0405636000", "Loob (Batangas)": "0401015000",
                          "Mahalpag (Leyte)": "0803731000", "Montalban (Rizal)": "0405808000",
                          "Bacon (Sorsogon)": "0506216000", "Baculin (Davao Oriental)": "1102501000"}.items():
            self.assertEqual((self.city(ref) or ("", ""))[1], code, ref)

    def test_州の短い書き方(self):
        for ref, code in {"Loreto (Dinagat)": "1608505000", "San Jose (Dinagat)": "1608506000", "Cagdiano (Dinagat)": "1608502000",
                          "Dinagat (Dinagat)": "1608503000", "Dapa (Dinagat)": "1606707000"}.items():
            self.assertEqual((self.city(ref) or ("", ""))[1], code, ref)

    def test_隣の州に同じ名前の町が_2_つあれば当てない(self):
        self.assertIsNone(self.city("Looc (Oriental Mindoro)"))              # Romblon と Occidental Mindoro
        self.assertEqual(self.city("Looc (Occidental Mindoro)")[1][:5], "17051")
        self.assertEqual(self.city("Looc (Romblon)")[1], "1705907000")

    def test_正しい当て方は変わらない(self):
        for ref, code in {"Balut Island (Municipality Of Sarangani) (Davao Occidental)": "1108605000",
                          "Dalupiri Island (Calayan)": "0201509000", "Verde Island (Batangas City) (Batangas)": "0401005000",
                          "San Francisco (Aurora) (Quezon)": "0405642000", "Cebu City (Cebu)": "0730600000",
                          "Davao City (Davao Del Sur)": "1130700000", "City Of Davao": "1130700000",
                          "Quezon (Quezon)": "0405637000", "Rizal (Laguna)": "0403423000", "Leyte (Leyte)": "0803729000",
                          "Governor Generoso (Davao Occidental)": "1102506000", "Santa Catalina (Negros Occidental)": "1804618000",
                          "Cotabato City (Maguindanao)": "1908703000"}.items():
            self.assertEqual((self.city(ref) or ("", ""))[1], code, ref)

    def test_City_と書かれた市は_1_つに決まるときだけ当てる(self):
        for ref, code in {"Zamboanga City (Zamboanga Del Sur)": "0931700000", "City Of Zamboanga (Zamboanga Del Sur)": "0931700000",
                          "City Of Isabela (Basilan)": "0990101000", "Isabela City (Basilan)": "0990101000",
                          "City Of Santiago": "0203135000", "Santiago City (Isabela)": "0203135000",
                          "City Of Naga (Camarines Sur)": "0501724000", "Naga City (Cebu)": "0702234000",     # 州で決まる
                          "City Of San Fernando (La Union)": "0103314000"}.items():
            self.assertEqual((self.city(ref) or ("", ""))[1], code, ref)
        for ref in ("Naga City", "City Of Naga", "San Fernando City", "City Of San Fernando",    # 同じ名前の市が 2 つ
                    "Santiago", "Isabela", "Isabela (Basilan)"):                                   # 市と書かれていない
            self.assertIsNone(self.city(ref), ref)

    def test_City_の当て方は地震だけ(self):
        """gazetteer.city() は変えない(注意報・台風・週間予報の名寄せも使っている)。"""
        g = load()
        self.assertIsNone(g.city("Zamboanga City", g.province("Zamboanga del Sur")))
        self.assertIsNone(g.city("Santiago City"))

    def test_州の位置の市は州と読まない(self):
        p = resolve("003 km N 07° W of Nowhere (Cotabato City)")
        self.assertIsNone(p.province)
        self.assertEqual(p.city.code, "1908703000")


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
        return areas, city_codes(areas), details(areas, REAL[case]["text"])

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
        self.assertEqual(read_details(text)["likelihood"], "")

    def test_読めない_MORE_の文があれば_less_にしない(self):
        less = "Thunderstorm is LESS LIKELY to develop over #Bohol within 12 hours."
        self.assertEqual(read_details(less)["likelihood"], "less")
        for more in ("Thunderstorms are MORE LIKELY over the rest of Visayas.", "Severe thunderstorm is More\nLikely in #Cebu tonight."):
            text = f"{less}\n\n{more}"
            self.assertEqual({a.likelihood for a in extract(text)}, {"LESS"})   # MORE の文の場所は読めていない
            self.assertEqual(read_details(text)["likelihood"], "more")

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
        d = read_details("Heavy to intense rains are expected over #Bohol(Pilar) within 2 hours.\n"
                         "Light to moderate rains are being experienced in #Bohol(Pilar) which may persist within 1 hour.")
        self.assertEqual(set(d["rains"].values()), {1})

    def test_知らない言い回しに番号を付けない(self):
        self.assertEqual((rain_scale("Light to Moderate to at times Heavy"), rain_scale("{EXPECTED INTENSITY}"), rain_scale("moderate to torrential")), (2, 0, 0))
        text = "{EXPECTED INTENSITY} rains are expected over #Bohol(Pilar).\n\nThe above conditions are being experienced in #Bohol(Duero)."
        self.assertEqual((len(city_codes(extract(text))), read_details(text)["rains"]), (2, {}))


class WarningLevels(unittest.TestCase):
    """大雨警報の段階の行。実物の書き方は test_段階の行。ここは手で作った、まだ見ていない書き方。"""

    TITLE = "Heavy Rainfall Warning No. 3 #SLPRSD"

    def test_書き方の違い(self):
        daet = RealAdvisories().code("Camarines Norte", "Daet")
        for head, level in (("RED RAINFALL WARNING:", "red"), ("Orange Warning -", "orange"), ("Orange Warning –", "orange"), ("Yellow Heavy Rainfall Warning :", "yellow"),
                            ("Red Rainfall Warning Level:", "red"), ("ORANGE WARNING LEVEL:", "orange"), ("Red Warning:", "red")):
            text = f"{head} #CamarinesNorte(Daet) and #Albay"
            d = read_details(text)
            self.assertEqual((d["levels"].get(daet), set(d["levels"].values())), (level, {level}), head)
            self.assertFalse(levels_unread(self.TITLE, text, d))
            self.assertEqual(city_codes(extract(text))[daet], "expected")

    def test_読み切れなければ読めていないと言う(self):
        unread = lambda text, title=self.TITLE: levels_unread(title, text, read_details(text))  # noqa: E731
        over = "Red Warning is now raised over #CamarinesNorte."
        self.assertTrue(unread(over))
        self.assertTrue(unread("Moderate to heavy rains are expected over #Albay within 2 hours."))
        self.assertTrue(unread(f"Yellow Warning: #Albay\n{over}"))              # 赤の行だけ読めず、黄に見える
        self.assertTrue(unread("Yellow Warning: #Albay\nRed Warning: #Atlantis"))   # 赤の行の場所が当たらない
        self.assertFalse(unread("Orange Warning: #Albay\nYellow Warning: #Atlantis"))
        for title in ("Heavy Rainfall Warning No. 9 FINAL #SLPRSD", "Heavy Rainfall Warning No. 9-Final #NCR_PRSD", "Rainfall Advisory No. 3 #SLPRSD"):
            self.assertFalse(unread("Rains are expected over #Albay within 2 hours.", title))

    def test_読めていない警報は行を作らない(self):
        import tempfile
        from db import export
        from db.cache import Source
        rows = [{"id": i, "region": "slprsd", "kind": "rainfall", "title": self.TITLE, "issued_at": "2026-12-20T10:00:00+08:00", "text": text,
                 "first_seen_utc": "2026-12-20T03:00:00+00:00"} for i, text in (("bad", "Red Warning is now raised over #Albay."), ("ok", "Red Warning: #Albay"))]
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "2026-12.jsonl"
            f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            t = export.advisory_rows(Source(f))
        self.assertEqual((set(t["advisories"]), set(t["advisory_summary"]), set(t["advisory_details"])), ({("bad",), ("ok",)}, {("bad",), ("ok",)}, {("ok",)}))

    def test_手元の全件(self):
        """実物の大雨警報は、FINAL 以外の全件で段階が読め、読めていない扱いは 1 件も無い。月のファイルは増えるので、確かめた時点までを数える。"""
        levels, likelihood = Counter(), Counter()
        rows = {}   # 同じ発表が 2 行ある物は 1 件と数える(D1 と同じ)
        for f in sorted((Path(__file__).parent.parent / "data" / "advisories").glob("*.jsonl")):
            rows.update((a["id"], a) for a in map(json.loads, f.read_text(encoding="utf-8").splitlines()) if a["first_seen_utc"] < "2026-12-24T16:30")
        for a in rows.values():
            if not any(w in a["title"] + a["text"] for w in ("Heavy Rainfall Warning", "LIKELY")):
                continue   # 残りは段階も可能性も持たない雨・雷雨の発表(全件を読むと遅い)
            d = read_details(a["text"])
            self.assertFalse(levels_unread(a["title"], a["text"], d), a["id"])
            if "Heavy Rainfall Warning" in a["title"] and "final" not in a["title"].lower():
                levels[max(d["levels"].values(), key=("yellow", "orange", "red").index)] += 1
            if d["likelihood"]:
                likelihood[a["title"].split(" #")[0], d["likelihood"]] += 1
        self.assertEqual(levels, {"yellow": 31, "orange": 13, "red": 5})
        self.assertEqual(likelihood, {("Thunderstorm Watch", "more"): 494, ("Thunderstorm Information", "less"): 184})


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
        rows = {(c,): export.advisory_details(r["id"], read_details(r["text"]), f"2026-12-{i + 1:02d}") for i, (c, r) in enumerate(REAL.items())}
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
