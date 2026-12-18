# scheduler-worker

`notify.yml`（リリース通知）と `articles.yml`（記事通知）を、15 分ごとに `workflow_dispatch` で起動する Cloudflare Worker。

GitHub Actions の `schedule` イベントは、毎時の設定でも 1 日に数回しか発火しないことが多い（このリポジトリでの集計は [Issue #6](https://github.com/local-min/cc-discord-notifier/issues/6) を参照）。
起動だけをこの Worker が受け持つ。通知処理・`state.json` の管理・二重投稿の防止は、これまでどおり各ワークフローが行う。

Cloudflare の無料プラン（Workers Free）で動く。

## 動作

- Cron Trigger（UTC の `*/15 * * * *`）で起動する。
- GitHub App の秘密鍵で JWT を作り、対象リポジトリに限定した `Actions: write` だけのインストールトークン（1 時間で失効）を発行する。
- `WORKFLOWS` の各ワークフローへ `ref: main` と `inputs.scheduled_at`（予定時刻）を付けて `workflow_dispatch` を送る。片方が失敗してももう片方は送る。
- ワークフローごとに `scheduled_at` / `workflow` / `ok` / `run_id` / `run_url`（失敗時は `error`）を JSON 1 行でログに出す。1 件でも失敗したら、その回の呼び出しを失敗として終える。
- HTTP では公開しない（`workers_dev: false`）。

`scheduled_at` には、Cloudflare が渡す予定時刻（`controller.scheduledTime`）が入る。cron の区切りちょうどではなく、数十秒後の時刻になることがある。

GitHub 側の `schedule`（notify は毎時 23 分、articles は毎時 37 分）は予備として残している。
どちらの経路で起動しても同じ `concurrency` グループで順に実行され、各 run はジョブ開始時点の `main` から `state.json` を読むため、重複して起動しても二重投稿にはならない。
Worker が止まっても、通知は `schedule` だけで動いていた頃の頻度に戻るだけで、止まりはしない。

## 費用と利用プラン

### Cloudflare

無料プラン（Workers Free）の上限に対して、15 分ごとの起動は次のとおり余裕がある。

| 項目 | この Worker | Workers Free の上限 |
| --- | --- | --- |
| リクエスト | 1 日 96 回 | 1 日 100,000 回（アカウント全体） |
| CPU 時間 | 1 回約 3ms（実測） | 1 回 10ms |
| Cron Trigger | 1 個 | アカウントあたり 5 個 |
| ログ | 1 回 3〜4 件、1 日数百件 | Observability の取り込み 1 日 0.5GB |

- 実測値は稼働初回のもの。実時間は約 2 秒だったが、大半は GitHub の応答待ちで、CPU 時間には数えない。手元の計測では、CPU 時間の大半は秘密鍵の読み込みと署名（RSA）だった。
- Free で CPU 時間が上限を超え続けると、呼び出しが打ち切られる（`exceededCpu`）。Cloudflare ダッシュボードの Worker の Observability で CPU 時間を確認できる。
- Cron Trigger の上限はアカウント全体で数える。ほかの Worker ですでに 5 個使っていると、この Worker の cron を登録できない。

**Workers Paid（月額 US$5）の場合**: CPU 時間の上限は 1 回 30 秒（既定）、Cron Trigger はアカウントあたり 1,000 個になる。
この Worker の使用量は、プランに含まれる利用量（月 1,000 万リクエスト・3,000 万 CPU ミリ秒）の 0.1% にも満たないため、すでに Paid のアカウントに置いても追加料金はほぼかからない。

### GitHub Actions

- **公開リポジトリ**: 標準ランナーは無料なので、起動の回数が増えても費用はかからない。
- **プライベートリポジトリ**: 起動のたびに `ubuntu-slim`（Linux 1-core、US$0.002/分）のジョブが 1 つ動き、ジョブごとに 1 分へ切り上げて課金される。
  2 つのワークフローを 15 分ごとに起動すると月約 5,760 分・約 US$11.5 になり、GitHub Free に含まれる月 US$12 分をほぼ使い切る。
  `cloudflare.config.ts` の `triggers.scheduled` の `schedule` で間隔を延ばす（`*/30 * * * *` でおよそ半分）か、`WORKFLOWS` で起動するワークフローを絞る。

翻訳（Claude API）は新着があるときだけ呼ぶので、起動の頻度を上げても費用は変わらない。

## 構成

```
scheduler-worker/
├── package.json          # cf・wrangler と npm スクリプト（test / dev / build / deploy）
├── cloudflare.config.ts  # Worker 設定（Cron Trigger・vars・シークレットの宣言）。Cloudflare CLI（cf）が読む
├── src/
│   ├── index.js        # scheduled ハンドラ（起動とログ）
│   └── github.js       # GitHub App の JWT・インストールトークン・workflow_dispatch
└── test/               # node:test による単体テスト（ネットワーク不要）
```

## 設定値

| 変数 | 区分 | このリポジトリの値 | 説明 |
| --- | --- | --- | --- |
| `TARGET_REPOSITORY` | vars | `local-min/cc-discord-notifier` | 起動するワークフローのあるリポジトリ（`owner/name`）。フォークした場合は自分のリポジトリに書き換える |
| `DISPATCH_REF` | vars | `main` | 起動するブランチ |
| `WORKFLOWS` | vars | `notify.yml,articles.yml` | 起動するワークフロー（カンマ区切り） |
| `GITHUB_APP_ID` | シークレット | （必須） | GitHub App の App ID（数字）。Client ID でもよい |
| `GITHUB_APP_PRIVATE_KEY` | シークレット | （必須） | GitHub App の秘密鍵（PEM）。GitHub が配布する PKCS#1 のままでよい |

vars（`env`）と起動間隔（`triggers.scheduled`）、Worker 名（`name`）は `cloudflare.config.ts` で変える。

## テスト

```bash
cd scheduler-worker
npm ci
npm test
```

ローカルで Worker を動かして cron を 1 回発火させる場合は、`.dev.vars`（git 管理外）に 2 つのシークレットを書いて `npm run dev` を起動し、
`curl "http://localhost:8787/__scheduled?cron=*/15+*+*+*+*"` を呼ぶ。本物の App を設定すると実際にワークフローが起動するので、`.dev.vars` には本番と別の App を使うか、`WORKFLOWS` を書き換えて試す。

## セットアップ

フォークして使う場合も同じ手順で動く。必要なのは、GitHub アカウントと Cloudflare アカウント（無料プランでよい）、Node.js。

### 1. GitHub App を作る

GitHub の Settings → Developer settings → GitHub Apps → **New GitHub App** で作成する。

| 項目 | 設定 |
| --- | --- |
| GitHub App name | 任意（GitHub 全体で一意） |
| Homepage URL | 自分のリポジトリの URL |
| Webhook | **Active のチェックを外す** |
| Repository permissions | **Actions: Read and write**（Metadata: Read-only は自動で付く）。ほかは付けない |
| Where can this GitHub App be installed? | Only on this account |

作成後:

1. App の設定画面にある **App ID**（数字）を控える。
2. **Private keys → Generate a private key** で `.pem` をダウンロードする。
3. **Install App** から **Only select repositories** を選び、ワークフローのあるリポジトリだけにインストールする。

### 2. 設定とデプロイ

フォークした場合は、先に `cloudflare.config.ts` の `TARGET_REPOSITORY` を自分のリポジトリに書き換える。

```bash
cd scheduler-worker
npm ci
npx cf auth login                                                       # cf は Wrangler のログインを引き継がない
npx cf auth whoami                                                      # デプロイ先のアカウントか確かめる
npx cf deploy
npx cf workers secrets update GITHUB_APP_ID --worker cc-discord-notifier-scheduler           # 種類は secret_text を選び、App ID を入力
npx cf workers secrets update GITHUB_APP_PRIVATE_KEY --worker cc-discord-notifier-scheduler --type secret_text \
  < ~/Downloads/<app名>.<日付>.private-key.pem
```

シークレットを登録するまでの起動は、設定不足のため GitHub へは何も送らずに失敗する。
登録が済んだら、ダウンロードした `.pem` はパスワードマネージャーなどに移すか削除する（Cloudflare 側に保存されている）。

### 3. 動作確認

```bash
npx cf observability tail --worker cc-discord-notifier-scheduler   # 次の 15 分の区切りで、ワークフローごとに "ok":true の行が出る
```

Actions タブで `notify` / `articles` に `workflow_dispatch` の run が増え、ログの `Log trigger` ステップに `scheduled_at` と遅延が出ていることを確認する。
Cron Trigger の設定変更は反映まで最大 15 分かかる。

## 運用

- **起動の間隔を確かめる**: run の作成時刻は次で取れる（`<owner>/<repo>` は自分のリポジトリ）。このリポジトリでは、予定時刻→取得成功の p95 が 30 分以内、取得成功の最大間隔が 45 分以内を目安にしている。

  ```bash
  gh api "repos/<owner>/<repo>/actions/workflows/notify.yml/runs?event=workflow_dispatch&per_page=100" \
    --jq '.workflow_runs[] | [.created_at, .conclusion] | @tsv'
  ```

- **止める・切り戻す**: `cloudflare.config.ts` の `triggers` を `[]` にして `npx cf deploy` する。GitHub 側の `schedule` は残っているので、通知は以前の頻度で続く。
- **秘密鍵の交換**: App の設定画面で新しい鍵を作り、`npx cf workers secrets update GITHUB_APP_PRIVATE_KEY --worker cc-discord-notifier-scheduler --type secret_text < <鍵ファイル>` で登録してから古い鍵を削除する。手元に鍵を残していない場合も、この手順で作り直せる。
