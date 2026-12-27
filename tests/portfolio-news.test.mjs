import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html = readFileSync(new URL('../portfolio/news.html', import.meta.url), 'utf8')
const us = 'TEST.US', hk = '09888.HK', cn = '600000.XSHG'
const now = Math.floor(Date.now() / 1000)
const model = 'DeepSeek-test'
function article(provider, id, title) {
  return { provider, id: provider + ':' + id, ref: provider + '-' + id, title, summary: '摘要 ' + id,
    publisher: '媒体 ' + id, url: 'https://example.org/news/' + id, time: now - id * 60, related: [] }
}
function feed(symbol, items, states = {}) {
  const providers = symbol.endsWith('.US') ? ['longbridge', 'finnhub'] : ['longbridge']
  const reports = items.flatMap(item => [item, ...item.related])
  if (states.futu || reports.some(item => item.provider === 'futu')) providers.push('futu')
  const sources = providers.map(provider => ({
    provider, state: 'ok', count: reports.filter(item => item.provider === provider).length,
    stale: false, updated: now, ...states[provider],
  }))
  return { ok: true, symbol, model, sources, items, updated: now }
}

function fixture(t) {
  const dom = new JSDOM('<head>' + html + '</head><body><section id="newsWorkspacePanel"></section></body>',
    { runScripts: 'outside-only', pretendToBeVisual: true })
  const w = dom.window, requests = [], messages = []
  t.after(() => w.close())
  const panel = w.document.querySelector('section')
  w.HTMLElement.prototype.scrollIntoView = () => {}
  Object.assign(w, {
    __FT_KLINE_APP__: { action: (name, args, timeout) => new Promise((resolve, reject) => requests.push({ name, args, timeout, resolve, reject })) },
    postMessage: message => messages.push(message),
    reportSize() {}, dismissActivityNotice() {}, reloadIconMarkup: () => '',
    escapeHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
  })
  for (const script of w.document.querySelectorAll('script')) w.eval(script.textContent)
  const find = selector => panel.querySelector(selector)
  const rows = () => [...panel.querySelectorAll('.pn-list [data-news-index]')]
  const sync = (symbol = us, tab = 'news', language = 'zh') => w.portfolioNews.sync(panel, symbol, '示例股票', tab, language)
  async function respond(data, index = -1) {
    requests.at(index).resolve(data)
    await setImmediate()
  }
  return { w, panel, requests, messages, find, rows, sync, respond }
}

test('news requests only the active symbol and ignores replies after switching stock or tab', async t => {
  const { w, panel, requests, sync, respond } = fixture(t)
  sync(us, 'chart')
  assert.equal(requests.length, 0)
  assert.equal(sync(us), true)
  sync(us)
  assert.equal(requests.length, 1)
  assert.equal(requests[0].name, 'news_feed')
  assert.deepEqual({ ...requests[0].args }, { symbol: us, refresh: false })
  sync(hk)
  await respond(feed(hk, [article('longbridge', 1, '港股消息')]))
  await respond(feed(us, [article('finnhub', 2, 'Old US headline')]), 0)
  assert.match(panel.textContent, /港股消息/)
  assert.doesNotMatch(panel.textContent, /Old US headline/)
  assert.equal(panel.getAttribute('aria-busy'), 'false')
  sync(cn)
  sync(cn, 'company')
  assert.equal(w.portfolioNews.active, false)
  await respond(feed(cn, [article('longbridge', 3, '过期的新闻')]))
  assert.doesNotMatch(panel.textContent, /过期的新闻/)
})

test('news search and provider filters update both panes locally', async t => {
  const { w, sync, respond, rows, find, requests } = fixture(t)
  sync()
  await respond(feed(us, [article('longbridge', 1, '季度业绩'), article('finnhub', 2, 'New products'),
    article('finnhub', 3, 'Buyback plan')]))
  assert.equal(rows().length, 3)
  assert.match(find('.pn-reader').textContent, /摘要 1/)
  rows()[1].click()
  assert.match(find('.pn-reader').textContent, /摘要 2/)
  assert.equal(find('.pn-body').classList.contains('reading'), true)
  find('[data-news-back]').click()
  assert.equal(find('.pn-body').classList.contains('reading'), false)
  find('[data-news-provider="finnhub"]').click()
  assert.equal(rows().length, 2)
  const search = find('input[type="search"]')
  search.value = 'BUYBACK'
  search.dispatchEvent(new w.Event('input', { bubbles: true }))
  assert.equal(rows().length, 1)
  assert.match(rows()[0].textContent, /Buyback plan/)
  assert.match(find('.pn-reader').textContent, /摘要 3/)
  assert.equal(requests.length, 1)
})

test('Futu uses the same public publisher and article in both locales and sends only the selected reference', async t => {
  const { sync, respond, find, requests, rows, panel } = fixture(t)
  const report = { ...article('futu', 2, '新产品发布'), publisher: '媒体', summary: '',
    url: 'https://gu.qq.com/resources/shy/news/detail-v2/index.html#/index?id=example' }
  sync(cn)
  await respond(feed(cn, [article('longbridge', 1, '今日公告'), report]))
  assert.equal(find('[data-news-provider="finnhub"]'), null)
  find('[data-news-provider="futu"]').click()
  assert.equal(rows().length, 1)
  assert.match(find('.pn-reader').textContent, /媒体 · 富途/)
  assert.equal(find('[data-news-original]').dataset.newsOpen, report.url)
  sync(cn, 'news', 'en')
  assert.equal(find('[data-news-provider="futu"]').getAttribute('aria-pressed'), 'true')
  assert.match(find('.pn-reader').textContent, /媒体 · Futu/)
  sync(cn)
  assert.equal(requests.length, 1)
  find('[data-news-analyze]').click()
  assert.equal(requests.at(-1).timeout, 100000)
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: cn, mode: 'detail', refs: [report.ref] })
  await respond({ ok: false, error: 'futu_login', message: 'private diagnostics' })
  assert.match(find('.pn-ai-error').textContent, /资讯源.*连接富途/)
  assert.doesNotMatch(panel.textContent, /private diagnostics/)
  assert.equal(find('.pn-ai-source'), null)
  find('[data-news-analyze]').click()
  const ai = { ...detail, bodyChars: 1413, host: 'webapi.futunn.com' }
  await respond({ ok: true, symbol: cn, model, results: { [report.ref]: ai } })
  assert.match(find('.pn-ai-source').textContent, /webapi\.futunn\.com.*1,413/)
  assert.equal(requests.length, 3)
})

test('Futu warnings and unavailable sources are scoped to their own feed', async t => {
  const { sync, respond, find, rows } = fixture(t)
  sync(cn)
  await respond(feed(cn, [article('longbridge', 1, '长桥公告')], { futu: { state: 'expired', updated: null } }))
  assert.match(find('.pn-notice').textContent, /富途.*授权已过期/)
  find('[data-news-provider="longbridge"]').click()
  assert.equal(find('.pn-notice').hidden, true)
  assert.equal(rows().length, 1)
  find('[data-news-provider="futu"]').click()
  assert.match(find('.pn-empty').textContent, /重新授权.*富途/)
  for (const symbol of ['510300.XSHG', hk, us]) {
    sync(symbol)
    await respond(feed(symbol, []))
    assert.equal(find('[data-news-provider="futu"]'), null)
  }
})

test('news settings reuse read-only Futu quote authorization without requesting another credential', async t => {
  const settings = readFileSync(new URL('../portfolio/news_settings.html', import.meta.url), 'utf8')
  const dom = new JSDOM(settings, { runScripts: 'outside-only', url: 'https://example.invalid/news/connect' })
  const w = dom.window, find = selector => w.document.querySelector(selector)
  t.after(() => w.close())
  const root = '/' + 'x'.repeat(32) + '/'
  w.localStorage.setItem('superkline.portfolio.path', root)
  const calls = []
  w.fetch = async path => {
    calls.push(path)
    return { ok: true, json: async () => ({ longbridge: 'connected', finnhub: 'missing' }) }
  }
  w.eval(find('script').textContent)
  await setImmediate()
  assert.deepEqual(calls, [root + 'news/status'])
  assert.equal(find('#futu a').getAttribute('href'), '/futu/connect')
  assert.equal(find('#futu input, #futu .remove'), null)
  assert.match(find('#futu').textContent, /只读/)
  assert.equal(find('#longbridge output').textContent, '已连接')
  assert.equal(find('#longbridge .remove').hidden, false)
  assert.equal(find('#finnhub .remove').hidden, true)
  assert.equal(find('#key').disabled, false)
})

test('provider text stays inert and originals open via the parent only after a click', async t => {
  const { sync, respond, messages, panel, find } = fixture(t)
  sync(cn)
  const item = { ...article('longbridge', 4, '<img>文字'), summary: '<script>test</script>', publisher: '<iframe>' }
  await respond(feed(cn, [item]))
  assert.equal(panel.querySelector('script,img,iframe'), null)
  assert.match(find('.pn-reader').textContent, /<script>test<\/script>/)
  assert.equal(messages.length, 0)
  find('[data-news-original]').click()
  assert.equal(messages.at(-1).method, 'portfolio/news-open')
  assert.equal(messages.at(-1).params.url, item.url)
  sync(hk)
  await respond(feed(hk, [{ ...item, url: 'javascript:alert(1)' }]))
  assert.equal(find('[data-news-original]'), null)
})

test('manual refresh keeps the selected story through reordering and handles a failed refresh', async t => {
  const { w, sync, rows, requests, respond, panel, find } = fixture(t)
  const stories = [article('longbridge', 2, '第一条'), article('longbridge', 3, '第二条')]
  sync(hk)
  await respond(feed(hk, stories))
  rows()[1].click()
  find('[data-news-refresh]').click()
  assert.equal(requests.at(-1).args.refresh, true)
  await respond(feed(hk, [article('longbridge', 1, '新增'), ...stories]))
  assert.match(find('.pn-reader').textContent, /摘要 3/)
  const task = w.portfolioNews.refresh()
  requests.at(-1).reject(new Error('private diagnostic text'))
  await task
  assert.match(panel.textContent, /第二条/)
  assert.doesNotMatch(panel.textContent, /private diagnostic text/)
  assert.equal(panel.getAttribute('aria-busy'), 'false')
  assert.equal(find('[data-news-refresh]').disabled, false)
})

test('news distinguishes missing credentials from an empty feed and preserves stale articles', async t => {
  const { sync, respond, find, rows, panel, messages } = fixture(t)
  sync(cn)
  await respond(feed(cn, [], { longbridge: { state: 'missing', updated: null } }))
  find('[data-news-settings]').click()
  assert.equal(messages.at(-1).method, 'portfolio/news-open')
  assert.equal(messages.at(-1).params.url, '/news/connect')
  sync(hk)
  await respond(feed(hk, []))
  assert.match(panel.textContent, /暂无/)
  assert.match(panel.textContent, /长桥 已连接/)
  sync(cn)
  await respond(feed(cn, [], { longbridge: { state: 'error', updated: null } }))
  assert.match(panel.textContent, /未能获取资讯/)
  assert.doesNotMatch(panel.textContent, /暂无相关资讯/)
  sync(us)
  await respond(feed(us, [article('longbridge', 1, '缓存新闻')], {
    longbridge: { state: 'error', stale: true, updated: now - 3600 },
    finnhub: { state: 'limited', updated: null },
  }))
  assert.equal(rows().length, 1)
  assert.match(find('.pn-notice').textContent, /显示缓存/)
  assert.match(find('.pn-list').textContent, /缓存新闻/)
  assert.match(panel.textContent, /请求过于频繁/)
})

test('grouped reports keep their original URLs and remain discoverable under either source', async t => {
  const { sync, respond, rows, find, messages } = fixture(t)
  const main = article('longbridge', 1, '新品发布')
  const related = article('finnhub', 2, 'New product launch')
  main.related.push(related)
  sync()
  await respond(feed(us, [main]))
  assert.equal(rows().length, 1)
  assert.match(rows()[0].textContent, /2 篇/)
  find('.pn-more [data-news-open]').click()
  assert.equal(messages.at(-1).params.url, related.url)
  find('[data-news-provider="finnhub"]').click()
  assert.equal(rows().length, 1)
  assert.match(rows()[0].textContent, /New product launch/)
  assert.equal(find('[data-news-original]').dataset.newsOpen, related.url)
  assert.equal(find('.pn-more [data-news-open]').dataset.newsOpen, main.url)
})

test('news checks for updates on return when due and after trusted source changes only', async t => {
  const { w, requests, sync, respond } = fixture(t)
  let hidden = true, ms = now * 1000
  w.Date.now = () => ms
  Object.defineProperty(w.document, 'hidden', { get: () => hidden })
  function visibility(value) {
    hidden = value
    w.document.dispatchEvent(new w.Event('visibilitychange'))
  }
  function changed(source) {
    w.dispatchEvent(new w.MessageEvent('message', { source, data: { method: 'portfolio/news-changed' } }))
  }
  sync(hk)
  assert.equal(requests.length, 0)
  visibility(false)
  assert.equal(requests.length, 1)
  await respond(feed(hk, []))
  visibility(true)
  ms += 60_000
  visibility(false)
  changed(null)
  assert.equal(requests.length, 1)
  visibility(true)
  ms += 600_000
  assert.equal(requests.length, 1)
  visibility(false)
  assert.equal(requests.length, 2)
  await respond(feed(hk, []))
  changed(w.parent)
  assert.equal(requests.length, 3)
})

const brief = { title: '公布业绩', summary: '收入同比增长', importance: 'medium', category: '财报' }
const detail = { ...brief, bodyChars: 4280, host: 'news.example.org', points: ['第一条事实', '文末补充条件'],
  reason: '涉及核心业务', impact: '若增长持续，可能改善盈利', watch: '下季毛利率' }

test('AI overview uses only the first ten uncached references in the filtered feed', async t => {
  const { w, sync, respond, find, requests, rows } = fixture(t)
  const main = article('longbridge', 1, '公司公告')
  const reports = Array.from({ length: 12 }, (_, i) => article('finnhub', i + 2, 'Earnings ' + i))
  main.related.push(reports[0])
  reports[1].ai = brief
  sync()
  await respond(feed(us, [main, ...reports.slice(1)]))
  find('[data-news-provider="finnhub"]').click()
  assert.match(rows()[1].textContent, /公布业绩/)
  assert.equal(requests.length, 1)
  find('[data-news-brief]').click()
  const refs = reports.filter(item => !item.ai).slice(0, 10).map(item => item.ref)
  assert.equal(requests.at(-1).name, 'news_analyze')
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: us, mode: 'brief', refs })
  const results = Object.fromEntries(refs.map(ref => [ref, brief]))
  results[refs[0]] = { ...brief, title: '季度利润创新高', importance: 'high' }
  await respond({ ok: true, symbol: us, model, results })
  assert.equal(requests.length, 2)
  find('[data-news-brief]').click()
  const pending = reports.at(-1).ref
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: us, mode: 'brief', refs: [pending] })
  await respond({ ok: true, symbol: us, model, results: { [pending]: brief } })
  find('[data-news-provider=""]').click()
  find('[data-news-important]').click()
  assert.equal(rows().length, 1)
  assert.match(rows()[0].textContent, /季度利润创新高/)
  find('[data-news-important]').click()
  assert.equal(rows().length, 12)
  const search = find('input[type="search"]')
  search.value = '利润创新高'
  search.dispatchEvent(new w.Event('input', { bubbles: true }))
  assert.equal(rows().length, 1)
  assert.match(find('.pn-reader').textContent, /Earnings 0/)
  assert.equal(requests.length, 3)
})

test('AI details follow the requested story and model output is rendered as plain text', async t => {
  const { sync, respond, find, requests, rows, panel } = fixture(t)
  const item = { ...article('finnhub', 1, 'First'), ai: brief }
  sync()
  await respond(feed(us, [item, article('finnhub', 2, 'Second')]))
  find('[data-news-analyze]').click()
  assert.equal(requests.at(-1).name, 'news_analyze')
  assert.deepEqual(structuredClone(requests.at(-1).args), { symbol: us, mode: 'detail', refs: [item.ref] })
  rows()[1].click()
  const result = { ...detail, title: '<img>译文', impact: '<script>测试</script>' }
  await respond({ ok: true, symbol: us, model, results: { [item.ref]: result } })
  assert.doesNotMatch(find('.pn-reader').textContent, /测试|译文/)
  rows()[0].click()
  for (const field of ['title', 'summary', 'reason', 'impact', 'watch']) {
    assert.ok(find('.pn-reader').textContent.includes(result[field]), field)
  }
  assert.equal(panel.querySelector('script,img'), null)
  assert.match(find('.pn-ai').textContent, /AI 全文解读/)
  assert.match(find('.pn-ai').textContent, /文末补充条件/)
  assert.match(find('.pn-ai-source').textContent, /news.example.org.*4,280/)
  assert.doesNotMatch(find('.pn-ai').textContent, /依据标题和摘要/)
  assert.equal(find('[data-news-original]').dataset.newsOpen, item.url)
  assert.equal(requests.length, 2)
})

test('AI replies cannot overwrite a new symbol or a revised article sharing the same ID', async t => {
  const { sync, respond, find, panel } = fixture(t)
  const item = article('longbridge', 1, '初稿')
  sync(hk)
  await respond(feed(hk, [item]))
  find('[data-news-analyze]').click()
  sync(cn)
  await respond(feed(cn, [{ ...item }]))
  await respond({ ok: true, symbol: hk, model, results: { [item.ref]: detail } }, 1)
  assert.doesNotMatch(panel.textContent, /下季毛利率/)
  find('[data-news-analyze]').click()
  find('[data-news-refresh]').click()
  await respond(feed(cn, [{ ...item, title: '修订稿', ref: 'revised' }]))
  await respond({ ok: true, symbol: cn, model, results: { [item.ref]: detail } }, 3)
  assert.match(panel.textContent, /修订稿/)
  assert.doesNotMatch(panel.textContent, /下季毛利率/)
})

test('AI failures retain the article, hide diagnostics and allow an explicit retry', async t => {
  const { sync, respond, find, requests, panel } = fixture(t)
  const item = article('longbridge', 1, '公告')
  sync(hk)
  await respond(feed(hk, [item]))
  find('[data-news-brief]').click()
  await respond({ ok: false, error: 'limited', message: 'private diagnostic' })
  assert.ok(find('.pn-ai-notice').textContent.trim())
  find('[data-news-analyze]').click()
  requests.at(-1).reject(new Error('private diagnostic'))
  await setImmediate()
  assert.doesNotMatch(panel.textContent, /private diagnostic/)
  assert.match(find('.pn-reader').textContent, /公告/)
  assert.equal(requests.length, 3)
  find('[data-news-analyze]').click()
  assert.equal(requests.length, 4)
  await respond({ ok: true, symbol: hk, model, results: { [item.ref]: detail } })
  assert.match(find('.pn-ai').textContent, /下季毛利率/)
})

test('detail remains readable if the updated rank and translation no longer match the filters', async t => {
  const { w, sync, respond, find, rows } = fixture(t)
  const item = { ...article('finnhub', 1, 'Quarterly report'), ai: { ...brief, title: '初始译题', importance: 'high' } }
  sync()
  await respond(feed(us, [item, article('finnhub', 2, 'Other article')]))
  find('[data-news-important]').click()
  const input = find('input')
  input.value = '初始译题'
  input.dispatchEvent(new w.Event('input', { bubbles: true }))
  rows()[0].click()
  find('[data-news-analyze]').click()
  await respond({ ok: true, symbol: us, model, results: { [item.ref]: detail } })
  assert.equal(input.value, '')
  assert.equal(find('[data-news-important]').getAttribute('aria-pressed'), 'false')
  assert.match(find('.pn-reader').textContent, /下季毛利率/)
  assert.equal(find('.pn-body').classList.contains('reading'), true)
})

test('no local model leaves ordinary news available without AI controls', async t => {
  const { sync, respond, find, requests } = fixture(t)
  sync()
  await respond({ ...feed(us, [article('finnhub', 1, 'Report')]), model: '' })
  assert.equal(find('[data-news-brief]').hidden, true)
  assert.equal(find('[data-news-important]').hidden, true)
  assert.equal(find('[data-news-analyze]'), null)
  assert.match(find('.pn-reader').textContent, /Report/)
  assert.equal(requests.length, 1)
})

test('a restricted or partial article leaves the brief intact and cannot be labeled as a full reading', async t => {
  const { sync, respond, find, requests } = fixture(t)
  const item = { ...article('finnhub', 1, 'Original'), ai: brief }
  sync()
  await respond(feed(us, [item]))
  assert.match(find('[data-news-analyze]').textContent, /全文解读/)
  find('[data-news-analyze]').click()
  await respond({ ok: false, error: 'restricted' })
  assert.match(find('.pn-ai-error').textContent, /限制访问/)
  assert.match(find('.pn-ai').textContent, /依据标题和摘要/)
  assert.equal(find('.pn-ai-source'), null)
  assert.equal(find('[data-news-original]').dataset.newsOpen, item.url)
  find('[data-news-analyze]').click()
  await respond({ ok: true, symbol: us, model, results: { [item.ref]: { ...detail, bodyChars: 0 } } })
  assert.equal(find('.pn-ai-source'), null)
  assert.doesNotMatch(find('.pn-ai').textContent, /文末补充条件/)
  assert.equal(requests.length, 3)
})
