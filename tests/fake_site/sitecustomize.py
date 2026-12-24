"""試験の子プロセスにだけ効かせる差し替え(PYTHONPATH に入れて読ませる)。取得元への通信を手元の偽サーバーへ向ける。

偽サーバーの場所が無ければ通信させない。本物の取得元には 1 回も行かない。
"""
import os
import time
import urllib.request

_real_open, _real_sleep = urllib.request.urlopen, time.sleep


def _open(req, *args, **kw):
    base = os.environ.get("FAKE_SOURCES")
    if not base:
        raise RuntimeError("試験中に本物の取得元へ行こうとした")
    if isinstance(req, str):
        req = urllib.request.Request(req)
    req.full_url = base + "/" + req.full_url.split("://", 1)[1]
    kw.pop("context", None)
    return _real_open(req, *args, **kw)


urllib.request.urlopen = _open
time.sleep = lambda s: _real_sleep(min(s, 0.01))
