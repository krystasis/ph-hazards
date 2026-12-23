"""取得元の承認ゲート。docs/sources/<key>.md の status が approved でなければ通信させない。

文書そのものを正とする(別の設定ファイルに承認状態を写さない)。approved に書き換えるのは持ち主だけ。
"""
from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs" / "sources"
_STATUS = re.compile(r"^\|\s*\**status\**\s*\|(.*)\|\s*$", re.M)


class NotApproved(Exception):
    """承認されていない取得元。呼び出し側は通信せずに終わる。"""


def status_of(key: str, docs: Path | None = None) -> str:
    """文書の status 欄。文書・欄が無い、または欄が 2 つ以上あるときは空文字(= 未承認)。"""
    p = (docs or DOCS) / f"{key}.md"
    found = _STATUS.findall(p.read_text(encoding="utf-8")) if p.exists() else []
    return found[0].replace("*", "").strip() if len(found) == 1 else ""


def require_approved(key: str, docs: Path | None = None) -> None:
    status = status_of(key, docs)
    if not re.match(r"approved(?![A-Za-z])", status):
        raise NotApproved(f"{key}: 未承認(status = {status or '記載なし'})。取得しない")
