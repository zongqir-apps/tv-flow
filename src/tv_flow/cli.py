import argparse
import asyncio
import json
import sys
from pathlib import Path

# Ensure src directory is in sys.path when invoked directly as a script
_src_dir = str(Path(__file__).resolve().parent.parent)
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

from tv_flow.core import TvFlowEngine
from tv_flow.verify import build_status_snapshot, run_verify


def _print_status_human(snap: dict) -> None:
    print(f"tv-flow status : {snap['status']}")
    print(f"last run       : {snap['generated_at']} (age={snap['age_hours']}h)")
    print(f"VOD sites      : {snap['vod_sites_count']} (default home: {snap['default_home_site']})")
    print(f"Live channels  : mom={snap['mom_live_channels']}, pro={snap['pro_live_streams']}")
    print(f"Caches         : spider={snap['spider_cached']}, lkg_ready={snap['lkg_ready']}, caddy_synced={snap['caddy_synced']}")
    eps = snap["endpoints"]
    print(f"  LAN  : {eps['lan']}")
    print(f"  IPv6 : {eps['ipv6']}")
    print(f"  WAN  : {eps['wan']}")
    health = snap.get("health") or {}
    reasons = health.get("reasons") or []
    if reasons:
        print(f"Warnings       : {'; '.join(reasons)}")


def _print_verify_human(report: dict) -> None:
    verdict = "PASS" if report["ok"] else "FAIL"
    print(f"[tv-flow verify] {verdict} ({report['passed']}/{report['total']} checks, strict={report['strict']})")
    for chk in report["checks"]:
        mark = "OK  " if chk["ok"] else ("FAIL" if chk["critical"] else "WARN")
        print(f"  [{mark}] {chk['name']:22s} -> {chk['detail']}")


def main():
    parser = argparse.ArgumentParser(description="tv-flow: 智能家庭电视源自愈、多源测活与自动分发管道")
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    run_parser = subparsers.add_parser("run", help="执行全网多源抓取、并发测活并生成自愈 M3U 与点播配置")
    run_parser.add_argument("-c", "--config", default="config/config.yaml", help="配置文件路径")
    run_parser.add_argument("--concurrency", type=int, default=None, help="并发探测协程数")
    run_parser.add_argument("--vod-only", action="store_true", help="仅刷新点播源、去广告规则与多端配置")
    run_parser.add_argument("--force-refresh", action="store_true", help="忽略本地 TTL 强制重新下载 spider.jar 与 e.xml")
    run_parser.add_argument("--notify-dida", action="store_true", help="将运行结果同步至滴答清单巡检雷达（健康静默，异常唤醒）")

    status_parser = subparsers.add_parser("status", help="查看最近一次运行健康摘要、缓存状态与三端订阅地址")
    status_parser.add_argument("-c", "--config", default="config/config.yaml", help="配置文件路径")
    status_parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    verify_parser = subparsers.add_parser("verify", help="端到端独立验收配置契约、JAR 完整性、Caddy 与公网镜像")
    verify_parser.add_argument("-c", "--config", default="config/config.yaml", help="配置文件路径")
    verify_parser.add_argument("--strict", action="store_true", help="严格模式：任意非关键告警也视为失败返回非零退出码")
    verify_parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    args = parser.parse_args()

    if args.command == "run" or args.command is None:
        cfg = getattr(args, "config", "config/config.yaml")
        engine = TvFlowEngine(config_path=cfg)
        asyncio.run(
            engine.run(
                max_concurrent=getattr(args, "concurrency", None),
                vod_only=getattr(args, "vod_only", False),
                force_refresh=getattr(args, "force_refresh", False),
                notify_dida=getattr(args, "notify_dida", False),
            )
        )
    elif args.command == "status":
        engine = TvFlowEngine(config_path=args.config)
        snap = build_status_snapshot(engine.config, engine.resolve_output_dir())
        if args.json:
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        else:
            _print_status_human(snap)
    elif args.command == "verify":
        engine = TvFlowEngine(config_path=args.config)
        ok, report = asyncio.run(run_verify(engine.config, engine.resolve_output_dir(), strict=args.strict))
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_verify_human(report)
        sys.exit(0 if ok else 1)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
