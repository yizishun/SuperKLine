import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const page=read('research_center.html').replace('<!-- monitor -->',()=>read('monitor.html'))
  .replace('<!-- paper-learning -->',()=>read('paper_learning.html'))
  .replace('<!-- paper-compare -->',()=>read('paper_compare.html'))
  .replace('<!-- research-hub -->',()=>read('research_hub.html'))
  .replace('<!-- research-watch -->',()=>read('research_watch.html'))
  .replace('<!-- research-schedule -->',()=>read('research_schedule.html'))
  .replace('<!-- paper-trading -->',()=>read('paper_trading.html'))
  .replace('<!-- message-center -->',()=>read('message_center.html'))
const now=Date.UTC(2026,1,1,16,5)/1000
const code='600000.XSHG'
const settings={enabled:true,limit:30,reserve:6,focusLimit:24,exploreLimit:12,screen:true,screenLimit:20,
  codexConcurrency:3,screenConcurrency:2}
const stats={calls:8,urgentCalls:1,normalCalls:7,remaining:22,normalRemaining:17,screening:159,queued:3,running:1,
  queuedUrgent:1,runningUrgent:0,pauses:[],
  focusCalls:3,focusRemaining:17,exploreRemaining:3,focusReason:'',exploreReason:'',
  explore:{limit:12,used:4,morning:6,afternoon:5,flexible:1,available:3,remaining:8,releaseAt:now+46500},
  screen:{limit:20,used:2,morning:9,afternoon:9,flexible:2,available:9,remaining:18,releaseAt:now+46500,reason:''},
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
  const controls=['research','analysis','events'].map(name=>'<button id="'+name+'Toggle"></button>').join('')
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
    openResearchChart:item=>actions.push(item.symbol),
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
  assert.deepEqual(actions,['analysis','events','pause'])
  assert.equal(requests[0].path,'research')
  assert.equal(requests[0].body,null)
  requests[0].reply()
  await setImmediate()
  assert.match(find('#researchDate').textContent,/2026-02-02/)
  assert.match(find('#researchQueue').textContent,/待初筛 159\s*·\s*待 Codex 3紧急 1\s*·\s*研究中 1/)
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
  find('#analysisToggle').click()
  assert.equal(find('#researchCenter').hidden,true)
  assert.equal(actions.at(-1),'resume')
  assert.equal(jobs.size,0)
})

test('quota shows current usable allowance, subsequent release and independent screening limits',async t=>{
  const {find,requests}=app(t)
  find('#researchToggle').click()
  requests[0].reply({stats:{...stats,exploreRemaining:0,exploreReason:'上午探索及机动额度已用完',
    explore:{...stats.explore,used:7,available:0,remaining:5}}})
  await setImmediate()
  assert.match(find('#researchQuotaSummary').textContent,/剩余 22 次.*普通可用 17 次/)
  assert.match(find('#researchQuotaSlots').textContent,/探索.*上午 6.*下午 5.*机动 1.*初筛.*上午 9.*下午 9.*机动 2/)
  assert.match(find('#researchQuotaGrid').textContent,/7 \/ 12余 5 次.*13:00 开放.*余 18 批.*暂停初筛/)
  assert.equal(find('#researchRun').disabled,false)
  find('#researchRefresh').click()
  requests[1].reply({stats:{...stats,exploreRemaining:0,exploreReason:'全市场探索额度已用完',
    explore:{...stats.explore,used:12,available:0,remaining:0,releaseAt:0}}})
  await setImmediate()
  assert.match(find('#researchQuotaStatus').textContent,/探索今日已达上限.*初筛随之暂停.*重点和紧急/)
  assert.doesNotMatch(find('#researchQuotaGrid').textContent,/13:00/)
  find('#researchRefresh').click()
  requests[2].reply({stats:{...stats,focusRemaining:0,focusReason:'重点研究额度已用完',
    screen:{...stats.screen,used:20,remaining:0,available:0,releaseAt:0,reason:'今日筛选额度已用完'}}})
  await setImmediate()
  assert.match(find('#researchQuotaStatus').textContent,/已入选的任务仍可/)
  assert.match(find('#researchCost').textContent,/重点研究额度已用完/)
  assert.equal(find('#researchRun').disabled,true)
})

test('ordinary Codex and screening limits are editable separately from the reserved emergency lane',async t=>{
  const {find,requests,change}=app(t)
  find('#researchToggle').click()
  requests[0].reply()
  await setImmediate()
  find('#researchSettingsLink').click()
  requests[1].reply()
  await setImmediate()
  assert.equal(find('#researchCodexConcurrency').value,'3')
  assert.equal(find('#researchScreenConcurrency').value,'2')
  assert.match(find('#researchConcurrencyHint').textContent,/紧急研究独立 1 路.*合计最多 4 路/)
  const save=find('#researchSave')
  for(const [key,max] of [['Codex',6],['Screen',2]]){
    const selector='#research'+key+'Concurrency'
    for(const value of [0,1.5,max+1,'']){
      change(selector,value)
      save.click()
      assert.match(find('#researchNotice').textContent,new RegExp('并发上限须为 1 至 '+max))
      assert.equal(requests.length,2)
    }
    change(selector,key==='Codex'?6:1)
  }
  assert.match(find('#researchConcurrencyHint').textContent,/合计最多 7 路/)
  save.click()
  const changed={...settings,codexConcurrency:6,screenConcurrency:1}
  assert.deepEqual(requests[2].body,{op:'settings',revision:1,settings:changed})
  requests[2].reply({revision:2,settings:changed})
  await setImmediate()
  assert.equal(save.disabled,true)
  assert.equal(find('#researchPolicy').hidden,false)
  assert.equal(find('#researchScreenConcurrency').value,'1')
})

test('live research capacity distinguishes urgent calls and keeps showing screening at a full pool',async t=>{
  const {find,requests}=app(t)
  find('#researchToggle').click()
  const screenPace={interval:5,pending:20,capacity:20,full:true,inFlight:1,busy:true,waited:33}
  const busy={...stats,screenPace,queued:24,running:3,runningUrgent:1,poolReplaced:5,
    estimatedSeconds:123,tooLate:7,awaitingReopen:2}
  requests[0].reply({stats:busy})
  await setImmediate()
  assert.match(find('#researchDispatch').textContent,/普通研究 2 \/ 3.*紧急研究 1 \/ 1.*初筛并发 1 \/ 2.*探索候选池 20 \/ 20.*动态替换.*今日淘汰 5 条/)
  assert.match(find('#researchQuotaGrid').textContent,/筛选中/)
  assert.match(find('#researchDispatch').textContent,/单次研究预计 123 秒.*待复市核验 2 份/)
  assert.match(find('#researchCounts summary').textContent,/过期 3 条.*时间不足未启动 7 条/)
  find('#researchRefresh').click()
  requests[1].reply({stats:{...busy,screenPace:{...screenPace,inFlight:0,busy:false}}})
  await setImmediate()
  assert.match(find('#researchQuotaGrid').textContent,/间隔 5 秒/)
  assert.doesNotMatch(find('#researchQuotaGrid').textContent,/等待 Codex/)
})

test('research and monitor keep separate drafts, API paths and revision checks on tab switches',async t=>{
  const {find,requests,change}=app(t)
  const monitor={settings:{enabled:true,rise:5,fall:5,move:2,cooldown:30},revision:7,
    markets:[],priority:[],signals:[],totalCount:0,activeCount:0}
  find('#researchToggle').click()
  requests[0].reply()
  await setImmediate()
  find('#researchSettingsLink').click()
  requests[1].reply()
  await setImmediate()
  change('#researchExploreLimit',25)
  find('#researchSave').click()
  assert.equal(requests.length,2)
  assert.match(find('#researchNotice').textContent,/0 至 24/)
  change('#researchFocusLimit',11)
  change('#researchExploreLimit',21)
  find('#researchMonitorTab').click()
  assert.equal(requests[2].path,'monitor')
  requests[2].reply(monitor)
  await setImmediate()
  change('#monitorRise',7)
  find('#researchTasksGroup').click()
  requests[3].reply()
  await setImmediate()
  assert.equal(find('#researchPolicy').hidden,true)
  find('#researchSettingsLink').click()
  requests[4].reply()
  await setImmediate()
  assert.equal(find('#researchPolicy').hidden,false)
  assert.equal(find('#researchExploreLimit').value,'21')
  find('#researchSave').click()
  assert.equal(requests[5].path,'research')
  const changed={...settings,focusLimit:11,exploreLimit:21}
  assert.deepEqual(requests[5].body,{op:'settings',revision:1,settings:changed})
  assert.equal(find('#researchMonitorTab').disabled,true)
  requests[5].reply({revision:2,settings:changed})
  await setImmediate()
  find('#researchMonitorTab').click()
  requests[6].reply(monitor)
  await setImmediate()
  assert.equal(find('#monitorRise').value,'7')
  find('#monitorSave').click()
  assert.equal(requests[7].path,'monitor')
  assert.equal(requests[7].body.revision,7)
  assert.equal(requests[7].body.settings.rise,7)
  assert.equal(requests[7].body.settings.exploreLimit,undefined)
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
  find('#researchSettingsLink').click()
  assert.equal(requests[3].path,'research')
  requests[3].reply()
  await setImmediate()
  assert.equal(find('#researchSettingsLink').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchRecordsTab').getAttribute('aria-pressed'),'false')
  assert.equal(find('#researchTasksGroup').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchList').hidden,true)
  assert.equal(find('#researchPolicy').hidden,false)
  change('#researchScreenLimit',60)
  find('#researchSave').click()
  const updated={revision:2,settings:{...settings,screenLimit:60}}
  assert.equal(requests[4].body.op,'settings')
  requests[4].reply(updated)
  await setImmediate()
  assert.equal(find('#researchPolicy').hidden,false)
  assert.equal(find('#researchList').hidden,true)
  assert.match(find('#researchNotice').textContent,/已保存/)
  find('#researchRecordsTab').click()
  assert.equal(find('#researchPolicy').hidden,true)
  assert.equal(find('#researchSettingsLink').getAttribute('aria-pressed'),'false')
  assert.equal(find('#researchRecordsTab').getAttribute('aria-pressed'),'true')
  assert.equal(requests[5].path,path)
  assert.equal(requests[5].body,null)
  requests[5].reply({items:[done],...updated})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/测试摘要/)
  assert.equal(find('#researchSave').disabled,true)
})

test('preserves edited values across refresh, checks limits, saves once and recovers stale revisions',async t=>{
  const {find,requests,tick,change}=app(t)
  find('#researchToggle').click()
  requests[0].reply()
  await setImmediate()
  find('#researchSettingsLink').click()
  requests[1].reply()
  await setImmediate()
  const save=find('#researchSave')
  for(const [key,bad] of [['Limit',[0,201,1.2]],['Reserve',[-1,30,2.2]],['ScreenLimit',[0,300,1.1]]]){
    const selector='#research'+key,old=find(selector).value
    for(const value of bad){
      change(selector,value)
      save.click()
      assert.match(find('#researchNotice').textContent,/须为/)
      assert.equal(requests.length,2)
    }
    change(selector,old)
  }
  change('#researchLimit',40)
  find('#researchScreen').click()
  assert.equal(find('#researchRun').disabled,true)
  tick(30000)
  requests[2].reply()
  await setImmediate()
  assert.equal(find('#researchLimit').value,'40')
  tick(30000)
  save.click()
  save.click()
  assert.equal(requests[3].signal.aborted,true)
  assert.equal(requests.length,5)
  assert.deepEqual(requests[4].body,{op:'settings',revision:1,settings:{...settings,limit:40,screen:false}})
  requests[3].reply({revision:2})
  requests[4].reject({status:409})
  await setImmediate()
  assert.equal(save.disabled,true)
  assert.equal(find('#researchReset').hidden,false)
  find('#researchReset').click()
  requests[5].reply({revision:2,settings:{...settings,limit:70}})
  await setImmediate()
  assert.equal(find('#researchLimit').value,'70')
  find('#researchEnabled').click()
  save.click()
  requests[6].reply({revision:3,settings:{...settings,enabled:false}})
  await setImmediate()
  assert.equal(find('#researchSettingsLink').getAttribute('aria-pressed'),'true')
  find('#researchRecordsTab').click()
  requests[7].reply({revision:3,settings:{...settings,enabled:false}})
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
  assert.equal(find('#monitorToggle'),null)
  find('#researchToggle').click()
  find('#researchMonitorTab').click()
  await setImmediate()
  assert.equal(find('#monitorLatest').textContent,'A 股 · 盘前研究 · 查看报告 ›')
  assert.match(find('#monitorJobs').textContent,/待初筛 159 · 待 Codex 3（紧急 1） · 研究中 1/)
  find('#monitorLatest').click()
  await setImmediate()
  assert.match(find('#researchArticle').textContent,/盘前研究/)
  assert.equal(find('#researchChart').hidden,true)
  find('#researchBack').click()
  await setImmediate()
  assert.equal(find('#monitor').hidden,false)
  find('#researchRecordsTab').click()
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

const policy={enabled:true,capacity:30,related:2,days:7,maxDays:30,cooldown:120,blockDays:30,news:true,newsLimit:20,immediate:true,rotation:true,rotationLimit:8}
const observation={id:42,version:9,symbol:code,market:'CN',name:'证券 <script>',status:'active',sourceId:10,
  sourceSymbol:'000001.XSHE',reason:'等待新公告 <i>',created:now-3600,updated:now,until:now+86400*7,
  lastTrigger:now-20,blockUntil:0,message:'',conditions:[{kind:'news',label:'订单获批',keywords:['中标','合同']},{kind:'price_range',label:'进入目标区间'}],
  latestNews:{title:'公告 <img>',stamp:now-120,reason:'项目获批'},lastJob:17}
const watch={now,revision:6,settings:policy,researchEnabled:true,monitorEnabled:true,markets:['CN'],
  stats:{active:2,added:2,triggered:1,stopped:0,expired:1,removed:0,newsCalls:3,normalRemaining:5,
    changes:1,comparisons:2,paper:1,candidate:1,candidateLimit:50},
  reviews:[{id:27,market:'CN',status:'done',finished:now-5,name:'AI 观察 · 盘后整理',summary:'保持原名单',changes:[]},
    {id:26,market:'CN',status:'done',finished:now-150,name:'AI 观察 · 盘中比较',changes:[
      {reason:'核实披露 <img>',outgoing:{symbol:code,name:'原证券',change:-3.2},incoming:{symbol:'600010.XSHG',name:'新证券',change:1.2}}]}],
  items:[observation,{...observation,id:43,symbol:'AAPL.US',name:'样例',market:'US'},
    {...observation,id:45,symbol:'600011.XSHG',name:'模拟股票',paper:1},
    {...observation,id:46,symbol:'600012.XSHG',name:'候补股票',status:'candidate'},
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

test('research tabs show the independent watch list, market status, and safe event text',async t=>{
  const {find,requests,change,tick}=await watchApp(t)
  assert.equal(find('#researchList').hidden,true)
  assert.equal(find('#researchWatch').hidden,false)
  assert.equal(find('#researchWatchTab').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchSimulation').getAttribute('aria-pressed'),'false')
  assert.equal(requests.length,2)
  assert.deepEqual([...find('#watchMetrics').querySelectorAll('dd')].map(el=>el.textContent),['2','1','0','2 / 8','1','3 / 20'])
  assert.match(find('#watchCurrent').textContent,/2\/30/)
  assert.match(find('#watchScope').textContent,/到期 1 只/)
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

test('separate paper and candidate lists, safe comparison details and manual protection',async t=>{
  const {find,requests,change}=await watchApp(t)
  const rows=find('#watchTable tbody')
  find('#watchPaper').click()
  assert.equal(rows.rows.length,1)
  assert.match(rows.textContent,/模拟股票/)
  assert.equal(rows.querySelector('[aria-label^=锁定]'),null)
  find('#watchBench').click()
  assert.equal(rows.rows.length,1)
  assert.match(rows.textContent,/候补股票/)
  assert.equal(rows.querySelector('[aria-label^=暂停]'),null)
  find('#watchMoves').click()
  const reviews=find('#watchReviews tbody')
  assert.match(reviews.textContent,/未调整.*保持原名单/)
  assert.match(reviews.textContent,/-3\.20%.*\+1\.20%.*核实披露 <img>/)
  assert.equal(reviews.querySelector('img'),null)
  change('#watchFind','600010')
  assert.equal(reviews.rows.length,1)
  change('#watchFind','')
  find('#watchCurrent').click()
  find('#watchTable [aria-label="锁定 '+code+'"]').click()
  assert.deepEqual(requests[2].body,{op:'watchAction',id:42,version:9,action:'lock'})
  requests[2].reply({...watch,items:[{...observation,locked:1,version:10}]})
  await setImmediate()
  assert.match(rows.textContent,/已锁定/)
  find('#watchTable [aria-label="解锁 '+code+'"]').click()
  assert.deepEqual(requests[3].body,{op:'watchAction',id:42,version:10,action:'unlock'})
  requests[3].reply(watch)
  await setImmediate()
  find('#watchMoves').click()
  reviews.querySelector('td:last-child button').click()
  assert.equal(requests[4].path,'research?id=27')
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
  change('#watchRotationLimit',0)
  find('#watchSave').click()
  assert.match(find('#watchNotice').textContent,/1 至 30/)
  change('#watchRotationLimit',6)
  find('#watchRotation').click()
  find('#watchNews').click()
  find('#watchImmediate').click()
  tick(30000)
  requests[2].reply(watch)
  await setImmediate()
  assert.equal(find('#watchDays').value,'20')
  find('#watchSave').click()
  find('#watchSave').click()
  assert.equal(requests.length,4)
  const settings={...policy,days:20,related:1,news:false,immediate:false,rotation:false,rotationLimit:6}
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
  assert.equal(find('#researchSimulation').getAttribute('aria-pressed'),'false')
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

const quote={symbol:code,name:'模拟证券',last:'10.00',stamp:now-86400,bid:'9.99',ask:'10.01',halted:false,kind:'stock',
  digits:2,minimum:100,step:100}
const paperPolicy={enabled:false,accounts:{free:true,event:true,value:true,trend:true,probe:false},maxBuyPct:10,maxPositionPct:25,dailyBuys:6}
const paperAuto={revision:0,settings:paperPolicy,active:false,status:'已关闭',buysToday:0}
const paperChoice={id:1,jobId:10,account:'free',symbol:code,action:'buy',operation:'加仓',sizePct:3,limit:'10.00',
  days:7,reason:'订单持续增长，等待交付验证。',invalidIf:'交付量连续两期下滑。',stamp:now-60,status:'partial',
  note:'等待新盘口',orderId:9,qty:300,filled:250,expires:now+35700,reference:'9.99'}
const hold={...paperChoice,id:2,jobId:9,symbol:'000001.XSHE',action:'hold',operation:'观望',sizePct:0,limit:null,days:3,
  reason:'缺少最新公告。',invalidIf:'公司发布业绩预告。',status:'hold',note:'',orderId:null,qty:0,filled:0,expires:0,reference:null}
const blocked={...hold,id:3,jobId:8,symbol:'600001.XSHG',action:'buy',operation:'买入',sizePct:10,
  reason:'新增订单已披露。',invalidIf:'履约进度推迟。',status:'blocked',note:'达到单股仓位上限，未提交模拟委托。'}
const simulated={now,account:'free',accounts:['free','event','value','trend','probe'].map((id,i)=>({id,
  name:['Codex 自由投资','事件驱动','中长期投资','趋势投资','进攻试仓'][i],initial:'100000.00',cash:'97495.00',frozen:'500.00',
  available:'96995.00',marketValue:'2500.00',equity:'99995.00',pnl:'-5.00',realized:'0.00',unrealized:'-5.00',
  returnPct:'-0.01',positions:1,pending:1})),
  session:{day:'2026-02-02',opens:now+33900,closes:now+53520,live:false},message:'',error:'',
  auto:paperAuto,decisions:[],
  positions:[{symbol:code,name:quote.name,qty:250,available:150,today:100,frozen:0,cost:'10.02',last:'10.00',
    value:'2500.00',pnl:'-5.00',asOf:now-86400}],
  orders:[{id:9,symbol:code,name:quote.name,side:'buy',price:'10.00',qty:300,filled:250,average:'10.00',
    fees:'5.00',frozen:'500.00',status:'partial',day:'2026-02-02',created:now-60,updated:now,note:'等待新盘口',
    source:'manual',jobId:null,expires:0}],
  fills:[{id:2,orderId:9,symbol:code,name:quote.name,side:'buy',price:'10.00',qty:250,amount:'2500.00',fees:'5.00',stamp:now,
    source:'manual',jobId:null}],
  ledger:[{id:2,orderId:9,symbol:code,type:'buy',delta:'-2505.00',cash:'97495.00',frozen:'500.00',stamp:now},
    {id:1,orderId:null,symbol:'',type:'initial',delta:'100000.00',cash:'100000.00',frozen:'0.00',stamp:now}]}

const automated={...simulated,auto:{revision:1,settings:{...paperPolicy,enabled:true,dailyLimitEnabled:true},active:true,status:'运行中',buysToday:1},
  orders:[{...simulated.orders[0],source:'codex',jobId:10,expires:paperChoice.expires}],
  fills:[{...simulated.fills[0],source:'codex',jobId:10}],decisions:[paperChoice,hold,blocked]}

async function paperApp(t,seed='',fixture=simulated){
  const a=app(t)
  a.w.portfolioResearch.open(seed)
  a.find('#researchSimulation').click()
  assert.equal(a.requests[1].path,'paper?account=free')
  assert.equal(a.requests[1].body,null)
  assert.ok(a.requests[0].signal.aborted)
  a.requests[1].reply(fixture)
  await setImmediate()
  return a
}

test('paper account summaries, fills and cash ledger stay separate and never fire trades on account change or polling',async t=>{
  const {find,requests,tick}=await paperApp(t)
  assert.equal(find('#researchSimulation').getAttribute('aria-pressed'),'true')
  assert.equal(find('#researchList').hidden,true)
  const holder=find('#paperAccounts')
  assert.equal(holder.children.length,5)
  assert.equal(holder.firstElementChild.getAttribute('aria-pressed'),'true')
  assert.deepEqual([...find('#paperMetrics').querySelectorAll('dd')].map(el=>el.textContent),
    ['99,995.00','96,995.00','500.00','2,500.00','-5.00','-0.01%'])
  assert.match(find('#paperBalance').textContent,/现金余额 97,495.00/)
  assert.match(find('#paperTable').textContent,/模拟证券.*250150/)
  find('#paperTabs button:nth-child(3)').click()
  assert.match(find('#paperTable').textContent,/买入#9.*2,500.00/)
  find('#paperTabs button:nth-child(4)').click()
  assert.match(find('#paperTable').textContent,/买入#9.*-2,505.00.*初始资金/)
  tick(5000)
  holder.children[1].click()
  assert.ok(requests[2].signal.aborted)
  assert.equal(requests[3].path,'paper?account=event')
  requests[3].reply({...simulated,account:'event',positions:[],orders:[]})
  requests[2].reply(simulated)
  await setImmediate()
  assert.equal(holder.children[1].getAttribute('aria-pressed'),'true')
  assert.match(find('#paperEmpty').textContent,/暂无持仓记录/)
  holder.children[3].click()
  requests[4].reject(new Error('sensitive'))
  await setImmediate()
  assert.match(find('#paperNotice').textContent,/切换失败/)
  assert.equal(holder.children[1].getAttribute('aria-pressed'),'true')
  assert.ok(requests.every(r=>!r.body))
})

test('off-hours manual limit buy requires confirmation, checks funds, pegs the session day and retries only on click with one id',async t=>{
  const {find,requests,tick,change}=await paperApp(t,code)
  tick(350)
  assert.equal(requests[2].path,'paper/quote?symbol='+code)
  requests[2].reply(quote)
  await setImmediate()
  assert.match(find('#paperSession').textContent,/非连续竞价.*2026-02-02/)
  assert.match(find('#paperQuote').textContent,/买一 9.99.*卖一 10.01/)
  assert.equal(find('#paperPrice').value,'10.01')
  assert.equal(find('#paperQty').value,'100')
  const preview=find('#paperPreview'),confirm=find('#paperConfirm')
  change('#paperQty','101')
  preview.click()
  assert.match(find('#paperNotice').textContent,/递增单位/)
  change('#paperQty','10000')
  preview.click()
  assert.match(find('#paperNotice').textContent,/可用资金不足/)
  change('#paperPrice','10.111')
  preview.click()
  assert.match(find('#paperNotice').textContent,/2 位小数/)
  change('#paperPrice','10.25')
  change('#paperQty','4000')
  preview.click()
  assert.equal(requests.length,3)
  assert.match(find('#paperReview').textContent,/Codex 自由投资.*模拟买入.*10.25.*4000/)
  assert.match(find('#paperEstimate').textContent,/2026-02-02.*12.30.*41,012.30/)
  assert.ok(find('#paperPrice').disabled)
  assert.equal(find('#paperConfirmation').hidden,false)
  confirm.click()
  confirm.click()
  assert.equal(requests.length,4)
  assert.equal(requests[3].path,'paper')
  const {requestId,...body}=requests[3].body
  assert.match(requestId,/^[a-z0-9-]{36}$/i)
  assert.deepEqual(body,{op:'place',side:'buy',account:'free',symbol:code,qty:4000,price:'10.25',day:'2026-02-02'})
  requests[3].reject(new Error('private data'))
  await setImmediate()
  assert.match(find('#paperNotice').textContent,/未收到结果/)
  tick(5000)
  assert.equal(requests[4].body,null)
  requests[4].reply(simulated)
  await setImmediate()
  confirm.click()
  assert.deepEqual(requests[5].body,requests[3].body)
  requests[5].reply({...simulated,message:'模拟委托 #11 已登记。'})
  await setImmediate()
  assert.match(find('#paperNotice').textContent,/#11/)
  assert.match(find('#paperTable').textContent,/部分成交/)
  assert.equal(find('#paperConfirmation').hidden,true)
  assert.equal(find('#paperQty').value,'')
})

test('sell ticket offers this account’s holdings and explains frozen or T+1 shares without placing an order',async t=>{
  const held=simulated.positions[0]
  const locked={...held,symbol:'600001.XSHG',name:'受限 <img>',available:0,frozen:150}
  const {find,requests,tick}=await paperApp(t,'',{...simulated,positions:[held,locked]})
  const sell=find('#paperSell'),picker=find('#paperSellSymbol'),preview=find('#paperPreview')
  sell.click()
  assert.equal(sell.getAttribute('aria-pressed'),'true')
  assert.ok(find('#paperBuyField').hidden&&!find('#paperSellField').hidden)
  assert.equal(preview.textContent,'预览卖出')
  assert.ok(preview.disabled&&find('#paperQty').disabled)
  assert.equal(picker.length,3)
  assert.equal(picker.querySelector('img'),null)
  picker.value=locked.symbol
  picker.onchange()
  requests[2].reply({...quote,symbol:locked.symbol})
  await setImmediate()
  assert.match(find('#paperSellInfo').textContent,/可卖 0股.*卖单冻结 150股.*T\+1 受限 100股/)
  assert.ok(preview.disabled)
  picker.value=code
  picker.onchange()
  requests[3].reply(quote)
  await setImmediate()
  assert.ok(!preview.disabled)
  assert.equal(find('#paperPrice').value,'9.99')
  find('#paperBuy').click()
  assert.ok(!find('#paperBuyField').hidden&&find('#paperSellField').hidden)
  assert.equal(preview.textContent,'预览买入')
  assert.equal(find('#paperPrice').value,'10.01')
  sell.click()
  assert.equal(picker.value,code)
  assert.equal(find('#paperQty').value,'100')
  preview.click()
  assert.match(find('#paperReview').textContent,/模拟卖出/)
  tick(5000)
  requests[4].reply({...simulated,positions:[{...held,available:50,frozen:100}]})
  await setImmediate()
  assert.ok(find('#paperConfirmation').hidden)
  assert.match(find('#paperNotice').textContent,/可卖数量已变化/)
  tick(5000)
  requests[5].reply({...simulated,positions:[]})
  await setImmediate()
  assert.ok(preview.disabled&&picker.disabled)
  assert.match(find('#paperSellInfo').textContent,/暂无持仓/)
  assert.equal(find('#paperQuote').textContent,'')
  assert.ok(requests.every(r=>!r.body))
})

test('sell fill shortcuts switch accounts and filter executed trades separately from order or decision history',async t=>{
  const accounts=simulated.accounts.map(item=>({...item,todaySellCount:item.id==='trend'?1:0}))
  const {w,find,requests,tick}=await paperApp(t,'',{...simulated,accounts})
  const scrolled=[]
  w.HTMLElement.prototype.scrollIntoView=function(){scrolled.push(this)}
  find('#paperSellFills').click()
  assert.equal(find('#paperRecordSide').value,'sell')
  assert.match(find('#paperEmpty').textContent,/暂无卖出成交/)
  assert.equal(scrolled[0],find('#paperEmpty'))
  const shortcut=find('#paperAccounts .saleLink')
  assert.match(shortcut.getAttribute('aria-label'),/趋势投资今日卖出成交 1 笔/)
  shortcut.click()
  assert.equal(requests[2].path,'paper?account=trend')
  const sold={...simulated.fills[0],side:'sell',id:3,orderId:10,source:'codex',price:'10.25',qty:100,amount:'1025.00'}
  const decision={...paperChoice,account:'trend',action:'sell',operation:'减仓',fillStamp:now,average:'10.2500',filled:100}
  const selected={...simulated,accounts,account:'trend',fills:[...Array(100).fill(simulated.fills[0]),sold],
    decisions:[...Array(100).fill(hold),decision]}
  requests[2].reply(selected)
  await setImmediate()
  const table=find('#paperTable')
  assert.match(table.textContent,/卖出#10 · Codex.*10\.25100.*02-02 00:05:00/)
  assert.doesNotMatch(table.textContent,/买入#9/)
  assert.equal(scrolled[1],table.tBodies[0].rows[0])
  tick(5000)
  requests[3].reply(selected)
  await setImmediate()
  assert.equal(scrolled.length,2)
  assert.equal(find('#paperRecordSide').value,'sell')
  find('#paperTabs button:nth-child(5)').click()
  assert.match(find('#paperDecisions').textContent,/减仓.*成交均价 10\.2500 元/)
  assert.doesNotMatch(find('#paperDecisions').textContent,/观望/)
  find('#paperRecordSide').value=''
  find('#paperRecordSide').onchange()
  assert.equal(find('#paperDecisions').children.length,100)
  assert.doesNotMatch(find('#paperDecisions').textContent,/减仓/)
  find('#paperRecordSide').value='sell'
  find('#paperRecordSide').onchange()
  find('#paperTabs button:nth-child(2)').click()
  assert.match(find('#paperEmpty').textContent,/暂无卖出委托/)
  const direction=find('#paperRecordSide')
  direction.value='buy'
  direction.onchange()
  assert.match(table.textContent,/买入#9/)
  assert.ok(requests.every(r=>!r.body))
})

test('a partial paper order can cancel only its remainder and the position sale honors sellable inventory and odd lots',async t=>{
  const {find,requests,change}=await paperApp(t)
  find('#paperTable .operations button').click()
  assert.equal(requests[2].path,'paper/quote?symbol='+code)
  requests[2].reply(quote)
  await setImmediate()
  assert.equal(find('#paperPrice').value,'9.99')
  assert.match(find('#paperSellInfo').textContent,/可卖 150股.*T\+1 受限 100股/)
  change('#paperQty','200')
  find('#paperPreview').click()
  assert.match(find('#paperNotice').textContent,/可卖数量不足/)
  change('#paperQty','50')
  find('#paperPreview').click()
  assert.match(find('#paperEstimate').textContent,/5.25.*494.25/)
  assert.equal(requests.length,3)
  find('#paperConfirm').click()
  assert.equal(requests[3].body.side,'sell')
  assert.equal(requests[3].body.qty,50)
  requests[3].reply(simulated)
  await setImmediate()
  find('#paperTable .operations button').click()
  assert.match(find('#paperEstimate').textContent,/剩余的 50/)
  assert.equal(requests.length,4)
  find('#paperEdit').click()
  find('#paperTable .operations button').click()
  find('#paperConfirm').click()
  assert.deepEqual(requests[4].body,{op:'cancel',account:'free',id:9})
  requests[4].reply({...simulated,orders:[{...simulated.orders[0],status:'cancelled',note:'剩余订单已撤销'}]})
  await setImmediate()
  assert.match(find('#paperTable').textContent,/已撤单/)
  assert.equal(find('#paperTable .operations button'),null)
})

test('stale quotes and invalid symbols cannot enable orders, ETF precision is retained and a day change expires confirmation',async t=>{
  const {find,requests,change,tick}=await paperApp(t)
  change('#paperSymbol','AAPL.US')
  assert.equal(requests.length,2)
  change('#paperSymbol','600000')
  tick(350)
  change('#paperSymbol','510300')
  tick(350)
  assert.equal(requests[3].path,'paper/quote?symbol=510300')
  assert.equal(requests[2].signal.aborted,true)
  const etf={...quote,symbol:'510300.XSHG',kind:'etf',name:'样例 <img>',digits:3,ask:'3.111'}
  requests[3].reply({...etf,halted:true})
  requests[2].reply(quote)
  await setImmediate()
  assert.match(find('#paperQuote').textContent,/样例.*已停牌/)
  assert.equal(find('#paperQuote img'),null)
  assert.equal(find('#paperPreview').disabled,true)
  find('#paperRefreshQuote').click()
  requests[4].reply(etf)
  await setImmediate()
  find('#paperPreview').click()
  assert.match(find('#paperReview').textContent,/3.111.*100 份/)
  tick(5000)
  requests[5].reply({...simulated,session:{...simulated.session,day:'2026-02-03'}})
  await setImmediate()
  assert.match(find('#paperNotice').textContent,/交易日已变化/)
  find('#paperConfirm').click()
  assert.ok(requests.every(r=>!r.body))
})

test('paper trading shows missing-calendar and quote errors and invalidates a cancel if more shares fill',async t=>{
  const {find,requests,change,tick}=await paperApp(t)
  find('#paperTabs button:nth-child(2)').click()
  find('#paperTable .operations button').click()
  tick(5000)
  requests[2].reply({...simulated,orders:[{...simulated.orders[0],filled:270}],session:{day:'',live:false},error:'请更新交易日历。'})
  await setImmediate()
  assert.match(find('#researchError').textContent,/请更新交易日历/)
  assert.match(find('#paperNotice').textContent,/委托状态已变化/)
  assert.equal(find('#paperConfirmation').hidden,true)
  change('#paperSymbol','600000.sh')
  tick(350)
  requests[3].reject({status:503,message:'未取得可核对的证券报价。'})
  await setImmediate()
  assert.match(find('#paperQuote').textContent,/证券报价/)
  assert.ok(find('#paperPreview').disabled)
  find('#paperRefreshQuote').click()
  requests[4].reply(quote)
  await setImmediate()
  assert.ok(find('#paperPreview').disabled)
  find('#paperRefreshQuote').click()
  find('#researchWatchTab').click()
  assert.ok(requests[5].signal.aborted)
  requests[5].reply(quote)
  requests[6].reply(watch)
  await setImmediate()
  assert.equal(find('#paperTrading').hidden,true)
  assert.equal(find('#researchWatch').hidden,false)
  assert.ok(requests.every(r=>!r.body))
})

test('probe account has its own switch, profile, journal and versioned decisions',async t=>{
  const {find,requests}=await paperApp(t)
  assert.equal(find('#paperAuto-probe').checked,false)
  const tab=find('#paperAccounts button:last-child')
  assert.equal(tab.textContent,'进攻试仓')
  tab.click()
  assert.equal(requests[2].path,'paper?account=probe')
  const settings={...paperPolicy,enabled:true,accounts:{...paperPolicy.accounts,probe:true}}
  requests[2].reply({...simulated,account:'probe',auto:{...paperAuto,settings,status:'自动模拟已开启',active:true},
    decisions:[{...paperChoice,account:'probe',strategyVersion:2}]})
  await setImmediate()
  assert.match(find('#paperStrategy').textContent,/小仓位.*5%/)
  assert.match(find('#paperAutoStatus').textContent,/5 个账户/)
  assert.equal(find('#paperAuto-probe').checked,true)
  find('#paperTabs button:last-child').click()
  assert.match(find('#paperDecisions').textContent,/策略 v2/)
  assert.ok(requests.every(r=>r.body===null))
})

test('unlimited daily buys keep the per-account counter and actual turnover across a session rollover',async t=>{
  const today={day:'2026-02-02',buys:7,turnoverPct:'18.26',turnoverAmount:'18260.00',base:'previous'}
  const settings={...paperPolicy,enabled:true}
  const fixture={...automated,session:{...simulated.session,day:'2026-02-03'},auto:{...automated.auto,settings,today,buysToday:0}}
  const {find,requests,change}=await paperApp(t,'',fixture)
  const toggle=find('#paperDailyLimitEnabled'),limit=find('#paperDailyBuys'),save=find('#paperAutoSave')
  assert.ok(!toggle.checked&&limit.disabled&&save.disabled)
  assert.match(find('#paperBalance').textContent,/今日自动买单 7 笔.*今日换手率 18\.26%/)
  assert.match(find('#paperBalance span:last-child').title,/18,260\.00 元.*上一交易日/)
  assert.match(find('#paperAutoStatus').textContent,/2026-02-03 本账户自动买单 0 笔.*不限笔数/)
  toggle.click()
  assert.ok(!limit.disabled)
  change('#paperDailyBuys',9)
  save.click()
  const capped={...settings,dailyLimitEnabled:true,dailyBuys:9}
  assert.deepEqual(requests[2].body.settings,capped)
  requests[2].reply({...fixture,auto:{...fixture.auto,settings:capped,revision:2}})
  await setImmediate()
  assert.match(find('#paperAutoStatus').textContent,/0 \/ 9 笔/)
  change('#paperDailyBuys','')
  toggle.click()
  assert.ok(limit.disabled)
  assert.equal(limit.value,'9')
  save.click()
  const unlimited={...capped,dailyLimitEnabled:false}
  assert.deepEqual(requests[3].body.settings,unlimited)
  requests[3].reply({...fixture,auto:{...fixture.auto,revision:3,settings:unlimited,
    today:{...today,turnoverPct:null,base:'unavailable'}}})
  await setImmediate()
  assert.match(find('#paperBalance').textContent,/今日自动买单 7 笔.*今日换手率 —/)
  assert.match(find('#paperAutoStatus').textContent,/不限笔数/)
})

test('Codex simulation stays off until a revisioned save, checks all limits and leaves the manual ticket alone',async t=>{
  const {find,requests,change,tick}=await paperApp(t)
  const panel=find('#paperAuto'),save=find('#paperAutoSave'),enabled=find('#paperAutoEnabled')
  const status=find('#paperAutoStatus'),notice=find('#paperAutoNotice')
  assert.ok(!panel.hidden&&!panel.open&&!enabled.checked&&save.disabled)
  assert.match(status.textContent,/已关闭/)
  panel.open=true
  assert.match(panel.textContent,/撤销.*手动委托不受影响/)
  change('#paperPrice','9.96')
  enabled.click()
  for(const id of ['free','event','value','trend'])find('#paperAuto-'+id).click()
  save.click()
  assert.match(notice.textContent,/至少选择一个账户/)
  find('#paperAuto-value').click()
  find('#paperDailyLimitEnabled').click()
  for(const [field,max] of [['#paperMaxBuyPct',30],['#paperMaxPositionPct',100],['#paperDailyBuys',50]]){
    for(const bad of [0,1.5,max+1,'']){
      change(field,bad)
      save.click()
      assert.match(notice.textContent,/须为 .*整数/)
    }
    change(field,max)
  }
  change('#paperMaxPositionPct',29)
  save.click()
  assert.match(notice.textContent,/不能低于/)
  assert.equal(requests.length,2)
  change('#paperMaxPositionPct',30)
  tick(5000)
  requests[2].reply(simulated)
  await setImmediate()
  assert.match(status.textContent,/已关闭/)
  assert.equal(find('#paperDailyBuys').value,'50')
  assert.ok(!find('#paperAuto-free').checked&&enabled.checked)
  save.click()
  save.click()
  assert.ok(enabled.disabled&&find('#paperBuy').disabled)
  const settings={enabled:true,accounts:{free:false,event:false,value:true,trend:false,probe:false},maxBuyPct:30,maxPositionPct:30,dailyBuys:50,dailyLimitEnabled:true}
  assert.equal(requests.length,4)
  assert.equal(requests[3].path,'paper')
  assert.deepEqual(requests[3].body,{op:'autoSettings',revision:0,account:'free',settings})
  requests[3].reply({...simulated,auto:{...automated.auto,settings,active:false,status:'已暂停 · 沪深市场关闭'}})
  await setImmediate()
  assert.match(status.textContent,/暂停.*沪深市场关闭.*1 个账户.*当前账户未启用/)
  assert.match(notice.textContent,/设置已保存/)
  assert.equal(find('#paperPrice').value,'9.96')
  assert.equal(find('#paperTabs button[aria-pressed=true]').textContent,'持仓1')
  assert.ok(save.disabled&&!enabled.disabled)
})

test('automated policy protects drafts on stale polls and 409s, and shows cancellation count only after saving',async t=>{
  const {find,requests,change,tick}=await paperApp(t,'',automated)
  const save=find('#paperAutoSave'),reload=find('#paperAutoReset'),notice=find('#paperAutoNotice')
  assert.match(find('#paperAutoStatus').textContent,/运行中.*1 \/ 6 笔/)
  change('#paperDailyBuys',8)
  tick(5000)
  const changed={...automated,auto:{...automated.auto,revision:2,settings:{...automated.auto.settings,dailyBuys:4}}}
  requests[2].reply(changed)
  await setImmediate()
  assert.match(notice.textContent,/重载/)
  assert.equal(find('#paperDailyBuys').value,'8')
  assert.ok(save.disabled&&!reload.hidden)
  reload.click()
  requests[3].reply(changed)
  await setImmediate()
  assert.equal(find('#paperDailyBuys').value,'4')
  find('#paperAutoEnabled').click()
  save.click()
  assert.equal(requests[4].body.revision,2)
  requests[4].reject({status:409})
  await setImmediate()
  assert.ok(save.disabled&&!reload.hidden)
  assert.match(notice.textContent,/重载/)
  reload.click()
  requests[5].reply({...automated,auto:{...automated.auto,revision:3}})
  await setImmediate()
  find('#paperAutoEnabled').click()
  save.click()
  assert.deepEqual(requests[6].body,{op:'autoSettings',account:'free',revision:3,settings:{...paperPolicy,dailyLimitEnabled:true}})
  requests[6].reply({...simulated,auto:{...paperAuto,revision:4},message:'自动模拟设置已保存。已撤销 1 笔未结自动委托。'})
  await setImmediate()
  assert.match(notice.textContent,/已撤销 1 笔/)
  assert.ok(requests.every(r=>!r.body||r.body.op==='autoSettings'))
})

test('decision journal shows linked paper execution, follows updates in the report and switches accounts without a write',async t=>{
  const {find,requests,tick,jobs}=await paperApp(t,'',automated)
  const rows=find('#paperDecisions'),table=find('#paperTable')
  find('#paperTabs button:nth-child(2)').click()
  assert.match(table.textContent,/#9 · Codex.*10:00:00 到期/)
  find('#paperTabs button:nth-child(3)').click()
  assert.match(table.textContent,/#9 · Codex/)
  find('#paperTabs button:nth-child(5)').click()
  assert.ok(table.hidden&&!rows.hidden)
  assert.match(rows.textContent,/加仓.*委托 #9.*部分成交.*250 \/ 300.*10:00 到期/)
  assert.match(rows.textContent,/3%.*限价 10.00 元.*参考价 9.99 元.*跟踪 7 天.*决策依据.*交付验证.*失效条件.*交付量/)
  assert.match(rows.textContent,/观望.*缺少最新公告.*买入.*已拦截.*达到单股仓位上限/)
  find('#paperDecisions button').click()
  assert.equal(requests[2].path,'research?id=10')
  const sell={...paperChoice,account:'event',action:'sell',operation:'减仓',sizePct:50,status:'expired',
    reason:'风险 <img src=x>',invalidIf:'<script>',filled:0,orderId:11,note:'已到期'}
  requests[2].reply({...detail,decisions:[paperChoice,sell]})
  await setImmediate()
  const article=find('#researchArticle')
  assert.match(article.textContent,/Codex 自动模拟.*Codex 自由投资.*250 \/ 300.*减仓.*事件驱动.*已到期.*可卖量的 50%/)
  assert.match(article.textContent,/风险 <img src=x>/)
  assert.equal(article.querySelector('img,script'),null)
  assert.match(find('#researchBack').textContent,/返回 模拟投资/)
  tick(5000)
  assert.equal(requests[3].path,'research?id=10')
  const filled={...paperChoice,status:'filled',filled:300,note:'已全部成交',average:'9.9988',fillStamp:now}
  requests[3].reply({...detail,decisions:[filled,sell]})
  await setImmediate()
  assert.match(article.textContent,/已成交.*300 \/ 300/)
  assert.match(article.textContent,/成交均价 9\.9988 元.*最后成交 02-02 00:05:00.*限价 10\.00 元/)
  assert.equal(jobs.size,0)
  find('#researchBack').click()
  requests[4].reply({...automated,decisions:[filled]})
  await setImmediate()
  assert.match(rows.textContent,/已全部成交/)
  find('#paperAccounts button:nth-child(2)').click()
  assert.equal(requests[5].path,'paper?account=event')
  requests[5].reply({...automated,account:'event',decisions:[sell]})
  await setImmediate()
  assert.ok(!rows.hidden&&table.hidden)
  assert.match(rows.textContent,/减仓.*已到期/)
  assert.doesNotMatch(rows.textContent,/加仓/)
  assert.equal(rows.querySelector('img,script'),null)
  find('#paperAccounts button:nth-child(4)').click()
  requests[6].reply({...simulated,account:'trend'})
  await setImmediate()
  assert.equal(rows.children.length,0)
  assert.match(find('#paperEmpty').textContent,/暂无 Codex 模拟决策/)
  find('#paperTabs button:nth-child(3)').click()
  assert.match(table.textContent,/#9 · 手动/)
  find('#paperTabs button:nth-child(2)').click()
  assert.match(table.textContent,/#9 · 手动/)
  assert.ok(requests.every(r=>!r.body))
})

test('immediate research describes paper consequences without starting research or placing orders',async t=>{
  const {find,requests}=app(t)
  find('#researchToggle').click()
  requests[0].reply({paperActive:false})
  await setImmediate()
  const hint=find('#researchPaperHint')
  assert.match(find('#researchRun').getAttribute('aria-describedby'),/researchPaperHint/)
  assert.match(hint.textContent,/开启 Codex 自动模拟后.*立即研究和主动研究.*不额外调用模型.*不涉及真实资金/)
  find('#researchRefresh').click()
  requests[1].reply({paperActive:true})
  await setImmediate()
  assert.match(hint.textContent,/自动模拟已开启/)
  assert.ok(hint.classList.contains('warning'))
  assert.ok(requests.every(r=>!r.body&&r.path==='research'))
})

test('a lunch report waits for the afternoon quote and indicates when revalidation starts',async t=>{
  const {w,find,requests,tick}=app(t)
  const resumeAt=Date.UTC(2026,1,2,5)/1000
  const pending={...detail,paperPending:true,resumeAt,decisions:[]}
  w.portfolioResearch.open('',done.id)
  requests[0].reply({...pending,now:resumeAt-300})
  await setImmediate()
  const article=find('#researchArticle')
  assert.match(article.textContent,/待复市核验.*北京时间 13:00/)
  tick(5000)
  requests[1].reply({...pending,now:resumeAt})
  await setImmediate()
  assert.match(article.textContent,/复市核验中/)
  assert.doesNotMatch(article.textContent,/待复市核验/)
})

test('a completed report keeps polling only until the journal is ready and stays readable when the ledger is unavailable',async t=>{
  const {w,find,requests,tick,jobs}=app(t)
  w.portfolioResearch.open('',done.id)
  requests[0].reply({...detail,paperPending:true,decisions:[]})
  await setImmediate()
  const article=find('#researchArticle')
  assert.match(article.textContent,/正在核对模拟决策/)
  tick(5000)
  requests[1].reply({...detail,paperPending:false,decisions:[{...blocked,operation:'已拦截'}]})
  await setImmediate()
  assert.match(article.textContent,/已拦截.*拟买入净值的 10%.*达到单股仓位上限/)
  assert.doesNotMatch(article.textContent,/正在核对模拟决策/)
  assert.equal(jobs.size,0)
  find('#researchRefresh').click()
  requests[2].reply({...detail,paperError:'本机模拟记录暂不可用。'})
  await setImmediate()
  assert.match(find('#researchError').textContent,/模拟记录暂不可用/)
  assert.match(article.textContent,/测试摘要/)
  assert.ok(requests.every(r=>!r.body&&r.path==='research?id=10'))
})

const pendingMessage={id:11,jobId:10,reportAvailable:true,symbol:code,name:'模拟证券',stamp:now-60,expires:now+1800,
  reference:'9.99',quoteStamp:now-90,latest:'10.01',asOf:now-12,summary:'新订单已签订，两项策略在同一次研究中决定配置。',risks:'产线爬坡期间可能出现交付延迟。',
  status:'pending',note:'',active:true,choice:'',revision:0,remindAt:0,reminded:false,canSnooze:true,history:[],
  decisions:[{...paperChoice,expires:now+1800},{...paperChoice,account:'event',operation:'买入',orderId:10,limit:'10.01',
    expires:now+1800,qty:100,filled:100,status:'filled',sizePct:2,days:4,reason:'观察新订单首批回款。',invalidIf:'客户推迟验收。',note:'已全部成交'}]}
const sellMessage={...pendingMessage,id:13,jobId:61,symbol:'000001.XSHE',name:'示例科技',stamp:now-10,active:false,status:'info',canSnooze:false,
  decisions:[{...paperChoice,jobId:61,symbol:'000001.XSHE',account:'trend',action:'sell',operation:'减仓',sizePct:25,orderId:15}]}
const selectedMessage={...pendingMessage,id:9,symbol:'600002.XSHG',name:'示例材料',stamp:now-1250,status:'answered',choice:'no',
  revision:1,history:[{choice:'no',stamp:now-20,price:'10.00',asOf:now-30}],canSnooze:false}
const emptyInbox={now,pending:0,latestId:0,reminder:0,items:[],message:'',error:''}
const inbox={...emptyInbox,pending:1,latestId:11,items:[sellMessage,pendingMessage,selectedMessage]}

async function messageApp(t,fixture=inbox,bell=false){
  const a=app(t)
  const updates=[]
  a.w.portfolioMessageBadge={update:s=>updates.push(s.pending)}
  if(bell)a.w.portfolioResearch.openMessages()
  else {a.w.portfolioResearch.open();a.find('#researchMessagesTab').click()}
  const request=a.requests.at(-1)
  assert.equal(request.path,'messages')
  assert.equal(request.body,null)
  request.reply(fixture)
  await setImmediate()
  return {...a,updates}
}

test('an unread sell linked to a yes takes precedence and acknowledgement never sends a trading reply',async t=>{
  const exitAlert={unread:true,accounts:['trend'],sources:[{account:'trend',messageId:2,jobId:42}],readAt:0}
  const sale={...sellMessage,exitAlert}
  const current={...inbox,exitUnread:1,exitLatestId:sale.id,items:[sale,pendingMessage]}
  const {find,requests,w}=await messageApp(t,current,true)
  const article=find('#messageDetail')
  assert.equal(find('#messageFilter').value,'exit')
  assert.match(find('#messageList').textContent,/未读 · 卖出提醒/)
  assert.match(article.querySelector('.exitAlert').textContent,/趋势投资.*模拟减仓.*打算买入.*#42/)
  assert.equal(article.querySelectorAll('[data-choice]').length,0)
  const button=article.querySelector('[data-read-exit]')
  button.click()
  assert.equal(button.disabled,true)
  assert.deepEqual(requests[1].body,{op:'readExit',id:sale.id})
  requests[1].reply({...current,exitUnread:0,exitLatestId:0,message:'卖出提醒已读。',
    items:[{...sale,exitAlert:{...exitAlert,unread:false,readAt:now}},pendingMessage]})
  await setImmediate()
  assert.equal(find('#messageExitCount').hidden,true)
  assert.equal(article.querySelector('[data-read-exit]'),null)
  assert.match(article.querySelector('.exitAlert').textContent,/已读/)
  w.portfolioResearch.openMessages()
  requests[2].reply({...inbox,exitUnread:0})
  await setImmediate()
  assert.equal(find('#messageFilter').value,'pending')
  assert.equal(article.querySelector('h2').textContent,pendingMessage.name)
})

test('bell opens pending decisions directly, combines strategies and returns from a report to the same message',async t=>{
  const {find,w,requests,updates}=await messageApp(t,inbox,true)
  assert.equal(requests.length,1)
  assert.deepEqual(updates,[1])
  const list=find('#messageList'),panel=find('#messageDetail'),filter=find('#messageFilter')
  assert.ok(!find('#messageCenter').hidden)
  assert.equal(filter.value,'pending')
  assert.equal(list.children.length,1)
  assert.equal(panel.querySelectorAll('.paperDecision').length,2)
  assert.match(panel.textContent,/下单参考价9.99.*最新参考价10.01.*暂无可靠估计.*风险.*交付延迟/)
  assert.match(panel.textContent,/Codex 自由投资.*委托 #9.*事件驱动.*委托 #10/)
  assert.equal(panel.querySelectorAll('[data-choice]').length,3)
  assert.match(find('#messageCenter').textContent,/只记录意向.*不执行实盘交易/)
  panel.querySelector('.title button').click()
  assert.equal(requests[1].path,'research?id=10')
  requests[1].reply(detail)
  await setImmediate()
  assert.match(find('#researchBack').textContent,/返回 消息中心/)
  find('#researchBack').click()
  requests[2].reply({...inbox,pending:2,items:[{...pendingMessage,id:17,name:'新消息'},...inbox.items]})
  await setImmediate()
  assert.equal(list.lastChild.getAttribute('aria-pressed'),'true')
  assert.equal(panel.querySelector('h2').textContent,pendingMessage.name)
  w.portfolioResearch.openMessages()
  assert.equal(requests[3].path,'messages')
  requests[3].reply(inbox)
  await setImmediate()
  assert.equal(list.children.length,1)
  w.portfolioResearch.close()
  w.portfolioResearch.openMessages()
  requests[4].reply(inbox)
  await setImmediate()
  assert.equal(filter.value,'pending')
  assert.equal(panel.querySelector('h2').textContent,pendingMessage.name)
  assert.ok(requests.every(r=>!r.body))
})

test('one snooze refreshes into a reminder, then a revised intent shows history and stays selected on expiry',async t=>{
  const {find,requests,updates,tick}=await messageApp(t,inbox,true)
  const answer=choice=>find('#messageDetail [data-choice='+choice+']')
  answer('later').click()
  answer('yes').click()
  assert.equal(requests.length,2)
  assert.deepEqual(requests[1].body,{op:'reply',id:11,revision:0,choice:'later'})
  const h={choice:'later',stamp:now,price:'10.01',asOf:now-12}
  const snooze={...pendingMessage,status:'snoozed',choice:'later',revision:1,canSnooze:false,remindAt:now+300,history:[h]}
  requests[1].reply({...inbox,pending:0,items:[sellMessage,snooze]})
  await setImmediate()
  assert.deepEqual(updates,[1,0])
  assert.match(find('#messageDetail').textContent,/00:10:00 再次提醒/)
  assert.ok(answer('later').disabled&&!answer('yes').disabled)
  find('#messageDetail details').open=true
  tick(5000)
  const due={...snooze,status:'pending',reminded:true}
  requests[2].reply({...inbox,now:now+300,items:[sellMessage,due]})
  await setImmediate()
  assert.match(find('#messageCount').textContent,/待回复 1 条.*提醒已到/)
  assert.match(find('#messageDetail').textContent,/再次提醒.*有效至/)
  assert.ok(answer('later').disabled&&find('#messageDetail details').open)
  answer('yes').click()
  assert.deepEqual(requests[3].body,{op:'reply',id:11,revision:1,choice:'yes'})
  const yes={...pendingMessage,status:'answered',choice:'yes',revision:2,canSnooze:false,history:[h,{...h,stamp:now+301,choice:'yes'}]}
  requests[3].reply({...inbox,now:now+301,pending:0,items:[sellMessage,yes]})
  await setImmediate()
  assert.ok(answer('yes').disabled&&answer('later').disabled)
  assert.match(find('#messageDetail .reply').textContent,/已选择「打算买入」.*可改选/)
  answer('no').click()
  assert.deepEqual(requests[4].body,{op:'reply',id:11,revision:2,choice:'no'})
  const no={...yes,choice:'no',revision:3,history:[...yes.history,{choice:'no',stamp:now+320,price:null,asOf:0}]}
  requests[4].reply({...inbox,now:now+320,pending:0,items:[sellMessage,no]})
  await setImmediate()
  assert.match(find('#messageDetail details').textContent,/3 次.*稍后提醒.*打算买入.*不买.*暂无参考价/)
  tick(5000)
  requests[5].reply({...inbox,now:no.expires,pending:0,items:[sellMessage,{...no,active:false,note:'已超过原模拟委托的有效期。'}]})
  await setImmediate()
  assert.match(find('#messageDetail').textContent,/已选择「不买」.*已超过原模拟委托的有效期/)
  assert.equal(answer('yes'),null)
  assert.ok(requests.every(r=>r.path==='messages'&&(!r.body||r.body.op==='reply')))
})

test('status and symbol filters keep sell-only, expired and revoked intents read-only and render plain text',async t=>{
  const expired={...pendingMessage,id:22,name:'过期 <script>',status:'expired',active:false,reportAvailable:false,latest:null,
    asOf:0,note:'有效期已过',summary:'消息 <img>',risks:'风险 <a>'}
  const cancelled={...expired,id:23,name:'撤销',status:'cancelled',note:'模拟委托已撤销'}
  const {find,change,requests}=await messageApp(t,{...inbox,items:[...inbox.items,expired,cancelled]})
  assert.equal(find('#messageList').children.length,5)
  assert.match(find('#messageDetail').textContent,/卖出动态/)
  assert.equal(find('#messageDetail [data-choice]'),null)
  const filter=find('#messageFilter')
  for(const m of [expired,cancelled]){
    filter.value=m.status
    filter.onchange()
    assert.equal(find('#messageList').children.length,1)
    assert.ok(find('#messageDetail').textContent.includes(m.note))
    assert.match(find('#messageDetail').textContent,/原报告不可用.*最新参考价—.*消息 <img>.*风险 <a>/)
    assert.equal(find('#messageDetail button, #messageDetail img, #messageDetail a, #messageList script'),null)
  }
  change('#messageSearch','不存在')
  assert.equal(find('#messageNoMatch').hidden,false)
  find('#messageClear').click()
  change('#messageSearch','000001.xshe')
  assert.equal(find('#messageList').children.length,1)
  assert.match(find('#messageDetail').textContent,/示例科技/)
  assert.equal(requests.length,2)
})

test('a conflicting reply refreshes without another write, keeps the selected id and never exposes raw failures',async t=>{
  const {find,requests}=await messageApp(t,inbox,true)
  find('#messageDetail [data-choice=no]').click()
  requests[1].reject({status:409,message:'private error'})
  await setImmediate()
  assert.equal(requests[2].path,'messages')
  assert.equal(requests[2].body,null)
  assert.ok(find('#messageDetail [data-choice=yes]').disabled)
  requests[2].reply({...inbox,pending:0,items:[sellMessage,{...pendingMessage,status:'cancelled',active:false,note:'挂单已撤销'}]})
  await setImmediate()
  assert.match(find('#messageFeedback').textContent,/消息状态已变化/)
  assert.match(find('#messageDetail').textContent,/模拟证券.*挂单已撤销/)
  assert.doesNotMatch(find('#messageCenter').textContent,/private error/)
  assert.equal(find('#messageDetail [data-choice=yes]'),null)
  assert.equal(requests.length,3)
})

test('empty and sample inboxes keep polling, sample actions stay entirely local and live arrivals take precedence',async t=>{
  const {find,requests,tick,updates}=await messageApp(t,emptyInbox,true)
  const example=find('#messageTry'),banner=find('#messageDemo')
  assert.equal(find('#messageEmpty').hidden,false)
  tick(5000)
  requests[1].reply(emptyInbox)
  await setImmediate()
  example.click()
  assert.equal(banner.hidden,false)
  assert.match(banner.textContent,/示例.*虚构.*不会保存/)
  assert.equal(find('#messageDetail .title button'),null)
  assert.equal(find('#messageDetail').querySelectorAll('.paperDecision').length,2)
  for(const choice of ['later','yes','no'])find('#messageDetail [data-choice='+choice+']').click()
  assert.match(find('#messageDetail details').textContent,/3 次.*稍后提醒.*打算买入.*不买/)
  assert.equal(requests.length,2)
  find('#messageExitDemo').click()
  assert.ok(!find('#messageEmpty').hidden&&banner.hidden)
  example.click()
  assert.equal(find('#messageDetail details'),null)
  const oldButton=find('#messageDetail [data-choice=yes]')
  tick(5000)
  requests[2].reply(inbox)
  await setImmediate()
  oldButton.click()
  assert.ok(banner.hidden)
  assert.match(find('#messageFeedback').textContent,/已退出示例/)
  assert.doesNotMatch(find('#messageDetail').textContent,/DEMO/)
  assert.equal(find('#messageList').children.length,3)
  assert.equal(requests.length,3)
  assert.ok(requests.every(r=>r.path==='messages'&&!r.body))
  assert.deepEqual(updates,[0,0,1])
})

test('research stages filter the whole queue without posting or losing draft settings',async t=>{
  const {find,requests,change}=app(t)
  find('#researchToggle').click()
  const stages=['screening','queued','running']
  const tasks=stages.map((status,i)=>({...done,status,id:i+1,summary:'',conclusion:''}))
  const counts={...stats,running:2,runningUrgent:1,pauses:[{lane:'normal',reason:'<img> 普通调用失败。',resumeAt:now+300}]}
  requests[0].reply({stats:counts,items:tasks})
  await setImmediate()
  assert.match(find('#researchQueue').textContent,/研究中 2紧急 1/)
  assert.match(find('#researchPause').textContent,/普通研究暂停.*00:10:00/)
  assert.equal(find('#researchPause img'),null)
  assert.match(find('#researchBreakdown').textContent,/紧急等待 1.*紧急研究中 1.*普通等待 2.*普通研究中 1/)
  find('#researchSettingsLink').click()
  requests.at(-1).reply()
  await setImmediate()
  change('#researchLimit','35')
  find('#researchRecordsTab').click()
  requests.at(-1).reply({stats:counts,items:tasks})
  await setImmediate()
  for(const [i,s] of stages.entries()){
    const btn=find('[data-stage="'+s+'"]')
    btn.click()
    assert.equal(requests.at(-1).path,'research?status='+s)
    requests.at(-1).reply({items:[tasks[i]]})
    await setImmediate()
    assert.equal(btn.getAttribute('aria-pressed'),'true')
    assert.equal(find('#researchFilter').value,s)
    assert.equal(find('#researchTable tbody').rows.length,1)
    assert.equal(find('#researchLimit').value,'35')
  }
  find('[data-stage="running"]').click()
  assert.equal(requests.at(-1).path,'research')
  assert.ok(requests.every(r=>!r.body))
  assert.equal(find('#researchPause').hidden,true)
})

test('research overview, independent position history, calendar grouping and back navigation are read only',async t=>{
  const {find,requests,w,change}=app(t)
  const revision={version:6,stamp:now,job:10,nextAt:now+3600,source:'持仓复核',thesis:'测试 <img>',
    target:'兑现',profit:'检查回落',invalidIf:'延期',change:'保持',rules:['盘中 ≤ 9.5']}
  const position={symbol:code,name:'样例',quantity:100,price:9950,quoteAt:now,state:'监控中',origin:10,
    due:revision.nextAt,versions:[revision,{...revision,version:1}],account:'free',strategy:'自由投资'}
  const hub={time:now,positions:[position,{...position,account:'trend',strategy:'趋势投资'}],
    dayPnl:'-1.00',watch:true,watchCount:3,research:true,active:true,monitor:true,news:true,
    totals:[],alerts:[],fills:[],recent:[],checks:[],conditions:[{symbol:code,source:'趋势投资',rule:'盘中 ≤ 9.5',name:'样例'}],
    calendar:['趋势投资','自由投资'].map(source=>({symbol:code,source,at:revision.nextAt,name:'样例',why:'定时复核'}))}
  find('#researchToggle').click()
  requests.at(-1).reply({hub})
  await setImmediate()
  assert.equal(find('#researchHome').hidden,false)
  assert.match(find('#researchHome .metrics').textContent,/2 \/ 2/)
  find('#researchPaperGroup').click()
  find('#researchPositionsTab').click()
  assert.equal(requests.at(-1).path,'research?hub=1')
  requests.at(-1).reply(hub)
  await setImmediate()
  assert.equal(w.document.querySelectorAll('#hubPositions > details').length,2)
  change('#hubFind','趋势')
  assert.equal(w.document.querySelectorAll('#hubPositions > details').length,1)
  find('#hubPositions summary').click()
  assert.equal(find('#hubPositions img'),null)
  assert.match(find('#hubPositions details').textContent,/历史计划/)
  find('#hubPositions button.hubLink').click()
  assert.equal(requests.at(-1).path,'research?id=10')
  requests.at(-1).reply(detail)
  await setImmediate()
  find('#researchBack').click()
  requests.at(-1).reply(hub)
  await setImmediate()
  assert.ok(find('#hubPositions details[open]'))
  find('#researchTasksGroup').click()
  find('#researchAgendaTab').click()
  requests.at(-1).reply(hub)
  await setImmediate()
  assert.equal(w.document.querySelectorAll('#agendaBody .appointment:not(.head)').length,1)
  assert.match(find('#agendaBody').textContent,/趋势投资、自由投资/)
  find('#agendaRules').click()
  assert.match(find('#agendaBody').textContent,/9\.5/)
  assert.ok(requests.every(r=>!r.body))
})

test('strategy comparison rebases on the prior close, keeps gaps and never counts open positions as wins',async t=>{
  const {w,find,requests}=app(t)
  find('#researchToggle').click()
  find('#researchPaperGroup').click()
  find('#researchCompareTab').click()
  assert.equal(requests.at(-1).path,'research?compare=1')
  const days=Array.from({length:7},(_,n)=>'2026-02-0'+(n+1))
  const s={id:'free',name:'自由投资',values:[100,100,105,95,105,104,110],fees:[0,0,0,0,1000,5000],closed:[],used:12}
  const comparison={days,strategies:[s,{...s,id:'event',name:'事件驱动',values:[100,101,null,102,99,101,102],
    closed:[{day:days[1],pnl:1000,days:1},{day:days[4],pnl:-500,days:3}]}],
    indices:[{id:'sh000300',name:'沪深300',values:[100,100,100,100,100,100,107]},
      {id:'sh000905',name:'中证500',values:[100,100,100,100,100,100,106]}]}
  requests.at(-1).reply({comparison})
  await setImmediate()
  assert.equal(find('#researchPaperNav').hidden,false)
  assert.equal(find('#compareGraph').querySelectorAll('path').length,3)
  assert.match(find('#compareNote').textContent,/留空/)
  assert.equal(find('#paperCompare thead tr').children.length,7)
  find('#compareMode button[data-view="all"]').click()
  assert.match(find('#paperCompare tbody tr').textContent,/自由投资.*\+10.00%.*\+3.00.*-9.52%0——/)
  assert.match(find('#paperCompare tbody tr:last-child').textContent,/50.00%2.00/)
  find('#compareRange button').click()
  assert.match(find('#paperCompare tbody tr:last-child').textContent,/0.00%—3.00/)
  const base=find('#compareBase')
  base.value='sh000905'
  base.dispatchEvent(new w.Event('change'))
  assert.equal(find('#compareGraph').querySelectorAll('path').length,4)
  assert.match(find('#paperCompare tbody tr').textContent,/\+4.00/)
  find('#compareIndices button').click()
  assert.equal(find('#compareGraph').querySelectorAll('path').length,3)
  find('#compareGraph').dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowLeft'}))
  assert.match(find('#compareDate').textContent,/02-06/)
  assert.ok(requests.every(r=>!r.body))
})

test('a manual daily review keeps drafts, pending guard, escaped trade rationale and history',async t=>{
  const {find,requests,w,change}=await scheduleApp(t)
  assert.equal(find('#recapRun').disabled,true)
  find('#researchRefresh').click()
  requests.at(-1).reply({...scheduled,now:now+63000})
  await setImmediate()
  change('#scheduleMarkets input[type=time]','08:46')
  const day='2026-02-02',job={id:63,day,status:'running',finished:scheduled.now}
  find('#recapRun').click()
  assert.deepEqual(requests.at(-1).body,{op:'recap',day})
  requests.at(-1).reply({...scheduled,recaps:[job]})
  await setImmediate()
  assert.equal(find('#recapRun').disabled,true)
  assert.equal(find('#scheduleMarkets input[type=time]').value,'08:46')
  find('#researchRefresh').click()
  requests.at(-1).reply({...scheduled,recaps:[{...job,status:'done',available:true}]})
  await setImmediate()
  find('#recapVersions button').click()
  assert.equal(requests.at(-1).path,'research?id=63')
  requests.at(-1).reply({...marketDetail,item:{...marketJob,id:63,kind:'recap'},recap:{day,job:63,stamp:scheduled.now,
    facts:{indices:{'沪深300':1},strategies:[{id:'free',name:'自由投资',daily:-1,total:-1,excess:-2}],
      fills:[{id:5,account:'free',symbol:code,side:'buy',price:10,close:9,reason:'情况 <img>',invalidIf:'延期'}],examples:[],skippedCount:0},
    body:{market:'盘面',skipped:'待观察',lesson:'复核',next:'成交量',strategies:[{id:'free',text:'观察波动'}],trades:[{id:5,text:'假设待核实'}]}}})
  await setImmediate()
  assert.match(find('#researchArticle').textContent,/假设待核实.*情况 <img>.*延期.*下一交易日核对.*成交量/)
  assert.equal(w.document.querySelectorAll('#researchArticle img').length,0)
  assert.equal(requests.filter(r=>r.body).length,1)
})

test('strategy memory keeps feedback private, opt out and draft state across refresh',async t=>{
  const a=app(t),{find,requests,change,w}=a
  const entry={id:3,account:'free',state:'candidate',origin:'历史复盘',job:10,day:'2026-02-02',
    uses:0,events:[],idea:'核对量能 <img>',test:'何时失效',hasJob:true}
  const memory={revision:8,accounts:{free:'自由投资',probe:'进攻试仓'},items:[entry],enabled:true,version:2}
  find('#researchToggle').click()
  find('#researchPaperGroup').click()
  find('#researchMemoryTab').click()
  assert.equal(requests.at(-1).path,'research?memory=1')
  requests.at(-1).reply(memory)
  await setImmediate()
  assert.equal(find('#researchPaperNav').hidden,false)
  assert.match(find('#memoryList').textContent,/核对量能 <img>/)
  assert.equal(w.document.querySelectorAll('#memoryList img').length,0)
  assert.equal(requests.filter(r=>r.body).length,0)
  find('#memoryNew').click()
  change('#memoryText','等待确认')
  find('#researchRefresh').click()
  requests.at(-1).reply(memory)
  await setImmediate()
  assert.equal(find('#memoryText').value,'等待确认')
  find('#memorySubmit').click()
  assert.deepEqual(requests.at(-1).body,{op:'memory',action:'add',revision:8,id:0,account:'free',text:'等待确认'})
  requests.at(-1).reply({...memory,revision:9,items:[{...entry,id:4,state:'pinned',idea:'等待确认',uses:2,
    outcomes:{filled:1,pending:1,done:0,avg:null}},entry]})
  await setImmediate()
  assert.match(find('#memoryList').textContent,/关联买入成交 1 笔/)
  find('#memoryEnabled').click()
  assert.equal(requests.at(-1).body.action,'disable')
  requests.at(-1).reply({...memory,revision:10,enabled:false})
  await setImmediate()
  assert.match(find('#memoryHint').textContent,/已暂停/)
})

test('validation tabs use filtered read-only snapshots and never turn pending outcomes into wins',async t=>{
  const {find,w,requests}=app(t)
  const totals={orders:1,filled:1,pending:1,done:0,missing:0,manual:0,unfilled:0,win:null,wins:0,avg:null}
  const check={n:0,days:0,check:{n:0,days:0},recent:{},reason:'历史样本不足'}
  const validation={...initial,accounts:{free:'自由投资'},account:'',benchmark:'sh000300',indices:{sh000300:'沪深300'},
    versions:[2,1],version:2,horizon:5,totals,strategies:[{name:'自由投资',...totals,check}],
    details:[{symbol:code,job:10,stamp:now,account:'free',kind:'buy',status:'pending',start:'2026-02-02',end:'2026-02-09'}],
    n:1,opportunities:1,alternatives:[{kind:'buy',n:1,mature:0}],delays:[{delay:0,n:1,counts:{missing:1},pairs:0,matched:0}],
    intentions:{n:1,rows:[{choice:'expired',n:1,changed:0,mature:0}],items:[]},thresholds:{train:30,test:30,days:10,gap:10}}
  find('#researchToggle').click()
  find('#researchPaperGroup').click()
  find('#researchValidationTab').click()
  assert.match(requests.at(-1).path,/validate=1.*horizon=5/)
  requests.at(-1).reply(validation)
  await setImmediate()
  assert.match(find('#sampleResult').textContent,/暂无到期样本.*2026-02-09/)
  assert.match(find('#sampleItems').textContent,/待到期/)
  const n=requests.length
  for(const [tab,expected] of [['actions','观望'],['delay','缺快照'],['reply','已过期'],['check','历史样本不足']]){
    find('#sampleNav button[data-tab="'+tab+'"]').click()
    assert.ok(find('#sampleResult').textContent.includes(expected))
  }
  assert.equal(requests.length,n)
  const horizon=find('#sampleHorizon')
  horizon.value='20'
  horizon.dispatchEvent(new w.Event('change'))
  assert.match(requests.at(-1).path,/version=2.*horizon=20/)
  requests.at(-1).reply({...validation,horizon:20})
  await setImmediate()
  find('#sampleNav button[data-tab="buys"]').click()
  find('#sampleItems button').click()
  assert.equal(requests.at(-1).path,'research?id=10')
  assert.ok(requests.every(r=>!r.body))
})
