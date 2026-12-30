import json
import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from filtergeist import UTC
from filtergeist.chapters import (
    chapters_filename_for_item,
    extract_show_notes_chapters,
    format_timestamped_transcript,
    parse_transcript_cues,
    resolve_item_chapters,
)
from filtergeist.discovery import parse_feed_xml
from filtergeist.pool import ingest_flexible_records, prepare_pool
from filtergeist.render import build_issue_json, build_podcast_rss_xml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import deploy_feeds


class PodcastChaptersTests(unittest.TestCase):
    def test_parse_feed_xml_extracts_podcast_chapters_psc_show_notes_and_transcript(self) -> None:
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:podcast="https://podcastindex.org/namespace/1.0"
     xmlns:psc="http://podlove.org/simple-chapters">
  <channel>
    <title>Systems Pod</title>
    <item>
      <title>Episode With Podcast 2.0 Chapters</title>
      <link>https://pod.example.com/ep1</link>
      <pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
      <enclosure url="https://cdn.example.com/ep1.mp3" type="audio/mpeg" length="1000"/>
      <podcast:chapters url="https://cdn.example.com/ep1-chapters.json" type="application/json+chapters"/>
      <podcast:transcript url="https://cdn.example.com/ep1.txt" type="text/plain"/>
      <podcast:transcript url="https://cdn.example.com/ep1.vtt" type="text/vtt"/>
      <description>Episode summary without timestamps.</description>
    </item>
    <item>
      <title>Episode With Podlove Chapters</title>
      <link>https://pod.example.com/ep2</link>
      <pubDate>Wed, 02 Dec 2026 10:00:00 +0000</pubDate>
      <enclosure url="https://cdn.example.com/ep2.mp3" type="audio/mpeg" length="1000"/>
      <psc:chapters version="1.2">
        <psc:chapter start="00:00:00" title="Cold Open"/>
        <psc:chapter start="00:07:30" title="Pricing Outcomes" href="https://pod.example.com/pricing"/>
      </psc:chapters>
      <description>Episode summary.</description>
    </item>
    <item>
      <title>Episode With Show Notes Timestamps</title>
      <link>https://pod.example.com/ep3</link>
      <pubDate>Thu, 03 Dec 2026 10:00:00 +0000</pubDate>
      <enclosure url="https://cdn.example.com/ep3.mp3" type="audio/mpeg" length="1000"/>
      <content:encoded><![CDATA[
        <p>Great conversation on building internal factories.</p>
        <p>(00:00) Intro<br/>(05:15) Why hourly billing breaks<br/>(19:40) Company as code</p>
      ]]></content:encoded>
    </item>
  </channel>
</rss>"""
        cutoff = datetime(2026, 11, 1, tzinfo=UTC)
        items = parse_feed_xml(rss, {"name": "Systems Pod", "platform": "podcast"}, cutoff)
        self.assertEqual(len(items), 3)

        ep1, ep2, ep3 = items
        self.assertEqual(ep1["chapters_url"], "https://cdn.example.com/ep1-chapters.json")
        self.assertEqual(ep1["chapters_source"], "podcast_chapters_json")
        self.assertEqual(ep1["transcript_url"], "https://cdn.example.com/ep1.vtt")
        self.assertEqual(ep1["transcript_type"], "text/vtt")

        self.assertEqual(ep2["chapters_source"], "psc_chapters")
        self.assertEqual(len(ep2["chapters"]), 2)
        self.assertEqual(ep2["chapters"][1]["startTime"], 450)
        self.assertEqual(ep2["chapters"][1]["url"], "https://pod.example.com/pricing")

        self.assertEqual(ep3["chapters_source"], "show_notes")
        self.assertEqual(
            [(c["startTime"], c["title"]) for c in ep3["chapters"]],
            [(0, "Intro"), (315, "Why hourly billing breaks"), (1180, "Company as code")],
        )

    def test_show_notes_rejects_clock_times_and_supports_trailing_timestamps(self) -> None:
        clock_notes = "<p>10:00 am standup<br/>11:30 am customer sync</p>"
        self.assertEqual(extract_show_notes_chapters(clock_notes), [])

        trailing = "Intro (00:00)\nDeep dive into queues (04:20)\nWrap up (12:05)"
        chs = extract_show_notes_chapters(trailing)
        self.assertEqual(
            [(c["startTime"], c["title"]) for c in chs],
            [(0, "Intro"), (260, "Deep dive into queues"), (725, "Wrap up")],
        )

    def test_parse_transcript_cues_vtt_srt_and_json(self) -> None:
        vtt = """WEBVTT

00:00:00.000 --> 00:00:05.000
Welcome to the show.

00:00:35.000 --> 00:00:40.000
Let's talk about outcome-based pricing.
"""
        cues = parse_transcript_cues(vtt, "text/vtt")
        self.assertEqual(len(cues), 2)
        formatted = format_timestamped_transcript(cues, bucket_seconds=30.0)
        self.assertIn("[00:00] Welcome to the show.", formatted)
        self.assertIn("[00:35] Let's talk about outcome-based pricing.", formatted)

        srt = """1
00:00:01,000 --> 00:00:04,500
First line.

2
00:01:02,000 --> 00:01:06,000
Second line.
"""
        self.assertEqual(len(parse_transcript_cues(srt, "application/x-subrip")), 2)

        js = json.dumps({
            "segments": [
                {"startTime": 0, "speaker": "Host", "body": "Opening."},
                {"startTime": 90, "speaker": "Guest", "body": "Main point."},
            ]
        })
        jcues = parse_transcript_cues(js, "application/json")
        self.assertEqual(jcues[1]["text"], "Guest: Main point.")

    def test_original_chapters_take_precedence_over_spine_chapters(self) -> None:
        item = {
            "canonical_url": "https://pod.example.com/ep1",
            "chapters_url": "https://cdn.example.com/original-chapters.json",
            "chapters_type": "application/json+chapters",
            "spine": {
                "chapters": [
                    {"startTime": 0, "title": "Generated A"},
                    {"startTime": 120, "title": "Generated B"},
                ]
            },
        }
        resolved = resolve_item_chapters(item, allow_network=False)
        self.assertEqual(resolved["chapters_url"], "https://cdn.example.com/original-chapters.json")
        self.assertEqual(resolved["chapters_source"], "podcast_chapters_json")
        self.assertEqual(resolved["chapters"], [])

    def test_pool_preserves_transcript_url_and_chapter_metadata(self) -> None:
        rec = {
            "url": "https://pod.example.com/ep1",
            "title": "Episode One",
            "platform": "podcast",
            "media_url": "https://cdn.example.com/ep1.mp3",
            "transcript_url": "https://cdn.example.com/ep1.vtt",
            "transcript_type": "text/vtt",
            "chapters_url": "https://cdn.example.com/ep1-chapters.json",
            "chapters_source": "podcast_chapters_json",
            "text": "Substantive podcast transcript content. " * 40,
        }
        ingested = ingest_flexible_records([rec], default_lane="push_podcast")
        self.assertEqual(ingested[0]["transcript_url"], "https://cdn.example.com/ep1.vtt")
        self.assertEqual(ingested[0]["chapters_url"], "https://cdn.example.com/ep1-chapters.json")

        with TemporaryDirectory() as tmp:
            cfg = {"slug": "demo", "defaults": {"min_words_podcast": 50}}
            pool = prepare_pool(cfg, Path(tmp), [(ingested, "push_podcast")], no_http_hydrate=True)
            self.assertEqual(len(pool["passed"]), 1)
            passed = pool["passed"][0]
            self.assertEqual(passed["transcript_url"], "https://cdn.example.com/ep1.vtt")
            self.assertEqual(passed["chapters_url"], "https://cdn.example.com/ep1-chapters.json")

    def test_build_podcast_rss_and_deploy_stage_chapters(self) -> None:
        cfg = {
            "slug": "demo",
            "newsletter": "Demo Brief",
            "outputs": {
                "feed_metadata": {
                    "podcast_title": "Demo Listen Queue",
                    "link": "https://example.org",
                    "itunes_block": True,
                }
            },
        }
        items = [
            {
                "canonical_url": "https://pod.example.com/ep-generated?a=1&b=2",
                "title": "Generated Chapters Episode",
                "platform": "podcast",
                "media_url": "https://cdn.example.com/ep-gen.mp3",
                "media_type": "audio/mpeg",
                "transcript_url": "https://cdn.example.com/ep-gen.vtt",
                "transcript_type": "text/vtt",
                "published_at": "2026-12-10T10:00:00+00:00",
                "final_score": 8.9,
                "spine": {
                    "thesis": "Generated chapters work cleanly.",
                    "novelty_claim": "Listeners jump directly to sections.",
                    "chapters": [
                        {"startTime": 0, "title": "Intro"},
                        {"startTime": 310, "title": "Core Architecture"},
                    ],
                },
            },
            {
                "canonical_url": "https://pod.example.com/ep-original",
                "title": "Original Chapters Episode",
                "platform": "podcast",
                "media_url": "https://cdn.example.com/ep-orig.mp3",
                "media_type": "audio/mpeg",
                "chapters_url": "https://publisher.example.com/orig-chapters.json",
                "chapters_type": "application/json+chapters",
                "published_at": "2026-12-11T10:00:00+00:00",
                "final_score": 8.5,
                "spine": {"thesis": "Publisher chapters preserved."},
            },
            {
                "canonical_url": "https://pod.example.com/ep-plain",
                "title": "Audio Only No Timestamps",
                "platform": "podcast",
                "media_url": "https://cdn.example.com/ep-plain.mp3",
                "media_type": "audio/mpeg",
                "published_at": "2026-12-12T10:00:00+00:00",
                "final_score": 8.1,
                "spine": {"thesis": "No timestamps so no fabricated chapters."},
            },
        ]

        with TemporaryDirectory() as tmp:
            out_root = Path(tmp) / "out"
            stream_out = out_root / "demo"
            chapters_dir = stream_out / "chapters"
            xml = build_podcast_rss_xml(cfg, items, allow_network=False, chapters_dir=chapters_dir)
            ET.fromstring(xml)

            # Inline PSC + show-notes timestamps for generated episode
            self.assertIn('<psc:chapter start="00:00:00" title="Intro"/>', xml)
            self.assertIn('<psc:chapter start="00:05:10" title="Core Architecture"/>', xml)
            self.assertIn("05:10 Core Architecture", xml)
            self.assertIn('<podcast:transcript url="https://cdn.example.com/ep-gen.vtt" type="text/vtt"/>', xml)
            # Original chapters URL preserved untouched
            self.assertIn(
                '<podcast:chapters url="https://publisher.example.com/orig-chapters.json" type="application/json+chapters"/>',
                xml,
            )

            # Static JSON chapters file written for generated episode only
            gen_fname = chapters_filename_for_item(items[0])
            gen_json_path = chapters_dir / gen_fname
            self.assertTrue(gen_json_path.is_file())
            ch_payload = json.loads(gen_json_path.read_text(encoding="utf-8"))
            self.assertEqual(ch_payload["version"], "1.2.0")
            self.assertEqual(len(ch_payload["chapters"]), 2)

            # Issue JSON exports resolved chapter metadata
            issue = build_issue_json(cfg, "2026-12-12", items, {}, [], "test-model")
            self.assertEqual(issue["selected"][0]["chapters_source"], "spine")
            self.assertEqual(issue["selected"][1]["chapters_url"], "https://publisher.example.com/orig-chapters.json")
            self.assertNotIn("chapters", issue["selected"][2])

            # Stage with deploy_feeds.py -> copies chapters/*.json, sets headers, injects hosted <podcast:chapters>
            (stream_out / "podcast_feed.xml").write_text(xml, encoding="utf-8")
            dist_dir = Path(tmp) / "dist"
            deploy_feeds.stage_dist("demo", dist_dir, "feeds.example.org", out_root=out_root)

            self.assertTrue((dist_dir / "chapters" / gen_fname).is_file())
            headers_txt = (dist_dir / "_headers").read_text(encoding="utf-8")
            self.assertIn("/chapters/*", headers_txt)
            self.assertIn("application/json+chapters", headers_txt)

            staged_xml = (dist_dir / "podcast_feed.xml").read_text(encoding="utf-8")
            ET.fromstring(staged_xml)
            self.assertIn(
                f'<podcast:chapters url="https://feeds.example.org/chapters/{gen_fname}" type="application/json+chapters"/>',
                staged_xml,
            )
            self.assertIn(
                '<podcast:chapters url="https://publisher.example.com/orig-chapters.json" type="application/json+chapters"/>',
                staged_xml,
            )


if __name__ == "__main__":
    unittest.main()
