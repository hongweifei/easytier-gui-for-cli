#!/usr/bin/env python3
"""EasyTier 管理面板：服务控制、节点查看、配置编辑与出口节点设置。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import ipaddress
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

try:
    import pystray
    from PIL import Image
except ImportError as exc:
    pystray = None
    Image = None
    IMPORT_ERROR: ImportError | None = exc
else:
    IMPORT_ERROR = None


def _resolve_base_dir(argv: list[str]) -> Path:
    for index, arg in enumerate(argv):
        if arg == "--easytier-dir":
            if index + 1 >= len(argv):
                raise SystemExit("--easytier-dir 需要一个目录参数")
            return Path(argv[index + 1]).resolve()
    return Path(__file__).resolve().parent


BASE_DIR = _resolve_base_dir(sys.argv)
BIN_DIR = BASE_DIR / "bin"
CLI = BIN_DIR / "easytier-cli.exe"
CONFIG_PATH = BASE_DIR / "config.toml"
LOG_DIR = BASE_DIR / "logs"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICON_PNG = ASSETS_DIR / "easytier.png"
ICON_ICO = ASSETS_DIR / "easytier.ico"
SERVICE_NAME = "EasyTier"
RPC_PORTAL = "127.0.0.1:15888"
AUTOSTART_TASK_NAME = "EasyTier 管理面板"
LEGACY_TASK_NAME = "EasyTier Exit Routes"
MUTEX_NAME = "Local\\EasyTierPanelMutex"
MUTEX_HANDLE = None
GUI_LOG = LOG_DIR / "gui.log"
EXIT_STATE_PATH = LOG_DIR / "exit-state.json"
SERVICE_LOG = LOG_DIR / "easytier-svc.out.log"
IP_CHECK_URL = "http://ip.3322.net"
EXIT_PREFIXES = ("0.0.0.0/1", "128.0.0.0/1")
PANEL_DNS_SERVERS = ("8.8.8.8", "1.1.1.1")
DEFAULT_STUN_HOSTNAMES = (
    "stun.miwifi.com",
    "stun.chat.bilibili.com",
    "stun.hitv.com",
    "stun.hot-chilli.net",
    "stun.fitauto.ru",
    "fwa.lifesizecloud.com",
    "global.turn.twilio.com",
    "turn.cloudflare.com",
    "stun.voip.blackberry.com",
    "stun.radiojar.com",
)
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def decode_output(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


def run_command(args: list[str], *, timeout: float = 20.0, check: bool = True) -> tuple[str, str, int]:
    proc = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
    stdout = decode_output(proc.stdout)
    stderr = decode_output(proc.stderr)
    if check and proc.returncode != 0:
        detail = stderr.strip() or stdout.strip()
        raise RuntimeError(f"命令执行失败（返回码 {proc.returncode}）：{' '.join(args)}\n{detail}")
    return stdout, stderr, proc.returncode


def powershell(script: str, *, timeout: float = 30.0) -> str:
    args = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        script,
    ]
    stdout, stderr, code = run_command(args, timeout=timeout, check=False)
    if code != 0:
        detail = stderr.strip() or stdout.strip()
        raise RuntimeError(f"PowerShell 执行失败（返回码 {code}）：{detail}")
    return stdout


def powershell_json(script: str, *, timeout: float = 30.0):
    text = powershell(script, timeout=timeout).strip()
    if not text:
        return None
    return json.loads(text)


def service_state() -> str:
    stdout, _, _ = run_command(["sc.exe", "query", SERVICE_NAME], check=False)
    match = re.search(r"STATE\s*:\s*\d+\s+(\w+)", stdout)
    if not match:
        raise RuntimeError(f"无法读取服务 {SERVICE_NAME} 的状态，请确认服务已经安装")
    return match.group(1)


def wait_service(target: str, *, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if service_state() == target:
            return
        time.sleep(0.5)
    raise TimeoutError(f"等待服务进入 {target} 状态超时")


def start_service() -> None:
    if service_state() == "RUNNING":
        return
    run_command(["sc.exe", "start", SERVICE_NAME], check=False)
    wait_service("RUNNING")


def stop_service() -> None:
    if service_state() == "STOPPED":
        return
    run_command(["sc.exe", "stop", SERVICE_NAME], check=False)
    wait_service("STOPPED")


def restart_service() -> None:
    stop_service()
    start_service()


def load_exit_state() -> dict:
    if EXIT_STATE_PATH.exists():
        return json.loads(EXIT_STATE_PATH.read_text(encoding="utf-8"))
    return {"bypass": []}


def save_exit_state(state: dict) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    EXIT_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def sync_exit_routes() -> None:
    config = load_config()
    exit_nodes = config.get("exit_nodes") or []
    if exit_nodes and service_state() == "RUNNING":
        adapter = wait_for_tun()
        apply_exit_network(adapter)
    elif not exit_nodes:
        clear_exit_network()


def cli_json(*args: str):
    stdout, _, _ = run_command([str(CLI), "-p", RPC_PORTAL, "-o", "json", *args])
    return json.loads(stdout)


def fetch_peers() -> list[dict]:
    return cli_json("peer", "list")


def fetch_node_info() -> dict:
    return cli_json("node", "info")


def load_config() -> dict:
    return tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"无法写入 TOML 的值类型：{type(value).__name__}")


def dump_toml(config: dict) -> str:
    lines: list[str] = []
    for key, value in config.items():
        if isinstance(value, dict) or (
            isinstance(value, list) and value and isinstance(value[0], dict)
        ):
            continue
        lines.append(f"{key} = {_toml_value(value)}")
    for key, value in config.items():
        if isinstance(value, dict):
            lines.append("")
            lines.append(f"[{key}]")
            for inner_key, inner_value in value.items():
                lines.append(f"{inner_key} = {_toml_value(inner_value)}")
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            for item in value:
                lines.append("")
                lines.append(f"[[{key}]]")
                for inner_key, inner_value in item.items():
                    lines.append(f"{inner_key} = {_toml_value(inner_value)}")
    return "\n".join(lines) + "\n"


def save_config(config: dict) -> None:
    CONFIG_PATH.write_text(dump_toml(config), encoding="utf-8")


def get_tun_adapter(effective: dict | None = None) -> dict | None:
    if effective is None:
        effective = tomllib.loads(fetch_node_info()["config"])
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
    data = powershell_json(script)
    if data is None:
        return None
    return {"name": data["Name"], "ifindex": int(data["ifIndex"]), "status": data["Status"]}


def wait_for_tun(*, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last_error = "服务尚未提供节点信息"
    while time.monotonic() < deadline:
        try:
            adapter = get_tun_adapter()
            if adapter is not None:
                return adapter
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.5)
    raise TimeoutError(f"等待 EasyTier 虚拟网卡就绪超时：{last_error}")


def get_exit_routes() -> list[dict]:
    script = (
        "$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') "
        "-ErrorAction SilentlyContinue); "
        "if ($routes.Count -eq 0) { '[]' } else { "
        "$routes | ForEach-Object { [pscustomobject]@{ Prefix=$_.DestinationPrefix; IfIndex=$_.ifIndex; "
        "Alias=$_.InterfaceAlias; Metric=$_.RouteMetric } } | ConvertTo-Json -Depth 3 }"
    )
    data = powershell_json(script)
    if data is None:
        return []
    if isinstance(data, dict):
        data = [data]
    return data


def clear_exit_routes(adapter_ifindex: int | None = None) -> None:
    condition = "$_.InterfaceAlias -like 'et_*'"
    if adapter_ifindex is not None:
        condition = f"($_.InterfaceAlias -like 'et_*' -or $_.ifIndex -eq {int(adapter_ifindex)})"
    script = (
        "$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') "
        "-ErrorAction SilentlyContinue | Where-Object { " + condition + " }); "
        "foreach ($route in $routes) { Remove-NetRoute -InputObject $route -Confirm:$false -ErrorAction Stop }; "
        "Write-Output $routes.Count"
    )
    powershell(script)


def ensure_exit_routes(ifindex: int) -> None:
    script = f"""
$routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @('0.0.0.0/1', '128.0.0.0/1') -ErrorAction SilentlyContinue
foreach ($route in $routes) {{
    if ($route.ifIndex -eq {int(ifindex)} -or $route.InterfaceAlias -like 'et_*') {{
        Remove-NetRoute -InputObject $route -Confirm:$false -ErrorAction Stop
    }}
}}
New-NetRoute -DestinationPrefix '0.0.0.0/1' -InterfaceIndex {int(ifindex)} -RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null
New-NetRoute -DestinationPrefix '128.0.0.0/1' -InterfaceIndex {int(ifindex)} -RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null
Write-Output 'applied'
"""
    powershell(script)


def resolve_ipv4_hosts(hosts: list[str], *, timeout: float = 3.0) -> set[str]:
    ips: set[str] = set()
    lock = threading.Lock()

    def worker(host: str) -> None:
        try:
            resolved = {info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}
        except OSError:
            return
        with lock:
            ips.update(resolved)

    threads = [threading.Thread(target=worker, args=(host,), daemon=True) for host in hosts]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(remaining)
    return ips


def config_peer_ips() -> set[str]:
    config = load_config()
    hosts: list[str] = []
    ips: set[str] = set()
    for peer in config.get("peer", []):
        uri = peer.get("uri", "")
        match = re.match(r"^[a-z0-9]+://([^/:]+)", uri)
        if not match:
            continue
        host = match.group(1)
        try:
            ipaddress.IPv4Address(host)
            ips.add(host)
        except ValueError:
            hosts.append(host)
    ips.update(resolve_ipv4_hosts(hosts))
    return ips


def public_endpoint_ips_from_logs() -> set[str]:
    if not SERVICE_LOG.exists():
        return set()
    with SERVICE_LOG.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - 512 * 1024))
        text = handle.read().decode("utf-8", errors="replace")
    ips: set[str] = set()
    for match in re.finditer(
        r'remote_addr: Some\(Url \{ url: "[a-z0-9]+://([0-9.]+):\d+"', text
    ):
        addr = ipaddress.IPv4Address(match.group(1))
        if addr.is_global:
            ips.add(str(addr))
    for match in re.finditer(r"stun_host=([0-9.]+):\d+", text):
        addr = ipaddress.IPv4Address(match.group(1))
        if addr.is_global:
            ips.add(str(addr))
    return ips


def stun_server_ips() -> set[str]:
    config = load_config()
    hosts = list(DEFAULT_STUN_HOSTNAMES) + list(config.get("stun_servers") or [])
    ips: set[str] = set()
    names: list[str] = []
    for host in hosts:
        host = host.strip()
        if not host or host.startswith("txt:"):
            continue
        try:
            ipaddress.IPv4Address(host)
            ips.add(host)
            continue
        except ValueError:
            names.append(host)
    ips.update(resolve_ipv4_hosts(names))
    return ips


def get_physical_default_route() -> dict | None:
    script = (
        "$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' "
        "-ErrorAction SilentlyContinue | Where-Object { $_.InterfaceAlias -notlike 'et_*' "
        "-and $_.NextHop -ne '0.0.0.0' }); "
        "if ($routes.Count -eq 0) { 'null' } else { "
        "$best = $routes | Sort-Object { $_.RouteMetric + "
        "(Get-NetIPInterface -AddressFamily IPv4 -InterfaceIndex $_.ifIndex -ErrorAction SilentlyContinue).InterfaceMetric } "
        "| Select-Object -First 1; "
        "[pscustomobject]@{ Gateway=$best.NextHop; IfIndex=$best.ifIndex; Alias=$best.InterfaceAlias } "
        "| ConvertTo-Json -Depth 3 }"
    )
    data = powershell_json(script)
    if data is None:
        return None
    return {
        "gateway": data["Gateway"],
        "ifindex": int(data["IfIndex"]),
        "alias": data["Alias"],
    }


def existing_host_prefixes(ips: set[str]) -> set[str]:
    if not ips:
        return set()
    prefixes = ", ".join(f"'{ip}/32'" for ip in sorted(ips))
    script = (
        f"$routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix @({prefixes}) "
        "-ErrorAction SilentlyContinue); "
        "if ($routes.Count -eq 0) { '' } else { "
        "$routes | ForEach-Object { $_.DestinationPrefix } }"
    )
    stdout = powershell(script)
    return {line.strip() for line in stdout.splitlines() if line.strip()}


def ensure_bypass_routes() -> list[str]:
    state = load_exit_state()
    recorded = set(state.get("bypass", []))
    gateway = get_physical_default_route()
    if gateway is None:
        raise RuntimeError("找不到物理网卡的默认网关，无法添加出口旁路路由")
    candidates = config_peer_ips() | public_endpoint_ips_from_logs() | recorded
    if not recorded:
        candidates |= stun_server_ips()
    existing = existing_host_prefixes(candidates)
    existing_ips = {prefix[: -len("/32")] for prefix in existing if prefix.endswith("/32")}
    to_add = sorted(candidates - existing_ips)
    if to_add:
        lines = [
            "New-NetRoute -DestinationPrefix '%s/32' -InterfaceIndex %d -NextHop '%s' "
            "-RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null"
            % (ip, gateway["ifindex"], gateway["gateway"])
            for ip in to_add
        ]
        powershell("\n".join(lines) + "\nWrite-Output 'ok'")
    state["bypass"] = sorted(recorded | set(to_add))
    save_exit_state(state)
    return state["bypass"]


def remove_bypass_routes(ips: list[str]) -> None:
    if not ips:
        return
    lines = [
        "Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '%s/32' -ErrorAction SilentlyContinue | "
        "ForEach-Object { Remove-NetRoute -InputObject $_ -Confirm:$false -ErrorAction Stop }"
        % ip
        for ip in sorted(set(ips))
    ]
    powershell("\n".join(lines) + "\nWrite-Output 'ok'")


def get_adapter_settings(alias: str) -> dict:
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
    data = powershell_json(script)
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


def apply_exit_dns_and_ipv6(gateway: dict, tun_ifindex: int) -> None:
    state = load_exit_state()
    alias = gateway["alias"]
    if "network" not in state:
        state["network"] = get_adapter_settings(alias)
        save_exit_state(state)
    original = state["network"]
    if original.get("IPv6Enabled"):
        powershell(
            f"Disable-NetAdapterBinding -Name '{alias}' -ComponentID ms_tcpip6 -ErrorAction Stop; "
            "Write-Output 'ok'"
        )
    dns_list = ", ".join(f"'{server}'" for server in PANEL_DNS_SERVERS)
    powershell(
        f"Set-DnsClientServerAddress -InterfaceIndex {gateway['ifindex']} "
        f"-ServerAddresses @({dns_list}) -ErrorAction Stop; "
        f"Set-DnsClientServerAddress -InterfaceIndex {int(tun_ifindex)} "
        f"-ServerAddresses @({dns_list}) -ErrorAction Stop; "
        "Clear-DnsClientCache; Write-Output 'ok'"
    )


def restore_exit_dns_and_ipv6() -> None:
    state = load_exit_state()
    network = state.get("network")
    if not network:
        return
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
            f"Set-DnsClientServerAddress -InterfaceIndex {ifindex} -ServerAddresses @({addresses}) "
            "-ErrorAction Stop; Clear-DnsClientCache; Write-Output 'ok'"
        )
    else:
        script = (
            f"Set-DnsClientServerAddress -InterfaceIndex {ifindex} -ResetServerAddresses "
            "-ErrorAction Stop; Clear-DnsClientCache; Write-Output 'ok'"
        )
    powershell(script)
    if network.get("IPv6Enabled"):
        powershell(
            f"Enable-NetAdapterBinding -Name '{alias}' -ComponentID ms_tcpip6 -ErrorAction Stop; "
            "Write-Output 'ok'"
        )
    state.pop("network", None)
    save_exit_state(state)


def apply_exit_network(adapter: dict) -> None:
    ensure_bypass_routes()
    ensure_exit_routes(adapter["ifindex"])
    gateway = get_physical_default_route()
    if gateway is None:
        raise RuntimeError("找不到物理网卡的默认网关，无法设置出口的 DNS 与 IPv6 配置")
    apply_exit_dns_and_ipv6(gateway, adapter["ifindex"])

    def delayed_bypass_refresh() -> None:
        time.sleep(5.0)
        config = load_config()
        if not config.get("exit_nodes"):
            return
        ensure_bypass_routes()

    threading.Thread(target=delayed_bypass_refresh, daemon=True).start()


def clear_tun_dns() -> None:
    try:
        adapter = get_tun_adapter()
    except Exception:
        return
    if adapter is None:
        return
    powershell(
        f"Set-DnsClientServerAddress -InterfaceIndex {adapter['ifindex']} "
        "-ResetServerAddresses -ErrorAction SilentlyContinue; Write-Output 'ok'"
    )


def clear_exit_network() -> None:
    clear_exit_routes()
    clear_tun_dns()
    state = load_exit_state()
    remove_bypass_routes(state.get("bypass", []))
    state["bypass"] = []
    save_exit_state(state)
    restore_exit_dns_and_ipv6()


def pythonw_path() -> Path:
    candidate = Path(sys.executable).with_name("pythonw.exe")
    if not candidate.exists():
        raise FileNotFoundError(f"找不到 pythonw.exe：{candidate}")
    return candidate


def task_exists(name: str) -> bool:
    _, _, code = run_command(["schtasks.exe", "/Query", "/TN", name], check=False)
    return code == 0


def create_autostart_task() -> None:
    arguments = [
        str(pythonw_path()),
        str(Path(__file__).resolve()),
        "--easytier-dir",
        str(BASE_DIR),
        "--tray",
    ]
    action = subprocess.list2cmdline(arguments)
    run_command(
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


def delete_task(name: str) -> None:
    if task_exists(name):
        run_command(["schtasks.exe", "/Delete", "/TN", name, "/F"])


def migrate_legacy_task() -> None:
    if task_exists(LEGACY_TASK_NAME):
        create_autostart_task()
        delete_task(LEGACY_TASK_NAME)


def is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def relaunch_as_admin() -> None:
    script = str(Path(__file__).resolve())
    params = subprocess.list2cmdline([script, *sys.argv[1:]])
    code = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, params, str(BASE_DIR), 1
    )
    if code <= 32:
        raise RuntimeError(f"无法以管理员身份启动面板（错误码 {code}）")


def panel_instance_running() -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    handle = kernel32.OpenMutexW(0x00100000, False, MUTEX_NAME)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def acquire_panel_mutex() -> bool:
    global MUTEX_HANDLE
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        raise OSError("无法创建面板的互斥量")
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return False
    MUTEX_HANDLE = handle
    return True


def show_message(title: str, text: str, *, error: bool = False) -> None:
    root = tk.Tk()
    root.withdraw()
    if error:
        messagebox.showerror(title, text)
    else:
        messagebox.showinfo(title, text)
    root.destroy()


def describe_routes(routes: list[dict], adapter: dict | None) -> str:
    if not routes:
        return "未设置"
    if adapter is None:
        aliases = sorted({str(r["Alias"]) for r in routes})
        return f"指向 {'、'.join(aliases)}（当前没有可用的 EasyTier 虚拟网卡）"
    own = adapter["ifindex"]
    own_alias = adapter["name"]
    parts: list[str] = []
    on_own = [r for r in routes if int(r["IfIndex"]) == own]
    on_other = [r for r in routes if int(r["IfIndex"]) != own]
    if on_own:
        parts.append(f"已指向 {own_alias}（{len(on_own)} 条）")
    if on_other:
        aliases = sorted({str(r["Alias"]) for r in on_other})
        parts.append(f"另有路由指向 {'、'.join(aliases)}")
    return "；".join(parts) if parts else "未指向 EasyTier 虚拟网卡"


def collect_logs_text() -> str:
    lines: list[str] = []
    for name, keep in (("easytier-svc.out.log", 200), ("easytier-svc.err.log", 200), ("gui.log", 100)):
        path = LOG_DIR / name
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        lines.append(f"== {name} ==")
        for line in content[-keep:]:
            lines.append(line if len(line) <= 800 else line[:800] + " …")
        lines.append("")
    return "\n".join(lines) if lines else "没有日志文件"


def log_gui_event(text: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    with GUI_LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


def gather_snapshot() -> dict:
    snapshot: dict = {}
    try:
        snapshot["service"] = service_state()
    except Exception as exc:
        snapshot["service"] = None
        snapshot["service_error"] = str(exc)
    try:
        snapshot["info"] = fetch_node_info()
    except Exception as exc:
        snapshot["info"] = None
        snapshot["info_error"] = str(exc)
    try:
        snapshot["peers"] = fetch_peers()
    except Exception as exc:
        snapshot["peers"] = None
        snapshot["peers_error"] = str(exc)
    try:
        snapshot["config"] = load_config()
    except Exception as exc:
        snapshot["config"] = None
        snapshot["config_error"] = str(exc)
    snapshot["autostart"] = task_exists(AUTOSTART_TASK_NAME)
    info = snapshot.get("info")
    if info is not None:
        try:
            effective = tomllib.loads(info["config"])
            snapshot["adapter"] = get_tun_adapter(effective)
            snapshot["routes"] = get_exit_routes()
        except Exception as exc:
            snapshot["route_error"] = str(exc)
    return snapshot


class App(tk.Tk):
    def __init__(self, start_hidden: bool = False) -> None:
        super().__init__()
        if start_hidden:
            self.withdraw()
        self.title("EasyTier 管理面板")
        self.geometry("940x680")
        self.minsize(840, 580)

        self.operation_running = False
        self.refresh_in_flight = False
        self.pending_refresh: str | None = None
        self.route_lock = threading.Lock()
        self.action_buttons: list[ttk.Widget] = []
        self.exit_map: dict[str, str | None] = {}
        self.node_info: dict | None = None
        self.adapter: dict | None = None
        self.message_queue: queue.Queue = queue.Queue()
        self.auto_refresh = tk.BooleanVar(value=True)
        self.autostart_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪")
        self.tray_icon = None
        self.tray_state = {"service": "服务：读取中", "exit": "出口：读取中"}
        self.hide_hint_shown = False

        self.service_var = tk.StringVar(value="服务状态：读取中")
        self.node_var = tk.StringVar(value="节点：读取中")
        self.admin_var = tk.StringVar(value="")
        self.network_var = tk.StringVar(value="")
        self.version_var = tk.StringVar(value="")
        self.online_var = tk.StringVar(value="")
        self.exit_var = tk.StringVar(value="")
        self.local_exit_state_var = tk.StringVar(value="")
        self.route_var = tk.StringVar(value="")
        self.ip_result_var = tk.StringVar(value="尚未检测")
        self.exit_current_var = tk.StringVar(value="")
        self.exit_choice = tk.StringVar(value="不使用出口节点")
        self.local_exit = tk.BooleanVar(value=False)
        self.show_secret = tk.BooleanVar(value=False)
        self.hostname_var = tk.StringVar()
        self.ipv4_var = tk.StringVar()
        self.netname_var = tk.StringVar()
        self.secret_var = tk.StringVar()

        self._build()
        self._setup_tray()
        if ICON_ICO.exists():
            self.iconbitmap(str(ICON_ICO))
        self.admin_var.set(
            "管理员权限" if is_admin() else "普通权限（修改操作会请求管理员权限）"
        )
        self.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.after(80, self._poll_queue)
        self.after(100, self.refresh_all)
        self.after(1000, self._sync_routes_on_startup)
        self.after(4000, self._auto_tick)

    # ---------- 界面搭建 ----------

    def _build(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 6))
        top.pack(fill="x")

        row1 = ttk.Frame(top)
        row1.pack(fill="x")
        ttk.Label(row1, textvariable=self.service_var, font="TkHeadingFont").pack(side="left")
        ttk.Label(row1, textvariable=self.admin_var, foreground="#a15c00").pack(side="right")

        row2 = ttk.Frame(top)
        row2.pack(fill="x", pady=(4, 0))
        ttk.Label(row2, textvariable=self.node_var).pack(side="left")

        row3 = ttk.Frame(top)
        row3.pack(fill="x", pady=(8, 0))
        self.start_button = ttk.Button(row3, text="启动服务", command=self.on_start)
        self.stop_button = ttk.Button(row3, text="停止服务", command=self.on_stop)
        self.restart_button = ttk.Button(row3, text="重启服务", command=self.on_restart)
        self.refresh_button = ttk.Button(row3, text="刷新", command=self.refresh_all)
        for button in (self.start_button, self.stop_button, self.restart_button, self.refresh_button):
            button.pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            row3, text="自动刷新节点列表", variable=self.auto_refresh
        ).pack(side="right")
        self.autostart_checkbutton = ttk.Checkbutton(
            row3,
            text="开机自启（托盘）",
            variable=self.autostart_var,
            command=self.on_toggle_autostart,
        )
        self.autostart_checkbutton.pack(side="right", padx=(0, 12))

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=12, pady=(4, 6))

        self._build_overview_tab()
        self._build_peers_tab()
        self._build_exit_tab()
        self._build_config_tab()
        self._build_logs_tab()

        self.action_buttons = [
            self.start_button,
            self.stop_button,
            self.restart_button,
            self.apply_exit_button,
            self.apply_local_exit_button,
            self.save_config_button,
            self.autostart_checkbutton,
        ]

        status = ttk.Frame(self, padding=(12, 0, 12, 8))
        status.pack(fill="x")
        ttk.Label(status, textvariable=self.status_var, anchor="w").pack(fill="x")

    def _build_overview_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(frame, text="概览")

        for var in (self.network_var, self.version_var, self.online_var, self.exit_var,
                    self.local_exit_state_var, self.route_var):
            ttk.Label(frame, textvariable=var).pack(anchor="w", pady=3)

        ttk.Separator(frame).pack(fill="x", pady=10)

        ip_row = ttk.Frame(frame)
        ip_row.pack(fill="x")
        ttk.Label(ip_row, text="公网出口地址：").pack(side="left")
        self.ip_button = ttk.Button(ip_row, text="检测", command=self.check_exit_ip)
        self.ip_button.pack(side="left", padx=(0, 10))
        ttk.Label(ip_row, textvariable=self.ip_result_var).pack(side="left")

        ttk.Label(
            frame,
            text=(
                "检测结果取自 http://ip.3322.net。启用出口节点后，这里显示的应当是所选出口节点的地址；\n"
                "未启用出口节点时，显示的是本机宽带的出口地址。"
            ),
            foreground="#555555",
            justify="left",
        ).pack(anchor="w", pady=(8, 0))

        ttk.Label(
            frame,
            text=(
                "出口节点的完整含义：把本机全部上网流量经另一台节点转发到互联网。\n"
                "本机作为出口节点：允许同一网络中的其他节点把它们的流量交给本机转发。"
            ),
            foreground="#555555",
            justify="left",
        ).pack(anchor="w", pady=(14, 0))

    def _build_peers_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=(10, 10, 10, 6))
        self.notebook.add(frame, text="节点")

        columns = ("hostname", "ipv4", "latency", "loss", "tunnel", "nat", "version")
        headings = {
            "hostname": "主机名",
            "ipv4": "虚拟地址",
            "latency": "延迟（毫秒）",
            "loss": "丢包",
            "tunnel": "隧道",
            "nat": "NAT 类型",
            "version": "版本",
        }
        widths = {
            "hostname": 150,
            "ipv4": 130,
            "latency": 90,
            "loss": 70,
            "tunnel": 60,
            "nat": 110,
            "version": 150,
        }
        self.peer_tree = ttk.Treeview(frame, columns=columns, show="headings", height=14)
        for column in columns:
            self.peer_tree.heading(column, text=headings[column])
            self.peer_tree.column(column, width=widths[column], anchor="w")
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.peer_tree.yview)
        self.peer_tree.configure(yscrollcommand=scrollbar.set)
        self.peer_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def _build_exit_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(frame, text="出口节点")

        ttk.Label(
            frame,
            text=(
                "选择一台在线节点作为出口，本机全部流量会经它转发到互联网。应用时会写入 exit_nodes、重启服务，\n"
                "把 0.0.0.0/1 与 128.0.0.0/1 路由指向 EasyTier 虚拟网卡，为隧道自身使用的公网地址添加旁路路由，\n"
                "并把物理网卡的 DNS 切换为 8.8.8.8 与 1.1.1.1、停用该网卡的 IPv6。"
                "选择“不使用出口节点”会撤销以上全部改动。"
            ),
            justify="left",
            foreground="#333333",
        ).pack(anchor="w")

        select_row = ttk.Frame(frame)
        select_row.pack(fill="x", pady=(14, 0))
        ttk.Label(select_row, text="出口节点：").pack(side="left")
        self.exit_combo = ttk.Combobox(
            select_row, textvariable=self.exit_choice, state="readonly", width=42
        )
        self.exit_combo.pack(side="left", padx=(0, 10))
        self.apply_exit_button = ttk.Button(
            select_row, text="应用出口节点", command=self.apply_exit_node_setting
        )
        self.apply_exit_button.pack(side="left")

        ttk.Label(frame, textvariable=self.exit_current_var, foreground="#555555").pack(
            anchor="w", pady=(8, 0)
        )

        ttk.Separator(frame).pack(fill="x", pady=16)

        ttk.Label(
            frame,
            text=(
                "本机作为出口节点：勾选后，同一网络中的其他节点可以把本机选为出口，经本机访问互联网。\n"
                "本机需要能够正常访问互联网，且保持开机在线。"
            ),
            justify="left",
        ).pack(anchor="w")

        local_row = ttk.Frame(frame)
        local_row.pack(fill="x", pady=(10, 0))
        ttk.Checkbutton(
            local_row, text="允许其他节点经本机访问互联网", variable=self.local_exit
        ).pack(side="left")
        self.apply_local_exit_button = ttk.Button(
            local_row, text="应用本机出口设置", command=self.apply_local_exit_setting
        )
        self.apply_local_exit_button.pack(side="left", padx=(12, 0))

    def _build_config_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(frame, text="配置")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="主机名：").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.hostname_var, width=36).grid(
            row=0, column=1, sticky="w", pady=4
        )

        ttk.Label(frame, text="虚拟地址（CIDR）：").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.ipv4_var, width=36).grid(
            row=1, column=1, sticky="w", pady=4
        )

        ttk.Label(frame, text="网络名称：").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.netname_var, width=36).grid(
            row=2, column=1, sticky="w", pady=4
        )

        ttk.Label(frame, text="网络密钥：").grid(row=3, column=0, sticky="w", pady=4)
        secret_row = ttk.Frame(frame)
        secret_row.grid(row=3, column=1, sticky="w", pady=4)
        self.secret_entry = ttk.Entry(secret_row, textvariable=self.secret_var, width=36, show="*")
        self.secret_entry.pack(side="left")
        ttk.Checkbutton(
            secret_row, text="显示", variable=self.show_secret, command=self._toggle_secret
        ).pack(side="left", padx=(8, 0))

        ttk.Label(frame, text="对等节点地址（每行一个）：").grid(
            row=4, column=0, sticky="nw", pady=(8, 0)
        )
        self.peers_text = tk.Text(frame, width=56, height=4, wrap="none")
        self.peers_text.grid(row=4, column=1, sticky="ew", pady=(8, 0))

        ttk.Label(frame, text="监听地址（每行一个，可留空）：").grid(
            row=5, column=0, sticky="nw", pady=(8, 0)
        )
        self.listeners_text = tk.Text(frame, width=56, height=3, wrap="none")
        self.listeners_text.grid(row=5, column=1, sticky="ew", pady=(8, 0))

        self.save_config_button = ttk.Button(
            frame, text="保存配置并重启服务", command=self.save_config_form
        )
        self.save_config_button.grid(row=6, column=1, sticky="w", pady=(14, 0))

        ttk.Label(
            frame,
            text=f"配置文件路径：{CONFIG_PATH}\n"
            "保存会重启 EasyTier 服务，网络会短暂中断。出口节点与本机出口设置会保留。",
            foreground="#555555",
            justify="left",
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(14, 0))

    def _build_logs_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=(10, 10, 10, 6))
        self.notebook.add(frame, text="日志")

        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Button(toolbar, text="刷新日志", command=self.refresh_logs).pack(side="left")
        ttk.Label(toolbar, text="来源：logs\\easytier-svc.out.log 与 easytier-svc.err.log").pack(
            side="left", padx=(10, 0)
        )

        container = ttk.Frame(frame)
        container.pack(fill="both", expand=True)
        self.log_text = tk.Text(container, wrap="none", state="disabled")
        y_scroll = ttk.Scrollbar(container, orient="vertical", command=self.log_text.yview)
        x_scroll = ttk.Scrollbar(container, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        y_scroll.pack(side="right", fill="y")
        x_scroll.pack(side="bottom", fill="x")

    # ---------- 通用交互 ----------

    def _toggle_secret(self) -> None:
        self.secret_entry.configure(show="" if self.show_secret.get() else "*")

    def _setup_tray(self) -> None:
        if pystray is None or Image is None:
            raise RuntimeError(f"缺少 pystray 或 Pillow，请先在项目目录执行 uv sync：{IMPORT_ERROR}")
        if not ICON_PNG.exists():
            raise FileNotFoundError(f"找不到托盘图标：{ICON_PNG}")
        image = Image.open(ICON_PNG)
        image.load()
        menu = pystray.Menu(
            pystray.MenuItem(
                "显示面板",
                lambda icon, item: self.message_queue.put(("tray", "show")),
                default=True,
            ),
            pystray.MenuItem(lambda item: self.tray_state["service"], None, enabled=False),
            pystray.MenuItem(lambda item: self.tray_state["exit"], None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "启动服务",
                lambda icon, item: self.message_queue.put(("tray", "start")),
            ),
            pystray.MenuItem(
                "停止服务",
                lambda icon, item: self.message_queue.put(("tray", "stop")),
            ),
            pystray.MenuItem(
                "重启服务",
                lambda icon, item: self.message_queue.put(("tray", "restart")),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "退出面板",
                lambda icon, item: self.message_queue.put(("tray", "quit")),
            ),
        )
        self.tray_icon = pystray.Icon("easytier-panel", image, "EasyTier 管理面板", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def handle_tray_action(self, action: str) -> None:
        if action == "show":
            self.show_window()
        elif action == "start":
            self.on_start()
        elif action == "stop":
            self.on_stop()
        elif action == "restart":
            self.on_restart()
        elif action == "quit":
            self.quit_app()
        else:
            raise ValueError(f"未知的托盘操作：{action}")

    def show_window(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.attributes("-topmost", True)
        self.after(300, lambda: self.attributes("-topmost", False))
        self.focus_force()

    def hide_to_tray(self) -> None:
        self.withdraw()
        if not self.hide_hint_shown and self.tray_icon is not None:
            self.hide_hint_shown = True
            self.tray_icon.notify(
                "面板已最小化到系统托盘，双击托盘图标可以重新打开。",
                "EasyTier 管理面板",
            )

    def quit_app(self) -> None:
        if self.tray_icon is not None:
            self.tray_icon.stop()
            self.tray_icon = None
        self.destroy()

    def on_toggle_autostart(self) -> None:
        if not self.require_admin():
            return
        enabled = bool(self.autostart_var.get())

        def action() -> None:
            if enabled:
                create_autostart_task()
            else:
                delete_task(AUTOSTART_TASK_NAME)

        self._run_action("正在更新开机自启设置…", action)

    def require_admin(self) -> bool:
        if is_admin():
            return True
        answer = messagebox.askyesno(
            "需要管理员权限",
            "该操作需要管理员权限。\n点击“是”以管理员身份重新启动面板。",
        )
        if answer:
            relaunch_as_admin()
            self.destroy()
        return False

    def _run_action(self, message: str, action, refresh_mode: str = "quick") -> None:
        if self.operation_running:
            self.status_var.set("已有操作正在进行，请等待它完成")
            if self.tray_icon is not None and self.state() == "withdrawn":
                self.tray_icon.notify(
                    "已有操作正在进行，请等待它完成。",
                    "EasyTier 管理面板",
                )
            return
        self.operation_running = True
        self._set_action_buttons(False)
        self.status_var.set(message)
        log_gui_event(f"开始：{message}")

        def worker() -> None:
            try:
                with self.route_lock:
                    action()
            except Exception as exc:
                self.message_queue.put(("action_error", str(exc)))
                return
            self.message_queue.put(("action_done", refresh_mode))

        threading.Thread(target=worker, daemon=True).start()

    def _set_action_buttons(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self.action_buttons:
            widget.configure(state=state)

    # ---------- 刷新 ----------

    def refresh_all(self) -> None:
        self.refresh_async("full")

    def refresh_async(self, mode: str = "quick") -> None:
        if self.refresh_in_flight:
            if self.pending_refresh is None or mode == "full" or (
                mode == "exit" and self.pending_refresh == "quick"
            ):
                self.pending_refresh = mode
            return
        self.refresh_in_flight = True

        def worker() -> None:
            snapshot = gather_snapshot()
            self.message_queue.put(("snapshot", (mode, snapshot)))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_tick(self) -> None:
        if self.auto_refresh.get() and not self.operation_running:
            self.refresh_async("quick")
        self.after(5000, self._auto_tick)

    def _sync_routes_on_startup(self) -> None:
        if not is_admin():
            return

        def worker() -> None:
            try:
                with self.route_lock:
                    migrate_legacy_task()
                    config = load_config()
                    exit_nodes = config.get("exit_nodes") or []
                    if exit_nodes and service_state() != "RUNNING":
                        self.message_queue.put(("sync_done", "服务未运行，跳过出口路由同步"))
                        return
                    if exit_nodes:
                        adapter = wait_for_tun(timeout=15.0)
                        apply_exit_network(adapter)
                        self.message_queue.put(
                            ("sync_done", f"已按配置应用出口路由：{exit_nodes[0]}")
                        )
                    else:
                        clear_exit_network()
                        self.message_queue.put(("sync_done", "出口路由与配置一致"))
            except Exception as exc:
                self.message_queue.put(("sync_done", f"同步出口路由失败：{exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        while True:
            try:
                kind, payload = self.message_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "snapshot":
                mode, snapshot = payload
                self.refresh_in_flight = False
                self.apply_snapshot(snapshot, mode)
                if self.pending_refresh is not None:
                    pending, self.pending_refresh = self.pending_refresh, None
                    self.refresh_async(pending)
            elif kind == "logs":
                self.apply_logs(payload)
            elif kind == "ip":
                self.apply_ip_result(payload)
            elif kind == "sync_done":
                self.status_var.set(payload)
                log_gui_event(payload)
                self.refresh_async("quick")
            elif kind == "action_error":
                self.operation_running = False
                self._set_action_buttons(True)
                self.status_var.set("操作失败")
                log_gui_event(f"失败：{payload}")
                messagebox.showerror("操作失败", payload)
                self.refresh_async("quick")
            elif kind == "action_done":
                self.operation_running = False
                self._set_action_buttons(True)
                self.status_var.set("完成")
                log_gui_event("完成")
                self.refresh_async(payload)
            elif kind == "tray":
                self.handle_tray_action(payload)
        self.after(80, self._poll_queue)

    def apply_snapshot(self, snap: dict, mode: str) -> None:
        self.admin_var.set(
            "管理员权限" if is_admin() else "普通权限（修改操作会请求管理员权限）"
        )
        service = snap.get("service")
        if service is None:
            service_display = "未知"
            self.service_var.set(f"服务状态：{snap.get('service_error', '')}")
        else:
            self.service_var.set(f"服务状态：{service}")
            service_display = {"RUNNING": "运行中", "STOPPED": "已停止"}.get(service, service)

        peers = snap.get("peers")
        if peers is not None:
            self.fill_peer_tree(peers)

        info = snap.get("info")
        if info is None:
            exit_display = "未知"
            self.node_info = None
            self.node_var.set("节点：服务未就绪")
            self.network_var.set("")
            self.version_var.set("")
            self.online_var.set("")
            self.exit_var.set("")
            self.local_exit_state_var.set("")
            self.route_var.set(f"出口路由：读取失败（{snap.get('info_error', '')}）")
        else:
            self.node_info = info
            self.node_var.set(f"节点：{info['hostname']}（{info['ipv4_addr']}）")
            effective = tomllib.loads(info["config"])
            identity = effective.get("network_identity", {})
            self.network_var.set(f"网络名称：{identity.get('network_name', '')}")
            self.version_var.set(f"EasyTier 版本：{info.get('version', '')}")
            if peers is None:
                self.online_var.set(f"在线节点：读取失败（{snap.get('peers_error', '')}）")
            else:
                online = [p for p in peers if p.get("cost") != "Local"]
                self.online_var.set(f"在线节点：{len(online)} 个（另含本机）")
            exit_nodes = effective.get("exit_nodes") or []
            if exit_nodes:
                host = ""
                for peer in peers or []:
                    if peer.get("ipv4") == exit_nodes[0]:
                        host = peer.get("hostname", "")
                        break
                label = f"{host}（{exit_nodes[0]}）" if host else exit_nodes[0]
                exit_display = label
                self.exit_var.set(f"当前出口节点：{label}")
            else:
                exit_display = "未启用"
                self.exit_var.set("当前出口节点：未启用")
            local_exit_flag = bool(effective.get("flags", {}).get("enable_exit_node", False))
            self.local_exit_state_var.set(
                f"本机作为出口节点：{'是' if local_exit_flag else '否'}"
            )
            if snap.get("route_error"):
                self.route_var.set(f"出口路由：读取失败（{snap['route_error']}）")
            else:
                self.adapter = snap.get("adapter")
                text = describe_routes(snap.get("routes") or [], self.adapter)
                bypass = load_exit_state().get("bypass", [])
                if bypass:
                    text += f"；旁路地址 {len(bypass)} 个"
                self.route_var.set(f"出口路由：{text}")

        if "autostart" in snap:
            self.autostart_var.set(bool(snap["autostart"]))
        self.tray_state["service"] = f"服务：{service_display}"
        self.tray_state["exit"] = f"出口：{exit_display}"
        if self.tray_icon is not None:
            self.tray_icon.title = f"EasyTier 管理面板 — 服务{service_display}"
            self.tray_icon.update_menu()

        config = snap.get("config")
        if config is not None and mode in ("exit", "full"):
            self.apply_exit_config(config, peers)
        if mode == "full":
            if config is not None:
                self.fill_config_form(config)
            elif snap.get("config_error"):
                self.status_var.set(f"读取配置失败：{snap['config_error']}")
            self.refresh_logs()

    def fill_peer_tree(self, peers: list[dict]) -> None:
        for item in self.peer_tree.get_children():
            self.peer_tree.delete(item)
        for peer in peers:
            latency = str(peer.get("lat_ms", "-"))
            if latency not in ("-", ""):
                latency = latency.rstrip("ms")
            self.peer_tree.insert(
                "",
                "end",
                values=(
                    peer.get("hostname", ""),
                    peer.get("ipv4", ""),
                    latency,
                    peer.get("loss_rate", ""),
                    peer.get("tunnel_proto", ""),
                    peer.get("nat_type", ""),
                    peer.get("version", ""),
                ),
            )

    def apply_exit_config(self, config: dict, peers: list[dict] | None) -> None:
        exit_nodes = config.get("exit_nodes") or []
        current = exit_nodes[0] if exit_nodes else None
        options: dict[str, str | None] = {"不使用出口节点": None}
        for peer in peers or []:
            if peer.get("cost") == "Local" or not peer.get("ipv4"):
                continue
            options[f"{peer['hostname']}（{peer['ipv4']}）"] = peer["ipv4"]
        if current is not None and current not in options.values():
            options[f"{current}（离线）"] = current
        self.exit_map = options
        self.exit_combo["values"] = list(options.keys())
        selected = "不使用出口节点"
        for label, ip in options.items():
            if ip == current:
                selected = label
                break
        self.exit_choice.set(selected)
        self.exit_current_var.set(
            "当前配置：未启用出口节点" if current is None else f"当前配置：exit_nodes = {current}"
        )
        self.local_exit.set(bool(config.get("flags", {}).get("enable_exit_node", False)))

    def fill_config_form(self, config: dict) -> None:
        self.hostname_var.set(config.get("hostname", ""))
        self.ipv4_var.set(config.get("ipv4", ""))
        identity = config.get("network_identity", {})
        self.netname_var.set(identity.get("network_name", ""))
        self.secret_var.set(identity.get("network_secret", ""))
        self.peers_text.delete("1.0", "end")
        self.peers_text.insert("1.0", "\n".join(p.get("uri", "") for p in config.get("peer", [])))
        self.listeners_text.delete("1.0", "end")
        self.listeners_text.insert("1.0", "\n".join(config.get("listeners", [])))

    def refresh_logs(self) -> None:
        def worker() -> None:
            self.message_queue.put(("logs", collect_logs_text()))

        threading.Thread(target=worker, daemon=True).start()

    def apply_logs(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ---------- 服务控制 ----------

    def on_start(self) -> None:
        if not self.require_admin():
            return

        def action() -> None:
            start_service()
            sync_exit_routes()

        self._run_action("正在启动服务…", action)

    def on_stop(self) -> None:
        if not self.require_admin():
            return

        def action() -> None:
            clear_exit_network()
            stop_service()

        self._run_action("正在停止服务…", action)

    def on_restart(self) -> None:
        if not self.require_admin():
            return

        def action() -> None:
            restart_service()
            sync_exit_routes()

        self._run_action("正在重启服务…", action)

    # ---------- 出口节点 ----------

    def apply_exit_node_setting(self) -> None:
        if not self.require_admin():
            return
        display = self.exit_choice.get()
        if display not in self.exit_map:
            messagebox.showerror("参数错误", "请在下拉框中选择出口节点")
            return
        exit_ip = self.exit_map[display]
        if exit_ip is None:
            prompt = "将关闭出口节点，恢复本机直连网络。继续吗？"
        else:
            prompt = f"将把本机全部上网流量经 {display} 转发到互联网。继续吗？"
        if not messagebox.askyesno("确认", prompt):
            return

        def action() -> None:
            config = load_config()
            current = config.get("exit_nodes") or []
            target = [] if exit_ip is None else [exit_ip]
            changed = current != target
            if target:
                config["exit_nodes"] = target
            else:
                config.pop("exit_nodes", None)
            if exit_ip is None:
                clear_exit_network()
            if changed:
                save_config(config)
                restart_service()
            if exit_ip is not None:
                adapter = wait_for_tun()
                apply_exit_network(adapter)
            else:
                clear_exit_network()

        self._run_action("正在应用出口节点设置…", action, "exit")

    def apply_local_exit_setting(self) -> None:
        if not self.require_admin():
            return
        enabled = bool(self.local_exit.get())
        if enabled:
            prompt = "启用后，同一网络中的其他节点可以选择本机作为出口，经本机访问互联网。继续吗？"
        else:
            prompt = "将关闭本机的出口节点能力，其他节点无法再经本机访问互联网。继续吗？"
        if not messagebox.askyesno("确认", prompt):
            return

        def action() -> None:
            config = load_config()
            flags = config.setdefault("flags", {})
            current = bool(flags.get("enable_exit_node", False))
            if current == enabled:
                return
            flags["enable_exit_node"] = enabled
            save_config(config)
            restart_service()
            sync_exit_routes()

        self._run_action("正在应用本机出口设置…", action, "exit")

    # ---------- 配置保存 ----------

    def save_config_form(self) -> None:
        if not self.require_admin():
            return
        hostname = self.hostname_var.get().strip()
        ipv4 = self.ipv4_var.get().strip()
        netname = self.netname_var.get().strip()
        secret = self.secret_var.get().strip()
        peers_raw = self.peers_text.get("1.0", "end").strip()
        listeners_raw = self.listeners_text.get("1.0", "end").strip()

        if not re.fullmatch(r"[A-Za-z0-9._-]+", hostname):
            messagebox.showerror("参数错误", "主机名只能包含英文字母、数字、点、下划线与连字符")
            return
        try:
            ipaddress.IPv4Interface(ipv4)
        except ValueError as exc:
            messagebox.showerror("参数错误", f"虚拟地址不是合法的 IPv4 地址或 CIDR：{exc}")
            return
        if not netname or not secret:
            messagebox.showerror("参数错误", "网络名称与网络密钥不能为空")
            return
        peers = [line.strip() for line in peers_raw.splitlines() if line.strip()]
        if not peers:
            messagebox.showerror("参数错误", "至少需要一个对等节点地址")
            return
        uri_pattern = re.compile(r"^[a-z0-9]+://\S+$")
        for uri in peers:
            if not uri_pattern.match(uri):
                messagebox.showerror("参数错误", f"对等节点地址格式不正确：{uri}")
                return
        listeners = [line.strip() for line in listeners_raw.splitlines() if line.strip()]
        for uri in listeners:
            if not uri_pattern.match(uri):
                messagebox.showerror("参数错误", f"监听地址格式不正确：{uri}")
                return
        if not messagebox.askyesno("保存配置", "保存后 EasyTier 服务会重启，网络会短暂中断。继续吗？"):
            return

        def action() -> None:
            config = load_config()
            config["hostname"] = hostname
            config["ipv4"] = ipv4
            config["listeners"] = listeners
            identity = config.setdefault("network_identity", {})
            identity["network_name"] = netname
            identity["network_secret"] = secret
            config["peer"] = [{"uri": uri} for uri in peers]
            save_config(config)
            restart_service()
            sync_exit_routes()

        self._run_action("正在保存配置并重启服务…", action, "full")

    # ---------- 出口检测 ----------

    def check_exit_ip(self) -> None:
        self.ip_button.configure(state="disabled")
        self.ip_result_var.set("检测中…")

        def worker() -> None:
            try:
                with urllib.request.urlopen(IP_CHECK_URL, timeout=8) as response:
                    text = response.read().decode("utf-8", errors="replace").strip()
                if not text:
                    raise RuntimeError("检测服务返回空内容")
                self.message_queue.put(("ip", (text.split()[0], None)))
            except Exception as exc:
                self.message_queue.put(("ip", (None, str(exc))))

        threading.Thread(target=worker, daemon=True).start()

    def apply_ip_result(self, payload) -> None:
        ip, error = payload
        self.ip_button.configure(state="normal")
        if error is not None:
            self.ip_result_var.set(f"检测失败：{error}")
        else:
            self.ip_result_var.set(ip)


def main() -> None:
    tray_mode = "--tray" in sys.argv
    if IMPORT_ERROR is not None:
        show_message(
            "缺少依赖",
            f"缺少运行依赖，请在项目目录执行 uv sync 后重试：\n{IMPORT_ERROR}",
            error=True,
        )
        sys.exit(1)
    if panel_instance_running():
        if not tray_mode:
            show_message("EasyTier 管理面板", "面板已经在运行，请在系统托盘中查看。")
        return
    if not is_admin():
        try:
            relaunch_as_admin()
        except Exception as exc:
            show_message("需要管理员权限", str(exc), error=True)
            sys.exit(1)
        return
    if not acquire_panel_mutex():
        if not tray_mode:
            show_message("EasyTier 管理面板", "面板已经在运行，请在系统托盘中查看。")
        return
    app = App(start_hidden=tray_mode)
    app.mainloop()


if __name__ == "__main__":
    main()
