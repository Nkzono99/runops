# 開発ワークフロー

## 品質ゲート

コミット前に `check` skill の手順を通す。CI（`.github/workflows/ci.yml`）も同じ
ruff format / ruff check / mypy（Python 3.12）と pytest（branch coverage 80%、Python 3.10–3.13）を実行する。

## コーディング

- Python 3.10+。`tomllib` は `runops.util.tomllib` を使う（3.10 は `tomli`）。
- 新しい command / option / field は先に `SPEC.md` を更新し、`sync-docs` skill の表に沿って
  文書と skill を揃える。command は合計 25 を超えない（SPEC §13.1）。

## テスト

- CLI は `tests/conftest.py` の `cli` fixture（`runops.cli.main` を呼び exit code と出力を返す）、
  Slurm は `fake_slurm`、project は `project_dir`（generic simulator と `demo` case）を使う。
- job.sh は `tests/golden/` を使う。
- 実際の Slurm、ネットワーク、計算ノードを必要とするテストを書かない。local scheduler は `RUNOPS_LOCAL_DIR` を
  `tmp_path` に向け、短い process を実際に動かす。

## Git

- main-first。大きな変更だけ branch を切る。`--no-verify`、`--force`、`git reset --hard` は使わない。
- commit は作業の区切りで確認なしに行う。push、PR、merge、release はユーザーの依頼があるときだけ行う。
