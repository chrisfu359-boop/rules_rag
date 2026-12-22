# 丰贸电商平台

基于平台规则的电商售后与智能客服系统，覆盖订单售后、智能客服、纠纷仲裁、商家处罚与规则库维护。

系统把订单、客服会话、平台规则条款和监管处罚放在同一套后台里：买家问答和售后处理以规则条款为依据，商家客服按「缓存 → FAQ → 大模型 → 人工」四级漏斗接待，平台运营依据条款处理纠纷和申诉，管理员通过批次化流程发布和回滚规则版本。所有回答都可以追溯到具体条款，每次处罚都有明确的条款号和分值。

## 功能模块

| 角色 | 主要入口 | 核心能力 |
| --- | --- | --- |
| 买家 | `/orders`、`/rules`、`/dispute` | 订单查询与筛选、售后申请、规则问答、纠纷进度查看 |
| 商家 | `/cs`、`/service` | 客服工作台（机器人接待/转人工）、会话与 FAQ 管理、纠纷与申诉处理 |
| 平台运营 | `/platform`、`/dashboard` | 纠纷仲裁、商家处罚、申诉复核、平台数据看板 |
| 管理员 | `/rule-admin`、`/admin`、`/settings` | 规则文档上传/解析/差异对比/发布/回滚、检索探针、用户与系统配置、评测报告 |

### 核心能力

- **规则问答（RAG）**：规则意图路由 → BM25 与 BGE-M3 向量双路召回 → RRF 融合 → `bge-reranker-large` 精排 → 大模型生成与引用校验；模型不可用或引用校验不通过时自动退回模板回答。
- **智能客服四级漏斗**：Redis 精确缓存（毫秒级）→ FAQ 库 BM25（高置信直接出标准答案）→ 大模型结合知识库生成 → 人工工单兜底，每一级都有明确的命中与放弃条件。
- **平台监管**：规则匹配 → 证据与历史违规定责 → 置信度达标自动裁决 / 其余转人工仲裁 → 申诉复核；扣分项和分值严格取自条款库，不交给模型自由发挥。
- **规则版本管理**：管理员上传规则文档（Markdown / TXT / DOCX / HTML / PDF），解析后对比差异，确认发布或回滚，版本号与缓存同步失效。
- **双数据源**：`common.py` 统一数据访问，MySQL 与 SQLite 表结构一致、可自动切换；Redis 未启用时有对应降级路径。
- **权限与数据隔离**：服务端 RBAC 校验，买家只能查看本人订单，商家限定本店数据，平台运营按职责范围，管理员全局管理。

## 系统架构

```mermaid
flowchart TB
    B["浏览器前端<br/>web/ 原生 HTML / CSS / JS"] -->|HTTP + Cookie 会话| A["FastAPI 应用 app.py<br/>路由注册 · 页面托管 · 鉴权"]
    A --> API["api/ 接口层<br/>auth · orders · chat · cs · gov · admin_rules · settings"]
    API --> SVC["service/ 业务层<br/>qa 问答编排 · cs 客服漏斗 · gov 监管状态机 · faq · cache · rule_import · logistics"]
    SVC --> NLP["nlp/ 查询理解<br/>意图 / 场景 / 风险等级（规则 + 可选 BERT）"]
    SVC --> RET["retrieval/ 混合检索<br/>BM25 ∥ BGE-M3 向量 → RRF → 精排"]
    SVC --> GEN["generation/ 答案生成<br/>大模型生成 + 引用校验 / 模板回退"]
    SVC --> DATA["common.py 数据访问层<br/>MySQL ↔ SQLite 自动切换"]
    DATA --> DB[("MySQL 8 / SQLite<br/>订单 · 会话 · 规则 · 纠纷 · 处罚")]
    SVC --> CACHE[("Redis<br/>规则版本缓存 · 客服答案缓存")]
    RET --> VEC[("Milvus<br/>条款向量索引")]
    SVC --> INFRA["service/infrastructure.py<br/>本地 MySQL / Redis / Milvus 生命周期"]
```

### 规则问答链路

```mermaid
flowchart LR
    Q["用户提问"] --> AUTH["身份与订单权限校验"]
    AUTH --> ROUTE["nlp/router<br/>意图 · 场景 · 风险等级"]
    ROUTE --> BM25["BM25 词法召回"]
    ROUTE --> VEC["BGE-M3 向量召回"]
    BM25 --> RRF["RRF 融合"]
    VEC --> RRF
    RRF --> RERANK["bge-reranker-large 精排"]
    RERANK --> GEN["LLM 生成 / 模板组装"]
    GEN --> CHECK{"引用校验"}
    CHECK -->|通过| ANS["带条款引用的回答"]
    CHECK -->|不通过| TPL["模板回答"]
    ANS --> LOG["会话与 trace 落库"]
    TPL --> LOG
```

### 客服与监管链路

- **智能客服**：`service/cs.py` 按「Redis 缓存 → FAQ BM25 → 大模型 → 人工工单」逐级匹配；缓存只保存知识库直出的标准答案，转人工必须创建工单。
- **纠纷仲裁**：`service/gov.py` 维护纠纷状态机，从规则表匹配违规条款与扣分标准，结合证据完整度、金额和历史违规给出定责结果；严重违规、证据冲突或高金额场景交由人工仲裁，商家或买家可发起申诉复核。
- **规则变更**：`service/rule_import.py` 负责上传、解析、差异对比、发布与回滚；`pipeline/change_pipeline.py` 负责离线扫描和批量变更，版本信息写入规则库和缓存。

## 技术栈

| 层次 | 技术选型 |
| --- | --- |
| 后端框架 | Python 3.10 · FastAPI · Uvicorn · Pydantic |
| 数据存储 | MySQL 8（完整模式）/ SQLite（本地与测试）、Redis 缓存 |
| 向量检索 | Milvus（IVF_FLAT / IP）、BGE-M3 1024 维向量、`bge-reranker-large` 精排 |
| 词法检索 | jieba 分词 + BM25，RRF 融合 |
| 自然语言处理 | 规则意图/风险路由、可选 BERT 风险分类器、OpenAI 兼容大模型接口（DeepSeek / 通义千问 / Kimi / GLM / OpenAI / Ollama） |
| 前端 | 原生 HTML + CSS + JavaScript（零构建，静态站点由后端同源托管） |
| 部署与运维 | Docker Compose（Milvus 向量栈）、本地服务编排、启动/停止/健康检查脚本 |
| 质量保障 | 端到端测试、可靠性测试、300 题评测集与四项评测门禁、GitHub Actions CI |

## 目录结构

```text
.
├── app.py                  # FastAPI 应用入口：页面路由、健康检查、静态资源
├── run.py                  # 启动器：选择 local/full 模式、拉起依赖、就绪检查
├── common.py               # 数据访问层：MySQL / SQLite 双后端、WAL、连接管理
├── api/                    # 接口层
│   ├── auth.py             # 登录、会话、登出
│   ├── authz.py            # 角色与资源归属校验
│   ├── orders.py           # 订单查询与售后申请
│   ├── chat.py             # 规则问答接口
│   ├── cs.py               # 客服会话与工作台接口
│   ├── gov.py              # 纠纷、处罚、申诉接口
│   ├── rules.py            # 规则与条款查询
│   ├── admin.py            # 管理端统计与用户管理
│   ├── admin_rules.py      # 规则批次导入：上传/解析/差异/发布/回滚
│   ├── settings.py         # 系统与大模型配置
│   └── schema.py           # 建表、迁移、种子数据初始化
├── service/                # 业务层
│   ├── qa.py               # 问答编排：检索 → 风险路由 → 生成 → 引用校验
│   ├── cs.py               # 客服四级漏斗与人工工单
│   ├── gov.py              # 纠纷仲裁、处罚与申诉状态机
│   ├── faq.py              # FAQ 库检索与维护
│   ├── cache.py            # Redis 缓存与规则版本号
│   ├── rule_import.py      # 规则上传、解析、发布与回滚
│   ├── logistics.py        # 物流轨迹与运单信息
│   └── infrastructure.py   # 本地 MySQL / Redis / Milvus 环境准备与关闭
├── nlp/                    # 查询理解
│   ├── router.py           # 意图、场景、风险等级、时效抽取（规则）
│   └── bert_classifier.py  # 可选 BERT 风险分类器
├── retrieval/              # 检索层
│   ├── bm25.py             # BM25 词法检索
│   ├── vector_store.py     # BGE-M3 + Milvus / npz 向量检索
│   ├── hybrid.py           # RRF 混合检索与通道编排
│   └── rerank.py           # bge-reranker 精排
├── generation/             # 答案生成
│   ├── answer.py           # 模板组装、LLM 生成与引用校验
│   └── llm.py              # 多厂商 OpenAI 兼容客户端与降级
├── web/                    # 前端页面（买家/商家/运营/管理员）
├── static/                 # 静态入口页
├── pipeline/               # 数据处理与离线流水线
│   ├── clause_splitter.py  # 规则文档解析与条款切分
│   ├── build_sqlite.py     # 生成 SQLite 样例库
│   ├── build_milvus.py     # 构建 Milvus 向量索引
│   ├── build_store.py      # 构建本地向量文件
│   ├── change_pipeline.py  # 规则变更扫描、对比与发布流水线
│   ├── init_sample.py      # 新环境初始化样例库
│   └── ...                 # 数据增强、评测、训练与验证脚本
├── data/                   # 规则原文、处理结果、FAQ、评测集
│   ├── raw/                # 规则源文件
│   ├── processed/          # 条款 JSON 等处理产物
│   ├── eval/               # 300 题评测集
│   └── faq_*.json          # 常见问题与店铺话术
├── eval/                   # 回归评测与门禁
│   ├── gen_eval_set.py     # 评测集生成与完整性校验
│   ├── run_regression.py   # 回归评测执行
│   └── gate.py             # 四项指标门禁
├── tests/                  # 端到端、可靠性、权限与回归测试
├── reports/                # 评测基线与报告
├── docs/                   # 技术文档
├── tools/                  # 数据维护脚本
├── start.bat / start-full.bat / start-offline.bat
├── stop.bat / stop-data.bat / check.bat
├── docker-compose.yml      # 应用 + MySQL + Redis + Milvus 容器编排
├── compose.vector.yml      # 向量服务编排
├── requirements.txt        # 核心依赖
└── requirements-ai.txt     # 向量检索与精排依赖
```

## 快速开始

### 方式一：完整模式（MySQL + Redis + Milvus）

已配置本机环境的 Windows 主机，直接双击根目录 `start.bat`（等同于 `start-full.bat`），服务会在 [http://127.0.0.1:8000/login](http://127.0.0.1:8000/login) 就绪。完整模式包含 MySQL、Redis、Milvus 向量库、BGE 向量与精排模型，外部大模型按 `.env` 配置启用。

完整模式的前置条件、环境变量和数据服务配置见 [运行配置](docs/deployment.md)，包括：

- 在虚拟环境中安装 `requirements-ai.txt`，并设置 `BGE_M3_PATH`、`BGE_RERANKER_PATH`；
- 启动 Docker Desktop（`compose.vector.yml` 管理 Milvus 向量服务）；
- 配置 `FM_EXTENSIONS` 指向本机 MySQL 与 Redis 可执行文件目录；
- 在 `.env` 中填写大模型密钥（模板见 `.env.example`）。

常用脚本：`check.bat` 检查服务状态，`stop.bat` 停止应用，`stop-data.bat` 关闭配套数据服务。

### 方式二：离线轻量模式（SQLite + BM25）

新环境或没有容器/模型的环境，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipeline.init_sample
.\start-offline.bat
```

该模式使用 SQLite 样例库、BM25 检索和模板回答，不调用外部大模型。需要启用本地向量与大模型时，可运行 `python run.py --mode local`。

### 启动模式对照

| 入口 | 数据源 | 检索与生成 |
| --- | --- | --- |
| `start.bat` / `start-full.bat` | MySQL + Redis + Milvus | BGE-M3 向量 + 精排 + 外部大模型（按配置） |
| `start-offline.bat` | SQLite | BM25 + 模板回答，关闭外部模型 |
| `python run.py --mode local` | SQLite | BM25 + 本地向量（若有）+ 外部大模型（按配置） |

### 默认账号

| 角色 | 用户名 | 初始密码 | 主要入口 |
| --- | --- | --- | --- |
| 买家 | `lichen` | `123456` | `/orders` |
| 商家 | `fengxia` | `123456` | `/cs` |
| 平台运营 | `ops` | `Ops@12345` | `/platform` |
| 管理员 | `admin` | `Admin@12345` | `/rule-admin` |

样例订单为合成数据。以上账号仅供隔离的本地环境使用，请勿将样例库直接暴露到公网。

## 配置说明

- 环境变量模板见 [`.env.example`](.env.example)，支持 `LLM_PROVIDER` 预设厂商或任意 OpenAI 兼容接口（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`）。
- 未配置任何模型密钥时，服务仍可运行，问答自动使用模板回答。
- `APP_ENV` 控制路由开放范围：`production` / `development` 仅开放正式路由；`demo` / `test` 才开放旧版演示路由，且只能用于隔离数据。
- 运行库、密钥、向量索引、模型权重和日志均留在本机，不进入版本库；`.env`、`.jwt_secret`、`.fm_state/`、`data/*.db` 已加入 `.gitignore`。

## 测试与评测

核心依赖安装完成并初始化样例库后，可运行端到端测试与评测（PowerShell）：

```powershell
$env:LLM = "off"
$env:FM_OFFLINE = "1"
$env:REDIS_MODE = "off"
$env:RERANK = "off"
$env:VECTOR_BACKEND = "npz"
python -m pipeline.init_sample

python tests/cs_e2e.py          # 智能客服四级漏斗：44 项
python tests/gov_e2e.py         # 平台监管仲裁与申诉：64 项
python tests/board_e2e.py       # 三板块知识域隔离：55 项
python tests/v8_e2e.py          # 店铺隔离与订单明细：48 项
python tests/authz_e2e.py       # 权限与越权校验
python tests/reliability_smoke.py  # 超时、限流、事务回滚与幂等

python eval/gen_eval_set.py --check
python eval/run_regression.py
python eval/gate.py
```

评测集包含 300 条分层题目（`data/eval/eval_300.csv`），`eval/gate.py` 对照 `reports/baseline.json` 校验四项指标：条款引用准确率、时效正确率（端到端）、时效一致性、高风险漏答率。无向量/精排环境自动退回 BM25，评测结果与基线在同一环境签名下比较。

CI 配置见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)：四套端到端测试 + 评测回归与门禁。更多说明见 [测试与评测](docs/evaluation.md)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [系统架构](docs/architecture.md) | 请求流转、分层职责与模块边界 |
| [业务流程](docs/workflows.md) | 售后、客服、纠纷、规则更新四类场景 |
| [接口与权限](docs/api.md) | 主要接口、错误码与角色权限 |
| [数据与版本](docs/database.md) | 数据表职责、规则版本与库间差异 |
| [运行配置](docs/deployment.md) | 完整模式前置条件、启动方式与运维脚本 |
| [测试与评测](docs/evaluation.md) | 测试命令、评测集与门禁解读 |
