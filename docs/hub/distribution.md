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
| `extensions/hub-flow/` | Extension v1.0.0 | 状态同步 / 变更单 / 失败分型三命令 + 确定性脚本 `scripts/hub_flow.py` |
| `presets/hub-team/` | Preset v1.0.0 | 章程要点入宪法模板、技术方案与选型调研入 plan 模板、溯源区入 spec 模板、证据注记入 tasks 模板（均为 append） |
