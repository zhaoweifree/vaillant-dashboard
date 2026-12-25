# 威能地暖点火监控（Vaillant Dashboard）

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
- 家庭能耗（无手动录入、无删除按钮，全部自动采集）：
  - 燃气默认使用「昆仑燃气 · 物联网表历史用量（免密全自动）」模板：只填本人户号并选择省份/燃气公司（内置全国 227 家地区码，合肥默认 `mdmCode=9A83`），无需登录、验证码、token 或表号 badge。
  - 接口 `POST https://bol.grs.petrochina.com.cn/api/v1/close/user/getUserGasVolume`，请求体 `{"mdmCode":"9A83","userCode":"<户号>","pageNo":1}`，请求头需带官网签名（`timestamp` 毫秒时间戳 + `signature` = 参数按 key 升序 `k=v` 拼接后追加 `d7b85f6e214abcda` 取 MD5）；自动分页、同日多次抄表合并。支持 `historyDays=0` 全量历史回填与日常增量刷新。
  - 电力默认使用「网上国网 · 账号一次认证自动采集（推荐）」模板：只需填写网上国网手机号与密码（仅本地保存 32 位 MD5 摘要，不存明文），点击「验证国网账号并读取户号」后自动读取账号下已绑定户号，**无需手填户号**；登录一次后自动维持约 15 天会话并静默续期，无需每天登录、无需抓包或验证码。主通道为国网官网纯 HTTP 网页通道（无浏览器、无验证码），仅在官网不可用时尝试 App 通道兜底。
  - 国网登录返回 `powerUserList`，可读取每个绑定户号的明文户号 `consNo_dst`、脱敏户名 `consName_dst`、脱敏地址 `elecAddr_dst`、供电所 `orgName` 与默认户号标记 `isDefault`（原始 `consName`/`elecAddr` 为国网加密串，接口不提供明文），结果缓存于 `data/sgcc_meters.json` 作为待接入候选清单；验证账号后需勾选要接入的户号并点「确认接入所选户号」，仅选中的户号才纳入档案并开始采集，可在「能耗设置 → 首页展示」按「户号 · 户名 · 地址」为每个卡片分别选择展示户号。
  - 网页通道入口 `https://www.95598.cn/api`：`c02/f02` 握手、`c44/f06` 登录、`c9/f02` 户号列表、`c24/f01` 日电量、`c01/f02` 月账单，会话持久化在 `data/sgcc_web_session.json`（0600）。`c24/f01` 的 `params3.data` 必须带 `consType`（用户类型，居民为 `01`），否则接口返回 `{"code":1,"message":"成功","data":{}}` 空明细；日明细按 `dayElePq` 入库并解析 `thisVPq`/`thisNPq`/`thisPPq`/`thisTPq` 为分时字段（谷/平/峰/尖，`/api/utility/records` 返回 `bands`），实测可一次回溯近 1 年；`/utility` 详情页新增「峰谷用电」区块（分时 KPI 占比 + 按日/按月/按年堆叠柱图 + 独立年份/月份筛选 + 分时明细/CSV 列），首页能耗卡片展示近 30 日分时合计与悬浮分时明细；月度账单兼容 `monthEleNum`/`monthEleCost` 与 `monthPq`/`monthAmt`，近 3 年账单以独立来源（`sgcc_web_month` / `sgcc_app_month`，日期取每月 1 日）单独入库，详情页「按月 / 按年」汇总与同比环比优先采用国网账单口径（不与日明细重复累加），无日明细时首页卡片回退展示最近一个月账单；有日明细时月度费用按当月日电量比例分摊到每日。
  - App 通道保留作为兜底：网关 `https://csc-service.sgcc.com.cn:28630`，登录 `emss-uia-center-front/member/c2/f01`、日电量 `emss-bia-bill-front/member/c11/f01`、月电量 `emss-bia-bill-front/member/c51/f04`、余额 `emss-bia-balance-front/member/c16/f01`，SM2/SM4 + `login_md5` 国密信封，合成设备令牌 `deviceTokenTX` 持久化在 `data/sgcc_device.json`。合成设备登录可能触发 `RK007/RK008/RK1003` 图形验证码风控，因此默认不先走 App 通道。
  - 自定义 HTTP JSON 接口模板仍保留用于其他数据源；「能耗设置」分为「首页展示 / 电力接入 / 燃气接入 / 户号管理」四个分区，每个分区都有独立保存按钮（展示设置、电力接入设置、燃气接入设置、户号档案），只提交并保存当前分区的数据（后端 `/api/utility/config` 支持按分区部分提交并与现有配置合并，避免覆盖其他分区未保存的编辑）。关闭窗口（×、点击遮罩、Esc）时若存在未保存修改，会列出各分区具体变更项并确认是否放弃更改。首页卡片显隐与电力、燃气各自展示的户号（或「全部户号」合并展示）均在「首页展示」中配置，配置保存在 `config.json` 的 `ui.utilityAccounts`；各电力户号是否开通居民峰谷分时电价随户号档案单独配置（`tou`），在「选择要接入的国网户号」与「户号管理」中均可勾选，点击对应分区的保存按钮即可落盘。
  - **按户号隔离**：能耗记录以 `(key, date, source, account)` 为唯一键，修改户号不会覆盖或混入旧户号历史；国网登录读取的户号先在「电力接入」中勾选确认后才纳入「能耗设置 → 户号管理」，可维护多个户号档案并各自独立定时采集（取消勾选会停止采集，不删除历史）；首页电力与燃气卡片可分别指定不同户号，详情页按能源类型筛选户号（选择尚无电力数据的国网户号时会自动补采），删除档案不删除已入库历史。
  - 首页卡片展示近 30 天（固定 `T-30 ~ T-1`，不含当日，因能耗数据一般为 T-1 发布）用量、费用、日均、环比/同比与趋势柱图；鼠标在柱图区域任意位置移动即整列高亮并悬浮显示当日用量、费用、环比、同比（含对比基准数值）。
  - 点击卡片进入 `/utility` 统计详情页：按日 / 按月 / 按年汇总，柱状图 / 折线图 / 曲线图 / 列表表格四种呈现，环比/同比及基准值、阶梯价格测算（合肥居民燃气、安徽居民电价）、明细筛选分页与 CSV 导出。
  - 同比 / 环比防失真：对比基期（前 30 日、去年同期、上月、上年等）有效记录覆盖不足该周期 80% 天数时（如日明细刚回溯满一年、历史仅有月账单），不再输出失真的百分比，改为显示 `—` 并注明基期有记录的天数（例如「去年同期仅 1/30 天有记录，样本不足」）；首页卡片、详情页汇总表 / 图表悬浮提示 / CSV 导出统一口径。
  - 居民峰谷分时电价开关按电力户号独立设置，默认关闭：可在「能耗设置 → 电力接入 → 选择要接入的国网户号」清单中勾选该户「已开通居民峰谷分时电价」，也可在「户号管理」表格的「峰谷」列逐户修改，保存于各户号档案 `tou` 字段。未开启的户号缺失费用按安徽居民年度阶梯电价（0.5653 / 0.6153 / 0.8653 元/kWh）预估；开启后按峰谷分时电价（平段 8:00–22:00 对应档位 +0.03、谷段 22:00–次日 8:00 −0.25 元/kWh）预估。预估只用于国网未出账（`cost` 为空）的日记录，费用后标注「（预估）」，首页近 30 天费用同样按此口径并显示「（预估）」与脚注；接口 `/api/utility/records` 每条电力日记录附带 `estimate`（`noTou` / `tou` / `cost` / `tier`）。
  - 「峰谷用电」区块展示两种电价方案对比：同一区间、同一年度阶梯累计分别测算「非分时电价」与「峰谷分时电价」费用及差价（正值=开通峰谷更省，负值=更贵）和谷段占比（盈亏平衡约 10.7%），不受当前是否开启峰谷设置影响。
- 可选 Tailscale 远程访问，默认不暴露到普通局域网。

## 目录结构

```text
app.py                 采集服务、SQLite 存储、HTTP API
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

## 主要 HTTP 接口

| 接口 | 说明 |
|---|---|
| `GET /api/health` | 服务与云端连接状态 |
| `GET /api/summary` | 今日 / 昨日同期 / 去年同日同期 / 近 7 日统计 |
| `GET /utility` | 家庭能耗统计详情页（支持 `?key=gas` / `?key=electricity`） |
| `GET /api/timeseries?hours=1` | 时序数据 |
| `GET /api/events` | 点火事件 |
| `GET /api/logs` | 日志查询 |
| `GET /api/logs/export` | 日志 CSV 导出 |
| `POST /api/logs/cleanup` | 清理旧日志 |
| `GET/POST /api/config` | Vaillant 账号配置 |
| `GET/POST /api/utility/config` | 能耗数据源、首页卡片显隐（`ui.showUtility`）与展示户号（`ui.utilityAccounts`）、户号档案（含各电力户号 `tou` 峰谷开关）、内置地区码与阶梯/分时规则 |
| `GET /api/utility/records` | 能耗记录查询，支持 `account` / `key` / `days` / `limit` 过滤 |
| `GET/POST /api/utility/accounts` | 多户号档案查询与维护 |
| `POST /api/utility/test` | 测试指定能耗数据源并立即取数 |
| `POST /api/utility/sgcc/meters` | 读取国网绑定户号清单（含脱敏户名、地址、供电所），`{"refresh":true}` 强制重新登录读取 |
| `POST /api/utility/sgcc/auth` | 网上国网账号认证：`{"action":"sms"}` 登录/发新设备短信，`{"action":"verify","code":"123456"}` 验证并读取绑定户号；仅返回候选清单，不自动接入 |
| `POST /api/utility/sgcc/select` | 确认接入所选国网户号：`{"accounts":["3400113464008"]}`，仅勾选户号启用采集，未勾选户号停用并保留历史 |
| `POST /api/utility/refresh` | 立即刷新能耗数据，支持 `{"account":"...","full":true}` |

写接口带本地 Origin 校验，拒绝跨站提交。

## 隐私与安全

- 仓库不包含 `config.json`、`data/`、`token*.json`、`*.db*`、日志或 `.workbuddy/` 内容。
- 个人账号、密码、令牌、设备 ID、数据库均只存在本机；网上国网密码仅以 MD5 摘要保存，设备画像与登录态存于 `data/sgcc_device.json`（权限 0600），`/api/utility/config` 不会回传密码摘要或短信 key。
- 源码中的 `APP_KEY` / `APP_AUTH` 是 Vaillant 官方 App 的客户端标识，用于访问云端接口，不是你的个人凭据。
- 服务默认只绑定 `127.0.0.1`；检测到 Tailscale 地址时会额外绑定该地址，不会绑定 `0.0.0.0`（Docker 场景除外）。
- 不建议把 `config.json`、`data/`、`config.example.json` 填好账号后提交到公开仓库。

## 已知限制

- 云端推送存在间隔（通常 1–2 分钟，有时更久），单次点火时长为估算；相邻点火间隔更可靠。
- 生活热水进水流量依赖云端 `water_flow` 上报；若设备/接口未提供该字段，页面显示“云接口未提供”或 0，真实流量精确计量需要本地 eBUS 接入。
- 云端不上报生活热水燃烧码时，生活热水点火统计显示“未观测到”，不代表没有使用。
- `255` / `127.5` 等设备无效值哨兵会在前端显示为 `—`，不会画入曲线。
- 网上国网与昆仑燃气接口均非面向个人的官方开放 API，仅限查询本人已绑定户号；服务端改版或风控（如 `RK001` 日登录额度）可能导致临时中断，接口恢复后自动续采。国网网页通道 `c24/f01` 实测可回溯近 1 年逐日明细，月度账单近 3 年，无法像燃气那样回填多年逐日历史。
- 国网采集默认走网页纯 HTTP 通道（无浏览器、无需人工过题），已登录会话约 15 天有效并自动续期；仅在网页通道被拦时尝试 App 通道，合成设备画像可能触发 `RK007` / `RK008` / `RK1003` 图形验证码风控。触发 `RK001` 日登录额度时，当天不再重复尝试登录，已有有效会话仍会继续续期取数，次日自动恢复；认证状态与提示统一显示在「居民用电」配置卡片内。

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
