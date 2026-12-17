"""pydantic モデル定義。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class GitHubRelease(BaseModel):
    """GitHub Releases API のレスポンス要素。"""

    id: int
    tag_name: str
    name: str | None = None
    html_url: str
    body: str | None = None
    published_at: datetime
    draft: bool = False
    prerelease: bool = False


class ParsedRelease(BaseModel):
    """リリース本文のパース結果。"""

    added: list[str] = Field(default_factory=list)
    breaking: list[str] = Field(default_factory=list)
    other_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def other_total(self) -> int:
        return sum(self.other_counts.values())


class PendingRelease(BaseModel):
    """投稿したかどうか確認できていないリリース。

    投稿の直前に記録して push し、投稿できたら外す。残っていれば、投稿の途中で落ちたか、
    Discord の応答から結果が分からなかったことを表す。二重投稿を避けるため自動では再送せず、
    手動実行の resolve_pending と resolve_target（release_id）で 1 件ずつ解消する。
    """

    release_id: int
    tag_name: str
    since: datetime
    # 確認依頼を Discord に投稿済みか（1 件につき 1 回だけ投稿する）
    alerted: bool = False


class Delivery(BaseModel):
    """投稿済みのリリースと Discord のメッセージ ID。"""

    release_id: int
    tag_name: str
    # resolve_pending=skip で処理済みにしたときは None
    message_id: str | None = None
    delivered_at: datetime


class State(BaseModel):
    """state.json の構造。"""

    last_release_id: int | None = None
    last_tag_name: str | None = None
    last_published_at: datetime | None = None
    pending: list[PendingRelease] = Field(default_factory=list)
    # 直近の投稿（古い順。main.MAX_DELIVERIES_KEPT 件まで残す）
    deliveries: list[Delivery] = Field(default_factory=list)


class TranslationResponse(BaseModel):
    """Claude から構造化出力で受け取る翻訳結果の構造。"""

    translations: list[str] = Field(
        description=(
            "入力された英語原文と同じ長さ・同じ順序の日本語訳配列。"
            "各要素はラベル + 半角スペース + 日本語本文（80 文字以内）の形式。"
        ),
    )
