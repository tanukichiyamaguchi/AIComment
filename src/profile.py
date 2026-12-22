"""プロファイル loader: profiles/*.yaml を読み込んで実行時設定を解決する。

「ドキュメントタイプ × 提出期間」の組み合わせごとに
入力フォルダ・出力フォルダ・出力シートを切り替えるための基盤。

1ワークフロー → profile引数 → プロファイル定義 → 各種設定を解決
の流れを実現する。

既存挙動の完全維持のため ``jissen_default`` プロファイルは
従来の ``DRIVE_FOLDER_ID`` / ``DRIVE_OUTPUT_FOLDER_ID`` /
``OUTPUT_SHEET_NAME="出力一覧"`` をそのまま参照する。

管理番号は採番せず、実践事例 PDF のファイル名先頭のコード全体（例 ``256-16-0`` /
``256-04-03`` / ``256-04-11-0``）から抽出する（``src.utils.extract_management_number``
を参照）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from src.config import MASTER_SHEET_NAME
from src.errors import OperatorError, OperatorInputError

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"

_REQUIRED_FIELDS: tuple[str, ...] = (
    "display_name",
    "document_type",
    "period",
    "input_folder_id_secret",
    "output_folder_id_secret",
    "output_sheet_name",
    "prompt_template",
)


@dataclass(frozen=True)
class ProfileConfig:
    """プロファイル設定（実行時に解決された値）。

    シークレット参照（``*_secret`` フィールド）は ``load_profile`` 内で
    環境変数を参照して解決済みの値（folder ID 等）に置き換わる。

    ``master_sheet_name`` は参加者マスターシートのタブ名（医院名標準化 +
    Gmail 下書き作成用ルックアップ表）。YAML で省略可能で、省略時は
    ``MASTER_SHEET_NAME`` グローバル値（``参加者マスター``）にフォールバック
    する。
    """

    name: str
    display_name: str
    document_type: str
    period: str
    input_folder_id: str
    output_folder_id: str
    output_sheet_name: str
    prompt_template: str
    master_sheet_name: str = MASTER_SHEET_NAME


class ProfileNotFoundError(OperatorError, FileNotFoundError):
    """指定されたプロファイル名の定義（``profiles/<name>.yaml``）が無い。"""


def load_profile(profile_name: str) -> ProfileConfig:
    """プロファイル YAML を読み込み、シークレット参照を解決して ProfileConfig を返す。

    Args:
        profile_name: ``profiles/<profile_name>.yaml`` に対応する識別子

    Raises:
        ProfileNotFoundError: プロファイル定義が存在しない（入力ミス。
            ``FileNotFoundError`` のサブクラス）
        OperatorInputError: シークレット参照が環境変数に存在しない
            （``ValueError`` のサブクラス）
        ValueError: 必須フィールド欠落など YAML の構造エラー（リポジトリ側の不備）
    """
    path = PROFILES_DIR / f"{profile_name}.yaml"
    if not path.exists():
        available = ", ".join(list_available_profiles())
        raise ProfileNotFoundError(
            f"プロファイル「{profile_name}」が見つかりません。profile 欄には"
            f"次のどれかを入力してください: {available}"
            f"（フォルダ自動検出で実行する場合は profile を空にして "
            f"target_folder にフォルダ名を入力）。"
        )

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(
            f"プロファイル '{profile_name}' の内容がオブジェクトではありません: "
            f"{type(raw).__name__}"
        )
    data: dict[str, Any] = raw

    # 必須フィールド検証
    missing = [k for k in _REQUIRED_FIELDS if k not in data]
    if missing:
        raise ValueError(
            f"プロファイル '{profile_name}' に必須フィールド欠落: {missing}"
        )

    # シークレット解決
    input_secret_name = data["input_folder_id_secret"]
    output_secret_name = data["output_folder_id_secret"]
    input_id = os.environ.get(input_secret_name, "")
    output_id = os.environ.get(output_secret_name, "")
    for secret_name, value in (
        (input_secret_name, input_id), (output_secret_name, output_id),
    ):
        if not value:
            raise OperatorInputError(
                f"プロファイル「{profile_name}」に必要な GitHub Secret"
                f"「{secret_name}」が未設定です。管理者に登録を依頼するか、"
                f"フォルダ自動検出（target_folder にフォルダ名を入力）で"
                f"実行してください。"
            )

    # 参加者マスターシート名は YAML で省略可能（必須フィールド外）。
    # 省略時はグローバル既定値 ``MASTER_SHEET_NAME`` を使う。
    master_sheet_name = (
        str(data["master_sheet_name"])
        if "master_sheet_name" in data
        else MASTER_SHEET_NAME
    )

    return ProfileConfig(
        name=profile_name,
        display_name=str(data["display_name"]),
        document_type=str(data["document_type"]),
        period=str(data["period"]),
        input_folder_id=input_id,
        output_folder_id=output_id,
        output_sheet_name=str(data["output_sheet_name"]),
        prompt_template=str(data["prompt_template"]),
        master_sheet_name=master_sheet_name,
    )


def list_available_profiles() -> list[str]:
    """利用可能なプロファイル名のリスト（YAML 拡張子を除いた識別子）。"""
    if not PROFILES_DIR.exists():
        return []
    return sorted(p.stem for p in PROFILES_DIR.glob("*.yaml"))
