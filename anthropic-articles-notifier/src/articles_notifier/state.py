"""state.json の読み書き。"""

from __future__ import annotations

import json
from pathlib import Path

from .models import SourceState, State


def load_state(path: str | Path) -> State:
    """state.json を読み込む。未存在または空の場合は空の State を返す。"""
    p = Path(path)
    if not p.exists():
        return State()
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return State()
    return State.model_validate(json.loads(raw))


def save_state(path: str | Path, state: State) -> None:
    """state.json に書き込む。

    差分を読みやすくするため、配信元はキー順、URL は重複を除いてソートして保存する。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"sources": {key: _dump_source(src) for key, src in sorted(state.sources.items())}}
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _dump_source(src: SourceState) -> dict:
    data: dict = {"seen": sorted(set(src.seen))}
    # 空のときは書かない（通常の state.json の差分を増やさないため）
    if src.pending:
        data["pending"] = [p.model_dump(mode="json") for p in src.pending]
    if src.deliveries:
        data["deliveries"] = [d.model_dump(mode="json") for d in src.deliveries]
    return data
