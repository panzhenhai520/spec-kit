# hub-flow — 中枢协同层扩展

Spec Kit 规格层之上的协同层工件（人海科技总部自持，B 路线步骤 3）。
口径正本：SDD v2 设计定稿（九态状态机 + 旁路、spec_version 版本化、
变更冻结、失败分型两步裁定、无证据不流转）。

## 命令

| 命令 | 作用 |
|---|---|
| `speckit.hub-flow.sync-status` | 读 tasks.md 完成度 + converge 终判，按证据产出状态流转记录（`<feature>/hub-state.json`） |
| `speckit.hub-flow.change` | 立变更单：冻结在办 feature、spec_version 递增；影响清单默认骨架，`--impact-from-codegraph` 时扫码算出（见下） |
| `speckit.hub-flow.triage` | 立失败分型单骨架；裁定后按代码 bug / 规范缺陷回写状态 |

三命令共用确定性脚本 `scripts/hub_flow.py`（标准库，Python ≥3.11），
命令文件只负责规程，落盘动作由脚本执行、可复核、可重跑。

## v1.1：变更影响扫码计算（codegraph 对接）

`change --impact-from-codegraph --repo <代码仓> --target-file <仓内路径>…`
时，影响清单不再是人工填的骨架：子进程跑 `scripts/codegraph_impact.py`，
对目标仓用 vendored **codegraph**（P5D 集成版，原作者高斯，来源与校验
见 `vendor/PROVENANCE.md`）扫码建图（首次 map、之后 update 增量），由
其 `detect.transitive_dependents` 沿模块依赖边反向传递算出受影响模块，
逐项带证据（依赖边链 + 直接依赖的文件级 import 边），
`detect.change_impact` 的热点共变 findings 一并附入。处置列仍由人裁定。

- 运行时依赖：跑 codegraph 的 Python 须装 `pyyaml` +
  `tree-sitter-language-pack` **1.x**（2.x 不兼容）；用 `--cg-python`
  或环境变量 `HUB_FLOW_CG_PYTHON` 指定，缺省用 hub_flow 自身解释器。
- 图状态默认落 `<repo>/.p5d/code/<仓名>.sqlite3`（本地 SQLite 后端
  `scripts/local_store.py`，与 codegraph 原 Store 同接口；vendored
  代码零改动，P5D 本机请直接用其原生 `p5d code`）。
- 扫不出（依赖缺失 / 目标文件不在图上 / 建图失败）时变更单明示回退
  骨架并写明原因——绝不冒充算过。

## 状态映射（SDD v2 §9）

主线：clarifying → dispatched → claimed → testing → submitted → accepted
→ completed → closed；旁路：blocked / changing（冻结）/ spec-pending /
superseded / cancelled。sync 的证据门：tasks 全勾才到 submitted，
converge 终判落盘才到 accepted，completed/closed 必须另附验收证据。
