"""One source file -> facts (definitions, imports, references, exported interface). Runs in worker processes."""
from __future__ import annotations

import hashlib
import re

from . import langs as L

MAX_BYTES = 2_000_000          # generated blobs above this are counted, not parsed
GENERATED = re.compile(rb"Code generated .{0,80}DO NOT EDIT|@generated|\bauto-?generated\b|\bDO NOT EDIT\b", re.I)
REQUIRE = re.compile(r"""(?:require|import)\(\s*['"]([^'"]+)['"]\s*\)""")


def _t(n) -> str:
    return n.text.decode("utf-8", "replace")


def _owns(scope, name_node) -> bool:
    """True if `scope` is the definition of `name_node` (the name sits outside its body), e.g. a C
    function_definition whose declarator holds the name, or a Python def whose name precedes the body."""
    body = scope.child_by_field_name("body")
    return body is None or name_node.start_byte < body.start_byte


def _scope_depth(node, scope_nodes: set) -> tuple[int, str | None, object]:
    """Scope ancestors enclosing a definition (not counting the definition itself), the nearest one's type,
    and the definition node."""
    depth, first, p, defn = 0, None, node.parent, None
    while p is not None:
        if p.type in scope_nodes:
            if defn is None and _owns(p, node):
                defn = p
            else:
                depth += 1
                first = first or p.type
        p = p.parent
    return depth, first, defn if defn is not None else node.parent


def _exported(rule: str, name: str, node, path: str, all_names: set | None) -> bool:
    decl = node.parent
    if rule == "not_underscore":
        return name in all_names if all_names is not None else not name.startswith("_")
    if rule == "capitalized":
        return name[:1].isupper()
    if rule == "public_modifier":
        d = decl
        while d is not None and d.type in ("variable_declarator",):
            d = d.parent
        mods = [c for c in (d.children if d is not None else []) if c.type in ("modifiers", "modifier")]
        if any("public" in _t(m) for m in mods):
            return True
        p = d.parent if d is not None else None  # interface members are implicitly public
        while p is not None and p.type not in ("interface_declaration", "class_declaration", "program",
                                                "compilation_unit"):
            p = p.parent
        return p is not None and p.type == "interface_declaration"
    if rule == "export_keyword":
        p, k = decl, 0
        while p is not None and k < 4:
            if p.type == "export_statement":
                return True
            p, k = p.parent, k + 1
        return False
    if rule == "not_private":     # Scala: public unless private/private[x]/protected
        d = decl
        mods = [c for c in (d.children if d is not None else []) if c.type == "modifiers"]
        return not any(_t(m).startswith(("private", "protected")) or " private" in _t(m) for m in mods)
    if rule == "pub_keyword":
        return any(c.type == "visibility_modifier" for c in (decl.children if decl is not None else []))
    if rule == "c_linkage":
        if path.endswith((".h", ".hpp", ".hh", ".hxx")):
            return True
        d = decl
        while d is not None and d.type not in ("function_definition", "declaration"):
            d = d.parent
        return d is None or not any(c.type == "storage_class_specifier" and _t(c) == "static" for c in d.children)
    return True


def _python_all(gram, lang, root) -> set | None:
    caps = L.captures(gram, lang, "dunder_all", root)
    for n, v in zip(caps.get("n", []), caps.get("v", [])):
        if _t(n) == "__all__" and n.parent is not None and n.parent.parent is not None \
                and n.parent.parent.parent is not None and n.parent.parent.parent.type == "module":
            return {s.strip("'\"") for s in re.findall(r"""['"][^'"]+['"]""", _t(v))}
    return None


def _imports(lang: str, node) -> list[dict]:
    t = _t(node)
    line = node.start_point[0] + 1
    if lang == "python":
        if node.type == "import_statement":
            out = []
            for c in node.named_children:
                mod = c.child_by_field_name("name") if c.type == "aliased_import" else c
                if mod is not None and mod.type == "dotted_name":
                    alias = c.child_by_field_name("alias")
                    out.append({"spec": _t(mod), "kind": "module", "names": [], "line": line,
                                "as": _t(alias) if alias is not None else None})
            return out
        m = node.child_by_field_name("module_name")
        names, star = [], False
        for c in node.named_children:
            if m is not None and c.start_byte == m.start_byte:
                continue
            if c.type == "wildcard_import":
                star = True
            elif c.type == "dotted_name":
                names.append([_t(c), _t(c)])
            elif c.type == "aliased_import":
                a, b = c.child_by_field_name("name"), c.child_by_field_name("alias")
                names.append([_t(a), _t(b) if b is not None else _t(a)])
        return [{"spec": _t(m) if m is not None else ".", "kind": "from", "names": names, "star": star, "line": line}]
    if lang == "go":
        p = node.child_by_field_name("path")
        n = node.child_by_field_name("name")
        return [{"spec": _t(p).strip('"`'), "kind": "module", "as": _t(n) if n is not None else None, "names": [],
                 "line": line}] if p is not None else []
    if lang == "java":
        m = re.match(r"import\s+(static\s+)?([\w.]+)(\.\*)?\s*;", t)
        return [{"spec": m.group(2), "kind": "static" if m.group(1) else ("wildcard" if m.group(3) else "class"),
                 "names": [], "line": line}] if m else []
    if lang == "scala":
        # import a.b.C | a.b._ | a.b.{C, D => E, _} | a.b.C.member ; several clauses: import a.B, c.D
        out = []
        for clause in re.split(r",\s*(?![^{]*})", t[len("import"):].strip()):
            clause = re.sub(r"\s+", "", clause)
            m = re.match(r"([\w.`]+?)(?:\.(\{[^}]*\}|_|\*))?$", clause)
            if not m:
                continue
            base, sel = m.group(1).replace("`", ""), m.group(2)
            if sel in ("_", "*"):
                out.append({"spec": base, "kind": "wildcard", "names": [], "line": line})
            elif sel:
                for item in sel.strip("{}").split(","):
                    a = re.split(r"=>|\bas\b", item)[0].strip()
                    if a in ("_", "*", ""):
                        out.append({"spec": base, "kind": "wildcard", "names": [], "line": line})
                    elif a != "given":
                        out.append({"spec": f"{base}.{a}", "kind": "class", "names": [], "line": line})
            else:
                out.append({"spec": base, "kind": "class", "names": [], "line": line})
        return out
    if lang in ("typescript", "javascript"):
        src = node.child_by_field_name("source")
        if src is None:
            return []
        names = []
        for clause in node.named_children:
            if clause.type == "import_clause":
                for c in clause.named_children:
                    if c.type == "identifier":
                        names.append(["default", _t(c)])
                    elif c.type == "named_imports":
                        for s in c.named_children:
                            if s.type == "import_specifier":
                                a = s.child_by_field_name("name")
                                names.append([_t(a), _t(a)])
            elif clause.type == "export_clause":
                for s in clause.named_children:
                    if s.type == "export_specifier":
                        a = s.child_by_field_name("name")
                        names.append([_t(a), _t(a)])
        type_only = t.startswith(("import type", "export type"))
        return [{"spec": _t(src).strip("'\"`"), "kind": "reexport" if node.type == "export_statement" else "module",
                 "names": names, "line": line, "type_only": type_only,
                 "star_reexport": node.type == "export_statement" and "*" in t.split("from")[0]}]
    if lang in ("c", "cpp"):
        p = node.child_by_field_name("path")
        if p is None:
            return []
        return [{"spec": _t(p).strip('"<>'), "kind": "local" if p.type == "string_literal" else "system", "names": [],
                 "line": line}]
    if lang == "rust":
        m = re.match(r"(?:pub(?:\([^)]*\))?\s+)?use\s+([\w:]+)", t)
        return [{"spec": m.group(1), "kind": "module", "names": [], "line": line}] if m else []
    if lang == "csharp":
        m = re.match(r"(?:global\s+)?using\s+(?:static\s+)?(?:\w+\s*=\s*)?([\w.]+)\s*;", t)
        return [{"spec": m.group(1), "kind": "module", "names": [], "line": line}] if m else []
    return []


def scan_file(args) -> dict:
    root, path = args
    full = f"{root}/{path}"
    lang = L.language_of(path)
    try:
        data = open(full, "rb").read()
    except OSError as e:
        return {"path": path, "lang": lang, "error": str(e), "loc": 0, "test": L.is_test(lang, path), "defs": [],
                "imports": [], "refs": [], "package": None, "provides": [], "star": False, "dynamic": False}
    loc = sum(1 for ln in data.splitlines() if ln.strip())
    out = {"path": path, "lang": lang, "loc": loc, "bytes": len(data), "sha": hashlib.sha1(data).hexdigest(),
           "test": L.is_test(lang, path), "defs": [], "imports": [], "refs": [], "package": None, "provides": [],
           "star": False, "dynamic": False, "generated": bool(GENERATED.search(data[:2048]))}
    if len(data) > MAX_BYTES:
        out["skipped"] = "too large"
        return out
    spec = L.specs()[lang]
    gram = L.grammar_of(lang, path)
    try:
        tree = L.parser(gram).parse(data)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"parse: {e}"
        return out
    root_node = tree.root_node
    out["parse_errors"] = bool(root_node.has_error)
    pk = L.captures(gram, lang, "package", root_node).get("package")
    if pk:
        out["package"] = ".".join(_t(x) for x in pk) if lang == "scala" else _t(pk[0])
    all_names = _python_all(gram, lang, root_node) if lang == "python" else None
    scope_nodes = set(spec.get("scope_nodes", []))
    provides = set()
    for cap, nodes in L.captures(gram, lang, "defs", root_node).items():
        kind = cap.split(".", 1)[1]
        for n in nodes:
            depth, first, defn = _scope_depth(n, scope_nodes)
            if lang == "python":
                if kind == "function" and depth == 1 and first == "class_definition":
                    kind_ = "method"
                elif depth == 0:
                    kind_ = kind
                else:
                    continue
            else:
                if depth:
                    continue
                kind_ = kind
            name = _t(n)
            top = kind_ not in ("method", "field")
            exported = _exported(spec["export"], name, n, path, all_names) if top or kind_ in ("method", "field") else False
            out["defs"].append({"n": name, "k": kind_, "l": n.start_point[0] + 1, "e": exported, "end": defn.end_point[0] + 1})
            if top:
                provides.add(name)
                if lang in ("java", "scala") and kind_ == "class" and n.parent.parent is not None and \
                        n.parent.parent.type in ("program", "compilation_unit", "template_body") and \
                        (lang == "java" or n.parent.parent.type != "template_body" or
                         (n.parent.parent.parent is not None and n.parent.parent.parent.type == "package_clause")):
                    out.setdefault("top_types", []).append(name)
    fn_types = set(spec.get("scope_nodes", [])) - {"class_definition", "class_body"}
    for n in L.captures(gram, lang, "imports", root_node).get("import", []):
        lazy, type_only, a = False, False, n.parent
        while a is not None:
            if a.type in fn_types:
                lazy = True            # function-local import: the conventional way to break a cycle
            elif lang == "python" and a.type == "if_statement" and b"TYPE_CHECKING" in (a.child_by_field_name("condition").text or b""):
                type_only = True
            a = a.parent
        for imp in _imports(lang, n):
            if lazy:
                imp["lazy"] = True
            if type_only:
                imp["type_only"] = True
            out["imports"].append(imp)
            if lang == "python" and imp.get("star"):
                out["star"] = True
            for a, b in imp.get("names", []):
                if lang == "python":
                    provides.add(b)          # names imported into a module can be imported from it
                elif imp["kind"] == "reexport":
                    provides.add(b)
            if imp["kind"] == "module" and lang == "python":
                provides.add(imp.get("as") or imp["spec"].split(".")[0])
            if imp.get("star_reexport"):
                out["star"] = True
    if lang in ("typescript", "javascript"):
        local_top = ({d["n"] for d in out["defs"] if not d["e"] and d["k"] not in ("method", "field")}
                     - {d["n"] for d in out["defs"] if d["e"]})      # `type X` + `export const X` share a name
        provides = {p for p in provides if p not in local_top}     # keep re-exported names, drop private defs
        ec = L.captures(gram, lang, "export_clauses", root_node)
        for s in ec.get("spec", []):
            a = s.child_by_field_name("alias") or s.child_by_field_name("name")
            provides.add(_t(a))
        if ec.get("default"):
            provides.add("default")
        for d in out["defs"]:
            if d["n"] in provides and d["k"] not in ("method", "field"):
                d["e"] = True
        for top in root_node.named_children:      # export const { a, b } = x;  export const [c] = y;
            if top.type == "export_statement" and _t(top).startswith("export =") or (
                    top.type == "expression_statement" and _t(top).startswith(("module.exports", "exports."))):
                out["star"] = True                # CommonJS-style `export = obj`: names are not statically listed
            if top.type == "export_statement":
                for d in top.named_children:
                    if d.type == "import_alias" and d.named_children:      # export import X = a.b.X;
                        provides.add(_t(d.named_children[0]))
                        continue
                    if d.type in ("lexical_declaration", "variable_declaration"):
                        for v in d.named_children:
                            pat = v.child_by_field_name("name")
                            if pat is not None and pat.type in ("object_pattern", "array_pattern"):
                                stack = [pat]
                                while stack:
                                    x = stack.pop()
                                    if x.type in ("shorthand_property_identifier_pattern", "identifier"):
                                        provides.add(_t(x))
                                        out["defs"].append({"n": _t(x), "k": "var", "l": x.start_point[0] + 1,
                                                            "e": True, "end": x.end_point[0] + 1})
                                    elif x.type == "pair_pattern":
                                        stack.append(x.child_by_field_name("value"))
                                    else:
                                        stack.extend(x.named_children)
        text = data.decode("utf-8", "replace")
        for m in REQUIRE.finditer(text):
            out["imports"].append({"spec": m.group(1), "kind": "dynamic", "names": [],
                                   "line": text.count("\n", 0, m.start()) + 1, "lazy": True})
    if lang == "python":
        provides.update(("__file__", "__name__", "__doc__", "__path__", "__spec__", "__loader__", "__package__"))
    if lang == "python" and any(d["n"] == "__getattr__" and d["k"] == "function" for d in out["defs"]):
        out["dynamic"] = True
    if lang == "go":
        import tree_sitter as ts

        fn_types = set(spec.get("scope_nodes", []))
        local_ranges: dict[str, list] = {}
        for n in L.captures(gram, lang, "locals", root_node).get("l", []):
            f = n.parent
            while f is not None and f.type not in fn_types:
                f = f.parent
            if f is not None:
                local_ranges.setdefault(_t(n), []).append((f.start_byte, f.end_byte))
        refs = set()
        for _, m in ts.QueryCursor(L.query(gram, lang, "refs")).matches(root_node):
            q, n = m.get("ref.q"), m.get("ref.n")
            if q and n and not any(a <= q[0].start_byte < b for a, b in local_ranges.get(_t(q[0]), ())):
                refs.add((_t(q[0]), _t(n[0]), q[0].start_point[0] + 1))
        out["refs"] = sorted(refs)
    out["provides"] = sorted(provides)
    return out
