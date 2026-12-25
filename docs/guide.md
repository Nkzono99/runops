# runops 使い方ガイド

runops で計算を進める流れを、場面ごとに説明します。人が打つコマンドは `runo init` だけで、
ほかはエージェント（Codex や Claude Code）に頼みます。各節では頼み方の例と、その裏で
エージェントが実行する `runo` コマンドを並べます。コマンドと設定の一覧は
[リファレンス](reference.md) にあります。

## 1. 始める

```bash
uv tool install runops
mkdir lunar-sheath && cd lunar-sheath
runo init
```

`runo init` は計算機の種類（site）と使う simulator を尋ねます。site はホスト名から推定するので、
京大スパコンのログインノードなら Enter で進めます。終わると次のものができています。

| できるもの | 役割 |
|---|---|
| `runops.toml` | site、simulator、launcher、整理のしきい値などの設定 |
| `cases/`、`runs/` | 入力テンプレートと、実行した run の置き場所 |
| `LOG.md`、`notes/` | 判断の記録と、再利用する知見の置き場所（[6 節](#6-記録を残す)） |
| `.venv/` | simulator の Python package（adapter と skill を含む） |
| `.git/`、`.gitignore` | 入力と記録の履歴。最初の commit まで `runo init` が作る（計算の出力と `.runops/` の cache は外す） |
| `AGENTS.md`、`CLAUDE.md`、`.agents/skills/`、`.claude/skills/` | エージェント向けの規則と skill |

この directory で Codex か Claude Code を起動し、調べたいことを話しかけてください。
エージェントは `AGENTS.md` と skill を読んで `runo` を使います。最初の依頼の例です。

> MPIEMSES3D で平板シースを計算したい。cookbook の例を元に case を作って。
> gr20001a に 800 並列、120 時間で。

## GRAND で投入する

`runo init --site grand` で PBS Professional 用の project を作れます。GRAND の
ログインノードでは `--site` を省略しても検出します。MPI の solver は既定の
`mpiexec` を使い、直列の solver は `[launchers.serial]` に `kind = "none"` を
設定して case の `launcher = "serial"` で選べます。

`[job].partition` に queue、`[job].group` または `[site].pbs_group` に課金 group を
設定します。コンパイラと MPI の module は solver に合わせ、`runo doctor` で
adapter、実行ファイル、PBS コマンドを確認します。`runo submit`、`runo sync`、
`runo cancel` はそれぞれ `qsub`、`qstat -xf`、`qdel` を使います。

## 手元の計算機で流す

Slurm の無い Linux の計算機や WSL では、`runo init --site local` で project を作ります。runops が job を投入順に
流し、`runops.toml` の `[site].local_cores` を超えないように待たせます。別に起動しておくものはありません。
`runo submit`、`runo sync`、`runo cancel`、`--dependency` の使い方は Slurm のときと同じです。

- MPI の solver は `[launchers.mpirun]` に `kind = "mpirun"` を設定し、case の `launcher = "mpirun"` で選びます。
- 計算機を再起動すると、実行中だった run は次の `runo sync` で `failed (LOST)` になります。待っていた run はその `sync` から
  再開します。
- WSL では、計算が残っている間は端末を閉じても止まらないように、runops が `wsl.exe` を裏で 1 つ動かします。Windows の
  sleep と再起動は止めないので、長い計算の前に電源と更新の設定を確かめてください。
- run の状態を更新できるのは、投入した計算機だけです。別の計算機に clone した project で `runo sync` をしても、その run は変わりません。
- agent を file の書き込みを制限した sandbox で動かすときは、`~/.local/state/runops/` への書き込みを許すか、`runo submit` を
  sandbox の外で実行します。sandbox の中で始めた runner は、sandbox と一緒に止まることがあります。

## 2. case と run の分け方

runops が扱う名詞は case、run、sweep の 3 つです。

| 名詞 | 中身 | 置き場所 |
|---|---|---|
| case | 再利用する入力テンプレート。`case.toml` と base 入力ファイル | `cases/<name>/` |
| run | 1 回の実行。入力を凍結し、状態を `manifest.toml` に持つ | `runs/<case>/<run_id>--<label>/` |
| sweep | 1 つの case から値を振って run をまとめて作る操作 | `runs/<case>/<sweep_label>/` |

**値を変えるだけなら case を増やさず、run で表します。** case を増やすのは、base 入力ファイルの
構造（境界の種類、粒子種の数など）が変わるときだけです。値ごとに case を作ると、
`flat_size_1x`、`flat_uv_off`、`flat_retry` のような case が増え、どれが何だったか追えなくなります。

| やりたいこと | 頼み方の例 | 裏のコマンド |
|---|---|---|
| 1 つの値を変えて試す | flat で wc を 0.147 にして 1 本作って | `runo new flat --set plasma.wc=0.147 --why "..."` |
| 前の run から少し変える | R20261015-0002 の nx だけ倍にして | `runo new --from R20261015-0002 --set tmgrid.nx=8000 --why "..."` |
| 値を振る | wc を 0, 0.147, 0.294 で振って | `runo sweep flat --set plasma.wc=0,0.147,0.294 --why "..."` |
| 構造が違う入力を作る | flat を元に、穴の空いた境界の case を作って | `runo case new hole --from flat` |
| 同じ入力を別の build で流す | flat を改造版の emses-dev で流す case を作って | `runo case new flat_dev --from flat --simulator emses-dev` |

run にコピーされるのは case 直下のファイルと `input/` の中身だけです。配置と付随する表のように
複数のファイルで構造が違うなら case を分け、値の違いは `--set` にします。

`--set` の key は base 入力の dotted key です（`plasma.wc`、配列なら `species.0.wp`）。
値は TOML のリテラルとして読まれます（`3`、`1.5e-6`、`true`、`[1, 2]`）。

どの run にも `--why`（その run で確かめたいこと）が付きます。エージェントには、依頼の中で
目的も伝えてください。後で `runo list` を見たとき、run を区別する手がかりになります。

作った run の `manifest.toml` と `input/` は変更しません。入力を直したいときは新しい run を作ります。
同じ入力の run が既にあると、作成時に警告が出ます。
`new --from` は元の run の params を引き継ぎますが、入力ファイルは今の case から作ります。
元の run を作った後に case の入力ファイルを直して値が変わると、作成時の警告に変わる key と値が並びます。
元の値のまま続けたいときは `--set` で指定します。

### 名前の付け方

名前は、系列と主な条件を見分けるためのものです。全条件は manifest と `input/` にあります。
系列で共通の条件は親 directory に、各点の違いは run の label に置きます。

> 直径 5 m、10 eV、400 km/s、光電子ありで深さ比 wh を 0〜4 で振って。名前は短く。

エージェントは `runo sweep ... --label d5m_T10eV_v400kms_pe --dest runs --names ptcond.boundaries=wh0,wh1,wh2,wh3,wh4`
のように作り、`runs/d5m_T10eV_v400kms_pe/R…--wh2` になります。`--names` は、配列のような長い値を
掃引するときに各値へ短い名前を付けます（入力には何も足しません）。

作った後で名前や置き場所を変えたいときは「R…〜R… を runs/pe にまとめて」と頼めば
`runo mv RUN... --dest runs/pe --why "..."` になります。`--label` で label も変えられます。
run id、入力、sweep の帰属、ノートはそのままで、移動元はノートに残ります。
投入中（submitted / running）の run は動かせません。

## 3. 試してから本計算

いきなり本計算を投げず、短い scratch run で動作を確かめてから投入する流れです。

> 100 step だけ smoke で試して。通ったら wc を 3 通りに振った候補を見せて。

エージェントは次の順に進めます。

1. `runo new flat --scratch --set ... --why "smoke"` で scratch run を作って投入する。
   scratch run は `runs/_scratch/` に置かれ、投入中・実行中のあいだだけ既定の `runo list` に出ます。
   `scratch_ttl_days`（既定 7 日）を過ぎると `runo tidy` の削除候補になります。
2. `runo sync` と `runo log RUN --err` で、起動直後に落ちていないか確かめる。
3. `runo sweep flat --set plasma.wc=0,0.147,0.294 --why "..."` で候補を表示する。
   この段階では何も作られません。表には候補ごとの値、label、合計の core-hours が出ます。
4. あなたが確認したら、`runo sweep ... --apply --submit` で run を作って投入する。

短い起動検査で確かめるのは、起動したことと物理設定が成り立っていることです。定常性、統計誤差、
数値収束は別に評価します。検査の script は project が持ち（runops は合否を判定しません）、
止める条件（異常終了、NaN、出力の欠損、台帳の不整合、物理条件の不成立）と警告（少数の逸脱、
cache miss、短い標本からの速度の外挿）を分け、項目ごとの判定・実測値・単位・閾値と script の版を
JSON に残します。配置が違えば、それぞれ短く起動を確かめます。

依頼の言葉が、エージェントに許す操作の範囲を決めます。

| 依頼の言葉 | エージェントがしてよいこと |
|---|---|
| 「作って」 | run の作成まで。投入はしない |
| 「流して」「投げて」 | 作成と投入 |
| 「試して」 | 短い scratch run の作成と投入。本計算は投げない |

投入、削除、整理、移行の前には、エージェントが対象の run、partition、資源量、core-hours を示して
確認を取ります。`runo` 自体も、複数 run の投入や削除の前に確認を求めます。

資源量（partition、walltime、並列数）は case の `[job]` に書きます。run ごとに変えるときは
「R… を 256 並列・72 時間で作り直して」と頼めば `runo new --from RUN --job processes=256 --job walltime=72:00:00`
になり、case は変えません。`--from` で作る run は元 run の資源を引き継ぎ、作成時に元 run との
params と資源の差分を表示します。1 回だけ partition を変えるなら「今回は gr20001b で投げて」と頼めば
`runo submit RUN --partition gr20001b` になります。

walltime は、同じ case・同じ資源で終わった run の実時間を元に決めます。`runo list --json` と
`runo status` は、各 run の `elapsed`（最新の実行の実時間）、`walltime`、使った割合を示します。
エージェントは「R… が 15:42 で終わったので 1.3〜1.5 倍の 24 時間」のように根拠の run を挙げて提案し、
似た run が無ければ見積もれないと伝えます。walltime 切れの run は `failed (TIMEOUT)` と表示されます。

## 4. 様子を見る

> 先週投げた run の状況を見て。失敗していたら原因をノートに残して。

| コマンド | 内容 |
|---|---|
| `runo sync` | 投入済み・実行中の run の状態を scheduler から更新する |
| `runo list` | 実行中、作成済み、直近 30 日、pin した run を表示する |
| `runo status RUN` | 1 つの run の状態（台帳から表示） |
| `runo log RUN --err` | 最新 job の stderr の末尾 |

`runo sync` は対象をまとめて問い合わせます。Slurm は `squeue` と `sacct` を最大 1 回ずつ、
PBS は `qstat -xf` を 1 回呼びます。local は手元の queue を読みます。

adapter が進捗に対応していれば（BEACH の batch、MPIEMSES3D の step）、`sync` のたびに時刻付きの
観測を残し、`runo list` / `status` に `62% 0.198 s/batch eta 3.1h` のように進み具合、直近 10 分の
速度、残り時間を出します。resume した run は `74% (38% of this job)` のように累積と今回の job の割合を並べ、
速度は再開点から数え、終わった run は終了時刻までで速度を出すので、
版を切り替えた前後の比較にそのまま使えます（`--json` の `progress`）。`sync` を重ねても進みが 1 時間以上
変わらない run には `stalled 6.7h` が付くので、Slurm では RUNNING でも止まっている run を見分けられます。
待機中の run は Slurm が示す理由付きで `submitted (QOSGrpCpuLimit)` のように表示されます。
前段の job に依存させた run が `submitted (DependencyNeverSatisfied: afterok:123)` なら、前段の job が
失敗して、この run は始まりません。
全 project を横断して見るときは `runo context --json` の `active`（全 active run）か `runo list --brief --json`
（`params` や note を省いた小さい JSON）を使います。

### 状態の決まり方

run の状態は `created → submitted → running → completed | failed | cancelled` と進みます。
`sync` は次の順で終わった run の状態を決めます。

1. scheduler が状態を返す job はその状態に従う。正常終了でも、adapter が出力を見て
   失敗と判断すれば `failed` にする。
2. scheduler の記録から消えた job は、job.sh が終了時に書く `submit/exit.<job_id>` を見る。
   exit code が 0 なら adapter の判定、0 以外なら `failed`。`module load` や `pre_commands` などの
   準備が失敗した job は program を起動せずに終わり、`failed` になる。
3. その記録も無ければ adapter の判定に従い、判定できなければ `failed`。

runops が知らない Slurm 状態の job は状態を変えず、`last_slurm_state` に状態名だけを残します。

### 長い job の見守り

本計算の投入は、Slurm が受け付けた時点で完了です。エージェントは job id を報告して止まります。
見守ってほしいときは、そう頼んでください。

> 投げたら、最初にちゃんと動き出したかだけ見て。

エージェントは起動直後に 1 回確認し、その後は予定の終了時刻のあたりで確認します。
`tail -f` や短い間隔での状態確認の繰り返しはしません。期限が来ても、エージェントが自分の判断で
キャンセルや再投入をすることはありません。

### 失敗したとき

| 状況 | 頼み方の例 | 裏のコマンド |
|---|---|---|
| 原因を調べる | R20261016-0003 が落ちた理由を調べて | `runo log RUN --err`、`runo note RUN "..."` |
| 一時的な障害で、同じ入力で流し直す | 同じ入力でもう一度投げて | `runo retry RUN`、`runo submit RUN` |
| 入力を直して流し直す | dt を半分にして作り直して | `runo new --from RUN --set ... --why "..."` |
| 止める | R20261016-0004 を止めて | `runo cancel RUN`（直すために止めるときは `--why`） |

`retry` は `failed` / `cancelled` の run を `created` に戻し、試行回数を 1 つ増やします。
`work/` は消しません。

「消えたジョブを再投入して」「全部止めて」のように範囲を言わない依頼は、エージェントを起動した
project の run だけが対象です。同じアカウントの別 project のジョブや runops 外のジョブは、
`squeue` に見えていても対象にせず、該当する run が無ければそう伝えます。別 project の run も
扱いたいときは、その project か run を名指ししてください。
入力を直すために止めた run は `runo cancel RUN --why "..."` で理由を残すと、別のセッションが
「消えたジョブ」として再投入しません（`retry` が理由を示して確認を取ります）。

simulator の adapter が入力の検査を持つ場合（例: 物理量と換算済みの値の食い違い）、問題のある run は
作成時に警告が出て、`runo submit` が投入を拒否します。入力は作成後に変えないので、上の表の
「入力を直して流し直す」と同じく作り直し、元の run は消します。検査そのものが誤っていると分かった
ときだけ、`runo submit RUN --force` で投入します。

## 5. 続きを流す

> R20261015-0003 の続きを 2 倍の step で。

`runo new --from RUN --continue` で、終わった run の出力から再開する run を作ります。
`--from` で作る run は元 run と同じ directory に置かれるので、同じ計算の継続は 1 つの directory に並びます。
再開の方法は simulator ごとに違い、adapter が対応している場合だけ使えます
（MPIEMSES3D、BEACH、GRAIN の adapter が対応しています）。新しい run は元の run を `parent_run` として記録し、
継続であることを `continued` に残します。step 数のような、計算を先へ延ばすだけの key 以外も変えると、
変えた key が警告に出て `continue_extra` に残ります（hubops の auto などが、継続かどうかの判定に使います）。

前の job が終わるのを待って投入したいときは、「R20261016-0005 が成功したら投げて」と頼めば
`runo submit RUN --afterok <job_id>` になります。成否にかかわらず終わったら始めるなら
`--dependency afterany:<job_id>`、複数の条件なら `--dependency afterok:123,afterany:456` です。
依存先は attempt の記録に残り、`runo status` で読めます。

## 6. 解析して記録を残す

記録の置き場所は 3 つに決まっています。

| 何を | どこに | 頼み方の例 |
|---|---|---|
| 1 つの run についての観察 | `runo note RUN "..."`（manifest に日時付きで残る）か run の `notes.md` | この run は 3 万 step で電位が飽和した、とメモして |
| 複数の run をまたぐ結論と次の判断 | `LOG.md` に日付見出しで追記 | 今日の scan の結論を LOG にまとめて |
| 再利用する式、手法、落とし穴 | `notes/<topic>.md`（1 topic 1 file） | Debye 長の見積もり方を notes に残して |

次の実験でも使う定義や手法は、その topic のノートに追記します。たとえば「平均速度」なら、
どの粒子を対象に、どの時間幅で、どう重み付けしたかを書き、根拠となる解析 README と集計表に
ノートから相対リンクを張ります。次に同じ量を比べるときは、エージェントがその条件を確認します。
通常の Markdown で書けます。機械可読の出典も残したいときは、ノートの先頭に YAML の
`type`（例 `Metric`）と `sources` を置き、各項目の `resource` に相対パスか URL を書きます。
新規 project の `notes/README.md` に記入例があります。[Open Knowledge Format 仕様](https://github.com/open-knowledge-format/open-knowledge-format/blob/main/SPEC.md)

調査の詳細と図・スクリプトは、結果が依存する run の範囲に合わせてまとめます。

> この系列の速度を比較して。図とスクリプト、調査メモを系列の `_analysis/` にまとめて。

| 依存する範囲 | 置き場所 |
|---|---|
| 1 run | `<run_dir>/analysis/`（必要なら topic を切る） |
| 1 系列・sweep | `runs/<group>/_analysis/<topic>/` |
| 複数系列・case、project 全体 | `analysis/<topic>/` |
| 共通コードとそのテスト | `analysis/lib/` |

group は run が並ぶ directory です。登録や新しい ID は要りません。
topic は `speed-by-version` のように問いの内容で名付け、同じ問いをやり直すときは
同じ directory の結果を更新し、README に日付付きで追記します。

```text
<topic>/
  README.md   問い・対象 run id と path・方法・結果・制約
  scripts/    Python と sbatch
  out/        図、JSON、CSV、HTML
  logs/       解析 job の stdout/stderr（Git 管理外）
```

エージェントは `runops-analyze` skill を使い、調査の README と、そこへのリンクを含む
`LOG.md` の判断を更新します。
比較の結果を人に見せるレポートを頼むと（「この 3 条件を比較してレポートにまとめて」）、
エージェントは skill 同梱の執筆ガイドと例に沿って、問いと結論、条件を同じ尺度で並べた図、
図の読み方と結果の意味、再現情報の順に書きます。README.md と、図を埋め込んで単体で
読める `report.html` の両方ができます。
解析の追加依存は `.runops/analysis-env/` に置き、重い読み込みや作図はサイトの規則に従って
計算ノードで実行します。run の作成・投入・取消・再試行は `runo` が行い、run の外の job（入力の照合、
cache の準備、出力の検査、解析）は project 内の script をエージェントが `sbatch` します。対象 run、目的、
job id、資源、依存、結果の場所は調査の README に残ります。run がそうした job の完了を待つときは
`runo submit RUN --dependency afterok:<job_id>` で結び、依存先は run の記録に残ります。sbatch は調査 directory から投入し、事前に `logs/` を作って
`#SBATCH -o logs/%x.%j.out` と `#SBATCH -e logs/%x.%j.err` を指定します。
既存 project のファイルは自動で移動しません。整理を頼むと、移動前に一覧を提示します。

`runo context` は `LOG.md` の末尾、`notes/` の file 名、現用 group の
`_analysis/*/README.md` がある topic 名を表示します。エージェントは作業の始めに
これを読むので、前回の続きから話を始められます。

## 7. 整理する

run は消さなくても `runo list` が古いものを隠しますが、directory とディスクは増えていきます。

> 古い run を整理して。消すものと archive するものを先に見せて。

`runo tidy` は候補を表示するだけで、何も変更しません。

| 種類 | 条件 | 処理 |
|---|---|---|
| `expired-scratch` | 期限切れの scratch run（archive したものは除く） | 削除 |
| `stale-failed` | 30 日より古い failed / cancelled で、`why` もノートも無い | 削除 |
| `old-completed` | 90 日より古い completed | archive |
| `analysis-logs` | 30 日より古い解析 job の log（各 job 名の最新組は保持） | log のみ削除 |
| `orphan-job` | 投入済みなのに Slurm が知らない | `sync` で状態を確定 |
| `unused-build` | archive していない run と pin した run が使わず、simulator の現在の build でもない build cache | 削除 |

候補を確認したら `runo tidy --apply` で実行します。archive は `runs/_archive/` への移動で、
run id で引き続き見つかり、`runo restore` で戻せます。

### 置き換えた系列を片付ける

不備を直して新しい系列を作り直すと、エージェントは旧系列がまだ要るかを尋ねます。要らなければ

> 旧系列は不要。新系列で置き換えたと記録して archive して。

で `runo archive runs/<case>/<旧系列> --superseded-by runs/<case>/<新系列> --why "..."` になります。
系列の directory を渡すと、対象の run を先に表示し、投入中・実行中の run と pin した run は
除きます。投入前の run（created）も `--superseded-by` を付けたときは archive でき、`runo restore` で戻せます。各旧 run の `superseded_by` には、その run から `--from` で作った新 run（無ければ新系列の全 run）が
記録され、理由はノートに残ります。比較用に派生しただけの run は置き換えとは扱わないので、
旧系列が不要かどうかは毎回確かめます。

directory 指定で group の全 run を archive すると、その `_analysis/` も同じ相対 path で
移動します。run が残る group の解析は元の場所に残り、移動先に既存の解析があれば、run を
動かす前に停止します。`archive RUN...` と `restore RUN` は run だけを移動します。

解析 log だけの整理は「古い解析 log を整理して」で `runo tidy --only analysis-logs` に
なります。各 `logs/` の `*.<jobid>.out/err` を組で比較し、job 名ごとに最新の組を残します。
片方が新しければ両方とも残し、README、script、結果は削除しません。

論文の図に使う run や基準にする run は pin しておくと、`list` に常に表示され、`tidy` や `delete`
の対象になりません。

> R20261015-0002 は図 3 の基準なので残しておいて。

終わった run の出力が大きいときは、「R20261015-0002 の work を片付けて」と頼めば
`runo tidy --purge-work RUN` で `work/` の中身を消します。adapter が指定するファイル
（要約やログなど）は残ります。adapter を読み込めないときは、何も消さずにエラーになります。

日数のしきい値は `runops.toml` の `[defaults]` にあります。「この project では failed は
14 日で消していい」と頼めば、エージェントが書き換えます。

## 8. simulator を足す、更新する

| やりたいこと | 頼み方の例 | 裏のコマンド |
|---|---|---|
| 状態を点検する | runops の環境を点検して | `runo doctor` |
| package の simulator を足す | BEACH も使えるようにして | [索引](https://github.com/Nkzono99/runops-index/blob/main/INDEX.md)の package を `runops.toml` に追記、`runo update -y` |
| 手元で改造した版を足す | ~/BEACH-dev をビルドして、別の simulator として登録して | `resolver_mode = "local_source"`、`runo build NAME` |
| 自作プログラムを使う | ./run.sh を simulator として登録して | `adapter = "generic"`、`command = "./run.sh"` |
| 更新する | runops と simulator を最新にして | `uv tool upgrade runops`、`runo update -y` |

`runo update` は simulator package を更新し、package に同梱された skill を配置し直します。
runops を更新した後、project の skill が古いままだと `runo context` が警告を出すので、「skill を更新して」と頼んでください。
`AGENTS.md` は `<!-- runops:begin -->` から `<!-- runops:end -->` までだけを書き換えるので、
その外に書いた project 固有の規則は残ります。

`local_source` の simulator は、source の commit と `build_command`（dirty なら未追跡を含む
ファイルの内容も）ごとに `.runops/build/<sim>-<commit>-<hash>/` へ build し、run の manifest に commit と executable の hash を記録します。後から「この run は
どの版で計算したか」を確かめられます。

simulator 用の adapter を自分で書く方法は [adapter ガイド](adapter.md) にあります。

## 9. v1 の project から移る

v1 の project（`simulators.toml` がある）では、この版の `runo` は止まり、移行の方法を示します。
移行の command `runo migrate-v1` は runops 2.8 にあります。「この project を runops 2.8 で移行して」と頼むと、
エージェントは `uvx --from runops==2.8.0 runo migrate-v1 --dry-run` で変換計画を見せ、確認後に変換します。
v1 の設定と manifest は `.runops/v1-backup/` と `manifest.v1.toml` に残り、run directory は動きません。
変換後はこの版でそのまま使えます。実運用中の project は、先にコピーで試すよう頼むと安全です。

## 10. よくあるつまずき

- **KUDPC のログインノード**: `runo` の操作自体はログインノードで実行できます。simulator の
  build や重い解析は計算ノードで行います。エージェントには KUDPC 用の plugin の規則に従わせてください。
- **`runo` が project を見つけない**: `runo` は現在の directory から上に向かって `runops.toml` を
  探します。project の外で実行すると exit code 2 で止まります。
- **run directory を動かした**: `runs/` の下なら自由に移動して構いません。run id で見つかります。
  `runs/` の外に出した run は扱えません。
- **確認を求められて止まる**: 端末以外から `runo` を実行すると確認の入力ができないため、
  `-y` が無い破壊的な操作はエラーになります。エージェントはあなたの確認を取ってから `-y` を付けます。
- **skill が古い**: runops や simulator を更新した後は `runo doctor` が skill の更新を提案します。
  「skill を更新して」と頼めば `runo update --skills-only` を実行します。
