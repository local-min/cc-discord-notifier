# anthropic-articles-notifier

[claude.dev](https://claude.dev/) のブログと [Anthropic Research](https://www.anthropic.com/research) の新着記事を GitHub Actions で 15 分ごとにチェックし、タイトルと概要を Claude Haiku 5.5（`claude-haiku-5-5`）で日本語にして Discord チャンネルへ配信するワークフロー。

> このサブプロジェクトは GitHub Actions（`.github/workflows/articles.yml`、リポジトリ直下）から
> `anthropic-articles-notifier/` を作業ディレクトリとして実行される。

## 配信元

| key | 配信元 | 取得方法 |
| --- | --- | --- |
| `claude_dev` | claude.dev Blog | RSS（`https://claude.dev/rss.xml`）。タイトル・概要・公開日・著者・カテゴリを RSS からそのまま使う |
| `anthropic_research` | Anthropic Research | RSS が無いため `https://www.anthropic.com/sitemap.xml` から `/research/<slug>` を列挙し、未知の記事だけ記事ページの `og:title` / `og:description` / `article:published_time` / `og:image` を読む |

Anthropic Research で一覧ページ（`/research`）を使わないのは、一部の記事しか表示されないため。sitemap の `lastmod` は記事の編集でも更新されるので、公開日には使わない。

## 動作概要

- [scheduler-worker](../scheduler-worker/README.md) が 15 分ごとに `workflow_dispatch` で起動し、`articles_notifier.main` を実行
  - 毎時 37 分 (UTC) の `schedule` は Worker が止まったときの予備（GitHub の `schedule` は 1 日に数回しか発火しないことが多い）
- 配信元ごとに現在公開中の記事 URL を取得し、`state.json` の既読 URL と比べて未知のものを新着とする
- 新着は公開日の古い順に、タイトルと概要を日本語に訳して Discord へ Embed で投稿（原題・著者・公開日・サムネイル付き）
- 1 記事ごとに、投稿の前後で `state.json` を更新して commit・push する（[二重投稿を防ぐ仕組み](#二重投稿を防ぐ仕組み)）

### 誤通知を防ぐ仕組み

| 状況 | 挙動 |
| --- | --- |
| 配信元を初めて処理するとき | 現在の全記事を既読にするだけで配信しない（過去記事の遡及配信を避ける） |
| 公開日が 14 日（`MAX_AGE_DAYS`）より古い未知の記事 | 通知せず既読にする（URL 変更や過去記事の再掲への対策） |
| 1 回で未知の記事が 20 件を超えた | サイトの URL 変更などの可能性があるため、投稿せずに保留し、Discord で確認を求める（[保留の解消](#保留の解消)を参照）。保留を解消する手動実行でも同じ |
| 記事 URL が 1 件も取れない | 失敗として終了する（サイト構成の変更に気づけるように） |

### 失敗時の挙動

- 投稿済みの記事は既読として保存されるため、次回は未投稿の記事だけが再処理される
- 投稿されたか分からない記事は、送り直さずに保留する（[二重投稿を防ぐ仕組み](#二重投稿を防ぐ仕組み)）
- 記事ページの取得に失敗した記事は既読にせず、次回また試す（同じ配信元の他の記事は配信を続ける）
- 1 つの配信元が失敗しても、他の配信元の処理は続ける。失敗があればワークフローは失敗で終わる

### 二重投稿を防ぐ仕組み

1 記事ごとに、次の順で処理する。

1. 投稿の直前に、その記事を「保留」として `state.json` に記録し、commit・push する。push できなければ投稿しない。
2. Discord に投稿する。`wait=true` を付け、Discord がメッセージを保存したことを確かめてメッセージ ID を受け取る。
3. 投稿できたら保留を外し、既読とメッセージ ID を記録して commit・push する。

Discord への再試行は、リクエストが届いていないと分かっているとき（接続前の失敗と 429）だけ行う。
結果に応じた扱いは次のとおり。

| 状況 | 扱い |
| --- | --- |
| 投稿されなかった（4xx、接続できない） | 保留を外す。次回の実行で送り直す |
| 投稿されたか分からない（応答待ちのタイムアウト、5xx） | 送り直さずに保留のまま残す |
| 投稿のあと、記録を push する前に落ちた | 保留が残る |
| 保留を投稿し直したが、保留を push できなかった、または投稿されなかった | 保留のまま残し、改めて確認を求める |

保留が残った記事は自動では送り直さない。同じ Discord チャンネルに確認依頼を 1 回だけ投稿するので、チャンネルを確認したうえで[保留の解消](#保留の解消)の手順で 1 件ずつ解消する。解消するまでの間も、ほかの新着は通常どおり投稿する。

### 保留の解消

`articles` ワークフローを手動実行し、`resolve_pending` と `resolve_target` を指定する。1 回の実行で解消されるのは `resolve_target` に指定した 1 件だけで、ほかの保留はそのまま残る（投稿済みの記事を送り直したり、未投稿の記事を既読にしたりしないため）。

1. 解消する記事の対象キーを確かめる。対象キーは `配信元キー + 半角スペース + URL`（例: `claude_dev https://claude.dev/blog/example/`）で、Discord の確認依頼と Actions のログ（`resolve_target:` の行）に出る。確認依頼に載らなかった分もログには全件出る。
2. 扱いを決める。
   - 投稿がない: `deliver`（投稿する。公開から日が経った記事は、新着と同じく投稿せずに既読にする）
   - 投稿がある、または過去の記事だった（サイトの URL 変更など）: `skip`（投稿せずに既読にする）
3. Actions タブの `articles` → Run workflow で実行する。`gh` なら次のとおり。

   ```bash
   gh workflow run articles.yml -f resolve_pending=skip -f resolve_target="claude_dev https://claude.dev/blog/example/"
   ```

`resolve_target` が保留 1 件に完全一致しないとき（未指定、キーや URL の違い、解消済み）は、投稿も `state.json` の更新もせずに失敗で終わる。ログに今の保留の対象キーが出るので、それを指定し直す。`resolve_target` を指定するときは、`resolve_pending` に `deliver` か `skip` を選ぶ。

保留を解消する実行でも、未知の記事が 20 件を超えれば、指定した 1 件だけを処理して未知の記事は保留にする。続けて解消するときは、前の実行が終わってから次を起動する（同じワークフローは 1 件しか待機できず、待機中の実行は後から起動した実行に置き換えられて取り消される。取り消されたら実行し直す）。

一度に見つかった未知の記事（URL の一斉変更など）が多く、まとめて既読にしたいときは、`state.json` で該当配信元の `pending` から記事を消して、その URL を `seen` に加え、commit・push してもよい。ワークフローの実行中に push すると競合するので、実行していない間に行う。

## 必要な GitHub Actions Secrets

| 名前 | 内容 |
| --- | --- |
| `ANTHROPIC_API_KEY` | Claude API キー（Claude Console で発行）。翻訳に使う |
| `DISCORD_WEBHOOK_URL` | 配信先 Discord チャンネルの Webhook URL（リリース通知と共用） |

## 手動実行

Actions タブの `articles` ワークフローから `workflow_dispatch` で実行できる。

| 入力 | 内容 |
| --- | --- |
| `dry_run` | Discord に投稿せず、`state.json` も保存しない。ログに Embed を出す |
| `preview` | 既読かどうかに関係なく、各配信元の先頭 1 件（claude.dev は最新記事、Research は最近更新された記事）を処理する。`state.json` は更新しない。`dry_run` と組み合わせると翻訳結果の確認だけができ、外すと実際に投稿して見た目を確認できる |
| `scheduled_at` | [scheduler-worker](../scheduler-worker/README.md) が渡す予定時刻。ログに遅延を出すだけで、処理は変わらない。手動実行では空のままでよい |
| `resolve_pending` | 保留中の記事の扱い。`none`（保留のまま）/ `deliver`（投稿する）/ `skip`（投稿せずに既読にする）。`resolve_target` で指定した 1 件だけに適用する。[保留の解消](#保留の解消)を参照 |
| `resolve_target` | `resolve_pending` が `deliver` / `skip` のときに解消する保留 1 件の対象キー（`配信元キー + 半角スペース + URL`）。`none` のときは空にする |

PR では `pytest` と、`dry_run` + `preview` での実行が自動で走る。配信元サイトの構成変更や Claude API の応答形式の変化に、マージ前に気づくため。

## ローカルセットアップ

```bash
uv sync
uv run pytest
uv run ruff check .

# 実データでの確認（投稿なし・state 保存なし）
ANTHROPIC_API_KEY=... DRY_RUN=true PREVIEW=true uv run python -m articles_notifier.main
```

## 配信元の追加

`src/articles_notifier/sources/` に `Source` を継承したクラスを作り、`sources/__init__.py` の `all_sources()` に追加する。

- `discover()`: 現在公開中の記事 URL の一覧を返す
- `load(url)`: 1 記事分の詳細（タイトル・概要・公開日など）を返す
- `key` は `state.json` のキーになるので、一度決めたら変えない（変えると初回扱いになる）

新しい配信元は初回実行時に全記事が既読として登録されるだけなので、追加した直後に過去記事が大量に流れることはない。
