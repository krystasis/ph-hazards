"""礼儀を守る取得。拒否(401 / 403 / 407 / 429 / challenge)は即停止して記録し、クールダウンに入る(回避はしない)。

5xx と通信断は同じ回の中でやり直さない。失敗の数と次に行ってよい時刻を記録して、その時刻まで待つ(collector/due.py)。
どちらも、リクエストの前と結果が分かった直後に手元の台帳(collector/ledger.py)へ書くので、直後に止められても残る。
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import due, ledger
from .store import write_atomic

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "state"
CERTS_DIR = Path(__file__).resolve().parent / "certs"

# 連絡先は公開リポジトリの URL を入れる(メールアドレスは送らない)。
USER_AGENT = os.environ.get(
    "PH_HAZARDS_UA", "ph-hazards-collector/0.1 (+https://github.com/krystasis/ph-hazards)"
)
TIMEOUT = 40
COOLDOWN_HOURS = {401: 24, 403: 24, 407: 24, 429: 6, "challenge": 24}  # 429 は Retry-After がこれより長ければそちら
RETRY_AFTER_MAX = timedelta(days=30)  # 壊れた値で永久に止めないための上限
CHALLENGE_MARKERS = ("cf-mitigated", "Just a moment...", "Attention Required!", "cf-chl-")


class Blocked(Exception):
    """取得元に拒否された。呼び出し側はこの取得元を止める。"""


class Stopped(Exception):
    """この実行はもう取りに行ってはいけない(実行権の期限切れ・親が居ない)。残りの取得元にも行かない。"""


@dataclass
class Response:
    status: int  # 200 / 304
    text: str
    etag: str | None
    last_modified: str | None


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # PHIVOLCS は中間証明書を送ってこない。検証を切らず、公開されている中間証明書を足す。
    for pem in CERTS_DIR.glob("*.pem"):
        ctx.load_verify_locations(str(pem))
    return ctx


def _state_path(key: str) -> Path:
    return STATE_DIR / f"{key}.json"


def load_state(key: str) -> dict:
    p = _state_path(key)
    return json.loads(p.read_text()) if p.exists() else {}


def save_state(key: str, state: dict) -> None:
    write_atomic(_state_path(key), json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def in_cooldown(state: dict, now: datetime) -> bool:
    until = state.get("cooldown_until")
    return bool(until) and now < datetime.fromisoformat(until)


def guard() -> None:
    """scripts/cycle.py と Actions が渡す期限と親を確かめる。スリープ明けや、親だけ殺された後に取りに行かない。"""
    deadline, parent = os.environ.get("PH_HAZARDS_DEADLINE"), os.environ.get("PH_HAZARDS_PARENT_PID")
    if deadline and time.time() > float(deadline):
        raise Stopped("実行権の期限が切れた")
    if parent and os.getppid() != int(parent):
        raise Stopped("呼び出し元がもう居ない")


def _retry_after(headers, now: datetime) -> datetime | None:
    """Retry-After(秒数または日時)が指す時刻。"""
    raw = (headers.get("Retry-After") or "").strip() if headers else ""
    base = max(now, datetime.now(timezone.utc).replace(microsecond=0))
    try:
        at = base + timedelta(seconds=int(raw)) if raw.isdigit() else parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return base + RETRY_AFTER_MAX if raw.isdigit() else None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return min(at.astimezone(timezone.utc), base + RETRY_AFTER_MAX)


def _block(key: str, state: dict, reason, now: datetime, detail: str, retry_at: datetime | None = None) -> None:
    until = now + timedelta(hours=COOLDOWN_HOURS[reason])
    if retry_at and retry_at > until:
        until = retry_at
    block = {"at": now.isoformat(), "reason": str(reason), "detail": detail[:200]}
    ledger.block(key, until, block)
    # 呼び出し側が空の state を渡す取得元もあるので、保存済みの記録(last_ok・河川の前回値など)を消さずに足す。
    state.update({**load_state(key), **state, "cooldown_until": until.isoformat(), "last_block": block})
    save_state(key, state)
    raise Blocked(f"{key}: {reason} → {until.isoformat()} まで停止")


def _failed(key: str, unit: str | None, before: int, now: datetime, detail: str, retry_at: datetime | None = None) -> None:
    """5xx・通信断など。次に行ってよい時刻を台帳と state に残す(state は commit されて Actions と共有される)。"""
    next_ok = now + due.fail_delay(key, before + 1)
    if retry_at:
        next_ok = max(next_ok, min(retry_at, now + timedelta(days=1)))
    ledger.failure(key, before + 1, next_ok, detail[:200], unit)
    state = load_state(key)
    targets = [state]
    if unit is not None and isinstance(state.get("units"), dict):
        targets.append(state["units"].setdefault(unit, {}))
    for t in targets:
        t.update(last_attempt=now.isoformat(), fails=before + 1, next_ok_at=next_ok.isoformat(), last_error=detail[:200])
    save_state(key, state)


def _is_challenge(headers, text: str) -> bool:
    return bool(headers and headers.get("cf-mitigated")) or any(m in text[:3000] for m in CHALLENGE_MARKERS[1:])


def _error_body(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read(200_000)
        if raw[:2] == b"\x1f\x8b":
            raw = zlib.decompressobj(31).decompress(raw)
        return raw.decode("utf-8", "replace")
    except (OSError, EOFError, ValueError, http.client.HTTPException, zlib.error):
        return ""


def fetch(key: str, url: str, state: dict, now: datetime | None = None, form: dict | None = None,
          unit: str | None = None) -> Response:
    """条件付き GET。変更が無ければ status=304 で本文は空。form を渡すと、公開ページ自身が行うのと同じ POST になる。

    unit は同じ取得元の中の単位(地域)。台帳に単位ごとの時刻も残す。
    """
    now = now or datetime.now(timezone.utc)
    guard()
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", "Accept": "text/html"}
    if state.get("etag"):
        headers["If-None-Match"] = state["etag"]
    if state.get("last_modified"):
        headers["If-Modified-Since"] = state["last_modified"]
    body = urllib.parse.urlencode(form).encode() if form else None
    if form:
        headers["Accept"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)

    before = due.fail_count(load_state(key), ledger.read(key), unit)
    ledger.attempt(key, now, now + timedelta(minutes=due.SOURCES.get(key, 0)), unit)  # 書けなければここで止まる
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_context()) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            text = raw.decode("utf-8", "replace")
            if _is_challenge(r.headers, text):
                _block(key, state, "challenge", now, text[:200])
            resp = Response(200, text, r.headers.get("ETag"), r.headers.get("Last-Modified"))
    except urllib.error.HTTPError as e:
        if e.code == 304 and (state.get("etag") or state.get("last_modified")):   # 検証子を送っていない 304 は失敗として扱う
            resp = Response(304, "", state.get("etag"), state.get("last_modified"))
        else:
            retry_at = _retry_after(e.headers, now)
            if e.code in COOLDOWN_HOURS:
                _block(key, state, e.code, now, str(e), retry_at if e.code == 429 else None)
            if _is_challenge(e.headers, _error_body(e)):
                _block(key, state, "challenge", now, str(e))
            _failed(key, unit, before, now, str(e), retry_at)
            raise
    except (OSError, EOFError, http.client.HTTPException, zlib.error) as e:
        if "Tunnel connection failed: 407" in str(e):
            _block(key, state, 407, now, str(e))
        _failed(key, unit, before, now, repr(e))
        raise
    ledger.success(key, unit)
    return resp
