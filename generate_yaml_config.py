"""
YONOD 数据集输入向导 (Dataset Input Wizard)

完全重构的数据集输入与建模配置流程,采用向导式、逐列声明的交互方式。

核心功能:
1. 逐列声明列角色(标签、反应物SMILES、产物SMILES、其他组分SMILES、条件数值)
2. 合法性检验(SMILES合法性、数值合法性)
3. 生成规范数据集(固定列顺序，写入 feature/docs/)
4. 生成列映射文件(记录原始列名→角色→新列名的对应关系)
5. 生成非法输入报告(Markdown格式，写入 report/)
6. 生成经校验的标准 schema-2 YAML，保存到 config/<任务名>.yaml
7. 仅准备数据与配置，不计算描述符、训练或预测；建模由 yonod.py 单独启动

作者: YONOD构建专家
版本: v1.1
日期: 2026-09-03
"""

import os
import re
import argparse
import sys
import pandas as pd
import numpy as np
from typing import Dict, List, Optional, Set
from datetime import datetime
from pathlib import Path

import yaml
from rdkit import Chem
from rdkit import RDLogger

# 静默RDKit警告信息
RDLogger.DisableLog('rdApp.*')


def _create_project_output_layout(project_folder: str) -> Dict[str, str]:
    """Create the stable output layout for a newly configured project."""
    layout = {
        'feature': os.path.join(project_folder, 'feature'),
        'runs': os.path.join(project_folder, 'runs'),
        'docs': os.path.join(project_folder, 'feature', 'docs'),
        'pictures': os.path.join(project_folder, 'pictures'),
        'report': os.path.join(project_folder, 'report'),
    }
    for path in layout.values():
        os.makedirs(path, exist_ok=True)
    return layout


def step1_collect_basic_info(*, config_generation_only: bool = False) -> Dict:
    """
    步骤1: 收集基本信息

    收集信息:
    1. 数据集路径或配置文件路径(必选)
       - CSV文件: 进入向导流程,需收集项目名称和文件夹
       - schema-2 YAML 文件: 返回后校验；仅生成模式不启动建模
    2. 项目名称(仅CSV模式必选)
    3. 项目文件夹位置(仅CSV模式,可选,默认为 result/<项目名称>)

    Returns:
        dict: {
            'dataset_path': str,
            'is_config_file': bool,
            'project_name': str,      # YAML 模式时为None
            'project_folder': str     # YAML 模式时为None
        }
    """
    print("=" * 60)
    print("步骤1: 指定数据集/配置文件")
    print("=" * 60)

    # 1. 输入数据集路径或配置文件路径
    dataset_path = None
    is_config_file = False

    while True:
        prompt = "\n请输入数据集路径(CSV)或配置文件路径(schema-2 YAML)"
        if config_generation_only:
            prompt += "，或输入 predict 使用已有模型"
        file_path = input(prompt + ": ").strip()
        if config_generation_only and file_path.lower() == "predict":
            return {"prepare_prediction": True}

        if not os.path.exists(file_path):
            print("[X] 文件不存在,请重新输入")
            continue

        if file_path.endswith('.csv'):
            print(f"[OK] CSV数据集文件: {file_path}")
            dataset_path = file_path
            is_config_file = False
            break
        elif file_path.lower().endswith(('.yaml', '.yml')):
            print(f"[OK] YAML配置文件: {file_path}")
            dataset_path = file_path
            is_config_file = True
            # YAML 模式: 立即返回,不再收集项目名称和文件夹。
            return {
                'dataset_path': dataset_path,
                'is_config_file': True,
                'project_name': None,
                'project_folder': None
            }
        elif file_path.lower().endswith('.json'):
            print("[X] JSON 已不再是可执行运行配置；请参照 example.yaml 创建 schema-2 YAML。")
        else:
            print("[X] 文件格式不支持,请输入 CSV 或 schema-2 YAML 文件")

    # CSV模式: 继续收集项目名称和文件夹
    print("\n" + "=" * 60)
    print("步骤1(续): 设置项目名称和项目文件夹")
    print("=" * 60)

    # 2. 输入项目名称
    while True:
        project_name = input("\n请输入项目名称(仅英文字母、数字、下划线、短横杠): ").strip()
        if re.match(r'^[a-zA-Z0-9_-]+$', project_name):
            print(f"[OK] 项目名称: {project_name}")
            break
        else:
            print("[X] 项目名称只能包含英文字母、数字、下划线、短横杠")

    if config_generation_only:
        repository = Path(__file__).resolve().parent
        destination = repository / 'config' / f'{project_name}.yaml'
        project_folder = repository / 'result' / project_name
        if destination.exists():
            raise FileExistsError(f"任务配置已存在，请使用新的项目名称：{destination}")
        if project_folder.exists() and any(project_folder.iterdir()):
            raise FileExistsError(f"任务目录已有内容，请使用新的项目名称：{project_folder}")
        project_folder.mkdir(parents=True, exist_ok=True)
        layout = _create_project_output_layout(str(project_folder))
        print(f"[OK] 仅生成模式：YAML 将写入 {destination}")
        print(f"     数据准备文件：{layout['docs']}")
        return {
            'dataset_path': dataset_path,
            'is_config_file': False,
            'project_name': project_name,
            'project_folder': str(project_folder),
        }

    # 3. 输入项目文件夹位置(默认为 result/<项目名称>)
    default_folder = os.path.join('result', project_name)
    print(f"\n请输入项目文件夹位置(默认: {default_folder})")

    while True:
        user_input = input(f"项目文件夹 [{default_folder}]: ").strip()
        project_folder = user_input if user_input else default_folder

        if os.path.isdir(project_folder) or not os.path.exists(project_folder):
            os.makedirs(project_folder, exist_ok=True)
            layout = _create_project_output_layout(project_folder)
            print(f"[OK] 项目文件夹: {project_folder}")
            print(f"     文档: {layout['docs']}")
            print(f"     图片: {layout['pictures']}")
            print(f"     报告: {layout['report']}")
            break
        else:
            print("[X] 路径无效或不是文件夹")

    return {
        'dataset_path': dataset_path,
        'is_config_file': is_config_file,
        'project_name': project_name,
        'project_folder': project_folder
    }


def _precheck_csv_format(file_path: str, encoding: str = 'utf-8') -> List[Dict]:
    """
    预检查 CSV 文件格式，检测字段数不一致的行

    Args:
        file_path: CSV 文件路径
        encoding: 文件编码

    Returns:
        list: 问题行列表，每个元素为 {'line_num': int, 'expected': int, 'actual': int, 'content': str}
    """
    import csv

    bad_lines = []

    try:
        with open(file_path, 'r', encoding=encoding, newline='') as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if header is None:
                return []

            expected_fields = len(header)

            for line_num, row in enumerate(reader, start=2):  # 从第2行开始（第1行是表头）
                # 电子表格有时会把尾部空行写为 `,,,,`。这些记录不含实际数据，
                # 即使分隔符数量与表头不一致也不应当作为格式错误报告。
                if not row or all(not field.strip() for field in row):
                    continue

                actual_fields = len(row)
                if actual_fields != expected_fields:
                    # 截断过长的内容，避免输出过多
                    content_preview = ','.join(row)
                    if len(content_preview) > 100:
                        content_preview = content_preview[:100] + '...'
                    bad_lines.append({
                        'line_num': line_num,
                        'expected': expected_fields,
                        'actual': actual_fields,
                        'content': content_preview
                    })

    except UnicodeDecodeError:
        # 编码问题会在后续处理中捕获
        pass

    return bad_lines


def _find_delimiter_only_empty_rows(file_path: str, encoding: str) -> List[int]:
    """返回仅含逗号和空白字符的记录在文件中的零基行号。"""
    empty_row_indices = []

    with open(file_path, 'r', encoding=encoding, newline='') as f:
        for row_index, line in enumerate(f):
            if row_index == 0:
                continue

            stripped_line = line.strip()
            if ',' in stripped_line and not stripped_line.strip(',').strip():
                empty_row_indices.append(row_index)

    return empty_row_indices


def load_and_preview_dataset(dataset_path: str) -> pd.DataFrame:
    """
    加载数据集并展示基本信息

    Args:
        dataset_path: 数据集文件路径

    Returns:
        pd.DataFrame: 原始数据集

    Raises:
        UnicodeDecodeError: 如果CSV文件编码不是UTF-8
        pd.errors.ParserError: 如果CSV格式错误且无法恢复
    """
    # 尝试的编码列表
    encodings_to_try = ['utf-8', 'gbk', 'latin1']

    df = None
    used_encoding = None
    parser_error = None
    delimiter_only_empty_rows = []

    for encoding in encodings_to_try:
        try:
            delimiter_only_empty_rows = _find_delimiter_only_empty_rows(dataset_path, encoding)
            # 首先尝试严格模式读取
            df = pd.read_csv(
                dataset_path,
                encoding=encoding,
                skiprows=delimiter_only_empty_rows or None
            )
            used_encoding = encoding
            if encoding != 'utf-8':
                print(f"[OK] 使用 {encoding.upper()} 编码成功读取")
            break

        except UnicodeDecodeError:
            # 编码不匹配，尝试下一个
            if encoding != encodings_to_try[-1]:
                print(f"[!] {encoding.upper()} 编码读取失败，尝试其他编码...")
            continue

        except pd.errors.ParserError as e:
            parser_error = e
            used_encoding = encoding
            break

    # 如果所有编码都失败（UnicodeDecodeError）
    if df is None and parser_error is None:
        raise UnicodeDecodeError(
            'utf-8', b'', 0, 1,
            f"无法使用 {', '.join(encodings_to_try)} 编码读取文件"
        )

    # 处理 ParserError：CSV 格式问题
    if parser_error is not None:
        print(f"\n[!] CSV 格式错误: {parser_error}")
        print("\n正在分析问题行...")

        # 预检查找出问题行
        bad_lines = _precheck_csv_format(dataset_path, used_encoding)

        if bad_lines:
            print(f"\n[!] 发现 {len(bad_lines)} 行字段数不一致:")
            print("-" * 70)
            # 最多显示前 10 行问题
            for i, bl in enumerate(bad_lines[:10]):
                print(f"  行 {bl['line_num']}: 期望 {bl['expected']} 个字段，实际 {bl['actual']} 个")
                print(f"       内容预览: {bl['content']}")
            if len(bad_lines) > 10:
                print(f"  ... 还有 {len(bad_lines) - 10} 行问题未显示")
            print("-" * 70)

            print("\n[?] 常见原因及修复建议:")
            print("  1. 字段内容包含未转义的逗号 → 用引号包裹该字段")
            print("  2. 引号不匹配（如单独的引号） → 检查并修复引号配对")
            print("  3. 数据行被意外换行 → 检查该行是否被拆分到多行")
            print("  4. 使用了错误的分隔符 → 确认使用逗号作为分隔符")

        # 尝试使用宽松模式读取
        print("\n[!] 尝试跳过问题行继续读取...")

        try:
            # pandas >= 1.3.0 使用 on_bad_lines 参数
            df = pd.read_csv(
                dataset_path,
                encoding=used_encoding,
                skiprows=delimiter_only_empty_rows or None,
                on_bad_lines='warn'  # 'skip' 静默跳过，'warn' 显示警告
            )
            skipped_count = len(bad_lines) if bad_lines else 0
            print(f"[OK] 已跳过 {skipped_count} 行问题数据，成功读取剩余数据")
            print(f"[!] 警告: 跳过的行不会参与后续处理，请在源文件中修复问题行")

        except TypeError:
            # pandas < 1.3.0 使用旧参数
            try:
                df = pd.read_csv(
                    dataset_path,
                    encoding=used_encoding,
                    skiprows=delimiter_only_empty_rows or None,
                    error_bad_lines=False,
                    warn_bad_lines=True
                )
                skipped_count = len(bad_lines) if bad_lines else 0
                print(f"[OK] 已跳过 {skipped_count} 行问题数据，成功读取剩余数据")
                print(f"[!] 警告: 跳过的行不会参与后续处理，请在源文件中修复问题行")

            except Exception as fallback_error:
                # 无法恢复，抛出原始错误
                print(f"\n[X] 无法自动修复 CSV 格式问题")
                print(f"    请手动检查并修复上述问题行后重试")
                raise parser_error from fallback_error

        except Exception as fallback_error:
            # 无法恢复，抛出原始错误
            print(f"\n[X] 无法自动修复 CSV 格式问题: {fallback_error}")
            print(f"    请手动检查并修复上述问题行后重试")
            raise parser_error from fallback_error

    if delimiter_only_empty_rows:
        print(f"[OK] 已忽略 {len(delimiter_only_empty_rows)} 行仅包含分隔符的空记录")

    print(f"\n数据集基本信息:")
    print(f"  总行数: {len(df)}")
    print(f"  总列数: {len(df.columns)}")

    # 检查是否有重复列名
    duplicate_cols = df.columns[df.columns.duplicated()].tolist()
    if duplicate_cols:
        print(f"\n[!] 警告: 数据集存在重复列名，Pandas 已自动添加后缀: {duplicate_cols}")

    print(f"\n列序号和列名称:")
    for idx, col in enumerate(df.columns):
        print(f"  [{idx}] {col}")

    return df


# ==================== 步骤2: 逐列声明列角色和名称 ====================

def step2_select_columns(df: pd.DataFrame) -> List[int]:
    """
    步骤2.1: 从原始数据集中选择需要的列

    Args:
        df: 原始数据集DataFrame

    Returns:
        list: 选中的列索引列表
    """
    print("\n" + "=" * 60)
    print("步骤2.1: 选择需要的列")
    print("=" * 60)
    print("当前所有列:")
    for idx, col in enumerate(df.columns):
        print(f"  [{idx}] {col}")

    print("\n请输入需要的列序号,用逗号分隔(例如: 0,1,3,5)")
    print("或直接回车选择全部列")

    while True:
        user_input = input("列序号: ").strip()

        if user_input == '':
            selected_indices = list(range(len(df.columns)))
            break

        try:
            selected_indices = [int(x.strip()) for x in user_input.split(',')]
            # 验证索引有效性
            if all(0 <= idx < len(df.columns) for idx in selected_indices):
                break
            else:
                print("[X] 存在无效的列序号,请重新输入")
        except ValueError:
            print("[X] 输入格式错误,请使用逗号分隔的数字")

    selected_columns = [df.columns[idx] for idx in selected_indices]
    print(f"\n[OK] 已选择 {len(selected_columns)} 列:")
    for idx, col in zip(selected_indices, selected_columns):
        print(f"  [{idx}] {col}")

    return selected_indices


def validate_numeric_column(df: pd.DataFrame, col_idx: int) -> Set[int]:
    """
    验证数值列,返回非法行索引集合

    非法情况:
    1. 非数值值
    2. 空值(NaN)

    Returns:
        set: 非法行索引集合
    """
    column = df.iloc[:, col_idx]
    invalid_rows = set()

    for idx, value in enumerate(column):
        # 检查空值
        if pd.isna(value):
            invalid_rows.add(idx)
            continue

        # 去除方括号包裹（如果存在）
        test_value = value
        if isinstance(value, str) and len(value) >= 2 and value[0] == '[' and value[-1] == ']':
            test_value = value[1:-1]

        # 去除英文引号包裹（如果存在）
        if isinstance(test_value, str) and len(test_value) >= 2:
            if (test_value[0] == '"' and test_value[-1] == '"') or \
               (test_value[0] == "'" and test_value[-1] == "'"):
                test_value = test_value[1:-1]

        # 检查是否为数值
        try:
            float(test_value)
        except (ValueError, TypeError):
            invalid_rows.add(idx)

    return invalid_rows


def validate_numeric_column_allow_empty(df: pd.DataFrame, col_idx: int) -> Set[int]:
    """
    验证数值列(允许空值),返回非法行索引集合

    非法情况: 非数值值(但空值允许)
    """
    column = df.iloc[:, col_idx]
    invalid_rows = set()

    for idx, value in enumerate(column):
        if pd.isna(value):
            continue  # 空值允许

        # 去除方括号包裹（如果存在）
        test_value = value
        if isinstance(value, str) and len(value) >= 2 and value[0] == '[' and value[-1] == ']':
            test_value = value[1:-1]

        # 去除英文引号包裹（如果存在）
        if isinstance(test_value, str) and len(test_value) >= 2:
            if (test_value[0] == '"' and test_value[-1] == '"') or \
               (test_value[0] == "'" and test_value[-1] == "'"):
                test_value = test_value[1:-1]

        try:
            float(test_value)
        except (ValueError, TypeError):
            invalid_rows.add(idx)

    return invalid_rows


def validate_smiles_column(df: pd.DataFrame, col_idx: int, allow_empty: bool = False) -> Set[int]:
    """
    验证SMILES列,返回非法行索引集合

    Args:
        df: 数据集
        col_idx: 列索引
        allow_empty: 是否允许空值(others列允许,reactant/product列不允许)

    非法情况:
    1. 非法SMILES(RDKit无法解析)
    2. 空值(如果allow_empty=False)

    Returns:
        set: 非法行索引集合
    """
    column = df.iloc[:, col_idx]
    invalid_rows = set()

    for idx, value in enumerate(column):
        # 检查空值
        if pd.isna(value) or str(value).strip() == '':
            if not allow_empty:
                invalid_rows.add(idx)
            continue

        # 将值转为字符串
        smiles_str = str(value).strip()

        # 去除英文引号包裹（如果存在）
        if len(smiles_str) >= 2:
            if (smiles_str[0] == '"' and smiles_str[-1] == '"') or \
               (smiles_str[0] == "'" and smiles_str[-1] == "'"):
                smiles_str = smiles_str[1:-1].strip()

        # 规范化处理: 将逗号替换为点号(符合RDKit标准)
        # 数据集中可能使用逗号表示离子对,需转换为标准格式
        smiles_normalized = smiles_str.replace(',', '.')

        # 两级验证策略:
        # 1. 先尝试直接解析完整SMILES(支持离子对和多分子体系)
        mol = Chem.MolFromSmiles(smiles_normalized)
        if mol is not None:
            continue  # 直接解析成功,跳过分隔符拆分

        # 2. 直接解析失败时,尝试按分隔符拆分验证
        separators = ['.', ' ', ';']
        molecules = [smiles_normalized]  # 默认当作单个分子

        for sep in separators:
            if sep in smiles_normalized:
                molecules = [s.strip() for s in smiles_normalized.split(sep) if s.strip()]
                break

        # 验证每个分子
        for mol_smiles in molecules:
            mol = Chem.MolFromSmiles(mol_smiles)
            if mol is None:
                invalid_rows.add(idx)
                break

    return invalid_rows


def validate_product_column(df: pd.DataFrame, col_idx: int) -> Set[int]:
    """
    验证产物列,返回非法行索引集合

    产物列特殊要求:
    1. 不能为空
    2. 必须是合法SMILES
    3. 允许点号(用于离子对,如[O-].[Na+])
    4. 不允许分号、空格等非标准分隔符

    注: 验证前会自动将逗号替换为点号以符合RDKit标准
    """
    column = df.iloc[:, col_idx]
    invalid_rows = set()

    for idx, value in enumerate(column):
        # 检查空值
        if pd.isna(value) or str(value).strip() == '':
            invalid_rows.add(idx)
            continue

        smiles_str = str(value).strip()

        # 去除英文引号包裹（如果存在）
        if len(smiles_str) >= 2:
            if (smiles_str[0] == '"' and smiles_str[-1] == '"') or \
               (smiles_str[0] == "'" and smiles_str[-1] == "'"):
                smiles_str = smiles_str[1:-1].strip()

        # 规范化处理: 将逗号替换为点号(符合RDKit标准)
        smiles_normalized = smiles_str.replace(',', '.')

        # 检查是否含有非法分隔符(分号、空格)
        # 允许点号(用于离子对或多分子产物,由用户判断是否合理)
        if any(sep in smiles_normalized for sep in [';', ' ']):
            invalid_rows.add(idx)
            continue

        # 验证SMILES(支持离子型产物如[O-].[Na+])
        mol = Chem.MolFromSmiles(smiles_normalized)
        if mol is None:
            invalid_rows.add(idx)

    return invalid_rows


def step2_2_declare_label_column(df: pd.DataFrame, available_columns: List[int], used_names: Set[str]) -> Dict:
    """
    步骤2.2: 声明标签列(label)

    Args:
        df: 原始数据集
        available_columns: 可用列索引列表
        used_names: 已使用的列名称集合

    Returns:
        dict: {'origin_idx': int, 'origin_name': str, 'role': 'label', 'name': str, 'invalid_rows': set}
    """
    print("\n" + "=" * 60)
    print("步骤2.2: 声明标签列(label)")
    print("=" * 60)
    print("可选列:")
    for idx in available_columns:
        print(f"  [{idx}] {df.columns[idx]}")

    # 选择列
    while True:
        try:
            col_idx = int(input("请输入标签列序号(只能选择1列): ").strip())
            if col_idx in available_columns:
                break
            else:
                print("[X] 该列不在可选列表中")
        except ValueError:
            print("[X] 请输入有效的数字")

    origin_name = df.columns[col_idx]

    # 输入列名称
    default_name = 'yield'
    print(f"\n请为此列指定名称(默认: {default_name})")
    print("列名称只能包含英文字母、数字、下划线、连字符")

    while True:
        name = input(f"列名称[{default_name}]: ").strip() or default_name

        # 验证名称格式
        if not re.match(r'^[a-zA-Z0-9_-]+$', name):
            print("[X] 列名称只能包含英文、数字、下划线、连字符")
            continue

        # 验证名称唯一性
        if name in used_names:
            print(f"[X] 列名称'{name}'已被使用,请使用其他名称")
            continue

        break

    # 合法性检验: 排除非数值和空值
    invalid_rows = validate_numeric_column(df, col_idx)

    print(f"\n[OK] 标签列配置完成:")
    print(f"  原始列名: {origin_name}")
    print(f"  新列名: {name}")
    print(f"  非法行数: {len(invalid_rows)}")

    used_names.add(name)
    available_columns.remove(col_idx)

    return {
        'origin_idx': col_idx,
        'origin_name': origin_name,
        'role': 'label',
        'name': name,
        'invalid_rows': invalid_rows
    }


def step2_3_declare_reactant_columns(df: pd.DataFrame, available_columns: List[int], used_names: Set[str]) -> List[Dict]:
    """
    步骤2.3: 声明反应物SMILES列(可多列)

    Returns:
        list[dict]: 每个dict包含 origin_idx, origin_name, role='reactant', name, invalid_rows
    """
    print("\n" + "=" * 60)
    print("步骤2.3: 声明反应物SMILES列")
    print("=" * 60)

    reactant_columns = []

    while True:
        if not available_columns:
            print("可选列已全部声明完毕")
            break

        print("\n当前可选列:")
        for idx in available_columns:
            print(f"  [{idx}] {df.columns[idx]}")

        user_input = input("\n请输入反应物列序号(多列用逗号分隔,直接回车结束): ").strip()

        if not user_input:
            break

        try:
            col_indices = [int(x.strip()) for x in user_input.split(',')]

            # 验证有效性
            if not all(idx in available_columns for idx in col_indices):
                print("[X] 存在无效的列序号")
                continue

            # 为每列声明名称
            for col_idx in col_indices:
                origin_name = df.columns[col_idx]
                default_name = 'reactant'

                print(f"\n为列 [{col_idx}] {origin_name} 指定名称(默认: {default_name})")

                while True:
                    name = input(f"列名称[{default_name}]: ").strip() or default_name

                    if not re.match(r'^[a-zA-Z0-9_-]+$', name):
                        print("[X] 列名称只能包含英文、数字、下划线、连字符")
                        continue

                    if name in used_names:
                        print(f"[X] 列名称'{name}'已被使用")
                        continue

                    break

                # 合法性检验: 排除非法SMILES和空值
                invalid_rows = validate_smiles_column(df, col_idx, allow_empty=False)

                print(f"[OK] 非法行数: {len(invalid_rows)}")

                reactant_columns.append({
                    'origin_idx': col_idx,
                    'origin_name': origin_name,
                    'role': 'reactant',
                    'name': name,
                    'invalid_rows': invalid_rows
                })

                used_names.add(name)
                available_columns.remove(col_idx)

        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 共声明 {len(reactant_columns)} 个反应物列")
    return reactant_columns


def step2_4_declare_product_column(df: pd.DataFrame, available_columns: List[int], used_names: Set[str]) -> Dict:
    """
    步骤2.4: 声明产物SMILES列(必须且只能1列)

    关键要求:
    - 每个单元格只能包含一个独立的SMILES(不含分隔符)

    Returns:
        dict: origin_idx, origin_name, role='product', name, invalid_rows
    """
    print("\n" + "=" * 60)
    print("步骤2.4: 声明产物SMILES列")
    print("=" * 60)
    print("[!] 产物列要求: 每个单元格只能包含一个独立的SMILES")
    print("    不允许含有分隔符(点号.、分号;、逗号,)")
    print()

    print("可选列:")
    for idx in available_columns:
        print(f"  [{idx}] {df.columns[idx]}")

    # 选择列
    while True:
        try:
            col_idx = int(input("请输入产物列序号(只能选择1列): ").strip())
            if col_idx in available_columns:
                break
            else:
                print("[X] 该列不在可选列表中")
        except ValueError:
            print("[X] 请输入有效的数字")

    origin_name = df.columns[col_idx]
    default_name = 'product'

    print(f"\n请为此列指定名称(默认: {default_name})")

    while True:
        name = input(f"列名称[{default_name}]: ").strip() or default_name

        if not re.match(r'^[a-zA-Z0-9_-]+$', name):
            print("[X] 列名称只能包含英文、数字、下划线、连字符")
            continue

        if name in used_names:
            print(f"[X] 列名称'{name}'已被使用")
            continue

        break

    # 合法性检验: 排除非法SMILES、空值、含分隔符的SMILES
    invalid_rows = validate_product_column(df, col_idx)

    print(f"\n[OK] 产物列配置完成:")
    print(f"  原始列名: {origin_name}")
    print(f"  新列名: {name}")
    print(f"  非法行数: {len(invalid_rows)}")

    used_names.add(name)
    available_columns.remove(col_idx)

    return {
        'origin_idx': col_idx,
        'origin_name': origin_name,
        'role': 'product',
        'name': name,
        'invalid_rows': invalid_rows
    }


def suggest_others_name(origin_name: str) -> str:
    """
    根据原始列名推荐智能命名

    规则:
    - 包含'溶剂'/'solvent' → 'solvent'
    - 包含'催化'/'catalyst' → 'catalyst'
    - 包含'试剂'/'reagent' → 'reagent'
    - 包含'碱'/'base' → 'base'
    - 否则返回原始列名
    """
    origin_lower = origin_name.lower()

    if '溶剂' in origin_name or 'solvent' in origin_lower:
        return 'solvent'
    elif '催化' in origin_name or 'catalyst' in origin_lower:
        return 'catalyst'
    elif '试剂' in origin_name or 'reagent' in origin_lower:
        return 'reagent'
    elif '碱' in origin_name or 'base' in origin_lower:
        return 'base'
    else:
        return origin_name


def step2_5_declare_others_columns(df: pd.DataFrame, available_columns: List[int], used_names: Set[str]) -> List[Dict]:
    """
    步骤2.5: 声明其他组分SMILES列(可多列)

    特点:
    - 允许空值
    - 提供智能命名建议(solvent、catalyst、reagent、base)

    Returns:
        list[dict]: 每个dict包含 origin_idx, origin_name, role='others', name, invalid_rows
    """
    print("\n" + "=" * 60)
    print("步骤2.5: 声明其他组分SMILES列")
    print("=" * 60)
    print("常用名称建议: solvent(溶剂)、catalyst(催化剂)、reagent(试剂)、base(碱)")
    print()

    others_columns = []

    while True:
        if not available_columns:
            print("可选列已全部声明完毕")
            break

        print("\n当前可选列:")
        for idx in available_columns:
            print(f"  [{idx}] {df.columns[idx]}")

        user_input = input("\n请输入其他组分列序号(多列用逗号分隔,直接回车结束): ").strip()

        if not user_input:
            break

        try:
            col_indices = [int(x.strip()) for x in user_input.split(',')]

            if not all(idx in available_columns for idx in col_indices):
                print("[X] 存在无效的列序号")
                continue

            for col_idx in col_indices:
                origin_name = df.columns[col_idx]

                # 智能命名建议
                suggested_name = suggest_others_name(origin_name)
                default_name = origin_name  # 默认依然是原始列名

                print(f"\n为列 [{col_idx}] {origin_name} 指定名称")
                print(f"  默认: {default_name}")
                if suggested_name != default_name:
                    print(f"  建议: {suggested_name} (可复制)")

                while True:
                    name = input(f"列名称[{default_name}]: ").strip() or default_name

                    if not re.match(r'^[a-zA-Z0-9_-]+$', name):
                        print("[X] 列名称只能包含英文、数字、下划线、连字符")
                        continue

                    if name in used_names:
                        print(f"[X] 列名称'{name}'已被使用")
                        continue

                    break

                # 合法性检验: 排除非法SMILES,但允许空值
                invalid_rows = validate_smiles_column(df, col_idx, allow_empty=True)

                print(f"[OK] 非法行数: {len(invalid_rows)}")

                others_columns.append({
                    'origin_idx': col_idx,
                    'origin_name': origin_name,
                    'role': 'others',
                    'name': name,
                    'invalid_rows': invalid_rows
                })

                used_names.add(name)
                available_columns.remove(col_idx)

        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 共声明 {len(others_columns)} 个其他组分列")
    return others_columns


def suggest_condition_name(origin_name: str) -> str:
    """根据原始列名推荐智能命名"""
    origin_lower = origin_name.lower()

    if '温度' in origin_name or 'temp' in origin_lower:
        return 'temperature'
    elif '压力' in origin_name or 'pressure' in origin_lower:
        return 'pressure'
    elif '时间' in origin_name or 'time' in origin_lower:
        return 'time'
    else:
        return origin_name


def step2_6_declare_condition_columns(df: pd.DataFrame, available_columns: List[int], used_names: Set[str]) -> List[Dict]:
    """
    步骤2.6: 声明条件数值列(可多列)

    特点:
    - 允许空值
    - 提供智能命名建议(temperature、pressure、time)

    Returns:
        list[dict]: 每个dict包含 origin_idx, origin_name, role='condition', name, invalid_rows
    """
    print("\n" + "=" * 60)
    print("步骤2.6: 声明条件数值列")
    print("=" * 60)
    print("常用名称建议: temperature(温度)、pressure(压力)、time(时间)")
    print()

    condition_columns = []

    while True:
        if not available_columns:
            print("可选列已全部声明完毕")
            break

        print("\n当前可选列:")
        for idx in available_columns:
            print(f"  [{idx}] {df.columns[idx]}")

        user_input = input("\n请输入条件数值列序号(多列用逗号分隔,直接回车结束): ").strip()

        if not user_input:
            break

        try:
            col_indices = [int(x.strip()) for x in user_input.split(',')]

            if not all(idx in available_columns for idx in col_indices):
                print("[X] 存在无效的列序号")
                continue

            for col_idx in col_indices:
                origin_name = df.columns[col_idx]

                # 智能命名建议
                suggested_name = suggest_condition_name(origin_name)
                default_name = origin_name

                print(f"\n为列 [{col_idx}] {origin_name} 指定名称")
                print(f"  默认: {default_name}")
                if suggested_name != default_name:
                    print(f"  建议: {suggested_name} (可复制)")

                while True:
                    name = input(f"列名称[{default_name}]: ").strip() or default_name

                    if not re.match(r'^[a-zA-Z0-9_-]+$', name):
                        print("[X] 列名称只能包含英文、数字、下划线、连字符")
                        continue

                    if name in used_names:
                        print(f"[X] 列名称'{name}'已被使用")
                        continue

                    break

                # 合法性检验: 排除非数值,但允许空值
                invalid_rows = validate_numeric_column_allow_empty(df, col_idx)

                print(f"[OK] 非法行数: {len(invalid_rows)}")

                condition_columns.append({
                    'origin_idx': col_idx,
                    'origin_name': origin_name,
                    'role': 'condition',
                    'name': name,
                    'invalid_rows': invalid_rows
                })

                used_names.add(name)
                available_columns.remove(col_idx)

        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 共声明 {len(condition_columns)} 个条件数值列")
    return condition_columns


def step2_orchestrate(df: pd.DataFrame) -> List[Dict]:
    """
    步骤2总调度函数: 逐列声明列角色和名称

    Returns:
        list[dict]: 所有列的配置列表
    """
    # 2.1 选择需要的列
    selected_indices = step2_select_columns(df)
    available_columns = selected_indices.copy()
    used_names = set()

    all_configs = []

    # 2.2 声明标签列(必须)
    label_config = step2_2_declare_label_column(df, available_columns, used_names)
    all_configs.append(label_config)

    # 2.3 声明反应物SMILES列(可选)
    reactant_configs = step2_3_declare_reactant_columns(df, available_columns, used_names)
    all_configs.extend(reactant_configs)

    # 2.4 声明产物SMILES列(必须)
    product_config = step2_4_declare_product_column(df, available_columns, used_names)
    all_configs.append(product_config)

    # 2.5 声明其他组分SMILES列(可选)
    others_configs = step2_5_declare_others_columns(df, available_columns, used_names)
    all_configs.extend(others_configs)

    # 2.6 声明条件数值列(可选)
    condition_configs = step2_6_declare_condition_columns(df, available_columns, used_names)
    all_configs.extend(condition_configs)

    # 汇总统计
    print("\n" + "=" * 60)
    print("步骤2完成! 列声明汇总:")
    print("=" * 60)
    print(f"  标签列: 1")
    print(f"  反应物SMILES列: {len(reactant_configs)}")
    print(f"  产物SMILES列: 1")
    print(f"  其他组分SMILES列: {len(others_configs)}")
    print(f"  条件数值列: {len(condition_configs)}")
    print(f"  总计: {len(all_configs)} 列")

    # 计算总非法行数
    all_invalid_rows = set()
    for config in all_configs:
        all_invalid_rows.update(config['invalid_rows'])

    print(f"\n  合法性检验: 共发现 {len(all_invalid_rows)} 个非法行")

    return all_configs


# ==================== 步骤3: 生成规范数据集与非法输入排除报告 ====================

def split_smiles(smiles_str: str) -> List[str]:
    """
    拆分包含多个SMILES的字符串

    支持的分隔符: , ; 空格
    优先级：逗号 > 分号 > 空格

    注意：
    - 点号 (.) 是 SMILES 标准的组分分隔符（用于离子对、溶剂化合物等），
      不应被拆分，否则会破坏合法的多组分 SMILES 结构
    - 方括号 [ ] 是 SMILES 原子标记符号（如 [Na+]），不会被去除

    特殊处理：
    - 拆分后的每个元素，如果首末均为引号（单引号或双引号），去除引号

    Args:
        smiles_str: SMILES字符串（可能包含多个分子）

    Returns:
        list: SMILES列表
    """
    # 去除首尾空白
    smiles_str = smiles_str.strip()

    # 注意：不再去除首尾方括号，因为方括号在 SMILES 中是原子标记符号（如 [Na+]），
    # 去除会破坏离子型 SMILES 的结构（如 [O-].[Na+] 会被错误处理为 O-].[Na+）

    # 按优先级尝试分隔符（移除点号以避免破坏离子型 SMILES）
    separators = [',', ';', ' ']

    for sep in separators:
        if sep in smiles_str:
            parts = [s.strip() for s in smiles_str.split(sep) if s.strip()]
            # 过滤掉纯分隔符的残留（如空格分隔时可能有'.', ',', ';'残留）
            parts = [p for p in parts if p not in ['.', ',', ';', ' ']]
            if parts:  # 确保有有效部分
                # 对每个元素去除引号（如果首末均为引号）
                cleaned_parts = []
                for part in parts:
                    part = part.strip()
                    # 检测并去除双引号
                    if part.startswith('"') and part.endswith('"') and len(part) >= 2:
                        part = part[1:-1]
                    # 检测并去除单引号
                    elif part.startswith("'") and part.endswith("'") and len(part) >= 2:
                        part = part[1:-1]
                    cleaned_parts.append(part.strip())
                return cleaned_parts

    # 无分隔符,单个SMILES（仍需处理引号）
    single_smiles = smiles_str.strip()
    # 检测并去除双引号
    if single_smiles.startswith('"') and single_smiles.endswith('"') and len(single_smiles) >= 2:
        single_smiles = single_smiles[1:-1]
    # 检测并去除单引号
    elif single_smiles.startswith("'") and single_smiles.endswith("'") and len(single_smiles) >= 2:
        single_smiles = single_smiles[1:-1]

    return [single_smiles.strip()]


def step3_1_generate_invalid_report(
    df: pd.DataFrame,
    all_column_configs: List[Dict],
    project_folder: str,
    project_name: str
) -> Optional[str]:
    """
    步骤3.1: 生成非法输入排除报告(Markdown格式)

    Args:
        df: 原始数据集
        all_column_configs: 所有列的配置列表(每个元素是dict,包含invalid_rows)
        project_folder: 项目文件夹路径
        project_name: 项目名称

    Returns:
        str: 报告文件路径(如果生成),否则返回None
    """
    # 汇总所有非法行
    all_invalid_rows = set()
    for config in all_column_configs:
        all_invalid_rows.update(config['invalid_rows'])

    if not all_invalid_rows:
        print("\n[OK] 无非法输入,跳过报告生成")
        return None

    print(f"\n生成非法输入排除报告... 共 {len(all_invalid_rows)} 行")

    report_path = os.path.join(project_folder, 'report', f"{project_name}_invalid_report.md")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)

    with open(report_path, 'w', encoding='utf-8') as f:
        f.write(f"# {project_name} 非法输入排除报告\n\n")
        f.write(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        f.write("---\n\n")

        # 第一部分: 汇总信息
        f.write("## 一、排除行汇总\n\n")
        f.write(f"**总计排除行数:** {len(all_invalid_rows)}\n\n")

        # 按行索引排序
        sorted_invalid_rows = sorted(all_invalid_rows)

        # 为每行标注在哪些步骤出现非法值
        row_error_map = {}  # {row_idx: [column_configs]}
        for row_idx in sorted_invalid_rows:
            row_error_map[row_idx] = []
            for config in all_column_configs:
                if row_idx in config['invalid_rows']:
                    row_error_map[row_idx].append(config)

        f.write("| 行号 | 出现非法值的列 |\n")
        f.write("|------|----------------|\n")
        for row_idx in sorted_invalid_rows:
            error_cols = [cfg['origin_name'] for cfg in row_error_map[row_idx]]
            f.write(f"| {row_idx} | {', '.join(error_cols)} |\n")

        f.write("\n---\n\n")

        # 第二部分: 逐行详细信息
        f.write("## 二、排除行详细信息\n\n")

        for row_idx in sorted_invalid_rows:
            f.write(f"### 行 {row_idx}\n\n")

            # 提取该行数据
            row_data = df.iloc[row_idx]

            # 生成表格
            f.write("| 列名 | 值 |\n")
            f.write("|------|----|\n")

            for config in all_column_configs:
                col_name = config['origin_name']
                col_value = row_data[col_name]

                # 如果该列在此行非法,加粗
                if row_idx in config['invalid_rows']:
                    col_value_str = f"**{col_value}**"
                else:
                    col_value_str = str(col_value)

                f.write(f"| {col_name} | {col_value_str} |\n")

            # 标注非法值位置
            error_cols = [cfg['origin_name'] for cfg in row_error_map[row_idx]]
            f.write(f"\n**非法值所在列:** {', '.join(error_cols)}\n\n")
            f.write("---\n\n")

    print(f"[OK] 报告已生成: {report_path}")
    return report_path


def step3_3_generate_normalized_dataset(
    df: pd.DataFrame,
    all_column_configs: List[Dict],
    project_folder: str,
    project_name: str,
    sample_id_col: Optional[str] = None,
) -> str:
    """
    步骤3.3: 生成规范数据集(改进版: 两次扫描)

    第一次扫描: 确定每类SMILES的最大列数
    第二次扫描: 填充数据

    Args:
        df: 原始数据集
        all_column_configs: 所有列的配置列表
        project_folder: 项目文件夹路径
        project_name: 项目名称

    Returns:
        str: 规范数据集文件路径
    """
    print("\n生成规范数据集...")

    if sample_id_col is not None:
        if sample_id_col not in df.columns:
            raise ValueError(f"原始数据集缺少 sample ID 列：{sample_id_col}")
        ids = df[sample_id_col]
        normalized_ids = ids.astype(str).str.strip()
        if ids.isna().any() or normalized_ids.eq('').any() or normalized_ids.duplicated().any():
            raise ValueError("原始 sample ID 必须唯一且非空")
        if any(config['origin_name'] == sample_id_col for config in all_column_configs):
            raise ValueError("sample ID 不能同时作为目标或模型输入列")

    # 汇总所有非法行
    all_invalid_rows = set()
    for config in all_column_configs:
        all_invalid_rows.update(config['invalid_rows'])

    valid_row_indices = [i for i in range(len(df)) if i not in all_invalid_rows]

    if all_invalid_rows:
        print(f"  跳过 {len(all_invalid_rows)} 个非法行")

    # 按角色分组
    role_groups = {
        'reactant': [],
        'others': [],
        'condition': [],
        'product': [],
        'label': []
    }

    for config in all_column_configs:
        role_groups[config['role']].append(config)

    # 第一次扫描: 确定每个列名的最大 SMILES 数量
    max_reactant_count = {}  # {reactant_name: max_count}
    max_others_count = {}  # {others_name: max_count}

    for row_idx in valid_row_indices:
        row_data = df.iloc[row_idx]

        # 统计每个 reactant 列的最大 SMILES 数量（保留用户指定的名称）
        for config in role_groups['reactant']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]
            if pd.notna(value) and str(value).strip():
                smiles_parts = split_smiles(str(value))
                if new_name not in max_reactant_count:
                    max_reactant_count[new_name] = 0
                max_reactant_count[new_name] = max(max_reactant_count[new_name], len(smiles_parts))

        # 统计others
        for config in role_groups['others']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]
            if pd.notna(value) and str(value).strip():
                smiles_parts = split_smiles(str(value))
                if new_name not in max_others_count:
                    max_others_count[new_name] = 0
                max_others_count[new_name] = max(max_others_count[new_name], len(smiles_parts))

    for name, count in max_reactant_count.items():
        print(f"  最大{name}数量: {count}")
    for name, count in max_others_count.items():
        print(f"  最大{name}数量: {count}")

    # 构建最终列名列表(按顺序)
    final_columns = []

    # reactant列（保留用户指定的名称）
    for config in role_groups['reactant']:
        name = config['name']
        if name in max_reactant_count:
            count = max_reactant_count[name]
            if count == 1:
                final_columns.append(name)
            else:
                for i in range(count):
                    final_columns.append(f'{name}-{i+1}')
        else:
            # 如果所有行都为空，仍然保留一列
            final_columns.append(name)

    # others列
    for config in role_groups['others']:
        name = config['name']
        if name in max_others_count:
            count = max_others_count[name]
            if count == 1:
                final_columns.append(name)
            else:
                for i in range(count):
                    final_columns.append(f'{name}-{i+1}')
        else:
            # 如果所有行都为空,仍然保留一列
            final_columns.append(name)

    # condition列
    for config in role_groups['condition']:
        final_columns.append(config['name'])

    # product列
    for config in role_groups['product']:
        final_columns.append(config['name'])

    # label列
    for config in role_groups['label']:
        final_columns.append(config['name'])

    if sample_id_col is not None:
        if sample_id_col in final_columns:
            raise ValueError("规范数据集的角色列名与 sample ID 列冲突")
        final_columns.insert(0, sample_id_col)

    # 第二次扫描: 填充数据
    normalized_rows = []

    for row_idx in valid_row_indices:
        row_data = df.iloc[row_idx]
        normalized_row = {col: '' for col in final_columns}  # 初始化为空字符串
        if sample_id_col is not None:
            normalized_row[sample_id_col] = df[sample_id_col].iloc[row_idx]

        # 填充 reactant（按用户指定的名称单独处理每个列）
        for config in role_groups['reactant']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]

            if pd.notna(value) and str(value).strip():
                smiles_parts = split_smiles(str(value))
                if len(smiles_parts) == 1:
                    if new_name in normalized_row:
                        normalized_row[new_name] = smiles_parts[0]
                else:
                    for i, smiles in enumerate(smiles_parts):
                        col_name_indexed = f'{new_name}-{i+1}'
                        if col_name_indexed in normalized_row:
                            normalized_row[col_name_indexed] = smiles

        # 填充others
        for config in role_groups['others']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]

            if pd.notna(value) and str(value).strip():
                smiles_parts = split_smiles(str(value))
                if len(smiles_parts) == 1:
                    if new_name in normalized_row:
                        normalized_row[new_name] = smiles_parts[0]
                else:
                    for i, smiles in enumerate(smiles_parts):
                        col_name_indexed = f'{new_name}-{i+1}'
                        if col_name_indexed in normalized_row:
                            normalized_row[col_name_indexed] = smiles

        # 填充condition
        for config in role_groups['condition']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]
            normalized_row[new_name] = value if pd.notna(value) else ''

        # 填充product
        for config in role_groups['product']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]
            normalized_row[new_name] = str(value).strip() if pd.notna(value) else ''

        # 填充label
        for config in role_groups['label']:
            col_name = config['origin_name']
            new_name = config['name']
            value = row_data[col_name]
            normalized_row[new_name] = value if pd.notna(value) else ''

        normalized_rows.append(normalized_row)

    # 转换为DataFrame(按final_columns顺序)
    normalized_df = pd.DataFrame(normalized_rows, columns=final_columns)

    # 将NaN替换为空字符串（确保空值显示为空字符串而非NaN）
    normalized_df = normalized_df.fillna('')

    # 保存
    normalized_path = os.path.join(project_folder, 'feature', 'docs', f"{project_name}_normalized_dataset.csv")
    os.makedirs(os.path.dirname(normalized_path), exist_ok=True)
    normalized_df.to_csv(normalized_path, index=False, encoding='utf-8')

    print(f"[OK] 规范数据集已生成: {normalized_path}")
    print(f"  有效行数: {len(normalized_df)}")
    print(f"  总列数: {len(normalized_df.columns)}")
    print("\n列名预览:")
    if len(final_columns) <= 10:
        print(f"  {', '.join(final_columns)}")
    else:
        print(f"  {', '.join(final_columns[:10])}...")

    return normalized_path


def step3_orchestrate(
    df: pd.DataFrame,
    all_configs: List[Dict],
    project_folder: str,
    project_name: str,
    sample_id_col: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """
    步骤3总调度函数: 生成规范数据集与非法输入排除报告

    Returns:
        dict: {
            'invalid_report': str | None,
            'column_mapping': str,
            'normalized_dataset': str | None
        }
    """
    print("\n" + "=" * 60)
    print("步骤3: 生成规范数据集与非法输入排除报告")
    print("=" * 60)

    # 汇总所有非法行
    all_invalid_rows = set()
    for config in all_configs:
        all_invalid_rows.update(config['invalid_rows'])

    # 3.1 生成非法输入报告(如果有非法输入)
    invalid_report_path = step3_1_generate_invalid_report(
        df, all_configs, project_folder, project_name
    )

    # 3.2 生成规范数据集（无论是否有非法行，都生成规范数据集以保证列名一致性）
    if all_invalid_rows:
        print(f"\n[INFO] 检测到 {len(all_invalid_rows)} 行非法输入，将被排除")
    else:
        print("\n[OK] 无非法输入，所有数据行均有效")

    normalized_path = step3_3_generate_normalized_dataset(
        df, all_configs, project_folder, project_name, sample_id_col=sample_id_col
    )

    print("\n" + "=" * 60)
    print("步骤3完成!")
    print("=" * 60)

    return {
        'invalid_report': invalid_report_path,
        'normalized_dataset': normalized_path
    }


# ============================================================================
# 步骤4: 指定描述符
# ============================================================================

def step4_select_descriptors():
    """
    展示所有可用描述符,让用户选择

    Returns:
        list: 选中的描述符名称列表
    """
    print("\n" + "=" * 60)
    print("步骤4: 指定描述符")
    print("=" * 60)

    descriptors = {
        'morgan': '横向拼接,可编辑参与列和拼接顺序',
        'mfp': '逐列拼接的 Morgan count fingerprint（默认 radius=3、1024维）',
        'ohe': '类别 one-hot；只在每个 CV 训练折拟合，不生成全数据描述符',
        'maccs': '横向拼接,可编辑参与列和拼接顺序',
        'rdkit2d': '横向拼接,可编辑参与列和拼接顺序',
        'fisd': '横向拼接,可编辑参与列和拼接顺序',
        'molmetalm': '横向拼接,可编辑参与列和拼接顺序',
        'maf': '逐点加和,可编辑参与列',
        'drfp': '固定反应模式(reactant→product),可编辑额外加入反应物的others列'
    }

    print("\n可用描述符:")
    for idx, (name, desc) in enumerate(descriptors.items(), 1):
        print(f"  [{idx}] {name}: {desc}")

    print("\n请选择描述符(输入序号,用逗号分隔,如: 1,2,5)")
    print("或直接回车选择全部描述符")

    while True:
        user_input = input("描述符序号: ").strip()

        if user_input == '':
            # Keep the historical default grid stable: MFP/OHE are opt-in so
            # a user who simply presses Enter does not unexpectedly add a
            # count fingerprint or a high-cardinality categorical baseline.
            selected = [
                'morgan', 'maccs', 'rdkit2d', 'fisd', 'molmetalm', 'maf', 'drfp'
            ]
            break

        try:
            indices = [int(x.strip()) for x in user_input.split(',')]
            if all(1 <= idx <= len(descriptors) for idx in indices):
                selected = [list(descriptors.keys())[i-1] for i in indices]
                break
            else:
                print("[X] 存在无效的序号")
        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 已选择 {len(selected)} 个描述符: {', '.join(selected)}")
    return selected


def step4_configure_descriptor(descriptor_name, all_column_configs):
    """
    配置单个描述符的嵌入方式

    Args:
        descriptor_name: 描述符名称
        all_column_configs: 所有列的配置列表(用于展示可选列)

    Returns:
        dict: {
            'descriptor': str,
            'mode': 'concat' | 'sum' | 'reaction',
            'columns': list,  # 参与嵌入的列(按顺序)
            'extra_reactants': list  # 仅DRFP使用,额外加入反应物的others列
        }
    """
    print(f"\n配置描述符: {descriptor_name}")

    # 获取所有SMILES列(reactant, others, product)
    smiles_columns = [
        cfg for cfg in all_column_configs
        if cfg['role'] in ['reactant', 'others', 'product']
    ]

    print("\n当前所有SMILES列:")
    for idx, cfg in enumerate(smiles_columns):
        print(f"  [{idx}] {cfg['name']} (角色: {cfg['role']})")

    if descriptor_name in ['morgan', 'mfp', 'maccs', 'rdkit2d', 'fisd', 'molmetalm']:
        # 横向拼接模式
        print("\n该描述符为横向拼接模式")
        print("默认顺序: reactant -> others -> product")
        print("您可以:")
        print("  1. 使用默认顺序")
        print("  2. 自定义参与列和顺序(输入列序号,用逗号分隔)")

        choice = input("选择(1/2): ").strip()

        if choice == '1':
            # 使用默认顺序
            columns = []
            # 按角色顺序添加
            for role in ['reactant', 'others', 'product']:
                for cfg in all_column_configs:
                    if cfg['role'] == role:
                        columns.append(cfg['name'])
        else:
            # 自定义顺序
            print("\n请输入列序号(用逗号分隔,顺序即为拼接顺序):")
            while True:
                user_input = input("列序号: ").strip()
                try:
                    indices = [int(x.strip()) for x in user_input.split(',')]
                    if all(0 <= idx < len(smiles_columns) for idx in indices):
                        columns = [smiles_columns[i]['name'] for i in indices]
                        break
                    else:
                        print("[X] 存在无效的序号")
                except ValueError:
                    print("[X] 输入格式错误")

        print(f"[OK] 拼接顺序: {' -> '.join(columns)}")

        result = {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'concat',
            'columns': columns
        }
        if descriptor_name == 'mfp':
            print("\nMFP 使用 Morgan count fingerprint（与二值 morgan 不同）。")
            while True:
                radius_text = input("Morgan 半径 [3]: ").strip() or "3"
                bits_text = input("每组分维度 [1024]: ").strip() or "1024"
                try:
                    radius, fp_size = int(radius_text), int(bits_text)
                    if radius < 0 or fp_size < 8:
                        raise ValueError
                    result['params'] = {
                        'radius': radius, 'fp_size': fp_size, 'profile': 'standard'
                    }
                    break
                except ValueError:
                    print("[X] 半径必须 >= 0，维度必须 >= 8")
        return result

    elif descriptor_name == 'ohe':
        category_columns = [cfg for cfg in all_column_configs if cfg['role'] != 'label']
        if not category_columns:
            raise ValueError("OHE 需要至少一个非标签类别列")
        print("\nOHE 不会生成全数据描述符：每个 CV 训练折将单独拟合类别表。")
        print("请选择有序类别列（通常为反应物、其他组分或离散条件）：")
        for idx, cfg in enumerate(category_columns):
            print(f"  [{idx}] {cfg['name']} (角色: {cfg['role']})")
        while True:
            user_input = input("列序号（逗号分隔）: ").strip()
            try:
                indices = [int(value.strip()) for value in user_input.split(',')]
                if not indices or not all(0 <= index < len(category_columns) for index in indices):
                    raise ValueError
                if len(set(indices)) != len(indices):
                    print("[X] 列不能重复")
                    continue
                columns = [category_columns[index]['name'] for index in indices]
                break
            except ValueError:
                print("[X] 请输入至少一个有效且不重复的列序号")
        print("缺失值策略：1) as_category（默认） 2) zero_block 3) error")
        policy_map = {'': 'as_category', '1': 'as_category', '2': 'zero_block', '3': 'error'}
        while True:
            policy = policy_map.get(input("选择 [1]: ").strip())
            if policy:
                break
            print("[X] 请输入 1、2 或 3")
        return {
            'id': 'ohe',
            'descriptor': 'ohe', 'mode': 'concat', 'columns': columns,
            'params': {'missing_policy': policy, 'dtype': 'float32', 'handle_unknown': 'ignore'},
        }

    elif descriptor_name == 'maf':
        # 逐点加和模式
        print("\n该描述符为逐点加和模式,不存在拼接顺序")
        print("请选择参与嵌入的列(输入列序号,用逗号分隔):")

        while True:
            user_input = input("列序号: ").strip()
            try:
                indices = [int(x.strip()) for x in user_input.split(',')]
                if all(0 <= idx < len(smiles_columns) for idx in indices):
                    columns = [smiles_columns[i]['name'] for i in indices]
                    break
                else:
                    print("[X] 存在无效的序号")
            except ValueError:
                print("[X] 输入格式错误")

        print(f"[OK] 参与加和的列: {', '.join(columns)}")

        return {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'sum',
            'columns': columns
        }

    elif descriptor_name == 'drfp':
        # 固定反应模式
        print("\n该描述符为固定反应模式: reactant -> product")
        print("您可以选择将某些others列加入到reactant中(如催化剂)")

        # 列出所有others列
        others_columns = [cfg for cfg in all_column_configs if cfg['role'] == 'others']

        if not others_columns:
            print("  无可选的others列")
            extra_reactants = []
        else:
            print("\n可选的others列:")
            for idx, cfg in enumerate(others_columns):
                print(f"  [{idx}] {cfg['name']}")

            user_input = input("请输入要加入reactant的others列序号(用逗号分隔,直接回车跳过): ").strip()

            if user_input:
                try:
                    indices = [int(x.strip()) for x in user_input.split(',')]
                    extra_reactants = [others_columns[i]['name'] for i in indices if 0 <= i < len(others_columns)]
                except ValueError:
                    print("[X] 输入格式错误,跳过")
                    extra_reactants = []
            else:
                extra_reactants = []

        if extra_reactants:
            print(f"[OK] 额外加入反应物的列: {', '.join(extra_reactants)}")
        else:
            print("[OK] 使用默认reactant列")

        return {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'reaction',
            'extra_reactants': extra_reactants
        }


def generate_default_descriptor_config(descriptor_name, all_column_configs):
    """
    为单个描述符生成默认配置

    Args:
        descriptor_name: 描述符名称
        all_column_configs: 所有列的配置列表

    Returns:
        dict: 描述符配置字典
    """
    if descriptor_name in ['morgan', 'mfp', 'maccs', 'rdkit2d', 'fisd', 'molmetalm']:
        # concat模式: 按 reactant → others → product 顺序
        columns = []
        for role in ['reactant', 'others', 'product']:
            for cfg in all_column_configs:
                if cfg['role'] == role:
                    columns.append(cfg['name'])

        result = {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'concat',
            'columns': columns
        }
        if descriptor_name == 'mfp':
            result['params'] = {'radius': 3, 'fp_size': 1024, 'profile': 'standard'}
        return result

    elif descriptor_name == 'maf':
        # sum模式: 包含所有SMILES列
        columns = [
            cfg['name'] for cfg in all_column_configs
            if cfg['role'] in ['reactant', 'others', 'product']
        ]

        return {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'sum',
            'columns': columns
        }

    elif descriptor_name == 'drfp':
        # reaction模式: extra_reactants为空
        return {
            'id': descriptor_name,
            'descriptor': descriptor_name,
            'mode': 'reaction',
            'extra_reactants': []
        }

    else:
        raise ValueError(f"未知的描述符: {descriptor_name}")


def display_descriptor_configs_summary(descriptor_configs):
    """
    以表格形式展示所有描述符的配置摘要

    Args:
        descriptor_configs: 描述符配置列表
    """
    print("\n" + "=" * 80)
    print("描述符配置摘要")
    print("=" * 80)

    # 表头
    print(f"{'序号':<6}{'描述符':<15}{'模式':<12}{'配置详情':<45}")
    print("-" * 80)

    # 表内容
    for idx, config in enumerate(descriptor_configs, 1):
        desc_name = config['descriptor']
        mode = config['mode']

        if mode == 'concat':
            # 横向拼接模式: 显示列顺序
            columns_str = ' → '.join(config['columns'])
            if desc_name == 'ohe':
                policy = config.get('params', {}).get('missing_policy', 'as_category')
                columns_str = f"训练折 OHE: {columns_str}（缺失={policy}）"
            elif desc_name == 'mfp':
                params = config.get('params', {})
                columns_str = (
                    f"count r={params.get('radius', 3)}, d={params.get('fp_size', 1024)}: "
                    + columns_str
                )
            if len(columns_str) > 45:
                columns_str = columns_str[:42] + '...'
        elif mode == 'sum':
            # 加和模式: 显示参与列数量
            columns_str = f"加和 {len(config['columns'])} 列: {', '.join(config['columns'])}"
            if len(columns_str) > 45:
                columns_str = f"加和 {len(config['columns'])} 列"
        elif mode == 'reaction':
            # 反应模式: 显示额外反应物
            extra = config.get('extra_reactants', [])
            if extra:
                columns_str = f"reactant+{', '.join(extra)} → product"
            else:
                columns_str = "reactant → product"
        else:
            columns_str = "未知模式"

        print(f"{idx:<6}{desc_name:<15}{mode:<12}{columns_str:<45}")

    print("=" * 80)


def select_descriptor_to_edit(descriptor_configs):
    """
    让用户选择要编辑的描述符

    Args:
        descriptor_configs: 描述符配置列表

    Returns:
        int or None: 要编辑的描述符索引(0-based),若用户选择完成则返回None
    """
    print("\n请选择要编辑的描述符(输入序号),或输入 'done' 使用当前配置:")

    while True:
        user_input = input("序号 (或 'done'): ").strip()

        if user_input.lower() == 'done':
            return None

        try:
            idx = int(user_input)
            if 1 <= idx <= len(descriptor_configs):
                return idx - 1  # 返回0-based索引
            else:
                print(f"[X] 无效的序号,请输入 1-{len(descriptor_configs)}")
        except ValueError:
            print("[X] 输入格式错误,请输入数字或 'done'")


def step4_orchestrate(all_column_configs):
    """
    步骤4总控函数(默认配置 + 可选编辑模式)

    Args:
        all_column_configs: 所有列的配置列表

    Returns:
        list: 所有描述符的配置列表
    """
    # 4.1 选择描述符
    selected_descriptors = step4_select_descriptors()

    # 4.2 自动生成所有描述符的默认配置
    descriptor_configs = []
    for desc_name in selected_descriptors:
        # OHE must never receive an implicit set of all strings: make the
        # user identify the categorical inputs before a YAML can be written.
        config = (
            step4_configure_descriptor(desc_name, all_column_configs)
            if desc_name == 'ohe'
            else generate_default_descriptor_config(desc_name, all_column_configs)
        )
        descriptor_configs.append(config)

    # 4.3 显示配置摘要
    display_descriptor_configs_summary(descriptor_configs)

    # 4.4 询问是否编辑
    print("\n是否需要编辑某个描述符的配置? (y/N)")
    choice = input("选择 [N]: ").strip().lower()

    if choice not in ['y', 'yes']:
        print("\n[OK] 使用默认配置")
        return descriptor_configs

    # 4.5 循环编辑流程
    while True:
        # 选择要编辑的描述符
        edit_idx = select_descriptor_to_edit(descriptor_configs)

        if edit_idx is None:
            # 用户选择完成编辑
            print("\n[OK] 配置完成!")
            break

        # 编辑选中的描述符
        desc_name = descriptor_configs[edit_idx]['descriptor']
        print(f"\n正在编辑描述符: {desc_name}")

        # 调用原有的配置函数
        new_config = step4_configure_descriptor(desc_name, all_column_configs)
        descriptor_configs[edit_idx] = new_config

        # 显示更新后的配置摘要
        display_descriptor_configs_summary(descriptor_configs)

    return descriptor_configs


# ============================================================================
# 步骤5-8: 其他配置项
# ============================================================================

def step5_select_models():
    """
    选择建模模型

    Returns:
        list: 选中的模型名称列表
    """
    print("\n" + "=" * 60)
    print("步骤5: 指定建模模型")
    print("=" * 60)

    models = [
        ('XGBoost', '梯度提升树回归'),
        ('Random Forest', '随机森林回归'),
        ('SVM', '支持向量回归'),
        ('AutoGluon', '自动化集成建模'),
        ('LightGBM', 'CPU 梯度提升树回归基线（需安装可选 lightgbm 依赖）'),
    ]

    print("\n可用模型:")
    for idx, (model, description) in enumerate(models, 1):
        print(f"  [{idx}] {model}: {description}")

    print("\n请选择模型(输入序号,用逗号分隔,如: 1,2,4)")
    print("或直接回车选择全部模型")

    while True:
        user_input = input("模型序号: ").strip()

        if user_input == '':
            selected = [model for model, _ in models]
            break

        try:
            indices = [int(x.strip()) for x in user_input.split(',')]
            if all(1 <= idx <= len(models) for idx in indices):
                selected = [models[i-1][0] for i in indices]
                break
            else:
                print("[X] 存在无效的序号")
        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 已选择 {len(selected)} 个模型: {', '.join(selected)}")
    return selected


def step6_dataset_metadata():
    """
    收集数据集元信息

    Returns:
        dict: {
            'repo_url': str,
            'doi': str,
            'notes': str
        }
    """
    print("\n" + "=" * 60)
    print("步骤6: 补充数据集信息")
    print("=" * 60)

    repo_url = input("项目地址(可选): ").strip()
    doi = input("文献DOI(可选): ").strip()
    notes = input("备注(可选): ").strip()

    metadata = {
        'repo_url': repo_url,
        'doi': doi,
        'notes': notes
    }

    print("\n[OK] 元信息已记录")
    return metadata


def step7_select_report_format():
    """
    选择报告输出格式

    Returns:
        list: 选中的格式列表
    """
    print("\n" + "=" * 60)
    print("步骤7: 选择报告输出格式")
    print("=" * 60)

    formats = ['Markdown', 'HTML']

    print("\n可用格式:")
    for idx, fmt in enumerate(formats, 1):
        print(f"  [{idx}] {fmt}")

    print("\n请选择输出格式(输入序号,用逗号分隔,如: 1,3)")
    print("或直接回车选择全部格式")

    while True:
        user_input = input("格式序号: ").strip()

        if user_input == '':
            selected = formats
            break

        try:
            indices = [int(x.strip()) for x in user_input.split(',')]
            if all(1 <= idx <= len(formats) for idx in indices):
                selected = [formats[i-1] for i in indices]
                break
            else:
                print("[X] 存在无效的序号")
        except ValueError:
            print("[X] 输入格式错误")

    print(f"\n[OK] 已选择输出格式: {', '.join(selected)}")
    return selected


def step8_confirm_and_generate(df, all_invalid_rows, project_folder, project_name):
    """
    展示最终配置,生成修复后数据集(可选)

    Args:
        df: 原始数据集
        all_invalid_rows: 所有非法行的索引集合
        project_folder: 项目文件夹
        project_name: 项目名称

    Returns:
        str: 修复后数据集文件路径(如果生成),否则返回None
    """
    print("\n" + "=" * 60)
    print("步骤8: 确认配置并生成修复后数据集")
    print("=" * 60)

    print("\n是否生成修复后数据集(删除非法行)?")
    print("  1. 是,生成修复后数据集")
    print("  2. 否,仅保留原始数据集")

    choice = input("选择 [2]: ").strip()

    if choice == '1':
        print("\n[OK] 将生成修复后数据集(删除非法行)")
        fixed_path = generate_fixed_dataset(df, all_invalid_rows, project_folder, project_name)
        return fixed_path
    else:
        print("\n[OK] 不生成修复后数据集")
        return None


def generate_fixed_dataset(df, all_invalid_rows, project_folder, project_name):
    """
    生成修复后数据集(删除非法行)

    Args:
        df: 原始数据集
        all_invalid_rows: 所有非法行的索引集合
        project_folder: 项目文件夹
        project_name: 项目名称

    Returns:
        str: 修复后数据集文件路径
    """
    print("\n生成修复后数据集...")

    valid_row_indices = [i for i in range(len(df)) if i not in all_invalid_rows]
    fixed_df = df.iloc[valid_row_indices]

    fixed_path = os.path.join(project_folder, 'feature', 'docs', f"{project_name}_fixed_dataset.csv")
    os.makedirs(os.path.dirname(fixed_path), exist_ok=True)
    fixed_df.to_csv(fixed_path, index=False, encoding='utf-8')

    print(f"[OK] 修复后数据集已生成: {fixed_path}")
    print(f"  原始行数: {len(df)}")
    print(f"  删除行数: {len(all_invalid_rows)}")
    print(f"  剩余行数: {len(fixed_df)}")

    return fixed_path


def select_stable_sample_id(normalized_dataset_path: str, *, preserve_text: bool = False) -> str:
    """Require a user-declared unique ID before a schema-2 run is written.

    The old wizard silently relied on a row position.  A row position is not a
    portable artifact identity, so schema-2 deliberately makes this a visible
    selection and verifies uniqueness against the normalized population.
    """
    frame = pd.read_csv(
        normalized_dataset_path,
        **({'dtype': str, 'keep_default_na': False} if preserve_text else {}),
    )
    if frame.empty:
        raise ValueError("规范数据集为空，无法声明稳定 sample ID")
    columns = list(frame.columns)
    print("\n请选择稳定 sample ID 列（该列必须非空且唯一；不能使用隐含行号）：")
    for index, column in enumerate(columns, start=1):
        print(f"  [{index}] {column}")
    while True:
        value = input("sample ID 列序号或列名: ").strip()
        if value.isdigit() and 1 <= int(value) <= len(columns):
            column = columns[int(value) - 1]
        elif value in columns:
            column = value
        else:
            print("[X] 请输入显示的列序号或完整列名")
            continue
        series = frame[column]
        if series.isna().any():
            print(f"[X] {column!r} 包含空值，不能作为稳定 sample ID")
            continue
        ids = series.astype(str).str.strip()
        if (ids == "").any() or ids.duplicated().any():
            print(f"[X] {column!r} 含空值或重复值，不能作为稳定 sample ID")
            continue
        print(f"[OK] stable sample ID: {column}")
        return column


def _canonical_wizard_models(selected_models: List[str]) -> List[str]:
    aliases = {
        "xgboost": "xgb", "random forest": "rf", "svm": "svm",
        "autogluon": "autogluon", "lightgbm": "lightgbm",
    }
    result: List[str] = []
    for value in selected_models:
        normalized = aliases.get(str(value).strip().lower())
        if normalized is None:
            raise ValueError(f"向导选择了不受支持的模型：{value!r}")
        if normalized in result:
            raise ValueError(f"向导模型选择重复：{value!r}")
        result.append(normalized)
    if not result:
        raise ValueError("至少要选择一个模型")
    return result


def _config_path_reference(target: Path, config_folder: Path) -> str:
    """Keep paths YAML-relative, or absolute across Windows drive boundaries."""
    target = target.resolve()
    repository = Path(__file__).resolve().parent
    if config_folder.resolve() == repository / 'config':
        try:
            return './' + target.relative_to(repository).as_posix()
        except ValueError:
            pass
    try:
        return Path(os.path.relpath(target, config_folder.resolve())).as_posix()
    except ValueError:
        # Windows cannot relativize paths on different drives.
        return target.as_posix()


def save_config_file(
    project_folder: str,
    project_name: str,
    dataset_path: str,
    normalized_dataset_path: Optional[str],
    all_column_configs: List[Dict],
    descriptor_configs: List[Dict],
    selected_models: List[str],
    metadata: Dict,
    report_formats: List[str],
    sample_id_col: str,
    config_output_path: Optional[str] = None,
    smiles_mode: str = "canonical",
    smiles_mapping: Optional[Dict] = None,
) -> str:
    """
    保存 schema-2 YAML 运行配置。

    Args:
        project_folder: 项目文件夹路径
        project_name: 项目名称
        dataset_path: 原始数据集路径
        normalized_dataset_path: 规范数据集路径（可能为None）
        all_column_configs: 所有列的配置列表
        descriptor_configs: 描述符配置列表
        selected_models: 选中的模型列表
        metadata: 元信息字典
        report_formats: 报告格式列表
        sample_id_col: 已在规范数据集中验证的唯一稳定 ID 列
        config_output_path: 可选生成目标；指定时拒绝覆盖已有配置

    Returns:
        str: 配置文件路径
    """
    # 确定要使用的数据集路径（优先使用规范数据集）
    if normalized_dataset_path:
        effective_dataset_path = normalized_dataset_path
    else:
        effective_dataset_path = dataset_path

    # 构建列角色信息：读取规范数据集的实际列名
    column_roles = {
        'label': None,
        'reactants': [],
        'products': [],
        'others': [],
        'conditions': [],
        # OHE columns are also declared on the FeatureSpec. This duplicate
        # role-level list keeps the exported run configuration self-describing for tools that
        # inspect column roles before parsing feature declarations.
        'categoricals': list(dict.fromkeys(
            column
            for descriptor in descriptor_configs
            if descriptor.get('descriptor') == 'ohe'
            for column in descriptor.get('columns', [])
        )),
    }

    if normalized_dataset_path:
        # 读取规范数据集的实际列名
        normalized_df = pd.read_csv(normalized_dataset_path, nrows=0)
        actual_columns = normalized_df.columns.tolist()

        # 从列配置中提取每个角色对应的基础名称（用户声明的名称）
        reactant_base_names = set()
        product_base_names = set()
        others_base_names = set()
        condition_base_names = set()

        for cfg in all_column_configs:
            role = cfg['role']
            base_name = cfg['name']

            if role == 'label':
                column_roles['label'] = base_name
            elif role == 'reactant':
                reactant_base_names.add(base_name)
            elif role == 'product':
                product_base_names.add(base_name)
            elif role == 'others':
                others_base_names.add(base_name)
            elif role == 'condition':
                condition_base_names.add(base_name)

        # 遍历规范数据集的实际列名，按角色分类
        for col in actual_columns:
            # 跳过 label 列
            if col == column_roles['label']:
                continue

            # 判断是否为 reactant 列（基于用户声明的名称匹配）
            matched_reactant = False
            for base_name in reactant_base_names:
                if col == base_name or col.startswith(f'{base_name}-'):
                    column_roles['reactants'].append(col)
                    matched_reactant = True
                    break

            if matched_reactant:
                continue

            # 判断是否为 product 列
            if col in product_base_names:
                column_roles['products'].append(col)
            # 判断是否为 condition 列
            elif col in condition_base_names:
                column_roles['conditions'].append(col)
            # 判断是否为 others 列
            else:
                # others 列可能是 base_name 或 base_name-1, base_name-2, ...
                for base_name in others_base_names:
                    if col == base_name or col.startswith(f'{base_name}-'):
                        column_roles['others'].append(col)
                        break
    else:
        # 如果没有规范数据集，使用原始列名（向后兼容）
        for cfg in all_column_configs:
            role = cfg['role']
            name = cfg['name']
            if role == 'label':
                column_roles['label'] = name
            elif role == 'reactant':
                column_roles['reactants'].append(name)
            elif role == 'product':
                column_roles['products'].append(name)
            elif role == 'others':
                column_roles['others'].append(name)
            elif role == 'condition':
                column_roles['conditions'].append(name)

    # 构建列映射数组（人类可读格式）
    column_mapping = []
    for cfg in all_column_configs:
        column_mapping.append({
            'origin_name': cfg['origin_name'],
            'role': cfg['role'],
            'new_name': cfg['name']
        })

    if not isinstance(sample_id_col, str) or not sample_id_col.strip():
        raise ValueError("schema-2 向导配置必须显式提供唯一的 sample_id_col")
    try:
        id_frame = pd.read_csv(
            effective_dataset_path, usecols=[sample_id_col.strip()],
            **(
                {'dtype': {sample_id_col.strip(): str}, 'keep_default_na': False}
                if config_output_path is not None else {}
            ),
        )
    except Exception as exc:
        raise ValueError(f"无法读取或定位 sample_id_col {sample_id_col!r}：{exc}") from exc
    if id_frame.empty:
        raise ValueError("规范数据集为空，无法写入 schema-2 运行配置")
    ids = id_frame[sample_id_col.strip()]
    normalized_ids = ids.astype(str).str.strip()
    if ids.isna().any() or (normalized_ids == "").any() or normalized_ids.duplicated().any():
        raise ValueError("sample_id_col 必须在规范数据集中为唯一且非空的稳定 ID")

    # The dedicated generator publishes research YAML in root config/; the
    # existing launcher wizard keeps its prior default destination.
    config_path = (
        Path(config_output_path).resolve() if config_output_path is not None
        else Path(project_folder) / "feature" / "docs" / f"{project_name}_run.yaml"
    )
    if config_output_path is not None and config_path.exists():
        raise FileExistsError(f"拒绝覆盖已有配置：{config_path}")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    dataset_reference = _config_path_reference(Path(effective_dataset_path), config_path.parent)
    output_reference = _config_path_reference(Path(project_folder), config_path.parent)
    artifact_reference = _config_path_reference(Path(project_folder) / 'feature', config_path.parent)
    if config_output_path is not None:
        forbidden_id_roles = [column_roles['label']]
        for role in ('reactants', 'products', 'others', 'conditions', 'categoricals'):
            forbidden_id_roles.extend(column_roles[role])
        for descriptor in descriptor_configs:
            forbidden_id_roles.extend(descriptor.get('columns', []))
        if sample_id_col.strip() in forbidden_id_roles:
            raise ValueError("sample ID 不能同时作为目标、模型输入或描述符列")

    # New wizard configs intentionally do not recreate the old hidden model
    # defaults.  Omitted `model_params` reach the installed libraries as their
    # documented defaults; the one-time migration tool handles legacy runs
    # that require historical effective values instead.
    config = {
        'schema_version': '2.0',
        'project_name': project_name,
        'stage': 'all',
        'dataset': {
            'path': dataset_reference,
            'sample_id_col': sample_id_col.strip(),
            'smiles_preprocessing': {'mode': smiles_mode},
            'column_roles': column_roles,
        },
        'descriptors': descriptor_configs,
        'artifacts': {'output_dir': artifact_reference},
        'models': _canonical_wizard_models(selected_models),
        'model_params': {},
        'evaluation': {
            'protocol': 'outer_kfold', 'n_splits': 5, 'n_repeats': 1,
            'shuffle': True, 'seed': 42,
        },
        'outputs': {'root': output_reference, 'report_formats': list(report_formats)},
        'metadata': {
            'origin_dataset_path': dataset_path,
            'wizard_column_mapping': column_mapping,
            'legacy_metadata': metadata,
        },
    }

    if smiles_mapping is not None:
        config['dataset']['smiles_mapping'] = smiles_mapping

    # Validate exactly as the public runtime will before publishing.  An
    # invalid wizard output must never become a delayed yonod.py failure.
    temporary = config_path.with_name(f".{config_path.stem}.tmp{config_path.suffix}")
    try:
        temporary.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding='utf-8')
        from yonod.config.loader import load_run_config
        load_run_config(temporary)
        os.replace(temporary, config_path)
    finally:
        if temporary.exists():
            temporary.unlink()

    print(f"[OK] 配置文件已生成: {config_path}")
    return str(config_path)


def validate_config_file(config_path: str) -> bool:
    """
    验证 schema-2 YAML 配置文件是否可由公开运行入口加载。

    Args:
        config_path: 配置文件路径

    Returns:
        bool: 是否为有效 schema-2 YAML 配置
    """
    try:
        from yonod.config.contracts import resolve_config_path
        from yonod.config.loader import load_prediction_config, load_run_config, load_yaml_mapping

        if load_yaml_mapping(config_path).get("purpose") == "predict":
            from yonod.pipeline.prediction_sources import select_prediction_members

            prediction = load_prediction_config(config_path)
            source, strategy, members, _ = select_prediction_members(prediction)
            print(f"[OK] 预测配置验证通过：{source.descriptor} × {source.model}，{strategy}，{len(members)} 个成员")
            print(f"    输入 CSV: {prediction.input_csv}")
            return True

        loaded = load_run_config(Path(config_path))
        # ``stage: benchmark`` has additional protocol invariants that are
        # intentionally stricter than the generic schema.  Validate its
        # adapter before printing a successful public-entrypoint verdict, so
        # an ordinary outer_kfold YAML never looks launchable here.
        if loaded.effective['stage'] == 'benchmark':
            protocol = str(loaded.effective.get('evaluation', {}).get('protocol', ''))
            if protocol == 'frozen_train_external_test':
                from yonod.benchmark.frozen_external import FrozenExternalTestConfig
                FrozenExternalTestConfig.from_file(loaded.path)
            else:
                from yonod.benchmark.config import BenchmarkConfig
                BenchmarkConfig.from_file(loaded.path)
        dataset_path = resolve_config_path(loaded.path, loaded.effective['dataset']['path'])
        if not dataset_path.is_file():
            print(f"[X] YAML 所引用的数据集不存在: {dataset_path}")
            return False
        print("[OK] 配置文件验证通过")
        print(f"    项目名称: {loaded.effective['project_name']}")
        print(f"    阶段: {loaded.effective['stage']}")
        print(f"    分子预处理: {loaded.smiles_policy['mode']} ({loaded.smiles_policy['source']})")
        print(f"    数据集: {dataset_path}")
        return True
    except Exception as e:
        print(f"[X] 配置文件验证失败: {e}")
        return False


def _prepare_prediction_files() -> int:
    """Prepare a model-specific blank CSV and validated YAML without inference."""
    import csv

    from yonod.config.contracts import validate_prediction_config
    from yonod.config.loader import load_prediction_config
    from yonod.pipeline.prediction_sources import PredictionContractError, discover_sources, inspect_members

    run_path = input("请输入本地训练任务目录或运行清单路径: ").strip()
    if not run_path:
        raise ValueError("请提供本地训练任务目录或运行清单路径")
    sources = discover_sources(run_path)
    for index, source in enumerate(sources, start=1):
        print(f"  {index}. {source.descriptor} × {source.model} ({source.protocol})")
    item = input("请选择模型组合序号（只有一个组合时可回车）: ").strip()
    index = int(item or "1") if item or len(sources) == 1 else 0
    if not 1 <= index <= len(sources):
        raise ValueError("请选择列出的唯一模型组合序号")
    source = sources[index - 1]
    availability = inspect_members(source)
    for (repeat, fold), reason in availability.fold_issues.items():
        print(f"  repeat={repeat} fold={fold} 不可用：{reason}")
    if availability.folds:
        labels = ", ".join(f"{repeat}/{fold}" for repeat, fold in availability.folds)
        print(f"  single_fold 可用：{labels}（repeat/fold）")
    try:
        _, group = availability.select("fold_mean")
        print(f"  fold_mean 可用：{len(group)} 个折")
    except PredictionContractError as exc:
        print(f"  fold_mean：{exc}")
    print("  final 可用" if availability.final else f"  final 不可用：{availability.final_issue}")
    if not availability.folds and availability.final is None:
        raise ValueError("所选训练组合无可用模型")
    strategy = input("请选择 fold_mean、single_fold 或 final（仅有折时可回车使用完整折均值）: ").strip()
    repeat = fold = None
    if strategy == "single_fold":
        repeat = int(input("请输入 repeat 编号: ").strip())
        fold = int(input("请输入 fold 编号: ").strip())
    strategy, members = availability.select(strategy or None, repeat, fold)
    columns = members[0].inputs

    repository = Path(__file__).resolve().parent
    name = input("请输入独立的预测任务名称: ").strip()
    root = repository / "result" / name
    config = repository / "config" / f"{name}.yaml"
    feature = root / "feature"
    table = feature / "prediction_input.csv"
    field_guide = feature / "prediction_fields.md"
    source_selection = {
        "run_manifest": _config_path_reference(source.manifest_path, config.parent),
        "descriptor": source.descriptor, "model": source.model, "strategy": strategy,
    }
    if repeat is not None:
        source_selection.update(repeat=repeat, fold=fold)
    payload = validate_prediction_config({
        "schema_version": "2.0", "purpose": "predict", "project_name": name, "source": source_selection,
        "input": {"csv": _config_path_reference(table, config.parent), "units": columns.units},
        "outputs": {"root": _config_path_reference(root, config.parent)},
    })
    if (root == source.task_root or root in source.task_root.parents or source.task_root in root.parents):
        raise ValueError("预测结果目录与源训练任务重合")
    if config.exists() or root.exists():
        raise FileExistsError(f"预测任务名称已使用：{config} 或 {root}；请输入新任务名称")
    for parent in (root.parent, config.parent):
        if parent.resolve() != parent:
            raise ValueError(f"任务目录不能通过符号链接离开仓库：{parent}")
        parent.mkdir(exist_ok=True)

    def markdown(value: str) -> str:
        return value.replace("|", "\\|").replace("\n", " ").replace("\r", " ")

    text = [
        "# 预测输入字段", "", f"组合：{source.descriptor} × {source.model}。策略：{strategy}。", "",
        f"原始目标为 `{columns.target}`。单位：{columns.target_unit or '未声明'}。"
        f"数值尺度：{columns.target_scale or '未声明'}。预测输入可省略实测目标。", "",
        "| CSV 列 | 用途 | 输入单位 | 缺失策略 |", "| --- | --- | --- | --- |",
        f"| {markdown(columns.id_column)} | 样本 ID（唯一非空文本） |  |  |",
    ]
    roles = {"reactant": "反应物", "product": "产物", "other": "其他组分", "molecule": "分子输入",
             "categorical": "类别输入", "numeric": "数值条件"}
    text.extend(f"| {markdown(field.name)} | {roles[field.role]} | {field.unit or ''} | {field.missing or ''} |"
                for field in columns.fields)
    root.mkdir()
    created = []
    try:
        feature.mkdir()
        with table.open("x", encoding="utf-8", newline="") as stream:
            created.append(table)
            csv.writer(stream).writerow(columns.columns)
        with field_guide.open("x", encoding="utf-8", newline="\n") as stream:
            created.append(field_guide)
            stream.write("\n".join(text) + "\n")
        with config.open("x", encoding="utf-8", newline="\n") as stream:
            created.append(config)
            yaml.safe_dump(payload, stream, allow_unicode=True, sort_keys=False)
        load_prediction_config(config)
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        for directory in (feature, root):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        raise
    print(f"[OK] CSV 模板: {table}")
    print(f"[OK] 字段和单位: {field_guide}")
    print(f"[OK] 预测 YAML: {config}")
    print("填写 CSV 后运行 predict.py，并在首提示提供预测 YAML。")
    return 0


def _generate_yaml_config() -> int:
    """Prepare CSV data or validate YAML without launching modeling."""
    print("\n" + "=" * 60)
    print("YONOD YAML 配置生成向导")
    print("=" * 60)
    print("\n欢迎使用YONOD数据集输入向导!")
    print("本向导将引导您完成数据集的配置和规范化。")

    # 步骤1: 收集基本信息
    basic_info = step1_collect_basic_info(config_generation_only=True)
    if basic_info.get("prepare_prediction"):
        return _prepare_prediction_files()

    # Existing YAML is validated only; this entrypoint never dispatches a run.
    if basic_info['is_config_file']:
        config_path = Path(basic_info['dataset_path']).resolve()
        if validate_config_file(str(config_path)):
            print("\n[完成] YAML 配置验证通过；仅生成入口不启动描述符计算、训练或预测。")
            return 0
        print("\n[X] 配置文件无效,请检查文件格式和内容")
        return 1

    # CSV文件流程: 加载并展示数据集
    print("\n" + "=" * 60)
    print("加载数据集...")
    print("=" * 60)
    while True:
        smiles_mode = input("分子预处理 [canonical] 或 legacy（保留原处理流程）: ").strip() or "canonical"
        if smiles_mode in ("canonical", "legacy"):
            break
        print("请输入 canonical 或 legacy")
    df = load_and_preview_dataset(basic_info['dataset_path'])
    print("\n稳定 sample ID 仅用于记录对齐；该列不会作为目标或模型输入。")
    source_sample_id = select_stable_sample_id(basic_info['dataset_path'], preserve_text=True)
    # Preserve identifiers as written (e.g. 001 or NA), independently of
    # numerical/SMILES inference used to preview the other source columns.
    source_ids = pd.read_csv(
        basic_info['dataset_path'], usecols=[source_sample_id],
        dtype={source_sample_id: str}, keep_default_na=False,
    )
    df[source_sample_id] = source_ids[source_sample_id]

    print("\n" + "=" * 60)
    print("步骤1完成!")
    print("=" * 60)

    # 步骤2: 逐列声明列角色和名称
    print("\n接下来将进入步骤2: 逐列声明列角色和名称")
    input("按回车键继续...")

    role_frame = df.drop(columns=[source_sample_id])
    all_configs = step2_orchestrate(role_frame)

    print("\n" + "=" * 60)
    print("步骤2完成!")
    print("=" * 60)

    # 步骤3: 生成规范数据集与非法输入排除报告
    print("\n接下来将进入步骤3: 生成规范数据集与非法输入排除报告")
    input("按回车键继续...")

    # 收集所有非法行索引(在步骤3之前需要完成)
    all_invalid_rows = set()
    for cfg in all_configs:
        if 'invalid_rows' in cfg:
            all_invalid_rows.update(cfg['invalid_rows'])

    output_paths = step3_orchestrate(
        df,
        all_configs,
        basic_info['project_folder'],
        basic_info['project_name'],
        sample_id_col=source_sample_id,
    )

    print("\n" + "=" * 60)
    print("步骤3完成!")
    print("=" * 60)

    # 步骤4: 指定描述符
    print("\n接下来将进入步骤4: 指定描述符")
    input("按回车键继续...")

    descriptor_configs = step4_orchestrate(all_configs)

    print("\n" + "=" * 60)
    print("步骤4完成!")
    print("=" * 60)

    # 步骤5: 选择建模模型
    print("\n接下来将进入步骤5: 选择建模模型")
    input("按回车键继续...")

    selected_models = step5_select_models()

    print("\n" + "=" * 60)
    print("步骤5完成!")
    print("=" * 60)

    # 步骤6: 补充数据集元信息
    print("\n接下来将进入步骤6: 补充数据集元信息")
    input("按回车键继续...")

    metadata = step6_dataset_metadata()

    print("\n" + "=" * 60)
    print("步骤6完成!")
    print("=" * 60)

    # 步骤7: 选择报告输出格式
    print("\n接下来将进入步骤7: 选择报告输出格式")
    input("按回车键继续...")

    report_formats = step7_select_report_format()

    print("\n" + "=" * 60)
    print("步骤7完成!")
    print("=" * 60)

    # 步骤8: 确认配置并生成修复后数据集
    print("\n接下来将进入步骤8: 确认配置并生成修复后数据集")
    input("按回车键继续...")

    fixed_dataset_path = step8_confirm_and_generate(
        df,
        all_invalid_rows,
        basic_info['project_folder'],
        basic_info['project_name']
    )

    stable_sample_id = source_sample_id

    # 保存配置文件
    config_path = save_config_file(
        project_folder=basic_info['project_folder'],
        project_name=basic_info['project_name'],
        dataset_path=basic_info['dataset_path'],
        normalized_dataset_path=output_paths['normalized_dataset'],
        all_column_configs=all_configs,
        descriptor_configs=descriptor_configs,
        selected_models=selected_models,
        metadata=metadata,
        report_formats=report_formats,
        sample_id_col=stable_sample_id,
        smiles_mode=smiles_mode,
        config_output_path=str(
            Path(__file__).resolve().parent / 'config' / f"{basic_info['project_name']}.yaml"
        ),
    )

    # 输出最终总结
    print("\n" + "=" * 60)
    print("数据准备完成!")
    print("=" * 60)
    print("\n生成的文件:")
    if output_paths['invalid_report']:
        print(f"  - 非法输入报告: {output_paths['invalid_report']}")
    if output_paths['normalized_dataset']:
        print(f"  - 规范数据集: {output_paths['normalized_dataset']}")
    else:
        print("  - 规范数据集: 无需生成（原始数据集无非法值）")
    if fixed_dataset_path:
        print(f"  - 修复后数据集: {fixed_dataset_path}")
    print(f"  - 配置文件: {config_path}")
    print("    (列映射信息已嵌入 metadata.wizard_column_mapping 字段)")

    print("\n配置汇总:")
    print(f"  - 描述符: {', '.join([cfg['descriptor'] for cfg in descriptor_configs])}")
    print(f"  - 模型: {', '.join(selected_models)}")
    print(f"  - 报告格式: {', '.join(report_formats)}")
    if metadata['repo_url']:
        print(f"  - 项目地址: {metadata['repo_url']}")
    if metadata['doi']:
        print(f"  - DOI: {metadata['doi']}")
    if metadata['notes']:
        print(f"  - 备注: {metadata['notes']}")

    print("\n[完成] 标准 schema-2 YAML 已生成并校验；未计算描述符、建立模型或执行预测。")
    print("需要运行时，请启动 yonod.py 并在首次提示提供上述 YAML 路径。")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            'Generate and validate standard schema-2 YAML from a CSV without '
            'calculating descriptors, fitting models, or predicting. Existing '
            'YAML input is validated only.'
        ),
        epilog='Enter predict to prepare a CSV template and a saved-model prediction YAML for predict.py.',
    )
    parser.parse_args(argv)
    try:
        return _generate_yaml_config()
    except (EOFError, OSError, ValueError) as exc:
        print(f'[error] YAML configuration generation failed: {exc}', file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
