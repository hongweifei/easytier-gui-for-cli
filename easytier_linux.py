"""Linux 实现：systemd 服务、iproute2 路由、resolvectl DNS、IPv6 与开机自启。"""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import easytier_common as common
from easytier_common import Settings

UNIT_NAME = "easytier-panel-routes.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME
LEGACY_UNIT_NAME = "easytier-panel.service"
STATE_MAP = {
    "active": "RUNNING",
    "reloading": "RUNNING",
    "inactive": "STOPPED",
    "failed": "STOPPED",
    "activating": "START_PENDING",
    "deactivating": "STOP_PENDING",
}


def _ifindex(dev: str) -> int:
    path = Path("/sys/class/net") / dev / "ifindex"
    if not path.exists():
        raise FileNotFoundError(f"找不到网卡 {dev}")
    return int(path.read_text(encoding="utf-8").strip())


def _operstate(dev: str) -> str:
    path = Path("/sys/class/net") / dev / "operstate"
    if not path.exists():
        return "unknown"
    return path.read_text(encoding="utf-8").strip()


def _parse_routes() -> list[dict]:
    stdout, _, _ = common.run_command(["ip", "-4", "route", "show"], check=True)
    routes: list[dict] = []
    for line in stdout.splitlines():
        fields = line.split()
        if not fields:
            continue
        prefix = fields[0]
        if prefix not in ("0.0.0.0/1", "128.0.0.0/1"):
            continue
        dev = ""
        metric = 0
        for index, field in enumerate(fields):
            if field == "dev" and index + 1 < len(fields):
                dev = fields[index + 1]
            elif field == "metric" and index + 1 < len(fields):
                metric = int(fields[index + 1])
        if not dev:
            continue
        routes.append(
            {
                "Prefix": prefix,
                "IfIndex": _ifindex(dev),
                "Alias": dev,
                "Metric": metric,
            }
        )
    return routes


def _normalize_prefix(prefix: str) -> str:
    if "/" in prefix:
        return prefix
    return f"{prefix}/32"


class Platform:
    autostart_label = "开机自启（应用出口设置）"
    log_source_text = "journalctl -u easytier"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log_source_text = f"journalctl -u {settings.service_name}"
        self._lock_handle = None

    # ---------- 权限与单实例 ----------

    def is_elevated(self) -> bool:
        return os.geteuid() == 0

    def relaunch_elevated(self) -> None:
        pkexec = shutil.which("pkexec")
        if not pkexec:
            raise RuntimeError("需要 root 权限，请使用 sudo 运行本面板")
        command = [pkexec, "env"]
        environment = {"XAUTHORITY": os.environ.get("XAUTHORITY") or str(Path.home() / ".Xauthority")}
        for name in ("DISPLAY", "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY"):
            value = os.environ.get(name)
            if value:
                environment[name] = value
        command.extend(f"{name}={value}" for name, value in environment.items())
        command.extend(
            [
                sys.executable,
                str(common.SCRIPT_PATH),
                *sys.argv[1:],
            ]
        )
        subprocess.Popen(command, start_new_session=True)

    def _open_lock(self) -> Path:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        return self.settings.state_dir / "panel.lock"

    def single_instance_running(self) -> bool:
        path = self._open_lock()
        with path.open("a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False

    def acquire_single_instance(self) -> bool:
        path = self._open_lock()
        handle = path.open("a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        self._lock_handle = handle
        return True

    # ---------- 服务控制 ----------

    def service_state(self) -> str:
        stdout, stderr, code = common.run_command(
            [
                "systemctl",
                "show",
                "-p",
                "ActiveState",
                "--value",
                self.settings.service_name,
            ],
            check=False,
        )
        raw = stdout.strip()
        if code != 0 or not raw:
            raise RuntimeError(
                f"无法读取服务 {self.settings.service_name} 的状态，请确认服务已经安装："
                f"{stderr.strip() or stdout.strip()}"
            )
        return STATE_MAP.get(raw, raw.upper())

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
        common.run_command(["systemctl", "start", self.settings.service_name])
        self.wait_service("RUNNING")

    def stop_service(self) -> None:
        if self.service_state() == "STOPPED":
            return
        common.run_command(["systemctl", "stop", self.settings.service_name])
        self.wait_service("STOPPED")

    # ---------- 虚拟网卡与路由 ----------

    def tun_adapter(self, effective: dict | None = None) -> dict | None:
        if effective is None:
            effective = tomllib.loads(common.fetch_node_info(self.settings)["config"])
        ipv4 = effective.get("ipv4")
        if not ipv4:
            return None
        address = ipv4.split("/", 1)[0]
        stdout, _, _ = common.run_command(
            ["ip", "-o", "-4", "addr", "show", "scope", "global"], check=True
        )
        pattern = re.compile(r"^\s*(\d+):\s+(\S+)\s+inet\s+([0-9.]+)/")
        for line in stdout.splitlines():
            match = pattern.match(line)
            if match and match.group(3) == address:
                dev = match.group(2)
                return {
                    "name": dev,
                    "ifindex": int(match.group(1)),
                    "status": _operstate(dev),
                }
        return None

    def exit_routes(self) -> list[dict]:
        return _parse_routes()

    def set_exit_routes(self, adapter: dict) -> None:
        dev = adapter["name"]
        common.run_command(
            ["ip", "-4", "route", "replace", "0.0.0.0/1", "dev", dev, "metric", "1"]
        )
        common.run_command(
            ["ip", "-4", "route", "replace", "128.0.0.0/1", "dev", dev, "metric", "1"]
        )

    def clear_exit_routes(self, dev: str | None = None) -> None:
        if dev is None:
            return
        for route in _parse_routes():
            if route["Alias"] != dev:
                continue
            common.run_command(
                ["ip", "-4", "route", "del", route["Prefix"], "dev", dev], check=False
            )

    def physical_default_route(self) -> dict | None:
        stdout, _, _ = common.run_command(
            ["ip", "-4", "route", "show", "default"], check=True
        )
        best: dict | None = None
        for line in stdout.splitlines():
            fields = line.split()
            if not fields or fields[0] != "default":
                continue
            gateway = ""
            dev = ""
            metric = 0
            for index, field in enumerate(fields):
                if field == "via" and index + 1 < len(fields):
                    gateway = fields[index + 1]
                elif field == "dev" and index + 1 < len(fields):
                    dev = fields[index + 1]
                elif field == "metric" and index + 1 < len(fields):
                    metric = int(fields[index + 1])
            if not dev:
                continue
            candidate = {
                "gateway": gateway,
                "ifindex": _ifindex(dev),
                "alias": dev,
                "metric": metric,
            }
            if best is None or candidate["metric"] < best["metric"]:
                best = candidate
        return best

    def existing_host_routes(self, ips: set[str]) -> set[str]:
        if not ips:
            return set()
        stdout, _, _ = common.run_command(["ip", "-4", "route", "show"], check=True)
        present: set[str] = set()
        for line in stdout.splitlines():
            fields = line.split()
            if not fields:
                continue
            present.add(_normalize_prefix(fields[0]))
        return {f"{ip}/32" for ip in ips if f"{ip}/32" in present}

    def add_bypass_routes(self, ips: list[str], gateway: dict) -> None:
        if not ips:
            return
        dev = gateway["alias"]
        for ip in ips:
            command = ["ip", "-4", "route", "replace", f"{ip}/32"]
            if gateway.get("gateway"):
                command.extend(["via", gateway["gateway"]])
            command.extend(["dev", dev, "metric", "1"])
            common.run_command(command)

    def remove_bypass_routes(self, ips: list[str]) -> None:
        if not ips:
            return
        for ip in sorted(set(ips)):
            common.run_command(
                ["ip", "-4", "route", "del", f"{ip}/32"], check=False
            )

    # ---------- DNS 与 IPv6 ----------

    def _resolvectl_available(self) -> bool:
        if not shutil.which("resolvectl"):
            return False
        _, _, code = common.run_command(["resolvectl", "status"], check=False)
        return code == 0

    def capture_network(self, alias: str) -> dict:
        if self._resolvectl_available():
            return {"mode": "resolvectl", "alias": alias, "ipv6_route_added": False}
        resolv_conf = Path("/etc/resolv.conf")
        original = resolv_conf.read_text(encoding="utf-8") if resolv_conf.exists() else ""
        return {
            "mode": "resolv_conf",
            "alias": alias,
            "resolv_conf": original,
            "ipv6_route_added": False,
        }

    def apply_exit_dns_ipv6(
        self, gateway: dict, adapter: dict, dns_servers: tuple[str, ...]
    ) -> dict:
        dev = adapter["name"]
        if self._resolvectl_available():
            common.run_command(["resolvectl", "dns", dev, *dns_servers])
            common.run_command(["resolvectl", "domain", dev, "~."])
            common.run_command(["resolvectl", "flush-caches"], check=False)
        else:
            content = "".join(f"nameserver {server}\n" for server in dns_servers)
            Path("/etc/resolv.conf").write_text(content, encoding="utf-8")
        stdout, _, code = common.run_command(
            ["ip", "-6", "route", "replace", "unreachable", "default", "metric", "1"],
            check=False,
        )
        return {"ipv6_route_added": code == 0}

    def restore_network(self, network: dict) -> None:
        if network.get("mode") == "resolvectl":
            alias = network.get("alias")
            if alias:
                common.run_command(["resolvectl", "revert", alias], check=False)
            common.run_command(["resolvectl", "flush-caches"], check=False)
        else:
            original = network.get("resolv_conf", "")
            Path("/etc/resolv.conf").write_text(original, encoding="utf-8")
        if network.get("ipv6_route_added"):
            common.run_command(
                ["ip", "-6", "route", "del", "unreachable", "default", "metric", "1"],
                check=False,
            )

    def clear_tun_dns(self, adapter: dict | None) -> None:
        if adapter is None or not self._resolvectl_available():
            return
        common.run_command(["resolvectl", "revert", adapter["name"]], check=False)

    # ---------- 开机自启 ----------

    def autostart_exists(self) -> bool:
        return UNIT_PATH.exists()

    def _unit_text(self) -> str:
        venv_python = common.SCRIPT_PATH.parent / ".venv" / "bin" / "python"
        interpreter = str(venv_python) if venv_python.exists() else sys.executable
        arguments = [
            interpreter,
            str(common.SCRIPT_PATH),
            "--apply-exit-routes",
            "--config",
            str(self.settings.config_path),
            "--state-dir",
            str(self.settings.state_dir),
            "--service",
            self.settings.service_name,
            "--cli",
            str(self.settings.cli_path),
        ]
        return "\n".join(
            [
                "[Unit]",
                "Description=EasyTier 管理面板出口设置",
                f"After=network-online.target {self.settings.service_name}.service",
                "Wants=network-online.target",
                "",
                "[Service]",
                "Type=oneshot",
                f"ExecStart={shlex.join(arguments)}",
                "RemainAfterExit=yes",
                "",
                "[Install]",
                "WantedBy=multi-user.target",
                "",
            ]
        )

    def install_autostart(self) -> None:
        UNIT_PATH.write_text(self._unit_text(), encoding="utf-8")
        common.run_command(["systemctl", "daemon-reload"])
        common.run_command(["systemctl", "enable", "--now", UNIT_NAME])

    def uninstall_autostart(self) -> None:
        common.run_command(["systemctl", "disable", "--now", UNIT_NAME], check=False)
        if UNIT_PATH.exists():
            UNIT_PATH.unlink()
        common.run_command(["systemctl", "daemon-reload"])

    def migrate_legacy(self) -> None:
        legacy = Path("/etc/systemd/system") / LEGACY_UNIT_NAME
        if legacy.exists():
            self.install_autostart()
            legacy.unlink()
            common.run_command(["systemctl", "daemon-reload"])

    # ---------- 日志 ----------

    def service_log_text(self, lines: int = 400) -> str:
        stdout, stderr, code = common.run_command(
            [
                "journalctl",
                "-u",
                self.settings.service_name,
                "-n",
                str(lines),
                "--no-pager",
            ],
            check=False,
        )
        if code != 0:
            return stderr.strip() or stdout.strip() or "读取服务日志失败"
        return stdout
