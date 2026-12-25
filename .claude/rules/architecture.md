# アーキテクチャ（runops v2）

正本は `SPEC.md`。ここには実装時に守る境界だけを書く。

## 層

```text
cli.py  ──>  ops/*  ──>  config / project / manifest / case / runtime / jobgen / launchers /
                    │    slurm / pbs / local / simindex / util / errors
                    └─>  adapters/ (base, registry, generic)
```

- `cli.py`: 引数の解釈、確認 prompt、表示だけ。処理は `ops/` を呼ぶ。`RunopsError` の
  `exit_code`（1: 実行時エラー、2: 使い方・設定）を `main()` が終了コードにする。
- `ops/`: command ごとの処理。print / prompt をしない。scheduler を呼ぶ関数は `runner` 引数を取り、
  省略時は呼び出しのたびに `slurm.default_runner`（PBS は `pbs.default_runner`）を参照する
  （テストはこの 2 つを monkeypatch で差し替える）。
- 基盤 module は `ops/` と `cli.py` を import しない。`adapters/` が使う runops の module は
  `util.load_toml`（`base.py`）と `errors`（`registry.py`）だけ。

## 不変条件

- run directory が主単位、`manifest.toml` が正本。書き込みは `Manifest.save()`（atomic）。
  `Manifest` は dict を保持し、知らない field を落とさない。
- run の発見は `runs/` 配下の走査。`.runops/index.toml` は捨ててよい cache。
- run の公開・移動は `util.move_noreplace`。`shutil.move` で別 filesystem へコピーしない。
- run id の採番と作成は `Project.id_lock()` の中で行い、staging は対象と同じ親 directory に置く。
- adapter の任意 hook は `registry.optional()` 経由で呼ぶ（Protocol を満たすだけの class も動く）。

## 互換性（構成を整理しても変えないもの）

- `runo` の command 名、option、exit code（0 / 1 / 2）、テストが見る出力。
- file の形式: `runops.toml`、`case.toml`、`manifest.toml`、生成する `job.sh`（`tests/golden/`）、
  `.runops/skills.lock`。
- `docs/adapter.md` の契約と、`src/runops/adapters/__init__.py` が公開する名前。リリース済みの simulator package が
  `from runops.adapters import toml_override` を使う。
- それ以外の module path は内部で、互換 shim なしで動かしてよい。テストの import と monkeypatch の対象も一緒に
  動かす。外から内部 path を使うのは GRAIN の `tools/check_runops.py`（2026-12 時点で `cli.main`、
  `config.load_config`、`manifest.Manifest`、`ops.sync.sync_run`、`project.Project`、`slurm.CommandResult`）。
