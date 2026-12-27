"""Read a bounded selection of server-side news records for one chart review."""

import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import news_article
import news_futu

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="review-article")
# A Tencent ranking can require a full 39s render after the shared Futu lookup.
# Leave enough of the panel's 110s request for the benchmark and the model.
_TIMEOUT = 43


def _lookup(issuer, deadline):
    # A transient failure here would otherwise drop the entire selection.
    # Retry only the shared public lookup, never the model or a denied request.
    try:
        return news_futu.requery(issuer)
    except news_article.ArticleError as exc:
        if exc.code != "article_unavailable" or time.monotonic() + 8 >= deadline:
            raise
    time.sleep(0.4)
    return news_futu.requery(issuer)


def read(articles: list[dict]) -> list[tuple[str | None, str]]:
    """Return each complete text and host, or None and a public failure code, in input order."""
    if len(articles) > 6:
        raise ValueError("Too many review articles")
    deadline = time.monotonic() + _TIMEOUT
    result = [(None, "timeout")] * len(articles)
    issuers = defaultdict(list)
    singles = []
    for i, article in enumerate(articles):
        if article["provider"] == "futu":
            issuers[article["_issuer"]].append(i)
        else:
            singles.append(i)

    # Share one job per issuer. Run the per-article checks independently,
    # so a slow publisher or Tencent table cannot block its siblings.
    queries = {_POOL.submit(_lookup, name, deadline): indices for name, indices in issuers.items()}
    reads = {_POOL.submit(news_article.read, articles[i]): i for i in singles}
    pending = set(queries) | set(reads)
    while pending:
        done, pending = wait(pending, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            for task in pending:
                task.cancel()
            break
        for task in done:
            try:
                value = task.result()
            except news_article.ArticleError as exc:
                code = exc.code
            except (OSError, KeyError, ValueError, TypeError, OverflowError, RecursionError):
                code = "article_unavailable"
            else:
                if task in reads:
                    result[reads[task]] = value
                elif time.monotonic() < deadline:
                    for i in queries[task]:
                        job = _POOL.submit(news_article.read, articles[i], futu_rows=value)
                        reads[job] = i
                        pending.add(job)
                continue
            indices = queries[task] if task in queries else [reads[task]]
            for i in indices:
                result[i] = (None, code)
    return result
