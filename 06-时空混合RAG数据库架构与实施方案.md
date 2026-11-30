# HeatShield 时空混合 RAG 数据库架构与实施方案

> 版本：`v1.0`（2026-11-19 锁定版）  
> 适用范围：HeatShield 城市道路高温热暴露感知排程与避晒导航系统（主管调度台 `/supervisor/` + 现场作业端 `/worker/` + 后端 `/api/rag/*`）

---

## 一、设计目标与核心定位

HeatShield 现有的运筹与路由引擎（时变 A* + OR-Tools Min-Max VRPTW）解决了**“数值怎么算”**的问题，但在实际环卫调度、防暑合规审查与一线工人户外作业中，还需要解决**“为什么这么排合规、每条路微气候特征是什么、沿途哪里有防暑药和空调驿站、突发高温不适如何按规程处置”**等非结构化与半结构化知识检索问题。

为此，系统构建 **「四库合一」时空混合 RAG 数据库（Spatio-Temporal Hybrid RAG）**，将现有的 18,622 段道路空间形态数据、逐小时气象重分析数据与防暑法规、城管爱心驿站台账深度融合。

---

## 二、「四库合一」RAG 数据库表结构与数据来源

数据库文件落盘于 `02-本地运行/runtime/runtime_data/rag_knowledge.sqlite`，由构建脚本 `scripts/build_rag_database.py` 从底层真实权威数据确定性编译生成，确保 **100% 离线可用、零幻觉、与排班引擎数据同源**。

### 1. 四大知识分库（Collections）

| 分库标识 (`collection`) | 分库名称 | 核心数据内容与构建方式 | 绑定的时空/业务元数据 (`metadata`) |
| :--- | :--- | :--- | :--- |
| **`policy`** | **法规与防暑标准库** | 《防暑降温措施管理办法》（安监总安健〔2012〕89号）、《浙江省高温天气劳动保护办法》（浙政令〔2015〕334号）、《杭州市环卫作业高温错峰操作规程》、户外劳动者分级补水与热射病现场急救规程 | `temp_min_c`、`temp_max_c`、`citation`（精确法条号）、`work_mode`、`severity` |
| **`station`** | **城管爱心驿站服务库** | 杭州钱塘区（下沙片区）重点巡检走廊沿线城管爱心驿站与环卫休整点详细档案（开放时段、饮水机、空调、藿香正气水/冰袋等防暑物资、与最近路网节点吸附距离） | `station_id`、`lon`、`lat`、`road_id`、`road_name`、`open_hours`、`services[]` |
| **`road_profile`** | **道路热环境画像与巡检台账库** | 基于 `hdu_road_static_features.parquet`（18,622 段道路）与 `weather_hourly.parquet` 自动进行 **Table-to-Text 知识蒸馏**：汇总每条具名道路的分段数、总长、20m/50m 树冠覆盖率、50m 建筑密度、13:00 正午峰值 RHES 与 17:00 傍晚 RHES 差值、微气候分级及推荐巡检时段 | `road_id`、`road_name`、`lon`、`lat`、`tree_cover`、`peak_rhes`、`afternoon_rhes`、`microclimate_class` |
| **`dispatch_case`** | **历史排班与应急案例库** | 单人午间错峰排班范式、双人/三人 Min-Max 热负荷均衡协同范式、中途动态插单（Rolling-Horizon）处置规程、单段帕累托低热林荫导航范式及突发减员应急预案 | `alert_level`、`worker_count`、`exposure_saving_pct`、`recommended_roads[]` |

### 2. SQLite 物理表结构

1. **`rag_chunks`（主知识切片表）**
   - `chunk_id TEXT PRIMARY KEY`：唯一切片标识（如 `POL-001`、`STN-002`、`RD-84a8496c`、`CASE-001`）
   - `collection TEXT NOT NULL`：所属分库（`policy` / `station` / `road_profile` / `dispatch_case`）
   - `title TEXT NOT NULL`：切片标准标题
   - `content TEXT NOT NULL`：结构化蒸馏后的自然语言知识正文
   - `citation TEXT NOT NULL`：强制溯源出处（文号、台账编号或道路空间特征 ID）
   - `road_id TEXT`、`road_name TEXT`：关联道路 ID 与标准中文路名
   - `lon REAL`、`lat REAL`：WGS-84 空间坐标（用于空间缓冲区检索）
   - `tree_cover REAL`、`peak_rhes REAL`：20m 树冠覆盖率与正午峰值 RHES
   - `temp_min_c REAL`、`temp_max_c REAL`：适用温度区间（°C）
   - `tags_json TEXT`、`metadata_json TEXT`：扩展业务属性 JSON
   - `embedding_blob BLOB NOT NULL`：L2 归一化的 64 维领域语义稠密向量（`float32` 二进制存储）
2. **`rag_chunks_fts`（SQLite FTS5 全文检索引擎虚拟表）**
   - 对 `title`、`content`、`road_name`、`citation`、`tags_json` 建立中文字符级与词级 N-Gram 倒排索引，支持毫秒级 BM25 精确匹配。
3. **`rag_meta`（数据库元信息与数据血缘表）**
   - 记录构建时间、各分库切片数、向量维度、底层静态道路与气象 Parquet 文件 SHA-256 指纹。

---

## 三、三路混合检索与 RRF 重排算法（Hybrid Retrieval + RRF）

检索管线 `SpatialHybridRagEngine`（`heatshield_v1/rag_engine.py`）采用 **三路并行召回 + 倒数秩融合（Reciprocal Rank Fusion, RRF）**：

1. **第 1 路：时空与气象条件预过滤及距离排序（Spatial & Meteorological Filter）**
   - 若传入坐标 `(lon, lat)` 与半径 `radius_m`（或当前排班任务涉及的道路集合 `active_road_names`），计算球面距离 $d_{\text{geo}}$，对走廊范围内的道路画像与爱心驿站赋予空间邻近度秩 $\text{rank}_{\text{spatial}}$。
   - 若传入当前环境温度 $T$（如 `32.3°C` 或 `36.0°C`），优先提权温度区间覆盖 $T$ 的防暑法规切片。
2. **第 2 路：稀疏关键词精确检索（SQLite FTS5 / BM25 Lexical Search）**
   - 提取查询中的路名（如 `4号大街`、`学林街`）、法规关键词（`35℃`、`37℃`、`停工`、`轮休`）、设施服务词（`藿香正气水`、`空调`、`饮水`），计算 BM25 得分并产出词法秩 $\text{rank}_{\text{bm25}}$。
3. **第 3 路：稠密语义向量余弦检索（Dense Vector Cosine Similarity）**
   - 将查询语句编码为 64 维 L2 归一化语义向量 $\mathbf{q}$，与库中切片矩阵 $\mathbf{M}$ 进行矩阵内积 $\mathbf{s}_{\text{vec}} = \mathbf{M}\mathbf{q}$，产出向量语义秩 $\text{rank}_{\text{vec}}$。
4. **RRF 倒数秩融合重排（Reciprocal Rank Fusion）**
   - 综合得分计算公式：
     $$\text{Score}_{\text{RRF}}(d) = \frac{w_{\text{vec}}}{k + \text{rank}_{\text{vec}}(d)} + \frac{w_{\text{bm25}}}{k + \text{rank}_{\text{bm25}}(d)} + \frac{w_{\text{spatial}}}{k + \text{rank}_{\text{spatial}}(d)}$$
   - 取 Top-$K$ 切片，生成带严格角标引用（`[1]`、`[2]`、`[3]`）的结构化回答，同时提取出可一键执行的**推荐道路动作（一键加入今日巡检任务单）**与**沿途驿站坐标**。

---

## 四、后端 API 接口契约

1. **`GET /api/rag/stats`**
   - 返回 RAG 知识库总切片数、4 大分库切片统计、检索引擎模式（`SQLite-FTS5 + Spatial-Filter + Dense-64d-RRF`）与数据血缘摘要。
2. **`POST /api/rag/query`**
   - 请求体：`{ "query": "...", "collections": ["policy", "station", "road_profile", "dispatch_case"], "temperature_c": 32.3, "active_road_names": [...], "lon": 120.357, "lat": 30.308, "top_k": 5 }`
   - 响应体：包含带角标 `[1][2]` 的结构化解答 `answer`、命中的 Top-$K$ 知识切片明细 `chunks`（含 `rrf_score`、`vector_score`、`bm25_score`、`citation`、`collection_label`）以及可一键加入任务清单的 `recommended_roads`。
3. **`POST /api/rag/schedule-brief`**
   - 请求体：传入当前排班任务道路列表、班组人数、当前温度与所选排班策略。
   - 响应体：自动检索匹配的防暑法规条款 + 选中道路的林荫/曝晒画像 + 沿途最近爱心驿站，生成带角标引用的《RAG 排班合规依据与防暑简报》。

---

## 五、前端双端落地场景

1. **主管调度台 `/supervisor/`（任务调度页）**
   - **「RAG 时空知识库检索与智能辅助建单」面板**：支持自由输入提问或点击 4 个典型业务问题胶囊，展示带 `[1][2]` 引用角标的解答与命中的原始知识切片卡片，并支持点击 **「＋ 将推荐道路加入任务清单」** 直接从 0 建单。
   - **「03 确认下发 · RAG 合规与微气候排班依据」**：生成排班方案后，自动调用 `/api/rag/schedule-brief` 展示本次排班为什么先巡林荫路、后巡曝晒路的法规与道路微气候依据及沿途纳凉驿站。
2. **现场作业端 `/worker/`（今日作业 / 路线地图）**
   - **「防暑与沿途驿站 RAG 速查」卡片**：一线工人可一键查询当前任务路段周边的爱心驿站（饮水、空调、防暑药品）及高温补水急救指引。
