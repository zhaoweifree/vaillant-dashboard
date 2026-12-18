# 威能地暖点火监控（Vaillant Dashboard）

本地常驻采集 + Web 看板，用于监控威能壁挂炉（familyCONNECT VC 100p CN，国内版）的地暖点火时机、燃烧时长、循环泵状态、生活热水状态，并把数据持久化到本地 SQLite。

零第三方依赖：后端只用 Python 标准库，前端原生 HTML/CSS/JavaScript/Canvas。

## 功能

- 云端账号在网页里配置，密码不写入源码。
- 采集并展示：
  - 地暖/生活热水点火次数与燃烧时长
  - 今日统计、近 7 日统计
  - 供暖进/出水温度、生活热水设定温度、地暖水设定温度
  - 循环泵、地暖燃烧、生活热水燃烧状态波形
  - 采集日志、守护日志，支持历史查询、筛选、CSV 导出与清理
- 时序曲线：10 分钟 / 30 分钟 / 1 / 2 / 3 / 6 / 24 小时快捷区间，支持悬浮提示、自定义时间范围、CSV 导出。
- 短循环告警：近 1 小时点火 > 8 次、相邻点火间隔 < 5 分钟标红。
- 家庭能耗：支持电力/燃气手动录入或 HTTP JSON 数据源，卡片显隐可在设置中开关。
- 可选 Tailscale 远程访问，默认不暴露到普通局域网。

## 目录结构

```text
app.py                 采集服务、SQLite 存储、HTTP API
tray.py                Windows 托盘守护与子进程自动拉起
static/index.html      看板前端
config.example.json    配置样例
start_monitor.bat      Windows 手动启动脚本
start_monitor.vbs      Windows 静默启动脚本
runtime/python/        Windows 内置 Python（仅 bundled 包，已从 Git 忽略）
Dockerfile             容器镜像
.dockerignore          防止私密文件进入镜像
config.json            实际配置（自动生成，已从 Git 忽略）
data/                  SQLite、日志、令牌缓存（已从 Git 忽略）
```

## 运行要求

- Windows：下载带 `-bundled-win64` 后缀的 Release 包即可，内置 Python 3.11，无需另装解释器。
- 源码方式 / Linux / macOS / Docker：需要 Python 3.10+。
- 浏览器：Chrome / Edge / Firefox / Safari 均可。
- 无需 pip 安装第三方依赖。

Python 版本确认（源码方式）：

```bash
python --version
```

## 快速开始（Windows 内置运行时）

1. 从 Releases 下载 `vaillant-dashboard-<版本>-bundled-win64.zip` 并解压。
2. 双击 `start_monitor.vbs`（静默启动）或 `start_monitor.bat`（显示窗口）。
3. 打开 <http://127.0.0.1:8765>，在「账号设置」填写 Vaillant+ 账号密码。
4. 目录里的 `runtime/python/` 就是内置解释器；启动脚本优先使用它，不需要配置 PATH。

内置 Python 来自 python-build-standalone，按 PSF License 分发，许可证文件随运行时一起打包。若想改用系统 Python，设置环境变量 `VAILLANT_PYW` 指向自己的 `pythonw.exe` 即可覆盖内置运行时。

## 快速开始（源码方式）

```bash
# 可选：复制配置样例。不复制也可以，首次保存设置时会自动生成。
cp config.example.json config.json      # Linux/macOS
copy config.example.json config.json    # Windows CMD

# 启动服务
python app.py
```

打开 <http://127.0.0.1:8765>，点击「账号设置」，填写 Vaillant+ 账号和密码并测试/保存。保存后采集线程会自动重连云端。

配置文件位置：`./config.json`。账号密码只保存在本机，文件权限会尽量设置为仅当前用户可读写。

### 常用环境变量

环境变量优先于 `config.json`，适合容器或 systemd 部署。

| 变量 | 说明 | 默认值 |
|---|---|---|
| `VAILLANT_USERNAME` | Vaillant+ 账号 | 配置文件中的 `username` |
| `VAILLANT_PASSWORD` | Vaillant+ 密码 | 配置文件中的 `password` |
| `VAILLANT_DEMO` | `1` 启用演示模式 | `0` |
| `VAILLANT_HOST` | 额外覆盖监听地址 | `127.0.0.1` |
| `VAILLANT_PORT` | 监听端口 | `8765` |
| `VAILLANT_TAILSCALE_HOST` | 手动指定 Tailscale IP | 自动探测 |

## Windows 部署

### 手动启动（带托盘）

1. bundled 包无需额外配置；源码方式需确认 `pythonw.exe` 在 PATH 中，或设置 `VAILLANT_PYW` 指向完整路径。
2. 双击 `start_monitor.bat`。
3. 系统托盘出现图标：
   - 左键：打开看板
   - 右键：打开看板 / 重启采集服务 / 退出守护
4. 守护进程每 2 秒检查采集子进程，崩溃后自动拉起。

日志文件：

```text
data/tray.log     守护日志
data/app.log      采集服务 stdout
data/collector.log 采集事件日志
```

### 开机自启

任选一种：

- 把 `start_monitor.vbs` 的快捷方式放到：
  `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`
  （bundled 包会自动使用同目录下的 `runtime\python\pythonw.exe`，移动项目时请整目录一起移动。）
- 或用任务计划程序新建「登录时启动」任务，程序填 bundled 包内的 `runtime\python\pythonw.exe`，参数填 `D:\你的路径\tray.py`。

脚本本身有单实例互斥锁，重复启动不会导致双份采集。

## Linux / macOS 部署

`tray.py` 是 Windows 专用托盘程序；Linux/macOS 直接运行 `app.py`，用 systemd 或进程管理器守护。

### 直接运行

```bash
cd /opt/vaillant-dashboard
python3 app.py
```

打开 <http://127.0.0.1:8765> 配置账号。

### systemd 示例

创建 `/etc/systemd/system/vaillant-dashboard.service`：

```ini
[Unit]
Description=Vaillant Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/opt/vaillant-dashboard
Environment=VAILLANT_HOST=127.0.0.1
Environment=VAILLANT_PORT=8765
ExecStart=/usr/bin/python3 /opt/vaillant-dashboard/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

启用：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vaillant-dashboard
sudo systemctl status vaillant-dashboard
journalctl -u vaillant-dashboard -f
```

若需要通过 Tailscale 访问，可设置：

```ini
Environment=VAILLANT_TAILSCALE_HOST=100.x.x.x
```

或允许自动探测（要求本机 `getaddrinfo(hostname)` 能看到 Tailscale 地址）。

防火墙示例（仅允许 Tailscale 网段）：

```bash
sudo ufw allow from 100.64.0.0/10 to any port 8765 proto tcp
```

## Docker 部署

### 构建

```bash
docker build -t vaillant-dashboard .
```

### 运行（端口映射）

先创建宿主机配置文件和持久化目录：

```bash
mkdir -p data
touch config.json
```

启动：

```bash
docker run -d \
  --name vaillant-dashboard \
  --restart unless-stopped \
  -p 8765:8765 \
  -e VAILLANT_HOST=0.0.0.0 \
  -e TZ=Asia/Shanghai \
  -v "$PWD/config.json:/app/config.json" \
  -v "$PWD/data:/app/data" \
  vaillant-dashboard
```

打开 <http://Docker宿主机IP:8765> 配置账号。

`VAILLANT_HOST=0.0.0.0` 会监听容器内所有地址，方便端口映射。生产环境建议用防火墙、反向代理或 Tailscale 限制访问来源。

### 运行（Linux 宿主网络 + Tailscale）

容器默认看不到宿主机的 Tailscale 网卡。可用宿主网络并显式指定地址：

```bash
docker run -d \
  --name vaillant-dashboard \
  --restart unless-stopped \
  --network host \
  -e VAILLANT_HOST=0.0.0.0 \
  -e VAILLANT_TAILSCALE_HOST=100.x.x.x \
  -e TZ=Asia/Shanghai \
  -v "$PWD/config.json:/app/config.json" \
  -v "$PWD/data:/app/data" \
  vaillant-dashboard
```

然后手机 Tailscale 在线时访问 `http://100.x.x.x:8765`。

### docker compose 示例

```yaml
services:
  vaillant-dashboard:
    build: .
    container_name: vaillant-dashboard
    restart: unless-stopped
    ports:
      - "8765:8765"
    environment:
      VAILLANT_HOST: "0.0.0.0"
      TZ: "Asia/Shanghai"
    volumes:
      - ./config.json:/app/config.json
      - ./data:/app/data
```

## 主要 HTTP 接口

| 接口 | 说明 |
|---|---|
| `GET /api/health` | 服务与云端连接状态 |
| `GET /api/summary` | 今日 / 近 7 日统计 |
| `GET /api/timeseries?hours=1` | 时序数据 |
| `GET /api/events` | 点火事件 |
| `GET /api/logs` | 日志查询 |
| `GET /api/logs/export` | 日志 CSV 导出 |
| `POST /api/logs/cleanup` | 清理旧日志 |
| `GET/POST /api/config` | Vaillant 账号配置 |
| `GET/POST /api/utility/config` | 能耗数据源与卡片显隐 |
| `GET/POST /api/utility/records` | 能耗记录 |

写接口带本地 Origin 校验，拒绝跨站提交。

## 隐私与安全

- 仓库不包含 `config.json`、`data/`、`token*.json`、`*.db*`、日志或 `.workbuddy/` 内容。
- 个人账号、密码、令牌、设备 ID、数据库均只存在本机。
- 源码中的 `APP_KEY` / `APP_AUTH` 是 Vaillant 官方 App 的客户端标识，用于访问云端接口，不是你的个人凭据。
- 服务默认只绑定 `127.0.0.1`；检测到 Tailscale 地址时会额外绑定该地址，不会绑定 `0.0.0.0`（Docker 场景除外）。
- 不建议把 `config.json`、`data/`、`config.example.json` 填好账号后提交到公开仓库。

## 已知限制

- 云端推送存在间隔（通常 1–2 分钟，有时更久），单次点火时长为估算；相邻点火间隔更可靠。
- 云端不推送真实生活热水流量，页面流量字段恒为 0；真实流量需要本地 eBUS 接入。
- 云端不上报生活热水燃烧码时，生活热水点火统计显示“未观测到”，不代表没有使用。
- `255` / `127.5` 等设备无效值哨兵会在前端显示为 `—`，不会画入曲线。

## 故障排查

1. 页面打不开：
   - 确认 `python app.py` 或托盘守护在运行
   - `curl http://127.0.0.1:8765/api/health`
2. 云端状态一直未连接：
   - 检查账号密码
   - 看 `data/collector.log`
   - 页面「账号设置」里重新测试
3. 手机 Tailscale 访问不了：
   - 手机 Tailscale 是否在线并属于同一 tailnet
   - Windows 防火墙是否放行 TCP 8765
   - 地址必须带 `http://`，例如 `http://100.x.x.x:8765`
4. 托盘守护不拉起：
   - 看 `data/tray.log`
   - bundled 包确认 `runtime\python\pythonw.exe` 存在；源码方式确认 `pythonw.exe` 在 PATH，必要时设置 `VAILLANT_PYW`
