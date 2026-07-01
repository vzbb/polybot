from datetime import datetime, timezone

import strategy_arena as arena


def test_arena_positions_drop_fixed_hold_clock() -> None:
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)
    position = {
        "opened_at": now.isoformat(),
        "hold_seconds": 20,
        "max_hold_seconds": 240,
        "resolve_after": "legacy-clock",
        "max_resolve_after": "legacy-max-clock",
    }

    arena._remove_fixed_hold_clock(position, now, "test")

    assert "hold_seconds" not in position
    assert "max_hold_seconds" not in position
    assert "resolve_after" not in position
    assert "max_resolve_after" not in position
    assert position["planned_hold_seconds"] == 20
    assert position["planned_max_hold_seconds"] == 240
    assert position["timing_model"] == "price_action_review"
    assert position["fixed_hold_clock_removed"] is True
    assert position["review_after"]
    assert position["last_review_schedule"]["reason"] == "test"
    assert 8 <= position["last_review_schedule"]["review_seconds"] <= 32
