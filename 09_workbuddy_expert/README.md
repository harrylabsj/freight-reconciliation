# 海纳·物流专家 WorkBuddy 专家包 v0.5.0

市场展示名为「海纳·物流专家」，职称为「物流运费对账专家」，专家 ID 为 `oe_8b7cbde9e305a91d`。展示分类为「行业顾问」，服务类目为「工具 - 办公」。本版构建沿用现有连接器、插件和技能 ID。

## 使用入口

- **先帮我检查这张运费账单**。选择 Excel 或 CSV 原表，查看原行、列映射、元／分换算、金额合计和待补资料。
- **用账单、台账和费率核算本期差额**。对齐账期和资料，在本地管理页确认映射与费率后核算。
- **继续上期对账，列出还缺的凭证**。按承运商和账期找回既有案件，查看优先补证项与全部明细。

没有实际文件时，在专家对话中输入「演示」。连接器用随包合成账单和台账运行同一预检，检查 12.50 元的换算、同单多费、冲销、重复及缺运单号等线索。演示只做预检，独立于真实案件和试点指标。内部 Excel 冻结并出具后，可由用户附到「物流月结差异追踪」，用于跟进承运商回函与下月冲减。

表头超过一页时，保持工作表和表头行，用 `column_offset` 分页读取，按原顺序拼齐 `header_column_count` 列。正式登记前，用预检返回的 `import_fields` 和完整表头准备确认映射。`order_ref` 等预检专用字段可继续用于检查账单。下期即使沿用相同表头，也要说明本期金额按元还是按分，复用映射时使用用户提供的本期单位。

## Original files and next-period reuse

For headers that span several pages, keep the same worksheet and header row. Use `column_offset` to read the columns in order until you have all `header_column_count` columns. Prepare the formal mapping with the full header and the preview's `import_fields`. Fields such as `order_ref` remain available for preflight checks. When starting a new period, specify the amount unit used in this period's file, even if the header has stayed the same. Apply that unit when preparing the reused mapping.

## 构建与运行

```bash
python3 scripts/build_host_package.py
```

产物位于 `dist/host-plugin/freight-reconciliation/`。`.codebuddy-plugin/plugin.json` 定义市场卡片和入口，`.mcp.json` 启动本地 stdio MCP 连接器。合成 CSV 随引擎位于 `engine/freight_core/demo/`。构建包的 `README.md` 说明本机依赖和管理页启动步骤。

模型在连接器中读取事实、运行核算或准备候选。人工确认在本地管理页进行，包括映射、费率、关联、复核、冻结及正式导出。实机验证步骤与已有记录见 [HOST-VERIFICATION.md](./HOST-VERIFICATION.md)。`06_workbuddy_drafts/` 保存原始交接草稿。
