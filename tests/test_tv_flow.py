import asyncio
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from tv_flow.builder import (
    LKG_DIR_NAME,
    build_box_config,
    extract_ad_rules,
    extract_curated_spiders,
    merge_and_prioritize_sites,
    publish_box_outputs,
    publish_live_outputs,
    save_lkg_snapshot,
    validate_box_config,
)
from tv_flow.models import StreamItem, count_m3u_channels, parse_json_lenient, parse_m3u
from tv_flow.net import sync_cached_asset, validate_spider_jar
from tv_flow.probers import extract_spider_probe_url, is_inner_backend_disabled, parse_inner_backend_url


def _make_fake_jar(classes, extra_files=None, pad_bytes=110_000) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        dex = b"dex\n035\x00" + b"".join(
            f"Lcom/github/catvod/spider/{c};".encode("ascii") for c in classes
        ) + (b"\x00" * pad_bytes)
        zf.writestr("classes.dex", dex)
        for name, content in (extra_files or {}).items():
            zf.writestr(name, content)
    return buf.getvalue()


class TestTvFlowModels(unittest.TestCase):
    def test_clean_name_preserves_cctv_4k_and_5_plus(self):
        self.assertEqual(StreamItem("", "http://a", "CCTV-4K超高清").clean_name(), "CCTV-4K")
        self.assertEqual(StreamItem("", "http://a", "CCTV4K").clean_name(), "CCTV-4K")
        self.assertEqual(StreamItem("", "http://a", "CCTV-8K").clean_name(), "CCTV-8K")
        self.assertEqual(StreamItem("", "http://a", "CCTV5+体育赛事").clean_name(), "CCTV-5+")
        self.assertEqual(StreamItem("", "http://a", "CCTV1综合").clean_name(), "CCTV-1")
        self.assertEqual(StreamItem("", "http://a", "[IPv6]湖南卫视高清").clean_name(), "湖南卫视")

    def test_parse_m3u_filters_fake_mp4_and_ad_domains(self):
        m3u = "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 group-title="央视",CCTV-1',
                "http://cdn.example.com/cctv1.m3u8",
                '#EXTINF:-1 group-title="广告",Fake',
                "http://cdn.example.com/ad.mp4?token=1",
                '#EXTINF:-1 group-title="广告",Kwai',
                "http://txmov2.a.kwimgs.com/live/test.m3u8",
            ]
        )
        items = parse_m3u(m3u)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].channel_name, "CCTV-1")

    def test_parse_json_lenient_strips_comments(self):
        raw = '// header comment\n{\n  // inline\n  "spider": "ok"\n}\n'
        parsed = parse_json_lenient(raw)
        self.assertEqual(parsed, {"spider": "ok"})


class TestSpiderJarValidation(unittest.TestCase):
    def test_accepts_pure_java_jar(self):
        jar = _make_fake_jar(["Douban", "AppDrama", "AppQi"])
        ok, _, classes = validate_spider_jar(jar, forbid_native_guard=True)
        self.assertTrue(ok)
        self.assertIn("AppDrama", classes)
        self.assertIn("Douban", classes)

    def test_rejects_native_so_guard_jar(self):
        jar = _make_fake_jar(["DouDouGuard"], extra_files={"assets/ftyguard_v8.so": b"ELF"})
        ok, msg, _ = validate_spider_jar(jar, forbid_native_guard=True)
        self.assertFalse(ok)
        self.assertIn("native DRM/guard", msg)

    def test_rejects_corrupt_zip(self):
        ok, msg, _ = validate_spider_jar(b"PK" + b"x" * 120_000)
        self.assertFalse(ok)
        self.assertIn("zip", msg.lower())


class TestProbersHelpers(unittest.TestCase):
    def test_parse_inner_backend_url_plaintext_and_json(self):
        self.assertEqual(parse_inner_backend_url("http://43.248.117.94:7788\n"), "http://43.248.117.94:7788")
        self.assertEqual(
            parse_inner_backend_url('{"domain": "http://122.228.193.199:30399", "enabled": true}'),
            "http://122.228.193.199:30399",
        )
        self.assertIsNone(parse_inner_backend_url("<html>hello</html>"))

    def test_extract_spider_probe_url(self):
        self.assertEqual(
            extract_spider_probe_url({"ext": {"site": "https://cos.example/a.txt", "host": ""}}),
            "https://cos.example/a.txt",
        )
        self.assertEqual(
            extract_spider_probe_url({"ext": {"url": "http://v.rbotv.cn"}}),
            "http://v.rbotv.cn",
        )
        self.assertIsNone(extract_spider_probe_url({"ext": ""}))

    def test_extract_spider_probe_url_uses_embedded_mapping_when_ext_empty(self):
        mapping = {"csp_AnimeBashi": "https://dmbus.cc/", "csp_AppYQK": "https://yqk1.app/"}
        self.assertEqual(
            extract_spider_probe_url({"api": "csp_AnimeBashi", "ext": ""}, embedded_probe_urls=mapping),
            "https://dmbus.cc/",
        )
        self.assertIsNone(extract_spider_probe_url({"api": "csp_Douban"}, embedded_probe_urls=mapping))

    def test_is_inner_backend_disabled_detects_false_flag(self):
        self.assertTrue(is_inner_backend_disabled('{"domain": "http://1.2.3.4", "enabled": false}'))
        self.assertFalse(is_inner_backend_disabled('{"domain": "http://1.2.3.4", "enabled": true}'))
        self.assertFalse(is_inner_backend_disabled("http://1.2.3.4"))


class TestBuilderAndCircuitBreakers(unittest.TestCase):
    def test_extract_curated_spiders_crosschecks_dex_and_filters_junk(self):
        upstream = {
            "sites": [
                {"key": "苹果", "name": "苹果 • APP", "type": 3, "api": "csp_AppDrama", "ext": {"site": "https://a"}},
                {"key": "缺类", "name": "缺类", "type": 3, "api": "csp_Missing", "ext": ""},
                {"key": "相对", "name": "相对", "type": 3, "api": "csp_AppDrama", "ext": "./json/a.json"},
                {"key": "网盘", "name": "网盘", "type": 3, "api": "csp_AppDrama", "ext": {"Cloud-drive": "a.txt"}},
            ]
        }
        curated, skipped = extract_curated_spiders(
            upstream,
            allowed_apis=["csp_AppDrama", "csp_Missing"],
            available_dex_classes={"Douban", "AppDrama"},
        )
        keys = [s["key"] for s in curated]
        self.assertEqual(keys, ["douban", "苹果"])
        self.assertEqual(skipped, ["缺类(csp_Missing)"])

    def test_extract_ad_rules_strips_proxy_rule(self):
        rules, ads, flags = extract_ad_rules(
            {
                "rules": [{"name": "proxy", "hosts": ["youtube.com"]}, {"name": "非凡广告", "hosts": ["*.ffzy*"]}],
                "ads": ["ad.example.com"],
                "flags": ["qq"],
            }
        )
        self.assertEqual([r["name"] for r in rules], ["非凡广告"])
        self.assertEqual(ads, ["ad.example.com"])
        self.assertEqual(flags, ["qq"])

    def test_merge_prioritizes_apple_feifan_fastest_cms_then_douban_last(self):
        spiders = [
            {"key": "douban", "name": "豆瓣", "type": 3, "api": "csp_Douban"},
            {"key": "热播", "name": "热播", "type": 3, "api": "csp_AppRJ"},
            {"key": "苹果", "name": "苹果 • APP", "type": 3, "api": "csp_AppDrama"},
        ]
        cms = [
            {"key": "guangsu", "name": "光速", "type": 0, "api": "https://g"},
            {"key": "huya", "name": "虎牙", "type": 0, "api": "https://h"},
            {"key": "feifan", "name": "非凡", "type": 0, "api": "https://f"},
        ]
        ordered = merge_and_prioritize_sites(spiders, cms, cms_latencies={"guangsu": 900.0, "huya": 300.0, "feifan": 500.0})
        self.assertEqual([s["key"] for s in ordered], ["苹果", "feifan", "huya", "guangsu", "热播", "douban"])

    def test_live_circuit_breaker_preserves_last_known_good(self):
        with tempfile.TemporaryDirectory() as td:
            mom = Path(td) / "mom-live.m3u"
            pro = Path(td) / "pro-live.m3u"
            good_items = [StreamItem(f"#EXTINF:-1,CCTV-{i}", f"http://x/{i}.m3u8", f"CCTV-{i}") for i in range(1, 21)]
            ok1, _ = publish_live_outputs(good_items, good_items, mom, pro, "http://epg", min_mom_channels=15)
            self.assertTrue(ok1)
            self.assertEqual(count_m3u_channels(mom), 20)

            # Simulate transient outage returning only 2 channels -> must NOT overwrite 20 good channels!
            ok2, reason = publish_live_outputs(good_items[:2], good_items[:2], mom, pro, "http://epg", min_mom_channels=15)
            self.assertFalse(ok2)
            self.assertIn("circuit-breaker", reason)
            self.assertEqual(count_m3u_channels(mom), 20)

    def test_vod_circuit_breaker_preserves_last_known_good(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            good_sites = [
                {"key": "苹果", "name": "苹果", "type": 3, "api": "csp_AppDrama"},
                {"key": "feifan", "name": "非凡", "type": 0, "api": "https://api.ffzyapi.com/"},
                {"key": "huya", "name": "虎牙", "type": 0, "api": "https://www.huyaapi.com/"},
            ]
            good_box = build_box_config("http://lan/spider.jar;md5;abc", "", good_sites, "http://l", "http://p", "http://e", [], [], [])
            ok_valid, errs = validate_box_config(good_box, min_vod_sites=3)
            self.assertTrue(ok_valid, errs)

            ok1, _ = publish_box_outputs(good_box, good_box, good_box, out, "vod-config.json", min_vod_sites=3, min_alive_cms=1, alive_cms_count=2)
            self.assertTrue(ok1)

            # Simulate outage with 0 alive CMS -> must preserve last-known-good box-lan.json!
            bad_box = build_box_config("http://lan/spider.jar;md5;abc", "", good_sites[:1], "http://l", "http://p", "http://e", [], [], [])
            ok2, reason = publish_box_outputs(bad_box, bad_box, bad_box, out, "vod-config.json", min_vod_sites=3, min_alive_cms=1, alive_cms_count=0)
            self.assertFalse(ok2)
            self.assertIn("circuit-breaker", reason)
            preserved = json.loads((out / "box-lan.json").read_text(encoding="utf-8"))
            self.assertEqual(len(preserved["sites"]), 3)

    def test_lkg_snapshot_restores_box_when_primary_missing_and_breaker_trips(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            good_sites = [
                {"key": "苹果", "name": "苹果", "type": 3, "api": "csp_AppDrama"},
                {"key": "feifan", "name": "非凡", "type": 0, "api": "https://api.ffzyapi.com/"},
                {"key": "huya", "name": "虎牙", "type": 0, "api": "https://www.huyaapi.com/"},
            ]
            good_box = build_box_config("http://lan/spider.jar;md5;abc", "", good_sites, "http://l", "http://p", "http://e", [], [], [])
            ok1, _ = publish_box_outputs(good_box, good_box, good_box, out, "vod-config.json", min_vod_sites=3, min_alive_cms=2, alive_cms_count=2)
            self.assertTrue(ok1)
            saved, _ = save_lkg_snapshot(out, "spider.jar", "mom-live.m3u", "pro-live.m3u", "vod-config.json")
            self.assertTrue(saved)

            # Corrupt primary output/box-lan.json, then fail a new run -> must restore from .lkg!
            (out / "box-lan.json").write_text("{corrupt", encoding="utf-8")
            bad_box = build_box_config("http://lan/spider.jar;md5;abc", "", good_sites[:1], "http://l", "http://p", "http://e", [], [], [])
            ok2, reason = publish_box_outputs(bad_box, bad_box, bad_box, out, "vod-config.json", min_vod_sites=3, min_alive_cms=2, alive_cms_count=0)
            self.assertFalse(ok2)
            self.assertIn(".lkg", reason)
            restored = json.loads((out / "box-lan.json").read_text(encoding="utf-8"))
            self.assertEqual(len(restored["sites"]), 3)

    def test_sync_cached_asset_restores_corrupt_jar_from_lkg_when_remote_down(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            dest = out / "spider.jar"
            lkg_jar = out / LKG_DIR_NAME / "spider.jar"
            lkg_jar.parent.mkdir(parents=True, exist_ok=True)
            valid_jar = _make_fake_jar(["Douban", "AppDrama"])
            lkg_jar.write_bytes(valid_jar)
            dest.write_bytes(b"corrupt_truncated_bytes")

            with patch("tv_flow.net.fetch_bytes_with_fallback", new=AsyncMock(return_value=None)):
                data, state = asyncio.run(
                    sync_cached_asset(
                        session=None,  # type: ignore[arg-type]
                        url="https://raw.githubusercontent.com/qist/tvbox/master/jar/spider.jar",
                        dest_path=dest,
                        label="spider.jar",
                        force_refresh=True,
                        validator=lambda b: validate_spider_jar(b, forbid_native_guard=True)[0],
                        min_bytes=100_000,
                        lkg_path=lkg_jar,
                    )
                )
            self.assertEqual(state, "lkg_restored")
            self.assertEqual(data, valid_jar)
            self.assertEqual(dest.read_bytes(), valid_jar)

    def test_six_cms_sites_ranked_feifan_second_then_fastest_first(self):
        spiders = [{"key": "苹果", "name": "苹果", "type": 3, "api": "csp_AppDrama"}]
        cms = [
            {"key": k, "name": k, "type": 0, "api": f"https://{k}"}
            for k in ("feifan", "guangsu", "huya", "jinying", "haohua", "baidu")
        ]
        lat = {"feifan": 2300.0, "guangsu": 2400.0, "huya": 1900.0, "jinying": 3400.0, "haohua": 4700.0, "baidu": 7200.0}
        ordered = merge_and_prioritize_sites(spiders, cms, cms_latencies=lat)
        self.assertEqual([s["key"] for s in ordered], ["苹果", "feifan", "huya", "guangsu", "jinying", "haohua", "baidu"])


if __name__ == "__main__":
    unittest.main()
