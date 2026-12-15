"""平台无关的共享逻辑：参数与路径、配置读写、命令行调用、路由描述。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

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
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SCRIPT_PATH = Path(__file__).resolve().parent / "easytier_gui.py"


@dataclass
class Settings:
    platform: str
    config_path: Path
    state_dir: Path
    service_name: str
    cli_path: Path
    rpc_portal: str


def _arg_value(argv: Iterable[str], name: str) -> str | None:
    args = list(argv)
    for index, arg in enumerate(args):
        if arg == name:
            if index + 1 >= len(args):
                raise SystemExit(f"{name} 需要一个参数值")
            return args[index + 1]
    return None


def _find_linux_cli(base: Path | None) -> Path:
    candidates: list[Path] = []
    if base is not None:
        candidates.append(base / "bin" / "easytier-cli")
        candidates.append(base / "easytier-cli")
    candidates.extend(
        [
            Path("/opt/easytier/easytier-cli"),
            Path("/usr/local/bin/easytier-cli"),
            Path("/usr/bin/easytier-cli"),
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which("easytier-cli")
    if found:
        return Path(found)
    raise SystemExit("找不到 easytier-cli，请用 --cli 指定可执行文件路径")


def build_settings(argv: list[str]) -> Settings:
    directory = _arg_value(argv, "--easytier-dir")
    base = Path(directory).resolve() if directory else None
    rpc_portal = _arg_value(argv, "--rpc") or "127.0.0.1:15888"
    if sys.platform == "win32":
        root = base or Path(__file__).resolve().parent
        config_path = Path(_arg_value(argv, "--config") or root / "config.toml")
        state_dir = Path(_arg_value(argv, "--state-dir") or root / "logs")
        cli_value = _arg_value(argv, "--cli")
        cli_path = Path(cli_value) if cli_value else root / "bin" / "easytier-cli.exe"
        service_name = _arg_value(argv, "--service") or "EasyTier"
        return Settings(
            platform="windows",
            config_path=config_path,
            state_dir=state_dir,
            service_name=service_name,
            cli_path=cli_path,
            rpc_portal=rpc_portal,
        )
    if sys.platform.startswith("linux"):
        config_value = _arg_value(argv, "--config")
        if config_value:
            config_path = Path(config_value)
        elif base is not None:
            config_path = base / "config.toml"
        else:
            config_path = Path("/etc/easytier/config.toml")
        state_value = _arg_value(argv, "--state-dir")
        if state_value:
            state_dir = Path(state_value)
        elif base is not None:
            state_dir = base / "panel"
        else:
            state_dir = Path("/var/lib/easytier-panel")
        cli_value = _arg_value(argv, "--cli")
        cli_path = Path(cli_value) if cli_value else _find_linux_cli(base)
        service_name = _arg_value(argv, "--service") or "easytier"
        return Settings(
            platform="linux",
            config_path=config_path,
            state_dir=state_dir,
            service_name=service_name,
            cli_path=cli_path,
            rpc_portal=rpc_portal,
        )
    raise SystemExit("当前系统暂不支持，本面板支持 Windows 与 Linux")


def decode_output(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


def run_command(
    args: list[str], *, timeout: float = 20.0, check: bool = True
) -> tuple[str, str, int]:
    proc = subprocess.run(
        args, capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW
    )
    stdout = decode_output(proc.stdout)
    stderr = decode_output(proc.stderr)
    if check and proc.returncode != 0:
        detail = stderr.strip() or stdout.strip()
        raise RuntimeError(
            f"命令执行失败（返回码 {proc.returncode}）：{' '.join(args)}\n{detail}"
        )
    return stdout, stderr, proc.returncode


def load_config(settings: Settings) -> dict:
    return tomllib.loads(settings.config_path.read_text(encoding="utf-8"))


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


def save_config(settings: Settings, config: dict) -> None:
    settings.config_path.write_text(dump_toml(config), encoding="utf-8")


def cli_json(settings: Settings, *args: str):
    stdout, _, _ = run_command(
        [str(settings.cli_path), "-p", settings.rpc_portal, "-o", "json", *args]
    )
    return json.loads(stdout)


def fetch_peers(settings: Settings) -> list[dict]:
    return cli_json(settings, "peer", "list")


def fetch_node_info(settings: Settings) -> dict:
    return cli_json(settings, "node", "info")


def resolve_ipv4_hosts(hosts: list[str], *, timeout: float = 3.0) -> set[str]:
    ips: set[str] = set()
    lock = threading.Lock()

    def worker(host: str) -> None:
        try:
            resolved = {
                info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)
            }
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


def config_peer_ips(settings: Settings) -> set[str]:
    config = load_config(settings)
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


def stun_server_ips(config: dict) -> set[str]:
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
        except ValueError:
            names.append(host)
    ips.update(resolve_ipv4_hosts(names))
    return ips


def public_endpoint_ips(text: str) -> set[str]:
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


def describe_routes(routes: list[dict], adapter: dict | None) -> str:
    if not routes:
        return "未设置"
    if adapter is None:
        aliases = sorted({str(route["Alias"]) for route in routes})
        return f"指向 {'、'.join(aliases)}（当前没有可用的 EasyTier 虚拟网卡）"
    own = adapter["ifindex"]
    parts: list[str] = []
    on_own = [route for route in routes if int(route["IfIndex"]) == own]
    on_other = [route for route in routes if int(route["IfIndex"]) != own]
    if on_own:
        parts.append(f"已指向 {adapter['name']}（{len(on_own)} 条）")
    if on_other:
        aliases = sorted({str(route["Alias"]) for route in on_other})
        parts.append(f"另有路由指向 {'、'.join(aliases)}")
    return "；".join(parts) if parts else "未指向 EasyTier 虚拟网卡"
