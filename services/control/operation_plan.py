"""상시 운영 운행 계획. 측정 구간 없이 차량별로 끝없이 이어지는 날짜별 운행을 만든다.

- 같은 명부 seed·차량·날짜면 항상 같은 운행이 나온다(결정적). 복구 때 같은 운행을 다시 만든다.
- 시작 규칙: 등록(운영 편입) 다음 가상 날짜부터 운행한다.
- 재개 규칙: 건너뛴 운행은 따라잡지 않고(R1), 시작 시각이 기준 시각과 직전 종료+30분 이후인
  첫 운행부터(R2), 진행 중이었어야 할 운행의 중간부터 시작하지 않는다(R3).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from threading import Lock
import hashlib
import random
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

import json

from services.control.journey_schedule import varied_day
from services.control.natural_schedule import DAY_MS, day_bounds, raw_day
from services.control.schedule import KST
from services.control.traffic_focus import FOCUS_VERSION, TrafficFocus, active_windows, adjust, calibrate, midnight_ms, optional_trip

PLAN_VERSION = "operations-plan-1"
NATURAL_PLAN_VERSION = "operations-plan-2"
MAX_OPERATION_VEHICLES = 20_000
MIN_PARKING_MS = 1800000
IDLE_DAY_LIMIT = 60
DAY_PREPARATION_MS = 120000


class OperationSettings(BaseModel):
    """상시 운영의 시작 설정과 운행 중 변경 가능한 설정."""
    model_config = ConfigDict(extra="forbid")
    transport: str = Field(default="dry_run", pattern="^(dry_run|mqtt)$")
    schedule_version: Literal["operations-plan-1", "operations-plan-2"] = PLAN_VERSION
    interval_ms: int = Field(default=2000, ge=1000, le=60000)
    client_count: int = Field(default=500, ge=1, le=25000)
    duration_cap_days: int = Field(default=7, ge=1, le=30)
    vehicle_count: int | None = Field(default=None, ge=1, le=MAX_OPERATION_VEHICLES)
    daily_variation_percent: int = Field(default=25, ge=0, le=50)
    departure_jitter_minutes: int = Field(default=30, ge=0, le=120)
    day_off_probability: float = Field(default=0.2, ge=0, le=1)
    weekend_activity_probability: float = Field(default=0.5, ge=0, le=1)
    anomaly_events_per_hour: float = Field(default=2, ge=0, le=60)
    anomaly_intensity: str = Field(default="medium", pattern="^(low|medium|high)$")
    generation_workers: int = Field(default=1, ge=1, le=4)
    traffic_focus: TrafficFocus | None = None

    @field_validator("generation_workers")
    @classmethod
    def supported_worker_count(cls, value):
        if value not in (1, 2, 4):
            raise ValueError("생성 Worker 수는 1·2·4개만 지원합니다.")
        return value


def vehicle_key(vehicle_id: int) -> str:
    """생성 키·Trip 번호에 쓰는 내부 식별자. 원본 VIN·가명 VIN을 쓰지 않는다."""
    return f"op{vehicle_id:06d}"


def day_of(ms: int) -> date:
    return datetime.fromtimestamp(ms / 1000, KST).date()


def rng(seed, *parts):
    value = "|".join(map(str, (PLAN_VERSION, seed, *parts)))
    return random.Random(int.from_bytes(hashlib.sha256(value.encode()).digest(), "big"))


def trip_key(vehicle: str, a: int, b: int, profile: str) -> str:
    return hashlib.sha256(f"{PLAN_VERSION}|{vehicle}|{a}|{b}|{profile}".encode()).hexdigest()


def trip_row(vehicle: str, a: int, b: int, profile: str, interval_ms: int, resume_after_ms: int | None = None) -> dict:
    """BoundedSchedule가 읽는 운행 행. resume_after_ms가 있으면 그 시각 이후 메시지부터 보낸다(복구)."""
    key = trip_key(vehicle, a, b, profile)
    first = a if resume_after_ms is None else min(b, max(a, resume_after_ms + 1))
    return {"vehicle_id": vehicle, "trip_key": key, "tid": int(key[:12], 16), "start_ms": a, "end_ms": b,
            "road_profile": profile, "observed_start_ms": first, "observed_end_ms": b,
            "started_before_window": first > a, "continues_after_window": False, "interval_ms": interval_ms}


def focus_rng(seed, vehicle: str, day: date):
    return lambda kind, index: rng(seed, vehicle, day.isoformat(), "focus", kind, index)


def day_trips(settings: OperationSettings, seed, vehicle: str, fixed: dict, day: date, planner=None):
    """하루치 운행 (시작ms, 종료ms, 도로). 미운행·주말 참여는 기존 배정과 같은 방식이다.
    planner가 있으면 운행 집중 시간대 조정을 적용한다."""
    if planner is not None:
        planner = planner.for_day(day)
        settings = planner.settings
    windows = active_windows(settings.traffic_focus, day)
    if planner is None or not windows:
        return base_day_trips(settings, seed, vehicle, fixed, day)
    natural = settings.schedule_version == NATURAL_PLAN_VERSION
    base = base_day_trips(settings, seed, vehicle, fixed, day, focus=natural)
    random_for = focus_rng(seed, vehicle, day)
    extra = (optional_trip(fixed, fixed["trip_min_minutes"], fixed["trip_max_minutes"], random_for)
             if any(w.allow_idle_trips for _, w, _, _ in windows) else None)
    result = adjust(base, settings.traffic_focus, day, planner.ps(day), random_for,
                    keep_day_boundaries=natural, extra=extra)
    if natural:
        a = midnight_ms(day)
        return [trip for trip in result if a <= trip[0] < a + DAY_MS]
    return result


def base_day_trips(settings: OperationSettings, seed, vehicle: str, fixed: dict, day: date, *, focus=False):
    if settings.schedule_version == NATURAL_PLAN_VERSION:
        def base(on_day, probability):
            return _legacy_day(settings, seed, vehicle, fixed, on_day, probability)

        def raw(on_day):
            return raw_day(seed, vehicle, fixed, on_day, settings, base)

        return day_bounds(day, raw, fixed["trip_max_minutes"], focus=focus)
    return _legacy_day(settings, seed, vehicle, fixed, day, settings.weekend_activity_probability)


def _legacy_day(settings, seed, vehicle, fixed, day, weekend_probability):
    if rng(seed, vehicle, day.isoformat(), "off").random() < settings.day_off_probability:
        return []
    weekend = day.isoweekday() >= 6
    if weekend and rng(seed, vehicle, day.isoformat(), "weekend").random() >= weekend_probability:
        return []
    req = SimpleNamespace(fleet_version="fleet-plan-4", trip_min_minutes=fixed["trip_min_minutes"],
                          trip_max_minutes=fixed["trip_max_minutes"], daily_variation_percent=settings.daily_variation_percent,
                          departure_jitter_minutes=settings.departure_jitter_minutes)
    kind = "flexible" if weekend else fixed["pattern"]
    out = []
    for trip in varied_day(req, day, fixed, rng(seed, vehicle, day.isoformat(), "day"), kind, KST):
        a = int(datetime.fromisoformat(trip["start"]).timestamp() * 1000)
        b = int(datetime.fromisoformat(trip["end"]).timestamp() * 1000)
        out.append((a, b, trip["road_profile"]))
    return sorted(out)


def upcoming(settings: OperationSettings, seed, vehicle_id: int, fixed: dict, start_day: date,
             not_before_ms: int, last_end_ms: int | None, planner=None, *, until_ms=None, defer_days=False):
    """기준 시각 이후의 운행을 끝없이 낸다. 장기간 운행이 없으면(설정상 미운행 100% 등) 멈춘다."""
    vehicle = vehicle_key(vehicle_id)
    floor = not_before_ms if last_end_ms is None else max(not_before_ms, last_end_ms + MIN_PARKING_MS)
    day = max(start_day, day_of(floor))
    idle = 0
    previous_end = last_end_ms
    while idle < IDLE_DAY_LIMIT:
        if until_ms is not None and midnight_ms(day) >= until_ms:
            return
        if defer_days and day > day_of(not_before_ms):
            yield {"plan_after_ms": midnight_ms(day) - DAY_PREPARATION_MS}
        found = False
        for a, b, profile in day_trips(settings, seed, vehicle, fixed, day, planner):
            if a < floor:
                continue
            if previous_end is not None and a - previous_end < MIN_PARKING_MS:
                continue
            found = True
            previous_end = b
            yield trip_row(vehicle, a, b, profile, settings.interval_ms)
        idle = 0 if found else idle + 1
        day += timedelta(days=1)


DAILY_SETTING_KEYS = ("daily_variation_percent", "departure_jitter_minutes", "day_off_probability",
                      "weekend_activity_probability")
TRIP_SETTING_KEYS = ("interval_ms", "anomaly_events_per_hour", "anomaly_intensity")


def focus_digest(settings: OperationSettings) -> str:
    """날짜별 집중 결과를 고정 저장할 때의 설정 지문(하루 배정에 영향을 주는 항목만)."""
    focus = settings.traffic_focus.model_dump() if settings.traffic_focus else None
    if focus:
        for window in focus["windows"]:
            if window["target_metric"] == "average":
                window.pop("target_metric")
            if not window["allow_idle_trips"]:
                window.pop("allow_idle_trips")
    data = {"version": FOCUS_VERSION, "plan": settings.schedule_version, "focus": focus,
            **{k: getattr(settings, k) for k in DAILY_SETTING_KEYS}}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class FocusPlanner:
    """상시 운영의 날짜별 집중 확률. 날짜를 처음 쓸 때 그 시점의 운영 차량으로 맞추고 명부 DB에 고정 저장한다.
    이후 추가·제외된 차량이 있어도 이미 정한 날짜의 결과(기존 차량 일정)는 바뀌지 않는다."""

    def __init__(self, settings: OperationSettings, seed, store=None):
        self.settings, self.seed, self.store = settings, seed, store
        self.fleet: dict[int, dict] = {}
        self.cache: dict[str, dict] = {}
        self.digest = focus_digest(settings)

    def add(self, vehicle_id: int, fixed: dict):
        self.fleet[vehicle_id] = fixed

    def for_day(self, day: date):
        return self

    def report(self, day: date, save=True) -> dict | None:
        if self.settings.traffic_focus is None:
            return None
        key = day.isoformat()
        if key not in self.cache:
            saved = self.store.focus_day(key, self.digest) if self.store else None
            if saved is None:
                natural = self.settings.schedule_version == NATURAL_PLAN_VERSION
                allow_extra = any(w.allow_idle_trips for _, w, _, _ in active_windows(self.settings.traffic_focus, day))
                vehicles = []
                for vehicle_id, fixed in sorted(self.fleet.items()):
                    vehicle = vehicle_key(vehicle_id)
                    random_for = focus_rng(self.seed, vehicle, day)
                    extra = (optional_trip(fixed, fixed["trip_min_minutes"], fixed["trip_max_minutes"], random_for)
                             if allow_extra else None)
                    vehicles.append((base_day_trips(self.settings, self.seed, vehicle, fixed, day, focus=natural), random_for, extra))
                saved = calibrate(vehicles, self.settings.traffic_focus, day, keep_day_boundaries=natural)
                if save and self.store:
                    saved = self.store.save_focus_day(key, self.digest, saved)
            self.cache[key] = saved
        return self.cache[key]

    def ps(self, day: date) -> dict:
        report = self.report(day)
        return {int(k): v for k, v in report["ps"].items()} if report else {}


def change_date(changes, day):
    return max((key for key in changes if key <= day.isoformat()), default=None)


def focus_on_date(default, changes, day):
    effective = change_date(changes, day)
    return changes[effective] if effective else default


class OperationFocusCalendar(FocusPlanner):
    """실행 중 날짜별 설정을 선택하고, 이미 조회한 날짜의 설정을 고정한다."""

    def __init__(self, settings, seed, store, changes, schedule_changes=None, planned_through=None):
        super().__init__(settings, seed, store)
        self.changes = changes
        self.schedule_changes = schedule_changes or {}
        self.lock = Lock()
        self.planned_through = date.fromisoformat(planned_through) if planned_through else date.min
        self.planners = {}

    def for_day(self, day, *, seal=True):
        with self.lock:
            if seal and day > self.planned_through:
                if self.store:
                    self.store.update_operation(planned_through=day.isoformat())
                self.planned_through = day
            focus_date = change_date(self.changes, day)
            schedule_date = change_date(self.schedule_changes, day)
            effective = (focus_date, schedule_date)
            if effective == (None, None):
                return self
            if effective not in self.planners:
                updates = dict(self.schedule_changes[schedule_date]) if schedule_date else {}
                if focus_date:
                    value = self.changes[focus_date]
                    updates["traffic_focus"] = TrafficFocus.model_validate(value) if value else None
                child = FocusPlanner(self.settings.model_copy(update=updates), self.seed, self.store)
                child.fleet = self.fleet
                self.planners[effective] = child
            return self.planners[effective]

    def forget_planners_from(self, key):
        self.planners = {dates: planner for dates, planner in self.planners.items()
                         if all(day is None or day < key for day in dates)}
