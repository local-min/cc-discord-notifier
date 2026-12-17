"""投稿前の保留記録と、保留の解消のテスト（main.run）。外部 API と git はすべて差し替える。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from notifier import main, summarizer
from notifier.discord_client import DeliveryError, DeliveryUnknown
from notifier.github_client import ReleaseNotFound
from notifier.models import GitHubRelease, PendingRelease, State
from notifier.state import load_state, save_state

ALERT_TITLE = "通知の確認が必要です"


def _release(release_id: int, day: int = 1) -> GitHubRelease:
    tag = f"v1.0.{release_id - 100}"
    return GitHubRelease(
        id=release_id,
        tag_name=tag,
        html_url=f"https://github.com/anthropics/claude-code/releases/tag/{tag}",
        body="- Added new thing\n",
        published_at=datetime(2026, 12, day, tzinfo=UTC),
    )


class World:
    """GitHub・Discord・git の代わり。起きたことを events に順に記録する。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.state_path = tmp_path / "state.json"
        self.releases: list[GitHubRelease] = []
        # 投稿ごとの結果（None は成功）。足りなければ成功
        self.post_outcomes: list[Exception | None] = []
        self.commit_failures: set[str] = set()
        # 一時的に取得できないリリース
        self.fetch_failures: set[int] = set()
        self.events: list[str] = []
        self.resolve = "none"

        for key, value in {
            "GITHUB_PAT": "pat",
            "ANTHROPIC_API_KEY": "key",
            "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
            "STATE_PATH": str(self.state_path),
        }.items():
            monkeypatch.setenv(key, value)
        for key in ("DRY_RUN", "PREVIEW", "STATE_COMMIT_COMMAND"):
            monkeypatch.delenv(key, raising=False)
        self._monkeypatch = monkeypatch

        monkeypatch.setattr(main, "fetch_releases", self._fetch_releases)
        monkeypatch.setattr(main, "fetch_release", self._fetch_release)
        monkeypatch.setattr(summarizer, "new_client", lambda api_key: object())
        monkeypatch.setattr(
            main, "translate_release_items", lambda client, items: [f"訳 {i}" for i in items]
        )
        monkeypatch.setattr(main.discord_client, "post_embed", self._post)
        monkeypatch.setattr(main, "_commit", self._commit)

    def _fetch_releases(self, repo, token, since_id):
        return [r for r in self.releases if since_id is None or r.id > since_id]

    def _fetch_release(self, repo, token, release_id):
        self.events.append(f"fetch {release_id}")
        if release_id in self.fetch_failures:
            raise RuntimeError("GitHub API への問い合わせが失敗した")
        for release in self.releases:
            if release.id == release_id:
                return release
        raise ReleaseNotFound(f"release_id={release_id}")

    def _post(self, url, embed):
        title = embed["title"]
        outcome = self.post_outcomes.pop(0) if self.post_outcomes else None
        if outcome is not None:
            self.events.append(f"post-failed {title}")
            raise outcome
        self.events.append(f"post {title}")
        return f"msg-{len(self.events)}"

    def _commit(self, config, message):
        # 保存済みの state を見て、push される内容を記録する
        pending = [p.tag_name for p in load_state(self.state_path).pending]
        self.events.append(f"commit {message} pending={pending}")
        if any(word in message for word in self.commit_failures):
            raise RuntimeError("push failed")

    def run(self, state: State | None = None, **env: str) -> int:
        if state is not None:
            save_state(self.state_path, state)
        self.saved = self.state_path.read_text(encoding="utf-8")
        # 保留の解消の指定は、その実行だけに効かせる
        for key in ("RESOLVE_PENDING", "RESOLVE_TARGET"):
            self._monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            self._monkeypatch.setenv(key, value)
        self.events.clear()
        return main.run()

    @property
    def unchanged(self) -> bool:
        return self.state_path.read_text(encoding="utf-8") == self.saved

    @property
    def posts(self) -> list[str]:
        return [e for e in self.events if e.startswith("post")]

    @property
    def state(self) -> State:
        return load_state(self.state_path)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    w = World(monkeypatch, tmp_path)
    w.releases = [_release(101), _release(102)]
    return w


def _state(last: int = 100, pending: list[int] | None = None, *, alerted: bool = True) -> State:
    return State(
        last_release_id=last,
        last_tag_name=f"v1.0.{last - 100}",
        pending=[
            PendingRelease(
                release_id=i,
                tag_name=f"v1.0.{i - 100}",
                since=datetime(2026, 12, 2, tzinfo=UTC),
                alerted=alerted,
            )
            for i in pending or []
        ],
    )


def test_holds_before_posting_and_records_message_id(world: World) -> None:
    assert world.run(_state()) == 0

    assert world.events == [
        "commit chore(state): hold v1.0.1 before posting pending=['v1.0.1']",
        "post Claude Code v1.0.1",
        "commit chore(state): update last_release_id to v1.0.1 pending=[]",
        "commit chore(state): hold v1.0.2 before posting pending=['v1.0.2']",
        "post Claude Code v1.0.2",
        "commit chore(state): update last_release_id to v1.0.2 pending=[]",
    ]
    state = world.state
    assert state.last_release_id == 102
    assert state.pending == []
    assert [(d.tag_name, d.message_id) for d in state.deliveries] == [
        ("v1.0.1", "msg-2"),
        ("v1.0.2", "msg-5"),
    ]


def test_unknown_outcome_keeps_hold_and_alerts_once(world: World) -> None:
    world.post_outcomes = [DeliveryUnknown("timeout")]
    assert world.run(_state()) == 1

    # 後続のリリースは投稿せず、保留を知らせる
    assert world.events[1:] == [
        "post-failed Claude Code v1.0.1",
        f"post {ALERT_TITLE}",
        "commit chore(state): record hold alert pending=['v1.0.1']",
    ]
    state = world.state
    assert state.last_release_id == 100
    assert [(p.tag_name, p.alerted) for p in state.pending] == [("v1.0.1", True)]

    # 次の実行: 保留中のリリースは送り直さず、新しいリリースだけ投稿する。確認依頼は繰り返さない
    assert world.run() == 0
    assert [e for e in world.events if e.startswith("post")] == ["post Claude Code v1.0.2"]
    state = world.state
    assert state.last_release_id == 102
    assert [p.tag_name for p in state.pending] == ["v1.0.1"]


def test_rejected_post_releases_hold_for_retry(world: World) -> None:
    world.post_outcomes = [DeliveryError("400")]
    assert world.run(_state()) == 1

    assert world.events[-1] == "commit chore(state): unhold v1.0.1 after failed post pending=[]"
    assert not any(ALERT_TITLE in e for e in world.events)
    state = world.state
    assert (state.last_release_id, state.pending) == (100, [])

    # 次の実行で投稿し直す
    assert world.run() == 0
    assert world.state.last_release_id == 102


def test_does_not_post_when_hold_cannot_be_pushed(world: World) -> None:
    world.commit_failures = {"hold"}
    assert world.run(_state()) == 1

    assert not any(e.startswith("post") for e in world.events)
    # 投稿していない保留は残さない（ワークフローの最後の保存でも push されない）
    assert world.state.pending == []


def _pending(state: State) -> list[tuple[str, bool]]:
    return [(p.tag_name, p.alerted) for p in state.pending]


def test_resolve_skip_marks_only_the_target_as_done(world: World) -> None:
    # 101 は投稿済み、103 は未投稿だが、どちらも保留に残っている
    world.releases.append(_release(103))
    before = _state(last=102, pending=[101, 103])
    assert world.run(before, RESOLVE_PENDING="skip", RESOLVE_TARGET="101") == 0

    assert world.posts == []
    state = world.state
    # 指定していない 103 は保留のまま（処理済みにして通知を落とさない）
    assert _pending(state) == [("v1.0.3", True)]
    assert state.last_release_id == 102
    assert [(d.tag_name, d.message_id) for d in state.deliveries] == [("v1.0.1", None)]


def test_resolve_skip_moves_last_release_forward(world: World) -> None:
    world.releases.append(_release(103))
    assert (
        world.run(_state(last=102, pending=[103]), RESOLVE_PENDING="skip", RESOLVE_TARGET="103")
        == 0
    )
    state = world.state
    assert state.pending == []
    assert state.last_release_id == 103


def test_resolve_deliver_posts_only_the_target(world: World) -> None:
    world.releases.append(_release(103))
    before = _state(last=103, pending=[101, 103])
    assert world.run(before, RESOLVE_PENDING="deliver", RESOLVE_TARGET="103") == 0

    # 指定していない 101 は送り直さない（投稿済みなら二重投稿になる）
    assert [e for e in world.events if e.startswith(("fetch", "post"))] == [
        "fetch 103",
        "post Claude Code v1.0.3",
    ]
    state = world.state
    assert _pending(state) == [("v1.0.1", True)]
    assert state.last_release_id == 103


def test_resolve_deliver_posts_old_release_without_moving_back(world: World) -> None:
    assert (
        world.run(_state(last=102, pending=[101]), RESOLVE_PENDING="deliver", RESOLVE_TARGET="101")
        == 0
    )

    assert world.posts == ["post Claude Code v1.0.1"]
    state = world.state
    assert state.pending == []
    assert state.last_release_id == 102  # 古いリリースを投稿しても既読の位置は戻らない


def test_resolve_runs_after_new_releases_so_older_ones_are_not_missed(world: World) -> None:
    # 101 は下書きで作られ、102 より後に公開された（ID は古いが公開は新しい）。
    # 102 は投稿されたか分からず保留中で、101 はまだ処理していない
    world.releases = [_release(102, day=1), _release(101, day=2)]
    before = _state(last=100, pending=[102])
    assert world.run(before, RESOLVE_PENDING="skip", RESOLVE_TARGET="102") == 0

    # 先に 102 を処理済みにすると既読の位置が 102 に進み、101 を取りこぼす
    assert world.posts == ["post Claude Code v1.0.1"]
    state = world.state
    assert state.pending == []
    assert state.last_release_id == 102


def test_resolve_is_skipped_when_new_releases_fail(world: World) -> None:
    world.releases.append(_release(103))
    world.post_outcomes = [DeliveryUnknown("timeout")]
    before = _state(last=102, pending=[101])
    assert world.run(before, RESOLVE_PENDING="skip", RESOLVE_TARGET="101") == 1

    # 新着の処理に失敗したら、指定した保留は解消しない
    assert not any(e.startswith("fetch") for e in world.events)
    assert [p.tag_name for p in world.state.pending] == ["v1.0.1", "v1.0.3"]


def test_resolve_deliver_rejected_keeps_old_release_held(world: World) -> None:
    world.post_outcomes = [DeliveryError("400")]
    assert (
        world.run(_state(last=102, pending=[101]), RESOLVE_PENDING="deliver", RESOLVE_TARGET="101")
        == 1
    )

    # 保留のまま改めて知らせる
    assert world.events[-2:] == [
        f"post {ALERT_TITLE}",
        "commit chore(state): record hold alert pending=['v1.0.1']",
    ]
    assert _pending(world.state) == [("v1.0.1", True)]


def test_resolve_deliver_rejected_keeps_new_release_held(world: World) -> None:
    # 既読の位置より新しい保留でも、投稿し直しに失敗したら保留を外さない
    world.post_outcomes = [DeliveryError("400")]
    assert (
        world.run(_state(last=101, pending=[102]), RESOLVE_PENDING="deliver", RESOLVE_TARGET="102")
        == 1
    )

    assert not any("unhold" in e for e in world.events)
    state = world.state
    assert (state.last_release_id, _pending(state)) == (101, [("v1.0.2", True)])

    # 次の通常の実行でも、勝手に投稿しない
    assert world.run() == 0
    assert world.posts == []
    assert _pending(world.state) == [("v1.0.2", True)]


def test_resolve_deliver_keeps_hold_when_hold_cannot_be_pushed(world: World) -> None:
    world.commit_failures = {"hold"}
    before = _state(last=101, pending=[102])
    assert world.run(before, RESOLVE_PENDING="deliver", RESOLVE_TARGET="102") == 1

    assert world.posts == []
    # 元の保留は外さず、投稿前の状態に戻す（外すと次回の定期実行で自動投稿される）
    assert world.state == before

    world.commit_failures = set()
    assert world.run() == 0
    assert world.posts == []


@pytest.mark.parametrize("resolve", ["deliver", "skip"])
def test_resolve_keeps_hold_when_release_cannot_be_fetched(world: World, resolve: str) -> None:
    world.fetch_failures = {101}
    before = _state(last=102, pending=[101])
    assert world.run(before, RESOLVE_PENDING=resolve, RESOLVE_TARGET="101") == 1

    # 一時的なエラーでは保留を外さない
    assert world.posts == []
    assert world.state == before


def test_resolve_skip_clears_hold_even_if_release_is_gone(world: World) -> None:
    assert (
        world.run(_state(last=102, pending=[109]), RESOLVE_PENDING="skip", RESOLVE_TARGET="109")
        == 0
    )

    state = world.state
    assert state.pending == []
    assert state.last_release_id == 102


def test_resolve_deliver_keeps_hold_of_deleted_release(world: World) -> None:
    before = _state(last=102, pending=[109])
    assert world.run(before, RESOLVE_PENDING="deliver", RESOLVE_TARGET="109") == 1

    assert world.posts == []
    assert world.state == before


@pytest.mark.parametrize(
    "env",
    [
        {"RESOLVE_PENDING": "deliver"},  # 対象なし
        {"RESOLVE_PENDING": "skip"},
        {"RESOLVE_PENDING": "deliver", "RESOLVE_TARGET": "999"},  # 不一致
        {"RESOLVE_PENDING": "skip", "RESOLVE_TARGET": "v1.0.1"},  # タグ名
        {"RESOLVE_PENDING": "none", "RESOLVE_TARGET": "101"},
    ],
)
def test_resolve_without_a_valid_target_changes_nothing(world: World, env: dict[str, str]) -> None:
    # 新着があっても、処理を始めずに終える
    world.releases.append(_release(103))
    assert world.run(_state(last=102, pending=[101], alerted=False), **env) == 2

    assert world.events == []
    assert world.unchanged


def test_resolve_already_resolved_target_changes_nothing(world: World) -> None:
    assert (
        world.run(_state(last=102, pending=[101]), RESOLVE_PENDING="skip", RESOLVE_TARGET="101")
        == 0
    )

    # 同じ指定で実行し直しても、解消済みなので何もしない
    assert world.run(RESOLVE_PENDING="deliver", RESOLVE_TARGET="101") == 2
    assert world.events == []
    assert world.unchanged


def test_dry_run_neither_holds_nor_alerts(world: World) -> None:
    before = _state(pending=[105], alerted=False)
    assert world.run(before, DRY_RUN="true") == 0

    assert world.events == []
    assert world.state == before
