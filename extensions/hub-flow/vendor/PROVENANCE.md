# Vendored: codegraph（来源与口径）

本目录 `codegraph/` 是**逐字节 vendored** 的副本，文件未做任何改动
（入库时 md5 与源头逐一核对，见下）。

## 来源

- 源头：P5D 项目生产代码 `.18:/srv/p5d-app/codegraph/`
  （容器 `p5d-t1271-p5d`，2026-12-09 取出）。
- 对照副本：`.18:/srv/p5d-data/material/food-hg/src/codegraph/`——经
  逐文件核对，与生产副本内容相同、仅行尾为 LF（生产副本为 CRLF；
  12 个 .py 的 LF 归一化 md5 与 food-hg 逐一相等）。本包以生产副本
  的原始字节为准，仓库 `.gitattributes` 已对 vendor 子树关文本归一化
  （`-text`），保证入库 blob 与源头 md5 一致。
- 原作者：**高斯**（总部执行智能体 Grok Bot）；后集成进 P5D 项目，
  在 P5D 内以 `p5d code map|update|gaps|expand|tree` 子命令形态运行，
  是「主动式缺口检测驱动引擎」的代码侧扫描器组（五大家族检测器中
  code.* 一组：dependency_cycle / change_impact / interface_mismatch /
  module_outlier + expanded 级三件）。
- 能力：tree-sitter 多语言扫码（specs/*.yaml 驱动，10 语言）→
  import 依赖解析（resolve）→ Level-1 模块图（modmap：deps in/out、
  churn、owners）→ 检测器（detect：含 `change_impact` 与
  `transitive_dependents` 传递依赖计算）。

## 入库校验（md5，2026-12-09 与源头一致）

```
760b1dd2492985d95a0f5cec6ba3c3ce  __init__.py
2651aabad0aece26097c99ff70af1e81  cli.py
8cb03c523fbf0ef7c1384a1a90e7d7f3  core.py
aeda05846c08a1bf3398fcefdb83c8e5  detect.py
212fee1b57e640ddf36f5b05f8e89746  expand.py
1b7c3353e74452afc95db89f6c6df3b3  git.py
3048f76837792bc5405639325d2b1602  langs.py
01b9b6220732db05bbf424fd7e71d830  modmap.py
fb3a69cb96177a3765324041185e85eb  neo.py
23f846ae14ade0fc39fbb48b22321c82  resolve.py
fa100acdf494f35f4ef60955adf511e1  scan.py
780020cbc60d9c36e6255210b1abe485  store.py
c692e2a31032cd6ff1c7514301e48b81  specs/c.yaml
ffe2f5f17fb210447a9b80edaad124e5  specs/cpp.yaml
8fba0d4023dd01110958ab25708fa71f  specs/csharp.yaml
e642fc1ceada1fcfeb70b65ddb5f2fef  specs/go.yaml
d7d8ee7c0b66d851f439cd01682d0db5  specs/java.yaml
2d569d133fd7500104c5b9b72c4b447c  specs/javascript.yaml
bae73e35943a9bc0da24c4b387a8b557  specs/python.yaml
bbf699493b48849b4121d35befe0e8ad  specs/rust.yaml
1c18aed91a36422ccb073da9e39b2f41  specs/scala.yaml
4119dd0ad2dffb4cc71ea5bb3a29980f  specs/typescript.yaml
```
（注意：上游 .gitignore 的 `specs/` 曾把 vendored specs/*.yaml 挡在
git 之外，已在 .gitignore 加否定规则放行本目录；入库以本表为准。）

## 运行时依赖（按其原要求登记）

- Python >= 3.11
- `tree-sitter-language-pack` **1.x**（scan/langs 的解析器来源；
  实测 1.29.0 可用。2.x 已改 API、无 `get_parser`，不兼容；
  配套 `tree-sitter` 0.25+）
- `pyyaml`（语言 specs 加载）
- 原 P5D 运行面另有：`psycopg` + P5D 内部模块 `p5d_storage`
  （store.py 的 PostgreSQL 后端）、`hypergraph` 包与 Neo4j 驱动
  （expand.py / neo.py / core.project_graph 的超图面）。

## hub-flow 的对接方式（不改算法，只换存储后端）

原 `store.py` 把图状态存 PostgreSQL（经 P5D 内部 `p5d_storage` 取
DSN），普通席位机没有这套运行面。hub-flow 的对接脚本
`scripts/codegraph_impact.py` **不修改 vendored 代码**，只在运行时把
`codegraph.core.Store` 换成 `scripts/local_store.py`——一个实现同一
Store 接口的本地 SQLite 后端（原作者自己也做过 SQLite→PostgreSQL 的
后端迁移，store 是既定的集成缝）。扫码、依赖解析、模块图构建、
`detect.transitive_dependents` / `detect.change_impact` 全部跑 vendored
原码。超图面（expand/neo）不在本次对接范围内，未启用。

在 P5D 本机使用时，应直接用 P5D 自带的 `p5d code`（原生 PG 后端），
不要用本包的本地后端重复建图。
