# scheduler-worker

`notify.yml`（リリース通知）と `articles.yml`（記事通知）を、15 分ごとに `workflow_dispatch` で起動する Cloudflare Worker。

GitHub Actions の `schedule` イベントは、毎時の設定でも 1 日に数回しか発火しないことが多い（#6）。
起動だけをこの Worker が受け持つ。通知処理・`state.json` の管理・二重投稿の防止は、これまでどおり各ワークフローが行う。

## 現在の構成

2026 年 12 月 17 日から稼働している。

| 項目 | 内容 |
| --- | --- |
| Worker | `cc-discord-notifier-scheduler`。Workers Paid の Cloudflare アカウントにある（`claude-status-discord` とは別のアカウント） |
| GitHub App | `cc-discord-notifier-scheduler`。非公開で、権限は Actions: Read and write と Metadata: Read-only だけ。Webhook はない |
| インストール先 | `local-min/cc-discord-notifier` だけ |
| 秘密鍵 | Worker のシークレットにだけ保存している。手元には残していない |

デプロイやシークレットの登録の前に、`npx wrangler whoami` で Worker のあるアカウントにログインしているか確かめる。

## 動作

- Cron Trigger（UTC の `*/15 * * * *`）で起動する。
- GitHub App の秘密鍵で JWT を作り、対象リポジトリに限定した `Actions: write` だけのインストールトークン（1 時間で失効）を発行する。
- `WORKFLOWS` の各ワークフローへ `ref: main` と `inputs.scheduled_at`（予定時刻）を付けて `workflow_dispatch` を送る。片方が失敗してももう片方は送る。
- ワークフローごとに `scheduled_at` / `workflow` / `ok` / `run_id` / `run_url`（失敗時は `error`）を JSON 1 行でログに出す。1 件でも失敗したら、その回の呼び出しを失敗として終える。
- HTTP では公開しない（`workers_dev: false`）。

`scheduled_at` には、Cloudflare が渡す予定時刻（`controller.scheduledTime`）が入る。cron の区切りちょうどではなく、数十秒後の時刻になることがある（稼働初回は 01:30:27 UTC だった）。

GitHub 側の `schedule`（notify は毎時 23 分、articles は毎時 37 分）は予備として残している。
どちらの経路で起動しても同じ `concurrency` グループで順に実行され、各 run はジョブ開始時点の `main` から `state.json` を読むため、重複して起動しても二重投稿にはならない。
Worker が止まっても、通知は `schedule` だけで動いていた頃の頻度に戻るだけで、止まりはしない。

## 構成

```
scheduler-worker/
├── package.json        # wrangler と npm スクリプト（test / dev / deploy）
├── wrangler.jsonc      # Worker 設定（Cron Trigger・vars）
├── src/
│   ├── index.js        # scheduled ハンドラ（起動とログ）
│   └── github.js       # GitHub App の JWT・インストールトークン・workflow_dispatch
└── test/               # node:test による単体テスト（ネットワーク不要）
```

## 設定値

| 変数 | 区分 | 値 | 説明 |
| --- | --- | --- | --- |
| `TARGET_REPOSITORY` | vars | `local-min/cc-discord-notifier` | 起動するワークフローのあるリポジトリ |
| `DISPATCH_REF` | vars | `main` | 起動するブランチ |
| `WORKFLOWS` | vars | `notify.yml,articles.yml` | 起動するワークフロー（カンマ区切り） |
| `GITHUB_APP_ID` | シークレット | （必須） | GitHub App の App ID（数字）。Client ID でもよい |
| `GITHUB_APP_PRIVATE_KEY` | シークレット | （必須） | GitHub App の秘密鍵（PEM）。GitHub が配布する PKCS#1 のままでよい |

## テスト

```bash
cd scheduler-worker
npm ci
npm test
```

ローカルで Worker を動かして cron を 1 回発火させる場合は、`.dev.vars`（git 管理外）に 2 つのシークレットを書いて `npm run dev` を起動し、
`curl "http://localhost:8787/__scheduled?cron=*/15+*+*+*+*"` を呼ぶ。本物の App を設定すると実際にワークフローが起動するので、`.dev.vars` には本番と別の App を使うか、`WORKFLOWS` を書き換えて試す。

## セットアップ（作り直すとき）

今の App と Worker は「現在の構成」のとおり作成済み。以下は作り直すときの手順。

### 1. GitHub App を作る

GitHub の Settings → Developer settings → GitHub Apps → **New GitHub App** で作成する。

| 項目 | 設定 |
| --- | --- |
| GitHub App name | 任意（GitHub 全体で一意。例: `cc-discord-notifier-scheduler-<任意の文字列>`） |
| Homepage URL | `https://github.com/local-min/cc-discord-notifier` |
| Webhook | **Active のチェックを外す** |
| Repository permissions | **Actions: Read and write**（Metadata: Read-only は自動で付く）。ほかは付けない |
| Where can this GitHub App be installed? | Only on this account |

作成後:

1. App の設定画面にある **App ID**（数字）を控える。
2. **Private keys → Generate a private key** で `.pem` をダウンロードする。
3. **Install App** から、自分のアカウントの **Only select repositories → `cc-discord-notifier`** にインストールする。

### 2. デプロイとシークレット登録

```bash
cd scheduler-worker
npm ci
npx wrangler deploy
npx wrangler secret put GITHUB_APP_ID                                   # App ID を入力
npx wrangler secret put GITHUB_APP_PRIVATE_KEY < ~/Downloads/<app名>.<日付>.private-key.pem
```

シークレットを登録するまでの起動は、設定不足のため GitHub へは何も送らずに失敗する。
登録が済んだら、ダウンロードした `.pem` はパスワードマネージャーなどに移すか削除する（Cloudflare 側に保存されている）。

### 3. 動作確認

```bash
npx wrangler tail          # 次の 15 分の区切りで、ワークフローごとに "ok":true の行が出る
```

Actions タブで `notify` / `articles` に `workflow_dispatch` の run が増え、ログの `Log trigger` ステップに `scheduled_at` と遅延が出ていることを確認する。
Cron Trigger の設定変更は反映まで最大 15 分かかる。

## 運用

- **合格基準（#6 の暫定値）**: 両ワークフローで、予定時刻→取得成功の p95 が 30 分以内、取得成功の最大間隔が 45 分以内。
  run の作成時刻は次で取れる。

  ```bash
  gh api "repos/local-min/cc-discord-notifier/actions/workflows/notify.yml/runs?event=workflow_dispatch&per_page=100" \
    --jq '.workflow_runs[] | [.created_at, .conclusion] | @tsv'
  ```

- **CPU 時間と費用**: 稼働初回の実測は CPU 時間 3ms、実時間約 2 秒（ほとんどが GitHub の応答待ち）。上限は Workers Paid で 30 秒（Free プランなら 10ms）。
  起動は月に約 3,000 回で、Workers Paid に含まれる利用量（月 1,000 万リクエスト・3,000 万 CPU ミリ秒）の 0.1% にも満たない。CPU 時間は Cloudflare ダッシュボードの Worker の Observability で確認できる。
- **止める・切り戻す**: `wrangler.jsonc` の `crons` を `[]` にして `npx wrangler deploy` する。GitHub 側の `schedule` は残っているので、通知は以前の頻度で続く。
- **秘密鍵の交換**: App の設定画面で新しい鍵を作り、`wrangler secret put GITHUB_APP_PRIVATE_KEY` で登録してから古い鍵を削除する。
