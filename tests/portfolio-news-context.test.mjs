import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { JSDOM } from 'jsdom'

test('portfolio news context follows the visible reader without exposing filters, AI text or event data', async t => {
  const { window } = new JSDOM('<section id="newsWorkspacePanel"></section>', {
    runScripts: 'outside-only', pretendToBeVisual: true,
  })
  t.after(() => window.close())
  const symbol = '600000.XSHG'
  const panel = window.document.querySelector('#newsWorkspacePanel')
  const articles = ['a', 'b'].map((id, i) => ({
    id, ref: id.repeat(64), title: 'Original ' + id, time: 1798000000 - i, provider: 'longbridge',
    summary: 'private', ai: { title: '译文', summary: 'private', importance: 'high' },
  }))
  const calls = []
  Object.assign(window, {
    reportSize() {}, dismissActivityNotice() {}, escapeHtml: String, reloadIconMarkup: () => '',
    __FT_KLINE_APP__: { action: async (op, args) => {
      calls.push(args.op || op)
      return op === 'news_feed' ? { ok: true, symbol, items: articles, sources: [] } : { ok: true, events: [] }
    } },
  })
  window.HTMLElement.prototype.scrollIntoView = () => {}
  for (const file of ['news_events', 'news']) {
    const html = readFileSync(new URL('../portfolio/' + file + '.html', import.meta.url), 'utf8')
    window.eval(html.split('<script>')[1].split('</script>')[0])
  }
  const context = () => JSON.parse(JSON.stringify(window.portfolioNewsContext(symbol)))
  const expected = ({ title, ref }) => ({ subpage: 'news', selected_article: { title, ref } })
  assert.equal(context(), null)
  window.portfolioNews.sync(panel, symbol, '测试', 'news', 'zh')
  assert.deepEqual(context(), { subpage: 'news' })
  await new Promise(resolve => setImmediate(resolve))
  const reader = panel.querySelector('.pn-reader')
  const visible = () => { reader.querySelector('article').getClientRects = () => [{}] }
  // The layout-less DOM also simulates a narrow display in list-only mode.
  assert.deepEqual(context(), { subpage: 'news' })
  visible()
  assert.equal(window.portfolioNewsContext('BIDU.US'), null)
  assert.deepEqual(context(), expected(articles[0]))
  panel.querySelector('[data-news-index="1"]').click()
  visible()
  assert.deepEqual(context(), expected(articles[1]))
  assert.deepEqual(calls, ['news_feed', 'badges'])
  for (const subpage of ['active', 'archive']) {
    panel.querySelector('[data-pe-tab="' + subpage + '"]').click()
    assert.deepEqual(context(), { subpage })
  }
  panel.querySelector('[data-pe-tab="news"]').click()
  assert.deepEqual(context(), expected(articles[1]))
  window.portfolioNews.refresh()
  assert.deepEqual(context(), { subpage: 'news' })
  window.portfolioNews.sync(panel, symbol, '测试', 'company', 'zh')
  assert.equal(context(), null)
})
