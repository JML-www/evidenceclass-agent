# 仓库结构说明

> 目的：让项目根目录只列出「入口」，把历史产物收进 `_archive/`。
> 本文档与 `scripts/tidy-repo.py` 配套：整理规则写在脚本里，理由写在这里。

---

## 一、根目录只放入口

```
apps/          api · worker · web 三个可部署单元
packages/      领域包（contracts / evidence_engine / agent_runtime / model_gateway …）
docs/          设计、验收、规划、开发日志
evals/         评测台：数据集 + 运行脚本 + 报告
fixtures/      契约与回归用的固定输入
scripts/       运维与分析脚本（见下方「脚本清单」）
tests/         unit / integration
deploy/        docker-compose 与监控配置
```

启动入口：`start-local.ps1`（本地零依赖）/ `start.ps1`（完整栈）/ `stop-local.bat`。

---

## 二、`runs/` 只保留四类

| 目录 | 用途 | 谁写 |
|---|---|---|
| `baseline/` | 可复现基线 `baseline-v1.json/.md` | `scripts/run-baseline.py` |
| `raw-responses/` | 模型原始响应的落盘目录（`EVIDENCECLASS_RAW_RESPONSE_DIR`） | 运行时 |
| `stage-5/` | **被当作默认输入读取**：`evals/run_stage11_annotation.py` 的 `--input` 默认指向 `runs/stage-5/real-vlm-30-fixed/` | 历史阶段 5 |
| `_archive/` | 一次性调试产物、旧日志、旧阶段输出 | `scripts/tidy-repo.py` |

`_archive/` 下分 `logs/`（散落的 `.log`/`.txt`）、`coverage/`（覆盖率 JSON）和各阶段目录。

> **注意**：`stage-5/` 是唯一被当作**输入**的历史目录，删它会让 `run_stage11_annotation.py` 的默认参数失效。

---

## 三、`storage/` 只保留三个库

| 文件 | 为什么不能动 |
|---|---|
| `evidenceclass-local.db` | 本地零依赖模式的运行时库 |
| `evidenceclass.db` | `alembic.ini` 的 `sqlalchemy.url` 指向它，搬走会让 `alembic upgrade` 建空库 |
| `evidenceclass-api.db` | `apps/api/config.py` 的默认 `DATABASE_URL` |

一次性的迁移草稿库（`migration-authoring.db`、`phase4-migration.db`）已移入 `storage/_archive/`。

---

## 四、脚本清单

| 脚本 | 用途 |
|---|---|
| `scripts/run-baseline.py` | 采集三层（引擎 / 编排 / 校验门）的可复现基线，默认跑 3 轮比对 |
| `scripts/tidy-repo.py` | 整理 `runs/`、`storage/`、`.probe/`、`develop_log/`；**只搬不删**，默认 dry-run |
| `scripts/verify-local.py` | 独立端口（8010）用当前源码起 API + 浏览器全链路走查 |
| `scripts/ui-walkthrough.py` | 供上者调用的走查子脚本 |
| `scripts/accept-stage-*.ps1` | 各阶段验收脚本 |
| `scripts/_archive/probes/` | 早期的 ASR / 适配器探针（原 `.probe/`），已归档 |

---

## 五、整理规矩

1. **只搬不删。** 归档是为了不再看见，不是为了销毁。历史产物仍可追溯。
2. **搬之前先查引用。** 已踩过一次：`storage/evidenceclass.db` 被 `alembic.ini` 引用，`runs/stage-5` 被评测脚本当作默认输入。规则是「在代码里 grep 到就不搬」。
3. **缓存不清。** `__pycache__` / `.pytest_cache` / `.ruff_cache` / `.hypothesis` / `.venv` / `node_modules` / `.qwen-runtime` / `.media-runtime` 都已在 `.gitignore` 里，删了只会让下次跑得慢。
4. **新增一次性产物时，写进 `runs/`。** 这样 `tidy-repo.py` 下次会自动收走，不用手清。
