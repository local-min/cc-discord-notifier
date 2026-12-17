"""main.run のテスト（プレビュー・dry run・通常実行）。外部 API はすべて差し替える。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from notifier import main, summarizer
from notifier.models import GitHubRelease, State
from notifier.state import load_state, save_state

RELEASE = GitHubRelease(
    id=999,
    tag_name="v9.9.9",
    html_url="https://github.com/anthropics/claude-code/releases/tag/v9.9.9",
    body="- Added new thing\n- Fixed old thing\n",
    published_at=datetime(2026, 11, 22, tzinfo=UTC),
)


def test_preview_processes_latest_without_touching_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    for key, value in {
        "GITHUB_PAT": "pat",
        "ANTHROPIC_API_KEY": "key",
        "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
        "STATE_PATH": str(state_path),
        "DRY_RUN": "true",
        "PREVIEW": "true",
    }.items():
        monkeypatch.setenv(key, value)

    since_ids: list[int | None] = []

    def fake_fetch(repo, token, since_id):
        since_ids.append(since_id)
        return [RELEASE]

    translated: list[list[str]] = []
    monkeypatch.setattr(main, "fetch_releases", fake_fetch)
    monkeypatch.setattr(summarizer, "new_client", lambda api_key: object())
    monkeypatch.setattr(
        main,
        "translate_release_items",
        lambda client, items: translated.append(items) or [f"訳 {i}" for i in items],
    )

    assert main.run() == 0
    assert since_ids == [None]  # 既読に関係なく最新を取りに行く
    assert translated == [["Added new thing"]]
    assert not state_path.exists()  # state は書かない


def _release(release_id: int, tag: str) -> GitHubRelease:
    return GitHubRelease(
        id=release_id,
        tag_name=tag,
        html_url=f"https://github.com/anthropics/claude-code/releases/tag/{tag}",
        body="- Added new thing\n",
        published_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


NEW_RELEASES = [_release(101, "v1.0.1"), _release(102, "v1.0.2")]
OLD_STATE = State(
    last_release_id=100,
    last_tag_name="v1.0.0",
    last_published_at=datetime(2026, 11, 1, tzinfo=UTC),
)


def _run(
    monkeypatch: pytest.MonkeyPatch, state_path: Path, *, dry_run: bool
) -> list[dict]:
    """新着 2 件がある状態で main.run を実行し、Discord へ送った Embed を返す。"""
    for key, value in {
        "GITHUB_PAT": "pat",
        "ANTHROPIC_API_KEY": "key",
        "DISCORD_WEBHOOK_URL": "https://discord.invalid/webhook",
        "STATE_PATH": str(state_path),
        "DRY_RUN": "true" if dry_run else "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PREVIEW", raising=False)

    posted: list[dict] = []
    monkeypatch.setattr(main, "fetch_releases", lambda repo, token, since_id: NEW_RELEASES)
    monkeypatch.setattr(summarizer, "new_client", lambda api_key: object())
    monkeypatch.setattr(
        main, "translate_release_items", lambda client, items: [f"訳 {i}" for i in items]
    )
    monkeypatch.setattr(
        main.discord_client, "post_embed", lambda url, embed: posted.append(embed)
    )
    assert main.run() == 0
    return posted


def test_dry_run_does_not_advance_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    save_state(state_path, OLD_STATE)
    before = state_path.read_bytes()

    posted = _run(monkeypatch, state_path, dry_run=True)

    assert posted == []
    # state が進むとワークフローが commit し、投稿していないリリースが二度と通知されない
    assert state_path.read_bytes() == before


def test_dry_run_on_first_run_does_not_create_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"

    assert _run(monkeypatch, state_path, dry_run=True) == []
    assert not state_path.exists()


def test_normal_run_posts_and_advances_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"
    save_state(state_path, OLD_STATE)

    posted = _run(monkeypatch, state_path, dry_run=False)

    assert len(posted) == 2
    state = load_state(state_path)
    assert (state.last_release_id, state.last_tag_name) == (102, "v1.0.2")
