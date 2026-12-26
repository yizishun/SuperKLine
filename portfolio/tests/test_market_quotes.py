"""Bounded public-universe queries. Never use real holdings in fixtures."""

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import market_quotes as quotes


def sample(key, stamp, last=11, turnover="12000", code=None):
    fields = [""] * 36
    fields[2], fields[3], fields[4] = code or key[2:], str(last), "10"
    fields[30], fields[35] = stamp.strftime("%Y%m%d%H%M%S"), f"{last}/10/{turnover}"
    return f'v_{key}="{"~".join(fields)}";'


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(quotes.cn_quotes.ZONE) - timedelta(seconds=1)
        self.a, self.b = "600000.XSHG", "000001.XSHE"
        quotes._saved = None
        self.addCleanup(setattr, quotes, "_saved", None)

    def test_quote_currency_identity_suspensions_and_cached_batch(self):
        feed = (sample("sh600000", self.now) + sample("sz000001", self.now, 9, "45000")
                + sample("sh600000", self.now, 200, code="600001") + sample("sz000001", self.now, 0)
                + sample("sz000001", self.now, 100, "nan") + sample("sh600000", self.now + timedelta(hours=1)))
        with patch.object(quotes, "_batch", return_value=feed) as read:
            data = quotes.latest([self.a, self.b, "510300.XSHG", "garbage"])
            self.assertEqual(quotes.latest([self.b, self.a]), data)
            read.assert_called_once_with(["sh600000", "sz000001"])
            self.assertEqual(data["quotes"][self.b]["amount"], 45000)
            self.assertAlmostEqual(data["quotes"][self.a]["change"], 10)
            self.assertAlmostEqual(data["quotes"][self.b]["change"], -10)

    def test_different_sessions_and_missing_batches_do_not_create_a_snapshot(self):
        feed = sample("sh600000", self.now) + sample("sz000001", self.now - timedelta(days=1))
        with patch.object(quotes, "_batch", return_value=feed):
            self.assertEqual(quotes.latest([self.a, self.b]), {})
        quotes._saved = None
        with patch.object(quotes, "_batch", return_value=None):
            self.assertEqual(quotes.latest([self.a, self.b]), {})
