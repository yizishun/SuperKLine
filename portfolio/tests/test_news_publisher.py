"""Offline public article fixtures. No real publisher text or network calls."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from news_http import ArticleError
from news_publisher import extract

TITLE = "A & B announce new equipment for the factory"
FIRST = "The company reported a larger order for parts at the assembly plant. " * 5
LAST = "Managers said the last shipments are expected in December. " * 4


def schema(**values):
    article = {"@type": "NewsArticle", "headline": TITLE, **values}
    return '<script type="application/ld+json">' + json.dumps({"@graph": [article]}) + "</script>"


class PublisherTests(unittest.TestCase):
    def reject(self, html, code="incomplete", summary=""):
        with self.assertRaises(ArticleError) as error:
            extract(html, TITLE, summary)
        self.assertEqual(error.exception.code, code)

    def test_yahoo_inline_continuation_and_content_boundaries(self):
        content = f"""
          <article class="article-wrap"><p>Outside</p><div class="body" data-testid="article-body">
            <p>{FIRST}</p><div data-testid="inarticle-ad"><p>Ad text</p></div>
            <div class="readmore"><button class="readmore-button">Story Continues</button></div>
            <div style="display: none" class="read-more-wrapper" data-testid="read-more">
              <h2>Guidance</h2><p>{LAST}</p></div>
          </div><p>More outside</p></article>"""
        self.assertEqual(extract(schema() + content, TITLE, FIRST),
                         FIRST.strip() + "\n\nGuidance\n\n" + LAST.strip())
        self.reject(schema() + content.replace(LAST, "").replace("<h2>Guidance</h2>", ""))
        self.reject(schema() + content.split('<div style')[0] + "</div></article>")
        self.reject(schema() + content.split('<div style')[0])

    def test_plain_article_keeps_text_and_discards_ads_and_siblings(self):
        content = f"""
          <article class="art-col-main article-content"><h1>A &amp; B announce new equipment for the factory</h1>
          <span class="article-metadata">A date</span><div><p>{FIRST}</p>
          <p>Shares <a href="https://example.com/">and</a> bonds</p></div>
          <script>spam</script><aside><p>Other report</p></aside>
          <div class="ad-container"><p>Advertisement</p></div>
          <ul><li>{LAST}</li></ul><footer><p>Site links</p></footer></article>"""
        self.assertEqual(extract(content, TITLE, ""), FIRST.strip() + "\n\nShares and bonds\n\n" + LAST.strip())

    def test_structured_public_article_body_and_title(self):
        body = FIRST + "\n" + LAST
        self.assertEqual(extract(schema(articleBody=body), TITLE, FIRST), FIRST.strip() + "\n\n" + LAST.strip())
        self.reject(schema(headline="A different story", articleBody=body), "mismatch")
        self.reject(schema(description=body))
        self.reject(schema(articleBody=body, wordCount=5000))
        self.reject(schema(articleBody=body, isAccessibleForFree=False), "restricted")
        self.reject(schema(articleBody=body, hasPart=[{"isAccessibleForFree": "False"}]), "restricted")

    def test_do_not_pass_preview_or_gated_text_to_model(self):
        def story(body):
            return schema() + "<article><p>" + body + "</p></article>"
        self.reject(story(FIRST + "Subscribe to continue reading"), "restricted")
        self.reject(story(FIRST + " […]"))
        self.reject(story(FIRST), summary=FIRST)
        self.reject(story("Insufficient detail."))
        self.reject(story(FIRST) + '<link rel="next" href="/2">')
        self.reject(story(FIRST) + story(LAST))
        self.reject(schema(articleBody=FIRST + LAST) + story(FIRST))
        self.reject(schema() + "<article><p>" + FIRST)
