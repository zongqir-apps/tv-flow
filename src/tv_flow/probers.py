import asyncio
import json
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

import aiohttp

from tv_flow.models import StreamItem, extract_first_media_url, is_bare_ipv4_url
from tv_flow.net import DEFAULT_HEADERS, TVBOX_HEADERS


async def _probe_stream_inner(session: aiohttp.ClientSession, item: StreamItem, timeout_sec: float) -> bool:
    start_time = time.time()
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    async with session.get(item.url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as resp:
        if resp.status != 200:
            return False
        chunk = await resp.content.read(32768)
        c_type = resp.headers.get("content-type", "").lower()
        if b"#EXTM3U" not in chunk and b"#EXT-X-" not in chunk and "mpegurl" not in c_type:
            return False
        playlist_text = chunk.decode("utf-8", errors="ignore")
        seg_url = extract_first_media_url(playlist_text, str(resp.url))
        if not seg_url:
            return False

    if ".m3u8" in seg_url.lower().split("?")[0]:
        async with session.get(seg_url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as sub_resp:
            if sub_resp.status != 200:
                return False
            sub_text = (await sub_resp.content.read(32768)).decode("utf-8", errors="ignore")
            seg_url = extract_first_media_url(sub_text, str(sub_resp.url))
            if not seg_url:
                return False

    async with session.get(seg_url, headers=DEFAULT_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as seg_resp:
        if seg_resp.status not in (200, 206):
            return False
        seg_bytes = await seg_resp.content.read(2048)
        if not seg_bytes or seg_bytes.lstrip().startswith((b"<", b"{")):
            return False

    latency = (time.time() - start_time) * 1000
    if "github.io" in item.url or "githubusercontent.com" in item.url:
        latency += 600.0
    elif is_bare_ipv4_url(item.url):
        latency += 150.0
    item.latency_ms = latency
    item.is_alive = True
    return True


async def probe_stream(session: aiohttp.ClientSession, item: StreamItem, timeout_sec: float) -> bool:
    """两段式 HLS 深度探针（含总耗时硬上限）：先校验 m3u8 列表，再校验首个媒体分片非空可下载。"""
    try:
        ok = await asyncio.wait_for(_probe_stream_inner(session, item, timeout_sec), timeout=timeout_sec * 2.0)
        if not ok:
            item.is_alive = False
        return ok
    except Exception:
        item.is_alive = False
        return False


def extract_spider_probe_url(
    site: dict, embedded_probe_urls: Optional[Dict[str, str]] = None
) -> Optional[str]:
    ext = site.get("ext")
    if isinstance(ext, dict):
        for k in ("site", "url", "host"):
            val = ext.get(k)
            if isinstance(val, str) and val.startswith("http"):
                return val
    elif isinstance(ext, str) and ext.startswith("http"):
        return ext
    if embedded_probe_urls:
        api = str(site.get("api", ""))
        mapped = embedded_probe_urls.get(api)
        if isinstance(mapped, str) and mapped.startswith("http"):
            return mapped
    return None


def is_inner_backend_disabled(raw_text: str) -> bool:
    raw = raw_text.strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("enabled") is False:
                return True
        except Exception:
            return False
    return False


def parse_inner_backend_url(raw_text: str) -> Optional[str]:
    """解析 COS/OSS 外壳配置文本或 JSON 中指向的真实内层业务域名。"""
    raw = raw_text.strip()
    if raw.startswith("http"):
        return raw.splitlines()[0].strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for key in ("domain", "url", "host", "site", "api"):
                    dom = parsed.get(key)
                    if isinstance(dom, str) and dom.startswith("http"):
                        return dom.strip()
        except Exception:
            return None
    return None


async def probe_spider_backend(
    session: aiohttp.ClientSession, probe_url: str, timeout_sec: float = 4.5
) -> Tuple[bool, float, str]:
    """穿透 COS/OSS 外壳配置（含 enabled 开关与内层 domain/URL），实测真实后台服务是否存活。"""
    t0 = time.time()
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    try:
        async with session.get(probe_url, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as resp:
            if resp.status >= 500:
                return False, round((time.time() - t0) * 1000, 1), f"HTTP {resp.status}"
            raw = (await resp.content.read(1024)).decode("utf-8", errors="ignore")

        if is_inner_backend_disabled(raw):
            return False, round((time.time() - t0) * 1000, 1), "disabled in remote config"
        if "<title>404 not found</title>" in raw.lower():
            return False, round((time.time() - t0) * 1000, 1), "CDN 404 tombstone"

        inner_url = parse_inner_backend_url(raw)
        if inner_url:
            async with session.get(inner_url, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True) as inner_resp:
                ms = round((time.time() - t0) * 1000, 1)
                ok = inner_resp.status < 500
                return ok, ms, f"inner {inner_url} -> HTTP {inner_resp.status}"

        ms = round((time.time() - t0) * 1000, 1)
        return resp.status < 500, ms, f"HTTP {resp.status}"
    except Exception as e:
        return False, round((time.time() - t0) * 1000, 1), type(e).__name__


async def _probe_cms_keyword(
    session: aiohttp.ClientSession, api_url: str, keyword: str, timeout_sec: float
) -> Tuple[bool, str]:
    sep = "&" if "?" in api_url else "?"
    search_url = f"{api_url}{sep}ac=detail&wd={quote(keyword)}"
    timeout = aiohttp.ClientTimeout(total=timeout_sec)

    async with session.get(search_url, headers=TVBOX_HEADERS, timeout=timeout) as resp:
        if resp.status != 200:
            return False, f"search HTTP {resp.status}"
        xml_txt = await resp.text(errors="ignore")

    root = ET.fromstring(xml_txt)
    videos = root.findall(".//video")
    if not videos:
        return False, f"0 hits for {keyword}"

    dds = [dd.text or "" for dd in videos[0].findall(".//dl/dd")]
    m3u8 = next(
        (m.group(1) for dd in dds for m in [re.search(r"(https?://[^\s#$]+\.m3u8[^\s#$]*)", dd)] if m),
        None,
    )
    if not m3u8:
        return False, "no m3u8 in detail"

    async with session.get(m3u8, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as rm:
        if rm.status != 200:
            return False, f"m3u8 HTTP {rm.status}"
        m3u_txt = (await rm.content.read(32768)).decode("utf-8", errors="ignore")

    seg = extract_first_media_url(m3u_txt, str(rm.url))
    if not seg:
        return False, "no segment in m3u8"

    if ".m3u8" in seg.lower().split("?")[0]:
        async with session.get(seg, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as r2:
            if r2.status != 200:
                return False, f"sub-m3u8 HTTP {r2.status}"
            seg = extract_first_media_url((await r2.content.read(32768)).decode("utf-8", errors="ignore"), str(r2.url))
            if not seg:
                return False, "no segment in sub-m3u8"

    async with session.get(seg, headers=TVBOX_HEADERS, timeout=timeout, allow_redirects=True, ssl=False) as rs:
        if rs.status not in (200, 206):
            return False, f"seg HTTP {rs.status}"
        seg_bytes = await rs.content.read(1024)
        if not seg_bytes or seg_bytes.lstrip().startswith((b"<", b"{")):
            return False, "empty/html segment"
        return True, f"hit={videos[0].findtext('name', '')[:16]} seg=200"


async def probe_cms_site(
    session: aiohttp.ClientSession,
    site: dict,
    keywords: Sequence[str] = ("庆余年", "我是刑警"),
    timeout_sec: float = 6.0,
    retries: int = 1,
) -> Tuple[bool, float, str]:
    """多词兜底 + 瞬断重试：以 okhttp UA 全链路实测 CMS 搜剧与视频分片可播性。"""
    api_url = site.get("api", "")
    last_reason = "unknown"
    t0 = time.time()

    for attempt in range(retries + 1):
        for kw in keywords:
            try:
                ok, reason = await asyncio.wait_for(
                    _probe_cms_keyword(session, api_url, kw, timeout_sec), timeout=timeout_sec * 2.2
                )
                if ok:
                    return True, round((time.time() - t0) * 1000, 1), reason
                last_reason = reason
                # 仅在 0 命中时换下一个测试词；403/502 等直接进入下一轮重试或失败
                if not reason.startswith("0 hits"):
                    break
            except Exception as e:
                last_reason = type(e).__name__
                break
        if attempt < retries:
            await asyncio.sleep(0.5)

    return False, round((time.time() - t0) * 1000, 1), last_reason


async def probe_vod_sites(
    session: aiohttp.ClientSession,
    sites: List[dict],
    keywords: Sequence[str] = ("庆余年", "我是刑警"),
    timeout_sec: float = 6.0,
    embedded_probe_urls: Optional[Dict[str, str]] = None,
) -> Tuple[List[dict], Dict[str, Any]]:
    """无代理 + okhttp UA 并发实测爬虫二跳/硬编码后端与 CMS 全链路搜播，返回存活站与健康明细。"""
    async def check_site(site: dict) -> Tuple[dict, bool, float, str]:
        if site.get("type") == 0:
            ok, ms, detail = await probe_cms_site(session, site, keywords=keywords, timeout_sec=timeout_sec)
            print(f"  [{'vod-ok' if ok else 'vod-fail'}]   {site['name']} ({ms}ms, {detail})")
            return site, ok, ms, detail

        probe_url = extract_spider_probe_url(site, embedded_probe_urls=embedded_probe_urls)
        if not probe_url:
            return site, True, 0.0, "embedded_exempt"

        ok, ms, detail = await probe_spider_backend(session, probe_url)
        print(f"  [{'spider-ok' if ok else 'spider-fail'}] {site['name']} ({ms}ms, {detail})")
        return site, ok, ms, detail

    results = await asyncio.gather(*(check_site(s) for s in sites))
    alive_sites: List[dict] = []
    cms_latencies: Dict[str, float] = {}
    alive_spiders: List[str] = []
    probed_spiders_count = 0
    unprobed_spiders: List[str] = []
    failed_spiders: List[Dict[str, str]] = []
    alive_cms: List[Dict[str, Any]] = []
    failed_cms: List[Dict[str, str]] = []

    for site, ok, ms, detail in results:
        is_cms = site.get("type") == 0
        if not is_cms:
            if detail == "embedded_exempt":
                unprobed_spiders.append(str(site.get("api", site.get("name"))))
            else:
                probed_spiders_count += 1
        if ok:
            alive_sites.append(site)
            if is_cms:
                cms_latencies[str(site.get("key", ""))] = ms
                alive_cms.append({"key": site.get("key"), "name": site.get("name"), "latency_ms": ms, "detail": detail})
            else:
                alive_spiders.append(str(site.get("name")))
        else:
            entry = {"key": str(site.get("key")), "name": str(site.get("name")), "reason": detail}
            if is_cms:
                failed_cms.append(entry)
            else:
                failed_spiders.append(entry)

    stats: Dict[str, Any] = {
        "alive_spiders_count": len(alive_spiders),
        "probed_spiders_count": probed_spiders_count,
        "unprobed_spiders": unprobed_spiders,
        "failed_spiders": failed_spiders,
        "alive_cms": alive_cms,
        "failed_cms": failed_cms,
        "cms_latencies": cms_latencies,
    }
    return alive_sites, stats
