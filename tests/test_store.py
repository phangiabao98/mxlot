import asyncio
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from mxlot_core.models import Artifact, AttemptFailure
from mxlot_core.store import Store
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


def artifact(ref: str, payload: str) -> Artifact:
    return Artifact(ref=ref, digest=sha256(payload.encode()).hexdigest())


async def submit(store: Store) -> UUID:
    run_id = uuid4()
    profile = {"harness": "codex", "model": "fake", "scope": "tool_only"}
    await store.submit(
        run_id=run_id,
        request_id=uuid4(),
        deadline_seconds=600,
        pinned_config={
            "roles": dict.fromkeys(("portfolio", "ml", "research"), profile),
            "lease_seconds": 30,
            "max_attempts": 3,
        },
        input_file=artifact("input.json", "portfolio request"),
    )
    return run_id


async def expire_lease(store: Store, attempt_id: UUID) -> None:
    async with store.engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE task_attempts SET lease_expires_at = now() - interval '1 second' "
                "WHERE attempt_id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        )


async def expire_run(store: Store, run_id: UUID) -> None:
    async with store.engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE runs SET deadline_at = now() - interval '1 second' "
                "WHERE run_id = :run_id"
            ),
            {"run_id": run_id},
        )


async def test_dispatch_replays_after_worker_restarts_and_rejects_conflicts(
    store: Store,
) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    forecast_input = artifact("forecast.json", "forecast request")
    receipts = await asyncio.gather(
        store.dispatch(dispatch, "forecast", uuid4(), forecast_input),
        store.dispatch(dispatch, "forecast", uuid4(), forecast_input),
    )
    assert receipts[0] == receipts[1]
    with pytest.raises(AttemptFailure) as conflict:
        await store.dispatch(
            dispatch, "forecast", uuid4(), artifact("other.json", "other request")
        )
    assert conflict.value.code == "consultation_conflict"
    forecast = await store.claim()
    assert forecast is not None
    assert forecast.request_id == receipts[0]
    assert await store.publish(forecast, artifact("forecast-result.json", "forecast"))

    await expire_lease(store, dispatch.attempt_id)
    restarted = await store.claim()
    assert restarted is not None
    assert restarted.request_id == dispatch.request_id
    assert restarted.phase == "dispatch"
    assert restarted.attempt_id != dispatch.attempt_id
    replayed = await store.dispatch(
        restarted, "forecast", uuid4(), artifact("replay.json", "forecast request")
    )
    assert replayed == receipts[0]

    status = await store.status(run_id)
    assert status is not None
    assert {request["request_id"] for request in status["requests"]} == {
        dispatch.request_id,
        receipts[0],
    }


@pytest.mark.parametrize("last_child_finishes_early", [True, False])
async def test_children_schedule_synthesis_once(
    store: Store, last_child_finishes_early: bool
) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    for slot in ("forecast", "research"):
        child_id = await store.dispatch(
            dispatch, slot, uuid4(), artifact(f"{slot}.json", slot)
        )
        child = await store.claim()
        assert child is not None
        assert child.request_id == child_id
        if slot == "research" and not last_child_finishes_early:
            assert await store.park(dispatch)
            assert await store.claim() is None
        assert await store.publish(child, artifact(f"{slot}-result.json", slot))

    if last_child_finishes_early:
        assert await store.claim() is None
        assert await store.park(dispatch)
    claims = await asyncio.gather(store.claim(), store.claim())
    (synthesis,) = [claim for claim in claims if claim is not None]
    assert synthesis.request_id == dispatch.request_id
    assert synthesis.phase == "synthesis"
    assert synthesis.attempt_id != dispatch.attempt_id
    result = artifact("recommendation.json", "hold")
    assert await store.publish(synthesis, result)
    assert not await store.cancel(run_id)
    assert await store.claim() is None

    status = await store.status(run_id)
    assert status is not None
    assert status["status"] == "succeeded"
    assert status["result_ref"] == result.ref


async def test_expired_attempt_cannot_publish_before_or_after_replacement(
    store: Store,
) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    child_id = await store.dispatch(
        dispatch, "forecast", uuid4(), artifact("forecast.json", "input")
    )
    old = await store.claim()
    assert old is not None
    assert old.request_id == child_id
    stale_result = artifact("stale.json", "stale")

    await expire_lease(store, old.attempt_id)
    assert not await store.publish(old, stale_result)
    replacement = await store.claim()
    assert replacement is not None
    assert replacement.request_id == child_id
    assert replacement.attempt_id != old.attempt_id
    assert replacement.attempt_number == old.attempt_number + 1
    assert not await store.renew(old)
    assert not await store.publish(old, stale_result)
    current_result = artifact("current.json", "current")
    assert await store.publish(replacement, current_result)
    assert not await store.publish(old, stale_result)

    status = await store.status(run_id)
    assert status is not None
    by_request = {request["request_id"]: request for request in status["requests"]}
    assert by_request[child_id]["result_ref"] == current_result.ref


async def test_cancel_blocks_unfinished_work_and_preserves_accepted_results(
    store: Store,
) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    forecast_id = await store.dispatch(
        dispatch, "forecast", uuid4(), artifact("forecast.json", "forecast")
    )
    forecast = await store.claim()
    assert forecast is not None
    assert forecast.request_id == forecast_id
    accepted = artifact("accepted.json", "accepted forecast")
    assert await store.publish(forecast, accepted)
    research_id = await store.dispatch(
        dispatch, "research", uuid4(), artifact("research.json", "research")
    )
    research = await store.claim()
    assert research is not None
    assert research.request_id == research_id

    assert await store.cancel(run_id)
    assert not await store.renew(research)
    assert not await store.publish(research, artifact("late.json", "late research"))
    with pytest.raises(AttemptFailure) as late_dispatch:
        await store.dispatch(
            dispatch, "forecast", uuid4(), artifact("forecast.json", "forecast")
        )
    assert late_dispatch.value.code == "attempt_inactive"
    assert await store.claim() is None

    status = await store.status(run_id)
    assert status is not None
    assert status["status"] == "cancelled"
    by_request = {request["request_id"]: request for request in status["requests"]}
    assert by_request[forecast_id]["result_ref"] == accepted.ref
    assert by_request[research_id]["status"] == "cancelled"
    assert by_request[research_id]["result_ref"] is None


async def test_run_deadline_blocks_publication_and_continuation(store: Store) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    forecast_id = await store.dispatch(
        dispatch, "forecast", uuid4(), artifact("forecast.json", "forecast")
    )
    forecast = await store.claim()
    assert forecast is not None
    assert forecast.request_id == forecast_id
    assert await store.publish(forecast, artifact("forecast-result.json", "forecast"))
    research_id = await store.dispatch(
        dispatch, "research", uuid4(), artifact("research.json", "research")
    )
    assert await store.park(dispatch)
    research = await store.claim()
    assert research is not None
    assert research.request_id == research_id

    await expire_run(store, run_id)
    assert not await store.publish(research, artifact("late.json", "late research"))
    assert await store.claim() is None

    status = await store.status(run_id)
    assert status is not None
    assert status["status"] == "timed_out"
    by_request = {request["request_id"]: request for request in status["requests"]}
    assert by_request[dispatch.request_id]["result_ref"] is None
    assert by_request[research.request_id]["result_ref"] is None


async def test_claim_does_not_start_a_run_past_its_deadline(store: Store) -> None:
    run_id = await submit(store)
    await expire_run(store, run_id)

    assert await store.claim() is None
    status = await store.status(run_id)
    assert status is not None
    assert status["status"] == "timed_out"
    assert status["requests"][0]["attempts"] == []


async def test_timed_out_consultation_still_allows_synthesis(store: Store) -> None:
    run_id = await submit(store)
    dispatch = await store.claim()
    assert dispatch is not None
    forecast_id = await store.dispatch(
        dispatch, "forecast", uuid4(), artifact("forecast.json", "forecast")
    )
    research_id = await store.dispatch(
        dispatch, "research", uuid4(), artifact("research.json", "research")
    )
    assert await store.park(dispatch)
    async with store.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE task_requests SET deadline_at = clock_timestamp() WHERE request_id = :id"
            ),
            {"id": forecast_id},
        )
    research = await store.claim()
    assert research is not None and research.request_id == research_id
    assert await store.publish(research, artifact("research-result.json", "findings"))
    synthesis = await store.claim()
    assert synthesis is not None and synthesis.phase == "synthesis"
    status = await store.status(run_id)
    forecast = next(
        row for row in status["requests"] if row["request_id"] == forecast_id
    )
    assert forecast["status"] == "timed_out"
    assert forecast["attempts"] == []
