"""投稿前の保留記録と、保留の解消のテスト（main.run）。外部 API と git はすべて差し替える。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from notifier import main, summarizer
from notifier.discord_client import DeliveryError, DeliveryUnknown
from notifier.models import GitHubRelease, PendingRelease, State
from notifier.state import load_state, save_state

ALERT_TITLE = "通知の確認が必要です"


def _release(release_id: int) -> GitHubRelease:
    tag = f"v1.0.{release_id - 100}"
    return GitHubRelease(
        id=release_id,
        tag_name=tag,
        html_url=f"https://github.com/anthropics/claude-code/releases/tag/{tag}",
        body="- Added new thing\n",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


class World:
    """GitHub・Discord・git の代わり。起きたことを events に順に記録する。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.state_path = tmp_path / "state.json"
        self.releases: list[GitHubRelease] = []
        # 投稿ごとの結果（None は成功）。足りなければ成功
        self.post_outcomes: list[Exception | None] = []
        self.commit_failures: set[str] = set()
        self.events: list[str] = []
        self.resolve = "none"

        for key, value in {
            "GITHUB_PAT": "pat",
            "ANTHROPIC_API_KEY": "key",
            "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
            "STATE_PATH": str(self.state_path),
        }.items():
            monkeypatch.setenv(key, value)
        for key in ("DRY_RUN", "PREVIEW", "RESOLVE_PENDING", "STATE_COMMIT_COMMAND"):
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
        return next(r for r in self.releases if r.id == release_id)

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
        for key, value in env.items():
            self._monkeypatch.setenv(key, value)
        self.events.clear()
        return main.run()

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


def test_resolve_skip_marks_held_as_done_without_posting(world: World) -> None:
    world.releases.append(_release(103))
    assert world.run(_state(last=102, pending=[101, 103]), RESOLVE_PENDING="skip") == 0

    assert not any(e.startswith("post") for e in world.events)
    state = world.state
    assert state.pending == []
    # 既読の位置は、保留の解消で進むことはあっても戻らない
    assert state.last_release_id == 103
    assert [(d.tag_name, d.message_id) for d in state.deliveries] == [
        ("v1.0.1", None),
        ("v1.0.3", None),
    ]


def test_resolve_deliver_posts_held_release(world: World) -> None:
    assert world.run(_state(last=102, pending=[101]), RESOLVE_PENDING="deliver") == 0

    assert [e for e in world.events if e.startswith(("fetch", "post"))] == [
        "fetch 101",
        "post Claude Code v1.0.1",
    ]
    state = world.state
    assert state.pending == []
    assert state.last_release_id == 102  # 古いリリースを投稿しても既読の位置は戻らない


def test_resolve_deliver_rejected_keeps_old_release_held(world: World) -> None:
    world.post_outcomes = [DeliveryError("400")]
    assert world.run(_state(last=102, pending=[101]), RESOLVE_PENDING="deliver") == 1

    # 既読の位置より古いので、保留を外すと二度と拾えない。保留のまま改めて知らせる
    assert world.events[-2:] == [
        f"post {ALERT_TITLE}",
        "commit chore(state): record hold alert pending=['v1.0.1']",
    ]
    assert [(p.tag_name, p.alerted) for p in world.state.pending] == [("v1.0.1", True)]


def test_dry_run_neither_holds_nor_alerts(world: World) -> None:
    before = _state(pending=[105], alerted=False)
    assert world.run(before, DRY_RUN="true") == 0

    assert world.events == []
    assert world.state == before


def test_resolve_skip_clears_hold_even_if_release_is_gone(world: World) -> None:
    assert world.run(_state(last=102, pending=[109]), RESOLVE_PENDING="skip") == 0

    state = world.state
    assert state.pending == []
    assert state.last_release_id == 102
