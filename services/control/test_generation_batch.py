"""묶음 크기·Worker 수와 무관한 원문/종료 경계·순서·예산을 검증한다."""
import os
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest
from services.control.bounded_schedule import BoundedSchedule
from services.control.fleet import FleetRequest
from services.control.fleet_execution import FleetExecution
from services.control.generation_pool import GenerationPool
from services.control.generation_session import GenerationSession
from services.control.test_generation_pool import FakePool
from services.control import fleet_execution
from services.control.runtime import RuntimePaths

WORKER=Path(os.environ.get("DANGUBI_TEST_WORKER",RuntimePaths.from_env(Path(__file__).resolve().parents[2]).worker))
REFERENCE=Path(os.environ.get("DANGUBI_REFERENCE_WORKER",WORKER))


@pytest.mark.parametrize("workers",[1,2,4])
@pytest.mark.parametrize("force",[False,True])
@pytest.mark.parametrize("page",[1,2,15])
def test_batch_matches_individual_messages_and_final_state(monkeypatch,workers,force,page):
    req=FleetRequest(execution_profile="operations",vehicle_count=8,interval_ms=70000,
        measurement=dict(start="2026-11-19T08:00:00+09:00",end="2026-11-19T08:34:30+09:00"))
    def trips(req,vehicle,fixed):
        yield dict(start="2026-11-19T08:00:00+09:00",end="2026-11-19T08:03:00+09:00",road_profile="mixed")
        yield dict(start="2026-11-19T08:33:00+09:00",end="2026-11-19T08:36:00+09:00",road_profile="highway")
    monkeypatch.setattr(fleet_execution,"iter_vehicle_days",trips)
    reference=FleetExecution(req,REFERENCE,force)
    expected=[]
    session=GenerationSession(REFERENCE)
    try:
        for vehicle in reference.assigned:
            for trip in reference.trips(vehicle):
                offset=0
                while True:
                    out=reference.generate(vehicle,trip["trip_key"],offset,session,1)
                    expected.extend((m["ts"],vehicle,m,False) for m in out["messages"])
                    offset+=len(out["messages"])
                    if not out["has_more"]:
                        if out["trip"]:expected.append((out["trip"]["ts"],vehicle,out["trip"],out["synthetic_trip"]))
                        break
    finally:session.close()
    stream=FleetExecution(req,WORKER,force)
    job=SimpleNamespace(stop_requested=False,pause_requested=False,processes=[])
    pool=GenerationPool(WORKER,job,SimpleNamespace(lock=threading.RLock()),workers)
    data=dict(execution_profile="operations",assignments=[dict(vehicle_id=v) for v in stream.assigned],
        trip_provider=stream.trips,generate=stream.generate,generate_batch=stream.generate_many,
        config=dict(interval_ms=req.interval_ms),measurement_start_ms=stream.start,realtime=False,page_messages=page,
        generation_queue_messages=max(18,(8+2)*(page+1)),generation_queue_bytes=4194304)
    queue=BoundedSchedule(data,pool,lambda due=None:True,{})
    try:
        actual=list(queue)
        assert actual==sorted(expected,key=lambda r:(r[0],r[1]))
        assert {k:v["final"] for k,v in stream.cursors.items()}=={k:v["final"] for k,v in reference.cursors.items()}
        assert pool.stats["batch_requests"]>0
        assert queue.stats["page_limit"]==page
        assert queue.stats["peak_reserved_messages"]<=max(18,(8+2)*(page+1))
        assert queue.stats["peak_reserved_bytes"]<=4194304
    finally:
        queue.close();pool.close()
    assert pool.cleaned and pool.close_acknowledged


def test_batch_reserves_head_room_and_finishes_with_no_queued_messages():
    job=SimpleNamespace(stop_requested=False,pause_requested=False)
    pool=FakePool(4,job)
    def trips(v):yield dict(trip_key=v,start_ms=0,end_ms=2500,observed_start_ms=0,observed_end_ms=2500)
    def generate(v,key,offset,session=None,limit=1):
        messages=[dict(ty=4,ts=offset*2000,pld={})] if offset<2 else []
        return dict(status="generated_local_only",messages=messages,has_more=offset<1,
            trip=dict(ty=3,ts=2500,pld={}),synthetic_trip=False)
    def batch(requests,session):
        if any(v=="v000000" for v,_,_,_ in requests):time.sleep(.01)
        return [generate(v,k,o) for v,k,o,_ in requests]
    data=dict(execution_profile="operations",assignments=[dict(vehicle_id=f"v{i:06d}") for i in range(80)],
        trip_provider=trips,generate=generate,generate_batch=batch,config=dict(interval_ms=2000),
        measurement_start_ms=0,realtime=False,generation_queue_messages=18,generation_queue_bytes=1048576)
    queue=BoundedSchedule(data,pool,lambda due=None:not job.stop_requested,{})
    try:
        rows=list(queue)
        assert len(rows)==240
        assert [(r[0],r[1]) for r in rows]==sorted((r[0],r[1]) for r in rows)
        assert queue.stats["peak_reserved_messages"]<=18
        assert queue.stats["peak_reserved_bytes"]<=1048576
    finally:queue.close();pool.close()
    assert queue.stats["reserved_messages"]==queue.stats["reserved_bytes"]==0


def test_stop_during_batch_releases_reservations_and_emits_nothing():
    job=SimpleNamespace(stop_requested=False,pause_requested=False)
    pool=FakePool(1,job)
    def trips(v):yield dict(trip_key=v,start_ms=0,end_ms=2000,observed_start_ms=0,observed_end_ms=2000)
    def batch(requests,session):
        job.stop_requested=True
        return [dict(status="generated_local_only",messages=[dict(ty=4,ts=0,pld={})],has_more=False,
                     trip=None,synthetic_trip=False) for _ in requests]
    data=dict(execution_profile="operations",assignments=[dict(vehicle_id=f"v{i:06d}") for i in range(8)],
        trip_provider=trips,generate=lambda *a:None,generate_batch=batch,config=dict(interval_ms=2000),
        measurement_start_ms=0,realtime=False,generation_queue_messages=18,generation_queue_bytes=1048576)
    queue=BoundedSchedule(data,pool,lambda due=None:not job.stop_requested,{})
    try:
        assert list(queue)==[]
    finally:
        queue.close();pool.close()
    assert queue.stats["reserved_messages"]==queue.stats["reserved_bytes"]==0


def test_operations_page_bundle_releases_each_message_at_its_time_and_retire_discards_rest():
    """1-A: 한 번에 15건을 받아도 각 메시지는 자기 시각의 gate를 지난 뒤에만 나가고, 제외한 차량의 남은 대기 메시지는 버린다."""
    from services.control.operation_runtime import operation_queue_budget
    job=SimpleNamespace(stop_requested=False,pause_requested=False)
    pool=FakePool(2,job)
    starts={f"v{i:06d}":i*500 for i in range(6)}
    count=40
    clock={"now":0};result={"simulation_time_ms":0};pages=[]
    def gate(due=None):  # 가짜 시계: 요청한 시각까지 시간이 흐른 것으로 본다
        if due is not None and due>clock["now"]:clock["now"]=due
        result["simulation_time_ms"]=clock["now"];return True
    def trips(v):yield dict(trip_key=v,start_ms=starts[v],end_ms=starts[v]+count*2000,observed_start_ms=starts[v],observed_end_ms=starts[v]+count*2000)
    def generate(v,key,offset,session=None,limit=1):
        pages.append((v,limit));base=starts[v]
        messages=[dict(ty=4,ts=base+i*2000,pld={}) for i in range(offset,min(count,offset+limit))]
        return dict(status="generated_local_only",messages=messages,has_more=offset+len(messages)<count,
                    trip=dict(ty=3,ts=base+count*2000,pld={}),synthetic_trip=False)
    def batch(requests,session):return [generate(v,k,o,limit=l) for v,k,o,l in requests]
    data=dict(execution_profile="operations",page_messages=15,assignments=[dict(vehicle_id=v) for v in starts],
        trip_provider=trips,generate=generate,generate_batch=batch,config=dict(interval_ms=2000),
        measurement_start_ms=0,realtime=True,**operation_queue_budget(len(starts),2))
    queue=BoundedSchedule(data,pool,gate,result)
    rows=[]
    try:
        for ts,v,message,synthetic in queue:
            rows.append((ts,v,clock["now"]))
            if v=="v000005" and ts==starts[v]:queue.retire(v)  # 첫 메시지 직후 제외: 남은 14건은 나가지 않는다
    finally:queue.close();pool.close()
    assert all(now>=ts for ts,_,now in rows)                   # 시각보다 먼저 나간 메시지 0건
    assert [(ts,v) for ts,v,_ in rows]==sorted((ts,v) for ts,v,_ in rows)
    assert [ts for ts,v,_ in rows if v=="v000005"]==[starts["v000005"]]
    assert len(rows)==5*(count+1)+1
    assert all(limit==15 for _,limit in pages)
    assert len([1 for v,_ in pages if v=="v000000"])==4         # 40건: 15+15+10, 종료 Trip 1회(1건씩이면 41회)


@pytest.mark.parametrize("lead",[None,10000])
def test_first_page_lead_and_batched_first_page_callback(lead):
    """C: 새 운행 첫 페이지는 송신 lead ms 전(기본 2초)에 요청한다. A: 같은 시각에 출발하는 차량들의 첫 페이지는
    한 묶음으로 받아 on_first_pages를 한 번 부르고, 이는 각 차량의 첫 메시지보다 먼저다."""
    job=SimpleNamespace(stop_requested=False,pause_requested=False)
    pool=FakePool(1,job)
    starts={"v000000":20000,"v000001":20000,"v000002":50000}
    clock={"now":0};result={"simulation_time_ms":0};requests=[];events=[]
    def gate(due=None):
        if due is not None and due>clock["now"]:clock["now"]=due
        result["simulation_time_ms"]=clock["now"];return True
    def trips(v):yield dict(trip_key=v+"-t",start_ms=starts[v],end_ms=starts[v]+10000,observed_start_ms=starts[v],observed_end_ms=starts[v]+10000)
    def generate(v,key,offset,session=None,limit=1):
        requests.append((v,offset,clock["now"]));base=starts[v]
        messages=[dict(ty=4,ts=base+i*2000,pld={}) for i in range(offset,min(5,offset+limit))]
        return dict(status="generated_local_only",messages=messages,has_more=offset+len(messages)<5,trip=dict(ty=3,ts=base+10000,pld={}),synthetic_trip=False)
    def batch(reqs,session):return [generate(v,k,o,limit=l) for v,k,o,l in reqs]
    data=dict(execution_profile="operations",page_messages=15,assignments=[dict(vehicle_id=v) for v in starts],
        trip_provider=trips,generate=generate,generate_batch=batch,config=dict(interval_ms=2000),measurement_start_ms=0,realtime=True,
        on_first_pages=lambda pairs:events.append(("first",clock["now"],sorted(pairs))),generation_queue_messages=200,generation_queue_bytes=4194304)
    if lead is not None:data["prefetch_ms"]=lead
    queue=BoundedSchedule(data,pool,gate,result)
    try:
        for ts,v,message,_ in queue:events.append(("send",clock["now"],v,ts))
    finally:queue.close();pool.close()
    expected=2000 if lead is None else lead
    firsts={v:t for v,o,t in requests if o==0}
    assert firsts=={v:max(0,starts[v]-expected) for v in starts}   # 첫 페이지 요청 시각 = 출발 - lead
    calls=[e for e in events if e[0]=="first"]
    assert [c[2] for c in calls]==[[("v000000","v000000-t"),("v000001","v000001-t")],[("v000002","v000002-t")]]
    for v in starts:                                                # 기록 호출이 그 차량의 첫 송신보다 먼저
        first_call=next(i for i,e in enumerate(events) if e[0]=="first" and any(p[0]==v for p in e[2]))
        first_send=next(i for i,e in enumerate(events) if e[0]=="send" and e[2]==v)
        assert first_call<first_send
    assert all(e[1]>=e[3] for e in events if e[0]=="send")         # 시각 전 송신 없음
