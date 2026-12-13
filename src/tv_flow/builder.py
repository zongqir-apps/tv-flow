import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from tv_flow.models import StreamItem, atomic_copy, atomic_write_text, count_m3u_channels

LKG_DIR_NAME = ".lkg"


def extract_curated_spiders(
    box_data: Optional[dict],
    allowed_apis: List[str],
    available_dex_classes: Optional[Set[str]] = None,
) -> Tuple[List[dict], List[str]]:
    """从上游 jsm.json 提取免登录高清纯 Java 爬虫站，并与 spider.jar DEX 类表交叉校验。"""
    skipped_missing_class: List[str] = []
    curated: List[dict] = []

    def _class_exists(api: str) -> bool:
        if not available_dex_classes:
            return True
        if not api.startswith("csp_"):
            return True
        return api.removeprefix("csp_") in available_dex_classes

    if _class_exists("csp_Douban"):
        curated.append(
            {
                "key": "douban",
                "name": "豆瓣热播 (推荐)",
                "type": 3,
                "api": "csp_Douban",
                "searchable": 0,
                "quickSearch": 0,
                "filterable": 0,
            }
        )
    else:
        skipped_missing_class.append("csp_Douban")

    if not box_data:
        return curated, skipped_missing_class

    allowed_set = set(allowed_apis)
    for site in box_data.get("sites", []):
        api = str(site.get("api", ""))
        if api not in allowed_set or api.startswith("./"):
            continue
        ext = site.get("ext", "")
        if isinstance(ext, str) and ext.strip().startswith("./"):
            continue
        if "Cloud-drive" in json.dumps(ext, ensure_ascii=False):
            continue
        if not _class_exists(api):
            skipped_missing_class.append(f"{site.get('name', site.get('key'))}({api})")
            continue
        curated.append(dict(site))
    return curated, skipped_missing_class


def extract_ad_rules(rules_data: Optional[dict]) -> Tuple[List[dict], List[str], List[str]]:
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


def merge_and_prioritize_sites(
    curated_spiders: List[dict],
    cms_sites: List[dict],
    cms_latencies: Optional[Dict[str, float]] = None,
) -> List[dict]:
    """合并去重并按实测体验排序：小苹果(#1) -> 非凡(#2) -> 其余直连 CMS(按延迟升序) -> 纯 Java 爬虫 -> 豆瓣垫后。"""
    merged: List[dict] = []
    seen_keys = set()
    for site in curated_spiders + cms_sites:
        key = site.get("key")
        if key and key not in seen_keys:
            seen_keys.add(key)
            merged.append(site)

    lat_map = cms_latencies or {}

    def sort_priority(site: dict) -> Tuple[int, float]:
        key = str(site.get("key", ""))
        api = str(site.get("api", ""))
        if key == "苹果":
            return (0, 0.0)
        if key == "feifan":
            return (1, lat_map.get(key, 0.0))
        if site.get("type") == 0:
            return (2, lat_map.get(key, 99999.0))
        if api == "csp_Douban":
            return (9, 0.0)
        return (3, 0.0)

    return sorted(merged, key=sort_priority)


def build_box_config(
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


def validate_box_config(payload: dict, min_vod_sites: int = 3) -> Tuple[bool, List[str]]:
    errors: List[str] = []
    if not isinstance(payload, dict):
        return False, ["payload is not a JSON object"]
    spider = payload.get("spider")
    if not isinstance(spider, str) or ";md5;" not in spider:
        errors.append("missing or invalid spider field (expected <url>;md5;<hex>)")
    sites = payload.get("sites")
    if not isinstance(sites, list) or len(sites) < min_vod_sites:
        errors.append(f"insufficient sites: {len(sites) if isinstance(sites, list) else 0} < {min_vod_sites}")
    else:
        for idx, s in enumerate(sites):
            if not isinstance(s, dict) or not s.get("key") or not s.get("api"):
                errors.append(f"malformed site at index {idx}")
                break
    lives = payload.get("lives")
    if not isinstance(lives, list) or not lives:
        errors.append("missing lives section")
    return len(errors) == 0, errors


def _existing_box_is_healthy(path: Path, min_vod_sites: int) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ok, _ = validate_box_config(data, min_vod_sites=min_vod_sites)
        return ok
    except Exception:
        return False


def publish_live_outputs(
    mom_results: List[StreamItem],
    pro_results: List[StreamItem],
    mom_file: Path,
    pro_file: Path,
    lan_epg_url: str,
    min_mom_channels: int = 15,
) -> Tuple[bool, str]:
    """熔断保护写回直播 M3U：若新测活数低于阈值，优先保留旧版或从 .lkg 快照恢复。"""
    existing_mom = count_m3u_channels(mom_file)
    if len(mom_results) < min_mom_channels:
        if existing_mom >= min_mom_channels:
            reason = (
                f"live circuit-breaker tripped: new mom_channels={len(mom_results)} < {min_mom_channels}, "
                f"preserved last-known-good ({existing_mom} channels)"
            )
            print(f"[CircuitBreaker] {reason}")
            return False, reason
        lkg_mom = mom_file.parent / LKG_DIR_NAME / mom_file.name
        lkg_pro = pro_file.parent / LKG_DIR_NAME / pro_file.name
        lkg_cnt = count_m3u_channels(lkg_mom)
        if lkg_cnt >= min_mom_channels:
            atomic_copy(lkg_mom, mom_file)
            if lkg_pro.exists():
                atomic_copy(lkg_pro, pro_file)
            reason = (
                f"live circuit-breaker tripped: new mom_channels={len(mom_results)} < {min_mom_channels}, "
                f"restored from .lkg snapshot ({lkg_cnt} channels)"
            )
            print(f"[CircuitBreaker] {reason}")
            return False, reason

    mom_lines = [f'#EXTM3U name="Mom-Live-AutoHeal" x-tvg-url="{lan_epg_url}"']
    for it in mom_results:
        mom_lines.append(it.raw_extinf)
        mom_lines.append(it.url)
    atomic_write_text(mom_file, "\n".join(mom_lines) + "\n")

    pro_lines = [f'#EXTM3U name="Pro-Live-All" x-tvg-url="{lan_epg_url}"']
    for it in pro_results:
        pro_lines.append(it.raw_extinf)
        pro_lines.append(it.url)
    atomic_write_text(pro_file, "\n".join(pro_lines) + "\n")
    return True, f"published {len(mom_results)} mom channels, {len(pro_results)} pro streams"


def publish_box_outputs(
    lan_box: dict,
    ipv6_box: dict,
    wan_box: dict,
    output_dir: Path,
    vod_template: str,
    min_vod_sites: int = 3,
    min_alive_cms: int = 1,
    alive_cms_count: int = 0,
) -> Tuple[bool, str]:
    """熔断保护原子写回三端 box JSON：结构校验不通过或 CMS 不足时保留上一版或从 .lkg 恢复。"""
    box_lan_file = output_dir / "box-lan.json"
    box_ipv6_file = output_dir / "box-ipv6.json"
    box_wan_file = output_dir / "box.json"
    vod_legacy_file = output_dir / vod_template

    ok, errs = validate_box_config(lan_box, min_vod_sites=min_vod_sites)
    if alive_cms_count < min_alive_cms:
        ok = False
        errs.append(f"alive_cms={alive_cms_count} < min_alive_cms={min_alive_cms}")

    if not ok:
        if _existing_box_is_healthy(box_lan_file, min_vod_sites=min_vod_sites):
            reason = f"vod circuit-breaker tripped ({'; '.join(errs)}), preserved last-known-good box*.json"
            print(f"[CircuitBreaker] {reason}")
            return False, reason
        lkg_dir = output_dir / LKG_DIR_NAME
        if _existing_box_is_healthy(lkg_dir / "box-lan.json", min_vod_sites=min_vod_sites):
            for fname in ("box-lan.json", "box-ipv6.json", "box.json", vod_template):
                src = lkg_dir / fname
                if src.exists():
                    atomic_copy(src, output_dir / fname)
            reason = f"vod circuit-breaker tripped ({'; '.join(errs)}), restored box*.json from .lkg snapshot"
            print(f"[CircuitBreaker] {reason}")
            return False, reason

    for target_path, payload in (
        (box_lan_file, lan_box),
        (box_ipv6_file, ipv6_box),
        (box_wan_file, wan_box),
        (vod_legacy_file, wan_box),
    ):
        atomic_write_text(target_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return True, f"published {len(lan_box.get('sites', []))} vod sites"


def save_lkg_snapshot(
    output_dir: Path, spider_filename: str, mom_name: str, pro_name: str, vod_template: str
) -> Tuple[bool, str]:
    """仅在健康轮次落盘不可变 Last-Known-Good 快照到 output/.lkg/，防主文件损坏与远端双断。"""
    try:
        lkg_dir = output_dir / LKG_DIR_NAME
        lkg_dir.mkdir(parents=True, exist_ok=True)
        files = (
            "box-lan.json",
            "box-ipv6.json",
            "box.json",
            vod_template,
            spider_filename,
            "e.xml",
            "qist_jsm.json",
            mom_name,
            pro_name,
        )
        saved = 0
        for fname in files:
            src = output_dir / fname
            if src.exists():
                atomic_copy(src, lkg_dir / fname)
                saved += 1
        print(f"[tv-flow] Saved immutable LKG snapshot ({saved} files): {lkg_dir}")
        return True, f"saved {saved} files"
    except Exception as e:
        print(f"[Warn] Could not save LKG snapshot ({e})")
        return False, str(e)


def sync_to_caddy(output_dir: Path, caddy_dir: Path, spider_filename: str, mom_name: str, pro_name: str) -> Tuple[bool, str]:
    """原子同步全部有效产物到 Caddy 静态目录（杜绝读到写了一半的残缺文件）。"""
    try:
        caddy_dir.mkdir(parents=True, exist_ok=True)
        copies = [
            (output_dir / mom_name, caddy_dir / "live.m3u"),
            (output_dir / mom_name, caddy_dir / "mom-live.m3u"),
            (output_dir / pro_name, caddy_dir / "pro.m3u"),
            (output_dir / pro_name, caddy_dir / "pro-live.m3u"),
            (output_dir / "box-lan.json", caddy_dir / "box.json"),
            (output_dir / "box-ipv6.json", caddy_dir / "box-ipv6.json"),
            (output_dir / "box.json", caddy_dir / "box-wan.json"),
            (output_dir / spider_filename, caddy_dir / spider_filename),
            (output_dir / "e.xml", caddy_dir / "e.xml"),
            (output_dir / "health.json", caddy_dir / "health.json"),
        ]
        synced = 0
        for src, dst in copies:
            if src.exists():
                atomic_copy(src, dst)
                synced += 1
        print(f"[tv-flow] Atomically synchronized {synced} files to Caddy LAN/IPv6 site: {caddy_dir}")
        return True, f"synced {synced} files"
    except Exception as e:
        print(f"[tv-flow] Notice: Could not sync to Caddy site ({e})")
        return False, str(e)
