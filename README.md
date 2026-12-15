# EasyTier 管理面板

为 Windows 与 Linux 上的 EasyTier 节点提供一个图形管理面板。节点、服务与配置仍然由 EasyTier 程序与系统服务管理，本工具把它们包装成可直接操作的界面，并常驻系统托盘。

## 功能

- 查看服务状态，启动、停止、重启 EasyTier 服务
- 查看在线节点及延迟、丢包、隧道协议、NAT 类型与版本
- 编辑主机名、虚拟地址、网络名称、网络密钥、对等节点地址与监听地址，保存后自动重启服务
- 设置出口节点：选择一台在线节点作为出口，本机全部流量经它转发；也可以让本机成为出口节点
- 后台常驻系统托盘，关闭窗口只隐藏到托盘，托盘菜单可直接控制服务与退出面板
- 可选的开机自启：Windows 登录后启动到托盘，Linux 开机后按配置应用出口设置
- 同一时间只运行一个面板实例
- 检测当前公网出口地址，查看服务日志

## 平台支持

| 平台 | 服务管理 | 出口节点路由 | DNS 与 IPv6 | 开机自启 |
|---|---|---|---|---|
| Windows 10/11 | `sc` 服务 | PowerShell `New-NetRoute` | 物理网卡与虚拟网卡都改 DNS，停用物理网卡 IPv6 | 登录计划任务启动到托盘 |
| Linux | systemd | `iproute2` | `resolvectl`；没有 systemd-resolved 时改写 `/etc/resolv.conf` | systemd oneshot 服务应用出口设置 |

macOS 暂不支持。

## 环境要求

- uv，用于创建虚拟环境和管理依赖
- Python 3.11 及以上，需要 tkinter；Windows 官方安装包默认包含，Debian/Ubuntu 需要安装 `python3-tk`
- 已安装 EasyTier 并运行在系统服务中
- Windows：服务名默认 `EasyTier`；EasyTier 目录内有 `bin\easytier-cli.exe`、`easytier-svc.exe` 与 `config.toml`
- Linux：服务名默认 `easytier`；需要 `iproute2` 与 `systemctl`；桌面托盘需要 X11 会话或系统安装 AppIndicator 支持
- 在 EasyTier 2.6.4 上完成验证

## 安装与启动

通用步骤：安装 uv，然后在仓库目录执行 `uv sync`。依赖 `pystray`、`pillow` 以及 Linux 上的 `python-xlib` 由 uv 记录在 `uv.lock`。

### Windows

1. 把仓库克隆或复制到 EasyTier 的安装目录（包含 `easytier-svc.exe` 与 `config.toml` 的那一层），也可以放在任意位置。
2. 双击 `启动管理面板.bat`，在用户账户控制窗口允许管理员权限。启动器在首次发现 `.venv` 不存在时会自动执行 `uv sync`。
3. 仓库不在 EasyTier 目录时，用 `--easytier-dir` 指定目录：

```bat
start "" ".venv\Scripts\pythonw.exe" "%~dp0easytier_gui.py" --easytier-dir "C:\Softwares\easytier"
```

### Linux

1. 执行 `./启动管理面板.sh`，脚本会用 `sudo -E` 以 root 启动面板，保留桌面环境变量。
2. 默认读取 `/etc/easytier/config.toml`，命令行程序按 `/opt/easytier/easytier-cli`、`/usr/local/bin/easytier-cli`、`easytier-cli` 的顺序查找，服务名默认 `easytier`。
3. 路径不同或服务名不同时用参数覆盖：

```bash
sudo -E .venv/bin/python easytier_gui.py \
  --config /etc/easytier/config.toml \
  --cli /opt/easytier/easytier-cli \
  --service easytier \
  --state-dir /var/lib/easytier-panel
```

### 启动参数

| 参数 | 说明 |
|---|---|
| `--easytier-dir` | Windows 上 EasyTier 目录；Linux 上用于推导 `config.toml` 与命令行程序位置 |
| `--config` | 指定 `config.toml` |
| `--cli` | 指定 `easytier-cli` 可执行文件 |
| `--service` | 服务名，Windows 默认 `EasyTier`，Linux 默认 `easytier` |
| `--state-dir` | 面板日志与出口状态目录，Windows 默认 EasyTier 目录下的 `logs`，Linux 默认 `/var/lib/easytier-panel` |
| `--rpc` | EasyTier RPC 门户，默认 `127.0.0.1:15888` |
| `--tray` | 启动后直接隐藏到系统托盘 |

## 后台与托盘

- 点击窗口关闭按钮只把面板隐藏到系统托盘，进程继续在后台运行；托盘不可用时关闭即退出。
- 托盘图标左键单击或双击打开面板；右键菜单显示当前服务与出口状态，并可启动、停止、重启 EasyTier 服务或退出面板。
- “退出面板”只结束面板进程，不会停止 EasyTier 服务。
- 再次双击启动脚本不会打开第二个实例，已运行的实例会提示到托盘中查看。
- 重启服务、应用出口节点、保存配置等操作需要数秒，执行期间相关按钮暂时禁用，状态栏显示当前步骤；启动时按配置补齐出口设置同样在后台进行。
- Windows 的“开机自启（托盘）”复选框创建名为 `EasyTier 管理面板` 的登录计划任务，以最高权限运行状态目录下的 `panel_tray.vbs`，由它用项目 `.venv` 的 `pythonw.exe` 启动 `easytier_gui.py ... --tray`。这样任务命令行不受 `schtasks` 的 261 字符限制，解释器也始终是项目虚拟环境。
- Linux 的“开机自启（应用出口设置）”复选框创建并启用 `easytier-panel-routes.service`，开机后以 root 执行 `easytier_gui.py ... --apply-exit-routes`，按配置应用出口路由、旁路、DNS 与 IPv6；面板本身不在登录时启动。

## 界面说明

| 页面 | 内容 |
|---|---|
| 概览 | 网络名称、版本、在线节点数量、当前出口节点、出口路由状态、本机出口节点状态与公网出口地址检测 |
| 节点 | 在线节点列表 |
| 出口节点 | 选择或关闭出口节点，应用本机出口能力 |
| 配置 | 编辑 `config.toml` 的常用字段 |
| 日志 | 最近的服务日志与面板日志 |

## 出口节点

EasyTier 的出口节点需要两部分配合：节点配置里的 `exit_nodes` 指定出口节点，系统路由把全部 IPv4 流量交给 EasyTier 虚拟网卡。面板在应用出口节点时会：

1. 在 `config.toml` 写入 `exit_nodes = ["<出口节点虚拟地址>"]`；
2. 重启 EasyTier 服务；
3. 为 EasyTier 自身连接中继、对等节点与 STUN 服务器所用的公网地址添加旁路路由，让隧道流量继续走物理网卡；
4. 添加 `0.0.0.0/1` 与 `128.0.0.0/1` 两条路由，使其余 IPv4 流量进入隧道；
5. 切换 DNS 并处理 IPv6。

第 4、5 步的平台差异：

- Windows 用 `New-NetRoute` 写入两条路由；把物理网卡与 EasyTier 虚拟网卡 DNS 改为 `8.8.8.8`、`1.1.1.1`；停用物理网卡的 IPv6。Windows 的 DNS 客户端按配置了 DNS 的网卡选择来源地址，只在物理网卡上配置时查询仍会从物理网卡发出，因此虚拟网卡也要配置 DNS。
- Linux 用 `ip route replace` 写入两条路由；虚拟网卡在 `resolvectl` 中配置 DNS 与默认路由域 `~.`，没有 systemd-resolved 时改写 `/etc/resolv.conf`；IPv6 添加 `unreachable` 默认路由，让 IPv6 连接快速失败并回落到 IPv4。

关闭出口节点时撤销两条默认路由、旁路路由与 DNS、IPv6 改动。EasyTier 每次启动生成的虚拟网卡名称与编号都会变化，路由需要在服务重启后重新写入；面板会在保存配置、重启服务与重新打开时按配置补齐。开启开机自启后，Windows 的托盘面板与 Linux 的开机服务会自动完成同样的设置。

让本机作为出口节点时，面板在 `[flags]` 写入 `enable_exit_node = true` 并重启服务。EasyTier 在出口节点上使用自身转发实现 TCP 与 UDP 出口，不需要配置系统转发或 NAT，也不需要新增公网端口。

## 注意事项

- 面板只管理本机的 `config.toml` 与 EasyTier 服务，修改常用字段时会保留配置文件中的其他字段。
- `config.toml` 中包含网络密钥，请勿提交到仓库；仓库的 `.gitignore` 已排除该文件、日志、`bin` 目录与可执行文件。
- 出口节点的选择取决于目标节点是否开启出口能力，界面只列出带有虚拟地址的在线节点。
- 出口节点的旁路地址、DNS 与 IPv6 的原始设置保存在状态目录的 `exit-state.json`；不要在出口节点启用期间删除该文件，否则关闭时无法还原网络设置。
- Linux 上面板需要 root 权限，`启动管理面板.sh` 使用 `sudo -E` 保留桌面环境并自动设置 `XAUTHORITY`；没有终端的图形授权使用 `pkexec`。
- Linux 托盘的可用性取决于桌面环境：X11 会话可直接使用，Wayland 需要 AppIndicator 支持；托盘不可用时面板退化为普通窗口。
