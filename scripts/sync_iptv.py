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
import time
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


BLOCKED_HOSTS = frozenset(
    {"bp-resource-dfl.bestv.cn", "ali-m-l.cztv.com", "live.264788.xyz"}
)
BLOCKED_VOD_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov")


def _is_blocked_stream_url(url: str) -> bool:
    """Reject campus-only (*.edu.cn), looping hosts, static VOD files, and bad IPs."""
    try:
        path_lower = urllib.parse.urlsplit(url.strip()).path.lower()
    except ValueError:
        path_lower = ""
    if path_lower.endswith(BLOCKED_VOD_EXTENSIONS):
        return True
    host, ip_obj = _parse_host_ip(url)
    if host and (host == "edu.cn" or host.endswith(".edu.cn") or host in BLOCKED_HOSTS):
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


_RAW_GITHUB_RE = re.compile(
    r"^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/(?:refs/heads/)?([^/]+)/(.+)$"
)


def _expand_mirror_urls(url: str) -> list[str]:
    """Return primary URL plus jsDelivr/GitHub raw mirrors when applicable."""
    clean = url.strip()
    urls = [clean]
    match = _RAW_GITHUB_RE.match(clean)
    if match:
        owner, repo, branch, path = match.groups()
        urls.extend(
            [
                f"https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{path}",
                f"https://fastly.jsdelivr.net/gh/{owner}/{repo}@{branch}/{path}",
                f"https://github.com/{owner}/{repo}/raw/{branch}/{path}",
            ]
        )
    return urls


def fetch_text(url: str, timeout: int, retries: int = 3) -> str:
    """Download a playlist URL with retries, mirror failover, and encoding fallback."""
    retry_delays = (2, 4)
    last_exc: Exception | None = None
    raw = b""
    candidates = _expand_mirror_urls(url)
    downloaded = False

    for idx, candidate_url in enumerate(candidates):
        max_attempts = max(1, retries) if idx == 0 else 2
        for attempt in range(max_attempts):
            req = urllib.request.Request(
                candidate_url,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                downloaded = True
                if idx > 0:
                    LOGGER.info("Fetched via mirror failover: %s", candidate_url)
                break
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt + 1 >= max_attempts:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt + 1 >= max_attempts:
                    break
            time.sleep(retry_delays[min(attempt, len(retry_delays) - 1)])
        if downloaded:
            break

    if not downloaded:
        if last_exc is not None:
            raise last_exc
        raise OSError(f"Failed to fetch {url}")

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


def validate_hls_manifest(
    body: str,
    base_url: str,
    now_utc: dt.datetime | None = None,
) -> tuple[bool, bool, str]:
    """Validate that an HLS manifest represents an active live stream (not VOD/looping)."""
    text = body.lstrip("\ufeff")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].upper().startswith("#EXTM3U"):
        return False, False, "not an EXTM3U manifest"

    upper_text = text.upper()
    if "#EXT-X-ENDLIST" in upper_text:
        return False, False, "static VOD manifest (EXT-X-ENDLIST)"
    if "/material/" in text.lower():
        return False, False, "looping material promo stream"

    pdt_match = re.search(
        r"#EXT-X-PROGRAM-DATE-TIME:\s*(\d{4}-\d{2}-\d{2})",
        text,
        re.IGNORECASE,
    )
    if pdt_match:
        try:
            manifest_date = dt.date.fromisoformat(pdt_match.group(1))
            ref_date = (now_utc or dt.datetime.now(dt.timezone.utc)).date()
            if ref_date - manifest_date > dt.timedelta(days=2):
                return False, False, f"stale manifest date {pdt_match.group(1)}"
        except ValueError:
            pass

    has_media = any(ln.upper().startswith("#EXTINF:") for ln in lines)
    has_master = any(ln.upper().startswith("#EXT-X-STREAM-INF:") for ln in lines)
    if not (has_media or has_master):
        return False, False, "no EXTINF or EXT-X-STREAM-INF entries"

    uses_https = base_url.strip().lower().startswith("https://")
    if has_master:
        expect_variant = False
        for ln in lines:
            if ln.upper().startswith("#EXT-X-STREAM-INF:"):
                expect_variant = True
            elif expect_variant and not ln.startswith("#"):
                variant_url = urllib.parse.urljoin(base_url, ln)
                if variant_url.lower().startswith("https://"):
                    uses_https = True
                expect_variant = False

    return True, uses_https, "ok"


def _extract_first_hls_target(lines: list[str], base_url: str, after_tag: str | None = None) -> str | None:
    waiting = after_tag is None
    for ln in lines:
        if after_tag and ln.upper().startswith(after_tag):
            waiting = True
            continue
        if waiting and not ln.startswith("#"):
            return urllib.parse.urljoin(base_url, ln)
    return None


def _fetch_url_head(
    url: str,
    timeout: int,
    max_bytes: int = 32768,
    use_range: bool = False,
) -> tuple[int, str, str, bytes]:
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if use_range:
        headers["Range"] = "bytes=0-1023"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = str(resp.geturl())
        if _is_blocked_stream_url(final_url):
            return 403, final_url, "", b""
        status = int(getattr(resp, "status", 200))
        ctype = str(resp.headers.get("Content-Type", "")).lower()
        data = resp.read(max_bytes)
        return status, final_url, ctype, data


def probe_ipv4_stream(url: str, timeout: int = 4) -> tuple[bool, bool, float]:
    """Probe an IPv4 stream URL, checking HLS liveness and first media segment."""
    start = time.monotonic()
    lower = url.strip().lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return False, False, 0.0

    try:
        status, final_url, ctype, data = _fetch_url_head(url, timeout=timeout)
        latency_ms = (time.monotonic() - start) * 1000.0
        if status not in (200, 206):
            return False, False, latency_ms

        decoded = data.decode("utf-8", errors="replace").lstrip("\ufeff")
        looks_like_hls = (
            decoded.upper().startswith("#EXTM3U")
            or ".m3u8" in final_url.lower()
            or "mpegurl" in ctype
        )
        if looks_like_hls:
            valid, uses_https, _ = validate_hls_manifest(decoded, final_url)
            if not valid:
                return False, uses_https, latency_ms

            lines = [ln.strip() for ln in decoded.splitlines() if ln.strip()]
            media_url = final_url
            media_lines = lines
            if any(ln.upper().startswith("#EXT-X-STREAM-INF:") for ln in lines):
                variant_url = _extract_first_hls_target(lines, final_url, after_tag="#EXT-X-STREAM-INF:")
                if not variant_url or _is_blocked_stream_url(variant_url):
                    return False, uses_https, latency_ms
                v_status, v_final, _, v_data = _fetch_url_head(variant_url, timeout=min(timeout, 4))
                if v_status not in (200, 206):
                    return False, uses_https, latency_ms
                v_text = v_data.decode("utf-8", errors="replace").lstrip("\ufeff")
                v_valid, v_https, _ = validate_hls_manifest(v_text, v_final)
                if not v_valid:
                    return False, uses_https or v_https, latency_ms
                uses_https = uses_https or v_https
                media_url = v_final
                media_lines = [ln.strip() for ln in v_text.splitlines() if ln.strip()]

            seg_url = _extract_first_hls_target(media_lines, media_url)
            if not seg_url or _is_blocked_stream_url(seg_url):
                return False, uses_https, latency_ms
            seg_status, _, _, seg_data = _fetch_url_head(
                seg_url,
                timeout=min(timeout, 3),
                max_bytes=1024,
                use_range=True,
            )
            return (seg_status in (200, 206) and len(seg_data) > 0), uses_https, latency_ms

        if (
            ctype.startswith("video/")
            or ctype.startswith("audio/")
            or ctype.startswith("application/octet-stream")
        ) and len(data) >= 512:
            return True, final_url.lower().startswith("https://"), latency_ms

        return False, False, latency_ms
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False, False, (time.monotonic() - start) * 1000.0


def _read_previous_m3u_urls(m3u_path: Path) -> dict[str, str]:
    """Read first stream URL per channel from an existing M3U playlist."""
    if not m3u_path.exists():
        return {}
    try:
        entries = parse_playlist(m3u_path.read_text(encoding="utf-8"))
    except OSError:
        return {}
    result: dict[str, str] = {}
    for display_name, _, stream_url in entries:
        if display_name and display_name not in result:
            result[display_name] = stream_url
    return result


def verify_ipv4_buckets(
    matcher: ChannelMatcher,
    buckets: dict[str, dict[str, list[str]]],
    max_candidates_per_channel: int = 16,
    timeout: int = 4,
    previous_urls: dict[str, str] | None = None,
) -> tuple[dict[str, dict[str, list[str]]], set[str]]:
    """Probe IPv4 stream candidates concurrently and prefer fast, live, plain-HTTP streams."""
    candidates_by_ch: dict[str, list[str]] = {}
    unique_urls: list[str] = []
    seen_unique: set[str] = set()

    for ch in matcher.ordered_channels:
        raw_v4 = buckets.get(ch.name, {}).get("ipv4", [])
        if not raw_v4:
            continue
        ordered = sorted(raw_v4, key=lambda u: _stream_priority_key(u, "ipv4"))
        prev_u = previous_urls.get(ch.name) if previous_urls else None
        if prev_u and prev_u in ordered:
            ordered = [prev_u] + [u for u in ordered if u != prev_u]
        cands = ordered[:max_candidates_per_channel]
        candidates_by_ch[ch.name] = cands
        for u in cands:
            if u not in seen_unique:
                seen_unique.add(u)
                unique_urls.append(u)

    probe_results: dict[str, tuple[bool, bool, float]] = {}
    if unique_urls:
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
            future_map = {pool.submit(probe_ipv4_stream, u, timeout): u for u in unique_urls}
            for fut in concurrent.futures.as_completed(future_map):
                u = future_map[fut]
                try:
                    probe_results[u] = fut.result()
                except Exception:
                    probe_results[u] = (False, False, float(timeout * 1000))

    updated: dict[str, dict[str, list[str]]] = {}
    for ch_name, ch_bucket in buckets.items():
        updated[ch_name] = {
            "ipv4": list(ch_bucket.get("ipv4", [])),
            "ipv6": list(ch_bucket.get("ipv6", [])),
        }

    verified_channels: set[str] = set()
    for ch_name, cands in candidates_by_ch.items():
        tier0: list[str] = []
        tier1: list[tuple[float, str]] = []
        tier2: list[tuple[float, str]] = []
        for u in cands:
            ok, uses_https, latency = probe_results.get(u, (False, False, 9999.0))
            if not ok:
                continue
            if not uses_https and latency <= 2000.0:
                tier0.append(u)
            elif not uses_https:
                tier1.append((latency, u))
            else:
                tier2.append((latency, u))

        tier1.sort(key=lambda item: item[0])
        tier2.sort(key=lambda item: item[0])
        verified = tier0 + [u for _, u in tier1] + [u for _, u in tier2]
        if verified:
            updated[ch_name]["ipv4"] = verified
            verified_channels.add(ch_name)
        else:
            updated[ch_name]["ipv4"] = cands

    LOGGER.info(
        "Live-verified IPv4 streams for %d/%d matched channels (%d unique URLs probed).",
        len(verified_channels),
        len(candidates_by_ch),
        len(unique_urls),
    )
    return updated, verified_channels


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
            v4_urls = ch_bucket.get("ipv4", [])[:max_streams_per_channel]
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
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, max(1, len(sources)))) as pool:
        futures = [pool.submit(_fetch_one, src) for src in sources]
        # Preserve source order when merging streams.
        ordered_results: dict[str, tuple[SourceSpec, str | None, str]] = {}
        for fut in concurrent.futures.as_completed(futures):
            src_obj, content, err = fut.result()
            ordered_results[src_obj.name] = (src_obj, content, err)
        for src in sources:
            fetched.append(ordered_results[src.name])

    for src_idx, (src, text, err) in enumerate(fetched):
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
        if src_idx > 0 and src.ip_version in ("ipv4", "auto"):
            entries = sorted(
                entries,
                key=lambda item: 0 if item[2].strip().lower().startswith("http://") else 1,
            )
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
    check_ipv4: bool = False,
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

    verified_ipv4_channels: set[str] = set()
    if check_ipv4:
        prev_ipv4 = _read_previous_m3u_urls(output_dir / "ipv4.m3u")
        buckets, verified_ipv4_channels = verify_ipv4_buckets(
            matcher=matcher,
            buckets=buckets,
            previous_urls=prev_ipv4,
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

    failed_sources = [s for s in source_results if not s.ok]
    primary_failed = bool(source_results and not source_results[0].ok)
    if not force and prev_status and failed_sources:
        prev_matched = int(prev_status.get("matched_channel_count", 0))
        prev_v4 = int(prev_status.get("ipv4_streams", 0))
        prev_v6 = int(prev_status.get("ipv6_streams", 0))
        prev_primary_ok = bool(prev_status.get("primary_source_ok", prev_matched >= 20))
        severe_drop = (
            (primary_failed and prev_primary_ok)
            or len(build.matched_channels) < int(prev_matched * 0.8)
            or (prev_v4 > 0 and build.ipv4_streams == 0)
            or (prev_v6 > 0 and build.ipv6_streams == 0)
        )
        if severe_drop:
            LOGGER.warning(
                "Partial upstream outage (%d/%d sources failed; matched %d vs previous %d); "
                "keeping existing healthy playlists.",
                len(failed_sources),
                len(source_results),
                len(build.matched_channels),
                prev_matched,
            )
            prev_total = int(prev_status.get("total_streams", 0))
            print(f"changed=false total_streams={prev_total}")
            _write_github_output(github_output_path, changed=False, total_streams=prev_total)
            return False, 0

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
        "ipv4_verified_channels": len(verified_ipv4_channels),
        "primary_source_ok": not primary_failed,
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
        help="Probe all HTTP(S) stream URLs (not recommended for IPv6 on overseas runners)",
    )
    parser.add_argument(
        "--check-ipv4",
        action="store_true",
        help="Live-probe IPv4 HLS manifests and segments to filter dead or looping streams",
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
        check_ipv4=args.check_ipv4,
        github_output_path=args.github_output,
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
