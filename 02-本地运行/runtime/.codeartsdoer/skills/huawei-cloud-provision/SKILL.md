---
name: huawei-cloud-provision
description: 华为云码道（CodeArts）自定义 Skill（heatshield.huawei_cloud.provision_and_verify v1.3.0），基于纯标准库双签名器实现华为云 OBS、SWR、DCS（Redis 6.0）及可选 RDS（PostgreSQL）的幂等开通、实例就绪轮询、RESP2 连通性验证、脱敏回执落盘与按需释放。
---

# HeatShield 华为云资源幂等开通与连通核验 Skill

- **Skill ID**: `heatshield.huawei_cloud.provision_and_verify`
- **Version**: `1.3.0`
- **Entry Script**: `02-本地运行/runtime/scripts/huawei_cloud_provision.py`

## 安全与成本门禁

1. 默认模式为只读 `DRY_RUN`（零外网请求、零云费用），自动执行 OBS HMAC-SHA1 与 APIGW SDK-HMAC-SHA256 双签名器离线自检。
2. 所有实网资源开通和释放均必须同时显式提供 `--execute --confirm-cost`（或 `--cleanup --confirm-cost`）以及宿主环境变量中的授权 AK/SK。
3. 落盘的脱敏回执 JSON 绝不序列化 AK/SK 与实例密码，并自动脱敏 Project ID、VPC/子网 ID、实例 ID 与内网 IP。
4. `--plan` 为只读在线预检（仅 GET，无需 `--confirm-cost`）：输出真实规格/可用区、现有同名实例状态、HeatShield ECS 的 VPC/子网、将执行的创建报文预览（密码掩码）与实时单价。
5. DCS 防重复下单：按名称精确命中即核对实例 ID/状态并复用；创建请求超时、5xx 或 2xx 但无实例 ID 时，先按名称重新查询，绝不盲目重试 POST。
6. 创建 Redis 前必须能定位现有 HeatShield ECS 的 VPC/子网（或显式提供 `HUAWEICLOUD_VPC_ID`/`HUAWEICLOUD_SUBNET_ID`），否则停在 `BLOCKED_ECS_NETWORK_NOT_FOUND`；`HEATSHIELD_ALLOW_NON_ECS_NETWORK=1` 可显式绕过。

## 常用执行流程

### 1. 离线自检（零费用）
```bash
cd 02-本地运行/runtime
python3 -B scripts/huawei_cloud_provision.py --dry-run
```

### 2. 只读在线预检（仅 GET，零创建，零变更）
```bash
export HUAWEICLOUD_REGION="cn-north-4"
export HUAWEICLOUD_SDK_AK="<你的AK>"
export HUAWEICLOUD_SDK_SK="<你的SK>"
export DCS_HOURLY_PRICE_CNY="<控制台实时单价，例如 0.01>"   # 可选，用于回执记录实时价格
# 可选：若自动探测不到 project_id，可手动 export HUAWEICLOUD_PROJECT_ID="<区域项目ID>"

cd 02-本地运行/runtime
python3 -B scripts/huawei_cloud_provision.py --plan --services dcs
```

### 3. 实网幂等开通 OBS + SWR + DCS Redis（按需最小规格，约 30-60 秒）
```bash
export HUAWEICLOUD_REGION="cn-east-3"
export HUAWEICLOUD_SDK_AK="<你的AK>"
export HUAWEICLOUD_SDK_SK="<你的SK>"
export OBS_BUCKET="heatshield-ict-<唯一后缀>"
export SWR_NAMESPACE="heatshield-ict-<唯一后缀>"

cd 02-本地运行/runtime
python3 -B scripts/huawei_cloud_provision.py \
  --execute --confirm-cost \
  --services obs,swr,dcs \
  --save-receipt ../../04-验收证据/cloud-provision-receipt.json
```
如需在同一次执行中一并开通按需 RDS for PostgreSQL，可将 `--services` 调整为 `obs,swr,dcs,rds`。

### 4. 同 VPC ECS 容器内应用连通性验证（RESP2 往返读写）
```bash
export DCS_PASSWORD="<实例访问密码>"
python3 -B scripts/huawei_cloud_provision.py \
  --verify-redis-host "<DCS内网IP>" \
  --redis-port 6379 \
  --save-receipt ../../04-验收证据/cloud-redis-connectivity-receipt.json
```

### 5. 验收截图后释放按需实例（零持续计费）
```bash
python3 -B scripts/huawei_cloud_provision.py \
  --cleanup --confirm-cost \
  --services dcs,rds \
  --save-receipt ../../04-验收证据/cloud-cleanup-receipt.json
```
