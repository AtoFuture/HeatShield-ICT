# HeatShield —— 高温户外作业避晒排程与协同导航系统

> **第十一届华为 ICT 大赛中国创新赛 / 赛题 1：基于华为云产品打造 AI 创新应用**  
> *Urban Microclimate-Aware Scheduling, Pareto Shade Navigation & Field Relief System for Outdoor Workers*

![HeatShield System Architecture](04-验收证据/system-architecture-1440.png)

## 一、项目简介

**HeatShield** 面向盛夏高温下市政环卫、城管网格与电力巡线等户外劳动者，打通**“街道级微气候感知 → 时空错峰与多人公平协同排班 → 帕累托林荫走廊导航 → 现场高温求助秒级重排”**全业务闭环：

- **合规多因子城市形态热暴露引擎（RHES）**：融合 `20m/50m` 双尺度树冠覆盖、50m 建筑围合度与逐 15 分钟太阳高度角，在杭州下沙 **18,622 段原始道路**（`23,515` 条双向图边、`1,298.3 km`、50 个连通分量，演示任务点取自最大连通分量）上拉开高树冠（`45.9`）vs 开阔干道（`80.5`）的微气候梯度，并实现跨 15 分钟时间桶分段精确积分（`RHES 分钟`）。
- **ALT 地标加速时变 A\* 与 Min-Max 公平协同排班（VRPTW）**：6 站 4 方案求解耗时从 `11.208s` 压降至冷启动 `2.736s`、热缓存 `0.557s`（提速 **4~20 倍**）；单人错峰暴露降幅 **`−5.11% ~ −6.53%`**；双人 6 站综合方案团队总暴露降幅 **`−9.14%`**（低热 `−10.80%`）、最高个人热负荷降 **`−20.12%`**、队员间负荷不均衡度从 **`28.5%` 压降至 `0.9%`**，预计提早 **`5.5 分钟`** 完工；双人 10 站总暴露降 **`−12.34%`**；单段 10 号大街至 4 号大街公开路网模型对照多走约 `261 m`、累计暴露直降 **`−12.28%`**。
- **同源蒸馏时空混合 RAG 引擎**：确定性编译 `115` 个时空知识切片（对齐国家防暑法规与疾控指导的政策 8 条 + 参考补给点 8 条 + 具名道路画像 95 条 + 排班范式 4 条），融合 SQLite FTS5 BM25 + Haversine 球面空间过滤 + 64 维语义向量 RRF 融合；高温求助场景优先按地理距离推荐参考补给点（逐站开放状态由主管确认），主管端先完成减员重排再核销告警。
- **全端交付（Web 座舱 + React Native 原生 App）**：提供 Ant Design 5.x 主管调度台、Web 作业端及独立重写的 **React Native 原生移动 App（已产出 73MB 独立安卓安装包 `07-移动端App/HeatShield-v1.0.0-android.apk`）**，集成离线中文语音播报、触觉震动与烈日强光模式。
- **华为云码道（CodeArts）+ Skills 实网开通与 ECS 应用侧接入闭环**：内置 `heatshield.huawei_cloud.provision_and_verify` 标准 Skill（`v1.3.0`，纯标准库实现 `OBS HMAC-SHA1` 与 `APIGW SDK-HMAC-SHA256` 双签名，支持只读 `--plan` 预检、防重复下单与 ECS 同 VPC 网络复用）。已由华为云码道智能体实网调用并在 `cn-north-4b` 创建 **DCS for Redis 6.0** 实例（`heatshield-route-redis`，`redis.single.au1.tiny.128`，**42.16 秒**就绪至 `RUNNING`，复用 ECS `ecs-5c04` 同 VPC/子网，脱敏回执见 `04-验收证据/cloud-redis-provision-receipt.json`），且已在同 VPC 的 `ecs-5c04` 容器内完成 HeatShield `/api/routes/options` 接入 DCS Redis 实测验证（纯标准库 `heatshield_v1/route_cache.py` 首次写入 `249.1 ms`，二次命中缓存降至 **`47.0 ms`（5.3 倍提速）**，`0` 错误且响应 SHA-256 完全一致，脱敏回执见 `04-验收证据/cloud-ecs-redis-app-receipt.json`）；结合 **CodeArts Deploy 42 秒容器部署至 ECS**（`04-验收证据/e9-cloud-business-summary.json`）、OBS/SWR 幂等开通、RDS 严格核验与 4 阶段 CI/CD 流水线（`codearts-pipeline.yaml`），未配置云端 Redis 时自动无损回退本地内存缓存。

---

## 二、目录结构

```text
HeatShield-Team-Handoff-20261107-MD/
├── LICENSE                                         # MIT 开源许可证与开放数据署名说明
├── README.md                                       # 项目开源主页文档（本文件）
├── 02-本地运行/                                     # 后端引擎、Web 双端与一键启动脚本
│   ├── start-local.sh / start-local.bat            # macOS/Linux/Windows 一键启动脚本
│   └── runtime/
│       ├── app/backend/main.py                     # FastAPI 服务与 SSE 实时事件总线
│       ├── app/frontend/                           # Ant Design 5.x 主管端 & 作业端 Web
│       ├── heatshield_v1/                          # RHES / ALT 路由 / VRPTW / RAG / 华为云 Skill
│       ├── scripts/run_regression_suite.py         # 21 项全链路端到端自动化回归测试
│       ├── codearts-pipeline.yaml                  # 华为云码道 4 阶段 CI/CD 流水线
│       ├── Dockerfile & compose.yml                # 生产容器构建与编排
│       └── DATA_SOURCES.md & ATTRIBUTION.txt       # 公开数据来源、清洗流程与许可声明
├── 03-答辩素材/                                     # 作品信息收集表、答辩 PPT、演示视频与答辩参考材料
├── 04-验收证据/                                     # 架构图、双端实测截图与云端/本地验收回执 JSON
├── 06-时空混合RAG数据库架构与实施方案.md              # 时空混合 RAG 详细架构设计
└── 07-移动端App/                                    # React Native + Expo 原生移动 App 源码与 APK
    ├── HeatShield-v1.0.0-android.apk               # 73MB 安卓真机独立安装包
    └── heatshield-mobile/                          # iOS & Android 跨平台 TypeScript 源码
```

---

## 三、环境依赖与一键本地部署（复现指南）

### 1. 环境要求
- Python `3.12+`（推荐 macOS / Linux / Windows 10+）
- 可选：Docker Desktop（容器化一键运行）、Node.js `20+`（仅移动端 App 二次开发需要）

### 2. 一键启动后端与 Web 双端（无需华为云账号即可全功能复现）
> **大文件说明**：为保持 Git 仓库轻量化，杭州全城矢量底图库 `city_geometry.sqlite`（131 MB）与独立安卓安装包 `HeatShield-v1.0.0-android.apk`（73 MB）随本仓库 [GitHub Releases v1.0.0](https://github.com/AtoFuture/HeatShield-ICT/releases/tag/v1.0.0) 分发。克隆仓库后先下载底图库到指定路径即可运行：
> ```bash
> mkdir -p 02-本地运行/runtime/runtime_data/public_city
> curl -fSL https://github.com/AtoFuture/HeatShield-ICT/releases/download/v1.0.0/city_geometry.sqlite \
>   -o 02-本地运行/runtime/runtime_data/public_city/city_geometry.sqlite
> ```

```bash
# macOS / Linux
cd 02-本地运行
./start-local.sh --setup        # 首次自动创建 .venv 并通过华为云 PyPI 镜像安装精简依赖
./start-local.sh --lan          # 启动服务并自动探测局域网 IP（默认端口 18176）
```
启动后访问：
- 门户首页：`http://127.0.0.1:18176/`
- 主管调度台：`http://127.0.0.1:18176/supervisor/`
- 现场作业端：`http://127.0.0.1:18176/worker/`
- 手机扫码协同页：`http://127.0.0.1:18176/connect/`

### 3. Docker 容器化部署
```bash
cd 02-本地运行/runtime
docker compose -p heatshield-e11 up -d --build
```

### 4. 一键运行 21 项自动化端到端复现测试（验证全部量化指标）
```bash
cd 02-本地运行/runtime
HEATSHIELD_PROFILE=public_baseline_v1 ../.venv/bin/python -B scripts/e7_release_guard.py --strict-tree
HEATSHIELD_PROFILE=public_baseline_v1 ../.venv/bin/python -B scripts/preflight_check.py
HEATSHIELD_PROFILE=public_baseline_v1 ../.venv/bin/python -B scripts/run_regression_suite.py
```

### 5. 华为云码道（CodeArts）Skill 离线自检与云端开通
```bash
cd 02-本地运行/runtime
# 离线 DRY_RUN（零外网请求、零计费，自动验证 RDS/REDIS/OBS/SWR/ModelArts 签名与契约）
../.venv/bin/python -B scripts/huawei_cloud_provision.py --dry-run
```

---

## 四、科学伦理边界与开源许可

- **科学边界声明**：本项目输出的 **Relative Heat Exposure Score（RHES，0–100）** 为相对热暴露决策支持代理指标，用于同班次路线与时段的相对受热高低比选，**不等同于湿球黑球温度（WBGT）或临床中暑/法定停工医学阈值**。
- **开源许可**：项目源代码采用 **MIT License** 开源（见 [LICENSE](LICENSE)）；底层公开时空数据遵循各上游开放许可协议（见 [DATA_SOURCES.md](02-本地运行/runtime/DATA_SOURCES.md)）。
