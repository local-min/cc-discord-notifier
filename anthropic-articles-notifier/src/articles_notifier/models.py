"""pydantic モデル定義。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Article(BaseModel):
    """通知対象の記事 1 件。URL を記事の識別子として扱う。"""

    url: str
    title: str
    summary: str | None = None
    published_at: datetime | None = None
    author: str | None = None
    category: str | None = None
    image_url: str | None = None


class PendingArticle(BaseModel):
    """配信を保留している記事。自動では投稿し直さず、手動実行の resolve_pending と
    resolve_target で 1 件ずつ解消する。

    reason:
        unconfirmed: 投稿の直前に記録したまま残っている。投稿されたか分からない
            （または投稿し直しに失敗した）。
        bulk: 1 回で未知の記事が多すぎた（サイトの URL 変更などの可能性）。
    """

    url: str
    since: datetime
    reason: Literal["unconfirmed", "bulk"] = "unconfirmed"
    # 確認依頼を Discord に投稿済みか（1 件につき 1 回だけ投稿する）
    alerted: bool = False


class Delivery(BaseModel):
    """投稿済みの記事と Discord のメッセージ ID。"""

    url: str
    # resolve_pending=skip で既読にしたときは None
    message_id: str | None = None
    delivered_at: datetime


class SourceState(BaseModel):
    """配信元ごとの状態。既に把握済みの記事 URL を保持する。"""

    seen: list[str] = Field(default_factory=list)
    pending: list[PendingArticle] = Field(default_factory=list)
    # 直近の投稿（古い順。main.MAX_DELIVERIES_KEPT 件まで残す）
    deliveries: list[Delivery] = Field(default_factory=list)


class State(BaseModel):
    """state.json の構造。キーは配信元の key（例: "claude_dev"）。"""

    sources: dict[str, SourceState] = Field(default_factory=dict)


class ArticleTranslation(BaseModel):
    """Claude から構造化出力で受け取る翻訳結果。"""

    title_ja: str = Field(description="記事タイトルの日本語訳")
    summary_ja: str = Field(description="概要の日本語訳。入力の概要が空の場合は空文字")
