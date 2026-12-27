import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'

const scripts=['news_time','news_returns','news_event_returns'].map(file=>
  readFileSync(new URL('../portfolio/'+file+'.html',import.meta.url),'utf8')
    .split('<script>')[1].split('</script>')[0]).join('\n')
const cn='600000.XSHG',hk='00001.HK',us='TEST.US'
const fri='2026-03-06',mon='2026-03-09',tue='2026-03-10'
const time=(day,clock,zone='+08:00')=>Date.parse(day+'T'+clock+zone)/1000
const bars=(closes,clock='15:00')=>closes.map((close,i)=>({time:time([fri,mon,tue][i],clock),close}))
const article=(id,day=mon,clock='10:00',zone)=>({id,time:time(day,clock,zone)})
const approx=(a,b)=>assert.ok(Number.isFinite(a) && Math.abs(a-b)<1e-8, a+' vs '+b)

function fixture() {
  const requests=[]
  const c={
    now:time(tue,'20:00','-05:00'),
    stock:{ok:true,interval:'day',interval_value:1,adjust:'none',rows:bars([100,110,99])},
    market:{ok:true,step:0,market:'CN',rows:bars([100,102,105])},
    callMarketTool:async(name,args,attempts,options)=>{
      requests.push(structuredClone([name,args,attempts,options]))
      return {structuredContent:{symbol:args.symbol,...c.stock}}
    },
    __FT_KLINE_APP__:{action:async(...args)=>{
      requests.push(structuredClone(args))
      return c.market
    }}
  }
  c.window=c
  runInNewContext('Date.now=()=>now*1000;\n'+scripts,c)
  const load=async (symbol,articles)=>structuredClone(await c.portfolioEventReturns.load(symbol,articles))
  return {c,requests,load}
}

test('event performance uses the earliest mapped session’s prior close and the latest completed close', async()=>{
  const {requests,load}=fixture()
  const items=[article('latest',tue),article('weekend','2026-03-07'),article('first',fri,'15:00')]
  const result=await load(cn,items)
  assert.equal(result.benchmark,'沪深300')
  assert.equal(result.start,fri)
  assert.equal(result.end,tue)
  assert.equal(result.points.first.phase,'after')
  assert.equal(result.points.weekend.phase,'closed')
  assert.equal(result.points.weekend.date,mon)
  approx(result.points.first.change,10)
  approx(result.points.latest.change,-10)
  approx(result.change,-1)
  approx(result.index,5)
  approx(result.spread,-6)
  assert.equal(items[0].id,'latest')
  assert.deepEqual(requests,[
    ['fetch_candles',{symbol:cn,interval:'day',interval_value:1,limit:300,adjust:'none'},1,{timeoutMs:20000}],
    ['news_benchmark',{symbol:cn,step:0},18000]
  ])
})

test('HK bars anchored at midnight cannot turn a mid-session update into a completed close',async()=>{
  const {c,load}=fixture()
  c.stock.rows=bars([100,120,160],'00:00')
  c.stock.updated_at=time(tue,'15:59')*1000
  Object.assign(c.market,{market:'HK',rows:bars([100,104,105],'16:00')})
  const result=await load(hk,[article('news',mon,'12:35'),article('latest',tue,'10:00')])
  assert.equal(result.benchmark,'恒生指数')
  assert.equal(result.end,mon)
  assert.equal(result.points.news.phase,'break')
  assert.deepEqual(result.points.latest,{phase:'pending',date:null,change:null})
  approx(result.change,20)
  approx(result.spread,16)
  const pending=await load(hk,[article('later',mon,'16:00')])
  assert.equal(pending.change,null)
  assert.equal(pending.start,null)
  assert.equal(pending.points.later.phase,'pending')
})

test('US session boundaries use exchange time across daylight saving changes',async()=>{
  const {c,load}=fixture()
  const row=(day,close)=>({time:time(day,'16:00',day===fri?'-05:00':'-04:00'),close})
  c.stock.rows=[row(fri,200),row(mon,220)]
  Object.assign(c.market,{market:'US',rows:[row(fri,500),row(mon,490)]})
  const result=await load(us,[article('late',fri,'16:05','-05:00')])
  assert.equal(result.benchmark,'标普500')
  assert.equal(result.points.late.date,mon)
  assert.equal(result.start,fri)
  approx(result.change,10)
  approx(result.spread,12)
})

test('missing first date or previous close cannot be replaced with a later available event',async()=>{
  const {load}=fixture()
  for (const early of [article('before','2025-01-02'),article('initial',fri),{id:'bad-time'}]) {
    const result=await load(cn,[article('later'),early])
    assert.equal(result.change,null)
    assert.equal(result.index,null)
    assert.equal(result.start,null)
    assert.equal(result.points[early.id].change,null)
    approx(result.points.later.change,10)
  }
})

test('missing, misaligned, or failed benchmark leaves only the stock return',async()=>{
  for (const patch of [{market:'HK'},{step:5},{rows:bars([100,101])},null]){
    const {c,load}=fixture()
    if (patch) Object.assign(c.market,patch)
    else c.__FT_KLINE_APP__.action=async()=>{throw Error('unavailable')}
    const result=await load(cn,[article('one')])
    assert.equal(result.index,null)
    assert.equal(result.spread,null)
    approx(result.change,-1)
  }
})

test('malformed or unavailable prices leave the timeline usable without guessing returns',async()=>{
  for (const patch of [{symbol:us},{adjust:'forward'},{interval:'week'},{rows:bars([100,0,105])},
      {rows:bars([100,101]).reverse()},{updated_at:-1},null]){
    const {c,load}=fixture()
    if (patch) Object.assign(c.stock,patch)
    else c.callMarketTool=async()=>{throw Error('unavailable')}
    const result=await load(cn,[article('one')])
    assert.deepEqual(result.points.one,{phase:'outside',date:null,change:null})
    assert.equal(result.change,null)
  }
})

test('loading is on demand and coalesced per symbol, never per set of saved stories',async()=>{
  const {c,load,requests}=fixture()
  await load(cn,[])
  await load(cn,[null])
  await load('TEST.OTHER',[article('ignored')])
  assert.equal(requests.length,0)
  const [a,b]=await Promise.all([load(cn,[article('one')]),load(cn,[article('two',tue)])])
  assert.equal(requests.length,2)
  assert.equal(a.start,fri)
  assert.equal(b.start,mon)
  assert.equal(b.points.one,undefined)
  await load(cn,[article('again')])
  assert.equal(requests.length,2)
  await load('000001.XSHE',[article('other')])
  assert.equal(requests.length,4)
  c.now+=121
  await load(cn,[article('again')])
  assert.equal(requests.length,6)
})
