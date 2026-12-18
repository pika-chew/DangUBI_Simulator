"""시각순 처리와 고정 Worker 배정을 유지하는 건수·UTF-8 바이트 한정 대기열."""
from collections import deque
from concurrent.futures import wait, FIRST_COMPLETED
import heapq
import json
import time
from services.control.generation_pool import owner_for
from services.control.generation_session import GenerationFailure


class PageSession:
    def __init__(self,session,byte_limit):self.session,self.byte_limit=session,byte_limit
    def page(self,payload,timeout=15):return self.session.page(payload,timeout,byte_limit=self.byte_limit)
    def batch(self,payloads):return self.session.batch(payloads,byte_limit=self.byte_limit)
    def worker_digest(self,worker):return self.session.worker_digest(worker)
    def prepare_trip(self,*args):return self.session.prepare_trip(*args)
    def record_metric(self,name,value):self.session.record_metric(name,value)


def interval_boundaries(rows):
    """같은 차량의 맞닿은 운행은 연결 구간 하나로 합친다. 다음 행 하나만 보관한다."""
    rows=iter(rows);row=next(rows,None)
    while row is not None:
        start,end=row["observed_start_ms"],row["observed_end_ms"]
        yield start,0
        row=next(rows,None)
        while row is not None and row["observed_start_ms"]<=end:
            end=max(end,row["observed_end_ms"]);row=next(rows,None)
        yield end,2


class BoundedSchedule:
    def __init__(self,data,pool,gate,result,include_boundaries=False,on_account=None):
        self.data,self.pool,self.gate,self.result=data,pool,gate,result
        self.due_offset=data.get("due_offset",lambda ts:ts-data["measurement_start_ms"])
        self.include_boundaries=include_boundaries;self.on_account=on_account
        self.boundaries=[];self.boundary_streams={}
        count=len(data["assignments"]);workers=len(pool.sessions)
        self.byte_cap=data.get("generation_queue_bytes",8*1024*1024)
        self.count_cap=data.get("generation_queue_messages",2000)
        self.sequential=data.get("execution_profile")=="operations" or data.get("sequential", False)
        # 운영 경로는 모든 차량의 응답 공간을 미리 예약하지 않는다.
        # 같은 시각의 차량 수가 큐보다 많아도 뒤 시각의 페이지가 큐를 점유하지 않게 한다.
        self.frame=min(1048576,self.byte_cap//max(1,2*(workers+1))) if self.sequential else max(16384,min(1048576,self.byte_cap//max(1,count+2*workers+1)))
        self.batched=bool(self.sequential and data.get("generate_batch"))
        # 순차 경로의 페이지 크기: 기본 1건, 상시 운영은 page_messages(차량 한 대의 다음 N건)를 한 번에 받는다.
        # 받은 메시지는 차량 대기열에 두고 각 메시지 시각에 gate를 통과할 때 한 건씩 내보낸다.
        self.limit=max(1,int(data.get("page_messages",1))) if self.sequential else max(1,min(100,self.count_cap//max(1,count+workers+1)-1))
        if self.frame<16384 or self.limit<1:raise GenerationFailure("대기열 예산이 차량·Worker 수에 비해 작습니다.")
        # 실시간 선요청 시간: 다음 메시지 시각보다 이만큼 먼저 Worker에 요청한다(기본 2초).
        # 이어지는 운행은 대기열이 빈 직후(다음 메시지 2초 전 이내)에 요청하므로 사실상 새 운행 첫 페이지에만 영향이 있다.
        self.lead=max(0,int(data.get("prefetch_ms",2000)))
        # 새 운행 첫 페이지를 받은 뒤 호출: [(차량, trip_key)]. 상시 운영은 운행 시작 기록을 묶어 남긴다.
        self.on_first_pages=data.get("on_first_pages")
        self.on_trip_start=data.get("on_trip_start")
        self.closed=False
        self.states={};self.busy={};self.inflight={};self.heads=[];self.ready=[[] for _ in pool.sessions]
        self.owner_counts=[0 for _ in pool.sessions]
        self.queued_bytes=0;self.queued_count=0;self.consuming_bytes=0;self.consuming_count=0
        self.stats={"max_messages":self.count_cap,"max_bytes":self.byte_cap,"page_limit":self.limit,"response_byte_limit":self.frame,"peak_messages":0,"peak_bytes":0,"peak_reserved_messages":0,"peak_reserved_bytes":0,"backpressure_count":0,"emitted_messages":0}
        for a in data["assignments"]:
            v=a["vehicle_id"];s={"vehicle":v,"owner":owner_for(v,workers),"trips":iter(data["trip_provider"](v)),"queue":deque(),"future":None}
            self.advance(s);self.states[v]=s;self.owner_counts[s["owner"]]+=1
        for s in self.states.values():self.track(s)
        for v in self.states:
            if include_boundaries:
                stream=iter(interval_boundaries(data["trip_provider"](v)))
                self.boundary_streams[v]=stream
                boundary=next(stream,None)
                if boundary is not None:heapq.heappush(self.boundaries,(*boundary,v))
        self.assignments=[{"vehicle_id":v,"worker_index":s["owner"]} for v,s in sorted(self.states.items())]
    def add(self,v):
        """상시 운영: 실행 중 차량을 더한다. 기존 차량의 Worker 배정과 순서는 바뀌지 않는다."""
        if v in self.states:raise GenerationFailure("이미 실행 중인 차량입니다.")
        s={"vehicle":v,"owner":owner_for(v,len(self.pool.sessions)),"trips":iter(self.data["trip_provider"](v)),"queue":deque(),"future":None}
        self.advance(s);self.states[v]=s;self.owner_counts[s["owner"]]+=1;self.track(s)
        self.assignments.append({"vehicle_id":v,"worker_index":s["owner"]})
    def retire(self,v):
        """상시 운영: 아직 시작하지 않은 운행과 대기 메시지를 버리고 더 운행하지 않는다."""
        s=self.states.get(v)
        if s is None or s.get("retired"):return
        s["retired"]=True
        for _,_,size in s["queue"]:self.queued_count-=1;self.queued_bytes-=size
        s["queue"].clear();s["more"]=False
        if s["future"] is None:s["trip"]=None
        self.track(s);self.account()
    def track(self,s):
        """변경된 차량의 시각순 색인만 갱신하고 오래된 항목과 색인 크기를 제한한다."""
        s["revision"]=s.get("revision",0)+1
        if s["trip"] is not None:
            item=(s["due"],s["vehicle"],s["revision"])
            heapq.heappush(self.heads,item)
            if not s["queue"] and s["future"] is None and "plan_after_ms" not in s["trip"]:heapq.heappush(self.ready[s["owner"]],item)
        if len(self.heads)>2*len(self.states)+1:
            self.heads=[(x["due"],x["vehicle"],x["revision"]) for x in self.states.values() if x["trip"] is not None]
            heapq.heapify(self.heads)
        owner=s["owner"]
        if len(self.ready[owner])>2*self.owner_counts[owner]+1:
            self.ready[owner]=[(x["due"],x["vehicle"],x["revision"]) for x in self.states.values()
                if x["owner"]==owner and x["trip"] is not None and "plan_after_ms" not in x["trip"] and not x["queue"] and x["future"] is None]
            heapq.heapify(self.ready[owner])
    def peek(self,heap,ready=False):
        while heap:
            _,v,revision=heap[0];s=self.states[v]
            if revision==s["revision"] and s["trip"] is not None and (not ready or not s["queue"] and s["future"] is None):return s
            heapq.heappop(heap)
        return None
    def advance(self,s):
        s["trip"]=None if s.get("retired") else next(s["trips"],None);s["offset"]=0;s["more"]=True
        s["started"]=False
        if s["trip"]:
            t=s["trip"];interval=t.get("interval_ms",self.data["config"]["interval_ms"])
            if "plan_after_ms" in t:
                s["due"]=t["plan_after_ms"]
                return
            seq=max(0,(t["observed_start_ms"]-t["start_ms"]+interval-1)//interval)
            s["due"]=min(t["start_ms"]+seq*interval,t["observed_end_ms"])
    def account(self):
        count=self.queued_count+self.consuming_count+self.inflight_pages()*(self.limit+1)
        size=self.queued_bytes+self.consuming_bytes+len(self.busy)*self.frame*2
        if count>self.count_cap or size>self.byte_cap:raise GenerationFailure("생성 대기열 예산을 초과했습니다.")
        self.stats.update(queued_messages=self.queued_count,queued_bytes=self.queued_bytes,reserved_messages=count,reserved_bytes=size)
        for key,value in [("peak_messages",self.queued_count),("peak_bytes",self.queued_bytes),("peak_reserved_messages",count),("peak_reserved_bytes",size)]:self.stats[key]=max(self.stats[key],value)
        if self.on_account:self.on_account()
    def inflight_pages(self):
        return sum(len(v) if isinstance(v,list) else 1 for v in self.inflight.values())
    def prepare(self,s,session):
        wrapped=PageSession(session,self.frame)
        if isinstance(s,list):
            if self.pool.cancelled.is_set() or self.pool.job.stop_requested:raise GenerationFailure("생성 풀을 중단했습니다.")
            out=self.data["generate_batch"]([(x["vehicle"],x["trip"]["trip_key"],x["offset"],self.limit) for x in s],wrapped)
            if len(out)!=len(s):raise GenerationFailure("생성 묶음 수가 다릅니다.")
            for i,value in enumerate(out):
                if value["status"]=="preparing":out[i]=self.prepare(s[i],session)
            return out
        previous=-1
        for _ in range(100):
            while self.pool.job.pause_requested and not self.pool.cancelled.is_set() and not self.pool.job.stop_requested:time.sleep(.01)
            if self.pool.cancelled.is_set() or self.pool.job.stop_requested:raise GenerationFailure("생성 풀을 중단했습니다.")
            out=self.data["generate"](s["vehicle"],s["trip"]["trip_key"],s["offset"],session=wrapped,limit=self.limit)
            if out["status"]!="preparing":return out
            completed=out["restoration"]["completed_preceding_trips"]
            if completed<=previous:raise GenerationFailure("실행 중간 상태 복원이 진행되지 않습니다.")
            previous=completed
        raise GenerationFailure("실행 중간 상태 복원 상한을 초과했습니다.")
    def accept(self,s,out):
        if s.get("retired"):
            s["more"]=False;s["trip"]=None;self.track(s);self.account();return
        items=[(m,False) for m in out["messages"]]
        deferred=bool(self.sequential and not out["has_more"] and out.get("trip") and items and out["trip"]["ts"]>items[-1][0]["ts"])
        if not out["has_more"] and out.get("trip") and not deferred:items.append((out["trip"],out["synthetic_trip"]))
        used=0
        for m,synthetic in items:
            size=len(json.dumps(m,separators=(",",":"),ensure_ascii=False).encode())
            s["queue"].append((m,synthetic,size));used+=size
        if used>self.frame or len(items)>self.limit+1:raise GenerationFailure("생성 응답이 예약 예산을 초과했습니다.")
        self.queued_bytes+=used;self.queued_count+=len(items);s["more"]=bool(out["has_more"] or deferred);s["offset"]+=len(out["messages"])
        s["next_due"]=out["trip"]["ts"] if deferred else None
        if s["queue"]:s["due"]=s["queue"][0][0]["ts"]
        elif s["more"]:raise GenerationFailure("빈 페이지가 계속된다고 응답했습니다.")
        else:self.advance(s)
        self.track(s)
        self.account()

    def __iter__(self):
        while self.boundaries or self.peek(self.heads) is not None:
            if not self.gate():return
            for owner,s in list(self.inflight.items()):
                states=s if isinstance(s,list) else [s]
                f=states[0]["future"]
                if f is None or not f.done():continue
                out=f.result();self.pool.release(f);del self.busy[owner];del self.inflight[owner]
                outputs=out if isinstance(s,list) else [out]
                firsts=[(x["vehicle"],x["trip"]["trip_key"]) for x in states if x["offset"]==0 and x["trip"] is not None and not x.get("retired")]
                for state,value in zip(states,outputs):
                    state["future"]=None
                    self.accept(state,value)
                self.account()
                if firsts and self.on_first_pages:self.on_first_pages([(v,k) for v,k in firsts if not self.states[v].get("retired")])
                del out,outputs,f
            head=self.peek(self.heads)
            candidates=sorted((s for owner,heap in enumerate(self.ready) if owner not in self.busy and (s:=self.peek(heap,True)) is not None),key=lambda s:(s["due"],s["vehicle"]))
            for s in candidates:
                if self.data["realtime"] and self.due_offset(s["due"])>self.result.get("simulation_time_ms",0)+self.lead:continue
                # 최악 응답의 원문과 디코딩 객체를 위한 바이트 credit을 먼저 예약한다.
                # 가장 이른 미준비 차량을 위한 응답 공간을 남겨 순서 대기 교착을 막는다.
                reserve=0 if s is head else 1
                if self.queued_bytes+self.consuming_bytes+(len(self.busy)+1+reserve)*self.frame*2>self.byte_cap or self.queued_count+self.consuming_count+(self.inflight_pages()+1+reserve)*(self.limit+1)>self.count_cap:
                    self.stats["backpressure_count"]+=1;continue
                owner=s["owner"]
                batch=[s];heapq.heappop(self.ready[owner])
                if self.batched:
                    per=self.limit+1  # 페이지 하나가 예약하는 최대 건수(메시지 limit건+종료 Trip)
                    slots=min(32,self.frame//16384,(self.count_cap-self.queued_count-self.consuming_count-(reserve+self.inflight_pages())*per)//per)
                    while len(batch)<slots:
                        other=self.peek(self.ready[owner],True)
                        if other is None or other["due"]!=s["due"]:break
                        heapq.heappop(self.ready[owner]);batch.append(other)
                target=batch if self.batched else s
                future=self.pool.submit(owner,lambda session,target=target:self.prepare(target,session))
                for item in batch:item["future"]=future
                self.inflight[owner]=target;self.busy[owner]=time.monotonic();self.account()
            if self.boundaries and (head is None or self.boundaries[0]<(head["due"],1,head["vehicle"])):
                timestamp,priority,vehicle=self.boundaries[0]
                due=self.due_offset(timestamp)
                wake=due
                if self.data["realtime"]:
                    now=self.result.get("simulation_time_ms",0)
                    if self.busy:wake=min(wake,now+50)
                    for s in candidates:
                        preparation=self.due_offset(s["due"])-self.lead
                        if not s["queue"] and s["future"] is None and now<preparation<due:wake=min(wake,preparation)
                if not self.gate(wake):return
                if wake<due:continue
                heapq.heappop(self.boundaries)
                boundary=next(self.boundary_streams[vehicle],None)
                if boundary is not None:heapq.heappush(self.boundaries,(*boundary,vehicle))
                yield timestamp,priority,vehicle,None,False
                continue
            if head is None:break
            s=head
            if "plan_after_ms" in s["trip"]:
                if not self.gate(self.due_offset(s["due"])):return
                self.advance(s)
                self.track(s)
            elif s["queue"]:
                message,synthetic,size=s["queue"][0]
                if not self.gate(self.due_offset(message["ts"])):return
                if not s["started"]:
                    if self.on_trip_start and not self.on_trip_start(s["vehicle"],s["trip"]):
                        for _,_,queued_size in s["queue"]:
                            self.queued_count-=1;self.queued_bytes-=queued_size
                        s["queue"].clear()
                        s.update(offset=0,more=True,due=s["trip"]["start_ms"],next_due=None)
                        self.track(s);self.account()
                        continue
                    s["started"]=True
                s["queue"].popleft();self.queued_count-=1;self.queued_bytes-=size;self.stats["emitted_messages"]+=1;self.consuming_bytes=size;self.consuming_count=1;self.account()
                if s["queue"]:s["due"]=s["queue"][0][0]["ts"]
                elif not s["more"]:self.advance(s)
                else:s["due"]=s.get("next_due") or message["ts"]+s["trip"].get("interval_ms",self.data["config"]["interval_ms"])
                self.track(s)
                if self.include_boundaries:yield message["ts"],1,s["vehicle"],message,synthetic
                else:yield message["ts"],s["vehicle"],message,synthetic
                self.consuming_bytes=0;self.consuming_count=0;self.account()
                del message
            elif not self.busy:
                if self.data["realtime"]:
                    if not self.gate(max(0,self.due_offset(s["due"])-self.lead)):return
                else:raise GenerationFailure("생성 대기열이 진행되지 않습니다.")
            else:
                if any(time.monotonic()-started>30 for started in self.busy.values()):raise GenerationFailure("생성 Worker 작업 제한시간을 초과했습니다.")
                wait([(s[0] if isinstance(s,list) else s)["future"] for s in self.inflight.values()],timeout=.005,return_when=FIRST_COMPLETED)

    def close(self):
        if self.closed:return
        self.closed=True
        self.stats["discarded_queued_messages"]=self.queued_count
        self.stats["discarded_queued_bytes"]=self.queued_bytes
        self.stats["cancelled_page_requests"]=self.inflight_pages()
        self.stats["cancelled_batch_requests"]=len(self.busy) if self.batched else 0
        for s in self.states.values():s["queue"].clear();s["future"]=None
        self.boundaries.clear();self.boundary_streams.clear()
        self.heads.clear()
        for heap in self.ready:heap.clear()
        self.inflight.clear();self.busy.clear();self.queued_bytes=0;self.queued_count=0;self.consuming_bytes=0;self.consuming_count=0;self.account()
