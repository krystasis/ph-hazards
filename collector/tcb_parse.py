"""台風公報(data/tcb の本文)を構造化する。docs/sources/pagasa-tcb.md

入力は `pagasa_tcb.clean_text` で整えた本文(念のためここでもかける。整え済みなら何も変わらない)。
**本文に無い値は作らない。** 見つからない物は None / 空。

par_status(PAR = フィリピン責任領域)の決め方。上から順に最初に当たった物:
1. 中心の位置の文に「(OUTSIDE PAR)」がある、または見出しに「EXITED / HAS LEFT」→ 領域の外。
   さらに見出しか進路の見通しに「enter」(expected / forecast / likely / about to enter)があれば `entering`、無ければ `outside`
2. 見出しに「ABOUT TO EXIT / EXITING / ABOUT TO LEAVE / LEAVING」→ `exiting`
3. 中心の位置の文がある(PAGASA は領域の外の位置に必ず「(OUTSIDE PAR)」を付ける)→ `inside`
4. それ以外 → `unknown`

シグナル(Tropical Cyclone Wind Signal)の読み方は `read_signals` の説明。2026-10 の Rosal(16 公報)の実物で確かめた。
実物の本文は「Tropical Cyclone Wind Signal no.」で切れていて**段階の番号が文字に無い**ので、風速の範囲から決める。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from places.gazetteer import Gazetteer, key as _key, load as load_gazetteer

from .pagasa_tcb import clean_text

CATEGORIES = ("Super Typhoon", "Severe Tropical Storm", "Tropical Storm", "Tropical Depression", "Typhoon")
_CAT = "|".join(CATEGORIES)
_TITLE = re.compile(rf'^({_CAT})\s*["“”]([^"“”]+)["“”]', re.M | re.I)
_CENTER_CAT = re.compile(rf"The center of (?:the eye of )?({_CAT})\s+([A-Z][A-Za-z-]+)", re.I)
_ISSUED = re.compile(r"Issued at\s+(\d{1,2}):(\d{2})\s*([ap])\.?m\.?,?\s+(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", re.I)
_NEXT = re.compile(r"next advisory to be issued at\s+(\d{1,2}):(\d{2})\s*([AP])\.?M\.?\s*,?\s*"
                   r"(today|tonight|tomorrow|(\d{1,2})\s+([A-Za-z]+)\s+(\d{4}))", re.I)
_LATLON = re.compile(r"\(\s*(\d+(?:\.\d*)?)\s*°\s*N\s*,\s*(\d+(?:\.\d*)?)\s*°\s*E\s*\)")
_WIND = re.compile(r"Maximum sustained winds of\s+(\d+)\s*km/h", re.I)
_GUST = re.compile(r"gustiness of up to\s+(\d+)\s*km/h", re.I)
_FCST = re.compile(r"^([A-Z][a-z]{2})\s+(\d{1,2}),\s+(\d{4})\s+(\d{1,2}):(\d{2})\s*([AP])M\s*[-–]\s*(.+)$", re.M)
_OUTSIDE = re.compile(r"\(\s*OUTSIDE\s+(?:THE\s+)?PAR\s*\)", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
     "december"], 1)}

# 見出しの区切り(本文での並び順)
_HEAD_LAND = "HAZARDS AFFECTING LAND AREAS"
_HEAD_COAST = "HAZARDS AFFECTING COASTAL WATERS"
_HEAD_TRACK = "TRACK AND INTENSITY OUTLOOK"
_PANELS = ("Location of Eye/center", "Movement", "Strength", "Forecast Position", "Wind Signal")
_CLOSING = "Considering these developments"


def _month(name: str) -> int | None:
    """「September」「Sep」→ 9。"""
    return {k[:3]: v for k, v in _MONTHS.items()}.get(name[:3].lower())


def _iso(y: int, mo: int, d: int, h: int, mi: int, ampm: str) -> str | None:
    h = h % 12 + (12 if ampm.lower() == "p" else 0)
    try:
        return datetime(y, mo, d, h, mi).isoformat() + "+08:00"
    except ValueError:
        return None


def _between(text: str, start: str, ends: tuple[str, ...]) -> str | None:
    """見出し start の次の行から、ends のどれかの見出しの前まで。見出しが無ければ None。"""
    m = re.search(rf"^{re.escape(start)}\s*$", text, re.M)
    if not m:
        return None
    rest = text[m.end():]
    cut = len(rest)
    for e in ends:
        n = re.search(rf"^{re.escape(e)}", rest, re.M)
        if n:
            cut = min(cut, n.start())
    return rest[:cut].strip()


def _first_line(block: str | None) -> str | None:
    if not block:
        return None
    for ln in block.split("\n"):
        if ln.strip():
            return ln.strip()
    return None


def _headline(text: str) -> str | None:
    """「(Valid for broadcast …)」の後の、全部大文字の最初の行。"""
    m = re.search(r"^\(Valid for broadcast.*$", text, re.M | re.I)
    rest = text[m.end():] if m else text
    for ln in rest.split("\n"):
        s = ln.strip()
        if not s or s in (_HEAD_LAND, _HEAD_COAST, _HEAD_TRACK):
            if s:
                break
            continue
        letters = re.sub(r"[^A-Za-z]", "", s)
        if len(letters) >= 10 and letters == letters.upper():
            return s
        break
    return None


def par_status(headline: str | None, center_text: str | None, outlook: str | None) -> str:
    """docstring の規則どおり。"""
    head = (headline or "").upper()
    if (center_text and _OUTSIDE.search(center_text)) or re.search(r"\b(HAS\s+)?(EXITED|LEFT)\b", head):
        words = f"{headline or ''}\n{outlook or ''}"
        if re.search(r"\b(expected|forecast|likely|about)\s+to\s+(re-?)?enter\b", words, re.I):
            return "entering"
        return "outside"
    if re.search(r"\b(ABOUT TO (EXIT|LEAVE)|EXITING|LEAVING)\b", head):
        return "exiting"
    if center_text:
        return "inside"
    return "unknown"


def not_bulletin(a: dict) -> str | None:
    """parse() の結果が公報として成立していなければ理由を返す(成立していれば None)。収集が保存の前に使う。

    公報の本文は必ず題(「Typhoon "Queenie"」)と発表時刻(「Issued at …」)で始まる(2026-09 の実物 14 件すべて)。
    発令が終わった後のページは過去の PDF の一覧(「TCB#1_queenie.pdf」…)だけになり、どちらも無い。
    """
    missing = [k for k in ("name", "issued_at") if not a.get(k)]
    return f"公報の題・発表時刻が無い({' / '.join(missing)})" if missing else None


def parse(text: str, gaz: Gazetteer | None = None, signal_html: list[str] | None = None) -> dict:
    """signal_html は収集のときに残した、番号の無い見出しのまわりのタグ(pagasa_tcb.signal_heads)。無ければ本文だけで読む。"""
    text = clean_text(text)
    out: dict = {k: None for k in ("name", "category", "issued_at", "next_advisory_at", "headline", "par_status",
                                   "center_text", "center_lat", "center_lon", "movement", "max_wind_kmh", "gust_kmh",
                                   "land_hazards_text", "coastal_text", "outlook_text")}
    m = _TITLE.search(text)
    if m:
        out["category"] = next(c for c in CATEGORIES if c.lower() == m.group(1).lower())
        out["name"] = m.group(2).strip()
    m = _ISSUED.search(text)
    issued = None
    if m and (mo := _month(m.group(5))):
        out["issued_at"] = _iso(int(m.group(6)), mo, int(m.group(4)), int(m.group(1)), int(m.group(2)), m.group(3))
        issued = datetime.fromisoformat(out["issued_at"][:19]) if out["issued_at"] else None
    m = _NEXT.search(text)
    if m:
        h, mi, ap, when = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4).lower()
        if m.group(5):
            mo = _month(m.group(6))
            out["next_advisory_at"] = _iso(int(m.group(7)), mo, int(m.group(5)), h, mi, ap) if mo else None
        elif issued:
            day = issued + timedelta(days=1 if when == "tomorrow" else 0)
            out["next_advisory_at"] = _iso(day.year, day.month, day.day, h, mi, ap)
    out["headline"] = _headline(text)

    ends = (_HEAD_LAND, _HEAD_COAST, _HEAD_TRACK) + _PANELS + (_CLOSING,)
    out["land_hazards_text"] = _between(text, _HEAD_LAND, ends)
    out["coastal_text"] = _between(text, _HEAD_COAST, ends)
    out["outlook_text"] = _between(text, _HEAD_TRACK, ends)
    out["center_text"] = _first_line(_between(text, "Location of Eye/center", ends))
    if out["center_text"]:
        if (ll := _LATLON.search(out["center_text"])):
            out["center_lat"], out["center_lon"] = float(ll.group(1)), float(ll.group(2))
        if not out["category"] and (cm := _CENTER_CAT.search(out["center_text"])):
            out["category"] = next(c for c in CATEGORIES if c.lower() == cm.group(1).lower())
    out["movement"] = _first_line(_between(text, "Movement", ends))
    strength = _between(text, "Strength", ends) or ""
    if (w := _WIND.search(strength)):
        out["max_wind_kmh"] = int(w.group(1))
    if (g := _GUST.search(strength)):
        out["gust_kmh"] = int(g.group(1))

    fc = []
    for f in _FCST.finditer(_between(text, "Forecast Position", ends) or ""):
        mo = _month(f.group(1))
        at = _iso(int(f.group(3)), mo, int(f.group(2)), int(f.group(4)), int(f.group(5)), f.group(6)) if mo else None
        fc.append({"at": at, "text": f.group(7).strip(), "outside_par": bool(_OUTSIDE.search(f.group(7)))})
    out["forecast_positions"] = fc
    out["par_status"] = par_status(out["headline"], out["center_text"], out["outlook_text"])
    signal_text = _between(text, "Wind Signal", (_CLOSING,))
    out["signal_text"] = signal_text
    out["signals"], out["signal_status"] = read_signals(signal_text or "", gaz, signal_html)
    return out


# ---------------------------------------------------------------- シグナル

# 段の見出し。行の頭にある物だけ(説明文の中の「signal no. 2」を見出しにしない)。番号は無いことがある(実物はすべて無い)。
_SIGNAL = re.compile(r"^[ \t]*(?:Tropical\s+Cyclone\s+)?(?:TCWS|Wind\s+Signal|Signal)[ \t]*(?:No\b\.?|Number\b|#)"
                     r"(?:\s*([1-5])\b(?!\s*[-–]))?", re.I | re.M)
# 「シグナルなし」と言い切る文。**欄の全体がこの 1 文のときだけ**当てる(fullmatch)。実物は 1 行目の語だけ。後ろに付いてよいのは下の言い回しだけで、
# 「in effect over Visayas」(一部の島だけ)や「However, …」が続けば当たらない。
_NO_SIGNAL = re.compile(r"No Tropical Cyclone Wind Signals?(?: (?:is |are )?(?:in effect|hoisted))?(?: at this time)?\s?\.?", re.I)
# PAGASA の段階の定義(km/h)。上限の None は「185 以上」。ここに無い範囲からは段階を決めない。
WIND_RANGES = {(39, 61): 1, (62, 88): 2, (89, 117): 3, (118, 184): 4, (185, None): 5}
_KMH = r"\s*(?:km/h|kph)"
_RANGE = re.compile(rf"(\d+)(?:{_KMH})?\s*(?:-|–|(?:and\s+)?up\s+to|to)\s*(\d+){_KMH}", re.I)
_OPEN = re.compile(rf"(?:(?:greater|more|higher)\s+than|at\s+least|exceeding)\s+(\d+){_KMH}"
                   rf"|(\d+){_KMH}\s+(?:or|and)\s+(?:higher|greater|above|more|stronger)", re.I)
_IMG_ATTR = re.compile(r"""\b(?:src|alt|title)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_IMG_NUMBER = re.compile(r"(?:signal|tcws)[\s_-]*(?:no\.?)?[\s_-]*([1-5])(?![A-Za-z0-9]|\.\d)", re.I)   # 「tcws-2x」「tcws-1.5x」の解像度は番号でない
_ISLAND_HEAD = re.compile(r"(?:^|\n|(?<=\s))(Luzon|Visayas|Mindanao)\s*(?::|\n|$)", re.I)
# 地域の塊の後に並ぶ説明の欄(Wind threat など)。ここから先は場所ではない。
_DESCRIPTOR = re.compile(r"\b(Meteorological Condition|Impact of the Wind|Precautionary Measures|What To Do|"
                         r"Wind threat|Warning lead time|Range of wind speeds|Potential impacts?|Beaufort)\b", re.I)
_PORTION = re.compile(
    r"^(?:the\s+)?(?P<dir>(?:extreme\s+|central\s+|mainland\s+)?"
    r"(?:(?:north|south|east|west|central|north-?eastern|north-?western|south-?eastern|south-?western|"
    r"northern|southern|eastern|western|northeastern|northwestern|southeastern|southwestern)"
    r"(?:\s+and\s+(?:extreme\s+)?(?:northern|southern|eastern|western|central|northeastern|northwestern|"
    r"southeastern|southwestern))?)\s+portions?)\s+of\s+(?P<prov>.+)$", re.I)
_REST = re.compile(r"^(?:the\s+)?rest\s+of\s+(?P<prov>.+)$", re.I)
# 「northern Cagayan」=「the northern portion of Cagayan」。「〜ern」と central だけ(「South Cotabato」のような州の名前と混ぜない)。
_DIR = r"(?:(?:north|south)?(?:-?eastern|-?western)|northern|southern|central)"
_BARE_PORTION = re.compile(rf"^(?:the\s+)?(?:extreme\s+)?{_DIR}(?:\s+and\s+(?:extreme\s+)?{_DIR})?\s+(?P<prov>.+)$", re.I)
# 「Ticao and Burias Islands」。and の前の名前にも Islands が掛かる。
_JOINED_ISLANDS = re.compile(r"\b([A-Z][\w-]*(?: [A-Z][\w-]*)?) and ([A-Z][\w-]*(?: [A-Z][\w-]*)?) Islands\b")
# PAGASA が州の代わりに書く島々 → その島々が属する州(地理の事実。PSGC に州として無いので手で持つ)。
# **「Island(s)」の付いた名前だけを置く。** 付かない「Cuyo」「Polillo」「Lubang」などは PSGC に同じ名前の町があり、町として読む。
ISLAND_GROUPS = {
    "babuyanislands": "Cagayan", "polilloislands": "Quezon", "calamianislands": "Palawan", "cuyoislands": "Palawan",
    "kalayaanislands": "Palawan", "camotesislands": "Cebu", "bantayanislands": "Cebu", "buriasisland": "Masbate",
    "buriasislands": "Masbate", "ticaoisland": "Masbate", "ticaoislands": "Masbate", "siargaoisland": "Surigao del Norte",
    "siargaoislands": "Surigao del Norte", "bucasgrandeisland": "Surigao del Norte", "bucasgrandeislands": "Surigao del Norte",
    "caluyaislands": "Antique", "lubangisland": "Occidental Mindoro", "lubangislands": "Occidental Mindoro",
}
# 島々がまるごと 1 つの町に入る物 → その町。その町の行として引けるように city_code を付ける。複数の町にまたがる島々はここに置かない。
ISLAND_TOWNS = {
    "babuyanislands": "Calayan",   # Fuga(Aparri)だけは別の町。括弧の中に名前が出れば aliases.json で当たる
    "kalayaanislands": "Kalayaan", "caluyaislands": "Caluya", "bucasgrandeisland": "Socorro", "bucasgrandeislands": "Socorro",
}
# 全国で 1 つの町の名前だが、別の場所にある大きな島の名前でもある物。単独では町に当てない(_wider)。
WIDER_ISLANDS = {
    "panay": "Capiz の町 / Panay 島(4 州)", "samal": "Bataan の町 / Samal 島(Davao)",
    "panaon": "Misamis Occidental の町 / Panaon 島(Southern Leyte)", "batan": "Aklan の町 / Batan 島(Batanes と Albay)",
}


def _split_top(s: str) -> list[str]:
    """括弧の外のコンマ・セミコロン・「and」・「including」で区切る。「northern and central portions」の and は区切らない。"""
    parts, depth, buf, i = [], 0, "", 0
    while i < len(s):
        ch = s[i]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if depth == 0:
            if ch in ",;":
                parts.append(buf)
                buf, i = "", i + 1
                continue
            m = re.match(r"\s+(?:and|including)\s+(?=the\s|[A-Z])", s[i:])
            if m:
                parts.append(buf)
                buf, i = "", i + m.end()
                continue
        buf += ch
        i += 1
    parts.append(buf)
    return [p.strip(" .\n\t") for p in parts if p.strip(" .\n\t")]


def _towns(inner: str) -> list[str]:
    out = []
    for p in re.split(r",|;|\s+and\s+", inner):
        p = re.sub(r"^and\s+", "", p.strip(" .\n\t"), flags=re.I)
        if p:
            out.append(p)
    return out


def _province(name: str, g: Gazetteer):
    """州名(「mainland Cagayan」「Metro Manila」「Quezon Province」「Mt. Province」も)→ (Place か None, province_code)。"""
    n = re.sub(r"^mainland\s+", "", name.strip(), flags=re.I)
    n = re.sub(r"^mt\.?\s+province$", "Mountain Province", n, flags=re.I)
    if not g.province(n):   # 「Mountain Province」はそのままで州の名前
        n = re.sub(r"\s+province$", "", n, flags=re.I)
    if g.region_code(n) == "1300000000":
        return None, "1300000000"   # Metro Manila は地域コード(province_outlook と同じ扱い)
    p = None if g.written_as_city(n) else g.province(n)   # 「Quezon City」を Quezon 州と読まない(key() は City を落とす)
    return (p, p.code) if p else (None, None)


def _bare_portion(head: str, g: Gazetteer):
    """「northern Cagayan」→ (Place か None, province_code)。その書き方でないか、決められなければ (None, None)。

    「Southern Samar」のように、向きの付いた州が別にある州(Samar・Leyte・Cotabato)は、島や別の州のことかもしれないので読まない。
    """
    m = _BARE_PORTION.match(head)
    place, pcode = _province(m["prov"], g) if m else (None, None)
    if place and any(k != _key(place.name) and k.endswith(_key(place.name)) for k in (_key(p.name) for p in g.provinces.values())):
        return None, None
    return place, pcode


def _wider(name: str, g: Gazetteer) -> bool:
    """町と同じ名前の、町より広い場所があるか。地域(Caraga)、州の名前の頭(Dinagat Islands・Davao del Sur)、島(WIDER_ISLANDS)。

    州とまったく同じ名前(Quezon・Leyte)はここに来る前に州として読んでいる。
    """
    k = _key(name)
    return bool(g.region_code(name)) or k in WIDER_ISLANDS or any(
        k == _key(" ".join(p.name.split()[:n])) for p in g.provinces.values() if "(" not in p.name for n in range(1, len(p.name.split())))


def _split_islands(block: str, g: Gazetteer) -> str:
    """「Ticao and Burias Islands」→「Ticao Islands and Burias Islands」。両方とも島々として知っている名前のときだけ。"""
    known = lambda n: f"{_key(n)}islands" in ISLAND_GROUPS or bool(g.province(f"{n} Islands"))  # noqa: E731
    return _JOINED_ISLANDS.sub(lambda m: f"{m[1]} Islands and {m[2]} Islands" if known(m[1]) and known(m[2]) else m[0], block)


def _town(name: str, place, pcode: str | None, g: Gazetteer):
    """括弧の中の名前 → 市町。place は親の州、州でなければ(Metro Manila)pcode が地域コード。

    同じ名前の町が全国に複数あると名前だけでは決まらない(「Quezon City」「San Juan City」)ので、親の範囲の中から先に探す。
    そこに無ければ「〜City」と書かれた市(Basilan の「Isabela City」は PSGC では州の外)、最後に全国で一意な名前。
    """
    if place:
        return g.city(name, province=place) or g.named_city(name)
    return (g.city(name, region_code=pcode) if pcode else None) or g.named_city(name) or g.city(name)


def wind_level(block: str) -> tuple[int | None, str]:
    """段の説明にある風速の範囲 → (段階, 「39-61」のような範囲)。定義の表と端の値が両方とも一致するときだけ段階を返す。

    実物の書き方は「Winds of 39-61 km/h」「Winds of greater than 62 km/h and up to 88 km/h」。
    範囲が無い・2 種類以上ある・表に無いときは段階を None にする(近い段階に寄せない)。
    """
    found = {(int(m.group(1)), int(m.group(2))) for m in _RANGE.finditer(block)}
    found |= {(int(m.group(1) or m.group(2)), None) for m in _OPEN.finditer(_RANGE.sub(" ", block))}
    text = ", ".join(f"{a}-{b}" if b else f"{a}+" for a, b in sorted(found, key=lambda r: (r[0], r[1] or 0)))
    return (WIND_RANGES.get(next(iter(found))) if len(found) == 1 else None), text


def image_level(fragment: str) -> int | None:
    """見出しのまわりのタグ → 画像の名前・説明(src / alt / title)に書かれた段階。1 つに決まらなければ None。

    番号が画像で出ているという推測に備えた物で、**実物の HTML では未確認**(pagasa_tcb.signal_heads)。
    """
    got = {int(n) for tag in re.findall(r"<img\b[^>]*>", fragment, re.I) for a in _IMG_ATTR.findall(tag)
           for n in _IMG_NUMBER.findall(a[0] or a[1])}
    return got.pop() if len(got) == 1 else None


def _level(printed: str | None, block: str, fragment: str) -> tuple[int | None, str | None, str]:
    """1 段の (段階, 決め方, 風速の範囲)。決め方は printed(本文の番号)/ image(画像の名前)/ wind_range(風速の範囲)。"""
    by_wind, wind = wind_level(block)
    named, basis = (int(printed), "printed") if printed else (image_level(fragment), "image")
    if not named:
        return by_wind, "wind_range" if by_wind else None, wind
    if by_wind and by_wind != named:   # 番号と風速が食い違うなら、どちらも信用しない
        return None, None, wind
    return named, basis, wind


def parse_signals(section: str, gaz: Gazetteer | None = None) -> list[dict]:
    return read_signals(section, gaz)[0]


def read_signals(section: str, gaz: Gazetteer | None = None, signal_html: list[str] | None = None) -> tuple[list[dict], dict]:
    """「Wind Signal」の欄 → ([{signal, area, area_kind, province_code, city_code}], 読めたかどうか)。

    2 つ目は {status, basis, blocks, blocks_read, unplaced, detail}。**行が 0 のときに「シグナルなし」と「読めない」を分ける**ための物:
    - status: none = 欄の全体が「No Tropical Cyclone Wind Signal」の 1 文だけ / read = 全部の段の段階と地域が読め、全部の地域が場所に当たった /
      partial = 一部だけ / unreadable = 段はあるのに 1 つも読めない、または欄が無い・知らない書き方
    - basis: 段階の決め方(printed / image / wind_range。混ざれば mixed)。detail は段ごとの {signal, basis, wind, areas}
    - unplaced: 市町にも州にも当たらなかった地域の数

    書式(2026-10 の Rosal の実物。「TCWS No. N」と番号が文字で出る書き方は手で作った例だけ):
    - 行頭の「Tropical Cyclone Wind Signal no.」の後に「Affected Areas」、その段階の地域が並ぶ。
      「Luzon」「Visayas」「Mindanao」の島の見出しと、地域が無い印の「-」は読み飛ばす。「Meteorological Condition」などの説明の欄からは場所として読まない。
    - 段階は本文の番号 → 見出しの画像 → 風速の範囲の順で決める(`_level`)。番号が風速の範囲と食い違う段と、決まらない段の地域は行にしない。
    - 地域はコンマと「and」「including」で区切る。1 つずつ:
      - 州名 → area_kind=province(Metro Manila は地域コード 1300000000 を province_code に入れる)
      - 「the northern portion of X (Town1, Town2)」→ area_kind=portion の行(province_code=X)と、
        括弧の中の町ごとに area_kind=city の行(X を手がかりに市町コードを当てる)
      - 「the rest of X」→ area_kind=portion の行(province_code=X)。**X のうち、より高い段階に名前が出ていない町すべて**の意味
      - 「Babuyan Islands」などの島々 → area_kind=portion、province_code は属する州(ISLAND_GROUPS)。
        1 つの町に収まる島々(ISLAND_TOWNS)は city_code も付ける。
        「the rest of <島々>」は**州の残り全部ではない**ので province_code を空にする(上の「the rest of X」と取り違えないように)
      - 「northern Cagayan」→「the northern portion of Cagayan」と同じ(_bare_portion)
      - 町と、町より広い場所(地域・州・島)の両方の名前(「Caraga」「Dinagat」)→ 町に当てず、area_kind=portion でコードは空(_wider)。
        すぐ後ろに「, 州名」か「(州名)」でその町の州が書いてあれば町
      - 州でない名前 → 「〜City」と書かれた市が 1 つか、市町として全国で一意なら area_kind=city(「Cebu City」は Cebu 州ではない)。当たらなければ area_kind=portion でコードは空
    - 同じ段階に同じ名前が 2 回出たら、2 回目以降は「, 州名」を付けて主キー (sha, signal, area) を分ける。町と同じ名前の州(か場所不明の名前)が
      後から出たときは、先に入った町の行に「, 州名」を付ける(州の行を落とすと、州の全体の発令が消える)。
    """
    marks = list(_SIGNAL.finditer(section))
    if not marks:
        status = "none" if _NO_SIGNAL.fullmatch(" ".join(section.split())) else "unreadable"
        return [], {"status": status, "basis": None, "blocks": 0, "blocks_read": 0, "unplaced": 0, "detail": []}
    g = gaz or load_gazetteer()
    # 残したタグは番号の無い見出しの分だけ。数が合わなければ、どれがどの段か言えないので使わない。
    bare = [m for m in marks if not m.group(1)]
    fragments = dict(zip((m.start() for m in bare), signal_html)) if signal_html and len(signal_html) == len(bare) else {}
    out: list[dict] = []
    seen: dict[tuple, dict] = {}
    detail: list[dict] = []

    def add(sig: int, area: str, kind: str, prov: str | None, city: str | None, prov_name: str = "") -> None:
        row = {"signal": sig, "area": area, "area_kind": kind, "province_code": prov, "city_code": city}
        old = seen.get((sig, area))
        if old and prov_name:
            row["area"] = f"{area}, {prov_name}"
        elif old and {**old, "area": area} != row:
            # 同じ名前の別の場所(Nueva Vizcaya の Quezon 町と Quezon 州)。黙って落とさず、町の行の方に「, 州名」を付けて両方残す。
            town = old if old["city_code"] else row
            place = g.provinces.get(town["province_code"] or "")
            if place:
                town["area"] = f"{area}, {place.name}"
            if town is old:
                del seen[(sig, area)]
                if seen.setdefault((sig, old["area"]), old) is not old:   # その町は別の書き方でもう入っている
                    out.remove(old)
        if (sig, row["area"]) in seen:
            return
        seen[(sig, row["area"])] = row
        out.append(row)

    for i, m in enumerate(marks):
        block = section[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(section)]
        sig, basis, wind = _level(m.group(1), block, fragments.get(m.start(), ""))
        before = len(out)
        if sig:
            _read_areas(block, sig, g, add)
        detail.append({"signal": sig, "basis": basis, "wind": wind, "areas": len(out) - before})
    read = sum(1 for d in detail if d["areas"])
    unplaced = sum(1 for r in out if not r["city_code"] and (r["area_kind"] == "city" or not r["province_code"]))
    bases = {d["basis"] for d in detail if d["basis"]}
    status = "unreadable" if not read else "read" if read == len(detail) and not unplaced else "partial"
    return out, {"status": status, "basis": bases.pop() if len(bases) == 1 else "mixed" if bases else None,
                 "blocks": len(detail), "blocks_read": read, "unplaced": unplaced, "detail": detail}


def _read_areas(block: str, sig: int, g: Gazetteer, add) -> None:
    """1 段の地域を読んで add(段階, 名前, 種類, 州, 市町) に渡す。書式は read_signals の説明。"""
    if (d := _DESCRIPTOR.search(block)):
        block = block[: d.start()]
    block = re.sub(r"^\s*Affected Areas\b", "", block, flags=re.I)
    block = _ISLAND_HEAD.sub(", ", block)
    block = re.sub(r"\s+", " ", block).strip(" :,-–")
    block = _split_islands(block, g)
    items = _split_top(block)
    for i, item in enumerate(items):
        item = re.sub(r"^and\s+", "", item, flags=re.I).strip()
        if not item.strip("-– "):   # 「Visayas -」= その島には地域が無い
            continue
        paren = re.search(r"\((.*)\)\s*$", item)
        head = item[: paren.start()].strip() if paren else item
        pm, rm = _PORTION.match(head), _REST.match(head)
        if pm or rm:
            pname = (pm or rm).group("prov").strip()
            place, pcode = _province(pname, g)
            town = None
            if not pcode and (isl := ISLAND_GROUPS.get(_key(pname))):
                place, pcode = _province(isl, g)
                town = _island_town(pname, place, g)
                add(sig, head, "portion", None if rm else pcode, town)
            else:
                add(sig, head, "portion", pcode, None)
            if paren:
                for t in _towns(paren.group(1)):
                    c = _town(t, place, pcode, g)
                    add(sig, t, "city", c.province_code if c else pcode, c.code if c else None,
                        place.name if place else pname)
            continue
        place, pcode = _province(head, g)
        if pcode:
            add(sig, head, "province", pcode, None)
            if paren:   # 「Cagayan (Santa Ana, Gonzaga)」のような書き方も町として拾う
                for t in _towns(paren.group(1)):
                    c = _town(t, place, pcode, g)
                    add(sig, t, "city", c.province_code if c else pcode, c.code if c else None, head)
            continue
        if (isl := ISLAND_GROUPS.get(_key(head))):
            place, pcode = _province(isl, g)
            add(sig, head, "portion", pcode, _island_town(head, place, g))
            continue
        place, pcode = _bare_portion(head, g)
        if pcode:
            add(sig, head, "portion", pcode, None)
            for t in _towns(paren.group(1)) if paren else []:
                c = _town(t, place, pcode, g)
                add(sig, t, "city", c.province_code if c else pcode, c.code if c else None, place.name if place else head)
            continue
        c = g.named_city(head)
        if not c and (c := g.city(head)) and _wider(head, g):
            after = paren.group(1) if paren else items[i + 1] if i + 1 < len(items) else ""
            if not paren and not re.search(rf"{re.escape(item)}\s*,\s*{re.escape(after)}", block):   # and で並ぶ物は別の地域
                after = ""
            if not after or _province(after, g)[1] != c.province_code:
                c = None
        if c:
            add(sig, head, "city", c.province_code, c.code)
        else:
            add(sig, item, "portion", None, None)


def _island_town(name: str, province, g: Gazetteer) -> str | None:
    town = ISLAND_TOWNS.get(_key(name))
    c = g.city(town, province=province) if town else None
    return c.code if c else None
