"""Language registry: YAML specs -> tree-sitter parsers and compiled queries (lazy, per process)."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import yaml

SPEC_DIR = Path(__file__).with_name("specs")


@lru_cache(maxsize=None)
def specs() -> dict[str, dict]:
    out = {}
    for f in sorted(SPEC_DIR.glob("*.yaml")):
        s = yaml.safe_load(f.read_text(encoding="utf-8"))
        s["_test_rx"] = re.compile("|".join(s.get("test_paths") or ["$^"]))
        out[s["language"]] = s
    return out


@lru_cache(maxsize=None)
def ext_map() -> dict[str, str]:
    m = {}
    for name, s in specs().items():
        for e in s["extensions"] + s.get("extra_extensions", []):
            m[e] = name
    return m


def language_of(path: str) -> str | None:
    return ext_map().get(Path(path).suffix.lower())


def grammar_of(lang: str, path: str) -> str:
    s = specs()[lang]
    return s.get("grammar_by_ext", {}).get(Path(path).suffix.lower(), s["grammar"])


@lru_cache(maxsize=None)
def parser(grammar: str):
    import tree_sitter_language_pack as tslp

    return tslp.get_parser(grammar)


@lru_cache(maxsize=None)
def query(grammar: str, lang: str, key: str):
    import tree_sitter as ts
    import tree_sitter_language_pack as tslp

    src = specs()[lang]["queries"].get(key)
    return ts.Query(tslp.get_language(grammar), src) if src else None


def captures(grammar: str, lang: str, key: str, node) -> dict:
    import tree_sitter as ts

    q = query(grammar, lang, key)
    return ts.QueryCursor(q).captures(node) if q is not None else {}


def is_test(lang: str, path: str) -> bool:
    return bool(specs()[lang]["_test_rx"].search(path))
