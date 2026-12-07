import asyncio
import calendar
import io
from datetime import UTC, datetime
from html.parser import HTMLParser
from xml.etree.ElementTree import ParseError

import feedparser
import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from seekbell.collectors.base import (
    ENGINE_HTTPX,
    FetchRequest,
    FetchResult,
    strip_utf8_bom,
)
from seekbell.collectors.httpx_engine import HttpxEngine
from seekbell.collectors.manager import CollectionEngineManager, EngineSnapshot
from seekbell.domain.errors import SourceFailure
from seekbell.domain.posts import Diagnostic, ParsedFeed, SourceEntry

MAX_RESPONSE_BYTES = 1024 * 1024


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        elif tag in ("p", "div", "li"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value: str) -> str:
    parser = PlainText()
    parser.feed(value)
    parser.close()
    return "".join(parser.parts).strip()


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_rss(data: bytes, *, max_bytes: int = MAX_RESPONSE_BYTES) -> ParsedFeed:
    if len(data) > max_bytes:
        raise SourceFailure("response_too_large")
    data = strip_utf8_bom(data)
    try:
        root = ElementTree.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except (ParseError, DefusedXmlException, ValueError):
        raise SourceFailure("invalid_or_unsafe_xml") from None
    if local_name(root.tag) != "rss":
        raise SourceFailure("not_rss")
    channel = next((item for item in root if local_name(item.tag) == "channel"), None)
    if channel is None:
        raise SourceFailure("missing_rss_channel")
    raw_items = [item for item in channel if local_name(item.tag) == "item"]
    # Passing a stream prevents feedparser from treating input as a path or URL.
    feed = feedparser.parse(io.BytesIO(data))
    if feed.get("bozo"):
        raise SourceFailure("feed_parse_error")
    if len(feed.entries) != len(raw_items):
        raise SourceFailure("entry_count_mismatch")
    entries, diagnostics = [], []
    for index, (entry, raw) in enumerate(zip(feed.entries, raw_items, strict=True)):
        raw_fields = {local_name(child.tag): child for child in raw}
        summary = None
        if "description" in raw_fields:
            summary = plain_text(entry.get("summary", ""))
        author = None
        creator = raw_fields.get("creator")
        if creator is not None:
            author = "".join(creator.itertext()).strip() or None
        elif entry.get("author"):
            author = plain_text(entry["author"]) or None
        published_at = None
        if entry.get("published_parsed") is not None:
            try:
                published_at = datetime.fromtimestamp(
                    calendar.timegm(entry["published_parsed"]), UTC
                )
            except (ValueError, OverflowError, OSError):
                diagnostics.append(Diagnostic("invalid_published_at", index))
        elif entry.get("published"):
            diagnostics.append(Diagnostic("invalid_published_at", index))
        categories = entry.get("tags", [])
        if len(categories) > 1:
            diagnostics.append(Diagnostic("multiple_categories", index))
        entries.append(
            SourceEntry(
                item_id=str(entry["id"]).strip() if entry.get("id") is not None else None,
                title=plain_text(entry["title"]) if entry.get("title") is not None else None,
                link=entry.get("link"),
                summary=summary,
                author=author,
                category=plain_text(categories[0].get("term", "")) or None if categories else None,
                published_at=published_at,
                description_html=raw_fields["description"].text
                if "description" in raw_fields
                else None,
            )
        )
    return ParsedFeed(tuple(entries), tuple(diagnostics))


class RssCollector:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        max_bytes: int = MAX_RESPONSE_BYTES,
        request_budget=None,
        website_id=None,
        engine_manager: CollectionEngineManager | None = None,
    ):
        self.client = client
        self.max_bytes = max_bytes
        self._limit = asyncio.Semaphore(1)
        self.request_budget, self.website_id = request_budget, website_id
        self.engine_manager = engine_manager
        self._default_engine = (
            HttpxEngine(client=client, owns_client=False) if client is not None else None
        )

    def total_timeout(
        self, engine_id: str = ENGINE_HTTPX, engine_config: dict | None = None
    ) -> float:
        if self.engine_manager is not None:
            return self.engine_manager.total_timeout(engine_id, engine_config)
        if self._default_engine is not None:
            return self._default_engine.total_timeout(engine_config)
        return 35.0

    async def fetch(
        self,
        url: str,
        *,
        manual=False,
        engine_id: str = ENGINE_HTTPX,
        engine_config: dict | None = None,
        engine_snapshot: EngineSnapshot | None = None,
    ) -> ParsedFeed:
        feed, _ = await self.fetch_with_metadata(
            url,
            manual=manual,
            engine_id=engine_id,
            engine_config=engine_config,
            engine_snapshot=engine_snapshot,
        )
        return feed

    async def fetch_with_metadata(
        self,
        url: str,
        *,
        manual=False,
        engine_id: str = ENGINE_HTTPX,
        engine_config: dict | None = None,
        engine_snapshot: EngineSnapshot | None = None,
        timeout: float | None = None,
        is_current=None,
    ) -> tuple[ParsedFeed, FetchResult]:
        if engine_snapshot is not None and not engine_snapshot.available:
            raise SourceFailure(
                engine_snapshot.blocked_code or "engine_unavailable",
                engine=engine_snapshot.engine_id,
                duration_ms=0,
            )
        if self.request_budget is None:
            if timeout is None:
                return await self._fetch(
                    url,
                    engine_id=engine_id,
                    engine_config=engine_config,
                    engine_snapshot=engine_snapshot,
                )
            async with asyncio.timeout(timeout):
                return await self._fetch(
                    url,
                    engine_id=engine_id,
                    engine_config=engine_config,
                    engine_snapshot=engine_snapshot,
                )
        async with self.request_budget.request(
            self.website_id,
            **({"manual": True} if manual else {}),
            timeout=timeout,
            timeout_error_code="timeout" if engine_id == ENGINE_HTTPX else "page_load_timeout",
            engine_id=engine_id,
            is_current=is_current,
        ):
            return await self._fetch(
                url,
                engine_id=engine_id,
                engine_config=engine_config,
                engine_snapshot=engine_snapshot,
            )

    async def _fetch(
        self,
        url: str,
        *,
        engine_id: str = ENGINE_HTTPX,
        engine_config: dict | None = None,
        engine_snapshot: EngineSnapshot | None = None,
    ) -> tuple[ParsedFeed, FetchResult]:
        async with self._limit:
            request = FetchRequest(
                url=url,
                expected_format="rss",
                website_id=self.website_id or "nodeseek",
                accept="application/rss+xml, application/xml, text/xml",
                max_bytes=self.max_bytes,
                purpose="rss",
            )
            if self.engine_manager is not None:
                result = await self.engine_manager.fetch(
                    engine_id,
                    request,
                    engine_config,
                    snapshot=engine_snapshot,
                )
            elif self._default_engine is not None and engine_id == ENGINE_HTTPX:
                result = await self._default_engine.fetch(request, engine_config)
            else:
                raise SourceFailure("engine_unavailable", engine=engine_id, duration_ms=0)
            try:
                feed = await asyncio.to_thread(parse_rss, result.body, max_bytes=self.max_bytes)
            except SourceFailure as error:
                raise SourceFailure(
                    error.code,
                    retry_after=error.retry_after,
                    engine=result.engine,
                    http_status=result.status_code,
                    duration_ms=result.duration_ms,
                    connect_ms=result.connect_ms,
                    page_ms=result.page_ms,
                ) from None
            return feed, result
