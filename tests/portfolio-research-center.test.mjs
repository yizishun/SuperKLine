import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const page=read('research_center.html').replace('<!-- research-watch -->',()=>read('research_watch.html'))
  .replace('<!-- research-schedule -->',()=>read('research_schedule.html'))
const now=Date.UTC(2026,1,1,16,5)/1000
const code='600000.XSHG'
const settings={enabled:true,limit:30,reserve:6,screen:true,screenLimit:20}
const stats={calls:8,urgentCalls:1,normalCalls:7,remaining:22,normalRemaining:17,queued:3,running:1,
  success:5,failed:2,dropped:4,merged:11,expired:3,screenCalls:2,screenSelected:6,screenRejected:1,
  screenFailed:0,signals:20,news:2,skip:2,watch:2,review:1,dropReasons:[{reason:'过期',count:3},{reason:'<img>',count:1}]}
const done={id:10,symbol:code,name:'测试证券 <img>',market:'CN',priority:'P1',kind:'mixed',status:'done',
  reason:'短线异动',message:'',created:now-600,started:now-500,finished:now-100,expires:now+1200,conclusion:'watch',summary:'测试摘要'}
const items=[done,{...done,id:9,name:'样例',symbol:'00001.HK',kind:'news',status:'dropped',message:'新闻过期',summary:'',conclusion:''}]
const initial={now,revision:1,settings,stats,status:'已开启',error:'',items,selectedId:0}
const report={summary:'测试摘要',conclusion:'watch',analysis:'观察数据 <script>',risks:'估值回落',followUp:'等待公告',model:'gpt-6.3-astra',reasoningEffort:'medium',
  sources:[{title:'原文 <i>',url:'https://example.org/a'},{title:'脚本',url:'javascript:alert(1)'},
    {title:'隐蔽地址',url:'https://fake.org@example.org/a'},{title:'本机',url:'https://127.0.0.1/a'}],
  webSearches:4,mcpCalls:2,inputTokens:500,outputTokens:130}
const detail={item:done,report,leads:[{kind:'market',title:'上涨',stamp:now-600,price:15,change:6,source:'测试'}]}

function app(t){
  const controls=['research','monitor','analysis','events'].map(name=>'<button id="'+name+'Toggle"></button>').join('')
  const dom=new JSDOM(controls+page,{runScripts:'outside-only',pretendToBeVisual:true})
  const w=dom.window
  t.after(()=>w.close())
  const find=s=>w.document.querySelector(s)
  const requests=[],actions=[],jobs=new Map()
  let serial=0
  w.setTimeout=(fn,ms)=>{jobs.set(++serial,{fn,ms});return serial}
  w.clearTimeout=id=>jobs.delete(id)
  const tick=ms=>{
    const [id,{fn}]=[...jobs].find(([,job])=>job.ms===ms)
    jobs.delete(id)
    fn()
  }
  Object.assign(w,{
    $:find,el:(tag,text)=>Object.assign(w.document.createElement(tag),{textContent:text}),
    pauseBook:()=>actions.push('pause'),loadBook:()=>actions.push('resume'),
    portfolioAnalysis:{close:()=>actions.push('analysis')},portfolioEventCenter:{close:()=>actions.push('events')},
    portfolioMonitor:{close:()=>actions.push('monitor')},openResearchChart:item=>actions.push(item.symbol),
    dialog:{open:false},list:{matches:()=>false},
    api:(path,body,signal)=>new Promise((ok,reject)=>requests.push({path,body:body&&JSON.parse(body),signal,
      reply:(patch={})=>ok({...initial,...patch}),reject}))
  })
  w.eval([...w.document.scripts].map(script=>script.textContent).join('\n'))
  const change=(selector,value)=>{
    const input=find(selector)
    input.value=value
    input.dispatchEvent(new w.Event('input'))
  }
  return {w,find,requests,actions,tick,jobs,change}
}

test('today totals count calls, drops, merged leads and separate screening; switches do not call models',async t=>{
  const {find,requests,actions,jobs}=app(t)
  find('#researchToggle').click()
  assert.deepEqual(actions,['analysis','events','monitor','pause'])
  assert.equal(requests[0].path,'research')
  assert.equal(requests[0].body,null)
  requests[0].reply()
  await setImmediate()
  assert.match(find('#researchDate').textContent,/2026-02-02/)
  assert.equal(find('#researchQueue').textContent,'当前排队 3 · 研究中 1')
  assert.deepEqual([...find('#researchMetrics').querySelectorAll('dd')].map(el=>el.textContent),['8 / 30','5','2','4','11','2 / 20'])
  assert.match(find('#researchBreakdown').textContent,/过期 3/)
  assert.match(find('#researchBreakdown').textContent,/普通剩余 17/)
  assert.equal(find('#researchCenter img'),null)
  find('#researchFilter').value='dropped'
  find('#researchFilter').onchange()
  assert.equal(find('#researchTable tbody').rows.length,1)
  assert.match(find('#researchTable tbody').textContent,/新闻过期/)
  find('#researchKind').value='manual'
  find('#researchKind').onchange()
  assert.equal(find('#researchTable').hidden,true)
  assert.equal(requests[1].path,'research?status=dropped')
  assert.equal(requests[1].signal.aborted,true)
  assert.equal(requests[2].path,'research?status=dropped&kind=manual')
  assert.equal(requests[2].body,null)
  find('#monitorToggle').click()
  assert.equal(find('#researchCenter').hidden,true)
  assert.equal(actions.at(-1),'resume')
  assert.equal(jobs.size,0)
})

test('server filters can find older reports outside the latest batch, also after saving settings',async t=>{
  const {w,find,requests,change}=app(t)
  w.portfolioResearch.open(code)
  requests[0].reply({items:[]})
  await setImmediate()
  find('#researchFilter').value='done'
  find('#researchFilter').onchange()
  find('#researchKind').value='mixed'
  find('#researchKind').onchange()
  const path='research?symbol='+code+'&status=done&kind=mixed'
  assert.equal(requests[2].path,path)
  requests[2].reply({items:[done]})
  requests[1].reply({items:[]})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/测试摘要/)
  change('#researchScreenLimit',60)
  find('#researchSave').click()
  requests[3].reply({items:[]})
  await setImmediate()
  assert.equal(requests[4].path,path)
  assert.equal(requests[4].body,null)
  requests[4].reply({items:[done],revision:2,settings:{...settings,screenLimit:60}})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/测试摘要/)
  assert.equal(find('#researchSave').disabled,true)
})

test('preserves edited values across refresh, checks limits, saves once and recovers stale revisions',async t=>{
  const {find,requests,tick,change}=app(t)
  find('#researchToggle').click()
  requests[0].reply()
  await setImmediate()
  const save=find('#researchSave')
  for(const [key,bad] of [['Limit',[0,201,1.2]],['Reserve',[-1,30,2.2]],['ScreenLimit',[0,300,1.1]]]){
    const selector='#research'+key,old=find(selector).value
    for(const value of bad){
      change(selector,value)
      save.click()
      assert.match(find('#researchNotice').textContent,/须为/)
      assert.equal(requests.length,1)
    }
    change(selector,old)
  }
  change('#researchLimit',40)
  find('#researchScreen').click()
  assert.equal(find('#researchRun').disabled,true)
  tick(5000)
  requests[1].reply()
  await setImmediate()
  assert.equal(find('#researchLimit').value,'40')
  tick(5000)
  save.click()
  save.click()
  assert.equal(requests[2].signal.aborted,true)
  assert.equal(requests.length,4)
  assert.deepEqual(requests[3].body,{op:'settings',revision:1,settings:{...settings,limit:40,screen:false}})
  requests[2].reply({revision:2})
  requests[3].reject({status:409})
  await setImmediate()
  assert.equal(save.disabled,true)
  assert.equal(find('#researchReset').hidden,false)
  find('#researchReset').click()
  requests[4].reply({revision:2,settings:{...settings,limit:70}})
  await setImmediate()
  assert.equal(find('#researchLimit').value,'70')
  find('#researchEnabled').click()
  save.click()
  requests[5].reply({revision:3,settings:{...settings,enabled:false}})
  await setImmediate()
  assert.equal(find('#researchRun').disabled,true)
  assert.match(find('#researchCost').textContent,/开启自动研究/)
})

test('symbol-only lookup never starts a task; explicit run spends ordinary budget once and tracks result',async t=>{
  const {w,find,requests,change,tick,jobs}=app(t)
  w.portfolioResearch.open(code)
  assert.equal(requests[0].path,'research?symbol='+code)
  requests[0].reply({items:[]})
  await setImmediate()
  assert.match(find('#researchCost').textContent,/1 次/)
  change('#researchSymbol','600000')
  find('#researchRun').click()
  assert.equal(requests.length,1)
  assert.match(find('#researchFeedback').textContent,/交易所/)
  change('#researchSymbol',' 600000.sh ')
  find('#researchSymbol').dispatchEvent(new w.KeyboardEvent('keydown',{key:'Enter'}))
  assert.equal(requests[1].body,null)
  assert.equal(requests[1].path,'research?symbol='+code)
  requests[1].reply({items:[done]})
  await setImmediate()
  find('#researchRun').click()
  find('#researchRun').click()
  assert.equal(requests.length,3)
  assert.deepEqual(requests[2].body,{op:'run',symbol:code})
  requests[2].reply({selectedId:10})
  await setImmediate()
  assert.equal(requests[3].path,'research?id=10')
  requests[3].reply({...detail,item:{...done,status:'running',finished:0},report:null})
  await setImmediate()
  assert.match(find('#researchArticle').textContent,/研究中/)
  tick(5000)
  requests[4].reply(detail)
  await setImmediate()
  assert.equal(jobs.size,0)
  assert.match(find('#researchArticle').textContent,/测试摘要/)
  find('#researchBack').click()
  assert.equal(requests[5].path,'research?symbol='+code)
  requests[5].reply({stats:{...stats,normalRemaining:0}})
  await setImmediate()
  assert.equal(find('#researchRun').disabled,true)
  assert.match(find('#researchCost').textContent,/普通额度/)
})

test('report and evidence are text-only, links show external hosts and active report follows its job id',async t=>{
  const {w,find,requests,actions}=app(t)
  w.portfolioResearch.open(code,10)
  requests[0].reply(detail)
  await setImmediate()
  const article=find('#researchArticle')
  assert.match(article.textContent,/观察数据 <script>/)
  assert.match(article.textContent,/GPT-6.3 Astra · 中等/)
  assert.match(article.textContent,/估值回落/)
  assert.match(article.textContent,/等待公告/)
  assert.match(article.textContent,/\+6.00%/)
  assert.match(article.textContent,/联网搜索 4/)
  assert.equal(article.querySelector('script,i'),null)
  assert.equal(article.querySelectorAll('a').length,1)
  assert.equal(article.querySelector('a').target,'_blank')
  assert.equal(article.querySelector('a').rel,'noopener noreferrer')
  assert.match(article.textContent,/example.org/)
  find('#researchChart').click()
  assert.deepEqual(actions.slice(-1),[code])
  find('#researchSame').click()
  assert.equal(requests[1].path,'research?symbol='+code)
  requests[1].reply({items:[done]})
  await setImmediate()
  find('#researchTable td:last-child button').click()
  assert.equal(requests[2].path,'research?id=10')
  find('#researchBack').click()
  assert.equal(requests[2].signal.aborted,true)
  requests[2].reply(detail)
  requests[3].reply({items:[]})
  await setImmediate()
  assert.equal(find('#researchArticle').textContent,'')
  assert.equal(find('#researchList').hidden,false)
})

test('network problems do not disclose raw errors or re-submit a billable task',async t=>{
  const {w,find,requests,tick}=app(t)
  w.portfolioResearch.open(code)
  requests[0].reject(new Error('internal path'))
  await setImmediate()
  assert.doesNotMatch(find('#researchError').textContent,/internal/)
  find('#researchRefresh').click()
  requests[1].reply()
  await setImmediate()
  find('#researchRun').click()
  requests[2].reject(new Error('internal path'))
  await setImmediate()
  assert.match(find('#researchFeedback').textContent,/刷新核对/)
  tick(5000)
  assert.equal(requests[3].body,null)
  w.portfolioResearch.close()
  assert.equal(requests[3].signal.aborted,true)
})

test('research shares panel navigation, closes other views and opens a non-held report chart by record id',async t=>{
  const html=read('panel.html')
    .replace('<!-- portfolio-analysis -->',()=>read('analysis.html'))
    .replace('<!-- event-center -->',()=>read('event_center.html'))
    .replace('<!-- monitor -->',()=>read('monitor.html'))
    .replace('<!-- research-center -->',()=>page)
  const dom=new JSDOM(html,{url:'https://example.invalid/'+'a'.repeat(32)+'/',pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  const find=s=>w.document.querySelector(s)
  const requests=[],response=data=>({ok:true,json:async()=>data})
  w.matchMedia=()=>({matches:false})
  w.fetch=async url=>{
    if(url.endsWith('/sources'))return response({auto:'自动'})
    if(url.endsWith('/accounts'))return response([{id:'demo',enabled:true,name:'测试券商',items:[],as_of:null}])
    if(url.endsWith('/research'))return response(initial)
    if(url.endsWith('/monitor'))return response({now,revision:1,settings:{enabled:true,rise:5,fall:5,move:2,cooldown:30},
      research:{...stats,enabled:true,limit:30,recent:marketJob},markets:[],priority:[],signals:[],totalCount:0,activeCount:0})
    if(url.endsWith('/research?id=61'))return response(marketDetail)
    if(url.endsWith('/research?id=10'))return response(detail)
    if(url.includes('/initial?'))requests.push(new URL(url,w.location.href).searchParams)
    return response({structuredContent:{}})
  }
  w.eval([...w.document.scripts].map(script=>script.textContent).join('\n'))
  await setImmediate()
  find('#monitorToggle').click()
  await setImmediate()
  assert.equal(find('#monitorLatest').textContent,'A 股 · 盘前研究 · 查看报告 ›')
  find('#monitorLatest').click()
  await setImmediate()
  assert.match(find('#researchArticle').textContent,/盘前研究/)
  assert.equal(find('#researchChart').hidden,true)
  find('#monitorToggle').click()
  find('#researchToggle').click()
  await setImmediate()
  assert.equal(find('#monitor').hidden,true)
  assert.equal(find('#researchCenter').hidden,false)
  find('#researchTable td:last-child button').click()
  await setImmediate()
  find('#researchChart').click()
  await setImmediate()
  assert.equal(find('#researchCenter').hidden,true)
  assert.equal(requests[0].get('research'),String(done.id))
  assert.equal(requests[0].get('symbol'),code)
})

const policy={enabled:true,capacity:30,related:2,days:7,maxDays:30,cooldown:120,blockDays:30,news:true,newsLimit:20,immediate:true}
const observation={id:42,version:9,symbol:code,market:'CN',name:'证券 <script>',status:'active',sourceId:10,
  sourceSymbol:'000001.XSHE',reason:'等待新公告 <i>',created:now-3600,updated:now,until:now+86400*7,
  lastTrigger:now-20,blockUntil:0,message:'',conditions:[{kind:'news',label:'订单获批',keywords:['中标','合同']},{kind:'price_range',label:'进入目标区间'}],
  latestNews:{title:'公告 <img>',stamp:now-120,reason:'项目获批'},lastJob:17}
const watch={now,revision:6,settings:policy,researchEnabled:true,monitorEnabled:true,markets:['CN'],
  stats:{active:2,added:2,triggered:1,stopped:0,expired:1,removed:0,newsCalls:3,normalRemaining:5},
  items:[observation,{...observation,id:43,symbol:'AAPL.US',name:'样例',market:'US'},
    {...observation,id:44,symbol:'00001.HK',name:'往期',market:'HK',status:'expired'}]}

async function watchApp(t){
  const a=app(t)
  a.find('#researchToggle').click()
  a.find('#researchWatchTab').click()
  assert.equal(a.requests[1].path,'research?watch=1')
  assert.ok(a.requests[0].signal.aborted)
  a.requests[1].reply(watch)
  a.requests[0].reply()
  await setImmediate()
  return a
}

test('research tabs show the independent watch list, market status, safe event text and the reserved simulation tab',async t=>{
  const {find,requests,change,tick}=await watchApp(t)
  assert.equal(find('#researchList').hidden,true)
  assert.equal(find('#researchWatch').hidden,false)
  assert.equal(find('#researchWatchTab').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchSimulation').disabled,true)
  find('#researchSimulation').click()
  assert.equal(requests.length,2)
  assert.deepEqual([...find('#watchMetrics').querySelectorAll('dd')].map(el=>el.textContent),['2 / 30','2','1','0','1','3 / 20'])
  assert.match(find('#watchBudget').textContent,/剩余 5 次/)
  const rows=find('#watchTable tbody')
  assert.equal(rows.rows.length,2)
  assert.match(rows.textContent,/公告 <img>.*项目获批/)
  assert.match(rows.textContent,/订单获批.*中标、合同.*进入目标区间/)
  assert.match(rows.textContent,/美股已关闭/)
  assert.equal(rows.querySelector('img,script,i'),null)
  change('#watchFind','AaPl')
  assert.equal(rows.rows.length,1)
  change('#watchFind','')
  find('#watchHistory').click()
  assert.equal(rows.rows.length,1)
  assert.match(rows.textContent,/已到期/)
  assert.equal(rows.querySelector('[aria-label^=移除]'),null)
  tick(30000)
  assert.equal(requests[2].path,'research?watch=1')
  requests[2].reply({...watch,monitorEnabled:false,items:[]})
  await setImmediate()
  assert.match(find('#watchScope').textContent,/行情条件已暂停/)
  assert.match(find('#watchEmpty').textContent,/退出记录/)
  find('#watchCurrent').click()
  assert.match(find('#watchEmpty').textContent,/暂无观察标的/)
  assert.ok(requests.every(r=>!r.body))
})

test('source reports link back to observation, filtered research includes observation-triggered jobs',async t=>{
  const {find,requests}=await watchApp(t)
  find('#watchTable td:nth-child(2) button').click()
  assert.equal(requests[2].path,'research?id=10')
  requests[2].reply({...detail,outcomes:[{symbol:code,message:'加入观察 <img>'}]})
  await setImmediate()
  assert.match(find('#researchBack').textContent,/AI 观察/)
  assert.match(find('#researchArticle').textContent,/加入观察 <img>/)
  assert.equal(find('#researchArticle img'),null)
  find('#researchArticle button').click()
  requests[3].reply(watch)
  await setImmediate()
  find('#watchTable .watchLinks button:last-child').click()
  assert.equal(requests[4].path,'research?id=17')
  find('#researchBack').click()
  assert.equal(requests[4].signal.aborted,true)
  assert.equal(requests[5].path,'research?watch=1')
  requests[5].reply(watch)
  await setImmediate()
  find('#watchTable td button').click()
  assert.equal(requests[6].path,'research?symbol='+code)
  requests[6].reply()
  await setImmediate()
  const kind=find('#researchKind')
  kind.value='watch'
  kind.onchange()
  assert.equal(requests[7].path,'research?symbol='+code+'&kind=watch')
  requests[7].reply({items:[{...done,kind:'watch'}]})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/AI 观察/)
  assert.ok(requests.every(r=>!r.body))
})

test('watch policy validates limits, preserves edits during refresh and reloads conflicts independently',async t=>{
  const {find,requests,tick,change}=await watchApp(t)
  change('#watchDays',31)
  find('#watchSave').click()
  assert.ok(find('#watchRules').open)
  assert.match(find('#watchNotice').textContent,/不能超过/)
  change('#watchDays',20)
  change('#watchRelated',3)
  find('#watchSave').click()
  assert.match(find('#watchNotice').textContent,/0 至 2/)
  assert.equal(requests.length,2)
  change('#watchRelated',1)
  find('#watchNews').click()
  find('#watchImmediate').click()
  tick(30000)
  requests[2].reply(watch)
  await setImmediate()
  assert.equal(find('#watchDays').value,'20')
  find('#watchSave').click()
  find('#watchSave').click()
  assert.equal(requests.length,4)
  const settings={...policy,days:20,related:1,news:false,immediate:false}
  assert.deepEqual(requests[3].body,{op:'watchSettings',settings,revision:6})
  requests[3].reject({status:409})
  await setImmediate()
  assert.equal(find('#watchSave').disabled,true)
  assert.equal(find('#watchReset').hidden,false)
  find('#watchReset').click()
  requests[4].reply({...watch,revision:7})
  await setImmediate()
  assert.equal(find('#watchDays').value,'7')
  find('#watchEnabled').click()
  find('#watchSave').click()
  assert.equal(requests[5].body.revision,7)
  requests[5].reply({...watch,settings:{...policy,enabled:false},revision:8})
  await setImmediate()
  assert.match(find('#watchNotice').textContent,/已保存/)
  assert.match(find('#researchState').textContent,/已暂停/)
  find('#researchRecordsTab').click()
  requests[6].reply()
  await setImmediate()
  assert.equal(find('#researchEnabled').checked,true)
  assert.equal(find('#researchSave').disabled,true)
})

test('versioned pause, resume and confirmed removal never mutate personal tracking or retry a failed action',async t=>{
  const {find,requests,tick}=await watchApp(t)
  const click=name=>find('#watchTable [aria-label="'+name+' '+code+'"]').click()
  click('暂停')
  click('暂停')
  assert.equal(requests.length,3)
  assert.deepEqual(requests[2].body,{op:'watchAction',id:42,version:9,action:'pause'})
  requests[2].reply({...watch,items:[{...observation,status:'paused',version:10}]})
  await setImmediate()
  click('恢复')
  assert.deepEqual(requests[3].body,{op:'watchAction',id:42,version:10,action:'resume'})
  requests[3].reply(watch)
  await setImmediate()
  click('移除')
  assert.match(find('#watchTable .confirm').textContent,/30 天/)
  find('#watchTable .confirm button').click()
  assert.equal(find('#watchTable .confirm'),null)
  assert.equal(requests.length,4)
  click('移除')
  find('#watchTable .confirm button:last-child').click()
  assert.deepEqual(requests[4].body,{op:'watchAction',id:42,version:9,action:'remove'})
  requests[4].reject(new Error('private server failure'))
  await setImmediate()
  assert.match(find('#watchFeedback').textContent,/刷新核对/)
  tick(30000)
  assert.equal(requests[5].body,null)
  requests[5].reply({...watch,items:[{...observation,status:'removed',blockUntil:now+30*86400}]})
  await setImmediate()
  find('#watchHistory').click()
  assert.match(find('#watchTable tbody').textContent,/已移除.*不再加入/)
})

const marketJob={...done,symbol:'',name:'A 股 · 盘前研究',id:61,kind:'scheduled',reason:'交易日盘前',summary:'盘前概览',
  created:now+31200,started:now+31210,finished:now+31300,expires:now+33000}
const marketDetail={item:marketJob,report:{...report,summary:'盘前概览'},leads:[{kind:'scheduled',title:'盘前',stamp:now-600}],
  outcomes:[{symbol:code,message:'加入观察 <img>'}]}
const scheduleSettings={enabled:true,phases:{pre:true,noon:true,post:true},times:{
  CN:{pre:'08:45',noon:'12:00',post:'15:30'},HK:{pre:'09:00',noon:'12:15',post:'16:30'},
  US:{pre:'09:00',noon:'12:00',post:'16:30'}}}
const scheduled={now:now+36000,revision:2,settings:scheduleSettings,researchEnabled:true,markets:['CN'],
  stats:{calls:1,success:1,dropped:0,failed:0,normalRemaining:5},items:[marketJob],
  slots:Object.entries(scheduleSettings.times).flatMap(([market,times])=>Object.entries(times).map(([phase,time])=>{
    const at=Date.parse('2026-02-02T'+time+(market==='US'?'-05:00':'+08:00'))/1000
    const on=market==='CN',done=on&&phase==='pre'
    return {market,phase,at,day:'2026-02-02',status:!on?'off':done?'done':'pending',job:done?61:0,
      message:!on?'该市场已关闭':done?'':'等待开始',next:on?at+(done?86400:0):0}
  }))}
async function scheduleApp(t){
  const a=app(t)
  a.find('#researchToggle').click()
  a.find('#researchScheduleTab').click()
  assert.equal(a.requests[1].path,'research?schedule=1')
  assert.equal(a.requests[0].signal.aborted,true)
  a.requests[1].reply(scheduled)
  await setImmediate()
  return a
}

test('market sessions show local inputs, Beijing times, disabled markets, no manual runs and safe calendar messages',async t=>{
  const {find,requests,tick}=await scheduleApp(t)
  assert.equal(find('#researchList').hidden,true)
  assert.equal(find('#researchSchedule').hidden,false)
  assert.equal(find('#researchScheduleTab').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchSimulation').disabled,true)
  assert.ok(find('details[data-market=CN]').open)
  assert.equal(find('details[data-market=HK]').open,false)
  assert.equal(find('#scheduleMarkets').querySelectorAll('input[type=time]').length,9)
  assert.match(find('#scheduleNext').textContent,/02-02 12:00.*A 股午间/)
  assert.match(find('details[data-market=US]').textContent,/纽约时间.*已关闭.*02-02 22:00.*02-03 05:30/)
  assert.equal(find('input[data-market=US][data-phase=post]').value,'16:30')
  assert.deepEqual([...find('#scheduleMetrics').querySelectorAll('dd')].map(el=>el.textContent),['1','1','0','0','0','5'])
  assert.equal(find('#researchSchedule #researchRun'),null)
  assert.match(find('#scheduleHistory tbody').textContent,/盘前研究.*主动研究/)
  const slots=scheduled.slots.map(x=>({...x,status:'closed',job:0,message:'半日休市 <img>',next:0}))
  tick(30000)
  requests[2].reply({...scheduled,slots,items:[]})
  await setImmediate()
  assert.equal(find('#scheduleNext').textContent,'')
  assert.equal(find('#researchSchedule img'),null)
  assert.match(find('#scheduleMarkets').textContent,/半日休市/)
  assert.match(find('#scheduleEmpty').textContent,/暂无主动研究/)
  assert.equal(find('#scheduleMarkets button'),null)
  assert.ok(requests.every(r=>!r.body))
})

test('a scheduled report offers observation outcomes and return navigation without security-only actions',async t=>{
  const {find,requests,actions}=await scheduleApp(t)
  find('#scheduleMarkets button').click()
  assert.equal(requests[2].path,'research?id=61')
  requests[2].reply(marketDetail)
  await setImmediate()
  assert.match(find('#researchBack').textContent,/主动研究/)
  assert.match(find('#researchArticle').textContent,/盘前研究.*加入观察 <img>/)
  assert.equal(find('#researchArticle img'),null)
  for(const id of ['#researchSame','#researchChart']){
    assert.ok(find(id).hidden&&find(id).disabled)
    find(id).click()
  }
  assert.equal(requests.length,3)
  assert.equal(actions.includes(''),false)
  find('#researchBack').click()
  assert.equal(requests[3].path,'research?schedule=1')
  requests[3].reply(scheduled)
  await setImmediate()
  find('#scheduleAll').click()
  assert.equal(requests[4].path,'research?kind=scheduled')
  requests[4].reply({items:[marketJob]})
  await setImmediate()
  assert.equal(find('#researchKind').value,'scheduled')
  assert.match(find('#researchTable tbody').textContent,/盘前研究.*主动研究/)
  find('#researchTable td button').click()
  assert.equal(requests[5].path,'research?id=61')
  requests[5].reply(marketDetail)
  await setImmediate()
  find('#researchArticle button').click()
  assert.equal(requests[6].path,'research?watch=1')
  requests[6].reply(watch)
  await setImmediate()
  assert.equal(find('#researchWatch').hidden,false)
  assert.ok(requests.every(r=>!r.body))
})

test('market schedule drafts survive polls and validate each exchange before a revisioned save',async t=>{
  const {find,change,requests,tick}=await scheduleApp(t)
  const save=find('#scheduleSave')
  for(const [m,p,value] of [['CN','pre','09:30'],['CN','post','14:59'],['HK','noon','11:59'],
    ['HK','post','15:59'],['US','noon','13:31'],['US','post','20:01'],['US','pre','']]){
    const sel='input[data-market='+m+'][data-phase='+p+']'
    change(sel,value)
    save.click()
    assert.ok(find('details[data-market='+m+']').open)
    assert.match(find('#scheduleNotice').textContent,/时间须在/)
    assert.equal(requests.length,2)
    change(sel,scheduleSettings.times[m][p])
  }
  const pre='input[data-market=CN][data-phase=pre]'
  change(pre,'08:59')
  find('#scheduleNoon').click()
  tick(30000)
  requests[2].reply(scheduled)
  await setImmediate()
  assert.equal(find(pre).value,'08:59')
  assert.equal(find('#scheduleNoon').checked,false)
  save.click()
  save.click()
  assert.equal(requests.length,4)
  const settings={...scheduleSettings,phases:{...scheduleSettings.phases,noon:false},
    times:{...scheduleSettings.times,CN:{...scheduleSettings.times.CN,pre:'08:59'}}}
  assert.deepEqual(requests[3].body,{op:'scheduleSettings',revision:2,settings})
  requests[3].reject({status:409})
  await setImmediate()
  assert.equal(save.disabled,true)
  find('#scheduleReset').click()
  requests[4].reply({...scheduled,revision:3})
  await setImmediate()
  assert.equal(find(pre).value,'08:45')
  assert.equal(find('#scheduleNoon').checked,true)
  find('#scheduleEnabled').click()
  save.click()
  assert.equal(requests[5].body.revision,3)
  requests[5].reply({...scheduled,revision:4,settings:{...scheduleSettings,enabled:false}})
  await setImmediate()
  assert.match(find('#scheduleNotice').textContent,/设置已保存/)
  assert.match(find('#researchState').textContent,/已暂停/)
  assert.equal(find('#scheduleNext').textContent,'')
})
