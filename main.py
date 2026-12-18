"""Start the PC side of PhonePC.

    python main.py                 start, print the phone address and open the PC page
    python main.py --help          see the options (ports, dry run, ...)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import sys
import webbrowser
from pathlib import Path

from phonepc import netutil
from phonepc.config import Config
from phonepc.server import Server

log = logging.getLogger("phonepc")


def parse_args(argv: list[str] | None = None) -> Config:
    defaults = Config()
    parser = argparse.ArgumentParser(description="在手机上实时查看并操控这台电脑（通过手机热点）")
    parser.add_argument("--http-port", type=int, default=defaults.http_port, help="普通网页端口（手机扫码打开的入口）")
    parser.add_argument("--https-port", type=int, default=defaults.https_port, help="加密网页端口（低延迟模式）")
    parser.add_argument("--panel-port", type=int, default=defaults.panel_port, help="电脑端面板端口（只允许本机访问；0 表示自动选择）")
    parser.add_argument("--data-dir", type=Path, default=defaults.data_dir, help="存放证书和配对记录的目录")
    parser.add_argument("--quality", default=defaults.quality, choices=("smooth", "high", "native"), help="默认画质")
    parser.add_argument("--dry-run", action="store_true", help="只记录手机发来的输入，不真的移动鼠标或敲键盘")
    parser.add_argument("--no-mdns", action="store_true", help="不响应 电脑名.local 这样的域名查询")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开电脑端面板")
    parser.add_argument("--no-usb", action="store_true", help="不尝试通过 USB 数据线（adb）连接手机")
    parser.add_argument("--no-control", action="store_true", help="启动时默认禁止手机操控")
    args = parser.parse_args(argv)
    return Config(
        http_port=args.http_port,
        https_port=args.https_port,
        panel_port=args.panel_port,
        data_dir=args.data_dir,
        dry_run=args.dry_run,
        mdns=not args.no_mdns,
        usb=not args.no_usb,
        open_panel=not args.no_open,
        allow_control=not args.no_control,
        quality=args.quality,
    )


def open_panel(port: int) -> None:
    """Show the PC page; when elevated, go through Explorer so the browser starts unelevated."""
    url = f"http://127.0.0.1:{port}/pc"
    if netutil.is_elevated():
        subprocess.Popen(["explorer.exe", url])
    else:
        webbrowser.open(url)


async def run(config: Config) -> None:
    server = Server(config)
    try:
        await server.start()
    except OSError as exc:
        raise SystemExit(f"启动失败：{exc}（端口 {config.http_port}/{config.https_port} 或面板端口是否被其他程序占用？）")

    ip = server.ips[0] if server.ips else "127.0.0.1"
    name = netutil.local_hostname()
    print(flush=True)
    print("  PhonePC 已启动，手机连上本机热点后：", flush=True)
    print(f"    · 手机浏览器打开  http://{ip}:{config.http_port}  ，或扫电脑端面板上的二维码完成配对")
    if name:
        print(f"    · 固定地址（手机装过证书后可用）  https://{name}:{config.https_port}")
    print(f"    · 电脑端面板  http://127.0.0.1:{server.panel_port}/pc  （只允许本机访问）")
    if server.adb:
        print(f"    · 手机用数据线连着并允许 USB 调试时，还可在手机上打开  http://localhost:{config.http_port}  （不用装证书，不用放行防火墙）")
    if not server.elevated:
        print("    · 当前不是管理员身份：无法操控以管理员身份运行的窗口（如任务管理器、部分安装程序）")
    if config.dry_run:
        print("    · 试运行模式：手机发来的键鼠输入只记录、不执行")
    print("    · 按 Ctrl+C 退出", flush=True)
    print(flush=True)

    if config.open_panel:
        await asyncio.get_running_loop().run_in_executor(None, open_panel, server.panel_port)
    try:
        await server.wait()
    finally:
        await server.stop()
        print("已退出。")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
