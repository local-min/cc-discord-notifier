"""定期実行ワークフローのエントリポイント。

二重投稿を防ぐため、記事 1 件ごとに次の順で処理する。

1. 翻訳して Embed を組み立てる。
2. 投稿の直前に、その記事を「保留」として state に記録して push する。
3. Discord に投稿する（`wait=true` でメッセージ ID を受け取る）。
4. 投稿できたら保留を外し、既読とメッセージ ID を記録して push する。

3 で投稿されなかったと分かれば保留を外し、次回また試す。投稿されたか分からないとき
（応答待ちのタイムアウトなど）や 3 と 4 の間で落ちたときは保留が残る。保留中の記事は
自動では送り直さず、Discord に確認依頼を 1 回だけ投稿し、手動実行の resolve_pending で解消する。
"""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from . import discord_client
from .config import Config, ConfigError
from .discord_client import DeliveryError, DeliveryUnknown
from .http import new_client
from .models import Article, ArticleTranslation, Delivery, PendingArticle, SourceState, State
from .sources import Source, SourceError, all_sources
from .state import load_state, save_state

logger = logging.getLogger("articles_notifier")

# 1 回で見つかった未知の記事がこれを超えたら、サイト構成の変更（URL の一斉変更など）の
# 可能性があるため、投稿せずに保留して確認を求める。大量の誤通知を防ぐための安全弁。
MAX_NEW_PER_RUN = 20
# state.json に残す、配信元ごとの直近の投稿の件数
MAX_DELIVERIES_KEPT = 20
_COMMIT_TIMEOUT_SECONDS = 180

Translate = Callable[[Article], ArticleTranslation]
# 投稿して Discord のメッセージ ID を返す（dry run では投稿せず None）
Post = Callable[[dict], str | None]
# state を保存する。メッセージを渡したときは commit・push まで行う
Persist = Callable[[str | None], None]


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _build(source: Source, article: Article, translate: Translate) -> dict:
    return discord_client.build_embed(
        article,
        translate(article),
        source_label=source.label,
        source_url=source.home_url,
        color=source.color,
    )


def _hold(current: SourceState, url: str, now: datetime) -> None:
    for pending in current.pending:
        if pending.url == url:
            # 投稿し直すときは、また結果が分からなければ改めて知らせる
            pending.reason = "unconfirmed"
            pending.alerted = False
            return
    current.pending.append(PendingArticle(url=url, since=now))


def _unhold(current: SourceState, url: str) -> None:
    current.pending = [p for p in current.pending if p.url != url]


def _record(current: SourceState, url: str, message_id: str | None, now: datetime) -> None:
    """保留を外し、既読として記録する。"""
    _unhold(current, url)
    current.seen.append(url)
    current.deliveries.append(Delivery(url=url, message_id=message_id, delivered_at=now))
    current.deliveries = current.deliveries[-MAX_DELIVERIES_KEPT:]


def _deliver(
    source: Source,
    article: Article,
    current: SourceState,
    *,
    translate: Translate,
    post: Post,
    persist: Persist,
    now: datetime,
) -> None:
    """記事を 1 件投稿する。

    Raises:
        DeliveryError: 投稿されなかった（保留は外したので、次回また試す）。
        DeliveryUnknown: 投稿されたか分からない（保留のまま残す）。
    """
    embed = _build(source, article, translate)
    _hold(current, article.url, now)
    try:
        persist(f"chore(articles-state): hold {article.url} before posting")
    except Exception:
        # 保留を push できなければ投稿しない。投稿していない保留が残らないよう取り消す
        _unhold(current, article.url)
        persist(None)
        raise
    try:
        message_id = post(embed)
    except DeliveryError:
        _unhold(current, article.url)
        persist(f"chore(articles-state): unhold {article.url} after failed post")
        raise
    _record(current, article.url, message_id, now)
    persist(f"chore(articles-state): mark {article.url} as delivered")
    logger.info("%s: 配信完了 %s (message_id=%s)", source.label, article.url, message_id)


def process_source(
    source: Source,
    http: httpx.Client,
    state: State,
    *,
    max_age_days: int,
    preview: bool,
    translate: Translate,
    post: Post,
    persist: Persist,
    now: datetime,
    resolve: str = "none",
) -> bool:
    """1 配信元分の処理。すべて成功したら True を返す。"""
    urls = source.discover(http)
    if not urls:
        # サイト構成が変わって 1 件も取れなくなった可能性が高い。黙って成功扱いにせず失敗させる。
        raise SourceError(f"{source.label}: 記事 URL を 1 件も取得できなかった")
    logger.info("%s: 公開中 %d 件", source.label, len(urls))

    if preview:
        logger.info("%s: プレビューとして先頭 1 件を処理（state は更新しない）", source.label)
        post(_build(source, source.load(http, urls[0]), translate))
        return True

    current = state.sources.get(source.key)
    if current is None:
        # 初回は過去記事の遡及配信を避け、現在の全件を既読にするだけ
        state.sources[source.key] = SourceState(seen=list(urls))
        persist(None)
        logger.info("%s: 初回のため %d 件を既読として登録（配信なし）", source.label, len(urls))
        return True

    if current.pending and resolve == "skip":
        logger.info("%s: 保留中の %d 件を投稿せずに既読にする", source.label, len(current.pending))
        for pending in list(current.pending):
            _record(current, pending.url, None, now)
        persist(None)

    retry: list[str] = []
    if current.pending and resolve == "deliver":
        retry = [p.url for p in current.pending]
        logger.info("%s: 保留中の %d 件を投稿し直す", source.label, len(retry))

    held = {p.url for p in current.pending}
    seen = set(current.seen)
    new_urls = retry + [u for u in urls if u not in seen and u not in held]
    logger.info("%s: 未知の記事 %d 件（保留中 %d 件）", source.label, len(new_urls), len(held))
    if not new_urls:
        return True

    if not retry and len(new_urls) > MAX_NEW_PER_RUN:
        logger.warning(
            "%s: 未知の記事が %d 件（上限 %d）。URL の一斉変更の可能性があるため保留する",
            source.label,
            len(new_urls),
            MAX_NEW_PER_RUN,
        )
        current.pending.extend(PendingArticle(url=u, since=now, reason="bulk") for u in new_urls)
        persist(None)
        return True

    ok = True
    articles: list[Article] = []
    for url in new_urls:
        try:
            articles.append(source.load(http, url))
        except Exception as e:
            # 既読にはしないので次回また試す。他の新着記事の配信は続ける
            logger.error("%s: 記事情報の取得に失敗 %s: %s", source.label, url, e)
            ok = False

    cutoff = now - timedelta(days=max_age_days)
    fresh: list[Article] = []
    stale: list[Article] = []
    for a in articles:
        (stale if a.published_at and a.published_at < cutoff else fresh).append(a)
    if stale:
        for a in stale:
            logger.info(
                "%s: 公開日が %d 日より前のため通知せず既読にする %s (%s)",
                source.label,
                max_age_days,
                a.url,
                a.published_at.date() if a.published_at else "-",
            )
            _unhold(current, a.url)
            current.seen.append(a.url)
        persist(None)

    # 古い記事から順に投稿する
    fresh.sort(key=lambda a: a.published_at or now)
    for article in fresh:
        try:
            _deliver(
                source,
                article,
                current,
                translate=translate,
                post=post,
                persist=persist,
                now=now,
            )
        except DeliveryUnknown as e:
            logger.error(
                "%s: 投稿されたか分からないため保留にした %s: %s", source.label, article.url, e
            )
            return False
        except Exception as e:
            logger.exception("%s: 配信に失敗 %s: %s", source.label, article.url, e)
            return False
    return ok


def alert_pending(
    state: State,
    labels: dict[str, str],
    *,
    post: Post,
    persist: Persist,
) -> None:
    """まだ知らせていない保留を Discord に知らせる。失敗しても次回また試す。"""
    unconfirmed: list[str] = []
    bulk: dict[str, int] = {}
    targets: list[PendingArticle] = []
    for key, src in sorted(state.sources.items()):
        label = labels.get(key, key)
        if src.pending:
            logger.warning(
                "%s: 保留中 %d 件（resolve_pending で解消する）", label, len(src.pending)
            )
        for pending in src.pending:
            if pending.alerted:
                continue
            targets.append(pending)
            if pending.reason == "bulk":
                bulk[label] = bulk.get(label, 0) + 1
            else:
                unconfirmed.append(pending.url)
    if not targets:
        return
    embed = discord_client.build_hold_alert(unconfirmed, bulk, workflow="articles")
    try:
        post(embed)
    except Exception as e:
        logger.warning("確認依頼の投稿に失敗（次回また試す）: %s", type(e).__name__)
        return
    for pending in targets:
        pending.alerted = True
    try:
        persist("chore(articles-state): record hold alert")
    except Exception as e:
        logger.warning("確認依頼の記録の保存に失敗: %s", type(e).__name__)


def run() -> int:
    _configure_logging()
    try:
        config = Config.from_env()
    except ConfigError as e:
        logger.error("設定エラー: %s", e)
        return 2

    state = load_state(config.state_path)
    for key, src in state.sources.items():
        logger.info("state: %s 既読 %d 件、保留 %d 件", key, len(src.seen), len(src.pending))

    claude_client = None

    def translate(article: Article) -> ArticleTranslation:
        nonlocal claude_client
        from .summarizer import new_client, translate_article

        if claude_client is None:
            claude_client = new_client(config.anthropic_api_key)
        return translate_article(claude_client, article)

    def post(embed: dict) -> str | None:
        if config.dry_run:
            logger.info("DRY_RUN: Discord 投稿をスキップ (embed=%s)", embed)
            return None
        return discord_client.post_embed(config.discord_webhook_url, embed)

    def persist(message: str | None) -> None:
        if config.dry_run or config.preview:
            logger.info("DRY_RUN / PREVIEW: state の保存をスキップ")
            return
        save_state(config.state_path, state)
        if message and config.state_commit_command:
            subprocess.run(
                [config.state_commit_command, config.state_path, message],
                check=True,
                timeout=_COMMIT_TIMEOUT_SECONDS,
            )

    now = datetime.now(UTC)
    failed = False
    sources = all_sources()
    with new_client() as http:
        try:
            for source in sources:
                try:
                    ok = process_source(
                        source,
                        http,
                        state,
                        max_age_days=config.max_age_days,
                        preview=config.preview,
                        translate=translate,
                        post=post,
                        persist=persist,
                        now=now,
                        resolve=config.resolve_pending,
                    )
                except Exception as e:
                    # 1 つの配信元の失敗で他の配信元を止めない
                    logger.exception("%s: 処理に失敗: %s", source.label, e)
                    ok = False
                failed = failed or not ok
        finally:
            if not config.preview:
                alert_pending(state, {s.key: s.label for s in sources}, post=post, persist=persist)

    return 1 if failed else 0


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
