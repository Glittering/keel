import unittest

from host.crawler import RateLimiter, extract


class CrawlerUnitTests(unittest.TestCase):
    def test_extract_title_description_text_links(self):
        html = (
            '<html><head><title> T </title><meta name="description" content="desc"></head>'
            '<body><p>Hello <a href="/next">next</a></p><script>x=1</script></body></html>'
        )
        parsed = extract(html, "http://example.test/start")
        self.assertEqual(parsed["title"], "T")
        self.assertEqual(parsed["description"], "desc")
        self.assertIn("Hello", parsed["text"])
        self.assertNotIn("x=1", parsed["text"])
        self.assertEqual(parsed["links"], ["http://example.test/next"])

    def test_rate_limiter_fake_clock(self):
        clock = [0.0]
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        limiter = RateLimiter(0.25, clock=lambda: clock[0], sleep=fake_sleep)
        limiter.wait()
        limiter.wait()
        limiter.wait()
        self.assertEqual(sleeps, [0.25, 0.25])


if __name__ == "__main__":
    unittest.main()
