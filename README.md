# 家庭能耗仪表盘（Vaillant Dashboard）

本地常驻采集 + Web 看板，用于监控威能壁挂炉（familyCONNECT VC 100p CN，国内版）的地暖点火时机、燃烧时长、循环泵状态、生活热水状态，并把数据持久化到本地 SQLite。

零第三方依赖：后端只用 Python 标准库，前端原生 HTML/CSS/JavaScript/Canvas。

## 功能

- 云端账号在网页里配置，密码不写入源码。
- 采集并展示：
  - 地暖/生活热水点火次数与燃烧时长
  - 今日统计、近 7 日统计；今日各指标同时给出环比（昨日同期）与同比（去年同日同期），并显示对比基准值
  - 供暖进/出水温度、生活热水设定温度、地暖水设定温度、生活热水进水流量
  - 循环泵、地暖燃烧、生活热水燃烧状态波形
  - 采集日志、守护日志，支持历史查询、筛选、CSV 导出与清理
- 时序曲线：10 分钟 / 30 分钟 / 1 / 2 / 3 / 6 / 24 小时快捷区间，支持悬浮提示、自定义时间范围、CSV 导出。
- 短循环告警：近 1 小时点火 > 8 次、相邻点火间隔 < 5 分钟标红。
- 首页布局：家庭能耗卡片置顶；今日统计卡片的环比与同比分两行完整展示；当前点火/推送状态与 S 代码并入「短循环监测」，与近 1 小时点火、最短点火间隔三卡并列。
- 家庭能耗（无手动录入、无删除按钮，全部自动采集）：
  - 燃气默认使用「昆仑燃气 · 物联网表历史用量（免密全自动）」模板：只填本人户号并选择省份/燃气公司（内置全国 227 家地区码），无需登录、验证码、token 或表号 badge；自动分页、同日多次抄表合并，支持全量历史回填与日常增量刷新。
  - 电力默认使用「网上国网 · 账号一次认证自动采集（推荐）」模板：只需填写网上国网手机号与密码（仅本地保存 32 位 MD5 摘要，不存明文），点击「验证国网账号并读取户号」后自动读取账号下已绑定户号，**无需手填户号**；登录一次后自动维持约 15 天会话并静默续期，无需每天登录、无需抓包或验证码。主通道为国网官网网页通道（无浏览器、无验证码），仅在官网不可用时尝试 App 通道兜底。
  - 验证账号后展示绑定户号的明文户号、脱敏户名、脱敏地址与供电所，作为待接入候选清单；需勾选要接入的户号并点「确认接入所选户号」，仅选中的户号才纳入档案并开始采集，可在「能耗设置 → 首页展示」按「户号 · 户名 · 地址」为每个卡片分别选择展示户号。
  - 国网日明细可一次回溯近 1 年并解析谷 / 平 / 峰 / 尖分时用量；月账单覆盖近 3 年并单独入库，详情页「按月 / 按年」汇总与同比环比优先采用国网账单口径（不与日明细重复累加），无日明细时首页卡片回退展示最近一个月账单；有日明细时月度费用按当月日电量比例分摊到每日。首页能耗卡片展示近 30 日分时合计，详情页「峰谷用电」区块提供分时 KPI 占比、按日 / 按月 / 按年堆叠柱图、独立年份/月份筛选与分时明细/CSV 列。
  - App 通道保留作为兜底：合成设备登录可能触发图形验证码风控，因此默认不先走 App 通道。
  - 「能耗设置」分为「首页展示 / 电力接入 / 燃气接入 / 户号管理」四个分区，每个分区都有独立保存按钮（展示设置、电力接入设置、燃气接入设置、户号档案），只提交并保存当前分区的数据，避免覆盖其他分区未保存的编辑。关闭窗口（×、点击遮罩、Esc）时若存在未保存修改，会列出各分区具体变更项并确认是否放弃更改。首页卡片显隐与电力、燃气各自展示的户号（或「全部户号」合并展示）均在「首页展示」中配置，配置保存在 `config.json`；各电力户号是否开通居民峰谷分时电价随户号档案单独配置，在「选择要接入的国网户号」与「户号管理」中均可勾选，点击对应分区的保存按钮即可落盘。
  - **按户号隔离**：能耗记录按能源类型、日期、来源与户号分别保存，修改户号不会覆盖或混入旧户号历史；国网读取的户号先在「电力接入」中勾选确认后才纳入「能耗设置 → 户号管理」，可维护多个户号档案并各自独立定时采集（取消勾选会停止采集，不删除历史）；首页电力与燃气卡片可分别指定不同户号，详情页按能源类型筛选户号（选择尚无电力数据的国网户号时会自动补采），删除档案不删除已入库历史。
  - 首页卡片展示近 30 天（固定 `T-30 ~ T-1`，不含当日，因能耗数据一般为 T-1 发布）用量、费用、日均、环比/同比与趋势柱图；鼠标在柱图区域任意位置移动即整列高亮并悬浮显示当日用量、费用、环比、同比（含对比基准数值）。卡片同时展示当前所处阶梯、本年度累计用量及该阶梯对应的电价 / 燃气价格（电力开通峰谷分时电价时分别显示平段与谷段单价），按户号分别计算，多户号合并展示时以「第 N 户」逐户列出；电力户号开通峰谷分时电价时，卡片标题旁显示「峰谷」标识，未开通则不显示；首页卡片不展示户号、户名、地址等个人信息及记录条数、数据跨度等调试说明。
  - 点击卡片进入 `/utility` 统计详情页：用电与用气「总览」默认筛选最近 365 天（可切换最近 30 天 / 60 天 / 90 天 / 365 天 / 自定义天数 / 全部历史，选择自动记忆，下次打开沿用上次设置），展示区间用量、费用、日均用量等；另支持按日 / 按月 / 按年汇总，柱状图 / 折线图 / 曲线图 / 列表表格四种呈现，环比/同比及基准值、阶梯价格测算（合肥居民燃气、安徽居民电价）、明细筛选分页与 CSV 导出。
  - 同比 / 环比防失真：对比基期（前 30 日、去年同期、上月、上年等）有效记录覆盖不足该周期 80% 天数时（如日明细刚回溯满一年、历史仅有月账单），不再输出失真的百分比，改为显示 `—` 并注明基期有记录的天数（例如「去年同期仅 1/30 天有记录，样本不足」）；首页卡片、详情页汇总表 / 图表悬浮提示 / CSV 导出统一口径。
  - 居民峰谷分时电价开关按电力户号独立设置，默认关闭：可在「能耗设置 → 电力接入 → 选择要接入的国网户号」清单中勾选该户「已开通居民峰谷分时电价」，也可在「户号管理」表格的「峰谷」列逐户修改。未开启的户号缺失费用按安徽居民年度阶梯电价（0.5653 / 0.6153 / 0.8653 元/kWh）预估；开启后按峰谷分时电价（平段 8:00–22:00 对应档位 +0.03、谷段 22:00–次日 8:00 −0.25 元/kWh）预估。预估只用于国网未出账的日记录，费用后标注「（预估）」，首页近 30 天费用同样按此口径并显示「（预估）」与脚注。
  - 「峰谷用电」区块展示两种电价方案对比：同一区间、同一年度阶梯累计分别测算「非分时电价」与「峰谷分时电价」费用及差价（正值=开通峰谷更省，负值=更贵）和谷段占比（盈亏平衡约 10.7%），不受当前是否开启峰谷设置影响。
- 可选 Tailscale / 网云连等异地组网远程访问，默认不暴露到普通局域网。

## 目录结构

```text
app.py                 采集服务、SQLite 存储与本地看板服务
sgcc/                  网上国网网页通道（主）+ App 通道（兜底），纯标准库国密与采集适配
tray.py                Windows 托盘守护与子进程自动拉起
static/index.html      看板前端
static/utility.html    家庭能耗统计详情页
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
| `VAILLANT_EXTRA_HOSTS` | 额外监听地址，逗号分隔（如 `100.77.23.1`） | 空 |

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

若还要从蒲公英等其它 VPN 访问，在「账号设置」的“额外监听地址”里填**本机在该 VPN 的 IP**（逗号分隔），通过托盘重启服务后生效；不要填手机或对端设备的 IP。也可用 `VAILLANT_EXTRA_HOSTS` 环境变量覆盖该配置。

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

## 异地组网远程访问（网云连）

家里部署好本面板后（Windows 常驻或 Docker / 服务器），可以用「网云连」把手机、笔记本与家里设备放进同一张加密私有网络，无需公网 IP、无需路由器端口映射，也不用把 8765 端口暴露到公网。连上后在外用浏览器打开 `http://<家里设备的网云连地址>:8765`，即可远程查看：

- 壁挂炉当前点火 / 未点火状态、最近推送时间与 S 代码，地暖/生活热水点火次数与燃烧时长、循环泵运行状态
- 今日统计（环比 / 同比）、近 7 日统计、时序曲线与自定义时间范围查询、短循环告警、点火记录与日志
- 家庭能耗仪表盘：近 30 天用电 / 用气用量、费用与当前阶梯单价、分时（谷 / 平 / 峰 / 尖）统计、峰谷差价测算，以及按日 / 按月 / 按年汇总与 CSV 导出

**与本项目配合**：服务默认只绑定 `127.0.0.1`；使用网云连时，在「账号设置 → 额外监听地址」填写**家里本机在网云连分配的地址**（逗号分隔，如 `100.64.x.x`），重启服务后生效，也可用 `VAILLANT_EXTRA_HOSTS` 指定；Docker 场景设置 `VAILLANT_HOST=0.0.0.0` 并通过网云连访问规则或防火墙限制来源。注意填的是本机地址，不是手机或对端设备的地址。

**网云连免费功能（长期可用）**：原生 WireGuard 异地组网、端到端加密，优先 P2P 直连且不限速不限流量；1 个自建网络、共 3 台组网设备，最多加入 3 个他人网络；直连受限时自动启用 1 Mbps 共享中继。支持 Windows / macOS / Linux / OpenWrt / Android，家里 NAS、服务器或路由器均可接入。

**个人专业版体验礼卡**：送你一张网云连 14 天个人专业版尊享体验礼卡（原生 WireGuard 异地组网，P2P 直连不限速，含 10M BGP 中继）。礼卡编号：`WYL-2Z2V25EEAE`；邀请链接：<https://wangyunlian.com/invite/?ref=WYL-2Z2V25EEAE>。通过链接注册并在全新设备首次上线客户端后，体验时长与首单 9 折优惠自动生效；体验版含 3 个自建网络、10 台组网设备与 10 Mbps BGP 高速共享中继，到期不自动扣费。使用邀请码不会自动加入好友网络，家里设备与手机仍需在同一账号或同一网络内互联。

## 隐私与安全

- 仓库不包含 `config.json`、`data/`、`token*.json`、`*.db*`、日志或 `.workbuddy/` 内容。
- 个人账号、密码、令牌、设备 ID、数据库均只存在本机；网上国网密码仅以 MD5 摘要保存，设备画像与登录态存于 `data/sgcc_device.json`（权限 0600），设置页不会回传密码摘要或短信 key。
- 源码内置的客户端标识仅用于连接官方云端服务，不是你的个人凭据。
- 服务默认只绑定 `127.0.0.1`；检测到 Tailscale 地址时会额外绑定该地址，不会绑定 `0.0.0.0`（Docker 场景除外）。
- 不建议把 `config.json`、`data/`、`config.example.json` 填好账号后提交到公开仓库。

## 已知限制

- 云端推送存在间隔（通常 1–2 分钟，有时更久），单次点火时长为估算；相邻点火间隔更可靠。
- 生活热水进水流量依赖云端数据上报；若设备未提供该数据，页面显示无数据或 0，真实流量精确计量需要本地 eBUS 接入。
- 云端不上报生活热水燃烧码时，生活热水点火统计显示“未观测到”，不代表没有使用。
- `255` / `127.5` 等设备无效值哨兵会在前端显示为 `—`，不会画入曲线。
- 网上国网与昆仑燃气的数据通道并非面向个人的官方开放服务，仅限查询本人已绑定户号；服务端改版或风控可能导致临时中断，服务恢复后自动续采。国网日明细实测可回溯近 1 年，月度账单近 3 年，无法像燃气那样回填多年逐日历史。
- 国网采集默认走网页通道（无浏览器、无需人工过题），已登录会话约 15 天有效并自动续期；仅在网页通道被拦时尝试 App 通道，合成设备画像可能触发图形验证码风控。触发日登录额度限制时，当天不再重复尝试登录，已有有效会话仍会继续续期取数，次日自动恢复；认证状态与提示统一显示在「居民用电」配置卡片内。

## 故障排查

1. 页面打不开：
   - 确认 `python app.py` 或托盘守护在运行
   - 浏览器打开 <http://127.0.0.1:8765> 检查是否能加载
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
