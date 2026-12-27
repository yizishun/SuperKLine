"""Synthetic chart metadata only. Never open a portfolio or real browser profile."""

import asyncio
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
import chart_presence as presence


def view(symbol="000001.XSHE"):
    return dict(symbol=symbol, name="测试", interval="day", interval_value=1,
                adjust="none", source="tencent_free", source_mode="auto",
                active_page="chart", range_key="custom", updated_at=1720000000,
                visible_range=dict(available=True, start_time=1720000000,
                                   end_time=1720100000, count=2))


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1730000000
        clock = patch.object(presence.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        pages = patch.object(presence, "_tabs", {})
        pages.start()
        self.addCleanup(pages.stop)

    def post(self, data, tab="a", seq=1, visible=True, focused=False, interaction=0):
        presence._record(dict(tab=tab*36, sequence=seq, sent=self.now*1000, visible=visible,
                              focused=focused, view=data, interaction_at=interaction))

    def test_last_action_survives_focus_moving_to_chat_and_other_heartbeats(self):
        t = self.now * 1000
        news = dict(view("000002.XSHE"), active_page="news", subpage="news",
                    selected_article=dict(title="报道标题", ref="e"*64, body="not shared"))
        self.post(news, focused=True, interaction=t)
        self.post(view(), "b")
        self.now += 1
        self.post(news, seq=2, interaction=t)
        self.now += 8
        self.post(view(), "b", 2)
        result = presence.current()
        self.assertEqual(result["symbol"], "000002.XSHE")
        self.assertEqual(result["selection_reason"], "interaction")
        self.assertEqual(result["selected_article"], dict(title="报道标题", ref="e"*64))
        self.post(view(), "b", 3, interaction=self.now * 1000)
        self.assertEqual(presence.current()["symbol"], "000001.XSHE")
        self.post(None, "b", 4, interaction=self.now * 1000)
        self.assertEqual(presence.current()["error"], "no_active_security")

    def test_ties_old_interactions_and_unchanged_focus(self):
        t = self.now * 1000
        self.post(view(), interaction=t)
        self.post(view("BIDU.US"), "b", interaction=t)
        self.assertEqual(presence.current()["error"], "ambiguous_panel")
        self.now += presence.RECENT + 2
        self.post(view(), seq=2, interaction=t)
        self.post(view("BIDU.US"), "b", 2)
        self.assertEqual(presence.current()["error"], "ambiguous_panel")
        self.post(view("BIDU.US"), "b", 3, focused=True)
        self.now += 1
        self.post(view("BIDU.US"), "b", 4)
        self.post(view(), seq=3)
        self.assertEqual(presence.current()["selection_reason"], "focus_at")
        with self.assertRaises(ValueError):
            self.post(view(), seq=4, interaction=self.now * 1000+10)

    def test_same_view_and_hidden_panel(self):
        self.post(view())
        self.post(view(), "b")
        self.assertEqual(presence.current()["selection_reason"], "same_view")
        self.post(view("BIDU.US"), "b", 2, visible=False, interaction=self.now*1000)
        self.assertEqual(presence.current()["symbol"], "000001.XSHE")

    def test_blurred_single_visible_tab_and_overlapping_windows(self):
        self.post(view())
        self.assertFalse(presence.current()["focused"])
        self.post(view("BIDU.US"), "b")
        self.assertEqual(presence.current()["error"], "ambiguous_panel")
        self.post(view("BIDU.US"), "b", 2, focused=True)
        self.assertEqual(presence.current()["symbol"], "BIDU.US")
        self.post(None, "b", 3, focused=True)
        self.assertEqual(presence.current()["error"], "no_active_security")
        self.post(None, "b", 4, visible=False)
        self.post(view("BIDU.US"), "b", 2, focused=True)
        self.assertEqual(presence.current()["symbol"], "000001.XSHE")
        self.now += presence.TTL + 1
        self.assertEqual(presence.current()["error"], "no_visible_panel")

    def test_fields_and_nested_viewport_are_allowlisted(self):
        data = view()
        data.update(context_ref="private", chartCommands=[{"cost": 11}], source_url="private")
        data["visible_range"]["trade"] = "private"
        self.post(data)
        result = presence.current()
        self.assertEqual(result, dict(ok=True, **view(), focused=False, observed_at=self.now, age_seconds=0))
        other = dict(view(), active_page="news")
        self.post(other, seq=2)
        self.assertEqual(presence.current()["visible_range"], {"available": False})

    def test_reject_invalid_or_obsolete_metadata(self):
        self.post(view())
        invalid = [dict(symbol="not an identifier"), dict(interval_value=True), dict(source="https://"),
                   dict(visible_range={"available": True, "start_time": 50, "end_time": 40, "count": 1})]
        for seq, change in enumerate(invalid, start=2):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.post({**view(), **change}, seq=seq)
            self.assertFalse(presence.current()["ok"])
        with self.assertRaises(ValueError):
            presence._record(dict(tab="a"*36, sequence=3, sent=(self.now-20)*1000, visible=True, view=view()))
        self.assertFalse(presence.current()["ok"])

    def test_report_endpoint(self):
        try:
            import starlette  # noqa: F401
        except ImportError:
            self.skipTest("Needs the portfolio panel runtime")
        request = AsyncMock()
        request.headers = {"content-length": "500"}
        request.json.return_value = dict(tab="a"*36, sequence=1, sent=self.now*1000, visible=True, view=view())
        self.assertEqual(asyncio.run(presence.report(request)).status_code, 204)
        self.assertEqual(presence.current()["symbol"], "000001.XSHE")
        request.headers["content-length"] = "5000"
        self.assertEqual(asyncio.run(presence.report(request)).status_code, 400)

    @unittest.skipUnless(shutil.which("node"), "Needs Node.js")
    def test_chart_intraday_switching_viewport_and_heartbeat(self):
        script = (BASE / "mcp_presence.html").read_text().split("<script>")[1].split("</script>")[0]
        case = """
        const seen=[],actions=[],listeners={};
        const window={addEventListener(){}},document={hidden:false,addEventListener(k,f){listeners[k]=f}};
        const parent={postMessage:({params,interaction_at})=>{seen.push(params);actions.push(interaction_at)}};
        let timer;
        const setInterval=f=>timer=f;
        let now=1730000000000;
        const Date={now:()=>now};
        let openingSymbol=false, activeSecurityTab='chart',currentSymbol='09888.HK',currentName='测试';
        let currentCandles=[1,2,3,4,5].map(t=>({time:1700000000+t*300}));
        let currentInterval='day',sourceCandleInterval='minute',sourceCandleIntervalValue=5;
        const currentRangeKey='5d',currentAdjust='none';
        let lastChartPayload={symbol:currentSymbol,interval:'day',range_key:'5d',
          data_meta:{source:'futu',updated_at:1720000000000},chartCommands:[{cost:123}]};
        let currentSelection={symbol:currentSymbol,interval:'day',kind:'candle',candle:currentCandles[2]};
        const kchart={getVisibleRange:()=>({from:0,to:5,realFrom:1,realTo:4})};
        """ + script + """
        timer(); timer(); now+=9000; timer();
        openingSymbol=true; timer(); openingSymbol=false;
        currentSymbol='AAA.US'; timer();
        lastChartPayload.symbol=currentSymbol; activeSecurityTab='company'; timer();
        now+=500; listeners.pointerdown({isTrusted:false});timer();
        now+=500; listeners.pointerdown({isTrusted:true});timer();
        if (actions.length!==5 || actions.at(-1)!==now) throw Error('gesture not reflected');
        activeSecurityTab='news';
        window.portfolioNewsContext=()=>({subpage:'news',selected_article:{title:'标题',ref:'f'.repeat(64)}});
        timer();
        console.log(JSON.stringify(seen));
        """
        sequence = json.loads(subprocess.check_output(["node", "-e", case]))
        self.assertEqual(len(sequence), 6)
        initial = sequence[0]
        self.assertEqual(initial["interval"], "minute")
        self.assertEqual(initial["interval_value"], 5)
        self.assertEqual(initial["updated_at"], 1720000000)
        self.assertEqual(initial["visible_range"], dict(available=True, count=3,
                                                        start_time=1700000600, end_time=1700001200))
        self.assertEqual(initial["selection"]["start_time"], 1700000900)
        self.assertNotIn("chartCommands", initial)
        self.assertEqual(sequence[1], initial)
        self.assertIsNone(sequence[2])
        self.assertEqual(sequence[3]["symbol"], "AAA.US")
        self.assertEqual(sequence[3]["visible_range"], {"available": False})
        self.assertEqual(sequence[5]["selected_article"]["title"], "标题")


if __name__ == "__main__":
    unittest.main()
