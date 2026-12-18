"""Windows and network facts the server needs: addresses, elevation, firewall rules."""
from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import subprocess
import sys
from typing import Any

_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def local_ipv4s() -> list[str]:
    """This machine's private IPv4 addresses, the default-route interface first."""
    found: list[str] = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("223.5.5.5", 9))  # UDP connect sends nothing; it only picks the outbound interface
        found.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    try:
        found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except socket.gaierror:
        pass
    unique: list[str] = []
    for ip in found:  # 169.254.x.x belongs to an adapter without a DHCP answer, such as an idle VMware NIC
        if not ip.startswith(("127.", "169.254.")) and ip not in unique:
            unique.append(ip)
    return unique


def local_hostname() -> str | None:
    """The computer's mDNS name, provided its hostname is a valid DNS label."""
    label = socket.gethostname().strip().lower()
    return f"{label}.local" if _LABEL.fullmatch(label) else None


def is_elevated() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def rule_specs(http_port: int, https_port: int) -> list[tuple[str, str, int]]:
    """Inbound rules the server needs: name, protocol, port. All limited to the local subnet."""
    return [("PhonePC HTTP", "TCP", http_port), ("PhonePC HTTPS", "TCP", https_port), ("PhonePC mDNS", "UDP", 5353)]


def firewall_status(specs: list[tuple[str, str, int]]) -> dict[str, bool]:
    """Which of the inbound rules exist, are enabled, allow traffic and use the expected port."""
    names = ",".join(f"'{name}'" for name, _, _ in specs)
    # netsh stores its "name" as the rule's DisplayName; the internal Name is a GUID, so -Name
    # would never find the rules this program created.
    script = (
        f"Get-NetFirewallRule -DisplayName {names} -ErrorAction SilentlyContinue | ForEach-Object {{ "
        "[pscustomobject]@{ name = $_.Name; displayName = $_.DisplayName; enabled = [string]$_.Enabled; action = [string]$_.Action; "
        "port = [string]($_ | Get-NetFirewallPortFilter).LocalPort } } | ConvertTo-Json -Compress"
    )
    try:
        out = _powershell(script, 60)
    except (OSError, subprocess.SubprocessError):
        return {name: False for name, _, _ in specs}
    return _parse_firewall(out, specs)


def _parse_firewall(out: str, specs: list[tuple[str, str, int]]) -> dict[str, bool]:
    try:
        data: Any = json.loads(out) if out.strip() else []
    except ValueError:
        data = []
    rules = {rule.get("displayName"): rule for rule in (data if isinstance(data, list) else [data])}
    status = {}
    for name, _, port in specs:
        rule = rules.get(name) or {}
        status[name] = str(rule.get("enabled")) == "True" and str(rule.get("action")) == "Allow" and str(rule.get("port")) == str(port)
    return status


def install_firewall_rules(specs: list[tuple[str, str, int]]) -> bool:
    """(Re)create the inbound rules. Windows asks for administrator consent once; needs a worker thread."""
    commands = [f'netsh advfirewall firewall delete rule name="{name}"' for name, _, _ in specs]
    commands += [
        f'netsh advfirewall firewall add rule name="{name}" dir=in action=allow protocol={proto} '
        f"localport={port} remoteip=localsubnet profile=any"
        for name, proto, port in specs
    ]
    script = "Start-Process cmd -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '/c " + "&".join(commands) + "'"
    try:
        _powershell(script, 900)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def restart_elevated(arguments: list[str]) -> bool:
    """Start this program again as administrator (one consent prompt) so it can drive elevated windows."""
    quoted = subprocess.list2cmdline(arguments)
    script = (
        "$env:PHONEPC_HANDOFF='1'; "
        f"Start-Process -FilePath {_ps_quote(sys.executable)} -ArgumentList {_ps_quote(quoted)} "
        f"-Verb RunAs -WorkingDirectory {_ps_quote(os.getcwd())} -ErrorAction Stop"
    )
    try:
        _powershell(script, 900)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _ps_quote(text: str) -> str:
    """A single-quoted PowerShell literal, safe for paths containing quotes or spaces."""
    return "'" + text.replace("'", "''") + "'"


def _powershell(script: str, timeout: float) -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if result.returncode != 0:
        raise subprocess.SubprocessError(result.stderr.strip()[-300:])
    return result.stdout
