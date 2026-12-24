"""収集の回復を試す箱: bare リポジトリの origin、そこからの clone(予備)、偽の取得元。外への通信はしない。"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIX = REPO / "tests" / "fixtures"
FAST = ("phivolcs-eq", "pagasa-regional", "pagasa-ffws")
ALL = {"phivolcs-eq": 1, "pagasa-flood": 1, "pagasa-regional": 5, "pagasa-tcb": 1, "pagasa-ffws": 1, "phivolcs-volcano": 1}
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
_seeded: Path | None = None
D1_STUB = '''import json, os, sys
from pathlib import Path
p = Path("state/d1-manifest.json")
n = json.loads(p.read_text())["n"] + 1 if p.exists() else 1
p.write_text(json.dumps({"n": n}))
print("D1 stub", n, os.environ.get("CLOUDFLARE_API_TOKEN"), "cache", os.environ.get("PH_HAZARDS_EXPORT_CACHE"))
sys.exit(int(os.environ.get("D1_STUB_EXIT", "0")))
'''


def body_of(key: str) -> bytes:
    if key == "pagasa-regional":
        return (b'<html><div id="rainfalls"><div>As of today, there is no Heavy Rainfall Warning Issued.</div></div>'
                b'<div id="thunderstorms"><div>As of today, there is no Thunderstorm Advisory Issued.</div></div></html>')
    name = {"phivolcs-eq": "phivolcs_eq.html", "pagasa-flood": "pagasa_flood.html", "pagasa-tcb": "pagasa_tcb_none.html",
            "pagasa-ffws": "pagasa_ffws.json", "phivolcs-volcano": "phivolcs_volcano.html"}[key]
    return (FIX / name).read_bytes()


def key_of(path: str) -> str:
    for part, key in (("earthquake.phivolcs", "phivolcs-eq"), ("regional-forecast", "pagasa-regional"), ("/flood", "pagasa-flood"),
                      ("tropical-cyclone", "pagasa-tcb"), ("ffws", "pagasa-ffws"), ("wovodat", "phivolcs-volcano")):
        if part in path:
            return key
    return "?"


class Sources:
    """偽の取得元。hits がリクエスト数。modes[key] で応え方、hooks[key] で受けた瞬間にすることを変える。"""

    def __init__(self):
        self.hits, self.modes, self.hooks = Counter(), {}, {}
        self.arrived = {k: threading.Event() for k in ALL}
        self.go = threading.Event()
        lab = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                key = key_of(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                lab.hits[key] += 1
                hook = lab.hooks.pop(key, None)
                if hook:
                    hook()
                mode = lab.modes.get(key, "ok")
                lab.arrived.get(key, threading.Event()).set()
                if mode == "hang":
                    lab.go.wait(60)
                    mode = "ok"
                if mode == "drop":
                    self.connection.close()
                    return
                code, headers, body = 200, {}, b""
                if mode == "ok":
                    body = body_of(key)
                elif mode == "challenge":
                    body = b"<title>Just a moment...</title>"
                elif isinstance(mode, tuple):
                    code, headers = mode
                else:
                    code = mode
                try:
                    self.send_response(code)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # 相手が殺されている

            do_POST = do_GET

            def log_message(self, *a):
                pass

        class S(ThreadingHTTPServer):
            daemon_threads = True
            block_on_close = False

            def handle_error(self, *a):
                pass

        self.server = S(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.go.set()
        self.server.shutdown()
        self.server.server_close()


class Lab:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cyclelab-")).resolve()
        self.src = Sources()
        self.origin = self.dir / "origin.git"
        (self.dir / "home").mkdir()
        (self.dir / "bin").mkdir()
        fake = self.dir / "bin" / "osascript"
        fake.write_text(f'#!/bin/sh\necho "$2" >> "{self.dir}/notified"\n')
        fake.chmod(0o755)
        (self.dir / "gitconfig").write_text("[user]\nname=Tester\nemail=tester@example.invalid\n[init]\ndefaultBranch=main\n[gc]\nauto=0\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PH_HAZARDS_", "CLOUDFLARE_", "D1_", "GITHUB_"))}
        self.env.update(HOME=str(self.dir / "home"), PATH=f"{self.dir / 'bin'}:{Path(sys.executable).parent}:{os.environ['PATH']}",
                        PYTHONPATH=str(REPO / "tests" / "fake_site"), PYTHONDONTWRITEBYTECODE="1", FAKE_SOURCES=self.src.url,
                        GIT_CONFIG_GLOBAL=str(self.dir / "gitconfig"), GIT_CONFIG_NOSYSTEM="1",
                        PH_HAZARDS_D1_ENV=str(self.dir / "no-d1.env"))
        global _seeded
        if _seeded is None:             # 最初の commit までは 1 回だけ作って使い回す
            _seeded = Path(tempfile.mkdtemp(prefix="cyclelab-seed-"))
            atexit.register(shutil.rmtree, _seeded, ignore_errors=True)
            self._seed(_seeded)
        shutil.copytree(_seeded / "origin.git", self.origin)
        hook = self.origin / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\ncat >> "{self.dir}/pushes"\n')
        hook.chmod(0o755)
        self.mac = self.clone("backup clone")   # 本番の置き場は名前に空白がある
        self.other = self.clone("other")        # 人や、もう 1 台の役

    def close(self):
        self.src.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- 組み立て
    def _seed(self, at: Path):
        w, origin = at / "work", at / "origin.git"
        skip = shutil.ignore_patterns("__pycache__")
        for d in ("collector", "places", "vendor", "scripts"):
            shutil.copytree(REPO / d, w / d, ignore=skip)
        shutil.copy(REPO / ".gitignore", w)
        (w / "db").mkdir()
        (w / "db" / "__init__.py").write_text("")
        (w / "db" / "send.py").write_text(D1_STUB)
        (w / "data" / "dams").mkdir(parents=True)
        shutil.copy(REPO / "data" / "dams" / "2026.csv", w / "data" / "dams" / "2026.csv")
        (w / "state").mkdir()
        (w / "state" / ".keep").write_text("")
        self.git(self.dir, "init", "-q", "--bare", str(origin))
        self.git(w, "init", "-q")
        self.git(w, "add", "-A")
        self.git(w, "commit", "-q", "-m", "seed")
        self.git(w, "push", "-q", str(origin), "HEAD:refs/heads/main")

    def clone(self, name: str) -> Path:
        self.git(self.dir, "clone", "-q", str(self.origin), name)
        return self.dir / name

    def git(self, cwd: Path, *args: str, check: bool = True) -> str:
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True)
        if check and r.returncode:
            raise AssertionError(f"git {args}: {r.stderr}")
        return r.stdout.strip()

    def python(self, cwd: Path, *args: str, **env) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, *args], cwd=cwd, env={**self.env, **env}, capture_output=True, text=True, timeout=60)

    # -- 回す
    def start(self, clone: Path | None = None, **env) -> subprocess.Popen:
        with (self.dir / "log").open("a") as out:
            return subprocess.Popen(["bash", str((clone or self.mac) / "scripts" / "fallback_collect.sh")], env={**self.env, **env},
                                    stdout=out, stderr=out, start_new_session=True)

    def cycle(self, clone: Path | None = None, **env) -> int:
        return self.start(clone, **env).wait(timeout=170)

    def kill_at(self, key: str, sig: int = signal.SIGKILL, group: bool = True) -> subprocess.Popen:
        """key へのリクエストが届いた瞬間(応えを返す前)に殺す。"""
        self.src.arrived[key].clear()   # 前の回の分
        self.src.modes[key] = "hang"
        p = self.start()
        if not self.src.arrived[key].wait(150):
            raise AssertionError("そこまで進まなかった: " + self.log())
        (os.killpg if group else os.kill)(p.pid, sig)
        p.wait(150)
        self.src.modes.pop(key)
        if group:
            self.src.go.set()
            time.sleep(0.05)
            self.src.go.clear()
        return p

    # -- 時間を進める(記録の方を過去へずらす)
    def _shift(self, text: str, minutes: float) -> str:
        return _ISO.sub(lambda m: (datetime.fromisoformat(m[0]) - timedelta(minutes=minutes)).isoformat(), text)

    def later(self, minutes: float, *clones: Path) -> None:
        for c in clones or (self.mac,):
            for p in (c / "logs" / "ledger").glob("*.json"):
                p.write_text(self._shift(p.read_text(), minutes))
        self.commit_as_other("shift", {str(p.relative_to(self.other)): self._shift(p.read_text(), minutes)
                                       for p in self._synced(self.other).glob("state/p*.json")})

    def _synced(self, clone: Path) -> Path:
        self.git(clone, "fetch", "-q", "origin")
        self.git(clone, "reset", "-q", "--hard", "origin/main")
        return clone

    def commit_as_other(self, msg: str, files: dict[str, str]) -> None:
        self._synced(self.other)
        for name, text in files.items():
            (self.other / name).parent.mkdir(parents=True, exist_ok=True)
            (self.other / name).write_text(text)
        self.git(self.other, "add", "-A")
        if self.git(self.other, "status", "--porcelain"):
            self.git(self.other, "commit", "-q", "-m", msg)
            self.git(self.other, "push", "-q", "origin", "HEAD:refs/heads/main")

    # -- 見る
    def log(self) -> str:
        p = self.dir / "log"
        return p.read_text() if p.exists() else ""

    def show(self, path: str) -> str | None:
        r = subprocess.run(["git", "show", f"main:{path}"], cwd=self.origin, env=self.env, capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None

    def state(self, key: str) -> dict:
        return json.loads(self.show(f"state/{key}.json") or "{}")

    def subjects(self) -> list[str]:
        return self.git(self.origin, "log", "--format=%s", "main").splitlines()

    def lease(self) -> str:
        return self.git(self.origin, "for-each-ref", "refs/collect")

    def failed(self) -> list[Path]:
        return sorted((self.mac / "failed").glob("2*")) if (self.mac / "failed").exists() else []

    def leftovers(self) -> list[str]:
        w = self.mac / "logs" / "work"
        return sorted(p.name for p in w.iterdir()) if w.exists() else []

    def stamped(self) -> bool:
        return any((self.mac / "logs" / "stamps").glob("fallback-*"))

    def notified(self) -> int:
        p = self.dir / "notified"
        return len(p.read_text().splitlines()) if p.exists() else 0

    def pushes(self) -> Counter:
        p = self.dir / "pushes"
        return Counter(ln.split()[2] for ln in p.read_text().splitlines()) if p.exists() else Counter()

    def human(self) -> dict[str, str]:
        """予備の clone の中の、人の物すべての指紋(作業ツリー・index・HEAD・ブランチ・stash・rebase の途中)。"""
        out = {}
        for p in sorted(self.mac.rglob("*")):
            rel = p.relative_to(self.mac).as_posix()
            if not p.is_file() or rel.startswith(("logs/", "failed/")):
                continue
            if rel.startswith(".git/") and not re.match(r"\.git/(HEAD|index|refs/(heads|stash)|rebase-|logs/(HEAD|refs/(heads|stash))|config)", rel):
                continue
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)
