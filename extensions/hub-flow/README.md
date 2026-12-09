# hub-flow — 中枢协同层扩展

Spec Kit 规格层之上的协同层工件（人海科技总部自持，B 路线步骤 3）。
口径正本：SDD v2 设计定稿（九态状态机 + 旁路、spec_version 版本化、
变更冻结、失败分型两步裁定、无证据不流转）。

## 命令

| 命令 | 作用 |
|---|---|
| `speckit.hub-flow.sync-status` | 读 tasks.md 完成度 + converge 终判，按证据产出状态流转记录（`<feature>/hub-state.json`） |
| `speckit.hub-flow.change` | 立变更单骨架：冻结在办 feature、spec_version 递增、影响清单留空待人裁定 |
| `speckit.hub-flow.triage` | 立失败分型单骨架；裁定后按代码 bug / 规范缺陷回写状态 |

三命令共用确定性脚本 `scripts/hub_flow.py`（标准库，Python ≥3.11），
命令文件只负责规程，落盘动作由脚本执行、可复核、可重跑。

## 状态映射（SDD v2 §9）

主线：clarifying → dispatched → claimed → testing → submitted → accepted
→ completed → closed；旁路：blocked / changing（冻结）/ spec-pending /
superseded / cancelled。sync 的证据门：tasks 全勾才到 submitted，
converge 终判落盘才到 accepted，completed/closed 必须另附验收证据。
