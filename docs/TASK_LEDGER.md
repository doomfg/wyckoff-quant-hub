# 任务回执台账

> 唯一真相源为 GitHub `main` 分支。Executor 在每次领取、推进、完成或驳回任务时同步更新本台账；Commit / PR 标题必须携带 `[Task ID]`。
>
> 状态枚举：`TODO` / `STEP0` / `IN_PROGRESS` / `DONE` / `REJECTED`。

当前执行顺序（2026-12-31 Gemini 确认）：

`COLLAB-00` → `V62-ENG-02 P0` → `V62-ENG-03 P0` → `V62-ENG-03 P1` → `V62-EXIT-01 P0` → `V62-EXIT-01 P1` → `V62-ENG-02 P1` → 各任务 P2 逐个确认。

> 最终裁决（2026-12-31 Gemini 复审 + 用户确认）：V62-EXIT-01 REJECTED；V62-ENG-02 P0 已合入、P1 REJECTED（任务状态 DONE）；V62-ENG-03 批准进入 P2 接入每日流水线（看板卡片推迟）。

| Task ID | 任务标题 | Executor | 状态 | 关联 Branch / Commit / PR | 报告或交付路径 | 更新日期 |
|---|---|---|---|---|---|---|
| COLLAB-00 | 协作规范与任务台账落库 | deepseek-harness | DONE | feat/COLLAB-00 / PR #11 / merge b33d3a1 | AGENTS.md、docs/TASK_LEDGER.md、research/experiments/.gitkeep | 2027-01-01 |
| V62-EXIT-01 | v6.2 高位派发退出单因子消融 | deepseek-harness | REJECTED | P0: PR #15 / merge e88946f；P1: PR #16 / merge 1ea90df | research/experiments/v62_dist_exit_ablation.md、.json（未过 Exit Gate；Gemini/用户确认 REJECTED，不改生产） | 2027-01-01 |
| V62-ENG-02 | v6.2 模拟盘工程修复与排序加权 | deepseek-harness | DONE | P0: PR #12 / merge c6ec33d；P1: PR #17 / merge fbb4cbe | P0: tests/test_v62_eng02_p0.py；P1: research/experiments/v62_rank_boost_ablation.md/.json（P0 已合入；P1 正式 REJECTED，不改 scan_v6.py） | 2027-01-01 |
| V62-ENG-03 | v6.2 次级全信号模拟盘（含 vetoed） | deepseek-harness | DONE | P0: PR #13 / merge 4206f91；P1: PR #14 / merge 90ef0db；P2: chore/V62-ENG-03-P2 / PR #待填 | P0: src/wyckoff/sim_core.py、tests/test_v62_eng03_p0.py；P1: src/wyckoff/shadow_book.py、tests/test_shadow_book.py；P2: .github/workflows/daily_pipeline.yml（看板卡片推迟） | 2027-01-01 |
