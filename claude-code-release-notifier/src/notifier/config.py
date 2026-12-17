"""環境変数の読込とバリデーション。"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """設定不足などの構成エラー。"""


# 保留中（投稿されたか確認できていない）のリリースの扱い
RESOLVE_CHOICES = ("none", "deliver", "skip")


@dataclass(frozen=True)
class Config:
    """ワークフロー実行に必要な設定値。"""

    github_pat: str
    anthropic_api_key: str
    discord_webhook_url: str
    target_repo: str = "anthropics/claude-code"
    state_path: str = "state.json"
    dry_run: bool = False
    # 既読に関係なく最新リリースを 1 件処理し、state は更新しない（動作確認用）
    preview: bool = False
    # none: 保留のまま / deliver: 投稿する / skip: 投稿せずに処理済みにする
    resolve_pending: str = "none"
    # resolve_pending で解消する保留 1 件の release_id（タグ名ではなく数値の ID）。
    # deliver / skip のときは必須、none のときは指定しない
    resolve_target: int | None = None
    # state.json を commit・push するコマンド。投稿の前後に呼ぶ。未設定なら保存だけする
    state_commit_command: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        missing: list[str] = []

        def _require(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                missing.append(name)
            return value

        github_pat = _require("GITHUB_PAT")
        anthropic_api_key = _require("ANTHROPIC_API_KEY")
        discord_webhook_url = _require("DISCORD_WEBHOOK_URL")

        if missing:
            raise ConfigError(
                "必須環境変数が未設定です: " + ", ".join(missing)
            )

        resolve_pending = os.environ.get("RESOLVE_PENDING", "").strip().lower() or "none"
        if resolve_pending not in RESOLVE_CHOICES:
            choices = " / ".join(RESOLVE_CHOICES)
            raise ConfigError(f"RESOLVE_PENDING は {choices} のいずれかで指定してください")
        resolve_target = _resolve_target(resolve_pending)

        return cls(
            github_pat=github_pat,
            anthropic_api_key=anthropic_api_key,
            discord_webhook_url=discord_webhook_url,
            target_repo=os.environ.get("TARGET_REPO", "anthropics/claude-code"),
            state_path=os.environ.get("STATE_PATH", "state.json"),
            dry_run=os.environ.get("DRY_RUN", "").lower() in {"1", "true", "yes"},
            preview=os.environ.get("PREVIEW", "").lower() in {"1", "true", "yes"},
            resolve_pending=resolve_pending,
            resolve_target=resolve_target,
            state_commit_command=os.environ.get("STATE_COMMIT_COMMAND", "").strip() or None,
        )


def _resolve_target(resolve_pending: str) -> int | None:
    raw = os.environ.get("RESOLVE_TARGET", "").strip()
    if resolve_pending == "none":
        if raw:
            raise ConfigError(
                "RESOLVE_TARGET を使うときは RESOLVE_PENDING に deliver か skip を指定してください"
            )
        return None
    if not raw:
        raise ConfigError(
            "RESOLVE_PENDING が deliver / skip のときは、解消する保留の release_id を"
            " RESOLVE_TARGET に指定してください"
        )
    if not raw.isascii() or not raw.isdigit():
        raise ConfigError(
            f"RESOLVE_TARGET は release_id（数値。タグ名ではない）で指定してください: {raw!r}"
        )
    return int(raw)
