# syno-fan-monitor

<p align="center"><img src="assets/logo.svg" width="96" alt="syno-fan-monitor logo"></p>

<p align="center"><a href="https://cyy870618.github.io/syno-fan-monitor/preview-demo.html">界面预览（模拟数据）</a> · <a href="https://cyy870618.github.io/syno-fan-monitor/assets/logo-preview.html">Logo 预览</a></p>

群晖 NAS CPU / 系统 / 硬盘温度监控与风扇调速应用。Python 3 标准库实现，零第三方依赖，支持 Docker 与原生部署。

## 重要前提

原厂群晖 DSM **没有官方的精确百分比风扇调速 API**，控制面板仅提供「全速 / 冷却 / 静音 / 低功率」四档。本应用启动时会先做硬件探测，并按能力选择控制后端：

| 后端 | 触发条件 | 能力 |
|---|---|---|
| `pwm` | 存在可写 `/sys/class/hwmon/hwmon*/pwm*` | 精确占空比调速，自定义温度→转速曲线 |
| `dsm_mode` | 无可写 PWM | 按温度换算为 `quiet` / `cool` / `full` 建议档位；默认不写系统配置，可配置自定义切换命令或显式开启改 `/etc/synoinfo.conf` |
| `monitor_only` | 手动指定 | 只读监控与告警 |

补充限制：
- DSM 的 `scemd` 守护进程可能定期覆写 PWM 值，实测若被重置需自行评估是否调整该服务。
- 带独立 PSU 的机型，电源风扇由 PSU 自身控制，不受 DSM 或本应用管理。
- 直接修改 `/etc/synoinfo.conf` 属于系统文件改动，DSM 升级可能覆盖，风险自负。

## 功能

- 温度采集：`synouserdata_hw_monitor`（CPU / 系统 / 风扇 RPM）、`/sys/class/hwmon`、`smartctl`（逐盘 SMART 属性 194/190，自动尝试 `-d sat`）
- 温控策略：温度→占空比折线插值、迟滞防抖、最小切换间隔、超温立即提档、手动/自动切换
- Web 仪表盘：实时卡片、温度与风扇目标趋势图、硬盘列表、告警、温控曲线可视化编辑、控制设置、探测报告、运行日志
- 数据持久化：历史采样与日志保存在 `data/`，配置热更新无需重启
- 访问安全：默认仅监听 `127.0.0.1`；绑定 `0.0.0.0` 时须设置 token，或显式设置 `WEB_NO_AUTH=1` 关闭鉴权

## 部署方式一：Docker（推荐）

1. 将 `docker-compose.yml`（及按需 `config.json`）放到共享文件夹，例如 `/volume1/docker/syno-fan-monitor`
2. 编辑 `docker-compose.yml`，将 `WEB_TOKEN` 改为强密码
3. 启动（直接拉取 GHCR 预构建镜像 `ghcr.io/cyy870618/syno-fan-monitor:latest`，支持 amd64 / arm64，无需本地构建或安装 Python）：

```bash
cd /volume1/docker/syno-fan-monitor
sudo docker compose up -d
```

也可在 DSM「Container Manager → 项目 → 新建 → 从现有 docker-compose.yml 导入」。容器需开启高权限执行（`privileged: true`），以读写 `/dev` 与 `/sys/class/hwmon`。

若需修改源码后本地构建：在 compose 中注释 `image` 行、取消 `build: .` 注释，并执行 `sudo docker compose up -d --build`。

**镜像版本**：除 `latest` 外，每次 push `main` 生成 `sha-<commit>`，每次推送 `v*.*.*` git tag 自动生成 `v1.0.1` / `1.0.1` 等语义化版本标签。生产环境可固定版本，如 `image: ghcr.io/cyy870618/syno-fan-monitor:v1.0.1`；升级时改标签并执行 `sudo docker compose pull && sudo docker compose up -d`。

访问：`http://<NAS_IP>:8788?token=<你设置的token>`（浏览器会记住 token）。

**免 token 访问**：在 `docker-compose.yml` 中设 `WEB_TOKEN: ""` 且增加 `WEB_NO_AUTH: "1"`，重建容器后直接访问 `http://<NAS_IP>:8788`。仅限可信局域网——任何人都能改风扇与配置；未设 `WEB_NO_AUTH=1` 且 token 为空时程序会拒绝启动。

温度采集默认走 `/sys/class/hwmon` + `smartctl`（自动识别 `/dev/sd*` 与群晖 `/dev/sata*`）。部分机型的 DSM 原生采集器 `synouserdata_hw_monitor` 依赖宿主机动态库，容器内无法直接运行，此时自动使用 hwmon / SMART 数据，不影响监控与调速。

PWM 控制默认仅写 `pwm*` 值，不改动 `pwm*_enable`：DSM 的 `scemd` 可能管理部分通道，擅自切模式会触发全速保护。若停止其他风扇守护进程后 `scemd` 把 `pwm*_enable` 收回自动（5）并覆写占空比，可对明确指定的通道开启 `PWM_SET_ENABLE=1`（或 `control.pwm_set_enable: true`），程序会在写 PWM 前把该路 `pwm*_enable` 设为 1 并校验读回值。务必只把实际风扇通道填入 `PWM_PATHS`，不要包含 `pwm1` 等由 DSM 管理的 CPU 风扇。

## 部署方式二：原生 Python 3

1. 套件中心安装 Python 3，开启 NAS 的 SSH
2. 将项目放到共享文件夹，执行安装与探测：

```bash
sudo sh /volume1/docker/syno-fan-monitor/install.sh
```

3. 启动 / 停止 / 状态：

```bash
sudo sh /volume1/docker/syno-fan-monitor/start.sh          # start|stop|restart|status
```

4. 开机自启：DSM「控制面板 → 任务计划 → 新增 → 触发的任务 → 用户定义的脚本」，事件选「开机」，执行用户选 `root`，脚本填 `sh /volume1/docker/syno-fan-monitor/start.sh`

访问方式：
- 默认仅 NAS 本机：`http://127.0.0.1:8788`
- SSH 隧道（推荐，不改配置）：本地执行 `ssh -L 8788:127.0.0.1:8788 <用户>@<NAS_IP>`，浏览器打开 `http://127.0.0.1:8788`
- 局域网直连：在 `config.json` 将 `web.host` 改为 `"0.0.0.0"` 并设 `web.token`；免 token 则设 `WEB_NO_AUTH=1` 且 token 留空。重启服务后访问 `http://<NAS_IP>:8788`（有 token 时加 `?token=<token>`）；DSM 防火墙需放行 8788

## 配置

主要配置在 `config.json`，Web 界面「控制设置 / 温控曲线」页可直接修改并立即生效。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `web.host` / `web.port` | `127.0.0.1` / `8788` | 监听地址与端口 |
| `web.token` | 空 | 访问令牌；绑定 `0.0.0.0` 时与 `WEB_NO_AUTH=1` 二选一 |
| `interval_sec` | `10` | 采集间隔（秒，最小 2） |
| `control.backend` | `auto` | `auto` / `pwm` / `dsm_mode` / `monitor_only` |
| `control.source` | `max` | 控制温度来源：`max`（综合最高）/ `cpu` / `disk` |
| `control.pwm_paths` | `[]` | 手动指定 PWM 文件路径，留空则自动探测 |
| `control.pwm_min` / `pwm_max` | `40` / `255` | PWM 占空比映射范围 |
| `control.pwm_set_enable` | `false` | 写 PWM 前将指定通道 `pwm*_enable` 设为 1（手动模式），并校验读回值 |
| `control.curve` | `35→20, 50→35, 65→50, 80→100` | 温度(℃) → 风扇(%) 折线控制点 |
| `control.hysteresis_c` | `2.0` | 迟滞温度，防止频繁调速 |
| `control.min_hold_sec` | `30` | 最小切换间隔；达到曲线最高温度时忽略 |
| `control.dsm_mode_command` | 空 | 自定义档位切换命令模板，用 `{mode}` 占位 |
| `control.allow_system_conf_edit` | `false` | 是否允许改写 `/etc/synoinfo.conf` |
| `alerts.*_warn_c` / `*_crit_c` | CPU `70/85`，硬盘 `45/55` | 告警阈值 |

Docker 环境变量可覆盖上述常用项：`WEB_HOST`、`WEB_PORT`、`WEB_TOKEN`、`WEB_NO_AUTH`、`INTERVAL_SEC`、`CONTROL_BACKEND`、`CONTROL_SOURCE`、`PWM_PATHS`（逗号分隔）、`PWM_SET_ENABLE`、`SYNOINFO`、`SYNO_COLLECTOR`、`HWMON_ROOT`、`RPM_JSON`。其中 `WEB_TOKEN` 仅内存生效，不写回 `config.json`；`WEB_NO_AUTH=1` 时清空 token 并关闭鉴权。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 最新状态、历史、控制状态、配置、日志 |
| GET | `/api/probe`（`?refresh=1` 重新探测） | 硬件探测报告 |
| GET / POST | `/api/config` | 读取 / 合并更新配置 |
| POST | `/api/fan` | `{"mode":"manual","pct":50}` 或 `{"mode":"auto"}` |
| POST | `/api/refresh` | 立即采集一次 |

启用 token 时请求需带 `Authorization: Bearer <token>` 或 `?token=<token>`。

## 界面预览

- 在线预览（GitHub Pages，纯静态模拟数据，不连接 NAS、无真实控制能力）：[https://cyy870618.github.io/syno-fan-monitor/preview-demo.html](https://cyy870618.github.io/syno-fan-monitor/preview-demo.html)
- Logo 多尺寸预览：[https://cyy870618.github.io/syno-fan-monitor/assets/logo-preview.html](https://cyy870618.github.io/syno-fan-monitor/assets/logo-preview.html)
- 本地仓库文件：`preview-demo.html`、`assets/logo-preview.html`

真实部署后的服务地址为 `http://<NAS_IP>:8788`，属于局域网控制接口，请勿写入公开仓库或分享给他人；建议启用 `WEB_TOKEN` 鉴权。

## 文件结构

```
app.py                 守护主程序、Web API 与静态服务
probe.py               只读硬件能力探测
collector.py           温度与风扇 RPM 采集
fanctl.py              温控曲线与 PWM / DSM 后端
config.json            默认配置
static/index.html      Web 仪表盘
static/favicon.svg     浏览器标签图标
assets/                logo 与多尺寸预览页
preview-demo.html      模拟数据预览页
Dockerfile / docker-compose.yml / .dockerignore
install.sh / start.sh  原生部署与启停脚本
```

## 安全建议

- 仅在内网使用，不要做公网端口映射；如需外网访问，优先用 SSH 隧道或 VPN。
- 局域网访问务必设置强 `WEB_TOKEN`。
- 写 PWM 或修改系统配置前，先查看「硬件探测」页确认机型支持，并做好系统配置备份（修改 `/etc/synoinfo.conf` 时程序会自动在 `data/` 留备份）。
