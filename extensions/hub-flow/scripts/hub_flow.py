#!/usr/bin/env python3
"""hub-flow: 中枢协同层工件工具（SDD v2 文件式任务流口径）。

子命令:
  sync    读 feature 的 tasks.md 完成度与 converge 结论，产出状态流转记录
  change  立变更单：冻结 + spec_version 递增 + 影响清单（默认骨架；
          --impact-from-codegraph 时由 vendored codegraph 扫码算出）
  triage  立失败分型单骨架；给定 --kind 时按分型回写状态

纪律（SDD v2 定稿）:
  - 无证据不流转: 每条 transition 必须带 evidence 文件路径且文件须存在。
  - 状态命名对齐 grokworkflow 英文状态机；中文名为注释口径。
  - 影响清单默认只给骨架，条目由人裁定后填，工具不自动编造；
    --impact-from-codegraph 时影响条目由 codegraph 扫码算出并逐项带
    依赖边证据（处置仍由人裁定）；扫不出/未建图时明示回退骨架，
    不许假装算过。

状态文件: <feature>/hub-state.json（机器面，含 transitions 流转记录）。
仅用标准库，Python >= 3.11。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

STATES = {
    "clarifying": "澄清中",
    "dispatched": "待领取",
    "claimed": "已领取/进行中",
    "testing": "待测试/测试中",
    "submitted": "待验收",
    "accepted": "验收通过",
    "completed": "已完成",
    "closed": "已闭环",
    "blocked": "已阻塞",
    "changing": "变更中（冻结）",
    "spec-pending": "规范待改",
    "superseded": "已取代",
    "cancelled": "已取消",
}

# 显式流转的合法边（sync 的证据驱动流转另按证据规则）
LEGAL = {
    "clarifying": {"dispatched", "cancelled"},
    "dispatched": {"claimed", "blocked", "cancelled", "changing"},
    "claimed": {"testing", "submitted", "blocked", "changing", "spec-pending", "cancelled"},
    "testing": {"submitted", "claimed", "spec-pending", "blocked", "changing"},
    "submitted": {"accepted", "claimed", "spec-pending", "blocked", "changing"},
    "accepted": {"completed", "changing", "blocked"},
    "completed": {"closed", "changing"},
    "closed": {"changing"},
    "blocked": {"dispatched", "claimed", "testing", "submitted", "cancelled"},
    "changing": {"dispatched", "claimed", "submitted", "superseded"},
    "spec-pending": {"changing", "dispatched", "claimed"},
    "superseded": set(),
    "cancelled": set(),
}

STATE_FILE = "hub-state.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "item"


def load_state(feature: Path) -> dict:
    p = feature / STATE_FILE
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {
        "feature": feature.name,
        "state": None,
        "spec_version": 1,
        "claimed_by": None,
        "frozen": False,
        "evidence": [],
        "transitions": [],
    }


def save_state(feature: Path, st: dict) -> None:
    p = feature / STATE_FILE
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def add_transition(st: dict, frm, to: str, operator: str, evidence: list[str], note: str = "") -> dict:
    tr = {
        "ts": now_iso(),
        "operator": operator,
        "from": frm,
        "to": to,
        "evidence": evidence,
        "note": note,
    }
    st["transitions"].append(tr)
    st["state"] = to
    for ev in evidence:
        if ev not in st["evidence"]:
            st["evidence"].append(ev)
    return tr


def require_evidence_files(paths: list[str]) -> list[str]:
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        print(f"拒绝流转: 证据文件不存在: {missing}（无证据不流转）", file=sys.stderr)
        sys.exit(2)
    return paths


def parse_tasks(feature: Path) -> tuple[int, int, Path]:
    tasks = feature / "tasks.md"
    if not tasks.exists():
        print(f"错误: {tasks} 不存在", file=sys.stderr)
        sys.exit(2)
    text = tasks.read_text(encoding="utf-8")
    done = len(re.findall(r"^\s*- \[x\]", text, re.M | re.I))
    todo = len(re.findall(r"^\s*- \[ \]", text, re.M))
    return done, done + todo, tasks


def find_converge_evidence(feature: Path) -> Path | None:
    """在 feature 目录内找 converge 终判工件（Converged 结论须落盘才算证据）。"""
    for cand in sorted(feature.glob("*converge*")):
        if cand.is_file() and "Converged" in cand.read_text(encoding="utf-8", errors="ignore"):
            return cand
    vlog = feature / "validation-log.md"
    if vlog.exists() and re.search(r"Converged", vlog.read_text(encoding="utf-8", errors="ignore")):
        return vlog
    return None


def cmd_sync(args: argparse.Namespace) -> int:
    feature = Path(args.feature).resolve()
    st = load_state(feature)
    done, total, tasks_path = parse_tasks(feature)
    evidence: list[str] = [str(tasks_path)]
    converge = None
    if args.converge_evidence:
        converge = Path(args.converge_evidence).resolve()
        if not converge.exists() or "Converged" not in converge.read_text(encoding="utf-8", errors="ignore"):
            print("拒绝流转: --converge-evidence 须为含 Converged 终判的落盘文件", file=sys.stderr)
            return 2
    else:
        converge = find_converge_evidence(feature)

    # 证据可支持的最高状态
    if total == 0:
        supported = "dispatched"
    elif done == 0:
        supported = "dispatched"
    elif done < total:
        supported = "claimed"
    elif converge is not None:
        supported = "accepted"
        evidence.append(str(converge))
    else:
        supported = "submitted"

    target = args.to or supported
    # 证据门: 目标状态不得高于证据支持; 已完成/已闭环必须显式证据
    order = ["clarifying", "dispatched", "claimed", "testing", "submitted", "accepted", "completed", "closed"]
    if target in order and supported in order and order.index(target) > order.index(supported):
        print(
            f"拒绝流转: 证据只支持到 {supported}（tasks {done}/{total}"
            f"{'，有 converge 终判' if converge else '，无 converge 终判'}），"
            f"不许写 {target}。无证据不流转。",
            file=sys.stderr,
        )
        return 2
    if target in ("completed", "closed"):
        extra = require_evidence_files(args.signoff_evidence or [])
        if not extra:
            print(f"拒绝流转: {target} 必须经 --signoff-evidence 提供验收/闭环证据文件", file=sys.stderr)
            return 2
        evidence.extend(extra)
    require_evidence_files(evidence)

    cur = st["state"]
    if cur == target:
        print(json.dumps({"feature": st["feature"], "state": cur, "changed": False,
                          "tasks": f"{done}/{total}", "note": "状态未变，未新增流转记录"},
                         ensure_ascii=False))
        return 0
    if cur is not None and target not in LEGAL.get(cur, set()) and args.to:
        print(f"拒绝流转: {cur} -> {target} 不在合法流转边内", file=sys.stderr)
        return 2
    tr = add_transition(st, cur, target, args.operator, evidence,
                        note=args.note or f"sync: tasks {done}/{total}"
                        + ("，converge=Converged" if converge else "，无 converge 终判"))
    if args.claimed_by:
        st["claimed_by"] = args.claimed_by
    save_state(feature, st)
    print(json.dumps({"feature": st["feature"], "changed": True, "transition": tr,
                      "tasks": f"{done}/{total}", "spec_version": st["spec_version"]},
                     ensure_ascii=False))
    return 0


def next_seq(directory: Path, prefix: str, date: str) -> int:
    n = 0
    if directory.exists():
        for p in directory.glob(f"{prefix}-{date}-*"):
            m = re.match(rf"{prefix}-{date}-(\d+)", p.name)
            if m:
                n = max(n, int(m.group(1)))
    return n + 1


IMPACT_TABLE_HEAD = """| # | 受影响对象（task / 契约 / 文件） | 影响层级 | 处置（再生 / 冻结 / 不动） |
|---|---|---|---|
| 1 | （待填） | （待填） | （待填） |"""


def _mname(key: str) -> str:
    return key if key else "(root)"


def _impact_skeleton() -> str:
    return f"""## 影响清单（骨架）

> 纪律: 本节只给骨架。受影响条目由人对照依赖图与契约裁定后逐条填入，
> 工具不自动编造影响条目。未裁定前不许动规范链。

{IMPACT_TABLE_HEAD}"""


def _impact_failed(error: str) -> str:
    return f"""## 影响清单（骨架——codegraph 扫码未完成，明示回退）

> ⚠ 本单要求 --impact-from-codegraph 扫码计算影响，但未能完成：{error}
> 影响清单已回退骨架模式：以下条目由人裁定后填，**没有任何条目是扫码算出的**，
> 不许把本单当作已做过依赖分析。未裁定前不许动规范链。

{IMPACT_TABLE_HEAD}"""


def _impact_computed(imp: dict) -> str:
    g = imp["graph"]
    targets = "；".join(f"`{t['file']}`（模块 `{_mname(t['module'])}`）" for t in imp["targets"])
    lines = ["""## 影响清单（codegraph 扫码算出）

> 来源: vendored codegraph（P5D 集成版，作者 高斯）对目标仓扫码建图，
> 由 detect.transitive_dependents 沿模块依赖边反向传递计算；每项证据
> 为到达该模块的依赖边链。处置列仍由人裁定后填——工具只给影响事实。""",
             f"> 仓: `{imp['repo']}` @ {imp.get('head') or '（无 git head）'}；"
             f"图: {g['modules']} 模块 / {g['module_edges']} 条模块边 / {g['files']} 文件 / {g['file_edges']} 条文件 import 边；"
             f"建图方式: {imp['build_mode']}。",
             f"> 变更目标文件: {targets}。",
             ""]
    items = imp["impact"]
    if not items:
        lines.append("扫码结论: 图上没有任何模块（传递）依赖目标模块——影响为零是扫码算出的结论，不是未算。")
    else:
        lines.append("| # | 受影响模块 | 影响层级 | 证据（依赖边链） | 处置（待裁定） |")
        lines.append("|---|---|---|---|---|")
        for i, it in enumerate(items, 1):
            chain = " → ".join(
                f"`{_mname(h['from'])}` →(import×{h['weight']}" + (f"，lazy×{h['lazy_weight']}" if h['lazy_weight'] else "") + ")"
                for h in it["chain"])
            last = it["chain"][-1]
            ev = f"{chain} `{_mname(last['to'])}`"
            if it.get("file_edges"):
                fe = "；".join(f"{e['src']}:{e['line']} → {e['dst']}"
                               + (f"（{', '.join(e['names'])}）" if e["names"] else "")
                               for e in it["file_edges"])
                ev += f"<br>文件边: {fe}"
                if it.get("file_edges_total", 0) > len(it["file_edges"]):
                    ev += f"（共 {it['file_edges_total']} 条）"
            level = "直接依赖" if it["distance"] == 1 else f"传递依赖（{it['distance']} 跳）"
            lines.append(f"| {i} | `{_mname(it['module'])}` | {level} | {ev} | （待裁定） |")
    hot = imp.get("hot_findings") or []
    if hot:
        lines += ["", "### codegraph change_impact 提示（热点共变，检测器原文）", ""]
        lines += [f"- {h['summary']}" for h in hot]
    return "\n".join(lines)


def render_impact(impact: dict | None) -> str:
    if impact is None:
        return _impact_skeleton()
    if not impact.get("ok"):
        return _impact_failed(impact.get("error") or "未知原因")
    return _impact_computed(impact)


def run_codegraph_impact(args, feature: Path) -> dict:
    """子进程跑 scripts/codegraph_impact.py 算影响; 一切失败收成 {ok: False}。"""
    repo = getattr(args, "repo", None)
    if not repo:
        r = subprocess.run(["git", "-C", str(feature), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True)
        repo = r.stdout.strip() if r.returncode == 0 else os.getcwd()
    script = Path(__file__).resolve().parent / "codegraph_impact.py"
    python = getattr(args, "cg_python", None) or os.environ.get("HUB_FLOW_CG_PYTHON") or sys.executable
    cmd = [python, str(script), "--repo", repo]
    for tf in getattr(args, "target_file", None) or []:
        cmd += ["--target-file", tf]
    if getattr(args, "cg_db", None):
        cmd += ["--db", args.cg_db]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "codegraph 扫码超时（1800s）"}
    lines = (r.stdout or "").strip().splitlines()
    if lines:
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError:
            pass
    return {"ok": False, "error": f"对接脚本无有效输出（exit {r.returncode}）: {(r.stderr or '')[-400:]}"}


def write_change(feature: Path, st: dict, args, kind: str = "change", impact: dict | None = None) -> Path:
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    chg_dir = feature / "changes"
    chg_dir.mkdir(exist_ok=True)
    seq = next_seq(chg_dir, "CHG", date)
    slug = slugify(args.title)
    path = chg_dir / f"CHG-{date}-{seq:02d}-{slug}.md"
    impact_section = render_impact(impact)
    body = f"""# 变更单 {path.stem}

- 类型: {kind}（change=需求变更 / bug / spec-fix=规范缺陷回溯）
- 关联 feature: {feature.name}
- 发起人: {args.operator}
- 发起时间: {now_iso()}
- 变更后 spec_version: {st['spec_version']}

## 变更描述

{args.description or '（待填）'}

## 起点定位（机器提名、人裁定后填）

- proposal 层: （待填）
- design 层: （待填）
- tasks 层: （待填）
- code 层: （待填）

{impact_section}

## 冻结与解冻

- 冻结: 本单生效时 feature 置「变更中」（changing），冻结期间不许按旧规范施工、不许交活送测。
- 解冻条件: 规范链自上而下更新完成、受影响任务按新版再生后，由验收方在本单标注解冻并回写状态。

## 流转记录

- 立单即一条 transition，证据=本文件。
"""
    path.write_text(body, encoding="utf-8")
    return path


def cmd_change(args: argparse.Namespace) -> int:
    feature = Path(args.feature).resolve()
    st = load_state(feature)
    cur = st["state"]
    impact = None
    if getattr(args, "impact_from_codegraph", False):
        if not (getattr(args, "target_file", None) or []):
            impact = {"ok": False, "error": "未提供 --target-file：没有目标文件就算不出影响"}
        else:
            impact = run_codegraph_impact(args, feature)
    st["spec_version"] = int(st.get("spec_version", 1)) + 1
    path = write_change(feature, st, args, kind=args.kind, impact=impact)
    freeze_states = {"claimed", "testing", "submitted", "accepted", "completed", "closed"}
    if cur in freeze_states:
        st["frozen"] = True
        tr = add_transition(st, cur, "changing", args.operator, [str(path)],
                            note=f"变更单 {path.name} 立单冻结，spec_version -> {st['spec_version']}")
    else:
        tr = add_transition(st, cur, cur or "dispatched", args.operator, [str(path)],
                            note=f"变更单 {path.name} 立单（当前状态 {cur} 不冻结），spec_version -> {st['spec_version']}")
        if cur is None:
            st["state"] = "dispatched"
    save_state(feature, st)
    out = {"change_file": str(path), "spec_version": st["spec_version"],
           "frozen": st["frozen"], "transition": tr}
    if impact is not None:
        out["impact"] = ({"ok": True, "affected_modules": len(impact["impact"]),
                          "graph": impact["graph"], "build_mode": impact["build_mode"]}
                         if impact.get("ok") else {"ok": False, "error": impact.get("error")})
    print(json.dumps(out, ensure_ascii=False))
    return 0


TRIAGE_CHECKLIST = """## 判定要点清单（测试方提名、验收方裁定；有争议最多复核一轮）

- [ ] 失败断言指向的实现输出，与当前规范条文逐条比对过
- [ ] 规范条文存在且无歧义，实现输出不符合条文 → 倾向「代码 bug」
- [ ] 规范条文缺失 / 自相矛盾 / 验收条目不可执行 → 倾向「规范缺陷」
- [ ] 失败可稳定复现，复现步骤与证据文件已附
- [ ] 已排除环境与数据问题（非实现、非规范）
"""


def cmd_triage(args: argparse.Namespace) -> int:
    feature = Path(args.feature).resolve()
    st = load_state(feature)
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    tri_dir = feature / "triage"
    tri_dir.mkdir(exist_ok=True)
    seq = next_seq(tri_dir, "TRIAGE", date)
    slug = slugify(args.title)
    path = tri_dir / f"TRIAGE-{date}-{seq:02d}-{slug}.md"
    kind_line = args.kind or "（未提名）"
    body = f"""# 失败分型单 {path.stem}

- 关联 feature: {feature.name}
- 提名人（测试方）: {args.operator}
- 时间: {now_iso()}
- 分型提名: {kind_line}

## 失败现象

{args.failure or '（待填）'}

## 证据

- 测试/验收报告: {args.evidence or '（未附——未附证据的分型只立骨架，不许据此流转状态）'}

{TRIAGE_CHECKLIST}
## 分型与后续路径（二选一，裁定后勾选）

- [ ] **代码 bug**: 实现不符合规范 → 任务回「进行中」（claimed）修代码，计失败次数；规范不动。
- [ ] **规范缺陷**: 条文缺失/矛盾/不可执行 → 自动立 spec-fix 变更单走变更流程，关联任务置「规范待改」（spec-pending），等规范链更新。

## 裁定（验收方）

- 裁定结论: （待填）
- 裁定人: （待填）
- 裁定时间: （待填）
"""
    path.write_text(body, encoding="utf-8")
    result: dict = {"triage_file": str(path), "kind": args.kind, "transition": None}
    if args.kind:
        if not args.evidence:
            print("拒绝流转: 给出 --kind 分型结论必须同时给 --evidence 证据文件（无证据不流转）", file=sys.stderr)
            return 2
        require_evidence_files([args.evidence])
        cur = st["state"]
        if args.kind == "code-bug":
            tr = add_transition(st, cur, "claimed", args.operator, [str(path), args.evidence],
                                note=f"分型=代码 bug（{path.name}），回进行中修代码")
        else:  # spec-defect
            tr = add_transition(st, cur, "spec-pending", args.operator, [str(path), args.evidence],
                                note=f"分型=规范缺陷（{path.name}），置规范待改并立 spec-fix 变更单")
            save_state(feature, st)
            sub = argparse.Namespace(title=f"spec-fix for {args.title}", description="由失败分型自动生成: " + path.name,
                                     operator=args.operator)
            st["spec_version"] = int(st.get("spec_version", 1)) + 1
            chg = write_change(feature, st, sub, kind="spec-fix")
            result["spec_fix_change"] = str(chg)
            st["transitions"].append({
                "ts": now_iso(), "operator": args.operator, "from": "spec-pending",
                "to": "spec-pending", "evidence": [str(chg)],
                "note": f"spec-fix 变更单 {chg.name} 已立，spec_version -> {st['spec_version']}",
            })
        result["transition"] = tr
    save_state(feature, st)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="hub_flow", description="中枢协同层工件工具（SDD v2 口径）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("sync", help="状态同步: 按 tasks 完成度 + converge 证据产出流转记录")
    p.add_argument("feature")
    p.add_argument("--operator", default="hub-flow")
    p.add_argument("--to", choices=sorted(STATES), default=None)
    p.add_argument("--converge-evidence", default=None)
    p.add_argument("--signoff-evidence", action="append", default=None)
    p.add_argument("--claimed-by", default=None)
    p.add_argument("--note", default="")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("change", help="立变更单: 冻结 + spec_version 递增 + 影响清单（骨架或 codegraph 扫码）")
    p.add_argument("feature")
    p.add_argument("--title", required=True)
    p.add_argument("--description", default="")
    p.add_argument("--kind", choices=["change", "bug", "spec-fix"], default="change")
    p.add_argument("--operator", default="hub-flow")
    p.add_argument("--impact-from-codegraph", action="store_true",
                   help="用 vendored codegraph 对目标仓扫码建图, 把传递依赖影响算进影响清单（逐项带依赖边证据）; 扫不出明示回退骨架")
    p.add_argument("--repo", default=None, help="目标代码仓（默认: feature 所在 git 仓根）")
    p.add_argument("--target-file", action="append", default=None,
                   help="变更目标文件（仓内相对路径, 可重复）; --impact-from-codegraph 时必填")
    p.add_argument("--cg-db", default=None, help="codegraph 图状态文件（默认 <repo>/.p5d/code/<仓名>.sqlite3）")
    p.add_argument("--cg-python", default=None,
                   help="跑 codegraph 的 Python（须装 pyyaml + tree-sitter-language-pack; 或用环境变量 HUB_FLOW_CG_PYTHON）")
    p.set_defaults(fn=cmd_change)

    p = sub.add_parser("triage", help="失败分型: 立分型单骨架; 给 --kind 时按分型回写状态")
    p.add_argument("feature")
    p.add_argument("--title", required=True)
    p.add_argument("--failure", default="")
    p.add_argument("--evidence", default=None)
    p.add_argument("--kind", choices=["code-bug", "spec-defect"], default=None)
    p.add_argument("--operator", default="hub-flow")
    p.set_defaults(fn=cmd_triage)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
