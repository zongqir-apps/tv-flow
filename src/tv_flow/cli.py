import argparse
import asyncio
import sys
from pathlib import Path

# Ensure src directory is in sys.path when invoked directly as a script
_src_dir = str(Path(__file__).resolve().parent.parent)
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

from tv_flow.core import TvFlowEngine


def main():
    parser = argparse.ArgumentParser(description="tv-flow: 智能家庭电视源自愈、多源测活与自动分发管道")
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    # 子命令: run
    run_parser = subparsers.add_parser("run", help="执行全网多源抓取、并发测活并生成自愈 M3U 与点播配置")
    run_parser.add_argument("-c", "--config", default="config/config.yaml", help="配置文件路径")
    run_parser.add_argument("--concurrency", type=int, default=None, help="并发探测协程数")
    run_parser.add_argument("--vod-only", action="store_true", help="仅刷新点播源、去广告规则与多端配置")

    args = parser.parse_args()

    if args.command == "run" or args.command is None:
        cfg = getattr(args, "config", "config/config.yaml")
        concurrency = getattr(args, "concurrency", None)
        vod_only = getattr(args, "vod_only", False)
        engine = TvFlowEngine(config_path=cfg)
        asyncio.run(engine.run(max_concurrent=concurrency, vod_only=vod_only))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
