import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const sources = ['news_time','news_returns'].map(file =>
  readFileSync(new URL('../portfolio/'+file+'.html',import.meta.url),'utf8').split('<script>')[1].split('</script>')[0])
const w = {}
for (const js of sources) new Function('window',js)(w)
const {calculate,reference}=w.portfolioNewsReturns
const cn='600000.XSHG'
const stamp=(day,hhmm='15:00',zone='+08:00')=>Date.parse(day+'T'+hhmm+zone)/1000
const days=['2026-04-30','2026-05-06','2026-05-07','2026-05-08','2026-05-11','2026-05-12','2026-05-13',
  '2026-05-14','2026-05-15','2026-05-18','2026-05-19','2026-05-20']
const rows=[80,85,92,91,90,100,110,121,130,99,100,132].map((close,i)=>({close,time:stamp(days[i])}))
const priceMap=(prices,step=0,symbol=cn)=>reference(symbol,step,{ok:true,step,market:w.portfolioNewsTime.exchange(symbol),rows:prices})
const when=(time,opts={})=>w.portfolioNewsTime.map({symbol:cn,rows,articles:[{time}],...opts})[0]
const windows=(item,prices,opts={})=>Object.fromEntries(calculate({symbol:cn,step:0,item,rows,asOf:Infinity,...opts},prices).map(r=>[r.id,r]))
const approx=(value,target)=>assert.ok(Math.abs(value-target)<1e-7,[value,target].join(' vs '))

test('stock, exact-date benchmark and percentage-point spread use different before and after bases',()=>{
  const prices=priceMap(rows.map((r,i)=>({...r,close:[90,98,99,100,100,100,105,110,102,105,120,130][i]})))
  const item=when(stamp(days[6],'10:08'))
  const r=windows(item,prices)
  approx(r.pre5.stock,25)
  approx(r.pre1.stock,100/9)
  approx(r.event.stock,10)
  approx(r.event.index,5)
  approx(r.event.spread,5)
  approx(r.next.stock,10)
  approx(r.post3.stock,-10)
  approx(r.post3.spread,-10)
  approx(r.post5.stock,20)
  assert.equal(r.post3.end.date,'2026-05-18')
  assert.equal(r.pre5.start.date,'2026-04-30')
})

test('overnight news maps to the next session and pending news has no future returns',()=>{
  for (const time of [stamp(days[5],'15:00'),stamp(days[5],'23:00'),stamp(days[6],'08:45')]) {
    const r=windows(when(time))
    assert.equal(r.event.start.date,days[5])
    assert.equal(r.event.end.date,days[6])
    assert.equal(r.event.index,null)
    assert.equal(r.event.spread,null)
  }
  const pending=windows(when(stamp(days.at(-1),'18:00')))
  approx(pending.pre1.stock,32)
  for (const id of ['event','next','post3','post5']) assert.equal(pending[id].stock,null)
  const early=windows(when(stamp(days[6],'10:18')),null,{asOf:stamp(days[6],'10:20')})
  assert.equal(early.event.stock,null)
  assert.equal(early.next.stock,null)
  assert.ok(early.pre1.stock>0)
  const missing=windows(when(stamp(days[6],'10:08')),priceMap(rows.filter((_,i)=>i!==6)))
  assert.equal(missing.event.index,null)
  assert.equal(missing.post5.index,null)
  assert.equal(missing.pre1.spread,0)
})

test('weekly and monthly views still measure changes between the actual daily closes',()=>{
  for (const interval of ['week','month','quarter','year']) {
    const shown=interval==='week'?[rows[0],rows[3],rows[8],rows.at(-1)]:[rows[0],rows.at(-1)]
    const item=when(stamp('2026-05-12','19:00'),{rows:shown,interval,dailyRows:rows})
    assert.equal(item.target,'2026-05-13')
    approx(windows(item).event.stock,10)
  }
})

test('US equity and index bars with differing timestamps still use the correct exchange date across DST',()=>{
  const symbol='TEST.US'
  const sessions=[stamp('2026-03-06','16:00','-05:00'),stamp('2026-03-09','16:00','-04:00')]
  const series=sessions.map((time,i)=>({time,close:i?95:100}))
  const prices=priceMap(series.map((r,i)=>({time:r.time-60,close:i?198:200})),0,symbol)
  const item=when(stamp('2026-03-07','03:50'),{symbol,rows:series})
  const post=windows(item,prices,{symbol,rows:series}).next
  approx(post.stock,-5)
  approx(post.index,-1)
  approx(post.spread,-4)
})

test('the minute containing a publication is excluded and exact boundaries are shared',()=>{
  for (const step of [1,5]) {
    const first=stamp(days[6],'09:30')
    const series=Array.from({length:90/step},(_,i)=>({time:first+(i+1)*step*60,close:100+i}))
    const opts={rows:series,step,interval:'minute',minutes:step}
    const prices=priceMap(series,step)
    const partial=windows(when(first+30*60+1,opts),prices,opts)
    assert.equal(partial.before15.end.clock,'10:00')
    assert.equal(partial.after15.start.clock,step===1?'10:01':'10:05')
    assert.equal(partial.after30.spread,0)
    const exact=windows(when(first+30*60,opts),prices,opts)
    assert.equal(exact.before5.end.clock,exact.after5.start.clock)
    const gap=windows(when(first+30*60,opts),prices,{...opts,rows:series.filter(r=>r.time!==first+40*60)})
    assert.equal(gap.after15.stock,null)
    assert.equal(gap.after5.spread,0)
    const shifted=windows(when(first+30*60,opts),priceMap(series.map(r=>({...r,time:r.time+1})),step),opts)
    assert.equal(shifted.before5.index,null)
  }
})

test('lunch and overnight intervals use separate sessions, with no fabricated returns across a break',()=>{
  const series=['11:20','11:25','11:30','13:05','13:10','13:15'].map((clock,i)=>({time:stamp(days[6],clock),close:10+i}))
  const opts={rows:series,step:5,interval:'minute',minutes:5}
  for (const clock of ['11:30','12:45']) {
    const r=windows(when(stamp(days[6],clock),opts),null,opts)
    assert.equal(r.before5.end.clock,'11:30')
    assert.equal(r.after5.start.clock,'13:05')
    assert.equal(r.after15.stock,null)
  }
  const restart=windows(when(stamp(days[6],'13:02'),opts),null,opts)
  assert.equal(restart.before5.stock,null)
  assert.equal(restart.after5.start.clock,'13:05')
  const overnight=[...series.slice(0,3), ...series.slice(3).map(r=>({...r,time:r.time+86400}))]
  const r=windows(when(stamp(days[6],'11:20'),{...opts,rows:overnight}),null,{...opts,rows:overnight})
  assert.equal(r.after15.stock,null)
})

test('data validation rejects market, frequency, duplicate or invalid prices without filling them in',()=>{
  const data={ok:true,rows,step:0,market:'CN'}
  for (const bad of [{ok:false},{step:1},{market:'US'},{rows:[]},{rows:[rows[0],rows[0]]},
      {rows:[{...rows[0],close:0}]},{rows:[{...rows[0],time:NaN}]}])
    assert.equal(reference(cn,0,{...data,...bad}),null)
  const badRows=rows.map((r,i)=>i===6?{...r,close:0}:r)
  assert.equal(windows(when(stamp(days[6],'12:00')),priceMap(rows),{rows:badRows}).event.stock,null)
  assert.deepEqual(windows(when(stamp('2025-01-03'))),{})
})
