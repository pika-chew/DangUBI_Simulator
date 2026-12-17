import {useState} from "react";
import {InfoHint} from "./InfoHint";
import {binLabel,defaultFocusWindow,focusIssues,metricLabels,minuteOf,shapeLabels,TOLERANCE_PERCENT,weekdayNames,
  type FocusReport,type FocusWindow,type TrafficFocus} from "./trafficFocus";

/** 운행 집중 시간대 입력. 상시 운영·시험 실행 공용. */
export function FocusEditor({value,onChange,disabled}:{value:TrafficFocus|null|undefined;onChange:(next:TrafficFocus|null)=>void;disabled?:boolean}) {
  const windows=value?.windows??[];
  const issues=focusIssues(value);
  const patch=(i:number,next:Partial<FocusWindow>)=>onChange({windows:windows.map((w,n)=>n===i?{...w,...next}:w)});
  const dayGroups=[["평일",[1,2,3,4,5]],["주말",[6,7]],["매일",[1,2,3,4,5,6,7]]] as const;
  return <div className="focus-editor">
    <div className="focus-control">
      <label className="schedule-check"><input type="checkbox" disabled={disabled} checked={!!value} onChange={e=>onChange(e.target.checked?{windows:[defaultFocusWindow()]}:null)}/> 운행 집중 시간대 사용</label>
      <InfoHint label="운행 집중 시간대" text="차량별 출발 시간을 조정해 선택한 시간대에 운행이 겹치도록 합니다." range={`시간대 1~3개 · 04:00~24:00 · 10분~4시간 · 목표 1~100% · 허용 ±${TOLERANCE_PERCENT}%p`}/>
      <span className="note">{value?`${windows.length} / 3개 설정됨`:"기본 일정 사용 중"}</span>
    </div>
    {windows.map((w,i)=><fieldset key={i} className="focus-window" disabled={disabled}>
      <legend>시간대 {i+1}</legend>
      <div className="focus-window-grid">
        <div className="focus-window-group">
          <b>시간 범위 (KST)</b>
          <div className="focus-window-fields">
            <label>시작<input type="time" step={60} value={w.start} onChange={e=>patch(i,{start:e.target.value})}/></label>
            <label>종료{w.end==="24:00"?<input readOnly value="24:00"/>:<input type="time" step={60} value={w.end} onChange={e=>patch(i,{end:e.target.value})}/>}</label>
          </div>
          <label className="schedule-check"><input type="checkbox" checked={w.end==="24:00"} onChange={e=>patch(i,{end:e.target.checked?"24:00":"23:59"})}/>자정까지 (24:00)</label>
        </div>
        <div className="focus-window-group">
          <b>운행 분포</b>
          <div className="focus-window-fields">
            <label><span className="label-line">목표 동시 운행 (%) <InfoHint label="목표 동시 운행" text="전체 운영 차량 중 동시에 운행하는 차량의 목표 비율입니다." range="1~100%"/></span>
              <input type="number" min={1} max={100} value={w.target_percent} onChange={e=>patch(i,{target_percent:Number(e.target.value)})}/></label>
            <label><span className="label-line">형태 <InfoHint label="형태" text="봉우리형은 구간 가운데에 몰리고, 평탄형은 구간 내내 고르게 분포합니다."/></span>
              <select value={w.shape} onChange={e=>patch(i,{shape:e.target.value as FocusWindow["shape"]})}>{Object.entries(shapeLabels).map(([k,t])=><option key={k} value={k}>{t}</option>)}</select></label>
          </div>
          <label><span className="label-line">목표 기준 <InfoHint label="목표 기준" text="구간 평균은 전체 시간대를, 10분 피크는 가장 붐비는 연속 10분의 평균을 기준으로 합니다."/></span>
            <select value={w.target_metric??"average"} onChange={e=>patch(i,{target_metric:e.target.value as FocusWindow["target_metric"]})}>
              <option value="average">구간 평균</option><option value="peak_10m">10분 피크</option>
            </select>
          </label>
          <div className="focus-control"><label className="schedule-check"><input type="checkbox" checked={w.allow_idle_trips??false}
            onChange={e=>patch(i,{allow_idle_trips:e.target.checked})}/>미운행 차량도 참여</label>
            <InfoHint label="미운행 차량도 참여" text="그날 쉬는 차량에 운행을 한 건씩 추가해 목표에 가까워지도록 합니다."/></div>
        </div>
      </div>
      <div className="focus-days">
        <div className="focus-days-heading"><b>적용 요일</b><div className="focus-day-presets" role="group" aria-label={`시간대 ${i+1} 요일 빠른 선택`}>
          {dayGroups.map(([label,days])=><button type="button" key={label} aria-pressed={days.length===w.weekdays.length&&days.every(d=>w.weekdays.includes(d))}
            onClick={()=>patch(i,{weekdays:[...days]})}>{label}</button>)}
        </div></div>
        <div className="schedule-weekdays" role="group" aria-label={`시간대 ${i+1} 적용 요일`}>{weekdayNames.map((name,d)=><label key={name}><input type="checkbox" checked={w.weekdays.includes(d+1)}
          onChange={e=>patch(i,{weekdays:e.target.checked?[...w.weekdays,d+1].sort((a,b)=>a-b):w.weekdays.filter(x=>x!==d+1)})}/>{name}</label>)}</div>
      </div>
      <div className="focus-window-actions"><button type="button" onClick={()=>onChange(windows.length>1?{windows:windows.filter((_,n)=>n!==i)}:null)}>시간대 {i+1} 삭제</button></div>
    </fieldset>)}
    {value&&<div className="focus-window-actions"><button type="button" disabled={disabled||windows.length>=3} onClick={()=>onChange({windows:[...windows,defaultFocusWindow(windows)]})}>시간대 추가</button></div>}
    {issues.length>0&&<ul className="note">{issues.map(x=><li key={x}>{x}</li>)}</ul>}
  </div>;
}

/** 집중 결과 보고: 시간대별 표 + 10분 단위 동시 운행 비교 그래프(기본 vs 집중 적용). */
export function FocusReportView({report}:{report:FocusReport}) {
  return <div className="focus-report">
    <div className="table-scroll"><table><thead><tr><th>시간대</th><th>목표</th><th>기본 일정</th><th>예상 동시 운행</th><th>가능 최대</th><th>예상 10분 피크</th><th>10분 피크 최대</th><th>판정</th></tr></thead>
      <tbody>{report.windows.map(w=><tr key={w.index}><td>{w.start}~{w.end} · {shapeLabels[w.shape]??w.shape}</td><td>{metricLabels[w.target_metric??"average"]} {w.target_percent}%</td><td>{w.baseline_percent}%</td><td><b>{w.planned_percent}%</b></td>
        <td>{w.maximum_percent}%</td><td>{w.planned_peak_percent==null?"—":`${w.planned_peak_percent}%`}</td><td>{w.maximum_peak_percent==null?"—":`${w.maximum_peak_percent}%`}</td>
        <td>{w.within_tolerance?`달성(±${TOLERANCE_PERCENT}%p)`:"목표 범위 밖"}{w.reasons.length>0&&<ul className="note">{w.reasons.map(r=><li key={r}>{r}</li>)}</ul>}</td></tr>)}</tbody></table></div>
    <p className="note">가능 최대는 현재 운행 길이와 배정 규칙에서 계산한 추정치입니다. 그래프는 정각 기준 10분 칸으로 표시합니다.</p>
    {report.bins&&<FocusChart report={report}/>}
  </div>;
}

function FocusChart({report}:{report:FocusReport}) {
  const bins=report.bins!;
  const [hover,setHover]=useState<number|null>(null);
  const first=24,last=144; // 04:00~24:00
  const max=Math.max(10,...bins.adjusted.slice(first),...bins.baseline.slice(first),...report.windows.map(w=>w.target_percent));
  const top=Math.ceil(max/10)*10;
  const x=(i:number)=>60+(i-first)/(last-first)*880, y=(v:number)=>190-v/top*160;
  const line=(values:number[])=>values.slice(first).map((v,k)=>`${x(first+k+.5).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  const ticks=[0,top/2,top];
  return <div className="focus-chart">
    <div className="focus-legend" aria-hidden="true"><span><i className="swatch baseline"/>기본 일정</span><span><i className="swatch adjusted"/>집중 적용(계획)</span><span><i className="swatch window"/>집중 시간대</span></div>
    <svg viewBox="0 0 1000 230" role="img" aria-label={`${report.date} 10분 단위 동시 운행 비율 · 기본 일정과 집중 적용 비교`}
      onPointerMove={e=>{const r=e.currentTarget.getBoundingClientRect();const px=(e.clientX-r.left)/r.width*1000;setHover(Math.max(first,Math.min(last-1,Math.floor(first+(px-60)/880*(last-first)))));}}
      onPointerLeave={()=>setHover(null)}>
      {report.windows.map(w=>{const a=minuteOf(w.start)/10,b=minuteOf(w.end)/10;return <g key={w.index}>
        <rect className="focus-band" x={x(a)} y={30} width={x(b)-x(a)} height={160}/>
        <line className="focus-target" x1={x(a)} x2={x(b)} y1={y(w.target_percent)} y2={y(w.target_percent)}/>
        <text className="focus-label" x={x(b)+6} y={y(w.target_percent)+4}>목표 {w.target_percent}%</text></g>;})}
      {ticks.map(t=><g key={t}><line className="focus-grid" x1={60} x2={940} y1={y(t)} y2={y(t)}/><text x={52} y={y(t)+5} textAnchor="end">{t}%</text></g>)}
      {[24,48,72,96,120,143].map(i=><text key={i} x={x(i)} y={212} textAnchor="middle">{binLabel(i===143?144:i).replace("24:00","24:00")}</text>)}
      <polyline className="focus-line baseline" points={line(bins.baseline)}/>
      <polyline className="focus-line adjusted" points={line(bins.adjusted)}/>
      {hover!==null&&<g pointerEvents="none"><line className="focus-cursor" x1={x(hover+.5)} x2={x(hover+.5)} y1={30} y2={190}/>
        <circle className="focus-dot baseline" cx={x(hover+.5)} cy={y(bins.baseline[hover])} r={4}/><circle className="focus-dot adjusted" cx={x(hover+.5)} cy={y(bins.adjusted[hover])} r={4}/></g>}
    </svg>
    <p className="timeline-readout" role="status" aria-live="off">{hover!==null?<><b>{binLabel(hover)}~{binLabel(hover+1)}</b> · 기본 {bins.baseline[hover].toFixed(1)}% · 집중 적용 {bins.adjusted[hover].toFixed(1)}%</>:"그래프 위에 마우스를 올리면 10분 칸의 동시 운행 비율을 확인할 수 있습니다."}</p>
    <details><summary>10분 단위 표 보기 (04:00~24:00)</summary><div className="table-scroll"><table><thead><tr><th>시각 (KST)</th><th>기본 일정 (%)</th><th>집중 적용 (%)</th></tr></thead>
      <tbody>{bins.adjusted.slice(first).map((v,k)=><tr key={k}><td>{binLabel(first+k)}~{binLabel(first+k+1)}</td><td>{bins.baseline[first+k].toFixed(1)}</td><td>{v.toFixed(1)}</td></tr>)}</tbody></table></div></details>
  </div>;
}

/** 시험 일정의 날짜별 집중 결과(날짜 선택). */
export function FocusDays({reports}:{reports:FocusReport[]}) {
  const [day,setDay]=useState(reports[0]?.date??"");
  const report=reports.find(r=>r.date===day)??reports[0];
  if(!report)return null;
  return <details className="schedule-advanced" open><summary>운행 집중 시간대 결과</summary>
    <label>날짜<select value={report.date} onChange={e=>setDay(e.target.value)}>{reports.map(r=><option key={r.date} value={r.date}>{r.date}{r.windows.length?"":" · 적용 요일 아님"}</option>)}</select></label>
    {report.windows.length?<FocusReportView report={report}/>:<p className="note">이 날짜는 적용 요일이 아니라 기본 일정을 그대로 씁니다.</p>}
    <p className="note">일정 전체 {report.vehicles.toLocaleString()}대 기준 계획값입니다.</p>
  </details>;
}
