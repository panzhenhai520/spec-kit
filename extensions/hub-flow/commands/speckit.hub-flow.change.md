---
description: "立变更单: 冻结在办 feature、spec_version 递增、影响清单（默认骨架；--impact-from-codegraph 时由 vendored codegraph 扫码算出传递依赖，逐项带依赖边证据；扫不出明示回退骨架）"
---

# 变更单（speckit.hub-flow.change）

对已在办 feature 发起变更。按 SDD v2 硬纪律：变更命中在办任务先冻结，
规范链更新完成、任务再生后才解冻。

## User Input

$ARGUMENTS

参数：feature 目录 + 变更标题；可附 `--kind change|bug|spec-fix`、`--description`。
影响清单有两种来源，二选一：

- **骨架（默认）**：条目留空待人裁定。
- **扫码算出（`--impact-from-codegraph`）**：须再给 `--target-file <仓内相对路径>`
  （可重复）指明变更目标文件；`--repo` 缺省取 feature 所在 git 仓根；
  跑 codegraph 的 Python 须装 pyyaml + tree-sitter-language-pack 1.x，
  用 `--cg-python` 或环境变量 `HUB_FLOW_CG_PYTHON` 指定。

## Steps

1. 运行脚本:

```bash
# 骨架模式
python3 .specify/extensions/hub-flow/scripts/hub_flow.py change <feature目录> \
  --title "<变更标题>" --description "<变更描述>" --kind change --operator <操作者>

# 扫码模式（影响清单由 codegraph 算出）
python3 .specify/extensions/hub-flow/scripts/hub_flow.py change <feature目录> \
  --title "<变更标题>" --kind change --operator <操作者> \
  --impact-from-codegraph --repo <代码仓> --target-file <仓内路径> \
  --cg-python <装有 tree-sitter-language-pack 1.x 的 python>
```

2. 脚本动作:
   - 在 `<feature>/changes/` 生成变更单（起点定位四层 + 影响清单）
   - `hub-state.json` 的 spec_version 递增；在办状态（claimed/testing/submitted/
     accepted/completed/closed）自动置「变更中」（changing）并标 frozen
   - 立单本身记一条 transition，证据=变更单文件
3. 影响清单口径:
   - 骨架模式：由人对照依赖图与契约裁定后逐条填，**不许让工具或模型
     自动编造受影响条目**。
   - 扫码模式：受影响模块由 vendored codegraph 沿依赖边反向传递算出，
     每项带证据边链（直接依赖另附文件级 import 边 src:line → dst）；
     这是「影响事实」，处置（再生/冻结/不动）仍由人裁定。
   - 扫码失败（依赖缺失、目标文件不在图上、建图失败）时，变更单会
     **明示回退骨架并写明原因**——那种单子不许当作已做过依赖分析。
   - 未裁定前不许动规范链。把变更单路径、新 spec_version 与影响来源
     （骨架/扫码算出/扫码失败回退）回报用户。
