import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import aiohttp
import yaml

GITHUB_RAW_PREFIX = "https://raw.githubusercontent.com/"
GH_MIRROR_PREFIXES = ("https://gh-proxy.com/", "https://ghproxy.net/")
WAN_MIRROR_PREFIX = GH_MIRROR_PREFIXES[0]
CADDY_TV_DIR = Path("/vol1/1000/docker/caddy/site/tv")
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


def create_resolver():
    try:
        import aiodns  # noqa: F401
        return aiohttp.AsyncResolver()
    except Exception:
        return aiohttp.DefaultResolver()


def _detect_proxy() -> Optional[str]:
    proxy = os.environ.get("https_proxy") or os.environ.get("http_proxy")
    if proxy:
        return proxy
    try:
        with socket.create_connection(("127.0.0.1", 7890), timeout=0.2):
            return "http://127.0.0.1:7890"
    except Exception:
        return None


def _extract_first_media_url(playlist_text: str, base_url: str) -> Optional[str]:
    for raw in playlist_text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            return urljoin(base_url, line)
    return None


def _is_bare_ipv4_url(url: str) -> bool:
    return bool(re.match(r"^https?://\d+\.\d+\.\d+\.\d+(:\d+)?/", url))


def _parse_json_lenient(raw_text: str) -> Optional[Dict[str, Any]]:
    """解析可能含单行 // 注释的 TVBox JSON 配置。"""
    cleaned = re.sub(r"^\s*//.*$", "", raw_text, flags=re.MULTILINE)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


class StreamItem:
    def __init__(self, raw_extinf: str, url: str, channel_name: str, group_title: str = "", tvg_logo: str = ""):
        self.raw_extinf = raw_extinf
        self.url = url
        self.channel_name = channel_name
        self.group_title = group_title
        self.tvg_logo = tvg_logo
        self.latency_ms: float = 999999.0
        self.is_alive: bool = False

    def clean_name(self) -> str:
        name = self.channel_name.strip()
        # 先匹配 4K / 8K，避免被 CCTV-(\d+) 误吞成 CCTV-4 / CCTV-8
        if re.search(r"CCTV[-_ ]?4K", name, re.IGNORECASE):
            return "CCTV-4K"
        if re.search(r"CCTV[-_ ]?8K", name, re.IGNORECASE):
            return "CCTV-8K"

        cctv_match = re.search(r"CCTV[-_ ]?([0-9]+)(\+?)", name, re.IGNORECASE)
        if cctv_match:
            num = cctv_match.group(1)
            plus = cctv_match.group(2)
            return f"CCTV-{num}{plus}"

        ws_match = re.search(r"([\u4e00-\u9fa5]+卫视)", name)
        if ws_match:
            return ws_match.group(1)

        cleaned = re.sub(r"\[.*?\]|\(.*?\)|高清|超清|标清|1080P|4K|50fps|HD|「.*?」", "", name).strip()
        return cleaned


class TvFlowEngine:
    def __init__(self, config_path: str = "config/config.yaml"):
        self.config_path = Path(config_path)
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f)

    @staticmethod
    def parse_m3u(content: str) -> List[StreamItem]:
        items = []
        lines = content.splitlines()
        extinf = ""
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTINF:"):
                extinf = line
            elif line.startswith("http") and extinf:
                url = line.strip()
                url_clean = url.lower().split("?")[0]
                if any(url_clean.endswith(ext) for ext in [".mp4", ".flv", ".mkv", ".avi"]):
                    extinf = ""
                    continue
                if any(bad in url.lower() for bad in ["kwimgs.com", "bdstatic.com", "douyinvod.com"]):
                    extinf = ""
                    continue

                name_match = re.search(r",([^,]+)$", extinf)
                name = name_match.group(1).strip() if name_match else ""

                group_match = re.search(r'group-title="([^"]+)"', extinf)
                group = group_match.group(1).strip() if group_match else ""

                logo_match = re.search(r'tvg-logo="([^"]+)"', extinf)
                logo = logo_match.group(1).strip() if logo_match else ""

                items.append(StreamItem(extinf, url, name, group, logo))
                extinf = ""
        return items

    @staticmethod
    async def probe_stream(session: aiohttp.ClientSession, item: StreamItem, timeout_sec: float) -> bool:
        """两段式 HLS 深度探针：先校验 m3u8 列表，再穿透校验首个媒体分片非空可下载。"""
        start_time = time.time()
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        try:
            async with session.get(item.url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True) as resp:
                if resp.status != 200:
                    item.is_alive = False
                    return False
                chunk = await resp.content.read(32768)
                c_type = resp.headers.get("content-type", "").lower()
                if b"#EXTM3U" not in chunk and b"#EXT-X-" not in chunk and "mpegurl" not in c_type:
                    item.is_alive = False
                    return False
                playlist_text = chunk.decode("utf-8", errors="ignore")
                seg_url = _extract_first_media_url(playlist_text, str(resp.url))
                if not seg_url:
                    item.is_alive = False
                    return False

            if ".m3u8" in seg_url.lower().split("?")[0]:
                async with session.get(seg_url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True) as sub_resp:
                    if sub_resp.status != 200:
                        item.is_alive = False
                        return False
                    sub_text = (await sub_resp.content.read(32768)).decode("utf-8", errors="ignore")
                    seg_url = _extract_first_media_url(sub_text, str(sub_resp.url))
                    if not seg_url:
                        item.is_alive = False
                        return False

            async with session.get(seg_url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True) as seg_resp:
                if seg_resp.status not in (200, 206):
                    item.is_alive = False
                    return False
                seg_bytes = await seg_resp.content.read(2048)
                if not seg_bytes or seg_bytes.lstrip().startswith((b"<", b"{")):
                    item.is_alive = False
                    return False

            latency = (time.time() - start_time) * 1000
            if "github.io" in item.url or "githubusercontent.com" in item.url:
                latency += 600.0
            elif _is_bare_ipv4_url(item.url):
                latency += 150.0
            item.latency_ms = latency
            item.is_alive = True
            return True
        except Exception:
            item.is_alive = False
            return False

    async def fetch_bytes_with_fallback(
        self, session: aiohttp.ClientSession, url: str, timeout_sec: float = 20.0
    ) -> Optional[bytes]:
        """抓取上游文本或二进制资产；GitHub 代理异常时自动依次降级到国内加速镜像直连。"""
        proxy = _detect_proxy() if "github" in url.lower() else None
        attempts: List[Tuple[str, Optional[str]]] = [(url, proxy)]
        if url.startswith(GITHUB_RAW_PREFIX):
            for mirror in GH_MIRROR_PREFIXES:
                attempts.append((f"{mirror}{url}", None))

        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        for attempt_url, attempt_proxy in attempts:
            try:
                async with session.get(attempt_url, headers=DEFAULT_HEADERS, timeout=timeout, proxy=attempt_proxy) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if data:
                            return data
                    print(f"[Warn] Upstream {attempt_url} returned HTTP {resp.status}")
            except Exception as e:
                print(f"[Warn] Failed to fetch {attempt_url}: {repr(e)}")
        return None

    async def fetch_upstream(self, session: aiohttp.ClientSession, url: str) -> List[StreamItem]:
        data = await self.fetch_bytes_with_fallback(session, url, timeout_sec=20.0)
        if not data:
            return []
        return self.parse_m3u(data.decode("utf-8", errors="ignore"))

    async def sync_cached_asset(
        self,
        session: aiohttp.ClientSession,
        url: str,
        dest_path: Path,
        label: str,
        magic_prefix: Optional[bytes] = None,
        min_bytes: int = 1024,
    ) -> Optional[bytes]:
        """下载并校验静态依赖（fan.txt / e.xml / 上游 JSON），失败时回退保留本地已有缓存。"""
        data = await self.fetch_bytes_with_fallback(session, url, timeout_sec=60.0)
        is_valid = bool(
            data
            and len(data) >= min_bytes
            and (magic_prefix is None or magic_prefix in data[:512])
        )
        if is_valid and data is not None:
            tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
            tmp_path.write_bytes(data)
            os.replace(tmp_path, dest_path)
            print(f"[tv-flow] Cached {label}: {dest_path.name} ({len(data)} bytes)")
            return data

        if dest_path.exists() and dest_path.stat().st_size >= min_bytes:
            print(f"[Warn] Failed to refresh {label}, reusing cached {dest_path}")
            return dest_path.read_bytes()

        print(f"[Warn] Failed to fetch {label} and no local cache exists.")
        return None

    @staticmethod
    def _extract_curated_spiders(box_data: Optional[dict], allowed_apis: List[str]) -> List[dict]:
        """从上游 0826.json 提取免登录直连的高清影视爬虫站，过滤网盘/看球/广告/相对脚本。"""
        if not box_data:
            return []
        allowed_set = set(allowed_apis)
        curated: List[dict] = []
        for site in box_data.get("sites", []):
            api = str(site.get("api", ""))
            if api not in allowed_set or api.startswith("./"):
                continue
            ext_str = json.dumps(site.get("ext", ""), ensure_ascii=False)
            if "Cloud-drive" in ext_str:
                continue
            cleaned = dict(site)
            if api == "csp_DouDouGuard":
                cleaned["name"] = "豆瓣热播 (推荐)"
            curated.append(cleaned)
        return curated

    @staticmethod
    def _extract_ad_rules(rules_data: Optional[dict]) -> Tuple[List[dict], List[str], List[str]]:
        """从上游 jsm.json 提取切片去广告 rules（剔除 proxy 规则）、ads 黑名单与 flags。"""
        if not rules_data:
            return [], [], []
        rules = [
            r for r in rules_data.get("rules", [])
            if isinstance(r, dict) and r.get("name") != "proxy"
        ]
        ads = [str(a) for a in rules_data.get("ads", []) if a]
        flags = [str(f) for f in rules_data.get("flags", []) if f]
        return rules, ads, flags

    async def probe_vod_sites(
        self, session: aiohttp.ClientSession, sites: List[dict], timeout_sec: float = 5.0
    ) -> List[dict]:
        """无代理直连探测点播 CMS XML 接口可用性，过滤被屏蔽或返回人机验证页的失效站。"""
        async def check_site(site: dict) -> Tuple[dict, bool]:
            if site.get("type") != 0:
                return site, True
            api_url = site.get("api", "")
            sep = "&" if "?" in api_url else "?"
            probe_url = f"{api_url}{sep}ac=list"
            try:
                async with session.get(
                    probe_url, headers=DEFAULT_HEADERS, timeout=aiohttp.ClientTimeout(total=timeout_sec)
                ) as resp:
                    if resp.status == 200:
                        body = (await resp.content.read(1024)).decode("utf-8", errors="ignore")
                        if "<rss" in body or "<?xml" in body:
                            print(f"  [vod-ok]   {site['name']} -> {api_url}")
                            return site, True
            except Exception:
                pass
            print(f"  [vod-fail] {site['name']} -> {api_url}")
            return site, False

        results = await asyncio.gather(*(check_site(s) for s in sites))
        alive_sites = [s for s, ok in results if ok]
        has_cms = any(s.get("type") == 0 for s in alive_sites)
        if not has_cms:
            print("[Warn] All VOD CMS endpoints failed direct probe; keeping configured list as fallback.")
            return sites
        return alive_sites

    @staticmethod
    def _merge_sites(curated_spiders: List[dict], fallback_cms: List[dict]) -> List[dict]:
        merged: List[dict] = []
        seen_keys = set()
        for site in curated_spiders + fallback_cms:
            key = site.get("key")
            if key and key not in seen_keys:
                seen_keys.add(key)
                merged.append(site)
        return merged

    @staticmethod
    def _build_box_config(
        spider: str,
        wallpaper: str,
        sites: List[dict],
        mom_url: str,
        pro_url: str,
        epg_url: str,
        rules: List[dict],
        ads: List[str],
        flags: List[str],
    ) -> dict:
        cfg: Dict[str, Any] = {
            "spider": spider,
            "sites": sites,
            "lives": [
                {
                    "name": "长辈精选 (央卫高清)",
                    "type": 0,
                    "url": mom_url,
                    "playerType": 1,
                    "epg": epg_url,
                    "logo": "https://www.xn--rgv465a.top/tvlogo/{name}.png",
                },
                {
                    "name": "资深全量 (多路备用)",
                    "type": 0,
                    "url": pro_url,
                    "playerType": 1,
                    "epg": epg_url,
                    "logo": "https://www.xn--rgv465a.top/tvlogo/{name}.png",
                },
            ],
        }
        if wallpaper:
            cfg["wallpaper"] = wallpaper
        if flags:
            cfg["flags"] = flags
        if rules:
            cfg["rules"] = rules
        if ads:
            cfg["ads"] = ads
        return cfg

    async def run(self, max_concurrent: Optional[int] = None, vod_only: bool = False) -> Tuple[int, int]:
        concurrency = max_concurrent or self.config.get("probe", {}).get("concurrency", 50)
        timeout_sec = self.config.get("probe", {}).get("timeout_seconds", 3.5)
        mom_whitelist = self.config.get("mom_whitelist", [])
        output_dir_str = self.config.get("output", {}).get("dir", "output")
        output_dir = Path(output_dir_str)
        if not output_dir.is_absolute():
            output_dir = (self.config_path.parent.parent / output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda l, ctx: None)

        vod_cfg = self.config.get("vod", {})
        spider_raw_url = vod_cfg.get(
            "spider_url", "https://raw.githubusercontent.com/qist/tvbox/master/jar/fan.txt"
        )
        spider_filename = vod_cfg.get("spider_filename", "fan.txt")
        spider_fallback_md5 = vod_cfg.get("spider_fallback_md5", "260ed9feb9da3e76147be7ee9e017005")
        upstream_box_url = vod_cfg.get("upstream_box_url", "https://raw.githubusercontent.com/qist/tvbox/master/0826.json")
        upstream_rules_url = vod_cfg.get("upstream_rules_url", "https://raw.githubusercontent.com/qist/tvbox/master/jsm.json")
        curated_spider_apis = vod_cfg.get("curated_spider_apis", [])
        epg_raw_url = vod_cfg.get("epg_url", "https://raw.githubusercontent.com/fanmingming/live/main/e.xml")
        lan_base = vod_cfg.get("lan_base_url", "http://192.168.0.116:20180/tv").rstrip("/")
        ipv6_base = vod_cfg.get("ipv6_base_url", "http://fn.zongqir.com:20180/tv").rstrip("/")
        github_repo = vod_cfg.get("github_repo", "zongqir-apps/tv-flow")
        wallpaper_url = vod_cfg.get("wallpaper_url", "")
        configured_cms_sites = vod_cfg.get("sites", [])

        spider_file = output_dir / spider_filename
        epg_file = output_dir / "e.xml"
        upstream_box_file = output_dir / "qist_0826.json"
        upstream_rules_file = output_dir / "qist_jsm.json"

        all_raw_items: List[StreamItem] = []

        # 1. 拉取点播底座与上游源
        fetch_connector = aiohttp.TCPConnector(limit=concurrency, ssl=False, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=fetch_connector, trust_env=True) as fetch_session:
            if not vod_only:
                print("[tv-flow] Starting upstream harvesting...")
                for src in self.config.get("upstreams", []):
                    if src.get("enabled", True):
                        items = await self.fetch_upstream(fetch_session, src["url"])
                        print(f"  -> {src['name']}: {len(items)} streams fetched.")
                        all_raw_items.extend(items)
            else:
                print("[tv-flow] --vod-only mode: skipping live upstream harvesting.")

            spider_bytes, epg_bytes, box_bytes, rules_bytes = await asyncio.gather(
                self.sync_cached_asset(
                    fetch_session, spider_raw_url, spider_file, spider_filename, magic_prefix=b"PK", min_bytes=100_000
                ),
                self.sync_cached_asset(
                    fetch_session, epg_raw_url, epg_file, "e.xml", magic_prefix=b"<tv", min_bytes=10_000
                ),
                self.sync_cached_asset(
                    fetch_session, upstream_box_url, upstream_box_file, "0826.json", magic_prefix=b"{", min_bytes=1_000
                ),
                self.sync_cached_asset(
                    fetch_session, upstream_rules_url, upstream_rules_file, "jsm.json", magic_prefix=b"{", min_bytes=1_000
                ),
            )

        spider_md5 = hashlib.md5(spider_bytes).hexdigest() if spider_bytes else spider_fallback_md5
        upstream_box_data = _parse_json_lenient(box_bytes.decode("utf-8", errors="ignore")) if box_bytes else None
        upstream_rules_data = _parse_json_lenient(rules_bytes.decode("utf-8", errors="ignore")) if rules_bytes else None

        curated_spiders = self._extract_curated_spiders(upstream_box_data, curated_spider_apis)
        ad_rules, ad_domains, player_flags = self._extract_ad_rules(upstream_rules_data)
        print(
            f"[tv-flow] Curated direct-play spiders: {len(curated_spiders)}, "
            f"ad-removal rules: {len(ad_rules)}, blocked ad domains: {len(ad_domains)}"
        )

        # 2. 直播聚合（非 vod_only）与点播 CMS 直连测活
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
            print("[tv-flow] Starting direct VOD CMS probing...")

        probe_connector = aiohttp.TCPConnector(limit=concurrency, ssl=False, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=probe_connector, trust_env=False) as probe_session:
            vod_probe_task = self.probe_vod_sites(probe_session, configured_cms_sites)
            if not vod_only:
                sem = asyncio.Semaphore(concurrency)

                async def sem_probe(it: StreamItem):
                    async with sem:
                        return await self.probe_stream(probe_session, it, timeout_sec)

                tasks = []
                for cname, stream_list in channel_map.items():
                    is_mom_channel = any(target.lower() == cname.lower() for target in mom_whitelist)
                    sample_count = len(stream_list) if is_mom_channel else min(len(stream_list), 3)
                    for it in stream_list[:sample_count]:
                        tasks.append(sem_probe(it))

                _, verified_cms = await asyncio.gather(asyncio.gather(*tasks), vod_probe_task)
            else:
                verified_cms = await vod_probe_task

        all_sites = self._merge_sites(curated_spiders, verified_cms)

        # 3. 导出 M3U（非 vod_only 时刷新；vod_only 时保留现有 M3U）
        mom_file = output_dir / self.config.get("output", {}).get("mom_file", "mom-live.m3u")
        pro_file = output_dir / self.config.get("output", {}).get("pro_file", "pro-live.m3u")

        wan_epg_url = f"{WAN_MIRROR_PREFIX}{epg_raw_url}"
        lan_epg_url = f"{lan_base}/e.xml" if epg_bytes else wan_epg_url
        ipv6_epg_url = f"{ipv6_base}/e.xml" if epg_bytes else wan_epg_url

        mom_count = 0
        pro_count = 0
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

            with open(mom_file, "w", encoding="utf-8") as f:
                f.write(f'#EXTM3U name="Mom-Live-AutoHeal" x-tvg-url="{lan_epg_url}"\n')
                for it in mom_results:
                    f.write(f"{it.raw_extinf}\n{it.url}\n")

            with open(pro_file, "w", encoding="utf-8") as f:
                f.write(f'#EXTM3U name="Pro-Live-All" x-tvg-url="{lan_epg_url}"\n')
                for it in pro_results:
                    f.write(f"{it.raw_extinf}\n{it.url}\n")

            mom_count = len(mom_results)
            pro_count = len(pro_results)

        # 4. 导出三端配置（LAN 局域网 / IPv6 外网 NAS / 公网加速版）
        wan_spider = f"{WAN_MIRROR_PREFIX}{spider_raw_url};md5;{spider_md5}"
        lan_spider = f"{lan_base}/{spider_filename};md5;{spider_md5}" if spider_bytes else wan_spider
        ipv6_spider = f"{ipv6_base}/{spider_filename};md5;{spider_md5}" if spider_bytes else wan_spider

        lan_box = self._build_box_config(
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
        ipv6_box = self._build_box_config(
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
        wan_box = self._build_box_config(
            spider=wan_spider,
            wallpaper=wallpaper_url,
            sites=all_sites,
            mom_url=f"{WAN_MIRROR_PREFIX}https://raw.githubusercontent.com/{github_repo}/main/output/mom-live.m3u",
            pro_url=f"{WAN_MIRROR_PREFIX}https://raw.githubusercontent.com/{github_repo}/main/output/pro-live.m3u",
            epg_url=wan_epg_url,
            rules=ad_rules,
            ads=ad_domains,
            flags=player_flags,
        )

        box_lan_file = output_dir / "box-lan.json"
        box_ipv6_file = output_dir / "box-ipv6.json"
        box_wan_file = output_dir / "box.json"
        vod_legacy_file = output_dir / self.config.get("output", {}).get("vod_template", "vod-config.json")

        for target_path, payload in [
            (box_lan_file, lan_box),
            (box_ipv6_file, ipv6_box),
            (box_wan_file, wan_box),
            (vod_legacy_file, wan_box),
        ]:
            with open(target_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)

        # 5. 自动分发至本地 Caddy 静态站点 (LAN + IPv6 双栈共用目录)
        try:
            CADDY_TV_DIR.mkdir(parents=True, exist_ok=True)
            if mom_file.exists():
                shutil.copy2(mom_file, CADDY_TV_DIR / "live.m3u")
                shutil.copy2(mom_file, CADDY_TV_DIR / "mom-live.m3u")
            if pro_file.exists():
                shutil.copy2(pro_file, CADDY_TV_DIR / "pro.m3u")
                shutil.copy2(pro_file, CADDY_TV_DIR / "pro-live.m3u")
            shutil.copy2(box_lan_file, CADDY_TV_DIR / "box.json")
            shutil.copy2(box_ipv6_file, CADDY_TV_DIR / "box-ipv6.json")
            shutil.copy2(box_wan_file, CADDY_TV_DIR / "box-wan.json")
            if spider_file.exists():
                shutil.copy2(spider_file, CADDY_TV_DIR / spider_filename)
            if epg_file.exists():
                shutil.copy2(epg_file, CADDY_TV_DIR / "e.xml")
            print(f"[tv-flow] Successfully synchronized to Caddy LAN/IPv6 site: {CADDY_TV_DIR}")
        except Exception as e:
            print(f"[tv-flow] Notice: Could not sync to Caddy site ({e})")

        print(
            f"[tv-flow] Completed. Total VOD Sites: {len(all_sites)}, "
            f"Mom Channels: {mom_count}, Pro Streams: {pro_count}"
        )
        return mom_count, pro_count
