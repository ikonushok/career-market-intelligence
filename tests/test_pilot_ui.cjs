// Offline rendering and state tests. No browser, real resumes or external packages.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");

const script = fs.readFileSync(path.join(__dirname, "../src/career_market_intelligence/interfaces/pilot.js"), "utf8");

const plainPercent=html=>html.replace(/<span class="pct">([^<]+)<\/span>/g,"$1");

function session() {
  const elements = new Map();
  const document = {
    currentScript: {nonce: "synthetic"},
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, {
        innerHTML:"", value:"", focus(){}, replaceChildren(){this.innerHTML="";},
        querySelector(){return {value:"personal"};}, querySelectorAll(){return [];}
      });
      return elements.get(id);
    }
  };
  const ctx=vm.createContext({
    document, window:{addEventListener(){},scrollTo(){},print(){}},
    config:{roles:{A:3,B:2},date:"2026-12-29",total:5,own:["A","B"]}
  });
  const run=code=>vm.runInContext(code,ctx);
  run(script);
  run(`
    role="A";
    market={date:config.date,role:"A",mixed:1,total:5,count:3,skills:[["linux",2,0,1]],
            pairs:[["linux","siem",1]],modes:{hybrid:2,unknown:1},years:[0,1,1,0,1]};
    const row={id:"1",title:"№ 1",modes:["hybrid"],years:"Опыт более 6 лет",
               skills:{linux:2,sql:2,siem:1},band:"check"};
    const rows=[row,{...row,id:"2",skills:{sql:2}},{...row,id:"3",skills:{siem:0}}];
    function loadCVs(){
      reports=[{rows,quotes:{linux:"<PRIVATE>"}},{rows,quotes:{linux:"<PRIVATE>",sql:"<PRIVATE>"}}];
      files=[{},{}];
    }
  `);
  return run;
}

test("market needs no resume, comparison shows changes, clearing keeps the role",()=>{
  const run=session();
  assert.match(run("overview();view.innerHTML"),/Добавить резюме/);
  assert.match(run("upload(false,'<img>');view.innerHTML"),/&lt;img&gt;/);
  assert.equal(run("loadCVs();groups(report()).join()"),"0,1,1,1");
  assert.equal(run("gaps(report())[0][1]"),2);
  assert.match(run("personal();detail('1');view.innerHTML"),/&lt;PRIVATE&gt;/);
  assert.match(run("plan();view.innerHTML"),/SQL/);
  assert.match(run("compare();view.innerHTML"),/\+2/);
  assert.match(run("overview();view.innerHTML"),/К моему отчёту/);
  assert.match(run("forget();view.innerHTML"),/Добавить резюме/);
  assert.equal(run("files.length+reports.length"),0);
  assert.equal(run("market.count"),3);
});

test("unknown conditions and strict lower bounds remain distinct",()=>{
  const run=session();
  assert.equal(run("fit(row,{years:6,modes:[]})"),-1);
  assert.equal(run("fit(row,{years:null,modes:['remote']})"),-1);
  assert.equal(run("fit({...row,modes:['remote_possible']},{years:null,modes:['remote']})"),0);
  assert.equal(run("fit({...row,modes:['unknown']},{years:null,modes:[]})"),1);
  assert.equal(run("fit({...row,band:'unknown'},{years:6,modes:['hybrid']})"),0);
  assert.equal(run("fit({...row,band:'band_met'},{years:7,modes:['hybrid']})"),1);
});

test("export includes quotes only on explicit personal opt-in",()=>{
  const run=session();
  run("loadCVs();save('personal')");
  const paper="printReport();el('paper').innerHTML";
  assert.doesNotMatch(run(paper),/PRIVATE/);
  assert.match(run("el('quotes').checked=true;"+paper),/&lt;PRIVATE&gt;/);
  for (const kind of ["market","compare"])
    assert.doesNotMatch(run("exportType='"+kind+"';"+paper),/PRIVATE/);
  assert.equal(run("forget();el('paper').innerHTML"),"");
});

test("filter buttons, percentages and source links use the same order across pages",()=>{
  const run=session();
  run(`
    loadCVs();
    const make=(id,n,total)=>({
      ...row,id:String(id),title:"№ "+id,url:"https://hh.ru/vacancy/"+id,
      skills:Object.fromEntries(Array.from({length:total},(_,i)=>[(i<n?"hit":"gap")+i,2]))
    });
    reports[0].quotes=Object.fromEntries(Array.from({length:10},(_,i)=>["hit"+i,"skill"]));
    reports[0].rows=[make(1,0,0),make(2,0,2),make(3,7,8),
      ...Array.from({length:10},(_,i)=>make(4+i,1,2)),make(14,8,9),make(15,9,10),make(16,3,3)];
    personal();
  `);
  assert.doesNotMatch(run("view.innerHTML"),/select id="group"/);
  assert.equal(run('view.innerHTML.match(/data-go="filter:/g).length'),5);
  assert.equal(run("rankedRows(report()).map(i=>i.row.id).join()"),"16,15,14,3,4,5,6,7,8,9,10,11,12,13,2,1");
  assert.equal(run("rankedRows(report()).slice(0,4).map(i=>similarity(i.c)).join('|')"),"100%|90%|88,9%|87,5%");
  assert.equal(run("rankedRows(report()).slice(-2).map(i=>similarity(i.c)).join('|')"),"0%|—");
  assert.match(run('act("next");el("list").innerHTML'),/11–16/);
  assert.match(run('act("filter:1");el("list").innerHTML'),/1–10 из 13/);
  assert.match(run('el("list").innerHTML'),/href="https:\/\/hh\.ru\/vacancy\/15"/);
  assert.doesNotMatch(run('el("list").innerHTML'),/vacancy\/16"/);
  assert.match(plainPercent(run('detail("3");view.innerHTML')),/Сходство 87,5%/);
  assert.match(run('view.innerHTML'),/href="https:\/\/hh\.ru\/vacancy\/3" target="_blank" rel="noopener noreferrer"/);
  assert.equal(run('sourceLink({url:"javascript:alert(1)"})'),"");
  assert.equal(run('sourceLink({url:"https://hh.ru.example.com/vacancy/1"})'),"");
  assert.equal(run('sourceLink({})'),"");
  const paper=run("exportType='personal';printReport();el('paper').innerHTML");
  assert.ok(paper.indexOf('vacancy/16"')<paper.indexOf('vacancy/15"'));
  assert.match(paper,/88,9%/);
  assert.doesNotMatch(run("exportType='market';printReport();el('paper').innerHTML"),/vacancy\//);
});

test("market shares use the role population, order before folding, and match print",()=>{
  const run=session();
  run(`
    market.count=198;
    market.skills=[["python",99,7,17],["llm",96,16,6],["docker",88,10,1],
      ["agents",65,18,6],["api",77,10,1],["git",70,8,4],["system_design",72,3,2]];
    market.years=[12,4,33,107,42];
    market.modes={hybrid:98,office:89,remote:87};
    market.pairs=[["python","llm",46]];
    overview()
  `);
  const html=plainPercent(run("view.innerHTML"));
  const paper=run("exportType='market';printReport();el('paper').innerHTML");
  for (const body of [html,paper].map(plainPercent)){
    for (const part of ["Обязательно ↓","Не упомянуто","99 (50%)","7 (3,5%)","17 (8,6%)","75 (37,9%)",
                         "107 (54%)","98 (49,5%)","89 (44,9%)","87 (43,9%)","46 (23,2%)"])
      assert.ok(body.includes(part),part);
    const positions=[99,96,88,77,72,70,65].map(n=>body.indexOf(">"+n+" ("));
    assert.ok(positions.every((p,i)=>p>=0&&(!i||p>positions[i-1])));
  }
  assert.ok(html.indexOf(">70 (")<html.indexOf("Остальные навыки"));
  assert.ok(html.indexOf("Остальные навыки")<html.indexOf(">65 ("));
  assert.equal(run("market.skills[3][1]"),65);
});

test("disjoint percentages sum to 100 and empty results have no percentage",()=>{
  const run=session();
  assert.equal(plainPercent(run("distribution([0,0]).join()")),"0 (—),0 (—)");
  assert.equal(plainPercent(run("distribution([1,1,1],true).join('|')")),"1 (33,3%)|1 (33,4%)|1 (33,3%)");
  assert.equal(plainPercent(run("distribution([0,0,0,3],true).join('|')")),"0 (0%)|0 (0%)|0 (0%)|3 (100%)");
  assert.match(plainPercent(run("home();view.innerHTML")),/3 \(60%\)/);
  assert.match(plainPercent(run("loadCVs();personal();view.innerHTML")),/1 \(33,4%\)/);
  const empty=run("settings.modes=['office'];personal();view.innerHTML");
  assert.doesNotMatch(empty,/NaN|Infinity/);
  assert.match(empty,/Все позиции <span>0 \(—\)/);
});

test("advice orders gaps by required share for the active selection and print",()=>{
  const run=session();
  run(`
    loadCVs();
    reports[0].rows=Array.from({length:95},(_,i)=>({...row,id:String(i+1),
      modes:[i<10?"remote":"office"],
      skills:{linux:2,sql:1,...(i<22?{ci_cd:2}:{}),...(i<23?{business_analysis:2}:{}),
              ...(i>=45?{communication:2}:{})}}));
  `);
  const order=body=>Array.from(plainPercent(body).matchAll(/Обязательно в (\d+ из \d+ \([\d,]+%\))/g),m=>m[1]);
  const expected=["50 из 95 (52,6%)","23 из 95 (24,2%)","22 из 95 (23,2%)"];
  assert.deepEqual(order(run("plan();view.innerHTML")),expected);
  assert.deepEqual(order(run("exportType='personal';printReport();el('paper').innerHTML")),expected);
  assert.deepEqual(order(run("settings.modes=['office'];plan();view.innerHTML")),
                   ["50 из 85 (58,8%)","13 из 85 (15,3%)","12 из 85 (14,1%)"]);
});

test("percentages are secondary on screen and on paper, without unescaping text",()=>{
  const run=session();
  for(const cmd of ["home()","overview()","loadCVs();personal()","plan()","compare()","detail('1')"]){
    const html=run(cmd+";view.innerHTML");
    assert.match(html,/<span class="pct">/);
    assert.doesNotMatch(html.replace(/<span class="pct">[^<]+<\/span>/g,"").replace(/style="[^"]*"/g,""),/\d%/);
  }
  assert.match(run("el('list').innerHTML"),/<span class="pct">50%<\/span>/);
  assert.match(run("tag('<script> 50%')"),/&lt;script&gt; <span class="pct">50%/);
  for(const kind of ["market","personal","compare"]){
    const paper=run("exportType='"+kind+"';printReport();el('paper').innerHTML");
    assert.match(paper,/<span class="pct">/);
  }
});
