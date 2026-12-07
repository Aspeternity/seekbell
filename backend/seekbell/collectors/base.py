"""Unified collection engine contracts, validation and safe response helpers."""

from __future__ import annotations

import copy
import html
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from importlib.metadata import PackageNotFoundError, version
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ENGINE_HTTPX = "httpx"
ENGINE_CLOAKBROWSER = "cloakbrowser"
ENGINE_FLARESOLVERR = "flaresolverr"
ENGINE_IDS = (ENGINE_HTTPX, ENGINE_CLOAKBROWSER, ENGINE_FLARESOLVERR)
EXTERNAL_ENGINE_IDS = (ENGINE_CLOAKBROWSER, ENGINE_FLARESOLVERR)

HOTLIST_ENGINE_FOLLOW = "follow"
HOTLIST_ENGINE_IDS = (HOTLIST_ENGINE_FOLLOW, *ENGINE_IDS)

EngineId = Literal["httpx", "cloakbrowser", "flaresolverr"]
ExternalEngineId = Literal["cloakbrowser", "flaresolverr"]
HotlistEngineId = Literal["follow", "httpx", "cloakbrowser", "flaresolverr"]

ENGINE_LABELS = {
    ENGINE_HTTPX: "原生 HTTPX",
    ENGINE_CLOAKBROWSER: "外置 CloakBrowser",
    ENGINE_FLARESOLVERR: "外置 FlareSolverr",
}

DEFAULT_MAX_BYTES = 1024 * 1024
CLEANUP_GRACE_SECONDS = 3.0
OUTER_TIMEOUT_SLACK = 2.0

ENGINE_CONFIG_BLOCKED_CODES = (
    "engine_disabled",
    "engine_not_configured",
    "engine_unavailable",
)

# Only non-sensitive headers needed for response classification and backoff.
ALLOWED_HEADERS = frozenset(
    {
        "content-type",
        "content-encoding",
        "content-length",
        "retry-after",
        "cf-mitigated",
        "etag",
        "last-modified",
    }
)

RSS_CONTENT_TYPES = frozenset({"application/rss+xml", "application/xml", "text/xml"})
JSON_CONTENT_TYPES = frozenset({"application/json", "text/json", "text/plain"})
HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})

DEFAULT_ENGINE_CONFIGS: dict[str, dict] = {
    ENGINE_HTTPX: {},
    ENGINE_CLOAKBROWSER: {
        "cdp_url": "",
        "geoip": False,
        "connect_timeout": 10,
        "fetch_timeout": 60,
        "max_concurrency": 1,
    },
    ENGINE_FLARESOLVERR: {
        "url": "",
        "fetch_timeout": 60,
    },
}

CHALLENGE_MARKERS = (
    b"cf-browser-verification",
    b"cdn-cgi/challenge-platform",
    b"just a moment...",
    b"attention required! | cloudflare",
    b"cf_chl_opt",
    b"turnstile",
)


def installed_package_version(package: str) -> str | None:
    """Return the actual installed distribution version, never a hardcoded string."""
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def service_url(value: str, *, allow_empty: bool = False, strip_v1: bool = False) -> str:
    value = value.strip()
    if not value:
        if allow_empty:
            return ""
        raise ValueError("服务地址不能为空。")
    if len(value) > 2048:
        raise ValueError("服务地址过长。")
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not any(ord(c) <= 32 or ord(c) == 127 for c in value)
            and "\\" not in value
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "请使用有效的 http:// 或 https:// 地址，且不包含账号密码、查询参数或片段。"
        )
    normalized = value.rstrip("/")
    if strip_v1 and parsed.path.rstrip("/") == "/v1":
        normalized = normalized[:-3]
    return normalized


class CloakBrowserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    cdp_url: str = Field(default="", max_length=2048)
    geoip: bool = False
    connect_timeout: int = Field(default=10, ge=3, le=30)
    fetch_timeout: int = Field(default=60, ge=10, le=120)
    max_concurrency: int = Field(default=1, ge=1, le=10)

    @field_validator("cdp_url")
    @classmethod
    def validate_cdp_url(cls, value: str) -> str:
        return service_url(value, allow_empty=True)

    @model_validator(mode="after")
    def check_timeouts(self) -> CloakBrowserConfig:
        if self.connect_timeout > self.fetch_timeout:
            raise ValueError("连接超时不能大于采集总超时。")
        return self


class FlareSolverrConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    url: str = Field(default="", max_length=2048)
    fetch_timeout: int = Field(default=60, ge=10, le=120)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return service_url(value, allow_empty=True, strip_v1=True)


def default_engine_config(engine_id: str) -> dict:
    return copy.deepcopy(DEFAULT_ENGINE_CONFIGS.get(engine_id, {}))


def validate_engine_config(engine_id: str, values: dict, *, enabled: bool = False) -> dict:
    if engine_id == ENGINE_HTTPX:
        if values:
            raise ValueError("原生 HTTPX 引擎无需外部配置。")
        return {}
    if engine_id == ENGINE_CLOAKBROWSER:
        merged = {**DEFAULT_ENGINE_CONFIGS[ENGINE_CLOAKBROWSER], **(values or {})}
        try:
            model = CloakBrowserConfig.model_validate(merged)
        except ValidationError as error:
            raise ValueError(_friendly_validation_error(error)) from None
        if enabled and not model.cdp_url:
            raise ValueError("启用外置 CloakBrowser 前请填写有效的 CDP 服务地址。")
        return model.model_dump(mode="json")
    if engine_id == ENGINE_FLARESOLVERR:
        merged = {**DEFAULT_ENGINE_CONFIGS[ENGINE_FLARESOLVERR], **(values or {})}
        try:
            model = FlareSolverrConfig.model_validate(merged)
        except ValidationError as error:
            raise ValueError(_friendly_validation_error(error)) from None
        if enabled and not model.url:
            raise ValueError("启用外置 FlareSolverr 前请填写有效的服务地址。")
        return model.model_dump(mode="json")
    raise ValueError("不支持的采集引擎。")


def _friendly_validation_error(error: ValidationError) -> str:
    for item in error.errors(include_input=False):
        msg = item.get("msg", "")
        if msg.startswith("Value error, "):
            return msg.removeprefix("Value error, ")
    return "采集引擎配置字段或范围无效，请检查后重试。"


def engine_availability(
    engine_id: str, enabled: bool, config: Mapping | None
) -> tuple[bool, str | None, str | None]:
    """Return (available, blocked_code, human_reason) for an engine's stored config."""
    if engine_id == ENGINE_HTTPX:
        return True, None, None
    if engine_id not in EXTERNAL_ENGINE_IDS:
        return False, "engine_unavailable", "采集引擎不受支持"
    if not enabled:
        return False, "engine_disabled", "未启用"
    try:
        normalized = validate_engine_config(engine_id, dict(config or {}), enabled=True)
    except ValueError:
        if engine_id == ENGINE_CLOAKBROWSER and not (config or {}).get("cdp_url", "").strip():
            return False, "engine_not_configured", "未配置 CDP 服务地址"
        if engine_id == ENGINE_FLARESOLVERR and not (config or {}).get("url", "").strip():
            return False, "engine_not_configured", "未配置服务地址"
        return False, "engine_not_configured", "服务配置无效"
    if engine_id == ENGINE_CLOAKBROWSER and not normalized.get("cdp_url"):
        return False, "engine_not_configured", "未配置 CDP 服务地址"
    if engine_id == ENGINE_FLARESOLVERR and not normalized.get("url"):
        return False, "engine_not_configured", "未配置服务地址"
    return True, None, None


def extract_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    result: dict[str, str] = {}
    for key, value in headers.items():
        lower = str(key).lower()
        if lower in ALLOWED_HEADERS and isinstance(value, str):
            result[lower] = value[:512]
    return result


def media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def is_rss_content_type(content_type: str | None) -> bool:
    return media_type(content_type) in RSS_CONTENT_TYPES


def is_json_content_type(content_type: str | None, *, allow_empty: bool = True) -> bool:
    kind = media_type(content_type)
    if not kind:
        return allow_empty
    return kind in JSON_CONTENT_TYPES or kind.endswith("+json")


def strip_utf8_bom(data: bytes) -> bytes:
    return data[3:] if data.startswith(b"\xef\xbb\xbf") else data


def looks_like_html(data: bytes) -> bool:
    head = strip_utf8_bom(data).lstrip()[:256].lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<head")
        or head.startswith(b"<body")
    )


def looks_like_challenge_html(data: bytes) -> bool:
    if not looks_like_html(data):
        return False
    sample = strip_utf8_bom(data)[:65536].lower()
    return any(marker in sample for marker in CHALLENGE_MARKERS)


class _BarePreExtractor(HTMLParser):
    """Extract text strictly from Chrome's plain-text/JSON <html><body><pre> wrapper.

    Also tolerates Chromium 118+'s empty <div class="json-formatter-container"></div>
    sibling emitted next to <pre> when rendering JSON responses.
    """

    ALLOWED_SHELL = frozenset({"html", "head", "meta", "title", "link", "style", "body", "pre"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.valid = True
        self.pre_count = 0
        self.in_pre = False
        self.formatter_div_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        lower = tag.lower()
        if lower == "div" and not self.in_pre:
            attr_map = {str(k).lower(): str(v or "") for k, v in attrs}
            classes = set(attr_map.get("class", "").split())
            if "json-formatter-container" in classes and self.formatter_div_depth == 0:
                self.formatter_div_depth = 1
                return
            self.valid = False
            return
        if self.formatter_div_depth > 0:
            self.valid = False
            return
        if lower not in self.ALLOWED_SHELL:
            self.valid = False
            return
        if lower == "pre":
            self.pre_count += 1
            if self.pre_count > 1:
                self.valid = False
                return
            self.in_pre = True

    def handle_endtag(self, tag):
        lower = tag.lower()
        if lower == "pre":
            self.in_pre = False
        elif lower == "div" and self.formatter_div_depth > 0:
            self.formatter_div_depth -= 1

    def handle_data(self, data):
        if self.in_pre:
            self.parts.append(data)
        elif data.strip():
            # Visible text outside <pre> means a real HTML page, not Chrome's bare wrapper.
            self.valid = False


_XML_VIEWER_OPEN_RE = re.compile(
    r'<div\b[^>]*\bid=["\']webkit-xml-viewer-source-xml["\'][^>]*>',
    re.IGNORECASE,
)
_XML_VIEWER_TOKEN_RE = re.compile(
    r"<!\[CDATA\[.*?\]\]>|<div\b[^>]*>|</div\s*>",
    re.DOTALL | re.IGNORECASE,
)


def _extract_xml_viewer(raw_text: str) -> str | None:
    """Extract inner XML from Chrome's webkit-xml-viewer-source-xml with balanced <div> scanning."""
    match = _XML_VIEWER_OPEN_RE.search(raw_text)
    if match is None:
        return None
    start = match.end()
    depth = 1
    for token in _XML_VIEWER_TOKEN_RE.finditer(raw_text, start):
        piece = token.group(0)
        lower = piece.lower()
        if lower.startswith("<![cdata["):
            continue
        if lower.startswith("</div"):
            depth -= 1
            if depth == 0:
                return raw_text[start : token.start()]
        elif lower.startswith("<div") and not lower.rstrip().endswith("/>"):
            depth += 1
    return None


def _looks_like_xml_feed(text: str) -> bool:
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith(("<?xml", "<rss", "<feed")):
        return True
    if stripped.startswith("<!--"):
        end_comment = stripped.find("-->")
        if end_comment != -1:
            after = stripped[end_comment + 3 :].lstrip("\ufeff \t\r\n")
            return after.startswith(("<?xml", "<rss", "<feed"))
    return False


def unwrap_browser_document(raw_text: str, expected_format: Literal["rss", "json"]) -> bytes | None:
    """Safely extract raw JSON/RSS from Chrome's driver.page_source wrapper only.

    Real HTML pages (including challenge or error pages) always return None so they are
    never misclassified as empty or valid structured feeds.
    """
    stripped = raw_text.lstrip("\ufeff \t\r\n")
    if expected_format == "json":
        if stripped.startswith(("{", "[")):
            return stripped.encode("utf-8")
        if looks_like_html(raw_text.encode("utf-8", errors="ignore")):
            parser = _BarePreExtractor()
            parser.feed(raw_text)
            parser.close()
            if parser.valid and parser.pre_count == 1:
                inner = "".join(parser.parts).lstrip("\ufeff \t\r\n").rstrip()
                if inner.startswith(("{", "[")):
                    return inner.encode("utf-8")
        return None
    # RSS / XML
    if _looks_like_xml_feed(stripped):
        return stripped.encode("utf-8")
    raw_bytes = raw_text.encode("utf-8", errors="ignore")
    if looks_like_html(raw_bytes):
        viewer_inner = _extract_xml_viewer(raw_text)
        if viewer_inner is not None:
            inner = viewer_inner.lstrip("\ufeff \t\r\n").rstrip()
            if inner.startswith(("&lt;?xml", "&lt;rss", "&lt;feed")):
                inner = html.unescape(inner).lstrip("\ufeff \t\r\n").rstrip()
            if _looks_like_xml_feed(inner):
                return inner.encode("utf-8")
        parser = _BarePreExtractor()
        parser.feed(raw_text)
        parser.close()
        if parser.valid and parser.pre_count == 1:
            inner = "".join(parser.parts).lstrip("\ufeff \t\r\n").rstrip()
            if _looks_like_xml_feed(inner):
                return inner.encode("utf-8")
    return None


def classify_external_service_status(
    engine_id: str,
    *,
    status: str | None = None,
    code: str | None = None,
    http_status: int | None = None,
    available: bool = True,
) -> str:
    """Summarize external engine service connectivity independently of target-site HTTP errors."""
    if engine_id == ENGINE_HTTPX:
        return "builtin"
    if not available or code in ENGINE_CONFIG_BLOCKED_CODES:
        return "unavailable"
    if code in ("browser_busy", "license_concurrency_limit"):
        return "busy"
    if code in ("engine_unreachable", "cdp_connect_failed", "engine_response_error"):
        return "unreachable"
    if status == "success" or http_status is not None:
        return "connected"
    if code in ("page_load_timeout", "access_challenge", "response_too_large"):
        return "connected"
    return "unknown"


@dataclass(frozen=True)
class EngineCapabilities:
    engine_id: str
    label: str
    builtin: bool
    formats: tuple[str, ...] = ("rss", "json")
    geoip: bool = False
    concurrency_limit: bool = False


@dataclass(frozen=True)
class FetchRequest:
    url: str
    expected_format: Literal["rss", "json"]
    website_id: str
    accept: str
    max_bytes: int = DEFAULT_MAX_BYTES
    purpose: Literal["rss", "hotlist", "probe"] = "rss"


@dataclass(frozen=True)
class FetchResult:
    engine: str
    status_code: int
    content_type: str | None
    headers: dict[str, str]
    body: bytes
    duration_ms: int
    connect_ms: int | None = None
    page_ms: int | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class EngineCheckResult:
    engine: str
    status: Literal["ok", "error", "disabled", "unconfigured"]
    checked_at: float
    duration_ms: int
    error_code: str | None = None
    service_version: str | None = None
    browser_version: str | None = None
    client_version: str | None = None
    geoip_requested: bool | None = None
    geoip_status: Literal["active", "inactive", "mismatch", "pending", "unverified"] | None = None
    actual_timezone: str | None = None
    actual_locale: str | None = None
    idle_timeout: float | None = None
    shared_browser_running: bool | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "engine": self.engine,
            "status": self.status,
            "checked_at": self.checked_at,
            "duration_ms": self.duration_ms,
            "error_code": self.error_code,
            "service_version": self.service_version,
            "browser_version": self.browser_version,
            "client_version": self.client_version,
            "geoip_requested": self.geoip_requested,
            "geoip_status": self.geoip_status,
            "actual_timezone": self.actual_timezone,
            "actual_locale": self.actual_locale,
            "idle_timeout": self.idle_timeout,
            "shared_browser_running": self.shared_browser_running,
        }
        if self.extra:
            data.update(self.extra)
        return data


class CollectionEngine(ABC):
    id: str
    capabilities: EngineCapabilities

    @abstractmethod
    def total_timeout(self, config: Mapping | None) -> float:
        """Outer timeout budget covering all phases plus bounded cleanup."""

    @abstractmethod
    async def fetch(self, request: FetchRequest, config: Mapping | None) -> FetchResult:
        """Fetch raw response bytes for a fixed whitelisted source."""

    @abstractmethod
    async def check(self, config: Mapping | None) -> EngineCheckResult:
        """Verify engine reachability, version and runtime status."""

    async def aclose(self) -> None:
        return None
