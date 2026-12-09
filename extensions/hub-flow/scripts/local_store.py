#!/usr/bin/env python3
"""hub-flow 本地 Store: 与 codegraph.store.Store 同接口的 SQLite 后端。

vendored codegraph 的原 store.py 把图状态存 PostgreSQL（经 P5D 内部
p5d_storage 取 DSN），普通席位机没有这套运行面。本模块实现同一接口
（core.map_repo / core.update 与 hub-flow 影响计算实际用到的全部方法），
状态落一个本地 SQLite 文件。codegraph 本体代码不改：对接脚本在运行时
把 codegraph.core.Store 换成本类——store 本就是原作者的集成缝
（其自身经历过 SQLite -> PostgreSQL 的后端迁移）。

仅标准库，Python >= 3.11。
"""
from __future__ import annotations

import json
import os
import sqlite3
import zlib
from collections import Counter

SCHEMA = """
CREATE TABLE IF NOT EXISTS codegraph_meta(repo TEXT NOT NULL, k TEXT NOT NULL, v TEXT, PRIMARY KEY(repo, k));
CREATE TABLE IF NOT EXISTS codegraph_files(repo TEXT NOT NULL, path TEXT NOT NULL, lang TEXT, loc INT, sha TEXT,
  test INT, module TEXT, facts BLOB, PRIMARY KEY(repo, path));
CREATE INDEX IF NOT EXISTS codegraph_files_module ON codegraph_files(repo, module);
CREATE TABLE IF NOT EXISTS codegraph_edges(repo TEXT NOT NULL, src TEXT, dst TEXT, line INT, kind TEXT, names TEXT,
  type_only INT, lazy INT);
CREATE INDEX IF NOT EXISTS codegraph_edges_src ON codegraph_edges(repo, src);
CREATE INDEX IF NOT EXISTS codegraph_edges_dst ON codegraph_edges(repo, dst);
CREATE TABLE IF NOT EXISTS codegraph_problems(repo TEXT NOT NULL, src TEXT, line INT, spec TEXT, name TEXT,
  target TEXT, lang TEXT);
CREATE INDEX IF NOT EXISTS codegraph_problems_repo ON codegraph_problems(repo);
CREATE TABLE IF NOT EXISTS codegraph_modules(repo TEXT NOT NULL, key TEXT NOT NULL, data TEXT, PRIMARY KEY(repo, key));
CREATE TABLE IF NOT EXISTS codegraph_medges(repo TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, data TEXT,
  PRIMARY KEY(repo, src, dst));
CREATE TABLE IF NOT EXISTS codegraph_churn(repo TEXT NOT NULL, path TEXT NOT NULL, data TEXT, PRIMARY KEY(repo, path));
CREATE TABLE IF NOT EXISTS codegraph_partition(repo TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(repo, key));
"""
TABLES = ("codegraph_meta", "codegraph_files", "codegraph_edges", "codegraph_problems", "codegraph_modules",
          "codegraph_medges", "codegraph_churn", "codegraph_partition")


def _z(o) -> bytes:
    return zlib.compress(json.dumps(o, separators=(",", ":")).encode(), 3)


def _unz(b) -> dict:
    return json.loads(zlib.decompress(bytes(b)))


class Store:
    """接口与 codegraph.store.Store 对齐（方法名/入参/返回形状一致）。"""

    def __init__(self, path: str, fresh: bool = False, *, dsn: str | None = None):
        self.path = str(path)
        self.key = os.path.normpath(str(path))
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(SCHEMA)
        self.db.commit()
        if fresh:
            for t in TABLES:
                self.db.execute(f"DELETE FROM {t} WHERE repo=?", (self.key,))
            self.db.commit()

    def close(self):
        self.db.close()

    def _q(self, sql: str, args: tuple = ()):
        return self.db.execute(sql, (self.key, *args)).fetchall()

    def _many(self, sql: str, rows):
        rows = [(self.key, *r) for r in rows]
        if rows:
            self.db.executemany(sql, rows)

    def size_mb(self) -> float:
        try:
            return round(os.path.getsize(self.path) / 2**20, 1)
        except OSError:
            return 0.0

    def meta(self) -> dict:
        return {k: json.loads(v) for k, v in self._q("SELECT k, v FROM codegraph_meta WHERE repo=?")}

    def set_meta(self, **kw):
        self._many("INSERT INTO codegraph_meta VALUES(?,?,?) ON CONFLICT (repo, k) DO UPDATE SET v=EXCLUDED.v",
                   [(k, json.dumps(v)) for k, v in kw.items()])

    def save_files(self, facts: dict[str, dict], file_mod: dict[str, str], replace_all: bool = True,
                   delete: list[str] = ()):
        if replace_all:
            self.db.execute("DELETE FROM codegraph_files WHERE repo=?", (self.key,))
        self._many("DELETE FROM codegraph_files WHERE repo=? AND path=?", [(p,) for p in delete])
        self._many("INSERT INTO codegraph_files VALUES(?,?,?,?,?,?,?,?) ON CONFLICT (repo, path) DO UPDATE SET "
                   "lang=EXCLUDED.lang, loc=EXCLUDED.loc, sha=EXCLUDED.sha, test=EXCLUDED.test, "
                   "module=EXCLUDED.module, facts=EXCLUDED.facts",
                   [(p, f["lang"], f.get("loc", 0), f.get("sha"), int(bool(f.get("test"))), file_mod.get(p), _z(f))
                    for p, f in facts.items()])

    def set_modules_of(self, file_mod: dict[str, str]):
        rows = [(m, self.key, p) for p, m in file_mod.items()]
        if rows:
            self.db.executemany("UPDATE codegraph_files SET module=? WHERE repo=? AND path=?", rows)

    def load_facts(self) -> dict[str, dict]:
        return {p: _unz(b) for p, b in self._q("SELECT path, facts FROM codegraph_files WHERE repo=?")}

    def file_index(self) -> dict[str, tuple]:
        return {p: (sha, m) for p, sha, m in self._q("SELECT path, sha, module FROM codegraph_files WHERE repo=?")}

    def save_graph(self, edges, probs, mods, medges, churn=None, partition=None):
        k = (self.key,)
        self.db.execute("DELETE FROM codegraph_edges WHERE repo=?", k)
        self._many("INSERT INTO codegraph_edges VALUES(?,?,?,?,?,?,?,?)",
                   [(e["src"], e["dst"], e["line"], e["kind"], json.dumps(e["names"]), int(e["type_only"]),
                     int(e.get("lazy", False))) for e in edges])
        self.db.execute("DELETE FROM codegraph_problems WHERE repo=?", k)
        self._many("INSERT INTO codegraph_problems VALUES(?,?,?,?,?,?,?)",
                   [(p["src"], p["line"], p["spec"], p["name"], p["target"], p["lang"]) for p in probs])
        self.db.execute("DELETE FROM codegraph_modules WHERE repo=?", k)
        self._many("INSERT INTO codegraph_modules VALUES(?,?,?)", [(m, json.dumps(v)) for m, v in mods.items()])
        self.db.execute("DELETE FROM codegraph_medges WHERE repo=?", k)
        self._many("INSERT INTO codegraph_medges VALUES(?,?,?,?)",
                   [(a, b, json.dumps(v)) for (a, b), v in medges.items()])
        if churn is not None:
            self.db.execute("DELETE FROM codegraph_churn WHERE repo=?", k)
            self._many("INSERT INTO codegraph_churn VALUES(?,?,?)",
                       [(p, json.dumps({**c, "authors": dict(c["authors"])})) for p, c in churn.items()])
        if partition is not None:
            self.db.execute("DELETE FROM codegraph_partition WHERE repo=?", k)
            self._many("INSERT INTO codegraph_partition VALUES(?,?)", [(x,) for x in partition])

    def commit(self):
        self.db.commit()

    def modules(self) -> dict[str, dict]:
        return {k: json.loads(v) for k, v in self._q("SELECT key, data FROM codegraph_modules WHERE repo=?")}

    def medges(self) -> dict[tuple, dict]:
        return {(a, b): json.loads(v) for a, b, v in self._q("SELECT src, dst, data FROM codegraph_medges WHERE repo=?")}

    def problems(self) -> list[dict]:
        return [dict(zip(("src", "line", "spec", "name", "target", "lang"), r))
                for r in self._q("SELECT src, line, spec, name, target, lang FROM codegraph_problems WHERE repo=?")]

    _EDGE = "SELECT src, dst, line, kind, names, type_only, lazy FROM codegraph_edges WHERE repo=?"

    @staticmethod
    def _edge(r) -> dict:
        s, d, l, k, n, t, z = r
        return {"src": s, "dst": d, "line": l, "kind": k, "names": json.loads(n), "type_only": bool(t), "lazy": bool(z)}

    def edges(self) -> list[dict]:
        return [self._edge(r) for r in self._q(self._EDGE)]

    def churn(self) -> dict[str, dict]:
        out = {}
        for p, v in self._q("SELECT path, data FROM codegraph_churn WHERE repo=?"):
            c = json.loads(v)
            c["authors"] = Counter(c["authors"])
            out[p] = c
        return out

    def partition(self) -> list[str]:
        return [k for (k,) in self._q("SELECT key FROM codegraph_partition WHERE repo=? ORDER BY key")]

    def files_of(self, module: str) -> list[str]:
        return [p for (p,) in self._q("SELECT path FROM codegraph_files WHERE repo=? AND module=? ORDER BY path",
                                      (module,))]

    def facts_of(self, paths) -> dict[str, dict]:
        paths = list(paths)
        if not paths:
            return {}
        marks = ",".join("?" for _ in paths)
        return {p: _unz(b) for p, b in self.db.execute(
            f"SELECT path, facts FROM codegraph_files WHERE repo=? AND path IN ({marks})",
            (self.key, *paths)).fetchall()}

    def edges_from(self, paths):
        out = []
        for p in paths:
            out += [self._edge(r) for r in self._q(self._EDGE + " AND src=?", (p,))]
        return out

    def edges_to(self, paths):
        out = []
        for p in paths:
            out += [self._edge(r) for r in self._q(self._EDGE + " AND dst=?", (p,))]
        return out

    def edge_keys(self) -> dict[str, set]:
        out: dict[str, set] = {}
        for s_, d, l in self._q("SELECT src, dst, line FROM codegraph_edges WHERE repo=?"):
            out.setdefault(s_, set()).add((d, l))
        return out

    def imported_names(self) -> set:
        out = set()
        for (n,) in self._q("SELECT names FROM codegraph_edges WHERE repo=? AND names != '[]'"):
            out.update(json.loads(n))
        return out
