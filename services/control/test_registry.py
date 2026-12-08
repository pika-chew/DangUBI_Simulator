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


def test_vault_only_migrates_legacy_vehicles_and_reuses_vault_identity(tmp_path):
    from services.control.test_vault import MockVault, mock_identity
    from services.control.vault import UnconfiguredVault

    old = make(tmp_path)
    old.register(1, SETTINGS)
    migrated = Registry(old.path, UnconfiguredVault(), vault_only=True)
    assert migrated.session_vehicles() == []
    assert migrated.summary()["status"]["pending_pseudonym"]["count"] == 1
    assert migrated.issue_pseudonyms()["issued"] == 0
    reg = Registry(old.path, MockVault(), vault_only=True)
    assert reg.issue_pseudonyms()["issued"] == 1
    vehicle = reg.session_vehicles()[0]
    with reg.connect() as con:
        vin = con.execute("SELECT vin FROM vehicles").fetchone()[0]
    assert vehicle["wire_identity"] == mock_identity(vin)
    vehicle_id = mock_identity(vin).removeprefix("vault:v1:")
    assert reg.find_vehicle(vehicle_id)["pseudonym"] == vehicle_id
    assert Registry(old.path, UnconfiguredVault(), vault_only=True).session_vehicles()[0] == vehicle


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


def test_checkpoint_single_statement_matches_row_by_row_upsert(tmp_path):
    """진행 위치를 한 문장(json_each)으로 써도 이전의 행별 실행과 남는 기록이 같다."""
    reg = make(tmp_path)
    reg.register(40, SETTINGS)
    for v in reg.session_vehicles():
        reg.ensure_start_day(v["id"], "2026-12-01")
    base = 1_796_000_000_000  # 실제 가상 시각 크기(ms)
    for vehicle in range(1, 41, 2):  # 홀수 차량만 운행 중
        reg.save_trip_start(vehicle, {"key": f"k{vehicle}", "a": base, "b": base + 60000, "profile": "urban", "initial": {}})
    reg.save_checkpoint(base, {v: base + v for v in range(1, 21)})  # 기존 행을 만든다(1~19 홀수)
    progress = {v: base + 1000 + v for v in range(10, 41)}  # 기존 행 갱신·새 행·운행 아닌 차량 섞임
    reference = tmp_path / "reference.db"
    with sqlite3.connect(reg.path) as con, sqlite3.connect(reference) as ref:
        con.backup(ref)
        ref.executemany("INSERT INTO vehicle_progress(id, confirmed_ts) SELECT ?, ? WHERE EXISTS (SELECT 1 FROM vehicle_state WHERE id=? AND trip IS NOT NULL) ON CONFLICT(id) DO UPDATE SET confirmed_ts=excluded.confirmed_ts",
                        [(v, ts, v) for v, ts in progress.items()])
        expected = ref.execute("SELECT id, confirmed_ts, typeof(confirmed_ts) FROM vehicle_progress ORDER BY id").fetchall()
    reg.save_checkpoint(base + 5000, progress)
    with sqlite3.connect(reg.path) as con:
        actual = con.execute("SELECT id, confirmed_ts, typeof(confirmed_ts) FROM vehicle_progress ORDER BY id").fetchall()
        assert con.execute("SELECT virtual_checkpoint_ms FROM operation").fetchone()[0] == base + 5000
    assert actual == expected
    assert [row[0] for row in actual] == list(range(1, 41, 2))
    assert {row[2] for row in actual} == {"integer"}
    reg.save_checkpoint(base + 6000, {})  # 확인 메시지가 없던 구간도 가상 시각은 남긴다
    with sqlite3.connect(reg.path) as con:
        assert con.execute("SELECT virtual_checkpoint_ms FROM operation").fetchone()[0] == base + 6000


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
    # 종료 기록도 묶어 남긴 결과가 한 건씩 남긴 것과 같다.
    one.save_confirmed({3: 2000})
    for v in (1, 2, 3):
        one.save_trip_end(v, 9000 + v, {"lat": v})
    many.save_trip_ends([(v, 9000 + v, {"lat": v}) for v in (1, 2, 3)])

    def ends(reg):
        with sqlite3.connect(reg.path) as con:
            return (con.execute("SELECT id, trip, confirmed_ts, last_end_ms, final FROM vehicle_state ORDER BY id").fetchall(),
                    con.execute("SELECT COUNT(*) FROM vehicle_progress").fetchone()[0],
                    con.execute("SELECT vehicle_id, trip_key, status, confirmed_ts FROM trip_history ORDER BY vehicle_id").fetchall())
    rows, progress, hist = ends(many)
    assert [r[1:] for r in rows] == [(None, None, 9000 + v, json.dumps({"lat": v})) for v in (1, 2, 3)] and progress == 0
    assert hist == [(2, "k2", "completed", 9002), (3, "k3", "completed", 9003)]
    assert ends(one)[0] == rows and ends(one)[1] == 0


@pytest.mark.parametrize("vault_only", [False, True])
def test_reset_operation_clears_progress_and_preserves_roster(tmp_path, vault_only):
    from services.control.test_vault import MockVault

    reg = make(tmp_path, MockVault() if vault_only else None, vault_only=vault_only)
    reg.register(4, SETTINGS)
    identities = [(v["id"], v["vin"], v["pseudonym"]) for v in reg.vehicles()["vehicles"]]
    wire_identities = {v["id"]: v["wire_identity"] for v in reg.session_vehicles()}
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
    reg = Registry(legacy, reg.provider, vault_only=vault_only)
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
    assert {v["id"]: v["wire_identity"] for v in reg.session_vehicles()} == {
        i: wire_identities[i] for i in (1, 4)
    }
    assert reg.register(1, SETTINGS)["first_id"] == 5


def test_operation_totals_restore_completed_history_once_and_keep_new_counts(tmp_path):
    reg = make(tmp_path)
    reg.register(1, SETTINGS)
    reg.ensure_start_day(1, "2026-12-07")
    trip = {"key": "completed", "a": 1000, "b": 6500, "profile": "urban", "initial": {},
            "settings": {"transport": "mqtt", "interval_ms": 2000}}
    reg.save_trip_start(1, trip)
    reg.save_trip_end(1, 6500, {})
    reg.save_trip_start(1, {**trip, "key": "interrupted", "a": 7000, "b": 9000})
    with reg.connect() as con:
        con.execute("DROP TABLE operation_totals")  # 이전 이미지의 DB 구조

    reg = make(tmp_path)
    restored = reg.operation_totals()["mqtt"]
    assert (restored["legacy_trips"], restored["legacy_microtrips"], restored["legacy_excluded"]) == (1, 3, 1)
    reg.save_checkpoint(8000, {}, totals=(4, 3, 1, 3, "mqtt"))
    reg.save_checkpoint(8100, {}, totals=(4, 4, 1, 3, "mqtt"))
    reg = make(tmp_path)
    totals = reg.operation_totals()
    assert totals["mqtt"] == {**restored, "generated": 4, "confirmed": 4, "trips": 1, "microtrips": 3}
    assert totals["dry_run"]["generated"] == 0
    reg.reset_operation(10000)
    assert all(value == 0 for key, value in reg.operation_totals()["mqtt"].items() if key != "transport")


def test_excluded_vehicle_reinstate_and_safe_delete(tmp_path):
    reg = make(tmp_path)
    reg.register(2, SETTINGS)
    original = reg.vehicles()["vehicles"][0]
    reg.ensure_start_day(1, "2026-12-07")
    reg.save_trip_start(1, {"key": "k1", "a": 1000, "b": 8000, "profile": "urban", "initial": {},
                            "settings": {"transport": "dry_run", "interval_ms": 2000}})
    reg.save_trip_end(1, 8000, {})
    reg.request_removal([1, 2])
    reg.update_operation(state="running")
    with pytest.raises(RegistryError, match="중지"):
        reg.manage_excluded([2], delete=True)
    reg.update_operation(state="stopped")

    with pytest.raises(RegistryError, match="운행 이력"):
        reg.manage_excluded([2, 1], delete=True)
    assert reg.vehicles("removed")["total"] == 2
    assert reg.manage_excluded([1], delete=False) == 1
    restored = reg.vehicles("ready")["vehicles"][0]
    assert (restored["id"], restored["vin"], restored["pseudonym"]) == (
        original["id"], original["vin"], original["pseudonym"])
    assert reg.history(1, 0, 10000)["total_trips"] == 1
    assert reg.manage_excluded([2], delete=True) == 1
    assert reg.register(1, SETTINGS)["first_id"] == 3
