"""PAGASA の注意報の本文から、対象の州・市町を PSGC のコードで取り出す。

書き方は 2 通りある(2026-09 の実物):
  NCR:      "... expected over Bataan (Limay, Mariveles, and Orion), Metro Manila (Quezon City), and Zambales (Iba) within ..."
  他の地域: "... expected over #Bohol(SierraBullones, Pilar) and #Cebu(CebuCity) within ..."
括弧が無い州(または地域)は全域を指す。例外は「Greater Metro Manila Area(Metro Manila, Bulacan, Rizal, Laguna and Cavite)」で、
括弧の中が州の列挙。書かれた州だけを全域として読む(括弧の無い GMMA は範囲を決めつけず、外れとして残す)。

大雨警報(Heavy Rainfall Warning)は、文のほかに段階の行を持つ:
  他の地域: "Orange Warning: #CamarinesNorte, #Albay and #CamarinesSur"
  NCR:      "YELLOW WARNING LEVEL: Quezon(Perez, Alabat), Rizal(Tanay) and Laguna(Famy)."
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .gazetteer import Gazetteer, Place, key, load

# (開始の言い回し, 状態)。終わりは within / which may / 文末。
_LEADS = [
    (r"(?:is|are)\s+expected\s+over", "expected"),
    (r"(?:is|are)\s+being\s+experienced\s+(?:in|over)", "occurring"),
    (r"(?:is|are)\s+affecting", "occurring"),
    (r"\brains?\s+affecting", "occurring"),                                # NCR の雨の発表。「Light to moderate rains affecting Quezon(…)」
    (r"\bexpect\s+[^.#(]{0,80}?\brains?\s+over", "expected"),              # NCR の大雨警報。「Meanwhile, expect light to moderate rains over …」
    (r"^\{EXPERIENCING INTENSITY\}", "occurring"),                          # 取得元のひな形の差し込み漏れ(2026-11-29 SLPRSD)。強さは空のまま
    (r"(?:MORE|LESS)\s+LIKELY\s+to\s+develop\s+over", "watch"),
    # 段階の行には「起きている / 見込み」が書かれていない。起きているとは言わず expected とする(同じ町が別の文で「起きている」なら occurring が勝つ)。
    # 実物は「Orange Warning:」「YELLOW WARNING LEVEL:」。「RED RAINFALL WARNING:」「Orange Warning - 」も読む。
    (r"^(?:yellow|orange|red)\s+(?:(?:heavy\s+)?rainfall\s+)?warning(?:\s+level)?\s*[:–—-]", "expected"),
]
_GMMA = {"greatermetromanilaarea", "greatermetromanila"}
# 見出し 1 つ = (一部を表す語)(名前)(括弧の中)。「portions of #Cebu」は Cebu の全域ではない。
_HEAD = re.compile(r"#?\s*(?:the\s+)?(?P<part>(?:portions?|rest)\s+of\s+)?#?\s*(?P<name>[^()]+?)\s*(?:\((?P<inside>.*)\))?", re.I)
_DIRECTION = re.compile(r"\b(?:del|norte|sur|oriental|occidental|northern|southern|eastern|western|north|south)\b", re.I)
# 島の名前。同じ名前の町(Capiz の Panay など)があっても、見出しでは町と読まない。
_ISLANDS = {"luzon", "visayas", "mindanao", "panay", "dinagat"}
# 独立市など、PSGC では州の外にある市 → 地理的に属する州(PSGC のコード)。注意報の括弧の中で、親の州の外に当たってよいのはこれだけ。
# Zamboanga City は入れない(どの州からも離れていて city() が元から当てない。実物でもいつも単独で書かれる)。
_CITY_IN_PROVINCE = {
    "0330100000": "0305400000",  # Angeles → Pampanga
    "0331400000": "0307100000",  # Olongapo → Zambales
    "0431200000": "0405600000",  # Lucena → Quezon
    "0631000000": "0603000000",  # Iloilo City → Iloilo
    "0730600000": "0702200000",  # Cebu City → Cebu
    "0731100000": "0702200000",  # Lapu-Lapu → Cebu
    "0731300000": "0702200000",  # Mandaue → Cebu
    "0831600000": "0803700000",  # Tacloban → Leyte
    "0990101000": "1900700000",  # Isabela City → Basilan
    "1030500000": "1004300000",  # Cagayan de Oro → Misamis Oriental
    "1030900000": "1003500000",  # Iligan → Lanao del Norte
    "1130700000": "1102400000",  # Davao City → Davao del Sur
    "1230800000": "1206300000",  # General Santos → South Cotabato
    "1430300000": "1401100000",  # Baguio → Benguet
    "1630400000": "1600200000",  # Butuan → Agusan del Norte
    "1731500000": "1705300000",  # Puerto Princesa → Palawan
    "1830200000": "1804500000",  # Bacolod → Negros Occidental
}
LEVELS = {"yellow": 1, "orange": 2, "red": 3}
_COLOR_WARNING = re.compile(r"\b(yellow|orange|red)\b(?=[^.:\n]{0,30}\bwarning\b)", re.I)   # 本文が言う警報の色
# 雨の強さの言い回し(本文の語)→ 弱い順の番号。2026-09〜12 の実物に出た物の全部。知らない言い回しは番号を付けない(0)。
_OCCASIONAL = r"(?:to occasionally|to at times|with occasional|with occasionally) heavy"
_RAIN_SCALE = [
    (r"light to moderate", 1), (rf"light to moderate {_OCCASIONAL}", 2), (rf"moderate {_OCCASIONAL}", 3),
    (r"moderate to heavy", 4), (r"heavy", 5), (r"heavy to intense", 6), (r"intense to torrential", 7),
]
_RAIN = re.compile(r"((?:\b(?:light|moderate|heavy|intense|torrential|occasional(?:ly)?|at times|with|to)\s+)+)(?:rainshowers|rains?)\b", re.I)
# 文末は「.」で判定しない(「Gen. Mariano Alvarez」がある)。段落ごとに見て、決まった言い回しか段落の終わりで切る。
_END = r"(?=\s+(?:within|which\s+may|and\s+may|for\s+the\s+next)\b|\.?\s*$)"
_ENTRY = re.compile(r"#?\s*([A-Za-z][A-Za-z .'\-]*?)\s*(?:\(([^)]*)\)|(?=,|$))")


@dataclass
class Area:
    status: str                      # expected / occurring / watch
    likelihood: str = ""             # watch のときの MORE / LESS
    province: Place | None = None
    region_code: str = ""
    whole: bool = False              # 州(地域)の全域
    level: str = ""                  # 大雨警報の段階の行なら yellow / orange / red
    rain: str = ""                   # その文が言う雨の強さ(本文の語のまま)。書かれていなければ空
    cities: list[Place] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)


def _split_top(s: str) -> list[str]:
    """括弧の外のカンマと and で区切る。"""
    out, depth, cur = [], 0, ""
    for tok in re.split(r"(\(|\)|,|\band\b)", s):
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        if depth == 0 and tok in (",", "and"):
            out.append(cur)
            cur = ""
        else:
            cur += tok
    out.append(cur)
    return [x.strip() for x in out if x.strip()]


def _towns(s: str) -> list[str]:
    return [x.strip() for x in re.split(r",|\band\b", s) if x.strip()]


def _ambiguous_heads(gaz: Gazetteer) -> set[str]:
    """見出しにあっても市や町 1 つと読まない名前の鍵。方角の語を除くと 2 つ以上の州に共通する語幹(Davao・Surigao など)と、島の名前。"""
    stems = Counter(key(_DIRECTION.sub(" ", p.name)) for p in gaz.provinces.values() if "(" not in p.name)
    return {s for s, n in stems.items() if n > 1} | _ISLANDS


def _town(gaz: Gazetteer, name: str, area: Area) -> Place | None:
    """括弧の中の名前 → 市町。city() は近くの州の同名の町も返すので、親の州の外は、その州に属する独立市だけ認める。"""
    c = gaz.city(name, area.province, area.region_code or None)
    if c and area.province and area.province.code not in (c.province_code, _CITY_IN_PROVINCE.get(c.code)):
        return None
    return c


def rain_scale(words: str) -> int:
    """雨の強さの言い回し → 1(light to moderate)〜 7(intense to torrential)。知らない言い回しと空は 0。"""
    s = re.sub(r"\s+", " ", words).strip().lower()
    return next((n for pat, n in _RAIN_SCALE if re.fullmatch(pat, s)), 0)


def _rains(flat: str, start: int, before: str) -> str:
    """start から始まる文の雨の強さ。「The above conditions」は直前の文を引き継ぐ。どちらも無ければ空(推測しない)。"""
    found = _RAIN.findall(flat[:start])
    if re.search(r"\babove\s+conditions?\b[^.]*$", flat[:start], re.I):
        return found[-1].strip() if found else before
    return found[-1].strip() if found else ""


def extract(text: str, gaz: Gazetteer | None = None) -> list[Area]:
    gaz = gaz or load()
    ambiguous = _ambiguous_heads(gaz)
    areas: list[Area] = []
    paragraphs = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    before = ""   # 直前の段落が言った雨の強さ
    for flat in paragraphs:
        hits = [(m, status) for lead, status in _LEADS for m in re.finditer(lead + r"\s*(?<=[\s:–—-])(.+?)" + _END, flat, flags=re.I)]
        said = before
        for m, status in sorted(hits, key=lambda h: h[0].start()):
            rain = _rains(flat, m.start(1), before)
            lm = re.match(r"(yellow|orange|red)\b", m.group(0), re.I)   # 色の語で始まるのは段階の行だけ(_LEADS)
            level = lm.group(1).lower() if lm else ""
            said = rain
            likelihood = "MORE" if "MORE" in m.group(0).upper().split("LIKELY")[0] else ("LESS" if status == "watch" else "")
            for entry in _split_top(m.group(1)):
                em = _HEAD.fullmatch(entry)
                if not em or "#" in em["name"]:   # 「northern #Samar」を Northern Samar 州と読まない
                    areas.append(Area(status=status, level=level, rain=rain, unmatched=[entry]))  # 読めなかった塊は黙って捨てず、外れとして残す
                    continue
                name, inside, partial = em["name"].strip(), em["inside"], bool(em["part"])
                base = dict(status=status, likelihood=likelihood if status == "watch" else "", level=level, rain=rain)
                if inside and key(name) in _GMMA:
                    for part in _towns(inside):
                        if city := gaz.named_city(part):
                            areas.append(Area(**base, cities=[city]))
                            continue
                        prov = None if partial or gaz.written_as_city(part) else gaz.province(part)
                        code = "" if prov or partial else gaz.region_code(part) or ""
                        areas.append(Area(**base, province=prov, region_code=code, whole=bool(prov or code), unmatched=[] if prov or code else [part]))
                    continue
                if city := gaz.named_city(name):
                    # 「#CotabatoCity」「#DavaoCity」のように、州の位置に市が直接書かれることがある。同じ名前の州より先に引く。
                    areas.append(Area(**base, cities=[city]))
                    if inside is None or not gaz.province(name):
                        continue
                    # 括弧の中に町があれば(実物は無い)、捨てずに下で同じ名前の州の町として読む
                elif gaz.written_as_city(name):
                    areas.append(Area(**base, unmatched=[name]))   # 市が 1 つに決まらない「〜City」。同じ名前の州に広げない
                    continue
                area = Area(**base)
                area.province = gaz.province(name)
                if not area.province:
                    area.region_code = gaz.region_code(name) or ""
                if not area.province and not area.region_code:
                    # 「City」の付かない独立市(「Angeles」など)
                    city = None if key(name) in ambiguous else gaz.city(name)
                    if city:
                        area.cities.append(city)
                    else:
                        area.unmatched.append(name)
                    areas.append(area)
                    continue
                if inside is None and partial:
                    area = Area(**base, unmatched=[entry])   # 州のどこかは書かれていない。全域に広げない
                elif inside is None:
                    area.whole = True
                else:
                    for town in _towns(inside):
                        cs = gaz.advisory_towns(town, area.province)
                        if not cs and (c := _town(gaz, town, area)):
                            cs = [c]
                        area.cities += cs
                        if not cs:
                            area.unmatched.append(town)
                areas.append(area)
        before = said
    return areas


def _targets(a: Area, gaz: Gazetteer) -> list[Place]:
    """その区域の市町。全域指定は市町に展開する。"""
    if not a.whole:
        return a.cities
    return gaz.cities_in_province(a.province.code) if a.province else gaz.cities_in_region(a.region_code)


def city_codes(areas: list[Area], gaz: Gazetteer | None = None) -> dict[str, str]:
    """市町コード → 状態。全域指定は市町に展開する。occurring が expected / watch より優先。"""
    gaz = gaz or load()
    rank = {"watch": 0, "expected": 1, "occurring": 2}
    out: dict[str, str] = {}
    for a in areas:
        for c in _targets(a, gaz):
            if rank[a.status] >= rank.get(out.get(c.code, "watch"), 0) or c.code not in out:
                out[c.code] = a.status
    return out


def details(areas: list[Area], text: str, gaz: Gazetteer | None = None) -> dict:
    """発表 1 つの読み取りのうち、市町の状態(city_codes)に入らない物。D1 の advisory_details の中身。text は areas を読んだ本文。

    - likelihood: more / less。less は「可能性は低い」とだけ言う発表(ほかの状態の文が 1 つでもあれば less にしない)。
      本文に MORE LIKELY があれば、その文の場所を読めていなくても more
    - levels: 市町コード → 大雨警報の段階(2 つの段に出た町は重い方)
    - rains: 市町コード → 雨の強さの番号。city_codes の状態を決めた文の強さ(複数あれば強い方)。
      「弱い雨が降っていて強い雨の見込み」を「強い雨が降っている」にしないため、状態の違う文の強さは混ぜない
    - rain_words: 番号 → 本文の語 / whole: 全域で名指しされた州・地域のコード
    """
    gaz = gaz or load()
    status = city_codes(areas, gaz)
    said = {a.likelihood for a in areas if a.likelihood}
    if re.search(r"\bmore\s+likely\b", text, re.I):
        said.add("MORE")
    levels: dict[str, str] = {}
    rains: dict[str, int] = {}
    words: dict[int, str] = {}
    for a in areas:
        n = rain_scale(a.rain)
        if n:
            words.setdefault(n, a.rain)
        for c in _targets(a, gaz):
            if a.level and LEVELS[a.level] > LEVELS.get(levels.get(c.code, ""), 0):
                levels[c.code] = a.level
            if n and a.status == status[c.code]:
                rains[c.code] = max(n, rains.get(c.code, 0))
    return {
        "likelihood": "more" if "MORE" in said else "less" if said and all(a.status == "watch" for a in areas) else "",
        "levels": dict(sorted(levels.items())), "rains": dict(sorted(rains.items())), "rain_words": dict(sorted(words.items())),
        "whole": sorted({a.province.code if a.province else a.region_code for a in areas if a.whole}),
    }


def levels_unread(title: str, text: str, d: dict) -> bool:
    """大雨警報なのに、段階を読み切れていないか(d は details() の結果)。True なら advisory_details の行を作らない(= まだ読んでいない)。

    題が Heavy Rainfall Warning で FINAL でない発表は、必ず段階の行を持つ(実物の全件)。次のどちらかなら読めていない:
    段階の付いた町が 1 つも無い / 本文が言う警報の色に、読めた一番重い段階より重い物がある(赤の行だけ読めず黄に見えるのを防ぐ)。
    """
    if not re.search(r"\bheavy\s+rainfall\s+warning\b", title, re.I) or re.search(r"\bfinal\b", title, re.I):
        return False
    top = max((LEVELS[v] for v in d["levels"].values()), default=0)
    return not top or any(LEVELS[c.lower()] > top for c in _COLOR_WARNING.findall(text))
