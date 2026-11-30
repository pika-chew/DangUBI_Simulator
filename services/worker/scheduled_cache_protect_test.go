package main

import (
	"reflect"
	"testing"
	"time"
)

// 보호 모드: 보관 중인 계획이 모두 최근에 쓰였으면 밀어내지 않고 새 계획을 보관하지 않는다.
// 순환 요청에서 LRU처럼 적중이 0으로 무너지지 않고 보관한 만큼은 계속 적중한다.
func TestProtectedCacheKeepsActivePlansUnderCyclicLoad(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	c := scheduledCache{maxEntries: 3, maxBytes: 1 << 30, protect: true, clock: func() time.Time { return now }}
	inputs := make([]ScheduledInput, 5)
	for i := range inputs {
		inputs[i] = sessionInput(10)
		inputs[i].Seed += int64(i)
	}
	for round := 0; round < 4; round++ {
		for i := range inputs {
			s := inputs[i]
			if _, err := scheduledPage(Request{Scheduled: &s}, &c, true); err != nil {
				t.Fatal(err)
			}
		}
		now = now.Add(2 * time.Second)
	}
	if c.evictions != 0 || len(c.entries) != 3 || c.hits != 9 || c.rejections != 8 {
		t.Fatal("보호 모드 적중·거절", c.evictions, len(c.entries), c.hits, c.rejections)
	}
	// 같은 조건의 LRU는 순환 요청에서 적중이 0이다(비교 기준).
	lru := scheduledCache{maxEntries: 3, maxBytes: 1 << 30}
	for round := 0; round < 4; round++ {
		for i := range inputs {
			s := inputs[i]
			scheduledPage(Request{Scheduled: &s}, &lru, true)
		}
	}
	if lru.hits != 0 {
		t.Fatal("LRU 비교 기준", lru.hits)
	}
	// 1분 넘게 쓰이지 않은 계획은 밀어내고 새 계획을 보관한다.
	now = now.Add(protectedIdle + time.Second)
	fresh := sessionInput(10)
	fresh.Seed += 100
	scheduledPage(Request{Scheduled: &fresh}, &c, true)
	if c.evictions != 1 || len(c.entries) != 3 {
		t.Fatal("오래 쓰지 않은 계획 정리", c.evictions, len(c.entries))
	}
	if _, ok := c.entries[scheduleKey(fresh)]; !ok {
		t.Fatal("새 계획 보관 누락")
	}
}

// 종료 Trip까지 만든 운행은 계획을 비우고, 결과는 캐시 없이 만든 것과 같다.
func TestExecutionPageReleasesFinishedTrip(t *testing.T) {
	c := scheduledCache{}
	s := sessionInput(20) // Microtrip 10건
	s.Limit = 6
	first, err := executionPage(&s, &c, 1048576)
	if trip, _ := first["trip"].(map[string]any); err != nil || trip != nil || len(c.entries) != 1 {
		t.Fatal("중간 페이지는 계획을 보관한다", err, len(c.entries))
	}
	s.Offset = 6
	last, err := executionPage(&s, &c, 1048576)
	if trip, _ := last["trip"].(map[string]any); err != nil || trip == nil {
		t.Fatal("마지막 페이지 Trip", err)
	}
	if len(c.entries) != 0 || c.releases != 1 || c.bytes != 0 || c.lru.Len() != 0 {
		t.Fatal("종료 운행 계획 정리", len(c.entries), c.releases, c.bytes)
	}
	plain := sessionInput(20)
	plain.Limit = 100
	expected, _ := scheduledOBD(Request{Scheduled: &plain})
	got := append(first["messages"].([]map[string]any), last["messages"].([]map[string]any)...)
	if !reflect.DeepEqual(got, expected.Scheduled.Messages) || !reflect.DeepEqual(last["trip"], expected.Scheduled.Trip) {
		t.Fatal("정리 전후 생성 결과 동일")
	}
}

func TestBatchCacheBudgetFromEnvironment(t *testing.T) {
	t.Setenv("DANGUBI_PLAN_CACHE_BYTES", "")
	if batchCacheBudget() != batchCacheBytes {
		t.Fatal("기본 예산")
	}
	t.Setenv("DANGUBI_PLAN_CACHE_BYTES", "873741824")
	if batchCacheBudget() != 873741824 {
		t.Fatal("설정 예산")
	}
	t.Setenv("DANGUBI_PLAN_CACHE_BYTES", "12")
	if batchCacheBudget() != batchCacheBytes {
		t.Fatal("너무 작은 값은 무시")
	}
}
