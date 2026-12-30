import unittest
from datetime import datetime, timedelta

from filtergeist import UTC
from filtergeist.discovery import parse_feed_xml


class DiscoveryRssTests(unittest.TestCase):
    def test_enclosure_only_podcast_item_uses_media_url(self) -> None:
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Podcast</title>
    <item>
      <title>Episode One</title>
      <pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
      <enclosure url="https://cdn.example.com/ep1.mp3?utm_source=feed" type="audio/mpeg" length="12345"/>
      <description>Great episode about systems.</description>
    </item>
  </channel>
</rss>"""
        cutoff = datetime(2026, 11, 1, tzinfo=UTC)
        items = parse_feed_xml(rss, {"name": "Test Podcast", "platform": "podcast"}, cutoff)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["canonical_url"], "https://cdn.example.com/ep1.mp3")
        self.assertEqual(items[0]["media_url"], "https://cdn.example.com/ep1.mp3?utm_source=feed")

    def test_truncated_rss_recovers_complete_items(self) -> None:
        truncated_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Huge Podcast</title>
    <item>
      <title>Complete Episode</title>
      <link>https://example.com/ep1</link>
      <pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
      <description>Full description.</description>
    </item>
    <item>
      <title>Truncated Episode</title>
      <description>Cut off mid-stream"""
        cutoff = datetime.now(UTC) - timedelta(days=3650)
        items = parse_feed_xml(truncated_rss, {"name": "Huge Podcast"}, cutoff)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Complete Episode")


if __name__ == "__main__":
    unittest.main()
