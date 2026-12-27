import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'

const scripts = ['news_time','news_review_days'].map(name =>
  readFileSync(new URL('../portfolio/'+name+'.html',import.meta.url),'utf8')
    .split('<script>')[1].split('</script>')[0]).join('\n')
const cn='600000.XSHG', hk='00001.HK', us='TEST.US'
const stamp=(date,clock='15:00',zone='+08:00')=>Date.parse(date+'T'+clock+zone)/1000
const bar=(...args)=>({time:stamp(...args),open:8,high:10,low:7,close:9,volume:1000})
const days=['2026-05-08','2026-05-11','2026-05-12','2026-05-13']
const pick=(time,symbol=cn,interval='day')=>({symbol,interval,kind:'candle',candle:{time}})
const range=(start_time,end_time,symbol=cn,interval='day')=>
  ({symbol,interval,kind:'range',range:{start_time,end_time}})

function context(overrides={}) {
  const daily=days.map(date=>bar(date))
  const ctx={currentSymbol:cn,currentRangeKey:'30d',currentInterval:'day',currentAdjust:'none',
    currentCandles:daily.slice(-2),sourceCandles:daily,sourceCandleInterval:'day',
    sourceCandleIntervalValue:1,now:stamp('2026-06-01'),callMarketTool:()=>assert.fail('unexpected request'),
    ...overrides}
  ctx.window=ctx
  runInNewContext('Date.now=()=>now*1000;\n'+scripts,ctx)
  ctx.load=async()=>structuredClone(await ctx.portfolioReviewDays.load(ctx.currentSymbol))
  return ctx
}

test('warm-up bars provide previous closes, with a public-only snapshot and no chart changes',async()=>{
  const ctx=context({currentSelection:pick(stamp(days[2])),currentAdjust:'forward'})
  Object.assign(ctx.sourceCandles[1],{account:'private',cost:11,marks:['marker'],note:'custom text'})
  const result=await ctx.load()
  assert.deepEqual(result.selection,{start:days[2],end:days[2]})
  assert.equal(result.adjust,'forward')
  assert.deepEqual(result.rows,days.map(date=>({...bar(date),date})))
  assert.equal(ctx.currentCandles.length,2)
  ctx.sourceCandles[1].close=8
  assert.equal(result.rows[1].close,9)
})

test('unclosed sessions are excluded even with midnight anchors, retaining the selected date',async()=>{
  const ctx=context({now:stamp(days[3],'14:59'),currentSelection:pick(stamp(days[3],'00:00')),
    sourceCandles:days.map(d=>bar(d,'00:00'))})
  const snapshot=await ctx.load()
  assert.deepEqual(snapshot.selection,{start:days[3],end:days[3]})
  assert.deepEqual(snapshot.rows.map(r=>r.time),days.slice(0,3).map(d=>stamp(d)))
  ctx.now=stamp(days[3])
  ctx.localChartDataMeta={updated_at:stamp(days[3])-1}
  assert.equal((await ctx.load()).rows.length,3)
  ctx.localChartDataMeta.updated_at=ctx.now
  assert.equal((await ctx.load()).rows.length,4)
})

test('a historical range never leaks later candles, including when the chart retains its entire data basis',async()=>{
  const ctx=context({currentRangeKey:'custom',customRangeStart:days[1],customRangeEnd:days[2],
    currentSelection:range(stamp(days[0]),stamp(days[3]))})
  const result=await ctx.load()
  assert.deepEqual(result.rows.map(r=>r.date),days.slice(0,3))
  assert.deepEqual(result.selection,{start:days[0],end:days[3]})
  ctx.customRangeEnd=days[3]
  ctx.currentCandles=[bar(days[1]),bar(days[2])]
  assert.equal((await ctx.load()).rows.at(-1).date,days[2])
})

test('aggregate selections expand to the underlying trading sessions, not calendar starts',async()=>{
  for (const interval of ['week','month','quarter','year']) {
    const dates=['2025-12-24','2025-12-26','2026-01-02','2026-01-05','2026-01-06']
    const sourceCandles=dates.map(d=>bar(d))
    const ctx=context({currentInterval:interval,sourceCandles,currentCandles:[sourceCandles[1],sourceCandles.at(-1)],
      currentSelection:pick(sourceCandles.at(-1).time,cn,interval)})
    assert.deepEqual((await ctx.load()).selection,{start:dates[interval==='week'?3:2],end:dates[4]})
    ctx.currentSelection=range(sourceCandles[1].time,sourceCandles.at(-1).time,cn,interval)
    assert.deepEqual((await ctx.load()).selection,{start:dates[0],end:dates[4]})
  }
})

test('US 5D loads daily data once without changing charts and respects both DST offsets',async()=>{
  const min=[bar('2026-03-06','15:30','-05:00'),bar('2026-03-09','14:15','-04:00')]
  const daily=[bar('2026-03-06','16:00','-05:00'),bar('2026-03-09','16:00','-04:00')]
  const requests=[]
  const ctx=context({currentSymbol:us,currentRangeKey:'5d',sourceCandleInterval:'minute',
    sourceCandleIntervalValue:5,sourceCandles:min,currentCandles:min,currentAdjust:'backward',
    currentSelection:range(min[0].time,min[1].time,us),callMarketTool:async(name,args)=>{
      requests.push([name,structuredClone(args)])
      return {structuredContent:{ok:true,...args,rows:daily,updated_at:daily[1].time}}
    }})
  const result=await ctx.load()
  assert.deepEqual(requests,[['fetch_candles',{symbol:us,interval:'day',interval_value:1,limit:120,adjust:'backward'}]])
  assert.deepEqual(result.selection,{start:'2026-03-06',end:'2026-03-09'})
  assert.deepEqual(result.rows.map(r=>r.time),daily.map(r=>r.time))
  assert.equal(ctx.currentCandles,min)
  assert.equal(ctx.sourceCandleInterval,'minute')
})

test('HK 1D uses the earlier data cutoff and retains an outstanding selection',async()=>{
  const min=[bar(days[2],'14:00')]
  const ctx=context({currentSymbol:hk,currentRangeKey:'1d',currentCandles:min,sourceCandles:min,
    sourceCandleInterval:'minute',currentSelection:pick(min[0].time,hk),callMarketTool:async(name,args)=>({
      ...args,ok:true,rows:days.map(d=>bar(d,'16:00')),updated_at:stamp(days[2],'15:59')})})
  const result=await ctx.load()
  assert.deepEqual(result.selection,{start:days[2],end:days[2]})
  assert.deepEqual(result.rows.map(r=>r.time),days.slice(0,2).map(d=>stamp(d,'16:00')))
})

test('identity does not change on a quote refresh but invalidates late and mismatched responses',async()=>{
  const ctx=context({currentRangeKey:'custom',customRangeStart:days[1],customRangeEnd:days[2],sourceCandles:[]})
  const {key}=ctx.portfolioReviewDays
  const scope=key()
  ctx.currentCandles[1].close=9.75
  ctx.localChartDataMeta={updated_at:ctx.now}
  assert.equal(key(),scope)
  for (const [field,value] of Object.entries({currentSymbol:us,currentRangeKey:'5d',currentInterval:'month',
      sourceCandleInterval:'minute',sourceCandleIntervalValue:5,currentAdjust:'forward',
      customRangeStart:days[0],customRangeEnd:days[3]})) {
    const original=ctx[field]
    ctx[field]=value
    assert.notEqual(key(),scope)
    ctx[field]=original
  }
  for (const bad of [{symbol:us},{adjust:'forward'},{interval:'minute'},{interval_value:5},{ok:false},{rows:[]}]) {
    ctx.callMarketTool=async(name,args)=>({...args,ok:true,rows:ctx.currentCandles,...bad})
    await assert.rejects(ctx.load())
  }
  ctx.callMarketTool=async(name,args)=>({...args,ok:true,rows:ctx.currentCandles})
  const pending=ctx.load()
  ctx.currentSymbol=us
  await assert.rejects(pending)
})

test('foreign or unrelated selections and malformed bars never get relabelled as an active selection',async()=>{
  const ctx=context({currentSelection:pick(stamp(days[2]),hk)})
  assert.equal((await ctx.load()).selection,null)
  ctx.currentSelection={kind:'marker',symbol:cn,interval:'day'}
  assert.equal((await ctx.load()).selection,null)
  for (const bad of [{time:stamp(days[0])},{time:NaN},{high:7},{low:-1},{volume:Infinity},{close:'9'}]) {
    ctx.sourceCandles=[bar(days[0]),{...bar(days[1]),...bad}]
    await assert.rejects(ctx.load())
  }
})
