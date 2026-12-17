# claude-code-release-notifier

Anthropic の [Claude Code](https://github.com/anthropics/claude-code) の新リリースを GitHub Actions で 15 分ごとに監視し、新機能と Breaking Change のみを Claude Haiku 5.5（`claude-haiku-5-5`）で日本語化して Discord チャンネルへ配信するワークフロー。

詳細な設計は [`doc/claude-code-discord-notifier-spec.md`](doc/claude-code-discord-notifier-spec.md) を参照。

> このサブプロジェクトは GitHub Actions（`.github/workflows/notify.yml`、リポジトリ直下）から
> `claude-code-release-notifier/` を作業ディレクトリとして実行される。

## 動作概要

- [scheduler-worker](../scheduler-worker/README.md) が 15 分ごとに `workflow_dispatch` で起動し、GitHub Actions（`ubuntu-slim` ランナー）が `notifier.main` を実行
  - 毎時 23 分 (UTC) の `schedule` は Worker が止まったときの予備（GitHub の `schedule` は 1 日に数回しか発火しないことが多い）
- `anthropics/claude-code` の Releases API を `state.json` の `last_release_id` より新しいものに限定して取得
- 本文を行単位の正規表現でパースし、`Added` と `Breaking`/`Removed`/`Deprecated` を抽出、その他は件数のみ集計
- Claude Haiku 5.5 に構造化出力（effort `medium`）で項目をバッチ翻訳
- Discord Webhook へ Embed 形式で投稿 (Breaking: 赤、新機能のみ: 緑、それ以外: 灰)
- 1 リリースごとに、投稿の前後で `state.json` を更新して commit・push する（[二重投稿を防ぐ仕組み](#二重投稿を防ぐ仕組み)）
- 週次 `keepalive` ワークフローで 60 日非アクティブ停止を防止（直近 45 日コミットがない場合のみ空コミット）

## 手動実行

Actions タブの `notify` ワークフローから `workflow_dispatch` で実行できる。

| 入力 | 内容 |
| --- | --- |
| `dry_run` | Discord に投稿せず、`state.json` も保存しない（ログに Embed を出す） |
| `preview` | 既読に関係なく最新リリースを 1 件処理する。`state.json` は更新しない。`dry_run` と組み合わせると翻訳結果の確認だけができ、外すと実際に投稿して見た目を確認できる |
| `scheduled_at` | [scheduler-worker](../scheduler-worker/README.md) が渡す予定時刻。ログに遅延を出すだけで、処理は変わらない。手動実行では空のままでよい |
| `resolve_pending` | 保留中のリリースの扱い。`none`（保留のまま）/ `deliver`（投稿する）/ `skip`（投稿せずに処理済みにする）。`resolve_target` で指定した 1 件だけに適用する。[保留の解消](#保留の解消)を参照 |
| `resolve_target` | `resolve_pending` が `deliver` / `skip` のときに解消する保留 1 件の `release_id`（タグ名ではなく数値の ID）。`none` のときは空にする |

## ローカルセットアップ

```bash
uv sync
uv run pytest
uv run ruff check .
```

## 必要な GitHub Actions Secrets

| 名前 | 内容 |
| --- | --- |
| `CC_GITHUB_PAT` | `anthropics/claude-code` の Releases 読取用 Fine-grained PAT (Public Repositories read-only) |
| `ANTHROPIC_API_KEY` | Claude API キー（Claude Console で発行）。翻訳に使う |
| `DISCORD_WEBHOOK_URL` | 配信先 Discord チャンネルの Webhook URL |

> 備考: Secrets 名に `GITHUB_` プレフィックスは予約語のため使用できないので、PAT 側を `CC_GITHUB_PAT` として登録する。アプリ側は `GITHUB_PAT` 環境変数で受ける。

## 運用

- 初回実行 (`state.json` が空) は遡及配信を避けるため最新 1 件のみを処理済としてマーク
- 投稿されなかったリリースは、次回実行で再処理する
- `state.json` には、直近 20 件の投稿のメッセージ ID（`deliveries`）と、保留中のリリース（`pending`）も記録する

### 二重投稿を防ぐ仕組み

1 リリースごとに、次の順で処理する。

1. 投稿の直前に、そのリリースを「保留」として `state.json` に記録し、commit・push する。push できなければ投稿しない。
2. Discord に投稿する。`wait=true` を付け、Discord がメッセージを保存したことを確かめてメッセージ ID を受け取る。
3. 投稿できたら保留を外し、処理済みとメッセージ ID を記録して commit・push する。

Discord への再試行は、リクエストが届いていないと分かっているとき（接続前の失敗と 429）だけ行う。
結果に応じた扱いは次のとおり。

| 状況 | 扱い |
| --- | --- |
| 投稿されなかった（4xx、接続できない） | 保留を外す。次回の実行で送り直す |
| 投稿されたか分からない（応答待ちのタイムアウト、5xx） | 送り直さずに保留のまま残す |
| 投稿のあと、記録を push する前に落ちた | 保留が残る |
| 保留を投稿し直したが、保留を push できなかった、または投稿されなかった | 保留のまま残し、改めて確認を求める |

保留が残ったリリースは自動では送り直さない。同じ Discord チャンネルに確認依頼を 1 回だけ投稿するので、チャンネルを確認したうえで[保留の解消](#保留の解消)の手順で 1 件ずつ解消する。解消するまでの間も、ほかの新着は通常どおり投稿する。

### 保留の解消

`notify` ワークフローを手動実行し、`resolve_pending` と `resolve_target` を指定する。1 回の実行で解消されるのは `resolve_target` に指定した 1 件だけで、ほかの保留はそのまま残る（投稿済みのリリースを送り直したり、未投稿のリリースを処理済みにしたりしないため）。

1. 解消するリリースの `release_id` を確かめる。タグ名（`v2.1.0` など）ではなく数値の ID で、Discord の確認依頼、Actions のログ（`保留中:` の行）、`state.json` の `pending` に出る。
2. 扱いを決める。
   - 投稿がない: `deliver`（投稿する）
   - 投稿がある: `skip`（投稿せずに処理済みにする）
3. Actions タブの `notify` → Run workflow で実行する。`gh` なら次のとおり。

   ```bash
   gh workflow run notify.yml -f resolve_pending=skip -f resolve_target=123456789
   ```

実行すると、まず通常どおり新着を処理し、それが成功してから指定した保留を解消する。先に解消すると既読の位置が進み、それより前の未処理のリリースを取りこぼすことがあるため。新着の処理に失敗したときや、GitHub からリリースを一時的に取得できないときは保留を残すので、あとで実行し直す。削除されたリリースの保留は `skip` で外せる。

`resolve_target` が保留 1 件に一致しないとき（未指定、ID の違い、解消済み）は、投稿も `state.json` の更新もせずに失敗で終わる。ログに今の保留の `release_id` が出るので、それを指定し直す。`resolve_target` を指定するときは、`resolve_pending` に `deliver` か `skip` を選ぶ。続けて解消するときは、前の実行が終わってから次を起動する（同じワークフローは 1 件しか待機できず、待機中の実行は後から起動した実行に置き換えられて取り消される。取り消されたら実行し直す）。

