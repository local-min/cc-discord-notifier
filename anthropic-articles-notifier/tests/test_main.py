"""main.process_source の新着判定・state 更新・保留のテスト。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from articles_notifier.discord_client import DeliveryError, DeliveryUnknown
from articles_notifier.main import MAX_NEW_PER_RUN, alert_pending, process_source
from articles_notifier.models import (
    Article,
    ArticleTranslation,
    PendingArticle,
    SourceState,
    State,
)
from articles_notifier.sources import Source, SourceError

NOW = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


class FakeSource(Source):
    key = "fake"
    label = "Fake Blog"
    home_url = "https://fake.example/"
    color = 0x123456

    def __init__(self, articles: list[Article], *, broken: set[str] | None = None) -> None:
        self._articles = {a.url: a for a in articles}
        self._broken = broken or set()
        self.loaded: list[str] = []

    def discover(self, client) -> list[str]:
        return list(self._articles)

    def load(self, client, url: str) -> Article:
        self.loaded.append(url)
        if url in self._broken:
            raise RuntimeError("boom")
        return self._articles[url]


def _url(slug: str) -> str:
    return f"https://fake.example/{slug}"


def _article(slug: str, days_ago: int | None = 1) -> Article:
    published = None if days_ago is None else NOW - timedelta(days=days_ago)
    return Article(url=_url(slug), title=f"Title {slug}", published_at=published)


class Recorder:
    """翻訳・投稿・保存の代わり。起きたことを events に順に記録する。"""

    def __init__(
        self,
        *,
        fail_on: set[str] | None = None,
        post_outcomes: list[Exception | None] | None = None,
        commit_failures: set[str] | None = None,
    ) -> None:
        self.posted: list[str] = []
        self.events: list[str] = []
        self.saves = 0
        self._fail_on = fail_on or set()
        self._post_outcomes = post_outcomes or []
        self._commit_failures = commit_failures or set()

    def translate(self, article: Article) -> ArticleTranslation:
        if article.url in self._fail_on:
            raise RuntimeError("translation failed")
        return ArticleTranslation(title_ja=f"訳 {article.title}", summary_ja="")

    def post(self, embed: dict) -> str:
        target = embed.get("url", embed["title"])
        outcome = self._post_outcomes.pop(0) if self._post_outcomes else None
        if outcome is not None:
            self.events.append(f"post-failed {target}")
            raise outcome
        self.posted.append(target)
        self.events.append(f"post {target}")
        return f"msg-{len(self.posted)}"

    def persist(self, message: str | None = None) -> None:
        self.saves += 1
        if message:
            self.events.append(f"commit {message}")
            if any(word in message for word in self._commit_failures):
                raise RuntimeError("push failed")

    @property
    def commits(self) -> list[str]:
        return [e.removeprefix("commit ") for e in self.events if e.startswith("commit ")]


def _run(
    source: Source,
    state: State,
    rec: Recorder,
    *,
    preview: bool = False,
    resolve: str = "none",
) -> bool:
    return process_source(
        source,
        None,  # FakeSource は HTTP クライアントを使わない
        state,
        max_age_days=14,
        preview=preview,
        translate=rec.translate,
        post=rec.post,
        persist=rec.persist,
        now=NOW,
        resolve=resolve,
    )


def _held(state: State) -> list[tuple[str, str]]:
    return [(p.url, p.reason) for p in state.sources["fake"].pending]


def test_first_run_seeds_without_posting() -> None:
    source = FakeSource([_article("a"), _article("b")])
    state, rec = State(), Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []
    assert sorted(state.sources["fake"].seen) == [_url("a"), _url("b")]
    assert (rec.saves, rec.commits) == (1, [])  # 保存だけして、push はワークフローの最後に任せる
    assert source.loaded == []  # 初回は記事ページを取りに行かない


def test_posts_only_unknown_articles_oldest_first_with_hold() -> None:
    source = FakeSource([_article("new2", days_ago=1), _article("old"), _article("new1", 3)])
    state = State(sources={"fake": SourceState(seen=[_url("old")])})
    rec = Recorder()
    assert _run(source, state, rec)
    # 投稿の直前に保留を push し、投稿できたら既読を push する
    assert rec.events == [
        f"commit chore(articles-state): hold {_url('new1')} before posting",
        f"post {_url('new1')}",
        f"commit chore(articles-state): mark {_url('new1')} as delivered",
        f"commit chore(articles-state): hold {_url('new2')} before posting",
        f"post {_url('new2')}",
        f"commit chore(articles-state): mark {_url('new2')} as delivered",
    ]
    current = state.sources["fake"]
    assert set(current.seen) == {_url("old"), _url("new1"), _url("new2")}
    assert current.pending == []
    assert [(d.url, d.message_id) for d in current.deliveries] == [
        (_url("new1"), "msg-1"),
        (_url("new2"), "msg-2"),
    ]


def test_stale_articles_are_marked_seen_without_posting() -> None:
    source = FakeSource([_article("ancient", days_ago=30), _article("undated", days_ago=None)])
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder()
    assert _run(source, state, rec)
    # 公開日が 14 日より前の記事は通知しない。公開日が不明な記事は新着として扱う
    assert rec.posted == [_url("undated")]
    assert _url("ancient") in state.sources["fake"].seen


def test_too_many_unknown_articles_are_held_without_posting() -> None:
    articles = [_article(f"p{i}") for i in range(MAX_NEW_PER_RUN + 1)]
    source = FakeSource(articles)
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []
    assert source.loaded == []
    # 一括で既読にはせず、保留して確認を求める
    assert state.sources["fake"].seen == []
    assert {reason for _, reason in _held(state)} == {"bulk"}
    assert len(_held(state)) == MAX_NEW_PER_RUN + 1

    # 次の実行では、保留中の記事を未知の記事として数えない
    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []
    assert len(_held(state)) == MAX_NEW_PER_RUN + 1


def test_load_failure_skips_only_that_article() -> None:
    source = FakeSource([_article("bad"), _article("good")], broken={_url("bad")})
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder()
    assert _run(source, state, rec) is False
    assert rec.posted == [_url("good")]
    # 取得に失敗した記事は既読にせず、次回また試す
    assert state.sources["fake"].seen == [_url("good")]


def test_translation_failure_stops_before_holding() -> None:
    source = FakeSource([_article("first", 3), _article("second", 2), _article("third", 1)])
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder(fail_on={_url("second")})
    assert _run(source, state, rec) is False
    assert rec.posted == [_url("first")]
    assert state.sources["fake"].seen == [_url("first")]
    assert _held(state) == []


def test_unknown_outcome_keeps_hold_and_is_not_resent() -> None:
    source = FakeSource([_article("first", 3), _article("second", 2)])
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder(post_outcomes=[DeliveryUnknown("timeout")])
    assert _run(source, state, rec) is False
    assert rec.posted == []
    assert _held(state) == [(_url("first"), "unconfirmed")]
    assert state.sources["fake"].seen == []

    # 次の実行: 保留中の記事は送り直さず、他の新着だけ投稿する
    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == [_url("second")]
    assert _held(state) == [(_url("first"), "unconfirmed")]


def test_rejected_post_releases_hold_for_retry() -> None:
    source = FakeSource([_article("first")])
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder(post_outcomes=[DeliveryError("400")])
    assert _run(source, state, rec) is False
    assert rec.commits[-1] == f"chore(articles-state): unhold {_url('first')} after failed post"
    assert _held(state) == []

    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == [_url("first")]


def test_does_not_post_when_hold_cannot_be_pushed() -> None:
    source = FakeSource([_article("first")])
    state = State(sources={"fake": SourceState(seen=[])})
    rec = Recorder(commit_failures={"hold"})
    assert _run(source, state, rec) is False
    assert rec.posted == []
    # 投稿していない保留は残さない
    assert _held(state) == []


def _held_state(*slugs: str, reason: str = "unconfirmed") -> State:
    return State(
        sources={
            "fake": SourceState(
                seen=[],
                pending=[
                    PendingArticle(url=_url(s), since=NOW, reason=reason, alerted=True)
                    for s in slugs
                ],
            )
        }
    )


def test_resolve_skip_marks_held_as_seen_without_posting() -> None:
    source = FakeSource([_article("a"), _article("b")])
    state = _held_state("a", "b")
    rec = Recorder()
    assert _run(source, state, rec, resolve="skip")
    assert rec.posted == []
    current = state.sources["fake"]
    assert current.pending == []
    assert sorted(current.seen) == [_url("a"), _url("b")]
    assert [d.message_id for d in current.deliveries] == [None, None]


def test_resolve_deliver_posts_held_articles_beyond_the_bulk_limit() -> None:
    slugs = [f"p{i}" for i in range(MAX_NEW_PER_RUN + 1)]
    # 大半は公開から日が経った記事（URL 変更で再掲されたもの）で、2 件だけ新しい
    articles = [_article(s, days_ago=30) for s in slugs[:-2]] + [
        _article(slugs[-2], 2),
        _article(slugs[-1], 1),
    ]
    source = FakeSource(articles)
    state = _held_state(*slugs, reason="bulk")
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver")
    assert rec.posted == [_url(slugs[-2]), _url(slugs[-1])]
    current = state.sources["fake"]
    assert current.pending == []
    assert len(set(current.seen)) == len(slugs)


def test_preview_processes_first_article_without_touching_state() -> None:
    source = FakeSource([_article("latest"), _article("other")])
    state = State(sources={"fake": SourceState(seen=[_url("latest")])})
    rec = Recorder()
    assert _run(source, state, rec, preview=True)
    assert rec.posted == [_url("latest")]
    assert state.sources["fake"].seen == [_url("latest")]
    assert rec.saves == 0


def test_empty_discovery_raises() -> None:
    with pytest.raises(SourceError):
        _run(FakeSource([]), State(), Recorder())


# ---- alert_pending -------------------------------------------------------------


def _alert_state() -> State:
    return State(
        sources={
            "fake": SourceState(
                pending=[
                    PendingArticle(url=_url("a"), since=NOW),
                    PendingArticle(url=_url("done"), since=NOW, alerted=True),
                ]
            ),
            "other": SourceState(
                pending=[
                    PendingArticle(url=f"https://o/{i}", since=NOW, reason="bulk") for i in range(3)
                ]
            ),
        }
    )


def test_alert_pending_posts_once_for_new_holds() -> None:
    state = _alert_state()
    alerts: list[dict] = []
    rec = Recorder()

    def post(embed: dict) -> str:
        alerts.append(embed)
        return "m"

    labels = {"fake": "Fake Blog", "other": "Other"}
    alert_pending(state, labels, post=post, persist=rec.persist)
    assert len(alerts) == 1
    values = [f["value"] for f in alerts[0]["fields"]]
    assert values == [f"・{_url('a')}", "・Other: 3 件"]  # 知らせ済みの記事は含めない
    assert rec.commits == ["chore(articles-state): record hold alert"]
    assert all(p.alerted for src in state.sources.values() for p in src.pending)

    alert_pending(state, labels, post=post, persist=rec.persist)
    assert len(alerts) == 1  # 同じ保留を繰り返し知らせない


def test_alert_pending_retries_next_time_when_post_fails() -> None:
    state = _alert_state()

    def post(embed: dict) -> str:
        raise DeliveryUnknown("timeout")

    alert_pending(state, {}, post=post, persist=Recorder().persist)
    assert not state.sources["other"].pending[0].alerted
