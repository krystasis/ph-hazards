"""書き出し(`db/export.build()`)の手元のキャッシュ。変わっていないデータファイルの要約を覚えておく。

**結果の根拠にはしない。** 消しても、壊れていても、書けなくても、その分を元のファイルから作り直すだけで、
送る SQL は同じになる(tests/test_export_cache.py)。

- 鍵は、元のファイルの**中身**の sha256 と、計算に使うコード・名寄せの辞書・Python の版(`code_key()`)。
  作業ツリーは毎回作り直されるので、更新時刻は見ない。
- 1 つのデータファイルにつき 1 ファイル。先頭の行に鍵と本体の sha256 を書き、どちらかが合わなければ使わない。
- 置き場は環境変数 PH_HAZARDS_EXPORT_CACHE(予備は clone の logs/export-cache)。無ければキャッシュを使わない(Actions)。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = "PH_HAZARDS_EXPORT_CACHE"
CODE = ("db/*.py", "places/*.py", "places/*.json", "collector/*.py", "vendor/psgc/*.json")


class Source:
    """データファイル 1 つ。中身は 1 度だけ読む(指紋と計算が別の中身を見ないように)。"""

    def __init__(self, path: Path):
        self.path, self.stem = path, path.stem
        self._bytes: bytes | None = None
        self._memo: dict = {}

    def read_bytes(self) -> bytes:
        if self._bytes is None:
            self._bytes = self.path.read_bytes()
        return self._bytes

    def memo(self, load):
        """load(self) の結果をこの実行の間だけ覚える。"""
        if load not in self._memo:
            self._memo[load] = load(self)
        return self._memo[load]


def sources(folder: Path, pattern: str = "*") -> list[Source]:
    return [Source(p) for p in sorted(folder.glob(pattern))]


def code_key(root: Path = ROOT) -> str:
    """計算の中身が変わったら変わる鍵。関係の無いコードで変わっても、1 回作り直すだけ。"""
    h = hashlib.sha256(sys.version.encode())
    for pattern in CODE:
        for p in sorted(root.glob(pattern)):
            h.update(f"\n{p.relative_to(root)}\n{hashlib.sha256(p.read_bytes()).hexdigest()}".encode())
    return h.hexdigest()


class Cache:
    def __init__(self, folder: Path, code: str | None = None):
        self.folder, self.code = Path(folder), code or code_key()
        self.hits = self.misses = 0

    def part(self, kind: str, f: Source, make):
        """make(f) の結果(JSON にできる物)。中身が同じファイルなら前の結果を使う。"""
        return self._get(f"{kind}-{f.stem}", hashlib.sha256(f.read_bytes()).hexdigest(), lambda: make(f))

    def value(self, name: str, inputs, make):
        """make() の結果。inputs(JSON にできる物)が同じなら前の結果を使う。"""
        return self._get(name, hashlib.sha256(json.dumps(inputs).encode()).hexdigest(), make)

    def _get(self, name: str, content: str, make):
        path = self.folder / f"{name}.json"
        key = f"{self.code} {content}"
        try:
            head, _, body = path.read_bytes().partition(b"\n")
            if head.decode() == f"{key} {hashlib.sha256(body).hexdigest()}":
                value = json.loads(body)
                self.hits += 1
                return value
        except (OSError, ValueError):
            pass
        self.misses += 1
        value = make()
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(f"{key} {hashlib.sha256(body).hexdigest()}\n".encode() + body)
            tmp.replace(path)
        except OSError:   # 書けなくても結果は同じ。次の回が作り直す
            with contextlib.suppress(OSError):   # 置き場がディレクトリでないときは、消すのも失敗する
                tmp.unlink()
        return json.loads(body)   # 使い回すときと同じ形(tuple → list など)で返す


def from_env() -> Cache | None:
    folder = os.environ.get(ENV, "").strip()
    return Cache(Path(folder)) if folder else None
