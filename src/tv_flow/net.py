import asyncio
import io
import os
import re
import socket
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import aiohttp

from tv_flow.models import atomic_write_bytes

GITHUB_RAW_PREFIX = "https://raw.githubusercontent.com/"
DEFAULT_WAN_MIRRORS = (
    "https://githubproxy.cc/",
    "https://gh-proxy.org/",
    "https://cdn.gh-proxy.com/",
)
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


def detect_proxy() -> Optional[str]:
    proxy = os.environ.get("https_proxy") or os.environ.get("http_proxy")
    if proxy:
        return proxy
    try:
        with socket.create_connection(("127.0.0.1", 7890), timeout=0.2):
            return "http://127.0.0.1:7890"
    except Exception:
        return None


def validate_spider_jar(data: bytes, forbid_native_guard: bool = True) -> Tuple[bool, str, Set[str]]:
    """结构级校验 spider.jar：确认 ZIP 完整、含 classes.dex、无原生防盗 .so 锁，并提取爬虫类表。"""
    if not data or len(data) < 100_000:
        return False, f"jar too small ({len(data) if data else 0} bytes)", set()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if "classes.dex" not in names:
                return False, "missing classes.dex", set()
            if forbid_native_guard:
                native_guards = [n for n in names if n.endswith(".so") or "guard" in n.lower()]
                if native_guards:
                    return False, f"native DRM/guard detected: {native_guards[:3]}", set()
            dex = zf.read("classes.dex")
    except zipfile.BadZipFile:
        return False, "invalid/truncated zip archive", set()
    except Exception as e:
        return False, f"zip inspect error: {e}", set()

    classes = set(
        m.decode("ascii", "ignore")
        for m in re.findall(rb"Lcom/github/catvod/spider/([A-Za-z0-9_]+);", dex)
    )
    if not classes:
        return False, "no com.github.catvod.spider classes found in classes.dex", set()
    return True, f"valid pure-Java dex ({len(classes)} spider classes)", classes


def validate_epg_xml(data: bytes) -> bool:
    return bool(data and len(data) >= 10_000 and b"<tv" in data[:1024])


def validate_json_bytes(data: bytes) -> bool:
    return bool(data and len(data) >= 1_000 and b"{" in data[:128])


async def select_best_wan_mirror(
    session: aiohttp.ClientSession,
    mirrors: Sequence[str],
    probe_raw_url: str,
    timeout_sec: float = 6.0,
    sample_bytes: int = 262_144,
) -> Tuple[str, List[Dict[str, Any]]]:
    """用电视真实 okhttp/3.15 UA 并发测速各 GitHub 加速镜像真实吞吐（默认拉取 256KB 防慢速限流陷阱）。"""
    candidates = [m if m.endswith("/") else f"{m}/" for m in (mirrors or DEFAULT_WAN_MIRRORS)]
    expect_zip = probe_raw_url.lower().endswith((".jar", ".zip"))

    async def probe_one(prefix: str) -> Dict[str, Any]:
        target = f"{prefix}{probe_raw_url}"
        t0 = time.time()
        try:
            async with session.get(
                target,
                headers=TVBOX_HEADERS,
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
                allow_redirects=True,
            ) as resp:
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(32768):
                    buf.extend(chunk)
                    if len(buf) >= sample_bytes:
                        break
                ms = round((time.time() - t0) * 1000, 1)
                head = bytes(buf[:16])
                valid_magic = head.startswith(b"PK") if expect_zip else (b"{" in bytes(buf[:256]))
                ok = resp.status == 200 and valid_magic and len(buf) >= (65536 if expect_zip else 256)
                return {
                    "mirror": prefix,
                    "ok": ok,
                    "status": resp.status,
                    "bytes": len(buf),
                    "latency_ms": ms,
                }
        except Exception as e:
            ms = round((time.time() - t0) * 1000, 1)
            return {"mirror": prefix, "ok": False, "status": 0, "bytes": 0, "latency_ms": ms, "error": type(e).__name__}

    results = list(await asyncio.gather(*(probe_one(m) for m in candidates)))
    alive = [r for r in results if r["ok"]]
    if alive:
        alive.sort(key=lambda x: x["latency_ms"])
        best = alive[0]["mirror"]
        print(f"[tv-flow] Selected WAN mirror (okhttp UA, {alive[0]['bytes']}B): {best} ({alive[0]['latency_ms']}ms)")
        return best, results

    fallback = candidates[0]
    print(f"[Warn] All WAN mirrors failed okhttp probe; falling back to {fallback}")
    return fallback, results


async def fetch_bytes_with_fallback(
    session: aiohttp.ClientSession,
    url: str,
    mirrors: Sequence[str] = DEFAULT_WAN_MIRRORS,
    timeout_sec: float = 20.0,
) -> Optional[bytes]:
    """抓取上游文本或二进制资产；GitHub 代理异常时自动依次降级到国内加速镜像直连。"""
    proxy = detect_proxy() if "github" in url.lower() else None
    attempts: List[Tuple[str, Optional[str]]] = [(url, proxy)]
    if url.startswith(GITHUB_RAW_PREFIX):
        for mirror in mirrors:
            m = mirror if mirror.endswith("/") else f"{mirror}/"
            attempts.append((f"{m}{url}", None))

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


async def sync_cached_asset(
    session: aiohttp.ClientSession,
    url: str,
    dest_path: Path,
    label: str,
    mirrors: Sequence[str] = DEFAULT_WAN_MIRRORS,
    ttl_hours: float = 0.0,
    force_refresh: bool = False,
    validator: Optional[Callable[[bytes], bool]] = None,
    min_bytes: int = 1024,
    lkg_path: Optional[Path] = None,
) -> Tuple[Optional[bytes], str]:
    """下载并原子缓存静态依赖；支持 TTL 跳过重复下载、结构校验、旧缓存回退及 .lkg 快照自愈恢复。"""
    def _check(buf: Optional[bytes]) -> bool:
        if not buf or len(buf) < min_bytes:
            return False
        return validator(buf) if validator else True

    if not force_refresh and ttl_hours > 0 and dest_path.exists():
        age_hours = (time.time() - dest_path.stat().st_mtime) / 3600.0
        if age_hours < ttl_hours:
            cached = dest_path.read_bytes()
            if _check(cached):
                print(f"[tv-flow] Reusing fresh {label}: {dest_path.name} ({len(cached)} bytes, age={age_hours:.1f}h)")
                return cached, "cache_fresh"

    data = await fetch_bytes_with_fallback(session, url, mirrors=mirrors, timeout_sec=60.0)
    if _check(data) and data is not None:
        atomic_write_bytes(dest_path, data)
        print(f"[tv-flow] Cached {label}: {dest_path.name} ({len(data)} bytes)")
        return data, "refreshed"

    if dest_path.exists():
        existing = dest_path.read_bytes()
        if _check(existing):
            print(f"[Warn] Failed to refresh {label}, reusing cached {dest_path}")
            return existing, "cache_fallback"

    if lkg_path is not None and lkg_path.exists():
        lkg_bytes = lkg_path.read_bytes()
        if _check(lkg_bytes):
            atomic_write_bytes(dest_path, lkg_bytes)
            print(f"[tv-flow] Restored {label} from immutable LKG snapshot: {lkg_path}")
            return lkg_bytes, "lkg_restored"

    print(f"[Warn] Failed to fetch {label} and no valid local/LKG cache exists.")
    return None, "failed"
