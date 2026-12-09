---
description: "状态同步: 按 tasks 完成度与 converge 终判产出中枢状态机流转记录（无证据不流转）"
---

# 状态同步（speckit.hub-flow.sync-status）

把规格层（Spec Kit feature）的完成事实翻译成协同层（中枢 SDD v2 状态机）的
流转记录。状态只由**落盘证据**驱动：没有证据，工具拒绝流转。

## User Input

$ARGUMENTS

参数为 feature 目录（如 `specs/001-xxx`）；可附 `--operator <操作者>`。

## Steps

1. 确认 feature 目录存在且含 `tasks.md`；当前 feature 以 `.specify/feature.json`
   或用户参数为准。
2. 运行脚本（项目根目录执行）:

```bash
python3 .specify/extensions/hub-flow/scripts/hub_flow.py sync <feature目录> --operator <操作者>
```

3. 证据规则（脚本强制，不许绕过）:
   - tasks 未全勾 → 至多「已领取/进行中」（claimed）
   - tasks 全勾、无 converge 终判文件 → 「待验收」（submitted），证据=tasks.md
   - tasks 全勾 + converge 终判（Converged 落盘文件）→「验收通过」（accepted），
     终判文件不在 feature 目录内时用 `--converge-evidence <路径>` 指明
   - 「已完成」（completed）/「已闭环」（closed）必须另附
     `--signoff-evidence <验收单路径>`，无则脚本拒绝并说明
4. 脚本把 transition（时间/操作者/起止状态/证据）追加进
   `<feature>/hub-state.json` 的 transitions，并更新 state。
   把脚本输出的 transition 原样回报给用户；被拒绝时回报拒绝原因，不许改口径硬写。
