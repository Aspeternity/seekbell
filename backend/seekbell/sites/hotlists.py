"""Read-only display capabilities, independent of RSS monitoring adapters."""

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field

from seekbell.collectors.base import strip_utf8_bom
from seekbell.collectors.rss import parse_rss
from seekbell.sites.labels import category_label
from seekbell.sites.linuxdo import LinuxDoAdapter
from seekbell.sites.nodeseek import NodeSeekAdapter


def text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else None


def number(value):
    return (
        value
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1e15
        else None
    )


def parse_nodeseek_snapshot(raw, now):
    if isinstance(raw, (bytes, bytearray)):
        raw = strip_utf8_bom(bytes(raw))
    elif isinstance(raw, str):
        raw = raw.lstrip("\ufeff")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise ValueError("invalid_snapshot")
    updated = number(data.get("updated_at"))
    if updated is None or updated == 0 or updated > now + 300 or len(data["posts"]) > 500:
        raise ValueError("invalid_snapshot")
    items, seen = [], set()
    for index, entry in enumerate(data["posts"]):
        post = entry.get("post") if isinstance(entry, dict) else None
        if not isinstance(post, dict):
            continue
        key = post.get("id")
        if type(key) not in (str, int) or not str(key).isascii() or not str(key).isdigit():
            continue
        key = str(int(key)) if len(str(key)) <= 20 else ""
        title = text(post.get("title"), 1000)
        if not key or key == "0" or not title or key in seen:
            continue
        seen.add(key)
        category = text(post.get("category"), 80)
        items.append(
            {
                "id": key,
                "rank": index + 1,
                "title": title,
                "url": NodeSeekAdapter.canonical_url(key),
                "author": text(post.get("author"), 100),
                "category": category_label("nodeseek", category),
                "views": number(post.get("views")),
                "comments": number(post.get("comments")),
            }
        )
    if data["posts"] and not items:
        raise ValueError("invalid_snapshot")
    return {"source_updated_at": updated, "fetched_at": now, "items": items[:100]}


def parse_linuxdo_snapshot(raw, now):
    batch = LinuxDoAdapter().normalize(parse_rss(bytes(raw)))
    items, seen = [], set()
    for index, post in enumerate(batch.posts):
        if post.external_post_id in seen:
            continue
        seen.add(post.external_post_id)
        items.append(
            {
                "id": post.external_post_id,
                "rank": index + 1,
                "title": post.title[:1000],
                "url": post.url,
                "author": text(post.author_display_name, 100),
                "category": text(post.category, 80),
                "views": None,
                "comments": None,
            }
        )
    # Discourse lastBuildDate is the first ranked topic's created_at.
    # It is neither the ranking generation time nor a monotonic timestamp.
    return {"source_updated_at": None, "fetched_at": now, "items": items[:100]}


@dataclass(frozen=True)
class HotlistSource:
    website_id: str
    name: str
    provider_id: str
    provider: str
    provider_url: str
    endpoints: dict[str, str]
    parse: Callable[[bytes, float], dict]
    refresh_intervals: dict[str, int]
    default_period: str = "realtime"
    format: str = "json"
    # Periods refreshed alone, apart from the site's other lists (see HotlistService).
    staggered: tuple[str, ...] = ()
    # How long a stored snapshot may still be shown, per period (default one day).
    retention: dict[str, int] = field(default_factory=dict)

    def recommended_interval(self, period):
        return self.refresh_intervals[period]

    def snapshot_max_age(self, period):
        return self.retention.get(period, 86400)

    def minimum_interval(self, period):
        return {"daily": 900, "weekly": 1800}.get(period, 300)

    @property
    def periods(self):
        return tuple(self.endpoints)

    def metadata(self):
        labels = {"realtime": "实时", "hot": "热门", "daily": "每日", "weekly": "每周"}
        return {
            "website_id": self.website_id,
            "name": self.name,
            "provider_id": self.provider_id,
            "provider": self.provider,
            "provider_url": self.provider_url,
            "default_period": self.default_period,
            "periods": [{"id": key, "label": labels.get(key, key)} for key in self.periods],
        }


HOTLIST_SOURCES = {
    "nodeseek": HotlistSource(
        "nodeseek",
        "NodeSeek",
        "bimg",
        "第三方 NodeSeek 热榜",
        "https://bimg.eu.org/",
        {
            period: "https://api.bimg.eu.org/" + filename + ".json"
            for period, filename in (("realtime", "hot"), ("daily", "daily"), ("weekly", "weekly"))
        },
        parse=parse_nodeseek_snapshot,
        refresh_intervals={"realtime": 600, "daily": 1800, "weekly": 3600},
    ),
    "linuxdo": HotlistSource(
        "linuxdo",
        "LINUX DO",
        "linuxdo-rss",
        "LINUX DO 官方 RSS",
        "https://linux.do/top",
        {
            "hot": "https://linux.do/hot.rss",
            "daily": "https://linux.do/top.rss?period=daily",
            "weekly": "https://linux.do/top.rss?period=weekly",
        },
        parse=parse_linuxdo_snapshot,
        refresh_intervals={"hot": 900, "daily": 1800, "weekly": 3600},
        default_period="hot",
        format="rss",
        staggered=("weekly",),
        # A staggered list waits a minute for its first read; a week-old weekly list
        # still shows at once after a long absence and refreshes quietly behind it.
        retention={"weekly": 7 * 86400},
    ),
}
