"""定期実行ワークフローのエントリポイント。

二重投稿を防ぐため、1 リリースごとに次の順で処理する。

1. 翻訳して Embed を組み立てる。
2. 投稿の直前に、そのリリースを「保留」として state に記録して push する。
3. Discord に投稿する（`wait=true` でメッセージ ID を受け取る）。
4. 投稿できたら保留を外し、処理済みとメッセージ ID を記録して push する。

3 で投稿されなかったと分かれば保留を外し、次回また試す。投稿されたか分からないとき
（応答待ちのタイムアウトなど）や 3 と 4 の間で落ちたときは保留が残る。保留中のリリースは
自動では送り直さず、Discord に確認依頼を 1 回だけ投稿する。保留は手動実行の resolve_pending と
resolve_target（release_id）で 1 件ずつ解消する（まとめて解消すると、投稿済みのリリースを
送り直したり、未投稿のリリースを処理済みにしたりしかねないため）。
"""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import UTC, datetime

from . import discord_client
from .config import Config, ConfigError
from .discord_client import DeliveryError, DeliveryUnknown
from .github_client import ReleaseNotFound, fetch_release, fetch_releases
from .models import Delivery, GitHubRelease, ParsedRelease, PendingRelease, State
from .parser import parse_release_body
from .state import load_state, save_state
from .summarizer import translate_release_items

logger = logging.getLogger("notifier")

# state.json に残す直近の投稿の件数
MAX_DELIVERIES_KEPT = 20
_COMMIT_TIMEOUT_SECONDS = 180


class TargetError(RuntimeError):
    """resolve_target が保留中のリリース 1 件を指していない。"""


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _build_translations(
    claude_client,
    parsed: ParsedRelease,
) -> tuple[list[str], list[str]]:
    """Added/Breaking をバッチで一括翻訳し、分割して返す。"""
    combined = parsed.added + parsed.breaking
    if not combined:
        return [], []
    translated = translate_release_items(claude_client, combined)
    added_ja = translated[: len(parsed.added)]
    breaking_ja = translated[len(parsed.added) :]
    return added_ja, breaking_ja


def _build_embed(release: GitHubRelease, claude_client) -> dict:
    parsed = parse_release_body(release.body)
    logger.info(
        "パース結果: Added=%d, Breaking=%d, Other=%d",
        len(parsed.added),
        len(parsed.breaking),
        parsed.other_total,
    )
    if parsed.added or parsed.breaking:
        added_ja, breaking_ja = _build_translations(claude_client, parsed)
    else:
        added_ja, breaking_ja = [], []
    return discord_client.build_embed(release, parsed, added_ja, breaking_ja)


# ---- state の保存 ------------------------------------------------------------


def _commit(config: Config, message: str) -> None:
    """state.json を commit・push する。コマンドが未設定なら何もしない（ローカル実行）。"""
    if not config.state_commit_command:
        return
    subprocess.run(
        [config.state_commit_command, config.state_path, message],
        check=True,
        timeout=_COMMIT_TIMEOUT_SECONDS,
    )


def _persist(config: Config, state: State, message: str | None = None) -> None:
    """state を保存する。message があれば commit・push まで行う。dry run では何もしない。"""
    if config.dry_run:
        logger.info("DRY_RUN: state の保存をスキップ")
        return
    save_state(config.state_path, state)
    if message:
        _commit(config, message)


def find_target(state: State, release_id: int | None) -> PendingRelease:
    """resolve_target の release_id に一致する保留を返す。

    Raises:
        TargetError: 一致する保留がない、または複数ある。
    """
    matches = [p for p in state.pending if p.release_id == release_id]
    if not matches:
        raise TargetError(
            f"resolve_target の release_id={release_id} に一致する保留がない"
            "（解消済みか、ID が違う。タグ名ではなく数値の ID を指定する）"
        )
    if len(matches) > 1:
        raise TargetError(f"resolve_target の release_id={release_id} に一致する保留が複数ある")
    return matches[0]


def _hold(state: State, release: GitHubRelease) -> PendingRelease | None:
    """投稿の直前に保留として記録する。既に保留中だったリリースは、変更前の保留を返す。"""
    for pending in state.pending:
        if pending.release_id == release.id:
            previous = pending.model_copy()
            # 投稿し直すときは、また結果が分からなければ改めて知らせる
            pending.alerted = False
            return previous
    state.pending.append(
        PendingRelease(release_id=release.id, tag_name=release.tag_name, since=_now())
    )
    return None


def _unhold(state: State, release_id: int) -> None:
    state.pending = [p for p in state.pending if p.release_id != release_id]


def _restore(state: State, release_id: int, previous: PendingRelease | None) -> None:
    """投稿しなかったリリースの保留を、_hold の前の状態に戻す（元からの保留は外さない）。"""
    if previous is None:
        _unhold(state, release_id)
    else:
        state.pending = [previous if p.release_id == release_id else p for p in state.pending]


def _mark_done(state: State, release: GitHubRelease, message_id: str | None) -> None:
    """保留を外し、処理済みとして記録する。古いリリースでは既読の位置を戻さない。"""
    _unhold(state, release.id)
    if state.last_release_id is None or release.id > state.last_release_id:
        state.last_release_id = release.id
        state.last_tag_name = release.tag_name
        state.last_published_at = release.published_at
    state.deliveries.append(
        Delivery(
            release_id=release.id,
            tag_name=release.tag_name,
            message_id=message_id,
            delivered_at=_now(),
        )
    )
    state.deliveries = state.deliveries[-MAX_DELIVERIES_KEPT:]


# ---- 配信 --------------------------------------------------------------------


def _deliver(release: GitHubRelease, config: Config, state: State, claude_client) -> None:
    """1 リリースを投稿する。

    既に保留中のリリース（resolve_pending=deliver で投稿し直すもの）は、投稿できなかったときも
    保留のまま残す。保留を外すと、次回の定期実行で自動的に投稿されたり（既読の位置より新しい
    場合）、二度と拾えなくなったり（古い場合）するため。

    Raises:
        DeliveryError: 投稿されなかった（新しいリリースは保留を外したので、次回また試す）。
        DeliveryUnknown: 投稿されたか分からない（保留のまま残す）。
    """
    logger.info("処理開始: %s (id=%d)", release.tag_name, release.id)
    embed = _build_embed(release, claude_client)
    if config.dry_run:
        logger.info("DRY_RUN: Discord 投稿をスキップ (embed=%s)", embed)
        return

    previous = _hold(state, release)
    try:
        _persist(config, state, f"chore(state): hold {release.tag_name} before posting")
    except Exception:
        # 保留を push できなければ投稿しない。投稿していないので、保留を投稿前の状態に戻す
        _restore(state, release.id, previous)
        _persist(config, state)
        raise
    try:
        message_id = discord_client.post_embed(config.discord_webhook_url, embed)
    except DeliveryError:
        # 既読の位置より新しいリリースは次回の取得で拾い直せるので、保留を外す。
        # 既読の位置より古いものは外すと二度と拾えないので、保留のまま残して改めて知らせる
        new = state.last_release_id is None or release.id > state.last_release_id
        if previous is None and new:
            _unhold(state, release.id)
            _persist(config, state, f"chore(state): unhold {release.tag_name} after failed post")
        raise
    _mark_done(state, release, message_id)
    _persist(config, state, f"chore(state): update last_release_id to {release.tag_name}")
    logger.info("配信完了: %s (message_id=%s)", release.tag_name, message_id)


def _skip_held(config: Config, state: State, pending: PendingRelease) -> int:
    """保留を 1 件、投稿せずに処理済みにする（投稿済みだと確認できたとき）。"""
    logger.info(
        "保留を解消（投稿せずに処理済みにする）: %s (release_id=%d)",
        pending.tag_name,
        pending.release_id,
    )
    try:
        # 既読の位置を進めることがあるので、公開日時などを取り直す
        release = fetch_release(config.target_repo, config.github_pat, pending.release_id)
    except ReleaseNotFound:
        # リリースが削除されていても解消できるよう、既読の位置は動かさずに保留だけ外す
        logger.warning("%s は削除されている（保留だけ外す）", pending.tag_name)
        _unhold(state, pending.release_id)
    except Exception as e:
        logger.error("%s を取得できない。保留は残す（あとで実行し直す）: %s", pending.tag_name, e)
        return 1
    else:
        _mark_done(state, release, None)
    _persist(config, state, f"chore(state): skip held {pending.tag_name}")
    return 0


def _deliver_held(config: Config, state: State, pending: PendingRelease, client_factory) -> int:
    """保留を 1 件、投稿し直す（投稿されていないと確認できたとき）。"""
    logger.info(
        "保留を解消（投稿し直す）: %s (release_id=%d)", pending.tag_name, pending.release_id
    )
    try:
        release = fetch_release(config.target_repo, config.github_pat, pending.release_id)
    except ReleaseNotFound:
        logger.error("%s は削除されていて投稿できない。skip で解消する", pending.tag_name)
        return 1
    except Exception as e:
        logger.error("%s を取得できない。保留は残す（あとで実行し直す）: %s", pending.tag_name, e)
        return 1
    try:
        _deliver(release, config, state, client_factory())
    except Exception as e:
        logger.error("保留中のリリースの投稿に失敗（保留は残す）: %s: %s", pending.tag_name, e)
        return 1
    return 0


def _log_pending(state: State) -> None:
    """保留中のリリースを、resolve_target に指定する release_id とともにログに出す。"""
    for pending in state.pending:
        logger.warning(
            "保留中: %s（release_id=%d、%s から。resolve_pending と resolve_target で解消する）",
            pending.tag_name,
            pending.release_id,
            pending.since.isoformat(),
        )


def _alert_pending(config: Config, state: State) -> None:
    """まだ知らせていない保留を Discord に知らせる。失敗しても次回また試す。"""
    _log_pending(state)
    targets = [p for p in state.pending if not p.alerted]
    if not targets or config.dry_run:
        return
    embed = discord_client.build_hold_alert(
        [(p.release_id, p.tag_name) for p in targets], workflow="notify"
    )
    try:
        discord_client.post_embed(config.discord_webhook_url, embed)
    except Exception as e:
        logger.warning("確認依頼の投稿に失敗（次回また試す）: %s", type(e).__name__)
        return
    for pending in targets:
        pending.alerted = True
    try:
        _persist(config, state, "chore(state): record hold alert")
    except Exception as e:
        logger.warning("確認依頼の記録の保存に失敗: %s", type(e).__name__)


# ---- エントリポイント ----------------------------------------------------------


def run() -> int:
    _configure_logging()
    try:
        config = Config.from_env()
    except ConfigError as e:
        logger.error("設定エラー: %s", e)
        return 2

    if config.preview:
        return _preview_latest(config)

    state = load_state(config.state_path)
    logger.info("現在の state: %s", state.model_dump(mode="json", exclude={"deliveries"}))
    if config.resolve_pending != "none":
        # 対象が保留 1 件に一致しなければ、投稿も state の更新もせずに終える
        try:
            find_target(state, config.resolve_target)
        except TargetError as e:
            logger.error("%s", e)
            _log_pending(state)
            return 2
        logger.info(
            "保留を解消する（%s）: release_id=%d", config.resolve_pending, config.resolve_target
        )

    claude_client = None

    def client_factory():
        nonlocal claude_client
        if claude_client is None:
            from .summarizer import new_client

            claude_client = new_client(config.anthropic_api_key)
        return claude_client

    try:
        return _run(config, state, client_factory)
    finally:
        _alert_pending(config, state)


def _run(config: Config, state: State, client_factory) -> int:
    # 通常の新着の処理を済ませてから保留を解消する。先に解消すると既読の位置が進み、
    # それより前の未処理のリリースを取りこぼすことがあるため
    code = _process_new_releases(config, state, client_factory)
    if config.resolve_pending == "none":
        return code
    if code != 0:
        logger.error("新着の処理に失敗したため、保留は解消しない（あとで実行し直す）")
        return code
    pending = find_target(state, config.resolve_target)
    if config.resolve_pending == "skip":
        return _skip_held(config, state, pending)
    return _deliver_held(config, state, pending, client_factory)


def _process_new_releases(config: Config, state: State, client_factory) -> int:
    """既読の位置より新しいリリースを配信する。保留中のリリースは除く。"""
    releases = fetch_releases(
        config.target_repo,
        config.github_pat,
        since_id=state.last_release_id,
    )
    held = {p.release_id for p in state.pending}
    releases = [r for r in releases if r.id not in held]
    logger.info("新規リリース: %d 件", len(releases))
    if not releases:
        return 0

    # 初回実行時（state が空）は、直近 1 件のみを処理対象としてマークするだけで配信はスキップする。
    # 過去分の遡及配信を避ける仕様（spec 4.2）。
    if state.last_release_id is None:
        latest = releases[-1]
        logger.info(
            "初回実行のため配信はスキップし、最新 %s を処理済としてマーク",
            latest.tag_name,
        )
        state.last_release_id = latest.id
        state.last_tag_name = latest.tag_name
        state.last_published_at = latest.published_at
        _persist(config, state)
        return 0

    for release in releases:
        try:
            _deliver(release, config, state, client_factory())
        except DeliveryUnknown as e:
            logger.error("投稿されたか分からないため保留にした: %s: %s", release.tag_name, e)
            return 1
        except Exception as e:
            logger.exception("リリース処理に失敗: %s", e)
            return 1

    return 0


def _preview_latest(config: Config) -> int:
    """最新リリースを 1 件、既読に関係なく処理する。state は読みも書きもしない。"""
    from .summarizer import new_client

    releases = fetch_releases(config.target_repo, config.github_pat, since_id=None)
    if not releases:
        logger.info("PREVIEW: リリースが見つからない")
        return 0
    latest = releases[-1]
    logger.info("PREVIEW: 最新 %s を処理（state は更新しない）", latest.tag_name)
    try:
        embed = _build_embed(latest, new_client(config.anthropic_api_key))
        if config.dry_run:
            logger.info("DRY_RUN: Discord 投稿をスキップ (embed=%s)", embed)
        else:
            discord_client.post_embed(config.discord_webhook_url, embed)
    except Exception as e:
        logger.exception("リリース処理に失敗: %s", e)
        return 1
    logger.info("配信完了: %s", latest.tag_name)
    return 0


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
