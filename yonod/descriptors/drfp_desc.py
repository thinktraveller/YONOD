"""DRFP (Differential Reaction Fingerprint) descriptor.

DRFP captures the structural changes during a chemical reaction by
computing the symmetric difference of reactant and product fingerprints.

Reference:
    Probst, D., Schwaller, P., & Reymond, J. L. (2022).
    Reaction classification and yield prediction using the differential
    reaction fingerprint DRFP. Digital Discovery, 1(2), 91-97.

Input format:
    Reaction SMILES: "reactant1.reactant2>>product" or "reactant>agents>product"
    Example: "CCO.CC(=O)O>>CCOC(C)=O"
"""

from __future__ import annotations

from functools import lru_cache
from hashlib import blake2b
import re
from typing import List, Tuple
import pandas as pd
import numpy as np

from .base import BaseDescriptor

# A coordinate bond (->) is part of a molecule, not a reaction separator.
_REACTION_SEPARATOR = re.compile(r"(?<!-)>")


class DRFPDescriptor(BaseDescriptor):
    """Differential Reaction Fingerprint (DRFP) descriptor.

    Computes reaction fingerprints that capture structural changes
    between reactants and products.

    Attributes:
        name: "drfp"
        output_dim: 2048
    """

    name = "drfp"
    output_dim = 2048

    def __init__(self, n_bits: int = 2048) -> None:
        """Initialize DRFP encoder.

        Args:
            n_bits: Fingerprint length (default 2048, must be 2048 for drfp 0.3.x).
        """
        if n_bits != 2048:
            raise ValueError("drfp 0.3.x 仅支持 2048 维指纹")
        self.output_dim = n_bits

    def featurize(
        self, smiles_list: List[str]
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Compute DRFP for a batch of reaction SMILES.

        Args:
            smiles_list: List of reaction SMILES strings.
                Format: "reactant1.reactant2>>product"

        Returns:
            features: ndarray of shape (n, output_dim), dtype=float32.
            mask: bool array of shape (n,), True where encoding succeeded.
        """
        n = len(smiles_list)
        features, mask = self._empty_outputs(n, dtype=np.float32)

        from rdkit import Chem, rdBase

        # drfp 0.3.6 disables RDKit logging at import. Restore the caller's state.
        try:
            with rdBase.BlockLogs():
                from drfp import DrfpEncoder
        except ImportError as exc:
            raise ImportError("无法导入 DRFP，请检查 requirements.txt 中的 drfp 依赖") from exc

        @lru_cache(maxsize=256)
        def molecule_shingles(smiles):
            # RDKit accepts a trailing name after whitespace and even empty
            # molecules. Neither is a valid component of a reaction here.
            if not smiles or "\x00" in smiles or any(c.isspace() for c in smiles):
                return None
            try:
                mol = Chem.MolFromSmiles(smiles)
            except (ValueError, RuntimeError, OverflowError):
                return None
            if mol is None or not mol.GetNumAtoms():
                return None
            return DrfpEncoder.shingling_from_mol(mol)

        def side_shingles(side):
            shingles = set()
            for component in side.split("."):
                values = molecule_shingles(component)
                if values is None:
                    return None
                shingles.update(values)
            return shingles

        for i, reaction in enumerate(smiles_list):
            if not isinstance(reaction, str):
                continue
            parts = _REACTION_SEPARATOR.split(reaction.strip())
            if len(parts) != 3 or not parts[0] or not parts[2]:
                continue
            left, agents, right = parts
            reactants = side_shingles(left + "." + agents if agents else left)
            products = side_shingles(right)
            if reactants is None or products is None:
                continue

            # DRFP hashes the *difference* with 32-bit BLAKE2b. Store its
            # unsigned values in int64 to avoid signed int32 overflow on Windows.
            difference = reactants ^ products
            hashes = np.fromiter(
                (int.from_bytes(blake2b(s, digest_size=4).digest(), "big") for s in difference),
                dtype=np.int64, count=len(difference),
            )
            features[i], _ = DrfpEncoder.fold(hashes, length=self.output_dim)
            mask[i] = True

        return features, mask


def build_reaction_smarts_from_df(
    df: pd.DataFrame,
    reactant_cols: List[str],
    product_cols: List[str],
) -> pd.Series:
    """从 DataFrame 构建反应 SMARTS 列。

    Args:
        df: 数据集 DataFrame
        reactant_cols: 反应物列名列表
        product_cols: 产物列名列表

    Returns:
        Series of reaction SMARTS strings (format: "R1.R2>>P1.P2")

    Example:
        reactant_cols = ['sub_1_smiles', 'sub_2_smiles']
        product_cols = ['product_smiles']
        → "CCO.CC(=O)O>>CCOC(C)=O"
    """
    def _build_smarts(row):
        # 提取反应物
        reactants = []
        for col in reactant_cols:
            if row[col] is None:
                continue
            smi = str(row[col]).strip()
            if smi and smi != "(无)" and smi.lower() != "nan":
                reactants.append(smi)

        # 提取产物
        products = []
        for col in product_cols:
            if row[col] is None:
                continue
            smi = str(row[col]).strip()
            if smi and smi != "(无)" and smi.lower() != "nan":
                products.append(smi)

        # 构建反应 SMARTS
        if not reactants or not products:
            return ""

        reactant_part = ".".join(reactants)
        product_part = ".".join(products)
        return f"{reactant_part}>>{product_part}"

    return df.apply(_build_smarts, axis=1)


def build_reaction_smarts(
    sub1_smiles: str,
    sub2_smiles: str,
    product_smiles: str,
) -> str:
    """Construct reaction SMARTS from individual SMILES.

    Args:
        sub1_smiles: First substrate SMILES.
        sub2_smiles: Second substrate SMILES.
        product_smiles: Product SMILES.

    Returns:
        Reaction SMARTS in format "sub1.sub2>>product".
        Returns empty string if any input is invalid.
    """
    # 清理输入
    sub1 = (sub1_smiles or "").strip()
    sub2 = (sub2_smiles or "").strip()
    prod = (product_smiles or "").strip()

    # 检查有效性
    if not sub1 or not prod:
        return ""

    # 构造反应 SMARTS
    if sub2 and sub2 != "(无)":
        return f"{sub1}.{sub2}>>{prod}"
    else:
        return f"{sub1}>>{prod}"
