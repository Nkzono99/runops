---
name: release
description: "Prepare and publish a new runops release from main: bump the version in pyproject.toml, __init__.py and uv.lock, draft Japanese release notes, push main, tag the release commit, create the GitHub Release, and verify the PyPI publish. Use when the user asks to release or publish runops (リリースして、release patch / minor / major / X.Y.Z、PyPI に公開)."
---

# runops リリース

`main` の release commit に tag を付けて push すると、`.github/workflows/publish.yml` が PyPI に公開する。
Codex では `$release`、Claude Code では `/release` で呼ぶ。

```
release patch      # 0.2.1 -> 0.2.2
release minor      # 0.2.1 -> 0.3.0
release major      # 0.2.1 -> 1.0.0
release 0.3.0      # 明示的にバージョン指定
```

引数が無いときは、手順 2〜3 で変更を分類して bump を決め、リリースノートの草案（手順 2.5）を作り、
変更の要約と version をユーザーに示して確認する。明示の依頼か確認があれば、手順 4〜9 を最後まで続けて実行する。

## 決まり

- 個人開発なので main-first。release commit は `main` 上で作り、品質ゲートと CI green を確認してから、
  その commit に tag を切る。
- `--force`、non-fast-forward push、`--no-verify` は使わない。
- リリースノートは日本語で書く（コード、コマンド、commit prefix、識別子は英語のまま）。annotated tag と
  GitHub Release 本文の両方に、要約と本文を残す。
- tag の push で終わりにしない。GitHub Release があり、本文が空でないことを確かめて完了とする。

## 手順

### 1. リリース可否を確認する

```bash
# 未コミットの変更がないか
git status --porcelain

# テストが全て通るか
uv run pytest tests/ -x -q

# lint / type check
uv run ruff format --check src/ tests/
uv run ruff check src/ tests/
uv run mypy src/
```

品質ゲートが通らなければリリースを中止する。

### 2. 変更内容を把握する

```bash
# 前回リリースタグからの変更
git log $(git describe --tags --abbrev=0 2>/dev/null || echo HEAD~20)..HEAD --oneline
```

commit message から breaking（`feat!:`、`BREAKING CHANGE`）、`feat:`、`fix:`、その他（`refactor:`、`test:`、
`docs:`、`chore:`）に分ける。

### 2.5. リリースノートを日本語で下書きする

tag message と GitHub Release にそのまま使える箇条書きにする（1 段落の要約で済ませない）。

- **概要**: このリリースで何が良くなったか
- **主な追加機能**: `feat:` に対応するユーザー向け変更
- **主な修正**: `fix:` に対応する振る舞い修正
- **補足**: `refactor:`、`docs:`、`chore:` など必要なもの

### 3. バージョンを決定する

引数で指定されていればそれを使う。なければ次で決める。

- `feat!:` か `BREAKING CHANGE` あり → major
- `feat:` あり → minor
- `fix:` のみ、または `docs:` / `chore:` のみ → patch

### 4. バージョンを更新する

3 箇所を同時に更新する（ずれると `runo --version` と PyPI の版が食い違う）。

1. `pyproject.toml` の `version = "X.Y.Z"`（pip / PyPI が参照する正本）
2. `src/runops/__init__.py` の `__version__ = "X.Y.Z"`（runtime が参照）
3. `uv.lock` の runops の version。上の 2 つを直した後に `uv lock` で更新する（2.9.1 と 2.13.0 の bump commit は
   これを含まず、lock が 1 版遅れた）

```bash
uv lock
```

### 5. main で release commit を作る

`main` を最新化し、未コミットの実装・docs 変更は先に論理単位で commit しておく。最後に version bump commit を作る。

```bash
git fetch origin
git switch main
git pull --ff-only origin main
git add pyproject.toml src/runops/__init__.py uv.lock
git commit -m "chore: bump version to X.Y.Z"
```

### 6. main を push し、CI を確認する

main は direct push する（GitHub ruleset は default branch の削除と non-fast-forward を防ぐ）。

```bash
git push origin main
gh run list --branch main --limit 5
gh run watch <run-id> --exit-status
```

CI が失敗したら、同じ `main` 上で修正 commit を積み、再度 `git push origin main` して green を確認してから
tag へ進む。

### 7. main の release commit に tag を付けて公開する

```bash
git pull --ff-only origin main
git tag -a vX.Y.Z -m "<日本語のリリースノート要約>"
git push origin vX.Y.Z
```

この 3 つは順に実行する。tag が release commit 以外を指すと、`publish.yml` が tag と `pyproject.toml` の
version の不一致で止まるか、意図しない commit を公開する。

### 8. GitHub Release を作成する

tag を push したら、同じ tag の GitHub Release を作る。annotated tag に入れた日本語のリリースノートをそのまま使う。

```bash
gh release create vX.Y.Z \
  --verify-tag \
  --title "runops X.Y.Z" \
  --notes-from-tag
```

Release が既にあり、本文が空か古い場合は、下書き（手順 2.5）を file に書いて更新する。

```bash
gh release edit vX.Y.Z \
  --title "runops X.Y.Z" \
  --notes-file release-notes.md
```

古い tag の Release を後から作るときは `--latest=false` を付け、最新の通常リリースだけを Latest にする。

### 9. 確認

```bash
gh run list --workflow=publish.yml --limit 1
gh release view vX.Y.Z --json tagName,name,body,url
```

`gh release view` の `body` が空ならリリース作業は未完了。
