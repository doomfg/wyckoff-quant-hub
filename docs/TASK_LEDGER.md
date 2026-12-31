# 任务回执台账

> 唯一真相源为 GitHub `main` 分支。Executor 在每次领取、推进、完成或驳回任务时同步更新本台账；Commit / PR 标题必须携带 `[Task ID]`。
>
> 状态枚举：`TODO` / `STEP0` / `IN_PROGRESS` / `DONE` / `REJECTED`。

当前执行顺序（2026-12-31 Gemini 确认）：

`COLLAB-00` → `V62-ENG-02 P0` → `V62-ENG-03 P0` → `V62-ENG-03 P1` → `V62-EXIT-01 P0` → `V62-EXIT-01 P1` → `V62-ENG-02 P1` → 各任务 P2 逐个确认。

| Task ID | 任务标题 | Executor | 状态 | 关联 Branch / Commit / PR | 报告或交付路径 | 更新日期 |
|---|---|---|---|---|---|---|
| COLLAB-00 | 协作规范与任务台账落库 | deepseek-harness | DONE | feat/COLLAB-00 / b48cad3 / PR #11 | AGENTS.md、docs/TASK_LEDGER.md、research/experiments/.gitkeep | 2026-12-31 |
| V62-EXIT-01 | v6.2 高位派发退出单因子消融 | deepseek-harness | IN_PROGRESS | P0: feat/V62-EXIT-01-P0 / 465906e..ab33b7d / PR #15；P1: exp/V62-EXIT-01-P1 / 88e39eb..469cb8c / PR #16 | research/experiments/v62_dist_exit_ablation.md、.json（P1 完成，未过 Exit Gate，待确认 REJECTED） | 2026-12-31 |
| V62-ENG-02 | v6.2 模拟盘工程修复与排序加权 | deepseek-harness | IN_PROGRESS | P0: fix/V62-ENG-02-P0 / e730d34..56f6b42 / PR #12；P1: exp/V62-ENG-02-P1 / 9fb3927..aee9e77 / PR #17 | P0: tests/test_v62_eng02_p0.py；P1: research/experiments/v62_rank_boost_ablation.md/.json（P0 完成；P1 未过 Exit Gate，待确认 REJECTED） | 2026-12-31 |
| V62-ENG-03 | v6.2 次级全信号模拟盘（含 vetoed） | deepseek-harness | IN_PROGRESS | P0: feat/V62-ENG-03-P0 / 214f56e..4f7ff30 / PR #13；P1: feat/V62-ENG-03-P1 / f0cbefd..4c0d176 / PR #14 | P0: src/wyckoff/sim_core.py、tests/test_v62_eng03_p0.py；P1: src/wyckoff/shadow_book.py、tests/test_shadow_book.py（P2 待确认） | 2026-12-31 |
