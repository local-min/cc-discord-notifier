"""Discord Webhook クライアント。"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx

from .models import GitHubRelease, ParsedRelease

logger = logging.getLogger(__name__)

COLOR_BREAKING = 0xE74C3C
COLOR_ADDED = 0x2ECC71
COLOR_NEUTRAL = 0x95A5A6

_DESC_MAX = 4096
_FIELD_VALUE_MAX = 1024
_EMBED_TOTAL_MAX = 6000
_MAX_RETRIES = 3
_BACKOFF_BASE = 2.0
_MAX_FIELD_ITEMS = 5


def _pick_color(parsed: ParsedRelease) -> int:
    if parsed.breaking:
        return COLOR_BREAKING
    if parsed.added:
        return COLOR_ADDED
    return COLOR_NEUTRAL


def _format_bullets(items: list[str], max_items: int = _MAX_FIELD_ITEMS) -> str:
    """Discord field.value 用の箇条書き文字列を組み立てる。

    1,024 字上限と 5 項目上限の双方で切り詰め、残件は "他 N 件" と付記する。
    """
    if not items:
        return ""
    lines: list[str] = []
    remainder = 0
    for i, item in enumerate(items):
        if i >= max_items:
            remainder = len(items) - i
            break
        lines.append(f"・{item}")

    while lines:
        rendered = "\n".join(lines)
        if remainder > 0:
            rendered += f"\n…他 {remainder} 件"
        if len(rendered) <= _FIELD_VALUE_MAX:
            return rendered
        dropped = lines.pop()
        remainder += 1
        logger.info("field.value の上限超過により 1 項目を省略: %s", dropped[:40])

    return f"…他 {remainder} 件"


def _format_description(parsed: ParsedRelease) -> str:
    parts = [
        f"新機能 {len(parsed.added)} 件",
        f"Breaking {len(parsed.breaking)} 件",
    ]
    if parsed.other_total:
        details = "、".join(f"{k} {v}" for k, v in parsed.other_counts.items())
        parts.append(f"その他 {parsed.other_total} 件（{details}）")
    else:
        parts.append("その他 0 件")
    return "、".join(parts)


def _format_footer_date(published_at: datetime) -> str:
    jst = ZoneInfo("Asia/Tokyo")
    dt = published_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(jst).strftime("%Y-%m-%d %H:%M JST")


def build_embed(
    release: GitHubRelease,
    parsed: ParsedRelease,
    added_ja: list[str],
    breaking_ja: list[str],
) -> dict:
    """Discord Embed ペイロードを構築する。"""
    title = f"Claude Code {release.tag_name}"
    description = _format_description(parsed)[:_DESC_MAX]
    color = _pick_color(parsed)

    fields: list[dict] = []
    if added_ja:
        value = _format_bullets(added_ja)
        if value:
            fields.append({"name": "新機能", "value": value, "inline": False})
    if breaking_ja:
        value = _format_bullets(breaking_ja)
        if value:
            fields.append({"name": "Breaking Changes", "value": value, "inline": False})

    embed = {
        "title": title,
        "url": release.html_url,
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {"text": _format_footer_date(release.published_at)},
    }
    _enforce_total_limit(embed)
    return embed


def _enforce_total_limit(embed: dict) -> None:
    """Embed 全体 6,000 字制限への保険。超過時は fields を末尾から削る。"""
    while _embed_total_length(embed) > _EMBED_TOTAL_MAX and embed["fields"]:
        dropped = embed["fields"].pop()
        logger.warning("embed 6,000 字上限超過のため field を削除: %s", dropped.get("name"))


def _embed_total_length(embed: dict) -> int:
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += len(embed.get("footer", {}).get("text", ""))
    for f in embed.get("fields", []):
        total += len(f.get("name", "")) + len(f.get("value", ""))
    return total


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
            # 例外やレスポンスは URL を含み得るため、ログやエラーには例外クラス名と
            # 状態コードだけを出す。webhook URL はパス部にトークンを保持しており、
            # public リポジトリの Actions ログへ流出すれば投稿権限が奪取されるため。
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


def build_hold_alert(held: list[tuple[int, str]], *, workflow: str) -> dict:
    """確認待ちの投稿があることを知らせる Embed を組み立てる。

    held は保留中のリリースの (release_id, タグ名)。release_id は resolve_target に指定する値。
    """
    description = (
        "次の通知は、投稿されたか確認できなかった（または投稿し直しに失敗した）ため、"
        "二重投稿を避けて保留しています。\n"
        "このチャンネルに投稿があるか確かめ、GitHub Actions の "
        f"`{workflow}` ワークフローを、`resolve_pending` と `resolve_target` を指定して"
        "手動実行してください。`resolve_target` には下の release_id（タグ名ではなく数値）を"
        " 1 件だけ指定します。1 回の実行で解消されるのは指定した 1 件だけです。\n"
        "・投稿がない: `deliver`（投稿する）\n"
        "・投稿がある: `skip`（投稿せずに処理済みにする）"
    )
    items = [f"`{release_id}`（{tag_name}）" for release_id, tag_name in held]
    return {
        "title": "通知の確認が必要です",
        "description": description[:_DESC_MAX],
        "color": COLOR_HOLD,
        "fields": [
            {
                "name": "保留中（release_id とタグ）",
                "value": _format_bullets(items, max_items=10),
                "inline": False,
            }
        ],
    }
