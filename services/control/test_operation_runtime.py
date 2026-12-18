"""상시 운영 실행 시험. 실제 Worker 생성 세션과 일회성 로컬 mTLS 브로커만 사용한다(AWS 미접속)."""
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

from services.control.generation_session import GenerationSession
from services.control.operation_plan import OperationSettings, day_of, day_trips, trip_row, upcoming, vehicle_key, MIN_PARKING_MS
from services.control.operation_runtime import INITIAL_STATE, OperationController, OperationGenerator, with_vehicle_id
from services.control.message_codec import prepare_message
from services.control.registry import Registry, DevelopmentPseudonyms
from services.control.schedule import KST

ROOT = Path(__file__).resolve().parents[2]
WORKER = Path(os.environ.get("DANGUBI_TEST_WORKER") or os.environ.get("DANGUBI_WORKER") or ROOT / ".local" / ("worker.exe" if os.name == "nt" else "worker"))
SHORT = {"pattern_mix": {"commute": 60, "daytime": 20, "flexible": 20},
         "road_mix": {"urban": 50, "highway": 20, "congested": 10, "mixed": 20},
         "anomaly_vehicle_percent": 0, "trip_min_minutes": 2, "trip_max_minutes": 2}
SETTINGS = OperationSettings(interval_ms=1000, client_count=1)
DAY = date(2026, 11, 24)


def validate(message):
    # 제품 검사(app.validate_message)와 같은 본문 준비. 스키마 검사는 test_app에서 다룬다.
    return prepare_message(message)


def registry(tmp_path, count=1):
    reg = Registry(tmp_path / "registry.sqlite3", DevelopmentPseudonyms(b"k" * 32), seed=7)
    reg.register(count, SHORT)
    for info in reg.session_vehicles():
        reg.ensure_start_day(info["id"], DAY.isoformat())
    return reg


def first_trip(reg, vehicle=1):
    info = next(v for v in reg.session_vehicles() if v["id"] == vehicle)
    return info, next(upcoming(SETTINGS, reg.seed(), vehicle, info["fixed"], DAY, 0, None))


def test_plan_rules_next_day_resume_and_parking(tmp_path):
    reg = registry(tmp_path)
    info, _ = first_trip(reg)
    seed = reg.seed()
    rows = []
    for row in upcoming(SETTINGS, seed, 1, info["fixed"], DAY, 0, None):
        rows.append(row)
        if len(rows) == 20:
            break
    assert day_of(rows[0]["start_ms"]) >= DAY  # 시작 날짜 이전 운행 없음(다음 날부터)
    assert all(b["start_ms"] - a["end_ms"] >= MIN_PARKING_MS for a, b in zip(rows, rows[1:]))
    again = [r for r, _ in zip(upcoming(SETTINGS, seed, 1, info["fixed"], DAY, 0, None), range(20))]
    assert [r["trip_key"] for r in again] == [r["trip_key"] for r in rows]  # 결정적
    # 재개: 기준 시각이 운행 중간이면 그 운행은 건너뛰고(R3) 다음 운행부터(R1·R2).
    middle = (rows[3]["start_ms"] + rows[3]["end_ms"]) // 2
    resumed = next(upcoming(SETTINGS, seed, 1, info["fixed"], DAY, middle, rows[2]["end_ms"]))
    assert resumed["trip_key"] == rows[4]["trip_key"]
    assert vehicle_key(1) == "op000001" and rows[0]["vehicle_id"] == "op000001"


def collect(generator, vehicle, key):
    session = GenerationSession(WORKER)
    try:
        out, offset = [], 0
        while True:
            page = generator.generate(vehicle, key, offset, session=session, limit=50)
            out += page["messages"]
            offset += len(page["messages"])
            if not page["has_more"]:
                return out, page["trip"]
    finally:
        session.close()


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_regeneration_from_confirmed_point_is_identical(tmp_path):
    reg = registry(tmp_path)
    info, row = first_trip(reg)
    full_gen = OperationGenerator(reg, WORKER, SETTINGS, reg.seed())
    full_gen.add(row["vehicle_id"], info)
    full_gen.remember(row)
    messages, trip = collect(full_gen, row["vehicle_id"], row["trip_key"])
    assert len(messages) == (row["end_ms"] - row["start_ms"]) // 1000 and trip["ty"] == 3
    # 재시작한 프로세스처럼 새 생성기로 17번째 메시지까지 확인된 상태에서 다시 만든다.
    confirmed = messages[16]["ts"]
    recovered = trip_row(row["vehicle_id"], row["start_ms"], row["end_ms"], row["road_profile"], 1000, resume_after_ms=confirmed)
    recovered.update(recovered=True, initial=dict(INITIAL_STATE))
    again = OperationGenerator(reg, WORKER, SETTINGS, reg.seed())
    again.add(row["vehicle_id"], info)
    again.remember(recovered)
    rest, trip_again = collect(again, row["vehicle_id"], row["trip_key"])
    assert rest == messages[17:]
    assert trip_again == trip


def test_vehicle_id_envelope_is_first_and_keeps_body():
    wire = with_vehicle_id("PS64C36B1HDA81N43", prepare_message({"ty": 4, "ts": 5, "pld": {"tid": 1}}))
    assert wire.text == '{"vehicleId":"PS64C36B1HDA81N43","ty":4,"ts":5,"pld":{"tid":1}}'
    assert wire.size == len(wire.text.encode()) and wire["ts"] == 5
    # Worker 응답은 키가 알파벳순(pld, ts, ty)이어도 계약 순서(vehicleId, ty, ts, pld)로 보낸다.
    worker_order = {"pld": {"tid": 1, "a": 2}, "ts": 5, "ty": 4}
    wire = with_vehicle_id("0DSVCNEX7RS000001", prepare_message(worker_order))
    assert wire.text == '{"vehicleId":"0DSVCNEX7RS000001","ty":4,"ts":5,"pld":{"tid":1,"a":2}}'
    assert list(json.loads(wire.text)) == ["vehicleId", "ty", "ts", "pld"] and wire.size == len(wire.text.encode())


def controller(reg, clock):
    return OperationController(reg, WORKER, validate, clock=clock)


def arm_recovery(reg, row, remaining_ms=5000, settings=SETTINGS, alias=None):
    """비정상 종료 직후 상태: 운행 시작 기록과 마지막 확인 시각을 둔다."""
    trip = {"key": row["trip_key"], "a": row["start_ms"], "b": row["end_ms"], "profile": row["road_profile"], "initial": dict(INITIAL_STATE)}
    if alias is not None:
        trip["alias"] = alias
    reg.save_trip_start(row_id(row), trip)
    reg.save_confirmed({row_id(row): row["end_ms"] - remaining_ms})
    reg.update_operation(last_stop="abnormal", virtual_checkpoint_ms=row["end_ms"] - remaining_ms,
                         settings=settings.model_dump())


def row_id(row):
    return int(row["vehicle_id"][2:])


def wait_for(predicate, timeout=30):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return True
        time.sleep(.1)
    return False


def state(reg, vehicle=1):
    with sqlite3.connect(reg.path) as con:
        # 확인 시각은 좁은 표(vehicle_progress)를 먼저, 없으면 이전 칸을 읽는다(제품 읽기와 같은 규칙).
        return con.execute("""SELECT s.trip, COALESCE(p.confirmed_ts, s.confirmed_ts), s.last_end_ms FROM vehicle_state s
            LEFT JOIN vehicle_progress p ON p.id=s.id WHERE s.id=?""", (vehicle,)).fetchone()


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_recovery_then_graceful_stop_completes_trip(tmp_path):
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    arm_recovery(reg, row)
    ops = controller(reg, clock=lambda: (row["end_ms"] - 5000) / 1000)
    ops.start(SETTINGS)
    assert wait_for(lambda: ops.live.get("vehicles") == 1)
    ops.stop()
    assert wait_for(lambda: ops.live.get("stop_estimate_ms") is not None)
    assert ops.live["stop_trip_end_ms"] == row["end_ms"]
    assert wait_for(lambda: state(reg)[0] is None)  # Trip 확인 → 운행 종료 기록
    assert ops.wait(20)
    trip, confirmed, last_end = state(reg)
    assert trip is None and confirmed is None and last_end == row["end_ms"]
    live = ops.live["result"]
    assert live["recovered_trips"] == 1 and live["trip_count"] == 1
    assert live["microtrip_count"] == 4  # 확인된 이후(b-4s..b-1s)만 다시 보냈다.
    assert ops.recent_transmissions()["messages"] == []  # dry run은 MQTT 수신 확인에 포함하지 않는다
    op = reg.operation()
    assert op["state"] == "stopped" and op["last_stop"] == "graceful"
    assert reg.summary()["status"]["ready"]["count"] == 1
    kinds = [e["kind"] for e in reg.events()]
    assert "recover_trip" in kinds and "graceful_stop" in kinds


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_force_stop_keeps_confirmed_point_and_resumes(tmp_path):
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    arm_recovery(reg, row, remaining_ms=20000)
    first = controller(reg, clock=lambda: (row["end_ms"] - 20000) / 1000)
    first.start(SETTINGS)
    time.sleep(7)  # 체크포인트(5초) 이후 강제 중단
    first.stop(force=True)
    assert first.wait(20)
    op = reg.operation()
    trip, confirmed, _ = state(reg)
    assert op["last_stop"] == "abnormal" and trip is not None
    assert confirmed > row["end_ms"] - 20000  # 확인 지점이 앞으로 갔다.
    resumed = controller(reg, clock=lambda: time.time())
    resumed.start(SETTINGS)
    assert wait_for(lambda: state(reg)[0] is None)
    resumed.stop()
    assert resumed.wait(20)
    assert resumed.live["result"]["microtrip_count"] <= (row["end_ms"] - confirmed) // 1000
    assert reg.operation()["last_stop"] == "graceful"


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_pause_freezes_clock_and_restart_rejects_changed_trip_settings(tmp_path):
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    arm_recovery(reg, row, remaining_ms=7000)
    ops = controller(reg, clock=time.time)
    with pytest.raises(RuntimeError, match="당시 설정"):
        ops.start(SETTINGS.model_copy(update={"interval_ms": 2000}))
    ops.start(SETTINGS)
    try:
        assert wait_for(lambda: ops.live.get("result", {}).get("processed_messages", 0) >= 1)
        ops.pause(True)
        assert wait_for(lambda: reg.operation()["state"] == "paused")
        frozen = reg.operation()["virtual_checkpoint_ms"]
        produced = ops.live["result"]["processed_messages"]
        time.sleep(1.1)
        assert reg.operation()["virtual_checkpoint_ms"] == frozen
        assert ops.live["result"]["processed_messages"] == produced
        assert ops.live["result"]["trip_count"] == 0
        ops.pause(False)
        assert wait_for(lambda: ops.live["result"]["processed_messages"] > produced)
        ops.pause(True)
        assert wait_for(lambda: reg.operation()["state"] == "paused")
        frozen = reg.operation()["virtual_checkpoint_ms"]
        produced = ops.live["result"]["processed_messages"]
        ops.stop(force=True)
        assert ops.wait(10)
        restored = controller(reg, clock=time.time)
        restored.start(SETTINGS)
        try:
            assert wait_for(lambda: state(reg)[0] is None)
            assert restored.live["virtual_anchor_ms"] == frozen
            assert restored.live["result"]["microtrip_count"] + produced == 6
            assert restored.live["result"]["trip_count"] == 1
        finally:
            if restored.running():
                restored.stop(force=True)
                restored.wait(10)
    finally:
        if ops.running():
            ops.stop(force=True)
            ops.wait(10)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_add_and_remove_while_running_and_duration_cap(tmp_path):
    reg = registry(tmp_path)
    ops = controller(reg, clock=lambda: datetime(2026, 11, 24, 1, 0, tzinfo=KST).timestamp())  # 운행 없는 새벽
    ops.day_seconds = 20  # 기간 상한 1일 = 20초(검사 전용)
    ops.start(OperationSettings(interval_ms=1000, client_count=2, duration_cap_days=1))
    assert wait_for(lambda: reg.summary()["status"].get("driving", {}).get("count") == 1)
    added = reg.register(1, SHORT)
    assert wait_for(lambda: reg.summary()["status"].get("driving", {}).get("count") == 2, 15)
    assert state(reg, added["first_id"]) is not None
    with sqlite3.connect(reg.path) as con:
        start_day = con.execute("SELECT start_day FROM vehicle_state WHERE id=?", (added["first_id"],)).fetchone()[0]
    assert start_day == "2026-11-25"  # 운영 중 등록 → 다음 가상 날짜부터
    reg.request_removal([1])
    assert wait_for(lambda: reg.summary()["status"].get("removed", {}).get("count") == 1, 15)
    assert ops.wait(30)  # 기간 상한 도달 → 자동 정상 중단
    op = reg.operation()
    assert op["last_stop"] == "graceful" and "기간 상한" in op["stop_reason"]
    assert reg.summary()["status"]["ready"]["count"] == 1


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_selected_fleet_and_virtual_window_survive_resume(tmp_path):
    reg = registry(tmp_path, count=3)
    midnight = datetime(2026, 11, 24, tzinfo=KST).timestamp()
    # 선택·기간 보존만 본다. 그날 운행이 없으면 처음 시작 가상시각은 실제 시작 시각이다.
    settings = OperationSettings(vehicle_count=2, duration_cap_days=7, day_off_probability=1)
    ops = controller(reg, clock=lambda: midnight)
    ops.start(settings)
    try:
        assert wait_for(lambda: ops.live.get("vehicles") == 2)
        assert [v["id"] for v in reg.session_vehicles() if v["status"] == "driving"] == [1, 2]
        deadline = reg.operation()["window_end_ms"]
        assert ops.first_departure(settings, int(midnight * 1000)) is None
        assert deadline == int(midnight * 1000) + 7 * 86400000
        ops.stop(force=False)
        assert ops.wait(10)
        ops.start(settings.model_copy(update={"duration_cap_days": 30, "client_count": 2}))
        assert wait_for(lambda: ops.live.get("vehicles") == 2)
        assert reg.operation()["window_end_ms"] == deadline
        assert reg.operation()["settings"]["duration_cap_days"] == 30
        assert reg.operation()["settings"]["client_count"] == 2
        assert [v["id"] for v in reg.session_vehicles() if v["status"] == "driving"] == [1, 2]
    finally:
        if ops.running():
            ops.stop(force=True)
            ops.wait(10)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_window_does_not_start_a_trip_that_cannot_finish(tmp_path):
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    ops = controller(reg, clock=lambda: (row["start_ms"] - 500) / 1000)
    ops.day_seconds = 2
    ops.start(SETTINGS.model_copy(update={"duration_cap_days": 1}))
    assert ops.wait(10)
    assert reg.operation()["last_stop"] == "graceful"
    assert reg.operation()["virtual_checkpoint_ms"] == reg.operation()["window_end_ms"]
    assert ops.live["result"]["processed_messages"] == 0


@pytest.fixture
def fixture_profile(tmp_path, request):
    env = os.environ.copy()
    env.update(GOCACHE=str(ROOT / ".local/go-cache"), GOMODCACHE=str(ROOT / ".local/go-mod"))
    binary = tmp_path / ("fixture.exe" if os.name == "nt" else "fixture")
    subprocess.run(["go", "test", "-c", "-o", str(binary), "."], cwd=ROOT / "services/worker", env=env, check=True, timeout=180)
    profile = tmp_path / "profile.json"
    env.update(DANGUBI_SCHEDULE_PROFILE=str(profile), DANGUBI_SCHEDULE_FAULT=getattr(request, "param", "none"))
    proc = subprocess.Popen([str(binary), "-test.run=^TestScheduleMQTTFixture$"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_for(profile.is_file, 10)
        yield profile
    finally:
        Path(str(profile) + ".done").touch()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
@pytest.mark.parametrize("identity_mode", ["legacy", "raw", "vault"])
def test_mqtt_uses_fixed_operation_topic_client_and_identity(tmp_path, fixture_profile, identity_mode):
    from services.control.traffic_focus import TrafficFocus
    from services.control.test_vault import MockVault
    from services.control.vault_identity import topic_vehicle_id, vehicle_id_value
    reg = registry(tmp_path)
    if identity_mode == "raw":
        reg = Registry(reg.path, reg.provider, synthetic_raw_vin=True)
    elif identity_mode == "vault":
        reg = Registry(reg.path, MockVault(), vault_only=True)
        assert reg.issue_pseudonyms()["issued"] == 1
    info = reg.session_vehicles()[0]
    alias = info["wire_identity"]
    _, row = first_trip(reg)
    settings = OperationSettings(transport="mqtt", interval_ms=1000, client_count=1)
    arm_recovery(reg, row, remaining_ms=4000, settings=settings, alias=alias)
    profile = json.loads(fixture_profile.read_text(encoding="utf-8"))
    profile.update(execution_profile="operations", max_connecting=10, enabled=True, contract_reviewed=True)
    ops = controller(reg, clock=lambda: (row["end_ms"] - 4000) / 1000)
    ops.start(settings, profile)
    if identity_mode == "legacy":
        assert wait_for(lambda: ops.live.get("result", {}).get("confirmed_messages", 0) >= 1)
        assert "samples" not in ops.status()["live"]["result"]
        running_thread = ops.thread
        focus = TrafficFocus(windows=[{"start": "08:00", "end": "08:30", "target_percent": 55, "target_metric": "peak_10m"}])
        assert ops.schedule_focus(focus) == (day_of(row["end_ms"]) + timedelta(days=1)).isoformat()
        assert ops.thread is running_thread and not ops.graceful.is_set()
    assert wait_for(lambda: state(reg)[0] is None)
    ops.stop()
    assert ops.wait(20)
    assert reg.operation()["last_stop"] == "graceful", reg.operation()
    Path(str(fixture_profile) + ".done").touch()
    report_path = Path(str(fixture_profile) + ".report")
    assert wait_for(report_path.is_file, 10)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["received"] == 4  # 남은 Microtrip 3건 + Trip 1건
    assert ops.live["result"]["confirmed_messages"] == 4
    assert ops.live["mqtt"]["reconnect_count"] == 0
    assert [message["ty"] for message in report["messages"]] == [4, 4, 4, 3]
    assert set(report["topics"]) == {f"{profile['topic_prefix']}/ops-main/{topic_vehicle_id(alias)}/obd"}
    assert set(report["client_ids"]) == {"sim-ops-main-c001"}
    assert all(m["vehicleId"] == vehicle_id_value(alias) for m in report["messages"])
    assert all(type(m["published"]) is int and abs(time.time()*1000-m["published"]) < 30000 for m in report["messages"])
    recent = ops.recent_transmissions()["messages"]
    assert [json.loads(sample["message"]) for sample in recent] == report["messages"][::-1]
    assert [sample["topic"] for sample in recent] == report["topics"][::-1]
    with sqlite3.connect(reg.path) as con:
        raw = con.execute("SELECT vin FROM vehicles").fetchone()[0]
    if identity_mode == "raw":
        assert alias == raw and alias != info["pseudonym"]
    else:
        assert raw not in json.dumps(report)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_live_settings_keep_mqtt_socket_and_refresh_prefetched_trip(tmp_path, fixture_profile, monkeypatch):
    from fastapi.testclient import TestClient
    from services.control import operation_plan
    from services.control.test_app import control

    reg = registry(tmp_path, count=2)
    anchor = int(datetime(2026, 11, 24, 12, tzinfo=KST).timestamp() * 1000)
    starts = {vehicle_key(1): anchor, vehicle_key(2): anchor + 5000}
    ends = {vehicle_key(1): anchor + 8000, vehicle_key(2): anchor + 9000}

    def trips(settings, seed, vehicle, fixed, day, planner=None):
        if planner:
            planner.for_day(day)
        return [(starts[vehicle], ends[vehicle], "urban")] if day == DAY else []

    monkeypatch.setattr(operation_plan, "day_trips", trips)
    settings = OperationSettings(transport="mqtt", interval_ms=1000, client_count=1)
    reg.update_operation(last_stop="graceful", virtual_checkpoint_ms=anchor, settings=settings.model_dump())
    profile = json.loads(fixture_profile.read_text(encoding="utf-8"))
    profile.update(execution_profile="operations", max_connecting=10, enabled=True, contract_reviewed=True)
    ops = controller(reg, clock=lambda: anchor / 1000)
    monkeypatch.setattr(control, "_OPERATION", ops)
    ops.start(settings, profile)
    try:
        assert wait_for(lambda: ops.live.get("result", {}).get("confirmed_messages", 0) >= 1 and state(reg, 2)[0], 4)
        assert json.loads(state(reg, 2)[0])["settings"]["interval_ms"] == 1000
        assert ops.live["result"]["confirmed_messages"] < 5
        session = ops.thread, ops.job
        update = settings.model_copy(update={"interval_ms": 2000, "anomaly_events_per_hour": 30, "anomaly_intensity": "high",
                                             "day_off_probability": 0.6})
        api = TestClient(control.app)
        payload = {"settings": update.model_dump()}
        cold = api.post("/api/operations/settings/live", json={"settings": payload["settings"] | {"client_count": 2}})
        assert cold.status_code == 409
        applied = api.post("/api/operations/settings/live", json=payload)
        assert applied.status_code == 202, applied.text
        assert applied.json()["effective_date"] == (DAY + timedelta(days=1)).isoformat()
        assert (ops.thread, ops.job) == session and not ops.graceful.is_set()
        assert wait_for(lambda: ops.live["result"]["confirmed_messages"] == 12, 20), ops.live
        assert (ops.thread, ops.job) == session and ops.live["mqtt"]["reconnect_count"] == 0
    finally:
        ops.stop()
        assert ops.wait(20)
    Path(str(fixture_profile) + ".done").touch()
    report_path = Path(str(fixture_profile) + ".report")
    assert wait_for(report_path.is_file, 10)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["connections"] == report["unique_clients"] == 1
    by_tid = {tid: [msg for msg in report["messages"] if msg["pld"]["tid"] == tid]
              for tid in {msg["pld"]["tid"] for msg in report["messages"]}}
    microtrips = sorted([msg["ts"] for msg in group if msg["ty"] == 4] for group in by_tid.values())
    assert microtrips == [list(range(anchor, anchor + 8000, 1000)), [anchor + 5000, anchor + 7000]]
    assert sum(msg["ty"] == 3 for msg in report["messages"]) == 2
    with reg.connect() as con:
        snapshots = [json.loads(row[0]) for row in con.execute(
            "SELECT s.settings FROM trip_history h JOIN trip_settings s ON h.settings_id=s.id ORDER BY h.vehicle_id")]
    assert [(s["interval_ms"], s["anomaly_events_per_hour"], s["anomaly_intensity"]) for s in snapshots] == [
        (1000, 2, "medium"), (2000, 30, "high")]


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_recovery_uses_each_trip_settings_after_live_changes(tmp_path):
    reg = registry(tmp_path, count=2)
    start = int(datetime(2026, 11, 24, 12, tzinfo=KST).timestamp() * 1000)
    end = start + 5000
    changed = SETTINGS.model_copy(update={"interval_ms": 2000, "anomaly_events_per_hour": 30, "anomaly_intensity": "high"})
    rows = []
    for vehicle, settings in enumerate((SETTINGS, changed), 1):
        row = trip_row(vehicle_key(vehicle), start, end, "urban", settings.interval_ms)
        reg.save_trip_start(vehicle, {"key": row["trip_key"], "a": start, "b": end, "profile": "urban",
                                      "initial": dict(INITIAL_STATE), "settings": settings.model_dump()})
        rows.append(row)
    reg.save_confirmed({1: start, 2: start})
    reg.update_operation(last_stop="abnormal", virtual_checkpoint_ms=end - 2000, settings=changed.model_dump())
    emitted = {row["tid"]: [] for row in rows}

    def capture(message):
        if message["ty"] == 4:
            emitted[message["pld"]["tid"]].append(message["ts"])
        return validate(message)

    ops = OperationController(reg, WORKER, capture, clock=lambda: (end - 2000) / 1000)
    assert ops.recovery()["settings"] == changed.model_dump()
    ops.start(changed)
    try:
        assert wait_for(lambda: ops.live.get("result", {}).get("confirmed_messages") == 8)
        assert emitted[rows[0]["tid"]] == list(range(start + 1000, end, 1000))
        assert emitted[rows[1]["tid"]] == [start + 2000, start + 4000]
    finally:
        ops.stop()
        assert ops.wait(20)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_raw_vin_mode_cannot_resume_trip_with_previous_pseudonym(tmp_path):
    reg = registry(tmp_path)
    info, row = first_trip(reg)
    arm_recovery(reg, row, alias=info["pseudonym"])
    raw_reg = Registry(reg.path, reg.provider, synthetic_raw_vin=True)
    ops = controller(raw_reg, clock=lambda: row["start_ms"] / 1000)
    with pytest.raises(RuntimeError):
        ops.start(SETTINGS)
    assert raw_reg.recovery_trips()[0]["trip"]["alias"] == info["pseudonym"]


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
@pytest.mark.parametrize("fixture_profile", ["delay_ack"], indirect=True)
def test_trip_checkpoint_survives_stop_before_puback(tmp_path, fixture_profile):
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    settings = OperationSettings(transport="mqtt", interval_ms=1000, client_count=1)
    arm_recovery(reg, row, remaining_ms=2000, settings=settings)
    profile = json.loads(fixture_profile.read_text(encoding="utf-8"))
    profile.update(execution_profile="operations", max_connecting=10, enabled=True, contract_reviewed=True)
    ops = controller(reg, clock=time.time)
    ops.start(settings, profile)
    try:
        deadline = time.monotonic() + 10
        while ops.live.get("result", {}).get("trip_count", 0) == 0 and time.monotonic() < deadline:
            time.sleep(.01)
        assert ops.live["result"]["trip_count"] == 1, reg.operation()
        assert state(reg)[0] is not None
        ops.stop()
        assert wait_for(lambda: reg.operation()["state"] == "stopping", timeout=.2)
        assert state(reg)[0] is not None
        ops.stop(force=True)
        assert ops.wait(10)
        assert state(reg)[0] is not None
        assert reg.operation()["last_stop"] == "abnormal"
        assert all(json.loads(sample["message"])["ty"] != 3 for sample in ops.recent_transmissions()["messages"])
    finally:
        if ops.running():
            ops.stop(force=True)
            ops.wait(10)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_operations_api_guards_and_dry_run_cycle(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from services.control.test_app import control
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    # 첫 운행 60초 전부터 시작한다. 처음 시작(첫 출발 시각부터)이면 첫 메시지가 stop보다 먼저 나갈 때
    # 정상 중단이 진행 중 운행(2분)을 끝까지 보내 wait(20)을 넘긴다(기계 부하에 따른 간헐 실패).
    reg.update_operation(last_stop="graceful", virtual_checkpoint_ms=row["start_ms"] - 60000)
    monkeypatch.setattr(control, "DB", tmp_path / "runs.sqlite3")
    monkeypatch.setattr(control, "CHECKPOINTS", control.CheckpointStore(tmp_path / "states.sqlite3"))
    monkeypatch.setattr(control, "WORKER", WORKER)
    monkeypatch.setattr(control, "_REGISTRY", reg)
    monkeypatch.setattr(control, "_OPERATION", OperationController(reg, WORKER, validate))
    profile = tmp_path / "mqtt.json"
    profile.write_text(json.dumps({"enabled": True, "contract_reviewed": True, "execution_profile": "operations",
                                   "broker_url": "ssl://broker.example.com:8883", "ca_file": "a", "cert_file": "b", "key_file": "c",
                                   "max_clients": 500, "max_duration_seconds": 2592600, "max_messages": 1000000}), encoding="utf-8")
    monkeypatch.setattr(control, "MQTT_PROFILE", profile)
    with TestClient(control.app) as c:
        recent = c.get("/api/operations/recent-transmissions")
        assert recent.status_code == 200 and recent.headers["Cache-Control"] == "no-store"
        assert recent.json()["messages"] == [] and recent.json()["fetched_at_ms"] > 0
        assert c.post("/api/operations/start", json={"settings": {"transport": "mqtt"}}).status_code == 409  # 송신 확인 필요
        blocked = c.post("/api/operations/start", json={"settings": {"transport": "mqtt"}, "confirm_mqtt": True})
        assert blocked.status_code == 409 and "Vault" in blocked.json()["detail"]  # 테스트 발급기는 외부 브로커 불가
        assert c.post("/api/operations/start", json={"settings": {"interval_ms": 10}}).status_code == 422
        assert c.post("/api/operations/stop", json={}).status_code == 409
        started = c.post("/api/operations/start", json={"settings": {"client_count": 1}})
        assert started.status_code == 202 and started.json()["running"] is True
        assert c.post("/api/operations/start", json={}).status_code == 409  # 동시에 하나
        plan = c.post("/api/workspace/plans", json={"title": "운영 프로필", "fleet": {"execution_profile": "operations", "fleet_version": "fleet-plan-4", "vehicle_count": 2,
                      "measurement": {"start": "2026-11-24T00:00:00+09:00", "end": "2026-11-24T01:00:00+09:00"}}})
        assert plan.status_code == 201, plan.text
        refused = c.post("/api/workspace/execute", json={"plan_key": plan.json()["key"]})
        assert refused.status_code == 409 and "이전 운영 프로필" in refused.json()["detail"]
        assert c.post("/api/operations/stop", json={}).status_code == 200
        assert control._OPERATION.wait(20)
        status = c.get("/api/operations/status").json()
        assert status["state"] == "stopped" and status["last_stop"] == "graceful"
        assert [e["kind"] for e in c.get("/api/operations/events").json()["events"]][:2] == ["graceful_stop", "stopping"]


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_first_start_begins_at_first_departure_of_start_day(tmp_path):
    """처음 시작은 실제 날짜의 가장 이른 출발 시각부터 가상시각을 시작하고, 편입 차량은 당일부터 운행한다."""
    reg = Registry(tmp_path / "registry.sqlite3", DevelopmentPseudonyms(b"k" * 32), seed=7)
    reg.register(5, {**SHORT, "trip_min_minutes": 3, "trip_max_minutes": 30})
    noon = datetime(2026, 11, 24, 15, 0, tzinfo=KST).timestamp()  # 오후에 시작해도 그날 새벽 첫 출발부터
    settings = OperationSettings(interval_ms=1000, client_count=1, day_off_probability=0)
    first = OperationController(reg, WORKER, validate, clock=lambda: noon).first_departure(settings, int(noon * 1000))
    expected = min(a for v in reg.session_vehicles() for a, _, _ in day_trips(settings, reg.seed(), vehicle_key(v["id"]), v["fixed"], DAY))
    assert first == expected and day_of(first) == DAY and first < noon * 1000
    ops = OperationController(reg, WORKER, validate, clock=lambda: noon)
    ops.start(settings)
    try:
        assert wait_for(lambda: ops.live.get("vehicles") == 5)
        assert ops.live["virtual_anchor_ms"] == first
        assert {v["start_day"] for v in reg.session_vehicles()} == {DAY.isoformat()}  # 당일부터
        assert wait_for(lambda: reg.history(1, first - 1, first + 86400000)["total_trips"] + sum(
            reg.history(v, 0, first + 86400000)["total_trips"] for v in range(2, 6)) > 0, timeout=20)  # 바로 운행 시작
    finally:
        ops.stop(force=True)
        ops.wait(20)
    # 다시 시작하면 저장된 가상 위치에서 이어간다(첫 출발로 되돌아가지 않음).
    resumed = OperationController(reg, WORKER, validate, clock=lambda: noon + 86400 * 3)
    resumed.start(settings)
    try:
        assert wait_for(lambda: resumed.live.get("vehicles") == 5)
        assert resumed.live["virtual_anchor_ms"] == reg.operation()["virtual_checkpoint_ms"] or resumed.live["virtual_anchor_ms"] >= first
        assert resumed.live["virtual_anchor_ms"] < noon * 1000
    finally:
        resumed.stop(force=True)
        resumed.wait(20)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_reset_restarts_from_selected_kst_date(tmp_path):
    reg = registry(tmp_path, count=2)
    selected = datetime(2026, 11, 24, tzinfo=KST).timestamp()
    wall = datetime(2026, 12, 2, 12, tzinfo=KST).timestamp()
    settings = OperationSettings(client_count=1, interval_ms=1000, day_off_probability=0)
    ops = controller(reg, clock=lambda: wall)
    reg.update_operation(virtual_checkpoint_ms=int(wall * 1000), window_end_ms=int(wall * 1000) + 86400000)
    ops.reset(int(selected * 1000))
    expected = ops.first_departure(settings, int(selected * 1000))
    assert expected is not None and day_of(expected) == DAY
    ops.start(settings)
    try:
        assert wait_for(lambda: ops.live.get("vehicles") == 2)
        assert ops.live["virtual_anchor_ms"] == expected
        assert reg.operation()["reset_start_ms"] is None
        assert reg.operation()["window_end_ms"] == expected + 7 * 86400000
        with pytest.raises(RuntimeError, match="중지"):
            ops.reset(int(selected * 1000))
    finally:
        if ops.running():
            ops.stop(force=True)
            assert ops.wait(20)


def _history(reg):
    with sqlite3.connect(reg.path) as con:
        return con.execute("SELECT vehicle_id, trip_key, status, recoveries, resume_after_ms FROM trip_history ORDER BY vehicle_id").fetchall()


def test_batched_start_writes_match_one_by_one(tmp_path):
    """시작 단계 묶음 저장: 덩어리로 나눠 확정해도 한 건씩 저장한 것과 남는 기록이 같다."""
    regs = []
    for name in ("one", "batch"):
        (tmp_path / name).mkdir()
        reg = registry(tmp_path / name, count=23)
        reg.update_operation(settings=SETTINGS.model_dump())
        items = []
        for info in reg.session_vehicles():
            row = next(upcoming(SETTINGS, reg.seed(), info["id"], info["fixed"], DAY, 0, None))
            reg.save_trip_start(info["id"], {"key": row["trip_key"], "a": row["start_ms"], "b": row["end_ms"],
                                             "profile": row["road_profile"], "initial": dict(INITIAL_STATE)})
            items.append((info["id"], row["trip_key"], row["start_ms"] + 3000))
        reg.mark_history_interrupted()
        if name == "one":
            for vehicle, key, ts in items:
                reg.add_event("recover_trip", {"vehicle_id": vehicle, "trip_key": key, "confirmed_ts": ts})
                reg.recover_history(vehicle, key, ts)
        else:
            reg.recover_trips(items, chunk=7)  # 7·7·7·2 덩어리
        regs.append(reg)
    one, batch = regs
    assert _history(one) == _history(batch) and all(r[2] == "sending" and r[3] == 1 for r in _history(batch))
    pick = lambda reg: [(e["kind"], e["detail"]) for e in reg.events(100) if e["kind"] == "recover_trip"]
    assert pick(one) == pick(batch) and len(pick(batch)) == 23
    # 첫 운행 날짜: 이미 정해진 차량은 유지하고 새 차량만 정한다(한 대씩과 같은 결과).
    batch.register(5, SHORT)
    ids = [v["id"] for v in batch.session_vehicles()]
    days = batch.ensure_start_days([(i, "2026-12-01") for i in ids], chunk=4)
    assert days == {i: (DAY.isoformat() if i <= 23 else "2026-12-01") for i in ids}
    assert days == {i: batch.ensure_start_day(i, "2027-01-01") for i in ids}


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_start_commits_recovery_records_once_before_first_message(tmp_path):
    reg = registry(tmp_path, count=3)
    rows = []
    for vehicle in (1, 2, 3):
        _, row = first_trip(reg, vehicle)
        rows.append(row)
    end = min(r["end_ms"] for r in rows)
    reg.update_operation(settings=SETTINGS.model_dump())
    for row in rows:
        reg.save_trip_start(row_id(row), {"key": row["trip_key"], "a": row["start_ms"], "b": row["end_ms"],
                                          "profile": row["road_profile"], "initial": dict(INITIAL_STATE), "settings": SETTINGS.model_dump()})
        reg.save_confirmed({row_id(row): max(row["start_ms"], end - 5000)})
    reg.update_operation(last_stop="abnormal", virtual_checkpoint_ms=end - 5000)
    reg.mark_history_interrupted()
    sent, calls = [], []
    original = reg.recover_trips

    def recorded(items, *a, **k):
        calls.append((len(items), len(sent)))
        return original(items, *a, **k)

    reg.recover_trips = recorded
    ops = OperationController(reg, WORKER, lambda m: sent.append(m) or validate(m), clock=lambda: (end - 5000) / 1000)
    ops.start(SETTINGS)
    assert wait_for(lambda: len(sent) >= 3)
    ops.stop(force=True)
    assert ops.wait(20)
    assert calls[0] == (3, 0)  # 3건을 한 번에, 첫 메시지 전에 확정
    assert sum(1 for e in reg.events(100) if e["kind"] == "recover_trip") == 3
    assert ops.live["result"]["recovered_trips"] == 3


def test_client_load_matches_linear_choice():
    """Client 배정: 힙으로 골라도 min(clients, key=(차량 수, ID))와 순서·결과가 같다(추가·해제 섞어서)."""
    import random
    from services.control.operation_runtime import ClientLoad, client_id
    for count in (1, 3, 500):
        clients = [client_id(i) for i in range(count)]
        fast, load, owned = ClientLoad(clients), {c: 0 for c in clients}, []
        rng = random.Random(count)
        for step in range(5000):
            if owned and rng.random() < .3:
                client = owned.pop(rng.randrange(len(owned)))
                fast.release(client)
                load[client] -= 1
                continue
            expected = min(clients, key=lambda c: (load[c], c))
            load[expected] += 1
            assert fast.pick() == expected, (count, step)
            owned.append(expected)
        assert fast.load == load


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_raw_vin_mqtt_pause_resume_end_trip_and_history_identity(tmp_path, fixture_profile):
    """Vault 도입 전 임시 모드: 새 운행을 일반 MQTT로 보내며 일시중지·재개 후 종료 Trip까지 PUBACK을 받는다.
    토픽·본문 vehicleId·운행 이력·조회 재생성 JSON이 모두 같은 합성 VIN이다."""
    from services.control.operation_query import generate as regenerate
    base = Registry(tmp_path / "registry.sqlite3", DevelopmentPseudonyms(b"k" * 32), seed=7)
    base.register(1, {**SHORT, "trip_min_minutes": 1, "trip_max_minutes": 1})
    base.ensure_start_day(1, DAY.isoformat())
    reg = Registry(base.path, base.provider, synthetic_raw_vin=True)
    settings = OperationSettings(transport="mqtt", interval_ms=2000, client_count=1, day_off_probability=0)
    info = reg.session_vehicles()[0]
    row = next(upcoming(settings, reg.seed(), 1, info["fixed"], DAY, 0, None))
    with sqlite3.connect(reg.path) as con:
        raw = con.execute("SELECT vin FROM vehicles WHERE id=1").fetchone()[0]
    assert info["wire_identity"] == raw != info["pseudonym"]
    profile = json.loads(fixture_profile.read_text(encoding="utf-8"))
    # 브로커 fixture 기본 실행 한도(30초)로는 1분 운행과 일시중지를 다 볼 수 없어 이 시험에서만 늘린다.
    profile.update(execution_profile="operations", max_connecting=10, enabled=True, contract_reviewed=True, max_duration_seconds=110)
    ops = controller(reg, clock=lambda: row["start_ms"] / 1000)
    ops.start(settings, profile)
    try:
        assert wait_for(lambda: ops.live.get("result", {}).get("confirmed_messages", 0) >= 3, timeout=30)
        ops.pause(True)
        assert wait_for(lambda: reg.operation()["state"] == "paused")
        frozen = reg.operation()["virtual_checkpoint_ms"]
        sent = ops.live["result"]["processed_messages"]
        time.sleep(2.5)
        assert reg.operation()["virtual_checkpoint_ms"] == frozen and ops.live["result"]["processed_messages"] == sent
        ops.pause(False)
        assert wait_for(lambda: reg.history(1, 0, row["end_ms"] + 1)["trips"][0]["status"] == "completed", timeout=100), reg.operation()
        ops.stop()
        assert ops.wait(30)
    finally:
        if ops.running():
            ops.stop(force=True)
            ops.wait(10)
    assert reg.operation()["last_stop"] == "graceful", reg.operation()
    Path(str(fixture_profile) + ".done").touch()
    report_path = Path(str(fixture_profile) + ".report")
    assert wait_for(report_path.is_file, 10)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    mine = [m for m in report["messages"] if m["pld"]["tid"] == row["tid"]]
    expected = list(range(row["start_ms"], row["end_ms"], 2000))
    assert [m["ty"] for m in mine] == [4] * len(expected) + [3]  # 2초 주기 Microtrip 전체 + 종료 Trip
    assert [m["ts"] for m in mine[:-1]] == expected  # 일시중지 전후 누락·중복 없음
    assert report["received"] == ops.live["result"]["confirmed_messages"]  # 발행 = PUBACK 확인
    assert set(report["topics"]) == {f"{profile['topic_prefix']}/ops-main/{raw}/obd"}
    assert all(m["vehicleId"] == raw for m in report["messages"])  # 보고서는 Go map이라 키가 정렬되어 순서는 아래 실제 본문으로 확인
    recent = ops.recent_transmissions()["messages"]
    assert len(recent) == 10
    assert [json.loads(sample["message"]) for sample in recent] == report["messages"][-10:][::-1]
    assert all(list(json.loads(sample["message"])) == ["vehicleId", "ty", "published", "ts", "pld"] for sample in recent)
    trip = reg.history_trip(1, row["trip_key"])
    assert trip["vehicleId"] == raw and trip["identity_recorded"]
    page = regenerate(trip, WORKER, None, None, 0, 100)
    assert page["vehicleId"] == raw and not any("송신 식별자 기록이 없어" in w for w in page["warnings"])
    assert [m["ts"] for m in page["messages"]] == [m["ts"] for m in mine[:-1]]
    assert page["trip"]["pld"] == mine[-1]["pld"]  # 조회 재생성 = 실제 전송
    ops.reset(row["start_ms"])
    assert ops.recent_transmissions()["messages"] == []


def test_operation_client_group_separates_servers(monkeypatch):
    """같은 AWS 계정의 두 서버가 상시 운영을 동시에 돌릴 때 Client ID가 겹치지 않게 서버 구분을 넣는다."""
    from services.control.operation_runtime import client_id
    monkeypatch.delenv("DANGUBI_OPERATION_CLIENT_GROUP", raising=False)
    assert client_id(0) == "sim-ops-main-c001"
    monkeypatch.setenv("DANGUBI_OPERATION_CLIENT_GROUP", "ops-oci")
    assert client_id(499) == "sim-ops-oci-c500"  # AWS 정책 sim-*-c??? 안
    for bad in ("OPS", "ops_oci", "-ops", "a" * 41):
        monkeypatch.setenv("DANGUBI_OPERATION_CLIENT_GROUP", bad)
        with pytest.raises(RuntimeError):
            client_id(0)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_trip_start_is_recorded_with_first_page_and_discarded_if_never_sent(tmp_path):
    """A+C: 출발 10초 전 첫 페이지를 받을 때 운행 시작을 묶어 기록하고(첫 메시지 때 한 건씩 기록하지 않음),
    메시지를 보내기 전에 정상 중단하면 그 기록과 이력을 지운다."""
    reg = registry(tmp_path)
    _, row = first_trip(reg)
    singles = []
    original = reg.save_trip_start
    reg.save_trip_start = lambda *a, **k: (singles.append(a), original(*a, **k))[1]

    def history():
        with sqlite3.connect(reg.path) as con:
            return con.execute("SELECT trip_key, status FROM trip_history").fetchall()
    reg.update_operation(last_stop="graceful", virtual_checkpoint_ms=row["start_ms"] - 8000, settings=SETTINGS.model_dump())
    ops = controller(reg, clock=time.time)
    ops.start(SETTINGS)
    assert wait_for(lambda: state(reg)[0] is not None, 6)      # 출발 전: 첫 페이지와 함께 기록
    assert json.loads(state(reg)[0])["key"] == row["trip_key"] and history() == [(row["trip_key"], "sending")]
    assert ops.live["result"]["processed_messages"] == 0
    ops.stop()
    assert ops.wait(20)
    assert ops.live["result"]["processed_messages"] == 0
    assert state(reg)[0] is None and history() == []            # 보내지 않은 운행은 기록·이력에서 제외
    ops.start(SETTINGS)                                         # 출발 전 지점에서 다시 시작해 실제로 보낸다
    try:
        assert wait_for(lambda: ops.live.get("result", {}).get("processed_messages", 0) >= 1, 15)
        assert history() == [(row["trip_key"], "sending")] and singles == []
    finally:
        ops.stop(force=True)
        ops.wait(20)


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_trip_ends_at_same_time_are_recorded_in_one_batch(tmp_path):
    """같은 시각에 끝나는 운행들의 종료 기록은 확인될 때마다 한 건씩이 아니라 모아서 커밋 1번으로 남긴다."""
    reg = registry(tmp_path, count=3)
    _, row = first_trip(reg)
    for v in (1, 2, 3):  # 세 차량 모두 같은 시각에 끝나는 운행을 진행 중이던 상태
        arm_recovery(reg, {**row, **trip_row(vehicle_key(v), row["start_ms"], row["end_ms"], row["road_profile"], 1000)},
                     remaining_ms=8000)  # 종료가 첫 진행 위치 저장(5초)과 겹치지 않게 8초 뒤
    singles, batches = [], []
    original = reg.save_trip_ends
    reg.save_trip_end = lambda *a, **k: singles.append(a)
    reg.save_trip_ends = lambda items: (batches.append(len(items)), original(items))[1]
    ops = controller(reg, clock=lambda: (row["end_ms"] - 8000) / 1000)
    ops.start(SETTINGS)
    assert wait_for(lambda: all(state(reg, v)[0] is None for v in (1, 2, 3)))
    ops.stop()
    assert ops.wait(20)
    assert singles == [] and batches == [3]
    assert all(state(reg, v)[1:] == (None, row["end_ms"]) for v in (1, 2, 3))
    assert ops.live["result"]["trip_count"] == 3 and reg.operation()["last_stop"] == "graceful"
