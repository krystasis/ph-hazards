"""収集の実行権(期限付き)を origin の専用 ref で 1 つだけ持つ。Mac の予備と GitHub Actions が同時に取りに行かないため。

置き場は origin の refs/collect/lease。指す先は中身が空の commit で、本文に持ち主の種類・期限を JSON で書く。
取るときも返すときも `git push --force-with-lease=<ref>:<見た sha>` — 見たときから変わっていたら git が断るので、
同時に取りに来ても 1 つしか通らない。期限が切れた物は引き継げる(持ち主が殺されても TTL で必ず解ける)。
**origin を確かめられないときは LeaseError。呼び出し側は取りに行かない。**

    python3 -m scripts.lease acquire --holder actions   # GITHUB_OUTPUT に acquired= と deadline= を書く
    python3 -m scripts.lease release
    python3 -m scripts.lease show
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = "refs/collect/lease"
SEEN = "refs/collect-remote/lease"   # origin の写し(手元だけの ref。ブランチにもタグにも出ない)
FETCH = "+refs/collect/*:refs/collect-remote/*"
TTL_MIN = 25        # 1 回分(収集 10 分 + D1 10 分まで)より長く、2 回分の起動間隔より短く
SKEW_SEC = 120      # 時計のずれ。期限からこれだけ過ぎるまで引き継がない
MARGIN_SEC = 60     # 持ち主はこれだけ早くやめる
ABSURD_SEC = 3600   # 期限がこれより先なら、書いた側の時計が狂っている(TTL より長い期限は書かない)
IDENT = ["-c", "user.name=ph-hazards-bot", "-c", "user.email=actions@users.noreply.github.com", "-c", "commit.gpgsign=false"]


class LeaseError(Exception):
    """origin の状態を確かめられない。取れたとも取れなかったとも言えない。"""


def git(repo: Path, *args: str, timeout: int = 120, **kw) -> subprocess.CompletedProcess:
    """失敗しても例外にしない(時間切れは 124)。呼び出し側のシェルの GIT_DIR などに引きずられない。"""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", **kw.pop("env", {}))
    try:
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env, capture_output=True,
                              text=kw.pop("text", True), timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "時間切れ")


class Lease:
    def __init__(self, repo: Path, holder: str, note: Path | None = None):
        self.repo, self.holder = repo, holder
        self.note = note or repo / "logs" / "lease.json"   # 自分が最後に取った sha。殺された自分の分はすぐ取り直せる
        self.sha: str | None = None
        self.expires = 0.0

    @property
    def deadline(self) -> float:
        return self.expires - MARGIN_SEC

    def seen(self) -> str | None:
        """最後に fetch した時点で origin にあった lease。"""
        return git(self.repo, "rev-parse", "--verify", "-q", SEEN).stdout.strip() or None

    def refresh(self) -> None:
        r = git(self.repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--prune", "origin", FETCH)
        if r.returncode:
            raise LeaseError("lease を origin から読めない")

    def expiry(self, sha: str) -> float:
        """その lease の期限(epoch 秒)。本文が読めなければ commit の時刻 + TTL。"""
        r = git(self.repo, "show", "-s", "--format=%ct%n%B", sha)
        try:
            when, body = r.stdout.split("\n", 1)
            created = float(when)
        except ValueError:
            raise LeaseError(f"{REF} が commit ではない(手で確かめて消す)") from None
        try:
            return datetime.fromisoformat(json.loads(body)["expires_at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            return created + TTL_MIN * 60

    def _mine(self) -> str | None:
        try:
            return json.loads(self.note.read_text())["sha"]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def free(self, sha: str | None, now: float, reclaim: bool = False) -> bool:
        if not sha or (reclaim and sha == self._mine()):
            return True
        left = self.expiry(sha) - now
        return left < -SKEW_SEC or left > ABSURD_SEC

    def acquire(self, ttl_min: float = TTL_MIN, reclaim: bool = False) -> bool:
        """取れたら True、ほかが持っていれば False。refresh() の後に呼ぶ。

        reclaim=True なら、この clone が前に取った物(note)を期限前でも取り直す。同じ clone で動いているのが
        自分だけと分かっているとき(cycle.py が手元のロックを取った後)にだけ使う。
        """
        now = time.time()
        old = self.seen()
        if not self.free(old, now, reclaim):
            return False
        self.expires = now + ttl_min * 60
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")  # noqa: E731
        body = json.dumps({"holder": self.holder, "token": secrets.token_hex(8), "acquired_at": iso(now), "expires_at": iso(self.expires)})
        tree = git(self.repo, "hash-object", "-t", "tree", "-w", "--stdin", input="").stdout.strip()
        new = git(self.repo, *IDENT, "commit-tree", tree, "-m", body).stdout.strip()
        if not new:
            raise LeaseError("lease の commit を作れない")
        self.note.parent.mkdir(parents=True, exist_ok=True)
        self.note.write_text(json.dumps({"sha": new}))
        if git(self.repo, "push", "-q", f"--force-with-lease={REF}:{old or ''}", "origin", f"{new}:{REF}").returncode == 0:
            self.sha = new
            return True
        # 競り負けたのか、通ったのに返事だけ失ったのか、そもそも届いていないのかを見分ける。
        r = git(self.repo, "ls-remote", "origin", REF)
        if r.returncode:
            raise LeaseError("lease を取れたか確かめられない")
        at = (r.stdout.split() or [None])[0]
        if at == new:
            self.sha = new
            return True
        if at == old:
            raise LeaseError("lease の push が断られた(権限か回線)")
        return False

    def release(self, timeout: int = 30) -> bool:
        """自分の物のときだけ消す。失敗しても期限で解ける。"""
        sha = self.sha or self._mine()
        if not sha:
            return True
        ok = git(self.repo, "push", "-q", f"--force-with-lease={REF}:{sha}", "origin", f":{REF}", timeout=timeout).returncode == 0
        if ok:
            self.sha = None
            self.note.unlink(missing_ok=True)
        return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("acquire", "release", "show"))
    ap.add_argument("--holder", default="manual")
    args = ap.parse_args()
    lease = Lease(ROOT, args.holder)
    try:
        if args.action == "release":
            print("lease を返した" if lease.release() else "lease を返せなかった(期限で解ける)")
            return 0
        lease.refresh()
        if args.action == "show":
            sha = lease.seen()
            print(git(ROOT, "show", "-s", "--format=%H%n%B", sha).stdout.strip() if sha else "誰も持っていない")
            return 0
        got = lease.acquire()
    except LeaseError as e:
        print(f"lease: {e}。取りに行かない", file=sys.stderr)
        return 2
    print("lease を取った" if got else "ほかの実行が lease を持っている。見送る")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"acquired={'true' if got else 'false'}\ndeadline={int(lease.deadline)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
