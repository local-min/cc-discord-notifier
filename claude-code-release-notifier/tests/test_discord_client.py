"""discord_client.py のユニットテスト。"""

from __future__ import annotations

from datetime import UTC, datetime

from notifier.discord_client import (
    COLOR_ADDED,
    COLOR_BREAKING,
    COLOR_NEUTRAL,
    build_embed,
)
from notifier.models import GitHubRelease, ParsedRelease


def _make_release() -> GitHubRelease:
    return GitHubRelease(
        id=1,
        tag_name="v2.1.81",
        name="v2.1.81",
        html_url="https://github.com/anthropics/claude-code/releases/tag/v2.1.81",
        body="",
        published_at=datetime(2026, 4, 23, 3, 0, 0, tzinfo=UTC),
    )


def test_color_breaking() -> None:
    parsed = ParsedRelease(added=["Added X"], breaking=["Breaking Y"])
    embed = build_embed(_make_release(), parsed, ["Added X 訳"], ["Breaking Y 訳"])
    assert embed["color"] == COLOR_BREAKING


def test_color_added() -> None:
    parsed = ParsedRelease(added=["Added X"])
    embed = build_embed(_make_release(), parsed, ["Added X 訳"], [])
    assert embed["color"] == COLOR_ADDED
    assert len(embed["fields"]) == 1
    assert embed["fields"][0]["name"] == "新機能"


def test_color_neutral_and_other_counts() -> None:
    parsed = ParsedRelease(other_counts={"Fixed": 3, "Improved": 2})
    embed = build_embed(_make_release(), parsed, [], [])
    assert embed["color"] == COLOR_NEUTRAL
    assert "その他 5 件" in embed["description"]
    assert embed["fields"] == []


def test_footer_is_jst() -> None:
    parsed = ParsedRelease(added=["Added X"])
    embed = build_embed(_make_release(), parsed, ["Added X 訳"], [])
    # UTC 03:00 → JST 12:00
    assert "12:00 JST" in embed["footer"]["text"]


def test_truncates_to_five_items() -> None:
    added = [f"Added item {i}" for i in range(8)]
    parsed = ParsedRelease(added=added)
    added_ja = [f"Added 項目 {i}" for i in range(8)]
    embed = build_embed(_make_release(), parsed, added_ja, [])
    value = embed["fields"][0]["value"]
    assert "他 3 件" in value
    assert value.count("・") == 5


# ---- post_embed --------------------------------------------------------------

import httpx  # noqa: E402
import pytest  # noqa: E402

from notifier import discord_client  # noqa: E402
from notifier.discord_client import (  # noqa: E402
    DeliveryError,
    DeliveryUnknown,
    build_hold_alert,
    post_embed,
)

WEBHOOK = "https://discord.com/api/webhooks/123/secret-token?thread_id=9"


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
    assert post_embed(WEBHOOK, {"title": "x"}, client=client) == "m-1"
    # 既存のクエリ（thread_id）を残したまま wait=true を付ける
    assert urls == ["https://discord.com/api/webhooks/123/secret-token?thread_id=9&wait=true"]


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


def test_build_hold_alert_lists_release_ids_and_how_to_resolve() -> None:
    embed = build_hold_alert([(101, "v1.0.1"), (102, "v1.0.2")], workflow="notify")
    description = embed["description"]
    assert "`notify`" in description
    assert "`resolve_pending`" in description and "`resolve_target`" in description
    assert "`deliver`" in description and "`skip`" in description
    assert embed["fields"][0]["value"] == "・`101`（v1.0.1）\n・`102`（v1.0.2）"
