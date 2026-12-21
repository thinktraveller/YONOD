"""One human-readable view of the strict and frozen molecular input records."""

from __future__ import annotations

import html
from typing import Any, Mapping

import pandas as pd


def _summary(name, record):
    rules = record["rules"]
    runtime = rules.get("rdkit") or {}
    batch = record["batch"]
    return {
        "范围": name, "模式": rules["mode"], "来源": record["source"],
        "规则版本": rules["schema"], "缺失规则": rules["missing"],
        "RDKit": runtime.get("version", "无分子列"),
        "处理统计": "，".join(f"{k}={v}" for k, v in sorted(batch["statistics"].items())),
        "追溯起点": batch["trace_origin"], "审计文件": "feature/docs/" + batch["audit_file"],
    }


def _comparisons(item, partition):
    """Keep ordered tuples intact. The first count is always for training."""
    for comparison in item["comparisons"]:
        def pair(key):
            return f"{comparison['train'][key]} / {comparison['test'][key]}"

        yield {
            "特征": item["descriptor"], "模型": "、".join(item.get("models", [])) or "仅审计",
            "划分": partition,
            "角色": " + ".join(comparison["roles"]), "有序列": " + ".join(comparison["columns"]),
            "原文唯一": pair("unique_raw"), "规范唯一": pair("unique_canonical"),
            "多写法结构": pair("multiple_spellings"), "重复行": pair("duplicate_rows"),
            "缺失": pair("missing"), "不可解析": pair("invalid"),
            "原文交集": comparison["raw_intersection"], "规范交集": comparison["canonical_intersection"],
            "交集内多写法": comparison["shared_with_multiple_spellings"],
        }


def molecular_report(manifest: Mapping[str, Any]) -> tuple[str, str]:
    """Render HTML and Markdown from saved records, without rerunning chemistry."""
    sections, markdown = [], []

    def note(value):
        sections.append(f"<p>{html.escape(value)}</p>")
        markdown.append(value)

    def table(title, rows):
        if not rows:
            return
        frame = pd.DataFrame.from_records(rows)
        sections.extend([
            f"<h3>{title}</h3>", '<div style="overflow-x:auto">',
            frame.to_html(index=False, escape=True, classes="data-table"), "</div>",
        ])
        lines = ["| " + " | ".join(frame.columns) + " |", "|" + "|".join("---" for _ in frame) + "|"]
        for row in frame.itertuples(index=False, name=None):
            values = [html.escape(str(value)).replace("|", "&#124;").replace("\n", " ") for value in row]
            lines.append("| " + " | ".join(values) + " |")
        markdown.extend(["### " + title, "\n".join(lines)])

    record = manifest.get("smiles_preprocessing")
    if not record:
        note("历史清单未记录 SMILES 预处理规则、原文映射和结构重叠，这些信息不可核实。")
        return sections[0], markdown[0]
    external = manifest.get("external_smiles_preprocessing")
    structure = manifest.get("structure_audit") or {}
    records = [("训练" if external else "开发集", record)]
    if external:
        records.append(("外测", external))
    for part, audit in structure.get("input_audits", {}).items():
        records.append(("完整结构审计 " + part, audit))
    table("SMILES 预处理", [_summary(name, data) for name, data in records])
    table("规则与运行环境", [
        {
            "范围": name, "规则摘要": data["rules_sha256"],
            "RDKit 内容摘要": ((data["rules"].get("rdkit") or {}).get("content") or {}).get("sha256", "无分子列"),
            "审计文件摘要": data["batch"]["audit_sha256"],
        } for name, data in records
    ])
    if record["rules"]["mode"] == "legacy":
        note("legacy 沿用原有编码输入。规范结构仅供核对，未作为模型输入。")
    else:
        note("canonical 使用 RDKit 的完整异构 SMILES。保留多片段、立体化学、同位素、形式电荷和原子映射。")
    if structure:
        columns = structure.get("columns") or {}
        table("冻结外测完整结构审计", [
            {
                "角色": role, "训练列": columns.get("train", {}).get(role, "未声明"),
                "外测列": columns.get("external", {}).get(role, "未声明"),
                "声明交集": structure["declared"][role],
                "实算交集": (structure["computed"] or {}).get(role, "仅核对声明，实算不可核实"),
                "状态": structure["status"],
            } for role in ("amine", "acid", "product")
        ])
        note("完整结构审计独立于模型可见列。所有模型预测完成后才读取外测标签。")
    visible, comparisons = [], []
    for item in manifest.get("smiles_overlap") or []:
        partition = "外测" if external else f"重复 {item['repeat']} 折 {item['fold']}"
        visible.append({
            "特征": item["descriptor"], "模型": "、".join(item["models"]),
            "划分": partition, "训练 / 留出": f"{item['train_size']} / {item['test_size']}",
            "可见列": "、".join(item["visible_columns"]),
            "不参与结构核对的普通类别或数值列": "、".join(item["non_molecular_columns"]) or "无",
        })
        comparisons.extend(_comparisons(item, partition))
    table("模型可见输入", visible)
    if structure.get("comparison"):
        comparisons.extend(_comparisons({"descriptor": "完整结构审计", **structure["comparison"]}, "外测"))
    if comparisons:
        note("成对计数按训练 / 留出（或外测）排列。有序组合中缺失或不可解析的行不计入规范交集。"
             "重复行按规范结构统计，保留每条实验记录。结构重叠本身不能证明泄漏。")
        table("结构重叠", comparisons)
    else:
        note("没有可核对的分子列或对应成员记录，结构重叠不可核实。")
    return "".join(sections), "\n\n".join(markdown)
