"""Podcast chapter parsing, normalization, transcript cue extraction, and RSS/JSON rendering."""
from __future__ import annotations

import hashlib
import html as htmlmod
import json
import math
import re
import xml.etree.ElementTree as ET
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from . import NET_XML_ERRORS, WS_RE, http_get, is_safe_public_url

PODCAST_NS = "https://podcastindex.org/namespace/1.0"
PSC_NS = "http://podlove.org/simple-chapters"
CHAPTERS_DIR_NAME = "chapters"
CHAPTERS_JSON_MIME = "application/json+chapters"
CHAPTERS_JSON_VERSION = "1.2.0"

_BLOCK_TAG_RE = re.compile(r"(?i)<(?:br\s*/?|/(?:p|div|li|h[1-6]|tr|blockquote|section|article))>")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)

_TIME_TOKEN = r"\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?"
_LEADING_CHAPTER_RE = re.compile(
    rf"^\s*(?:[-*•·]\s*)?(?:\(|\[)?({_TIME_TOKEN})(?:\)|\])?\s*(?:[-–—:|]+\s*|\s+)(.+?)\s*$"
)
_TRAILING_CHAPTER_RE = re.compile(
    rf"^\s*(?:[-*•·]\s*)?(.+?)\s+(?:[-–—:|]\s*)?(?:\(|\[)({_TIME_TOKEN})(?:\)|\])\s*$"
)
_CLOCK_TIME_SUFFIX_RE = re.compile(r"^(?:a\.?m\.?|p\.?m\.?|utc|gmt|est|edt|cst|cdt|mst|mdt|pst|pdt|cet)\b", re.IGNORECASE)
_VTT_SRT_CUE_RE = re.compile(
    rf"^\s*({_TIME_TOKEN})\s*-->\s*({_TIME_TOKEN})(?:\s.*)?$"
)
_INLINE_TRANSCRIPT_TS_RE = re.compile(
    rf"^\s*(?:\(|\[)?({_TIME_TOKEN})(?:\)|\])?\s*(?:[-–—:|]\s*|\s+)(.+?)\s*$"
)
_TRANSCRIPT_MIME_PRIORITY = (
    ("text/vtt", ".vtt"),
    ("application/srt", ".srt"),
    ("application/x-subrip", ".srt"),
    ("text/srt", ".srt"),
    ("application/json", ".json"),
    ("application/transcript+json", ".json"),
    ("text/plain", ".txt"),
    ("text/html", ".html"),
)
_TIMESTAMPED_TRANSCRIPT_HINTS = ("vtt", "srt", "subrip", "json")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _tag_ns(tag: str) -> str:
    if tag.startswith("{") and "}" in tag:
        return tag[1 : tag.index("}")].lower()
    return ""


def parse_timestamp(value: Any) -> float | None:
    """Parse seconds or HH:MM:SS(.mmm) / MM:SS(.mmm) into non-negative seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval) or fval < 0:
            return None
        return int(fval) if fval.is_integer() else round(fval, 3)

    raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        fval = float(raw)
        if not math.isfinite(fval) or fval < 0:
            return None
        return int(fval) if fval.is_integer() else round(fval, 3)

    parts = raw.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        if len(parts) == 2:
            hours = 0
            minutes = int(parts[0])
            seconds = float(parts[1])
        else:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
    except ValueError:
        return None
    if hours < 0 or minutes < 0 or seconds < 0 or seconds >= 60:
        return None
    if len(parts) == 3 and minutes >= 60:
        return None
    total = hours * 3600 + minutes * 60 + seconds
    if not math.isfinite(total) or total < 0:
        return None
    return int(total) if float(total).is_integer() else round(total, 3)


def format_psc_time(seconds: float) -> str:
    """Format seconds as Podlove Simple Chapters NPT (HH:MM:SS or HH:MM:SS.mmm)."""
    total = max(0.0, float(seconds))
    whole = int(total)
    ms = round((total - whole) * 1000)
    if ms == 1000:
        whole += 1
        ms = 0
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    if ms > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_display_time(seconds: float) -> str:
    """Format seconds as compact show-notes timestamp (MM:SS or H:MM:SS)."""
    whole = max(0, round(float(seconds)))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def normalize_chapters(raw: Any, min_chapters: int = 1, max_chapters: int = 200) -> list[dict[str, Any]]:
    """Normalize chapters from Podcasting 2.0 JSON or a list of dicts into canonical format."""
    if isinstance(raw, dict):
        items = raw.get("chapters")
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    if not isinstance(items, list):
        return []

    parsed: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        ts_raw = None
        for key in ("startTime", "start_time", "start", "timestamp", "time"):
            if key in entry and entry[key] is not None:
                ts_raw = entry[key]
                break
        start = parse_timestamp(ts_raw)
        if start is None:
            continue
        title = WS_RE.sub(" ", str(entry.get("title") or "").strip())
        if not title:
            continue
        chapter: dict[str, Any] = {"startTime": start, "title": title[:200]}
        url = str(entry.get("url") or entry.get("href") or "").strip()
        if url and is_safe_public_url(url):
            chapter["url"] = url
        img = str(entry.get("img") or entry.get("image") or "").strip()
        if img and is_safe_public_url(img):
            chapter["img"] = img
        parsed.append(chapter)

    parsed.sort(key=lambda ch: ch["startTime"])
    deduped: list[dict[str, Any]] = []
    seen_starts: set[float] = set()
    for ch in parsed:
        key = float(ch["startTime"])
        if key in seen_starts:
            continue
        seen_starts.add(key)
        deduped.append(ch)
        if len(deduped) >= max_chapters:
            break

    return deduped if len(deduped) >= min_chapters else []


def extract_podcast_chapters_ref(entry: ET.Element) -> tuple[str, str] | None:
    """Extract <podcast:chapters url="..." type="..."/> from an RSS <item>."""
    for ch in entry:
        if _local_tag(ch.tag) != "chapters":
            continue
        url = (ch.attrib.get("url") or "").strip()
        if url and is_safe_public_url(url):
            ctype = (ch.attrib.get("type") or "").strip() or CHAPTERS_JSON_MIME
            return url, ctype
    return None


def extract_psc_chapters(entry: ET.Element) -> list[dict[str, Any]]:
    """Extract inline Podlove Simple Chapters (<psc:chapters>) from an RSS <item>."""
    for ch in entry:
        if _local_tag(ch.tag) != "chapters":
            continue
        ns = _tag_ns(ch.tag)
        children = [sub for sub in ch if _local_tag(sub.tag) == "chapter"]
        if not children and "podlove.org/simple-chapters" not in ns:
            continue
        raw_list: list[dict[str, Any]] = []
        for sub in children:
            raw_list.append({
                "start": sub.attrib.get("start"),
                "title": sub.attrib.get("title"),
                "href": sub.attrib.get("href"),
                "image": sub.attrib.get("image"),
            })
        normalized = normalize_chapters(raw_list, min_chapters=1)
        if normalized:
            return normalized
    return []


def _transcript_priority(url: str, mime_type: str) -> int:
    low_type = (mime_type or "").lower()
    low_url = (url or "").lower().split("?", 1)[0]
    for idx, (mime_hint, ext_hint) in enumerate(_TRANSCRIPT_MIME_PRIORITY):
        if mime_hint in low_type or low_url.endswith(ext_hint):
            return idx
    return len(_TRANSCRIPT_MIME_PRIORITY)


def is_timestamped_transcript_ref(url: str | None, mime_type: str | None = None) -> bool:
    """Return True if a transcript URL or MIME type likely contains cue timestamps."""
    low_type = (mime_type or "").lower()
    low_url = (url or "").lower().split("?", 1)[0]
    return any(h in low_type for h in _TIMESTAMPED_TRANSCRIPT_HINTS) or low_url.endswith((".vtt", ".srt", ".json"))


def extract_podcast_transcript_ref(entry: ET.Element) -> tuple[str, str] | None:
    """Extract best <podcast:transcript url="..." type="..."/> from an RSS <item>."""
    found: list[tuple[int, str, str]] = []
    for ch in entry:
        if _local_tag(ch.tag) != "transcript":
            continue
        url = (ch.attrib.get("url") or "").strip()
        if not url or not is_safe_public_url(url):
            continue
        ttype = (ch.attrib.get("type") or "").strip() or "text/plain"
        found.append((_transcript_priority(url, ttype), url, ttype))
    if not found:
        return None
    found.sort(key=lambda row: row[0])
    _, best_url, best_type = found[0]
    return best_url, best_type


def _html_to_lines(raw: str) -> list[str]:
    if not raw:
        return []
    no_scripts = _SCRIPT_STYLE_RE.sub("\n", raw)
    with_breaks = _BLOCK_TAG_RE.sub("\n", no_scripts)
    stripped = _TAG_STRIP_RE.sub(" ", with_breaks)
    unescaped = htmlmod.unescape(stripped)
    lines: list[str] = []
    for line in unescaped.splitlines():
        cleaned = WS_RE.sub(" ", line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def extract_show_notes_chapters(raw_html_or_text: str) -> list[dict[str, Any]]:
    """Extract chapter timestamps from episode show notes / description text."""
    lines = _html_to_lines(raw_html_or_text)
    if not lines:
        return []

    raw_hits: list[dict[str, Any]] = []
    for line in lines:
        ts_str = None
        title = None
        m = _LEADING_CHAPTER_RE.match(line)
        if m:
            ts_str, title = m.group(1), m.group(2)
        else:
            m2 = _TRAILING_CHAPTER_RE.match(line)
            if m2:
                title, ts_str = m2.group(1), m2.group(2)
        if not ts_str or not title:
            continue
        if _CLOCK_TIME_SUFFIX_RE.match(title):
            continue
        title = WS_RE.sub(" ", title).strip(" -–—:|•·")
        if len(title) < 2 or len(title) > 180 or not re.search(r"[A-Za-z0-9]", title):
            continue
        # Reject transcript dialogue lines or long paragraphs masquerading as chapters
        if len(title.split()) > 24:
            continue
        secs = parse_timestamp(ts_str)
        if secs is None:
            continue
        raw_hits.append({"startTime": secs, "title": title})

    if len(raw_hits) < 2:
        return []

    # Keep the longest monotonically increasing run to avoid stray unrelated timestamps
    best_run: list[dict[str, Any]] = []
    current_run: list[dict[str, Any]] = []
    for hit in raw_hits:
        if not current_run or hit["startTime"] > current_run[-1]["startTime"]:
            current_run.append(hit)
        else:
            if len(current_run) > len(best_run):
                best_run = current_run
            current_run = [hit]
    if len(current_run) > len(best_run):
        best_run = current_run

    return normalize_chapters(best_run, min_chapters=2)


def parse_transcript_cues(raw_text: str, mime_type: str = "") -> list[dict[str, Any]]:
    """Parse VTT, SRT, Podcasting 2.0 JSON, or inline-timestamped transcripts into cues."""
    text = (raw_text or "").lstrip("\ufeff").strip()
    if not text:
        return []

    low_mime = (mime_type or "").lower()
    if "json" in low_mime or text.startswith(("{", "[")):
        try:
            data = json.loads(text)
            rows = (
                data
                if isinstance(data, list)
                else (
                    data.get("segments")
                    or data.get("cues")
                    or data.get("utterances")
                    or data.get("transcript")
                    or []
                )
            )
            cues: list[dict[str, Any]] = []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    ts = parse_timestamp(
                        row.get("startTime")
                        if row.get("startTime") is not None
                        else row.get("start")
                        if row.get("start") is not None
                        else row.get("start_time")
                    )
                    body = WS_RE.sub(" ", str(row.get("body") or row.get("text") or "").strip())
                    if ts is not None and body:
                        speaker = WS_RE.sub(" ", str(row.get("speaker") or "").strip())
                        cues.append({"startTime": ts, "text": f"{speaker}: {body}" if speaker else body})
            if cues:
                return cues
        except ValueError:
            pass

    lines = text.splitlines()
    cues = []
    i = 0
    while i < len(lines):
        m = _VTT_SRT_CUE_RE.match(lines[i])
        if m:
            start = parse_timestamp(m.group(1))
            i += 1
            buf: list[str] = []
            while i < len(lines) and lines[i].strip():
                cleaned = WS_RE.sub(" ", _TAG_STRIP_RE.sub("", htmlmod.unescape(lines[i]))).strip()
                if cleaned:
                    buf.append(cleaned)
                i += 1
            if start is not None and buf:
                cues.append({"startTime": start, "text": " ".join(buf)})
        else:
            i += 1
    if cues:
        return cues

    # Fallback: inline [MM:SS] or (00:12:34) transcript lines
    inline_cues: list[dict[str, Any]] = []
    for line in lines:
        m = _INLINE_TRANSCRIPT_TS_RE.match(line)
        if not m:
            continue
        start = parse_timestamp(m.group(1))
        body = WS_RE.sub(" ", m.group(2)).strip()
        if start is not None and body:
            inline_cues.append({"startTime": start, "text": body})
    return inline_cues if len(inline_cues) >= 2 else []


def format_timestamped_transcript(
    cues: list[dict[str, Any]],
    max_chars: int = 100000,
    bucket_seconds: float = 30.0,
) -> str:
    """Compact timestamped transcript cues into readable [MM:SS] paragraphs for LLM curation."""
    if not cues:
        return ""
    blocks: list[str] = []
    bucket_start: float | None = None
    bucket_parts: list[str] = []

    def _flush() -> None:
        nonlocal bucket_start, bucket_parts
        if bucket_start is not None and bucket_parts:
            blocks.append(f"[{format_display_time(bucket_start)}] " + " ".join(bucket_parts))
        bucket_start = None
        bucket_parts = []

    for cue in cues:
        ts = parse_timestamp(cue.get("startTime"))
        body = WS_RE.sub(" ", str(cue.get("text") or "").strip())
        if ts is None or not body:
            continue
        if bucket_start is None:
            bucket_start = float(ts)
            bucket_parts = [body]
        elif (float(ts) - bucket_start) >= bucket_seconds:
            _flush()
            bucket_start = float(ts)
            bucket_parts = [body]
        else:
            bucket_parts.append(body)
    _flush()

    out = "\n".join(blocks)
    return out[:max_chars]


def fetch_chapters_json(url: str, timeout_s: int = 10) -> list[dict[str, Any]]:
    """Fetch and normalize a remote Podcasting 2.0 JSON chapters file."""
    if not url or not is_safe_public_url(url):
        return []
    try:
        status, _, raw_bytes, _ = http_get(url, timeout_s=timeout_s, max_bytes=300_000)
        if status != 200:
            return []
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        return normalize_chapters(payload, min_chapters=1)
    except (ValueError, *NET_XML_ERRORS):
        return []


def chapters_filename_for_item(item: dict[str, Any]) -> str:
    """Deterministic Podcasting 2.0 JSON chapters filename for a curated item."""
    key = str(item.get("canonical_url") or item.get("url") or item.get("media_url") or "")
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json"


def build_chapters_json_payload(chapters: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a Podcasting 2.0 JSON Chapters v1.2.0 document."""
    return {
        "version": CHAPTERS_JSON_VERSION,
        "chapters": normalize_chapters(chapters, min_chapters=1),
    }


def render_psc_chapters_xml(chapters: list[dict[str, Any]], indent: str = "      ") -> str:
    """Render inline Podlove Simple Chapters (<psc:chapters>) XML block."""
    norm = normalize_chapters(chapters, min_chapters=1)
    if not norm:
        return ""
    lines = [f'{indent}<psc:chapters version="1.2">']
    for ch in norm:
        attrs = [
            f"start={quoteattr(format_psc_time(ch['startTime']))}",
            f"title={quoteattr(ch['title'])}",
        ]
        if ch.get("url"):
            attrs.append(f"href={quoteattr(ch['url'])}")
        if ch.get("img"):
            attrs.append(f"image={quoteattr(ch['img'])}")
        lines.append(f"{indent}  <psc:chapter {' '.join(attrs)}/>")
    lines.append(f"{indent}</psc:chapters>")
    return "\n".join(lines)


def render_show_notes_chapters_html(chapters: list[dict[str, Any]]) -> str:
    """Render show-notes chapter list HTML for <content:encoded>."""
    norm = normalize_chapters(chapters, min_chapters=1)
    if not norm:
        return ""
    rows = "<br/>".join(
        f"{format_display_time(ch['startTime'])} {escape(ch['title'])}" for ch in norm
    )
    return f"<p><strong>Chapters:</strong><br/>{rows}</p>"


def render_show_notes_chapters_text(chapters: list[dict[str, Any]]) -> str:
    """Render plain-text show-notes chapter list for <description>."""
    norm = normalize_chapters(chapters, min_chapters=1)
    if not norm:
        return ""
    rows = "\n".join(f"{format_display_time(ch['startTime'])} {ch['title']}" for ch in norm)
    return f"Chapters:\n{rows}"


def resolve_item_chapters(item: dict[str, Any], allow_network: bool = False) -> dict[str, Any]:
    """Resolve effective chapters for an audio item, preserving host-authored chapters first.

    Priority:
    1. Original <podcast:chapters> URL from source RSS feed (plus optional inline mirror).
    2. Original inline chapters (<psc:chapters> or show-notes timestamps captured at ingest).
    3. Show-notes timestamps parsed from raw_description or text (e.g. Exa/Apify/hydrated).
    4. Curated chapters in spine.chapters (generated from timestamped transcript/show notes).
    """
    chapters_url = str(item.get("chapters_url") or "").strip()
    if chapters_url and not is_safe_public_url(chapters_url):
        chapters_url = ""
    chapters_type = str(item.get("chapters_type") or "").strip() or CHAPTERS_JSON_MIME

    original_chapters = normalize_chapters(item.get("chapters"), min_chapters=1)
    if chapters_url:
        if not original_chapters and allow_network:
            original_chapters = fetch_chapters_json(chapters_url)
        return {
            "chapters_url": chapters_url,
            "chapters_type": chapters_type,
            "chapters": original_chapters,
            "chapters_source": item.get("chapters_source") or "podcast_chapters_json",
        }

    if original_chapters:
        return {
            "chapters_url": None,
            "chapters_type": CHAPTERS_JSON_MIME,
            "chapters": original_chapters,
            "chapters_source": item.get("chapters_source") or "original",
        }

    raw_desc = str(item.get("raw_description") or "")
    show_notes = extract_show_notes_chapters(raw_desc) if raw_desc else []
    if not show_notes and item.get("text"):
        show_notes = extract_show_notes_chapters(str(item["text"]))
    if show_notes:
        return {
            "chapters_url": None,
            "chapters_type": CHAPTERS_JSON_MIME,
            "chapters": show_notes,
            "chapters_source": "show_notes",
        }

    spine = item.get("spine") or {}
    spine_chapters = normalize_chapters(spine.get("chapters"), min_chapters=2)
    if spine_chapters:
        return {
            "chapters_url": None,
            "chapters_type": CHAPTERS_JSON_MIME,
            "chapters": spine_chapters,
            "chapters_source": "spine",
        }

    return {
        "chapters_url": None,
        "chapters_type": CHAPTERS_JSON_MIME,
        "chapters": [],
        "chapters_source": None,
    }
