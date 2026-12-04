import json
import random
import sqlite3

import pytest
from fastapi.testclient import TestClient

from services.control import vin
from services.control.registry import Registry, RegistryError, DevelopmentPseudonyms, deficit_order

SETTINGS = {"pattern_mix": {"commute": 60, "daytime": 20, "flexible": 20},
            "road_mix": {"urban": 50, "highway": 20, "congested": 10, "mixed": 20},
            "anomaly_vehicle_percent": 5, "trip_min_minutes": 3, "trip_max_minutes": 120}


def test_check_digit_matches_public_example():
    # NHTSA vPIC가 "Check Digit (9th position) is correct"로 판정한 공개 예시.
    assert vin.check_digit("1M8GDM9AXKP042788") == "X"
    assert vin.is_valid("1M8GDM9AXKP042788")
    assert not vin.is_valid("1M8GDM9A1KP042788")
    assert not vin.is_valid("1M8GDM9AXKP04278O")


def test_built_vin_follows_format_and_serial_uniqueness():
    seen = set()
    for serial in (1, 2, 999_999):
        value = vin.build(serial, 2026, random.Random(serial))
        assert len(value) == 17 and vin.is_valid(value)
        assert value.startswith(vin.VIRTUAL_WMI) and value[6] in vin.LETTERS
        assert value[9] == "T" and value[11:] == f"{serial:06d}"
        assert not set("IOQ") & set(value)
        seen.add(value)
    assert len(seen) == 3
    with pytest.raises(ValueError):
        vin.build(1_000_000, 2026, random.Random(1))
    assert vin.mask("0DSABCDEXTS000123") == "*************0123"


def test_deficit_order_restores_target_without_touching_existing():
    weights = {"commute": 60, "daytime": 20, "flexible": 20}
    fresh = deficit_order({}, weights, 1000)
    assert {k: fresh.count(k) for k in weights} == {"commute": 600, "daytime": 200, "flexible": 200}
    assert set(deficit_order({"commute": 300, "daytime": 200, "flexible": 200}, weights, 300)) == {"commute"}
    assert set(deficit_order({"commute": 300, "daytime": 200, "flexible": 200}, weights, 100)) == {"commute"}
    odd = deficit_order({}, weights, 7)
    assert {k: odd.count(k) for k in weights} == {"commute": 4, "daytime": 2, "flexible": 1}


def make(tmp_path, provider=None, **kw):
    return Registry(tmp_path / "registry.sqlite3", provider or DevelopmentPseudonyms(b"k" * 32), seed=7, **kw)


def test_register_fixes_traits_and_rebalances_only_new_vehicles(tmp_path):
    reg = make(tmp_path)
    first = reg.register(1000, SETTINGS)
    assert first["patterns"] == {"commute": 600, "daytime": 200, "flexible": 200}
    assert first["anomaly_eligible"] == 50 and first["pseudonyms"]["issued"] == 1000
    before = {v["id"]: v for v in reg.vehicles(limit=100)["vehicles"]}
    commute = [v["id"] for v in all_vehicles(reg) if v["pattern"] == "commute"][:300]
    assert reg.request_removal(commute) == {"removed": 300, "removing": 0, "unchanged": 0}
    assert reg.summary()["patterns"]["commute"]["count"] == 300
    added = reg.register(100, SETTINGS)
    assert added["patterns"] == {"commute": 100, "daytime": 0, "flexible": 0}
    assert added["first_id"] == 1001  # 제외된 일련번호는 재사용하지 않는다.
    after = {v["id"]: v for v in reg.vehicles(limit=100)["vehicles"]}
    for key in before:
        assert after[key]["traits"] == before[key]["traits"] and after[key]["pattern"] == before[key]["pattern"]


def all_vehicles(reg):
    out, offset = [], 0
    while True:
        page = reg.vehicles(offset=offset, limit=100)
        out += page["vehicles"]
        offset += 100
        if offset >= page["total"]:
            return out


def test_synthetic_vin_is_shown_only_in_vin_field(tmp_path):
    """합성 VIN 전체 표시: 차량 목록의 vin 필드에만 17자리를 넣고, 가린 값·요약에는 넣지 않는다."""
    reg = make(tmp_path)
    reg.register(5, SETTINGS)
    with sqlite3.connect(tmp_path / "registry.sqlite3") as con:
        raws = [r[0] for r in con.execute("SELECT vin FROM vehicles ORDER BY id")]
    assert all(vin.is_valid(r) for r in raws)
    listed = reg.vehicles()["vehicles"]
    assert [v["vin"] for v in listed] == raws
    hidden = [{k: x for k, x in v.items() if k != "vin"} for v in listed]
    assert not any(r in repr(hidden) + repr(reg.summary()) for r in raws)
    pseudonyms = [v["pseudonym"] for v in reg.vehicles()["vehicles"]]
    assert all(p.startswith("PS") and len(p) == 17 for p in pseudonyms) and len(set(pseudonyms)) == 5


class Failing:
    name = "failing"
    allows_real_transport = True

    def issue(self, vins):
        raise RuntimeError("vault down for " + vins[0])


class Echo:
    name = "echo"
    allows_real_transport = True

    def issue(self, vins):
        return {v: v for v in vins}


@pytest.mark.parametrize("provider", [Failing(), Echo()])
def test_failed_or_unsafe_pseudonyms_keep_vehicles_waiting(tmp_path, provider):
    reg = make(tmp_path, provider)
    result = reg.register(3, SETTINGS)["pseudonyms"]
    assert result["issued"] == 0 and "error" in result
    assert "0DS" not in result["error"]  # 발급기 오류 문구의 VIN을 전달하지 않는다.
    assert reg.summary()["status"] == {"pending_pseudonym": {"label": "가명 대기", "count": 3}}
    reg.provider = DevelopmentPseudonyms(b"k" * 32)
    assert reg.issue_pseudonyms()["issued"] == 3
    assert reg.summary()["status"]["ready"]["count"] == 3


def test_capacity_and_reopen_keep_counter(tmp_path):
    reg = make(tmp_path, max_active=10)
    reg.register(10, SETTINGS)
    with pytest.raises(RegistryError, match="최대 10대"):
        reg.register(1, SETTINGS)
    reg.request_removal([1, 2])
    reopened = make(tmp_path, max_active=10)
    assert reopened.register(2, SETTINGS)["first_id"] == 11


def test_general_removal_cannot_bypass_cleanup_hold(tmp_path):
    reg = make(tmp_path)
    reg.register(1, SETTINGS)
    reg.ensure_start_day(1, "2026-11-25")
    reg.save_trip_start(1, {"key": "held-trip"})
    reg.set_status([1], "cleanup_hold")
    assert reg.request_removal([1]) == {"removed": 0, "removing": 0, "unchanged": 1}
    assert reg.vehicles()["vehicles"][0]["status"] == "cleanup_hold"
    assert reg.recovery_trips()[0]["trip"]["key"] == "held-trip"
    assert reg.resolve_hold([1], "drop") == {"changed": 1, "action": "drop"}
    assert reg.events()[0]["kind"] == "cleanup_loss"


def test_operations_registry_api(tmp_path, monkeypatch):
    from services.control.test_app import control
    monkeypatch.setattr(control, "DB", tmp_path / "runs.sqlite3")
    monkeypatch.setattr(control, "CHECKPOINTS", control.CheckpointStore(tmp_path / "states.sqlite3"))
    monkeypatch.setattr(control, "_REGISTRY", make(tmp_path))
    with TestClient(control.app) as c:
        created = c.post("/api/operations/vehicles", json={"count": 10}).json()
        assert created["registered"] == 10 and created["pseudonyms"]["issued"] == 10
        listed = c.get("/api/operations/vehicles", params={"status": "ready"}).json()
        assert listed["total"] == 10 and listed["vehicles"][0]["vin_masked"].startswith("*")
        assert c.post("/api/operations/vehicles/remove", json={"ids": [1]}).status_code == 409
        assert c.post("/api/operations/vehicles/remove", json={"ids": [1], "confirm": True}).json()["removed"] == 1
        summary = c.get("/api/operations/registry").json()
        assert summary["active"] == 9 and summary["provider_allows_real_transport"] is False
        assert c.post("/api/operations/vehicles", json={"count": 1, "trip_min_minutes": 50, "trip_max_minutes": 10}).status_code == 422
        assert c.get("/api/operations/vehicles", params={"status": "bogus"}).status_code == 422


def test_summary_reports_send_identity_mode(tmp_path):
    reg = make(tmp_path)
    assert reg.summary()["send_identity"] == "pseudonym"
    assert Registry(reg.path, reg.provider, synthetic_raw_vin=True).summary()["send_identity"] == "synthetic_raw"


def test_operation_vin_mode_defaults_to_vin(monkeypatch):
    """가명 VIN 생성 기능 연결 전까지 서버 기본 송신 식별자는 VIN이다."""
    from services.control.app import operation_vin_mode
    monkeypatch.delenv("DANGUBI_OPERATION_VIN_MODE", raising=False)
    assert operation_vin_mode() == "synthetic_raw"
    monkeypatch.setenv("DANGUBI_OPERATION_VIN_MODE", "pseudonym")
    assert operation_vin_mode() == "pseudonym"
    monkeypatch.setenv("DANGUBI_OPERATION_VIN_MODE", "raw")
    with pytest.raises(RuntimeError):
        operation_vin_mode()


def test_checkpoint_progress_uses_narrow_table_and_status_filter(tmp_path):
    """확인 시각은 좁은 표에 운행 중일 때만 쓰고, 운행 시작·종료 때 지운다. 이전 칸 값은 대체로 읽는다."""
    reg = make(tmp_path)
    reg.register(3, SETTINGS)
    for v in reg.session_vehicles():
        reg.ensure_start_day(v["id"], "2026-12-01")
    trip = {"key": "k1", "a": 1000, "b": 9000, "profile": "urban", "initial": {}}
    reg.save_trip_start(1, trip)
    reg.save_checkpoint(5000, {1: 3000, 2: 4000})  # 2번은 운행 중이 아니라 기록하지 않는다
    with sqlite3.connect(reg.path) as con:
        assert con.execute("SELECT id, confirmed_ts FROM vehicle_progress").fetchall() == [(1, 3000)]
        assert con.execute("SELECT confirmed_ts FROM vehicle_state WHERE id=1").fetchone()[0] is None  # 운행 JSON 행은 다시 쓰지 않는다
    by_id = {v["id"]: v for v in reg.session_vehicles()}
    assert by_id[1]["confirmed_ts"] == 3000 and by_id[2]["confirmed_ts"] is None
    reg.save_confirmed({1: 3500})
    assert {v["id"]: v for v in reg.session_vehicles()}[1]["confirmed_ts"] == 3500
    reg.save_trip_end(1, 9000, {"lat": 1})
    with sqlite3.connect(reg.path) as con:
        assert con.execute("SELECT COUNT(*) FROM vehicle_progress").fetchone()[0] == 0
    # 이전 버전 기록(vehicle_state.confirmed_ts만 있음)은 그대로 읽는다.
    reg.save_trip_start(2, {**trip, "key": "k2"})
    with sqlite3.connect(reg.path) as con:
        con.execute("UPDATE vehicle_state SET confirmed_ts=7000 WHERE id=2")
    assert {v["id"]: v for v in reg.session_vehicles()}[2]["confirmed_ts"] == 7000
    # 상태 필터: 운영 중 변경 확인은 필요한 상태만 읽는다.
    reg.set_status([1, 2], "driving")
    assert [v["id"] for v in reg.session_vehicles(("ready", "removing"))] == [3]  # 3번만 대기
    assert [v["id"] for v in reg.session_vehicles(("driving",))] == [1, 2] and reg.session_vehicles(()) == []
    reg.request_removal([2])  # 운행 중(trip 있음)이면 정리 중으로 남는다
    assert [(v["id"], v["status"]) for v in reg.session_vehicles(("removing",))] == [(2, "removing")]


def test_batched_trip_starts_match_single_and_discard_only_unsent(tmp_path):
    """운행 시작 기록을 묶어 남겨도 한 건씩 남긴 것과 같고, 보내지 않고 버린 운행만 기록에서 지운다."""
    def trip(key):
        return {"key": key, "a": 1000, "b": 9000, "profile": "urban", "initial": {"lat": 1}, "settings": {"transport": "dry_run"}}

    def dump(reg):
        with sqlite3.connect(reg.path) as con:
            return (con.execute("SELECT id, trip, confirmed_ts FROM vehicle_state ORDER BY id").fetchall(),
                    con.execute("SELECT vehicle_id, trip_key, status, session FROM trip_history ORDER BY vehicle_id").fetchall())
    one, many = make(tmp_path / "one"), make(tmp_path / "many")
    for reg in (one, many):
        reg.register(3, SETTINGS)
        for v in reg.session_vehicles():
            reg.ensure_start_day(v["id"], "2026-12-01")
    for v in (1, 2, 3):
        one.save_trip_start(v, trip(f"k{v}"), session="s")
    many.save_trip_starts([(v, trip(f"k{v}")) for v in (1, 2, 3)], session="s")
    rows_one, hist_one = dump(one)
    rows_many, hist_many = dump(many)
    assert [r[1:] for r in rows_one] == [r[1:] for r in rows_many] and hist_one == hist_many and len(hist_many) == 3
    many.save_confirmed({3: 2000})                       # 3번은 메시지가 확인됐다(보낸 운행)
    many.discard_trip_starts([(1, "k1"), (2, "other"), (3, "k3")])
    rows, hist = dump(many)
    assert rows[0][1] is None                            # 1번: 보내지 않은 운행 기록 삭제
    assert json.loads(rows[1][1])["key"] == "k2"         # 2번: 다른 운행 키는 건드리지 않음
    assert [h[1] for h in hist] == ["k2", "k3"]          # 이력: 1번만 삭제
    assert json.loads(rows[2][1])["key"] == "k3"         # 3번: 확인된 메시지가 있으면 지우지 않음(안전장치)
    assert {v["id"]: v["confirmed_ts"] for v in many.session_vehicles()}[3] == 2000


def test_reset_operation_clears_progress_and_preserves_roster(tmp_path):
    reg = make(tmp_path)
    reg.register(4, SETTINGS)
    identities = [(v["id"], v["vin"], v["pseudonym"]) for v in reg.vehicles()["vehicles"]]
    for vehicle in (1, 2, 3):
        reg.ensure_start_day(vehicle, "2026-12-01")
    settings = {"transport": "mqtt"}
    reg.update_operation(state="paused", settings=settings, window_end_ms=90000)
    trip = {"key": "k1", "a": 1000, "b": 9000, "profile": "urban", "initial": {}, "settings": settings}
    reg.save_trip_start(1, trip)
    reg.save_checkpoint(5000, {1: 3000})
    reg.set_status([1], "driving")
    reg.set_status([2], "cleanup_hold")
    reg.set_status([3], "removed")
    reg.save_focus_day("2026-12-01", "before-reset", {"old": True})
    with pytest.raises(RegistryError, match="중지"):
        reg.reset_operation(100000)
    assert reg.recovery_trips() and reg.operation()["virtual_checkpoint_ms"] == 5000

    reg.update_operation(state="stopped", last_stop="abnormal")
    legacy = tmp_path / "legacy.sqlite3"
    with reg.connect() as source, sqlite3.connect(legacy) as target:
        source.backup(target)
        target.execute("ALTER TABLE operation DROP COLUMN reset_start_ms")
    reg = Registry(legacy, reg.provider)
    assert reg.operation()["reset_start_ms"] is None
    assert reg.operation()["virtual_checkpoint_ms"] == 5000
    assert reg.history(1, 0, 10000)["total_trips"] == 1
    assert [(v["id"], v["vin"], v["pseudonym"]) for v in reg.vehicles()["vehicles"]] == identities

    reg.reset_operation(100000)
    op = reg.operation()
    assert op["reset_start_ms"] == 100000 and op["settings"] == settings
    assert all(op[key] is None for key in ("virtual_checkpoint_ms", "window_end_ms", "last_stop"))
    assert not reg.recovery_trips()
    assert reg.history(1, 0, 10000)["total_trips"] == 0
    assert reg.focus_day("2026-12-01", "before-reset") is None
    assert [event["kind"] for event in reg.events()] == ["operation_reset"]
    vehicles = reg.vehicles()["vehicles"]
    assert [(v["id"], v["vin"], v["pseudonym"]) for v in vehicles] == identities
    assert {v["id"]: v["status"] for v in vehicles} == {1: "ready", 2: "removed", 3: "removed", 4: "ready"}
    assert reg.register(1, SETTINGS)["first_id"] == 5
