#!/usr/bin/env bash
# state.json の変更を commit し、まだ push していないコミットを push する。
#
# 使い方: commit-state.sh <state ファイル> <コミットメッセージ>
#
# 通知の各ワークフローから呼ぶ。Python からは投稿の前後に呼び（STATE_COMMIT_COMMAND）、
# ワークフローの最後のステップからは残りの変更をまとめて保存するために呼ぶ。
set -euo pipefail

file=$1
message=$2

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

if [ -n "$(git status --porcelain -- "$file")" ]; then
  git add -- "$file"
  git commit --quiet -m "$message"
fi

if [ "$(git rev-list --count '@{u}..HEAD')" -eq 0 ]; then
  exit 0
fi

# notify と articles は同じブランチへ push するため、先を越されたら取り込み直して再試行する
for attempt in 1 2 3 4 5; do
  git pull --rebase --quiet
  if git push --quiet; then
    exit 0
  fi
  echo "push に失敗 (attempt ${attempt})。取り込み直して再試行" >&2
  sleep $((attempt * 3))
done
echo "push に 5 回失敗した" >&2
exit 1
