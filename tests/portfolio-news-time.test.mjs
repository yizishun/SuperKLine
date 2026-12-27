import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const html = readFileSync(new URL('../portfolio/news_time.html', import.meta.url), 'utf8')
const { map } = new Function('window', html.split('<script>')[1].split('</script>')[0] +
  '\nreturn window.portfolioNewsTime')({})
const cn = '600000.XSHG', hk = '00001.HK', us = 'TEST.US'
const stamp = (time, offset = '+08:00') => Date.parse(time.replace(' ', 'T') + offset) / 1000
const row = (time, offset) => ({ time: stamp(time, offset) })
const check = (options, cases) => {
  const articles = cases.map(([time]) => ({ time, title: 'Example' }))
  const results = map({ ...options, articles })
  assert.equal(results.length, articles.length)
  results.forEach(({ article, index, phase, target }, i) => {
    assert.equal(article, articles[i])
    assert.deepEqual([index, phase, target], cases[i].slice(1), 'article #' + i)
  })
}

test('daily maps post-close, weekends and holidays to the next trading date only within available history', () => {
  const rows = ['2026-09-30', '2026-10-09', '2026-10-12'].map(date => row(date + ' 15:00'))
  check({symbol:cn, rows}, [
    [stamp('2026-10-12 15:01'), -1, 'pending', ''],
    [stamp('2026-09-30 14:59:59'), 0, 'open', '2026-09-30'],
    [stamp('2026-09-30 15:00'), 1, 'after', '2026-10-09'],
    [stamp('2026-10-02 10:05'), 1, 'closed', '2026-10-09'],
    [stamp('2026-10-11 16:00'), 2, 'closed', '2026-10-12'],
    [stamp('2026-10-12 08:00'), 2, 'pre', '2026-10-12'],
    [stamp('2026-10-12 11:32'), 2, 'break', '2026-10-12'],
    [stamp('2026-09-29 18:00'), -1, 'outside', ''],
  ])
  check({symbol:cn, rows, historical:true}, [[stamp('2026-11-01 12:00'), -1, 'outside', '']])
})

test('1D uses bar-close stamps and never pins a missing minute to an unrelated bar', () => {
  const time = clock => stamp('2026-05-11 ' + clock)
  const rows = ['09:31','09:32','09:35','11:30','13:01','13:02'].map(clock =>
    ({time:time(clock),open_time:time(clock)-60}))
  const date = '2026-05-11'
  check({symbol:cn, interval:'minute', minutes:1, rows}, [
    [time('08:58'), 0, 'pre', date],
    [time('09:30'), 0, 'open', date],
    [time('09:30:59'), 0, 'open', date],
    [time('09:31'), 1, 'open', date],
    [time('09:33:43'), -1, 'gap', ''],
    [time('11:29:59'), 3, 'open', date],
    [time('11:30'), 4, 'break', date],
    [time('12:59:59'), 4, 'break', date],
    [time('13:00'), 4, 'open', date],
    [time('13:02:05'), -1, 'pending', ''],
  ])
})

test('5D Hong Kong retains the auction, noon recess and delayed first trade of a session', () => {
  const date = '2026-05-08'
  const time = clock => stamp(date + ' ' + clock)
  const rows = ['09:30','09:35','12:00','13:05','16:00'].map(clock => ({time:time(clock)}))
  rows[0].open_time = rows[0].time
  rows.push(row('2026-05-11 09:35'))
  check({symbol:hk,interval:'minute',minutes:5,rows}, [
    [time('08:00'), 0, 'pre', date],
    [time('09:30:00'), 0, 'open', date],
    [time('09:30:01'), 1, 'open', date],
    [time('11:58'), 2, 'open', date],
    [time('12:00'), 3, 'break', date],
    [time('13:02'), 3, 'open', date],
    [time('16:15'), 5, 'after', '2026-05-11'],
    [stamp('2026-05-10 12:00'), 5, 'closed', '2026-05-11'],
  ])
  rows[3].open_time = time('13:02')
  check({symbol:hk,interval:'minute',minutes:5,rows}, [[time('13:01'), -1, 'gap', '']])
})

test('US exchange dates and clocks use the correct offset across daylight saving time', () => {
  const rows = [row('2026-03-06 16:00','-05:00'),row('2026-03-09 16:00','-04:00')]
  const articles = ['2026-03-07 04:59','2026-03-07 05:05','2026-03-09 21:35'].map(time => row(time))
  assert.deepEqual(map({symbol:us,rows,articles}).map(a => [a.date,a.clock,a.phase,a.index]), [
    ['2026-03-06','15:59','open',0], ['2026-03-06','16:05','after',1], ['2026-03-09','09:35','open',1],
  ])
  const minuteRows = ['09:30','09:35','12:05','16:00','16:05'].map(clock => row('2026-03-09 ' + clock, '-04:00'))
  minuteRows[0].session = 'pre_market'
  minuteRows[4].session = 'after_hours'
  check({symbol:us,rows:minuteRows,interval:'minute',minutes:5}, [
    [stamp('2026-03-09 09:05','-04:00'),1,'pre','2026-03-09'],
    [stamp('2026-03-09 12:02','-04:00'),2,'open','2026-03-09'],
    [stamp('2026-03-09 16:02','-04:00'),-1,'pending',''],
  ])
})

test('coarser periods use the actual underlying trading dates, including shortened weeks', () => {
  const dailyRows = ['2025-12-30','2025-12-31','2026-01-05','2026-01-06'].map(date => row(date + ' 15:00'))
  const rows = [dailyRows[1],dailyRows[3]]
  for (const interval of ['week','month','quarter','year']) {
    check({symbol:cn,rows,dailyRows,interval}, [
      [stamp('2025-12-30 16:30'),0,'after','2025-12-31'],
      [stamp('2025-12-31 16:30'),1,'after','2026-01-05'],
      [stamp('2026-01-01 10:30'),1,'closed','2026-01-05'],
      [stamp('2026-01-06 16:30'),-1,'pending',''],
    ])
    check({symbol:cn,rows,interval}, [[stamp('2025-12-30 09:45'),0,'open','2025-12-31']])
  }
})

test('empty history and invalid feed timestamps never produce markers', () => {
  const time = stamp('2026-01-06 10:00')
  check({symbol:cn,rows:[]}, [[time,-1,'outside','']])
  check({symbol:cn,rows:[{time}]}, [[NaN,-1,'outside',''],[time*1000,-1,'outside','']])
})

test('the first intraday session receives overnight releases only with a known prior trading day', () => {
  const date = '2026-05-11'
  const period = { symbol: cn, interval: 'minute', rows: [row(date + ' 09:31')] }
  const dailyRows = [row('2026-05-08 15:00'), row(date + ' 15:00')]
  check({ ...period, dailyRows }, [
    [stamp('2026-05-08 14:59'), -1, 'outside', ''],
    [stamp('2026-05-08 15:22'), 0, 'after', date],
    [stamp('2026-05-10 20:30'), 0, 'closed', date],
  ])
  check(period, [[stamp('2026-05-08 15:22'), -1, 'outside', '']])
})
