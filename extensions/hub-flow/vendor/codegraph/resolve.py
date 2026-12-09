"""Import resolution: per-file import specs -> in-repo targets, plus interface-mismatch candidates.

A target is a file path, or "dir:<directory>" for package-scoped languages (Go packages, Java wildcard imports,
C# namespaces), so one import does not fan out into one edge per file of the package.
Mismatch candidates are only raised where the language makes the imported name statically checkable:
Python `from X import name`, Go `pkg.Name`, Java `import a.b.C` (and `import static a.b.C.m` -> class),
JS/TS named imports. C/C++, Rust and C# imports are resolved for dependencies only.
"""
from __future__ import annotations

import json
import os
import posixpath as pp
import re
from collections import defaultdict
import sys

STDLIB = set(getattr(sys, "stdlib_module_names", ()))


def _strip_json_comments(s: str) -> str:
    s = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", s, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", s)


class Index:
    def __init__(self, root: str, facts: dict[str, dict], all_paths: set[str] | None = None):
        self.root = root
        self.facts = {p: facts[p] for p in sorted(facts)}     # deterministic: map and update must agree
        self.paths = set(facts) | (all_paths or set())
        self.by_dir: dict[str, list[str]] = defaultdict(list)
        for p in facts:
            self.by_dir[pp.dirname(p)].append(p)
        self._python()
        self._go()
        self._java()
        self._js()
        self._c()
        self._rust()
        self._csharp()

    # ------------------------------------------------------------------ indexes
    def _python(self):
        self.py_mod: dict[str, str] = {}
        self.py_name_of: dict[str, str] = {}
        inits = {pp.dirname(p) for p in self.facts if p.endswith("/__init__.py") or p == "__init__.py"}
        for p, f in self.facts.items():
            if f["lang"] != "python":
                continue
            d = pp.dirname(p)
            parts = [] if p.endswith("__init__.py") else [pp.splitext(pp.basename(p))[0]]
            while d and d in inits:
                parts.insert(0, pp.basename(d))
                d = pp.dirname(d)
            name = ".".join(parts)
            if name:
                self.py_mod.setdefault(name, p)
                self.py_name_of[p] = name
        self.py_suffix: dict[str, set[str]] = defaultdict(set)   # namespace packages / src layouts
        for name, p in self.py_mod.items():
            segs = name.split(".")
            for i in range(1, len(segs)):
                self.py_suffix[".".join(segs[i:])].add(p)

    def _go(self):
        self.go_mods = []
        for p in sorted(self.paths):
            if p.endswith("go.mod") and (p == "go.mod" or p.endswith("/go.mod")):
                try:
                    txt = open(os.path.join(self.root, p), encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                m = re.search(r"^module\s+(\S+)", txt, re.M)
                if m:
                    self.go_mods.append((m.group(1).strip('"'), pp.dirname(p)))
        self.go_mods.sort(key=lambda x: -len(x[0]))

    def _java(self):
        self.java_cls: dict[str, str] = {}
        self.java_dups: dict[str, list[str]] = defaultdict(list)   # same FQCN in several build modules
        self.java_pkg: dict[str, set[str]] = defaultdict(set)
        for p, f in self.facts.items():
            if f["lang"] in ("java", "scala") and f.get("package"):
                self.java_pkg[f["package"]].add(pp.dirname(p))
                for t in f.get("top_types", []):
                    self.java_cls.setdefault(f"{f['package']}.{t}", p)
                    self.java_dups[f"{f['package']}.{t}"].append(p)
        # packages that also hold Scala/Kotlin/Groovy sources: their classes cannot be checked by name (Scala has
        # package objects and several top-level types per file; Kotlin/Groovy are not parsed)
        self.java_open: set[str] = set()
        for p in self.paths:
            if p.endswith((".scala", ".kt", ".groovy")):
                m = re.search(r"/(?:scala|kotlin|java|groovy)/(.+)/[^/]+$", "/" + p)
                if m:
                    self.java_open.add(m.group(1).replace("/", "."))
        # packages that exist in the repo only under test source roots: the real classes ship from a main artifact
        # or are generated at build time (e.g. Kafka's org.apache.kafka.common.message.*Data from JSON schemas), so a
        # class missing from the test directory is not evidence of anything
        for pkg, dirs in self.java_pkg.items():
            if all(re.search(r"(^|/)src/(test|it|integration[^/]*|testFixtures)/", d + "/") for d in dirs):
                self.java_open.add(pkg)

    def _js(self):
        self.js_pkgs: dict[str, str] = {}
        self.ts_paths: list[tuple[str, str, list[str]]] = []   # (config dir, baseUrl dir, ...)
        self.ts_alias: list[tuple[str, list[str], str]] = []
        for p in sorted(self.paths):
            b = pp.basename(p)
            if b == "package.json" and "node_modules" not in p and not re.search(r"(^|/)(test|tests|fixtures?|testdata|__tests__)/", p):
                try:
                    d = json.loads(open(os.path.join(self.root, p), encoding="utf-8").read())
                    if isinstance(d, dict) and isinstance(d.get("name"), str):
                        self.js_pkgs.setdefault(d["name"], pp.dirname(p))
                except Exception:  # noqa: BLE001
                    pass
            elif re.fullmatch(r"tsconfig.*\.json|jsconfig\.json", b):
                try:
                    d = json.loads(_strip_json_comments(open(os.path.join(self.root, p), encoding="utf-8").read()))
                    co = d.get("compilerOptions") or {}
                except Exception:  # noqa: BLE001
                    continue
                base = pp.normpath(pp.join(pp.dirname(p), co.get("baseUrl", "."))) if co.get("baseUrl") or co.get("paths") else None
                if base is None:
                    continue
                base = "" if base == "." else base
                cfg_dir = pp.dirname(p)
                for k, vs in (co.get("paths") or {}).items():   # paths apply to files under this tsconfig only
                    self.ts_alias.append((k, [pp.normpath(pp.join(base, v)) for v in vs], cfg_dir))
                self.ts_paths.append((pp.dirname(p), base, []))

    def _c(self):
        self.c_suffix: dict[str, list[str]] = defaultdict(list)
        for p, f in self.facts.items():
            if f["lang"] in ("c", "cpp"):
                segs = p.split("/")
                for i in range(len(segs)):
                    self.c_suffix["/".join(segs[i:])].append(p)

    def _rust(self):
        self.rust_crates: dict[str, str] = {}
        for p in self.paths:
            if pp.basename(p) == "Cargo.toml":
                try:
                    txt = open(os.path.join(self.root, p), encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                m = re.search(r'^\[package\][^\[]*?^name\s*=\s*"([^"]+)"', txt, re.M | re.S)
                if m:
                    self.rust_crates[m.group(1).replace("-", "_")] = pp.join(pp.dirname(p), "src").lstrip("/")

    def _csharp(self):
        self.cs_ns: dict[str, set[str]] = defaultdict(set)
        for p, f in self.facts.items():
            if f["lang"] == "csharp" and f.get("package"):
                self.cs_ns[f["package"]].add(pp.dirname(p))

    # ------------------------------------------------------------------ helpers
    def provides(self, target: str, include_tests: bool = False) -> tuple[set[str], bool]:
        """Names a target offers to importers, and whether it is open (star re-export / __getattr__)."""
        files = self.by_dir.get(target[4:], []) if target.startswith("dir:") else [target]
        names, open_ = set(), False
        for p in files:
            f = self.facts.get(p)
            if not f or (f["test"] and not include_tests and target.startswith("dir:")):
                continue
            names.update(f["provides"])
            open_ = open_ or f["star"] or f["dynamic"] or bool(f.get("skipped")) or bool(f.get("error"))
        return names, open_

    def _js_file(self, base: str) -> str | None:
        cands = [base]
        stem, ext = pp.splitext(base)
        if ext in (".js", ".jsx", ".mjs", ".cjs"):
            cands += [stem + e for e in (".ts", ".tsx", ".d.ts", ".mts", ".cts")]
        cands += [base + e for e in (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs")]
        cands += [pp.join(base, "index" + e) for e in (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs")]
        for c in cands:
            if c in self.facts:
                return c
        return None

    @staticmethod
    def _closest(path: str, cands: list[str]) -> str:
        """Among duplicate definitions, the one sharing the longest path prefix with the importer."""
        if len(cands) == 1:
            return cands[0]
        return min(cands, key=lambda c: (-len(pp.commonpath([path, c])), c))

    # ------------------------------------------------------------------ per language
    def resolve(self, path: str) -> tuple[list[dict], list[dict]]:
        f = self.facts[path]
        fn = getattr(self, "_r_" + f["lang"], None)
        if fn is None:
            return [], []
        edges, probs = [], []
        for imp in f["imports"]:
            for tgt, names, check in fn(path, f, imp):
                if tgt is None or tgt == path:
                    continue
                edges.append({"src": path, "dst": tgt, "line": imp["line"], "kind": imp["kind"],
                              "names": [n for n, _ in names] if names else [], "type_only": bool(imp.get("type_only")),
                              "lazy": bool(imp.get("lazy"))})
                if check:
                    have, open_ = self.provides(tgt, include_tests=f["test"])
                    if not open_:
                        for n in check:
                            if n not in have:
                                probs.append({"src": path, "line": imp["line"], "spec": imp["spec"], "name": n,
                                              "target": tgt, "lang": f["lang"]})
        if f["lang"] == "go" and f["refs"]:
            probs += self._go_refs(path, f, edges)
        return edges, probs

    def _r_python(self, path, f, imp):
        spec = imp["spec"]
        if spec.startswith("."):
            dots = len(spec) - len(spec.lstrip("."))
            me = self.py_name_of.get(path, "")
            pkg = me.split(".") if path.endswith("__init__.py") else me.split(".")[:-1]
            pkg = pkg[: len(pkg) - (dots - 1)] if dots > 1 else pkg
            rest = spec[dots:]
            full = ".".join([*pkg, *([rest] if rest else [])])
        else:
            full = spec
        tgt = self.py_mod.get(full)
        if tgt is None and "." in full and full.split(".")[0] not in STDLIB:
            # src layouts / test roots on sys.path: unique multi-segment suffix only (never `import copy`)
            cands = self.py_suffix.get(full, set())
            tgt = next(iter(cands)) if len(cands) == 1 else None
            full = self.py_name_of.get(tgt, full) if tgt else full
        if imp["kind"] == "module":
            if tgt is None and full.split(".")[0] in self.py_mod:   # `import a.b.c` where only a.b exists
                segs = full.split(".")
                while segs and tgt is None:
                    segs.pop()
                    tgt = self.py_mod.get(".".join(segs)) if segs else None
            yield tgt, [], None
            return
        if tgt is None:
            return
        rest_names, check = [], []
        for a, b in imp["names"]:
            sub = self.py_mod.get(f"{full}.{a}")
            if sub:
                yield sub, [[a, b]], None
            else:
                rest_names.append([a, b])
                check.append(a)
        if rest_names or imp.get("star") or not imp["names"]:
            yield tgt, rest_names, check if not imp.get("star") else None

    def _go_dir(self, spec):
        for mod, d in self.go_mods:
            if spec == mod or spec.startswith(mod + "/"):
                rel = pp.join(d, spec[len(mod) + 1:]) if spec != mod else d
                rel = rel.strip("/")
                return rel if rel in self.by_dir else None
        return None

    def _r_go(self, path, f, imp):
        d = self._go_dir(imp["spec"])
        yield ("dir:" + d) if d is not None else None, [], None

    def _go_refs(self, path, f, edges):
        local: dict[str, str] = {}
        for imp, e in zip([i for i in f["imports"]], [None] * len(f["imports"])):
            d = self._go_dir(imp["spec"])
            if d is None or imp.get("as") in ("_", "."):
                continue
            name = imp.get("as")
            if not name:
                pkgs = {self.facts[p].get("package") for p in self.by_dir[d] if not self.facts[p]["test"]}
                pkgs.discard(None)
                name = next(iter(pkgs)) if len(pkgs) == 1 else imp["spec"].rsplit("/", 1)[-1]
            local[name] = d
        shadow = {x["n"] for x in f["defs"]}
        out, seen = [], set()
        for q, n, line in f["refs"]:
            d = local.get(q)
            if d is None or q in shadow or not n[:1].isupper():
                continue
            have, open_ = self.provides("dir:" + d, include_tests=f["test"])
            if not open_ and n not in have and (q, n) not in seen:
                seen.add((q, n))
                out.append({"src": path, "line": line, "spec": q, "name": n, "target": "dir:" + d, "lang": "go"})
        return out

    def _r_java(self, path, f, imp):
        spec, kind = imp["spec"], imp["kind"]
        if kind == "wildcard":
            if spec in self.java_pkg:
                for d in sorted(self.java_pkg[spec]):
                    yield "dir:" + d, [], None
            elif spec in self.java_cls:
                yield self.java_cls[spec], [], None
            return
        segs = spec.split(".")
        if kind == "static":
            segs = segs[:-1]
        for i in range(len(segs), 0, -1):
            c = ".".join(segs[:i])
            if c in self.java_cls:
                yield self._closest(path, self.java_dups[c]), [], None
                return
        pkg = ".".join(segs[:-1])
        if pkg in self.java_pkg and pkg not in self.java_open and segs[-1][:1].isupper():      # in-repo package, class not declared there
            d = sorted(self.java_pkg[pkg])[0]
            yield "dir:" + d, [[segs[-1], segs[-1]]], [segs[-1]]

    def _r_scala(self, path, f, imp):
        # Scala imports resolve against the shared JVM index (Java and Scala classes); names are not checked
        if imp["kind"] == "class" and imp["spec"] in self.java_pkg:          # import a.b (a package, used as b.X)
            for d in sorted(self.java_pkg[imp["spec"]]):
                yield "dir:" + d, [], None
            return
        for tgt, names, _check in self._r_java(path, f, imp):
            yield tgt, names, None

    def _r_typescript(self, path, f, imp):
        spec = imp["spec"]
        tgt = None
        if spec.startswith("."):
            tgt = self._js_file(pp.normpath(pp.join(pp.dirname(path), spec)))
        else:
            for pat, targets, cfg_dir in self.ts_alias:
                if cfg_dir and not path.startswith(cfg_dir + "/"):
                    continue
                if pat.endswith("*") and spec.startswith(pat[:-1]) or pat == spec:
                    rest = spec[len(pat) - 1:] if pat.endswith("*") else ""
                    for t in targets:
                        tgt = self._js_file(t.replace("*", rest) if "*" in t else t)
                        if tgt:
                            break
                if tgt:
                    break
            if tgt is None:
                for _, base, _ in self.ts_paths:
                    tgt = self._js_file(pp.normpath(pp.join(base, spec)))
                    if tgt:
                        break
            if tgt is None:
                head = spec.split("/")[:2] if spec.startswith("@") else spec.split("/")[:1]
                d = self.js_pkgs.get("/".join(head))
                if d is not None:
                    rest = spec[len("/".join(head)):].lstrip("/")
                    for base in ([pp.join(d, rest), pp.join(d, "src", rest)] if rest else [pp.join(d, "src", "index"), pp.join(d, "index"), d]):
                        tgt = self._js_file(base.strip("/") or ".")
                        if tgt:
                            break
        if tgt is None:
            return
        names = imp.get("names") or []
        check = None
        if tgt.endswith((".ts", ".tsx", ".mts", ".cts")) and not tgt.endswith(".d.ts") and imp["kind"] != "dynamic":
            check = [a for a, _ in names]
        yield tgt, names, check

    _r_javascript = _r_typescript

    def _r_c(self, path, f, imp):
        spec = pp.normpath(imp["spec"])
        local = pp.normpath(pp.join(pp.dirname(path), spec))
        if local in self.facts:
            yield local, [], None
            return
        cands = self.c_suffix.get(spec, [])
        if len(cands) == 1 or (cands and imp["kind"] == "local"):
            yield sorted(cands, key=len)[0], [], None

    _r_cpp = _r_c

    def _rust_mod(self, base_dir, segs):
        for i in range(len(segs), 0, -1):
            stem = pp.join(base_dir, *segs[:i])
            for c in (stem + ".rs", pp.join(stem, "mod.rs")):
                if c in self.facts:
                    return c
        for c in (pp.join(base_dir, "lib.rs"), pp.join(base_dir, "main.rs")):
            if c in self.facts:
                return c
        return None

    def _r_rust(self, path, f, imp):
        segs = imp["spec"].split("::")
        crate_dir = None
        d = pp.dirname(path)
        while True:
            if pp.join(d, "lib.rs") in self.facts or pp.join(d, "main.rs") in self.facts or pp.basename(d) == "src":
                crate_dir = d
                break
            if not d:
                break
            d = pp.dirname(d)
        if segs[0] == "crate" and crate_dir is not None:
            yield self._rust_mod(crate_dir, segs[1:]), [], None
        elif segs[0] in ("super", "self"):
            here = pp.dirname(path)
            if segs[0] == "super" and pp.basename(path) not in ("mod.rs", "lib.rs", "main.rs"):
                pass
            elif segs[0] == "super":
                here = pp.dirname(here)
            yield self._rust_mod(here, segs[1:]), [], None
        elif segs[0] in self.rust_crates:
            yield self._rust_mod(self.rust_crates[segs[0]], segs[1:]), [], None

    def _r_csharp(self, path, f, imp):
        for d in sorted(self.cs_ns.get(imp["spec"], ())):
            yield "dir:" + d, [], None


def resolve_all(index: Index, paths=None) -> tuple[list[dict], list[dict]]:
    edges, probs = [], []
    for p in (paths if paths is not None else index.facts):
        e, pr = index.resolve(p)
        edges += e
        probs += pr
    return edges, probs
