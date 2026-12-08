---
name: freight-review-and-export
version: 0.5.0
author: Haina
description: Work through missing evidence, prepare review and export candidates, and hand off the frozen workbook.
---
# 补证、复核、冻结与跟踪交接

1. **继续核对**。对选定案件和运行版本，先用概览的缺证优先顺序展示三项，再分页给全部待补项。每项带费用类型、缺的凭证、原表行号和下一步。新证据按导入技能登记，随后重新运行并说明哪些结论变化、哪些旧决定变为 STALE；旧决定保留供复核。
2. **准备复核**。用 `freight_prepare_review(case_id, run_id, group_id, decision, reason)` 提交候选。用户在 `/admin/confirmations` 确认。决定可为 `CONFIRMED_DIFFERENCE` / `ACCEPTED_AS_BILLED` / `NEEDS_EVIDENCE` / `DISPUTED` / `OUT_OF_SCOPE`。原因须引用可见证据。接受账单原额仍保留原始应计、差额和原因。
3. **冻结和导出**。由用户在本地管理页 `/cases/{case_id}/versions` 核对金额完整性和守恒，并冻结所选运行。金额未解析齐或源合计不平时提供草稿。用 `freight_prepare_export(case_id, run_id, purpose, projection)` 准备候选，用户在管理页确认并取得工作簿和说明。对外选择 `carrier` 投影，只保留相关承运商的费用行、必要运输引用、条款摘录和问题；内部使用 `internal` 投影。说明导出 ID、投影、运行版本、未解决组数、覆盖和下载状态。确实收到发送结果时才复述发送状态。
4. **跟进回函和冲减**。内部 Excel 已冻结并出具后，显示「用这份表跟进承运商回函和下月冲减」。使用导出返回或管理页显示的 `handoff` 工作簿及提示词，请用户在 WorkBuddy 选择「物流月结差异追踪」并附上同一份内部 Excel。交接说明带承运商、账期、运行版本和待核差异，回函和冲减状态以该业务实际凭证为准。草稿或其他投影可用于当前核对；正式跟踪入口要求已冻结内部表。

外发材料使用「请协助核对」或「请补充依据」。付款、扣款、对外发送及上游系统回写由用户按其业务流程办理。
