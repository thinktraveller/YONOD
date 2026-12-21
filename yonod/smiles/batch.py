"""Prepare one batch once and preserve a cell-by-cell audit outside the feature matrix."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from .overlap import compare_members
from .rules import canonicalize, digest, make_rules, molecular_roles, verify_audit
from .source import SourceCSV, check_mapping


class SmilesInputError(ValueError):
    """Keep failed input evidence available to callers with deferred publication."""

    def __init__(self, message: str, batch: "SmilesBatch"):
        super().__init__(message)
        self.batch = batch


@dataclass
class SmilesBatch:
    frame: pd.DataFrame
    record: dict[str, Any]
    audit: bytes
    cells: dict[tuple[str, str], tuple[str, str]]

    def write(self, audit_dir: Path | str) -> Path:
        directory = Path(audit_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / self.record["batch"]["audit_file"]
        if path.exists() or path.is_symlink():
            verify_audit(self.record, directory)
            return path
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_bytes(self.audit)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return path

    def overlap(self, train_ids, test_ids, columns, *, other=None) -> dict[str, Any]:
        return compare_members(self, train_ids, test_ids, columns, other=other)


def _column_values(series: pd.Series) -> list[str]:
    return ["" if pd.isna(v) else str(v) for v in series]


def prepare_smiles(
    source: SourceCSV, frame: pd.DataFrame, *, id_col: str, roles: Mapping[str, Any],
    policy: Mapping[str, str], audit_dir: Path | str | None = None,
    column_map: Mapping[str, str] | None = None, audit_name: str = "smiles_audit.csv",
    mapping: Mapping[str, Any] | None = None, training_rules: Mapping[str, Any] | None = None,
    trace_origin: str = "submitted_csv",
) -> SmilesBatch:
    """Use declared, training-ready columns. Never infer their width from this batch."""
    mode = policy["mode"]
    molecular = molecular_roles(roles)
    columns = [c for group in molecular.values() for c in group]
    source_names = dict(column_map or {})
    ids = source.frame[source_names.get(id_col, id_col)].tolist()
    if len(ids) != len(frame) or ids != _column_values(frame[id_col]):
        raise ValueError(f"{source.path} CSV 的样本 ID 或源行顺序发生变化")
    if not ids or len(set(ids)) != len(ids) or any(not i.strip() for i in ids):
        raise ValueError(f"{source.path} 必须有唯一且非空的文本样本 ID")
    if Path(audit_name).name != audit_name or not audit_name.endswith(".csv"):
        raise ValueError("审计输出须为 CSV 文件名")
    result = frame.copy()
    rules = dict(training_rules) if training_rules is not None else make_rules(mode, molecular)
    if rules["mode"] != mode or any(
        not set(cols).issubset(rules["roles"][key]) for key, cols in molecular.items()
    ):
        raise ValueError("实际处理的分子列与训练规则不符")
    origin = source
    positions = list(range(len(ids)))
    if mapping is not None:
        origin = check_mapping(mapping, source, columns, id_col, mode)
        positions = [i for i, row in enumerate(mapping["rows"]) if not row["excluded"]]
        trace_origin = "wizard_original"
    lines = [origin.lines[i] for i in positions]
    raw_columns, values, alignments, errors = {}, {}, {}, []
    cells = {}
    stats = Counter()
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["source_file", "source_sha256", "encoding", "source_line", "sample_id", "role",
                     "source_column", "column", "column_order", "fragment", "raw_value", "input_value",
                     "canonical_value", "status", "reason", "overlap_canonical"])
    for order, column in enumerate(columns, 1):
        role = next(k for k, cols in molecular.items() if column in cols)
        source_col = source_names.get(column, column)
        spec = mapping["columns"][column] if mapping else {"column": source_col, "fragment": 1}
        original_col = spec["column"]
        if source_col not in source.frame or column not in result:
            raise ValueError(f"{source.path} 缺少声明的分子列 {source_col!r}")
        if mapping and spec["role"] != role:
            raise ValueError(f"dataset.smiles_mapping 列 {column!r} 的角色不符")
        raw = origin.frame[original_col].tolist()
        supplied = source.frame[source_col].tolist()
        legacy = _column_values(result[column])
        actual = []
        raw_columns[column] = []
        alignments[column] = [role, original_col, spec["fragment"]]
        for row, (identifier, index) in enumerate(zip(ids, positions)):
            original, prepared = raw[index], supplied[row]
            raw_columns[column].append(original)
            text = prepared.strip() if mode == "canonical" else legacy[row]
            canonical, reason = "", ""
            status = "ok"
            if not prepared.strip():
                status = "padding" if original.strip() else "empty"
            elif mode == "legacy" and not text:
                status = "legacy_missing"
                reason = "原 CSV 读取规则判定为缺失"
            if prepared.strip():
                try:
                    canonical = canonicalize(prepared)
                    if mode == "canonical":
                        text = canonical
                except ValueError as exc:
                    reason = str(exc)
                    if mode == "canonical":
                        status, text = "parse_error", ""
                        errors.append(f"{origin.path} CSV 第 {lines[row]} 行 ID {identifier!r} "
                                      f"列 {original_col!r} → {column!r}：{reason}")
                    elif status == "ok":
                        status = "legacy_unverified"
            stats[status] += 1
            actual.append(text)
            cells[identifier, column] = (prepared if mapping else original, canonical)
            writer.writerow([origin.path.name, origin.sha256, origin.encoding, lines[row], identifier,
                             role, original_col, column, order, spec["fragment"], original, text,
                             canonical if mode == "canonical" else "", status, reason, canonical])
        if mode == "canonical":
            # Retain the established missing-category sentinel and empty descriptor blocks.
            result[column] = [value or None for value in actual]
        values[column] = actual
    if mapping is not None:
        for index, item in enumerate(mapping["rows"]):
            if not item["excluded"]:
                continue
            for order, column in enumerate(columns, 1):
                spec = mapping["columns"][column]
                original = origin.frame[spec["column"]].iloc[index]
                writer.writerow([origin.path.name, origin.sha256, origin.encoding, item["line"], item["id"],
                                 spec["role"], spec["column"], column, order, spec["fragment"], original,
                                 "", "", "excluded", item["excluded"], ""])
                stats["excluded"] += 1
        for line in origin.blank_lines:
            writer.writerow([origin.path.name, origin.sha256, origin.encoding, line, "", "", "", "", "",
                             "", "", "", "", "excluded", "空白记录", ""])
            stats["excluded"] += 1
    audit = output.getvalue().encode("utf-8")
    stats.update(rows=len(ids), cells=len(ids) * len(columns))
    body = {
        "source_file": origin.path.name, "source_sha256": origin.sha256, "encoding": origin.encoding,
        "trace_origin": trace_origin, "submitted_sha256": source.sha256,
        "mapping_sha256": mapping["mapping_sha256"] if mapping else None,
        "raw_sha256": digest([ids, raw_columns]), "input_sha256": digest([ids, values]),
        "alignment_sha256": digest([id_col, ids, lines, columns, alignments]),
        "columns": {col: digest([id_col, ids, alignments[col], raw_columns[col], values[col]])
                    for col in columns},
        "audit_file": audit_name, "audit_sha256": hashlib.sha256(audit).hexdigest(),
        "statistics": dict(stats),
    }
    record = {"source": policy["source"], "rules": rules, "rules_sha256": digest(rules),
              "batch": body, "batch_sha256": digest(body)}
    result.attrs["smiles_origin"] = {
        "path": str(origin.path), "lines": lines, "ids": ids,
        "columns": {name: spec[1] for name, spec in alignments.items()},
    }
    batch = SmilesBatch(result, record, audit, cells)
    if audit_dir is not None:
        batch.write(audit_dir)
    if errors:
        raise SmilesInputError(f"SMILES 解析失败 ({len(errors)})：" + " | ".join(errors[:5]), batch)
    return batch


def read_training_batch(loaded, *, audit_dir: Path | None = None) -> SmilesBatch:
    """Use the same text/ID projection for ordinary features, staged training and the wizard."""
    from yonod.config.contracts import resolve_config_path
    from .source import load_mapping, read_source

    dataset = loaded.effective["dataset"]
    source = read_source(resolve_config_path(loaded.path, dataset["path"]),
                         skip_blank=loaded.smiles_policy["mode"] == "legacy")
    id_col = dataset["sample_id_col"]
    roles = dataset["column_roles"]
    if id_col not in source.frame:
        raise ValueError(f"{source.path} 缺少 sample_id_col：{id_col}")
    if loaded.smiles_policy["mode"] == "canonical":
        frame = source.frame.copy()
    else:
        frame = pd.read_csv(source.path, dtype={k: str for k in roles.get("categoricals") or []})
        if len(frame) != len(source.frame):
            raise ValueError(f"{source.path} 旧读取流程与 CSV 原文行数不匹配")
        for column in [id_col, *(roles.get("conditions") or [])]:
            if column not in source.frame:
                raise ValueError(f"{source.path} 缺少 {column!r}")
            frame[column] = source.frame[column]
    mapping = load_mapping(dataset, loaded.path)
    if hashlib.sha256(source.path.read_bytes()).hexdigest() != source.sha256:
        raise ValueError(f"{source.path} 在读取中发生变化")
    trace = "submitted_csv"
    if (loaded.effective.get("metadata") or {}).get("wizard_column_mapping") and not mapping:
        trace = "prepared_csv_only"
    failure = None
    try:
        batch = prepare_smiles(source, frame, id_col=id_col, roles=roles,
                               policy=loaded.smiles_policy, mapping=mapping, trace_origin=trace)
    except SmilesInputError as exc:
        batch, failure = exc.batch, exc
    if audit_dir is not None:
        body = batch.record["batch"]
        path = audit_dir / body["audit_file"]
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != body["audit_sha256"]:
            # A label correction creates a new file-level audit. Old manifests
            # continue to reference the original immutable audit by name and hash.
            body["audit_file"] = "smiles_audit_" + body["audit_sha256"][:16] + ".csv"
            batch.record["batch_sha256"] = digest(body)
        batch.write(audit_dir)
    if failure:
        raise failure
    return batch
