# 数据分类分级工作台（M0 – M5 完整交付版）

工作台只监听 `127.0.0.1`。已全部完成 M0（工程骨架与安全红线）、M1（规则包引擎与六套预置底板）、M2（只读采集层、内存小样本抽样与字典实库对账）、M3（三级混合语义研判引擎与物理隐私闸门）、M4（复核工作台、确认版 Excel 回导、多系统 `.dcpack.zip` 合并、4 类合规交付物与离线前端）及 M5（Windows / macOS 离线一键启动包与现场红线验收）。前端全部静态资源内嵌本地，零 CDN、零外链。

## 本机试用

在 `数据分类分级系统/workbench/` 目录执行。以下示例适用于 macOS，Python 要求 3.11 或更高。

```sh
R="$HOME/.dcf-workbench"
export TMPDIR="$R/tmp" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/backend:$PWD"
export DCF_PROJECTS_DIR="$R/projects" DCF_CUSTOM_RULES_DIR="$R/rule_packs/custom"
"$R/venv/bin/python" -B -m app.main
```

打开终端打印的 `http://127.0.0.1:<port>/`。顶部导航覆盖「项目概览」「规则定制」「资产发现」「智能研判」「复核校对」「重要数据」「合并交付」。

### 首次安装

```sh
export R="$HOME/.dcf-workbench"
mkdir -p "$R/tmp"
export TMPDIR="$R/tmp" PYTHONDONTWRITEBYTECODE=1 PIP_CACHE_DIR="$R/pip-cache"
python3 -B -m venv "$R/venv"
"$R/venv/bin/python" -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
import os, shutil, subprocess, sys

with TemporaryDirectory(dir=os.environ["R"], prefix="source-") as folder:
    source = Path(folder)
    shutil.copy2("pyproject.toml", source)
    shutil.copytree("backend/app", source / "backend/app")
    shutil.copytree("rule_packs/builtin", source / "rule_packs/builtin")
    shutil.copy2("rule_packs/__init__.py", source / "rule_packs")
    shutil.copytree("templates/builtin", source / "templates/builtin")
    shutil.copy2("templates/__init__.py", source / "templates")
    subprocess.run(
        [sys.executable, "-B", "-m", "pip", "install", "--no-compile", f"{source}[dev]"],
        check=True,
    )
PY
```

## M2 资产发现与安全红线

1. **离线导入通道**：
   - **多方言 DDL 解析**：基于 `sqlglot` 支持 MySQL、PostgreSQL、Oracle、SQL Server、达梦 DM8、人大金仓建表与注释语句；语法异常的建表语句逐条隔离到异常队列（含行号与片段），不阻塞其余表入库。
   - **数据字典 Excel / CSV 列映射向导**：自动探测表头、推荐列映射并记忆同项目历史映射；支持合并单元格场景下的空表名向下沿用。
   - **只读 SQL 脚本库与 CSV 回导**：内置 7 种方言（MySQL / PG / Oracle / SQL Server / 达梦 DM8 / 人大金仓 PG 模式 / 人大金仓 Oracle 模式）纯文本只读系统视图导出 SQL（不含任何写操作与全表 `COUNT(*)`），客户运维导出 CSV 后可一键按实库权威口径回导对账。
   - **非结构化与接口纳管**：提供标准 `.xlsx` 模板导入文件目录、API 与衍生数据集，作为无字段一等资产纳入台账，不参与关系库 `dict_only` 自动排除。
2. **直连只读库扫描与 `dcf-collect` CLI**：
   - **内置纯 Python 主流驱动**：MySQL（`PyMySQL`）、PostgreSQL（`psycopg`）、Oracle 12c+ Thin（`oracledb`）、SQL Server（`python-tds`）。
   - **外置驱动目录 `drivers/`**：达梦 DM8（`dmPython`）、人大金仓（`ksycopg2`）与 Oracle 11g Instant Client 放置说明见 [drivers/README.md](drivers/README.md)。未检测到外置驱动时优雅降级返回对应方言只读导出 SQL，进程不崩溃。
   - **独立 CLI `dcf-collect`**：支持本机终端直跑与后端子进程复用（密码仅通过标准输入管道或交互提示传入，不走命令行参数、不落盘）：
     ```sh
     dcf-collect drivers --json
     dcf-collect sql --dialect dm -o readonly_dm.sql
     dcf-collect parse-ddl schema.sql --dialect auto -o parsed.json
     dcf-collect scan --db-type mysql --host 10.1.2.3 --database app --user readonly
     ```
3. **内存小样本特征抽样**：
   - 默认关闭；启用须人工二次确认。每表默认 50 行、硬上限 500 行、单表超时默认 5 秒、自动跳过 BLOB/CLOB 等大字段。
   - 仅在内存执行本地正则与校验算法（身份证 GB 11643-1999、银行卡 Luhn、统一社会信用代码 GB 32100-2015、手机号、邮箱、车牌、经纬度），仅输出 `sample_pattern_tags`（如 `cn_id_card:0.98`），单表完成即清空释放，**零落盘、零日志、不进 LLM**。
4. **字段级字典 vs 实库对账**：
   - 同一系统先后导入字典与扫描/回导实库（任意顺序）时，按 `(schema_name, table_name, column_name)` 对账，记录 `matched / mismatch / db_only / dict_only` 与双源注释/类型快照。
   - 合并口径：表结构、字段类型、行数以实库为准；实库注释为空时保留非空字典中文注释；仅存于旧字典而实库缺失的 `dict_only` 表/字段默认软排除（`excluded = 1`），支持人工取消排除并锁定留痕。

## M3 三级混合语义研判与隐私闸门

1. **物理隐私闸门与三档推理模式（`engine/llm_adapter.py`）**：
   - `PayloadSanitizer` 强制按白名单字段构造模型请求，遇到含样本字段或凭据键的脏对象直接抛出 `PrivacyViolationError` 拦截；`sample_pattern_tags` 严格校验为 `特征名:命中率`。
   - 支持 `local_ollama`（默认 `http://127.0.0.1:11434/v1`）、`remote_api`（API Key 仅存进程内存 `MemoryCredentialStore`，且强制先预览脱敏样例并校验摘要确认后才发送）及 `rules_only`（本机无模型时秒切纯规则降级）。
2. **三级串行流水线（`stage1_rules.py` → `stage2_llm.py` → `stage3_aggregate.py` → `pipeline.py`）**：
   - **Stage 1**：拼音缩写归一化 + 字段名/注释/正则/抽样特征打分 + 排除词过滤，同步覆盖无字段资产（`file|api|derived`）。
   - **Stage 2**：按表分批（超宽表每批 `<= 40` 字段并保留同表上下文）、分类树 `> 60` 时自动启用纯 Python BM25 剪枝 Top-25、严格 JSON 与规则编码校验（非法编码自动重试 1 次）、逐表事务落盘支持中断与断点续跑。
   - **Stage 3**：强制执行 `floor_rules` 底线红线、行业→国标映射（多选待核如金融 5 级默认落 `important` 并生成待核候选）、剔除 `excluded=1` 后的表级就高从严聚合与主分类生成、规模阈值与附录 G 候选触发、重要数据台账与表/字段双向真源联动（表/汇聚级仅改 `assets_tables.override_gb_level`，不污染普通单字段），全程保护 `locked_by_human=1` 不被覆写。

## M4 复核工作台、Excel 回导、多系统合并与交付物

1. **复核校对与 10% 抽检自检（`review/service.py`）**：
   - 多维筛选（系统、数据级别、分类节点、状态、置信度、人工锁定、表名/字段搜索）与毫秒级批量操作（批量确认、改类改级、打待核标记、锁定/解锁、软排除/恢复），并支持表级和衍生资产直接覆写分类分级，全程落审计日志且与 `important_data_catalog` 双向同步。
   - 内置 10% 随机抽检复核队列与交付前一致性自检（缺码、低估底线红线、待处置重要数据候选、重要数据台账口径偏差、衍生资产未定级）。
2. **业务确认版 Excel 往返同步（`review/excel_roundtrip.py`）**：
   - 导出固定 2-Sheet 确认版 `.xlsx`（`字段分类分级确认表` + `表与非结构化资产确认表`），附隐藏锚点列 `field_uid/table_uid`、数据有效性下拉校验及系统说明批注。
   - 回导前先输出结构化 Diff 预览（新增/修改/排除/非法枚举冲突拦截）；即使业务方误删隐藏 UID 列，也可自动降级按 `(系统名称, 库/Schema, 表名, 字段名)` 复合键匹配，并支持在表末追加新行入库为手工资产；应用后自动置 `locked_by_human = 1`、重算表级就高聚合与重要数据台账，写入 `import_merge_logs`。
3. **多系统分采与 `.dcpack.zip` 安全合并（`store/pack_merge.py`）**：
   - 支持按单系统打包导出 `.dcpack.zip`（含 `manifest.json`、系统全量实体快照、按系统过滤的 `journal.jsonl`、脱敏 `rule_pack.yaml` 及 SHA-256 指纹）。
   - 主项目合并前先做冲突与规则包指纹校验：指纹不一致时允许选择 `remap` 或 `keep_pending` 显式策略；已人工锁定的本地记录默认 `keep_local` 绝不静默覆写，支持按字段逐项显式切换 `take_incoming`。
4. **4 类标准化交付物与单向模板引擎（`exporters/` + `templates/builtin/`）**：
   - **数据资产分类分级清单（`.xlsx`）**：固定 3-Sheet（封面汇总 + 数据资产清单 + 分类分级说明），内置「电信行业 18 列标准版」「通用政务 23 列标准版」并支持按项目放置 `excel_template.yaml` + `.xlsx` 母版实现单向自定义导出，自动预填规则包 `security_measures`。
   - **重要数据识别目录（`.xlsx`）**：含封面汇总 + 重要数据识别目录（双口径级别、规模/精度/深度/安全影响、表级与字段级来源明细）。
   - **分级保护要求与管控清单（`.xlsx` + `.md`）**：结合底板 `protection_controls` 与各级别实际资产规模输出管理/技术落地条款。
   - **数据分类分级评估报告（`.md` + `.docx`）**：基于 Jinja2 默认 10 章模板，支持「全项目合并版」与「单系统分册版」，所有指标均来自统一口径聚合上下文，缺省人工内容自动标注 `[待人工补充：...]`，`.docx` 渲染采用可替换 `report_master.docx` 样式母版。

## M5 离线一键启动包与现场红线验收

1. **一键构建 Windows & macOS 便携离线包（`packaging/build_bundles.py`）**：
   - **Windows（主力，`win-amd64`）**：内嵌官方 Python 3.12 Embeddable + 全量预解压 `site-packages/`（及离线 `wheelhouse/`）+ 内嵌静态前端、6 套底板与内置交付模板 + `drivers/` 外置驱动目录 + `启动工作台.bat` / `采集器命令行.bat`，在干净无网 Windows 10/11 机器解压双击即可自动打开浏览器，无需安装 Python 或联网。
   - **macOS（`macos`）**：内置全量离线 `wheelhouse/` + `启动工作台.command` / `dcf-collect.sh` + `drivers/` 与文档，首次断网双击自动离线初始化 `.venv/` 并启动浏览器。
   - 在有网准备机一键打包（建议将 `--output-dir` 与 `--cache-dir` 置于同步网盘目录之外）：
     ```sh
     R="$HOME/.dcf-workbench"
     "$R/venv/bin/python" -B packaging/build_bundles.py --target all --output-dir "$R/dist" --cache-dir "$R/build-cache"
     ```
   - **GitHub Actions 自动发布 Release（`.github/workflows/release.yml`）**：推送版本标签（如 `git tag v0.1.0 && git push origin v0.1.0`）或在仓库 Actions 页面手动触发 `Build & Publish Offline Release`，即可自动运行测试与红线审计、构建并实测 Windows / macOS 离线便携包，自动创建 Release 并上传双端 `.zip` 与 `SHA256SUMS.txt`。
   - 配套文档：[packaging/离线模型准备指引.md](packaging/离线模型准备指引.md)（本机 Ollama 与 `qwen2.5:7b` / `qwen2.5:14b` 离线导出导入 1 页速查）、[packaging/现场安全红线自检清单.md](packaging/现场安全红线自检清单.md)。
2. **便携环境变量约定**：
   - `DCF_HOME`：便携包根目录（启动脚本自动指向当前解压目录），自动将项目数据落至 `$DCF_HOME/data/projects`、团队规则包落至 `$DCF_HOME/data/rule_packs/custom`、外置驱动指向 `$DCF_HOME/drivers`。
   - `DCF_PORT`（可选，1024~65535，冲突时自动回退至本机随机空闲端口）；`DCF_OPEN_BROWSER=1`（由一键启动脚本开启，健康检查就绪后自动拉起系统默认浏览器，显式绕过企业 HTTP 代理）。
3. **自动红线验收（`packaging/verify_redlines.py`）**：
   ```sh
   "$R/venv/bin/python" -B packaging/verify_redlines.py
   ```
   自动核查前端静态包零外链与 CSP、真实启动进程并调用 `lsof` 校验仅监听 `127.0.0.1:<port>`、探测局域网 IP 拒绝连接；配合 `backend/tests/test_m5_packaging_and_redlines.py` 验证断网全流程与凭据/样本零落盘。

## 本机接口（M1 – M5）

路径统一以 `/api` 开头，`{id}` 为项目编号，`{sid}` 为系统编号。

| 模块 | 路径 | 用途 |
|---|---|---|
| 项目与系统 | `GET/POST /projects`，`GET/POST /projects/{id}/systems`，`PUT /projects/{id}/systems/{sid}` | 项目与业务系统（含管理属性默认值）维护 |
| 规则包（M1） | `GET /rules/packs`，`POST /rules/compose`，`GET/POST /projects/{id}/rules/*`，`POST /rules/excel/*`，`POST /rules/drafts` | 规则裁剪、校验、Excel 双向同步与文档草拟 |
| 驱动与模板（M2） | `GET /collect/drivers`，`GET /collect/sql-dialects`，`POST /collect/sql-script`，`GET /collect/unstructured-template` | 驱动探测、只读 SQL 生成、非结构化模板下载 |
| 离线导入（M2） | `POST /projects/{id}/systems/{sid}/collect/{ddl,tabular/inspect,dict,readonly-csv,unstructured}` | DDL、字典映射导入、只读 CSV 回导、非结构化纳管 |
| 直连扫描（M2） | `POST /projects/{id}/systems/{sid}/collect/scan` | 只读扫描与可选内存抽样（缺失外置驱动自动返回降级 SQL） |
| 资产与对账（M2） | `GET /projects/{id}/sources`，`GET /projects/{id}/assets/{tables,tables/{uid}/fields,diffs}`，`POST /projects/{id}/assets/exclude` | 资产查询、字段对账差异表、软排除/恢复 |
| 研判与联动（M3） | `GET/POST /engine/credential`，`POST /engine/probe`，`POST /projects/{id}/engine/{preview,run}`，`GET /projects/{id}/engine/runs/{rid}[/events]`，`POST /projects/{id}/engine/runs/{rid}/cancel`，`GET /projects/{id}/engine/results`，`POST /projects/{id}/candidates/{cid}/resolve`，`POST /projects/{id}/assets/manual-level` | 连通探测、脱敏预览、SSE 进度研判、中断续跑与重要数据双向联动 |
| 复核与回导（M4） | `GET /projects/{id}/review/fields`，`POST /projects/{id}/review/fields/batch`，`PUT /projects/{id}/review/tables/{uid}`，`GET /projects/{id}/review/{qa-sample,consistency,candidates,confirmation-excel}`，`PUT /projects/{id}/candidates/{cid}`，`POST /projects/{id}/review/confirmation-excel/{preview,apply}` | 多维筛选、批量复核、10% 抽检自检、重要数据候选维护、确认版 Excel 往返 Diff 同步 |
| 多系统合并（M4） | `GET /projects/{id}/merge/export/{sid}`，`POST /projects/{id}/merge/{preview,apply}`，`GET /projects/{id}/merge/logs` | 单系统 `.dcpack.zip` 打包导出、指纹与锁冲突预览及安全合并 |
| 交付物导出（M4） | `GET /projects/{id}/exports/{templates,history,inventory,important-catalog,protection-list,report,report-preview}` | 4 类交付物生成下载、报告内联预览与自定义模板探测 |

## 复验

```sh
R="$HOME/.dcf-workbench"
TMPDIR="$R/tmp" PYTHONDONTWRITEBYTECODE=1 "$R/venv/bin/python" -B -m pytest -q
```

前端修改 `frontend/src/` 后使用 `python3 -B frontend/build.py --offline` 重建（隔离构建在运行目录执行，避免破坏 OneDrive 同步目录中的 `assets`）。
