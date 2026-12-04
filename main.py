"""CLI entry point for QWeather daily forecast and sudden-change notifier."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from config import Config
from http_client import HttpError
from monitor import run_daily, run_test, run_watch
from qweather import QWeatherError
from server import run_server


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="和风天气定时早报与天气突变提醒工具",
    )
    parser.add_argument(
        "mode",
        choices=("daily", "watch", "test", "serve"),
        help="daily=每日3天预报早报; watch=监控天气突变与灾害预警; test=测试连通性与推送; serve=启动Web设置页",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=None,
        help="指定 .env 配置文件路径（默认读取项目目录下的 .env）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出详细日志",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    base_dir = Path(__file__).resolve().parent
    try:
        config = Config.from_env(base_dir, env_file=args.env)
        if args.mode == "serve":
            run_server(config, base_dir=base_dir)
            return 0
        if args.mode == "daily":
            results = run_daily(config)
        elif args.mode == "watch":
            results = run_watch(config)
        else:
            results = run_test(config)
    except (ValueError, HttpError, QWeatherError) as exc:
        logging.error("Execution failed: %s", exc)
        return 1

    failed = [r for r in results if not r.ok]
    if results and len(failed) == len(results):
        logging.error("All configured notification channels failed.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
