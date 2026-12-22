#!/usr/bin/env python3
"""Synchronize upstream IPv4/IPv6 IPTV playlists and filter to configured channels.

Uses only the Python standard library so it runs cleanly in GitHub Actions or locally
without third-party package dependencies.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import html
import ipaddress
import json
import logging
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

LOGGER = logging.getLogger("sync_iptv")

SUPPORTED_SCHEMES = ("http://", "https://", "rtmp://", "rtsp://")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_BRACKET_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】")
_TAG_RE = re.compile(
    r"超高清|蓝光|超清|高清|标清|普清|备用源|备用|线路\s*\d*"
    r"|(?<![A-Z0-9])备\d*(?![A-Z0-9])"
    r"|FHD|UHD|HD|SD|1080P|720P|4K|50FPS|25FPS|IPV6|IPV4"
)
_STRIP_CHARS_RE = re.compile(r"[\s\-_./·|]+")
_TVG_NAME_RE = re.compile(r'tvg-name="([^"]*)"', re.IGNORECASE)
_CCTV5_PLUS_RE = re.compile(r"CCTV\s*[-_]?\s*5\s*(?:\+|PLUS)")
_CCTV_4K_RE = re.compile(r"CCTV\s*[-_]?\s*4(?:\s*[-_]?\s*4)?\s*K(?![A-Z0-9])")
_CCTV_8K_RE = re.compile(r"CCTV\s*[-_]?\s*8(?:\s*[-_]?\s*8)?\s*K(?![A-Z0-9])")
_CCTV4_RE = re.compile(r"CCTV\s*[-_]?\s*4(?![0-9])")


@dataclass(frozen=True)
class ChannelSpec:
    """Target channel configuration loaded from config/channels.json."""

    group: str
    name: str
    tvg_name: str
    logo: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class SourceSpec:
    """Upstream playlist source configuration loaded from config/sources.json."""

    name: str
    url: str
    ip_version: str = "auto"
    enabled: bool = True


@dataclass
class SourceResult:
    """Fetch summary for a single upstream source."""

    name: str
    url: str
    ip_version: str
    ok: bool
    raw_entries: int = 0
    matched_entries: int = 0
    error: str = ""


@dataclass
class BuildResult:
    """Generated playlist contents and matching statistics."""

    playlist_files: dict[str, str]
    content_hash: str
    matched_channels: list[str]
    missing_channels: list[str]
    total_streams: int
    ipv4_streams: int
    ipv6_streams: int
    channel_details: list[dict[str, object]] = field(default_factory=list)


def normalize_channel_name(raw_name: str) -> str:
    """Normalize a channel display name while keeping distinct channels separate."""
    if not raw_name:
        return ""

    text = unicodedata.normalize("NFKC", raw_name).strip().upper()

    # Protect distinct CCTV variants before stripping symbols or resolution tags.
    if _CCTV5_PLUS_RE.search(text) or "体育赛事" in text:
        return "CCTV5+"
    if _CCTV_4K_RE.search(text):
        return "CCTV4K"
    if _CCTV_8K_RE.search(text):
        return "CCTV8K"
    if _CCTV4_RE.search(text) and ("欧洲" in text or "美洲" in text):
        return "CCTV4INTL"

    text = _BRACKET_RE.sub("", text)
    text = _TAG_RE.sub("", text)
    text = _STRIP_CHARS_RE.sub("", text)
    if text.endswith("频道"):
        text = text[:-2]
    return text


def classify_ip_version(url: str, source_hint: str = "auto") -> str:
    """Classify a stream URL as 'ipv4' or 'ipv6' using host literal then hints."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        host = (parsed.hostname or "").strip()
    except ValueError:
        host = ""

    if host:
        # Strip IPv6 zone index if present (e.g. fe80::1%eth0).
        host_no_zone = host.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(host_no_zone)
            return "ipv6" if ip_obj.version == 6 else "ipv4"
        except ValueError:
            pass

    hint = source_hint.lower().strip()
    if hint in ("ipv4", "ipv6"):
        return hint

    tokens = re.split(r"[^a-z0-9]+", url.lower())
    if "ipv6" in tokens or "v6" in tokens:
        return "ipv6"
    return "ipv4"


def parse_playlist(text: str) -> list[tuple[str, str, str]]:
    """Parse M3U or TXT playlist text into (display_name, tvg_name, stream_url)."""
    if not text:
        return []

    cleaned_text = text.lstrip("\ufeff")
    lines = [line.strip() for line in cleaned_text.splitlines() if line.strip()]
    if not lines:
        return []

    is_m3u = any(
        line.upper().startswith("#EXTM3U") or line.upper().startswith("#EXTINF")
        for line in lines[:20]
    )

    entries: list[tuple[str, str, str]] = []
    if is_m3u:
        pending_name = ""
        pending_tvg = ""
        for line in lines:
            upper = line.upper()
            if upper.startswith("#EXTINF"):
                tvg_match = _TVG_NAME_RE.search(line)
                pending_tvg = tvg_match.group(1).strip() if tvg_match else ""
                if "," in line:
                    pending_name = line.rsplit(",", 1)[1].strip()
                else:
                    pending_name = pending_tvg
            elif line.startswith("#"):
                continue
            else:
                if _is_supported_stream_url(line):
                    display_name = pending_name or pending_tvg
                    entries.append((display_name, pending_tvg, line))
                pending_name = ""
                pending_tvg = ""
        return entries

    for line in lines:
        if line.startswith("#") or ",#genre#" in line.lower():
            continue
        if "," not in line:
            continue
        name_part, url_part = line.split(",", 1)
        display_name = name_part.strip()
        stream_url = url_part.strip()
        # TXT lines sometimes separate backup streams with '#'.
        for candidate in stream_url.split("#"):
            candidate = candidate.strip()
            if _is_supported_stream_url(candidate) and display_name:
                entries.append((display_name, "", candidate))
    return entries


def _parse_host_ip(url: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    """Extract lowercase hostname and optional parsed IP literal from a stream URL."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return "", None
    if not host:
        return "", None
    host_no_zone = host.split("%", 1)[0]
    try:
        return host, ipaddress.ip_address(host_no_zone)
    except ValueError:
        return host, None


def _is_blocked_stream_url(url: str) -> bool:
    """Reject campus-only (*.edu.cn) and non-routable multicast/loopback/link-local streams."""
    host, ip_obj = _parse_host_ip(url)
    if host and (host == "edu.cn" or host.endswith(".edu.cn")):
        return True
    if ip_obj is not None and (
        ip_obj.is_multicast or ip_obj.is_loopback or ip_obj.is_link_local
    ):
        return True
    return False


def _is_supported_stream_url(url: str) -> bool:
    lower = url.strip().lower()
    if not any(lower.startswith(scheme) for scheme in SUPPORTED_SCHEMES):
        return False
    return not _is_blocked_stream_url(url)


def _stream_priority_key(url: str, ip_ver: str) -> int:
    """Prefer plain HTTP and native IPv6 literals for broad TV & Android 6 compatibility."""
    is_http = url.strip().lower().startswith("http://")
    _, ip_obj = _parse_host_ip(url)
    is_v6_literal = ip_obj is not None and ip_obj.version == 6
    if ip_ver == "ipv6":
        if is_v6_literal and is_http:
            return 0
        if is_http:
            return 1
        if is_v6_literal:
            return 2
        return 3
    return 0 if is_http else 1


class ChannelMatcher:
    """Strict whitelist matcher built from config/channels.json."""

    def __init__(self, groups: list[tuple[str, list[ChannelSpec]]]) -> None:
        self.groups = groups
        self.ordered_channels: list[ChannelSpec] = [
            ch for _, channels in groups for ch in channels
        ]
        self._alias_map: dict[str, ChannelSpec] = {}
        for channel in self.ordered_channels:
            candidates = list(channel.aliases) + [channel.name, channel.tvg_name]
            for alias in candidates:
                key = normalize_channel_name(alias)
                if key and key not in self._alias_map:
                    self._alias_map[key] = channel

    @classmethod
    def from_file(cls, path: Path) -> "ChannelMatcher":
        data = json.loads(path.read_text(encoding="utf-8"))
        groups: list[tuple[str, list[ChannelSpec]]] = []
        for group_obj in data.get("groups", []):
            group_name = str(group_obj["name"]).strip()
            specs: list[ChannelSpec] = []
            for item in group_obj.get("channels", []):
                specs.append(
                    ChannelSpec(
                        group=group_name,
                        name=str(item["name"]).strip(),
                        tvg_name=str(item.get("tvg_name") or item["name"]).strip(),
                        logo=str(item.get("logo", "")).strip(),
                        aliases=tuple(str(a).strip() for a in item.get("aliases", [])),
                    )
                )
            groups.append((group_name, specs))
        return cls(groups)

    def match(self, display_name: str, tvg_name: str = "") -> ChannelSpec | None:
        """Return matching ChannelSpec or None if the channel is not whitelisted."""
        for candidate in (display_name, tvg_name):
            key = normalize_channel_name(candidate)
            if key and key in self._alias_map:
                return self._alias_map[key]
        return None


def load_sources(path: Path) -> tuple[int, int, str, list[SourceSpec]]:
    """Load upstream source configuration from config/sources.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    timeout = int(data.get("timeout_seconds", 20))
    max_per_channel = int(data.get("max_streams_per_channel", 6))
    epg_url = str(data.get("epg_url", "")).strip()
    sources = [
        SourceSpec(
            name=str(item["name"]).strip(),
            url=str(item["url"]).strip(),
            ip_version=str(item.get("ip_version", "auto")).strip().lower(),
            enabled=bool(item.get("enabled", True)),
        )
        for item in data.get("sources", [])
        if item.get("enabled", True)
    ]
    return timeout, max_per_channel, epg_url, sources


def fetch_text(url: str, timeout: int) -> str:
    """Download a playlist URL with UTF-8/GB18030 decoding fallback."""
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def probe_stream(url: str, timeout: int = 5) -> bool:
    """Optional lightweight reachability check for HTTP/HTTPS streams."""
    lower = url.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return True
    req = urllib.request.Request(
        url,
        headers={"User-Agent": DEFAULT_USER_AGENT, "Range": "bytes=0-1024"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 400
    except Exception:
        return False


def compute_content_hash(playlist_files: dict[str, str]) -> str:
    """Compute deterministic SHA-256 across all generated playlist contents."""
    hasher = hashlib.sha256()
    for filename in sorted(playlist_files):
        hasher.update(filename.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(playlist_files[filename].encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


def build_playlists(
    matcher: ChannelMatcher,
    buckets: dict[str, dict[str, list[str]]],
    epg_url: str,
    max_streams_per_channel: int,
) -> BuildResult:
    """Render deterministic ipv4.m3u and ipv6.m3u files in exact configured channel order."""
    m3u_header = f'#EXTM3U x-tvg-url="{epg_url}"\n' if epg_url else "#EXTM3U\n"

    ipv4_m3u: list[str] = [m3u_header]
    ipv6_m3u: list[str] = [m3u_header]

    matched_channels: list[str] = []
    missing_channels: list[str] = []
    channel_details: list[dict[str, object]] = []
    total_ipv4 = 0
    total_ipv6 = 0

    for group_name, channels in matcher.groups:
        for ch in channels:
            ch_bucket = buckets.get(ch.name, {})
            v4_urls = sorted(
                ch_bucket.get("ipv4", []),
                key=lambda u: _stream_priority_key(u, "ipv4"),
            )[:max_streams_per_channel]
            v6_urls = sorted(
                ch_bucket.get("ipv6", []),
                key=lambda u: _stream_priority_key(u, "ipv6"),
            )[:max_streams_per_channel]
            total_count = len(v4_urls) + len(v6_urls)

            if total_count == 0:
                missing_channels.append(ch.name)
                channel_details.append(
                    {
                        "group": group_name,
                        "name": ch.name,
                        "ipv4_count": 0,
                        "ipv6_count": 0,
                        "total_count": 0,
                        "present": False,
                    }
                )
                continue

            matched_channels.append(ch.name)
            total_ipv4 += len(v4_urls)
            total_ipv6 += len(v6_urls)
            channel_details.append(
                {
                    "group": group_name,
                    "name": ch.name,
                    "ipv4_count": len(v4_urls),
                    "ipv6_count": len(v6_urls),
                    "total_count": total_count,
                    "present": True,
                }
            )

            extinf = (
                f'#EXTINF:-1 tvg-name="{ch.tvg_name}" '
                f'tvg-logo="{ch.logo}" group-title="{group_name}",{ch.name}\n'
            )

            for url in v4_urls:
                ipv4_m3u.append(extinf)
                ipv4_m3u.append(f"{url}\n")

            for url in v6_urls:
                ipv6_m3u.append(extinf)
                ipv6_m3u.append(f"{url}\n")

    playlist_files = {
        "ipv4.m3u": "".join(ipv4_m3u),
        "ipv6.m3u": "".join(ipv6_m3u),
    }

    return BuildResult(
        playlist_files=playlist_files,
        content_hash=compute_content_hash(playlist_files),
        matched_channels=matched_channels,
        missing_channels=missing_channels,
        total_streams=total_ipv4 + total_ipv6,
        ipv4_streams=total_ipv4,
        ipv6_streams=total_ipv6,
        channel_details=channel_details,
    )


def collect_from_sources(
    sources: list[SourceSpec],
    matcher: ChannelMatcher,
    timeout: int,
    check_streams: bool = False,
) -> tuple[dict[str, dict[str, list[str]]], list[SourceResult]]:
    """Download, parse, and filter all enabled upstream sources."""
    buckets: dict[str, dict[str, list[str]]] = {}
    seen_urls: dict[str, dict[str, set[str]]] = {}
    source_results: list[SourceResult] = []

    def _fetch_one(src: SourceSpec) -> tuple[SourceSpec, str | None, str]:
        try:
            content = fetch_text(src.url, timeout=timeout)
            return src, content, ""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return src, None, str(exc)

    fetched: list[tuple[SourceSpec, str | None, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(sources)))) as pool:
        futures = [pool.submit(_fetch_one, src) for src in sources]
        # Preserve source order when merging streams.
        ordered_results: dict[str, tuple[SourceSpec, str | None, str]] = {}
        for fut in concurrent.futures.as_completed(futures):
            src_obj, content, err = fut.result()
            ordered_results[src_obj.name] = (src_obj, content, err)
        for src in sources:
            fetched.append(ordered_results[src.name])

    for src, text, err in fetched:
        if text is None:
            LOGGER.warning("Source failed [%s]: %s", src.name, err)
            source_results.append(
                SourceResult(
                    name=src.name,
                    url=src.url,
                    ip_version=src.ip_version,
                    ok=False,
                    error=err,
                )
            )
            continue

        entries = parse_playlist(text)
        matched_count = 0
        for display_name, tvg_name, stream_url in entries:
            spec = matcher.match(display_name, tvg_name)
            if spec is None:
                continue

            ip_ver = classify_ip_version(stream_url, src.ip_version)
            ch_seen = seen_urls.setdefault(spec.name, {"ipv4": set(), "ipv6": set()})
            if stream_url in ch_seen[ip_ver]:
                continue

            if check_streams and not probe_stream(stream_url):
                continue

            ch_seen[ip_ver].add(stream_url)
            ch_bucket = buckets.setdefault(spec.name, {"ipv4": [], "ipv6": []})
            ch_bucket[ip_ver].append(stream_url)
            matched_count += 1

        LOGGER.info(
            "Source [%s]: parsed %d entries, matched %d whitelisted streams",
            src.name,
            len(entries),
            matched_count,
        )
        source_results.append(
            SourceResult(
                name=src.name,
                url=src.url,
                ip_version=src.ip_version,
                ok=True,
                raw_entries=len(entries),
                matched_entries=matched_count,
            )
        )

    return buckets, source_results


def render_dashboard_html(status: dict[str, object]) -> str:
    """Render a standalone Chinese subscription dashboard for GitHub/Cloudflare Pages."""
    updated_at = html.escape(str(status.get("updated_at_beijing", "")))
    matched_count = int(status.get("matched_channel_count", 0))
    configured_count = int(status.get("configured_channel_count", 0))
    ipv4_streams = int(status.get("ipv4_streams", 0))
    ipv6_streams = int(status.get("ipv6_streams", 0))
    content_hash = html.escape(str(status.get("content_hash", ""))[:12])

    channel_rows = []
    for ch in status.get("channels", []):
        if not isinstance(ch, dict):
            continue
        name = html.escape(str(ch.get("name", "")))
        group = html.escape(str(ch.get("group", "")))
        v4 = int(ch.get("ipv4_count", 0))
        v6 = int(ch.get("ipv6_count", 0))
        present = bool(ch.get("present", False))
        badge_cls = "badge-ok" if present else "badge-miss"
        badge_text = f"可用 (v4:{v4} / v6:{v6})" if present else "暂缺（已略过）"
        channel_rows.append(
            f"<tr><td>{group}</td><td><strong>{name}</strong></td>"
            f'<td><span class="badge {badge_cls}">{badge_text}</span></td></tr>'
        )

    source_rows = []
    for src in status.get("sources", []):
        if not isinstance(src, dict):
            continue
        name = html.escape(str(src.get("name", "")))
        ip_ver = html.escape(str(src.get("ip_version", "")).upper())
        ok = bool(src.get("ok", False))
        matched = int(src.get("matched_entries", 0))
        raw = int(src.get("raw_entries", 0))
        err = html.escape(str(src.get("error", "")))
        status_html = (
            f'<span class="badge badge-ok">正常 · 命中 {matched}/{raw}</span>'
            if ok
            else f'<span class="badge badge-miss">失败 · {err}</span>'
        )
        source_rows.append(
            f"<tr><td>{name}</td><td>{ip_ver}</td><td>{status_html}</td></tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>IPTV 定制直播源订阅中心</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --ok: #22c55e;
      --miss: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
      padding: 24px 16px 48px;
    }}
    .container {{ max-width: 960px; margin: 0 auto; }}
    h1 {{ margin: 0 0 8px; font-size: 1.75rem; }}
    .sub {{ color: var(--muted); margin-bottom: 24px; font-size: 0.95rem; }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      margin-bottom: 24px;
    }}
    .stat {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
    }}
    .stat-label {{ color: var(--muted); font-size: 0.85rem; }}
    .stat-val {{ font-size: 1.35rem; font-weight: 700; margin-top: 4px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px 20px;
      margin-bottom: 20px;
    }}
    .card h2 {{ margin: 0 0 12px; font-size: 1.15rem; }}
    .link-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      padding: 10px 0;
      border-bottom: 1px solid var(--border);
    }}
    .link-row:last-child {{ border-bottom: none; }}
    .link-tag {{
      min-width: 140px;
      font-weight: 600;
      color: var(--accent);
    }}
    .link-url {{
      flex: 1;
      min-width: 220px;
      background: #0f172a;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.85rem;
      overflow-x: auto;
      white-space: nowrap;
    }}
    button.copy-btn {{
      background: var(--accent);
      color: #0f172a;
      border: none;
      border-radius: 8px;
      padding: 8px 14px;
      font-weight: 600;
      cursor: pointer;
    }}
    button.copy-btn:hover {{ opacity: 0.9; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.92rem; }}
    th, td {{ text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-weight: 600; }}
    .badge {{
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.8rem;
      font-weight: 600;
    }}
    .badge-ok {{ background: rgba(34, 197, 94, 0.15); color: var(--ok); }}
    .badge-miss {{ background: rgba(245, 158, 11, 0.15); color: var(--miss); }}
    ol {{ margin: 8px 0 0; padding-left: 20px; color: #e2e8f0; }}
    li {{ margin-bottom: 6px; }}
  </style>
</head>
<body>
  <div class="container">
    <h1>IPTV 定制直播源订阅中心</h1>
    <div class="sub">每 6 小时自动同步上游并严格筛选指定频道 · 仅在目标频道变动时更新 · 指纹 {content_hash}</div>

    <div class="stats">
      <div class="stat">
        <div class="stat-label">上次同步时间（北京时间）</div>
        <div class="stat-val" style="font-size:1.05rem;">{updated_at}</div>
      </div>
      <div class="stat">
        <div class="stat-label">已匹配频道</div>
        <div class="stat-val">{matched_count} / {configured_count}</div>
      </div>
      <div class="stat">
        <div class="stat-label">IPv4 线路数</div>
        <div class="stat-val">{ipv4_streams}</div>
      </div>
      <div class="stat">
        <div class="stat-label">IPv6 线路数</div>
        <div class="stat-val">{ipv6_streams}</div>
      </div>
    </div>

    <div class="card">
      <h2>固定订阅地址（小米电视只需填写一次）</h2>
      <div id="links"></div>
    </div>

    <div class="card">
      <h2>小米电视使用说明</h2>
      <ol>
        <li>如果家里宽带已开启 IPv6，优先复制 <strong>IPv6 直播源 (M3U)</strong>；若仅支持 IPv4，请使用 <strong>IPv4 直播源 (M3U)</strong>。</li>
        <li>在小米电视安装播放器（推荐：<strong>影视仓 / OK影视 / TVBox / 酷9 / DIYP影音 / TiviMate</strong>）。</li>
        <li>在播放器“直播源/播放列表设置”中填入上方固定地址（建议开启“启动时自动更新”或“每 6 小时刷新”），以后无需 U 盘拷贝、无需重输地址。</li>
      </ol>
    </div>

    <div class="card">
      <h2>目标频道状态（共 {configured_count} 个）</h2>
      <table>
        <thead><tr><th>分组</th><th>频道</th><th>状态</th></tr></thead>
        <tbody>{''.join(channel_rows)}</tbody>
      </table>
    </div>

    <div class="card">
      <h2>上游源抓取详情</h2>
      <table>
        <thead><tr><th>源名称</th><th>类型</th><th>抓取结果</th></tr></thead>
        <tbody>{''.join(source_rows)}</tbody>
      </table>
    </div>
  </div>

  <script>
    (function () {{
      const base = window.location.href.split("#")[0].split("?")[0].replace(/index\\.html$/, "");
      const prefix = base.endsWith("/") ? base : base + "/";
      const items = [
        {{ label: "IPv4 直播源 (M3U)", file: "ipv4.m3u" }},
        {{ label: "IPv6 直播源 (M3U)", file: "ipv6.m3u" }}
      ];
      const container = document.getElementById("links");
      items.forEach(item => {{
        const url = prefix + item.file;
        const row = document.createElement("div");
        row.className = "link-row";
        row.innerHTML =
          `<div class="link-tag">${{item.label}}</div>` +
          `<div class="link-url">${{url}}</div>` +
          `<button class="copy-btn" type="button">复制地址</button>`;
        const btn = row.querySelector("button");
        btn.addEventListener("click", async () => {{
          try {{
            await navigator.clipboard.writeText(url);
            btn.textContent = "已复制";
            setTimeout(() => (btn.textContent = "复制地址"), 1500);
          }} catch (e) {{
            window.prompt("请手动复制订阅地址：", url);
          }}
        }});
        container.appendChild(row);
      }});
    }})();
  </script>
</body>
</html>
"""


def _read_previous_status(status_path: Path) -> dict[str, object] | None:
    if not status_path.exists():
        return None
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_github_output(github_output_path: Path | None, changed: bool, total_streams: int) -> None:
    if github_output_path is None:
        return
    with github_output_path.open("a", encoding="utf-8") as fh:
        fh.write(f"changed={'true' if changed else 'false'}\n")
        fh.write(f"total_streams={total_streams}\n")


def run_sync(
    config_dir: Path,
    output_dir: Path,
    force: bool = False,
    check_streams: bool = False,
    github_output_path: Path | None = None,
) -> tuple[bool, int]:
    """Execute one full sync cycle. Returns (changed, exit_code)."""
    channels_path = config_dir / "channels.json"
    sources_path = config_dir / "sources.json"

    matcher = ChannelMatcher.from_file(channels_path)
    timeout, max_per_channel, epg_url, sources = load_sources(sources_path)

    buckets, source_results = collect_from_sources(
        sources=sources,
        matcher=matcher,
        timeout=timeout,
        check_streams=check_streams,
    )

    build = build_playlists(
        matcher=matcher,
        buckets=buckets,
        epg_url=epg_url,
        max_streams_per_channel=max_per_channel,
    )

    status_path = output_dir / "status.json"
    prev_status = _read_previous_status(status_path)

    # Safety guard: never wipe out existing valid playlists on an empty upstream outage.
    if build.total_streams == 0 and prev_status and int(prev_status.get("total_streams", 0)) > 0:
        LOGGER.error(
            "All upstream sources yielded 0 matched streams; keeping existing valid playlists."
        )
        _write_github_output(github_output_path, changed=False, total_streams=0)
        return False, 1

    prev_hash = str(prev_status.get("content_hash", "")) if prev_status else ""
    all_outputs_exist = all(
        (output_dir / fname).exists()
        for fname in (*build.playlist_files.keys(), "status.json", "index.html")
    )

    if not force and all_outputs_exist and prev_hash == build.content_hash:
        LOGGER.info(
            "No changes detected in target channels (hash=%s). Skipping file writes.",
            build.content_hash[:12],
        )
        print(f"changed=false total_streams={build.total_streams}")
        _write_github_output(github_output_path, changed=False, total_streams=build.total_streams)
        return False, 0

    beijing_tz = dt.timezone(dt.timedelta(hours=8))
    now_beijing = dt.datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")

    status_payload: dict[str, object] = {
        "updated_at_beijing": now_beijing,
        "content_hash": build.content_hash,
        "configured_channel_count": len(matcher.ordered_channels),
        "matched_channel_count": len(build.matched_channels),
        "missing_channels": build.missing_channels,
        "total_streams": build.total_streams,
        "ipv4_streams": build.ipv4_streams,
        "ipv6_streams": build.ipv6_streams,
        "channels": build.channel_details,
        "sources": [
            {
                "name": s.name,
                "url": s.url,
                "ip_version": s.ip_version,
                "ok": s.ok,
                "raw_entries": s.raw_entries,
                "matched_entries": s.matched_entries,
                "error": s.error,
            }
            for s in source_results
        ],
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    for filename, content in build.playlist_files.items():
        (output_dir / filename).write_text(content, encoding="utf-8")

    status_path.write_text(
        json.dumps(status_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output_dir / "index.html").write_text(
        render_dashboard_html(status_payload),
        encoding="utf-8",
    )

    LOGGER.info(
        "Updated playlists: %d/%d channels matched (%d IPv4, %d IPv6), hash=%s",
        len(build.matched_channels),
        len(matcher.ordered_channels),
        build.ipv4_streams,
        build.ipv6_streams,
        build.content_hash[:12],
    )
    if build.missing_channels:
        LOGGER.info("Missing channels (omitted): %s", ", ".join(build.missing_channels))

    print(f"changed=true total_streams={build.total_streams}")
    _write_github_output(github_output_path, changed=True, total_streams=build.total_streams)
    return True, 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Sync and filter IPTV playlists.")
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=repo_root / "config",
        help="Path to directory containing channels.json and sources.json",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=repo_root / "output",
        help="Path to output directory for generated M3U/TXT/HTML files",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rewrite output files even if content_hash has not changed",
    )
    parser.add_argument(
        "--check-streams",
        action="store_true",
        help="Probe HTTP(S) stream URLs (not recommended on overseas GitHub runners)",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Optional path to $GITHUB_OUTPUT file for Actions step outputs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    args = parse_args(argv)
    _, exit_code = run_sync(
        config_dir=args.config_dir,
        output_dir=args.output_dir,
        force=args.force,
        check_streams=args.check_streams,
        github_output_path=args.github_output,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
