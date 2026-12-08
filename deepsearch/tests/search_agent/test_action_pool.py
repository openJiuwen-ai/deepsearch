from __future__ import annotations

import asyncio
import json
import random
import threading
from collections import deque
from pathlib import Path

import pytest

from openjiuwen_deepsearch.algorithm.search_agent.action_pool import (
    MAX_STATE_DEPTH,
    ActionPool,
)

pytestmark = pytest.mark.unit
from openjiuwen_deepsearch.framework.openjiuwen.agent.search_context import Result


def test_action_pool_sample_prioritizes_immediate_queue(base_action) -> None:
    pool = ActionPool()
    regular = base_action.model_copy(update={"id": "regular"})
    immediate = base_action.model_copy(update={"id": "immediate"})
    pool.add([regular])
    pool.immediate_queue = deque([immediate])

    sampled = pool.sample(1)

    assert [a.id for a in sampled] == ["immediate"]
    assert [a.id for a in pool.running_actions] == ["immediate"]
    assert [a.id for a in pool._pool] == ["regular"]


def test_action_pool_record_completed_handles_missing_running(base_action) -> None:
    pool = ActionPool()

    pool.record_completed(base_action, None)

    assert len(pool.completed_actions) == 1
    assert pool.completed_actions[0][0].id == base_action.id
    assert pool.completed_actions[0][1] is None


def test_action_pool_get_best_guess_returns_highest_candidate(base_action) -> None:
    pool = ActionPool()
    weak = base_action.model_copy(
        update={
            "id": "weak",
            "state": base_action.state.model_copy(
                update={
                    "state": [
                        base_action.state.state[0].model_copy(
                            update={"candidate": "Lyon", "candidate_strength": 0.4}
                        )
                    ]
                }
            ),
        }
    )
    strong = base_action.model_copy(
        update={
            "id": "strong",
            "state": base_action.state.model_copy(
                update={
                    "state": [
                        base_action.state.state[0].model_copy(
                            update={"candidate": "Paris", "candidate_strength": 0.9}
                        )
                    ]
                }
            ),
        }
    )
    pool.completed_actions = [(weak, None), (strong, None)]

    best = pool.get_best_guess()

    assert best is not None
    action, result, candidate = best
    assert action.id == "strong"
    assert result is None
    assert candidate == "Paris"


def test_action_pool_add_and_sample_updates_json_snapshot(
    tmp_log_dir: Path, base_action
) -> None:
    pool = ActionPool()
    pool.log_dir = str(tmp_log_dir)
    pool.add([base_action])

    sampled = pool.sample(1)

    assert len(sampled) == 1
    assert (tmp_log_dir / "action_pool.json").exists()


@pytest.mark.asyncio
async def test_action_pool_flush_snapshot_persists_latest_async_state(
    tmp_log_dir: Path, base_action
) -> None:
    pool = ActionPool()
    pool.log_dir = str(tmp_log_dir)
    pool.add([base_action])

    sampled = pool.sample(1)
    assert len(sampled) == 1

    result = Result(messages=[], new_states=[], found_answer=None, previous_action_id=sampled[0].id)
    pool.record_completed(sampled[0], result)

    await pool.flush_snapshot()

    snapshot = json.loads((tmp_log_dir / "action_pool.json").read_text(encoding="utf-8"))
    assert snapshot["pending"] == []
    assert snapshot["running"] == []
    assert len(snapshot["completed"]) == 1
    assert snapshot["completed"][0]["id"] == sampled[0].id
    assert snapshot["completed"][0]["has_result"] is True


@pytest.mark.asyncio
async def test_action_pool_flush_snapshot_handles_write_failure(
    tmp_log_dir: Path, base_action, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pool = ActionPool()
    pool.log_dir = str(tmp_log_dir)

    emitted = False

    def fail_write(snapshot: dict) -> None:
        raise OSError("boom")

    def mark_emitted(snapshot: dict) -> None:
        nonlocal emitted
        emitted = True

    monkeypatch.setattr(pool, "_write_pool_json_sync", fail_write)
    monkeypatch.setattr(pool, "_emit_pool_snapshot", mark_emitted)

    caplog.set_level("ERROR")
    pool.add([base_action])

    await pool.flush_snapshot()

    assert pool._snapshot_task is None
    assert not emitted
    assert not (tmp_log_dir / "action_pool.json").exists()
    assert "failed: boom" in caplog.text


@pytest.mark.asyncio
async def test_action_pool_save_pool_json_coalesces_rapid_async_updates(
    tmp_log_dir: Path, base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = ActionPool()
    pool.log_dir = str(tmp_log_dir)

    snapshots: list[dict] = []
    first_write_started = threading.Event()
    release_first_write = threading.Event()

    def capture_write(snapshot: dict) -> None:
        snapshots.append(json.loads(json.dumps(snapshot)))
        if len(snapshots) == 1:
            first_write_started.set()
            assert release_first_write.wait(timeout=1)

    monkeypatch.setattr(pool, "_write_pool_json_sync", capture_write)
    monkeypatch.setattr(pool, "_emit_pool_snapshot", lambda snapshot: None)

    action_two = base_action.model_copy(update={"id": "action-2"})
    action_three = base_action.model_copy(update={"id": "action-3"})

    pool.add([base_action])
    await asyncio.to_thread(first_write_started.wait, 1)

    pool.add([action_two])
    pool.add([action_three])
    release_first_write.set()

    await pool.flush_snapshot()

    assert len(snapshots) == 2
    assert [item["id"] for item in snapshots[-1]["pending"]] == [
        base_action.id,
        action_two.id,
        action_three.id,
    ]
    assert pool._snapshot_task is None


@pytest.mark.asyncio
async def test_action_pool_flush_snapshot_supports_concurrent_waiters(
    tmp_log_dir: Path, base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = ActionPool()
    pool.log_dir = str(tmp_log_dir)

    snapshots: list[dict] = []
    first_write_started = threading.Event()
    release_first_write = threading.Event()

    def capture_write(snapshot: dict) -> None:
        snapshots.append(json.loads(json.dumps(snapshot)))
        if len(snapshots) == 1:
            first_write_started.set()
            assert release_first_write.wait(timeout=1)

    monkeypatch.setattr(pool, "_write_pool_json_sync", capture_write)
    monkeypatch.setattr(pool, "_emit_pool_snapshot", lambda snapshot: None)

    pool.add([base_action])
    await asyncio.to_thread(first_write_started.wait, 1)

    sampled = pool.sample(1)
    result = Result(messages=[], new_states=[], found_answer=None, previous_action_id=sampled[0].id)
    pool.record_completed(sampled[0], result)

    waiters = [asyncio.create_task(pool.flush_snapshot()) for _ in range(3)]
    await asyncio.sleep(0)
    release_first_write.set()
    await asyncio.gather(*waiters)

    assert len(snapshots) == 2
    assert snapshots[-1]["pending"] == []
    assert snapshots[-1]["running"] == []
    assert len(snapshots[-1]["completed"]) == 1
    assert snapshots[-1]["completed"][0]["id"] == sampled[0].id
    assert snapshots[-1]["completed"][0]["has_result"] is True
    assert pool._snapshot_task is None


def test_depth_penalty_never_produces_negative_score(base_action) -> None:
    pool = ActionPool()
    deep = base_action.model_copy(
        update={
            "id": "deep-13",
            "state": base_action.state.model_copy(update={"depth": 13}),
        }
    )

    assert pool._get_score(deep) >= 0.0


def test_sample_all_deep_actions_does_not_starve(base_action) -> None:
    """Deep-but-eligible actions are still sampled; the cap is what excludes them.

    ``MAX_STATE_DEPTH`` is the soft cap, so ``depth == MAX_STATE_DEPTH`` is no
    longer eligible.  This test therefore uses ``MAX_STATE_DEPTH - 1`` to keep
    checking "many deep actions do not starve" without contradicting the cap.
    """
    pool = ActionPool()
    deep_actions = [
        base_action.model_copy(
            update={
                "id": f"deep-{index}",
                "state": base_action.state.model_copy(update={"depth": MAX_STATE_DEPTH - 1}),
            }
        )
        for index in range(3)
    ]
    pool.add(deep_actions)

    sampled = pool.sample(2)

    assert len(sampled) == 2
    assert all(action.state.depth == MAX_STATE_DEPTH - 1 for action in sampled)


def test_sample_zero_weight_fallback_prefers_shallow_actions(base_action, monkeypatch: pytest.MonkeyPatch) -> None:
    """When all base scores are non-positive the fallback still respects the depth soft cap."""
    pool = ActionPool()
    captured_weights = []

    def capture_choices(population, weights=None, *, k=1, **_):
        if weights is not None:
            captured_weights.append(list(weights))
        return [population[0]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    def zero_score_action(action_id: str, depth: int) -> Action:
        return base_action.model_copy(
            update={
                "id": action_id,
                "proposal": base_action.proposal.model_copy(update={"score": 0.0}),
                "state": base_action.state.model_copy(
                    update={
                        "depth": depth,
                        "state": [
                            base_action.state.state[0].model_copy(
                                update={"candidate_strength": 0.0}
                            )
                        ],
                    }
                ),
            }
        )

    shallow = zero_score_action("shallow", 2)
    # Stay strictly below the soft cap: ``depth == MAX_STATE_DEPTH`` is retired
    # by the fallback, so using 12 here would leave a single eligible action and
    # there would be no second weight to compare against.
    deep = zero_score_action("deep", MAX_STATE_DEPTH - 1)
    pool.add([shallow, deep])

    sampled = pool.sample(1)

    assert len(sampled) == 1
    assert captured_weights, "zero-weight fallback should have used random.choices"
    # The shallow action should receive the larger fallback weight.
    assert captured_weights[-1][0] > captured_weights[-1][1]


def _zero_score_action(base_action, action_id: str, depth: int) -> Action:
    """Action whose base score is 0.0, so the weighted (non-fallback) path is dead."""
    return base_action.model_copy(
        update={
            "id": action_id,
            "proposal": base_action.proposal.model_copy(update={"score": 0.0}),
            "state": base_action.state.model_copy(
                update={
                    "depth": depth,
                    "state": [
                        base_action.state.state[0].model_copy(update={"candidate_strength": 0.0})
                    ],
                }
            ),
        }
    )


def test_sample_weights_never_negative_with_shallow_and_depth_13(
    base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shallow action merged with a ``depth=13`` action must keep weights non-negative.

    ``depth > MAX_STATE_DEPTH`` is where ``(MAX_STATE_DEPTH - depth)`` goes
    negative: before the clamp this produced a negative weight and
    ``random.choices`` raised ``ValueError``.  The deep action must be sampled
    with weight exactly ``0.0`` while the shallow one keeps the whole mass.
    """
    pool = ActionPool()
    captured: list[list[float]] = []

    def capture_choices(population, weights=None, *, k=1, **_):
        captured.append(list(weights))
        # Return the shallow action (index 0) so the deep one stays in the pool
        # and its weight remains observable.
        return [population[0]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    # Give the shallow action real mass; the deep one is clamped to 0.
    shallow = _zero_score_action(base_action, "shallow", 2)
    shallow = shallow.model_copy(
        update={"proposal": shallow.proposal.model_copy(update={"score": 1.0})}
    )
    deep = _zero_score_action(base_action, "deep-13", 13)
    pool.add([shallow, deep])

    sampled = pool.sample(1)

    assert len(sampled) == 1
    assert captured, "weighted sampling should have run"
    weights = captured[-1]
    assert all(w >= 0.0 for w in weights), f"negative sampling weight: {weights}"
    assert weights[1] == 0.0, "a depth-13 action must be sampled with weight 0.0"
    assert weights[0] > 0.0
    assert pool._get_score(deep) == 0.0


def test_zero_weight_fallback_does_not_starve_past_max_state_depth(
    base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback sampling must retire ``depth >= MAX_STATE_DEPTH`` actions.

    ``_compute_base_score`` clamps the depth penalty to 0 at the cap, which is
    the "do not sample me any more" signal.  If the fallback keeps handing out
    positive weight to those actions the search never empties the pool, so
    ``retry_count_on_empty_action_space`` / ``ACTION_POOL_DEPLETED`` never fire
    and the run just burns its exploration budget.
    """
    pool = ActionPool()
    captured: list[list[float]] = []

    def capture_choices(population, weights=None, *, k=1, **_):
        captured.append(list(weights))
        return [population[0]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    pooled = [
        _zero_score_action(base_action, "capped", MAX_STATE_DEPTH),
        _zero_score_action(base_action, "past-cap", MAX_STATE_DEPTH + 1),
    ]
    pool.add(pooled)

    # Every action is at or past the cap: the pool must surface an empty sample
    # so the caller's retry / ACTION_POOL_DEPLETED logic takes over.
    sampled = pool.sample(1)

    assert sampled == [], "capped actions must not be sampled"
    assert captured == [], "the fallback must not resurrect capped actions"
    assert len(pool._pool) == len(pooled), "capped actions stay for the caller to retire"


def test_zero_weight_fallback_skips_capped_actions_when_a_shallow_one_exists(
    base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capped action must never win over an action still below the cap."""
    pool = ActionPool()
    captured: list[list[float]] = []

    def capture_choices(population, weights=None, *, k=1, **_):
        captured.append(list(weights))
        return [population[-1]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    pool.add([
        _zero_score_action(base_action, "shallow", 2),
        _zero_score_action(base_action, "capped", MAX_STATE_DEPTH),
        _zero_score_action(base_action, "past-cap", MAX_STATE_DEPTH + 1),
    ])

    sampled = pool.sample(1)

    # ``eligible`` shrinks to the single shallow action, so the weights list has
    # one entry and only that action can be picked.
    assert [a.id for a in sampled] == ["shallow"], f"sampled: {[a.id for a in sampled]}"
    assert captured and len(captured[-1]) == 1, f"weights: {captured}"
    assert [a.id for a in pool._pool] == ["capped", "past-cap"]


def test_zero_weight_fallback_weights_are_equal_without_depth_weight(
    base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``depth_weight=False`` must make the fallback agnostic to depth."""
    pool = ActionPool()
    pool.config.depth_weight = False
    captured: list[list[float]] = []

    def capture_choices(population, weights=None, *, k=1, **_):
        captured.append(list(weights))
        return [population[0]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    pool.add([
        _zero_score_action(base_action, "shallow", 2),
        # Stay strictly below MAX_STATE_DEPTH: a capped action is excluded from
        # the fallback, which would leave only one weight to compare.
        _zero_score_action(base_action, "deep", MAX_STATE_DEPTH - 1),
    ])

    pool.sample(1)

    assert captured, "fallback path should still call random.choices"
    weights = captured[-1]
    assert len(set(weights)) == 1, f"depth_weight=False must not favour shallow actions: {weights}"


def test_zero_weight_fallback_still_deduplicates_unique_states(
    base_action, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``promote_unique_states=True`` must keep down-weighting repeated states."""
    pool = ActionPool()
    pool.config.promote_unique_states = True
    captured: list[list[float]] = []

    def capture_choices(population, weights=None, *, k=1, **_):
        captured.append(list(weights))
        return [population[0]] * k

    monkeypatch.setattr(random, "choices", capture_choices)

    # Three actions sharing one state hash and one action with a distinct state.
    # ``MULTIPLE_STATES_DIVISOR_THRESHOLD`` is 1, so the repeated trio is halved
    # before the zero-total fallback is reached.
    repeated = base_action.state.state[0]
    same_hash = [
        base_action.model_copy(
            update={
                "id": f"same-{i}",
                "proposal": base_action.proposal.model_copy(update={"score": 0.0}),
                "state": base_action.state.model_copy(
                    update={
                        "depth": 3,
                        "state": [repeated.model_copy(update={"candidate_strength": 0.0})],
                    }
                ),
            }
        )
        for i in range(3)
    ]
    distinct = _zero_score_action(base_action, "distinct", 3)
    distinct = distinct.model_copy(
        update={
            "state": distinct.state.model_copy(
                update={
                    "state": [
                        distinct.state.state[0].model_copy(update={"candidate": "different-candidate"})
                    ]
                }
            )
        }
    )
    pool.add([*same_hash, distinct])

    pool.sample(1)

    assert captured, "fallback path should still call random.choices"
    weights = captured[-1]
    repeated_weight = weights[0]
    distinct_weight = weights[-1]
    # Fallback weights are computed before the uniqueness adjustment, so the
    # adjustment is applied to the fallback weights just like the normal path.
    # With three actions sharing a state hash and one unique, the shared ones
    # must carry 1/3 of the unique action's weight.
    assert repeated_weight < distinct_weight, (
        f"promote_unique_states must down-weight duplicates: {weights}"
    )
    assert repeated_weight == pytest.approx(distinct_weight / len(same_hash)), (
        f"duplicates should be divided by their share: {weights}"
    )
