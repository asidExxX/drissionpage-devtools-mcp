"""Configuration for the Python-only debugger."""
from __future__ import annotations

import argparse
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class LauncherConfig:
    port: int = 9222
    headless: bool = False
    browser_path: str | None = None
    user_data_dir: str | None = None
    chrome_args: list[str] = field(default_factory=list)
    timeout: float = 10
    script_timeout: float = 30
    max_records: int = 2000
    max_payload: int = 1_000_000
    category_network: bool = True


def resolve_browser_path(explicit: str | None) -> str | None:
    value = explicit or os.environ.get("DRISSIONPAGE_BROWSER_PATH")
    if value:
        return str(Path(value).expanduser())
    paths = [
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    ]
    for path in paths:
        if path.is_file():
            return str(path)
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        if value := shutil.which(name):
            return value
    return None


def normalize_cli_args(argv: list[str]) -> list[str]:
    result = []
    i = 0
    while i < len(argv):
        if argv[i] == "--chrome-arg" and i + 1 < len(argv) and argv[i + 1].startswith("--") and argv[i + 1] != "--":
            result.append(f"--chrome-arg={argv[i + 1]}")
            i += 2
        elif argv[i] == "--":  # compatibility with the old separator before --no-category-network
            i += 1
        else:
            result.append(argv[i])
            i += 1
    return result


def parse_args(argv: list[str] | None = None) -> LauncherConfig:
    import sys
    parser = argparse.ArgumentParser(description="Deep JavaScript debugging through DrissionPage and Python CDP; no Node.js.")
    parser.add_argument("--port", type=int, default=9222, help="Local Chrome remote-debugging port.")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--browser-path", help="Chrome/Chromium executable; also DRISSIONPAGE_BROWSER_PATH.")
    parser.add_argument("--user-data-dir", help="Browser profile directory. Use a dedicated profile for testing.")
    parser.add_argument("--chrome-arg", action="append", default=[], help="Repeatable Chrome argument, e.g. --chrome-arg=--disable-gpu.")
    parser.add_argument("--timeout", type=float, default=10, help="CDP/navigation timeout in seconds.")
    parser.add_argument("--script-timeout", type=float, default=30, help="Script evaluation timeout in seconds.")
    parser.add_argument("--max-records", type=int, default=2000, help="Per-page request/message/frame/script retention limit.")
    parser.add_argument("--max-payload", type=int, default=1_000_000, help="Maximum returned body or retained WebSocket payload characters.")
    parser.add_argument("--no-category-network", action="store_true", help="Hide network and WebSocket collection tools.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(normalize_cli_args(sys.argv[1:] if argv is None else argv))
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if min(args.timeout, args.script_timeout, args.max_records, args.max_payload) <= 0:
        parser.error("timeouts and retention limits must be positive")
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return LauncherConfig(
        port=args.port, headless=args.headless, browser_path=resolve_browser_path(args.browser_path),
        user_data_dir=args.user_data_dir, chrome_args=args.chrome_arg, timeout=args.timeout,
        script_timeout=args.script_timeout, max_records=args.max_records, max_payload=args.max_payload,
        category_network=not args.no_category_network,
    )
