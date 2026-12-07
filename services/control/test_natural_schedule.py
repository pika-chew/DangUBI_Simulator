from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path
import os
import random

import pytest

from services.control.fleet import FleetOBDRequest, FleetRequest, allocation, iter_vehicle_days, obd, preview
from services.control.generation_session import GenerationSession
from services.control.operation_plan import (
    NATURAL_PLAN_VERSION, OperationSettings, day_of, day_trips, upcoming, vehicle_key,
)
from services.control.operation_runtime import OperationGenerator, settings_diff
from services.control.registry import DevelopmentPseudonyms, Registry
from services.control.schedule import instant
from services.control.traffic_focus import PARKING_MS, TrafficFocus, calibrate, midnight_ms


MONDAY = date(2026, 11, 23)
WORKER = Path(os.environ.get("DANGUBI_TEST_WORKER") or
              Path(__file__).resolve().parents[2] / ".local" / ("worker.exe" if os.name == "nt" else "worker"))


def trial(**changes):
    body = dict(
        fleet_version="fleet-plan-5", vehicle_count=180, seed=42, interval_ms=60000,
        measurement={"start": "2026-11-23T00:00:00+09:00", "end": "2026-11-30T00:00:00+09:00"},
    )
    return FleetRequest(**(body | changes))


def crossing_trial(req):
    for vehicle, fixed in allocation(req).items():
        for trip in iter_vehicle_days(req, vehicle, fixed):
            a, b = instant(trip["start"]), instant(trip["end"])
            if a < midnight_ms(day_of(b)) < b and midnight_ms(MONDAY) <= a < b < midnight_ms(MONDAY + timedelta(days=7)):
                return vehicle, a, b, trip["road_profile"]
    pytest.fail("자정을 넘기는 시험 운행을 찾지 못했습니다.")


def test_new_trial_focus_keeps_day_boundaries_and_replays_single_day():
    req = trial(traffic_focus={"windows": [
        {"start": "04:00", "end": "05:30", "target_percent": 30},
        {"start": "22:30", "end": "24:00", "target_percent": 30},
    ]})
    vehicle, a, b, _ = crossing_trial(req)
    fixed = allocation(req)[vehicle]
    trips = list(iter_vehicle_days(req, vehicle, fixed))
    assert all(instant(second["start"]) - instant(first["end"]) >= PARKING_MS
               for first, second in pairwise(trips))
    departure = day_of(a)
    assert [t for t in trips if day_of(instant(t["start"])) == departure] == list(
        iter_vehicle_days(req, vehicle, fixed, only=departure)
    )
    assert sum(instant(t["end"]) == b and instant(t["start"]) == a for t in trips) == 1
    assert not list(iter_vehicle_days(trial(day_off_probability=1), vehicle, fixed))


def test_focus_does_not_count_adjacent_parking_guards_as_today_drivers():
    start = midnight_ms(MONDAY)
    end = midnight_ms(MONDAY + timedelta(days=1))
    adjacent = [(start - 3600000, start - 600000, "urban"), (end + 600000, end + 3600000, "urban")]
    focus = TrafficFocus(windows=[{"start": "08:00", "end": "09:00", "target_percent": 50}])
    report = calibrate([(adjacent, lambda *_: random.Random(42))], focus, MONDAY, keep_day_boundaries=True)
    assert report["windows"][0]["active_vehicle_percent"] == 0
    assert report["windows"][0]["maximum_percent"] == 0


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_trial_obd_replays_a_single_trip_across_midnight():
    req = trial()
    vehicle, a, b, _ = crossing_trial(req)
    result = preview(req, vehicle_id=vehicle)
    row = next(r for r in result["trips"] if r["start_ms"] == a)
    midnight = midnight_ms(day_of(b))
    data = obd(FleetOBDRequest(fleet=req), vehicle, row["trip_key"], WORKER,
               midnight - 60000, b, 0, 100)
    messages = data["messages"]
    assert messages[0]["ts"] == midnight - 60000
    assert any(m["ts"] >= midnight for m in messages)
    assert all(m["ty"] == 4 and m["pld"]["tid"] == row["tid"] for m in messages)
    assert data["trip"]["ts"] == b
    assert data["trip"]["pld"]["tid"] == row["tid"]


def test_saved_operation_settings_keep_old_planner():
    legacy = OperationSettings()
    saved = legacy.model_dump(exclude={"schedule_version"})
    assert not settings_diff(saved, legacy.model_dump())
    assert settings_diff(saved, legacy.model_copy(update={"schedule_version": NATURAL_PLAN_VERSION}).model_dump()) == ["운행 일정 방식"]
    assert OperationSettings.model_validate(saved) == legacy


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_operations_crossing_trip_and_checkpoint_continuity(tmp_path):
    registry = Registry(tmp_path / "natural.sqlite3", DevelopmentPseudonyms(b"k" * 32), seed=911)
    req = trial()
    registry.register(180, dict(pattern_mix=req.pattern_mix.model_dump(), road_mix=req.road_mix.model_dump(),
                                trip_min_minutes=3, trip_max_minutes=120, anomaly_vehicle_percent=0))
    settings = OperationSettings(schedule_version=NATURAL_PLAN_VERSION, interval_ms=60000, day_off_probability=0)
    found = None
    for info in registry.session_vehicles():
        vehicle = vehicle_key(info["id"])
        for i in range(7):
            day = MONDAY + timedelta(days=i)
            if any(a < midnight_ms(day_of(b)) < b for a, b, _ in day_trips(settings, registry.seed(), vehicle, info["fixed"], day)):
                rows = upcoming(settings, registry.seed(), info["id"], info["fixed"], day, midnight_ms(day), None)
                found = info, next(row for row in rows if row["start_ms"] < midnight_ms(day_of(row["end_ms"])) < row["end_ms"]), next(rows)
                break
        if found:
            break
    assert found is not None
    info, row, following = found
    assert following["start_ms"] - row["end_ms"] >= PARKING_MS
    vehicle, key = row["vehicle_id"], row["trip_key"]
    cut = midnight_ms(day_of(row["end_ms"]))
    session = GenerationSession(WORKER)
    try:
        gen = OperationGenerator(registry, WORKER, settings, registry.seed())
        gen.add(vehicle, info)
        gen.remember(row)
        full = gen.generate(vehicle, key, 0, session, 100)
        while full["has_more"]:
            page = gen.generate(vehicle, key, len(full["messages"]), session, 100)
            full["messages"].extend(page["messages"])
            full.update(has_more=page["has_more"], trip=page["trip"])
        assert all(m["pld"]["tid"] == row["tid"] for m in full["messages"])
        assert any(m["ts"] < cut for m in full["messages"])
        assert any(m["ts"] >= cut for m in full["messages"])
        assert full["trip"]["ts"] == row["end_ms"]
        assert full["trip"]["pld"]["tid"] == row["tid"]

        recovered = dict(row, observed_start_ms=cut, started_before_window=True, recovered=True,
                         initial=gen.cursors[vehicle]["initial"])
        replay = OperationGenerator(registry, WORKER, settings, registry.seed())
        replay.add(vehicle, info)
        replay.remember(recovered)
        partial = replay.generate(vehicle, key, 0, session, 100)
        assert partial["messages"] == [m for m in full["messages"] if m["ts"] >= cut]
        assert partial["trip"] == full["trip"]
    finally:
        session.close()
