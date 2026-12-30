#!/usr/bin/env python3
"""Build and deploy non-indexed RSS & Podcast feeds to Cloudflare Pages (+ optional R2 audio).

Idempotently:
1. Stages `dist/` with `feed.xml`, `podcast_feed.xml` (and any optional audio/feed files),
   `robots.txt` (Disallow: /), `_headers` (X-Robots-Tag: noindex, nofollow, noarchive, nosnippet
   + RSS Content-Type), and a minimal noindex `index.html`.
2. Ensures the Cloudflare Pages project exists.
3. Deploys via `wrangler pages deploy`.
4. Optionally syncs `clips/*.mp3` and `briefings/*.mp3` to a dedicated Cloudflare R2 bucket and
   rewrites feed enclosure URLs to the R2 custom domain.
5. Ensures the custom domain and DNS CNAME record exist in the Cloudflare DNS zone.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

REPO_ROOT = Path(__file__).resolve().parent.parent
PODCAST_NS = "https://podcastindex.org/namespace/1.0"
_ITEM_RE = re.compile(r"(<item\b[^>]*>)(.*?)(</item>)", re.DOTALL)
_LINK_RE = re.compile(r"<link>(.*?)</link>", re.DOTALL)


def cf_api(method: str, path: str, token: str, payload: dict | None = None) -> tuple[int, dict]:
    url = f"https://api.cloudflare.com/client/v4{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            parsed = {"raw": raw}
        return exc.code, parsed


def _norm_host(hostname: str) -> str:
    h = hostname.strip()
    for prefix in ("https://", "http://"):
        if h.lower().startswith(prefix):
            h = h[len(prefix) :]
            break
    return h.rstrip("/")


def _rewrite_audio_urls(xml_text: str, pages_hostname: str, audio_hostname: str | None) -> str:
    if not audio_hostname:
        return xml_text
    src_host = _norm_host(pages_hostname)
    dst_host = _norm_host(audio_hostname)
    for folder in ("clips", "briefings"):
        xml_text = xml_text.replace(
            f"https://{src_host}/{folder}/",
            f"https://{dst_host}/{folder}/",
        )
    return xml_text


def _ensure_hosted_chapter_links(
    xml_text: str,
    pages_hostname: str,
    chapter_files: set[str],
) -> str:
    """Ensure items with staged chapters/<id>.json files expose <podcast:chapters> on pages_hostname."""
    if not chapter_files:
        return xml_text
    host = _norm_host(pages_hostname)
    injected = False

    def _patch_item(match: re.Match[str]) -> str:
        nonlocal injected
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        if "<podcast:chapters" in body:
            return match.group(0)
        m_link = _LINK_RE.search(body)
        if not m_link:
            return match.group(0)
        item_url = html.unescape(m_link.group(1).strip())
        fname = f"{hashlib.sha256(item_url.encode('utf-8')).hexdigest()[:16]}.json"
        if fname not in chapter_files:
            return match.group(0)
        chapter_url = f"https://{host}/chapters/{fname}"
        tag = f'      <podcast:chapters url={quoteattr(chapter_url)} type="application/json+chapters"/>\n'
        injected = True
        return f"{open_tag}{body}{tag}    {close_tag}"

    updated = _ITEM_RE.sub(_patch_item, xml_text)
    if injected and "xmlns:podcast=" not in updated:
        updated = updated.replace("<rss ", f'<rss xmlns:podcast="{PODCAST_NS}" ', 1)
    if injected:
        ET.fromstring(updated)
    return updated


def stage_dist(
    stream: str,
    dist_dir: Path,
    hostname: str,
    audio_hostname: str | None = None,
    out_root: Path | None = None,
) -> None:
    out_dir = (out_root if out_root is not None else (REPO_ROOT / "out")) / stream
    if not out_dir.is_dir():
        raise FileNotFoundError(f"Stream output directory not found: {out_dir}")

    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    chapter_files: set[str] = set()
    chapters_src = out_dir / "chapters"
    if chapters_src.is_dir():
        chapters_dst = dist_dir / "chapters"
        chapters_dst.mkdir(parents=True, exist_ok=True)
        for ch_json in sorted(chapters_src.glob("*.json")):
            shutil.copy2(ch_json, chapters_dst / ch_json.name)
            chapter_files.add(ch_json.name)

    for fname in ("feed.xml", "podcast_feed.xml", "clips_feed.xml", "briefing_feed.xml"):
        src = out_dir / fname
        if src.is_file():
            content = src.read_text(encoding="utf-8")
            content = _rewrite_audio_urls(content, hostname, audio_hostname)
            if fname != "feed.xml":
                content = _ensure_hosted_chapter_links(content, hostname, chapter_files)
            (dist_dir / fname).write_text(content, encoding="utf-8")

    for logo in out_dir.glob("*.png"):
        shutil.copy2(logo, dist_dir / logo.name)

    if not audio_hostname:
        for folder in ("clips", "briefings"):
            src_dir = out_dir / folder
            if src_dir.is_dir():
                dst_dir = dist_dir / folder
                dst_dir.mkdir(parents=True, exist_ok=True)
                for mp3 in src_dir.glob("*.mp3"):
                    shutil.copy2(mp3, dst_dir / mp3.name)

    (dist_dir / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")

    headers = """/*
  X-Robots-Tag: noindex, nofollow, noarchive, nosnippet
  Cache-Control: public, max-age=300

/*.xml
  Content-Type: application/rss+xml; charset=utf-8
  X-Robots-Tag: noindex, nofollow, noarchive, nosnippet
  Cache-Control: public, max-age=300

/chapters/*
  Content-Type: application/json+chapters; charset=utf-8
  Access-Control-Allow-Origin: *
  X-Robots-Tag: noindex, nofollow, noarchive, nosnippet
  Cache-Control: public, max-age=3600

/*.mp3
  Content-Type: audio/mpeg
  X-Robots-Tag: noindex, nofollow, noarchive, nosnippet
  Cache-Control: public, max-age=86400
"""
    (dist_dir / "_headers").write_text(headers, encoding="utf-8")

    index_html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="robots" content="noindex, nofollow, noarchive, nosnippet">
  <title>Private Curated Feeds</title>
</head>
<body>
  <p>Private non-indexed RSS endpoints.</p>
</body>
</html>
"""
    (dist_dir / "index.html").write_text(index_html, encoding="utf-8")


def ensure_pages_project(account_id: str, project: str, token: str) -> None:
    status, _ = cf_api("GET", f"/accounts/{account_id}/pages/projects/{project}", token)
    if status == 200:
        return
    status, resp = cf_api(
        "POST",
        f"/accounts/{account_id}/pages/projects",
        token,
        {"name": project, "production_branch": "main"},
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed creating Pages project {project}: {status} {resp}")


def ensure_custom_domain(account_id: str, project: str, hostname: str, token: str) -> None:
    status, resp = cf_api("GET", f"/accounts/{account_id}/pages/projects/{project}/domains", token)
    if status == 200:
        existing = {d.get("name") for d in resp.get("result") or []}
        if hostname in existing:
            return
    status, resp = cf_api(
        "POST",
        f"/accounts/{account_id}/pages/projects/{project}/domains",
        token,
        {"name": hostname},
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed attaching domain {hostname}: {status} {resp}")


def ensure_cname(zone_id: str, hostname: str, target: str, token: str) -> None:
    q = urllib.parse.urlencode({"type": "CNAME", "name": hostname})
    status, resp = cf_api("GET", f"/zones/{zone_id}/dns_records?{q}", token)
    if status != 200:
        raise RuntimeError(f"Failed listing DNS records: {status} {resp}")
    records = resp.get("result") or []
    payload = {"type": "CNAME", "name": hostname, "content": target, "proxied": True, "ttl": 1}
    if records:
        rec_id = records[0]["id"]
        if records[0].get("content") == target and records[0].get("proxied") is True:
            return
        status, resp = cf_api("PUT", f"/zones/{zone_id}/dns_records/{rec_id}", token, payload)
    else:
        status, resp = cf_api("POST", f"/zones/{zone_id}/dns_records", token, payload)
    if status not in (200, 201):
        raise RuntimeError(f"Failed ensuring CNAME {hostname} -> {target}: {status} {resp}")


def ensure_r2_bucket(account_id: str, bucket: str, token: str) -> None:
    status, _ = cf_api("GET", f"/accounts/{account_id}/r2/buckets/{bucket}", token)
    if status == 200:
        return
    status, resp = cf_api(
        "POST",
        f"/accounts/{account_id}/r2/buckets",
        token,
        {"name": bucket},
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed creating R2 bucket {bucket}: {status} {resp}")


def ensure_r2_custom_domain(account_id: str, bucket: str, hostname: str, zone_id: str, token: str) -> None:
    status, resp = cf_api("GET", f"/accounts/{account_id}/r2/buckets/{bucket}/domains/custom", token)
    if status == 200:
        existing = {d.get("domain") for d in (resp.get("result") or {}).get("domains") or []}
        if hostname in existing:
            return
    status, resp = cf_api(
        "POST",
        f"/accounts/{account_id}/r2/buckets/{bucket}/domains/custom",
        token,
        {"domain": hostname, "enabled": True, "zoneId": zone_id},
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed attaching R2 custom domain {hostname}: {status} {resp}")


def list_r2_objects(account_id: str, bucket: str, token: str) -> dict[str, int]:
    objects: dict[str, int] = {}
    cursor: str | None = None
    while True:
        params = {"per_page": "1000"}
        if cursor:
            params["cursor"] = cursor
        q = urllib.parse.urlencode(params)
        status, resp = cf_api("GET", f"/accounts/{account_id}/r2/buckets/{bucket}/objects?{q}", token)
        if status != 200:
            raise RuntimeError(f"Failed listing R2 objects in {bucket}: {status} {resp}")
        for obj in resp.get("result") or []:
            key = obj.get("key")
            if key:
                objects[key] = int(obj.get("size") or 0)
        info = resp.get("result_info") or {}
        if not info.get("is_truncated"):
            break
        cursor = info.get("cursor")
        if not cursor:
            break
    return objects


def sync_audio_to_r2(stream: str, account_id: str, bucket: str, token: str) -> int:
    out_dir = REPO_ROOT / "out" / stream
    uploads: list[tuple[Path, str]] = []
    for folder in ("clips", "briefings"):
        src_dir = out_dir / folder
        if src_dir.is_dir():
            for mp3 in sorted(src_dir.glob("*.mp3")):
                uploads.append((mp3, f"{folder}/{mp3.name}"))

    existing = list_r2_objects(account_id, bucket, token) if uploads else {}
    uploaded = 0
    for mp3, key in uploads:
        if existing.get(key) == mp3.stat().st_size:
            continue
        subprocess.run(
            [
                "wrangler",
                "r2",
                "object",
                "put",
                f"{bucket}/{key}",
                "--file",
                str(mp3),
                "--content-type",
                "audio/mpeg",
                "--cache-control",
                "public, max-age=86400",
                "--remote",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        uploaded += 1
    print(f"[deploy] R2 audio sync ({bucket}): {uploaded} uploaded, {len(uploads) - uploaded} already present")
    return uploaded


def main() -> int:
    ap = argparse.ArgumentParser(description="Deploy non-indexed RSS & Podcast feeds to Cloudflare Pages")
    ap.add_argument("--stream", required=True, help="Stream slug under out/<stream>/")
    ap.add_argument("--project", help="Cloudflare Pages project name (defaults to <stream>-feeds)")
    ap.add_argument("--hostname", required=True, help="Public hostname for the Pages feed endpoint")
    ap.add_argument("--r2-bucket", help="Optional R2 bucket name for audio enclosures")
    ap.add_argument("--audio-hostname", help="Optional R2 custom domain for audio enclosures")
    ap.add_argument("--dist", default=str(REPO_ROOT / "dist"))
    ap.add_argument("--stage-only", action="store_true")
    args = ap.parse_args()

    project = args.project or f"{args.stream}-feeds"
    pages_hostname = _norm_host(args.hostname)
    audio_hostname = _norm_host(args.audio_hostname) if args.audio_hostname else None
    dist_dir = Path(args.dist)
    stage_dist(args.stream, dist_dir, pages_hostname, audio_hostname=audio_hostname)
    print(f"[deploy] staged {dist_dir} ({', '.join(p.name for p in sorted(dist_dir.iterdir()))})")

    if args.stage_only:
        return 0

    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    account_id = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    zone_id = (os.environ.get("CLOUDFLARE_ZONE_ID") or "").strip()
    if not (token and account_id and zone_id):
        raise RuntimeError("CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, and CLOUDFLARE_ZONE_ID are required.")

    if audio_hostname:
        r2_bucket = args.r2_bucket or f"{args.stream}-audio"
        ensure_r2_bucket(account_id, r2_bucket, token)
        ensure_r2_custom_domain(account_id, r2_bucket, audio_hostname, zone_id, token)
        sync_audio_to_r2(args.stream, account_id, r2_bucket, token)

    ensure_pages_project(account_id, project, token)
    subprocess.run(
        [
            "wrangler",
            "pages",
            "deploy",
            str(dist_dir),
            "--project-name",
            project,
            "--branch",
            "main",
            "--commit-dirty=true",
        ],
        check=True,
    )
    ensure_custom_domain(account_id, project, pages_hostname, token)
    ensure_cname(zone_id, pages_hostname, f"{project}.pages.dev", token)
    print(f"[deploy] live RSS:     https://{pages_hostname}/feed.xml")
    print(f"[deploy] live Podcast: https://{pages_hostname}/podcast_feed.xml")
    if audio_hostname:
        print(f"[deploy] live Audio:   https://{audio_hostname}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
