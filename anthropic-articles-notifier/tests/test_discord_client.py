"""discord_client のテスト。"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from articles_notifier import discord_client
from articles_notifier.discord_client import (
    DeliveryError,
    DeliveryUnknown,
    build_embed,
    build_hold_alert,
    post_embed,
)
from articles_notifier.models import Article, ArticleTranslation

WEBHOOK = "https://discord.com/api/webhooks/123/secret-token"


def _embed(**overrides) -> dict:
    article = Article(
        url="https://claude.dev/blog/post/",
        title="English title",
        published_at=datetime(2026, 11, 17, 12, 0, tzinfo=UTC),
        author="Jane Doe",
        category="Engineering",
        **overrides,
    )
    translation = ArticleTranslation(title_ja="日本語タイトル", summary_ja="日本語の概要")
    return build_embed(
        article,
        translation,
        source_label="claude.dev Blog",
        source_url="https://claude.dev/",
        color=0xD97757,
    )


def test_build_embed_structure() -> None:
    embed = _embed()
    assert embed["author"] == {"name": "claude.dev Blog", "url": "https://claude.dev/"}
    assert embed["title"] == "日本語タイトル"
    assert embed["url"] == "https://claude.dev/blog/post/"
    assert embed["description"] == "日本語の概要"
    assert embed["fields"] == [{"name": "原題", "value": "English title", "inline": False}]
    assert embed["footer"]["text"] == "Engineering · Jane Doe · 2026-11-17"
    assert "thumbnail" not in embed


def test_build_embed_with_image_and_without_summary() -> None:
    article = Article(url="https://x/r", title="T", image_url="https://img/x.jpg")
    embed = build_embed(
        article,
        ArticleTranslation(title_ja="訳", summary_ja=""),
        source_label="L",
        source_url="https://x/",
        color=1,
    )
    assert embed["thumbnail"] == {"url": "https://img/x.jpg"}
    assert "description" not in embed
    assert "footer" not in embed


def test_build_embed_truncates_long_title() -> None:
    article = Article(url="https://x/r", title="T")
    embed = build_embed(
        article,
        ArticleTranslation(title_ja="あ" * 300, summary_ja=""),
        source_label="L",
        source_url="https://x/",
        color=1,
    )
    assert len(embed["title"]) == 256
    assert embed["title"].endswith("…")


def _client(outcomes: list) -> tuple[httpx.Client, list[str]]:
    """outcomes の要素を順に返す（int は状態コード、例外はそのまま送出）。"""
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        outcome = outcomes[len(urls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        body = {"id": "m-1"} if 200 <= outcome < 300 else {"message": "x"}
        return httpx.Response(outcome, json=body, headers={"Retry-After": "0"})

    return httpx.Client(transport=httpx.MockTransport(handler)), urls


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discord_client.time, "sleep", lambda _: None)


def test_post_embed_waits_and_returns_message_id() -> None:
    client, urls = _client([200])
    assert post_embed(WEBHOOK + "?thread_id=9", {"title": "x"}, client=client) == "m-1"
    # 既存のクエリ（thread_id）を残したまま wait=true を付ける
    assert urls == [WEBHOOK + "?thread_id=9&wait=true"]


@pytest.mark.parametrize("first", [429, httpx.ConnectError("refused")])
def test_post_embed_retries_only_when_not_sent(first) -> None:
    client, urls = _client([first, 200])
    assert post_embed(WEBHOOK, {"title": "x"}, client=client) == "m-1"
    assert len(urls) == 2


@pytest.mark.parametrize("outcome", [500, 503, httpx.ReadTimeout("slow")])
def test_post_embed_does_not_retry_when_outcome_is_unknown(outcome) -> None:
    client, urls = _client([outcome, 200])
    with pytest.raises(DeliveryUnknown) as exc_info:
        post_embed(WEBHOOK, {"title": "x"}, client=client)
    assert len(urls) == 1  # 送り直すと二重投稿になり得る
    assert "secret-token" not in str(exc_info.value)


def test_post_embed_rejected_or_unreachable_is_delivery_error() -> None:
    client, _ = _client([404])
    with pytest.raises(DeliveryError) as exc_info:
        post_embed(WEBHOOK, {"title": "x"}, client=client)
    assert "secret-token" not in str(exc_info.value)

    refused = httpx.ConnectError("refused")
    client, urls = _client([refused, refused, refused])
    with pytest.raises(DeliveryError):
        post_embed(WEBHOOK, {"title": "x"}, client=client)
    assert len(urls) == 3


def test_build_hold_alert_lists_targets_and_how_to_resolve() -> None:
    embed = build_hold_alert(
        ["claude_dev https://x/a"], ["research https://x/b"], workflow="articles"
    )
    description = embed["description"]
    assert "`articles`" in description
    assert "`resolve_pending`" in description and "`resolve_target`" in description
    assert "`deliver`" in description and "`skip`" in description
    assert [f["value"] for f in embed["fields"]] == [
        "・`claude_dev https://x/a`",
        "・`research https://x/b`",
    ]


def test_build_hold_alert_shortens_long_lists() -> None:
    keys = [f"research https://www.anthropic.com/research/{'x' * 80}-{i}" for i in range(25)]
    embed = build_hold_alert([], keys, workflow="articles")
    (field,) = embed["fields"]
    assert "25 件" in field["name"]
    value = field["value"]
    assert len(value) <= 1024
    shown = value.count("・`")
    assert 0 < shown <= 10
    assert value.endswith(f"…他 {25 - shown} 件（すべての対象キーは Actions のログにある）")
