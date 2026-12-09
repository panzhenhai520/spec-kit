"""PostgreSQL state for one mapped repository (specs/17.5 T08; was a SQLite file per repository).

A repository's state is keyed by a *state key* (default ``.p5d/code/<repo-name>``; any string works, e.g. the
old ``--db`` value). Tables are prefixed ``codegraph_`` so they never collide with getinfo's in the merged
database (they land in p5d's schema there). Per-file facts are stored zlib-compressed JSON. The DSN comes from
``P5D_PG_DSN`` (or an explicit ``dsn``). A leftover SQLite state file is refused with a clear message."""
from __future__ import annotations

import json
import os
import zlib

SCHEMA = """
CREATE TABLE IF NOT EXISTS codegraph_meta(repo TEXT NOT NULL, k TEXT NOT NULL, v TEXT, PRIMARY KEY(repo, k));
CREATE TABLE IF NOT EXISTS codegraph_files(repo TEXT NOT NULL, path TEXT NOT NULL, lang TEXT, loc INT, sha TEXT,
  test INT, module TEXT, facts BYTEA, PRIMARY KEY(repo, path));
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
_SQLITE_MAGIC = b"SQLite format 3\x00"


def default_db(repo: str) -> str:
    return os.path.join(".p5d", "code", os.path.basename(os.path.abspath(repo)))


def _z(o) -> bytes:
    return zlib.compress(json.dumps(o, separators=(",", ":")).encode(), 3)


def _unz(b) -> dict:
    return json.loads(zlib.decompress(bytes(b)))


def _refuse_sqlite(path: str) -> None:
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return
    if head == _SQLITE_MAGIC:
        raise ValueError(f"{path!r} is an old SQLite code-map file. The code map now lives in PostgreSQL "
                         "(set P5D_PG_DSN); delete the file and run `p5d code map REPO` again.")


def state_keys(dsn: str | None = None) -> list[str]:
    """State keys of every mapped repository (newest first)."""
    st = Store.__new__(Store)
    st._open(dsn)
    try:
        return [r[0] for r in st.db.execute("SELECT repo FROM codegraph_meta WHERE k='repo' ORDER BY repo").fetchall()]
    finally:
        st.db.close()


class Store:
    def __init__(self, path: str, fresh: bool = False, *, dsn: str | None = None):
        _refuse_sqlite(path)
        self.path = str(path)
        self.key = os.path.normpath(str(path))
        self._open(dsn)
        if fresh:
            for t in TABLES:
                self.db.execute(f"DELETE FROM {t} WHERE repo=%s", (self.key,))
            self.db.commit()

    def _open(self, dsn):
        import psycopg

        from p5d_storage import executescript, require_dsn
        self.db = psycopg.connect(require_dsn("norms", dsn))
        executescript(self.db, SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    def __del__(self):
        try:
            self.db.close()
        except Exception:  # noqa: BLE001
            pass

    def _q(self, sql: str, args: tuple = ()):
        return self.db.execute(sql, (self.key, *args)).fetchall()

    def _many(self, sql: str, rows):
        rows = [(self.key, *r) for r in rows]
        if rows:
            with self.db.cursor() as cur:
                cur.executemany(sql, rows)

    def size_mb(self) -> float:
        r = self.db.execute("SELECT COALESCE(SUM(octet_length(facts)),0) FROM codegraph_files WHERE repo=%s",
                            (self.key,)).fetchone()
        return round(int(r[0]) / 2**20, 1)

    def meta(self) -> dict:
        return {k: json.loads(v) for k, v in self._q("SELECT k, v FROM codegraph_meta WHERE repo=%s")}

    def set_meta(self, **kw):
        self._many("INSERT INTO codegraph_meta VALUES(%s,%s,%s) ON CONFLICT (repo, k) DO UPDATE SET v=EXCLUDED.v",
                   [(k, json.dumps(v)) for k, v in kw.items()])

    def save_files(self, facts: dict[str, dict], file_mod: dict[str, str], replace_all: bool = True,
                   delete: list[str] = ()):
        if replace_all:
            self.db.execute("DELETE FROM codegraph_files WHERE repo=%s", (self.key,))
        self._many("DELETE FROM codegraph_files WHERE repo=%s AND path=%s", [(p,) for p in delete])
        self._many("INSERT INTO codegraph_files VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (repo, path) DO UPDATE SET "
                   "lang=EXCLUDED.lang, loc=EXCLUDED.loc, sha=EXCLUDED.sha, test=EXCLUDED.test, module=EXCLUDED.module, "
                   "facts=EXCLUDED.facts",
                   [(p, f["lang"], f.get("loc", 0), f.get("sha"), int(bool(f.get("test"))), file_mod.get(p), _z(f))
                    for p, f in facts.items()])

    def set_modules_of(self, file_mod: dict[str, str]):
        rows = [(m, self.key, p) for p, m in file_mod.items()]
        if rows:
            with self.db.cursor() as cur:
                cur.executemany("UPDATE codegraph_files SET module=%s WHERE repo=%s AND path=%s", rows)

    def load_facts(self) -> dict[str, dict]:
        return {p: _unz(b) for p, b in self._q("SELECT path, facts FROM codegraph_files WHERE repo=%s")}

    def file_index(self) -> dict[str, tuple]:
        return {p: (sha, m) for p, sha, m in self._q("SELECT path, sha, module FROM codegraph_files WHERE repo=%s")}

    def save_graph(self, edges, probs, mods, medges, churn=None, partition=None):
        k = (self.key,)
        self.db.execute("DELETE FROM codegraph_edges WHERE repo=%s", k)
        self._many("INSERT INTO codegraph_edges VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                   [(e["src"], e["dst"], e["line"], e["kind"], json.dumps(e["names"]), int(e["type_only"]),
                     int(e.get("lazy", False))) for e in edges])
        self.db.execute("DELETE FROM codegraph_problems WHERE repo=%s", k)
        self._many("INSERT INTO codegraph_problems VALUES(%s,%s,%s,%s,%s,%s,%s)",
                   [(p["src"], p["line"], p["spec"], p["name"], p["target"], p["lang"]) for p in probs])
        self.db.execute("DELETE FROM codegraph_modules WHERE repo=%s", k)
        self._many("INSERT INTO codegraph_modules VALUES(%s,%s,%s)", [(m, json.dumps(v)) for m, v in mods.items()])
        self.db.execute("DELETE FROM codegraph_medges WHERE repo=%s", k)
        self._many("INSERT INTO codegraph_medges VALUES(%s,%s,%s,%s)",
                   [(a, b, json.dumps(v)) for (a, b), v in medges.items()])
        if churn is not None:
            self.db.execute("DELETE FROM codegraph_churn WHERE repo=%s", k)
            self._many("INSERT INTO codegraph_churn VALUES(%s,%s,%s)",
                       [(p, json.dumps({**c, "authors": dict(c["authors"])})) for p, c in churn.items()])
        if partition is not None:
            self.db.execute("DELETE FROM codegraph_partition WHERE repo=%s", k)
            self._many("INSERT INTO codegraph_partition VALUES(%s,%s)", [(x,) for x in partition])

    def commit(self):
        self.db.commit()

    def modules(self) -> dict[str, dict]:
        return {k: json.loads(v) for k, v in self._q("SELECT key, data FROM codegraph_modules WHERE repo=%s")}

    def medges(self) -> dict[tuple, dict]:
        return {(a, b): json.loads(v) for a, b, v in self._q("SELECT src, dst, data FROM codegraph_medges WHERE repo=%s")}

    def problems(self) -> list[dict]:
        return [dict(zip(("src", "line", "spec", "name", "target", "lang"), r))
                for r in self._q("SELECT src, line, spec, name, target, lang FROM codegraph_problems WHERE repo=%s")]

    _EDGE = "SELECT src, dst, line, kind, names, type_only, lazy FROM codegraph_edges WHERE repo=%s"

    @staticmethod
    def _edge(r) -> dict:
        s, d, l, k, n, t, z = r
        return {"src": s, "dst": d, "line": l, "kind": k, "names": json.loads(n), "type_only": bool(t), "lazy": bool(z)}

    def edges(self) -> list[dict]:
        return [self._edge(r) for r in self._q(self._EDGE)]

    def churn(self) -> dict[str, dict]:
        from collections import Counter
        out = {}
        for p, v in self._q("SELECT path, data FROM codegraph_churn WHERE repo=%s"):
            c = json.loads(v)
            c["authors"] = Counter(c["authors"])
            out[p] = c
        return out

    def partition(self) -> list[str]:
        return [k for (k,) in self._q("SELECT key FROM codegraph_partition WHERE repo=%s ORDER BY key")]

    def files_of(self, module: str) -> list[str]:
        return [p for (p,) in self._q("SELECT path FROM codegraph_files WHERE repo=%s AND module=%s ORDER BY path",
                                      (module,))]

    def facts_of(self, paths) -> dict[str, dict]:
        paths = list(paths)
        if not paths:
            return {}
        return {p: _unz(b) for p, b in self._q("SELECT path, facts FROM codegraph_files WHERE repo=%s AND path = ANY(%s)",
                                                (paths,))}

    def edges_from(self, paths):
        out = []
        for p in paths:
            out += [self._edge(r) for r in self._q(self._EDGE + " AND src=%s", (p,))]
        return out

    def edge_keys(self) -> dict[str, set]:
        """src -> {(dst, line)} for every resolved import edge (cheap: no JSON decode)."""
        out: dict[str, set] = {}
        for s_, d, l in self._q("SELECT src, dst, line FROM codegraph_edges WHERE repo=%s"):
            out.setdefault(s_, set()).add((d, l))
        return out

    def imported_names(self) -> set:
        out = set()
        for (n,) in self._q("SELECT names FROM codegraph_edges WHERE repo=%s AND names != '[]'"):
            out.update(json.loads(n))
        return out

    def edges_to(self, paths):
        out = []
        for p in paths:
            out += [self._edge(r) for r in self._q(self._EDGE + " AND dst=%s", (p,))]
        return out
