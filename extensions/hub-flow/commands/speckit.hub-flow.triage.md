---
description: "失败分型: 立分型单骨架（判定要点清单）; 裁定后按代码 bug / 规范缺陷回写状态"
---

# 失败分型（speckit.hub-flow.triage）

测试/验收失败时先分型再动手（SDD v2 第五节）：分流由测试方提名、
验收方裁定，有争议最多复核一轮。

## User Input

$ARGUMENTS

参数：feature 目录 + 失败标题；可附 `--failure <现象>`、`--evidence <报告路径>`、
`--kind code-bug|spec-defect`（仅裁定后才许给）。

## Steps

1. 立骨架（提名阶段，不给 --kind）:

```bash
python3 .specify/extensions/hub-flow/scripts/hub_flow.py triage <feature目录> \
  --title "<失败标题>" --failure "<失败现象>" --evidence <测试报告路径> --operator <测试方>
```

   生成 `<feature>/triage/TRIAGE-*.md`：失败现象、证据、判定要点清单
   （断言 vs 规范条文逐条比对）、两条后续路径、裁定栏（待验收方填）。

2. 裁定后回写（给 --kind，必须同时给 --evidence，无证据脚本拒绝流转）:
   - `--kind code-bug`：实现不符合条文 → 状态回「已领取/进行中」（claimed）修代码，规范不动
   - `--kind spec-defect`：条文缺失/矛盾/不可执行 → 状态置「规范待改」（spec-pending），
     并自动立一张 spec-fix 变更单、spec_version 递增，走变更流程修规范链

3. 把分型单路径、裁定结论与产生的 transition 回报用户。
