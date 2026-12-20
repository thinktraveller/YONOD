"""Descriptive overlap diagnostics on actual members. Never assign folds here."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Sequence


def _summarise(batch, ids: list[str], columns: tuple[str, ...]):
    spellings = defaultdict(set)
    raw, structures = set(), set()
    missing = invalid = 0
    for sample in ids:
        cells = [batch.cells[(sample, c)] for c in columns]
        # Keep the ordered tuple and its boundaries. Missing components
        # cannot establish an exact match for a complete tuple.
        values = tuple(cell[0] for cell in cells)
        if not all(s.strip() for s in values):
            missing += 1
            continue
        raw.add(values)
        canonical = tuple(cell[1] for cell in cells)
        if not all(canonical):
            invalid += 1
            continue
        structures.add(canonical)
        spellings[canonical].add(values)
    return {
        "rows": len(ids), "missing": missing, "invalid": invalid, "unique_raw": len(raw),
        "unique_canonical": len(structures),
        "multiple_spellings": sum(len(forms) > 1 for forms in spellings.values()),
        "duplicate_rows": len(ids) - missing - invalid - len(structures),
    }, raw, structures, spellings


def compare_members(batch, train_ids: Iterable[str], test_ids: Iterable[str],
                    columns: Sequence[str], *, other=None) -> dict[str, Any]:
    external = other if other is not None else batch
    train, test = list(map(str, train_ids)), list(map(str, test_ids))
    roles = batch.record["rules"]["roles"]
    by_column = {c: key for key, cols in roles.items() for c in cols}
    visible = list(dict.fromkeys(columns))
    selected = [c for c in visible if c in by_column]
    groups = [(c,) for c in selected]
    for group in ([c for c in selected if c in roles["reactants"]], selected):
        if len(group) > 1 and tuple(group) not in groups:
            groups.append(tuple(group))
    comparisons = []
    for group in groups:
        left, lraw, lcan, lspell = _summarise(batch, train, group)
        right, rraw, rcan, rspell = _summarise(external, test, group)
        comparisons.append({
            "columns": list(group), "roles": [by_column[c] for c in group],
            "train": left, "test": right, "raw_intersection": len(lraw & rraw),
            "canonical_intersection": len(lcan & rcan),
            "shared_with_multiple_spellings": sum(
                len(lspell[key] | rspell[key]) > 1 for key in lcan & rcan
            ),
        })
    return {
        "train_size": len(train), "test_size": len(test), "visible_columns": visible,
        "non_molecular_columns": [c for c in visible if c not in by_column],
        "comparisons": comparisons,
        "interpretation": "按实际成员核对。缺失或不可解析的组合不计入规范交集，结构重叠本身不能证明泄漏。",
    }
