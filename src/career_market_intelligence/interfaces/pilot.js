// Input stays in the current tab. Each local request uses a temporary workspace.
const token=document.currentScript.nonce;
const el=id=>document.getElementById(id);
const view=el("view");
const esc=value=>String(value??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const date=config.date?.split("-").reverse().join(".");
const number=n=>n.toLocaleString("ru-RU");
const plural=(n,forms=["вакансия","вакансии","вакансий"])=>number(n)+" "+forms[n%100>=11&&n%100<=14?2:n%10===1?0:n%10>=2&&n%10<=4?1:2];
const modes={remote:"Удалённо",hybrid:"Гибрид",onsite:"Офис",remote_possible:"Возможна удалёнка",travel:"Разъезды",unknown:"Нет данных"};
const skills={
 security:"Информационная безопасность",documentation:"Документация",vulnerability_management:"Управление уязвимостями",system_design:"Проектирование систем",
 linux:"Linux",fstec:"Требования ФСТЭК",network_security:"Сетевая безопасность",personal_data_protection:"Защита персональных данных",kii:"КИИ",
 cryptography:"Криптография",communication:"Коммуникация",threat_modeling:"Моделирование угроз",endpoint_protection:"Защита конечных устройств",python:"Python",
 ci_cd:"CI/CD",model_evaluation:"Оценка моделей",monitoring:"Мониторинг",ai_agents:"ИИ-агенты",ai_agent_tools:"Инструменты ИИ-агентов",
 vector_databases:"Векторные базы данных",team_leadership:"Руководство командой",hiring:"Найм",mentoring:"Наставничество",roadmap:"Дорожная карта",
 stakeholder_management:"Работа с заинтересованными сторонами",ai_strategy:"Стратегия ИИ",budget_management:"Управление бюджетом",llm_eval:"Оценка LLM",
 prompt_engineering:"Разработка промптов",embeddings:"Эмбеддинги",inference:"Инференс",fine_tuning:"Дообучение",classical_ml:"Классическое машинное обучение",
 cv:"Компьютерное зрение",voice_ai:"Голосовые технологии",microservices:"Микросервисы",distributed_systems:"Распределённые системы",cloud:"Облачные технологии",
 observability:"Наблюдаемость",architecture_docs:"Архитектурная документация",system_integration:"Интеграция систем",english:"Английский язык",project_delivery:"Ведение проектов",
 business_analysis:"Бизнес-анализ",experimentation:"Эксперименты",technical_presales:"Технический пресейл",cost_estimation:"Оценка затрат",data_engineering:"Инженерия данных",
 security_operations:"Операционная безопасность",penetration_testing:"Тестирование на проникновение",incident_response:"Реагирование на инциденты",threat_intelligence:"Анализ угроз",
 security_audit:"Аудит ИБ",security_risk:"Оценка рисков ИБ",security_certification:"Сертификация ИБ",security_policy:"Политики ИБ",container_security:"Защита контейнеров",
 digital_forensics:"Цифровая криминалистика",soc_process:"Процессы SOC",network_segmentation:"Сегментация сети",gos_sopka:"ГосСОПКА",ids_ips:"IDS/IPS",tcp_ip:"TCP/IP",
 rest_api:"REST API",iso_27001:"ISO 27001",mitre_attack:"MITRE ATT&CK",active_directory:"Active Directory",appsec:"AppSec",devsecops:"DevSecOps"
};
for(const name of "PyTorch MLOps Kubernetes Docker Git FastAPI PostgreSQL Redis LangChain LangGraph Qdrant Backend MLflow Airflow Pandas NumPy Windows Ansible Terraform Firewall n8n".split(" "))skills[name.toLowerCase()]=name;
const label=k=>esc(Object.hasOwn(skills,k)?skills[k]:k.toUpperCase().replaceAll("_"," "));
const fmt=ms=>ms.map(k=>modes[k]).join(", ");
const years=["Нет данных","Без опыта","1–3 года","3–6 лет","Более 6 лет"];
const countsLabels=["Все из списка","Часть","Ни одного","Нет данных о требованиях"];
const btn=(action,text,style="")=>`<button type="button" class="${style}" data-go="${action}">${esc(text)}</button>`;
const table=(heads,rows,stacked=false)=>`<div class="scroll"><table><thead><tr>${heads.map(h=>`<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map(r=>"<tr>"+r.map((c,i)=>`<td${stacked&&i?` data-label="${heads[i]}"`:""}>${c}</td>`).join("")+"</tr>").join("")}</tbody></table></div>`;
// Apply to escaped text or formatted numbers only, never to HTML attributes.
const stylePercent=text=>text.replace(/\(\d+(?:,\d+)?%\)|\d+(?:,\d+)?%/g,'<span class="pct">$&</span>');
const headline=(title,sub,control="")=>`<div class="headline"><div><h1>${esc(title)}</h1><p>${stylePercent(esc(sub))}</p></div><div class="actions">${control}</div></div>`;
let previousRole=null;
let role="",market=null,files=[],reports=[],current=0,settings={years:null,modes:[]},own=null;
let page=0,filter=-1,busy=false,closed=false,seq=0,backPage="personal",exportType="market";
const ratings=new Map();
const report=()=>reports[current];
const conditions=()=>[settings.years===null?"Стаж не задан":`Стаж в роли — ${settings.years} г.`,fmt(settings.modes)||"Все форматы"].join(" · ");
function status(text="",error=false){
 if(closed)return;
 el("status").hidden=!text;
 el("status").className=error?"warn":"";
 el("status").textContent=text;
}
function show(html,chooser=false){
 status();
 el("paper").replaceChildren();
 el("role").textContent=chooser?"Career Market Intelligence":(role||"Свои вакансии")+"  ⌄";
 el("role").disabled=chooser;
 view.innerHTML=html;
 view.focus({preventScroll:true});
 window.scrollTo(0,0);
}
function home(){
 const list=Object.entries(config.roles);
 const largest=Math.max(1,...list.map(x=>x[1]));
 show(headline(files.length?"Сменить профессию":"Какая профессия вас интересует?",files.length?"Сравним загруженное резюме с требованиями другой профессии.":list.length?"Выберите профессию, чтобы увидеть требования работодателей. Резюме можно добавить позже.":"В этой установке нет среза. Подключите комплект рынка или выберите профессию для своих вакансий.")+
 (list.length?`<div class="grid start"><section class="card dark"><div><strong>СРЕЗ РЫНКА</strong><br><big>${number(config.total)}</big><p>вакансий в корпусе</p></div>
 <div class="chart" aria-hidden="true">${list.map(([r,n])=>`<span class="${r===role?"active":""}" style="height:${n*100/largest}%" title="${esc(r)}"></span>`).join("")}</div>
 <div><h2>${date}</h2><p>${plural(list.length,["профессия","профессии","профессий"])} в ИИ и ИБ</p><p>Одна вакансия может включать задачи нескольких профессий.</p></div></section>
 <div class="card roles">${list.map(([r,n],i)=>btn("role:"+i,r,r===role?"active":"").replace("</button>",`<span>${countShare(n,config.total)}</span></button>`)).join("")}</div></div>
 <p class="below">Вакансии собраны к указанной дате. Неизвестно, какие из них ещё открыты.</p>`:
 `<div class="card roles">${config.own.map((name,i)=>btn("manual:"+i,name)).join("")}</div>`),true);
}
async function post(path,payload={}){
 const response=await fetch(path,{method:"POST",headers:{"X-CMI":token,"Content-Type":"application/json"},body:JSON.stringify(payload)});
 const data=await response.json();
 if(!response.ok)throw Error(data.error||"Перезапустите локальный сеанс.");
 return data;
}
async function task(fn,onFail){
 if(busy||closed)return;
 const id=++seq;
 busy=true;view.inert=true;
 status("Обработка на этом устройстве…");
 try{const commit=await fn();if(!closed&&id===seq){status();commit()}}
 catch(err){
  if(closed||id!==seq)return;
  const message=err instanceof TypeError?"Проверьте, запущен ли CMI, и повторите попытку.":err.message;
  if(onFail)onFail(message);else{status(message,true);window.scrollTo(0,0)}
 }finally{busy=false;view.inert=false}
}
const run=(resume,jobRole,opts,jobs=[])=>post("/run",{prepared:jobs.length===0,role:jobRole,consent:true,resume,jobs,...opts});
async function recalc(newRole,opts,inputs){
 const results=[];
 for(const file of inputs)results.push(await run(file,newRole,opts));
 return results;
}
function selectRole(r){
 if(r===role&&market)return files.length?personal():overview();
 task(async()=>{
  const summary=await post("/market",{role:r});
  const opts={years:null,modes:settings.modes};
  const next=await recalc(r,opts,files);
  return ()=>{
   previousRole=report()?{name:role,counts:reports.map(item=>item.rows.filter(row=>coverage(row,item).group===0).length),total:market.count}:null;
   role=r;market=summary;settings=opts;reports=next;own=null;resetList();
   if(files.length)personal();else overview();
  };
 });
}
function resetList(){filter=-1;page=0;ratings.clear()}
const percentFormat=new Intl.NumberFormat("ru-RU",{maximumFractionDigits:1});
function countShare(n,total,tenths,showTotal=false){
 if(!total)return number(n)+" (—)";
 const percent=tenths===undefined?100*n/total:tenths/10;
 const value=number(n)+(showTotal?" из "+number(total):"")+" ("+percentFormat.format(percent)+"%)";
 return showTotal?value:stylePercent(value);
}
const fraction=(n,total)=>countShare(n,total,undefined,true);
// Mutually exclusive buckets only. Distribute the rounding remainder in tenths
// so the visible values total 100%. Keep required skills independently rounded.
function distribution(counts,keepFirst=false){
 const total=counts.reduce((sum,n)=>sum+n,0);
 if(!total)return counts.map(n=>countShare(n,total));
 const parts=counts.map(n=>Math.floor(1000*n/total));
 if(keepFirst)parts[0]=Math.round(1000*counts[0]/total);
 const left=1000-parts.reduce((sum,n)=>sum+n,0);
 const order=counts.map((n,i)=>({i,rem:1000*n%total})).slice(keepFirst?1:0);
 order.sort((a,b)=>b.rem-a.rem);
 for(const {i} of order.slice(0,left))parts[i]++;
 return counts.map((n,i)=>countShare(n,total,parts[i]));
}
function metric(text,n,value){
 return `<div class="metric"><span>${text}</span><div class="track"><div style="width:${100*n/Math.max(1,market.count)}%"></div></div><b>${value}</b></div>`;
}
const rolesRu={
 "AI Solutions Architect":"архитектора ИИ-решений",
 "AI Engineering Lead":"руководителя разработки ИИ",
 "Applied AI / FDE":"инженера по внедрению ИИ",
 "Cybersecurity Architect":"архитектора ИБ",
 "Cybersecurity Engineer":"инженера ИБ",
 "Security Operations / Incident Response":"аналитика SOC и реагирования на инциденты",
 "Security Governance / Risk / Compliance":"специалиста по управлению рисками и соответствию в ИБ",
 "Cybersecurity Engineering Lead":"руководителя инженерной команды ИБ"
};
const marketTitle=()=>plural(market.count)+" с задачами "+(rolesRu[role]||role);
const marketNote=()=>market.mixed===market.count&&market.count?
 "Все позиции включают и смежные роли. Открыты ли эти вакансии сейчас, неизвестно.":
 `В ${fraction(market.mixed,market.count)} позиций есть задачи смежных ролей. Статус вакансий неизвестен.`;
const skillHeads=["Навык","Обязательно ↓","Желательно","Неясно","Не упомянуто"];
function skillTable(m,compact=false){
 const rows=[...m.skills].sort((a,b)=>b[1]-a[1]||b[2]-a[2]||label(a[0]).localeCompare(label(b[0]),"ru"))
  .map(([k,required,wanted,unknown])=>[label(k),...distribution(
   [required,wanted,unknown,m.count-required-wanted-unknown],true)]);
 const first=compact&&rows.length>6;
 return `<div class="skills">${table(skillHeads,first?rows.slice(0,6):rows,true)}
 ${first?`<details><summary>Остальные навыки (${rows.length-6})</summary>${table(skillHeads,rows.slice(6),true)}</details>`:""}</div>`;
}
const skillNote=m=>`Число и доля вакансий из ${number(m.count)}. В каждой строке 100%. «Неясно» означает, что навык упомянут без уровня требования. «Не упомянуто» означает, что CMI не нашёл навык.`;
const modeNote="В одной вакансии могут быть указаны несколько форматов, поэтому сумма долей может превышать 100%.";
const yearRows=m=>{
 const values=distribution(m.years);
 return [1,2,3,4,0].map(i=>[years[i],m.years[i],values[i]]);
};
const modeRows=m=>Object.entries(m.modes).filter(([,n])=>n)
 .sort(([a,n],[b,k])=>a==="unknown"?1:b==="unknown"?-1:k-n)
 .map(([k,n])=>[modes[k],n,countShare(n,m.count)]);
function overview(){
 const m=market;
 if(!m)return home();
 const pairs=m.pairs.map(([a,b,n])=>`<div>${label(a)} + ${label(b)} · <b>${countShare(n,m.count)}</b></div>`);
 const more=pairs.length?`<div class="notice below"><b>Встречаются вместе</b>${pairs[0]}${pairs.length>1?`<details><summary>Ещё сочетания</summary>${pairs.slice(1).join("")}</details>`:""}<small>Среди 30 самых частых навыков, по всем уровням требований.</small></div>`:"";
 show(headline(marketTitle(),marketNote(),report()?btn("personal","К моему отчёту","primary"):btn("upload","Добавить резюме","primary"))+
 (m.count?`<div class="grid overview"><section class="card"><h2>Какие навыки чаще всего обязательны</h2><p class="small">${stylePercent(skillNote(m))}</p>${skillTable(m,true)}${more}</section>
 <div class="stack"><section class="card"><h2>Стаж</h2>${yearRows(m).map(row=>metric(...row)).join("")}</section>
 <section class="card"><h2>Формат работы</h2>${modeRows(m).map(row=>metric(...row)).join("")}<small>${stylePercent(modeNote)}</small></section></div></div>
 <div class="row below"><small>В этом срезе нет данных о зарплате.</small><div class="actions">${btn("jobs","Свои вакансии")}${btn("saveMarket","Сохранить срез")}</div></div>`:
 `<div class="notice">Нет позиций в этом срезе. ${btn("home","Сменить профессию")}</div>`));
}
function encode(file,cv=false){
 return new Promise((resolve,reject)=>{
  const reader=new FileReader(),ext=file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  if(!file.size||file.size>(!cv&&ext===".jsonl"?20:10)*1048576)return reject(Error("Проверьте размер файла."));
  reader.onload=()=>resolve({title:cv?"":file.name.replace(/\.[^.]*$/,""),ext,data:reader.result.split(",")[1]});
  reader.onerror=()=>reject(Error("Не удалось открыть файл."));
  reader.readAsDataURL(file);
 });
}
function upload(second=false,error=""){
 const cancel=report()?"personal":market?"market":"home";
 const title=second?"Добавьте вторую версию резюме":market?"Сравните резюме с вакансиями":"Добавьте резюме для своих вакансий";
 show(headline(error?"Не удалось прочитать резюме":title,role+(market?` · ${plural(market.count)} · ${date}`:""),btn(cancel,report()?"К моему отчёту":market?"Вернуться к рынку":"Отменить"))+
 (error?`<p class="notice warn">${esc(error)} Выбранная профессия и предыдущие результаты сохранены.</p>`:"")+
 `<div class="grid"><div class="card"><div class="drop" id="drop"><b>Перетащите файл сюда</b><p>PDF с текстом, DOCX, TXT или MD · до 10 МиБ</p>
 <input type="file" id="cv" accept=".pdf,.docx,.txt,.md" hidden>${btn("pick","Выбрать файл","primary")}</div>
 <label for="cvText"><b>Или вставьте текст резюме</b></label><textarea id="cvText" placeholder="Опыт, задачи и результаты проектов"></textarea>${btn("text","Сравнить текст")}</div>
 <aside class="card"><h2>Как это работает</h2><h3>Данные остаются на устройстве</h3><p>Контакты можно убрать заранее. Выбирая файл или отправляя текст, вы разрешаете локальную обработку.</p>
 <h3>${second?"Сравним обе версии":"Анализ начнётся сразу"}</h3><p>${second?"Первая версия остаётся в сеансе. Сравнение пройдёт на той же выборке.":market?"Резюме сопоставим с требованиями выбранной профессии.":"После чтения резюме добавьте свои вакансии."}</p>
 <h3>Вы управляете сеансом</h3><p>Резюме можно убрать в любой момент. Обновление страницы очищает сеанс.</p></aside></div>`);
 const submit=file=>task(async()=>{
  const data=await encode(file,true);
  if(!market)return ()=>{files=[data];own=null;jobsForm()};
  const next=await run(data,role,settings);
  return ()=>{
   files=second?[files[0],data]:[data];reports=second?[reports[0],next]:[next];
   own=null;previousRole=null;current=second?1:0;resetList();
   if(second)compare();else personal();
  };
 },msg=>{
  const draft=el("cvText").value;
  upload(second,msg);
  el("cvText").value=draft;
 });
 el("cv").onchange=e=>{if(e.target.files[0])submit(e.target.files[0])};
 el("drop").ondragover=e=>{e.preventDefault();el("drop").classList.add("over")};
 el("drop").ondragleave=()=>el("drop").classList.remove("over");
 el("drop").ondrop=e=>{e.preventDefault();if(e.dataTransfer.files.length===1)submit(e.dataTransfer.files[0]);else status("Выберите одно резюме.",true)};
 view.querySelector('[data-go="text"]').onclick=()=>{
  const text=el("cvText").value.trim();
  if(text)submit(new File([text],"resume.txt"));else status("Вставьте текст резюме.",true);
 };
}


const keysAt=(row,level)=>Object.keys(row.skills).filter(k=>row.skills[k]===level);
const mentioned=(r,k)=>Object.hasOwn(r.quotes,k);
function coverage(row,r){
 const list=keysAt(row,2),hits=list.filter(k=>mentioned(r,k)).length;
 return {group:!list.length?3:hits===list.length?0:hits?1:2,hits,total:list.length,
         ratio:list.length?hits/list.length:null};
}
const similarity=c=>c.ratio===null?"—":percentFormat.format(100*c.ratio)+"%";
// Decorate once, compare exact ratios before rounding, preserve Q6 order on ties.
function rankedRows(r,group=-1){
 return chosen(r).map(row=>({row,c:coverage(row,r)}))
  .filter(item=>group<0||item.c.group===group)
  .sort((a,b)=>(b.c.ratio??-1)-(a.c.ratio??-1));
}
function sourceLink(row,full=false){
 if(!row.url)return "";
 const host=/^https:\/\/(hh\.ru|career\.habr\.com|dreamjob\.ru)\/[a-z0-9/]+$/.exec(row.url)?.[1];
 if(!host)return "";
 const text=full?"Открыть вакансию на "+host:host;
 return `<a class="source" href="${esc(row.url)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer" aria-label="Открыть вакансию ${esc(row.title)} на ${host}">${text} ↗</a>`;
}
function fit(row,opts=settings){
 const mode=!opts.modes.length||row.modes.some(k=>opts.modes.includes(k))?1:
   row.modes.some(k=>["remote_possible","unknown"].includes(k))?0:-1;
 const time=opts.years===null?1:row.band==="check"?-1:row.band==="unknown"?0:1;
 return Math.min(mode,time);
}
const chosen=r=>r.rows.filter(row=>fit(row)===1);
function groups(r){
 const counts=[0,0,0,0];
 for(const row of chosen(r))counts[coverage(row,r).group]++;
 return counts;
}
function gaps(r){
 const demand=new Map();
 for(const row of chosen(r))for(const k of keysAt(row,2)){
  if(!mentioned(r,k))demand.set(k,(demand.get(k)||0)+1);
 }
 return [...demand.entries()].sort((a,b)=>b[1]-a[1]||label(a[0]).localeCompare(label(b[0]),"ru"));
}
const tag=(text,warn=false)=>`<span class="tag${warn?" warn":""}">${stylePercent(esc(text))}</span>`;
function panel(shares){
 return `<section class="band"><h3>Вакансии по совпадению обязательных навыков с резюме</h3><div class="stats">${shares.map((value,i)=>`<div><strong>${value}</strong><p>${countsLabels[i]}</p></div>`).join("")}</div></section>`;
}
function personal(){
 const r=report();
 if(!r)return overview();
 const rows=chosen(r),missing=gaps(r),shares=distribution(groups(r));
 const unknown=r.rows.filter(row=>fit(row)===0).length;
 show(headline("Ваше резюме и "+plural(rows.length),`Резюме ${current+1} · ${role} · ${conditions()}`,btn("prefs","Уточнить условия"))+
 (settings.modes.length||settings.years!==null?`<p>В исходном срезе ${plural(market.count)}. Недостаточно данных об условиях у ${countShare(unknown,market.count)}. ${btn("clearPrefs","Сбросить условия","plain")}</p>`:"")+
 (previousRole?`<div class="notice below"><b>Смена профессии · то же резюме</b>
 <p>Все выделенные обязательные навыки найдены для ${stylePercent(fraction(r.rows.filter(row=>coverage(row,r).group===0).length,market.count))} позиций.
 По профессии ${esc(previousRole.name)} — для ${stylePercent(fraction(previousRole.counts[current],previousRole.total))}. Сравнение без фильтров. Стаж для новой роли задаётся отдельно.</p>
 ${btn("previous","К предыдущей профессии","plain")}</div><br>`:"")+
 panel(shares)+`<div class="grid"><section class="card"><h2>Какие позиции стоит изучить</h2>
 <div id="filters" class="filters" role="group" aria-label="Совпадение обязательных навыков">
 ${["Все позиции","Все навыки","Часть","Ни одного","Нет данных"].map((name,i)=>
   `<button type="button" data-go="filter:${i-1}" aria-pressed="${filter===i-1}">${name} <span>${i?shares[i-1]:countShare(rows.length,rows.length)}</span></button>`).join("")}</div>
 <small>Сходство — доля обязательных навыков, найденных в резюме. Если требования не выделены, процент не рассчитывается.</small>
 <div id="list"></div></section>
 <div class="stack"><section class="card"><h2>Что стоит уточнить</h2><p>В скольких вакансиях обязателен навык, который CMI не нашёл в резюме</p>
 ${missing.slice(0,5).map(([k,n])=>`<div class="entry row"><b>${label(k)}</b>${tag(fraction(n,rows.length),true)}</div>`).join("")||"Таких требований не найдено."}
 <div class="below">${btn("plan","Как доработать резюме","primary")}</div></section>
 <section class="card"><h3>Что распознано в резюме</h3><small>${Object.keys(r.quotes).map(label).join(", ")||"Знакомых навыков не найдено. Проверьте текст."}</small></section></div></div>
 <div class="actions below">${btn("market","Рынок")}${btn(reports.length===2?"compare":"second","Сравнить версии")}
 ${reports.length===2?btn("switch","К резюме "+(2-current)):""}${btn("jobs","Свои вакансии")}${btn("forget","Убрать резюме")}${btn("save","Сохранить отчёт")}</div>
 <p class="below small">Учитываются упоминания в резюме. Они не подтверждают уровень владения навыком. При равном проценте учитывается приоритет разбора с учётом требований и условий. Это не прогноз найма.</p>`);

 listPage();
}
function setGroup(value){
 filter=value;page=0;
 for(const button of el("filters").querySelectorAll("button"))
  button.setAttribute("aria-pressed",String(button.dataset.go==="filter:"+value));
 listPage();
}
function listPage(){
 const rows=rankedRows(report(),filter),start=page*10;
 const entries=rows.slice(start,start+10).map(({row,c})=>[
  `<div class="position">${btn("detail:"+row.id,row.title+" →","plain")}${sourceLink(row)}</div>`,
  `<span class="score">${stylePercent(similarity(c))}</span>`,esc(fmt(row.modes)),esc(row.years||"Нет данных"),
  tag(c.total?c.hits+" из "+c.total:"—",c.group>0)
 ]);
 el("list").innerHTML=entries.length?table(["Позиция","Сходство ↓","Формат","Стаж","Навыки"],entries)+
 `<div class="row below">${page?btn("prev","Назад"):""}<small>${start+1}–${start+entries.length} из ${rows.length}</small>${start+10<rows.length?btn("next","Далее"):""}</div>`:"<p class='below'>Нет позиций. Измените условия или выберите другую группу.</p>";
}
function detail(id){
 const r=report(),row=r.rows.find(x=>x.id===id),c=coverage(row,r);
 const missing=keysAt(row,2).filter(k=>!mentioned(r,k));
 const blocks=[2,1,0].map(level=>{
  const list=keysAt(row,level);
  if(!list.length)return "";
  return `<section class="card"><div class="row"><h2>${["Уровень не указан","Желательные навыки","Обязательные навыки"][level]}</h2>${level===2?tag(fraction(c.hits,c.total)):""}</div>${list.map(k=>`<div class="entry"><b>${label(k)}</b><p>${mentioned(r,k)?"«"+esc(r.quotes[k])+"»":tag("Нет примера в резюме",true)}</p></div>`).join("")}</section>`;
 }).join("");
 const vote=`<label>Моё решение<select id="vote">${[["","Без оценки"],["yes","Откликнусь"],["maybe","Уточню"],["no","Пропущу"]].map(([v,s])=>`<option value="${v}" ${ratings.get(id)===v?"selected":""}>${s}</option>`).join("")}</select></label>`;
 show(headline("Позиция "+row.title,[c.total?"Сходство "+similarity(c):"Сходство не определено",role,fmt(row.modes),row.years||"Стаж не указан"].join(" · "),sourceLink(row,true)+btn("personal","К моему отчёту"))+
 `<div class="grid"><div class="stack">${blocks||"Требования к навыкам не выделены."}</div><div class="stack">
 <aside class="card"><h2>Что проверить</h2><p>${missing.length?`В обязательных требованиях есть ${missing.map(label).join(", ")}. Если вы выполняли такие задачи, опишите свою роль и результат.`:"Уточните содержание обязанностей и ожидаемый уровень владения навыками."}</p>
 <p>${settings.years===null?"Стаж в роли пока не указан.":row.band==="unknown"?"Требования к стажу неизвестны.":"Указанный стаж соответствует минимальному условию."}</p>
 ${btn("plan","Открыть рекомендации","primary")}</aside>
 <aside class="card">${vote}<div class="below">${btn("feedback","Сохранить оценки")}</div></aside></div></div>
 <p class="below small">Цитаты взяты из вашего резюме. ${row.url?"Ссылка ведёт на исходное объявление. Оно может быть закрыто или удалено.":"Для этой позиции исходная ссылка недоступна."}</p>`);
 el("vote").onchange=e=>ratings.set(id,e.target.value);
}
const advice={
 vulnerability_management:"Вспомните, как вы находили уязвимости, определяли приоритет и проверяли исправления.",
 fstec:"Уточните, какие требования ФСТЭК вы применяли, как проверяли соответствие и какими документами оформили результат.",
 threat_modeling:"Опишите активы, границы доверия, выявленные угрозы и предложенные меры защиты.",
 system_design:"Приведите пример архитектурного решения, его ограничений и проверенного результата.",
 linux:"Назовите сервис, задачу администрирования или диагностики и результат.",
 python:"Покажите на примере проекта, что вы автоматизировали или разработали и чем измерили результат.",
 team_leadership:"Уточните размер команды, зону ответственности и результат совместной работы."
};
function suggestions(r,printing=false){
 const n=chosen(r).length;
 return gaps(r).slice(0,printing?10:20).map(([k,total])=>`<div class="${printing?"entry":"card"}"><div class="row"><h3>${label(k)}</h3>${tag("Обязательно в "+fraction(total,n))}</div>
 <p>${Object.hasOwn(advice,k)?advice[k]:`Проверьте, где вы применяли навык «${label(k)}». Опишите задачу, свои действия и результат без конфиденциальных деталей.`}</p></div>`).join("")||"<p>Дополнительных обязательных навыков для проверки не найдено.</p>";
}
function plan(){
 show(headline("Как усилить резюме","Сначала навыки, обязательные для большей доли вакансий. Учитываем выбранные условия.",btn("personal","К моему отчёту"))+
 `<div class="notice">Отсутствие примера в резюме не означает отсутствие навыка. При отсутствии практики можно выполнить учебную задачу и честно обозначить её как учебный проект.</div><div class="actions below">${btn("second","Сравнить с новой версией","primary")}</div><div class="stack below">${suggestions(report())}</div>`);
}
function comparison(){
 const [a,b]=reports,first=groups(a),second=groups(b);
 const firstShares=distribution(first),secondShares=distribution(second);
 const tableBody=countsLabels.map((s,i)=>[s,firstShares[i],secondShares[i],(second[i]>first[i]?"+":"")+(second[i]-first[i])]);
 const changed=rankedRows(a).map(({row})=>{
  const added=[],lost=[];
  for(const k of keysAt(row,2)){
   if(mentioned(a,k)!==mentioned(b,k))(mentioned(b,k)?added:lost).push(label(k));
  }
  if(!added.length&&!lost.length)return "";
  return `<div class="entry"><b>${esc(row.title)}</b>　${[added.length?"Появилось — "+added.join(", "):"",lost.length?"Больше не найдено — "+lost.join(", "):""].filter(Boolean).join(" · ")}</div>`;
 }).filter(Boolean);
 return table(["Обязательные навыки","Резюме 1","Резюме 2","Разница"],tableBody)+`<h2 class="below">Позиции с изменениями · ${countShare(changed.length,chosen(a).length)}</h2>${changed.join("")||"<p>Совпадения по обязательным навыкам не изменились.</p>"}`;
}
function compare(){
 show(headline("Что изменилось в резюме",`${role} · ${plural(chosen(report()).length)} · ${conditions()}`,btn("personal","К моему отчёту"))+
 `<div class="actions">${btn("second","Заменить вторую версию")}${btn("saveCompare","Сохранить сравнение","primary")}</div><div class="card below">${comparison()}</div>`);
}
function setPrefs(opts){
 task(async()=>{
  const results=await recalc(role,opts,files);
  return ()=>{settings=opts;reports=results;own=null;resetList();personal()};
 });
}
function prefs(){
 show(headline("Какие условия вам подходят?",`Исходная выборка по профессии — ${plural(market.count)}.`,btn("personal","К моему отчёту"))+
 `<div class="grid"><section class="card"><h2><label for="years">Стаж в профессии, лет</label></h2>
 <input id="years" type="number" placeholder="Не указан" min="0" max="80" step="0.5" value="${settings.years??""}">
 <p>Учитываем минимальный стаж из диапазона вакансии.</p><h2>Подходящие форматы</h2>
 ${["remote","hybrid","onsite"].map(k=>`<label class="check"><input type="checkbox" name="mode" value="${k}" ${settings.modes.includes(k)?"checked":""}>${modes[k]}</label>`).join("")}
 <p class="below">Достаточно одного совпавшего формата. Пустой выбор разрешает любой формат.</p>
 ${btn("clearPrefs","Сбросить условия")}</section><aside class="card dark"><h2>С учётом условий</h2><div id="preview"></div>${btn("apply","Применить условия","primary")}</aside></div>`);
 const inputs=()=>({years:el("years").value===""?null:Number(el("years").value),modes:[...view.querySelectorAll("input[name=mode]:checked")].map(e=>e.value)});
 const update=()=>{
  const opts=inputs();let pass=0,unknown=0;
  for(const row of report().rows){
   const y=years.findIndex(s=>s.toLowerCase()===(row.years||"").replace(/^Опыт /,"").toLowerCase());
   const min=[null,0,1,3,6][y];
   const band=row.years==="Опыт не требуется"?"no_minimum":min==null?"unknown":opts.years<min||y===4&&opts.years===6?"check":"band_met";
   const state=fit({...row,band},opts);if(state===1)pass++;else if(state===0)unknown++;
  }
  const values=distribution([pass,unknown,market.count-pass-unknown]);
  el("preview").innerHTML=`<big>${values[0]}</big><p>позиций подходят по условиям</p><p>Недостаточно данных — ${values[1]}</p><p>Условия расходятся — ${values[2]}</p>`;
 };
 view.querySelectorAll("input").forEach(i=>i.oninput=update);
 view.querySelector('[data-go="apply"]').onclick=()=>{if(el("years").reportValidity())setPrefs(inputs())};
 update();
}


function jobsForm(){
 const selected=config.own.includes(role)?role:"";
 const ownOptions=config.own.map(r=>`<option ${r===selected?"selected":""}>${esc(r)}</option>`).join("");
 show(headline("Добавить свои вакансии","Отдельный список не изменит статистику среза.",btn(report()?"personal":market?"market":"home","Вернуться"))+
 `<div class="grid"><section class="card">
 <h2>Файлы вакансий</h2><p>До 20 файлов PDF, TXT или MD либо один снимок JSONL.</p><input id="jobs" type="file" multiple accept=".pdf,.txt,.md,.jsonl">
 <h3 class="below"><label for="jobText">Или вставьте описание</label></h3>
 <textarea id="jobText" rows="6" placeholder="Название, задачи, требования и условия работы"></textarea>
 <small>Разделите несколько вакансий строкой из трёх дефисов (---). До 10 МиБ на документ, 20 МиБ на JSONL и 22 МиБ суммарно.</small></section>
 <aside class="card"><h2>Отдельный анализ</h2>
 ${market?`<p>В срезе останется ${plural(market.count)}.</p>`:""}
 <label>Профессия для своих вакансий<select id="jobRole"><option value="">Выберите профессию</option>${ownOptions}</select></label>
 ${files.length?`<p class="below">Резюме ${current+1} · ${esc(conditions())}</p>`:'<p class="below">Добавьте резюме для сопоставления</p><input type="file" id="ownCV" accept=".pdf,.txt,.docx,.md">'}
 <label class="check below"><input type="checkbox" id="permission">Я вправе локально обработать выбранные документы.</label>
 <div class="below">${btn("runOwn","Сравнить с резюме","primary")}</div>
 ${own?btn("ownResult","К предыдущему разбору","plain"):""}${files.length?btn("forget","Убрать резюме","plain"):""}</aside></div>`);
 view.querySelector('[data-go="runOwn"]').onclick=()=>task(async()=>{
  const jobRole=el("jobRole").value;
  if(!jobRole||!el("permission").checked)throw Error("Укажите профессию и подтвердите право на обработку.");
  const jobs=[...el("jobs").files,...el("jobText").value.split(/^---[ \t]*$/m).map(s=>s.trim()).filter(Boolean).map(s=>new File([s],s.split("\n")[0].slice(0,120)+".txt"))];
  if(jobs.length<1||jobs.length>20)throw Error("Добавьте от 1 до 20 вакансий.");
  const cv=files[current]|| (el("ownCV").files[0]&&await encode(el("ownCV").files[0],true));
  if(!cv)throw Error("Выберите резюме.");
  if(jobs.reduce((s,f)=>s+f.size,0)+Math.floor(cv.data.length*3/4)>23068674)throw Error("Превышен общий размер 22 МиБ.");
  const docs=await Promise.all(jobs.map(f=>encode(f)));
  const result=await run(cv,jobRole,jobRole===role?settings:{years:null,modes:[]},docs);
  return ()=>{own=result;ownResult()};
 });
}
function ownResult(){
 show(headline("Свои вакансии",`В рейтинге ${fraction(own.matched,own.total)}. Повторов — ${own.duplicates}.`,btn("jobs","К своим вакансиям"))+
 `<div class="actions">${market?btn(report()?"personal":"market","К срезу"):""}${btn("download","Сохранить подробный отчёт")}</div>
 ${own.skipped.length?`<p class="notice warn below">Не вошли в рейтинг из-за неполного анализа или нераспознанной роли — ${own.skipped.length}. Проверьте обязанности в исходных документах.</p>`:""}
 <iframe title="Подробный отчёт по своим вакансиям" sandbox="" id="legacy" style="border:0;width:100%;height:78vh;margin-top:20px"></iframe>`);
 el("legacy").srcdoc=own.html;
}
function download(body,type,name){
 const link=document.createElement("a");link.download=name;
 link.href=URL.createObjectURL(new Blob([body],{type}));link.click();
 setTimeout(()=>URL.revokeObjectURL(link.href),3000);
}
function feedback(){
 const votes=rankedRows(report()).map(({row:r},i)=>({rank:i+1,vote:ratings.get(r.id)})).filter(v=>v.vote);
 if(!votes.length){status("Выберите решение хотя бы для одной позиции.",true);return}
 download(JSON.stringify({mode:"snapshot",total:market.total,matched:market.count,ratings:votes},null,2),"application/json","CMI-feedback.json");
}
const exportLabels={market:"Срез рынка",personal:"Персональный отчёт",compare:"Сравнение версий"};
function save(kind){
 exportType=kind;
 backPage=kind==="market"?"market":kind==="compare"?"compare":"personal";
 const available=kind==="market"?["market"]:reports.length===2?["market","personal","compare"]:["market","personal"];
 show(headline(kind==="market"?"Сохранить срез рынка":"Что сохранить?","Выберите «Сохранить как PDF» в открывшемся окне печати.",btn(backPage,"Вернуться"))+
 `<div class="grid"><section class="card"><h2>Содержание</h2>${available.map(key=>`<label class="check entry"><input type="radio" name="type" value="${key}" ${key===kind?"checked":""}>${exportLabels[key]}</label>`).join("")}
 <p class="below">Срез содержит частоты навыков, опыт и форматы без личных данных. Персональный отчёт включает позиции, рекомендации и условия.</p>
 <label class="check" id="quoteOpt"><input type="checkbox" id="quotes">Включить цитаты из резюме</label></section>
 <aside class="card"><h2>Параметры файла</h2><p>${esc(role)} · ${date}</p><p id="scope"></p><p>Сохранение на устройстве через системное окно печати.</p>${btn("print","Сохранить на устройстве","primary")}</aside></div>`);
 const sync=()=>{
  exportType=view.querySelector("input[name=type]:checked").value;
  el("quoteOpt").hidden=exportType!=="personal";el("quotes").checked=false;
  el("scope").textContent=exportType==="market"?plural(market.count)+" · без резюме":
   (exportType==="personal"?"Резюме "+(current+1):"Резюме 1 и 2")+" · "+plural(chosen(report()).length)+" · "+conditions();
  if(exportType==="personal"&&report().rows.some(row=>row.url))el("scope").textContent+=" · Со ссылками на вакансии";
 };
 view.querySelectorAll("input[name=type]").forEach(node=>node.onchange=sync);
 sync();
}
function printReport(){
 const m=market;
 let content=`<h1>CMI · ${exportLabels[exportType]}</h1><h2>${esc(role)} · ${date}</h2><p>${plural(m.count)} в срезе профессии из ${number(m.total)}. ${stylePercent(marketNote())}</p>`;
 if(exportType==="market"){
  content+=`<h2>Стаж</h2>${table(["Опыт","Вакансии"],yearRows(m).map(([s,,v])=>[s,v]))}
  <h2>Формат работы</h2><p>${stylePercent(modeNote)}</p>${table(["Формат","Вакансии"],modeRows(m).map(([s,,v])=>[s,v]))}
  <h2>Частые сочетания среди 30 ведущих навыков</h2>${table(["Навыки","Вакансии"],m.pairs.map(([a,b,n])=>[label(a)+" + "+label(b),countShare(n,m.count)]))}
  <h2>Уровни требований</h2><p>${stylePercent(skillNote(m))}</p>${skillTable(m)}`;
 }else{
  const r=report(),rows=chosen(r);
  content+=`<p>${esc(conditions())} · ${plural(rows.length)}. Упоминание навыка не подтверждает квалификацию.</p>`;
  if(exportType==="compare")content+=comparison();
  else{
   content+=`<h2>Резюме ${current+1}</h2>${table(["Навыки","Вакансии"],distribution(groups(r)).map((value,i)=>[countsLabels[i],value]))}
   <h2>Приоритеты развития</h2>${suggestions(r,true)}`;
   if(el("quotes").checked)content+=`<h2>Цитаты из резюме</h2>${Object.entries(r.quotes).map(([k,q])=>`<p><b>${label(k)}</b> · ${esc(q)}</p>`).join("")}`;
   content+="<h2>Позиции</h2><p>Сходство — доля обязательных навыков, упомянутых в резюме.</p>"+
    table(["№","Сходство ↓","Стаж","Формат","Навыки","Проверить"],rankedRows(r).map(({row,c})=>{
    return [esc(row.title)+(row.url?"<br>"+sourceLink(row):""),stylePercent(similarity(c)),esc(row.years||"—"),esc(fmt(row.modes)),c.total?c.hits+" / "+c.total:"—",keysAt(row,2).filter(k=>!mentioned(r,k)).map(label).join(", ")||"—"];
   }));
  }
 }
 el("paper").innerHTML=content;
 window.print();
}
window.addEventListener("afterprint",()=>el("paper").replaceChildren());
function forget(){
 files=[];reports=[];current=0;own=null;previousRole=null;settings={years:null,modes:[]};resetList();
 el("paper").replaceChildren();
 if(market)overview();else home();
}
function act(action){
 if(busy||closed)return;
 const [name,id]=action.split(":");
 const handlers={
  home,filter:()=>setGroup(Number(id)),previous:()=>selectRole(previousRole.name),role:()=>selectRole(Object.keys(config.roles)[Number(id)]),
  manual:()=>{role=config.own[id];own=null;files.length?jobsForm():upload()},
  market:overview,upload:()=>upload(),second:()=>upload(true),pick:()=>el("cv").click(),
  personal,detail:()=>detail(id),prev:()=>{page--;listPage()},next:()=>{page++;listPage()},
  prefs,clearPrefs:()=>setPrefs({years:null,modes:[]}),plan,compare,
  switch:()=>{current=1-current;own=null;resetList();personal()},forget,jobs:jobsForm,ownResult,
  download:()=>download(own.html,"text/html;charset=utf-8","CMI-vacancies.html"),feedback,
  save:()=>save("personal"),saveCompare:()=>save("compare"),saveMarket:()=>save("market"),print:printReport
 };
 if(Object.hasOwn(handlers,name))handlers[name]();
}
view.onclick=e=>{const target=e.target.closest("[data-go]");if(target)act(target.dataset.go)};
el("home").onclick=el("role").onclick=()=>act("home");
window.addEventListener("dragover",e=>e.preventDefault());
window.addEventListener("drop",e=>e.preventDefault());
el("date").textContent=date?"Срез "+date:"Свои вакансии";
el("stop").onclick=async()=>{
 closed=true;seq++;files=[];reports=[];own=null;ratings.clear();document.body.textContent="Завершаем сеанс…";
 try{await post("/stop");document.body.textContent="Сеанс завершён. Вкладку можно закрыть."}
 catch{document.body.textContent="Проверьте окно терминала. Для остановки нажмите Ctrl+C."}
};
home();
