"""Unit tests for scripts/sync_iptv.py."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sync_iptv  # noqa: E402


class TestChannelMatching(unittest.TestCase):
    """Verify exact 28-channel whitelist matching and strict exclusions."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.matcher = sync_iptv.ChannelMatcher.from_file(REPO_ROOT / "config" / "channels.json")

    def test_configured_channel_count_and_order(self) -> None:
        names = [ch.name for ch in self.matcher.ordered_channels]
        expected = [
            "CCTV1",
            "CCTV2",
            "CCTV3",
            "CCTV4",
            "CCTV5",
            "CCTV6",
            "CCTV13",
            "CCTV15",
            "CCTV17",
            "北京卫视",
            "东方卫视",
            "东南卫视",
            "甘肃卫视",
            "广东卫视",
            "广西卫视",
            "贵州卫视",
            "海南卫视",
            "河北卫视",
            "湖北卫视",
            "湖南卫视",
            "吉林卫视",
            "江西卫视",
            "宁夏卫视",
            "四川卫视",
            "深圳卫视",
            "云南卫视",
            "浙江卫视",
            "黑龙江卫视",
        ]
        self.assertEqual(names, expected)
        self.assertEqual(len(names), 28)

    def test_all_whitelisted_aliases_match(self) -> None:
        cases = [
            ("CCTV-1 综合 HD [IPv6]", "CCTV1"),
            ("央视一套 超清", "CCTV1"),
            ("CCTV-2财经", "CCTV2"),
            ("CCTV3 综艺 1080P", "CCTV3"),
            ("CCTV-4 中文国际", "CCTV4"),
            ("CCTV-4亚洲", "CCTV4"),
            ("CCTV-5 体育", "CCTV5"),
            ("CCTV-6电影 50FPS", "CCTV6"),
            ("CCTV13 新闻频道", "CCTV13"),
            ("央视新闻", "CCTV13"),
            ("CCTV-15 音乐", "CCTV15"),
            ("CCTV-17 农业农村", "CCTV17"),
            ("BTV北京卫视 HD", "北京卫视"),
            ("上海东方卫视", "东方卫视"),
            ("福建东南卫视", "东南卫视"),
            ("甘肃卫视", "甘肃卫视"),
            ("广东卫视 超清", "广东卫视"),
            ("广西卫视", "广西卫视"),
            ("贵州卫视", "贵州卫视"),
            ("旅游卫视", "海南卫视"),
            ("海南卫视", "海南卫视"),
            ("河北卫视", "河北卫视"),
            ("湖北卫视", "湖北卫视"),
            ("湖南卫视 4K", "湖南卫视"),
            ("吉林卫视", "吉林卫视"),
            ("江西卫视", "江西卫视"),
            ("宁夏卫视", "宁夏卫视"),
            ("四川卫视", "四川卫视"),
            ("深圳卫视", "深圳卫视"),
            ("云南卫视", "云南卫视"),
            ("浙江卫视", "浙江卫视"),
            ("黑龙江卫视", "黑龙江卫视"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                spec = self.matcher.match(raw)
                self.assertIsNotNone(spec)
                assert spec is not None
                self.assertEqual(spec.name, expected)

    def test_unlisted_and_similar_channels_are_excluded(self) -> None:
        excluded = [
            "CCTV-5+",
            "CCTV5+ 体育赛事",
            "CCTV-5+体育赛事频道",
            "CCTV-4K",
            "CCTV-4 4K",
            "CCTV-8K",
            "CCTV-4 欧洲",
            "CCTV-4 中文国际(美洲)",
            "CCTV-7",
            "CCTV-8",
            "CCTV-10",
            "CCTV-14",
            "河南卫视",
            "安徽卫视",
            "江苏卫视",
            "广东体育",
            "翡翠台",
        ]
        for raw in excluded:
            with self.subTest(raw=raw):
                self.assertIsNone(self.matcher.match(raw))

    def test_tvg_name_fallback(self) -> None:
        spec = self.matcher.match("未知名称1", "CCTV-13")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.name, "CCTV13")


class TestParsingAndClassification(unittest.TestCase):
    """Verify M3U/TXT parsing and IPv4/IPv6 URL classification."""

    def test_parse_m3u_playlist(self) -> None:
        sample = """\ufeff#EXTM3U
#EXTINF:-1 tvg-name="CCTV-1" group-title="央视",CCTV1综合
http://1.2.3.4/cctv1.m3u8
#EXTINF:-1,CCTV5+
http://[2409:8087::1]/cctv5p.m3u8
#EXTINF:-1,BadLine
not_a_url
"""
        entries = sync_iptv.parse_playlist(sample)
        self.assertEqual(
            entries,
            [
                ("CCTV1综合", "CCTV-1", "http://1.2.3.4/cctv1.m3u8"),
                ("CCTV5+", "", "http://[2409:8087::1]/cctv5p.m3u8"),
            ],
        )

    def test_parse_txt_playlist(self) -> None:
        sample = """央视频道,#genre#
CCTV1,http://1.2.3.4/a.m3u8#https://example.com/b.m3u8
卫视频道,#genre#
湖南卫视,http://[2408:8000::1]/hn.m3u8
无效行没有链接
"""
        entries = sync_iptv.parse_playlist(sample)
        self.assertEqual(
            entries,
            [
                ("CCTV1", "", "http://1.2.3.4/a.m3u8"),
                ("CCTV1", "", "https://example.com/b.m3u8"),
                ("湖南卫视", "", "http://[2408:8000::1]/hn.m3u8"),
            ],
        )

    def test_classify_ip_version_prefers_ip_literal_over_source_hint(self) -> None:
        self.assertEqual(
            sync_iptv.classify_ip_version("http://[2409:8087:1::1]/live.m3u8", "ipv4"),
            "ipv6",
        )
        self.assertEqual(
            sync_iptv.classify_ip_version("http://223.5.5.5:8080/live.m3u8", "ipv6"),
            "ipv4",
        )
        self.assertEqual(
            sync_iptv.classify_ip_version("https://live.example.com/stream.m3u8", "ipv6"),
            "ipv6",
        )
        self.assertEqual(
            sync_iptv.classify_ip_version("https://v6.example.com/stream.m3u8", "auto"),
            "ipv6",
        )

    def test_blocks_edu_cn_and_multicast_streams(self) -> None:
        sample = """#EXTM3U
#EXTINF:-1,CCTV1
http://iptv.huuc.edu.cn/hls/cctv1hd.m3u8
#EXTINF:-1,CCTV2
http://ivi.bupt.edu.cn/hls/cctv2hd.m3u8
#EXTINF:-1,CCTV3
rtp://239.3.1.129:8008
#EXTINF:-1,CCTV4
http://239.3.1.130:8008/live.m3u8
#EXTINF:-1,CCTV13
http://ali-m-l.cztv.com/channels/lantian/channel21/1080p.m3u8
#EXTINF:-1,东方卫视
https://bp-resource-dfl.bestv.cn/148/3/video.m3u8
#EXTINF:-1,广东卫视
https://txmov2.a.kwimgs.com/upic/2023/01/26/09/sample.mp4
#EXTINF:-1,CCTV17
https://live.264788.xyz/channel/cctv17?livekey=abc
#EXTINF:-1,浙江卫视
https://ali-xwl.cztv.com/live/channel011080Plxw.m3u8
#EXTINF:-1,CCTV5
http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5-HQ/G_CCTV-5-HQ.m3u8
"""
        entries = sync_iptv.parse_playlist(sample)
        self.assertEqual(
            entries,
            [
                ("浙江卫视", "", "https://ali-xwl.cztv.com/live/channel011080Plxw.m3u8"),
                (
                    "CCTV5",
                    "",
                    "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5-HQ/G_CCTV-5-HQ.m3u8",
                ),
            ],
        )

    def test_stream_priority_prefers_source_order_for_ipv4_and_literals_for_ipv6(self) -> None:
        matcher = sync_iptv.ChannelMatcher.from_file(REPO_ROOT / "config" / "channels.json")
        buckets = {
            "CCTV1": {
                "ipv4": [
                    "https://ali-xwl.cztv.com/live/channel011080Plxw.m3u8",
                    "http://112.27.235.94:8000/hls/1/index.m3u8",
                ],
                "ipv6": [
                    "https://zby.130519.xyz/PLTV/11/224/3221225673/index.m3u8",
                    "http://[2409:8087:1e03:21::2]:6060/cms001/index.m3u8",
                ],
            }
        }
        result = sync_iptv.build_playlists(
            matcher=matcher,
            buckets=buckets,
            epg_url="https://live.fanmingming.com/e.xml",
            max_streams_per_channel=1,
        )
        self.assertIn(
            "https://ali-xwl.cztv.com/live/channel011080Plxw.m3u8",
            result.playlist_files["ipv4.m3u"],
        )
        self.assertNotIn("http://112.27.235.94:8000/hls/1/index.m3u8", result.playlist_files["ipv4.m3u"])
        self.assertIn(
            "http://[2409:8087:1e03:21::2]:6060/cms001/index.m3u8",
            result.playlist_files["ipv6.m3u"],
        )
        self.assertNotIn("https://zby.130519.xyz", result.playlist_files["ipv6.m3u"])


class TestSyncWorkflowAndChangeDetection(unittest.TestCase):
    """Verify missing channel omission, target-only change detection, and empty-fetch guard."""

    def _prepare_temp_workspace(self, tmp_dir: Path) -> tuple[Path, Path]:
        config_dir = tmp_dir / "config"
        output_dir = tmp_dir / "output"
        config_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)

        (config_dir / "channels.json").write_text(
            (REPO_ROOT / "config" / "channels.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        sources_payload = {
            "timeout_seconds": 5,
            "max_streams_per_channel": 4,
            "epg_url": "https://live.fanmingming.com/e.xml",
            "sources": [
                {
                    "name": "MockSource",
                    "url": "https://mock.local/list.m3u",
                    "ip_version": "auto",
                    "enabled": True,
                }
            ],
        }
        (config_dir / "sources.json").write_text(
            json.dumps(sources_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        return config_dir, output_dir

    def test_missing_channels_omitted_and_change_detection(self) -> None:
        playlist_v1 = """#EXTM3U
#EXTINF:-1,CCTV1
http://10.0.0.1/cctv1.m3u8
#EXTINF:-1,湖南卫视
http://[2409:8087::10]/hunan.m3u8
#EXTINF:-1,河南卫视
http://10.0.0.99/henan.m3u8
"""
        # Only an unlisted channel (河南卫视 / 江苏卫视) changes; target channels are identical.
        playlist_v1_unlisted_changed = """#EXTM3U
#EXTINF:-1,CCTV1
http://10.0.0.1/cctv1.m3u8
#EXTINF:-1,湖南卫视
http://[2409:8087::10]/hunan.m3u8
#EXTINF:-1,河南卫视
http://10.0.0.200/henan_new.m3u8
#EXTINF:-1,江苏卫视
http://10.0.0.201/js.m3u8
"""
        # Now a whitelisted channel (广东卫视) is added.
        playlist_v2_target_changed = """#EXTM3U
#EXTINF:-1,CCTV1
http://10.0.0.1/cctv1.m3u8
#EXTINF:-1,湖南卫视
http://[2409:8087::10]/hunan.m3u8
#EXTINF:-1,广东卫视
http://10.0.0.2/gd.m3u8
"""
        with tempfile.TemporaryDirectory() as tmp:
            config_dir, output_dir = self._prepare_temp_workspace(Path(tmp))

            with mock.patch.object(sync_iptv, "fetch_text", return_value=playlist_v1):
                changed1, code1 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertTrue(changed1)
            self.assertEqual(code1, 0)

            ipv4_m3u = (output_dir / "ipv4.m3u").read_text(encoding="utf-8")
            ipv6_m3u = (output_dir / "ipv6.m3u").read_text(encoding="utf-8")
            self.assertIn("CCTV1", ipv4_m3u)
            self.assertNotIn("河南卫视", ipv4_m3u)
            self.assertNotIn("甘肃卫视", ipv4_m3u)
            self.assertIn("湖南卫视", ipv6_m3u)
            self.assertNotIn("河南卫视", ipv6_m3u)
            self.assertNotIn("甘肃卫视", ipv6_m3u)
            for unwanted in ("all.m3u", "ipv4.txt", "ipv6.txt", "all.txt"):
                self.assertFalse((output_dir / unwanted).exists())

            status = json.loads((output_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["matched_channel_count"], 2)
            self.assertIn("甘肃卫视", status["missing_channels"])

            with mock.patch.object(
                sync_iptv, "fetch_text", return_value=playlist_v1_unlisted_changed
            ):
                changed2, code2 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertFalse(changed2)
            self.assertEqual(code2, 0)

            with mock.patch.object(
                sync_iptv, "fetch_text", return_value=playlist_v2_target_changed
            ):
                changed3, code3 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertTrue(changed3)
            self.assertEqual(code3, 0)
            self.assertIn("广东卫视", (output_dir / "ipv4.m3u").read_text(encoding="utf-8"))

    def test_empty_fetch_does_not_overwrite_existing_valid_playlists(self) -> None:
        playlist_valid = """#EXTM3U
#EXTINF:-1,CCTV1
http://10.0.0.1/cctv1.m3u8
"""
        with tempfile.TemporaryDirectory() as tmp:
            config_dir, output_dir = self._prepare_temp_workspace(Path(tmp))

            with mock.patch.object(sync_iptv, "fetch_text", return_value=playlist_valid):
                changed1, code1 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertTrue(changed1)
            self.assertEqual(code1, 0)

            with mock.patch.object(
                sync_iptv,
                "fetch_text",
                side_effect=OSError("network unreachable"),
            ):
                changed2, code2 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertFalse(changed2)
            self.assertEqual(code2, 1)
            self.assertIn(
                "http://10.0.0.1/cctv1.m3u8",
                (output_dir / "ipv4.m3u").read_text(encoding="utf-8"),
            )

    def test_partial_outage_does_not_overwrite_healthy_playlists(self) -> None:
        primary_url = "https://mock.local/primary.m3u"
        fallback_url = "https://mock.local/fallback.m3u"
        primary_m3u = """#EXTM3U
#EXTINF:-1,CCTV1
http://10.0.0.1/cctv1.m3u8
"""
        fallback_m3u = """#EXTM3U
#EXTINF:-1,湖南卫视
http://10.0.0.2/hunan.m3u8
"""
        with tempfile.TemporaryDirectory() as tmp:
            config_dir, output_dir = self._prepare_temp_workspace(Path(tmp))
            sources_payload = {
                "timeout_seconds": 5,
                "max_streams_per_channel": 1,
                "epg_url": "https://live.fanmingming.com/e.xml",
                "sources": [
                    {
                        "name": "Primary",
                        "url": primary_url,
                        "ip_version": "ipv4",
                        "enabled": True,
                    },
                    {
                        "name": "Fallback",
                        "url": fallback_url,
                        "ip_version": "ipv4",
                        "enabled": True,
                    },
                ],
            }
            (config_dir / "sources.json").write_text(
                json.dumps(sources_payload, ensure_ascii=False),
                encoding="utf-8",
            )

            def _healthy_fetch(url: str, timeout: int = 5) -> str:
                return primary_m3u if url == primary_url else fallback_m3u

            with mock.patch.object(sync_iptv, "fetch_text", side_effect=_healthy_fetch):
                changed1, code1 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertTrue(changed1)
            self.assertEqual(code1, 0)
            self.assertIn("CCTV1", (output_dir / "ipv4.m3u").read_text(encoding="utf-8"))

            def _partial_outage_fetch(url: str, timeout: int = 5) -> str:
                if url == primary_url:
                    raise OSError("HTTP Error 503: Backend.max_conn reached")
                return fallback_m3u

            with mock.patch.object(sync_iptv, "fetch_text", side_effect=_partial_outage_fetch):
                changed2, code2 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertFalse(changed2)
            self.assertEqual(code2, 0)
            v4_after = (output_dir / "ipv4.m3u").read_text(encoding="utf-8")
            self.assertIn("CCTV1", v4_after)
            self.assertIn("湖南卫视", v4_after)


class TestHlsValidation(unittest.TestCase):
    """Verify HLS live manifest checks reject VOD, stale, and looping clips."""

    def test_validate_hls_manifest_cases(self) -> None:
        now = dt.datetime(2026, 12, 23, 0, 0, tzinfo=dt.timezone.utc)

        live_m3u8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:10
#EXTINF:10.0,
segment_1.ts
"""
        self.assertEqual(
            sync_iptv.validate_hls_manifest(live_m3u8, "http://1.2.3.4/live.m3u8", now),
            (True, False, "ok"),
        )

        not_available = "the content is not available in your area"
        ok, _, _ = sync_iptv.validate_hls_manifest(not_available, "http://1.2.3.4/live.m3u8", now)
        self.assertFalse(ok)

        vod_m3u8 = live_m3u8 + "#EXT-X-ENDLIST\n"
        ok, _, _ = sync_iptv.validate_hls_manifest(vod_m3u8, "http://1.2.3.4/vod.m3u8", now)
        self.assertFalse(ok)

        bestv_loop = """#EXTM3U
#EXT-X-VERSION:7
#EXTINF:3.0,
/material/8e9fd77c/2026/0302/video/00008.ts
"""
        ok, _, _ = sync_iptv.validate_hls_manifest(bestv_loop, "http://bp.bestv.cn/video.m3u8", now)
        self.assertFalse(ok)

        stale_2023 = """#EXTM3U
#EXT-X-PROGRAM-DATE-TIME:2023-01-19T10:42:28+0800
#EXTINF:8.0,
1080p/0/seg.ts
"""
        ok, _, _ = sync_iptv.validate_hls_manifest(stale_2023, "http://ali.cztv.com/1080p.m3u8", now)
        self.assertFalse(ok)

        master_https = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000
https://168.sryze.cc/163189/cctv1
"""
        self.assertEqual(
            sync_iptv.validate_hls_manifest(master_https, "http://cdn5.163189.xyz/cctv1", now),
            (True, True, "ok"),
        )


class TestMirrorFailoverAndPrimaryGuard(unittest.TestCase):
    """Verify mirror URL expansion and primary-source outage protection."""

    def test_expand_mirror_urls(self) -> None:
        gntv = "https://raw.githubusercontent.com/YueChan/Live/refs/heads/main/GNTV.m3u"
        self.assertEqual(
            sync_iptv._expand_mirror_urls(gntv),
            [
                gntv,
                "https://cdn.jsdelivr.net/gh/YueChan/Live@main/GNTV.m3u",
                "https://fastly.jsdelivr.net/gh/YueChan/Live@main/GNTV.m3u",
                "https://github.com/YueChan/Live/raw/main/GNTV.m3u",
            ],
        )
        suxuang = "https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u"
        self.assertEqual(
            sync_iptv._expand_mirror_urls(suxuang),
            [
                suxuang,
                "https://cdn.jsdelivr.net/gh/suxuang/myIPTV@main/ipv4.m3u",
                "https://fastly.jsdelivr.net/gh/suxuang/myIPTV@main/ipv4.m3u",
                "https://github.com/suxuang/myIPTV/raw/main/ipv4.m3u",
            ],
        )

    def test_primary_failure_keeps_healthy_playlist_even_with_same_channel_count(self) -> None:
        primary_url = "https://mock.local/primary.m3u"
        fallback_url = "https://mock.local/fallback.m3u"
        primary_m3u = "#EXTM3U\n#EXTINF:-1,CCTV1\nhttp://10.0.0.1/good_primary.m3u8\n"
        fallback_m3u = "#EXTM3U\n#EXTINF:-1,CCTV1\nhttps://degraded.example.com/slow.m3u8\n"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_dir = tmp_path / "config"
            output_dir = tmp_path / "output"
            config_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "channels.json").write_text(
                (REPO_ROOT / "config" / "channels.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (config_dir / "sources.json").write_text(
                json.dumps(
                    {
                        "timeout_seconds": 5,
                        "max_streams_per_channel": 1,
                        "epg_url": "https://live.fanmingming.com/e.xml",
                        "sources": [
                            {"name": "Primary", "url": primary_url, "ip_version": "ipv4", "enabled": True},
                            {"name": "Fallback", "url": fallback_url, "ip_version": "ipv4", "enabled": True},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            def _healthy_fetch(url: str, timeout: int = 5) -> str:
                return primary_m3u if url == primary_url else fallback_m3u

            with mock.patch.object(sync_iptv, "fetch_text", side_effect=_healthy_fetch):
                changed1, code1 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertTrue(changed1)
            self.assertEqual(code1, 0)

            def _primary_down_fetch(url: str, timeout: int = 5) -> str:
                if url == primary_url:
                    raise OSError("HTTP Error 503")
                return fallback_m3u

            with mock.patch.object(sync_iptv, "fetch_text", side_effect=_primary_down_fetch):
                changed2, code2 = sync_iptv.run_sync(config_dir, output_dir)
            self.assertFalse(changed2)
            self.assertEqual(code2, 0)
            v4_text = (output_dir / "ipv4.m3u").read_text(encoding="utf-8")
            self.assertIn("http://10.0.0.1/good_primary.m3u8", v4_text)
            self.assertNotIn("degraded.example.com", v4_text)


if __name__ == "__main__":
    unittest.main()
