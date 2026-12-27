"""Read the public ranking table missing from Tencent financing stories in Futu."""

import json
import re
import subprocess
from pathlib import Path

from news_http import ArticleError

LINK = re.compile(
    r"https://gu\.qq\.com/resources/shy/news/detail-v2/index\.html"
    r"(?:\?futusource=news_search_searchnews&src=39)?"
    r"#/(?:index)?\?id=(nesSN[0-9]{14}[a-f0-9]{8})&s=b"
)
REPORT = re.compile(r"([0-9]{1,2}月[0-9]{1,2}日)[获被]?(融资净(?:买入|卖出))")
_READER = Path(__file__).resolve().with_suffix(".swift")


def _render(article_id):
    # Only the known public ID crosses the process boundary. No inherited model
    # or broker settings, login state, user-supplied URL or HTML.
    try:
        result = subprocess.run(
            ["/usr/bin/swift", str(_READER), article_id],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"}, cwd="/", timeout=39, check=True,
        )
        if len(result.stdout) > 32_768:
            raise ArticleError("too_long")
        return json.loads(result.stdout.decode("utf-8"))
    except subprocess.TimeoutExpired:
        raise ArticleError("timeout") from None
    except subprocess.CalledProcessError as exc:
        raise ArticleError("timeout" if exc.returncode == 124 else "article_unavailable") from None
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ArticleError() from None


def read(url, title):
    """Return this article's paragraphs and all ten rows, in publication order."""
    match = LINK.fullmatch(url) if isinstance(url, str) else None
    report = REPORT.search(title) if isinstance(title, str) else None
    if not match or not report:
        raise ArticleError("mismatch")
    page = _render(match[1])
    if not isinstance(page, dict) or page.get("title") != title:
        raise ArticleError("mismatch")
    paragraphs, rows = page.get("paragraphs"), page.get("rows")
    if not (isinstance(paragraphs, list) and len(paragraphs) == 3 and
            all(isinstance(p, str) and p.strip() for p in paragraphs)):
        raise ArticleError("incomplete")
    if re.search(r"登录后|订阅后|开通会员|解锁全文", "".join(paragraphs)):
        raise ArticleError("restricted")
    if (not paragraphs[-1].endswith("股市有风险，请谨慎决策。）") or
            any(re.search(r"…|\.\.\.|查看全文|继续阅读|\ufffd", p) for p in paragraphs)):
        raise ArticleError("incomplete")

    date, side = report.groups()
    if (not isinstance(rows, list) or len(rows) != 12 or
            rows[:2] != [[date + side + "前10个股"], ["股票简称", side + "金额"]]):
        raise ArticleError("incomplete")
    for rank, row in enumerate(rows[2:], 1):
        if (not isinstance(row, list) or len(row) != 2 or not all(isinstance(c, str) for c in row)
                or not re.fullmatch(r"[^\t\r\n\ufffd…]{1,48}", row[0].strip())
                or (row[0].startswith("NO.") and not row[0].startswith(f"NO.{rank} "))
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[万亿]", row[1])):
            raise ArticleError("incomplete")
    table = ["\t".join(row) for row in rows]
    return "\n".join([*paragraphs[:2], *table, paragraphs[-1]])
