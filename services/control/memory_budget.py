"""시뮬레이터 메모리 상한(기본 12GiB)과 경고(9GiB), 생성 Worker별 계획 캐시 예산, 프로세스 실제 메모리 측정.

- 가정: 24GiB 또는 32GiB 기기에서 시뮬레이터만 실행한다(DECISIONS 2026-11-30 승인, 이전 16GiB·8GiB 전제 대체). 상한은 제어 서버+생성 Worker 합계다.
- Worker 계획 캐시는 Go 쪽 추정 크기로 관리하므로 실측 비율(실제 메모리 ≈ 추정 × 2, 20,000대 측정)로 나눠 준다.
- GOMEMLIMIT으로 Worker 힙이 몫에 가까워지면 GC가 더 자주 돌게 한다(상한을 넘기지 않는 보조 장치).
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import platform

GIB = 1024 ** 3
DEFAULT_LIMIT_GIB = 12.0
WARN_RATIO = 0.75            # 12GiB 상한이면 9GiB부터 경고
CONTROL_RESERVE = int(1.5 * GIB)
REAL_PER_ESTIMATE = 2.0      # Worker 실제 메모리 / Go 캐시 추정 크기(실측 약 1.95~2.0)
MIN_WORKER_SHARE = 256 * 1024 ** 2


def memory_limit_bytes() -> int:
    """DANGUBI_MEMORY_LIMIT_GIB(기본 12). 잘못된 값이면 기본값을 쓴다."""
    try:
        value = float(os.environ.get("DANGUBI_MEMORY_LIMIT_GIB", DEFAULT_LIMIT_GIB))
    except ValueError:
        value = DEFAULT_LIMIT_GIB
    if not 2 <= value <= 256:
        value = DEFAULT_LIMIT_GIB
    return int(value * GIB)


def warn_bytes(limit: int | None = None) -> int:
    return int((limit or memory_limit_bytes()) * WARN_RATIO)


def worker_env(worker_count: int, limit: int | None = None) -> dict[str, str]:
    """생성 Worker 한 개에 줄 환경변수: 계획 캐시 추정 예산과 Go 메모리 한도."""
    limit = limit or memory_limit_bytes()
    share = max(MIN_WORKER_SHARE, (limit - CONTROL_RESERVE) // max(1, worker_count))
    return {"DANGUBI_PLAN_CACHE_BYTES": str(int(share / REAL_PER_ESTIMATE)), "GOMEMLIMIT": f"{share // (1024 ** 2)}MiB"}


class _Counters(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [(name, ctypes.c_size_t) for name in (
        "peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")]


def process_rss(process=None) -> int | None:
    """실제 사용 메모리(Windows working set, Linux RSS). process가 None이면 현재 프로세스. 읽을 수 없으면 None."""
    try:
        if os.name == "nt":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Counters), ctypes.c_ulong]
            kernel.K32GetProcessMemoryInfo.restype = ctypes.c_int
            if process is None:
                kernel.GetCurrentProcess.restype = ctypes.c_void_p
                handle = kernel.GetCurrentProcess()
            else:
                handle = int(process._handle)
            counters = _Counters()
            counters.cb = ctypes.sizeof(counters)
            return counters.ws if kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb) else None
        if platform.system() == "Linux":
            pid = os.getpid() if process is None else process.pid
            return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError, IndexError):
        return None
    return None


def total_rss(processes) -> int | None:
    """현재 프로세스 + 살아 있는 하위 프로세스 합계."""
    own = process_rss()
    if own is None:
        return None
    return own + sum(rss or 0 for rss in (process_rss(p) for p in processes if p.poll() is None))
