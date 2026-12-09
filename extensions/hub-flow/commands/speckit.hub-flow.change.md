---
description: "立变更单: 冻结在办 feature、spec_version 递增、生成影响清单骨架（条目留空待人裁定）"
---

# 变更单（speckit.hub-flow.change）

对已在办 feature 发起变更。按 SDD v2 硬纪律：变更命中在办任务先冻结，
规范链更新完成、任务再生后才解冻。

## User Input

$ARGUMENTS

参数：feature 目录 + 变更标题；可附 `--kind change|bug|spec-fix`、`--description`。

## Steps

1. 运行脚本:

```bash
python3 .specify/extensions/hub-flow/scripts/hub_flow.py change <feature目录> \
  --title "<变更标题>" --description "<变更描述>" --kind change --operator <操作者>
```

2. 脚本动作:
   - 在 `<feature>/changes/` 生成变更单骨架（起点定位四层、影响清单表格——
     **条目一律留空待填**）
   - `hub-state.json` 的 spec_version 递增；在办状态（claimed/testing/submitted/
     accepted/completed/closed）自动置「变更中」（changing）并标 frozen
   - 立单本身记一条 transition，证据=变更单文件
3. 纪律: 影响清单由人对照依赖图与契约裁定后逐条填，**不许让工具或模型
   自动编造受影响条目**；未裁定前不许动规范链。把变更单路径与新
   spec_version 回报用户。
