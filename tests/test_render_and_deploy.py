import unittest

from filtergeist.render import build_podcast_rss_xml, build_text_rss_xml


class RenderFeedsTests(unittest.TestCase):
    def test_text_rss_renders_image_url(self) -> None:
        cfg = {
            "slug": "demo",
            "newsletter": "Demo Brief",
            "outputs": {
                "feed_metadata": {
                    "title": "Demo Brief",
                    "link": "https://feeds.example.org",
                    "image_url": "https://feeds.example.org/logo.png",
                }
            },
        }
        xml = build_text_rss_xml(cfg, [], allow_network=False)
        self.assertIn("<image><url>https://feeds.example.org/logo.png</url>", xml)

    def test_podcast_rss_renders_itunes_block_and_artwork(self) -> None:
        cfg = {
            "slug": "demo",
            "newsletter": "Demo Brief",
            "outputs": {
                "feed_metadata": {
                    "podcast_title": "Demo Listen Queue",
                    "link": "https://feeds.example.org",
                    "itunes_block": True,
                    "podcast_image_url": "https://feeds.example.org/podcast.png",
                }
            },
        }
        xml = build_podcast_rss_xml(cfg, [], allow_network=False)
        self.assertIn("<itunes:block>Yes</itunes:block>", xml)
        self.assertIn('<itunes:image href="https://feeds.example.org/podcast.png"/>', xml)


if __name__ == "__main__":
    unittest.main()
