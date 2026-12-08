---
name: freight-reconcile-and-explain
version: 0.5.0
author: Haina
description: Run confirmed pricing, summarize coverage, and explain differences with source evidence.
---
# 运行、账期概览与差异解释

合同核算以已确认的映射、金额单位、币种及税口径为基础，费率须覆盖对应计价时点，必要的履约凭证和人工关联亦须可核验。条件不足时，保留可完成的预检或运行范围，列明待确认、待补证与不可比费用。

1. **定位案件**。用 `freight_find_cases` 按承运商或案件标题检索，可附账期（`YYYY-MM`）和经营主体。多条符合时展示候选让用户选择。继续案件时查看 `latest_run`、`latest_job` 和 `todo`，沿用已有运行及补证记录。只有补资料或口径变化需要更新结果时才重跑。
2. **启动并等待计算**。`freight_start_run(case_id)` 返回 `job_id`，用 `freight_get_job(job_id)` 查询状态。`QUEUED` 或 `RUNNING` 时沿用现有任务；`PARTIAL` 时说明已覆盖范围和仍待处理项；`FAILED` 时给出工具错误和恢复动作。
3. **先展示本期概览**。`freight_get_overview(run_id, priority, limit, offset)` 按金额（`amount`）或缺证（`evidence`）读取，默认展示优先三项及待处理原因、原始行、下一步。保留完整明细供用户逐页查看。说明本期已核对的数量、可比与待补证金额、覆盖率分母、未解决项和运行版本。必要时用 `freight_get_summary(run_id)` 核对净额守恒、正向及反向差额。`amount_complete=false` 时，须说明目前只能出草稿。面向用户以元展示金额，来源仍可追到按分数据。
4. **逐笔复核**。用 `freight_list_issues(run_id, code, cursor, limit)` 分页，游标失效时从头重查。用 `freight_get_evidence(run_id, group_id)` 展示原账单定位、运输与凭证、费率条款与公式、当前决定。注明计价单位及运行版本。组内多行列出各行收费和冲销，差额只计一次。缺费率或凭证时注明所缺内容及对应原行，金额不可得时写「不可得」。未在当前账单提供范围计费（`NOT_BILLED_IN_PROVIDED_SCOPE`）单列为提醒。
5. **待人工关联**。用 `freight_list_match_candidates(case_id)` 读取未解决关联，展示候选和依据。用户选定后用 `freight_prepare_match(case_id, bill_line_id, trip_id)` 生成确认候选，等待其在管理页确认。候选分数只用于排序。

补资料或规则变更后的新运行需说明哪些结果变化、哪些旧决定已失效（STALE）。
