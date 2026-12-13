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
from urllib.parse import quote, urljoin
import xml.etree.ElementTree as ET

import aiohttp
import yaml

GITHUB_RAW_PREFIX = "https://raw.githubusercontent.com/"
GH_MIRROR_PREFIXES = ("https://gh-proxy.org/", "https://gh-proxy.com/", "https://ghproxy.net/")
WAN_MIRROR_PREFIX = GH_MIRROR_PREFIXES[0]
CADDY_TV_DIR = Path("/vol1/1000/docker/caddy/site/tv")
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}
TVBOX_HEADERS = {"User-Agent": "okhttp/3.15"}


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
        """从上游 jsm.json 提取无原生锁、免登录直连的高清纯 Java 爬虫站，过滤相对路径与网盘杂项。"""
        douban_entry = {
            "key": "douban",
            "name": "豆瓣热播 (推荐)",
            "type": 3,
            "api": "csp_Douban",
            "searchable": 0,
            "quickSearch": 0,
            "filterable": 0,
        }
        curated: List[dict] = [douban_entry]
        if not box_data:
            return curated
        allowed_set = set(allowed_apis)
        for site in box_data.get("sites", []):
            api = str(site.get("api", ""))
            if api not in allowed_set or api.startswith("./"):
                continue
            ext = site.get("ext", "")
            if isinstance(ext, str) and ext.strip().startswith("./"):
                continue
            ext_str = json.dumps(ext, ensure_ascii=False)
            if "Cloud-drive" in ext_str:
                continue
            curated.append(dict(site))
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

    @staticmethod
    def _extract_spider_probe_url(site: dict) -> Optional[str]:
        ext = site.get("ext")
        if isinstance(ext, dict):
            for k in ("site", "url", "host"):
                val = ext.get(k)
                if isinstance(val, str) and val.startswith("http"):
                    return val
        elif isinstance(ext, str) and ext.startswith("http"):
            return ext
        return None

    async def _probe_cms_site(self, session: aiohttp.ClientSession, site: dict, timeout_sec: float) -> bool:
        """以 TVBox 真实 okhttp UA 端到端校验 CMS 搜剧 (?ac=detail&wd=庆余年) + m3u8 + 分片下载。"""
        api_url = site.get("api", "")
        sep = "&" if "?" in api_url else "?"
        search_url = f"{api_url}{sep}ac=detail&wd={quote('庆余年')}"
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        try:
            async with session.get(search_url, headers=TVBOX_HEADERS, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
                xml_txt = await resp.text(errors="ignore")
            root = ET.fromstring(xml_txt)
            videos = root.findall(".//video")
            if not videos:
                return False
            dds = [dd.text or "" for dd in videos[0].findall(".//dl/dd")]
            m3u8 = next(
                (m.group(1) for dd in dds for m in [re.search(r"(https?://[^\s#$]+\.m3u8[^\s#$]*)", dd)] if m),
                None,
            )
            if not m3u8:
                return False
            async with session.get(m3u8, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as rm:
                if rm.status != 200:
                    return False
                m3u_txt = (await rm.content.read(32768)).decode("utf-8", errors="ignore")
            seg = _extract_first_media_url(m3u_txt, str(rm.url))
            if not seg:
                return False
            if ".m3u8" in seg.lower().split("?")[0]:
                async with session.get(seg, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as r2:
                    if r2.status != 200:
                        return False
                    seg = _extract_first_media_url((await r2.content.read(32768)).decode("utf-8", errors="ignore"), str(r2.url))
                    if not seg:
                        return False
            async with session.get(seg, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as rs:
                if rs.status not in (200, 206):
                    return False
                seg_bytes = await rs.content.read(1024)
                return bool(seg_bytes)
        except Exception:
            return False

    async def _probe_spider_backend(self, session: aiohttp.ClientSession, probe_url: str) -> Tuple[bool, str]:
        """穿透 COS/OSS 外壳配置（如返回内层 domain/URL），实测真实后台服务是否存活。"""
        timeout = aiohttp.ClientTimeout(total=4.5)
        try:
            async with session.get(probe_url, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as resp:
                if resp.status >= 500:
                    return False, f"HTTP {resp.status}"
                raw = (await resp.content.read(1024)).decode("utf-8", errors="ignore").strip()

            inner_url: Optional[str] = None
            if raw.startswith("http"):
                inner_url = raw.splitlines()[0].strip()
            elif raw.startswith("{"):
                try:
                    parsed = json.loads(raw)
                    dom = parsed.get("domain") if isinstance(parsed, dict) else None
                    if isinstance(dom, str) and dom.startswith("http"):
                        inner_url = dom.strip()
                except Exception:
                    pass

            if inner_url:
                async with session.get(inner_url, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as inner_resp:
                    ok = inner_resp.status < 500
                    return ok, f"inner {inner_url} -> HTTP {inner_resp.status}"

            return resp.status < 500, f"HTTP {resp.status}"
        except Exception as e:
            return False, type(e).__name__

    async def probe_vod_sites(
        self, session: aiohttp.ClientSession, sites: List[dict], timeout_sec: float = 6.0
    ) -> List[dict]:
        """无代理 + okhttp UA 实测爬虫两级后端与 CMS 全链路搜播可用性，剔除假活站。"""
        async def check_site(site: dict) -> Tuple[dict, bool]:
            if site.get("type") == 0:
                ok = await self._probe_cms_site(session, site, timeout_sec)
                print(f"  [{'vod-ok' if ok else 'vod-fail'}]   {site['name']} -> {site.get('api')}")
                return site, ok

            probe_url = self._extract_spider_probe_url(site)
            if not probe_url:
                return site, True
            ok, detail = await self._probe_spider_backend(session, probe_url)
            print(f"  [{'spider-ok' if ok else 'spider-fail'}] {site['name']} -> {probe_url} ({detail})")
            return site, ok

        results = await asyncio.gather(*(check_site(s) for s in sites))
        alive_sites = [s for s, ok in results if ok]
        has_cms = any(s.get("type") == 0 for s in alive_sites)
        if not has_cms:
            cms_fallback = [s for s in sites if s.get("type") == 0]
            print("[Warn] All VOD CMS endpoints failed end-to-end probe; keeping configured CMS list as fallback.")
            alive_sites.extend(cms_fallback)
        return alive_sites

    @staticmethod
    def _merge_sites(curated_spiders: List[dict], fallback_cms: List[dict]) -> List[dict]:
        """将高可用首页主力站（小苹果 -> 非凡/光速/虎牙）置顶，豆瓣垫后，避免首页白屏。"""
        merged: List[dict] = []
        seen_keys = set()
        for site in curated_spiders + fallback_cms:
            key = site.get("key")
            if key and key not in seen_keys:
                seen_keys.add(key)
                merged.append(site)

        def sort_priority(site: dict) -> Tuple[int, int]:
            key = str(site.get("key", ""))
            api = str(site.get("api", ""))
            if key == "苹果":
                return (0, 0)
            if key == "feifan":
                return (1, 0)
            if site.get("type") == 0:
                return (2, 0)
            if api == "csp_Douban":
                return (9, 0)
            return (3, 0)

        return sorted(merged, key=sort_priority)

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
            "spider_url", "https://raw.githubusercontent.com/qist/tvbox/master/jar/spider.jar"
        )
        spider_filename = vod_cfg.get("spider_filename", "spider.jar")
        spider_fallback_md5 = vod_cfg.get("spider_fallback_md5", "8ff7932639139ed592c55aacec6b5bc0")
        upstream_box_url = vod_cfg.get("upstream_box_url", "https://raw.githubusercontent.com/qist/tvbox/master/jsm.json")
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
        upstream_box_file = output_dir / "qist_jsm.json"
        upstream_rules_file = output_dir / "qist_rules.json" if upstream_rules_url != upstream_box_url else upstream_box_file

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

            fetch_coros = [
                self.sync_cached_asset(
                    fetch_session, spider_raw_url, spider_file, spider_filename, magic_prefix=b"PK", min_bytes=100_000
                ),
                self.sync_cached_asset(
                    fetch_session, epg_raw_url, epg_file, "e.xml", magic_prefix=b"<tv", min_bytes=10_000
                ),
                self.sync_cached_asset(
                    fetch_session, upstream_box_url, upstream_box_file, upstream_box_file.name, magic_prefix=b"{", min_bytes=1_000
                ),
            ]
            if upstream_rules_url != upstream_box_url:
                fetch_coros.append(
                    self.sync_cached_asset(
                        fetch_session, upstream_rules_url, upstream_rules_file, upstream_rules_file.name, magic_prefix=b"{", min_bytes=1_000
                    )
                )
            fetched_assets = await asyncio.gather(*fetch_coros)
            spider_bytes, epg_bytes, box_bytes = fetched_assets[0], fetched_assets[1], fetched_assets[2]
            rules_bytes = fetched_assets[3] if len(fetched_assets) > 3 else box_bytes

        spider_md5 = hashlib.md5(spider_bytes).hexdigest() if spider_bytes else spider_fallback_md5
        upstream_box_data = _parse_json_lenient(box_bytes.decode("utf-8", errors="ignore")) if box_bytes else None
        upstream_rules_data = _parse_json_lenient(rules_bytes.decode("utf-8", errors="ignore")) if rules_bytes else None

        curated_spiders = self._extract_curated_spiders(upstream_box_data, curated_spider_apis)
        ad_rules, ad_domains, player_flags = self._extract_ad_rules(upstream_rules_data)
        print(
            f"[tv-flow] Pure-Java curated spiders: {len(curated_spiders)}, "
            f"ad-removal rules: {len(ad_rules)}, blocked ad domains: {len(ad_domains)}"
        )

        # 2. 直播聚合（非 vod_only）与点播全链路真测活（爬虫后端 + CMS 搜剧与分片播放）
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

        candidate_sites = self._merge_sites(curated_spiders, configured_cms_sites)
        probe_connector = aiohttp.TCPConnector(limit=concurrency, ssl=False, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=probe_connector, trust_env=False) as probe_session:
            vod_probe_task = self.probe_vod_sites(probe_session, candidate_sites)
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

                _, verified_sites = await asyncio.gather(asyncio.gather(*tasks), vod_probe_task)
            else:
                verified_sites = await vod_probe_task
        all_sites = self._merge_sites(verified_sites, [])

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
