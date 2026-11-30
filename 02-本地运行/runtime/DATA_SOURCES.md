# 数据来源、版本与许可 / Data sources, versions and licences

本文件说明当前下沙演示场景、既有 RHES 模型及相关气象研究实际依赖的数据。
各项分别记录名称、版本、来源、本地取得时间、用途、许可与署名。下列
`原始数据/` 路径是既有来源记录，不表示全部原始文件都保存在本工作树。

> 当前依赖分别适用 CC-BY、ODbL、LP DAAC 开放数据政策，以及 CNBH 既有学术
> 用途记录；Open-Meteo 的数据许可与 API 服务条款还须区分。公开可访问不等于
> 许可条件相同；已有明确开放许可的数据按其条件使用，不统一列为待人工审批。

**关于早期原始数据的"取得时间"**：项目没有保留早期下载日志。下表里的时间是**本地文件系统的
mtime**（即文件落到磁盘的时间，UTC+8），另有一处佐证是 Overture CLI 自己写的
`.state` 文件里的 `last_run`。这是可得的最好记录，不是一份下载凭据——如果
需要严格的时间戳，请以各平台的下载记录为准。

---

## 本轮下沙环卫巡检场景与依赖范围（2026-11-05）

`demo/supervisor_scenarios/xiasha_sanitation_evening_v1.json` 由
`scripts/e6_build_xiasha_scene.py` 从当前 `runtime_data/roads_segments.geojson`
和 `RoadGraph` 生成。任务是**道路环境巡检与记录的场景输入，不是真实工单**；
道路位置真实，并不意味着在这些位置实际发生了问题或存在正式派工。

- 固定 WGS84 bbox 为 `[120.36, 30.29, 120.39, 30.315]`，分为 2 行 × 3 列；
  六锚点是经度 `120.365 / 120.375 / 120.385` 与纬度
  `30.29625 / 30.30875` 的组合，按南至北、每行西至东处理。
- 每锚点按投影几何距离选最近的未使用普通路段，仅接受
  `footway / service / residential / tertiary / unclassified`，要求原始
  `access_denied / is_bridge / is_tunnel` 明确为 false；然后选该路段上最近的
  未使用最大连通分量节点。输出保留原始几何、road_id、坐标转换、吸附误差、
  来源资产及生成脚本 SHA256。**不读取天气、RHES、模型、暴露、旧任务或路线收益选点**。
- 六任务各 20 分钟、优先级 1，允许窗口统一为本地 **17:00–23:30**，班次相同。
  场景的 `latest_finish` 声明完工时限，迟到仍须按计算结果报告。
  工种、服务时长、窗口均为演示假设。模板日期 `2026-11-05` 与天气身份分开；
  派生今日场景仅改日期时，不能把历史天气、旧预报或历史云研究输出改称今日实测。
- 假定集结点由固定中心 `[120.375, 30.3025]` 吸附到最大连通分量最近节点，
  不是已核实的真实基地。`end_location=null`，为**开放式行程，结束于最后一项，
  不要求返回集结点**。
- `break_constraints.include_rest=false`。
  [杭州 263 座城管驿站公开名单](https://hznews.hangzhou.com.cn/chengshi/content/2025-07/09/content_9035229.htm)
  只作设施出处参考，未导入设施点位。2025 年统一发布的 07:00–18:00 不是逐站
  开放核实，也不能证明晚班可用；坐标及当前开放状态未知，不加入自动休息。

坐标为道路几何经建图投影及 0.1 米节点舍入得到的位置。普通道路类别、
`access_denied=false` 和最大连通分量只说明本模型的几何条件，**不证明合法步行
权限、现场安全或当前通行状态**；当前图仍保留受限路段并按双向几何建图，路线
仅供规划辅助。新场景的几何筛选也不消除既有热环境特征和模型的上游依赖。

本轮沿用的热环境输入包括 `runtime_data/hdu_road_static_features.parquet`、
`models/model_metadata.json` 所列的 **47 维特征集合**、
`artifacts/v1/modifier_predictions.parquet` 及历史逐小时气象。47 维集合中的
建筑高度与相应代理特征依赖 CNBH；并非 47 项全部来自 CNBH。几何场景生成不
使用这些热项，但运行既有 RHES 时仍需保留第 1–5 节的来源和用途边界。
这份说明不构成新的数据上传、云部署或生产模型准入记录。

---

## 1. ERA5-Land 逐小时气象 / ERA5-Land hourly meteorology

| 项 | 内容 |
|---|---|
| 数据集 | ERA5-Land hourly data from 1950 to present |
| 版本 | `expver=0005`；本地文件为 CDS 打包的 NetCDF |
| 本地文件 | `原始数据/d27555615a31605f63eda81c0aa116.nc`（286,162 B） |
| 取得时间 | 2026-09-16 13:27（本地 mtime） |
| 内容 | 648 个逐小时时次，**2026-07-05 00:00 – 2026-07-31 23:00 UTC**；0.1° ≈ 11 km，研究区落在 3×4 个网格单元内 |
| 变量 | `t2m` `d2m` `u10` `v10` `ssrd` `strd` `skt` `sp` `tp`（共 9 个） |
| 用途 | 全部 `macro_*` 前缀的列（中尺度背景天气）。**它是 11 km 网格箱均值，在城市内部不提供任何空间差异**——任何"某条街比另一条街热"的结论都不可能来自它 |
| 许可证 | **CC-BY 4.0**（Copernicus C3S/CAMS 协议下 CC-BY 单独适用） |
| 要求的署名 | 见下方"署名文本"第 1 条。**必须**同时引用 CDS 目录条目 |
| 来源 | https://cds.climate.copernicus.eu/ · DOI: 10.24381/cds.e2161bac |
| 重新下载 | 需要 CDS 账号（免费注册）。**运行时包不需要重新下载**，逐小时气象已随包提供 |

[CDS 官方目录](https://cds.climate.copernicus.eu/datasets/reanalysis-era5-land)
将其定义为再分析并列出 CC-BY 许可。冻结时序用于历史环境回放，不是当时实际
发布的预报，也不因把任务日期改成今天而变为当前观测。ERA5-Land 与第 6 节的
ERA5 研究数据应分别记录，不能混用来源和时间覆盖。

---

## 2. NASA ECOSTRESS 地表温度 / ECOSTRESS land surface temperature

| 项 | 内容 |
|---|---|
| 数据集 | ECOSTRESS Level 2 Tiled Land Surface Temperature and Emissivity（L2T LSTE），产品号 `ECO_L2T_LSTE_003`，即 **ECOv003** |
| 版本 | Collection 003 |
| 本地文件 | `原始数据/ECO_L2T_LSTE_003-20260916_093724/`，**1 577 个文件 / 4.58 GB** |
| 取得时间 | 2026-09-16 17:57（本地 mtime） |
| 内容 | 瓦片 51RTP，48 景，**2026-01-02 – 2026-09-04**；其中 **25 景在研究区内有有效像元**，最终 **15 景可用**（昼 6 / 夜 9） |
| 用途 | 既有空间热修正模型的日/夜场景相对异常目标 `day_target_robust_z` / `night_target_anomaly_c`。**基础观测是热红外卫星反演的地表皮层温度（70 m、过境瞬时），不是气温，不是 WBGT，不是逐小时的** |
| 许可依据 | 本项目使用的 LP DAAC ECOSTRESS 公开产品沿用其开放数据及引用政策，允许复用、出售和再分发；仍保留具体产品/粒度的说明和质量标记。不把这一依据泛化到所有 NASA 代管的第三方材料 |
| 要求的署名 | LP DAAC **请求**（非法律强制）在发表时引用数据集与 DAAC。见"署名文本"第 2 条 |
| 来源 | https://lpdaac.usgs.gov/ · 经 AppEEARS 或 LP DAAC 检索下载 |
| 重新下载 | 需要 NASA Earthdata 账号（免费注册）。**运行时包不需要重新下载**，模型输出已随包提供 |

**三条必须随数据一起保留的限定**（详见 `reports/ecostress_audit.md`）：

1. 瓦片内有文件 ≠ 数据覆盖研究区。48 景里只有 25 景在研究区内有有效像元。
2. 云下的 LST **不是无值，是云顶温度**（实测最低比晴空低 48.2 K），因此 `cloud`
   波段是必需项，另加了一道 [−40 °C, +80 °C] 的物理合理性窗口。
3. 与 ERA5-Land 窗口（2026-07-05 – 2026-08-01）按时间戳有 5 景重叠，但**这 5 景
   全部不可用**——**可用交集为空**。因此不存在"同时有地表温度和气象的逐小时配对"，
   空间修正只能按既有场景相对目标解释，不能称为逐小时绝对气温预测。

许可与引用依据见 [NASA / LP DAAC 数据使用与引用指引](https://www.earthdata.nasa.gov/engage/open-data-services-software-policies/data-use-guidance)
及具体产品记录；原产品号、版本与质量筛选记录随派生结果保留。

---

## 3. ESA WorldCover 土地覆盖 / ESA WorldCover land cover

| 项 | 内容 |
|---|---|
| 数据集 | ESA WorldCover 10 m 2021 v200 |
| 版本 | **V2.0.0**，`product_version = V2.0.0`，`algorithm_version = V2.0.0`，`time_start = 2021-01-01` |
| 本地文件 | `原始数据/ESA_WorldCover_10m_2021_v200_N30E120_Map.tif`（93,443,932 B） |
| 取得时间 | 2026-09-16 13:20（本地 mtime） |
| 内容 | 瓦片 N30E120，EPSG:4326，10 m，uint8，nodata 0，11 个类别 |
| 用途 | 10/20/50 m 缓冲区内的地类**像素占比**（`tree_cover_ratio_*` 等）。**是二维地类占比，不含树高、冠幅、郁闭度，不是"阴影"、不是三维植被体积** |
| 许可证 | **CC-BY 4.0** — https://creativecommons.org/licenses/by/4.0/ （许可证字段写在 GeoTIFF 自己的标签里，不是外部约定） |
| 要求的署名 | 见"署名文本"第 3 条。这一条是**文件自带的 `copyright` 标签**，逐字引用 |
| 来源 | https://esa-worldcover.org |
| 重新下载 | 无需账号。**运行时包不需要重新下载**，派生特征已随包提供 |

[WorldCover 官方许可与引用说明](https://esa-worldcover.org/en/data-access)
确认 CC BY 4.0，并要求数据集引用和地图署名。当前依赖仍是 2021 v200，不以
其他年份产品的许可/质量记录替换；地类占比本身不提供实际遮阴、人体暴露或气温验证。

---

## 4. CNBH 中国 10 m 建筑物高度 / CNBH building height

| 项 | 内容 |
|---|---|
| 数据集 | CNBH-10 m —— "A first Chinese building height estimate at 10 m resolution"（中国 10 m 建筑高度，2020 年） |
| 版本 | 2020 年数据集；本地瓦片 `CNBH10m_X121Y31.tif` |
| 本地文件 | ⚠️ **不在 `原始数据/` 下**。X121Y31 这一份在开发机上位于项目目录之外，通过 `scripts/config.py` 的候选链解析（环境变量 `HEATSHIELD_CNBH_ALT` → `原始数据/CNBH10m_X121Y31.tif` → 项目根 → `scripts/local_paths.json`） |
| 文件属性 | EPSG:32651（UTM 51N，与研究区同带），19 496 × 22 517，float32，**无 nodata 值**，范围 E 210 590–405 550 / N 3 319 200–3 544 370 |
| ⚠️ 取得时间 | **没有记录。** 该文件既无 GeoTIFF 溯源标签（仅有 `AREA_OR_POINT=Area`），项目也没有保留下载日志。**这是五份数据里唯一一份无法追溯取得时间的** |
| 另一份瓦片 | `原始数据/CNBH10m_X119Y29.tif`（65,832,137 B，2026-09-16 13:53）**流水线实际未使用**：它是 X119Y29，EPSG:32650，**不覆盖研究区**（北界 30.03°N < 研究区 30.26°N） |
| 用途 | 建筑高度（`areawt_mean_building_height` 等）与 `height_width_proxy_*`。高宽比是**明确的实验性代理指标**，用缓冲区宽度代替街道宽度，**不是天空视域因子、不是街谷高宽比** |
| 许可记录与用途 | 既有来源记录按**学术研究用途**管理；当前实际 X121Y31 瓦片及相关派生物的商业用途依据仍待核实，不能据一般 Zenodo 默认许可认定已获商业使用权 |
| 要求的署名 | 引用原始论文：Wu, Wanben et al. (2023). *A first Chinese building height estimate at 10 m resolution (CNBH-10 m) using multi-source earth observations and machine learning.* Remote Sensing of Environment, 291, 113578 |
| 可重新下载的来源 | Zenodo（开放获取，免登录，按瓦片下载）：https://zenodo.org/records/7923866 （2023-04 更新版）；原始版 https://zenodo.org/records/7064268 · 国家青藏高原科学数据中心（需申请）：DOI 10.12009/YRDR.2024.2011.ver1.db · CAS Earth（免登录 FTP）：DOI 10.12237/casearth.68f3561c9418b437b22b4741 |
| 重新下载时要注意 | **要 X121Y31 这一块（UTM 51N）。** 工具包推荐的 X119Y29 是 UTM 50N，不覆盖研究区——这是一个已经踩过的坑，见 `README.md` |

这一依赖延伸到 47 维特征集合中的建筑高度/高度宽度代理、使用这些输入的
既有模型及空间修正预测；不附带原始栅格不等于消除了来源依赖。商业部署或
商业再分发前，应核对**实际瓦片、特征及模型/预测产物**对应的许可或作者授权，
必要时替换该层并重新生成受影响产物。当前状态只针对这条具体依赖，不扩展为
ERA5、ECOSTRESS、WorldCover、Overture 等开放数据的一律待批。

---

## 5. Overture Maps 道路与建筑 / Overture Maps roads and buildings

| 项 | 内容 |
|---|---|
| 数据集 | Overture Maps Foundation — `transportation`（type: segment）与 `buildings` 两个主题 |
| 版本 | 发布版本 **`2026-08-19.0`**（记录在 `原始数据/hdu_roads.geojson.state` 的 `last_release`） |
| 本地文件 | `原始数据/hdu_roads.geojson`（6,399,009 B，2026-09-16 13:25）、`原始数据/hdu_buildings.geojson`（9,431,746 B，2026-09-16 13:24） |
| 取得时间 | **2026-09-16T05:25:39Z**（Overture CLI 自己写在 `.state` 里的 `last_run`，这是五份数据里唯一一份由工具记录的时间戳） |
| 范围 | bbox `xmin 120.28, ymin 30.26, xmax 120.40, ymax 30.36`（WGS84），即杭州下沙研究区 |
| 用途 | 道路路段（`road_id` / `road_class` / `road_name` …）与建筑轮廓（`building_coverage_ratio_*`）。建筑覆盖率为**真实矢量多边形交集**，不是像素计数 |
| 许可证 | **ODbL v1.0**（Open Database License）——transportation 与 buildings 两个主题都是 ODbL，因为它们包含来自 OpenStreetMap 的衍生数据 |
| 要求的署名 | 见"署名文本"第 4 条 |
| 来源 | https://overturemaps.org · 署名与许可页：https://docs.overturemaps.org/attribution/ |
| 重新下载 | 用 Overture CLI 按 bbox 与 release 版本重新拉取，无需账号。**运行时包不需要重新下载**，道路几何与静态特征已随包提供 |

本轮几何场景的实际输入为 `runtime_data/roads_segments.geojson`，SHA256
`ea6a9d447cc3327c9736920fcfb12518587ccd805d1d24dd28836eac8b9c062b`；
它是既有公开道路的切分/建图输入，不是本轮新下载。Transportation 的上游
归属还包括 TomTom，按 [Overture 官方署名页](https://docs.overturemaps.org/attribution/)
保留对应 notice；Buildings 的上游 notice 按其自身来源保留。

**关于文件名里的 `hdu_` 前缀**：它只是本地文件的命名前缀（取自研究区所在的
机构缩写），**不表示数据来自该机构**。数据的实际来源是上表的 Overture Maps。
`*.state` 文件是 Overture CLI 的下载状态 JSON，是元数据，不是数据本身。

**隧道要注意**：`is_tunnel` 为真的路段仍然被匹配到了**其上方的**地面地类与建筑，
它们的环境特征在物理上不成立。这一条写在数据字典里，也必须留在任何下游使用中。

---

## 6. Open-Meteo 气象接口与 ERA5 六小时研究

当前逐小时预报适配器与独立气温研究都使用 Open-Meteo 提供的数据，但两者的
时间身份与模型用途不同，不能合并成一条“在线 AI 预测”来源。

| 当前依赖 | 来源、用途与边界 |
|---|---|
| 逐小时预报适配器 | `heatshield_v1/weather_provider.py` 的 Open-Meteo forecast provider；只有成功获取且有效时间覆盖计划的快照才称预报。保留获取时间、有效时间、版本及缓存/失败状态，历史缓存不能重新标为当前实测 |
| ERA5 六小时气温研究 | `evidence/e6_20261021/weather_input_manifest.json` 记录 Open-Meteo / Copernicus ERA5，三个粗网格、2024-05-01 至 2025-09-30；输入 SHA256 `af50baa10728bc16c55e273a8852dcf2eda301cc43e24fa47dc7796cc82d165e`。目标是六小时后的再分析两米气温，不是街道实测 |
| 研究模型及历史云证据 | 独立模型以 `RESEARCH_SHADOW_ONLY` / `production_enabled=false` 管理；已有历史 ModelArts 推理是 ERA5 再分析回放，未替换产品天气源，也不证明前瞻气温或道路风险有效性 |

标准化字段单位为气温 **°C**、相对湿度 **%**、风速 **m/s**、短波辐射 **W/m²**，
时间以带时区的 UTC 保存，界面/工作窗口使用 Asia/Shanghai。研究的数据划分、
重复训练和泛化限制见 `research/e6_weather/README.md`；再分析可能包含预测时点
之后的信息，回报实验不能称为当时可获得预报的验证。

[Open-Meteo 数据许可](https://open-meteo.com/en/licence)采用 CC BY 4.0，保留
Open-Meteo 与 Copernicus 来源署名并说明归一化、筛选及特征派生。
[免费 API 服务条款](https://open-meteo.com/en/terms)另限非商业用途；本项目现有
获取记录用途为非商业教育研究。商业产品/API 使用须按商业服务条款或相应
订阅处理，不能把数据的 CC BY 许可当作免费商业 API 访问权。该区别不要求对
全部公开数据重新申请授权，也不代表本轮启动了任何新云服务。

---

## 署名文本 / Required attribution statements

在任何发表、演示、派生分发中使用本项目或其数据时，请照抄对应条目。

**1. ERA5-Land（CC-BY 4.0）**

> Contains modified Copernicus Climate Change Service information [2026]. Neither
> the European Commission nor ECMWF is responsible for any use that may be made
> of the Copernicus information or data it contains.

并引用 CDS 目录条目：

> Copernicus Climate Change Service (2022): ERA5-Land hourly data from 1950 to
> present. Copernicus Climate Change Service (C3S) Climate Data Store (CDS).
> DOI: 10.24381/cds.e2161bac

**2. ECOSTRESS（LP DAAC 开放产品，保留产品说明并按请求引用）**

> ECOSTRESS L2T LSTE (ECO_L2T_LSTE.003) data were retrieved from the NASA Land
> Processes Distributed Active Archive Center (LP DAAC). Product-specific
> notices and quality information are retained; cite the data product and LP DAAC.

**3. ESA WorldCover（CC-BY 4.0）** —— 这一条逐字取自 GeoTIFF 自带的 `copyright` 标签：

> ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021)
> processed by ESA WorldCover consortium

**4. Overture Maps（ODbL v1.0）**

> © OpenStreetMap contributors, Overture Maps Foundation.
> Transportation data includes data from TomTom.
> Source: Overture Maps Foundation, overturemaps.org — release 2026-08-19.0.

ODbL 允许商业使用，并包含署名和衍生数据库的同许可共享条件。公开使用/发布
衍生数据库及相应产出时，应按 [ODbL 1.0 原文](https://opendatacommons.org/licenses/odbl/1-0/)
保留署名、提供相应的机器可读衍生库或修改内容，并遵守适用的同许可条件。
本项目的 `roads_segments.geojson` 及本轮几何选点产物须保留这条来源链。

**5. CNBH（既有学术用途记录；实际派生链的商业用途待核实）**

> Wu, Wanben et al. (2023). A first Chinese building height estimate at 10 m
> resolution (CNBH-10 m) using multi-source earth observations and machine
> learning. Remote Sensing of Environment, 291, 113578.

现有实际瓦片及派生链尚无已核实的商业用途依据。商业场景应先核对对应许可或
取得覆盖用途的授权，或替换该层及受影响产物；不以其他来源的开放许可代替。

**6. Open-Meteo / Copernicus ERA5 研究及接口数据**

> Weather data by Open-Meteo.com; contains modified Copernicus Climate Change Service information.

同时保留对应快照、数据集引用和修改说明，并按第 6 节分别适用数据许可与
API 服务条款。

---

## 运行时包里有什么、没有什么

以下是既有运行时包的记录，不能当作本轮新构建、发布或云端传输清单；实际
交付内容以相应构建输入清单为准。独立 ERA5 六小时研究的数据与模型在忽略目录
管理，不因下表的早期模型随包记录而自动纳入发布。

| | 状态 |
|---|---|
| 原始数据（约 4.7 GB） | ❌ **不随包**。按上面的具体版本、账号及许可条件定位原始来源 |
| 派生特征（`runtime_data/`，约 15 MB） | ✅ 随包，开箱可用 |
| 模型与模型输出（`models/`、`artifacts/v1/`） | ✅ 随包 |
| 逐小时气象（`runtime_data/weather_hourly.parquet`） | ✅ 随包，**不需要 CDS 账号** |
| 阴影缓存（默认演示日 24 个小时桶） | ✅ 随包 |

**运行时包首次启动不需要任何账号**（不需要 NASA Earthdata、CDS、华为云）。
只有想**重新生成**这些派生数据时，才需要按上表重新下载原始数据，走
`HeatShield_Hangzhou_v1.2_Reproducibility.zip` 里的 `python scripts/run_pipeline.py`。

---

## 一句话的边界

以上任何一份数据都**不含**街道级 WBGT 实测、不含街道真实气温、不含热风险标签，
也不存在可以用来验证它们的地面观测网。因此本项目所有输出都是
**Relative Heat Exposure Score (RHES)**——一个 0–100 的**相对**决策支持指标。
它不是 WBGT，不是医学或职业安全阈值，不是实测真值。数据来源的可信不代表
结论可以超出数据能支撑的范围。

路线与调度报告中的暴露是按行进、等待和服务时段积分的 **RHES·分钟**，
方案间降幅是该内部目标在固定输入下的差异，不是人体剂量、中暑概率或现场
健康收益。LST 空间修正、ERA5 历史回放和独立六小时气温研究都不能代替
前瞻街道观测、WBGT 或职业健康验证。
