"""Publish the prediction table, manifest, and reports as one completed result."""

from __future__ import annotations

from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import yaml

from yonod.config.loader import ManifestDumper
from yonod.pipeline.prediction import _sha256_file

if TYPE_CHECKING:
    from pandas import DataFrame

    from yonod.config.loader import LoadedPredictionConfig
    from yonod.pipeline.prediction_service import PredictionBatch


_MARKDOWN_ENTITIES = str.maketrans({
    "|": "&#124;", "\\": "&#92;", "`": "&#96;", "*": "&#42;",
    "[": "&#91;", "]": "&#93;", "~": "&#126;", "\r": "", "\n": "<br>",
})


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def prediction_destination(config: LoadedPredictionConfig) -> Path:
    """Check the destination before inference and again before publication."""
    destination = config.output_root / "prediction"
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"预测输出已存在，请使用新任务名：{destination}")
    if config.output_root.exists() and not config.output_root.is_dir():
        raise ValueError(f"预测任务路径不是目录：{config.output_root}")
    for protected in (config.path, config.input_csv, config.source_manifest):
        if _overlap(destination, protected):
            raise ValueError(f"预测发布位置与配置、输入表或源清单重合：{protected}")
    return destination


def _manifest(config: LoadedPredictionConfig, result: PredictionBatch, table_path: Path) -> dict[str, Any]:
    contract = result.members[0].inputs
    record = result.smiles_batch.record
    training = result.source.manifest.get("smiles_preprocessing")
    return {
        "schema_version": "yonod_prediction_run/v2",
        "smiles_preprocessing": record,
        "input_roles": {field.name: field.role for field in contract.fields},
        "status": "complete",
        "project_name": config.data["project_name"],
        "config": {"path": str(config.path), "sha256": config.sha256},
        "input": {"path": str(config.input_csv), "sha256": result.input_sha256, "rows": len(result.table),
                  "units": dict(config.data["input"].get("units") or {})},
        "source": {
            "schema_version": result.source.manifest["schema_version"],
            "training_rules_sha256": training["rules_sha256"] if training else None,
            "training_batch_sha256": training["batch_sha256"] if training else None,
            "path": str(result.source.manifest_path),
            "sha256": result.source_manifest_sha256,
            "run_id": result.source.manifest["run_id"],
            "protocol": result.source.protocol,
            "descriptor": result.source.descriptor,
            "model": result.source.model,
        },
        "strategy": result.strategy,
        "target": {"name": contract.target, "unit": contract.target_unit, "scale": contract.target_scale},
        "sample_id_column": contract.id_column,
        "expected_member_count": result.expected_member_count,
        "member_count": len(result.members),
        "members": [
            {
                "repeat": member.repeat,
                "fold": member.fold,
                "bundle_path": str(member.bundle_path),
                "bundle_sha256": member.bundle_sha256,
                "model_path": str(member.model_path),
                "model_sha256": member.model_sha256,
            }
            for member in result.members
        ],
        "output": {"csv": table_path.name, "sha256": _sha256_file(table_path), "rows": len(result.table),
                   "prediction_column": str(result.table.columns[1]), "reports": ["report.html", "report.md"]},
    }


def _summary(manifest: dict[str, Any]) -> list[tuple[str, str]]:
    source = manifest["source"]
    target = manifest["target"]
    record = manifest["smiles_preprocessing"]
    rules, batch = record["rules"], record["batch"]
    runtime = rules.get("rdkit") or {}
    selection = manifest["strategy"]
    if selection == "single_fold":
        member = manifest["members"][0]
        selection = f"{selection} (repeat {member['repeat']}, fold {member['fold']})"
    return [
        ("任务", manifest["project_name"]),
        ("源运行", source["run_id"]),
        ("协议", source["protocol"]),
        ("模型组合", f"{source['descriptor']} × {source['model']}"),
        ("预测策略", selection),
        ("SMILES 预处理", rules["mode"] + " / " + record["source"]),
        ("本批规则", rules["schema"] + " / " + rules["missing"]),
        ("训练规则摘要", source["training_rules_sha256"] or "历史包未记录，原文和规范化过程不可核实"),
        ("本批规则摘要", record["rules_sha256"]),
        ("RDKit", runtime.get("version", "无分子列")),
        ("RDKit 内容摘要", (runtime.get("content") or {}).get("sha256", "无分子列")),
        ("本批审计", batch["audit_file"] + " / " + batch["audit_sha256"]),
        ("实际分子列", "、".join(batch["columns"]) or "无"),
        ("处理统计", "，".join(f"{k}={v}" for k, v in sorted(batch["statistics"].items()))),
        ("适用范围", "仅处理训练声明的分子列，按样本 ID 保留每行。"
                   + ("legacy 的规范值仅用作审计。" if rules["mode"] == "legacy" else "保留立体化学及全部片段。")),
        ("目标", target["name"]),
        ("目标单位", target["unit"] or "未声明"),
        ("目标尺度", target["scale"] or "未声明"),
        ("参与成员数 / 预期成员数", f"{manifest['member_count']} / {manifest['expected_member_count']}"),
        ("预测行数", str(manifest["output"]["rows"])),
    ]


def _markdown_cell(value: Any) -> str:
    return escape(str(value), quote=False).translate(_MARKDOWN_ENTITIES)


def _write_reports(directory: Path, manifest: dict[str, Any], table: DataFrame) -> None:
    summary = _summary(manifest)
    markdown = ["# 已保存模型的预测结果", ""]
    markdown.extend(f"- {label}：{_markdown_cell(value)}" for label, value in summary)
    markdown.extend([
        "",
        "[预测 CSV](predictions.csv) · [分子输入审计](smiles_audit.csv) · [运行清单](run_manifest.yaml)",
        "",
        "| " + " | ".join(_markdown_cell(column) for column in table.columns) + " |",
        "| --- | ---: |",
    ])
    markdown.extend(
        "| " + " | ".join(_markdown_cell(value) for value in row) + " |"
        for row in table.itertuples(index=False, name=None)
    )
    (directory / "report.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")

    details = "\n".join(f"<dt>{escape(label)}</dt><dd>{escape(str(value))}</dd>" for label, value in summary)
    table_html = table.to_html(index=False, escape=True, float_format=lambda value: repr(float(value)))
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>已保存模型的预测结果</title>
<style>
body {{ max-width: 70rem; margin: 2rem auto; padding: 0 1rem; font: 1rem/1.55 system-ui, sans-serif; }}
dl {{ display: grid; grid-template-columns: max-content 1fr; gap: .35rem 1.1rem; }}
dd {{ margin: 0; overflow-wrap: anywhere; }}
table {{ border-collapse: collapse; }}
th, td {{ border: 1px solid #cbd5e1; padding: .35rem .7rem; text-align: left; }}
th {{ background: #eef2f6; }}
td {{ white-space: pre-wrap; }}
td:last-child {{ text-align: right; font-variant-numeric: tabular-nums; }}
</style>
</head>
<body>
<main>
<h1>已保存模型的预测结果</h1>
<dl>
{details}
</dl>
<p><a href="predictions.csv">预测 CSV</a> · <a href="smiles_audit.csv">分子输入审计</a> · <a href="run_manifest.yaml">运行清单</a></p>
{table_html}
</main>
</body>
</html>
"""
    (directory / "report.html").write_text(html, encoding="utf-8")


def publish_prediction(config: LoadedPredictionConfig, result: PredictionBatch) -> Path:
    destination = prediction_destination(config)
    if _overlap(config.output_root, result.source.task_root):
        raise ValueError(f"预测任务目录与源训练结果重合：{result.source.task_root}")
    for path, expected in (
        (config.path, config.sha256),
        (config.input_csv, result.input_sha256),
        (result.source.manifest_path, result.source_manifest_sha256),
    ):
        if _sha256_file(path) != expected:
            raise ValueError(f"预测运行期间输入文件发生变化：{path}")

    config.output_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".prediction-", dir=config.output_root) as working_directory:
        staged = Path(working_directory) / "prediction"
        staged.mkdir()
        table_path = staged / "predictions.csv"
        result.table.to_csv(table_path, index=False, encoding="utf-8", lineterminator="\n")
        result.smiles_batch.write(staged)
        manifest = _manifest(config, result, table_path)
        _write_reports(staged, manifest, result.table)
        (staged / "run_manifest.yaml").write_text(
            yaml.dump(manifest, Dumper=ManifestDumper,
                      allow_unicode=True, sort_keys=False), encoding="utf-8",
        )
        prediction_destination(config)
        # The directory and complete manifest become visible together. A
        # competing publisher leaves a nonempty directory, so rename fails.
        staged.rename(destination)
    return destination
