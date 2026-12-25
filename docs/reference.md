# runops リファレンス

`runops.toml`、`case.toml`、`manifest.toml` の field と、全 command の動作です。
設計の背景は [SPEC.md](../SPEC.md) にあります。

## runops.toml

project root にあり、`runo` はここを上方向に探して project を特定します。
run を対象にする command はこの project の `runs/` 配下だけを扱い、別 project の run directory や
directory を path で渡すとエラーになります。run id は project ごとなので、同じ id が
別 project にあっても cwd の project の run を指します。

```toml
schema = 2

[project]
name = "lunar-sheath"

[site]
name = "kudpc"
resource_style = "rsc"            # "standard" | "rsc"
modules = ["intel/2023.2", "intelmpi/2023.2"]
stdout = "stdout.%J.log"          # 省略時は work/%j.out
stderr = "stderr.%J.log"          # 省略時は work/%j.err
extra_sbatch = []
setup_commands = []

[site.env]
OMP_PROC_BIND = "spread"

[simulators.emses]
adapter = "emses"                 # adapter 名（entry point / adapters/<name>.py / generic）
package = "MPIEMSES3D @ git+https://github.com/CS12-Laboratory/MPIEMSES3D.git"  # 省略時は adapter の pip_packages()
executable = "mpiemses3D"
resolver_mode = "package"         # package | local_executable | local_source
modules = ["hdf5/1.12.2_intel-2023.2-impi"]

[simulators.beach_patched]        # 同じ adapter を複数の build で使い分けてよい
adapter = "beach"
resolver_mode = "local_source"
source_repo = "../BEACH"
build_command = "./build.sh"
executable = "build/bin/beach"    # build directory からの相対 path

[launchers.srun]
kind = "srun"                     # srun | mpirun | mpiexec | none
use_slurm_ntasks = true
args = ""
modules = []

[defaults]
launcher = "srun"
scratch_ttl_days = 7              # scratch run の期限（日）
list_since_days = 30              # runo list が既定で表示する期間（日）
tidy_failed_days = 30             # why もノートも無い failed / cancelled を削除候補にするまで（日）
tidy_archive_days = 90            # completed を archive 候補にするまで（日）
label_max_length = 48             # run 名の自動ラベルの最大文字数（8 以上）
```

| resolver_mode | executable の解決 |
|---|---|
| `package` | `.venv/bin/<executable>`、無ければ PATH |
| `local_executable` | 絶対 path、project 相対 path、PATH の順 |
| `local_source` | `source_repo` の HEAD を `.runops/build/<sim>-<commit>-<hash>/` にコピーし `build_command` を実行。`<hash>` は `build_command` と、dirty なら未追跡を含む全ファイルの内容から作る（dirty なら `-dirty` も付く） |

module は site、launcher、simulator、case の順に結合されます。`generic` adapter では
`command`（`{executable}` を置換）と `success_marker`（`work/` 内の完了 marker）も使えます。
未知の key は warning を出して無視します。

GRAND の設定は `runo init --site grand` で生成できます。`[site].scheduler` は
`slurm`（既定）、`pbs`、`local` のどれかです。GRAND は `pbs`、`resource_style = "standard"`、既定 launcher
`mpiexec`、`purge_modules = true` です。読み込む module は simulator ごとに指定できます。
`[site].pbs_group` は既定の PBS group、`extra_pbs` は追加 directive です。
PBS の既定ログは `work/stdout.<job_id>.log` と `work/stderr.<job_id>.log` です。
`stdout` または `stderr` を設定すると、その値を PBS の `-o` または `-e` に渡します。

`scheduler = "local"` は、Slurm も PBS も無い Linux の計算機（WSL を含む）で runops 自身が job を順に流します
（`runo init --site local`）。`[site].local_cores` は同時に使うコア数の上限で、その計算機で動く全 project の job を
合わせて数えます。省略時は論理 CPU 数の半分です。変えた値は、その後に投入した job から効きます。
queue とその記録（`runner.log`）は `~/.local/state/runops/local/` にあり、`RUNOPS_LOCAL_DIR` で変えられます。
ログの名前は PBS と同じで、`stdout` と `stderr` の設定は使いません。

## case.toml

`cases/<name>/case.toml` と、同じ directory の base 入力ファイルで case になります。
`cases/<name>/input/` の中身も run の `input/` にコピーされます。それ以外の directory はコピーされず、
`runo new` / `runo sweep` がその名前を 1 行で示します。

```toml
[case]
name = "flat"
simulator = "emses"
launcher = "srun"                 # 省略時は defaults.launcher
description = "平板シース"
tags = ["sheath"]

[job]
partition = "gr20001a"
walltime = "120:00:00"            # [D-]H:MM:SS
nodes = 1                         # standard: nodes / ntasks / cpus_per_task
ntasks = 800
# processes = 1                   # rsc: --rsc p=processes:t=threads:c=cores
# threads = 112
# cores = 112
# qos, memory, gpus, job_name, extra_sbatch, pre_commands, post_commands, modules

[params]
"tmgrid.nx" = 4000                # dotted key で base 入力を上書き

[naming.aliases]
"plasma.phiz" = "angle"           # 自動 label の短縮名
```

dotted key は `a.b`、配列要素は `species.0.wp` または `species[0].wp` です。
値の違いは case を増やさず、`runo new --set` や `runo sweep` で run として表します。

PBS では `partition` が queue、`group` が `group_list` です。`nodes`、`sockets`、
`mpiprocs`（node あたり）、`ompthreads`（rank あたり）を `#PBS -l select` に使います。
`ntasks` または `processes` は総 rank 数で、指定時は `nodes * mpiprocs` と一致させます。
`cpus_per_task` または `threads` でも rank あたりの thread 数を指定できます。
`gpus` は node あたりの GPU 数で、`sockets` と併用できません。`memory` は node あたりです。
PBS の追加 directive は `extra_pbs` に入れます。`--group` は投入時に group を上書きできます。

local では、`ntasks`（または `processes`）× `cpus_per_task`（または `cores`、`threads`）を job のコア数として数えます。
`walltime` を超えた job は止めます。`memory`、`partition`、`qos`、`extra_sbatch` は使わず、`gpus` と 2 以上の `nodes` は
エラーになります。

## manifest.toml

runops だけが書きます。手で編集しないでください。主な field は次の通りです。

| section | field |
|---|---|
| `[run]` | `id`、`label`、`status`、`created_at`、`why`、`scratch`、`expires_at`、`pinned`、`tags`、`status_before_archive`、`superseded_by`（置き換え先の run id） |
| `[path]` | `run_dir`（project 相対）、`archived_from`、`archived_at` |
| `[origin]` | `case`、`sweep`、`parent_run`、`created_by`、`case_input_hash`、`continued`（`--continue` で作ったか。2.13 より前の run には無く、`list --json` では null）。`--continue` の run は `continue_extra`（adapter の `continuation_keys` 以外で親から変えた key。case の入力変更も含む） |
| `[simulator]` | `name`、`adapter`、`adapter_source`、`adapter_version`、`executable`、`resolver_mode`、`package_version`、`exe_hash`、`git_commit`、`git_dirty`、`build_dir` |
| `[job]` | case の `[job]` に加え `scheduler`、`job_id`、`attempt`、`submitted_at`、`finished_at`、`last_slurm_state`（PBS は `last_pbs_state`、local は `last_local_state`）、`exit_code`、待機中の理由 `pending_reason`、`[[job.attempts]]`（attempt ごとの `scheduler`、`slurm_state`・`pbs_state`・`local_state` のどれか、`job_id`、local の job を持つ計算機 `host`、`started_at`、`exit_code`、`exe_hash`、`elapsed`、`cancel --why` の `cancel_reason`、投入時の依存指定 `dependency`、`runo sync` が付ける `progress`（§進捗）） |
| `[params]` | case の params に `--set` を適用した最終値 |
| `[variation]` | `changed_keys`、`job_changed_keys`（case の `[job]` と違う key） |
| `[identity]` | `input_hash` |
| `[storage]` | `work_purged_at` |
| `[[notes]]` | `at`、`by`、`text` |

状態は `created → submitted → running → completed | failed | cancelled` と進み、
終了した run は `archived` にできます。`sync` は Slurm が COMPLETED でも adapter が
失敗と判定すれば `failed` にします。job.sh は終了時に `submit/exit.<job_id>`（exit code、
開始・終了時刻、`stage`）を書くので、Slurm の会計から消えた job もこの file で completed / failed が
決まります。`module load`、`cd`、`setup_commands`、`pre_commands` などの準備が失敗すると、job.sh は
program を起動せずに終わり、`stage = "setup"` と exit code を記録します。
`sync` と `tidy` は対象 run の job id をまとめて 1 回の `squeue` と `sacct` で
問い合わせます。PBS job は `qstat -xf` でまとめて問い合わせます。既知の状態に対応しない job
は状態を維持し、`last_slurm_state` または `last_pbs_state` に scheduler の応答を記録します。

`submit` は executable を hash し直して attempt に記録し、作成時と違えば警告します。
`new` と `sweep --apply` は同じ入力（`input_hash`）の run が既にあれば警告します。
`new --from RUN` は、元の run を作った後に case の入力ファイルが変わり、そのために入力の値が
元の run と違うとき、違う key と値を警告に並べます（入力は今の case から作るため）。TOML 以外の
入力は file 名だけを示します。`--set` した key と、adapter が `--continue` のために書いた key は
並べません。どれも作成や投入は拒否しません。

adapter が入力検査（`check_inputs`）を持つ場合、`new` と `sweep --apply` はその問題を警告に出し、
`submit` は問題のある run を投入しません。入力は作成後に変えないので、case か `--set` を直した run を
作り直して元の run は消します。検査そのものが誤っているときだけ `runo submit --force` で投入します。
`new --from RUN --continue` は、継続で変えてよい key（adapter の `continuation_keys`）以外を親から
変えたとき（case の入力ファイルの変更も含む）、その key を警告に並べて `origin.continue_extra` に残します。

一括投入で一部の run が受理されなかったときは、`submitted 2; not submitted 1 (still created): R…` の
要約が出ます。created のままの run だけを `runo submit` し直せば足ります（受理済みの run は created でないので
拒否されます）。投入コマンドが 120 秒応答しなかった run は `unknown`（受理不明）です。
再投入の前に `squeue` または `qstat` で job 名（既定は run id）を確かめます。

`submit`、`cancel`、`retry`、`sync` は lock の中で manifest を読み直してから更新します。
同じ run を 2 回指定しても、複数のエージェントが同時に投入しても投入コマンドは 1 回です。
run id は削除後も再利用しません。`--dest` に既存 run の中は指定できません。

## command

`list --json` と `status --json` は、walltime の根拠として `walltime`、最新 attempt の `elapsed`、
`walltime_used`（elapsed / walltime）、scheduler の状態も返します。Slurm では `slurm_state`、
PBS では `pbs_state`、local では `local_state` に状態が入ります。adapter が `progress()` を持てば
`progress`（`done`、`total`、`unit`、`fraction`、`rate_recent_per_hour`、`rate_attempt_per_hour`、
`eta_hours`、`last_change_at`、`stalled_hours`、再開した run では今回の区間の割合 `attempt_fraction`）も返し、
表の `progress` 列に `62% 0.198 s/batch eta 3.1h` と出します。再開した run は `74% (38% of this job)` のように
累積と今回の job の割合を並べます。
`sync` の観測で `done` が 1 時間以上増えていなければ `stalled 6.7h` が付きます（観測は `sync` のときだけ）。表では `TIMEOUT` などを
`failed (TIMEOUT)` と示します。待機中の run は、`sync` が squeue から読んだ理由を `pending_reason` に持ち、
表では `submitted (QOSGrpCpuLimit)` と出ます。理由が `Dependency` で始まるときは投入時の依存指定
（JSON の `dependency`）も並べ、`submitted (DependencyNeverSatisfied: afterok:123)` となります。

表は、出力が端末でなく `COLUMNS` も無いとき（pipe やエージェントの shell）、cell を切らずに出します。
端末では、または `COLUMNS` を指定すれば、その幅に収めます。

全 command は `--help` で option を確認できます。`runo --help` は command を「Create and submit」
「Monitor」「Organize」「Project maintenance」の 4 つに分けて示します。`RUN` には run id、run directory、
または directory 名の一意な部分文字列を渡せます。

| command | 動作 |
|---|---|
| `runo context [--json]` | agent 向けの現在地。全 active run（`active`、`--brief` と同じ形）、直近 5 run、現用 group の解析 topic 名（JSON の `group_analysis` は group path → topic 名一覧） |
| `runo case new NAME [-s SIM] [--from CASE]` / `runo case list` | case の作成と一覧。`--from` は複製で、`-s` があれば複製の simulator を替える。作成後に有効な simulator を表示 |
| `runo new CASE [--why] [--label] [--set k=v]... [--job k=v]... [--tag] [--scratch] [--dest DIR] [--submit] [--json]` | run を 1 つ作る。`--job` はこの run の `[job]` の値 |
| `runo new --from RUN [--set k=v]... [--job k=v]... [--job-from-case] [--continue]` | 既存 run の params と `[job]` から派生（`--job-from-case` で `[job]` は case から）。置き場所の既定は元 run と同じ directory。`--continue` は adapter の restart 対応が必要 |
| `runo sweep CASE --set k=v1,v2 ... [--names k=n1,n2...] [--job k=v]... [--label] [--dest DIR] [--limit N] [--apply] [--submit] [--json]` | 直積の候補表示。`--apply` で作成。`--names` は各値の短い label、`--dest` は sweep directory の親 |
| `runo submit RUN... [-p P] [--qos Q] [--group G] [--afterok JOB \| --dependency SPEC] [--force] [--json]` / `runo submit --all [DIR] [--force] [-y]` | job.sh を生成して `sbatch` または `qsub`。adapter の入力検査（`check_inputs`）が問題を返した run は投入せず、`--force` のときだけ warning を出して投入する（`new` / `sweep` / `retry` の `--submit` には無い）。PBS の `--dependency` は `afterok:123.sjms` のような完全な job id を受け付ける。`--dependency` は `afterany:123,afterok:456` のような Slurm の依存指定（種類名と job id だけ。`?` 区切りは「いずれか」、`singleton` も可）。`--afterok J` は `--dependency afterok:J` の略で、両方は指定できない。依存は attempt の `dependency` に残る。1 run が失敗しても残りを投入し、最後に未投入の run を要約して exit code 1（`new` / `sweep` / `retry` の `--submit` も同じ）。`--json` は run ごとの `id`、`job_id`、`result`（`submitted` / `not_submitted` / `unknown`）、`status`、`error` |
| `runo cancel RUN... [--why TEXT] [-y]` / `runo retry RUN [--submit] [-y]` | scancel（`--why` は note に残る）/ failed・cancelled を created に戻す（理由付きで cancel された run は確認を取る） |
| `runo status [RUN...] [--brief]` / `runo sync [RUN...]` / `runo log RUN [--err] [-n N] [-f]` | 状態表示 / scheduler から更新 / log 表示 |
| `runo list [PATH] [--all] [--since 30d] [--case] [--sweep] [--status] [--tag] [--scratch] [--archived] [--brief] [--json]` | run 一覧。`--brief` は `params`、`why`、note を省く（表では note / why 列） |
| `runo note RUN [TEXT]` / `runo pin RUN [--off] [--reason]` | ノート追記・表示 / pin |
| `runo mv RUN... [--dest DIR] [--label L] [--why TEXT]` | `runs/` 配下で改名・移動。id、入力、sweep、ノートは保つ。submitted / running と archived は不可。全対象を検査してから移し、1 件でも不可なら何も動かさない |
| `runo archive RUN\|DIR... [--superseded-by RUN\|DIR --why TEXT]` / `runo archive --older-than 90d` / `runo restore RUN` | `runs/_archive/` へ移動 / 戻す。対象は created と終了した run。移動前に全対象を検査し、対象外の RUN があれば何も動かさない。DIR は配下の run（系列）で、submitted / running と pinned を除き、created は `--superseded-by` のときだけ含めて表示する。`--superseded-by` は置き換え先（その run から `--from` で派生した run、無ければ指定した全 run）を `superseded_by` に記録し、`--why` をノートに残す |
| `runo delete RUN... [-y]` | created・failed・cancelled・scratch の run を削除 |
| `runo tidy [--apply] [--only KIND] [--older-than AGE] [--purge-work RUN...]` | 整理候補の表示と実行 |

project の保守（設定、package、build）:

| command | 動作 |
|---|---|
| `runo init [SIM...] [--site kudpc\|grand\|local\|standard] [--no-install] [--no-git] [-y]` | project を作る。git repository の外なら `git init` して最初の commit を作る（`--no-git` で行わない）。`SIM` は `emses` や `name=package-spec`。package と実行ファイル名は [simulator の索引](https://github.com/Nkzono99/runops-index)から読む（`RUNOPS_INDEX` で別の索引や手元の checkout を指せる）。索引で package が実行ファイルを含まない simulator（EMSES、GRAIN、DRIFT）は `resolver_mode = "local_executable"` になり、build した実行ファイルを指定するよう案内が出る。端末から引数なしで実行すると site と simulator を尋ねる。`--site` の既定はホスト名から推定（KUDPC は `kudpc`、GRAND は `grand`） |
| `runo doctor [--json]` | 設定、adapter の解決経路、`.venv` に無い package、executable、sbatch、skill の鮮度とリンク切れを点検 |
| `runo update [--skills-only] [-y]` | simulator package を更新し skill と AGENTS.md の管理 block を再生成。`package` を指定した simulator でも、adapter の `pip_packages()` にある他の package（emses の emout など）が `.venv` に無ければ入れる |
| `runo build SIM [--force]` | `local_source` の simulator を build |

`list` は既定で active、created、直近 `list_since_days` 日、pinned の run を表示し、
archived と scratch は表示しません。ただし submitted / running の scratch run は表示します（`--status` で絞ったときも）。

`archive DIR` が group 配下の全 run を移すときは、group の `_analysis/` も同じ相対 path で
移動します。run が残る group の解析は残し、移動先が存在すれば全 run の移動前に拒否します。
`archive RUN...` / `--older-than` と `restore RUN` は group の解析を移動しません。

`tidy` の候補は次の 6 種類です。

| kind | 条件 | 動作 |
|---|---|---|
| `expired-scratch` | 期限切れの scratch run（archived は除く） | delete |
| `stale-failed` | `tidy_failed_days`（既定 30）日より古い failed / cancelled で、why も note も無い | delete |
| `old-completed` | `tidy_archive_days`（既定 90）日より古い completed | archive |
| `orphan-job` | scheduler の履歴に無い submitted / running | sync |
| `unused-build` | 非 archived run と pinned run（archived を含む）が参照せず、simulator の現在の build でもない `.runops/build/*`。理由に参照する archived run の数を示す | delete |
| `analysis-logs` | `tidy_failed_days` より古い解析 log。各 log directory・job 名の最新組は保持 | log のみ delete |

日数は `runops.toml` の `[defaults]` で変えられます。`--older-than 14d` のように指定すると、
その回だけ両方の日数をその値で置き換えます。pinned の run は `tidy` と `delete` の対象になりません。
`--purge-work` は adapter を読み込めないと何も消さずにエラーにします。

`analysis-logs` は project の `analysis/`、group の `_analysis/`、run の `analysis/` 配下の
`logs/*.<jobid>.out/err`（topic の下も含む）に限定します。組の新しい方の更新時刻で年齢を判定し、
最新組を残します。同時刻なら job id が大きい組を最新とします。片方だけの log も同じ扱いです。
archived / pinned / submitted / running run の解析と symlink は対象外で、適用直前にも条件を
確認します。`--json` の解析 log 候補は `files`（削除する project 相対 path）と `cutoff`
（ISO 日時）も持ちます。確認後に条件が変われば削除せず、再度 tidy を実行するよう案内します。

exit code は 0 が成功、1 が実行時エラー（sbatch 失敗など）、2 が使い方や設定のエラーです。
