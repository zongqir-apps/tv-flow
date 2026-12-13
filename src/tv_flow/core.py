import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import yaml

from tv_flow.builder import (
    LKG_DIR_NAME,
    build_box_config,
    extract_ad_rules,
    extract_curated_spiders,
    merge_and_prioritize_sites,
    publish_box_outputs,
    publish_live_outputs,
    save_lkg_snapshot,
    sync_to_caddy,
)
from tv_flow.models import StreamItem, atomic_write_text, count_m3u_channels, parse_json_lenient, parse_m3u
from tv_flow.net import (
    CADDY_TV_DIR,
    DEFAULT_WAN_MIRRORS,
    create_resolver,
    fetch_bytes_with_fallback,
    select_best_wan_mirror,
    sync_cached_asset,
    validate_epg_xml,
    validate_json_bytes,
    validate_spider_jar,
)
from tv_flow.probers import probe_stream, probe_vod_sites
from tv_flow.verify import notify_dida_radar


class TvFlowEngine:
    def __init__(self, config_path: str = "config/config.yaml"):
        self.config_path = Path(config_path)
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f)

    def resolve_output_dir(self) -> Path:
        output_dir_str = self.config.get("output", {}).get("dir", "output")
        output_dir = Path(output_dir_str)
        if not output_dir.is_absolute():
            output_dir = (self.config_path.parent.parent / output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        return output_dir

    @staticmethod
    def parse_m3u(content: str) -> List[StreamItem]:
        return parse_m3u(content)

    async def run(
        self,
        max_concurrent: Optional[int] = None,
        vod_only: bool = False,
        force_refresh: bool = False,
        notify_dida: bool = False,
    ) -> Tuple[int, int]:
        t_start = time.time()
        concurrency = max_concurrent or self.config.get("probe", {}).get("concurrency", 50)
        timeout_sec = float(self.config.get("probe", {}).get("timeout_seconds", 3.5))
        mom_whitelist = self.config.get("mom_whitelist", [])
        output_dir = self.resolve_output_dir()

        safety = self.config.get("safety", {})
        min_mom_channels = int(safety.get("min_mom_channels", 15))
        min_vod_sites = int(safety.get("min_vod_sites", 3))
        min_alive_cms = int(safety.get("min_alive_cms", 1))
        forbid_native_guard = bool(safety.get("forbid_native_guard", True))
        spider_ttl_hours = float(safety.get("spider_ttl_hours", 12.0))
        epg_ttl_hours = float(safety.get("epg_ttl_hours", 12.0))

        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda l, ctx: None)

        vod_cfg = self.config.get("vod", {})
        wan_mirrors = list(vod_cfg.get("wan_mirrors", DEFAULT_WAN_MIRRORS))
        spider_raw_url = vod_cfg.get(
            "spider_url", "https://raw.githubusercontent.com/qist/tvbox/master/jar/spider.jar"
        )
        spider_filename = vod_cfg.get("spider_filename", "spider.jar")
        spider_fallback_md5 = vod_cfg.get("spider_fallback_md5", "8ff7932639139ed592c55aacec6b5bc0")
        upstream_box_url = vod_cfg.get("upstream_box_url", "https://raw.githubusercontent.com/qist/tvbox/master/jsm.json")
        upstream_rules_url = vod_cfg.get("upstream_rules_url", "https://raw.githubusercontent.com/qist/tvbox/master/jsm.json")
        curated_spider_apis = vod_cfg.get("curated_spider_apis", [])
        embedded_probe_urls = vod_cfg.get("embedded_probe_urls", {})
        probe_keywords = tuple(vod_cfg.get("probe_keywords", ["庆余年", "我是刑警"]))
        epg_raw_url = vod_cfg.get("epg_url", "https://raw.githubusercontent.com/fanmingming/live/main/e.xml")
        lan_base = vod_cfg.get("lan_base_url", "http://192.168.0.116:20180/tv").rstrip("/")
        ipv6_base = vod_cfg.get("ipv6_base_url", "https://fn.zongqir.com:20143/tv").rstrip("/")
        github_repo = vod_cfg.get("github_repo", "zongqir-apps/tv-flow")
        wallpaper_url = vod_cfg.get("wallpaper_url", "")
        configured_cms_sites = vod_cfg.get("sites", [])

        lkg_dir = output_dir / LKG_DIR_NAME
        spider_file = output_dir / spider_filename
        epg_file = output_dir / "e.xml"
        upstream_box_file = output_dir / "qist_jsm.json"
        upstream_rules_file = output_dir / "qist_rules.json" if upstream_rules_url != upstream_box_url else upstream_box_file

        out_cfg = self.config.get("output", {})
        mom_name = out_cfg.get("mom_file", "mom-live.m3u")
        pro_name = out_cfg.get("pro_file", "pro-live.m3u")
        vod_template = out_cfg.get("vod_template", "vod-config.json")
        mom_file = output_dir / mom_name
        pro_file = output_dir / pro_name

        # 0. 动态测速选出当前 okhttp/3.15 真实 JAR 吞吐最快的公网 GitHub 镜像
        direct_connector = aiohttp.TCPConnector(limit=concurrency, ssl=False, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=direct_connector, trust_env=False) as mirror_session:
            active_wan_mirror, mirror_probe_table = await select_best_wan_mirror(
                mirror_session, wan_mirrors, spider_raw_url
            )
        ordered_mirrors = [active_wan_mirror] + [m for m in wan_mirrors if (m if m.endswith("/") else f"{m}/") != active_wan_mirror]

        # 1. 拉取点播静态底座与直播上游源
        all_raw_items: List[StreamItem] = []
        upstream_counts: Dict[str, int] = {}

        def _validate_jar(buf: bytes) -> bool:
            ok, _, _ = validate_spider_jar(buf, forbid_native_guard=forbid_native_guard)
            return ok

        fetch_connector = aiohttp.TCPConnector(limit=concurrency, ssl=False, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=fetch_connector, trust_env=False) as fetch_session:
            if not vod_only:
                print("[tv-flow] Starting upstream harvesting...")
                for src in self.config.get("upstreams", []):
                    if src.get("enabled", True):
                        raw = await fetch_bytes_with_fallback(fetch_session, src["url"], mirrors=ordered_mirrors)
                        items = parse_m3u(raw.decode("utf-8", errors="ignore")) if raw else []
                        upstream_counts[src["name"]] = len(items)
                        print(f"  -> {src['name']}: {len(items)} streams fetched.")
                        all_raw_items.extend(items)
            else:
                print("[tv-flow] --vod-only mode: skipping live upstream harvesting.")

            fetch_coros = [
                sync_cached_asset(
                    fetch_session,
                    spider_raw_url,
                    spider_file,
                    spider_filename,
                    mirrors=ordered_mirrors,
                    ttl_hours=spider_ttl_hours,
                    force_refresh=force_refresh,
                    validator=_validate_jar,
                    min_bytes=100_000,
                    lkg_path=lkg_dir / spider_filename,
                ),
                sync_cached_asset(
                    fetch_session,
                    epg_raw_url,
                    epg_file,
                    "e.xml",
                    mirrors=ordered_mirrors,
                    ttl_hours=epg_ttl_hours,
                    force_refresh=force_refresh,
                    validator=validate_epg_xml,
                    min_bytes=10_000,
                    lkg_path=lkg_dir / "e.xml",
                ),
                sync_cached_asset(
                    fetch_session,
                    upstream_box_url,
                    upstream_box_file,
                    upstream_box_file.name,
                    mirrors=ordered_mirrors,
                    ttl_hours=0.0,
                    force_refresh=True,
                    validator=validate_json_bytes,
                    min_bytes=1_000,
                    lkg_path=lkg_dir / upstream_box_file.name,
                ),
            ]
            if upstream_rules_url != upstream_box_url:
                fetch_coros.append(
                    sync_cached_asset(
                        fetch_session,
                        upstream_rules_url,
                        upstream_rules_file,
                        upstream_rules_file.name,
                        mirrors=ordered_mirrors,
                        ttl_hours=0.0,
                        force_refresh=True,
                        validator=validate_json_bytes,
                        min_bytes=1_000,
                        lkg_path=lkg_dir / upstream_rules_file.name,
                    )
                )

            fetched = await asyncio.gather(*fetch_coros)
            (spider_bytes, spider_state), (epg_bytes, epg_state), (box_bytes, box_state) = fetched[0], fetched[1], fetched[2]
            rules_bytes = fetched[3][0] if len(fetched) > 3 else box_bytes

        dex_classes = set()
        jar_valid_detail = "missing"
        if spider_bytes:
            jar_ok, jar_valid_detail, dex_classes = validate_spider_jar(
                spider_bytes, forbid_native_guard=forbid_native_guard
            )
            if not jar_ok:
                spider_bytes = None
        spider_md5 = hashlib.md5(spider_bytes).hexdigest() if spider_bytes else spider_fallback_md5

        upstream_box_data = parse_json_lenient(box_bytes.decode("utf-8", errors="ignore")) if box_bytes else None
        upstream_rules_data = parse_json_lenient(rules_bytes.decode("utf-8", errors="ignore")) if rules_bytes else None

        curated_spiders, skipped_missing_classes = extract_curated_spiders(
            upstream_box_data, curated_spider_apis, available_dex_classes=dex_classes or None
        )
        ad_rules, ad_domains, player_flags = extract_ad_rules(upstream_rules_data)
        print(
            f"[tv-flow] Pure-Java curated spiders: {len(curated_spiders)} "
            f"(DEX-verified, skipped={len(skipped_missing_classes)}), "
            f"ad-removal rules: {len(ad_rules)}, blocked ad domains: {len(ad_domains)}"
        )

        # 2. 直播去重 + 全链路直连测活（无代理，模拟电视真实网络）
        channel_map: Dict[str, List[StreamItem]] = {}
        if not vod_only:
            for item in all_raw_items:
                cname = item.clean_name()
                if not cname:
                    continue
                if cname not in channel_map:
                    channel_map[cname] = []
                if item.url not in [x.url for x in channel_map[cname]]:
                    channel_map[cname].append(item)
            print(f"[tv-flow] Total unique channels found: {len(channel_map)}. Starting deep stream & VOD probing...")
        else:
            print("[tv-flow] Starting end-to-end VOD spider & CMS probing (okhttp UA, no proxy)...")

        candidate_sites = merge_and_prioritize_sites(curated_spiders, configured_cms_sites)
        probe_connector = aiohttp.TCPConnector(limit=concurrency, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=probe_connector, trust_env=False) as probe_session:
            vod_probe_task = probe_vod_sites(
                probe_session,
                candidate_sites,
                keywords=probe_keywords,
                embedded_probe_urls=embedded_probe_urls,
            )
            if not vod_only:
                sem = asyncio.Semaphore(concurrency)

                async def sem_probe(it: StreamItem):
                    async with sem:
                        return await probe_stream(probe_session, it, timeout_sec)

                tasks = []
                for cname, stream_list in channel_map.items():
                    is_mom_channel = any(target.lower() == cname.lower() for target in mom_whitelist)
                    sample_count = len(stream_list) if is_mom_channel else min(len(stream_list), 3)
                    for it in stream_list[:sample_count]:
                        tasks.append(sem_probe(it))

                _, (verified_sites, vod_stats) = await asyncio.gather(asyncio.gather(*tasks), vod_probe_task)
            else:
                verified_sites, vod_stats = await vod_probe_task

        all_sites = merge_and_prioritize_sites(verified_sites, [], cms_latencies=vod_stats.get("cms_latencies"))

        # 3. 熔断保护写回直播 M3U
        wan_epg_url = f"{active_wan_mirror}{epg_raw_url}"
        lan_epg_url = f"{lan_base}/e.xml" if epg_bytes else wan_epg_url
        ipv6_epg_url = f"{ipv6_base}/e.xml" if epg_bytes else wan_epg_url

        reasons: List[str] = []
        circuit_breaker_tripped = False
        mom_count = count_m3u_channels(mom_file)
        pro_count = count_m3u_channels(pro_file)
        live_publish_note = "skipped (vod_only)"

        if not vod_only:
            mom_results: List[StreamItem] = []
            pro_results: List[StreamItem] = []
            for target_name in mom_whitelist:
                for cname, items in channel_map.items():
                    if target_name.lower() == cname.lower():
                        alive = [x for x in items if x.is_alive]
                        if alive:
                            alive.sort(key=lambda x: x.latency_ms)
                            mom_results.append(alive[0])
                        break

            pro_max = self.config.get("probe", {}).get("pro_max_streams_per_channel", 2)
            for cname, items in channel_map.items():
                alive = [x for x in items if x.is_alive]
                if alive:
                    alive.sort(key=lambda x: x.latency_ms)
                    pro_results.extend(alive[:pro_max])

            live_ok, live_publish_note = publish_live_outputs(
                mom_results, pro_results, mom_file, pro_file, lan_epg_url, min_mom_channels=min_mom_channels
            )
            if not live_ok:
                circuit_breaker_tripped = True
                reasons.append(live_publish_note)
            else:
                mom_count = len(mom_results)
                pro_count = len(pro_results)

        # 4. 熔断保护写回三端 box*.json
        wan_spider = f"{active_wan_mirror}{spider_raw_url};md5;{spider_md5}"
        lan_spider = f"{lan_base}/{spider_filename};md5;{spider_md5}" if spider_bytes else wan_spider
        ipv6_spider = f"{ipv6_base}/{spider_filename};md5;{spider_md5}" if spider_bytes else wan_spider

        lan_box = build_box_config(
            spider=lan_spider,
            wallpaper=wallpaper_url,
            sites=all_sites,
            mom_url=f"{lan_base}/live.m3u",
            pro_url=f"{lan_base}/pro.m3u",
            epg_url=lan_epg_url,
            rules=ad_rules,
            ads=ad_domains,
            flags=player_flags,
        )
        ipv6_box = build_box_config(
            spider=ipv6_spider,
            wallpaper=wallpaper_url,
            sites=all_sites,
            mom_url=f"{ipv6_base}/live.m3u",
            pro_url=f"{ipv6_base}/pro.m3u",
            epg_url=ipv6_epg_url,
            rules=ad_rules,
            ads=ad_domains,
            flags=player_flags,
        )
        wan_box = build_box_config(
            spider=wan_spider,
            wallpaper=wallpaper_url,
            sites=all_sites,
            mom_url=f"{active_wan_mirror}https://raw.githubusercontent.com/{github_repo}/main/output/{mom_name}",
            pro_url=f"{active_wan_mirror}https://raw.githubusercontent.com/{github_repo}/main/output/{pro_name}",
            epg_url=wan_epg_url,
            rules=ad_rules,
            ads=ad_domains,
            flags=player_flags,
        )

        alive_cms_count = len(vod_stats.get("alive_cms", []))
        vod_ok, vod_publish_note = publish_box_outputs(
            lan_box=lan_box,
            ipv6_box=ipv6_box,
            wan_box=wan_box,
            output_dir=output_dir,
            vod_template=vod_template,
            min_vod_sites=min_vod_sites,
            min_alive_cms=min_alive_cms,
            alive_cms_count=alive_cms_count,
        )
        if not vod_ok:
            circuit_breaker_tripped = True
            reasons.append(vod_publish_note)

        if not spider_bytes:
            reasons.append("spider.jar unavailable locally")
        if alive_cms_count < min_alive_cms:
            reasons.append(f"alive CMS count low ({alive_cms_count})")
        if not any(m.get("ok") for m in mirror_probe_table):
            reasons.append("all WAN mirrors failed okhttp probe")

        status = "healthy"
        if circuit_breaker_tripped or not spider_bytes or alive_cms_count == 0:
            status = "degraded" if (output_dir / "box-lan.json").exists() else "critical"
        elif reasons:
            status = "degraded"

        lkg_saved = False
        if status == "healthy" and vod_ok and spider_bytes:
            lkg_saved, _ = save_lkg_snapshot(output_dir, spider_filename, mom_name, pro_name, vod_template)

        # 5. 原子落盘 health.json 并原子同步到 Caddy
        now_dt = datetime.now(timezone.utc).astimezone()
        health_report: Dict[str, Any] = {
            "status": status,
            "mode": "vod_only" if vod_only else "full",
            "generated_at": now_dt.isoformat(timespec="seconds"),
            "generated_at_epoch": round(time.time(), 2),
            "duration_sec": round(time.time() - t_start, 2),
            "circuit_breaker_tripped": circuit_breaker_tripped,
            "lkg_snapshot_saved": lkg_saved,
            "reasons": reasons,
            "vod": {
                "total_sites": len(all_sites),
                "default_home_site": all_sites[0]["name"] if all_sites else "",
                "alive_spiders_count": vod_stats["alive_spiders_count"],
                "probed_spiders_count": vod_stats["probed_spiders_count"],
                "unprobed_spiders": vod_stats["unprobed_spiders"],
                "failed_spiders": vod_stats["failed_spiders"],
                "alive_cms": vod_stats["alive_cms"],
                "failed_cms": vod_stats["failed_cms"],
                "ad_rules_count": len(ad_rules),
                "blocked_ad_domains_count": len(ad_domains),
                "spider_jar_md5": spider_md5,
                "spider_jar_state": spider_state,
                "spider_jar_detail": jar_valid_detail,
                "skipped_missing_dex_classes": skipped_missing_classes,
                "upstream_box_state": box_state,
                "active_wan_mirror": active_wan_mirror,
                "wan_mirrors_probe": mirror_probe_table,
                "publish_note": vod_publish_note,
            },
            "live": {
                "mom_channels": mom_count,
                "mom_target": len(mom_whitelist),
                "pro_streams": pro_count,
                "epg_state": epg_state,
                "upstream_counts": upstream_counts,
                "publish_note": live_publish_note,
            },
        }
        atomic_write_text(output_dir / "health.json", json.dumps(health_report, ensure_ascii=False, indent=2) + "\n")

        sync_to_caddy(output_dir, CADDY_TV_DIR, spider_filename, mom_name, pro_name)

        if notify_dida:
            ok_dida, dida_msg = notify_dida_radar(health_report)
            print(f"[tv-flow] Dida radar heartbeat: ok={ok_dida} ({dida_msg[:120]})")

        print(
            f"[tv-flow] Completed ({status}, {health_report['duration_sec']}s). "
            f"VOD Sites: {len(all_sites)} (CMS: {alive_cms_count}), "
            f"Mom Channels: {mom_count}, Pro Streams: {pro_count}"
        )
        return mom_count, pro_count
