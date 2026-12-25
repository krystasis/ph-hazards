"""PHIVOLCS の地震の location("005 km S 24° E of Kalamansig (Sultan Kudarat)")を市町に紐づける。

基準点の町であって震央の町ではない(沖合の地震は最寄りの町からの距離で書かれる)。ページでは
「○○町の近く」として出す。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .gazetteer import Gazetteer, Place, key, load

# 距離は「1 49 km」のように途中に空白が入ることがある(取得元の打ち間違い)。
_LOC = re.compile(r"^\s*(\d[\d ]*?)\s*k?m\s+(.*?)\s+of\s+(.+?)\s*$", re.I)
_PAREN = re.compile(r"\(([^()]*)\)")
# 州の位置に出る短い書き方で、同じ名前の町がある物(鍵 → 州名)。「Loreto (Dinagat)」を Dinagat 町に付けないために、
# 町を探す範囲にだけ使う。EqPlace.province(D1 の province_code)は、短い書き方では従来どおり空のまま。
_SHORT_PROVINCE = {"dinagat": "Dinagat Islands"}


@dataclass
class EqPlace:
    distance_km: int | None
    bearing: str
    city: Place | None
    province: Place | None
    raw_town: str


def _town(gaz: Gazetteer, name: str, province: Place | None) -> Place | None:
    """名前 → 市町。書かれた州の中に無ければ近くの州の同じ名前の町を返すことがある(取得元が州を書き間違えた
    「Governor Generoso (Davao Occidental)」や独立市)。その地域に同じ名前の町が 2 つ以上あれば、どちらか決められないので当てない
    (「Looc (Oriental Mindoro)」は Romblon と Occidental Mindoro の両方にある)。

    それで当たらず「〜 City」「City Of 〜」と書かれていれば、その名前の市が全国に 1 つだけのときに限ってその市
    (「Zamboanga City (Zamboanga Del Sur)」は州から遠く、「City Of Isabela (Basilan)」は PSGC では別の地域)。gazetteer.city() の
    中ではしない(注意報・台風・週間予報の名寄せまで変わる)。
    """
    c = gaz.city(name, province)
    if c and province and c.province_code != province.code:
        same = [x for x in gaz.cities_by_key.get(key(name), []) if x.region_code == c.region_code]
        if len(same) > 1:
            c = None
    return c or gaz.named_city(name)


def resolve(location: str, gaz: Gazetteer | None = None) -> EqPlace:
    """最後の括弧が州、手前の括弧は「Balut Island (Municipality Of Sarangani) (Davao Occidental)」のような町の補足。

    **州の位置の名前は町として引かない。** 引くと、基準点の名前が読めないときに州と同じ名前の町に付く
    (「Cordoba (Cebu)」→ Cebu City、「Talim Island (Rizal)」→ Laguna の Rizal)。読めなければ city は None。
    最後の括弧が州と読めないとき(「Dalupiri Island (Calayan)」)だけ、それも町の補足として引く。
    """
    gaz = gaz or load()
    m = _LOC.match(location)
    rest = m.group(3) if m else location
    groups = _PAREN.findall(rest)
    town = _PAREN.sub("", rest).strip(" ,")
    last = groups[-1] if groups else ""
    # 「(Cotabato City)」を Cotabato 州と読まない(key() は City を落とす)
    province = gaz.province(last) if last and not gaz.written_as_city(last) else None
    within = province or gaz.province(_SHORT_PROVINCE.get(key(last), ""))   # 町を探す範囲
    inner = groups[:-1] if within else groups
    city = None
    for name in [town] + [re.sub(r"^municipality of\s+", "", g, flags=re.I) for g in inner]:
        city = _town(gaz, name, within)
        if city:
            break
    return EqPlace(int(m.group(1).replace(" ", "")) if m else None, re.sub(r"\s+", " ", m.group(2)).strip() if m else "", city, province, town)
