"""Zero-dependency local MCP server (stdio + Streamable HTTP) for Filtergeist.

Exposes stream/feed lifecycle, source & podcast management, RSS validation,
editorial filters, What-If re-scoring, Exa search planning, and (when present)
Jev pre-screen prompt configuration over standard MCP JSON-RPC 2.0.
"""
from __future__ import annotations

import copy
import hmac
import json
import os
import re
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO

from . import (
    DEFAULT_STREAM,
    REPO_ROOT,
    STREAMS_DIR,
    canonical_url,
    is_safe_public_url,
    list_streams,
    load_stream,
    out_dir_for,
    save_stream,
    stream_path,
    validate_slug,
)
from .discovery import build_search_plan, poll_feeds, test_single_feed
from .pool import load_cycle, prior_banlists, resolve_cycle_start
from .scoring import load_recent_memory, run_what_if

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
JEV_FILENAME_RE = re.compile(r"^jev-[a-z0-9_-]+\.json$", re.IGNORECASE)


def deep_merge(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(target) if isinstance(target, dict) else {}
    if not isinstance(patch, dict):
        return out
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _norm_url_key(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _add_unique_strings(existing: list[str] | None, to_add: list[str] | None) -> list[str]:
    out = list(existing or [])
    seen = {str(x).strip().lower() for x in out}
    for item in to_add or []:
        clean = str(item or "").strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
    return out


def _remove_strings(existing: list[str] | None, to_remove: list[str] | None) -> list[str]:
    drop = {str(x or "").strip().lower() for x in (to_remove or []) if str(x or "").strip()}
    return [x for x in (existing or []) if str(x or "").strip().lower() not in drop]


def _validate_stream_config(cfg: dict[str, Any]) -> None:
    validate_slug(str(cfg.get("slug") or ""))
    regex = cfg.get("prefilter_reject_regex")
    if regex:
        try:
            re.compile(str(regex), re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid prefilter_reject_regex: {exc}") from exc
    sel = cfg.get("selection") or {}
    if "total_items" in sel:
        total = int(sel["total_items"])
        if total < 1:
            raise ValueError("selection.total_items must be >= 1")
    if "min_final_score" in sel:
        score = float(sel["min_final_score"])
        if score < 0 or score > 10:
            raise ValueError("selection.min_final_score must be between 0 and 10")
    weights = (cfg.get("scoring") or {}).get("axes_weights")
    if isinstance(weights, dict):
        for axis, val in weights.items():
            if float(val) < 0:
                raise ValueError(f"scoring.axes_weights.{axis} must be >= 0")


def _summarize_stream(cfg: dict[str, Any]) -> dict[str, Any]:
    sources = [s for s in (cfg.get("content_sources") or []) if isinstance(s, dict)]
    enabled = [s for s in sources if s.get("enabled", True)]
    podcasts = [s for s in enabled if s.get("platform") == "podcast"]
    return {
        "slug": cfg.get("slug"),
        "newsletter": cfg.get("newsletter") or cfg.get("slug"),
        "owner": cfg.get("owner") or "",
        "owner_site": cfg.get("owner_site") or "",
        "description": cfg.get("description") or "",
        "jev_config": cfg.get("jev_config"),
        "sources_total": len(sources),
        "sources_enabled": len(enabled),
        "podcasts_enabled": len(podcasts),
        "podcast_xml_enabled": bool(((cfg.get("outputs") or {}).get("formats") or {}).get("podcast_xml")),
        "podcast_discovery_enabled": bool((cfg.get("podcast_discovery") or {}).get("enabled")),
        "categories": list((cfg.get("categories") or {}).keys()),
        "apify_enabled": bool((cfg.get("apify") or {}).get("enabled")),
    }


def _clean_stream_template(slug: str, args: dict[str, Any]) -> dict[str, Any]:
    newsletter = str(args.get("newsletter") or slug.replace("-", " ")).strip()
    owner = str(args.get("owner") or "").strip()
    owner_site = str(args.get("owner_site") or "").strip()
    description = str(args.get("description") or "").strip()
    enable_podcast = args.get("enable_podcast", True) is not False
    podcast_title = str(args.get("podcast_title") or f"{newsletter} — Listen Queue").strip()
    return {
        "slug": slug,
        "newsletter": newsletter,
        "owner": owner,
        "owner_site": owner_site,
        "description": description,
        "jev_config": args.get("jev_config"),
        "defaults": {
            "lookback_days": 14,
            "owned_source_lookback_days": 120,
            "max_fetch": 120,
            "max_spines": 20,
            "min_words_article": 250,
            "min_words_podcast": 100,
            "min_words_shortform": 35,
            "max_text_chars_article": 12000,
            "max_text_chars_podcast": 100000,
            "recency_half_life_days": 10,
            "default_exa_mode": "standard",
            "default_exa_effort": "low",
            "exploration_probe_rate": 0.1,
        },
        "outputs": {
            "formats": {
                "markdown": True,
                "review_markdown": True,
                "text_xml": True,
                "podcast_xml": enable_podcast,
                "json": True,
            },
            "feed_metadata": {
                "title": f"{newsletter} — Curated Feed",
                "podcast_title": podcast_title,
                "link": owner_site,
                "description": description,
                "author": owner,
                "language": "en-us",
                "resolve_enclosures": True,
                "itunes_block": True,
            },
        },
        "selection": {
            "mode": "running_guide",
            "total_items": 10,
            "max_per_domain": 2,
            "max_per_author": 2,
            "require_author": False,
            "min_final_score": 6.0,
            "backfill_relax_delta": 0.8,
        },
        "scoring": {
            "axes_weights": {
                "audience_fit": 0.4,
                "operator_utility": 0.3,
                "evidence_anchoring": 0.15,
                "reframe_sharp_thesis": 0.15,
                "voice_risk": 0,
            },
            "slop_penalties": {"clean": 0, "borderline": 0.8, "slop": 2.2},
            "trusted_source_min_audience_fit": 3,
            "trusted_source_max_boost": 0.5,
            "diversity": {
                "enabled": True,
                "new_domain_bonus": 0.25,
                "last_cycle_domain_penalty": 0.35,
                "last_cycle_author_penalty": 0.35,
                "similarity_threshold": 0.45,
                "similarity_penalty": 1.0,
            },
        },
        "audience": {
            "profile": "",
            "core_thesis": "",
            "pillars": [],
            "positive_signals": [],
            "reject_signals": [],
            "triage_min_relevance": 3,
        },
        "categories": {},
        "podcast_discovery": {
            "enabled": enable_podcast,
            "results_per_query": 5,
            "include_domains": ["exa.ai/library/podcast"],
            "queries": [],
        },
        "content_sources": [],
        "apify": {"enabled": False, "max_usd_per_run": 1.0, "timeout_s": 120, "actors": {}, "sources": []},
        "query_site_allowlist": [],
        "trusted_sources": [],
        "focus_topics": [],
        "hype_topics": [],
        "publisher_penalties": {
            "enabled": True,
            "saas": 0.8,
            "agency": 0.6,
            "general": 0.0,
            "waive_banger_score_10": 9.0,
            "exempt_domains": [],
        },
        "must_include": [],
        "focus_anchors": [],
        "deny_domains": [],
        "topic_deny_terms": [],
        "prefilter_reject_regex": r"\b(job board|we're hiring|apply now|sponsored post)\b",
    }


def _build_tool_definitions(default_stream: str, include_jev: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "list_streams",
            "description": "List all configured Filtergeist streams/feeds with source and podcast counts.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "get_stream",
            "description": "Read a stream configuration (default section='summary' keeps responses concise).",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "default": default_stream},
                    "section": {
                        "type": "string",
                        "enum": [
                            "summary",
                            "defaults",
                            "outputs",
                            "selection",
                            "scoring",
                            "audience",
                            "categories",
                            "podcast_discovery",
                            "content_sources",
                            "filters",
                            "apify",
                            "full",
                        ],
                        "default": "summary",
                    },
                },
            },
        },
        {
            "name": "create_stream",
            "description": "Create a new curated feed and/or podcast stream JSON config in streams/<slug>.json.",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug", "newsletter"],
                "properties": {
                    "slug": {"type": "string"},
                    "newsletter": {"type": "string"},
                    "owner": {"type": "string"},
                    "owner_site": {"type": "string"},
                    "description": {"type": "string"},
                    "template_slug": {"type": "string"},
                    "clone_sources": {"type": "boolean", "default": False},
                    "enable_podcast": {"type": "boolean", "default": True},
                    "podcast_title": {"type": "string"},
                    "jev_config": {"type": "string"},
                    "overrides": {"type": "object"},
                },
            },
        },
        {
            "name": "update_stream_params",
            "description": "Deep-merge parameter updates into a stream config (defaults, selection, scoring, audience, categories, outputs, podcast_discovery, etc.).",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug", "patch"],
                "properties": {
                    "slug": {"type": "string"},
                    "patch": {"type": "object"},
                    "dry_run": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "delete_stream",
            "description": "Delete a stream JSON config from streams/. Requires confirm=true.",
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug", "confirm"],
                "properties": {
                    "slug": {"type": "string"},
                    "confirm": {"type": "boolean"},
                },
            },
        },
        {
            "name": "list_sources",
            "description": "List RSS blogs and podcast sources configured on a stream.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "default": default_stream},
                    "platform": {"type": "string", "enum": ["all", "article", "podcast", "rss"], "default": "all"},
                    "enabled_only": {"type": "boolean", "default": False},
                    "search": {"type": "string"},
                },
            },
        },
        {
            "name": "upsert_source",
            "description": "Add or update an RSS feed or podcast source on a stream. Optionally live-test the feed with validate_feed=true.",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            "inputSchema": {
                "type": "object",
                "required": ["slug", "name", "url"],
                "properties": {
                    "slug": {"type": "string"},
                    "name": {"type": "string"},
                    "url": {"type": "string"},
                    "platform": {"type": "string", "enum": ["article", "podcast", "rss"]},
                    "domain": {"type": "string"},
                    "enabled": {"type": "boolean", "default": True},
                    "max_entries": {"type": "integer", "default": 10},
                    "trusted_source": {"type": "boolean"},
                    "owned_source": {"type": "boolean"},
                    "age_limit_days": {"type": "integer"},
                    "lane": {"type": "string"},
                    "category_hints": {"type": "array", "items": {"type": "string"}},
                    "exa_query_hint": {"type": "string"},
                    "validate_feed": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "remove_source",
            "description": "Remove a source (blog or podcast) from a stream by url or name.",
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug"],
                "properties": {
                    "slug": {"type": "string"},
                    "url": {"type": "string"},
                    "name": {"type": "string"},
                },
            },
        },
        {
            "name": "test_feed",
            "description": "Live-test an RSS/Atom/podcast URL for reachability, XML validity, recent items, and sample titles.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            "inputSchema": {
                "type": "object",
                "required": ["url"],
                "properties": {
                    "url": {"type": "string"},
                    "lookback_days": {"type": "integer", "default": 30},
                },
            },
        },
        {
            "name": "update_podcast_settings",
            "description": "Configure podcast discovery queries/domains and podcast RSS feed metadata for a stream.",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug"],
                "properties": {
                    "slug": {"type": "string"},
                    "discovery_enabled": {"type": "boolean"},
                    "results_per_query": {"type": "integer"},
                    "include_domains": {"type": "array", "items": {"type": "string"}},
                    "queries": {"type": "array", "items": {"type": "string"}},
                    "add_queries": {"type": "array", "items": {"type": "string"}},
                    "remove_queries": {"type": "array", "items": {"type": "string"}},
                    "podcast_xml_enabled": {"type": "boolean"},
                    "podcast_title": {"type": "string"},
                    "itunes_block": {"type": "boolean"},
                    "resolve_enclosures": {"type": "boolean"},
                    "podcast_image_url": {"type": "string"},
                    "clips_image_url": {"type": "string"},
                },
            },
        },
        {
            "name": "manage_filters",
            "description": "Manage focus_topics, hype_topics, trusted_sources, deny_domains, topic_deny_terms, focus_anchors, must_include pins, and prefilter_reject_regex.",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "required": ["slug", "operation"],
                "properties": {
                    "slug": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": [
                            "upsert_focus_topic",
                            "remove_focus_topic",
                            "upsert_hype_topic",
                            "remove_hype_topic",
                            "upsert_trusted_source",
                            "remove_trusted_source",
                            "add_deny_domains",
                            "remove_deny_domains",
                            "add_topic_deny_terms",
                            "remove_topic_deny_terms",
                            "add_focus_anchors",
                            "remove_focus_anchors",
                            "pin_url",
                            "unpin_url",
                            "set_prefilter_regex",
                        ],
                    },
                    "topic": {"type": "object"},
                    "key": {"type": "string"},
                    "host": {"type": "string"},
                    "label": {"type": "string"},
                    "boost": {"type": "number"},
                    "values": {"type": "array", "items": {"type": "string"}},
                    "pin": {"type": "object"},
                    "url": {"type": "string"},
                    "regex": {"type": "string"},
                },
            },
        },
        {
            "name": "run_what_if",
            "description": "Re-score a saved local cycle against the stream config (plus optional hypothetical patch) with zero network.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "default": default_stream},
                    "cycle": {"type": "string", "description": "Optional cycle date YYYY-MM-DD (defaults to latest)."},
                    "patch": {"type": "object", "description": "Optional hypothetical stream overrides to test before saving."},
                },
            },
        },
        {
            "name": "poll_preview",
            "description": "Live-poll a stream's active RSS and podcast feeds and return stats plus recent candidates.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "default": default_stream},
                    "lookback_days": {"type": "integer"},
                },
            },
        },
        {
            "name": "build_search_plan",
            "description": "Generate the Exa discovery search plan for a stream and cycle.",
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "default": default_stream},
                    "mode": {"type": "string", "enum": ["standard", "deep"]},
                    "effort": {"type": "string", "enum": ["minimal", "low", "medium", "high"]},
                    "lookback_days": {"type": "integer"},
                    "cycle": {"type": "string"},
                },
            },
        },
    ]

    if include_jev:
        tools.extend([
            {
                "name": "list_jev_configs",
                "description": "List local Jev pre-screen config files (config/jev-*.json) and referencing streams.",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "get_jev_config",
                "description": "Read a local Jev pre-screen config (gate_policy, passage_preamble, questions) by stream slug or config_path.",
                "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string", "default": default_stream},
                        "config_path": {"type": "string"},
                        "section": {
                            "type": "string",
                            "enum": ["summary", "gate_policy", "passage_preamble", "questions", "full"],
                            "default": "summary",
                        },
                    },
                },
            },
            {
                "name": "update_jev_config",
                "description": "Deep-merge updates into a local Jev pre-screen config (config/jev-*.json).",
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
                "inputSchema": {
                    "type": "object",
                    "required": ["patch"],
                    "properties": {
                        "slug": {"type": "string"},
                        "config_path": {"type": "string"},
                        "patch": {"type": "object"},
                        "dry_run": {"type": "boolean", "default": False},
                    },
                },
            },
        ])
    return tools


class FiltergeistMcpServer:
    """Stateless JSON-RPC 2.0 MCP server for managing local Filtergeist streams and filters."""

    def __init__(
        self,
        *,
        streams_dir: Path = STREAMS_DIR,
        out_root: Path | None = None,
        config_dir: Path | None = None,
        enable_jev_configs: bool | None = None,
        default_stream: str = DEFAULT_STREAM,
    ) -> None:
        self.streams_dir = Path(streams_dir)
        self.out_root = Path(out_root) if out_root is not None else (REPO_ROOT / "out")
        self.config_dir = Path(config_dir) if config_dir is not None else (REPO_ROOT / "config")
        if enable_jev_configs is None:
            enable_jev_configs = self.config_dir.is_dir()
        self.enable_jev_configs = bool(enable_jev_configs)
        self.default_stream = default_stream
        self.tools = _build_tool_definitions(default_stream, self.enable_jev_configs)

    def _resolve_jev_file(self, args: dict[str, Any]) -> tuple[str, Path]:
        raw = args.get("config_path")
        if not raw:
            cfg = load_stream(str(args.get("slug") or self.default_stream), self.streams_dir)
            raw = cfg.get("jev_config")
            if not raw:
                raise ValueError(f"Stream '{cfg['slug']}' has no jev_config set; pass config_path explicitly.")
        clean = str(raw).strip().lstrip("/")
        name = Path(clean).name
        if clean not in {name, f"config/{name}"} or not JEV_FILENAME_RE.match(name) or ".." in clean:
            raise ValueError(f"Invalid Jev config path '{raw}'. Must match config/jev-<name>.json")
        target = (self.config_dir / name).resolve()
        if target.parent != self.config_dir.resolve():
            raise ValueError(f"Invalid Jev config path '{raw}'")
        return f"config/{name}", target

    def call_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = args if isinstance(args, dict) else {}

        if name == "list_streams":
            streams = []
            for meta in list_streams(self.streams_dir):
                cfg = load_stream(meta["slug"], self.streams_dir)
                streams.append(_summarize_stream(cfg))
            return {"count": len(streams), "streams": streams}

        if name == "get_stream":
            cfg = load_stream(str(a.get("slug") or self.default_stream), self.streams_dir)
            section = str(a.get("section") or "summary")
            if section == "full":
                return {"slug": cfg["slug"], "stream": cfg}
            if section == "summary":
                return {
                    "summary": _summarize_stream(cfg),
                    "defaults": cfg.get("defaults") or {},
                    "selection": cfg.get("selection") or {},
                    "scoring": cfg.get("scoring") or {},
                    "outputs": cfg.get("outputs") or {},
                    "podcast_discovery": cfg.get("podcast_discovery") or {},
                    "filters_counts": {
                        "focus_topics": len(cfg.get("focus_topics") or []),
                        "hype_topics": len(cfg.get("hype_topics") or []),
                        "trusted_sources": len(cfg.get("trusted_sources") or []),
                        "deny_domains": len(cfg.get("deny_domains") or []),
                        "topic_deny_terms": len(cfg.get("topic_deny_terms") or []),
                        "focus_anchors": len(cfg.get("focus_anchors") or []),
                        "must_include": len(cfg.get("must_include") or []),
                    },
                }
            if section == "filters":
                return {
                    "slug": cfg["slug"],
                    "focus_topics": cfg.get("focus_topics") or [],
                    "hype_topics": cfg.get("hype_topics") or [],
                    "trusted_sources": cfg.get("trusted_sources") or [],
                    "publisher_penalties": cfg.get("publisher_penalties") or {},
                    "deny_domains": cfg.get("deny_domains") or [],
                    "topic_deny_terms": cfg.get("topic_deny_terms") or [],
                    "focus_anchors": cfg.get("focus_anchors") or [],
                    "must_include": cfg.get("must_include") or [],
                    "prefilter_reject_regex": cfg.get("prefilter_reject_regex") or "",
                }
            return {"slug": cfg["slug"], "section": section, "data": cfg.get(section)}

        if name == "create_stream":
            slug = validate_slug(str(a.get("slug") or ""))
            target = stream_path(slug, self.streams_dir)
            if target.is_file():
                raise ValueError(f"Stream '{slug}' already exists")
            if a.get("template_slug"):
                cfg = copy.deepcopy(load_stream(str(a["template_slug"]), self.streams_dir))
                cfg["slug"] = slug
                cfg["newsletter"] = str(a.get("newsletter") or slug.replace("-", " ")).strip()
                if "owner" in a:
                    cfg["owner"] = str(a["owner"] or "").strip()
                if "owner_site" in a:
                    cfg["owner_site"] = str(a["owner_site"] or "").strip()
                if "description" in a:
                    cfg["description"] = str(a["description"] or "").strip()
                cfg["must_include"] = []
                if not a.get("clone_sources"):
                    cfg["content_sources"] = []
                if "jev_config" in a:
                    cfg["jev_config"] = a["jev_config"]
                if "enable_podcast" in a:
                    cfg.setdefault("outputs", {}).setdefault("formats", {})["podcast_xml"] = bool(a["enable_podcast"])
                    cfg.setdefault("podcast_discovery", {})["enabled"] = bool(a["enable_podcast"])
                if a.get("podcast_title"):
                    cfg.setdefault("outputs", {}).setdefault("feed_metadata", {})["podcast_title"] = str(a["podcast_title"]).strip()
            else:
                cfg = _clean_stream_template(slug, a)

            if isinstance(a.get("overrides"), dict):
                cfg = deep_merge(cfg, a["overrides"])
                cfg["slug"] = slug
            _validate_stream_config(cfg)
            saved_path = save_stream(cfg, self.streams_dir)
            return {"ok": True, "path": str(saved_path), "summary": _summarize_stream(cfg)}

        if name == "update_stream_params":
            patch = a.get("patch")
            if not isinstance(patch, dict):
                raise ValueError("patch must be a JSON object")
            cfg = load_stream(str(a.get("slug") or ""), self.streams_dir)
            slug = cfg["slug"]
            next_cfg = deep_merge(cfg, patch)
            next_cfg["slug"] = slug
            _validate_stream_config(next_cfg)
            if a.get("dry_run"):
                return {"ok": True, "dry_run": True, "slug": slug, "patched_keys": list(patch.keys()), "summary": _summarize_stream(next_cfg)}
            saved_path = save_stream(next_cfg, self.streams_dir)
            return {"ok": True, "slug": slug, "path": str(saved_path), "patched_keys": list(patch.keys()), "summary": _summarize_stream(next_cfg)}

        if name == "delete_stream":
            if a.get("confirm") is not True:
                raise ValueError("Refusing to delete stream without confirm=true.")
            slug = validate_slug(str(a.get("slug") or ""))
            target = stream_path(slug, self.streams_dir)
            if not target.is_file():
                raise FileNotFoundError(f"Stream not found: '{slug}'")
            target.unlink()
            return {"ok": True, "deleted_slug": slug, "deleted_path": str(target)}

        if name == "list_sources":
            cfg = load_stream(str(a.get("slug") or self.default_stream), self.streams_dir)
            platform = str(a.get("platform") or "all")
            enabled_only = bool(a.get("enabled_only"))
            q = str(a.get("search") or "").strip().lower()
            sources = [s for s in (cfg.get("content_sources") or []) if isinstance(s, dict)]
            if platform != "all":
                sources = [s for s in sources if (s.get("platform") or "article") == platform]
            if enabled_only:
                sources = [s for s in sources if s.get("enabled", True)]
            if q:
                sources = [s for s in sources if q in f"{s.get('name', '')} {s.get('url', '')} {s.get('domain', '')}".lower()]
            return {"slug": cfg["slug"], "count": len(sources), "sources": sources}

        if name == "upsert_source":
            cfg = load_stream(str(a.get("slug") or ""), self.streams_dir)
            slug = cfg["slug"]
            name_str = str(a.get("name") or "").strip()
            url = str(a.get("url") or "").strip()
            if not name_str:
                raise ValueError("source name is required")
            if not is_safe_public_url(url):
                raise ValueError(f"Invalid or unsafe public http(s) URL: '{url}'")

            feed_check = None
            if a.get("validate_feed"):
                lookback = int((cfg.get("defaults") or {}).get("lookback_days") or 30)
                feed_check = test_single_feed(url, lookback_days=lookback)
                if not feed_check.get("ok"):
                    return {
                        "ok": False,
                        "saved": False,
                        "reason": f"Feed validation failed ({feed_check.get('reason')}); source was not saved.",
                        "feed_check": feed_check,
                    }

            sources = list(cfg.get("content_sources") or [])
            norm_u = _norm_url_key(url)
            norm_n = name_str.lower()
            idx = next(
                (
                    i
                    for i, s in enumerate(sources)
                    if isinstance(s, dict)
                    and (_norm_url_key(s.get("url", "")) == norm_u or str(s.get("name", "")).strip().lower() == norm_n)
                ),
                -1,
            )
            existing = dict(sources[idx]) if idx >= 0 else {}
            entry = {
                **existing,
                "name": name_str,
                "url": url,
                "platform": a.get("platform") or existing.get("platform") or "article",
                "domain": str(a.get("domain") or existing.get("domain") or _host_of(url)).strip(),
                "enabled": bool(a["enabled"]) if "enabled" in a else existing.get("enabled", True),
                "max_entries": int(a["max_entries"]) if "max_entries" in a else int(existing.get("max_entries", 10)),
            }
            for opt_key in ("trusted_source", "owned_source"):
                if opt_key in a:
                    entry[opt_key] = bool(a[opt_key])
            if "age_limit_days" in a:
                entry["age_limit_days"] = int(a["age_limit_days"])
            if "lane" in a:
                entry["lane"] = str(a["lane"]).strip()
            if isinstance(a.get("category_hints"), list):
                entry["category_hints"] = a["category_hints"]
            if "exa_query_hint" in a:
                entry["exa_query_hint"] = str(a["exa_query_hint"]).strip()

            action = "updated" if idx >= 0 else "created"
            if idx >= 0:
                sources[idx] = entry
            else:
                sources.append(entry)
            cfg["content_sources"] = sources
            saved_path = save_stream(cfg, self.streams_dir)
            out: dict[str, Any] = {
                "ok": True,
                "action": action,
                "slug": slug,
                "path": str(saved_path),
                "source": entry,
                "sources_total": len(sources),
            }
            if feed_check is not None:
                out["feed_check"] = feed_check
            return out

        if name == "remove_source":
            cfg = load_stream(str(a.get("slug") or ""), self.streams_dir)
            norm_u = _norm_url_key(str(a.get("url") or ""))
            norm_n = str(a.get("name") or "").strip().lower()
            if not norm_u and not norm_n:
                raise ValueError("Provide either url or name to remove a source.")
            removed = []
            kept = []
            for s in cfg.get("content_sources") or []:
                match_u = bool(norm_u and _norm_url_key(s.get("url", "")) == norm_u)
                match_n = bool(norm_n and str(s.get("name", "")).strip().lower() == norm_n)
                if match_u or match_n:
                    removed.append(s)
                else:
                    kept.append(s)
            if not removed:
                raise ValueError(f"No matching source found on '{cfg['slug']}'")
            cfg["content_sources"] = kept
            saved_path = save_stream(cfg, self.streams_dir)
            return {"ok": True, "slug": cfg["slug"], "path": str(saved_path), "removed": removed, "sources_total": len(kept)}

        if name == "test_feed":
            url = str(a.get("url") or "").strip()
            if not is_safe_public_url(url):
                return {"ok": False, "reason": "invalid_or_unsafe_url", "items_total": 0, "items_in_window": 0, "sample_titles": []}
            return test_single_feed(url, lookback_days=int(a.get("lookback_days") or 30))

        if name == "update_podcast_settings":
            cfg = load_stream(str(a.get("slug") or ""), self.streams_dir)
            pd = dict(cfg.get("podcast_discovery") or {})
            if "discovery_enabled" in a:
                pd["enabled"] = bool(a["discovery_enabled"])
            if "results_per_query" in a:
                pd["results_per_query"] = int(a["results_per_query"])
            if isinstance(a.get("include_domains"), list):
                pd["include_domains"] = a["include_domains"]
            if isinstance(a.get("queries"), list):
                pd["queries"] = a["queries"]
            else:
                queries = list(pd.get("queries") or [])
                if isinstance(a.get("add_queries"), list):
                    queries = _add_unique_strings(queries, a["add_queries"])
                if isinstance(a.get("remove_queries"), list):
                    queries = _remove_strings(queries, a["remove_queries"])
                pd["queries"] = queries
            cfg["podcast_discovery"] = pd

            outputs = cfg.setdefault("outputs", {})
            formats = outputs.setdefault("formats", {})
            meta = outputs.setdefault("feed_metadata", {})
            if "podcast_xml_enabled" in a:
                formats["podcast_xml"] = bool(a["podcast_xml_enabled"])
            if "podcast_title" in a:
                meta["podcast_title"] = str(a["podcast_title"]).strip()
            if "itunes_block" in a:
                meta["itunes_block"] = bool(a["itunes_block"])
            if "resolve_enclosures" in a:
                meta["resolve_enclosures"] = bool(a["resolve_enclosures"])
            if "podcast_image_url" in a:
                meta["podcast_image_url"] = str(a["podcast_image_url"]).strip()
            if "clips_image_url" in a:
                meta["clips_image_url"] = str(a["clips_image_url"]).strip()

            saved_path = save_stream(cfg, self.streams_dir)
            return {"ok": True, "slug": cfg["slug"], "path": str(saved_path), "podcast_discovery": pd, "feed_metadata": meta}

        if name == "manage_filters":
            cfg = load_stream(str(a.get("slug") or ""), self.streams_dir)
            op = str(a.get("operation") or "")
            changed: dict[str, Any] = {}

            if op in {"upsert_focus_topic", "upsert_hype_topic"}:
                field = "focus_topics" if op == "upsert_focus_topic" else "hype_topics"
                topic = a.get("topic")
                if not isinstance(topic, dict) or not topic.get("key"):
                    raise ValueError(f"{op} requires topic object with 'key'.")
                items = list(cfg.get(field) or [])
                key_l = str(topic["key"]).strip().lower()
                idx = next((i for i, t in enumerate(items) if str(t.get("key", "")).strip().lower() == key_l), -1)
                merged = deep_merge(items[idx], topic) if idx >= 0 else {"enabled": True, **topic}
                if idx >= 0:
                    items[idx] = merged
                else:
                    items.append(merged)
                cfg[field] = items
                changed[field] = items
            elif op in {"remove_focus_topic", "remove_hype_topic"}:
                field = "focus_topics" if op == "remove_focus_topic" else "hype_topics"
                key_l = str(a.get("key") or "").strip().lower()
                if not key_l:
                    raise ValueError(f"{op} requires 'key'.")
                cfg[field] = [t for t in (cfg.get(field) or []) if str(t.get("key", "")).strip().lower() != key_l]
                changed[field] = cfg[field]
            elif op == "upsert_trusted_source":
                host = str(a.get("host") or "").strip().lower().removeprefix("www.")
                if not host:
                    raise ValueError("upsert_trusted_source requires 'host'.")
                items = list(cfg.get("trusted_sources") or [])
                idx = next((i for i, t in enumerate(items) if str(t.get("host", "")).strip().lower() == host), -1)
                base = dict(items[idx]) if idx >= 0 else {}
                boost = max(0.0, min(0.5, float(a.get("boost", base.get("boost", 0.25)))))
                entry = {**base, "host": host, "label": str(a.get("label") or base.get("label") or host).strip(), "boost": boost}
                if idx >= 0:
                    items[idx] = entry
                else:
                    items.append(entry)
                cfg["trusted_sources"] = items
                changed["trusted_sources"] = items
            elif op == "remove_trusted_source":
                host = str(a.get("host") or "").strip().lower().removeprefix("www.")
                if not host:
                    raise ValueError("remove_trusted_source requires 'host'.")
                cfg["trusted_sources"] = [t for t in (cfg.get("trusted_sources") or []) if str(t.get("host", "")).strip().lower() != host]
                changed["trusted_sources"] = cfg["trusted_sources"]
            elif op == "add_deny_domains":
                cfg["deny_domains"] = _add_unique_strings(cfg.get("deny_domains"), a.get("values"))
                changed["deny_domains"] = cfg["deny_domains"]
            elif op == "remove_deny_domains":
                cfg["deny_domains"] = _remove_strings(cfg.get("deny_domains"), a.get("values"))
                changed["deny_domains"] = cfg["deny_domains"]
            elif op == "add_topic_deny_terms":
                cfg["topic_deny_terms"] = _add_unique_strings(cfg.get("topic_deny_terms"), a.get("values"))
                changed["topic_deny_terms"] = cfg["topic_deny_terms"]
            elif op == "remove_topic_deny_terms":
                cfg["topic_deny_terms"] = _remove_strings(cfg.get("topic_deny_terms"), a.get("values"))
                changed["topic_deny_terms"] = cfg["topic_deny_terms"]
            elif op == "add_focus_anchors":
                cfg["focus_anchors"] = _add_unique_strings(cfg.get("focus_anchors"), a.get("values"))
                changed["focus_anchors"] = cfg["focus_anchors"]
            elif op == "remove_focus_anchors":
                cfg["focus_anchors"] = _remove_strings(cfg.get("focus_anchors"), a.get("values"))
                changed["focus_anchors"] = cfg["focus_anchors"]
            elif op == "pin_url":
                pin_obj = dict(a["pin"]) if isinstance(a.get("pin"), dict) else {"url": a.get("url")}
                curl = canonical_url(str(pin_obj.get("url") or a.get("url") or ""))
                if not curl or not is_safe_public_url(curl):
                    raise ValueError(f"Invalid or unsafe URL for pin_url: {pin_obj.get('url')!r}")
                pins = list(cfg.get("must_include") or [])
                norm = _norm_url_key(curl)
                idx = next((i for i, p in enumerate(pins) if _norm_url_key(p.get("url", "")) == norm), -1)
                entry = {**(pins[idx] if idx >= 0 else {}), **pin_obj, "url": curl, "enabled": bool(pin_obj.get("enabled", True))}
                if idx >= 0:
                    pins[idx] = entry
                else:
                    pins.append(entry)
                cfg["must_include"] = pins
                changed["must_include"] = pins
            elif op == "unpin_url":
                raw_u = str(a.get("url") or (a.get("pin") or {}).get("url") or "")
                norm = _norm_url_key(canonical_url(raw_u) or raw_u)
                if not norm:
                    raise ValueError("unpin_url requires 'url'.")
                cfg["must_include"] = [p for p in (cfg.get("must_include") or []) if _norm_url_key(p.get("url", "")) != norm]
                changed["must_include"] = cfg["must_include"]
            elif op == "set_prefilter_regex":
                rx = str(a.get("regex") or "")
                if rx:
                    try:
                        re.compile(rx, re.IGNORECASE)
                    except re.error as exc:
                        raise ValueError(f"Invalid regex: {exc}") from exc
                cfg["prefilter_reject_regex"] = rx
                changed["prefilter_reject_regex"] = rx
            else:
                raise ValueError(f"Unsupported manage_filters operation: '{op}'")

            _validate_stream_config(cfg)
            saved_path = save_stream(cfg, self.streams_dir)
            return {"ok": True, "slug": cfg["slug"], "operation": op, "path": str(saved_path), **changed}

        if name == "run_what_if":
            cfg = load_stream(str(a.get("slug") or self.default_stream), self.streams_dir)
            odir = out_dir_for(cfg["slug"], self.out_root)
            cstart = a.get("cycle")
            if not cstart:
                cycles = sorted((p.stem.removeprefix("cycle-") for p in odir.glob("cycle-*.json")), reverse=True)
                if not cycles:
                    raise FileNotFoundError(f"No saved cycle found in {odir}")
                cstart = cycles[0]
            cycle_data = load_cycle(odir, cstart)
            test_cfg = deep_merge(cfg, a["patch"]) if isinstance(a.get("patch"), dict) else cfg
            test_cfg["slug"] = cfg["slug"]
            _validate_stream_config(test_cfg)
            res = run_what_if(cycle_data, test_cfg, memory=load_recent_memory(odir, cstart))
            return {"slug": cfg["slug"], "simulated_with_patch": isinstance(a.get("patch"), dict), **res}

        if name == "poll_preview":
            cfg = load_stream(str(a.get("slug") or self.default_stream), self.streams_dir)
            days = int(a.get("lookback_days") or (cfg.get("defaults") or {}).get("lookback_days") or 14)
            res = poll_feeds(cfg, lookback_days=days)
            return {
                "slug": cfg["slug"],
                "lookback_days": days,
                "feed_stats": res.get("feed_stats"),
                "exa_fallback_batches": res.get("exa_fallback_batches"),
                "sample_candidates": (res.get("candidates") or [])[:20],
            }

        if name == "build_search_plan":
            cfg = load_stream(str(a.get("slug") or self.default_stream), self.streams_dir)
            odir = out_dir_for(cfg["slug"], self.out_root)
            cstart = resolve_cycle_start(odir, a.get("cycle"))
            banned, _ = prior_banlists(odir, load_cycle(odir, cstart))
            defaults = cfg.get("defaults") or {}
            mode = str(a.get("mode") or defaults.get("default_exa_mode") or "standard")
            effort = str(a.get("effort") or defaults.get("default_exa_effort") or "low")
            lookback = int(a.get("lookback_days") or defaults.get("lookback_days") or 14)
            return build_search_plan(cfg, mode, effort, lookback, banned, cstart)

        if self.enable_jev_configs and name == "list_jev_configs":
            used_by: dict[str, list[str]] = {}
            for meta in list_streams(self.streams_dir):
                scfg = load_stream(meta["slug"], self.streams_dir)
                jc = scfg.get("jev_config")
                if jc:
                    used_by.setdefault(jc, []).append(meta["slug"])
            configs = []
            if self.config_dir.is_dir():
                for p in sorted(self.config_dir.glob("jev-*.json")):
                    rel = f"config/{p.name}"
                    configs.append({
                        "path": rel,
                        "name": p.name,
                        "size": p.stat().st_size,
                        "referenced_by_streams": used_by.get(rel, []),
                    })
            return {"count": len(configs), "configs": configs}

        if self.enable_jev_configs and name == "get_jev_config":
            rel, path = self._resolve_jev_file(a)
            if not path.is_file():
                raise FileNotFoundError(f"Jev config not found: {rel}")
            jcfg = json.loads(path.read_text(encoding="utf-8"))
            section = str(a.get("section") or "summary")
            if section == "full":
                return {"config_path": rel, "config": jcfg}
            if section == "gate_policy":
                return {"config_path": rel, "gate_policy": jcfg.get("gate_policy") or {}}
            if section == "passage_preamble":
                return {"config_path": rel, "passage_preamble": jcfg.get("passage_preamble") or ""}
            if section == "questions":
                return {"config_path": rel, "questions": jcfg.get("questions") or {}}
            return {
                "config_path": rel,
                "version": jcfg.get("version"),
                "model": jcfg.get("model"),
                "gate_policy": jcfg.get("gate_policy") or {},
                "passage_preamble": jcfg.get("passage_preamble") or "",
                "question_keys": {
                    k: list((q or {}).get("criteria", {}).keys())
                    for k, q in (jcfg.get("questions") or {}).items()
                },
            }

        if self.enable_jev_configs and name == "update_jev_config":
            patch = a.get("patch")
            if not isinstance(patch, dict):
                raise ValueError("patch must be a JSON object")
            rel, path = self._resolve_jev_file(a)
            if not path.is_file():
                raise FileNotFoundError(f"Jev config not found: {rel}")
            jcfg = json.loads(path.read_text(encoding="utf-8"))
            next_cfg = deep_merge(jcfg, patch)
            gp = next_cfg.get("gate_policy") or {}
            for prob_key in ("pass_threshold", "calibration_floor", "podcast_pass_threshold", "hard_reject_slop_prob", "explore_probe_rate"):
                if prob_key in gp:
                    v = float(gp[prob_key])
                    if v < 0.0 or v > 1.0:
                        raise ValueError(f"gate_policy.{prob_key} must be between 0 and 1")
            if a.get("dry_run"):
                return {"ok": True, "dry_run": True, "config_path": rel, "patched_keys": list(patch.keys()), "gate_policy": gp}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(next_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            return {"ok": True, "config_path": rel, "patched_keys": list(patch.keys()), "gate_policy": gp}

        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, body: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(body, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        has_id = "id" in body and body["id"] is not None
        req_id = body.get("id")
        method = str(body.get("method") or "")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}

        if method == "initialize":
            requested = str(params.get("protocolVersion") or "")
            proto = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "filtergeist-mcp", "version": "2.0.0"},
                    "instructions": (
                        "Manage Filtergeist curated feeds, podcasts, filters, What-If simulations, "
                        "and discovery plans. Prefer get_stream(section='summary') before fetching full configs."
                    ),
                },
            }

        if method == "notifications/initialized" or method.startswith("notifications/"):
            if not has_id:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tools}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                out = self.call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(out, indent=2, ensure_ascii=False)}]},
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(
    server: FiltergeistMcpServer,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
        else:
            resp = server.handle_request(payload)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


def make_http_server(
    server: FiltergeistMcpServer,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str | None = None,
) -> ThreadingHTTPServer:
    expected_token = (token or "").strip()

    class McpHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept, Mcp-Protocol-Version, Mcp-Session-Id",
            )
            self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet")

        def _send_json(self, data: Any, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _is_authorized(self) -> bool:
            if not expected_token:
                return True
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                return False
            supplied = auth[7:].strip()
            return hmac.compare_digest(supplied, expected_token)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._send_cors()
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path == "/healthz":
                self._send_json({"ok": True, "service": "filtergeist-mcp", "tools": len(server.tools)})
                return
            if path == "/mcp":
                self._send_json(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Method not allowed; use POST /mcp"}},
                    status=405,
                    extra_headers={"Allow": "POST, OPTIONS"},
                )
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_DELETE(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path == "/mcp":
                self._send_json(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Method not allowed; use POST /mcp"}},
                    status=405,
                    extra_headers={"Allow": "POST, OPTIONS"},
                )
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path != "/mcp":
                self._send_json({"error": "Not found"}, status=404)
                return
            if not self._is_authorized():
                self._send_json(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}},
                    status=401,
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    status=400,
                )
                return
            resp = server.handle_request(payload)
            if resp is None:
                self.send_response(202)
                self._send_cors()
                self.end_headers()
                return
            status = 404 if resp.get("error", {}).get("code") == -32601 else 200
            self._send_json(resp, status=status)

    return ThreadingHTTPServer((host, port), McpHttpHandler)


def serve_http(
    server: FiltergeistMcpServer,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str | None = None,
) -> int:
    httpd = make_http_server(server, host=host, port=port, token=token)
    print(f"[filtergeist-mcp] Streamable HTTP listening on http://{host}:{port}/mcp", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
