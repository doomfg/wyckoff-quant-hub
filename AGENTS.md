# AGENTS.md — wyckoff-quant-hub 多执行体协作与开发规范

本文件适用于所有参与维护 doomfg/wyckoff-quant-hub 的本地执行体（Executor，包括但不限于 Antigravity、DeepSeek Harness 及未来接入的其他 CLI / Shell Agent）。开始任何任务前请先完整阅读本规范。

## 1. 角色分工与信息流

- **Planner / Reviewer（Gemini）**：负责架构设计、独立 Code Review、盘中/盘后投研复盘、下发任务规格书（写入 Google Drive `wyckoff-quant-hub-sync/`），并只读拉取 GitHub 验收结果与同步技能。
- **Executor（任意被指派的本地执行体）**：负责读取 `wyckoff-quant-hub-sync/` 中的任务单，在本地仓库完成代码修改、单元测试、样本外回测、更新回执台账并通过分支/PR 推送至 GitHub。
- **唯一真相源**：所有量化规则、阈值与回测指标以本 GitHub 仓库 `main` 分支为唯一真相源。

## 2. 仓库双轨架构与目录红线

- **Track 1（长期价值科技股）**：`src/watchlist/`、`src/bottom_model/`、`src/liquidity/`、`config/watchlist_tech.json`。
- **Track 2（威科夫波段与 100 万模拟盘）**：`src/wyckoff/`、`config/universe_hs300.json`、`config/universe_45.json`、`research/wyckoff_v6/`。
- **物理隔离红线**：双轨资金池、规则与归因严格独立，禁止把波段止损逻辑混入核心长期股筛选，也禁止未经验证修改生产策略参数。
- **严禁污染运行数据目录**：每日 17:37 / 19:13 CST 由 `.github/workflows/daily_pipeline.yml`（`github-actions[bot]`）自动更新并提交 `data/market/`、`data/wyckoff/paper/`、`data/wyckoff/scans/` 与 `docs/data/`。普通代码、重构或研究 PR 禁止使用 `git add .` 随手提交上述运行数据文件（除非任务规格书显式要求初始化或迁移）。

## 3. 标准执行流程（省配额 & 防事故）

### Step 0 只读核验（必做，不改代码）

先执行 `git fetch origin` 并核对 `docs/TASK_LEDGER.md` 及目标任务单涉及的源码、行号与测试基线。

输出精简的 P0 / P1 / P2 分批改动计划与验证命令，等待用户确认后再修改任何代码。

### 一任务一分支，禁止直推 main

所有改动必须在独立分支完成（命名：`feat/<task-id>`、`fix/<task-id>` 或 `exp/<task-id>`），合入 `main` 前先 `git pull --rebase origin main` 并通过全部测试。

### 一次只执行一个批次

做最小化定向修改；每完成一个批次立刻运行相关测试与校验，全绿后再进入下一批次。

### 多执行体防冲突约束（供未来并行时使用）

开工前先检查 `docs/TASK_LEDGER.md`，确认目标 Task ID 及核心热文件（`src/wyckoff/paper_trade.py`、`research/wyckoff_v6/backtest.py`、`daily_pipeline.yml`、`config/universe_*.json`）未被其他 IN_PROGRESS 任务占用。

## 4. 量化策略修改硬门槛（三条红线）

任何涉及 `src/wyckoff/` 信号、排序或出场规则的策略改动，晋升生产前必须同时满足：

1. **主验收场样本外有效**：在 HS300_excl45（291 只）的样本外窗口（2019–2026）稳定有效，而非仅在 Pool45 有效；
2. **真实交易约束与零前视**：完整计入 T+1、一字涨跌停锁死、分段税费、双边 10bps 滑点（止损 15bps）与 5% 成交量参与上限，且通过零前视测试；
3. **参数高原与失败留档**：邻域参数网格至少 60% 格点同向改善（拒绝单点过拟合）；无论成功或失败，均须将完整实验对比表落盘至 `research/experiments/`，未过门槛严禁改动生产代码。

## 5. 执行回执与核销协议（必做）

### Commit / PR 强制携带 `[Task ID]`

示例：`fix(paper): [V62-ENG-02] backfill sector & fix pending_exit`、`docs(exp): [V62-EXIT-01] v6.2 distribution exit ablation`。

### 维护唯一回执台账 `docs/TASK_LEDGER.md`

若仓库尚无 `docs/TASK_LEDGER.md`，由首个执行任务的 Executor 创建；每次推进状态（STEP0 / IN_PROGRESS / DONE / REJECTED）时同步更新对应行，格式如下：

| Task ID | 任务标题 | Executor | 状态 | 关联 Branch / Commit / PR | 报告或交付路径 | 更新日期 |
|---|---|---|---|---|---|---|
| ST-01 | 高分红科技股监测 v2.1 |  |  |  |  | 2026-12-30 |
| V62-EXIT-01 | v6.2 高位派发退出单因子消融 |  |  |  |  | 2026-12-31 |
| V62-ENG-02 | v6.2 模拟盘工程修复与排序加权 |  |  |  |  | 2026-12-31 |
| V62-ENG-03 | v6.2 次级全信号模拟盘（含 vetoed） |  |  |  |  | 2026-12-31 |

## 6. 常用本地验证命令

- 运行全量单元测试：`pytest`
- 运行模拟盘每日对账自检：`python src/wyckoff/selfcheck.py --stage post-plan`
- 运行零前视验证：`pytest research/wyckoff_v6/test_no_lookahead.py`（或 `python research/wyckoff_v6/test_no_lookahead.py`）
- 校验高分红科技股模块：`pytest tests/test_watchlist_screen.py` 与 `python src/watchlist/screen.py --print`
