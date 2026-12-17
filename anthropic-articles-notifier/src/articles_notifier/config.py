"""環境変数の読込とバリデーション。"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """設定不足などの構成エラー。"""


# 保留中の記事の扱い
RESOLVE_CHOICES = ("none", "deliver", "skip")


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class Config:
    """ワークフロー実行に必要な設定値。"""

    anthropic_api_key: str
    discord_webhook_url: str
    state_path: str = "state.json"
    # 公開日がこの日数より古い未知の記事は、通知せず既読扱いにする
    # （URL 変更や過去記事の再掲で誤通知しないため）。
    max_age_days: int = 14
    dry_run: bool = False
    # 既読かどうかに関係なく各配信元の一覧の先頭 1 件（claude.dev は最新記事、Research は
    # 最近更新された記事）を処理し、state は更新しない（動作確認用）。
    preview: bool = False
    # none: 保留のまま / deliver: 投稿する / skip: 投稿せずに既読にする
    resolve_pending: str = "none"
    # resolve_pending で解消する保留 1 件（配信元キー + 半角スペース + URL）。
    # deliver / skip のときは必須、none のときは指定しない
    resolve_target: str = ""
    # state.json を commit・push するコマンド。投稿の前後に呼ぶ。未設定なら保存だけする
    state_commit_command: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        dry_run = _flag("DRY_RUN")
        preview = _flag("PREVIEW")

        missing: list[str] = []

        def _require(name: str, *, required: bool = True) -> str:
            value = os.environ.get(name, "").strip()
            if not value and required:
                missing.append(name)
            return value

        anthropic_api_key = _require("ANTHROPIC_API_KEY")
        # dry run では投稿しないため Webhook URL は任意
        discord_webhook_url = _require("DISCORD_WEBHOOK_URL", required=not dry_run)

        if missing:
            raise ConfigError("必須環境変数が未設定です: " + ", ".join(missing))

        try:
            max_age_days = int(os.environ.get("MAX_AGE_DAYS", "14"))
        except ValueError as e:
            raise ConfigError("MAX_AGE_DAYS は整数で指定してください") from e

        resolve_pending = os.environ.get("RESOLVE_PENDING", "").strip().lower() or "none"
        if resolve_pending not in RESOLVE_CHOICES:
            choices = " / ".join(RESOLVE_CHOICES)
            raise ConfigError(f"RESOLVE_PENDING は {choices} のいずれかで指定してください")
        resolve_target = os.environ.get("RESOLVE_TARGET", "").strip()
        if resolve_pending != "none" and not resolve_target:
            raise ConfigError(
                "RESOLVE_PENDING が deliver / skip のときは、解消する保留を RESOLVE_TARGET に"
                "「配信元キー URL」の形で指定してください"
            )
        if resolve_pending == "none" and resolve_target:
            raise ConfigError(
                "RESOLVE_TARGET を使うときは RESOLVE_PENDING に deliver か skip を指定してください"
            )

        return cls(
            anthropic_api_key=anthropic_api_key,
            discord_webhook_url=discord_webhook_url,
            state_path=os.environ.get("STATE_PATH", "state.json"),
            max_age_days=max_age_days,
            dry_run=dry_run,
            preview=preview,
            resolve_pending=resolve_pending,
            resolve_target=resolve_target,
            state_commit_command=os.environ.get("STATE_COMMIT_COMMAND", "").strip() or None,
        )
