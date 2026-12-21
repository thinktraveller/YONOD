"""Capture CSV cells before interpreting missing values, column types or roles."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

from yonod.config.contracts import resolve_config_path


@dataclass(frozen=True)
class SourceCSV:
    path: Path
    encoding: str
    sha256: str
    frame: pd.DataFrame
    lines: tuple[int, ...]
    blank_lines: tuple[int, ...]


def read_source(path: Path | str, *, encoding: str = "utf-8-sig",
                usecols: Iterable[str] | None = None, skip_blank: bool = False) -> SourceCSV:
    """Read one immutable snapshot. Line numbers are physical starts of CSV records."""
    path = Path(path).resolve()
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    reader = csv.reader(io.StringIO(data.decode(encoding), newline=""), strict=True)
    line = 1
    try:
        header = next(reader, [])
        if not header or any(not name.strip() or "\x00" in name for name in header):
            raise ValueError(f"{path} CSV 第 1 行必须有非空列名")
        if len(set(header)) != len(header):
            raise ValueError(f"{path} CSV 第 1 行重复列名")
        columns = list(dict.fromkeys(usecols)) if usecols is not None else header
        missing = [name for name in columns if name not in header]
        if missing:
            raise ValueError(f"{path} CSV 缺少必需列：{', '.join(missing)}")
        indexes = [header.index(name) for name in columns]
        lines, blanks, records = [], [], []
        while True:
            line = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if skip_blank and (not row or len(row) == len(header) and not any(row)):
                blanks.append(line)
                continue
            if len(row) != len(header):
                raise ValueError(f"{path} CSV 第 {line} 行含 {len(row)} 列，应有 {len(header)} 列")
            if any("\x00" in row[i] for i in indexes):
                raise ValueError(f"{path} CSV 第 {line} 行含无法无损表示的 NUL 字符")
            lines.append(line)
            records.append([row[i] for i in indexes])
    except csv.Error as exc:
        raise ValueError(f"{path} CSV 第 {line} 行格式无效：{exc}") from exc
    return SourceCSV(path, encoding, digest, pd.DataFrame(records, columns=columns, dtype=str),
                     tuple(lines), tuple(blanks))


def split_field(value: str, *, product: bool = False) -> list[str]:
    """Expand wizard fields only. Periods and bonds belong to a single cell."""
    value = value.strip()
    if not value:
        return []
    if product:
        return [value]
    if "," in value and ";" in value:
        raise ValueError("同时含逗号和分号，无法确定组分分隔符")
    delimiter = "," if "," in value else ";" if ";" in value else None
    fields = value.split(delimiter) if delimiter else re.split(r" +", value)
    parts = []
    for field in fields:
        part = field.strip()
        if len(part) > 1 and part[0] == part[-1] and part[0] in "\"'":
            part = part[1:-1].strip()
        if not part or any(char.isspace() for char in part):
            raise ValueError("分隔符有歧义，存在空片段或未分开的文本")
        parts.append(part)
    return parts


def split_legacy_field(value: str) -> list[str]:
    """Retain the wizard's original delimiter priority and quoting rules."""
    value = value.strip()
    parts = [value]
    for sep in (",", ";", " "):
        if sep in value:
            fields = [s.strip() for s in value.split(sep) if s.strip()]
            fields = [s for s in fields if s not in (".", ",", ";", " ")]
            if fields:
                parts = fields
                break
    return [s[1:-1].strip() if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"') else s for s in parts]


def load_mapping(dataset: Mapping[str, Any], config_path: Path | str) -> dict[str, Any] | None:
    """A declared mapping must be present and bound to both original and prepared data."""
    if "smiles_mapping" not in dataset:
        return None
    link = dataset["smiles_mapping"]
    path = resolve_config_path(config_path, link["path"])
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != link["sha256"]:
        raise ValueError(f"dataset.smiles_mapping 缺失或 SHA-256 不匹配：{path}")
    record = json.loads(path.read_text(encoding="utf-8"))
    required = {"schema", "original", "prepared_sha256", "id_column", "columns", "rows", "mode"}
    if (not isinstance(record, dict) or not required.issubset(record) or
            record["schema"] != "yonod.smiles-mapping/v1" or
            record["id_column"] != dataset["sample_id_col"]):
        raise ValueError(f"dataset.smiles_mapping 版本、字段或 ID 列不匹配：{path}")
    info = record["original"]
    source = read_source(resolve_config_path(config_path, info["path"]),
                         encoding=info["encoding"], skip_blank=True)
    if source.sha256 != info["sha256"]:
        raise ValueError(f"dataset.smiles_mapping 原表 SHA-256 不匹配：{source.path}")
    return dict(record, original_csv=source, mapping_sha256=link["sha256"])


def check_mapping(mapping: Mapping[str, Any], source: SourceCSV, columns: list[str],
                  id_col: str, mode: str) -> SourceCSV:
    origin = mapping["original_csv"]
    if source.sha256 != mapping["prepared_sha256"]:
        raise ValueError(f"dataset.smiles_mapping 准备表 SHA-256 不匹配：{source.path}")
    rows = mapping["rows"]
    expected = list(zip(origin.lines, origin.frame[id_col]))
    if (mapping["mode"] != mode or mapping["id_column"] != id_col or
            expected != [(r["line"], r["id"]) for r in rows] or
            [r["id"] for r in rows if not r["excluded"]] != source.frame[id_col].tolist()):
        raise ValueError("dataset.smiles_mapping 模式、源行或样本 ID 顺序不匹配")
    fields = mapping["columns"]
    if (not set(columns).issubset(fields) or
            any(fields[c]["column"] not in origin.frame for c in columns)):
        raise ValueError("dataset.smiles_mapping 缺少分子列或原始列")
    # Verify declared fragment indices and text, even when a mapping file
    # was edited along with its checksum. Never infer widths from a new batch.
    grouped = {}
    for target, spec in fields.items():
        if (target not in source.frame or spec.get("column") not in origin.frame or
                type(spec.get("fragment")) is not int or spec["fragment"] < 1 or
                spec.get("role") not in {"reactants", "products", "others"}):
            raise ValueError(f"dataset.smiles_mapping 展开列记录无效：{target}")
        grouped.setdefault((spec["column"], spec["role"]), []).append(target)
    positions = [i for i, row in enumerate(rows) if not row["excluded"]]
    original = origin.frame
    if mode == "legacy":
        original = pd.read_csv(origin.path, encoding=origin.encoding,
                               skiprows=[line - 1 for line in origin.blank_lines])
        if len(original) != len(origin.frame):
            raise ValueError("dataset.smiles_mapping 旧表行数不一致")
    for (column, role), targets in grouped.items():
        targets.sort(key=lambda name: fields[name]["fragment"])
        if [fields[c]["fragment"] for c in targets] != list(range(1, len(targets) + 1)):
            raise ValueError(f"dataset.smiles_mapping 片段序号不连续：{column}")
        if len(targets) > 1 and any(not c.endswith(f"-{i}") for i, c in enumerate(targets, 1)):
            raise ValueError(f"dataset.smiles_mapping 展开列与片段序号不符：{column}")
        actual = source.frame[targets].values.tolist()
        for j, i in enumerate(positions):
            value = original[column].iloc[i]
            text = "" if pd.isna(value) else str(value).strip()
            if role == "products" or not text:
                pieces = [text]
            else:
                pieces = split_field(text) if mode == "canonical" else split_legacy_field(text)
            if actual[j] != pieces + [""] * (len(targets) - len(pieces)):
                raise ValueError(f"dataset.smiles_mapping 源表第 {origin.lines[i]} 行 {column!r} 与准备表不符")
    return origin
