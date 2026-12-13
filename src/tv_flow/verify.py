import asyncio
import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

from tv_flow.builder import LKG_DIR_NAME, validate_box_config
from tv_flow.models import count_m3u_channels
from tv_flow.net import CADDY_TV_DIR, TVBOX_HEADERS, create_resolver, validate_spider_jar

DIDA_CARD_SCRIPT = Path("/vol1/1000/code/os/ai-assistant/scripts/dida-card")
DIDA_RADAR_KEY = "cron:tv-flow:health"


def load_health_report(output_dir: Path) -> Optional[Dict[str, Any]]:
    health_file = output_dir / "health.json"
    if not health_file.exists():
        return None
    try:
        return json.loads(health_file.read_text(encoding="utf-8"))
    except Exception:
        return None


def build_status_snapshot(config: dict, output_dir: Path) -> Dict[str, Any]:
    health = load_health_report(output_dir)
    vod_cfg = config.get("vod", {})
    out_cfg = config.get("output", {})
    lan_base = vod_cfg.get("lan_base_url", "http://192.168.0.116:20180/tv").rstrip("/")
    ipv6_base = vod_cfg.get("ipv6_base_url", "https://fn.zongqir.com:20143/tv").rstrip("/")
    github_repo = vod_cfg.get("github_repo", "zongqir-apps/tv-flow")
    spider_filename = vod_cfg.get("spider_filename", "spider.jar")

    wan_mirror = (health or {}).get("vod", {}).get("active_wan_mirror") or "https://gh-proxy.org/"
    mom_file = output_dir / out_cfg.get("mom_file", "mom-live.m3u")
    pro_file = output_dir / out_cfg.get("pro_file", "pro-live.m3u")
    spider_file = output_dir / spider_filename

    box_lan = output_dir / "box-lan.json"
    site_count = 0
    first_site = ""
    if box_lan.exists():
        try:
            d = json.loads(box_lan.read_text(encoding="utf-8"))
            sites = d.get("sites", [])
            site_count = len(sites)
            if sites:
                first_site = str(sites[0].get("name", ""))
        except Exception:
            pass

    age_hours: Optional[float] = None
    if health and "generated_at_epoch" in health:
        age_hours = round((time.time() - float(health["generated_at_epoch"])) / 3600.0, 2)

    return {
        "status": (health or {}).get("status", "unknown"),
        "generated_at": (health or {}).get("generated_at", "never"),
        "age_hours": age_hours,
        "vod_sites_count": site_count,
        "default_home_site": first_site,
        "mom_live_channels": count_m3u_channels(mom_file),
        "pro_live_streams": count_m3u_channels(pro_file),
        "spider_cached": spider_file.exists(),
        "lkg_ready": (output_dir / LKG_DIR_NAME / spider_filename).exists() and (output_dir / LKG_DIR_NAME / "box-lan.json").exists(),
        "caddy_synced": (CADDY_TV_DIR / "box.json").exists() and (CADDY_TV_DIR / spider_filename).exists(),
        "endpoints": {
            "lan": f"{lan_base}/box.json",
            "ipv6": f"{ipv6_base}/box-ipv6.json",
            "wan": f"{wan_mirror}https://raw.githubusercontent.com/{github_repo}/main/output/box.json",
        },
        "health": health,
    }


async def _http_check_status(
    session: aiohttp.ClientSession, url: str, expected_status: int = 200, timeout_sec: float = 6.0
) -> Tuple[bool, int, float, str]:
    t0 = time.time()
    try:
        async with session.get(
            url, headers=TVBOX_HEADERS, timeout=aiohttp.ClientTimeout(total=timeout_sec), allow_redirects=True
        ) as resp:
            await resp.content.read(256)
            return resp.status == expected_status, resp.status, round((time.time() - t0) * 1000, 1), ""
    except Exception as e:
        return False, 0, round((time.time() - t0) * 1000, 1), type(e).__name__


async def run_verify(config: dict, output_dir: Path, strict: bool = False) -> Tuple[bool, Dict[str, Any]]:
    """独立验收全部本地产物、spider.jar 结构/MD5、.lkg 快照、Caddy LAN/HTTPS 证书锁死与公网镜像。"""
    safety = config.get("safety", {})
    min_mom = int(safety.get("min_mom_channels", 15))
    min_vod = int(safety.get("min_vod_sites", 3))
    max_age_h = float(safety.get("max_health_age_hours", 36.0))
    forbid_native = bool(safety.get("forbid_native_guard", True))

    vod_cfg = config.get("vod", {})
    out_cfg = config.get("output", {})
    lan_base = vod_cfg.get("lan_base_url", "http://192.168.0.116:20180/tv").rstrip("/")
    ipv6_base = vod_cfg.get("ipv6_base_url", "https://fn.zongqir.com:20143/tv").rstrip("/")
    spider_filename = vod_cfg.get("spider_filename", "spider.jar")
    mom_file = output_dir / out_cfg.get("mom_file", "mom-live.m3u")
    spider_file = output_dir / spider_filename
    lkg_dir = output_dir / LKG_DIR_NAME

    checks: List[Dict[str, Any]] = []

    def add_check(name: str, ok: bool, detail: str, critical: bool = True) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "critical": critical})

    # 1. JSON 产物校验
    lan_box_data: Optional[dict] = None
    wan_box_data: Optional[dict] = None
    for fname in ("box-lan.json", "box-ipv6.json", "box.json"):
        fpath = output_dir / fname
        if not fpath.exists():
            add_check(f"file:{fname}", False, "missing file")
            continue
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
            ok, errs = validate_box_config(data, min_vod_sites=min_vod)
            add_check(f"schema:{fname}", ok, f"{len(data.get('sites', []))} sites" if ok else "; ".join(errs))
            if fname == "box-lan.json":
                lan_box_data = data
            elif fname == "box.json":
                wan_box_data = data
        except Exception as e:
            add_check(f"schema:{fname}", False, f"invalid JSON: {e}")

    # 2. spider.jar 完整性、纯 Java 校验与 MD5 一致性
    if spider_file.exists():
        jar_bytes = spider_file.read_bytes()
        jar_ok, jar_msg, _ = validate_spider_jar(jar_bytes, forbid_native_guard=forbid_native)
        actual_md5 = hashlib.md5(jar_bytes).hexdigest()
        add_check("jar:structure", jar_ok, jar_msg)
        if lan_box_data:
            spider_str = str(lan_box_data.get("spider", ""))
            md5_match = spider_str.endswith(f";md5;{actual_md5}")
            add_check("jar:md5_match", md5_match, f"md5={actual_md5}")
    else:
        add_check("jar:exists", False, f"missing {spider_file}")

    # 3. 直播白名单频道数校验
    mom_cnt = count_m3u_channels(mom_file)
    add_check("live:mom_channels", mom_cnt >= min_mom, f"{mom_cnt} channels (min={min_mom})")

    # 4. .lkg 不可变自愈快照 + health.json 新鲜度与熔断状态校验
    lkg_ready = (lkg_dir / spider_filename).exists() and (lkg_dir / "box-lan.json").exists()
    add_check("lkg:snapshot", lkg_ready, f"{lkg_dir}" if lkg_ready else "missing .lkg snapshot", critical=False)

    health = load_health_report(output_dir)
    if health and "generated_at_epoch" in health:
        age_h = (time.time() - float(health["generated_at_epoch"])) / 3600.0
        add_check("health:freshness", age_h <= max_age_h, f"age={age_h:.1f}h (max={max_age_h}h)", critical=False)
        status_ok = health.get("status") == "healthy"
        add_check("health:status", status_ok, f"status={health.get('status')}", critical=strict)
    else:
        add_check("health:exists", False, "missing health.json", critical=False)

    # 5. 网络端到端复验：Caddy LAN + 公网 WAN 镜像（okhttp/3.15 UA）
    conn = aiohttp.TCPConnector(limit=10, ssl=False, resolver=create_resolver())
    async with aiohttp.ClientSession(connector=conn, trust_env=False) as session:
        lan_targets = [
            f"{lan_base}/box.json",
            f"{lan_base}/box-ipv6.json",
            f"{lan_base}/{spider_filename}",
            f"{lan_base}/e.xml",
            f"{lan_base}/live.m3u",
        ]
        lan_results = await asyncio.gather(*(_http_check_status(session, u, 200, timeout_sec=4.0) for u in lan_targets))
        for u, (ok, code, ms, err) in zip(lan_targets, lan_results):
            note = f"HTTP {code} ({ms}ms)" if not err else f"{err} ({ms}ms)"
            add_check(f"caddy:{u.rsplit('/', 1)[-1]}", ok, note)

        if wan_box_data:
            wan_spider_url = str(wan_box_data.get("spider", "")).split(";md5;")[0]
            if wan_spider_url.startswith("http"):
                ok, code, ms, err = await _http_check_status(session, wan_spider_url, 200, timeout_sec=8.0)
                note = f"HTTP {code} ({ms}ms) -> {wan_spider_url[:65]}" if not err else f"{err} ({ms}ms)"
                add_check("wan:spider_mirror", ok, note, critical=False)

    # 6. 正规 TLS 证书链校验：IPv6/HTTPS 入口 (启用真实证书校验，不使用 ssl=False) + 根目录 403 最小暴露审计
    if ipv6_base.startswith("https://"):
        parsed = urlparse(ipv6_base)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        tls_conn = aiohttp.TCPConnector(limit=6, resolver=create_resolver())
        async with aiohttp.ClientSession(connector=tls_conn, trust_env=False) as tls_session:
            https_checks = [
                ("https:box-ipv6.json", f"{ipv6_base}/box-ipv6.json", 200),
                (f"https:{spider_filename}", f"{ipv6_base}/{spider_filename}", 200),
                ("https:lockdown_root", f"{origin}/", 403),
            ]
            tls_results = await asyncio.gather(
                *(_http_check_status(tls_session, url, expected, timeout_sec=6.0) for _, url, expected in https_checks)
            )
            for (cname, _, expected), (ok, code, ms, err) in zip(https_checks, tls_results):
                note = f"TLS verified HTTP {code} (expect {expected}, {ms}ms)" if not err else f"TLS/HTTP err: {err} ({ms}ms)"
                add_check(cname, ok, note)

    failed_critical = [c for c in checks if not c["ok"] and c["critical"]]
    failed_any = [c for c in checks if not c["ok"]]
    overall_ok = (len(failed_any) == 0) if strict else (len(failed_critical) == 0)

    return overall_ok, {
        "ok": overall_ok,
        "strict": strict,
        "checked_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "passed": sum(1 for c in checks if c["ok"]),
        "total": len(checks),
        "checks": checks,
    }


def notify_dida_radar(health: Dict[str, Any], dry_run: bool = False) -> Tuple[bool, str]:
    """遵守滴答巡检雷达协议：健康时静默心跳 (0 干扰)，异常/熔断时提权唤醒提醒。"""
    if not DIDA_CARD_SCRIPT.exists():
        return False, "dida-card script not found"

    status = str(health.get("status", "unknown"))
    vod = health.get("vod", {})
    live = health.get("live", {})
    mirror = vod.get("active_wan_mirror", "unknown")
    vod_sites = vod.get("total_sites", 0)
    cms_cnt = len(vod.get("alive_cms", []))
    mom_cnt = live.get("mom_channels", 0)
    reasons = health.get("reasons", [])

    status_summary = f"点播 {vod_sites} 站 (CMS {cms_cnt}) · 直播 {mom_cnt} 台 · 镜像 {mirror}"
    history_line = f"{health.get('generated_at', '')} | {status} | {status_summary}"

    cmd = [
        str(DIDA_CARD_SCRIPT),
        "upsert",
        "--key",
        DIDA_RADAR_KEY,
        "--title",
        "tv-flow 家庭电视自愈",
        "--status",
        status_summary,
        "--exit-criteria",
        "长期运行巡检；仅在家庭不再使用 tv-flow 时手动归档注销",
        "--history-entry",
        history_line,
        "--url",
        "https://docs.zongqir.com/files/tool/tv-flow/README.md",
        "--tags",
        "tv-flow,巡检",
    ]
    if status != "healthy":
        cmd.extend(["--trigger", "--priority", "3", "--note", "; ".join(reasons) or f"状态异常: {status}"])
    else:
        cmd.extend(["--priority", "0"])
    if dry_run:
        cmd.append("--dry-run")

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        if proc.returncode == 0:
            return True, proc.stdout.strip() or "ok"
        return False, proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    except Exception as e:
        return False, str(e)
