# 我方自托管分发（hub 私有 catalog）

基线：上游 **v1.4.9**（tag），我方分支 `hub-baseline`，fork =
<https://github.com/panzhenhai520/spec-kit>。上游 main 只作日后选择性
同步源，不自动跟随。

## Catalog（即上游设计的 org catalog 用法）

扩展与 preset 的「你的目录」就是本 fork 的两份 catalog 文件，自托管
即指向本 fork 的 raw 地址（HTTPS，CLI 只接受 HTTPS catalog URL）：

```bash
export SPECKIT_CATALOG_URL="https://raw.githubusercontent.com/panzhenhai520/spec-kit/hub-baseline/extensions/catalog.json"
export SPECKIT_PRESET_CATALOG_URL="https://raw.githubusercontent.com/panzhenhai520/spec-kit/hub-baseline/presets/catalog.json"
specify extension search   # 应能看到 hub-flow
specify preset search      # 应能看到 hub-team
```

## 离线/内网分发

hub-flow 与 hub-team 在 catalog 中标 `bundled: true`，并经
`pyproject.toml` force-include 打进 CLI 的 core_pack：**从本 fork 装的
specify-cli 自带这两个包**，装扩展/preset 不需要联网：

```bash
uv tool install specify-cli --from git+https://github.com/panzhenhai520/spec-kit.git@hub-baseline
specify extension add hub-flow
specify preset add hub-team
```

内网无 GitHub 时，把本 fork 整仓镜像到内网 git 托管后同理
（catalog URL 换成内网 HTTPS 地址即可，格式不变）。

## 我方包清单

| 包 | 类型 | 内容 |
|---|---|---|
| `extensions/hub-flow/` | Extension v1.1.0 | 状态同步 / 变更单 / 失败分型三命令 + 确定性脚本 `scripts/hub_flow.py`；v1.1 起变更单可 `--impact-from-codegraph` 扫码算影响（vendored codegraph，见下） |
| `presets/hub-team/` | Preset v1.0.0 | 章程要点入宪法模板、技术方案与选型调研入 plan 模板、溯源区入 spec 模板、证据注记入 tasks 模板（均为 append） |

## hub-flow v1.1 的 codegraph 运行时依赖

变更单扫码模式（`--impact-from-codegraph`）跑扩展内 vendored 的
codegraph（P5D 集成版，原作者高斯；来源/校验/对接方式见
`extensions/hub-flow/vendor/PROVENANCE.md`）。执行机上跑 codegraph 的
Python 须另装：

```bash
pip install pyyaml "tree-sitter-language-pack==1.29.0"   # 须 1.x; 2.x 不兼容
```

用 `--cg-python` 或环境变量 `HUB_FLOW_CG_PYTHON` 指向该 Python。
图状态落目标仓 `.p5d/code/<仓名>.sqlite3`（本地 SQLite 后端），
随仓走、增量 update。依赖缺失或扫不出时变更单明示回退骨架，不冒充。
