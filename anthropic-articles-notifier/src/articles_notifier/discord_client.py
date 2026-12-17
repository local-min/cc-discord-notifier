"""Discord Webhook クライアント。"""

from __future__ import annotations

import logging
import time
from datetime import UTC

import httpx

from .models import Article, ArticleTranslation

logger = logging.getLogger(__name__)

_TITLE_MAX = 256
_DESC_MAX = 4096
_FIELD_VALUE_MAX = 1024
_FOOTER_MAX = 2048
_MAX_RETRIES = 3
_BACKOFF_BASE = 2.0


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _footer(article: Article) -> str:
    parts: list[str] = []
    if article.category:
        parts.append(article.category)
    if article.author:
        parts.append(article.author)
    if article.published_at:
        # 配信元の公開日時は日付だけが意味を持つ（時刻は 00:00 / 12:00 固定）ため日付のみ表示
        dt = article.published_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        parts.append(dt.astimezone(UTC).strftime("%Y-%m-%d"))
    return " · ".join(parts)


def build_embed(
    article: Article,
    translation: ArticleTranslation,
    *,
    source_label: str,
    source_url: str,
    color: int,
) -> dict:
    """Discord Embed ペイロードを組み立てる。"""
    embed: dict = {
        "author": {"name": source_label, "url": source_url},
        "title": _truncate(translation.title_ja, _TITLE_MAX),
        "url": article.url,
        "color": color,
        "fields": [
            {"name": "原題", "value": _truncate(article.title, _FIELD_VALUE_MAX), "inline": False}
        ],
    }
    if translation.summary_ja:
        embed["description"] = _truncate(translation.summary_ja, _DESC_MAX)
    footer = _footer(article)
    if footer:
        embed["footer"] = {"text": _truncate(footer, _FOOTER_MAX)}
    if article.image_url:
        embed["thumbnail"] = {"url": article.image_url}
    return embed


class DeliveryError(RuntimeError):
    """Discord が投稿を受け付けなかった。投稿されていないので、あとで送り直してよい。"""


class DeliveryUnknown(RuntimeError):
    """投稿されたかどうか分からない。送り直すと二重投稿になり得る。"""


# 接続を確立する前の失敗。リクエストは Discord に届いていないので再試行してよい
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def post_embed(
    webhook_url: str,
    embed: dict,
    *,
    client: httpx.Client | None = None,
) -> str | None:
    """Webhook へ Embed を投稿し、作成されたメッセージの ID を返す。

    `wait=true` を付け、Discord がメッセージを保存してから応答させる（付けないと、
    保存に失敗してもエラーにならない）。再試行するのは、リクエストが届いていないと
    分かっている場合（接続前の失敗と 429）だけ。応答待ちのタイムアウトや 5xx は
    投稿された可能性があるため、再試行せず DeliveryUnknown を送出する。

    Raises:
        DeliveryError: 投稿されていない（4xx、または再試行しても接続できない）。
        DeliveryUnknown: 投稿されたかどうか分からない。
    """
    # Webhook URL の既存のクエリ（thread_id など）を残したまま wait=true を足す
    url = httpx.URL(webhook_url).copy_set_param("wait", "true")
    payload = {"embeds": [embed]}

    owns = client is None
    if owns:
        client = httpx.Client(timeout=30.0)
    try:
        for attempt in range(1, _MAX_RETRIES + 1):
            # 例外やレスポンスは URL を含み得るため、ログやエラーには例外クラス名と状態コードだけ
            # を出す。Webhook URL はパスにトークンを含み、Public リポジトリの Actions ログに出ると
            # 投稿権限を奪われるため。
            try:
                resp = client.post(url, json=payload)
            except _NOT_SENT_ERRORS as e:
                logger.warning("Discord に接続できない (attempt %d): %s", attempt, type(e).__name__)
                if attempt < _MAX_RETRIES:
                    time.sleep(_BACKOFF_BASE**attempt)
                continue
            except httpx.HTTPError as e:
                raise DeliveryUnknown(f"Discord の応答を確認できない: {type(e).__name__}") from None
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "1") or 1)
                logger.warning("Discord 429: Retry-After=%s sec で再試行", retry_after)
                time.sleep(min(retry_after, 30.0))
                continue
            if 200 <= resp.status_code < 300:
                return _message_id(resp)
            if resp.status_code >= 500:
                raise DeliveryUnknown(f"Discord が {resp.status_code} を返した")
            raise DeliveryError(f"Discord Webhook が {resp.status_code} を返した")
        raise DeliveryError("Discord Webhook へ再試行しても送れなかった")
    finally:
        if owns:
            client.close()


def _message_id(resp: httpx.Response) -> str | None:
    try:
        message_id = resp.json().get("id")
    except ValueError:
        return None
    return str(message_id) if message_id else None


COLOR_HOLD = 0xF1C40F
_ALERT_ITEMS_MAX = 10


def _format_targets(keys: list[str]) -> str:
    """resolve_target に指定するキーを、コピーしやすいようコード表記の箇条書きにする。

    10 件と field.value の上限に収まる分だけ並べ、残りは件数だけ示す（全件はログに出す）。
    """
    lines: list[str] = []
    for key in keys[:_ALERT_ITEMS_MAX]:
        line = f"・`{key}`"
        # 「…他 N 件」の行を足せる余裕を残す
        if len("\n".join([*lines, line])) > _FIELD_VALUE_MAX - 64:
            break
        lines.append(line)
    rest = len(keys) - len(lines)
    if rest:
        lines.append(f"…他 {rest} 件（すべての対象キーは Actions のログにある）")
    return "\n".join(lines)


def build_hold_alert(
    unconfirmed: list[str],
    bulk: list[str],
    *,
    workflow: str,
) -> dict:
    """配信を保留している記事があることを知らせる Embed を組み立てる。

    unconfirmed は投稿されたか確認できなかった（または投稿し直しに失敗した）記事、bulk は
    未知の記事が多すぎて保留した記事。どちらも resolve_target に指定するキーで渡す。
    """
    lines = [
        "次の記事の配信を、二重投稿や大量の誤通知を避けるため保留しています。",
        f"確認のうえ、GitHub Actions の `{workflow}` ワークフローを、`resolve_pending` と"
        " `resolve_target` を指定して手動実行してください。",
        "`resolve_target` には下の対象キー（配信元キー + 半角スペース + URL）を 1 件だけ"
        "指定します。1 回の実行で解消されるのは指定した 1 件だけです。",
        "・投稿する: `deliver`（公開から日が経った記事は、通常どおり投稿せずに既読にする）",
        "・投稿せずに既読にする: `skip`",
    ]
    fields: list[dict] = []
    if unconfirmed:
        fields.append(
            {
                "name": "投稿されたか確認できなかった、または投稿し直しに失敗した記事"
                f" {len(unconfirmed)} 件（チャンネルに投稿があれば skip）",
                "value": _format_targets(unconfirmed),
                "inline": False,
            }
        )
    if bulk:
        fields.append(
            {
                "name": f"一度に見つかった未知の記事 {len(bulk)} 件（サイトの URL 変更なら skip）",
                "value": _format_targets(bulk),
                "inline": False,
            }
        )
    return {
        "title": "記事通知の確認が必要です",
        "description": _truncate("\n".join(lines), _DESC_MAX),
        "color": COLOR_HOLD,
        "fields": fields,
    }
