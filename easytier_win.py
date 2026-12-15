"""Windows 实现：服务控制、路由、DNS、IPv6、开机自启与单实例。"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from ctypes import wintypes
from pathlib import Path

import easytier_common as common
from easytier_common import Settings

MUTEX_NAME = "Local\\EasyTierPanelMutex"
AUTOSTART_TASK_NAME = "EasyTier 管理面板"
LEGACY_TASK_NAME = "EasyTier Exit Routes"
_MUTEX_HANDLE = None


def _powershell(script: str, *, timeout: float = 30.0) -> str:
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    stdout, stderr, code = common.run_command(args, timeout=timeout, check=False)
    if code != 0:
        detail = stderr.strip() or stdout.strip()
        raise RuntimeError(f"PowerShell 执行失败（返回码 {code}）：{detail}")
    return stdout


def _powershell_json(script: str, *, timeout: float = 30.0):
    text = _powershell(script, timeout=timeout).strip()
    if not text:
        return None
    return json.loads(text)


class Platform:
    autostart_label = "开机自启（托盘）"
    log_source_text = "logs\\easytier-svc.out.log 与 easytier-svc.err.log"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ---------- 权限与单实例 ----------

    def is_elevated(self) -> bool:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())

    def relaunch_elevated(self) -> None:
        params = subprocess.list2cmdline([str(common.SCRIPT_PATH), *sys.argv[1:]])
        code = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, str(common.SCRIPT_PATH.parent), 1
        )
        if code <= 32:
            raise RuntimeError(f"无法以管理员身份启动面板（错误码 {code}）")

    def single_instance_running(self) -> bool:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        handle = kernel32.OpenMutexW(0x00100000, False, MUTEX_NAME)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False

    def acquire_single_instance(self) -> bool:
        global _MUTEX_HANDLE
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            raise OSError("无法创建面板的互斥量")
        if ctypes.get_last_error() == 183:
            kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True

    # ---------- 服务控制 ----------

    def service_state(self) -> str:
        stdout, _, _ = common.run_command(
            ["sc.exe", "query", self.settings.service_name], check=False
        )
        match = re.search(r"STATE\s*:\s*\d+\s+(\w+)", stdout)
        if not match:
            raise RuntimeError(
                f"无法读取服务 {self.settings.service_name} 的状态，请确认服务已经安装"
            )
        return match.group(1)

    def wait_service(self, target: str, *, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.service_state() == target:
                return
            time.sleep(0.5)
        raise TimeoutError(f"等待服务进入 {target} 状态超时")

    def start_service(self) -> None:
        if self.service_state() == "RUNNING":
            return
        common.run_command(["sc.exe", "start", self.settings.service_name], check=False)
        self.wait_service("RUNNING")

    def stop_service(self) -> None:
        if self.service_state() == "STOPPED":
            return
        common.run_command(["sc.exe", "stop", self.settings.service_name], check=False)
        self.wait_service("STOPPED")

    # ---------- 虚拟网卡与路由 ----------

    def tun_adapter(self, effective: dict | None = None) -> dict | None:
        if effective is None:
            effective = tomllib.loads(common.fetch_node_info(self.settings)["config"])
        dev_name = effective.get("flags", {}).get("dev_name")
        if not dev_name:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", dev_name):
            raise RuntimeError(f"虚拟网卡名称不合法：{dev_name}")
        script = (
            "$adapter = Get-NetAdapter -Name '%s' -ErrorAction SilentlyContinue; "
            "if ($null -eq $adapter) { 'null' } else { "
            "$adapter | Select-Object Name, ifIndex, Status | ConvertTo-Json -Depth 3 }"
        ) % dev_name
        data = _powershell_json(script)
        if data is None:
            return None
        return {
            "name": data["Name"],
            "ifindex": int(data["ifIndex"]),
            "status": data["Status"],
        }

    def exit_routes(self) -> list[dict]:
        script = (
            "$routes = @(Get-NetRoute -AddressFamily IPv4 "
            "-DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') -ErrorAction SilentlyContinue); "
            "if ($routes.Count -eq 0) { '[]' } else { "
            "$routes | ForEach-Object { [pscustomobject]@{ Prefix=$_.DestinationPrefix; "
            "IfIndex=$_.ifIndex; Alias=$_.InterfaceAlias; Metric=$_.RouteMetric } } "
            "| ConvertTo-Json -Depth 3 }"
        )
        data = _powershell_json(script)
        if data is None:
            return []
        if isinstance(data, dict):
            data = [data]
        return data

    def set_exit_routes(self, adapter: dict) -> None:
        ifindex = int(adapter["ifindex"])
        script = f"""
$routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') -ErrorAction SilentlyContinue
foreach ($route in $routes) {{
    if ($route.ifIndex -eq {ifindex} -or $route.InterfaceAlias -like 'et_*') {{
        Remove-NetRoute -InputObject $route -Confirm:$false -ErrorAction Stop
    }}
}}
New-NetRoute -DestinationPrefix '0.0.0.0/1' -InterfaceIndex {ifindex} -RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null
New-NetRoute -DestinationPrefix '128.0.0.0/1' -InterfaceIndex {ifindex} -RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null
Write-Output 'applied'
"""
        _powershell(script)

    def clear_exit_routes(self, dev: str | None = None) -> None:
        script = (
            "$routes = @(Get-NetRoute -AddressFamily IPv4 "
            "-DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') -ErrorAction SilentlyContinue | "
            "Where-Object { $_.InterfaceAlias -like 'et_*' }); "
            "foreach ($route in $routes) { "
            "Remove-NetRoute -InputObject $route -Confirm:$false -ErrorAction Stop }; "
            "Write-Output $routes.Count"
        )
        _powershell(script)

    def physical_default_route(self) -> dict | None:
        script = (
            "$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' "
            "-ErrorAction SilentlyContinue | Where-Object { $_.InterfaceAlias -notlike 'et_*' "
            "-and $_.NextHop -ne '0.0.0.0' }); "
            "if ($routes.Count -eq 0) { 'null' } else { "
            "$best = $routes | Sort-Object { $_.RouteMetric + "
            "(Get-NetIPInterface -AddressFamily IPv4 -InterfaceIndex $_.ifIndex "
            "-ErrorAction SilentlyContinue).InterfaceMetric } | Select-Object -First 1; "
            "[pscustomobject]@{ Gateway=$best.NextHop; IfIndex=$best.ifIndex; "
            "Alias=$best.InterfaceAlias } | ConvertTo-Json -Depth 3 }"
        )
        data = _powershell_json(script)
        if data is None:
            return None
        return {
            "gateway": data["Gateway"],
            "ifindex": int(data["IfIndex"]),
            "alias": data["Alias"],
        }

    def existing_host_routes(self, ips: set[str]) -> set[str]:
        if not ips:
            return set()
        prefixes = ", ".join(f"'{ip}/32'" for ip in sorted(ips))
        script = (
            f"$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @({prefixes}) "
            "-ErrorAction SilentlyContinue); "
            "if ($routes.Count -eq 0) { '' } else { "
            "$routes | ForEach-Object { $_.DestinationPrefix } }"
        )
        stdout = _powershell(script)
        return {line.strip() for line in stdout.splitlines() if line.strip()}

    def add_bypass_routes(self, ips: list[str], gateway: dict) -> None:
        if not ips:
            return
        lines = [
            "New-NetRoute -DestinationPrefix '%s/32' -InterfaceIndex %d -NextHop '%s' "
            "-RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null"
            % (ip, gateway["ifindex"], gateway["gateway"])
            for ip in ips
        ]
        _powershell("\n".join(lines) + "\nWrite-Output 'ok'")

    def remove_bypass_routes(self, ips: list[str]) -> None:
        if not ips:
            return
        lines = [
            "Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '%s/32' "
            "-ErrorAction SilentlyContinue | "
            "ForEach-Object { Remove-NetRoute -InputObject $_ -Confirm:$false "
            "-ErrorAction Stop }" % ip
            for ip in sorted(set(ips))
        ]
        _powershell("\n".join(lines) + "\nWrite-Output 'ok'")

    # ---------- DNS 与 IPv6 ----------

    def capture_network(self, alias: str) -> dict:
        script = f"""
$adapter = Get-NetAdapter -Name '{alias}' -ErrorAction Stop
$guid = $adapter.InterfaceGuid
$v4 = @(Get-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | ForEach-Object {{ $_.ServerAddresses }})
$v6 = @(Get-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv6 -ErrorAction SilentlyContinue | ForEach-Object {{ $_.ServerAddresses }})
$reg4 = Get-ItemProperty "HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters\\Interfaces\\$guid" -ErrorAction SilentlyContinue
$reg6 = Get-ItemProperty "HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip6\\Parameters\\Interfaces\\$guid" -ErrorAction SilentlyContinue
$binding = Get-NetAdapterBinding -Name '{alias}' -ComponentID ms_tcpip6 -ErrorAction SilentlyContinue
[pscustomobject]@{{
  Alias = $adapter.Name
  IfIndex = $adapter.ifIndex
  V4 = @($v4)
  V6 = @($v6)
  StaticV4 = [string]$reg4.NameServer
  StaticV6 = [string]$reg6.NameServer
  IPv6Enabled = [bool]($binding.Enabled)
}} | ConvertTo-Json -Depth 4
"""
        data = _powershell_json(script)
        if data is None:
            raise RuntimeError(f"无法读取网卡 {alias} 的设置")
        return {
            "Alias": data["Alias"],
            "IfIndex": int(data["IfIndex"]),
            "V4": list(data.get("V4") or []),
            "V6": list(data.get("V6") or []),
            "StaticV4": data.get("StaticV4") or "",
            "StaticV6": data.get("StaticV6") or "",
            "IPv6Enabled": bool(data.get("IPv6Enabled")),
        }

    def apply_exit_dns_ipv6(
        self, gateway: dict, adapter: dict, dns_servers: tuple[str, ...]
    ) -> dict:
        alias = gateway["alias"]
        _powershell(
            f"Disable-NetAdapterBinding -Name '{alias}' -ComponentID ms_tcpip6 "
            "-ErrorAction SilentlyContinue; Write-Output 'ok'"
        )
        dns_list = ", ".join(f"'{server}'" for server in dns_servers)
        _powershell(
            f"Set-DnsClientServerAddress -InterfaceIndex {gateway['ifindex']} "
            f"-ServerAddresses @({dns_list}) -ErrorAction Stop; "
            f"Set-DnsClientServerAddress -InterfaceIndex {int(adapter['ifindex'])} "
            f"-ServerAddresses @({dns_list}) -ErrorAction Stop; "
            "Clear-DnsClientCache; Write-Output 'ok'"
        )
        return {"mode": "windows"}

    def restore_network(self, network: dict) -> None:
        alias = network["Alias"]
        ifindex = int(network["IfIndex"])
        static_v4 = network.get("StaticV4") or ""
        static_v6 = network.get("StaticV6") or ""
        if static_v4 or static_v6:
            parts: list[str] = []
            for text in (static_v4, static_v6):
                parts.extend(item for item in re.split(r"[,\s]+", text) if item)
            addresses = ", ".join(f"'{item}'" for item in parts)
            script = (
                f"Set-DnsClientServerAddress -InterfaceIndex {ifindex} "
                f"-ServerAddresses @({addresses}) -ErrorAction Stop; "
                "Clear-DnsClientCache; Write-Output 'ok'"
            )
        else:
            script = (
                f"Set-DnsClientServerAddress -InterfaceIndex {ifindex} "
                "-ResetServerAddresses -ErrorAction Stop; "
                "Clear-DnsClientCache; Write-Output 'ok'"
            )
        _powershell(script)
        if network.get("IPv6Enabled"):
            _powershell(
                f"Enable-NetAdapterBinding -Name '{alias}' -ComponentID ms_tcpip6 "
                "-ErrorAction Stop; Write-Output 'ok'"
            )

    def clear_tun_dns(self, adapter: dict | None) -> None:
        if adapter is None:
            return
        _powershell(
            f"Set-DnsClientServerAddress -InterfaceIndex {int(adapter['ifindex'])} "
            "-ResetServerAddresses -ErrorAction SilentlyContinue; Write-Output 'ok'"
        )

    # ---------- 开机自启 ----------

    def _pythonw(self) -> Path:
        venv_pythonw = common.SCRIPT_PATH.parent / ".venv" / "Scripts" / "pythonw.exe"
        if venv_pythonw.exists():
            return venv_pythonw
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if not candidate.exists():
            raise FileNotFoundError(f"找不到 pythonw.exe：{candidate}")
        return candidate

    def autostart_exists(self) -> bool:
        _, _, code = common.run_command(
            ["schtasks.exe", "/Query", "/TN", AUTOSTART_TASK_NAME], check=False
        )
        return code == 0

    def _tray_launcher_path(self) -> Path:
        return self.settings.state_dir / "panel_tray.vbs"

    def _write_tray_launcher(self) -> Path:
        arguments = [
            str(self._pythonw()),
            str(common.SCRIPT_PATH),
            "--config",
            str(self.settings.config_path),
            "--state-dir",
            str(self.settings.state_dir),
            "--service",
            self.settings.service_name,
            "--cli",
            str(self.settings.cli_path),
            "--tray",
        ]
        command = subprocess.list2cmdline(arguments).replace('"', '""')
        script = (
            'Set shell = CreateObject("WScript.Shell")\r\n'
            f'shell.Run "{command}", 0, False\r\n'
        )
        path = self._tray_launcher_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(script, encoding="utf-16")
        return path

    def _install_task(self) -> None:
        launcher = self._write_tray_launcher()
        wscript = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wscript.exe"
        if not wscript.exists():
            raise FileNotFoundError(f"找不到 wscript.exe：{wscript}")
        action = f'"{wscript}" "{launcher}"'
        common.run_command(
            [
                "schtasks.exe",
                "/Create",
                "/F",
                "/TN",
                AUTOSTART_TASK_NAME,
                "/SC",
                "ONLOGON",
                "/RL",
                "HIGHEST",
                "/TR",
                action,
            ]
        )

    def _task_exists(self, name: str) -> bool:
        _, _, code = common.run_command(
            ["schtasks.exe", "/Query", "/TN", name], check=False
        )
        return code == 0

    def install_autostart(self) -> None:
        self._install_task()

    def uninstall_autostart(self) -> None:
        if self.autostart_exists():
            common.run_command(
                ["schtasks.exe", "/Delete", "/TN", AUTOSTART_TASK_NAME, "/F"]
            )
        launcher = self._tray_launcher_path()
        if launcher.exists():
            launcher.unlink()

    def migrate_legacy(self) -> None:
        if self._task_exists(LEGACY_TASK_NAME):
            self._install_task()
            common.run_command(
                ["schtasks.exe", "/Delete", "/TN", LEGACY_TASK_NAME, "/F"]
            )

    # ---------- 日志 ----------

    def service_log_text(self, lines: int = 400) -> str:
        chunks: list[str] = []
        for name, keep in (("easytier-svc.out.log", lines), ("easytier-svc.err.log", 200)):
            path = self.settings.state_dir / name
            if not path.exists():
                continue
            content = path.read_text(encoding="utf-8", errors="replace").splitlines()
            chunks.append(f"== {name} ==")
            for line in content[-keep:]:
                chunks.append(line if len(line) <= 800 else line[:800] + " …")
            chunks.append("")
        return "\n".join(chunks) if chunks else "没有服务日志"
