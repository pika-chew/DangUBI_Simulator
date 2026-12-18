import {memo,useCallback,useEffect,useState,type ReactNode} from "react";
import {InfoHint} from "./InfoHint";
import {api,type Message} from "./SimulationTools";
import {OperationVehicleView} from "./OperationVehicleView";
import {FocusEditor,FocusReportView} from "./FocusEditor";
import type {FocusReport} from "./trafficFocus";
import {currentOperationSchedule,defaultOperationSettings,defaultRegister,eventLabels,formatKST,kstDay,legacyOperationSchedule,operationState,patternLabels,recoveryDiff,registerIssues,settingIssues,settingLabels,stopExplanation,
  type OperationSettings,type OperationStatus,type RegisterInput} from "./operationsView";

type Vehicle={id:number;vin?:string|null;vin_masked:string;pseudonym:string|null;status:string;status_label:string;pattern:string;anomaly_eligible:boolean;registered_at:string};
type VehiclePage={total:number;offset:number;limit:number;vehicles:Vehicle[]};
type OperationEvent={id:number;at:string;kind:string;detail:Record<string,unknown>};
const statusFilters:[string,string][]=[["","전체"],["pending_pseudonym","가명 대기"],["ready","대기"],["driving","운행"],["removing","정리 중"],["cleanup_hold","정리 보류"],["removed","제외"]];
const filterNotes:Record<string,string>={
  pending_pseudonym:"Vault 가명 VIN 발급이 필요한 차량입니다.",
  ready:"운영에 편입할 수 있는 차량입니다.",
  driving:"이번 운영에 편입된 차량입니다. 일정상 주차 중인 차량도 포함합니다.",
  removing:"제외 요청을 받아 진행 중인 운행의 종료 확인을 기다리는 차량입니다.",
  cleanup_hold:"마지막 운행을 마무리하지 못한 차량입니다. 재시도하거나 손실을 기록한 뒤 제외할 수 있습니다.",
  removed:"운영에서 제외된 차량입니다. 상시 운영 중지 후 재편입하거나, 운행 이력이 없는 차량을 영구 삭제할 수 있습니다.",
};

/** 상시 운영: 차량 명부(VIN·가명 VIN)와 연속 운행·전송을 관리한다. */
const gib=(bytes:number)=>`${(bytes/1024**3).toFixed(1)}GiB`;

type RecentTransmissions={fetched_at_ms:number;messages:{topic:string;message:string}[]};

const RecentTransmissionsPanel=memo(function RecentTransmissionsPanel() {
  const [snapshot,setSnapshot]=useState<{at:number;rows:{topic:string;body:string;label:string}[]}|null>(null);
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState("");

  async function refresh(){
    setLoading(true);
    setError("");
    try{
      const response=await api<RecentTransmissions>("/api/operations/recent-transmissions");
      const rows=response.messages.map(({topic,message})=>{
        const body=JSON.parse(message) as {ty:number;published?:number};
        const kind=body.ty===3?"Trip":"Microtrip";
        return {topic,body:JSON.stringify(body,null,2),label:`${kind} · 발행 시각 ${formatKST(body.published)}`};
      });
      setSnapshot({at:response.fetched_at_ms,rows});
    }catch(e){setError(e instanceof Error?e.message:"최근 전송 조회 실패");}
    finally{setLoading(false);}
  }

  return <details>
    <summary>최근 전송 확인 · 최대 10건</summary>
    <div className="schedule-actions">
      <button type="button" disabled={loading} onClick={()=>void refresh()}>{loading?"조회 중…":"새로고침"}</button>
      <span className="note" role="status">{snapshot?`조회 시각 ${formatKST(snapshot.at)} KST`:"새로고침을 누르면 PUBACK을 받은 메시지가 최신순으로 표시됩니다."}</span>
    </div>
    {error&&<p className="error" role="alert">{error}</p>}
    {snapshot?.rows.length===0&&<p className="note">확인된 MQTT 메시지가 없습니다.</p>}
    {snapshot?.rows.map((row,index)=><details key={`${row.topic}:${index}`} open={index===0}>
      <summary>{row.label}</summary>
      <p className="note">토픽 <code>{row.topic}</code></p>
      <pre className="sample-json">{row.body}</pre>
    </details>)}
  </details>;
});

export function OperationsPanel({onActivity,renderMessages}:{onActivity:(text:string)=>void;renderMessages:(messages:Message[],vehicle:string,offset?:number)=>ReactNode}) {
  const [status,setStatus]=useState<OperationStatus|null>(null);
  const [settings,setSettings]=useState<OperationSettings>(defaultOperationSettings);
  const [settingsLoaded,setSettingsLoaded]=useState(false);
  const [register,setRegister]=useState<RegisterInput>(defaultRegister);
  const [filter,setFilter]=useState(""),[offset,setOffset]=useState(0);
  const [page,setPage]=useState<VehiclePage|null>(null);
  const [selected,setSelected]=useState<number[]>([]);
  const [events,setEvents]=useState<OperationEvent[]>([]);
  const [confirmMqtt,setConfirmMqtt]=useState(false),[confirmRemove,setConfirmRemove]=useState(false),[confirmForce,setConfirmForce]=useState(false);
  const [resetOpen,setResetOpen]=useState(false);
  const [resetDate,setResetDate]=useState(()=>kstDay(Date.now())),[resetText,setResetText]=useState("");
  const [busy,setBusy]=useState(false),[error,setError]=useState(""),[notice,setNotice]=useState("");
  const [inspect,setInspect]=useState<{id:number;token:number}|null>(null);
  const [previewDay,setPreviewDay]=useState(()=>kstDay(Date.now())),[focusPreview,setFocusPreview]=useState<FocusReport|null>(null);

  const loadStatus=useCallback(async()=>{const s=await api<OperationStatus>("/api/operations/status");setStatus(s);return s;},[]);
  const loadVehicles=useCallback(async()=>{
    const query=new URLSearchParams({offset:String(offset),limit:"100"});if(filter)query.set("status",filter);
    setPage(await api<VehiclePage>("/api/operations/vehicles?"+query));
  },[filter,offset]);
  const loadEvents=useCallback(async()=>setEvents((await api<{events:OperationEvent[]}>("/api/operations/events?limit=30")).events),[]);
  const reload=useCallback(async()=>{try{await Promise.all([loadStatus(),loadVehicles(),loadEvents()]);}catch(e){setError(e instanceof Error?e.message:"상시 운영 조회 실패");}},[loadStatus,loadVehicles,loadEvents]);

  useEffect(()=>{void reload();},[reload]);
  useEffect(()=>{
    if(!status)return;
    if(!settingsLoaded){
      const queued=status.running?status.focus_schedule?.filter(item=>item.pending).at(-1):undefined;
      const schedule=status.running?status.settings_schedule?.at(-1):undefined;
      if(status.settings)setSettings({...defaultOperationSettings,...status.settings,...schedule?.settings,...(queued?{traffic_focus:queued.traffic_focus}:{}),
        schedule_version:status.running?status.settings.schedule_version??legacyOperationSchedule:currentOperationSchedule});
      setSettingsLoaded(true);
    }
    if(!status.running&&!status.recovery)
      setSettings(value=>value.schedule_version===currentOperationSchedule?value:{...value,schedule_version:currentOperationSchedule});
  },[status,settingsLoaded]);
  useEffect(()=>{
    if(!status?.running)return;
    const timer=setInterval(()=>{void loadStatus().then(s=>{if(!s.running)void reload();}).catch(()=>{});},2000);
    return()=>clearInterval(timer);
  },[status?.running,loadStatus,reload]);

  async function act(label:string,call:()=>Promise<unknown>,done?:string){
    setBusy(true);setError("");setNotice("");
    try{await call();if(done){setNotice(done);onActivity(done);}await reload();}
    catch(e){setError(e instanceof Error?e.message:label+" 실패");}
    finally{setBusy(false);}
  }
  const registry=status?.registry;
  const remaining=registry?registry.max_active-registry.active:0;
  const regIssues=registerIssues(register,remaining);
  const setIssues=settingIssues(settings);
  const basicIssues=settingIssues({...settings,traffic_focus:null});
  const previewBlock=!previewDay?"미리볼 날짜를 선택하세요."
    :setIssues.length>basicIssues.length?"위에 표시된 시간대 입력을 수정하면 미리볼 수 있습니다."
    :basicIssues[0];
  const recovery=status&&!status.running?status.recovery??null:null;
  const recoveryIssues=recovery?recoveryDiff(settings,recovery.settings):[];
  const running=!!status?.running;
  const change=status?.pending_settings??null;
  const waiting=change?.state==="waiting"||change?.state==="starting";
  const canReset=!!status&&!running&&status.state==="stopped"&&!waiting;
  const currentSettings:OperationSettings={...defaultOperationSettings,schedule_version:legacyOperationSchedule,...status?.settings};
  const queuedSchedule=status?.settings_schedule?.at(-1);
  const desiredSettings={...currentSettings,...queuedSchedule?.settings};
  const restartKeys=["transport","client_count","duration_cap_days","vehicle_count","generation_workers","schedule_version"] as const;
  const restartChanges=restartKeys.filter(key=>settings[key]!==currentSettings[key]).map(key=>settingLabels[key]);
  const restartChanged=restartChanges.length>0;
  const liveChanged=running&&recoveryDiff(settings,desiredSettings).some(name=>
    name!==settingLabels.traffic_focus&&!restartKeys.some(key=>name===settingLabels[key]));
  const liveSettings={...settings,transport:currentSettings.transport,client_count:currentSettings.client_count,
    duration_cap_days:currentSettings.duration_cap_days,vehicle_count:currentSettings.vehicle_count,
    generation_workers:currentSettings.generation_workers,schedule_version:currentSettings.schedule_version};
  const queuedFocus=status?.focus_schedule?.filter(item=>item.pending)??[];
  const lastQueuedFocus=queuedFocus.at(-1);
  const focusChanged=running&&status?.settings&&recoveryDiff(settings,{
    ...settings,traffic_focus:lastQueuedFocus?lastQueuedFocus.traffic_focus:status.settings.traffic_focus,
  }).length>0;
  const focusNow=status?.live?.focus??null;
  const live=status?.live?.result;
  const totals=status?.totals?.[status?.settings?.transport??settings.transport];
  const recoveredCount=totals?totals.legacy_trips+totals.legacy_microtrips:0;
  const pending=registry?.status.pending_pseudonym?.count??0;
  const holds=page?.vehicles.filter(v=>selected.includes(v.id)&&v.status==="cleanup_hold").map(v=>v.id)??[];
  const excluded=filter==="removed"?page?.vehicles.filter(v=>selected.includes(v.id)&&v.status==="removed").map(v=>v.id)??[]:[];
  function changeExcluded(remove:boolean) {
    if(remove&&!window.confirm(`선택한 제외 차량 ${excluded.length}대를 영구 삭제하시겠습니까? 삭제 후 복구할 수 없습니다.`))return;
    const label=remove?"차량 영구 삭제":"차량 재편입";
    void act(label,async()=>{
      await api(`/api/operations/vehicles/${remove?"delete":"reinstate"}`,{ids:excluded,confirm:remove});
      setSelected([]);setOffset(0);
    },`${label} · ${excluded.length.toLocaleString()}대`);
  }
  const num=(value:number,set:(n:number)=>void,min:number,max:number,step=1)=><input type="number" min={min} max={max} step={step} value={value} onChange={e=>set(Number(e.target.value))}/>;
  const pct=(value:number,set:(n:number)=>void)=><input type="number" min={0} max={100} value={Math.round(value*100)} onChange={e=>set(Number(e.target.value)/100)}/>;

  return <div className="operations">
    {error&&<div className="error" role="alert">{error}<button aria-label="오류 닫기" onClick={()=>setError("")}>×</button></div>}
    {notice&&<p className="context-note" role="status">{notice}</p>}

    <section className="card"><div className="panel-heading"><div><h2>운영 상태</h2><p className="note">{operationState(status)}{status?.live?.recovering?" · 확인 지점부터 복구 중":""}</p></div>
      <div className="schedule-actions">
        {running
          ?<button className="primary" disabled={busy||waiting||!restartChanged||basicIssues.length>0||!!status?.live?.stopping||(settings.transport==="mqtt"&&!confirmMqtt)} onClick={()=>void act("설정 적용",()=>api("/api/operations/settings/apply",{settings:{...settings,traffic_focus:currentSettings.traffic_focus},confirm_mqtt:confirmMqtt}),"설정 변경 요청 · 진행 중 운행을 마치면 새 설정으로 자동 시작합니다")}>설정 적용(자동 재시작)</button>
          :<button className="primary" disabled={busy||!status||waiting||setIssues.length>0||recoveryIssues.length>0||(recovery!==null&&!recovery.settings)||(settings.transport==="mqtt"&&!confirmMqtt)} onClick={()=>void act("운영 시작",()=>api("/api/operations/start",{settings,confirm_mqtt:confirmMqtt}),"상시 운영 시작")}>운영 시작</button>}
        <button disabled={busy||!running||status?.state==="stopping"||status?.state==="pausing"} onClick={()=>void act("운영 시각 제어",()=>api(status?.state==="paused"?"/api/operations/resume":"/api/operations/pause",{}))}>{status?.state==="paused"?"운영 재개":"일시중지"}</button>
        <button disabled={busy||!running||!!status?.live?.stopping} onClick={()=>void act("정상 중단",()=>api("/api/operations/stop",{force:false}),"정상 중단 요청 · 진행 중 운행을 마치고 멈춥니다")}>정상 중단</button>
        {!confirmForce?<button disabled={busy||!running} onClick={()=>setConfirmForce(true)}>강제 중단</button>
          :<span className="confirm-inline">진행 중 운행을 끊고 멈춥니다. 다음 시작 때 확인 지점부터 이어 보냅니다.<button disabled={busy} onClick={()=>{setConfirmForce(false);void act("강제 중단",()=>api("/api/operations/stop",{force:true}),"강제 중단 · 다음 시작 때 복구");}}>강제 중단 확인</button><button onClick={()=>setConfirmForce(false)}>취소</button></span>}
      </div></div>
      {canReset&&<details className="schedule-advanced operation-reset" open={resetOpen} onToggle={e=>setResetOpen(e.currentTarget.open)}>
        <summary>운영 초기화</summary>
        {resetOpen&&<div className="delete-review">
          <p>상시 운영의 진행 위치, 복구 대기, 운행 이력과 운영 이벤트를 삭제합니다. 차량 명부, VIN과 설정은 보존합니다. 제외 처리 중인 차량은 제외 상태로 정리합니다.</p>
          <p>이미 외부로 보낸 데이터는 수신 측에 남습니다. 같은 날짜로 다시 운영하면 데이터가 중복 수신될 수 있습니다.</p>
          <div className="schedule-actions">
            <label>새 운영 시작일 (KST)<input type="date" min="1970-01-01" max="2099-12-31" value={resetDate} onChange={e=>setResetDate(e.target.value)}/></label>
            <label>확인 문구 <strong>운영 초기화</strong><input value={resetText} onChange={e=>setResetText(e.target.value)} autoComplete="off"/></label>
            <button type="button" disabled={busy||!resetDate||resetText!=="운영 초기화"} onClick={()=>void act("운영 초기화",async()=>{
              await api("/api/operations/reset",{start_date:resetDate,confirmation:resetText});
              setResetOpen(false);setResetText("");setConfirmMqtt(false);setFocusPreview(null);setInspect(null);setSelected([]);
            },"운영 초기화 완료 · 설정을 확인하고 운영 시작을 누르세요.")}>기록 삭제 및 초기화</button>
          </div>
        </div>}
      </details>}
      {change&&<div className="context-note" role="status"><b>{change.state==="blocked"?"설정 변경 · 자동 재시작 안 함":"설정 변경 대기 · 자동 재시작"}</b>
        <p>바뀐 항목: {change.changed.join(", ")}. {change.state==="blocked"?change.reason:change.state==="starting"?"새 설정으로 시작하고 있습니다.":`진행 중 운행${status?.live?.driving_now?` ${status.live.driving_now.toLocaleString()}대`:""}을 마치면 새 설정으로 자동 시작합니다. 멈춘 가상 시각에서 이어 갑니다.`}</p>
        {change.state!=="starting"&&<button disabled={busy} onClick={()=>void act("설정 변경 취소",()=>api("/api/operations/settings/cancel",{}),change.state==="blocked"?"설정 변경 대기를 정리했습니다":"자동 재시작 취소 · 정상 중단 후 멈춘 상태로 둡니다")}>{change.state==="blocked"?"대기 정리":"자동 재시작 취소"}</button>}</div>}
      {running&&!change&&restartChanged&&<p className="context-note">재시작이 필요한 변경 · {restartChanges.join(", ")}</p>}
      {stopExplanation(status)&&<p className="context-note">{stopExplanation(status)}</p>}
      {recovery&&<div className="context-note" role="status"><b>복구 대기 운행 {recovery.trips.toLocaleString()}건</b>
        <p>비정상 종료(강제 중단·오류·서버 종료) 때 보내던 운행입니다. 각 운행에 기록된 주기와 이상 이벤트 설정으로 확인된 메시지 다음부터 이어 보냅니다.</p>
        {!recovery.settings?<p>당시 설정 기록이 없어 이어 보낼 수 없습니다.</p>
          :recoveryIssues.length?<p>현재 입력이 당시 설정과 다릅니다: {recoveryIssues.join(", ")}. <button disabled={busy} onClick={()=>{setSettings({...defaultOperationSettings,schedule_version:legacyOperationSchedule,...recovery.settings!});setConfirmMqtt(false);}}>당시 설정 불러오기</button></p>
          :<p>현재 입력으로 복구를 시작할 수 있습니다.</p>}</div>}
      {status?.window_end_ms!=null&&<p className="note">가상 운영 종료 예정 · {formatKST(status.window_end_ms)} KST</p>}
      {running&&status?.live?.stopping&&<p className="context-note" role="status">
        {status.live.stop_estimate_ms!=null
          ?<>마지막 운행 종료 예상 · <b>{formatKST(status.live.stop_estimate_ms)} KST</b> · 남은 운행 {status.live.driving_now??0}대 · 이후 전송 확인 및 연결 정리</>
          :(status.live.driving_now??0)>0
            ?<>남은 운행 {status.live.driving_now}대 · 예정 운행 시각 이후의 전송 처리 대기 중</>
            :"남은 운행 0대 · 마지막 확인 및 연결 정리 중"}
      </p>}
      {status?.reset_start_ms!=null&&<p className="context-note">다음 운영 시작일 · {kstDay(status.reset_start_ms)} KST</p>}
      <div className="metric-grid">
        <div><span>운영 차량</span><b>{(status?.live?.vehicles??registry?.status.driving?.count??0).toLocaleString()}</b></div>
        <div><span>가상 시각 <InfoHint label="가상 시각" text="메시지 ts의 기준입니다. 처음 시작 때 그날 첫 출발 시각에서 시작해 1배속으로 흐르므로 실제 시각보다 늦을 수 있습니다. 일시중지 동안 멈추고 재개하면 이어서 흐릅니다."/></span><b>{formatKST(status?.live?.virtual_now_ms??status?.virtual_checkpoint_ms)}</b></div>
        <div><span>생성</span><b>{(live?.processed_messages??0).toLocaleString()}</b></div>
        <div><span>확인 <InfoHint label="확인" text="MQTT는 PUBACK(브로커 수신 확인), 송신 없는 생성은 생성 완료 기준입니다. 후속 저장 성공이 아닙니다."/></span><b>{(live?.confirmed_messages??0).toLocaleString()}</b></div>
        <div><span>Trip / Microtrip</span><b>{(live?.trip_count??0).toLocaleString()} / {(live?.microtrip_count??0).toLocaleString()}</b></div>
        <div><span>복구 운행</span><b>{(live?.recovered_trips??0).toLocaleString()}</b></div>
        {running&&<div><span>지금 운행 중</span><b>{(status?.live?.driving_now??0).toLocaleString()}대</b></div>}
        {running&&status?.live?.memory&&<div><span>메모리 <InfoHint label="메모리" text="제어 서버와 생성 Worker의 실제 사용 메모리 합계입니다. 5초마다 갱신합니다. 경고선을 넘으면 운영 기록에 남깁니다. 컨테이너 메모리 한도가 더 작으면 상한을 그에 맞춰 줄입니다." range={`상한 ${gib(status.live.memory.limit_bytes)}${status.live.memory.limit_source==="container"?"(컨테이너 한도 기준)":""} · 경고 ${gib(status.live.memory.warn_bytes)}`}/></span><b>{gib(status.live.memory.rss_bytes)}</b></div>}
      </div>
      {totals&&<section className="context-note" aria-label="운영 누적">
        <b>운영 누적 · {(status?.settings?.transport??settings.transport)==="mqtt"?"MQTT":"송신 없는 생성"}</b>
        <p>생성 {(totals.generated+recoveredCount).toLocaleString()}건 · 확인 {(totals.confirmed+recoveredCount).toLocaleString()}건 · Trip {(totals.trips+totals.legacy_trips).toLocaleString()}건 · Microtrip {(totals.microtrips+totals.legacy_microtrips).toLocaleString()}건</p>
        <p className="note">위 카드는 이번 실행 집계입니다. 누적은 약 5초마다 저장합니다.</p>
        {(recoveredCount>0||totals.legacy_excluded>0)&&<p className="note">이전 완료 운행에서 복원한 {recoveredCount.toLocaleString()}건을 포함합니다. 이전 생성·확인 기록은 완료 운행 기준 추정입니다.{totals.legacy_excluded>0?` 복원에서 빠진 이전 운행 ${totals.legacy_excluded.toLocaleString()}건.`:""}</p>}
      </section>}
      {focusNow&&<p className="context-note" role="status">집중 시간대 {focusNow.start}~{focusNow.end} · 목표 {focusNow.target_percent}% · 계획({focusNow.target_metric==="peak_10m"?"10분 피크":"구간 평균"}) {focusNow.window_planned_percent}% · 계획(현재 10분) {focusNow.planned_percent.toFixed(1)}% · <b>실제 운행 {focusNow.actual_percent}%</b> <InfoHint label="집중 시간대 비교" text="계획은 날짜별로 고정된 조정 일정의 동시 운행 비율, 실제 운행은 지금 운행 중인 차량 비율입니다."/></p>}
      {status?.live?.memory?.warning&&<p className="context-note" role="alert">메모리 경고 · {gib(status.live.memory.rss_bytes)} 사용 중(경고선 {gib(status.live.memory.warn_bytes)}, 상한 {gib(status.live.memory.limit_bytes)}). 운영 차량 수나 생성 Worker 수를 줄이거나 집중 시간대 목표를 낮추세요.</p>}
      {status?.live?.mqtt&&<p className="note">MQTT · 접속 {status.live.mqtt.connected_clients??0} · 현재 연결 {status.live.mqtt.active_clients??0} · 발행 {status.live.mqtt.publish_attempts??0} · PUBACK {status.live.mqtt.puback_count??0} · 미확인 {status.live.mqtt.unconfirmed_messages??0}</p>}
      <RecentTransmissionsPanel/>
    </section>

    <section className="card"><div className="panel-heading"><h2>운영 설정</h2><InfoHint label="운영 설정" text="일정, Microtrip 주기, 이상 이벤트는 MQTT 연결을 유지하며 적용할 수 있습니다. Client 수 등 실행 구성을 바꾸면 진행 중 운행을 마친 뒤 자동으로 재시작합니다."/></div>
      <fieldset disabled={busy||waiting} className="schedule-fieldset"><div className="fields">
        <label><span className="label-line">전송 방식 <InfoHint label="전송 방식" text="송신 없는 생성은 외부로 보내지 않습니다. 실제 MQTT는 서버 운영 프로필이 필요합니다. 실제 전송에는 Vault 가명 VIN을 사용합니다."/></span><select value={settings.transport} onChange={e=>{setSettings({...settings,transport:e.target.value as OperationSettings["transport"]});setConfirmMqtt(false);}}><option value="dry_run">송신 없는 생성</option><option value="mqtt">실제 MQTT 송신</option></select></label>
        <label><span className="label-line">Microtrip 주기 (초)</span>{num(settings.interval_ms/1000,n=>setSettings({...settings,interval_ms:Math.round(n*1000)}),1,60)}</label>
        <label><span className="label-line">Client 수 <InfoHint label="Client 수" text="연결 풀 크기입니다. 차량은 차량 수가 가장 적은 Client에 배정합니다." range="1~25,000 · 서버 상한 별도"/></span>{num(settings.client_count,n=>setSettings({...settings,client_count:n}),1,25000)}</label>
        <label><span className="label-line">가상 운영 기간 (일) <InfoHint label="가상 운영 기간" text="새 운영 기간을 정할 때 적용합니다. 기존 기간이 남아 있는 상태에서 재시작하면 표시된 종료 예정 시각까지 이어집니다." range="1~30일 · 기본 7일"/></span>{num(settings.duration_cap_days,n=>setSettings({...settings,duration_cap_days:n}),1,30)}</label>
        <label><span className="label-line">운영 차량 수 <InfoHint label="운영 차량 수" text="저장된 차량 명부에서 등록 순서로 선택합니다. 비워 두면 준비된 차량을 최대 20,000대까지 사용합니다." range="1~20,000대"/></span><input type="number" min={1} max={20000} placeholder="최대 20,000대" value={settings.vehicle_count??""} onChange={e=>setSettings({...settings,vehicle_count:e.target.value===""?null:Number(e.target.value)})}/></label>
        <label><span className="label-line">하루 미운행 확률 (%) <InfoHint label="하루 미운행 확률" text="무중단 적용 시 일정 배정을 시작하지 않은 다음 가상 날짜부터 반영합니다."/></span>{pct(settings.day_off_probability,n=>setSettings({...settings,day_off_probability:n}))}</label>
        <label><span className="label-line">주말 운행 참여 확률 (%)</span>{pct(settings.weekend_activity_probability,n=>setSettings({...settings,weekend_activity_probability:n}))}</label>
      </div>
      <details className="schedule-advanced"><summary>고급 운영 설정</summary><div className="fields">
        <label><span className="label-line">날짜별 편차 (±%)</span>{num(settings.daily_variation_percent,n=>setSettings({...settings,daily_variation_percent:n}),0,50)}</label>
        <label><span className="label-line">출발 편차 (±분)</span>{num(settings.departure_jitter_minutes,n=>setSettings({...settings,departure_jitter_minutes:n}),0,120)}</label>
        <label><span className="label-line">이상 이벤트 후보 빈도 (회/운행 1시간)</span>{num(settings.anomaly_events_per_hour,n=>setSettings({...settings,anomaly_events_per_hour:n}),0,60,.1)}</label>
        <label><span className="label-line">이상 이벤트 강도</span><select value={settings.anomaly_intensity} onChange={e=>setSettings({...settings,anomaly_intensity:e.target.value as OperationSettings["anomaly_intensity"]})}><option value="low">낮음</option><option value="medium">보통</option><option value="high">높음</option></select></label>
        <label><span className="label-line">생성 Worker</span><select value={settings.generation_workers} onChange={e=>setSettings({...settings,generation_workers:Number(e.target.value)})}><option value={1}>1개</option><option value={2}>2개</option><option value={4}>4개</option></select></label>
      </div></details>
      {running&&<div className="focus-preview-controls">
        <button type="button" disabled={busy||waiting||!liveChanged||basicIssues.length>0||!!status?.live?.stopping}
          onClick={()=>void act("운영 설정 무중단 적용",async()=>{
            const result=await api<{effective_date:string|null}>("/api/operations/settings/live",
              {settings:{...liveSettings,traffic_focus:lastQueuedFocus?lastQueuedFocus.traffic_focus:currentSettings.traffic_focus}});
            setNotice(result.effective_date?`일정 변경 예약 · 가상 날짜 ${result.effective_date}부터 적용`:"변경된 생성 설정을 새 Trip부터 적용합니다.");
          })}>설정 무중단 적용</button>
        <p className="note">일정은 배정 전인 다음 가상 날짜부터, Microtrip 주기와 이상 이벤트는 새 Trip부터 적용합니다.</p>
        {queuedSchedule&&<p className="context-note">일정 변경 예약 · 가상 날짜 {queuedSchedule.date}부터 적용</p>}
      </div>}
      <details className="schedule-advanced" open={!!settings.traffic_focus||queuedFocus.length>0}><summary>운행 집중 시간대</summary>
        <FocusEditor value={settings.traffic_focus} onChange={next=>{setSettings({...settings,traffic_focus:next});setFocusPreview(null);}}/>
        {settings.traffic_focus&&<div className="focus-preview-controls">
          <p className="note">선택한 날짜의 기본 일정과 집중 적용 후 예상 운행량을 비교합니다. 운영을 시작하거나 전송하지 않습니다.</p>
          <div className="schedule-actions">
            <label>미리보기 날짜 (KST)<input type="date" value={previewDay} onChange={e=>{setPreviewDay(e.target.value);setFocusPreview(null);}}/></label>
            <button type="button" disabled={busy||!!previewBlock} aria-describedby={previewBlock?"operation-focus-preview-block":undefined} onClick={()=>void act("집중 미리보기",async()=>setFocusPreview(await api<FocusReport>("/api/operations/focus/preview",{settings,date:previewDay})))}>집중 미리보기</button>
          </div>
          {previewBlock&&<p className="note" id="operation-focus-preview-block">{previewBlock}</p>}
        </div>}
        {focusPreview&&<><p className="note">{focusPreview.date} · 현재 명부에서 운영에 넣을 {focusPreview.vehicles.toLocaleString()}대 기준 예상입니다. 실제 운영은 그 날짜를 처음 쓸 때의 운영 차량으로 정하고 고정합니다.</p><FocusReportView report={focusPreview}/></>}
        {running&&<div className="focus-preview-controls">
          <button type="button" disabled={busy||waiting||!focusChanged||setIssues.length>basicIssues.length||!!status?.live?.stopping}
            onClick={()=>void act("집중 설정 예약",async()=>{
              const result=await api<{effective_date:string}>("/api/operations/focus/apply",{traffic_focus:settings.traffic_focus??null});
              setNotice(`집중 설정 예약 · 가상 날짜 ${result.effective_date}부터 적용`);
            })}>집중 설정 예약</button>
          <p className="note">집중 설정은 이미 계산된 운행 이후 적용 가능한 가상 날짜부터 반영합니다. 현재 운영과 연결은 이어집니다.</p>
          {queuedFocus.map(item=><p className="context-note" key={item.date}>가상 날짜 {item.date}부터 {item.traffic_focus?"집중 설정 변경":"기본 일정 사용"}</p>)}
        </div>}
      </details>
      {basicIssues.length>0&&<ul className="note">{basicIssues.map(i=><li key={i}>{i}</li>)}</ul>}
      {settings.transport==="mqtt"&&<label className="schedule-check"><input type="checkbox" checked={confirmMqtt} onChange={e=>setConfirmMqtt(e.target.checked)}/>설정된 브로커로 실제 전송하는 데 동의합니다.</label>}
      </fieldset>
    </section>

    <section className="card"><div className="panel-heading"><div><h2>차량 명부</h2><p className="note">{registry?`${registry.active.toLocaleString()} / ${registry.max_active.toLocaleString()}대 · 이상 이벤트 대상 ${registry.anomaly_eligible.toLocaleString()}대 · VIN 일련번호 잔여 ${registry.serial_remaining.toLocaleString()}`:"조회 중"}</p></div></div>
      {registry&&!registry.provider_allows_real_transport&&<p className="context-note">Vault 연결 설정을 확인하세요. 가명 VIN을 받기 전에는 차량이 가명 대기 상태로 남습니다.</p>}
      {registry&&<div className="metric-grid">
        {Object.entries(registry.patterns).map(([k,v])=><div key={k}><span>{patternLabels[k]??k}</span><b>{v.count.toLocaleString()}대 · {v.percent}%</b></div>)}
        {statusFilters.slice(1).map(([k,label])=><div key={k}><span>{label}</span><b>{(registry.status[k]?.count??0).toLocaleString()}</b></div>)}
      </div>}
      <p className="note">삭제로 어긋난 비율은 그대로 표시합니다. 차량을 추가하면 기존 차량은 바꾸지 않고 새 차량을 목표 비율에 모자란 패턴부터 배정합니다.</p>
      <details className="schedule-advanced" open><summary>차량 등록</summary>
        <fieldset disabled={busy} className="schedule-fieldset"><div className="fields">
          <label><span className="label-line">등록 대수</span>{num(register.count,n=>setRegister({...register,count:n}),1,25000)}</label>
          {(Object.keys(register.pattern_mix) as (keyof RegisterInput["pattern_mix"])[]).map(k=><label key={k}><span className="label-line">{patternLabels[k]} 목표 (%)</span>{num(register.pattern_mix[k],n=>setRegister({...register,pattern_mix:{...register.pattern_mix,[k]:n}}),0,100)}</label>)}
          {(Object.entries({urban:"도심",highway:"고속도로",congested:"정체",mixed:"혼합"}) as [keyof RegisterInput["road_mix"],string][]).map(([k,t])=><label key={k}><span className="label-line">{t} 도로 비중 (%)</span>{num(register.road_mix[k],n=>setRegister({...register,road_mix:{...register.road_mix,[k]:n}}),0,100)}</label>)}
          <label><span className="label-line">이상 이벤트 대상 (%)</span>{num(register.anomaly_vehicle_percent,n=>setRegister({...register,anomaly_vehicle_percent:n}),0,100,.1)}</label>
          <label><span className="label-line">최소 운행 시간 (분/회)</span>{num(register.trip_min_minutes,n=>setRegister({...register,trip_min_minutes:n}),2,240)}</label>
          <label><span className="label-line">최대 운행 시간 (분/회)</span>{num(register.trip_max_minutes,n=>setRegister({...register,trip_max_minutes:n}),2,240)}</label>
        </div>
        {regIssues.length>0&&<ul className="note">{regIssues.map(i=><li key={i}>{i}</li>)}</ul>}
        <div className="schedule-actions"><button className="primary" disabled={regIssues.length>0} onClick={()=>void act("차량 등록",()=>api("/api/operations/vehicles",register),`차량 ${register.count.toLocaleString()}대 등록 · 가상 VIN 생성·가명 발급`)}>VIN 생성·등록</button>
          <button disabled={!pending} onClick={()=>void act("가명 재발급",()=>api("/api/operations/pseudonyms/retry",{}),"가명 발급 재시도")}>가명 대기 {pending.toLocaleString()}대 재발급</button></div>
        </fieldset>
      </details>
    </section>

    <section className="card"><div className="panel-heading"><h2>차량 목록</h2><InfoHint label="차량 목록" text="VIN(시뮬레이터 합성 VIN)은 17자리 전체를 표시합니다. 가명 VIN은 Vault에서 발급받은 값입니다."/></div>
      <div className="record-filters" role="group" aria-label="차량 상태">{statusFilters.map(([k,label])=><button key={k} aria-pressed={filter===k} onClick={()=>{setFilter(k);setOffset(0);setSelected([]);}}>{label}</button>)}</div>
      {filterNotes[filter]&&<p className="note">{filterNotes[filter]}</p>}
      <div className="table-scroll"><table><thead><tr><th><span className="sr-only">선택</span></th><th>번호</th><th>VIN</th><th>가명 VIN</th><th>상태</th><th>생활패턴</th><th>이상 이벤트</th><th>등록</th><th><span className="sr-only">운행 조회</span></th></tr></thead>
        <tbody>{page?.vehicles.map(v=><tr key={v.id}><td><input type="checkbox" aria-label={`차량 ${v.id} 선택`} disabled={v.status==="removed"&&(filter!=="removed"||!canReset)} checked={selected.includes(v.id)} onChange={e=>setSelected(old=>e.target.checked?[...old,v.id]:old.filter(x=>x!==v.id))}/></td><td>{v.id}</td><td><code>{v.vin??v.vin_masked}</code></td><td><code>{v.pseudonym??"—"}</code></td><td>{v.status_label}</td><td>{patternLabels[v.pattern]??v.pattern}</td><td>{v.anomaly_eligible?"대상":"—"}</td><td>{formatKST(Date.parse(v.registered_at))}</td><td><button onClick={()=>setInspect({id:v.id,token:Date.now()})}>운행 조회</button></td></tr>)}</tbody></table>
        {page&&!page.vehicles.length&&<p className="empty-state small">표시할 차량이 없습니다.</p>}</div>
      {page&&<div className="schedule-actions"><button disabled={offset===0} onClick={()=>setOffset(o=>Math.max(0,o-100))}>이전</button><span className="note">{page.total?`${offset+1}~${Math.min(page.total,offset+100)} / ${page.total.toLocaleString()}대`:"0대"}</span><button disabled={offset+100>=page.total} onClick={()=>setOffset(o=>o+100)}>다음</button></div>}
      <div className="schedule-actions">
        {filter==="removed"&&<>
          <button disabled={!canReset||!excluded.length||busy} onClick={()=>changeExcluded(false)}>선택 {excluded.length}대 재편입</button>
          <button disabled={!canReset||!excluded.length||busy} onClick={()=>changeExcluded(true)}>선택 {excluded.length}대 영구 삭제</button>
        </>}
        {filter!=="removed"&&(!confirmRemove?<button disabled={!selected.length||busy} onClick={()=>setConfirmRemove(true)}>선택 {selected.length}대 제외</button>
          :<span className="confirm-inline">운행 중인 차량은 운행을 마치고 전송 확인 후 제외합니다. VIN 일련번호는 재사용하지 않습니다.<button onClick={()=>{setConfirmRemove(false);void act("차량 제외",()=>api("/api/operations/vehicles/remove",{ids:selected,confirm:true}),`차량 ${selected.length}대 제외 요청`).then(()=>setSelected([]));}}>제외 확인</button><button onClick={()=>setConfirmRemove(false)}>취소</button></span>)}
        {holds.length>0&&<><button disabled={busy} onClick={()=>void act("보류 재시도",()=>api("/api/operations/vehicles/hold",{ids:holds,action:"retry"}),`정리 보류 ${holds.length}대 재시도 · 다음 운영 시작 때 마무리`)}>정리 보류 재시도</button>
          <button disabled={busy} onClick={()=>void act("손실 기록 후 제외",()=>api("/api/operations/vehicles/hold",{ids:holds,action:"drop"}),`정리 보류 ${holds.length}대 손실 기록 후 제외`)}>손실 기록 후 제외</button></>}
      </div>
    </section>

    <OperationVehicleView request={inspect} renderMessages={renderMessages} onActivity={onActivity}/>

    <section className="card"><div className="panel-heading"><h2>운영 기록</h2><button onClick={()=>void reload()}>새로고침</button></div>
      {events.length?<ul className="operation-events">{events.map(e=><li key={e.id}><time>{formatKST(Date.parse(e.at))}</time><b>{eventLabels[e.kind]??e.kind}</b><span>{describe(e)}</span></li>)}</ul>:<p className="empty-state small">아직 운영 기록이 없습니다.</p>}
    </section>
  </div>;
}

function describe(e:OperationEvent):string {
  const d=e.detail;
  if(e.kind==="operation_reset")return `새 시작일 ${kstDay(Number(d.start_ms))} KST${d.excluded?` · 제외 확정 ${d.excluded}대`:""}`;
  if(e.kind==="start")return `${d.transport==="mqtt"?"MQTT":"송신 없는 생성"}${d.recovering?" · 확인 지점부터 복구":""}`;
  if(e.kind==="stopping"||e.kind==="graceful_stop")return String(d.reason??"");
  if(e.kind==="abnormal_stop")return `${d.error??"강제 중단"}${d.cleanup_hold?` · 정리 보류 ${d.cleanup_hold}대`:""}`;
  if(e.kind==="live_settings_applied"){
    const changed=Array.isArray(d.changed)?d.changed.join(", "):"";
    return d.effective_date?`${changed} · 일정 적용일 ${d.effective_date}`:`${changed} · 새 Trip부터`;
  }
  if(e.kind==="recover_trip"||e.kind==="removed"||e.kind==="cleanup_loss")return `차량 ${d.vehicle_id}`;
  return "";
}
