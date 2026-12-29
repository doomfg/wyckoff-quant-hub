# Antigravity Cloud Automations 启用模板

本项目采用 **混合自动化架构**（零第三方 LLM API 费用）：
- **GitHub Actions**（客观高频层，已上线）：每日 17:30 / 19:00 跑行情、威科夫扫描与模拟盘、高分红科技股估值、底部客观 81 分指标及发布 Pages；每月 15/28 日抓取居民中长贷与工业营收库存。
- **Antigravity Cloud Automations**（主观低频层）：每周联网搜集官方政策公告并提交 PR，需在对话中输入 `/automation` 创建、完成一次试跑授权并在 **Automations** 面板手动开启开关。

---

## 模板 1：每周政策事件复核与宏观漏抓兜底（推荐）

- **建议频率**：`CRON_TZ=Asia/Shanghai 0 20 * * 0`（每周日 20:00 北京时间）
- **建议模型**：Flash 或 Pro
- **粘贴以下 Prompt 到 `/automation`**：

```text
请复核仓库 doomfg/wyckoff-quant-hub 的底部模型政策库及月度宏观数据，仅在有确证变更时提交 Pull Request（严禁直接推送到 main）：

1. 检查并拉取仓库 doomfg/wyckoff-quant-hub 最新 main 分支。
2. 使用联网搜索检索近 14 天中国权威部门发布的重大宏观与资本市场政策（央行、财政部、金融监管总局、证监会、国务院常务会议、中央经济工作会议/政治局会议），重点核查：
   - 货币政策工具变化（非例行操作；注意：降准和 LPR 降息已由脚本自动采集，勿重复虚增）；
   - 财政政策（超长期特别国债额度、赤字率、大规模贴息/“两新”延续或退坡、化债/基建工具）；
   - 资本市场政策（平准基金/汇金、互换便利 SFISF、股票回购增持再贷款、分红回购/并购制度等）。
3. 审核 data/bottom/policy_events.json：
   - 剔除已过期条目（valid_until < 今天）；
   - 仅收录有权威官方或主流财经 URL 佐证的重大政策（每条必须含 date、valid_until、type[货币|财政|资本市场]、title、score[1-6]、direct[1-3]、source、source_url）；严禁编造或收录传闻/评论文章；
   - 更新 "last_reviewed_at" 为当天北京时间 YYYY-MM-DD。
4. 顺带检查月度宏观漏抓兜底：
   - 若今天 >= 16 日且 data/bottom/household_loan.json 缺失上月 ok 记录，检索央行上月《金融统计数据报告》核实“住户部门中长期贷款增加/减少X亿元”（注意区分增加+/减少-，勿混淆同比多增），仅在有权威来源时补入；
   - 若今天 >= 29 日且 data/bottom/industry_data.json 缺失上月数据，检索国家统计局《全国规模以上工业企业利润》核实营收累计同比与产成品存货同比并补入。
5. 若无实质变更，仅输出核查摘要结束，不提 PR；若有变更，创建分支 chore/policy-review-<YYYYMMDD>，提交上述 JSON 变更并运行 `python3 src/bottom_model/bottom_model_v2.py` 预览新评分（不提交生成的 data_v2/reports_v2），向 main 发起 Pull Request，PR 描述列明每条增删改依据、来源 URL 及新旧评分对比。
```

---

## 模板 2：季度高分红科技股估值锚复核（可选）

- **建议频率**：`CRON_TZ=Asia/Shanghai 0 20 1-7 1,5,9,11 0`（每年 1/5/9/11 月首个周日 20:00 北京时间，即财报季后）
- **粘贴以下 Prompt 到 `/automation`**：

```text
请复核仓库 doomfg/wyckoff-quant-hub 中 config/watchlist_tech.json 的 12 只高分红科技股（含瑞芯微模板）：

1. 拉取仓库 doomfg/wyckoff-quant-hub 最新 main 分支，读取 config/watchlist_tech.json。
2. 逐只检索最新季报/年报扣非净利润、同比增速、分红率与主要业绩变化，核验 est_override 中的目标年份（est_year）与修正利润值是否已过时或明显偏离最新财报节奏。
3. 如需调整 est_override 或 note / 合理 PE 区间，创建分支 chore/watchlist-review-<YYYYMMDD>，仅修改 config/watchlist_tech.json 并向 main 提交 Pull Request，PR 正文用表格列明每只调整前后的数值与财报依据。无变化则仅输出简报不提 PR。
```
