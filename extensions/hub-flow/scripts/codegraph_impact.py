#!/usr/bin/env python3
"""hub-flow 对接 vendored codegraph: 对目标仓扫码建图, 算变更影响。

流程（全部跑 vendored codegraph 原码, 不改其算法）:
  1. codegraph.core.map_repo 建图; 已有同仓图状态时走 core.update 增量。
     存储后端在运行时换成本扩展的 local_store（SQLite, 同 Store 接口）——
     原 PG 后端依赖 P5D 运行面, 普通席位机没有; 详见 vendor/PROVENANCE.md。
  2. 目标文件 -> 所属模块（图上的 file->module 映射）。
  3. codegraph.detect.transitive_dependents 沿模块依赖边反向传递,
     得受影响模块全集; 每项证据 = 到达它的依赖边链（模块边权重 +
     直接依赖的文件级 import 边 src:line -> dst）。
  4. codegraph.detect.change_impact 的热点共变 findings 一并附上。

stdout 输出一行 JSON。任何一步失败输出 {"ok": false, "error": ...} 并
exit 3 —— 调用方据此回退骨架并明示, 绝不冒充算过。

依赖: pyyaml, tree-sitter-language-pack（codegraph 原要求）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import deque
from pathlib import Path


def fail(msg: str) -> int:
    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
    return 3


def mname(key: str) -> str:
    return key if key else "(root)"


def main() -> int:
    ap = argparse.ArgumentParser(prog="codegraph_impact")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--target-file", action="append", required=True,
                    help="仓内相对路径（或绝对路径）, 可重复")
    ap.add_argument("--db", default=None, help="图状态文件（默认 <repo>/.p5d/code/<仓名>.sqlite3）")
    ap.add_argument("--max-file-edges", type=int, default=3)
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        return fail(f"目标仓不存在: {repo}")

    scripts_dir = Path(__file__).resolve().parent
    vendor = scripts_dir.parent / "vendor"
    sys.path.insert(0, str(vendor))
    sys.path.insert(0, str(scripts_dir))

    try:
        import yaml  # noqa: F401
        import tree_sitter_language_pack as tslp
    except ImportError as e:
        return fail(f"codegraph 运行时依赖缺失: {e.name}（需 pyyaml + tree-sitter-language-pack 1.x, 见 vendor/PROVENANCE.md）")
    if not hasattr(tslp, "get_parser"):
        return fail("tree_sitter_language_pack 版本不兼容: 无 get_parser（2.x 已改 API）——须装 1.x（如 1.29.0）, 见 vendor/PROVENANCE.md")

    try:
        from codegraph import core as C
        from codegraph import detect as D
        from local_store import Store as LocalStore
    except ImportError as e:
        return fail(f"vendored codegraph 导入失败: {e}")

    # 运行时换存储后端（vendored 代码零改动）: core 内部以模块全局名 Store
    # 实例化, 换成本地 SQLite 实现同一接口的类。
    C.Store = LocalStore

    db = args.db or str(repo / ".p5d" / "code" / f"{repo.name}.sqlite3")

    mode = "map"
    try:
        st0 = LocalStore(db)
        same_repo = st0.meta().get("repo") == str(repo)
        st0.close()
    except Exception:  # noqa: BLE001
        same_repo = False
    try:
        if same_repo:
            mode = "update"
            try:
                C.update(db)
            except Exception:  # noqa: BLE001  增量失败不硬撑, 全量重建
                mode = "map(增量失败后全量重建)"
                C.map_repo(str(repo), db)
        else:
            C.map_repo(str(repo), db)
    except Exception as e:  # noqa: BLE001
        return fail(f"codegraph 建图失败（{mode}）: {type(e).__name__}: {e}")

    st = LocalStore(db)
    meta = st.meta()
    mods = st.modules()
    medges = st.medges()
    fidx = st.file_index()
    file_mod = {p: m for p, (_, m) in fidx.items()}

    targets, unresolved = [], []
    for tf in args.target_file:
        rel = tf
        if os.path.isabs(rel):
            rel = os.path.relpath(rel, repo)
        rel = rel.replace(os.sep, "/")
        mod = file_mod.get(rel)
        if mod is None:
            unresolved.append(rel)
        else:
            targets.append({"file": rel, "module": mod})
    if unresolved:
        return fail(f"目标文件未被扫码建图覆盖（不在图上）: {unresolved}——不许假装算过, 请确认文件是受支持语言的源码且已入库")
    target_mods = {t["module"] for t in targets}

    # 反向传递: rev[b] = [(a, edge)] 表示 a 依赖 b（a import b）
    rev: dict[str, list] = {}
    for (a, b), v in medges.items():
        if v.get("weight") or v.get("lazy_weight"):
            rev.setdefault(b, []).append((a, v))
    dist: dict[str, int] = {}
    via: dict[str, tuple] = {}  # module -> (它依赖的下一跳模块, 边) 朝向目标方向
    dq = deque()
    for m in target_mods:
        dist[m] = 0
        dq.append(m)
    while dq:
        cur = dq.popleft()
        for a, v in sorted(rev.get(cur, []), key=lambda x: x[0]):
            if a not in dist:
                dist[a] = dist[cur] + 1
                via[a] = (cur, v)
                dq.append(a)

    all_edges = st.edges()
    impact = []
    for m in sorted((m for m in dist if m not in target_mods), key=lambda m: (dist[m], m)):
        # 证据链: m -> ...(依赖边)... -> 目标模块
        chain, node = [], m
        while node not in target_mods:
            nxt, v = via[node]
            chain.append({"from": node, "to": nxt,
                          "weight": v.get("weight", 0), "lazy_weight": v.get("lazy_weight", 0),
                          "type_weight": v.get("type_weight", 0)})
            node = nxt
        item = {"module": m, "distance": dist[m], "chain": chain,
                "fan_in": mods.get(m, {}).get("fan_in"), "churn_commits": mods.get(m, {}).get("churn_commits")}
        if dist[m] == 1:
            tmod = chain[-1]["to"]
            fe = [{"src": e["src"], "line": e["line"], "dst": e["dst"], "names": e["names"][:6]}
                  for e in all_edges
                  if file_mod.get(e["src"]) == m and file_mod.get(e["dst"]) == tmod]
            item["file_edges"] = fe[: args.max_file_edges]
            item["file_edges_total"] = len(fe)
        impact.append(item)

    hot = []
    try:
        for f in D.change_impact(mods, medges):
            fmods = set(f.get("modules") or []) | set((f.get("detail") or {}).get("merged_modules") or [])
            if fmods & target_mods:
                hot.append({"kind": f["kind"], "summary": f["summary"], "evidence": f.get("evidence") or []})
    except Exception as e:  # noqa: BLE001  热点检测失败不拖垮主结果, 但要留痕
        hot = [{"kind": "change_impact_error", "summary": f"change_impact 检测器异常: {e}", "evidence": []}]

    out = {
        "ok": True,
        "engine": "codegraph (vendored, P5D 集成版; 作者 高斯)",
        "repo": str(repo),
        "head": meta.get("head"),
        "mapped_at": meta.get("mapped_at") or meta.get("updated_at"),
        "build_mode": mode,
        "graph": {"modules": len(mods),
                  "module_edges": sum(1 for v in medges.values() if v.get("weight") or v.get("lazy_weight")),
                  "files": len(fidx), "file_edges": len(all_edges)},
        "targets": targets,
        "impact": impact,
        "hot_findings": hot,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
