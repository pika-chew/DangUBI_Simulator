"""시험 실행과 상시 운영이 공유하는 날짜별 운행 배정."""

from datetime import timedelta
from functools import lru_cache
import hashlib
import random

from services.control.traffic_focus import PARKING_MS, midnight_ms


MINUTE_MS = 60_000
DAY_MINUTES = 1440
DAY_MS = DAY_MINUTES * MINUTE_MS
ONE_DAY = timedelta(days=1)
WEEKENDS = (
    ((55, 17, 19, 9), (598, 751, 913, 1150), (68, 72, 89, 109)),
    ((14, 27, 47, 12), (590, 764, 929, 1161), (85, 70, 88, 103)),
    ((12, 19, 29, 40), (615, 752, 921, 1173), (80, 67, 96, 106)),
    ((22, 25, 30, 23), (584, 743, 918, 1160), (104, 96, 108, 117)),
)
COMMUTE_SHIFTS = ((-24, -26), (0, 0), (28, 20))


def _rng(seed, *parts):
    key = "|".join(map(str, ("natural-schedule-1", seed, *parts)))
    return random.Random(int.from_bytes(hashlib.sha256(key.encode()).digest(), "big"))


@lru_cache(maxsize=256)
def _activity(seed, day):
    gen = _rng(seed, day, "activity")
    context = {
        "am_shift": gen.randint(-15, 15), "pm_shift": gen.randint(-25, 25),
        "commute": gen.uniform(.94, 1), "lunch": gen.uniform(.48, 1.55),
        "afternoon": gen.uniform(.66, 1.43), "evening": gen.uniform(.52, 1.48),
        "night": gen.uniform(.55, 1.25), "lunch_shift": gen.randint(-25, 25),
        "afternoon_shift": gen.randint(-40, 40), "evening_shift": gen.randint(-38, 38),
    }
    if day.weekday() < 5:
        groups = _rng(seed, day, "commute-groups")
        context["groups"] = tuple(
            (groups.uniform(.64, .90), groups.uniform(.70, 1.20), groups.randint(-9, 9), groups.randint(-9, 9))
            for _ in COMMUTE_SHIFTS
        )
    else:
        weekend = _rng(seed, day, "weekend")
        weights, centers, widths = weekend.choices(WEEKENDS, weights=(27, 29, 22, 22))[0]
        context["weights"] = tuple(weight * weekend.uniform(.81, 1.19) for weight in weights)
        context["centers"] = tuple(center + weekend.randint(-44, 44) for center in centers)
        context["widths"] = tuple(width * weekend.uniform(.85, 1.2) for width in widths)
        context["participation_delta"] = weekend.uniform(-.22, .22)
    return context


def _place(slots, start, length, road, gen, kind=None):
    for delta in (0, *(gen.randint(-95, 95) for _ in range(8))):
        a, b = start + delta, start + delta + length
        if not 0 <= a < DAY_MINUTES:
            continue
        if all(b + 30 <= other_a or a >= other_b + 30 for other_a, other_b, _, _ in slots):
            slots.append((a, b, road, kind))
            return


def _commute_groups(slots, seed, vehicle, day, context, departure_jitter):
    group = _rng(seed, vehicle, "commute-group").choices(range(3), (20, 59, 21))[0]
    probability, spread, *shifts = context["groups"][group]
    slots.sort()
    for i, (a, b, road, kind) in enumerate(slots):
        if kind is None or not 360 <= a < b < 1320:
            continue
        gen = _rng(seed, vehicle, day, kind, "commute-time")
        if gen.random() >= probability:
            continue
        center = COMMUTE_SHIFTS[group][kind] + shifts[kind]
        cap = min(35, departure_jitter)
        shift = max(-cap, min(cap, round(gen.gauss(center, 5 * spread))))
        lower = max(360, slots[i - 1][1] + 30) if i else 360
        upper = min(1319, slots[i + 1][0] - 30) if i + 1 < len(slots) else 1319
        start = min(upper - (b - a), max(lower, a + shift))
        slots[i] = (start, start + b - a, road, kind)


def _extra_trips(slots, seed, vehicle, fixed, day, context):
    def length(low, high):
        return max(fixed["trip_min_minutes"], min(fixed["trip_max_minutes"], gen.randint(low, high)))

    role_rng = _rng(seed, vehicle, "night-role")
    gen = _rng(seed, vehicle, day, "night-trips")
    if fixed["pattern"] != "commute" and role_rng.random() < .09:
        role = role_rng.choice(("delivery", "logistics", "early"))
        center = {"delivery": 60, "logistics": 150, "early": 270}[role]
        center += round(role_rng.gauss(0, 37))
        if gen.random() < .63 * context["night"]:
            start = round(gen.gauss(center, 34))
            duration = length(22, 61) if role == "early" else length(23, 76)
            _place(slots, start, duration, fixed["road_profile"], gen)
            if role == "delivery" and gen.random() < .38:
                _place(slots, start + duration + gen.randint(40, 76), length(15, 48), fixed["road_profile"], gen)
    if gen.random() < .0037 * context["night"]:
        minute = round(gen.triangular(1340, 1705, 1435)) % DAY_MINUTES
        _place(slots, minute, length(13, 65), fixed["road_profile"], gen)


def raw_day(seed, vehicle, fixed, day, settings, base):
    """해당 날짜에 출발하는 운행. base는 사용자 미운행 설정과 운행 길이를 적용한다."""
    context = _activity(seed, day)
    weekend = day.weekday() >= 5
    participation = settings.weekend_activity_probability
    if weekend:
        participation += min(participation, 1 - participation) * context["participation_delta"]
    original = base(day, participation)
    if not original:
        return []
    midnight = midnight_ms(day)
    trips = [((a - midnight) // MINUTE_MS, (b - a) // MINUTE_MS, road) for a, b, road in original]
    gen = _rng(seed, vehicle, day, "trips")
    slots = []
    commute = not weekend and fixed["pattern"] == "commute"
    morning_shift = max(-settings.departure_jitter_minutes, min(settings.departure_jitter_minutes, context["am_shift"]))
    evening_shift = max(-settings.departure_jitter_minutes, min(settings.departure_jitter_minutes, context["pm_shift"]))
    if commute and gen.random() < context["commute"]:
        pairs = [(trips[0], morning_shift, 0), (trips[-1], evening_shift, 1)]
        for (a, duration, road), shift, kind in pairs:
            jitter = min((11, 14)[kind], settings.departure_jitter_minutes)
            _place(slots, a + shift + gen.randint(-jitter, jitter), duration, road, gen, kind)
        for _, duration, road in trips[1:-1]:
            lunch = gen.random() < min(.96, .65 * context["lunch"])
            center = 735 + context["lunch_shift"] if lunch else 895 + context["afternoon_shift"]
            _place(slots, round(gen.gauss(center, 50 if lunch else 70)), duration, road, gen)
        if len(trips) == 2 and gen.random() < .23 * context["lunch"]:
            duration = max(fixed["trip_min_minutes"], min(fixed["trip_max_minutes"], gen.randint(11, 26)))
            _place(slots, round(gen.gauss(740 + context["lunch_shift"], 48)), duration, "urban", gen)
        _commute_groups(slots, seed, vehicle, day, context, settings.departure_jitter_minutes)
    elif not commute or gen.random() < .45:
        if weekend:
            weights, centers, widths = (context[key] for key in ("weights", "centers", "widths"))
        else:
            weights = (19, 24 * context["lunch"], 35 * context["afternoon"], 22 * context["evening"])
            centers = (570, 735 + context["lunch_shift"], 900 + context["afternoon_shift"], 1140 + context["evening_shift"])
            widths = (83, 56, 90, 111)
            if not commute and gen.random() < .65:
                a, duration, road = trips[0]
                _place(slots, a + round(morning_shift * .45), duration, road, gen)
                trips = trips[1:]
        for (_, duration, road), purpose in zip(trips, gen.choices(range(len(weights)), weights, k=len(trips)), strict=True):
            minute = max(290, min(1418, round(gen.gauss(centers[purpose], widths[purpose]))))
            _place(slots, minute, duration, road, gen)
    _extra_trips(slots, seed, vehicle, fixed, day, context)
    return [(midnight + a * MINUTE_MS, midnight + b * MINUTE_MS, road) for a, b, road, _ in sorted(slots)]


def day_bounds(day, raw, max_trip_minutes, *, focus=False):
    """전날 종료와 현재 출발 사이에 주차를 확보하고 집중 계산에 경계 운행을 제공한다."""
    midnight = midnight_ms(day)
    own = raw(day)
    after_last_possible_parking = midnight + max_trip_minutes * MINUTE_MS + PARKING_MS
    if not focus and (not own or own[0][0] >= after_last_possible_parking):
        return own
    before = raw(day - ONE_DAY)
    carry = before[-1:] if before and before[-1][1] + PARKING_MS > midnight else []
    if carry:
        own = [trip for trip in own if trip[0] >= carry[0][1] + PARKING_MS]
    if not focus:
        return own
    next_day = raw(day + ONE_DAY)
    following = next_day[:1] if next_day and next_day[0][0] - PARKING_MS < midnight + DAY_MS else []
    return carry + own + following
