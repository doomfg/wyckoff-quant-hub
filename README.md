# Wyckoff Quant Hub（威科夫投研工作台）

集成三个自动化投研模块与全新的 GitHub Pages 三合一看板：

1. **威科夫交易模型 & 100 万模拟盘**（`src/wyckoff/`）：当前运行修复后的 v5 扫描与模拟盘引擎（B1 连续两日三高、前 20 日量比、沪深 300 背景、无前瞻偏差 1R 保护、幂等执行、A 股真实撮合约束）。
2. **市场底部五维评估模型**（`src/bottom_model/`）：信贷 → 周期 → 政策方向 → 政策落地 → 情绪（满分 100，含顺序闸门与数据健康监控）。
3. **高分红科技股估值监控**（`src/watchlist/`）：动态财报年化 + 合理 PE/PB 区间三档点位排序。

## 目录结构

- `config/`：`universe_45.json`（45 只 A 股 + 沪深 300 基准）、`watchlist_tech.json`（12 只科技股估值锚）
- `src/common/`：统一时区（`Asia/Shanghai`）、行情更新与前复权拼缝检测
- `src/wyckoff/`：扫描、模拟盘、确定性计划生成、自检
- `src/bottom_model/`：五维模型主程序、月度居民中长贷/工业营收库存采集
- `src/watchlist/`：估值监控
- `src/workbench/`：构建 `docs/data/` 静态数据
- `docs/`：GitHub Pages 三合一工作台前端
- `data/`：历史与每日输出数据（由 GitHub Actions 自动更新提交）
- `research/`：原著审计与历史基线文档（不含原著正文，`research/books_raw/` 已 gitignore）

## 自动化（混合架构 · 零第三方 LLM API 费用）

- **GitHub Actions（客观高频层）**：
  - `.github/workflows/daily_pipeline.yml`：工作日北京时间 17:30 与 19:00 自动执行三大任务（含底部模型 LPR 自动降息检测）并更新 Pages
  - `.github/workflows/monthly_macro.yml`：每月 15 日与 28 日自动抓取央行/统计局月度宏观数据
- **Antigravity Cloud Automations（主观低频层）**：
  - 模板见 [`docs/AUTOMATION_PROMPTS.md`](docs/AUTOMATION_PROMPTS.md)：每周日联网复核 `data/bottom/policy_events.json` 及漏抓宏观数据并提交 Pull Request，人工确认 Merge 后自动生效；季报后按需复核 `config/watchlist_tech.json`。

*仅作量化研究与技术参考，不构成投资建议。*
