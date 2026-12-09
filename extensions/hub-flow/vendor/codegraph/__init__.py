"""Modular multi-language code -> hypergraph (tree-sitter), with a Level-1 module graph and expand-on-demand.

    scan     tree-sitter per file, driven by the per-language YAML specs in codegraph/specs/
    resolve  imports -> in-repo files/packages per language (Python dotted, Go module path, Java packages,
             JS/TS relative + tsconfig baseUrl, C/C++ includes, Rust crate paths, C# namespaces)
    modmap   files -> modules (directory/package, collapsed to a depth) -> Level-1 module graph with exported
             interface, deps in/out, size, churn (git log), owners (CODEOWNERS, else git authors; blame on expand)
    detect   module detectors (cycles, change impact, interface mismatches, outliers) + expanded detectors
    expand   one module -> file -> symbol hypergraph (tree 1:1 with the graph)
    store    SQLite state that makes `p5d code update` incremental (git diff since the mapped commit)
    neo      Neo4j batch writes (UNWIND batches) and module-graph reads
"""
