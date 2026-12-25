# 運用 — 収集の予備(Mac / launchd)

収集の**登録上の正は GitHub Actions**(`.github/workflows/collect.yml`、15 分ごと)。
この文書は、それが発火しなかったときに手元の Mac が肩代わりする**予備**(`scripts/fallback_collect.sh`)の話。

予備を足した理由: リポジトリを作った日、`schedule` が一度も発火しなかった(手動の `workflow_dispatch` だけ通った)。
GitHub の定期実行は遅れることも落ちることもあると明記されている(§9)ので、**穴を埋める側**を手元に置く。
ただし取得元(政府サイト)を二重に叩かないことが最優先で、取得元ごとの間隔と実行権(§2・§3)で守る。

**実測(2026-09-21〜10-09)では、Actions の schedule は 1 日 4〜7 回しか発火しない**(設計は 96 回。§9)。
つまり 15 分間隔の大半を担っているのは Mac の予備で、Actions は Mac が止まっている(スリープ・停電・回線断)
間の穴埋めになっている。役割の名前はそのままにしてあるが、**予備が止まると 15 分間隔は失われる**。
2026-09-29〜10-09 はそうなっていた(§10)。

## 1. 1 回分の流れ

入口は `scripts/fallback_collect.sh`(薄い入口)→ `scripts/cycle.py`。15 分おきに launchd が起動する。

1. **手元のロック**を取る(`logs/fallback.lock`)。前の回が生きていれば何もせず終わる。
2. `git fetch` で `origin/main` と実行権の ref を読む。**読めなければ取りに行かない**(コード 2)。
3. 前の回が途中で死んでいれば、残りを `failed/` に**隔離**して片付ける(§4)。
4. `origin/main` から**一時の作業ツリー**を `logs/work/<時刻>-<pid>/` に作る。ここから先は全部この中でやる。
5. **判定**(`collector/due.py`)。取得元ごとに「最小間隔を過ぎたか・クールダウン中か」を見て、1 つも対象が無ければ終わる。
6. **実行権**を取る(`scripts/lease.py`、§3)。Actions が持っていれば見送る。取れたらもう一度 fetch して判定し直す。
7. 収集(`python3 -m collector.run`、最長 10 分)。
8. **検証**(`collector/verify.py`)。だめな出力は隔離したうえで、その取得元の分だけ元に戻す。ほかの取得元の分は進める。
9. `data` と `state` を `data: <UTC 時刻> (mac fallback)` で commit し、`HEAD:main` へ push。続けて D1 へ送り、`d1: …` を push。
10. 一時の作業ツリーを消し、実行権とロックを返す。

やらないこと:
- **clone 本体の作業ツリー・ブランチ・index に触らない。** 未保存の変更、別ブランチ、rebase の途中、push していないコミットがあっても、
  そのまま残り、収集は止まらない。その代わり **clone は自動では進まない**(入口のコードを新しくするときは §6)。
- **取得元への再試行・回避をしない。** 同じ回の中でやり直さず、次に行ってよい時刻まで待つ。
- origin の状態を確かめられないまま取りに行かない。

## 2. いつ取りに行くか(Mac と Actions で同じ判定)

`collector/due.py` が取得元ごとに決める。Mac(手順 5)、Actions の `gate`、`collector/run.py` が同じこれを使う。
見るのは commit されて共有される `state/<key>.json` と、手元の**台帳** `logs/ledger/<key>.json` の両方で、**遅い方の時刻**を採る。

| 状況 | 次に行ってよい時刻 |
|---|---|
| 成功・変更なし(304) | 最小間隔のあと(地震・地域発表・河川 14 分、台風公報 29 分、火山 59 分、ダム 170 分) |
| 5xx・通信断・404 など | 最小間隔のあと。続けて失敗したら 2 倍ずつ延ばし、58 分で頭打ち(元の間隔が長い取得元は元の間隔) |
| 403・401・407・challenge | 24 時間後 |
| 429 | 6 時間後。`Retry-After` の方が長ければそちら |

- **台帳はリクエストの前に書く。** 取得の直後に殺されても、同じ取得元へ間隔の内側で行き直さない。拒否も受けた直後に書く。
  書けなければ取りに行かない。次の回が、台帳にしか無い拒否を state に写して push し、Actions にも伝える。
- 台帳に etag は入れない(データを確定できなかった回の etag を覚えると、次が 304 になって取りこぼす)。
- 地域発表は `state/pagasa-regional.json` の `units`(地区 → `last_fetch` / `last_ok` / `fails` …)で地区ごとに判定する。
  1 地区だけ失敗が続けば、その地区だけ間隔が延びる(`units` が無い古い state なら取得元ごと)。
  拒否は `units` があっても取得元(ホスト)ごと。
- 1 つでも対象があれば走る。ほかの取得元が動いていることを理由に見送らない。
- 手で見る: `python3 -m collector.due`(台帳も見るなら `PH_HAZARDS_LEDGER=<予備の clone>/logs/ledger` を付ける)。

## 3. 実行権(Mac と Actions が同時に取りに行かないための lease)

origin の ref **`refs/collect/lease`** が 1 つだけの実行権。中身の無い commit を指し、本文に持ち主の種類と期限(25 分)が JSON で入る。

- 取る・返すは `git push --force-with-lease=refs/collect/lease:<見た sha>`。見たときから変わっていれば git が断るので、同時でも 1 つしか通らない。
- 持ち主が死んでも**期限で必ず解ける**。期限の 2 分後(時計のずれの分)から引き継げる。Mac は自分の前の回の物なら待たずに取り直す
  (手元のロックで、前の回が死んでいると分かっているため)。
- 持ち主は期限の 1 分前から新しいリクエストも push もしない(スリープ明けに古い回が動き出しても取りに行かない)。
- ブランチでもタグでもないので、一覧にも Actions の `push` にも出ない。push は 1 回の収集につき 2 回増える。対象が無い回は 0 回。

```bash
git ls-remote origin 'refs/collect/*'     # 誰か持っているか(空なら空き)
python3 -m scripts.lease show             # 持ち主の種類と期限
git push origin :refs/collect/lease       # 手で消す(ふつうは不要。25 分待てば解ける)
```

手元のロック `logs/fallback.lock`(中は空のディレクトリ)は従来どおり。持ち主の pid と開始時刻は隣の `logs/fallback.lock.json` にあり、
死んでいればすぐ、分からなければ 45 分で踏み越える。

`python3 -m collector.run` を手で動かすときは実行権を取らない(間隔とクールダウンだけは守る)。予備の clone では `scripts/fallback_collect.sh` を使う。

## 4. 隔離(`failed/`)

途中で死んだ・検証を通らない・push できなかった回の変更は、捨てる前に `failed/<UTC時刻>/` に写す。新しい方から 20 件、30 日まで。

| ファイル | 中身 |
|---|---|
| `meta.json` | どの段階で(`collect` / `verify` / `push` / `d1`)、なぜ、元の commit、ファイルの一覧 |
| `changes.patch` | origin/main に入っていない変更(`git apply` できる形) |
| `untracked/` | まだ git に入っていなかったファイル |

**ふつうは何もしなくてよい。** 次の回が取り直す。後から取れない物(注意報・河川水位・台風公報)を拾いたいときだけ、開発用の clone で戻す:

```bash
cat <予備の clone>/failed/<時刻>/meta.json
git switch -c rescue origin/main
git apply --3way --include='data/*' <予備の clone>/failed/<時刻>/changes.patch   # state は戻さない(時刻と etag が古くなる)
python3 -m collector.verify               # 通ったら commit して push
```

`logs/work/` に残っている物は次の回が隔離する。手で消さなくてよい。

## 5. 終了コード・ログ・通知

| コード | 意味 | JobsBar | 通知 |
|---|---|---|---|
| 0 | 正常(対象が無い・ほかの実行が収集中・収集して push まで完走) | 緑 | なし |
| 1 | 今回は取れなかった(収集が NG・検証 NG・push が競合)、または**長く成功していない取得元がある** | 赤(スタンプなし) | 3 時間続いたら 1 日 1 回。止まっている取得元はその場で(同じ 1 日 1 回の枠) |
| 2 | 予備そのものが動けない(`git fetch` 失敗・実行権を確かめられない・予期しない失敗) | 赤 | 毎回(plist 側)+ 上と同じ |

- 「長く成功していない」= 最後の成功から、最小間隔 + 3 時間。拒否でクールダウンしている取得元も入る。
  1 つだけ止まっているのを、ほかの取得元の成功で隠さないため。
- **スタンプ** `logs/stamps/fallback-YYYY-MM-DD` は、origin を確かめ、NG も止まっている取得元も無かった回だけ付く。
  ほかの実行が収集中で見送った回には付かない。
- ログは `logs/launchd-fallback.log`。対象が無い回は 1 時間に 1 行だけ。太ったら `: > logs/launchd-fallback.log`(削除はしない)。
- 「続いている」は `logs/.fallback-stale-since`、通知した日は `logs/.fallback-notified`。
- `logs/` と `failed/` は `.gitignore` に入っている。

## 6. 登録・更新・切り戻し

前提: `/bin/bash` に Full Disk Access。push は ssh で、鍵が ssh-agent / キーチェーンに読み込まれていること。

```bash
# 初めて登録(予備専用の clone を作って、そこから)
git clone git@github.com.krystasis:krystasis/ph-hazards.git ~/Library/Application\ Support/ph-hazards-fallback
~/Library/Application\ Support/ph-hazards-fallback/scripts/launchd/install.sh

# 確認・今すぐ 1 回・判定だけ・解除
launchctl print gui/$(id -u)/com.kazuki.ph_hazards.fallback | head -40
launchctl kickstart gui/$(id -u)/com.kazuki.ph_hazards.fallback     # -k は付けない(動いている回を殺す)
scripts/fallback_collect.sh --dry-run
scripts/launchd/install.sh --remove
```

**収集のコード**(`collector/`・`db/`)は毎回 origin/main の物が動くので、push すれば次の回から効く。
**入口のコード**(`scripts/cycle.py`・`scripts/lease.py`・`scripts/fallback_collect.sh`)と plist は clone の物が動く。変えたら clone で
`git pull --ff-only` し、plist も変えたら `scripts/launchd/install.sh` を入れ直す(ずれていると、ログに 1 時間に 1 行までで出る)。

### この版(一時の作業ツリー + 実行権)を入れる

**注意: 旧版の予備は毎回 `git pull` するので、main に入れた時点で、旧版が次に収集する回から勝手に新版へ切り替わる。**
見ているときに入れる。

1. 予備を止める: `scripts/launchd/install.sh --remove`(clone で)。`ls logs/fallback.lock` が無いこと = 動いている回が無いこと。
2. この変更を main に入れて push する(Actions は次の回から新版)。
3. clone で `git status` が空、ブランチが main なのを見て `git pull --ff-only`。
4. `scripts/fallback_collect.sh --dry-run` → 判定が出て「実行権: 空き」。
5. `scripts/fallback_collect.sh; echo $?` → 0。`git ls-remote origin 'refs/collect/*'` が空(返せている)。`ls logs/work failed` に残りが無い。
6. `scripts/launchd/install.sh` で登録し直す。
7. **Actions 側**: `gh workflow run collect.yml` を 1 回。`Acquire lease` と `Release lease` が通ること。
   断られたら `GITHUB_TOKEN` では `refs/collect/` に書けないということなので、切り戻す。

### 切り戻す

1. clone で `scripts/launchd/install.sh --remove`。動いている回が無いことを確かめる。
2. 開発用の clone で、入れたコミットを `git revert` して push(Actions も旧版に戻る)。
3. 予備の clone で `git pull --ff-only`(旧版は main に居て作業ツリーが空でないと走らない)。
4. 新版の残りを片付ける: `rm -rf logs/fallback.lock logs/fallback.lock.json`、`git worktree list` に `logs/work/` の物があれば
   `git worktree remove --force <場所>`。
5. 実行権の ref を消す: `git push origin :refs/collect/lease`(旧版は見ないので、残っていても害は無い)。
6. `scripts/launchd/install.sh`。

state に増えた欄(`fails`・`next_ok_at`・`last_attempt`・`last_error`)は旧版が読まないだけで、そのまま残してよい。
クールダウン(`cooldown_until`)は旧版も守る。急ぎで止めるだけなら 1 と `gh workflow disable collect.yml`。

## 7. どちらが作ったコミットか

両方とも `ph-hazards-bot <actions@users.noreply.github.com>` 名義なので、**コミットメッセージで見分ける**。

| 作った側 | メッセージ |
|---|---|
| GitHub Actions(正) | `data: 2026-09-21T03:48Z` |
| Mac(予備) | `data: 2026-09-21T06:54Z (mac fallback)` |

```bash
git log --oneline -20 -- data state            # 並びを見る
git log --oneline --grep='mac fallback' -10    # 予備が出た回だけ
```

予備のコミットが続いているなら正が落ちている。Actions 側は `gh run list --workflow collect.yml -L 20` で見る
(`created`/`event` が `schedule` の行が出ていなければ定期実行が発火していない)。

## 8. 両方止まったとき

1. まず外(取得元)が拒否していないか: `state/<key>.json` の `cooldown_until` と `last_block`。
   拒否されているなら**待つ**。回避は書かない(CLAUDE.md)。
2. 手で 1 回:
   ```bash
   python3 -m unittest discover -s tests   # 通信なし。解析が壊れていないか
   python3 -m collector.run                # 最小間隔は守られる
   python3 -m collector.run --only phivolcs-eq --force
   ```
   取れたら `data` と `state` を手で commit して push する。
3. 穴の埋め方は取得元によって違う:
   - 地震 — ページが当月の全件を載せているので、後から回せば埋まる(`collector/backfill_eq.py` は過去の月用)。
   - ダム・火山 — 1 日 1 行なので、その日のうちに 1 回でも回れば埋まる。
   - 注意報(`data/advisories`)・河川水位・台風公報 — **その時刻の発表しか出ていないので後から取れない**。
     止まっていた間は欠測として残る。長く止めない。
4. Actions が 60 日ルールで無効化されていたら、リポジトリの Actions 画面から有効化し直す(§9)。

## 9. GitHub Actions の定期実行について(確認済み / 未確認)

docs.github.com「Events that trigger workflows」で確認した(2026-09-21 に参照):

- `schedule` は Actions の負荷が高いときに**遅れる**。毎時 00 分ちょうどが混む(だから `collect.yml` は
  7 / 22 / 37 / 52 分にずらしてある)。
- 負荷が十分高いと、**キューに入ったジョブが落とされる**ことがある(= その回は走らない)。
- 最短間隔は 5 分。
- **公開リポジトリでは、60 日間リポジトリに何も活動が無いと定期実行が自動で無効化される。**
  このリポジトリは収集が commit を作り続ける限り該当しない。予備だけで回っている間も commit は出るので、
  その意味でも予備は無効化避けになる。
- 定期実行は**デフォルトブランチの最新コミットでしか走らない**。

未確認(このセッションでは裏を取っていない。断定しない):

- **リポジトリ / ワークフローを作った直後、最初の `schedule` が発火するまでに時間がかかる**のか。
  今回「作った日に一度も発火しなかった」のがこれなのか、単に落とされ続けたのかは切り分けられていない。
- 遅れの実際の幅(「10〜30 分」は `collect.yml` のコメントにある経験則で、GitHub が数字で示している値ではない)。
- 落とされた回が後から追いかけて実行されるのか(されないと見ているが、根拠は取っていない)。

切り分けは `gh run list --workflow collect.yml -L 50` で `schedule` の行が何分おきに出ているかを見る。

**実測(2026-10-09 に 200 回ぶんを集計)**: 2026-09-21 から毎日 **4〜7 回**しか `schedule` が発火していない
(設計は 96 回)。間隔は 3〜7 時間で、「作った直後だけ」ではなく恒常的。失敗は 19 日間で 14 回あり、
9/26 に 8 回集中している以外は PHIVOLCS の 502 など取得元側の一時的なもの。
落とされた回が後から追いかけて実行される様子は無い(発火の間隔がそのまま穴になっている)。

結論: GitHub の無料の schedule は 15 分間隔の収集には使えない。設計上の「正」は Actions のままだが、
実際の 15 分間隔は Mac の予備が担う。Actions は Mac が止まっているときの穴埋め(1 日数回は取れる)と、
60 日の無活動で無効化されないためのもの。Mac を止める(引っ越し・長期の停電)ときは、
注意報・河川水位・台風公報が 1 日数回の粒度に落ちると承知しておく。

```bash
gh run list --workflow collect.yml -L 200 --json createdAt,event \
  -q '.[] | select(.event=="schedule") | .createdAt[0:10]' | sort | uniq -c   # 1 日の発火回数
```

## 10. 止まった記録

### 2026-09-29〜10-09(10 日)

予備と Actions が同じ分に同じファイルを commit し、予備の `git pull --rebase` が衝突。rebase 途中の detached HEAD が残り、
以後 723 回「main に居ないので見送る」(コード 1)。通知はコード 2 以上にしか無く、スタンプは Actions が生きている瞬間の見送りで
毎日付いたので、緑のまま気づけなかった。その間 1 日 4〜6 回の収集になった(注意報・河川水位・台風公報の欠測は埋められない)。
直したこと: 自分が残した rebase とコミットの後始末、3 時間続いたら通知。衝突した分は clone の
`backup/mac-fallback-2026-09-29` に残してある。

### 2026-12 前半〜12-23(約 2 週間)

収集の途中で終了信号を受け、書きかけのダム CSV と state 2 件が clone の作業ツリーに残った。「作業ツリーが汚れていれば、持ち主の作業かも
しれないので見送る」判定が、自分の残骸を持ち主の物とみなして見送り続けた。スタンプはやはり Actions の直後の見送りで付いていた。
直したこと(この版): 収集を clone 本体と切り離した(§1)。残骸は隔離して進む(§4)。取得の時刻と拒否は台帳に残す(§2)。
同時に取らないのは実行権で守る(§3)。判定は取得元ごとで、長く成功していない取得元があれば赤くする(§5)。
どの止まり方からも次の回で戻ることを `tests/test_cycle.py` で確かめている。

## 11. D1 への送信(予備側、2026-09-27 追加)

- 予備も、正(Actions)と同じ `python3 -m db.send data` で D1 に送る。予算(1 日の書き込み行数)は `state/d1-usage.json` がコミットされて共有されるので、両方が走っても合計で守られる。
- 資格情報は `~/.config/ph-hazards/d1.env`(`CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID` / `D1_DATABASE_ID`、`chmod 600`)。無ければ送らない。
- 途中で失敗しても、送れた分の manifest と使った行数は push する(Actions と同じ。次の回が続きから送る)。
- 正の GitHub の定期実行は数時間遅れることがあり、予備だけが動いている時間帯はサイトの D1 が古くなる。それを防ぐための追加。

### 書き出しのキャッシュ(`logs/export-cache/`)

送る SQL を作るとき、予備は変わっていないデータファイルの計算結果を使い回す(`db/cache.py`)。

- 場所は環境変数 `PH_HAZARDS_EXPORT_CACHE`。予備では `scripts/cycle.py` が clone の `logs/export-cache/` を渡す(一時の作業ツリーの外なので次の回も使える。git には入らない)。
- **Actions は使わない。** 永続ディスクが無いので毎回全部計算する。手元の `db.send` / `db.export` も、変数を渡さなければ全部計算する。
- 使うのは、元のファイルの中身・計算のコードと名寄せの辞書・Python の版・キャッシュ自身の sha256 が全部合うときだけ。
  合わない・壊れている・書けないときは、そのファイルだけ計算し直す。manifest とは無関係なので、manifest が戻っても進んでも食い違わない。
- 同じ注意報が 2 つのファイルにある、地震が別の月のファイルに入っている、のどちらかなら、その表は全件計算に戻る(結果は同じで、遅くなるだけ)。
- 怪しいときは消してよい: `rm -rf <予備の clone>/logs/export-cache`。次の送信が作り直す。

## 12. D1 の時刻とデータ本体をそろえる(2026-12-24 追加)

サイトの「○分前に確認」は D1 の `source_status`(取得元ごと)と `source_unit_status`(地域発表の地区 × 種類ごと)から出る。
以前は時刻を最初に送っていたので、本体の送信が途中で止まると、時刻だけ新しく中身は古い、が起き得た。

- 時刻は、その取得元の本体の表が**全部送れた後にだけ**送る。失敗・予算切れなら直前の確定した時刻が残る。過去分の地震の積み残しは待たない。
- 時刻の行は、D1 にある行より新しいか同じときだけ上書きする。遅れて着いた古い実行では戻らない。
- 本体の表には行ごとの時刻が無いので、同じ守り方はできない。代わりに (1) 送信は push が通った最新の木からしか行わない、
  (2) Mac と Actions は同時に動かない(§3)、(3) 実行権の期限を過ぎたら次の文を送らない、の 3 つで守る。
  残る隙は、期限の直前に送り出した 1 文が、次の実行の後に届いたときだけ。

### 本番の表を定期ジョブが作ることについて

`source_unit_status` の送信は、先頭で毎回 `CREATE TABLE IF NOT EXISTS` を流す。

- **よい点**: スキーマの当て忘れで、15 分ごとの送信が失敗し続けることが無い。表があれば何も起きない。
- **よくない点**: 本番のスキーマの変更が、人の作業でなく **main に入れた後の最初の送信**で起きる。
  作るのは新しい空の表 1 つだけで、既にある表・行・索引には触らない。形を変える変更(ALTER など)はここに書かない。
- つまり **main に入れることが、本番の D1 に表を作ることを意味する。** 入れる前に持ち主の承認を取る。

### 入れる(スキーマ → コード)

1. (基本)持ち主が表を作る: `db/schema.sql` の `source_unit_status` の CREATE 文を本番の D1 に流す。飛ばしても手順 3 で作られる。
2. 地域別ページを人が 5 つとも開き、発表の無い欄に「there is no … Issued」の文が出ているかを見る。
   空の欄があれば入れない(その地区が毎回 `unparseable` になる。`docs/sources/pagasa-regional.md`「判定」)。
3. main に入れて push。`scripts/cycle.py` も変わっている(送信に実行権の期限を渡す)ので、§6 のとおり予備の clone で `git pull --ff-only`。
   しなくても収集と送信は動くが、期限の守りが予備で効かない。
4. 次の回のログに `D1: source_unit_status:pagasa-regional 10 行 / 2 文` が出る。D1 で
   `SELECT unit, product, outcome, ok_at, item_count FROM source_unit_status` が 10 行、`ok_at` が `state` と同じ。
5. その日の `state/d1-usage.json` の増え方を見る(下の見積もり)。

### 止める・切り戻す

1. **送信を止める**(ほかの表には影響しない)。両方で止める:
   - Actions: リポジトリ変数 `gh variable set D1_UNIT_STATUS --body off`
   - 予備: `~/.config/ph-hazards/d1.env` に `D1_UNIT_STATUS=off` を足す
2. **行を消す**: `DELETE FROM source_unit_status;`。サイトは「未測定」に戻り、`source_status` だけで判定する。
   止めただけで行を残すと、45 分後からサイトがその地区を「確認が古い」と見る。
3. 表ごと消すなら `DROP TABLE source_unit_status;`。消した後にスイッチを戻せば、次に確認した回が表と 10 行を作り直す。
4. コードを戻すなら `git revert`。`state` の `units` は旧版が読まないだけで、残してよい。

時計の狂った実行が未来の時刻を書いてしまったときは、1 日より先の時刻なら次の回が自動で上書きする。

### 書き込みの見積もり

地区別の 10 行は `checked_at` が毎回変わるので毎回書かれ、1 回 10 行、15 分おきに全部動いて **1 日 960 行**(上限 5 万行の約 2%)。
索引の無い WITHOUT ROWID の表なので 1 行 = 1 の見込み。SQLite の変更行数で確かめた値で、D1 の `rows_written` では未確認。
取得元の時刻(`source_status`)は前から毎回書いていたので増えない。比べる相手: 2026-12-01〜08 の実績は 1 日 8,475〜28,240 行。

## 13. 発表の明細とシグナルの読み取り状態(2026-12-25 追加)

`advisory_details` と `cyclone_signal_status`(`db/export.py` の `LATE_TABLES`)は、取得元の時刻と地区別の記録の**後ろ**で送る。
失敗すればその回は赤くなるが、ほかの表と時刻はもう送れている(待つのは過去分の地震だけ)。
表は §12 と同じく最初の送信が自分で作る。つまり **main に入れることが、本番の D1 に 2 つの表を作ることを意味する。**
「行が無い = まだ読んでいない・分からない」が読み手との約束なので、遅れても止めても「なし」とは読まれない。

### 止める

ほかの表には影響しない。Actions(リポジトリ変数)と予備(`~/.config/ph-hazards/d1.env`)の両方で:
`D1_ADVISORY_DETAILS=off` / `D1_CYCLONE_SIGNAL_STATUS=off`。戻せば、止めていた間の分も次の回に送る。
止めても、既にある行は残る。

### マージを戻す(`git revert`)ときの注意

- `cyclone_signals` の 326 行(Rosal の分)は、**次の送信の回に D1 から消える**。前の版は番号の無い見出しを読めず、行を 0 と計算するため
  (この表は、計算し直して無くなった行を D1 からも消す)。戻した後の D1 では「行が無い」が「シグナルなし」に見えるので、サイト側も合わせて戻す。
- `advisory_details` と `cyclone_signal_status` は、前の版が知らない表なので**そのまま残る**(更新が止まる)。害は無く、残してよい。
- 2 つの表を手で `DROP TABLE` するなら、**`state/d1-manifest.json` の同じ名前の 2 つの鍵(`advisory_details`・`cyclone_signal_status`)も消して push する。**
  鍵が残ると、もう一度入れたときに「送信済み」と見なして過去の行を送らない(表が無いまま、または新しい行だけになる)。
- 過去の発表を埋めた後(`docs/sources/pagasa-regional.md`「過去の発表を埋める」)に戻しても、足した町の行は残る(追記だけの表なので消えない)。
- `state/pagasa-tcb.json` の `signals_unread_first` は、前の版が読まないだけで残してよい。

## 14. `big_quakes` の残りを消す(2026-12-25 追加)

PHIVOLCS の訂正で event_id(時刻 + 緯度経度)が変わると、`big_quakes` には訂正前の行が D1 に残っていた(消えた行を消す対象の表に入っていなかった)。
今は event_id の一覧が変わった回にだけ、行を入れた後で「一覧に無い行を消す」1 文を送る(`db/export.py` の `KEEP_ONLY`)。
manifest ではなく今の一覧に合わせるので、前から残っていた行も最初の回に消える。一覧の要約は manifest の `big_quakes._keys`。
手で掃除し直したいときは、この `_keys` だけを消して push すれば次の回がもう一度送る。一覧が空の回は何も消さない。
止めるスイッチは無い(戻すなら `git revert`。古い版は `_keys` を読まないだけ)。

## 15. 名寄せの直しで、過去の地震の変わった行だけを送る(2026-12-25 追加)

古い月の地震は、D1 に送った中身を月の要約(manifest の `earthquakes.months`)でしか覚えていない。`places/` の直しで 1 行でも変わると、
その月を丸ごと消して入れ直す(2026-12-25 の基準点の直しなら 31 か月・29,096 行、`rows_written` で 17 万以上)。
これを避けるため、**`db/eq_moved.json`(event_id → 直す前の `city_code`)** を直しと同じマージに入れる。

- 送る側(`db/export.py` の `_only_moved`)は、その行を前の値に戻した月の要約が manifest と**一致したときだけ**、変わった行だけを送る(DELETE なし)。
  一致しない月は、今までどおり月ごと入れ直す。推測で差分を送ることは無い。
- **直しを main に入れるのと同じマージに入れる。** 後から入れると、次の回が入れ直しを始めてしまう。
- 途中で失敗しても、manifest が進んでいない月だけが次の回に同じ形で出る。
- 入れ直しになった月があっても、送るのは新しいデータと時刻の後で、過去分は 1 日 5 万(上限 6 万 − 新しいデータの分 1 万)までで止まる。
  1 か月分(一番多い月で 5,563 行 = 約 3.4 万、DELETE の分は未計測)ならこの枠の中なので、止める仕組みは別に足していない。何十か月も入れ直すと、書き込みの多い日(実績の最大 28,240)は
  新しいデータが上限に当たり得る。だから大きな直しには必ずこのファイルを付ける。

### 済んだら消す

1. `git pull` の後 `python3 -m db.send data --dry-run`(何も送らない・書かない)。`earthquakes:<月> … (過去分)` の行が無ければ済んでいる
   (manifest の月の要約が、いまの計算と全部同じになった)。
2. `git rm db/eq_moved.json tests/test_eq_moved.py` で消して push する。コードはファイルが無くても動くので残す。

残っていても害は無い: 要約が同じ月は比べもしないので、2 回目からは何も送らない。次の直しのときは、中身を新しい物に入れ替える。
**次の回より前にマージを戻す(`git revert`)なら何も起きない。送った後に戻すと、前の版がその月を丸ごと入れ直す。**

## 16. 括弧の中の町の表 `cyclone_signal_parts`(2026-12-25 追加)

中身と `closed` の意味は `docs/sources/pagasa-tcb.md`「括弧の中の町」。

`cyclone_signals` に列を足さず、別の表にした。本番の表に列を足した前例が無く、`ALTER` は送信の中に書かない決まり(§12)で、
手で当てる前にコードが入ると `cyclone_signals` の送信が毎回失敗し、台風の時刻も進まなくなるため。別の表なら:

- `cyclone_signals` の 326 行の要約は変わらない(送り直さない)。
- 表は最初の送信が自分で作る(`LATE_TABLES`、§13 と同じ)。**main に入れることが、本番の D1 に表を 1 つ作ることを意味する。**入れる前に持ち主の承認を取る。
- 古いサイトはこの表を読まない。新しいサイトが先に出ても、表・行が無いのは「分からない」なので、今までの安全側の出し方のまま。

最初の送信は 36 行 / 2 文(Rosal の 16 公報)。索引の無い WITHOUT ROWID の表で、SQLite の変更行数は 36(D1 の `rows_written` では未確認)。
以後は、括弧のある公報 1 つにつき数行。§15 のような移行のファイルは要らない。

### 確かめる

次の回のログに `D1: cyclone_signal_parts 36 行 / 2 文`。D1 で `SELECT closed, COUNT(*) FROM cyclone_signal_parts GROUP BY closed` が 1 → 26、0 → 10
(後から公報が増えていればその分多い)。

### 止める・戻す

- 送信を止める: Actions の変数と予備の `d1.env` の両方で `D1_CYCLONE_SIGNAL_PARTS=off`。ある行は残る。
- `closed` を信用できなくなったら、止めてから `UPDATE cyclone_signal_parts SET closed = 0;`。サイトは「分からない」側に戻る。
- 送り直す・表を作り直すときは、`state/d1-manifest.json` の `cyclone_signal_parts` の鍵を消して push する(§13 と同じ注意。鍵が残ると過去の行を送らない)。
- `git revert` しても表と行は残る(更新が止まるだけ)。`cyclone_signals` には影響しない。
