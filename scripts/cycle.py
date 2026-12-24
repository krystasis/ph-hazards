"""予備(Mac)の 1 回分。scripts/fallback_collect.sh から呼ぶ。動きの説明と直し方は docs/ops.md。

    python3 -m scripts.cycle            … 判定 → 対象があれば収集 → 検証 → commit → push → D1
    python3 -m scripts.cycle --dry-run  … 判定と「何をするつもりか」を出すだけ(git fetch 以外は何も変えない)

守ること:
- この clone の作業ツリー・ブランチ・index には触らない。回ごとに origin/main から一時の作業ツリー(logs/work/)を
  作り、そこで取って push する。人の未保存の変更があっても収集は止まらず、変更も壊れない。
- 途中で死んだ回の残りは、次の回が failed/ に移してから片付ける。人が片付けるまで止まる、を作らない。
- origin を確かめられないとき、実行権(scripts/lease.py)を取れないときは取りに行かない。
- 取得元への再試行・回避は書かない。間隔とクールダウンは collector/due.py と collector/fetch.py が持つ。

終了コード: 0 = 正常 / 1 = 今回は取れなかった・止まっている取得元がある / 2 = 予備そのものが動けない
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .lease import FETCH, IDENT, ROOT, Lease, LeaseError, git

JOB = "fallback"
LOGS = ROOT / "logs"
WORK = LOGS / "work"
FAILED = ROOT / "failed"
MAIN = "refs/remotes/origin/main"
LOCK_MAX_MIN = 45        # 持ち主が分からないロックは、これより古ければ踏み越える
STUCK_MIN = 180          # 収集できない状態がこれだけ続いたら macOS 通知
COLLECT_LIMIT = 600      # 秒。lease の期限(25 分)に収まるように切る
D1_LIMIT = 600
KEEP_FAILED = 20         # 隔離を残す件数と日数
KEEP_FAILED_DAYS = 30


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}] {msg}", flush=True)


class Stop(Exception):
    """この回はここで終わり。"""

    def __init__(self, code: int, why: str, notify: bool = False):
        super().__init__(why)
        self.code, self.why, self.notify = code, why, notify


class Interrupted(BaseException):
    """終了信号。後始末(子を止める・隔離・lease とロックの返却)をしてから終わる。"""


# ---- 手元のロック -------------------------------------------------------------
# mkdir のロックは旧版と同じ名前・形(中は空)。誰が持っているかは隣の fallback.lock.json に書く。

def _started(pid: int) -> str | None:
    """プロセスの開始時刻。居なければ None(番号の使い回しを見分けるため)。"""
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})  # launchd と端末で表記が変わらないように
    return r.stdout.strip() or None


class Lock:
    def __init__(self):
        self.dir, self.info = LOGS / f"{JOB}.lock", LOGS / f"{JOB}.lock.json"
        self.held = False
        self.procs: list[list] = []

    @contextmanager
    def _guard(self):
        """取る・踏み越える・返すを 1 つずつにする。プロセスが死ねば OS が外す。"""
        with (LOGS / f".{JOB}-lock-guard").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def _write(self) -> None:
        tmp = self.info.with_name(self.info.name + ".tmp")
        tmp.write_text(json.dumps({"dir": self.dir.stat().st_ino, "procs": self.procs}))
        os.replace(tmp, self.info)

    def _dead(self) -> str | None:
        """持ち主が死んでいる(または古すぎる)なら、その理由。"""
        st = self.dir.stat()
        age = (time.time() - st.st_mtime) / 60
        try:
            info = json.loads(self.info.read_text())
            if info["dir"] == st.st_ino and not any(_started(p) == s for p, s in info["procs"]):
                return "持ち主のプロセスがもう居ない"
        except (OSError, ValueError, KeyError, TypeError):
            pass  # 旧版のロックか、書く前に死んだ。持ち主が分からないので時間だけで見る
        return f"{LOCK_MAX_MIN} 分より古い" if age > LOCK_MAX_MIN else None

    def acquire(self) -> bool:
        with self._guard():
            try:
                self.dir.mkdir()
            except FileExistsError:
                why = self._dead()
                if not why:
                    return False
                log(f"⚠ 残っていたロックを踏み越える({why})")
                shutil.rmtree(self.dir)
                self.dir.mkdir()
            self.procs = [[os.getpid(), _started(os.getpid())]]
            self._write()
            self.held = True
            return True

    def child(self, pid: int | None) -> None:
        """動いている子も持ち主に数える(親だけ殺されて子が残っている間は、次の回を始めない)。"""
        self.procs = self.procs[:1] + ([[pid, _started(pid)]] if pid else [])
        self._write()

    def release(self) -> None:
        if not self.held:
            return
        with self._guard():
            try:
                if json.loads(self.info.read_text())["procs"][0] == self.procs[0]:
                    self.info.unlink()
                    self.dir.rmdir()
            except (OSError, ValueError, KeyError, IndexError):
                pass
        self.held = False


# ---- 隔離 ---------------------------------------------------------------------

def quarantine(tree: Path, stage: str, why: str) -> Path | None:
    """tree に残った、origin/main に入っていない変更を failed/<UTC時刻>/ に写す。無ければ None。"""
    base = git(tree, "merge-base", "HEAD", MAIN).stdout.strip()
    diff = git(tree, "diff", "--binary", base, text=False) if base else None
    readable = diff is not None and diff.returncode == 0
    names: list[str] = []
    if readable:
        others = git(tree, "ls-files", "--others", "--exclude-standard", "-z").stdout
        names = [n for n in others.split("\0") if n]
        if not diff.stdout and not names:
            return None
    stamp = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    dest = next(d for i in range(1000) if not (d := FAILED / (stamp + (f"-{i}" if i else ""))).exists())
    tmp = FAILED / f".tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    files: list[str] = []
    if readable:
        (tmp / "changes.patch").write_bytes(diff.stdout)
        files = git(tree, "diff", "--name-only", base).stdout.splitlines()
        for n in names:
            (tmp / "untracked" / n).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tree / n, tmp / "untracked" / n, follow_symlinks=False)
    else:
        # 作業ツリーとして読めないほど壊れている。収集器が書く所だけ、そのまま写す。
        for d in ("data", "state"):
            if (tree / d).is_dir():
                shutil.copytree(tree / d, tmp / "tree" / d, symlinks=True)
    (tmp / "meta.json").write_text(json.dumps({
        "at": stamp, "stage": stage, "why": why, "base": base or None,
        "head": git(tree, "rev-parse", "HEAD").stdout.strip() if readable else None,
        "files": files, "untracked": names}, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, dest)
    _trim()
    log(f"↺ 残っていた変更を隔離した: failed/{dest.name}(段階 {stage}、{why}、{len(files) + len(names)} ファイル)")
    return dest


def _trim() -> None:
    mine = sorted((d for d in FAILED.iterdir() if re.fullmatch(r"\d{8}T\d{6}Z(-\d+)?", d.name) and (d / "meta.json").exists()),
                  key=lambda d: d.stat().st_mtime)
    limit = time.time() - KEEP_FAILED_DAYS * 86400
    for i, d in enumerate(mine):
        if i < len(mine) - KEEP_FAILED or d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)


class Tree:
    """1 回分の一時の作業ツリー。隣の <名前>.json に、どこまで進んだかを書く。"""

    def __init__(self, path: Path):
        self.path, self.meta = path, path.with_name(path.name + ".json")

    def stage(self, name: str) -> None:
        self.meta.write_text(json.dumps({"stage": name, "pid": os.getpid()}))

    def current(self) -> str:
        try:
            return json.loads(self.meta.read_text())["stage"]
        except (OSError, ValueError, KeyError, TypeError):
            return "不明"

    def retire(self, why: str) -> None:
        """未確定の変更があれば隔離し、作業ツリーを消す。隔離できなければ消さない(次の回がまた試す)。"""
        if self.path.is_dir() and self.current() != "checkout":
            quarantine(self.path, self.current(), why)
        # `git worktree prune` は使わない(外付けディスクなどにある、人の作業ツリーの記録まで消しうる)。
        shutil.rmtree(self.path, ignore_errors=True)
        git(ROOT, "worktree", "remove", "--force", "--force", str(self.path))
        self.meta.unlink(missing_ok=True)


# ---- 1 回分 -------------------------------------------------------------------

class Cycle:
    def __init__(self, lock: Lock):
        self.lock = lock
        self.lease = Lease(ROOT, "mac")
        self.tree: Tree | None = None
        self.stamp = False      # 今日のスタンプを付けてよいか(origin を確かめ、止まっている取得元が無かった回)

    # -- 道具
    def child(self, cmd: list[str], limit: float, env: dict | None = None) -> int:
        """一時の作業ツリーで子を動かす。時間切れは止めて 124。"""
        sys.stdout.flush()
        p = subprocess.Popen(cmd, cwd=self.tree.path, env={**os.environ, **(env or {})})
        try:
            self.lock.child(p.pid)
            return p.wait(timeout=max(1, limit))
        except subprocess.TimeoutExpired:
            log(f"✘ {int(limit)} 秒で終わらないので止めた: {' '.join(cmd[:4])}")
            return 124
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            self.lock.child(None)

    def left(self) -> float:
        return self.lease.deadline - time.time()

    def fetch(self) -> bool:
        return fetch()

    def gate(self) -> dict:
        r = subprocess.run([sys.executable, "-m", "collector.due", "--json"], cwd=self.tree.path, capture_output=True, text=True)
        try:
            return json.loads(r.stdout)
        except ValueError:
            log(r.stderr.strip()[-500:])
            raise Stop(2, "判定(collector.due)が動かない") from None

    def verify(self, *args: str) -> bool:
        r = subprocess.run([sys.executable, "-m", "collector.verify", *args], cwd=self.tree.path, capture_output=True, text=True)
        for ln in (r.stdout + r.stderr).splitlines():
            log(f"  {ln}")
        return r.returncode == 0

    def commit(self, msg: str, *paths: str) -> bool:
        """変更があれば commit して True。"""
        t = self.tree.path
        if git(t, "add", "--", *paths).returncode:
            raise Stop(2, "git add に失敗")
        if git(t, "diff", "--cached", "--quiet").returncode == 0:
            return False
        if git(t, *IDENT, "commit", "-q", "-m", f"{msg}: {datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ} (mac fallback)").returncode:
            raise Stop(2, "commit に失敗")
        return True

    def push(self, recheck: bool) -> None:
        """HEAD を origin/main へ。押し戻されたら取り込み直す。だめなら Stop(残りは後始末が隔離する)。"""
        t = self.tree.path
        for _ in range(3):
            if self.left() < 0:
                raise Stop(1, "実行権の期限が切れたので push しない")
            if git(t, "push", "-q", "origin", "HEAD:refs/heads/main").returncode == 0:
                return
            if not self.fetch():
                break
            if git(t, "merge-base", "--is-ancestor", "HEAD", MAIN).returncode == 0:
                return  # 通っていたのに返事だけ失った
            log("⚠ push を押し戻された。origin/main を取り込んで送り直す")
            if git(t, *IDENT, "rebase", "-q", MAIN).returncode:
                git(t, "rebase", "--abort")
                raise Stop(1, "push が競合した(同じ分をほかの実行か人が push した)")
            if recheck and not self.verify("--base", MAIN):
                raise Stop(1, "取り込み直した結果が検証を通らない")
        raise Stop(1, "push できない")

    # -- 流れ
    def recover(self) -> None:
        """前の回が残した一時の作業ツリーを片付ける(手元のロックを持っているので、使っている回は居ない)。"""
        if not WORK.is_dir():
            return
        for name in sorted({p.name.removesuffix(".json") for p in WORK.iterdir()}):
            log(f"↺ 前の回が途中で終わっている: logs/work/{name}")
            try:
                Tree(WORK / name).retire("途中で終わった回の残り")
            except Exception as e:  # noqa: BLE001 — 片付けられないことを理由に収集を止めない(残して次の回がまた試す)
                log(f"⚠ 隔離できなかった。残したまま続ける: {e!r}")

    def run(self) -> None:
        if not self.fetch():
            raise Stop(2, "git fetch 失敗")
        self.recover()
        self.tree = Tree(WORK / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{os.getpid()}")
        WORK.mkdir(exist_ok=True)
        self.tree.stage("checkout")
        if git(ROOT, "worktree", "add", "-q", "--detach", str(self.tree.path), MAIN).returncode:
            raise Stop(2, "一時の作業ツリーを作れない")
        self.tree.stage("gate")
        gate = self.gate()
        if not (gate["run"] or gate["share"]):
            hourly("対象なし。" + summary(gate))
            return self.finish(gate, 0)

        try:
            if not self.lease.acquire(reclaim=True):
                hourly("ほかの実行(Actions)が収集中なので見送る")
                return
        except LeaseError as e:
            raise Stop(2, f"実行権を確かめられない: {e}") from None
        # 実行権を取る前に終わった回の分を見落とさないよう、取った後にもう一度見る。
        if not self.fetch():
            raise Stop(2, "git fetch 失敗(実行権を取った後)")
        if git(self.tree.path, "checkout", "-q", "--detach", MAIN).returncode:
            raise Stop(2, "一時の作業ツリーを進められない")
        gate = self.gate()
        if not (gate["run"] or gate["share"]):
            log("ほかの実行が取り終えていた。" + summary(gate))
            return self.finish(gate, 0)

        log("== 予備として走る。" + summary(gate))
        self.tree.stage("collect")
        rc = self.child([sys.executable, "-m", "collector.run"], min(COLLECT_LIMIT, self.left()), {
            "PH_HAZARDS_DEADLINE": str(self.lease.deadline), "PH_HAZARDS_PARENT_PID": str(os.getpid())})
        if rc:
            log("⚠ 収集が NG を返した(解析 0 件・拒否・失敗など)。取れた分と state は残す")

        self.tree.stage("verify")
        if not self.verify():
            rc = rc or 1
            quarantine(self.tree.path, "verify", "検証を通らない")
            self.verify("--revert-all")     # 一時の作業ツリーなので、収集器の外に出た物も消してよい
            if not self.verify():
                raise Stop(1, "戻しても検証を通らない")

        self.tree.stage("push")
        if self.commit("data", "data", "state"):
            self.push(recheck=True)
            log("push した")
            self.d1()
        else:
            log("変更なし(commit しない)")
        self.finish(self.gate(), rc)
        log("== done")

    def d1(self) -> None:
        """正(Actions)と同じ物を同じ予算で D1 へ送る。資格情報はリポジトリの外。失敗しても収集は完走扱い。"""
        env_file = Path(os.environ.get("PH_HAZARDS_D1_ENV") or Path.home() / ".config/ph-hazards/d1.env")
        if not os.access(env_file, os.R_OK):
            return
        if self.left() < 60:
            log("⚠ 実行権の残りが短いので D1 へは次の回に送る")
            return
        self.tree.stage("d1")
        script = 'set -a; . "$1"; set +a; exec "$2" -m db.send data'
        if self.child(["bash", "-c", script, "d1", str(env_file), sys.executable], min(D1_LIMIT, self.left()), {
                "PH_HAZARDS_DEADLINE": str(self.lease.deadline), "PH_HAZARDS_PARENT_PID": str(os.getpid())}):
            log("⚠ db.send が失敗した(送れた分の manifest だけ残して、続きは次回)")
        paths = ["state/d1-manifest.json", "state/d1-usage.json"]
        paths = [p for p in paths if (self.tree.path / p).exists()]
        try:
            for p in paths:
                json.loads((self.tree.path / p).read_text())
            if paths and self.commit("d1", *paths):
                self.push(recheck=False)
        except (ValueError, Stop) as e:
            log(f"⚠ d1 の state を残せない(次の回が同じ分を送り直す): {e}")

    def finish(self, gate: dict, rc: int) -> None:
        """今回の結果と、長く止まっている取得元が無いかを見て終わる。ほかの取得元の成功で隠さない。"""
        if gate["overdue"]:
            what = "・".join(o["name"] + (f"({o['age_min']} 分)" if o["age_min"] is not None else "") for o in gate["overdue"])
            raise Stop(1, f"成功していない取得元がある: {what}", notify=True)
        if rc:
            raise Stop(1, "収集が NG")
        self.stamp = True

    def close(self, why: str) -> None:
        """後始末。どこで終わっても通る。"""
        if self.tree:
            try:
                self.tree.retire(why)
            except OSError as e:
                log(f"⚠ 後始末に失敗(次の回が片付ける): {e}")
        if self.lease.sha and not self.lease.release():
            log("⚠ 実行権を返せなかった(期限で解ける。この Mac の次の回は待たずに取り直す)")


def fetch() -> bool:
    return git(ROOT, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--prune", "origin",
               f"+refs/heads/main:{MAIN}", FETCH).returncode == 0


def summary(gate: dict) -> str:
    go = [s["key"] + (f"/{s['unit']}" if s["unit"] else "") for s in gate["sources"] if s["ok"]]
    cool = [s["key"] for s in gate["sources"] if s["reason"] == "cooldown"]
    return " / ".join(filter(None, [
        "取りに行く: " + "・".join(go) if go else "まだ早い",
        "クールダウン中: " + "・".join(dict.fromkeys(cool)) if cool else "",
        "共有する拒否の記録: " + "・".join(gate["share"]) if gate["share"] else ""]))


def hourly(msg: str) -> None:
    """平常時の見送りは 1 時間に 1 行だけ残す(ログを太らせない)。"""
    mark, hour = LOGS / f".{JOB}-quiet", f"{datetime.now(timezone.utc):%Y-%m-%dT%H}"
    if not mark.exists() or mark.read_text().strip() != hour:
        log(msg)
        mark.write_text(hour + "\n")


def entry_is_old() -> bool:
    """この clone の入口のコードが origin/main と違うか(clone は自動では進まない)。"""
    return git(ROOT, "diff", "--quiet", MAIN, "--", "scripts/cycle.py", "scripts/lease.py", "scripts/fallback_collect.sh").returncode == 1


# ---- 続いたら知らせる ----------------------------------------------------------
SINCE = LOGS / f".{JOB}-stale-since"      # 最初に収集できなかった時刻(epoch 秒)
NOTIFIED = LOGS / f".{JOB}-notified"      # 最後に通知した日


def failing(why: str, now_: bool) -> None:
    """単発なら黙る。STUCK_MIN 以上続いたとき(と、長く止まっている取得元があるとき)だけ、1 日 1 回 macOS 通知。"""
    now = int(time.time())
    try:
        since = int(SINCE.read_text())
    except (OSError, ValueError):
        since = now
        SINCE.write_text(f"{now}\n")
    age, today = (now - since) // 60, f"{datetime.now():%Y-%m-%d}"
    if (age < STUCK_MIN and not now_) or (NOTIFIED.exists() and NOTIFIED.read_text().strip() == today):
        return
    msg = why if now_ else f"{age} 分間 収集できていない: {why}"
    log(f"⚠ {msg}。macOS 通知を出す")
    text = json.dumps(f"{msg}。logs/launchd-fallback.log を見る", ensure_ascii=False)
    try:
        subprocess.run(["osascript", "-e", f'display notification {text} with title "ph_hazards 予備"'], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass
    NOTIFIED.write_text(today + "\n")


def dry_run() -> int:
    print(f"== dry-run(git fetch 以外は何も変えない) {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}")
    if not fetch():
        print("git fetch に失敗。本番なら取りに行かず終了コード 2")
        return 2
    from collector.due import lines, survey
    result = survey(datetime.now(timezone.utc).replace(microsecond=0), "origin/main")
    print("\n".join("  " + ln for ln in lines(result)))
    lease = Lease(ROOT, "mac")
    sha = lease.seen()
    print("実行権: " + (f"{datetime.fromtimestamp(lease.expiry(sha), timezone.utc):%Y-%m-%dT%H:%M:%SZ} まで使用中" if sha else "空き"))
    left = sorted(p.name for p in WORK.iterdir() if p.is_dir()) if WORK.is_dir() else []
    print("途中で終わった回の残り: " + ("・".join(left) + "(次の回が failed/ に隔離する)" if left else "なし"))
    if entry_is_old():
        print("この clone の入口のコードが origin/main と違う(進めるなら git pull)")
    print("やること: " + ("一時の作業ツリーで収集 → 検証 → commit → push → D1" if result["run"] else "何もしない"))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", "-n", action="store_true")
    args = ap.parse_args()
    os.environ["PH_HAZARDS_LEDGER"] = str(LOGS / "ledger")
    os.environ["PH_HAZARDS_EXPORT_CACHE"] = str(LOGS / "export-cache")   # 一時の作業ツリーの外。消してよい(db/cache.py)
    if args.dry_run:
        return dry_run()
    (LOGS / "stamps").mkdir(parents=True, exist_ok=True)
    lock = Lock()
    if not lock.acquire():
        return 0  # 前回がまだ走っている。次の 15 分に回す(ログも出さない)

    def on_signal(signum, _frame):
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)  # 後始末の途中で二度目を受けない(SIGKILL なら次の回が片付ける)
        raise Interrupted(signal.Signals(signum).name)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, on_signal)
    cycle, code, why, notify = Cycle(lock), 0, "", False
    try:
        cycle.run()
        if entry_is_old():
            hourly("この clone の入口のコードが origin/main と違う(進めるなら git pull)")
    except Stop as e:
        code, why, notify = e.code, e.why, e.notify
    except Interrupted as e:
        code, why = 1, f"終了信号 {e} を受けた"
    except Exception as e:  # noqa: BLE001 — 何が起きても後始末と記録はする
        code, why = 2, f"予期しない失敗: {e!r}"
    try:
        if code:
            log(f"✘ {why}")
        cycle.close(why or "終了")
        if code:
            failing(why, notify)
        elif cycle.stamp:
            SINCE.unlink(missing_ok=True)
            (LOGS / "stamps" / f"{JOB}-{datetime.now():%Y-%m-%d}").touch()
    finally:
        lock.release()
    return code


if __name__ == "__main__":
    sys.exit(main())
