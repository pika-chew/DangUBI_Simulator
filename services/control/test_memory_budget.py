"""메모리 상한·경고와 생성 Worker 계획 캐시 예산."""
from datetime import datetime
import time

import pytest

from services.control import memory_budget, operation_runtime
from services.control.generation_session import GenerationSession
from services.control.memory_budget import GIB, memory_limit_bytes, process_rss, total_rss, warn_bytes, worker_env
from services.control.operation_plan import OperationSettings
from services.control.operation_runtime import OperationController
from services.control.registry import DevelopmentPseudonyms, Registry
from services.control.schedule import KST
from services.control.test_operation_runtime import SHORT, WORKER, validate, wait_for


def test_limit_warning_and_worker_share(monkeypatch, tmp_path):
    monkeypatch.delenv("DANGUBI_MEMORY_LIMIT_GIB", raising=False)
    monkeypatch.setattr(memory_budget, "CGROUP_LIMIT_FILES", (tmp_path / "none",))  # 시험 기기의 컨테이너 한도에 영향받지 않게
    assert memory_limit_bytes() == 12 * GIB and warn_bytes() == 9 * GIB
    env = worker_env(4)
    share = (12 * GIB - int(1.5 * GIB)) // 4  # 제어 서버 몫을 뺀 나머지를 Worker 수로 나눈다
    assert env == {"DANGUBI_PLAN_CACHE_BYTES": str(int(share / 2.0)), "GOMEMLIMIT": f"{share // 1024 ** 2}MiB"}
    assert worker_env(1)["DANGUBI_PLAN_CACHE_BYTES"] == str(int((12 * GIB - int(1.5 * GIB)) / 2.0))
    monkeypatch.setenv("DANGUBI_MEMORY_LIMIT_GIB", "16")
    assert memory_limit_bytes() == 16 * GIB and warn_bytes() == 12 * GIB
    for bad in ("abc", "0.5", "1000"):
        monkeypatch.setenv("DANGUBI_MEMORY_LIMIT_GIB", bad)
        assert memory_limit_bytes() == 12 * GIB


def test_container_limit_lowers_internal_limit_only(tmp_path, monkeypatch):
    """cgroup 한도 파일: v2 → v1 순서로 읽고, 없거나 'max'면 설정·기본값 그대로. 한도가 더 작을 때만 줄인다."""
    monkeypatch.delenv("DANGUBI_MEMORY_LIMIT_GIB", raising=False)
    v2, v1 = tmp_path / "memory.max", tmp_path / "memory.limit_in_bytes"
    files = (v2, v1)
    info = memory_budget.memory_limit_info
    assert info(files) == (12 * GIB, "default")                   # 파일 없음(Windows·컨테이너 밖)
    v2.write_text("max\n")
    assert info(files) == (12 * GIB, "default")                   # cgroup v2 한도 없음
    v2.write_text(str(4 * GIB))
    assert info(files) == (3 * GIB, "container")                  # 4g − 여유 1GiB
    v2.write_text(str(12 * GIB))
    assert info(files) == (12 * GIB - int(12 * GIB * 0.15), "container")  # 12g − 15%(1.8GiB) = 10.2GiB
    v2.write_text(str(32 * GIB))
    assert info(files) == (12 * GIB, "default")                   # 한도가 넉넉하면 늘리지 않는다
    monkeypatch.setenv("DANGUBI_MEMORY_LIMIT_GIB", "8")
    assert info(files) == (8 * GIB, "setting")
    v2.unlink()
    v1.write_text("9223372036854771712")                          # cgroup v1 한도 없음 값
    assert info(files) == (8 * GIB, "setting")
    v1.write_text(str(6 * GIB))
    assert info(files) == (5 * GIB, "container")
    v1.write_text("garbage")
    assert info(files) == (8 * GIB, "setting")
    monkeypatch.setattr(memory_budget, "CGROUP_LIMIT_FILES", files)
    v1.write_text(str(6 * GIB))
    assert memory_limit_bytes() == 5 * GIB and worker_env(4)["GOMEMLIMIT"] == f"{(5 * GIB - int(1.5 * GIB)) // 4 // 1024 ** 2}MiB"


def test_process_rss_reads_current_process():
    own = process_rss()
    assert own is not None and 10 * 1024 ** 2 < own < 64 * GIB
    assert total_rss([]) >= own * 0.5


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_worker_receives_cache_budget():
    env = worker_env(4)
    session = GenerationSession(WORKER, env=env)
    try:
        payload = {"start_ms": 1794960000000, "end_ms": 1794960020000, "from_ms": 1794960000000, "until_ms": 1794960020000,
                   "interval_ms": 2000, "offset": 0, "limit": 100, "tid": 1, "seed": 42, "profile": "mixed", "lat": 37.5, "lon": 127,
                   "odometer_m": 50000, "continuity": {"vehicle_seed": 42, "coolant_c": 80, "heading_rad": 0}}
        session.batch([payload])
        assert session.stats["cache_max_estimated_bytes"] == int(env["DANGUBI_PLAN_CACHE_BYTES"])
        assert session.stats["cache_releases"] == 1 and session.stats["cache_entries"] == 0  # 종료 Trip을 만든 운행은 비운다
    finally:
        session.close()


@pytest.mark.skipif(not WORKER.is_file(), reason="Worker 필요")
def test_operation_reports_memory_and_warns_once(tmp_path, monkeypatch):
    monkeypatch.setattr(operation_runtime, "warn_bytes", lambda limit=None: 1)  # 어떤 사용량이든 경고선을 넘게 한다
    reg = Registry(tmp_path / "reg.sqlite3", DevelopmentPseudonyms(b"k" * 32), seed=9)
    reg.register(2, SHORT)
    noon = datetime(2026, 12, 1, 12, 0, tzinfo=KST).timestamp()
    ops = OperationController(reg, WORKER, validate, clock=lambda: noon)
    ops.start(OperationSettings(interval_ms=1000, client_count=1, day_off_probability=1))
    try:
        assert wait_for(lambda: bool(ops.live.get("memory")), timeout=20)
        memory = ops.live["memory"]
        assert memory["warning"] and memory["rss_bytes"] > 0 and memory["limit_bytes"] == memory_budget.memory_limit_bytes()
        time.sleep(11)  # 체크포인트(5초) 두 번 더: 경고선 위에 머물러도 기록은 한 번
        kinds = [e["kind"] for e in reg.events(50)]
        assert kinds.count("memory_warning") == 1
    finally:
        ops.stop(force=True)
        ops.wait(20)
