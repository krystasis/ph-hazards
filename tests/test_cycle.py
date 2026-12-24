"""収集が途中で止まっても、次の適格な回で勝手に戻ること(scripts/cycle.py)。

本物の git と本物のプロセスを使い、取得元だけを手元の偽サーバーにする。どの試験も「リクエストの数」で確かめる:
重複取得ゼロ(最小間隔の内側で同じ取得元へ 2 度行かない)・拒否中の再試行ゼロ・人の変更の消失ゼロ。
"""
import json
import os
import shutil
import signal
import subprocess
import time
import unittest
from datetime import datetime, timedelta

from tests.cyclelab import ALL, FAST, Lab, now


@unittest.skipIf(os.environ.get("SKIP_SLOW"), "SKIP_SLOW: 本物の git とプロセスを使う試験を飛ばす")
class Case(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.addCleanup(self.lab.close)
        self.src = self.lab.src

    def ran(self, code: int, got: int):
        self.assertEqual(got, code, self.lab.log())

    def clean(self):
        """一時の物が残っておらず、実行権も返っている。"""
        self.assertEqual(self.lab.leftovers(), [])
        self.assertEqual(self.lab.lease(), "")
        self.assertFalse((self.lab.mac / "logs" / "fallback.lock").exists())
        self.assertEqual(len(self.lab.git(self.lab.mac, "worktree", "list").splitlines()), 1)

    def steal_lease(self, minutes: float) -> str:
        """ほかのホストが持っている lease を origin に置く(期限は今から minutes 分後)。"""
        at = now()
        body = json.dumps({"holder": "actions", "token": "x", "acquired_at": at.isoformat(),
                           "expires_at": (at + timedelta(minutes=minutes)).isoformat()})
        tree = self.lab.git(self.lab.other, "rev-parse", "HEAD^{tree}")
        sha = self.lab.git(self.lab.other, "commit-tree", tree, "-m", body)
        self.lab.git(self.lab.other, "push", "-q", "origin", f"{sha}:refs/collect/lease")
        return sha


class NormalTest(Case):
    def test_one_cycle_then_nothing_due(self):
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)
        self.assertTrue(self.lab.stamped())
        self.assertIn("(mac fallback)", self.lab.subjects()[0])
        self.assertEqual(self.lab.pushes(), {"refs/heads/main": 1, "refs/collect/lease": 2})  # 取る・返すの 2 回が増える
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)                      # すぐ次の回は 0 リクエスト
        self.assertEqual(sum(self.lab.pushes().values()), 3)            # push も 0
        self.lab.later(15)
        self.ran(0, self.lab.cycle())
        self.assertEqual({k: self.src.hits[k] - ALL[k] for k in ALL}, {k: ALL[k] if k in FAST else 0 for k in ALL})
        self.clean()

    def test_d1_runs_inside_the_tree_and_keeps_progress(self):
        env = self.lab.dir / "d1.env"
        env.write_text("CLOUDFLARE_API_TOKEN=dummy\n")
        self.ran(0, self.lab.cycle(PH_HAZARDS_D1_ENV=str(env)))
        self.assertEqual(json.loads(self.lab.show("state/d1-manifest.json")), {"n": 1})
        self.assertRegex(self.lab.log(), rf"cache \S*/{self.lab.mac.name}/logs/export-cache\n")   # 一時の作業ツリーの外 = 次の回も使える
        self.lab.later(15)
        self.ran(0, self.lab.cycle(PH_HAZARDS_D1_ENV=str(env), D1_STUB_EXIT="1"))  # 途中で失敗しても、送れた分は進める
        self.assertEqual(json.loads(self.lab.show("state/d1-manifest.json")), {"n": 2})
        self.assertFalse((self.lab.mac / "state" / "d1-manifest.json").exists())
        self.clean()

    def test_dry_run_changes_nothing(self):
        before = self.lab.human()
        r = self.lab.python(self.lab.mac, "-m", "scripts.cycle", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("phivolcs-eq: 取りに行く", r.stdout)
        self.assertEqual(self.lab.human(), before)
        self.assertEqual((sum(self.src.hits.values()), sum(self.lab.pushes().values())), (0, 0))


class KilledTest(Case):
    def test_sigkill_mid_generation(self):
        """2026-12 の故障の再現: 書きかけの data / state を残して死ぬ。"""
        self.lab.kill_at("pagasa-ffws")
        work = self.lab.mac / "logs" / "work"
        tree = next(p for p in work.iterdir() if p.is_dir())
        for name in ("data/dams/2026.csv", "state/pagasa-flood.json", "state/phivolcs-eq.json"):  # 書きかけにする
            raw = (tree / name).read_bytes()
            (tree / name).write_bytes(raw[:len(raw) * 2 // 3])
        first = dict(self.src.hits)
        self.assertEqual(first, {**{k: v for k, v in ALL.items() if k != "phivolcs-volcano"}})
        self.assertTrue(self.lab.lease())                               # 実行権も残っている

        self.ran(0, self.lab.cycle())                                   # 次の回: 手を触れずに走る
        self.assertEqual({k: self.src.hits[k] - first.get(k, 0) for k in ALL}, {k: int(k == "phivolcs-volcano") for k in ALL})
        self.assertEqual(len(self.lab.failed()), 1)
        q = self.lab.failed()[0]
        meta = json.loads((q / "meta.json").read_text())
        self.assertEqual(meta["stage"], "collect")
        self.assertIn("data/dams/2026.csv", meta["files"] + meta["untracked"])
        self.assertEqual(self.lab.git(self.lab.mac, "status", "--porcelain"), "")
        self.clean()

        self.lab.later(171)                                             # 間隔が過ぎたら全部戻る
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), {k: ALL[k] * 2 for k in ALL})
        for key in ALL:
            self.assertTrue(self.lab.state(key).get("last_ok"), key)
        self.assertTrue(self.lab.show("data/earthquakes/2026-09.csv"))

    def test_only_the_parent_dies(self):
        """親だけ殺されて子が残る。子は次の取得元へ行かず、子が生きている間は次の回も始まらない。"""
        self.lab.kill_at("pagasa-ffws", group=False)
        first = dict(self.src.hits)
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), first)
        self.src.go.set()
        lock = json.loads((self.lab.mac / "logs" / "fallback.lock.json").read_text())
        for _ in range(200):
            try:
                os.kill(lock["procs"][1][0], 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        self.assertEqual(self.src.hits["phivolcs-volcano"], 0)          # 残された子は続きに行っていない
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-volcano"], 1)
        self.assertEqual({k: self.src.hits[k] for k in first}, first)
        self.clean()

    def test_sigterm_cleans_up_in_the_same_cycle(self):
        p = self.lab.kill_at("pagasa-ffws", signal.SIGTERM, group=False)
        self.assertEqual(p.returncode, 1, self.lab.log())
        self.assertEqual(len(self.lab.failed()), 1)
        self.clean()

    def test_quarantine_is_bounded(self):
        for i in range(25):
            d = self.lab.mac / "failed" / f"20200101T0000{i:02d}Z"
            d.mkdir(parents=True)
            (d / "meta.json").write_text("{}")
            os.utime(d, (time.time() - 3600 + i,) * 2)
        (self.lab.mac / "failed" / "hand-made").mkdir()
        self.lab.kill_at("pagasa-ffws")
        self.ran(0, self.lab.cycle())
        self.assertEqual(len(self.lab.failed()), 20)
        self.assertTrue((self.lab.mac / "failed" / "hand-made").exists())


class RefusedTest(Case):
    def refuse(self, mode, cool_hours: float, code: str):
        src, lab = self.src, self.lab
        src.modes["phivolcs-eq"] = mode
        lab.kill_at("pagasa-ffws")                                       # 拒否された直後、commit の前に死ぬ
        self.assertEqual(src.hits["phivolcs-eq"], 1)
        self.assertEqual(lab.state("phivolcs-eq"), {})                   # origin はまだ知らない
        lab.cycle()
        until = datetime.fromisoformat(lab.state("phivolcs-eq")["cooldown_until"])
        self.assertAlmostEqual((until - now()).total_seconds() / 3600, cool_hours, delta=0.05)
        self.assertEqual(lab.state("phivolcs-eq")["last_block"]["reason"], code)
        for minutes in (15, 60, (cool_hours - 2) * 60):
            lab.later(minutes)
            lab.cycle()
        away = lab.clone("another host")                                 # 台帳を持たないホストも行かない
        lab.cycle(away)
        self.assertEqual(src.hits["phivolcs-eq"], 1)                     # 拒否中の再試行ゼロ
        self.assertGreaterEqual(src.hits["pagasa-regional"], 15)         # ほかの取得元は止まらない
        src.modes.pop("phivolcs-eq")
        lab.later(60)
        self.ran(0, lab.cycle())
        self.assertEqual(src.hits["phivolcs-eq"], 2)                     # 明けたら自動で戻る

    def test_403(self):
        self.refuse(403, 24, "403")

    def test_429_with_longer_retry_after(self):
        self.refuse((429, {"Retry-After": str(8 * 3600)}), 8, "429")

    def test_challenge(self):
        self.refuse("challenge", 24, "challenge")


class ExclusiveTest(Case):
    def test_two_at_once_on_one_machine(self):
        a, b = self.lab.start(), self.lab.start()
        self.assertEqual((a.wait(60), b.wait(60)), (0, 0), self.lab.log())
        self.assertEqual(dict(self.src.hits), ALL)
        self.clean()

    def test_two_machines_at_once(self):
        away = self.lab.clone("another host")
        a, b = self.lab.start(), self.lab.start(away)
        self.assertEqual((a.wait(60), b.wait(60)), (0, 0), self.lab.log())
        self.assertEqual(dict(self.src.hits), ALL)
        self.clean()

    def test_stale_locks(self):
        lock = self.lab.mac / "logs" / "fallback.lock"
        lock.mkdir(parents=True)                                         # 持ち主の分からない(旧版の形の)新しいロック
        self.ran(0, self.lab.cycle())
        self.assertEqual(sum(self.src.hits.values()), 0)
        os.utime(lock, (time.time() - 46 * 60,) * 2)                     # 45 分を過ぎたら踏み越える
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)
        lock.mkdir()                                                     # 死んだ pid のロックは待たない
        (lock.parent / "fallback.lock.json").write_text(json.dumps(
            {"dir": lock.stat().st_ino, "procs": [[os.getpid(), "Mon Jan  1 00:00:00 2024"]]}))  # 番号の使い回し
        self.lab.later(15)
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-eq"], 2)
        self.clean()

    def test_lease_held_then_expired(self):
        sha = self.steal_lease(10)
        self.ran(0, self.lab.cycle())
        self.assertEqual(sum(self.src.hits.values()), 0)                 # ほかが持っている間は行かない
        self.assertFalse(self.lab.stamped())                             # 自分で確かめていないので緑にしない
        self.assertIn(sha, self.lab.lease())                             # 人の実行権は消さない
        self.lab.git(self.lab.other, "push", "-q", "origin", ":refs/collect/lease")
        self.steal_lease(-3)                                             # 期限切れ(時計のずれの 2 分も過ぎた)
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)
        self.clean()

    def test_collector_stops_when_the_lease_runs_out(self):
        r = self.lab.python(self.lab.mac, "-m", "collector.run", PH_HAZARDS_DEADLINE=str(time.time() - 1))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(sum(self.src.hits.values()), 0)


class PushTest(Case):
    def test_same_file_pushed_while_collecting(self):
        theirs = json.dumps({"last_fetch": now().isoformat(), "last_ok": now().isoformat(), "last_note": "theirs"}, indent=2) + "\n"
        self.src.hooks["pagasa-ffws"] = lambda: self.lab.commit_as_other("data: theirs", {"state/phivolcs-eq.json": theirs})
        self.ran(1, self.lab.cycle())
        self.assertEqual(self.lab.state("phivolcs-eq")["last_note"], "theirs")
        self.assertEqual(json.loads((self.lab.failed()[0] / "meta.json").read_text())["stage"], "push")
        self.assertIn("data/earthquakes/2026-09.csv", (self.lab.failed()[0] / "changes.patch").read_text())
        self.clean()
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)                       # 捨てた分をすぐ取り直さない
        self.lab.later(15)
        self.ran(0, self.lab.cycle())
        self.assertEqual({k: self.src.hits[k] for k in FAST}, {k: 2 * ALL[k] for k in FAST})
        self.assertNotEqual(self.lab.state("phivolcs-eq")["last_note"], "theirs")

    def test_unrelated_push_while_collecting(self):
        self.src.hooks["pagasa-ffws"] = lambda: self.lab.commit_as_other("人の変更", {"README.md": "hello\n"})
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.lab.show("README.md"), "hello\n")
        self.assertTrue(self.lab.state("phivolcs-eq")["last_ok"])
        self.assertEqual(self.lab.failed(), [])
        self.clean()


class OfflineTest(Case):
    def test_origin_unreachable(self):
        away = self.lab.origin.with_name("gone")
        self.lab.origin.rename(away)
        self.ran(2, self.lab.cycle())
        self.assertEqual(sum(self.src.hits.values()), 0)                 # 共有の状態を確かめられないなら行かない
        self.assertFalse(self.lab.stamped())
        away.rename(self.lab.origin)
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)
        self.clean()

    def test_origin_lost_after_collecting(self):
        away = self.lab.origin.with_name("gone")
        self.src.hooks["phivolcs-volcano"] = lambda: self.lab.origin.rename(away)
        self.ran(1, self.lab.cycle())
        self.assertEqual(len(self.lab.failed()), 1)
        away.rename(self.lab.origin)
        self.assertTrue(self.lab.lease())                                # 返せなかった実行権は、次の回が待たずに取り直す
        self.lab.later(171)
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), {k: ALL[k] * 2 for k in ALL})
        self.clean()

    def test_source_unreachable(self):
        self.src.modes["phivolcs-eq"] = "drop"
        self.ran(1, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-eq"], 1)                # 同じ回の中でやり直さない
        self.assertEqual(self.lab.state("phivolcs-eq")["fails"], 1)      # 失敗も commit して Actions に伝える
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-eq"], 1)
        self.lab.later(15)
        self.ran(1, self.lab.cycle())
        self.assertEqual(self.lab.state("phivolcs-eq")["fails"], 2)
        self.lab.later(15)                                               # 2 回続けて失敗したら 28 分空ける
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-eq"], 2)
        self.src.modes.clear()
        self.lab.later(15)
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.src.hits["phivolcs-eq"], 3)
        self.assertNotIn("fails", self.lab.state("phivolcs-eq"))


class HumanTest(Case):
    def check(self):
        before = self.lab.human()
        self.ran(0, self.lab.cycle())
        self.lab.later(15)
        self.lab.kill_at("pagasa-ffws")                                  # 途中で死ぬ回と、その後始末をはさんでも
        self.lab.later(15)
        self.ran(0, self.lab.cycle())
        self.assertEqual(self.lab.human(), before)                       # バイト単位で同じ
        self.assertEqual(self.src.hits["phivolcs-eq"], 3)                # しかも収集は止まらない
        self.clean()

    def test_unsaved_changes(self):
        mac = self.lab.mac
        (mac / "data" / "dams" / "2026.csv").write_text("人が直している途中\n")
        (mac / "state" / "memo.json").write_text("{")
        code = mac / "collector" / "htmlutil.py"
        code.write_text(code.read_text() + "# メモ\n")
        self.lab.git(mac, "add", "collector/htmlutil.py")
        self.check()

    def test_other_branch_with_unpushed_commit(self):
        mac = self.lab.mac
        (mac / "note.txt").write_text("a\n")
        self.lab.git(mac, "add", "note.txt")
        self.lab.git(mac, "commit", "-q", "-m", "人のコミット(main、未 push)")
        self.lab.git(mac, "checkout", "-q", "-b", "wip")
        (mac / "note.txt").write_text("b\n")
        self.lab.git(mac, "commit", "-q", "-a", "-m", "人のコミット(wip)")
        (mac / "note.txt").write_text("c\n")
        self.check()

    def test_rebase_in_progress(self):
        mac = self.lab.mac
        for branch, text in (("wip", "a\n"), ("base", "b\n")):
            self.lab.git(mac, "checkout", "-q", "-b", branch, "origin/main")
            (mac / "note.txt").write_text(text)
            self.lab.git(mac, "add", "note.txt")
            self.lab.git(mac, "commit", "-q", "-m", branch)
        self.lab.git(mac, "rebase", "wip", check=False)
        self.assertTrue((mac / ".git" / "rebase-merge").exists())
        self.check()


class HealthTest(Case):
    def test_one_stuck_source_is_not_hidden(self):
        self.ran(0, self.lab.cycle())
        shutil.rmtree(self.lab.mac / "logs" / "stamps")
        self.src.modes["phivolcs-volcano"] = 503
        self.lab.later(300)                                              # 火山だけ 5 時間成功していない
        self.ran(1, self.lab.cycle())
        self.assertIn("成功していない取得元がある: phivolcs-volcano", self.lab.log())
        self.assertFalse(self.lab.stamped())
        self.assertEqual(self.lab.notified(), 1)
        self.ran(1, self.lab.cycle())                                    # まだ早くて何も取らない回でも赤いまま。通知は 1 日 1 回
        self.assertEqual(self.lab.notified(), 1)
        self.assertEqual(self.src.hits["phivolcs-volcano"], 2)
        self.src.modes.clear()
        self.lab.later(59)
        self.ran(0, self.lab.cycle())
        self.assertTrue(self.lab.stamped())

    def test_notifies_after_three_hours(self):
        away = self.lab.origin.with_name("gone")
        self.lab.origin.rename(away)
        self.ran(2, self.lab.cycle())
        self.assertEqual(self.lab.notified(), 0)
        since = self.lab.mac / "logs" / ".fallback-stale-since"
        since.write_text(str(int(since.read_text()) - 181 * 60))
        self.ran(2, self.lab.cycle())
        self.ran(2, self.lab.cycle())
        self.assertEqual(self.lab.notified(), 1)


class VerifyTest(Case):
    def test_only_the_broken_source_is_reverted(self):
        w = self.lab.other
        self.assertEqual(self.lab.python(w, "-m", "collector.run").returncode, 0)
        self.assertEqual(self.lab.python(w, "-m", "collector.verify").returncode, 0)
        dams = w / "data" / "dams" / "2026.csv"
        old = self.lab.show("data/dams/2026.csv")
        dams.write_text("".join(old.splitlines(True)[:-5]))              # 行が消えた
        (w / "data" / "stray.txt").write_text("x")
        r = self.lab.python(w, "-m", "collector.verify", "--revert-all")
        self.assertEqual(r.returncode, 1)
        self.assertIn("行が減った", r.stdout)
        self.assertEqual(dams.read_text(), old)
        self.assertFalse((w / "data" / "stray.txt").exists())
        flood = json.loads((w / "state" / "pagasa-flood.json").read_text())
        self.assertEqual(set(flood), {"last_attempt", "next_ok_at"})     # 取りに行った時刻だけ残る
        self.assertTrue(json.loads((w / "state" / "phivolcs-eq.json").read_text())["last_ok"])
        self.assertEqual(self.lab.python(w, "-m", "collector.verify").returncode, 0)

    def test_revert_leaves_files_outside_the_collector(self):
        """開発用の clone で --revert しても、編集中のコードや無関係のファイルは失わない。"""
        w = self.lab.other
        self.assertEqual(self.lab.python(w, "-m", "collector.run").returncode, 0)
        dams, old = w / "data" / "dams" / "2026.csv", self.lab.show("data/dams/2026.csv")
        dams.write_text("".join(old.splitlines(True)[:-5]))
        mine = {w / "scripts" / "cycle.py": "# 編集中\n", w / "note.txt": "メモ", w / "data" / "stray.txt": "x", w / "staged.txt": "y"}
        for f, text in mine.items():
            f.write_text(text)
        self.lab.git(w, "add", "staged.txt")
        (w / "scripts" / "lease.py").unlink()                            # 消した物も勝手に戻さない
        for reverted in ("pagasa-flood", "なし"):                        # 2 回目は収集器の外の物だけが残っている
            r = self.lab.python(w, "-m", "collector.verify", "--revert")
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn(f"元に戻した取得元: {reverted}", r.stdout)
            self.assertRegex(r.stdout, r"触っていない.*note\.txt.*scripts/cycle\.py")
            self.assertEqual(dams.read_text(), old)
            self.assertEqual({f: f.read_text() for f in mine}, mine)
            self.assertFalse((w / "scripts" / "lease.py").exists())
            self.assertEqual(self.lab.git(w, "diff", "--cached", "--name-only"), "staged.txt")

    def test_stray_file_does_not_stop_the_backup(self):
        """予備の一時の作業ツリーでは、収集器の外に出た物を消して、取れた分を push する。"""
        def stray():
            for t in (self.lab.mac / "logs" / "work").iterdir():
                if (t / "state").is_dir():
                    (t / "state" / "left.txt").write_text("x")
        self.src.hooks["phivolcs-volcano"] = stray
        self.ran(1, self.lab.cycle())
        self.assertIn("検証 NG: state/left.txt", self.lab.log())
        self.assertIsNone(self.lab.show("state/left.txt"))
        self.assertTrue(self.lab.state("phivolcs-eq")["last_ok"])

    def test_catches_partial_files(self):
        w = self.lab.other
        self.lab.python(w, "-m", "collector.run")
        self.lab.git(w, "add", "-A")
        self.lab.git(w, "commit", "-q", "-m", "x")
        eq, tcb = w / "data/earthquakes/2026-09.csv", w / "data/tcb/2026-09.jsonl"
        good = eq.read_text()
        st = w / "state" / "phivolcs-eq.json"
        state = st.read_text()
        for path, text in ((eq, good[:-3]), (eq, good.replace("event_id", "id", 1)), (eq, good + "a,b\n"), (tcb, '{"text": "x"}\n'),
                           (tcb, '{"sha": '), (st, state[:40]), (st, "[]")):
            with self.subTest(path=path.name, text=text[-20:]):
                path.parent.mkdir(exist_ok=True)
                path.write_text(text)
                self.assertEqual(self.lab.python(w, "-m", "collector.verify").returncode, 1)
                self.lab.python(w, "-m", "collector.verify", "--revert")
                self.assertEqual(eq.read_text(), good)
                self.lab.git(w, "checkout", "-q", "--", "state")
        eq.unlink()
        self.assertEqual(self.lab.python(w, "-m", "collector.verify").returncode, 1)


class ActionsTest(Case):
    """collect.yml の手順を、同じコマンドで手元の clone に対して流す。"""

    def step(self, *args: str, **env) -> dict:
        out = self.lab.dir / "gh-output"
        out.write_text("")
        r = self.lab.python(self.lab.other, *args, GITHUB_OUTPUT=str(out), **env)
        self.assertIn(r.returncode, (0, 1), r.stderr)
        return dict(ln.split("=", 1) for ln in out.read_text().splitlines())

    def push_commit(self, msg: str, *paths: str) -> None:
        r = subprocess.run(["bash", "scripts/push_commit.sh", msg, *paths], cwd=self.lab.other, env=self.lab.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_steps_and_exclusion(self):
        self.assertEqual(self.step("-m", "collector.due"), {"run": "true"})
        got = self.step("-m", "scripts.lease", "acquire", "--holder", "actions")
        self.assertEqual(got["acquired"], "true")
        self.ran(0, self.lab.cycle())                                    # Actions が持っている間、Mac は行かない
        self.assertEqual(sum(self.src.hits.values()), 0)
        self.step("-m", "collector.run", PH_HAZARDS_DEADLINE=got["deadline"])
        self.assertEqual(self.lab.python(self.lab.other, "-m", "collector.verify", "--revert-all").returncode, 0)
        self.push_commit("data: x", "data", "state")
        self.step("-m", "scripts.lease", "release")
        self.assertEqual(self.lab.lease(), "")
        self.assertEqual(self.step("-m", "collector.due"), {"run": "false"})
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)

    def test_refused_while_mac_holds(self):
        self.src.hooks["pagasa-ffws"] = lambda: self.assertEqual(
            self.step("-m", "scripts.lease", "acquire", "--holder", "actions")["acquired"], "false")
        self.ran(0, self.lab.cycle())
        self.assertEqual(dict(self.src.hits), ALL)

    def test_dropped_commit_keeps_the_refusal(self):
        self.src.modes["phivolcs-eq"] = 403
        w = self.lab.other
        self.lab.python(w, "-m", "collector.run")
        third = self.lab.clone("third")
        (third / "state" / "pagasa-flood.json").write_text('{"last_note": "theirs"}\n')
        self.lab.git(third, "add", "-A")
        self.lab.git(third, "commit", "-q", "-m", "theirs")
        self.lab.git(third, "push", "-q", "origin", "HEAD:main")
        self.push_commit("data: x", "data", "state")
        self.assertEqual(self.lab.state("phivolcs-eq")["last_block"]["reason"], "403")
        self.assertEqual(self.lab.state("pagasa-flood")["last_note"], "theirs")


if __name__ == "__main__":
    unittest.main()
