"""Settings for one run; command line flags override the defaults."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(slots=True)
class Config:
    http_port: int = 8080
    https_port: int = 8443
    panel_port: int = 0  # the PC page; 0 picks a free loopback port
    data_dir: Path = ROOT / "data"
    dry_run: bool = False  # log input instead of injecting it
    mdns: bool = True
    usb: bool = True  # reach the phone over its USB cable through adb, when it allows debugging
    open_panel: bool = True  # show the PC page in the default browser at startup
    allow_control: bool = True
    quality: str = "high"
