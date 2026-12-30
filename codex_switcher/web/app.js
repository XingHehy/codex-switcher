"use strict";
const SVG_NS="http://www.w3.org/2000/svg";
const PROJECT_DIR=document.body.dataset.projectDir;
const PYTHON_BIN=document.body.dataset.pythonBin;
const CLI_CMD=document.body.dataset.cliCmd;
const AUTH_REQUIRED=document.body.dataset.authRequired==="1";
const $=id=>document.getElementById(id);
const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n};
const svgEl=(tag,attrs)=>{const n=document.createElementNS(SVG_NS,tag);for(const[k,v]of Object.entries(attrs))n.setAttribute(k,String(v));return n};
function toDate(t){
  if(t==null)return null;
  const d=typeof t==="number"?new Date(t*1000):new Date(String(t).replace(" ","T"));
  return Number.isNaN(d.getTime())?null:d;
}
function when(t){
  const d=toDate(t);
  if(!d)return "未知";
  const mm=d.getMonth()+1,dd=d.getDate();
  const hh=String(d.getHours()).padStart(2,"0"),mi=String(d.getMinutes()).padStart(2,"0");
  return `${mm}/${dd} ${hh}:${mi}`;
}
function countdown(t){
  const d=toDate(t);
  if(!d)return "";
  const minutes=Math.ceil((d.getTime()-Date.now())/60000);
  if(minutes<=0)return "已重置";
  const days=Math.floor(minutes/1440),h=Math.floor(minutes/60)%24,m=minutes%60;
  if(days>0)return days+"天"+(h?h+"小时":"")+"后";
  if(h>0)return h+"小时"+(m?m+"分钟":"")+"后";
  return minutes+"分钟后";
}
const reasons={inactive_key:"额度属于其他空间",quota_unavailable:"暂无有效额度",unknown_or_ambiguous_key:"额度未匹配档案",older_observation:"忽略旧额度",quota_available:"额度未触发切换",no_available_profile:"没有可用备用档案",min_interval:"尚在最小切换间隔内",all_exhausted:"所有已启用账号均已用完",all_exhausted_earliest_reset:"所有账号均已用完，已切至最快恢复账号"};
let toastTimer=null;
function message(text,kind="ok",sticky=false){
  const t=$("toast");
  clearTimeout(toastTimer);
  if(!text){t.className="";return}
  t.textContent=text;
  t.className="show"+(kind==="bad"?" bad":kind==="ok"?" ok":"");
  if(!sticky)toastTimer=setTimeout(()=>{t.className=""},3800);
}
$("toast").onclick=()=>{clearTimeout(toastTimer);$("toast").className=""};
async function api(path,data,method=data?"POST":"GET"){
  const headers={}, token=localStorage.getItem("switcher");
  if(token)headers.Authorization="Bearer "+token;
  if(data)headers["Content-Type"]="application/json";
  let res;
  try{res=await fetch(path,{method,headers,body:JSON.stringify(data)})}
  catch{throw "连接失败，请检查本地服务"}
  if(res.status===401){
    localStorage.removeItem("switcher");
    openAuth("访问密码错误或已失效，请重新输入");
    throw "需要输入正确的访问密码";
  }
  const json=await res.json();
  if(!json.ok)throw json.error;
  return json.data;
}
function ringColor(win,cooling,isFive,dark){
  if(!win)return dark?"#ffffff22":"#dde5ea";
  if(cooling||win.remaining_pct<=0)return dark?"#f87171":"#dc2626";
  if(win.remaining_pct<=15)return dark?"#fbbf24":"#d97706";
  return isFive?(dark?"#49d5b1":"#0ea589"):(dark?"#60a5fa":"#3b82f6");
}
function dualRings(p,dark=false){
  const size=dark?62:54,cx=size/2,cy=size/2;
  const r5=dark?25:21.5,r7=dark?15.5:13,sw=dark?6:5.2;
  const w5=p?.windows?.["5h"],w7=p?.windows?.["7d"];
  const unlim5=!w5&&!!w7,unlim7=!w7&&!!w5;
  const cool5=!!(p&&(p.cooldown?.includes("5h")||(p.limit_reached&&w5&&w5.remaining_pct<=0)));
  const cool7=!!(p&&(p.cooldown?.includes("7d")||(p.limit_reached&&w7&&w7.remaining_pct<=0)));
  const c5=unlim5?(dark?"#49d5b1":"#0ea589"):ringColor(w5,cool5,true,dark);
  const c7=unlim7?(dark?"#60a5fa":"#3b82f6"):ringColor(w7,cool7,false,dark);
  const track=dark?"#ffffff20":"#e6edf2";
  const svg=svgEl("svg",{width:size,height:size,viewBox:`0 0 ${size} ${size}`,class:"ring-svg","aria-hidden":"true"});
  function addRing(r,win,color,unlimited){
    const circ=2*Math.PI*r;
    svg.append(svgEl("circle",{cx,cy,r,fill:"none",stroke:track,"stroke-width":sw}));
    if(win||unlimited){
      const pct=unlimited?100:Math.max(0,Math.min(100,win.remaining_pct));
      const dash=(pct/100)*circ;
      svg.append(svgEl("circle",{cx,cy,r,fill:"none",stroke:color,"stroke-width":sw,"stroke-linecap":"round",
        "stroke-dasharray":`${dash.toFixed(2)} ${circ.toFixed(2)}`,transform:`rotate(-90 ${cx} ${cy})`}));
    }
  }
  addRing(r5,w5,c5,unlim5);
  addRing(r7,w7,c7,unlim7);
  return {svg,c5,c7,w5,w7,cool5,cool7,unlim5,unlim7};
}
function quotaBlock(p,dark=false){
  const wrap=el("div",null,"quota-cell");
  const {svg,c5,c7,w5,w7,cool5,cool7,unlim5,unlim7}=dualRings(p,dark);
  const lines=el("div",null,"quota-lines");
  function addLine(label,win,color,cooling,unlimited){
    const line=el("div",null,"q-line"+(cooling?" cool":""));
    const dot=el("span",null,"q-dot");dot.style.background=color;
    line.append(dot,el("span",label+" 余量"));
    if(win){
      const pct=Number(win.remaining_pct.toFixed(1))+"%";
      const date=when(win.resets_at);
      const reset=el("span","· 重置 "+(countdown(win.resets_at)||date),"q-reset");
      reset.title="重置时间："+date;
      line.append(el("span",pct,"q-pct"),reset);
    }else if(unlimited){
      line.append(el("span","无限制","q-pct"));
    }else{
      line.append(el("span","—","q-pct"));
    }
    lines.append(line);
  }
  addLine("5h",w5,c5,cool5,unlim5);
  addLine("7d",w7,c7,cool7,unlim7);
  wrap.append(svg,lines);
  return wrap;
}
const PLAN_META={
  free:{label:"Free",cls:"plan-free"},
  go:{label:"Go",cls:"plan-free"},
  plus:{label:"Plus",cls:"plan-plus"},
  prolite:{label:"Pro Lite",cls:"plan-5x"},
  pro:{label:"Pro",cls:"plan-pro"},
  promax:{label:"Pro Max",cls:"plan-pro"},
  team:{label:"Team Plus",cls:"plan-team"},
  business:{label:"Team Plus",cls:"plan-team"},
  self_serve_business_prolite:{label:"Team Pro Lite",cls:"plan-5x"},
  self_serve_business_pro:{label:"Team Pro",cls:"plan-pro"},
  self_serve_business_usage_based:{label:"Team Usage",cls:"plan-5x"},
  enterprise:{label:"Enterprise",cls:"plan-pro"},
  edu:{label:"Edu",cls:"plan-team"},
  edu_plus:{label:"Edu Plus",cls:"plan-plus"},
  edu_pro:{label:"Edu Pro",cls:"plan-pro"},
};
function planInfo(p){
  const raw=(p.plan_type||p.plan||"").trim();
  if(!raw)return {label:"套餐未知",cls:"",raw:""};
  const hit=PLAN_META[raw.toLowerCase()];
  return hit?{label:hit.label,cls:hit.cls,raw}:{label:raw,cls:"",raw};
}
function planLabel(p){
  return planInfo(p).label;
}
const warmupLabels={running:"进行中",success:"成功",failed:"失败",skipped:"跳过",
  disabled:"已停用",window_active:"计时窗口已开启",window_7d_active:"计时窗口已开启",
  quota_exhausted:"额度耗尽",quota_unavailable:"额度未知",exec_failed:"调用失败",timeout:"超时"};
let currentWarmupTimes=[];
function renderWarmupChips(times){
  currentWarmupTimes=Array.isArray(times)?[...times]:[];
  const box=$("warmupChips");
  if(!currentWarmupTimes.length){
    box.replaceChildren(el("span","暂无时间点","warmup-empty"));
    return;
  }
  box.replaceChildren(...currentWarmupTimes.map(t=>{
    const chip=el("span",null,"warmup-chip");
    const rm=el("button","×");
    rm.type="button";
    rm.title="移除 "+t;
    rm.setAttribute("aria-label","移除 "+t);
    rm.onclick=()=>act("/settings",{warmup_times:currentWarmupTimes.filter(x=>x!==t)},"POST","正在移除 "+t+"…");
    chip.append(el("span",t),rm);
    return chip;
  }));
}
let activeOpsMenu=null;
function closeOpsMenu(){
  if(activeOpsMenu){activeOpsMenu.remove();activeOpsMenu=null}
}
document.addEventListener("click",e=>{
  if(activeOpsMenu&&!activeOpsMenu.contains(e.target)&&!e.target.closest(".ops-more-btn"))closeOpsMenu();
});
window.addEventListener("scroll",closeOpsMenu,true);
window.addEventListener("resize",closeOpsMenu);
function openOpsMenu(anchor,items){
  const same=activeOpsMenu&&activeOpsMenu._anchor===anchor;
  closeOpsMenu();
  if(same)return;
  const menu=el("div",null,"ops-menu");
  menu._anchor=anchor;
  items.forEach(({text,fn,disabled,cls,tip})=>{
    const b=el("button",text,cls);
    b.type="button";b.disabled=!!disabled;if(tip)b.title=tip;
    b.onclick=()=>{closeOpsMenu();fn()};
    menu.append(b);
  });
  document.body.append(menu);
  const r=anchor.getBoundingClientRect(),mr=menu.getBoundingClientRect();
  const top=(r.bottom+6+mr.height>window.innerHeight&&r.top-6-mr.height>8)?r.top-mr.height-6:r.bottom+6;
  const left=Math.max(8,Math.min(window.innerWidth-mr.width-8,r.right-mr.width));
  menu.style.top=top+"px";menu.style.left=left+"px";
  activeOpsMenu=menu;
}
let fingerprintCard=null,cardTimer;
function closeFingerprintCard(){
  clearTimeout(cardTimer);
  fingerprintCard?.remove();
  fingerprintCard=null;
}
function hideFingerprintSoon(){
  clearTimeout(cardTimer);
  cardTimer=setTimeout(closeFingerprintCard,160);
}
window.addEventListener("scroll",e=>{
  if(!fingerprintCard?.contains(e.target))closeFingerprintCard();
},true);
window.addEventListener("resize",closeFingerprintCard);
document.addEventListener("pointermove",e=>{
  if(fingerprintCard&&!fingerprintCard._anchor.isConnected&&!fingerprintCard.contains(e.target)){
    closeFingerprintCard();
  }
});
document.addEventListener("keydown",e=>{if(e.key==="Escape")closeFingerprintCard()});
const fingerprintStates={ok:"正常",degraded:"降智",failed:"未判定",skipped:"跳过"};
function fingerprintBadge(status,confidence){
  const text=status==="ok"&&confidence!=null?confidence.toFixed(1)+"%":fingerprintStates[status];
  return el("em",text,status==="ok"?"":status==="degraded"?"warn":"off");
}
function showFingerprintCard(anchor,history){
  closeFingerprintCard();
  const card=el("div",null,"fp-card");
  card._anchor=anchor;
  fingerprintCard=card;
  card.setAttribute("role","tooltip");
  card.onmouseenter=()=>clearTimeout(cardTimer);
  card.onmouseleave=hideFingerprintSoon;
  for(const item of history.slice(0,3)){
    const record=el("div",null,"fp-record"),head=el("div",null,"fp-record-head");
    head.append(when(item.at),fingerprintBadge(item.status));
    record.append(head,el("small","目标 "+item.target_model));
    for(const c of item.candidates){
      const line=el("div",null,"fp-candidate");
      line.append(el("b",c.rank,"fp-rank"+(c.rank===1?" first":"")),el("span",c.model),
        el("strong",c.confidence.toFixed(1)+"%"));
      record.append(line);
    }
    if(item.reason){
      const labels={inconclusive:"置信度不足",model_mismatch:"模型不匹配",low_confidence:"置信度偏低",
        no_available_profile:"无可用备用号",switch_failed:"切号失败",invalid_result:"结果无效"};
      record.append(el("small",item.reason.split(":").map(r=>labels[r]||warmupLabels[r]||r).join(" · ")));
    }
    card.append(record);
  }
  document.body.append(card);
  const r=anchor.getBoundingClientRect(),box=card.getBoundingClientRect();
  const top=r.bottom+6+box.height<=innerHeight-8?r.bottom+6:r.top-6-box.height;
  card.style.top=Math.max(8,top)+"px";
  card.style.left=Math.max(8,Math.min(innerWidth-box.width-8,r.left))+"px";
}
function fingerprintCell(p,url){
  const cell=el("td"),label=el("label",null,"warmup-choice"),box=el("input");
  box.type="checkbox";box.checked=!!p.fingerprint_enabled;
  box.onchange=()=>{
    box.checked=p.fingerprint_enabled;
    act(url+"/update",{fingerprint_enabled:!p.fingerprint_enabled});
  };
  label.append(box,"测降智");
  cell.append(label);
  if(!p.fingerprint_running&&!p.last_fingerprint_status){
    cell.append(el("small","尚未检测","warmup-meta"));
    return cell;
  }
  const result=p.fingerprint_running?el("small","检测中…","task-running"):el("div",null,"fp-result");
  if(!p.fingerprint_running)result.append(when(p.last_fingerprint_at)+" ·",fingerprintBadge(p.last_fingerprint_status,p.last_fingerprint_confidence));
  if(p.fingerprint_history?.length){
    result.tabIndex=0;
    result.onmouseenter=result.onfocus=()=>showFingerprintCard(result,p.fingerprint_history);
    result.onmouseleave=result.onblur=hideFingerprintSoon;
  }
  cell.append(result);
  return cell;
}
function row(p){
  const tr=document.createElement("tr");
  const tdAcc=document.createElement("td");
  const nameLine=el("div",null,"acc-name");
  nameLine.append(el("b",p.name));
  if(p.active)nameLine.append(el("em","当前"));
  if(p.limit_reached||(p.cooldown&&p.cooldown.length))nameLine.append(el("em","已用完 / 冷却中","warn"));
  tdAcc.append(nameLine);
  const meta=el("div",null,"acc-meta");
  meta.append(el("small",p.masked_email||"邮箱未知"),el("small","·"),el("code",p.account_key));
  tdAcc.append(meta);
  if(p.note)tdAcc.append(el("div",p.note,"acc-note"));
  if(p.quota_error)tdAcc.append(el("small","探测失败："+p.quota_error,"danger"));

  const tdPlan=document.createElement("td");
  const pi=planInfo(p);
  const badge=el("span",pi.label,"plan-badge"+(pi.cls?" "+pi.cls:""));
  if(pi.raw&&pi.raw!==pi.label)badge.title="原始套餐标识："+pi.raw;
  tdPlan.append(badge);

  const tdQuota=document.createElement("td");
  tdQuota.append(quotaBlock(p,false));

  const url="/profiles/"+p.name;
  const tdWarmup=document.createElement("td");
  if(typeof p.warmup_enabled==="boolean"){
    const label=el("label",null,"warmup-choice"),toggle=el("input");
    toggle.type="checkbox";toggle.checked=p.warmup_enabled;
    toggle.onchange=()=>{
      toggle.checked=p.warmup_enabled;
      act(url+"/update",{warmup_enabled:!p.warmup_enabled});
    };
    label.append(toggle,"预热");
    tdWarmup.append(label);
    if(p.warmup_running){
      tdWarmup.append(el("small","预热中…","task-running"));
    }else if(p.last_warmup_at){
      const reason=warmupLabels[p.last_warmup_reason];
      const statusText=warmupLabels[p.last_warmup_status]||"";
      const text=p.last_warmup_status==="success"
        ?"计时窗口已开启"
        :(reason||statusText);
      const meta=el("small",text,"warmup-meta"+(p.last_warmup_status==="failed"?" danger":""));
      meta.title=`${when(p.last_warmup_at)} · ${statusText}${reason?" · "+reason:""}`;
      tdWarmup.append(meta);
    }else{
      tdWarmup.append(el("small","尚未预热","warmup-meta"));
    }
  }else{
    tdWarmup.append(el("small","—"));
  }

  const tdState=document.createElement("td");
  const stateTop=el("div",null,"state-top");
  stateTop.append(el("em",p.enabled?"已启用":"已停用",p.enabled?"":"off"),el("small","优先级 "+p.priority));
  tdState.append(stateTop);
  if(p.fetched_at)tdState.append(el("small","更新 "+when(p.fetched_at),"state-meta"));

  const tdOps=document.createElement("td");
  const ops=el("div",null,"ops");
  function btn(text,fn,disabled=false,cls="",tip=""){
    const b=el("button",text,cls);b.type="button";b.disabled=disabled;b.onclick=fn;if(tip)b.title=tip;ops.append(b);return b;
  }
  btn("切换",async()=>{
    const exhausted=!!(p.limit_reached||(p.cooldown&&p.cooldown.length));
    const ok=await askConfirm(exhausted
      ?{title:"确认强制切换",body:`档案 ${p.name} 当前无可用额度或处于冷却中，确定要强制切换吗？`,
        hint:"强制切换将立即替换 ~/.codex/auth.json，仅对新启动或续跑的 Codex 会话生效。",okText:"强制切换",danger:true}
      :{title:"确认切换账号",body:`确定将当前活跃账号切换为 ${p.name} 吗？`,
        hint:"切号仅对新启动或续跑的 Codex 会话生效，不影响已打开的旧会话。",okText:"确认切换"});
    if(!ok)return;
    return act("/switch",exhausted?{name:p.name,force:true}:{name:p.name});
  },p.active);
  btn("刷新",()=>act("/quota/refresh",{name:p.name},"POST","正在刷新 "+p.name+" 实时额度…"),false,"","直查该账号最新 5h/7d 余量");
  const more=el("button","···","ops-more-btn");
  more.type="button";more.title="更多操作";more.setAttribute("aria-label","更多操作");
  more.onclick=()=>openOpsMenu(more,[
    {text:"测降智",fn:()=>startTask("fingerprint",p.name),disabled:p.fingerprint_running,tip:"检测该账号，可能消耗 3 至 6 次请求"},
    {text:"刷新令牌",fn:async()=>{
      if(!await askConfirm({title:"确认刷新 OAuth 令牌",body:`确定主动轮换备用账号 ${p.name} 的 OAuth 令牌吗？`,
        hint:"轮换后该账号原有 refresh_token 将失效，仅建议在令牌异常或需要主动保活时使用。",okText:"确认刷新"}))return;
      return act(url+"/refresh",{force:false},"POST","正在刷新 "+p.name+" OAuth 令牌…");
    },disabled:p.active,tip:p.active?"活跃账号由 Codex 自动刷新令牌":"主动轮换该备用账号的 OAuth refresh_token"},
    {text:p.enabled?"停用":"启用",fn:async()=>{
      if(p.enabled&&!await askConfirm({title:"确认停用账号",body:`确定停用账号 ${p.name} 吗？`,
        hint:"停用后将不再参与自动切号、定时预热与自动测降智，可随时重新启用。",okText:"确认停用",danger:true}))return;
      return act(url+"/update",{enabled:!p.enabled});
    }},
    {text:"编辑",fn:()=>edit(p)},
    {text:"删除",fn:async()=>{
      if(!await askConfirm({title:"确认删除档案",body:`确定删除档案 ${p.name} 吗？此操作不可恢复。`,
        hint:"仅删除切换器中的归档记录，当前 ~/.codex/auth.json 保留不变。",okText:"确认删除",danger:true}))return;
      return act(url,undefined,"DELETE");
    },cls:"danger"},
  ]);
  ops.append(more);
  tdOps.append(ops);

  tr.append(tdAcc,tdPlan,tdQuota,tdWarmup,fingerprintCell(p,url),tdState,tdOps);
  return tr;
}
const tasks={
  warmup:{button:"runWarmup",action:"预热",running:"预热中…",done:"预热完成"},
  fingerprint:{button:"runFingerprint",action:"测降智",running:"检测中…",done:"降智检测完成"}
};
let pollTimer,watchUntil=0,loadVersion=0,lastRows=[];
function schedulePoll(delay,dueSoon=false){
  clearTimeout(pollTimer);
  pollTimer=setTimeout(async()=>{
    if(document.hidden||$("authDialog").open)return;
    if(dueSoon)watchUntil=Date.now()+17000;
    if(busy)return schedulePoll(2000);
    try{await load()}catch{schedulePoll(5000)}
  },delay);
}
function updateTasks(status,profiles){
  const finished=[];
  let delay=60000,nextDue=Infinity;
  for(const [kind,task] of Object.entries(tasks)){
    const running=profiles.some(p=>p[kind+"_running"]);
    if(task.active&&!running)finished.push(task.done);
    task.active=running;
    const button=$(task.button);
    button.textContent=running?task.running:"立即"+task.action;
    button.disabled=running||!!task.sending;
    if(running)delay=2000;
    // The scheduler checks due slots every 15 seconds.
    const due=toDate(status["next_"+kind+"_at"])?.getTime();
    if(due>Date.now())nextDue=Math.min(nextDue,due-Date.now()+250);
  }
  if(finished.length){
    watchUntil=0;
    message(finished.join(" · "));
  }
  if(Date.now()<watchUntil)delay=2000;
  schedulePoll(Math.min(delay,nextDue),nextDue<=delay);
}
async function load(){
  const version=++loadVersion;
  const status=await api("/status"),profiles=status.profiles??await api("/profiles");
  if(version!==loadVersion)return profiles;
  updateTasks(status,profiles);
  const p=status.active;
  $("active").textContent=p?.name||"未归档";
  const parts=p?[p.masked_email,planLabel(p),p.account_key].filter(Boolean):[];
  if(p&&(p.limit_reached||(p.cooldown&&p.cooldown.length)))parts.push("已用完 / 冷却中");
  if(p?.quota_error)parts.push("探测失败："+p.quota_error);
  $("detail").textContent=p?parts.join(" · "):"可从当前登录新增档案";
  $("ovQuota").replaceChildren(quotaBlock(p,true));
  $("warmupControls").hidden=!Array.isArray(status.warmup_times);
  $("warmupEnabled").checked=!!status.warmup_enabled;
  renderWarmupChips(status.warmup_times);
  $("nextWarmup").textContent="东八区 · "+(status.next_warmup_at?"下次 "+status.next_warmup_at.slice(5,16).replace("T"," "):"暂无计划");
  $("fingerprintControls").hidden=typeof status.fingerprint_enabled!=="boolean";
  const interval=$("fingerprint_interval_minutes"),minutes=status.fingerprint_interval_minutes;
  if(minutes!=null&&![...interval.options].some(o=>Number(o.value)===minutes)){
    interval.add(new Option(minutes+"m",minutes));
  }
  const modelSel=$("fingerprint_model"),modelVal=status.fingerprint_model;
  if(modelVal&&![...modelSel.options].some(o=>o.value===modelVal)){
    modelSel.add(new Option(modelVal,modelVal));
  }
  if(!savingFingerprint){
    for(const input of fingerprintInputs){
      if(input.type==="checkbox")input.checked=!!status[input.id];
      else if(document.activeElement!==input)input.value=status[input.id]??"";
    }
  }
  $("nextFingerprint").textContent=status.next_fingerprint_at?"下次 "+when(status.next_fingerprint_at):"暂无计划";
  const autoOn=!!status.auto_switch;
  $("autoSwitchToggle").checked=autoOn;
  $("autoSwitchText").textContent=autoOn?"开":"关";
  const mins=typeof status.refresh_minutes==="number"?status.refresh_minutes:30;
  const sel=$("refreshInterval");
  if(![...sel.options].some(o=>Number(o.value)===mins)){
    const opt=document.createElement("option");opt.value=String(mins);opt.textContent=mins+" 分钟";sel.append(opt);
  }
  sel.value=String(mins);
  const latestFetch=profiles.reduce((m,x)=>x.fetched_at&&x.fetched_at>m?x.fetched_at:m,0);
  $("last").textContent=(mins>0?`后台每 ${mins} 分钟刷新`:"后台定时刷新已关闭")+" · 上次更新 "+when(latestFetch||status.daemon?.checked_at||null);
  $("count").textContent="账号列表 · "+profiles.length;
  const list=$("list");
  const keys=profiles.map(p=>JSON.stringify([p,countdown(p.windows?.["5h"]?.resets_at),
    countdown(p.windows?.["7d"]?.resets_at)]));
  if(profiles.length){
    if(!lastRows.length)list.replaceChildren();
    profiles.forEach((p,i)=>{
      const old=list.children[i];
      if(!old)list.append(row(p));
      else if(keys[i]!==lastRows[i]){
        old.replaceWith(row(p));
      }
    });
    while(list.children.length>profiles.length)list.lastElementChild.remove();
  }else{
    const tr=document.createElement("tr"),td=el("td","暂无已归档账号，请点击右上角「＋ 新增账号」","empty");
    td.colSpan=7;tr.append(td);$("list").replaceChildren(tr);
  }
  lastRows=keys;
  return profiles;
}
let busy=false;
async function act(path,data,method,pendingText="正在处理…"){
  if(busy)return;
  busy=true;
  try{
    if(path)message(pendingText,"info",true);
    const result=path?await api(path,data,method):null;
    $("dialog").close();
    const profiles=await load();
    const doneText=result?.message||reasons[result?.reason]||(result?.action==="switch"?"已切换至 "+result.active:path==="/quota/refresh"?(data?.name?"已刷新 "+data.name+" 实时额度":"已刷新全部实时额度"):path?.endsWith("/refresh")?"已刷新 OAuth 令牌":path?"操作完成":"");
    if(doneText)message(doneText,"ok");
    return profiles;
  }catch(err){
    const text=typeof err==="string"?err:"操作失败，请重试";
    if(path==="/switch"&&data?.name&&!data.force&&text.includes("--force")){
      if(await askConfirm({title:"确认强制切换",body:text,hint:"强制切换将忽略额度限制并立即替换当前活跃登录。",okText:"强制切换",danger:true})){
        busy=false;
        return act("/switch",{...data,force:true},method,pendingText);
      }
      return;
    }
    if($("dialog").open)$("problem").textContent=text;
    else message(text,"bad");
  }finally{busy=false}
}
let editing;
function edit(profile){
  editing=profile?.name;
  $("editor").reset();$("problem").textContent="";
  $("create").hidden=!!editing;$("modify").hidden=!editing;
  $("title").textContent=editing?"编辑档案":"新增账号";
  $("alias").required=!!editing;
  $("alias").value=editing||"";$("rank").value=profile?.priority??100;$("note").value=profile?.note||"";
  $("mode").onchange();$("dialog").showModal();
}
$("mode").onchange=()=>{
  const v=$("mode").value;
  $("importBox").hidden=v!=="import";
  const login=!editing&&["login","device"].includes(v);
  $("modify").hidden=!editing&&!login;
  $("submit").textContent=login?"开始登录":v==="save"?"扫描并保存":"保存";
  $("file").value=$("raw").value="";
};
$("editor").onsubmit=async event=>{
  event.preventDefault();
  const name=$("alias").value.trim();
  if(editing)return act("/profiles/"+editing+"/update",{rename:name,note:$("note").value,priority:Number($("rank").value)});
  if(["login","device"].includes($("mode").value))return signIn(name);
  if($("mode").value==="save")return act("/profiles/save",{name});
  try{
    const file=$("file").files[0];
    const text=file?await file.text():$("raw").value;
    const auth=JSON.parse(text);
    return act("/profiles/import",{name,auth});
  }catch{$("problem").textContent="请选择文件或粘贴有效的 auth.json 内容"}
  finally{$("raw").value=$("file").value=""}
};
$("dialog").onclose=()=>$("editor").reset();
let signing=false,jobId;
async function signIn(name){
  if(signing)return;
  signing=true;
  $("problem").textContent="";
  $("progress").hidden=false;
  $("step").textContent="正在启动 Codex…";
  const fields=["alias","note","rank","mode","submit","cancel"];
  fields.forEach(id=>$(id).disabled=true);
  try{
    let job=await api("/login/start",{name,device_auth:$("mode").value==="device",
      note:$("note").value,priority:Number($("rank").value)});
    jobId=job.job_id;
    $("cancel").disabled=false;
    $("cancel").textContent="取消登录";
    while(job.status==="running"){
      $("step").textContent=job.device_code?"在官方页面输入以下设备码，请勿转发":"请在浏览器完成登录并选择空间…";
      if(job.url){$("link").href=job.url;$("link").hidden=false}
      $("code").textContent=job.device_code||"";
      await new Promise(resolve=>setTimeout(resolve,750));
      job=await api("/login/status/"+jobId);
    }
    if(job.status==="success"){
      $("dialog").close();
      await load();
      message("登录成功，已保存档案 "+job.name,"ok");
    }else if(job.status==="cancelled"){
      $("dialog").close();message("登录已取消","info");
    }else throw job.error||(job.status==="timeout"?"登录超时，请重试":"登录失败");
  }catch(err){
    $("problem").textContent=typeof err==="string"?err:"登录状态获取失败";
  }finally{
    signing=false;jobId=null;
    $("progress").hidden=$("link").hidden=true;
    $("link").removeAttribute("href");$("code").textContent="";
    $("cancel").textContent="取消";
    fields.forEach(id=>$(id).disabled=false);
  }
}
$("cancel").onclick=async()=>{
  if(!signing)return $("dialog").close();
  if(!jobId)return;
  $("step").textContent="正在取消…";
  try{await api("/login/cancel/"+jobId,{})}
  catch{$("problem").textContent="取消失败，请检查服务连接"}
};
$("dialog").oncancel=e=>{if(signing){e.preventDefault();$("cancel").click()}};
$("add").onclick=()=>edit();
$("reload").onclick=()=>act();
$("probe").onclick=()=>act("/quota/refresh",{},"POST","正在刷新全部实时额度…");
$("auto").onclick=()=>act("/switch",{auto:true},"POST","正在检查额度并智能切号…");
$("autoSwitchToggle").onchange=e=>{
  const next=e.target.checked;
  act("/settings",{auto_switch:next},"POST",next?"正在开启后台自动切号…":"正在关闭后台自动切号…");
};
const fingerprintInputs=$("fingerprintControls").querySelectorAll("input,select");
let savingFingerprint=null;
for(const input of fingerprintInputs){
  input.onchange=async()=>{
    const value=input.type==="checkbox"?input.checked:input.id==="fingerprint_interval_minutes"?Number(input.value):input.value.trim();
    for(const field of fingerprintInputs)field.disabled=true;
    savingFingerprint=api("/settings",{[input.id]:value});
    try{await savingFingerprint}
    catch(err){message(err,"bad")}
    finally{
      savingFingerprint=null;
      for(const field of fingerprintInputs)field.disabled=false;
      await load().catch(err=>message(err,"bad"));
    }
  };
}
async function startTask(kind,name){
  const task=tasks[kind],button=$(task.button);
  if(task.sending)return;
  task.sending=true;
  button.disabled=true;
  try{
    if(kind==="fingerprint")await savingFingerprint;
    const job=await api("/"+kind,name?{name}:{});
    if(job.started||job.already_running.length){
      task.active=true;
      button.textContent=task.running;
      message(job.started?"已在后台开始"+task.action+"…":task.running,"info");
      schedulePoll(2000);
    }else message("暂无参与"+task.action+"的账号","info");
    await load();
  }catch(err){message(err,"bad")}
  finally{task.sending=false;button.disabled=!!task.active}
}
$("runFingerprint").onclick=()=>startTask("fingerprint");
$("warmupEnabled").onchange=e=>{
  const next=e.target.checked;
  e.target.checked=!next;
  act("/settings",{warmup_enabled:next});
};
function addPickedWarmupTime(){
  const raw=($("warmupTimePick").value||"").trim().slice(0,5);
  if(!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(raw))return message("请先选择有效时间","bad");
  if(currentWarmupTimes.includes(raw))return message("时间点 "+raw+" 已存在","info");
  act("/settings",{warmup_times:[...currentWarmupTimes,raw]},"POST","正在添加 "+raw+"…");
}
$("addWarmupTime").onclick=addPickedWarmupTime;
$("warmupTimePick").onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();addPickedWarmupTime()}};
$("runWarmup").onclick=()=>startTask("warmup");
$("refreshInterval").onchange=e=>{
  const mins=Number(e.target.value);
  act("/settings",{refresh_minutes:mins},"POST",mins===0?"正在关闭后台定时刷新…":`正在设置每 ${mins} 分钟刷新…`);
};
function openAuth(errMsg=""){
  $("authErr").textContent=errMsg;
  $("authPass").value="";
  if(!$("authDialog").open)$("authDialog").showModal();
  $("authPass").focus();
}
let confirmResolver=null;
function closeConfirm(result){
  const dlg=$("confirmDialog");
  if(dlg.open)dlg.close();
  if(confirmResolver){const r=confirmResolver;confirmResolver=null;r(result)}
}
function askConfirm({title,body,hint="",okText="确定",danger=false}){
  if(confirmResolver)closeConfirm(false);
  $("confirmTitle").textContent=title;
  $("confirmBody").textContent=body;
  $("confirmHint").textContent=hint;
  $("confirmHint").hidden=!hint;
  const ok=$("confirmOk");
  ok.textContent=okText;
  ok.className=danger?"danger-solid":"primary";
  const dlg=$("confirmDialog");
  dlg.showModal();
  ok.focus();
  return new Promise(resolve=>{confirmResolver=resolve});
}
$("confirmCancel").onclick=()=>closeConfirm(false);
$("confirmOk").onclick=()=>closeConfirm(true);
$("confirmDialog").oncancel=e=>{e.preventDefault();closeConfirm(false)};
$("confirmDialog").onclick=e=>{if(e.target===$("confirmDialog"))closeConfirm(false)};
if(AUTH_REQUIRED)$("lockBtn").hidden=false;
$("lockBtn").onclick=()=>{
  localStorage.removeItem("switcher");
  openAuth("已锁定，请重新输入访问密码");
};
$("authDialog").oncancel=e=>e.preventDefault();
$("authForm").onsubmit=async e=>{
  e.preventDefault();
  const pwd=$("authPass").value.trim();
  if(!pwd)return;
  localStorage.setItem("switcher",pwd);
  $("authErr").textContent="";
  try{
    await api("/health");
    $("authDialog").close();
    const profiles=await act();
    if(profiles){
      const now=Date.now()/1000;
      if(!tasks.warmup.active&&!tasks.fingerprint.active&&profiles.some(p=>p.enabled&&(!p.fetched_at||now-p.fetched_at>60))){
        await act("/quota/refresh",{},"POST","正在自动刷新实时额度…");
      }
    }
  }catch(err){
    localStorage.removeItem("switcher");
    $("authErr").textContent=typeof err==="string"?err:"访问密码错误，请重试";
    $("authPass").select();
  }
};

// Populate Agent HTTP API & CLI docs
const BASE=location.origin;
const CLI=CLI_CMD||`cd "${PROJECT_DIR}" && "${PYTHON_BIN}" -m codex_switcher`;
$("baseUrl").textContent=BASE;
$("httpHealth").textContent=`curl -sS ${BASE}/health`;
$("httpStatus").textContent=`curl -sS ${BASE}/status`;
$("httpList").textContent=`curl -sS ${BASE}/profiles`;
$("httpProbe").textContent=`# 刷新全部已启用账号\ncurl -sS -X POST ${BASE}/quota/refresh -H "Content-Type: application/json" -d '{}'\n# 仅刷新单个账号\ncurl -sS -X POST ${BASE}/quota/refresh -H "Content-Type: application/json" -d '{"name":"<档案名>"}'`;
$("httpAuto").textContent=`curl -sS -X POST ${BASE}/switch -H "Content-Type: application/json" -d '{"auto":true}'`;
$("httpManual").textContent=`# 安全切换（目标无额度时拒绝）\ncurl -sS -X POST ${BASE}/switch -H "Content-Type: application/json" -d '{"name":"<档案名>"}'\n# 强制切换\ncurl -sS -X POST ${BASE}/switch -H "Content-Type: application/json" -d '{"name":"<档案名>","force":true}'`;
$("cliStatus").textContent=`${CLI} status`;
$("cliList").textContent=`${CLI} list`;
$("cliProbe").textContent=`# 刷新全部已启用账号\n${CLI} probe\n# 仅刷新单个账号\n${CLI} probe <档案名>`;
$("cliAuto").textContent=`${CLI} switch --auto`;
$("cliManual").textContent=`# 安全切换\n${CLI} switch <档案名>\n# 强制切换\n${CLI} switch <档案名> --force`;

let activeTab="cli";
function setTab(which){
  activeTab=which;
  const isHttp=which==="http";
  $("tabHttp").classList.toggle("active",isHttp);
  $("tabCli").classList.toggle("active",!isHttp);
  $("tabHttp").setAttribute("aria-selected",String(isHttp));
  $("tabCli").setAttribute("aria-selected",String(!isHttp));
  $("panelHttp").hidden=!isHttp;
  $("panelCli").hidden=isHttp;
}
$("tabHttp").onclick=()=>setTab("http");
$("tabCli").onclick=()=>setTab("cli");

async function copyText(text,okMsg="已复制"){
  try{await navigator.clipboard.writeText(text);message(okMsg,"ok")}
  catch{message("复制失败，请手动选中复制","bad")}
}
document.querySelectorAll("[data-copy]").forEach(b=>{
  b.onclick=()=>copyText($(b.dataset.copy)?.textContent||"","已复制命令");
});
$("copyDoc").onclick=()=>{
  const md=activeTab==="http"
    ?`# Codex Switcher · HTTP API 调用指南（Agent）\n\n基础地址：${BASE}\n响应格式：成功 {"ok": true, "data": ...}（UTF-8 原文），失败 {"ok": false, "error": "..."}。\n若服务设置了 --token，请附带请求头 Authorization: Bearer <令牌>。\n\n## 1. 健康检查\n\`\`\`bash\n${$("httpHealth").textContent}\n\`\`\`\n\n## 2. 查看当前状态与恢复时间\n\`\`\`bash\n${$("httpStatus").textContent}\n\`\`\`\n\n## 3. 查看全部账号列表\n\`\`\`bash\n${$("httpList").textContent}\n\`\`\`\n\n## 4. 刷新实时额度（直查官方接口）\n\`\`\`bash\n${$("httpProbe").textContent}\n\`\`\`\n\n## 5. 自动切号（撞额度主入口）\n\`\`\`bash\n${$("httpAuto").textContent}\n\`\`\`\n\n## 6. 指定账号切号\n\`\`\`bash\n${$("httpManual").textContent}\n\`\`\`\n\n## 调度决策规则\n- data.all_exhausted == false 且 action == "switch"：已切至有余量账号 data.active，立即重开/续跑 Codex 会话。\n- data.all_exhausted == false 且 action == "stay"：当前账号仍有余量。\n- data.all_exhausted == true：所有启用账号均已耗尽，已切至最快恢复账号 data.active；暂停派活，按 data.retry_after_seconds / data.next_reset_iso（建议加 30-60s 缓冲）延后调度，并透传 data.message。\n- 切号仅对新启动或续跑的 Codex 会话生效；严禁直接手改 ~/.codex/auth.json。\n`
    :`# Codex Switcher · CLI 调用指南（Agent）\n\n退出码 0 输出纯 JSON（无 ok/data 外层），退出码 1 输出 {"error": "..."}。\n\n## 1. 查看当前状态\n\`\`\`bash\n${$("cliStatus").textContent}\n\`\`\`\n\n## 2. 查看全部账号列表\n\`\`\`bash\n${$("cliList").textContent}\n\`\`\`\n\n## 3. 刷新实时额度\n\`\`\`bash\n${$("cliProbe").textContent}\n\`\`\`\n\n## 4. 自动切号（撞额度主入口）\n\`\`\`bash\n${$("cliAuto").textContent}\n\`\`\`\n\n## 5. 指定账号切号\n\`\`\`bash\n${$("cliManual").textContent}\n\`\`\`\n\n## 调度决策规则\n- all_exhausted == false 且 action == "switch"：已切至有余量账号 active，立即重开/续跑 Codex 会话。\n- all_exhausted == false 且 action == "stay"：当前账号仍有余量。\n- all_exhausted == true：所有启用账号均已耗尽，已切至最快恢复账号 active；暂停派活，按 retry_after_seconds / next_reset_iso（建议加 30-60s 缓冲）延后调度，并透传 message。\n- 切号仅对新启动或续跑的 Codex 会话生效；严禁直接手改 ~/.codex/auth.json。\n`;
  copyText(md,activeTab==="http"?"已复制整份 HTTP API 文档":"已复制整份 CLI 文档");
};

(async()=>{
  if(AUTH_REQUIRED&&!localStorage.getItem("switcher")){
    openAuth();
    return;
  }
  const profiles=await act();
  if(!profiles)return schedulePoll(60000);
  const now=Date.now()/1000;
  if(!tasks.warmup.active&&!tasks.fingerprint.active&&profiles.some(p=>p.enabled&&(!p.fetched_at||now-p.fetched_at>60))){
    await act("/quota/refresh",{},"POST","正在自动刷新实时额度…");
  }
})();
document.addEventListener("visibilitychange",()=>{
  if(!document.hidden)schedulePoll(0);
});
