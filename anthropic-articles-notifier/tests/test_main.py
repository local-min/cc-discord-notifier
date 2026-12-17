"""main.process_source の新着判定・state 更新・保留のテスト。"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from articles_notifier import main, summarizer
from articles_notifier.discord_client import DeliveryError, DeliveryUnknown
from articles_notifier.main import (
    MAX_NEW_PER_RUN,
    TargetError,
    alert_pending,
    find_target,
    process_source,
)
from articles_notifier.models import (
    Article,
    ArticleTranslation,
    PendingArticle,
    SourceState,
    State,
)
from articles_notifier.sources import Source, SourceError
from articles_notifier.state import load_state, save_state

NOW = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


class FakeSource(Source):
    key = "fake"
    label = "Fake Blog"
    home_url = "https://fake.example/"
    color = 0x123456

    def __init__(
        self,
        articles: list[Article],
        *,
        broken: set[str] | None = None,
        key: str | None = None,
    ) -> None:
        if key:
            self.key = key
            self.label = f"{key} Blog"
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
    target_url: str | None = None,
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
        target_url=target_url,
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


def _pending(state: State) -> list[tuple[str, str, bool]]:
    return [(p.url, p.reason, p.alerted) for p in state.sources["fake"].pending]


def test_resolve_skip_marks_only_the_target_as_seen() -> None:
    # a は投稿済み、b は未投稿だが、どちらも保留に残っている
    source = FakeSource([_article("a"), _article("b")])
    state = _held_state("a", "b")
    rec = Recorder()
    assert _run(source, state, rec, resolve="skip", target_url=_url("a"))
    assert rec.posted == []
    current = state.sources["fake"]
    assert current.seen == [_url("a")]
    assert [(d.url, d.message_id) for d in current.deliveries] == [(_url("a"), None)]
    # 指定していない b は保留のまま（既読にして通知を落とさない）
    assert _pending(state) == [(_url("b"), "unconfirmed", True)]


def test_resolve_deliver_posts_only_the_target() -> None:
    source = FakeSource([_article("a"), _article("b")])
    state = _held_state("a", "b")
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver", target_url=_url("b"))
    # 指定していない a は送り直さない（投稿済みなら二重投稿になる）
    assert rec.posted == [_url("b")]
    assert state.sources["fake"].seen == [_url("b")]
    assert _pending(state) == [(_url("a"), "unconfirmed", True)]


def test_resolve_leaves_holds_of_other_reasons_untouched() -> None:
    source = FakeSource([_article("a"), _article("b"), _article("c")])
    state = _held_state("a", "b", reason="bulk")
    state.sources["fake"].pending.append(
        PendingArticle(url=_url("c"), since=NOW, reason="unconfirmed", alerted=True)
    )
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver", target_url=_url("c"))
    assert rec.posted == [_url("c")]
    assert _pending(state) == [(_url("a"), "bulk", True), (_url("b"), "bulk", True)]

    rec = Recorder()
    assert _run(source, state, rec, resolve="skip", target_url=_url("a"))
    assert rec.posted == []
    assert _pending(state) == [(_url("b"), "bulk", True)]


def test_resolve_deliver_marks_old_target_as_seen_without_posting() -> None:
    source = FakeSource([_article("old", days_ago=30)])
    state = _held_state("old", reason="bulk")
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver", target_url=_url("old"))
    # 公開から日が経った記事は、新着と同じく投稿せずに既読にする
    assert rec.posted == []
    assert state.sources["fake"].seen == [_url("old")]
    assert _pending(state) == []


def test_resolve_deliver_keeps_the_bulk_limit_for_unknown_articles() -> None:
    unknown = [f"new{i}" for i in range(MAX_NEW_PER_RUN + 1)]
    source = FakeSource([_article("held"), *(_article(s) for s in unknown)])
    state = _held_state("held")
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver", target_url=_url("held"))
    # 指定した 1 件だけ投稿し、未知の記事 21 件は大量検出として保留する
    assert rec.posted == [_url("held")]
    assert source.loaded == [_url("held")]
    assert state.sources["fake"].seen == [_url("held")]
    assert sorted(_held(state)) == sorted((_url(s), "bulk") for s in unknown)

    # 次の通常の実行でも、保留した記事を勝手に投稿しない
    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []
    assert len(_held(state)) == MAX_NEW_PER_RUN + 1


def test_resolve_deliver_posts_unknown_articles_up_to_the_limit() -> None:
    unknown = [f"new{i}" for i in range(MAX_NEW_PER_RUN)]
    source = FakeSource([_article("held"), *(_article(s) for s in unknown)])
    state = _held_state("held")
    rec = Recorder()
    assert _run(source, state, rec, resolve="deliver", target_url=_url("held"))
    # 上限ちょうどなら、未知の記事も通常どおり投稿する
    assert len(rec.posted) == MAX_NEW_PER_RUN + 1
    assert set(rec.posted) == {_url("held"), *(_url(s) for s in unknown)}
    assert _held(state) == []


def test_resolve_skip_keeps_the_bulk_limit_for_unknown_articles() -> None:
    unknown = [f"new{i}" for i in range(MAX_NEW_PER_RUN + 1)]
    source = FakeSource([_article("held"), *(_article(s) for s in unknown)])
    state = _held_state("held")
    rec = Recorder()
    assert _run(source, state, rec, resolve="skip", target_url=_url("held"))
    assert rec.posted == []
    assert state.sources["fake"].seen == [_url("held")]
    assert sorted(_held(state)) == sorted((_url(s), "bulk") for s in unknown)


def test_resolve_deliver_keeps_hold_when_hold_cannot_be_pushed() -> None:
    source = FakeSource([_article("held")])
    state = _held_state("held", reason="bulk")
    rec = Recorder(commit_failures={"hold"})
    assert _run(source, state, rec, resolve="deliver", target_url=_url("held")) is False
    assert rec.posted == []
    # 元の保留は外さず、投稿前の状態に戻す（外すと次回の定期実行で自動投稿される）
    assert _pending(state) == [(_url("held"), "bulk", True)]
    assert state.sources["fake"].seen == []

    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []


def test_resolve_deliver_keeps_hold_when_post_is_rejected() -> None:
    source = FakeSource([_article("held")])
    state = _held_state("held", reason="bulk")
    rec = Recorder(post_outcomes=[DeliveryError("400")])
    assert _run(source, state, rec, resolve="deliver", target_url=_url("held")) is False
    assert not any("unhold" in c for c in rec.commits)
    # 保留のまま残し、改めて確認を求める
    assert _pending(state) == [(_url("held"), "unconfirmed", False)]
    assert state.sources["fake"].seen == []

    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []


def test_resolve_deliver_with_unknown_outcome_keeps_hold() -> None:
    source = FakeSource([_article("held")])
    state = _held_state("held")
    rec = Recorder(post_outcomes=[DeliveryUnknown("timeout")])
    assert _run(source, state, rec, resolve="deliver", target_url=_url("held")) is False
    assert _pending(state) == [(_url("held"), "unconfirmed", False)]

    rec = Recorder()
    assert _run(source, state, rec)
    assert rec.posted == []


def test_resolve_target_that_is_not_held_raises_before_any_change() -> None:
    source = FakeSource([_article("a"), _article("new")])
    state = _held_state("a")
    rec = Recorder()
    with pytest.raises(TargetError):
        _run(source, state, rec, resolve="deliver", target_url=_url("gone"))
    assert (rec.posted, rec.saves) == ([], 0)
    assert _pending(state) == [(_url("a"), "unconfirmed", True)]


# ---- find_target ----------------------------------------------------------------


def _two_sources_state() -> State:
    shared = "https://shared.example/post"
    return State(
        sources={
            "alpha": SourceState(
                pending=[
                    PendingArticle(url=shared, since=NOW, alerted=True),
                    PendingArticle(url="https://a.example/x", since=NOW, reason="bulk"),
                ]
            ),
            "beta": SourceState(pending=[PendingArticle(url=shared, since=NOW, alerted=True)]),
        }
    )


def test_find_target_matches_source_key_and_url() -> None:
    state = _two_sources_state()
    assert find_target(state, "beta https://shared.example/post") == (
        "beta",
        "https://shared.example/post",
    )
    assert find_target(state, "  alpha https://a.example/x \n") == ("alpha", "https://a.example/x")


@pytest.mark.parametrize(
    "target",
    [
        "",
        "https://shared.example/post",  # 配信元キーがない
        "alpha https://shared.example/post extra",
        "gamma https://shared.example/post",  # 配信元が違う
        "alpha https://shared.example/post/",  # URL が完全一致しない
        "beta https://a.example/x",  # 別の配信元の保留
    ],
)
def test_find_target_rejects_anything_but_one_exact_match(target: str) -> None:
    with pytest.raises(TargetError):
        find_target(_two_sources_state(), target)


def test_find_target_rejects_duplicated_holds() -> None:
    state = _two_sources_state()
    state.sources["beta"].pending.append(
        PendingArticle(url="https://shared.example/post", since=NOW)
    )
    with pytest.raises(TargetError):
        find_target(state, "beta https://shared.example/post")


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
    # resolve_target に指定するキーで並べる。知らせ済みの記事は含めない
    assert values == [
        f"・`fake {_url('a')}`",
        "\n".join(f"・`other https://o/{i}`" for i in range(3)),
    ]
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


# ---- run（保留の解消の指定） ------------------------------------------------------


class RunWorld:
    """run() を、配信元・Discord・翻訳・git を差し替えて動かす。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.state_path = tmp_path / "state.json"
        self.sources: list[Source] = []
        self.posted: list[str] = []
        self.commits: list[str] = []
        self._monkeypatch = monkeypatch
        for key, value in {
            "ANTHROPIC_API_KEY": "key",
            "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
            "STATE_PATH": str(self.state_path),
            "STATE_COMMIT_COMMAND": "commit-state",
        }.items():
            monkeypatch.setenv(key, value)
        for key in ("DRY_RUN", "PREVIEW", "MAX_AGE_DAYS", "RESOLVE_PENDING", "RESOLVE_TARGET"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(main, "all_sources", lambda: self.sources)
        monkeypatch.setattr(main, "new_client", contextlib.nullcontext)
        monkeypatch.setattr(main.discord_client, "post_embed", self._post)
        monkeypatch.setattr(main.subprocess, "run", self._commit)
        monkeypatch.setattr(summarizer, "new_client", lambda api_key: object())
        monkeypatch.setattr(
            summarizer,
            "translate_article",
            lambda client, article: ArticleTranslation(title_ja=article.title, summary_ja=""),
        )

    def _post(self, url: str, embed: dict) -> str:
        self.posted.append(embed.get("url", embed["title"]))
        return f"msg-{len(self.posted)}"

    def _commit(self, args, **kwargs) -> None:
        self.commits.append(args[2])

    def run(self, state: State, **env: str) -> int:
        save_state(self.state_path, state)
        self.saved = self.state_path.read_text(encoding="utf-8")
        for key, value in env.items():
            self._monkeypatch.setenv(key, value)
        self.posted.clear()
        self.commits.clear()
        return main.run()

    @property
    def state(self) -> State:
        return load_state(self.state_path)

    @property
    def unchanged(self) -> bool:
        return self.state_path.read_text(encoding="utf-8") == self.saved


def _recent(slug: str, host: str) -> Article:
    published = datetime.now(UTC) - timedelta(days=1)
    return Article(url=f"https://{host}/{slug}", title=slug, published_at=published)


@pytest.fixture
def run_world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RunWorld:
    world = RunWorld(monkeypatch, tmp_path)
    shared = _recent("post", "shared.example")
    world.sources = [
        FakeSource([shared, _recent("x", "a.example")], key="alpha"),
        FakeSource([shared], key="beta"),
    ]
    return world


def _run_world_state() -> State:
    state = _two_sources_state()
    for src in state.sources.values():
        src.seen = []
        for pending in src.pending:
            pending.alerted = True
    return state


def test_run_resolves_only_the_target_of_the_given_source(run_world: RunWorld) -> None:
    state = _run_world_state()
    code = run_world.run(
        state, RESOLVE_PENDING="deliver", RESOLVE_TARGET="beta https://shared.example/post"
    )
    assert code == 0
    assert run_world.posted == ["https://shared.example/post"]
    after = run_world.state
    # 別の配信元にある同じ URL の保留と、同じ配信元のほかの保留は残る
    assert [p.url for p in after.sources["alpha"].pending] == [
        "https://shared.example/post",
        "https://a.example/x",
    ]
    assert after.sources["beta"].pending == []
    assert after.sources["beta"].seen == ["https://shared.example/post"]


@pytest.mark.parametrize(
    "env",
    [
        {"RESOLVE_PENDING": "deliver"},  # 対象なし
        {"RESOLVE_PENDING": "skip"},
        {"RESOLVE_PENDING": "deliver", "RESOLVE_TARGET": "beta https://a.example/x"},  # 不一致
        {"RESOLVE_PENDING": "skip", "RESOLVE_TARGET": "https://shared.example/post"},  # 形式違い
        {"RESOLVE_PENDING": "none", "RESOLVE_TARGET": "beta https://shared.example/post"},
    ],
)
def test_run_without_a_valid_target_changes_nothing(
    run_world: RunWorld, env: dict[str, str]
) -> None:
    # 未知の記事があっても、処理を始めずに終える
    state = _run_world_state()
    state.sources["alpha"].pending = []
    assert run_world.run(state, **env) == 2
    assert run_world.posted == []
    assert run_world.commits == []
    assert run_world.unchanged


def test_run_with_target_of_unknown_source_changes_nothing(run_world: RunWorld) -> None:
    # state に残っていても、今は処理していない配信元の保留は解消できない
    run_world.sources = run_world.sources[:1]
    state = _run_world_state()
    target = "beta https://shared.example/post"
    assert run_world.run(state, RESOLVE_PENDING="skip", RESOLVE_TARGET=target) == 2
    assert (run_world.posted, run_world.commits) == ([], [])
    assert run_world.unchanged


def test_run_with_already_resolved_target_changes_nothing(run_world: RunWorld) -> None:
    state = _run_world_state()
    target = "beta https://shared.example/post"
    assert run_world.run(state, RESOLVE_PENDING="skip", RESOLVE_TARGET=target) == 0
    assert run_world.posted == []

    # 同じ指定で実行し直しても、解消済みなので何もしない
    assert run_world.run(run_world.state, RESOLVE_PENDING="deliver", RESOLVE_TARGET=target) == 2
    assert run_world.posted == []
    assert run_world.commits == []
    assert run_world.unchanged
