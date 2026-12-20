"""CSV and audit boundaries shared by strict CV and frozen external tests."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from .. import smiles


def read_table(
    path: Path, policy: Mapping[str, str], *, text_columns: Iterable[str],
    usecols: Sequence[str] | None = None,
) -> tuple[smiles.SourceCSV, pd.DataFrame]:
    """Capture original cells before pandas inference, even for legacy runs.

    The external-test caller supplies an explicit projection excluding labels.
    A group key and a sample ID are opaque text, including leading zeroes.
    """
    source = smiles.read_source(path, usecols=usecols, skip_blank=policy["mode"] == "legacy")
    if policy["mode"] == "canonical":
        return source, source.frame.copy()
    frame = pd.read_csv(path, usecols=usecols)
    if len(frame) != len(source.frame):
        raise ValueError(f"{path} 的原文记录和读取行数不一致，请检查空行或 CSV 格式")
    for name in text_columns:
        if name in source.frame:
            frame[name] = source.frame[name].tolist()
    return source, frame


def descriptor_roles(roles: Mapping[str, Any], columns: Sequence[str]) -> dict[str, list[str]]:
    """Use only selected columns in descriptor order on each reaction side."""
    return {
        role: [column for column in columns if column in (roles.get(role + "s") or [])]
        for role in ("reactant", "product", "other")
    }


def write_config_snapshot(source: Path, destination: Path, digest: str, *, resume: bool) -> None:
    """Audit the original declaration without editing it or an existing copy."""
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"配置在读取后发生变化，请重新核对 {source}")
    if destination.exists() or resume:
        if not destination.is_file() or destination.read_bytes() != data:
            raise ValueError(f"缺少匹配的原始配置快照，请核对 {destination}")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as stream:
        stream.write(data)
