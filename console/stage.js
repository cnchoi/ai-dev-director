'use strict';
/* TRINITY stage HUD. Reads the same read-only endpoints as the workshop (/ops/activity, /status, /chat/messages,
   /ops/replay) and turns them into one model that both the DOM panels and the WebGL scene are painted from.
   Live and replay build the same model, so a replay shows exactly what the live view would have shown. */
(function(){
const $=id=>document.getElementById(id);
const AI={ANTHROPIC:{name:'Claude',rgb:[1,.54,.36],css:'#ff8a5c'},OPENAI:{name:'Codex',rgb:[.24,.95,.75],css:'#3df2c0'},GOOGLE:{name:'Antigravity',rgb:[.42,.65,1],css:'#6aa5ff'}};
const ROLES=['HEAD','BUILDER','REVIEWER'];
const ROLE_KO={HEAD:'HEAD · 지휘',BUILDER:'BUILDER · 구현',REVIEWER:'REVIEWER · 검수'};
const DEFAULT_ASSIGN={HEAD:'ANTHROPIC',BUILDER:'GOOGLE',REVIEWER:'OPENAI'};
const PIPE=['PLANNING','BUILDING','VERIFYING','REVIEWING','DECIDING'];
const PHASE={
  IDLE:{word:'대기',sub:'세 AI가 지시를 기다립니다',core:.18},
  BETWEEN:{word:'준비',sub:'다음 AI 호출을 준비합니다',core:.42},
  PLANNING:{word:'계획',sub:'HEAD가 할 일을 정합니다',core:.56},
  BUILDING:{word:'구현',sub:'BUILDER가 코드를 씁니다',core:.72},
  VERIFYING:{word:'테스트',sub:'Director가 직접 실행해 확인합니다',core:1},
  REVIEWING:{word:'검수',sub:'REVIEWER가 독립적으로 살핍니다',core:.72},
  DECIDING:{word:'판단',sub:'HEAD가 통과 여부를 결정합니다',core:.86}};
const STAGE_TEXT={CHAT:'요청을 읽고 있습니다',MISSION_PLANNING:'다음 단계를 계획하고 있습니다',PLANNING:'작업 지시서를 쓰고 있습니다',ORDER_READY:'작업 지시서를 쓰고 있습니다',
  BUILDING:'코드를 작성하고 있습니다',REVIEWING:'결과물을 검수하고 있습니다',DECIDING:'통과 여부를 판단하고 있습니다'};
const SHORT={CHAT:'요청 확인 중',MISSION_PLANNING:'다음 단계 계획 중',PLANNING:'지시서 작성 중',ORDER_READY:'지시서 작성 중',BUILDING:'코드 작성 중',REVIEWING:'검수 중',DECIDING:'판단 중'};
const STATE_KO={PASS:'통과',FAIL:'실패',TIMEOUT:'시간 초과',HUMAN_REQUIRED:'확인 필요',RECOVERED:'복구 완료'};
const STEP_CLASS={PASS:'ok',RECOVERED:'ok',FAIL:'bad',TIMEOUT:'bad',HUMAN_REQUIRED:'warn'};
const MISSION_BADGE={DONE:['완료','ok'],INCOMPLETE:['예산 소진','warn'],BLOCKED:['확인 필요','warn'],FAILED:['실패','bad']};
const PULSE={ok:[.35,1,.7],bad:[1,.32,.4],warn:[1,.78,.4],done:[1,.93,.75]};

let activity=null,status=null,win=null,winAuto=true,replay=null,lastModel=null,center=null,timerBase=null;
const seenSteps=new Map(),seenFeed={event:new Set(),call:new Set()};let firstPaint=true;

function el(tag,text,cls){const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n;}
function utc(iso){return iso?new Date(iso+(/Z|[+]\d\d:\d\d$/.test(iso)?'':'Z')).getTime():0;}
function ago(ms){const s=Math.max(0,Math.floor((Date.now()-ms)/1000));return s<60?s+'초 전':s<3600?Math.floor(s/60)+'분 전':s<86400?Math.floor(s/3600)+'시간 전':Math.floor(s/86400)+'일 전';}
function clock(sec){sec=Math.max(0,Math.floor(sec));const m=Math.floor(sec/60),s=sec%60;return (m>=60?Math.floor(m/60)+':'+String(m%60).padStart(2,'0'):String(m).padStart(2,'0'))+':'+String(s).padStart(2,'0');}
function span(sec){sec=Math.round(sec||0);if(sec<60)return sec+'초';const m=Math.floor(sec/60);return m<60?m+'분':Math.floor(m/60)+'시간 '+(m%60)+'분';}
function tok(n){n=Math.round(n||0);return n>=1e8?(n/1e8).toFixed(2)+'억':n>=1e4?(n/1e4).toFixed(1)+'만':n.toLocaleString('ko-KR');}
function countTo(node,value,fmt){
  const from=node._v||0;node._v=value;if(node._raf)cancelAnimationFrame(node._raf);
  if(from===value||Math.abs(value-from)<1){node.textContent=fmt(value);return;}
  const t0=performance.now(),step=now=>{const k=Math.min(1,(now-t0)/900),e=1-Math.pow(1-k,3);node.textContent=fmt(from+(value-from)*e);if(k<1)node._raf=requestAnimationFrame(step);};
  node._raf=requestAnimationFrame(step);
}
async function getJSON(url){const r=await fetch(url,{cache:'no-store'});if(!r.ok)throw Error(url+' '+r.status);return r.json();}

// ------------------------------------------------------------------ model
const CLI={claude:'ANTHROPIC',antigravity:'GOOGLE',openai:'OPENAI'},CLI_OF={ANTHROPIC:'claude',GOOGLE:'antigravity',OPENAI:'openai'};
let roleSettings=null,roleToken=null,modelCatalog=null,modelPrefs=null,quotaData=null;
async function pollRoles(){try{const r=await getJSON('/ops/roles');roleSettings=r.roles;roleToken=r.csrf;repaint();}catch(e){/* keep the last known roles */}}
async function pollCatalog(force=false){
  try{
    const r=await getJSON('/ops/model-catalog'+(force?'?refresh=1':''));
    modelCatalog=r;
    if(r.roles)roleSettings=r.roles;
    if(r.prefs)modelPrefs=r.prefs;
    if(r.csrf)roleToken=r.csrf;
    repaint();
    return r;
  }catch(e){return modelCatalog;}
}
async function pollQuota(force=false){
  try{
    quotaData=await getJSON('/ops/quota'+(force?'?refresh=1':''));
    paintQuota();
  }catch(e){/* keep last known quota */}
}
function paintQuota(){
  const box=$('quota-rows');if(!box)return;
  if(!quotaData||!quotaData.items||!quotaData.items.length){box.replaceChildren(el('span','구독 잔여량 확인 중…','footnote'));return;}
  const frag=[];
  for(const it of quotaData.items){
    const row=el('div','','quota-row '+(it.level||'unknown'));
    const ai=AI[it.domain]||{name:it.name,css:'#8fa0bd'};
    row.style.setProperty('--c',ai.css);
    row.title=it.text+(it.note?' · '+it.note:'');
    const top=el('div','','quota-top');
    let right='알 수 없음';
    if(it.remaining_pct!=null){
      const reset=(it.windows||[]).find(w=>w.remaining_pct===it.remaining_pct&&w.resets_local);
      right=(it.upper_bound?'≤':'')+it.remaining_pct+'% 남음'+(reset?' · '+reset.resets_local:'');
    }else if(it.domain==='ANTHROPIC'){
      right='CLI 미공개';
    }
    top.append(el('b',ai.name),el('span',right));
    const bar=el('div','','quota-bar');const fill=el('i');
    fill.style.width=(it.remaining_pct!=null?Math.max(0,Math.min(100,it.remaining_pct)):0)+'%';
    bar.append(fill);row.append(top,bar);frag.push(row);
  }
  box.replaceChildren(...frag);
}
function rolePrefSummary(roleKey){
  const pref=modelPrefs&&modelPrefs[roleKey];
  if(!pref)return {text:'자체 구독 · 기본',thirdParty:false};
  const thirdParty=pref.source==='cc-switch'&&!!pref.providerId;
  let chan='자체 구독';
  if(thirdParty&&modelCatalog&&modelCatalog.providers){
    const pkey=roleSettings&&roleSettings[roleKey];
    const ch=((modelCatalog.providers[pkey]||{}).channels||[]).find(c=>c.providerId===pref.providerId);
    chan=ch?(ch.rawName||ch.name):'cc-switch';
  }
  const parts=[chan];
  if(pref.model)parts.push(pref.model);
  if(pref.effort)parts.push(pref.effort);
  return {text:parts.join(' · '),thirdParty};
}
function assignment(){
  if(roleSettings&&!isLiveNow())return {HEAD:CLI[roleSettings.head],BUILDER:CLI[roleSettings.builder],REVIEWER:CLI[roleSettings.reviewer]};
  const a={...DEFAULT_ASSIGN},prov=(status&&status.providers)||{};
  for(const [p,info] of Object.entries(prov))if(info&&ROLES.includes(info.role)&&AI[p])a[info.role]=p;
  return a;
}
function isLiveNow(){const a=activity||{};return (a.working_now||[]).length>0||(a.missions||[]).some(m=>m.live);}
async function openRoleMenu(label){
  const menu=$('role-menu'),slot=Number(label.dataset.slot),role=ROLES[slot];
  if(!roleSettings||replay){return;}
  if(!menu.hidden&&menu.dataset.slot===String(slot)){menu.hidden=true;return;}
  menu.onclick=e=>e.stopPropagation();
  menu.dataset.slot=String(slot);
  await pollCatalog(false);
  const key=role.toLowerCase();
  const curPref=(modelPrefs&&modelPrefs[key])||{source:'official',providerId:'',model:'',effort:''};
  const curDec=(modelPrefs&&modelPrefs.head_decision)||{source:'official',providerId:'',model:'',effort:''};
  let selProvider=roleSettings[key]||'claude';
  let selChannel=curPref.source==='cc-switch'&&curPref.providerId?('cc-switch:'+curPref.providerId):'official:';
  let selModel=curPref.model||'';
  let selEffort=curPref.effort||'';
  let selDecEffort=curDec.effort||'';

  function renderForm(){
    menu.replaceChildren();
    const head=el('div','','rm-head');
    head.append(el('p',ROLE_KO[role]+' 설정'));
    const refBtn=el('button','↻ 새로고침','rm-icon');refBtn.type='button';refBtn.title='cc-switch 새 모델 목록 다시 읽기';
    refBtn.onclick=async e=>{e.stopPropagation();refBtn.disabled=true;await pollCatalog(true);renderForm();};
    head.append(refBtn);
    menu.append(head);
    if(isLiveNow())menu.append(el('div','진행 중인 작업은 유지, 다음 호출부터 적용','rm-sub'));

    const pInfo=(modelCatalog&&modelCatalog.providers&&modelCatalog.providers[selProvider])||{efforts:['low','medium','high'],channels:[{source:'official',providerId:'',name:'자체 구독 (공식 로그인)',modelOptions:[{model:'',label:'구독 기본값'}]}]};

    // 1. AI engine
    const f1=el('div','','rm-field');f1.append(el('label','AI 엔진 (중복 조합 가능)'));
    const s1=document.createElement('select');
    for(const [k,name] of [['claude','Claude'],['antigravity','Antigravity (agy)'],['openai','Codex (OpenAI)']]){
      const o=document.createElement('option');o.value=k;o.textContent=name;o.selected=k===selProvider;s1.append(o);
    }
    s1.onchange=()=>{selProvider=s1.value;selChannel='official:';selModel='';selEffort='';renderForm();};
    f1.append(s1);menu.append(f1);

    // 2. Channel (official vs cc-switch)
    const channels=pInfo.channels||[];
    if(!channels.some(c=>(c.source+':'+(c.providerId||''))===selChannel))selChannel='official:';
    const f2=el('div','','rm-field');f2.append(el('label','연결 채널'));
    const s2=document.createElement('select');
    for(const ch of channels){
      const val=ch.source+':'+(ch.providerId||'');
      const o=document.createElement('option');o.value=val;o.textContent=ch.name;o.selected=val===selChannel;s2.append(o);
    }
    s2.onchange=()=>{selChannel=s2.value;selModel='';renderForm();};
    f2.append(s2);menu.append(f2);

    // 3. Model
    const activeCh=channels.find(c=>(c.source+':'+(c.providerId||''))===selChannel)||channels[0]||{modelOptions:[]};
    const mOpts=activeCh.modelOptions||[{model:'',label:'기본 모델'}];
    const f3=el('div','','rm-field');f3.append(el('label','모델 선택'));
    const s3=document.createElement('select');
    let matched=false;
    for(const mo of mOpts){
      const o=document.createElement('option');o.value=mo.model;o.textContent=mo.label;
      if(mo.model===selModel){o.selected=true;matched=true;}
      s3.append(o);
    }
    if(selModel&&!matched){
      const o=document.createElement('option');o.value=selModel;o.textContent=selModel+' (직접 지정)';o.selected=true;s3.append(o);
    }
    s3.onchange=()=>{selModel=s3.value;};
    f3.append(s3);menu.append(f3);

    // 4. Effort
    const efforts=pInfo.efforts||['low','medium','high'];
    const f4=el('div','','rm-field');f4.append(el('label','추론 강도 (Effort)'));
    const s4=document.createElement('select');
    const eo0=document.createElement('option');eo0.value='';eo0.textContent='기본값 (CLI 설정)';eo0.selected=!selEffort;s4.append(eo0);
    for(const ef of efforts){const o=document.createElement('option');o.value=ef;o.textContent=ef;o.selected=ef===selEffort;s4.append(o);}
    s4.onchange=()=>{selEffort=s4.value;};
    f4.append(s4);menu.append(f4);

    // 5. HEAD decision effort (HEAD only)
    if(key==='head'){
      const f5=el('div','','rm-field');f5.append(el('label','판정 시 추론 강도 (토큰 절약용)'));
      const s5=document.createElement('select');
      const d0=document.createElement('option');d0.value='';d0.textContent='HEAD와 동일';d0.selected=!selDecEffort;s5.append(d0);
      for(const ef of efforts){const o=document.createElement('option');o.value=ef;o.textContent=ef;o.selected=ef===selDecEffort;s5.append(o);}
      s5.onchange=()=>{selDecEffort=s5.value;};
      f5.append(s5);menu.append(f5);
    }

    // Actions
    const acts=el('div','','rm-actions');
    const cancelBtn=el('button','닫기','rm-btn');cancelBtn.type='button';cancelBtn.onclick=()=>{menu.hidden=true;};
    const saveBtn=el('button','저장','rm-btn primary');saveBtn.type='button';
    saveBtn.onclick=async()=>{
      saveBtn.disabled=true;
      const [src,pid]=selChannel.split(':',2);
      const nextRoles={...roleSettings,[key]:selProvider};
      const nextPrefs={[key]:{source:src||'official',providerId:pid||'',model:selModel,effort:selEffort}};
      if(key==='head')nextPrefs.head_decision={source:'official',providerId:'',model:'',effort:selDecEffort};
      try{
        const res=await fetch('/ops/model-prefs',{method:'POST',headers:{'Content-Type':'application/json','X-Solomon-Bridge':roleToken},body:JSON.stringify({roles:nextRoles,prefs:nextPrefs})});
        const out=await res.json();
        if(!res.ok)throw Error(out.error||'저장 실패');
        roleSettings=out.roles;modelPrefs=out.prefs;
        notice(ROLE_KO[role]+' 설정 저장됨 · '+(AI[CLI[selProvider]]||{name:selProvider}).name+' ('+(src==='cc-switch'?'cc-switch':'자체 구독')+')');
        menu.hidden=true;repaint();
      }catch(e){notice('설정 저장 실패 · '+e.message);saveBtn.disabled=false;}
    };
    acts.append(cancelBtn,saveBtn);menu.append(acts);
  }

  renderForm();
  const r=label.getBoundingClientRect(),c=$('stage-center').getBoundingClientRect();
  menu.hidden=false;
  menu.style.transform='translate('+Math.max(4,Math.min(r.left-c.left,c.width-menu.offsetWidth-4)).toFixed(0)+'px,'+(r.bottom-c.top+6+menu.offsetHeight>c.height?Math.max(4,r.top-c.top-menu.offsetHeight-6):r.bottom-c.top+6).toFixed(0)+'px)';
}
function phaseOf(working,verifying,live){
  const w=working.find(x=>x.role==='BUILDER')||working.find(x=>x.role==='REVIEWER')||working[0];
  if(w){
    if(w.role==='BUILDER')return {phase:'BUILDING',w};
    if(w.role==='REVIEWER')return {phase:'REVIEWING',w};
    return {phase:w.stage==='DECIDING'?'DECIDING':'PLANNING',w};
  }
  return {phase:verifying?'VERIFYING':live?'BETWEEN':'IDLE',w:null};
}
function liveModel(){
  const a=activity||{missions:[],working_now:[],usage:{},recent_calls:[],events:[]};
  const focus=(a.missions||[]).find(m=>m.mission_id===a.focus_mission_id)||null;
  const working=(a.working_now||[]).map(w=>({provider:w.provider,role:w.role,stage:w.stage,elapsed:w.elapsed_sec,at:Date.now()-w.elapsed_sec*1000}));
  const step=focus&&focus.steps.length?focus.steps[focus.steps.length-1]:null,ev=(a.events||[])[0];
  const verifying=!!(focus&&focus.live&&step&&ev&&ev.run_id===step.run_id&&ev.to_state==='VERIFYING'&&Date.now()-utc(ev.at)<30*60e3);
  const usage=a.usage||{};
  if(winAuto)win=usage.mission&&focus&&(focus.live||!(usage.today&&usage.today.total.calls))?'mission':(usage.today&&usage.today.total.calls?'today':(usage.mission?'mission':'all'));
  if(!usage[win])win=usage.today?'today':'all';
  const today=(usage.today&&usage.today.by_provider)||{},stats={};
  for(const p of Object.keys(AI))stats[p]=today[p]?'오늘 '+today[p].calls+'회 · '+(today[p].exact_tokens<today[p].tokens?'~':'')+tok(today[p].tokens)+' 토큰':'오늘 호출 없음';
  return {mode:'live',working,assign:assignment(),...phaseOf(working,verifying,!!(focus&&focus.live)),
    mission:focus&&{goal:focus.goal,project:focus.project,status:focus.status,live:focus.live,max:Math.max(focus.max_steps||0,focus.steps.length),
      steps:focus.steps.map(s=>({index:s.index,state:s.state,tests:s.tests})),passed:focus.passed_steps,updated:utc(focus.updated_at),id:focus.mission_id,
      deliverable:focus.deliverable,applied:focus.applied,applyState:focus.apply_state,source:focus.source,profile:focus.profile},
    usage:usage[win]||{by_role:{},by_provider:{},total:{calls:0,seconds:0,tokens:0,exact_tokens:0}},windows:{mission:!!usage.mission,today:!!usage.today,all:!!usage.all},
    calls:(a.recent_calls||[]).slice(0,6).map(c=>({key:c.at+c.role+c.provider,role:c.role,provider:c.provider,seconds:c.seconds,tokens:c.tokens,exact:c.exact,status:c.status,at:utc(c.at)})),
    events:(a.events||[]).slice(0,7).map(e=>({key:e.at+e.run_id+e.to_state,state:e.to_state,label:e.state_ko||e.to_state,sub:e.project,at:utc(e.at)})),
    stats,project:(status&&status.project_name)||(focus&&focus.project)||'—'};
}

// ------------------------------------------------------------------ painting
function actorColor(m){return m.w?AI[m.w.provider]?.css||'#fff':m.phase==='VERIFYING'?'#b9ffe2':'#9fb4d8';}
function sentence(m){
  if(m.w){const name=(AI[m.w.provider]||{name:m.w.provider}).name;return [name,'가 '+(STAGE_TEXT[m.w.stage]||(m.w.role==='BUILDER'?STAGE_TEXT.BUILDING:m.w.role==='REVIEWER'?STAGE_TEXT.REVIEWING:'생각하고 있습니다'))];}
  if(m.phase==='VERIFYING')return ['Director','가 테스트를 실행하고 있습니다'];
  if(m.phase==='BETWEEN')return ['','다음 AI 호출을 준비하고 있습니다'];
  return ['','세 AI가 지시를 기다리고 있습니다'];
}
function setSentence(node,m){const [who,rest]=sentence(m);node.replaceChildren();if(who)node.append(el('em',who));node.append(rest);}
function paintNow(m){
  document.body.dataset.phase=m.phase;
  document.documentElement.style.setProperty('--actor',actorColor(m));
  setSentence($('now-headline'),m);setSentence($('caption'),m);
  const ms=m.mission,step=ms&&ms.steps.length?ms.steps[ms.steps.length-1].index:0;
  $('now-sub').textContent=m.phase==='IDLE'?(ms?'마지막 미션 '+(MISSION_BADGE[ms.status]||[ms.status])[0]+' · '+ago(ms.updated):'아래 입력창에 지시하면 세 AI가 일을 시작합니다.')
    :(ms&&(ms.live||m.mode==='replay')?'미션 '+step+'/'+ms.max+'단계 · '+ms.project:PHASE[m.phase].sub);
  $('now-stage').textContent=m.w?ROLE_KO[m.w.role]||m.w.role:PHASE[m.phase].word;
  timerBase=m.w?{at:m.w.at,fixed:m.mode==='replay'?m.w.elapsed:null}:null;tickTimer();
  $('phase-word').textContent=PHASE[m.phase].word;$('phase-sub').textContent=PHASE[m.phase].sub;
  const at=PIPE.indexOf(m.phase);
  for(const li of $('pipeline').children){const i=PIPE.indexOf(li.dataset.stage);li.classList.toggle('on',i===at);li.classList.toggle('done',at>i&&at>=0);
    const role=li.dataset.stage==='BUILDING'?'BUILDER':li.dataset.stage==='REVIEWING'?'REVIEWER':li.dataset.stage==='VERIFYING'?null:'HEAD';
    li.style.setProperty('--c',i===at?actorColor(m):role?AI[m.assign[role]].css:'#b9ffe2');}
  const chip=$('top-live');chip.dataset.mode=m.mode==='replay'?'replay':(m.working.length||(ms&&ms.live))?'live':'idle';
  chip.lastElementChild.textContent=m.mode==='replay'?'REPLAY':chip.dataset.mode==='live'?'LIVE':'STANDBY';
  $('top-project').textContent='프로젝트 · '+((ms&&(ms.live||m.mode==='replay')&&ms.project)||m.project);
}
function tickTimer(){
  for(const label of document.querySelectorAll('.slot-label'))if(label._work&&label._work.fixed==null)label.querySelector('.slot-status').textContent=label._work.text+' · '+clock((Date.now()-label._work.at)/1000);
  const node=$('now-elapsed');
  if(!timerBase){node.textContent='--:--';return;}
  node.textContent=clock(timerBase.fixed!=null?timerBase.fixed:(Date.now()-timerBase.at)/1000);
}
function paintMission(m){
  const ms=m.mission,badge=$('mission-badge'),steps=$('mission-steps');
  if(!ms){badge.textContent='—';badge.className='badge';$('mission-goal').textContent='아직 미션 기록이 없습니다. 지시를 보내면 여기에 단계별 진행이 표시됩니다.';steps.replaceChildren();$('mission-meta').textContent='';return;}
  const running=ms.status==='RUNNING',b=running?(ms.live?['진행 중','run']:['중단됨 · 재개 대기','warn']):(MISSION_BADGE[ms.status]||[ms.status,'']);
  badge.textContent=b[0];badge.className='badge '+b[1];$('mission-goal').textContent=ms.goal;
  while(steps.children.length>ms.max)steps.lastChild.remove();
  while(steps.children.length<ms.max)steps.append(el('span',String(steps.children.length+1)));
  for(let i=0;i<ms.max;i++){const s=ms.steps.find(x=>x.index===i+1),chip=steps.children[i];
    chip.className=s?(STEP_CLASS[s.state]||'run'):'todo';chip.title=s?(i+1)+'단계 · '+(STATE_KO[s.state]||'진행 중'):'남은 단계 예산';}
  const last=[...ms.steps].reverse().find(s=>s.tests);
  $('mission-meta').textContent=ms.passed+'개 단계 통과 · '+ms.steps.length+'/'+ms.max+'단계 사용'+(last?' · 테스트 '+last.tests.passed+'/'+last.tests.total:'');
  paintDelivery(m);
  if(m.mode!=='live')return;
  for(const s of ms.steps){const key=ms.id+':'+s.index,prev=seenSteps.get(key);seenSteps.set(key,s.state);
    if(!firstPaint&&prev!==s.state&&STEP_CLASS[s.state])Trinity.pulse(PULSE[STEP_CLASS[s.state]]);}
  const mk=ms.id+':status',prev=seenSteps.get(mk);seenSteps.set(mk,ms.status);
  if(!firstPaint&&prev&&prev!==ms.status&&ms.status==='DONE')Trinity.pulse(PULSE.done);
}
const APPLY_KO={applied:['원본에 적용됨','ok'],blocked:['적용 보류 · 충돌/조건','warn'],pending:['적용 대기','warn'],discarded:['폐기됨',''],rolled_back:['적용 실패 · 복구됨','bad'],busy:['적용 진행 중','run'],error:['적용 오류','bad']};
let deliveryBusy=false;
async function decideMission(id,action,extra){
  if(deliveryBusy)return;deliveryBusy=true;
  try{const body=new URLSearchParams({mission_id:id,action,...(extra||{})});
    const res=await fetch('/ops/mission/decide',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'},body});
    const out=await res.json().catch(()=>({}));
    const msg={applied:'원본에 적용했습니다 · '+(out.files||[]).length+'개 파일',blocked:'적용할 수 없습니다 · '+((out.blocks||[]).join('; ')||'').slice(0,160),discarded:'결과물을 폐기했습니다',resumed:'미션을 이어서 진행합니다 (단계 예산 '+out.max_steps+')',busy:'다른 작업이 진행 중입니다'}[out.status]||(out.status+' '+(out.error||out.reason||''));
    notice(msg);Trinity.pulse(out.status==='applied'?PULSE.done:out.status==='blocked'?PULSE.warn:PULSE.ok);}
  catch(e){notice('요청 실패 · '+e.message);}
  finally{deliveryBusy=false;pollActivity();}
}
function paintDelivery(m){
  let box=$('mission-delivery');
  if(!box){box=el('div','','delivery');box.id='mission-delivery';$('mission-card').append(box);}
  box.replaceChildren();const ms=m.mission;
  if(!ms||m.mode!=='live'||!ms.deliverable||ms.status==='RUNNING'){return;}
  const state=(ms.applied&&ms.applied.status)||ms.applyState||'pending',[label,cls]=APPLY_KO[state]||[state,''];
  const head=el('div','','delivery-head');head.append(el('span',(ms.source==='solomon'?'솔로몬 지시 · ':'')+'결과물','kicker'),el('span',label,'badge '+cls));box.append(head);
  if(ms.applied&&ms.applied.files)box.append(el('small',ms.applied.files.slice(0,6).join(', ')+(ms.applied.files.length>6?' 외 '+(ms.applied.files.length-6)+'개':''),'ai-sub'));
  if(state==='blocked'&&ms.applied&&ms.applied.blocks)box.append(el('small',ms.applied.blocks.join('; ').slice(0,220),'ai-sub'));
  if(state!=='applied'&&state!=='discarded'){
    const row=el('div','','delivery-actions');
    const apply=el('button','원본에 적용');apply.type='button';apply.onclick=()=>decideMission(ms.id,'apply',{on_conflict:state==='blocked'?'skip':'block'});
    const more=el('button','이어서 진행');more.type='button';more.onclick=()=>decideMission(ms.id,'extend');
    const drop=el('button','폐기');drop.type='button';drop.className='ghost';drop.onclick=()=>{if(confirm('이 미션의 작업본을 폐기할까요? 기록은 남습니다.'))decideMission(ms.id,'discard');};
    row.append(apply,more,drop);box.append(row);
    if(state==='blocked')box.append(el('small','"원본에 적용"을 다시 누르면 충돌 파일만 건너뛰고 나머지를 적용합니다.','ai-sub'));
  }
}
function paintWork(m){
  for(const b of $('win-tabs').children){b.classList.toggle('on',b.dataset.win===win&&m.mode==='live');b.disabled=m.mode!=='live'||!m.windows[b.dataset.win];}
  const u=m.usage,total=u.total||{},approx=(total.exact_tokens||0)<(total.tokens||0);
  countTo($('total-tokens'),total.tokens||0,v=>(approx?'~':'')+tok(v));
  $('total-sub').textContent='호출 '+(total.calls||0)+'회 · CLI '+span(total.seconds)+(total.failed?' · 실패 '+total.failed:'');
  const sum=Object.keys(AI).reduce((a,p)=>a+((u.by_provider[p]||{}).tokens||0),0)||1;
  for(const bar of $('share-bar').children)bar.style.width=(((u.by_provider[bar.dataset.p]||{}).tokens||0)/sum*100)+'%';
  const rows=$('role-rows');
  if(!rows.children.length)for(const role of ROLES){const row=el('div','','role-row');row.dataset.role=role;
    const top=el('div','','role-top');top.append(el('b',ROLE_KO[role]),el('strong','—'));
    const nums=el('div','','role-nums');for(const k of ['호출','CLI 시간','토큰']){const d=el('div');d.append(el('b','0'),el('span',k));nums.append(d);}
    const bar=el('div','','role-bar');bar.append(el('i'));row.append(top,nums,bar);rows.append(row);}
  for(const row of rows.children){const role=row.dataset.role,b=u.by_role[role],busy=m.working.find(w=>w.role===role);
    const provs=b?Object.entries(b.providers||{}).sort((x,y)=>y[1]-x[1]):[],main=busy?busy.provider:provs.length?provs[0][0]:m.assign[role];
    row.style.setProperty('--c',(AI[main]||{}).css||'#8fa0bd');row.classList.toggle('busy',!!busy);
    row.querySelector('strong').textContent=provs.length?provs.map(([p,n])=>((AI[p]||{name:p}).name)+(provs.length>1?' '+n:'')).join(' · '):(AI[m.assign[role]]||{}).name;
    const n=row.querySelectorAll('.role-nums b');
    countTo(n[0],b?b.calls:0,v=>String(Math.round(v)));n[1].textContent=b?span(b.seconds):'0초';
    countTo(n[2],b?b.tokens:0,v=>(b&&b.exact_tokens<b.tokens?'~':'')+tok(v));
    row.querySelector('.role-bar i').style.width=((b?b.tokens:0)/(total.tokens||1)*100)+'%';}
}
function paintFeed(list,items,seen,render){
  const frag=[];
  for(const it of items){const li=el('li');render(li,it);if(!seen.has(it.key)){seen.add(it.key);if(!firstPaint)li.classList.add('new');}frag.push(li);}
  list.replaceChildren(...frag);
  if(!items.length)list.append(el('li','아직 기록이 없습니다.'));
}
function stateColor(m,state){
  if(STEP_CLASS[state])return {ok:'#5ef2b0',bad:'#ff6b7a',warn:'#ffc46b'}[STEP_CLASS[state]];
  if(state==='BUILDING')return AI[m.assign.BUILDER].css;if(state==='REVIEWING')return AI[m.assign.REVIEWER].css;
  if(state==='VERIFYING')return '#b9ffe2';return AI[m.assign.HEAD].css;
}
function paintFeeds(m){
  paintFeed($('event-feed'),m.events,seenFeed.event,(li,e)=>{li.style.setProperty('--dot',e.color||stateColor(m,e.state));li.append(el('b',e.label),el('span',e.sub||''),el('time',e.when||ago(e.at)));});
  paintFeed($('call-feed'),m.calls,seenFeed.call,(li,c)=>{li.style.setProperty('--dot',c.status&&c.status!=='OK'?'#ff6b7a':(AI[c.provider]||{}).css||'#8fa0bd');
    li.append(el('b',(AI[c.provider]||{name:c.provider}).name),el('span',(c.role||'?')+' · '+span(c.seconds)+(c.tokens?' · '+(c.exact?'':'~')+tok(c.tokens)+' 토큰':'')+(c.status&&c.status!=='OK'?' · '+c.status:'')),el('time',c.when||ago(c.at)));});
}
function paintScene(m){
  const act=[.1,.1,.1],edge=[0,0,0],colors=[];
  ROLES.forEach((role,i)=>{const w=m.working.find(x=>x.role===role),p=w?w.provider:m.assign[role];if(w)act[i]=1;colors.push((AI[p]||AI[m.assign[role]]).rgb);
    const label=document.querySelector('.slot-label[data-slot="'+i+'"]'),acting=w&&w.provider!==m.assign[role];
    label.style.setProperty('--c',(AI[p]||{}).css||'#fff');label.classList.toggle('busy',!!w);
    label.querySelector('.slot-name').textContent=((AI[p]||{name:p}).name)+(acting?' (대행)':'');
    const sm=label.querySelector('.slot-model');
    if(sm){const ps=rolePrefSummary(role.toLowerCase());sm.textContent=ps.text;sm.classList.toggle('third-party',ps.thirdParty);}
    label._work=w?{text:SHORT[w.stage]||(role==='BUILDER'?SHORT.BUILDING:role==='REVIEWER'?SHORT.REVIEWING:'작업 중'),at:w.at,fixed:m.mode==='replay'?w.elapsed:null}:null;
    label.querySelector('.slot-status').textContent=label._work?label._work.text+' · '+clock(label._work.fixed!=null?label._work.fixed:(Date.now()-label._work.at)/1000):'대기';
    label.querySelector('.slot-stat').textContent=m.stats[p]||'';});
  if(m.phase==='BUILDING')edge[0]=1;if(m.phase==='REVIEWING')edge[1]=1;if(m.phase==='DECIDING')edge[2]=1;
  if(m.phase==='VERIFYING')act[1]=.5;
  Trinity.set({act,edge,colors,core:PHASE[m.phase].core,verify:m.phase==='VERIFYING'?1:0});
}
let lastPhase=null;
function stinger(m){
  const key=m.phase+(m.w?m.w.provider:'');
  if(key===lastPhase)return;const first=lastPhase===null;lastPhase=key;
  if(first||m.phase==='IDLE'||m.phase==='BETWEEN')return;
  const s=$('stinger');s.replaceChildren(el('small',m.w?(AI[m.w.provider]||{name:''}).name+' · '+(m.w.role||''):'DIRECTOR'),el('strong',PHASE[m.phase].word));
  s.style.setProperty('--c',actorColor(m));s.classList.remove('show');void s.offsetWidth;s.classList.add('show');
}
function paint(m){lastModel=m;stinger(m);paintNow(m);paintMission(m);paintWork(m);paintFeeds(m);paintScene(m);firstPaint=false;document.body.classList.add('ready');}
const params=new URLSearchParams(location.search),attract=params.get('attract')==='1';let idleSince=null;
function isLive(){const a=activity||{};return (a.working_now||[]).length>0||(a.missions||[]).some(m=>m.live);}
function repaint(){
  if(attract&&activity){
    if(replay&&isLive())stopReplay();
    else if(!replay&&!isLive()){idleSince=idleSince||Date.now();if(Date.now()-idleSince>12000){idleSince=null;startReplay();}}
    else if(isLive())idleSince=null;
  }
  if(!replay)paint(liveModel());
}

// ------------------------------------------------------------------ scene-pinned labels
function onFrame(f){
  center=$('stage-center').getBoundingClientRect();
  const W=window.innerWidth,H=window.innerHeight,foot=$('stage-foot').offsetHeight+10;
  Trinity.focus({x:center.left/W,y:center.top/H,w:center.width/W,h:Math.max(.2,(center.height-foot)/H)});
  const u=f.unit,labels=document.querySelectorAll('.slot-label');
  $('stage-center').classList.toggle('compact',u<185);              // small scene: labels drop their stat line
  labels.forEach((n,i)=>{const [x,y]=f.slots[i],w=n.offsetWidth,h=n.offsetHeight;
    let lx=i===0?x+u*.27:x-w/2,ly=i===0?y-h+4:y+u*.27;                 // HEAD: above-right; BUILDER/REVIEWER: centred below
    lx=Math.min(Math.max(lx-center.left,2),center.width-w-2);ly=Math.max(ly-center.top,2);
    n.style.transform='translate('+lx.toFixed(1)+'px,'+ly.toFixed(1)+'px)';});
}

// ------------------------------------------------------------------ live polling
async function pollActivity(){try{activity=await getJSON('/ops/activity');if(activity.error)throw Error(activity.error);$('shell-error').hidden=true;repaint();}
  catch(e){const s=$('shell-error');s.hidden=false;s.textContent='작업 현황 연결을 확인하고 있습니다 · '+e.message;}}
async function pollStatus(){try{status=await getJSON('/status');
  const pending=status.pending_result_count||0,need=status.human_required_count||0,badge=$('pending-badge');
  badge.hidden=!pending;badge.textContent=pending>99?'99+':String(pending);
  $('attention').hidden=!need||document.body.dataset.view==='workshop';$('attention-text').textContent='확인이 필요한 작업이 '+need+'건 있습니다.';
  repaint();}catch(e){/* the activity poll reports connection trouble */}}

// ------------------------------------------------------------------ replay (real ledger of a finished mission)
async function startReplay(){
  if(replay){if(attract)return;return stopReplay();}
  let data;try{data=await getJSON('/ops/replay');}catch(e){data={calls:[]};}
  const calls=(data.calls||[]).filter(c=>ROLES.includes(c.role)&&AI[c.provider]).map(c=>({...c,t0:utc(c.started_at)/1000,dur:Math.max(1,c.seconds||1)}));
  if(!calls.length){const s=$('shell-error');s.hidden=false;s.textContent='다시 볼 미션 기록이 아직 없습니다.';setTimeout(()=>{s.hidden=true;},3500);return;}
  let v=0,prevEnd=calls[0].t0,real=0;const gaps=[];
  calls.forEach((c,i)=>{const gap=Math.max(0,c.t0-prevEnd),vg=Math.min(gap,40);
    if(vg>6&&i&&calls[i-1].role==='BUILDER')gaps.push([v,v+vg]);                       // Director ran the tests between build and review
    v+=vg;c.v0=v;c.v1=v+c.dur;v=c.v1;real+=gap+c.dur;prevEnd=Math.max(prevEnd,c.t0+c.dur);});
  const stepOf=new Map((data.steps||[]).map(s=>[s.run_id,s])),lastCall=new Map();
  calls.forEach(c=>{if(stepOf.has(c.run_id))lastCall.set(c.run_id,c);});
  replay={data,calls,gaps,total:v,real,speed:v/72,started:performance.now(),stepOf,lastCall,done:new Set(),events:[],finished:false};
  $('replay-bar').hidden=false;document.body.classList.add('replaying');
  $('replay-text').textContent=data.project+' 미션 · 실제 기록 '+span(real)+' → '+Math.round(replay.speed)+'배속';
  $('btn-replay').classList.add('on');seenFeed.event.clear();seenFeed.call.clear();
  replay.timer=setInterval(replayTick,120);replayTick();
}
function stopReplay(){
  if(!replay)return;clearInterval(replay.timer);replay=null;$('replay-bar').hidden=true;document.body.classList.remove('replaying');$('btn-replay').classList.remove('on');
  seenFeed.event.clear();seenFeed.call.clear();firstPaint=true;repaint();
}
function replayTick(){
  const r=replay;if(!r)return;
  const vt=Math.min(r.total,(performance.now()-r.started)/1000*r.speed);
  $('replay-fill').style.width=(vt/r.total*100)+'%';
  const working=r.calls.filter(c=>c.v0<=vt&&vt<c.v1).map(c=>({provider:c.provider,role:c.role,stage:c.stage,elapsed:vt-c.v0,at:0}));
  const done=r.calls.filter(c=>c.v1<=vt),usage={by_role:{},by_provider:{},total:{calls:0,seconds:0,tokens:0,exact_tokens:0,failed:0}};
  for(const c of done){
    for(const [group,key] of [[usage.by_role,c.role],[usage.by_provider,c.provider]]){const b=group[key]||(group[key]={calls:0,seconds:0,tokens:0,exact_tokens:0,failed:0,providers:{}});
      b.calls++;b.seconds+=c.dur;b.tokens+=c.tokens||0;b.exact_tokens+=c.exact?(c.tokens||0):0;b.failed+=c.status!=='OK'?1:0;b.providers[c.provider]=(b.providers[c.provider]||0)+1;}
    const t=usage.total;t.calls++;t.seconds+=c.dur;t.tokens+=c.tokens||0;t.exact_tokens+=c.exact?(c.tokens||0):0;t.failed+=c.status!=='OK'?1:0;
    if(!r.done.has(c)){r.done.add(c);
      const s=r.stepOf.get(c.run_id);
      if(s&&r.lastCall.get(c.run_id)===c){r.events.unshift({key:'step'+s.index,state:s.state,label:s.index+'단계 '+(STATE_KO[s.state]||s.state||'종료'),sub:s.tests?'테스트 '+s.tests.passed+'/'+s.tests.total:'',when:'기록'});
        if(STEP_CLASS[s.state])Trinity.pulse(PULSE[STEP_CLASS[s.state]]);}}
  }
  for(const c of r.calls)if(c.v0<=vt&&!c.announced){c.announced=true;r.events.unshift({key:'c'+c.v0,color:AI[c.provider].css,label:(ROLE_KO[c.role]||c.role).split(' · ')[1]+' 시작',sub:AI[c.provider].name,when:'기록'});}
  const steps=(r.data.steps||[]).filter(s=>{const first=r.calls.find(c=>c.run_id===s.run_id);return first&&first.v0<=vt;})
    .map(s=>{const last=r.lastCall.get(s.run_id);return {index:s.index,state:last&&last.v1<=vt?s.state:null,tests:last&&last.v1<=vt?s.tests:null};});
  const verifying=!working.length&&r.gaps.some(g=>g[0]<=vt&&vt<g[1]),stats={};
  for(const p of Object.keys(AI)){const b=usage.by_provider[p];stats[p]=b?b.calls+'회 · '+tok(b.tokens)+' 토큰':'';}
  const finished=vt>=r.total;
  paint({mode:'replay',working,assign:assignment(),...phaseOf(working,verifying,!finished),
    mission:{goal:r.data.goal,project:r.data.project,status:finished?r.data.status:'RUNNING',live:!finished,max:Math.max(r.data.max_steps||0,(r.data.steps||[]).length),steps,
      passed:steps.filter(s=>s.state==='PASS').length,updated:Date.now(),id:'replay'},
    usage,windows:{},calls:done.slice(-6).reverse().map(c=>({key:'d'+c.v0,role:c.role,provider:c.provider,seconds:c.dur,tokens:c.tokens,exact:c.exact,status:c.status,when:'기록'})),
    events:r.events.slice(0,7),stats,project:r.data.project});
  if(finished&&!r.finished){r.finished=true;if(r.data.status==='DONE')Trinity.pulse(PULSE.done);clearInterval(r.timer);setTimeout(()=>{if(replay===r)stopReplay();},6000);}
}

// ------------------------------------------------------------------ chat with HEAD
let lastMsg=0,sending=false;
async function pollChat(){
  try{const data=await getJSON('/chat/messages?after_id='+lastMsg),log=$('chat-log'),stick=log.scrollTop+log.clientHeight>=log.scrollHeight-40;
    for(const msg of data.messages||[]){lastMsg=Math.max(lastMsg,msg.id);const role=['USER','HEAD','SYSTEM'].includes(msg.role)?msg.role:'SYSTEM';
      const node=el('div','','chat-msg '+role);if(role!=='SYSTEM')node.append(el('small',role==='USER'?'나':'HEAD'));const body=String(msg.content||'');node.append(role==='SYSTEM'&&body.length>260?body.slice(0,260)+'…':body);log.append(node);
      $('peek-role').textContent=role==='USER'?'나':role;$('peek-role').dataset.role=role;$('peek-text').textContent=String(msg.content||'').replace(/\s+/g,' ').slice(0,200);}
    while(log.children.length>80)log.firstChild.remove();
    if(stick)log.scrollTop=log.scrollHeight;
    if(!lastMsg)$('peek-text').textContent='아직 대화가 없습니다. 오른쪽에 지시를 입력해 보세요.';
  }catch(e){/* next poll retries */}
}
async function send(text){
  if(sending||!text.trim())return;sending=true;const btn=$('chat-send');btn.disabled=true;btn.textContent='전송 중…';
  try{
    const body=new URLSearchParams({message:text,request_id:'stage-'+Date.now().toString(36)+Math.random().toString(36).slice(2,8)});
    const pending=fetch('/chat',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'},body});
    $('chat-text').value='';grow();setTimeout(pollChat,600);
    const res=await pending,out=await res.json().catch(()=>({}));
    if(out.status==='busy')notice('HEAD가 이전 요청을 처리하고 있습니다. 잠시 뒤 다시 보내 주세요.');
    else if(out.status==='error')notice('전송 실패 · '+(out.error||res.status));
  }catch(e){notice('전송 실패 · '+e.message);}
  finally{sending=false;btn.disabled=false;btn.textContent='보내기';pollChat();pollActivity();}
}
function notice(text){const s=$('shell-error');s.hidden=false;s.textContent=text;setTimeout(()=>{s.hidden=true;},5000);}
function grow(){const t=$('chat-text');t.style.height='48px';t.style.height=Math.min(160,Math.max(48,t.scrollHeight+2))+'px';}

// ------------------------------------------------------------------ views
function setView(view){
  document.body.dataset.view=view;const work=view==='workshop',frame=$('workspace');
  $('workshop').hidden=!work;$('tab-stage').classList.toggle('on',!work);$('tab-workshop').classList.toggle('on',work);
  $('tab-stage').setAttribute('aria-pressed',String(!work));$('tab-workshop').setAttribute('aria-pressed',String(work));
  if(work&&!frame.getAttribute('src'))frame.src='/classic';
  if(work){$('attention').hidden=true;setBroadcast(false);}
}
function setBroadcast(on){
  document.body.classList.toggle('broadcast',on);$('btn-broadcast').textContent=on?'방송 모드 끝내기':'방송 모드';
  try{if(on&&!document.fullscreenElement)document.documentElement.requestFullscreen().catch(()=>{});else if(!on&&document.fullscreenElement)document.exitFullscreen().catch(()=>{});}catch(e){/* fullscreen is optional */}
}
function start(){
  Trinity.init($('trinity-canvas'),{onFrame});
  if(params.get('broadcast')==='1'||attract)document.body.classList.add('broadcast');   // e.g. an OBS browser source: /?attract=1
  $('tab-stage').onclick=()=>setView('stage');$('tab-workshop').onclick=()=>setView('workshop');$('attention-go').onclick=()=>setView('workshop');
  $('top-project').onclick=async e=>{
    e.stopPropagation();
    const pm=$('project-menu');
    if(!pm){return;}
    if(!pm.hidden){pm.hidden=true;return;}
    if(replay)return;
    await openProjectMenu($('top-project'));
  };
  for(const label of document.querySelectorAll('.slot-label')){label.title='클릭하여 AI · 연결 채널(구독/cc-switch) · 모델 · 추론 강도 설정';label.onclick=e=>{e.stopPropagation();openRoleMenu(label);};}
  document.addEventListener('click',e=>{
    if(!e.target.closest('#role-menu'))$('role-menu').hidden=true;
    if($('project-menu')&&!e.target.closest('#project-menu')&&!e.target.closest('#top-project'))$('project-menu').hidden=true;
  });
  if($('btn-quota-refresh'))$('btn-quota-refresh').onclick=async()=>{const b=$('btn-quota-refresh');b.disabled=true;await pollQuota(true);b.disabled=false;};
  $('btn-replay').onclick=startReplay;$('replay-stop').onclick=stopReplay;
  $('btn-broadcast').onclick=()=>setBroadcast(!document.body.classList.contains('broadcast'));
  document.addEventListener('fullscreenchange',()=>{if(!document.fullscreenElement&&document.body.classList.contains('broadcast'))setBroadcast(false);});
  for(const b of $('win-tabs').children)b.onclick=()=>{win=b.dataset.win;winAuto=false;repaint();};
  $('chat-peek').onclick=()=>{const log=$('chat-log');log.hidden=!log.hidden;$('chat-peek').setAttribute('aria-expanded',String(!log.hidden));if(!log.hidden)log.scrollTop=log.scrollHeight;};
  $('chat-form').addEventListener('submit',e=>{e.preventDefault();send($('chat-text').value);});
  $('chat-text').addEventListener('input',grow);
  $('chat-text').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send($('chat-text').value);}});
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'){$('chat-log').hidden=true;$('role-menu').hidden=true;if($('project-menu'))$('project-menu').hidden=true;if(replay)stopReplay();return;}
    if(e.target.closest('textarea,input,[contenteditable]')||e.ctrlKey||e.metaKey||e.altKey||document.body.dataset.view!=='stage')return;
    if(e.key==='b'||e.key==='B'||e.key==='ㅠ')setBroadcast(!document.body.classList.contains('broadcast'));
    if(e.key==='r'||e.key==='R'||e.key==='ㄱ')startReplay();});
  setInterval(()=>{const d=new Date();$('top-clock').textContent=[d.getHours(),d.getMinutes(),d.getSeconds()].map(n=>String(n).padStart(2,'0')).join(':');if(!replay)tickTimer();},1000);
  pollActivity();pollStatus();pollChat();pollRoles();pollCatalog();pollQuota();setInterval(pollRoles,8000);setInterval(pollQuota,60000);
  setInterval(pollActivity,3000);setInterval(pollStatus,6000);setInterval(pollChat,3000);
}
async function applyProjectPath(path){
  const p=(path||'').trim();
  if(!p)return {ok:false,message:'경로를 입력해 주세요.'};
  const res=await fetch('/project',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','Accept':'application/json'},body:new URLSearchParams({path:p}).toString()}).then(r=>r.json());
  const ok=res.status==='ok';
  notice(ok?'작업 폴더를 바꿨습니다 · '+p:'선택할 수 없는 폴더입니다 · '+(res.message||''));
  if(ok){pollStatus();pollChat();pollActivity();}
  return {ok,path:p,message:res.message||''};
}
async function openProjectMenu(anchor){
  const pm=$('project-menu');
  pm.onclick=e=>e.stopPropagation();
  pm.replaceChildren(el('div','프로젝트 목록 불러오는 중…','footnote'));
  const ar=anchor.getBoundingClientRect();
  pm.style.left=Math.max(12,Math.min(ar.left,window.innerWidth-342)).toFixed(0)+'px';
  pm.style.top=(ar.bottom+8).toFixed(0)+'px';
  pm.hidden=false;

  let projects=[];
  try{const data=await getJSON('/ops/projects');projects=data.projects||[];}catch(e){projects=[];}

  let mode='projects',browsePath=(status&&status.project_path)||'D:\\projects';

  async function renderBrowse(targetPath){
    pm.replaceChildren(el('div','폴더 목록 불러오는 중…','footnote'));
    let data;
    try{data=await getJSON('/ops/browse?path='+encodeURIComponent(targetPath||''));}
    catch(e){data={ok:false,error:e.message};}
    pm.replaceChildren();
    const head=el('div','','pm-head');
    head.append(el('strong','폴더 찾아보기'));
    const backList=el('button','← 프로젝트 목록','pm-btn');backList.type='button';
    backList.onclick=()=>{mode='projects';renderProjects();};
    head.append(backList);pm.append(head);

    if(!data.ok){
      pm.append(el('div',data.error||'폴더를 열 수 없습니다.','footnote'));
      const retryRoot=el('button','드라이브 목록 보기','pm-btn');retryRoot.type='button';
      retryRoot.onclick=()=>renderBrowse('');pm.append(retryRoot);
      return;
    }
    browsePath=data.path||'';
    const curRow=el('div','','pm-head');
    curRow.append(el('small',browsePath||'내 PC 드라이브','footnote'));
    if(browsePath){
      const chooseHere=el('button','이 폴더 선택','pm-btn primary');chooseHere.type='button';
      chooseHere.onclick=async()=>{chooseHere.disabled=true;const r=await applyProjectPath(browsePath);chooseHere.disabled=false;if(r.ok)pm.hidden=true;};
      curRow.append(chooseHere);
    }
    pm.append(curRow);

    const list=el('div','','pm-list');
    if(browsePath){
      const up=el('button','','pm-item');up.type='button';
      up.append(el('b','⬆ 상위 폴더 (..)'),el('small',data.parent||'드라이브 목록'));
      up.onclick=()=>renderBrowse(data.parent||'');
      list.append(up);
    }
    for(const d of (data.dirs||[])){
      const b=el('button','','pm-item');b.type='button';
      b.append(el('b','📁 '+d.name),el('small',d.path));
      b.onclick=()=>renderBrowse(d.path);
      list.append(b);
    }
    if(!(data.dirs||[]).length)list.append(el('div','하위 폴더가 없습니다.','footnote'));
    pm.append(list);
  }

  function renderProjects(){
    pm.replaceChildren();
    const head=el('div','','pm-head');
    head.append(el('strong','작업할 프로젝트 선택'));
    const osBtn=el('button','📁 다른 폴더 찾기','pm-btn');osBtn.type='button';osBtn.title='내 PC의 다른 드라이브/폴더 탐색';
    osBtn.onclick=()=>{mode='browse';renderBrowse(browsePath);};
    head.append(osBtn);pm.append(head);

    const list=el('div','','pm-list');
    const curPath=(status&&status.project_path)||'';
    if(!projects.length){
      list.append(el('div','허용된 폴더에서 프로젝트를 찾지 못했습니다. 아래에 직접 입력해 주세요.','footnote'));
    }else{
      for(const pr of projects){
        const b=el('button','','pm-item');b.type='button';
        if(curPath&&curPath.toLowerCase()===String(pr.path||'').toLowerCase())b.classList.add('on');
        b.append(el('b',pr.name),el('small',pr.path));
        b.onclick=async()=>{b.disabled=true;const r=await applyProjectPath(pr.path);b.disabled=false;if(r.ok)pm.hidden=true;};
        list.append(b);
      }
    }
    pm.append(list);

    const form=document.createElement('form');form.className='pm-manual';
    const inp=document.createElement('input');inp.type='text';inp.placeholder='직접 입력 (예: D:\\projects\\my_app)';inp.value=curPath;
    const go=el('button','선택','pm-btn primary');go.type='submit';
    form.onsubmit=async e=>{e.preventDefault();go.disabled=true;const r=await applyProjectPath(inp.value);go.disabled=false;if(r.ok)pm.hidden=true;};
    form.append(inp,go);pm.append(form);
  }
  renderProjects();
}
window.TrinityStage={model:()=>lastModel,replaying:()=>!!replay};
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
