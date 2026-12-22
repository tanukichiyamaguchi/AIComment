"""batch_main.py のエントリポイントテスト：``--profile`` のパースと、
プロファイルが各ステップ（特に Step1/Step4）に渡されることを検証。
``--target-folder`` 引数の自動検出モードもここでテストする。
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import anthropic
import httplib2
import httpx
from googleapiclient.errors import HttpError

from src import batch_main, comment_generator, sheets_client
from src.comment_generator import PermanentRunFailureError
from src.config import LOGS_DIR
from src.discover import DiscoveredContext
from src.errors import OperatorInputError
from src.profile import ProfileConfig
from src.sheets_client import MasterRecord, RecordedMains


def _make_profile(**overrides) -> ProfileConfig:
    defaults = dict(
        name="jissen_default",
        display_name="default",
        document_type="jissen_practice_case",
        period="default",
        input_folder_id="input_folder_xxx",
        output_folder_id="output_folder_yyy",
        output_sheet_name="出力一覧",
        prompt_template="jissen_practice_case",
    )
    defaults.update(overrides)
    return ProfileConfig(**defaults)


def _make_batch_items(filenames: list[str]) -> list[dict]:
    """step4_generate_pdfs 用の items リストを作る。"""
    return [
        {
            "custom_id": f"item_{i:04d}",
            "pdf_data_id": f"id_{i:04d}",
            "pdf_file_name": name,
        }
        for i, name in enumerate(filenames, start=1)
    ]


def _make_batch_results(count: int) -> dict[str, dict[str, str]]:
    """step4_generate_pdfs 用の results 辞書を作る。"""
    return {
        f"item_{i:04d}": {
            "clinic_name": "山田歯科",
            "person_name": "田中太郎",
            "sample_title": "事例タイトル",
            "comment": "コメント本文",
        }
        for i in range(1, count + 1)
    }


def _install_step4_mocks(mock_drive, mock_merger, mock_sheets=None) -> None:
    """step4_generate_pdfs が PDF 生成ループを回すための標準モック。

    ``mock_sheets`` が渡された場合、参加者マスター系のデフォルト戻り値
    （未登録扱いで AI 抽出値にフォールバック / メール未登録）も同時設定する。
    """
    mock_drive.download_pdf.return_value = b"%PDF-1.4 fake"
    mock_drive.upload_pdf_to_clinic_person.return_value = {
        "webViewLink": "https://drive.google.com/fake",
        "clinic_folder_id": "clinic_folder_fake",
    }
    mock_merger.make_output_filename.return_value = "out.pdf"
    if mock_sheets is not None:
        # 既定: マスター未登録 → AI 抽出値で代用 / メール未登録 → 宛先空で下書き
        mock_sheets.read_master_records.return_value = []
        mock_sheets.lookup_clinic_name.return_value = ""
        mock_sheets.lookup_email_by_clinic_and_person.return_value = ""
        # 既定: 出力一覧に記録済みのメイン・修正前の形式の行は無し
        mock_sheets.get_recorded_main_destinations.return_value = (
            RecordedMains(exact={}, legacy={})
        )
        mock_sheets.get_legacy_management_numbers.return_value = set()


class TestArgparseProfile(unittest.TestCase):

    def test_default_profile_is_jissen_default(self):
        """``--profile`` ``--target-folder`` 両方省略時、``run()`` には
        ``profile_name=None`` / ``target_folder=None`` で渡り、``run()`` 内で
        ``jissen_default`` にフォールバックする（後方互換）。
        """
        with patch.object(sys, "argv", ["batch_main.py"]), \
             patch.object(batch_main, "run") as mock_run:
            batch_main.main()
        kwargs = mock_run.call_args.kwargs
        self.assertIsNone(kwargs["profile_name"])
        self.assertIsNone(kwargs["target_folder"])

    def test_explicit_profile_passed_to_run(self):
        with patch.object(
            sys, "argv", ["batch_main.py", "--profile", "jissen_2024_q2"],
        ), patch.object(batch_main, "run") as mock_run:
            batch_main.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["profile_name"], "jissen_2024_q2")

    def test_no_batch_falls_back_to_normal_with_profile(self):
        """``--no-batch`` 時は main.run にフォールバック、profile も伝搬する。"""
        with patch.object(
            sys, "argv",
            ["batch_main.py", "--no-batch", "--profile", "jissen_2024_q1"],
        ), patch("src.main.run") as mock_normal_run:
            batch_main.main()
        kwargs = mock_normal_run.call_args.kwargs
        self.assertEqual(kwargs["profile_name"], "jissen_2024_q1")


class TestStep1UsesProfile(unittest.TestCase):
    """Step1 がプロファイルの入力フォルダで Drive を見にいく。"""

    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_step1_passes_profile_input_folder_to_list_pdfs(
        self, mock_drive, mock_sheets,
    ):
        mock_drive.list_pdfs.return_value = []
        mock_sheets.get_processed_management_numbers.return_value = set()
        profile = _make_profile(input_folder_id="profile_input_id")

        batch_main.step1_prepare(profile, test_count=0)

        mock_drive.list_pdfs.assert_called_once_with(
            folder_id="profile_input_id",
        )


# 文字を読み取れる実践事例 PDF の本文（50 文字以上 → PDF ごとは送らない）。
_PDF_TEXT = (
    "新患の方への声かけを毎日続け、予約の取りこぼしを減らす取り組みを"
    "受付と診療室の全員で半年間続けました。"
)


def _install_step1_mocks(mock_drive, mock_reader) -> None:
    """step1_prepare の download → extract_text を成功させる標準モック。"""
    mock_drive.download_pdf.return_value = b"%PDF-1.4 fake"
    mock_reader.extract_text.return_value = _PDF_TEXT


class TestStep1IncrementalDedup(unittest.TestCase):
    """``step1_prepare`` の増分処理（重複検知）。

    スキップ対象（処理済み / 管理番号なし）は ``items`` に含めず、Batch API
    に投げない（コスト削減）。重複判定は download / Claude 投入の前に行う。
    """

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_processed_pdf_excluded_from_items(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """処理済み管理番号の PDF は items に含まれず download もされない。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "001-01-0既存.pdf"},
            {"id": "id_2", "name": "001-01-1新規.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        items = batch_main.step1_prepare(profile, test_count=0)

        # 新規 1 件だけが items に入る
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["pdf_file_name"], "001-01-1新規.pdf")
        # 処理済みは download されない（Batch API 投入前にスキップ）
        mock_drive.download_pdf.assert_called_once_with("id_2")
        # 重複判定は出力シート単位
        mock_sheets.get_processed_management_numbers.assert_called_once_with(
            sheet_name="出力一覧",
        )

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_no_management_number_pdf_excluded_from_items(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """管理番号なし PDF は items に含まれず warning が出る。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "管理番号なし.pdf"},
            {"id": "id_2", "name": "001-01-1正常.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            items = batch_main.step1_prepare(profile, test_count=0)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["pdf_file_name"], "001-01-1正常.pdf")
        self.assertIn("管理番号なし.pdf", "\n".join(log_ctx.output))

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_all_processed_pdfs_excluded_unconditionally(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """全 PDF が処理済みなら無条件で items から除外され download もされない。

        重複スキップに bypass はない。再処理は出力シートの行を手動削除して行う。
        """
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "001-01-0既存.pdf"},
            {"id": "id_2", "name": "001-01-1既存.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {
            "001-01-0", "001-01-1",
        }
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        items = batch_main.step1_prepare(profile, test_count=0)

        # 処理済みは無条件除外 → items は空、download も呼ばれない
        self.assertEqual(len(items), 0)
        mock_drive.download_pdf.assert_not_called()

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_test_count_applies_to_new_targets_only(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """``test_count`` は重複・管理番号なしを除外した新規 PDF に適用される。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_0", "name": "001-01-0既存.pdf"},
            {"id": "id_x", "name": "管理番号なし.pdf"},
            {"id": "id_1", "name": "001-01-1新規.pdf"},
            {"id": "id_2", "name": "001-01-2新規.pdf"},
            {"id": "id_3", "name": "001-01-3新規.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="WARNING"):
            items = batch_main.step1_prepare(profile, test_count=2)

        # 新規候補 3 件の先頭 2 件のみ
        self.assertEqual(len(items), 2)
        names = [it["pdf_file_name"] for it in items]
        self.assertEqual(names, ["001-01-1新規.pdf", "001-01-2新規.pdf"])

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_dedup_uses_run_config_sheet_name(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """``RunConfig`` 経由でも ``output_sheet_name`` で重複判定する。"""
        mock_drive.list_pdfs.return_value = []
        mock_sheets.get_processed_management_numbers.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)
        cfg = batch_main.RunConfig(
            display_name="自動検出: X",
            input_folder_id="auto_in",
            output_folder_id="auto_out",
            output_sheet_name="X_sheet",
        )

        batch_main.step1_prepare(cfg, test_count=0)

        mock_sheets.get_processed_management_numbers.assert_called_once_with(
            sheet_name="X_sheet",
        )


class TestStep4UsesProfile(unittest.TestCase):
    """Step4 がプロファイルの出力シート名を sheets_client に渡し、
    管理番号は PDF ファイル名先頭から抽出する。"""

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_passes_sheet_name_to_append_record(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        profile = _make_profile(output_sheet_name="実践事例_2024Q3_出力一覧")
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["050-06-7実践事例.pdf"]),
        )

        kwargs = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(kwargs["sheet_name"], "実践事例_2024Q3_出力一覧")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_management_number_extracted_from_filename(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """管理番号は ``pdf_file_name`` 先頭のコード全体から抽出され、自動採番しない。"""
        profile = _make_profile()
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(2),
            items=_make_batch_items(
                ["111-22-3事例A.pdf", "111-22-4_事例B.pdf"]
            ),
        )

        mgmt_nums = [
            c.kwargs["management_number"]
            for c in mock_sheets.append_output_record.call_args_list
        ]
        self.assertEqual(mgmt_nums, ["111-22-3", "111-22-4"])

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_unextractable_filename_yields_empty_with_warning(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """先頭が管理番号でないファイルは管理番号が空文字列になり warning が出る。"""
        profile = _make_profile()
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
                profile,
                results=_make_batch_results(1),
                items=_make_batch_items(["管理番号なし.pdf"]),
            )

        kwargs = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(kwargs["management_number"], "")
        self.assertIn("管理番号なし.pdf", "\n".join(log_ctx.output))


class TestStep4ClinicNumberFolder(unittest.TestCase):
    """``step4_generate_pdfs`` の医院番号付きフォルダ名 + 医院フォルダURLシート。

    医院フォルダ名は ``<医院番号>_<医院名>``。医院フォルダURLシート
    （``<出力シート名>_医院``）に医院を記録し、同一医院は 1 行のみ。
    """

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_clinic_number_and_name_passed_separately(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """``upload_pdf_to_clinic_person`` に医院番号と医院名が別引数で渡る
        （P-019: 医院フォルダの識別は医院番号のみ、医院名は AI 抽出の生の値）。"""
        profile = _make_profile()
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        upload_kwargs = mock_drive.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload_kwargs["clinic_number"], "111")
        self.assertEqual(upload_kwargs["clinic_name"], "山田歯科")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_clinic_folder_url_recorded_in_clinic_sheet(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """医院フォルダURLシートに医院番号 / 医院名 / フォルダURL が記録される。"""
        profile = _make_profile(output_sheet_name="出力一覧")
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = []
        mock_sheets.lookup_clinic_name.return_value = ""
        mock_sheets.lookup_email_by_clinic_and_person.return_value = ""
        mock_drive.download_pdf.return_value = b"%PDF-1.4 fake"
        mock_drive.upload_pdf_to_clinic_person.return_value = {
            "webViewLink": "https://drive.google.com/fake",
            "clinic_folder_id": "clinic_abc",
        }
        mock_merger.make_output_filename.return_value = "out.pdf"

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        # 医院シート名は <出力シート名>_医院
        snapshot_call = mock_sheets.get_recorded_clinic_numbers.call_args.kwargs
        self.assertEqual(snapshot_call["sheet_name"], "出力一覧_医院")
        rec_call = mock_sheets.append_clinic_folder_record.call_args.kwargs
        self.assertEqual(rec_call["clinic_number"], "111")
        self.assertEqual(rec_call["clinic_name"], "山田歯科")
        self.assertEqual(
            rec_call["clinic_folder_url"],
            "https://drive.google.com/drive/folders/clinic_abc",
        )
        self.assertEqual(rec_call["sheet_name"], "出力一覧_医院")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_same_clinic_recorded_only_once(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """同一医院番号の PDF が複数あっても医院シートには 1 行のみ記録される。"""
        profile = _make_profile()
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        # 医院番号 200 が 2 件、300 が 1 件
        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(3),
            items=_make_batch_items(
                ["200-01-0事例A.pdf", "200-01-1事例B.pdf", "300-02-0事例C.pdf"]
            ),
        )

        recorded = [
            c.kwargs["clinic_number"]
            for c in mock_sheets.append_clinic_folder_record.call_args_list
        ]
        self.assertEqual(sorted(recorded), ["200", "300"])

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_already_recorded_clinic_not_appended_again(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """医院シートに既に記録済みの医院番号は再追記されない。"""
        profile = _make_profile()
        # 医院番号 111 は前回実行で記録済み
        mock_sheets.get_recorded_clinic_numbers.return_value = {"111"}
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        mock_sheets.append_output_record.assert_called_once()
        mock_sheets.append_clinic_folder_record.assert_not_called()


class TestArgparseTargetFolder(unittest.TestCase):
    """``--target-folder`` 引数のパースと ``--profile`` との排他制御。"""

    def test_target_folder_passed_to_run(self):
        with patch.object(
            sys, "argv", ["batch_main.py", "--target-folder", "2024_Q1_実践事例"],
        ), patch.object(batch_main, "run") as mock_run:
            batch_main.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "2024_Q1_実践事例")
        self.assertIsNone(kwargs["profile_name"])

    def test_target_folder_list_marker_passed(self):
        with patch.object(
            sys, "argv", ["batch_main.py", "--target-folder", "__list__"],
        ), patch.object(batch_main, "run") as mock_run:
            batch_main.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "__list__")

    def test_profile_and_target_folder_are_mutually_exclusive(self):
        with patch.object(
            sys, "argv",
            ["batch_main.py", "--profile", "jissen_2024_q1",
             "--target-folder", "anything"],
        ):
            with self.assertRaises(SystemExit):
                batch_main.main()

    def test_no_batch_passes_target_folder_to_normal_run(self):
        """``--no-batch --target-folder X`` で main.run に target_folder が伝搬する。"""
        with patch.object(
            sys, "argv",
            ["batch_main.py", "--no-batch", "--target-folder", "X"],
        ), patch("src.main.run") as mock_normal_run:
            batch_main.main()
        kwargs = mock_normal_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "X")
        self.assertIsNone(kwargs["profile_name"])


class TestRunListMode(unittest.TestCase):
    """``--target-folder __list__`` で候補列挙して即終了する。"""

    @patch("src.discover.list_target_folder_names")
    def test_list_mode_returns_before_processing(self, mock_list_names):
        mock_list_names.return_value = ["a", "b"]

        with patch("src.config.DRIVE_INPUT_ROOT", "fake_root_id"):
            batch_main.run(target_folder="__list__")

        mock_list_names.assert_called_once_with("fake_root_id")

    @patch("src.discover.list_target_folder_names")
    def test_list_mode_raises_when_input_root_not_set(self, mock_list_names):
        """DRIVE_INPUT_ROOT 未設定 → OperatorInputError（緑の空振りで終わらせない）。"""
        with patch("src.config.DRIVE_INPUT_ROOT", ""):
            with self.assertRaises(OperatorInputError):
                batch_main.run(target_folder="__list__")
        mock_list_names.assert_not_called()


class TestRunUsesTargetFolder(unittest.TestCase):
    """``--target-folder`` 指定時、``resolve_context`` 経由で設定が解決される。"""

    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    @patch("src.discover.resolve_context")
    @patch("src.batch_main.ensure_fonts")
    def test_target_folder_resolves_context_and_step1_uses_it(
        self,
        mock_ensure_fonts,
        mock_resolve_context,
        mock_drive,
        mock_sheets,
    ):
        """``target_folder`` 指定時、Step1 の list_pdfs に自動検出した input ID が渡る。"""
        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="X",
            input_folder_id="auto_input",
            output_folder_id="auto_output",
            output_sheet_name="X",
            master_sheet_name="参加者マスター(X)",
        )
        mock_drive.list_pdfs.return_value = []

        with patch("src.config.DRIVE_INPUT_ROOT", "in_root"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "out_root"), \
             patch("src.config.SPREADSHEET_ID", "ssid"):
            # step="prepare" で Step1 だけ走らせる
            batch_main.run(
                batch_mode=True,
                test_count=0,
                step="prepare",
                target_folder="X",
            )

        mock_drive.list_pdfs.assert_called_once_with(folder_id="auto_input")

    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    @patch("src.discover.load_profile")
    @patch("src.discover.resolve_context")
    @patch("src.batch_main.ensure_fonts")
    def test_target_folder_overrides_profile(
        self,
        mock_ensure_fonts,
        mock_resolve_context,
        mock_load_profile,
        mock_drive,
        mock_sheets,
    ):
        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="X",
            input_folder_id="x_in",
            output_folder_id="x_out",
            output_sheet_name="X",
            master_sheet_name="参加者マスター(X)",
        )
        mock_drive.list_pdfs.return_value = []

        with patch("src.config.DRIVE_INPUT_ROOT", "ir"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "or"), \
             patch("src.config.SPREADSHEET_ID", "ssid"):
            batch_main.run(
                batch_mode=True,
                test_count=0,
                step="prepare",
                target_folder="X",
            )

        mock_load_profile.assert_not_called()
        mock_resolve_context.assert_called_once()


class TestStep4WithRunConfig(unittest.TestCase):
    """``step4_generate_pdfs`` が ``RunConfig`` ベースの設定を受け付ける。"""

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_accepts_run_config(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """``RunConfig`` が ``ProfileConfig`` と同じインターフェースで使える。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        cfg = batch_main.RunConfig(
            display_name="自動検出: X",
            input_folder_id="auto_in",
            output_folder_id="auto_out",
            output_sheet_name="X_sheet",
        )

        batch_main.step4_generate_pdfs(
            cfg,
            results=_make_batch_results(1),
            items=_make_batch_items(["200-30-4実践事例.pdf"]),
        )

        kwargs = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(kwargs["sheet_name"], "X_sheet")
        self.assertEqual(kwargs["management_number"], "200-30-4")


class TestStep1AttachmentClassification(unittest.TestCase):
    """``step1_prepare`` の添付資料分類。

    ファイル名に「【添付資料】」を含む PDF は Claude API に投げず、
    ``items``（バッチ投入対象）には含めない。添付資料の情報は
    ``batch_attachments.json`` に別途保存する。
    """

    def setUp(self):
        # batch_prep.json / batch_attachments.json の汚染を避けるためバックアップ
        self._prep_file = LOGS_DIR / "batch_prep.json"
        self._att_file = LOGS_DIR / "batch_attachments.json"
        self._prep_backup = (
            self._prep_file.read_text() if self._prep_file.exists() else None
        )
        self._att_backup = (
            self._att_file.read_text() if self._att_file.exists() else None
        )

    def tearDown(self):
        for path, backup in (
            (self._prep_file, self._prep_backup),
            (self._att_file, self._att_backup),
        ):
            if backup is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(backup)

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_attachment_excluded_from_batch_items(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """添付資料は items に含まれず（Batch API に投げられず）、
        batch_attachments.json に保存される。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_main", "name": "001-01-0実践事例.pdf"},
            {"id": "id_att", "name": "001-01-1【添付資料】補足.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        items = batch_main.step1_prepare(profile, test_count=0)

        # メイン 1 件だけが items に入る（添付資料は除外）
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["pdf_file_name"], "001-01-0実践事例.pdf")
        # 添付資料は download されない（Claude 投入経路に乗らない）
        mock_drive.download_pdf.assert_called_once_with("id_main")
        # batch_attachments.json に添付資料情報が保存される
        records = json.loads(self._att_file.read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["file_id"], "id_att")
        self.assertEqual(records[0]["file_name"], "001-01-1【添付資料】補足.pdf")
        self.assertEqual(records[0]["management_number"], "001-01-1")

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_processed_attachment_not_saved(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """記録済みマーカーを持つ添付資料は batch_attachments.json に保存されない。

        重複判定は「メインの管理番号が処理済みか」ではなく「その添付資料自体が
        出力一覧シートに ``【添付資料】<元名>`` で記録済みか」で行う（メイン
        処理後に添付だけ後から追加されたケースの恒久ロスト防止）。
        """
        mock_drive.list_pdfs.return_value = [
            {"id": "id_att", "name": "001-01-1【添付資料】補足.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}
        mock_sheets.get_recorded_attachment_names.return_value = {
            "【添付資料】001-01-1【添付資料】補足.pdf",
        }
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        batch_main.step1_prepare(profile, test_count=0)

        records = json.loads(self._att_file.read_text())
        self.assertEqual(records, [])

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_attachment_of_processed_main_still_saved_when_not_recorded(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """メインが処理済みでも、添付自体が未記録なら保存対象になる。

        (1) メイン処理後に添付だけ後から Drive に追加、(2) メイン記録後・
        添付コピー前のクラッシュ再実行、のどちらでも添付資料を取りこぼさない。
        """
        mock_drive.list_pdfs.return_value = [
            {"id": "id_att", "name": "001-01-1【添付資料】補足.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}
        mock_sheets.get_recorded_attachment_names.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        batch_main.step1_prepare(profile, test_count=0)

        records = json.loads(self._att_file.read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["file_id"], "id_att")

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_records_pre_fix_row_trust_per_attachment(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """添付資料ごとに、修正前の形式の行をメイン X-0 の行として信用してよいかを保存する。

        入力フォルダのメイン全件から決める（処理済みでスキップしたメインも数える）:
        X-0 が無い → main_not_in_input、同じ短い番号のメインが他にもある →
        main_shares_number、それ以外 → trusted。
        """
        mock_drive.list_pdfs.return_value = [
            {"id": "m1", "name": "256-16-0【B3】実践事例_医院の取り組み.pdf"},
            {"id": "m2", "name": "256-04-11-0【B3】チーム実践_接遇改善.pdf"},
            {"id": "m3", "name": "260-01-01【B2】パートナー_感想.pdf"},
            {"id": "m4", "name": "145-01-0【B3】実践事例_取り組み.pdf"},
            {"id": "m5", "name": "145-01-07【B3】医院見学_感想.pdf"},
            {"id": "a1", "name": "256-16-1【添付資料】補足データ.pdf"},
            {"id": "a2", "name": "256-04-11-1【添付資料】議事録.pdf"},
            {"id": "a3", "name": "260-01-1【添付資料】実践事例①_結果.pdf"},
            {"id": "a4", "name": "145-01-1【添付資料】補足データ.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = {"256-16-0"}
        mock_sheets.get_recorded_attachment_names.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)

        batch_main.step1_prepare(_make_profile(), test_count=0)

        records = json.loads(self._att_file.read_text())
        self.assertEqual(
            {r["management_number"]: r["pre_fix_row_trust"] for r in records},
            {
                "256-16-1": "trusted",
                "256-04-11-1": "trusted",
                "260-01-1": "main_not_in_input",
                "145-01-1": "main_shares_number",
            },
        )

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_attachment_without_mgmt_number_not_saved(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """管理番号なしの添付資料は保存されず warning が出る。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_att", "name": "【添付資料】管理番号なし.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step1_prepare(profile, test_count=0)

        records = json.loads(self._att_file.read_text())
        self.assertEqual(records, [])
        self.assertIn("【添付資料】管理番号なし.pdf", "\n".join(log_ctx.output))


class TestStep4AttachmentPassthrough(unittest.TestCase):
    """``step4_generate_pdfs`` の添付資料パススルー。

    メイン結果処理ループで case_map を構築し、batch_attachments.json を
    読んで添付資料（X-1…）をメイン（X-0）と同じフォルダへコピーする。
    """

    def setUp(self):
        self._att_file = LOGS_DIR / "batch_attachments.json"
        self._att_backup = (
            self._att_file.read_text() if self._att_file.exists() else None
        )
        LOGS_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        if self._att_backup is None:
            self._att_file.unlink(missing_ok=True)
        else:
            self._att_file.write_text(self._att_backup)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_copies_attachment_to_main_folder(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """添付資料（111-22-3）はメイン（111-22-0）と同じ医院/個人フォルダにコピーされる。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        self._att_file.write_text(json.dumps([
            {
                "file_id": "id_att",
                "file_name": "111-22-3【添付資料】補足.pdf",
                "management_number": "111-22-3",
            }
        ]))
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-0実践事例.pdf"]),
        )

        # upload は 2 回（メイン + 添付資料）。添付資料は同じ医院番号 + 医院名
        # で呼ばれ、find_or_create_clinic_folder がメインと同じ医院フォルダへ
        # 合流させる（P-019）。元ファイル名はそのまま。
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 2)
        att_upload = mock_drive.upload_pdf_to_clinic_person.call_args_list[1]
        self.assertEqual(att_upload.kwargs["clinic_number"], "111")
        self.assertEqual(att_upload.kwargs["clinic_name"], "山田歯科")
        self.assertEqual(att_upload.kwargs["person_name"], "田中太郎")
        self.assertEqual(
            att_upload.kwargs["file_name"], "111-22-3【添付資料】補足.pdf"
        )
        # シートに「【添付資料】<元名>」で記録
        att_row = mock_sheets.append_output_record.call_args_list[1]
        self.assertEqual(
            att_row.kwargs["sample_name"],
            "【添付資料】111-22-3【添付資料】補足.pdf",
        )
        self.assertEqual(att_row.kwargs["management_number"], "111-22-3")
        self.assertEqual(att_row.kwargs["source_file_name"], "111-22-3【添付資料】補足.pdf")
        main_row = mock_sheets.append_output_record.call_args_list[0]
        self.assertEqual(main_row.kwargs["source_file_name"], "111-22-0実践事例.pdf")
        # コメントページ生成・マージは添付資料には行われない（メイン1件分のみ）
        self.assertEqual(mock_creator.create_comment_page.call_count, 1)
        self.assertEqual(mock_merger.merge_pdfs.call_count, 1)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_attachment_without_main_is_pending_not_error(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """メイン（X-0）がこの実行にも出力一覧にも無い添付資料は「添付保留」。

        エラーには数えず、Step 4完了の行と完了マーカーに「添付保留 N件」を
        別枠で示す。参加者マスターの番号から個人を推定しない。
        """
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        self._att_file.write_text(json.dumps([
            {
                "file_id": "id_orphan",
                "file_name": "999-99-9【添付資料】孤児.pdf",
                "management_number": "999-99-9",
            }
        ]))
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            batch_main.step4_generate_pdfs(
                profile,
                results=_make_batch_results(1),
                items=_make_batch_items(["111-22-0実践事例.pdf"]),
            )

        # メイン 1 件のみ upload。保留の添付資料はコピーされない。
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)
        mock_sheets.lookup_participant_by_management_number.assert_not_called()
        messages = [r.getMessage() for r in log_ctx.records]
        self.assertIn(
            "添付資料を保留（エラーではありません）: 対応するメイン実践事例"
            "（管理番号 999-99-0）が出力一覧「出力一覧」にまだありません。"
            "メインを同じ入力フォルダに入れて再実行すると自動でコピーされます: "
            "999-99-9【添付資料】孤児.pdf",
            messages,
        )
        done_line = [m for m in messages if m.startswith("Step 4完了")][-1]
        self.assertIn("エラー 0/1件", done_line)
        self.assertTrue(done_line.endswith(" / 添付保留 1件"))
        marker = mock_sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / 未取得 0件 / 添付保留 1件")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_attachment_uses_same_clinic_number(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """添付資料もメインと同じ医院番号 + 医院名で
        ``upload_pdf_to_clinic_person`` が呼ばれる（同じ医院フォルダへ合流、P-019）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        self._att_file.write_text(json.dumps([
            {
                "file_id": "id_att",
                "file_name": "111-22-3【添付資料】補足.pdf",
                "management_number": "111-22-3",
            }
        ]))
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-0実践事例.pdf"]),
        )

        # メイン・添付資料ともに医院番号 111 + 医院名 山田歯科で呼ばれる
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 2)
        for call in mock_drive.upload_pdf_to_clinic_person.call_args_list:
            self.assertEqual(call.kwargs["clinic_number"], "111")
            self.assertEqual(call.kwargs["clinic_name"], "山田歯科")
        # 出力一覧シートの医院名列は AI 抽出値（医院番号なし）
        for call in mock_sheets.append_output_record.call_args_list:
            self.assertEqual(call.kwargs["clinic_name"], "山田歯科")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_no_attachments_file_does_nothing(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """batch_attachments.json が存在しない場合、添付資料処理は何もしない。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        self._att_file.unlink(missing_ok=True)
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        # メイン 1 件のみ。添付資料経路は何もしない。
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)
        self.assertEqual(mock_sheets.append_output_record.call_count, 1)




class TestStep4MasterSheetIntegration(unittest.TestCase):
    """``step4_generate_pdfs`` の参加者マスター統合（医院名標準化 + Gmail 下書き）。

    Step4 でメインの PDF アップロード成功後 + シート追記後、参加者マスター
    シートから管理番号でメールアドレスを引き Gmail 下書きを作成する。CC は
    使わない。医院名は管理番号 prefix（医院番号）で標準表記を引き、未登録
    なら AI 抽出値で代用 + 警告ログ。``_process_attachments`` でも同じ
    ロジックで添付資料経路の下書き・医院名を扱う。
    """

    def setUp(self):
        # _process_attachments が batch_attachments.json を読むため空ファイル
        # を用意し、副作用を出さないようにする。
        self._att_file = LOGS_DIR / "batch_attachments.json"
        self._att_backup = (
            self._att_file.read_text() if self._att_file.exists() else None
        )
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self._att_file.write_text("[]")

    def tearDown(self):
        if self._att_backup is None:
            self._att_file.unlink(missing_ok=True)
        else:
            self._att_file.write_text(self._att_backup)

    def _master_record(
        self, management_number, clinic_name, email,
        participant_name="田中太郎", venue="",
    ):
        """テスト用 MasterRecord。

        ``management_number`` は ``xxx-yy`` 形式（例 ``111-22``）で渡す。
        医院コードは property で先頭セグメントから派生する。
        ``participant_name`` のデフォルトは AI 抽出名 ``田中太郎`` と一致。
        """
        from src.sheets_client import MasterRecord
        return MasterRecord(
            management_number=management_number,
            clinic_name=clinic_name,
            participant_name=participant_name,
            venue=venue,
            email=email,
        )

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_main_pdf_creates_draft_with_master_email_no_cc(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """管理番号 hit → TO=マスターのメール、CC=None で create_draft。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = [
            self._master_record(
                "111-22", "標準医院名", "tanaka@example.com"
            ),
        ]
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        mock_gmail.create_draft.assert_called_once()
        kwargs = mock_gmail.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "tanaka@example.com")
        self.assertIsNone(kwargs["cc_email"])  # CC は使わない
        self.assertEqual(kwargs["person_name"], "田中太郎")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_clinic_name_from_master_replaces_ai_value(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """医院名 lookup hit → マスター標準名でフォルダ作成・シート記録。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = [
            self._master_record("111-22", "標準医院名", "t@example.com"),
        ]
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-3実践事例.pdf"]),
        )

        # AI 抽出値は「山田歯科」だが、フォルダ作成・出力シート行・医院シート行
        # すべて「標準医院名」（マスターの値）に統一される
        upload_kwargs = mock_drive.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload_kwargs["clinic_name"], "標準医院名")
        append_kwargs = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(append_kwargs["clinic_name"], "標準医院名")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_clinic_name_falls_back_to_ai_with_warning(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """医院名 lookup ミス → AI 抽出値で代用 + 警告ログ。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = []  # マスター空
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
                profile,
                results=_make_batch_results(1),
                items=_make_batch_items(["111-22-3実践事例.pdf"]),
            )

        upload_kwargs = mock_drive.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload_kwargs["clinic_name"], "山田歯科")
        joined = "\n".join(log_ctx.output)
        self.assertIn("参加者マスター未登録", joined)
        self.assertIn("111", joined)
        # PII ログマスク（PR-5）: 医院名は先頭1文字+＊で伏せられる
        self.assertIn("山＊", joined)
        self.assertNotIn("山田歯科", joined)

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_unregistered_email_creates_draft_with_empty_to(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """メール lookup ミス → 宛先空で create_draft + 警告。PDF 処理は完了。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = []
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
                profile,
                results=_make_batch_results(1),
                items=_make_batch_items(["111-22-3実践事例.pdf"]),
            )

        # 下書きは宛先空で 1 回作成される
        mock_gmail.create_draft.assert_called_once()
        kwargs = mock_gmail.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "")
        joined = "\n".join(log_ctx.output)
        self.assertIn("メール未ヒット", joined)
        self.assertIn("111", joined)
        # PDF 処理は通常通り完了
        mock_drive.upload_pdf_to_clinic_person.assert_called_once()
        mock_sheets.append_output_record.assert_called_once()

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_draft_creation_exception_does_not_stop_processing(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """create_draft が例外を投げても次の PDF に進む（fail-soft）。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = [
            self._master_record("111-22", "三浦歯科医院", "t@example.com"),
            self._master_record("222-22", "山本歯科", "next@example.com"),
        ]
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        mock_gmail.create_draft.side_effect = [
            RuntimeError("Gmail API down"),
            "draft_ok",
        ]
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(2),
            items=_make_batch_items(
                ["111-22-3実践事例A.pdf", "222-22-3実践事例B.pdf"]
            ),
        )

        # 両方の PDF が処理される（最初の Gmail 失敗で停止しない）
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 2)
        self.assertEqual(mock_sheets.append_output_record.call_count, 2)
        # create_draft は両方の PDF で呼ばれる
        self.assertEqual(mock_gmail.create_draft.call_count, 2)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_master_records_read_once_per_step4(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """Step4 全体で read_master_records は 1 回だけ呼ばれる。"""
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = []
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(3),
            items=_make_batch_items(
                ["111-22-3.pdf", "112-22-3.pdf", "113-22-3.pdf"]
            ),
        )

        # 3 件処理しても read_master_records は 1 回だけ
        self.assertEqual(mock_sheets.read_master_records.call_count, 1)

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_attachment_path_also_creates_gmail_draft(
        self, mock_fonts, mock_sheets, mock_drive, mock_gmail,
        mock_creator, mock_merger,
    ):
        """添付資料経路の PDF も同じメールアドレスのグループにまとめられる。

        メイン + 添付資料が同じ個人 (=同じメールアドレス) → 1 通の下書きに
        両方添付される。
        """
        from src import sheets_client as real_sheets_client

        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = [
            self._master_record(
                "111-22", "三浦歯科医院", "tanaka@example.com"
            ),
        ]
        mock_sheets.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_step4_mocks(mock_drive, mock_merger)
        # 添付資料 1 件を batch_attachments.json に入れる
        self._att_file.write_text(json.dumps([
            {
                "file_id": "id_att",
                "file_name": "111-22-3【添付資料】補足.pdf",
                "management_number": "111-22-3",
            }
        ]))
        profile = _make_profile()

        batch_main.step4_generate_pdfs(
            profile,
            results=_make_batch_results(1),
            items=_make_batch_items(["111-22-0実践事例.pdf"]),
        )

        # メイン + 添付資料が同じ tanaka@example.com に集約 → 下書きは 1 通
        mock_gmail.create_draft.assert_called_once()
        kwargs = mock_gmail.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "tanaka@example.com")
        self.assertEqual(kwargs["person_name"], "田中太郎")
        self.assertIsNone(kwargs["cc_email"])
        # 添付ファイルは 2 件（メイン PDF + 添付資料 PDF）
        self.assertEqual(len(kwargs["pdf_paths"]), 2)


class TestCreateGroupedDraftsForBatch(unittest.TestCase):
    """F-06 / pdf_paths 型 回帰防止（Batch モード版）。"""

    def _items(self, *triples):
        return [
            {
                "email": email,
                "person_name": person,
                "pdf_path": path,
                "clinic_number": "101",
            }
            for email, person, path in triples
        ]

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.gmail_client")
    def test_single_person_passes_through(self, mock_gmail):
        items = self._items(("a@example.com", "山田太郎", "/tmp/a.pdf"))
        batch_main._create_grouped_drafts_for_batch(items)
        call = mock_gmail.create_draft.call_args
        self.assertEqual(call.kwargs["person_name"], "山田太郎")
        self.assertEqual(call.kwargs["pdf_paths"], ["/tmp/a.pdf"])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.gmail_client")
    def test_multiple_persons_use_hoka_format(self, mock_gmail):
        items = self._items(
            ("g@example.com", "山田太郎", "/tmp/a.pdf"),
            ("g@example.com", "鈴木花子", "/tmp/b.pdf"),
        )
        with self.assertLogs("jissen_comment", level="WARNING"):
            batch_main._create_grouped_drafts_for_batch(items)
        call = mock_gmail.create_draft.call_args
        self.assertIn("ほか1名", call.kwargs["person_name"])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.batch_main.gmail_client")
    def test_empty_email_wraps_pdf_path_in_list(self, mock_gmail):
        items = self._items(("", "山田太郎", "/tmp/a.pdf"))
        batch_main._create_grouped_drafts_for_batch(items)
        call = mock_gmail.create_draft.call_args
        self.assertIsInstance(call.kwargs["pdf_paths"], list)
        self.assertEqual(call.kwargs["pdf_paths"], ["/tmp/a.pdf"])


class TestBatchStateFilesPersistence(unittest.TestCase):
    """CB-1 / CB-2 / P-023 回帰防止: state ファイル永続化と独立 step 実行。"""

    def test_atomic_write_json_replaces_existing(self):
        """atomic write は途中失敗で半端なファイルを残さない。"""
        from pathlib import Path as _P
        import tempfile as _tf
        with _tf.TemporaryDirectory() as tmp:
            target = _P(tmp) / "test.json"
            target.write_text("old")
            batch_main._atomic_write_json(target, {"a": 1, "b": 2})
            import json as _json
            self.assertEqual(_json.loads(target.read_text()), {"a": 1, "b": 2})
            # tmp ファイルは残らない
            self.assertFalse(target.with_suffix(".json.tmp").exists())

    @patch.object(batch_main, "LOGS_DIR")
    def test_load_items_raises_when_prep_missing(self, mock_logs_dir):
        """batch_prep.json が無いときに FileNotFoundError を上げる。"""
        from pathlib import Path as _P
        import tempfile as _tf
        with _tf.TemporaryDirectory() as tmp:
            mock_logs_dir.__truediv__ = lambda self_, x: _P(tmp) / x
            mock_logs_dir.mkdir = MagicMock()
            with self.assertRaises(FileNotFoundError):
                batch_main._load_items_from_disk()

    def test_results_roundtrip(self):
        """results を atomic 保存して読み戻せる。"""
        from pathlib import Path as _P
        import tempfile as _tf
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                results = {
                    "item_0001": {
                        "clinic_name": "X歯科", "person_name": "山田",
                        "sample_title": "事例1", "comment": "A" * 100,
                    },
                }
                batch_main._save_results_to_disk(results)
                loaded = batch_main._load_results_from_disk()
                self.assertEqual(loaded, results)

    @patch("src.batch_main.comment_generator")
    def test_step2_persists_batch_id_atomically(self, mock_gen):
        """``step2_submit_batch`` が batch_id を atomic write で永続化する。

        Anthropic Batch は 29 日保持されるため、step3 が落ちても
        ``--step results --batch-id <id>`` で再開できる。書き込み中クラッシュで
        ``batch_id.txt`` が空 / 半端な値になると再開不能になるため atomic。
        """
        from pathlib import Path as _P
        import tempfile as _tf
        mock_gen.plan_batch_chunks.side_effect = lambda items: [items]
        mock_gen.submit_batch.return_value = "batch_real_id_1234567890"
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                batch_ids = batch_main.step2_submit_batch(
                    _make_batch_items(["001-01-1新規.pdf"])
                )
                self.assertEqual(batch_ids, ["batch_real_id_1234567890"])
                # 永続ファイルに正しく書かれている（1 行 1 ID 形式）
                self.assertEqual(
                    (_P(tmp) / "batch_id.txt").read_text().strip(),
                    "batch_real_id_1234567890",
                )
                # tmp ファイルは残らない（atomic rename 完了）
                self.assertFalse((_P(tmp) / "batch_id.txt.tmp").exists())

    @patch("src.batch_main.comment_generator")
    def test_run_resume_from_step_results_loads_batch_id(self, mock_gen):
        """``run(step="results", batch_id=None)`` は disk の batch_id を読み戻す。

        本番事象の再開シナリオの回帰防止。step3 が 503 で死んだ後、
        オペレータが ``--step results`` で別 GHA 実行を起こしたとき、
        ``logs/batch_id.txt`` から自動で batch_id をロードして結果取得に進む。
        """
        from pathlib import Path as _P
        import tempfile as _tf
        ok_status = {
            "id": "batch_persisted", "status": "ended",
            "request_counts": {
                "processing": 0, "succeeded": 1,
                "errored": 0, "canceled": 0, "expired": 0,
            },
        }
        mock_gen.get_batch_status.return_value = ok_status
        mock_gen.get_batch_results.return_value = ({"item_0001": {
            "clinic_name": "X", "person_name": "Y",
            "sample_title": "Z", "comment": "C" * 50,
        }}, [])
        with _tf.TemporaryDirectory() as tmp:
            tmp_path = _P(tmp)
            (tmp_path / "batch_id.txt").write_text("batch_persisted")
            with patch.object(batch_main, "LOGS_DIR", tmp_path), \
                 patch.object(batch_main.discover, "resolve_run_config",
                              return_value=_make_profile()), \
                 patch.object(batch_main, "step4_generate_pdfs") as mock_step4:
                batch_main.run(batch_mode=True, step="results", batch_id=None)
                # batch_id を disk から読んで step3 が呼ばれた
                mock_gen.get_batch_status.assert_called_once_with("batch_persisted")


class TestBatchGmailDraftsToggle(unittest.TestCase):
    """ENABLE_GMAIL_DRAFTS による下書き作成 ON/OFF（Batchモード）。"""

    @staticmethod
    def _item():
        return {
            "email": "a@example.com",
            "person_name": "田中太郎",
            "pdf_path": "/tmp/x.pdf",
        }

    @patch("src.batch_main.gmail_client")
    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_drafts_skipped_when_disabled(self, mock_gmail):
        """OFF のとき create_draft は一度も呼ばれない。"""
        batch_main._create_grouped_drafts_for_batch([self._item()])
        mock_gmail.create_draft.assert_not_called()

    @patch("src.batch_main.gmail_client")
    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_drafts_created_when_enabled(self, mock_gmail):
        """ON のとき従来どおり create_draft が呼ばれる。"""
        batch_main._create_grouped_drafts_for_batch([self._item()])
        mock_gmail.create_draft.assert_called_once()


class TestStep3PollingResilience(unittest.TestCase):
    """``step3_wait_and_get_results`` のポーリングループ自体の例外耐性。

    本番 GHA ラン（run_id=26811653746, 3h22m）で、``get_batch_status`` 内の
    ``client.messages.batches.retrieve(batch_id)`` が 503 ``overloaded_error``
    を 1 度返しただけで、``step3_wait_and_get_results`` の ``while`` ループを
    抜けて Traceback。3 時間ぶんの待機が水の泡になった。

    多層防御：
      (a) ``get_batch_status`` 内で一過性エラーは指数バックオフリトライ
          （``TestBatchApiRetriesOnTransientErrors`` 参照）。
      (b) **更にその上**、本テストで担保するように、ポーリングループ自体も
          1 回のステータス取得失敗で打ち切らず ``poll_interval`` 待って continue。
          ``PermanentRunFailureError`` は即 raise（fail-fast、PR #46 と同じ方針）。
          ``max_wait`` は維持。
    """

    def _transient_503(self) -> anthropic.InternalServerError:
        return anthropic.InternalServerError(
            message="Error code: 503 - overloaded_error",
            response=MagicMock(status_code=503, headers={}),
            body={
                "type": "overloaded_error",
                "message": "API key validation is temporarily unavailable. Please retry.",
            },
        )

    @patch("src.batch_main._save_results_to_disk")
    @patch("src.batch_main.comment_generator")
    @patch("src.batch_main.time.sleep")
    def test_polling_continues_when_get_status_raises_transient(
        self, mock_sleep, mock_gen, mock_save,
    ):
        """1 回の ``get_batch_status`` が一過性例外を投げてもループ継続。

        get_batch_status のリトライ上限を超えて例外が漏れてきても、ポーリングは
        ``poll_interval`` 待って次イテレーションへ進む。次回 OK なら結果取得まで到達する。
        """
        ok_status = {
            "id": "batch_xx",
            "status": "ended",
            "request_counts": {
                "processing": 0, "succeeded": 5,
                "errored": 0, "canceled": 0, "expired": 0,
            },
        }
        mock_gen.get_batch_status.side_effect = [
            self._transient_503(),  # 1 回目: 503 漏れ（ループは continue）
            ok_status,              # 2 回目: 成功（ended → break）
        ]
        mock_gen.get_batch_results.return_value = ({"item_0001": {
            "clinic_name": "X", "person_name": "Y",
            "sample_title": "Z", "comment": "C",
        }}, [])

        results = batch_main.step3_wait_and_get_results(
            "batch_xx", poll_interval=1, max_wait=10,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(mock_gen.get_batch_status.call_count, 2)
        mock_gen.get_batch_results.assert_called_once_with("batch_xx")

    @patch("src.batch_main._save_results_to_disk")
    @patch("src.batch_main.comment_generator")
    @patch("src.batch_main.time.sleep")
    def test_polling_halts_immediately_on_permanent_failure(
        self, mock_sleep, mock_gen, mock_save,
    ):
        """``PermanentRunFailureError`` はループ内で握りつぶさず即 raise（fail-fast）。

        恒久エラー（残高不足/認証/権限）はリトライしても必ず失敗するため、
        ループを継続せず即停止して呼び出し側へ伝播する（PR #46 と同じ方針）。
        """
        mock_gen.PermanentRunFailureError = PermanentRunFailureError  # 経由参照対策
        mock_gen.get_batch_status.side_effect = PermanentRunFailureError(
            "Anthropic API の認証エラーのため処理を中止しました。"
        )
        with self.assertRaises(PermanentRunFailureError):
            batch_main.step3_wait_and_get_results(
                "batch_xx", poll_interval=1, max_wait=10,
            )
        # 1 回呼んで即 raise（リトライしない・get_batch_results に到達しない）
        self.assertEqual(mock_gen.get_batch_status.call_count, 1)
        mock_gen.get_batch_results.assert_not_called()

    @patch("src.batch_main._save_results_to_disk")
    @patch("src.batch_main.comment_generator")
    @patch("src.batch_main.time.sleep")
    def test_polling_respects_max_wait_with_continuous_transient(
        self, mock_sleep, mock_gen, mock_save,
    ):
        """一過性エラーが続いても ``max_wait`` を超えたら TimeoutError で停止。

        無限ループにならず、上限時間（既定 86400 秒）を必ず守る。
        ``poll_interval=10, max_wait=30`` で 4 周（0/10/20/30）し、4 周目で
        ``elapsed >= max_wait`` の判定により break。
        """
        mock_gen.get_batch_status.side_effect = self._transient_503()
        with self.assertRaises(TimeoutError):
            batch_main.step3_wait_and_get_results(
                "batch_xx", poll_interval=10, max_wait=30,
            )
        # 一度も成功しないため get_batch_results に到達しない
        mock_gen.get_batch_results.assert_not_called()

    @patch("src.batch_main._save_results_to_disk")
    @patch("src.batch_main.comment_generator")
    @patch("src.batch_main.time.sleep")
    def test_polling_normal_path_unchanged(
        self, mock_sleep, mock_gen, mock_save,
    ):
        """既存挙動の保持：例外が起きない正常系では従来通り 1 回で ended → 結果取得。"""
        ok_status = {
            "id": "batch_xx", "status": "ended",
            "request_counts": {
                "processing": 0, "succeeded": 3,
                "errored": 0, "canceled": 0, "expired": 0,
            },
        }
        mock_gen.get_batch_status.return_value = ok_status
        mock_gen.get_batch_results.return_value = ({"k": {
            "clinic_name": "", "person_name": "",
            "sample_title": "", "comment": "x",
        }}, [])
        results = batch_main.step3_wait_and_get_results(
            "batch_xx", poll_interval=60, max_wait=86400,
        )
        self.assertEqual(len(results), 1)
        mock_gen.get_batch_status.assert_called_once_with("batch_xx")
        mock_gen.get_batch_results.assert_called_once_with("batch_xx")


class TestBatchFailFastOnPermanentError(unittest.TestCase):
    """Batch モードでも、バッチ作成・送信時に残高/認証/権限の恒久エラーが
    起きたら即停止する。``submit_batch`` が ``PermanentRunFailureError`` を
    上げたら、それを握りつぶさず ``run`` の外へ伝播させ、後続ステップ
    （結果取得 / PDF 生成）を実行しない。
    """

    @patch("src.batch_main.comment_generator")
    def test_step2_submit_propagates_permanent_failure(self, mock_gen):
        """``submit_batch`` の恒久エラーは ``step2_submit_batch`` から伝播する。"""
        mock_gen.plan_batch_chunks.side_effect = lambda items: [items]
        mock_gen.submit_batch.side_effect = PermanentRunFailureError(
            "Anthropic API のクレジット残高不足のため処理を中止しました。"
        )
        items = _make_batch_items(["001-01-1新規.pdf"])
        with self.assertRaises(PermanentRunFailureError):
            batch_main.step2_submit_batch(items)

    @patch("src.batch_main._resume_open_batches")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_run_halts_at_submit_and_skips_results_and_pdfs(
        self,
        mock_resolve,
        mock_step1,
        mock_step2,
        mock_step3,
        mock_step4,
        mock_resume,
    ):
        """``run(step="all")`` は submit の恒久エラーで停止し、step3/step4 を
        呼ばない（無駄に結果取得 / PDF 生成へ進まない）。"""
        mock_resolve.return_value = _make_profile()
        mock_step1.return_value = _make_batch_items(["001-01-1新規.pdf"])
        mock_step2.side_effect = PermanentRunFailureError(
            "Anthropic API のクレジット残高不足のため処理を中止しました。"
        )

        with self.assertRaises(PermanentRunFailureError):
            batch_main.run(batch_mode=True, step="all")

        mock_step2.assert_called_once()
        mock_step3.assert_not_called()
        mock_step4.assert_not_called()


class TestCustomIdForFile(unittest.TestCase):
    """``_custom_id_for_file``: file id 由来の決定的・Anthropic 安全な custom_id。"""

    def test_deterministic_and_anthropic_safe(self):
        cid = batch_main._custom_id_for_file("1A2b_-Zk9")
        # 同じ file id なら必ず同じ（決定的）
        self.assertEqual(cid, batch_main._custom_id_for_file("1A2b_-Zk9"))
        # Anthropic custom_id 制約（英数・``_``・``-`` / 1〜64 文字）に収まる
        self.assertLessEqual(len(cid), 64)
        self.assertRegex(cid, r"^[A-Za-z0-9_-]{1,64}$")

    def test_long_or_unusual_id_falls_back_to_hash(self):
        """64 文字超 / 異文字を含む id はハッシュにフォールバック（決定的）。"""
        weird = "x/y z" + "Z" * 80  # 長い + ``/`` ``空白`` で制約違反
        cid = batch_main._custom_id_for_file(weird)
        self.assertLessEqual(len(cid), 64)
        self.assertRegex(cid, r"^[A-Za-z0-9_-]{1,64}$")
        # ハッシュフォールバックも決定的（同じ入力 → 同じ出力）
        self.assertEqual(cid, batch_main._custom_id_for_file(weird))
        # 別の id とは衝突しない
        self.assertNotEqual(cid, batch_main._custom_id_for_file("other"))


class TestReconstructItemsFromDrive(unittest.TestCase):
    """``reconstruct_items_from_drive``: Drive 再走査で items 再構築（CB-4 回収）。"""

    @patch("src.batch_main.drive_client")
    def test_rebuilds_main_items_and_persists_attachments(self, mock_drive):
        from pathlib import Path as _P
        import tempfile as _tf
        mock_drive.list_pdfs.return_value = [
            {"id": "driveA", "name": "001-01-1事例.pdf"},
            {"id": "driveB", "name": "002-02-2事例.pdf"},
            {"id": "driveC", "name": "002-02-2【添付資料】補足.pdf"},
            {"id": "driveD", "name": "管理番号なし【添付資料】.pdf"},
        ]
        profile = _make_profile(input_folder_id="in_xyz")
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                items = batch_main.reconstruct_items_from_drive(profile)
                # メインのみ items 化（添付資料は除外）
                self.assertEqual(len(items), 2)
                self.assertEqual(
                    [it["custom_id"] for it in items],
                    [batch_main._custom_id_for_file("driveA"),
                     batch_main._custom_id_for_file("driveB")],
                )
                self.assertEqual(
                    [it["pdf_data_id"] for it in items], ["driveA", "driveB"],
                )
                # 本文 DL しない → pdf_text を載せない
                self.assertNotIn("pdf_text", items[0])
                # 管理番号を持つ添付資料のみ batch_attachments.json に再構築
                att = json.loads(
                    (_P(tmp) / "batch_attachments.json").read_text()
                )
                self.assertEqual(len(att), 1)
                self.assertEqual(att[0]["file_id"], "driveC")
                self.assertEqual(att[0]["management_number"], "002-02-2")
        mock_drive.list_pdfs.assert_called_once_with(folder_id="in_xyz")
        # 軽量再構築：本文ダウンロードは一切しない
        mock_drive.download_pdf.assert_not_called()

    @patch("src.batch_main.drive_client")
    def test_rebuilt_attachments_record_pre_fix_row_trust(self, mock_drive):
        """回収経路で再構築する添付資料にも ``pre_fix_row_trust`` を保存する（Drive の全件から）。"""
        from pathlib import Path as _P
        import tempfile as _tf
        mock_drive.list_pdfs.return_value = [
            {"id": "m1", "name": "256-16-0【B3】実践事例_医院の取り組み.pdf"},
            {"id": "m2", "name": "256-04-11-0【B3】チーム実践_接遇改善.pdf"},
            {"id": "m3", "name": "256-04-12【B3】読書_感想.pdf"},
            {"id": "a1", "name": "256-16-1【添付資料】補足データ.pdf"},
            {"id": "a2", "name": "256-15-1【添付資料】補足データ.pdf"},
            {"id": "a3", "name": "256-04-11-1【添付資料】議事録.pdf"},
        ]
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                batch_main.reconstruct_items_from_drive(_make_profile())
                att = json.loads((_P(tmp) / "batch_attachments.json").read_text())
        self.assertEqual(
            {r["management_number"]: r["pre_fix_row_trust"] for r in att},
            {
                "256-16-1": "trusted",
                "256-15-1": "main_not_in_input",
                # チーム実践 256-04-11-0 と宿題 256-04-12 はどちらも 256-04-1
                "256-04-11-1": "main_shares_number",
            },
        )

    @patch("src.batch_main.drive_client")
    def test_custom_id_independent_of_scan_order(self, mock_drive):
        """走査順が入れ替わっても file→custom_id 対応は不変（位置依存しない）。

        これが回収の肝。投入時と再走査時で Drive の返却順 / 重複除外が変わっても
        同一ファイルは同じ custom_id になり、batch_results.json と突合できる。
        """
        from pathlib import Path as _P
        import tempfile as _tf
        files = [
            {"id": "fa", "name": "001-01-1.pdf"},
            {"id": "fb", "name": "002-02-2.pdf"},
            {"id": "fc", "name": "003-03-3.pdf"},
        ]
        profile = _make_profile()
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                mock_drive.list_pdfs.return_value = list(files)
                map1 = {
                    it["pdf_data_id"]: it["custom_id"]
                    for it in batch_main.reconstruct_items_from_drive(profile)
                }
                mock_drive.list_pdfs.return_value = list(reversed(files))
                map2 = {
                    it["pdf_data_id"]: it["custom_id"]
                    for it in batch_main.reconstruct_items_from_drive(profile)
                }
        self.assertEqual(map1, map2)


class TestResolveItemsForStep4(unittest.TestCase):
    """``_resolve_items_for_step4``: batch_prep.json 優先 → Drive 再走査。"""

    @patch("src.batch_main.drive_client")
    def test_prefers_batch_prep_when_present(self, mock_drive):
        from pathlib import Path as _P
        import tempfile as _tf
        profile = _make_profile()
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                (_P(tmp) / "batch_prep.json").write_text(json.dumps([
                    {"custom_id": "item_0001", "pdf_data_id": "x",
                     "pdf_file_name": "001-01-1.pdf", "pdf_text": "t"},
                ]))
                items = batch_main._resolve_items_for_step4(profile)
        self.assertEqual(len(items), 1)
        # 旧 positional custom_id のバッチも disk からそのまま復元できる
        self.assertEqual(items[0]["custom_id"], "item_0001")
        mock_drive.list_pdfs.assert_not_called()

    @patch("src.batch_main.drive_client")
    def test_falls_back_to_drive_when_prep_absent(self, mock_drive):
        from pathlib import Path as _P
        import tempfile as _tf
        mock_drive.list_pdfs.return_value = [
            {"id": "driveA", "name": "001-01-1事例.pdf"},
        ]
        profile = _make_profile(input_folder_id="in_zzz")
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                items = batch_main._resolve_items_for_step4(profile)
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["custom_id"], batch_main._custom_id_for_file("driveA"),
        )
        mock_drive.list_pdfs.assert_called_once_with(folder_id="in_zzz")

    @patch("src.batch_main.drive_client")
    def test_empty_prep_falls_back_to_drive(self, mock_drive):
        """``batch_prep.json`` が空配列なら Drive 再走査にフォールバックする。"""
        from pathlib import Path as _P
        import tempfile as _tf
        mock_drive.list_pdfs.return_value = [
            {"id": "driveA", "name": "001-01-1事例.pdf"},
        ]
        profile = _make_profile()
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                (_P(tmp) / "batch_prep.json").write_text("[]")
                items = batch_main._resolve_items_for_step4(profile)
        self.assertEqual(len(items), 1)
        mock_drive.list_pdfs.assert_called_once()


class TestStep4SilentZeroGuard(unittest.TestCase):
    """results があるのに items 0 件なら loud に停止（無言の成功 0 件を防止、CB-4）。"""

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_raises_when_results_present_but_items_unresolvable(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        from pathlib import Path as _P
        import tempfile as _tf
        # batch_prep.json も無く Drive 再走査も 0 件 → items を解決できない
        mock_drive.list_pdfs.return_value = []
        profile = _make_profile()
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                with self.assertRaises(RuntimeError):
                    batch_main.step4_generate_pdfs(
                        profile, results=_make_batch_results(1), items=None,
                    )
        # 出力一覧シートへは 1 行も書かない（無言の 0 件を残さない）
        mock_sheets.append_output_record.assert_not_called()


class TestRunResultsRecoveryEndToEnd(unittest.TestCase):
    """``run(step="results", batch_id=X)``：結果取得 → Drive 再走査で items 再構築
    → step4 完走（回収バグ＝「結果は取れるが出力 0 件」の回帰防止）。"""

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    @patch("src.batch_main.ensure_fonts")
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.comment_generator")
    def test_recovery_rescans_drive_and_completes_step4(
        self, mock_gen, mock_drive, mock_sheets, mock_creator, mock_merger,
        mock_fonts,
    ):
        from pathlib import Path as _P
        import tempfile as _tf
        # Drive 再走査で 1 件のメイン PDF が見つかる
        mock_drive.list_pdfs.return_value = [
            {"id": "driveA", "name": "001-01-1事例.pdf"},
        ]
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        # 完了済みバッチ。結果は file id 由来の custom_id で返る（投入時と同じ）。
        cid = batch_main._custom_id_for_file("driveA")
        mock_gen.get_batch_status.return_value = {
            "id": "msgbatch_done", "status": "ended",
            "request_counts": {"processing": 0, "succeeded": 1,
                               "errored": 0, "canceled": 0, "expired": 0},
        }
        mock_gen.get_batch_results.return_value = ({cid: {
            "clinic_name": "山田歯科", "person_name": "田中太郎",
            "sample_title": "事例", "comment": "コメント本文",
        }}, [])
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)), \
                 patch.object(batch_main.discover, "resolve_run_config",
                              return_value=_make_profile()):
                batch_main.run(batch_mode=True, step="results",
                               batch_id="msgbatch_done")
        # step4 に到達し出力一覧へ追記された＝回収完走（旧コードはここに来ない）
        mock_sheets.append_output_record.assert_called_once()
        kw = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(kw["management_number"], "001-01-1")
        # Drive 再走査が profile の入力フォルダで行われた
        mock_drive.list_pdfs.assert_called_with(folder_id="input_folder_xxx")

    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.comment_generator")
    def test_discrete_results_without_batch_id_does_not_run_step4(
        self, mock_gen, mock_step4,
    ):
        """``--step results`` を batch_id なし（disk から補完）で呼ぶ discrete 運用
        では step4 を走らせない。回収（batch_id 明示）との切り分けの回帰防止。
        長時間ポーリング直後に PDF 生成を始めて GHA 6h を超える事故を防ぐ意図。
        """
        from pathlib import Path as _P
        import tempfile as _tf
        mock_gen.get_batch_status.return_value = {
            "id": "b1", "status": "ended",
            "request_counts": {"processing": 0, "succeeded": 1,
                               "errored": 0, "canceled": 0, "expired": 0},
        }
        mock_gen.get_batch_results.return_value = ({"file-driveA": {
            "clinic_name": "X", "person_name": "Y",
            "sample_title": "Z", "comment": "C" * 30,
        }}, [])
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)), \
                 patch.object(batch_main.discover, "resolve_run_config",
                              return_value=_make_profile()):
                (_P(tmp) / "batch_id.txt").write_text("b1")
                batch_main.run(batch_mode=True, step="results", batch_id=None)
        # 結果取得はするが step4 は走らない（discrete）
        mock_gen.get_batch_status.assert_called_once_with("b1")
        mock_step4.assert_not_called()


class TestBatchHardFailOnEmptyMasterInTargetFolderMode(unittest.TestCase):
    """target_folder モードの参加者マスター確認。

    主な確認は ``discover.resolve_context`` の事前チェック（読み取りのみ・最初の
    書き込みより前。``--step submit`` / 未回収バッチの回収も同じ経路）。Step1 は
    マスターを読まない。Step4 は実行中に削除 / 空にされたケースの保険として
    ``MasterSheetEmptyError`` を送出する（タブの自動作成・中止マーカーはしない）。
    """

    def _strict_cfg(self) -> "batch_main.RunConfig":
        return batch_main.RunConfig(
            display_name="自動検出: 新人育成塾",
            input_folder_id="auto_in",
            output_folder_id="auto_out",
            output_sheet_name="新人育成塾",
            master_sheet_name="参加者マスター(新人育成塾)",
            master_sheet_strict=True,
            input_folder_name="新人育成塾",
        )

    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    def test_step1_does_not_read_master_or_write_marker(self, mock_sheets, mock_drive):
        """Step1 は事前チェック済みのマスターを読み直さない（空タブも作らない）。"""
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.list_pdfs.return_value = []

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            batch_main.step1_prepare(self._strict_cfg(), test_count=0)

        mock_sheets.read_master_records.assert_not_called()
        mock_sheets.append_completion_marker.assert_not_called()

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_strict_reads_master_without_creating_tab(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        from src.sheets_client import MasterRecord
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = [
            MasterRecord(
                management_number="256-04", clinic_name="三浦歯科医院",
                participant_name="白川 蓮", venue="", email="",
            ),
        ]

        batch_main.step4_generate_pdfs(
            self._strict_cfg(),
            results=_make_batch_results(1),
            items=_make_batch_items(["256-04-03【B3】読書_感想.pdf"]),
        )

        mock_sheets.read_master_records.assert_called_once_with(
            sheet_name="参加者マスター(新人育成塾)", create_if_missing=False,
        )
        mock_sheets.append_output_record.assert_called_once()

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_step4_master_emptied_mid_run_raises_without_marker(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        from src.run_common import MasterSheetEmptyError
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.read_master_records.return_value = []

        with self.assertRaises(MasterSheetEmptyError):
            batch_main.step4_generate_pdfs(
                self._strict_cfg(),
                results=_make_batch_results(1),
                items=_make_batch_items(["256-04-03【B3】読書_感想.pdf"]),
            )

        mock_drive.download_pdf.assert_not_called()
        mock_sheets.append_output_record.assert_not_called()
        mock_sheets.append_completion_marker.assert_not_called()

    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    def test_step1_runs_normally_when_master_has_records(
        self, mock_sheets, mock_drive,
    ):
        """Step1: マスターに行があれば従来通り進行する（HARD FAIL しない）。"""
        from src.sheets_client import MasterRecord

        cfg = batch_main.RunConfig(
            display_name="自動検出: 新人育成塾",
            input_folder_id="auto_in",
            output_folder_id="auto_out",
            output_sheet_name="新人育成塾",
            master_sheet_name="参加者マスター(新人育成塾)",
            master_sheet_strict=True,
        )
        mock_sheets.read_master_records.return_value = [
            MasterRecord(
                management_number="001-01",
                clinic_name="標準医院名",
                participant_name="田中太郎",
                venue="",
                email="t@example.com",
            ),
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_drive.list_pdfs.return_value = []

        # 例外は出ない（list_pdfs まで進む）
        batch_main.step1_prepare(cfg, test_count=0)
        mock_drive.list_pdfs.assert_called_once_with(folder_id="auto_in")

    def test_step1_profile_mode_does_not_halt_on_empty_master(self):
        """プロファイルモード（strict=False）はマスター空でも HARD FAIL しない。"""
        with patch("src.batch_main.drive_client") as mock_drive, \
             patch("src.batch_main.sheets_client") as mock_sheets, \
             tempfile.TemporaryDirectory() as tmp, \
             patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            mock_sheets.read_master_records.return_value = []
            mock_sheets.get_processed_management_numbers.return_value = set()
            mock_drive.list_pdfs.return_value = []

            profile = _make_profile()  # ProfileConfig は strict 概念を持たない
            # 例外は出ない
            batch_main.step1_prepare(profile, test_count=0)
            mock_drive.list_pdfs.assert_called_once()


class TestRunCommonRequireNonEmptyMaster(unittest.TestCase):
    """``run_common.require_non_empty_master`` の単体挙動。"""

    def test_strict_false_is_noop(self):
        from src.run_common import require_non_empty_master
        import logging
        # 空 + strict=False → 何も起きない
        require_non_empty_master([], "any", False, logging.getLogger("test"))

    def test_strict_true_with_records_is_noop(self):
        from src.run_common import require_non_empty_master
        import logging
        # 行あり + strict=True → 何も起きない
        require_non_empty_master(
            ["dummy"], "any", True, logging.getLogger("test"),
        )

    def test_strict_true_with_empty_raises(self):
        from src.errors import OperatorError
        from src.run_common import (
            MasterSheetEmptyError, require_non_empty_master,
        )
        import logging
        with self.assertRaises(MasterSheetEmptyError) as cm:
            require_non_empty_master(
                [], "参加者マスター(新人育成塾)", True,
                logging.getLogger("test"),
            )
        # 運用者向けの停止（main() が Traceback なしで理由を表示する）
        self.assertIsInstance(cm.exception, OperatorError)
        self.assertIsInstance(cm.exception, RuntimeError)
        message = str(cm.exception)
        self.assertIn("「参加者マスター(新人育成塾)」を読み込めません", message)
        self.assertIn("同じ target_folder で再実行", message)
        self.assertNotIn("= 入力フォルダ名", message)


class TestZeroNewItemsGracefulExit(unittest.TestCase):
    """新規 0 件（増分運用の定常状態）で step=all が正常終了する。

    従来は results ブロックが存在しない ``logs/batch_id.txt`` を読もうとして
    FileNotFoundError → 赤ランになっていた（定常ケースがクラッシュする欠陥）。
    """

    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_zero_items_skips_results_and_exits_cleanly(
        self, mock_resolve, mock_sheets, mock_step1, mock_step2, mock_step3,
    ):
        mock_resolve.return_value = _make_profile()
        mock_sheets.get_open_batch_ids.return_value = []
        mock_step1.return_value = []  # 新規 0 件

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)), \
                patch.object(batch_main, "step4_generate_pdfs") as mock_step4:
            # step1 が保存した添付資料の予約も 0 件
            (Path(tmp) / "batch_attachments.json").write_text("[]")
            batch_main.run(batch_mode=True, step="all")  # 例外なく戻る

        mock_step2.assert_not_called()
        mock_step3.assert_not_called()
        mock_step4.assert_not_called()

    @patch("src.batch_main.gmail_client")
    @patch("src.batch_main.ensure_fonts")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_zero_new_mains_still_copies_queued_attachment(
        self, mock_resolve, mock_sheets, mock_step1, mock_step2, mock_step3,
        mock_drive, mock_fonts, mock_gmail,
    ):
        """新規メイン 0 件でも、step1 が予約した添付資料はコピーしてから終了する。

        メイン 256-16-0 は前回までに処理済みで、添付資料 256-16-1 だけが後から
        入力フォルダに追加されたケース（以前は予約が黙って捨てられていた）。
        """
        mock_resolve.return_value = _make_profile()
        mock_sheets.get_open_batch_ids.return_value = []
        mock_step1.return_value = []  # 新規メイン 0 件
        _install_step4_mocks(mock_drive, MagicMock(), mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = {"256-16-0"}
        mock_sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={"256-16-0": ("A歯科", "甲 太郎")}, legacy={},
        )

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            (Path(tmp) / "batch_attachments.json").write_text(json.dumps([
                {
                    "file_id": "id_att",
                    "file_name": "256-16-1【添付資料】補足データ.pdf",
                    "management_number": "256-16-1",
                }
            ]))
            batch_main.run(batch_mode=True, step="all")

        mock_step2.assert_not_called()
        mock_step3.assert_not_called()
        upload = mock_drive.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload["file_name"], "256-16-1【添付資料】補足データ.pdf")
        self.assertEqual(
            (upload["clinic_number"], upload["clinic_name"], upload["person_name"]),
            ("256", "A歯科", "甲 太郎"),
        )
        row = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(row["management_number"], "256-16-1")
        marker = mock_sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / 未取得 0件")

    @patch("src.batch_main.discover.resolve_run_config")
    def test_step_results_without_batch_id_file_gives_clear_error(
        self, mock_resolve,
    ):
        """batch_id.txt 不在の ``--step results`` は案内付きのエラーになる。"""
        from pathlib import Path as _P
        import tempfile as _tf
        mock_resolve.return_value = _make_profile()
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                with self.assertRaises(FileNotFoundError) as ctx:
                    batch_main.run(batch_mode=True, step="results")
        self.assertIn("--batch-id", str(ctx.exception))


class TestBatchResumeOpenBatches(unittest.TestCase):
    """未回収バッチの自動レジューム（二重課金防止）。

    GHA ジョブが step3/step4 の途中で kill された後の ``step=all`` 再実行は、
    ephemeral ランナーに ``batch_id.txt`` が無いため従来は全件を再投入していた
    （投入済みバッチの分が丸ごと二重課金）。``_バッチ管理`` タブから未回収
    バッチを検知して回収から再開する。
    """

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_open_batches_are_collected_then_marked_done(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_a", "msgbatch_b"]
        mock_step3.side_effect = [
            {"file-1": {"comment": "A"}},
            {"file-2": {"comment": "B"}},
        ]
        profile = _make_profile()

        batch_main._resume_open_batches(profile, poll_max_seconds=600)

        self.assertEqual(mock_step3.call_count, 2)
        # 両バッチの結果がマージされて step4 に渡る
        merged = mock_step4.call_args.args[1]
        self.assertEqual(set(merged.keys()), {"file-1", "file-2"})
        mock_mark.assert_called_once_with(
            "出力一覧", ["msgbatch_a", "msgbatch_b"],
        )

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_no_open_batches_is_noop(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        mock_sheets.get_open_batch_ids.return_value = []
        batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        mock_step3.assert_not_called()
        mock_step4.assert_not_called()
        mock_mark.assert_not_called()

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_state_read_failure_stops_the_run(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        """``_バッチ管理`` の読み取り失敗で「未回収なし」とみなして続けない
        （続けると step1 が未回収バッチの item を再投入し、二重課金になり得る）。"""
        mock_sheets.get_open_batch_ids.side_effect = RuntimeError("Sheets down")
        with self.assertRaises(RuntimeError):
            batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        mock_step3.assert_not_called()
        mock_step4.assert_not_called()

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_expired_batch_recorded_and_skipped(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        """29 日保持期限切れ（NotFound）のバッチは『期限切れ』として記録し、
        永久にレジュームを塞がない。"""
        import anthropic as _anthropic
        import httpx as _httpx
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_gone"]
        mock_sheets.get_batch_submitted_at.return_value = (
            datetime.now() - timedelta(days=30)
        )
        mock_sheets.BATCH_STATE_EXPIRED = "期限切れ(結果喪失)"
        request = _httpx.Request("GET", "https://api.anthropic.com")
        response = _httpx.Response(404, request=request)
        mock_step3.side_effect = _anthropic.NotFoundError(
            "not found", response=response, body=None,
        )
        profile = _make_profile()

        batch_main._resume_open_batches(profile, poll_max_seconds=600)

        mock_sheets.append_batch_record.assert_called_once_with(
            "出力一覧", "msgbatch_gone", "期限切れ(結果喪失)",
        )
        mock_step4.assert_not_called()
        # 期限切れは consumed に入らない（done 記録しない）
        mock_mark.assert_called_once_with("出力一覧", [])

    @patch("src.batch_main._resume_open_batches")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_run_step_all_calls_resume_before_step1(
        self, mock_resolve, mock_step1, mock_resume,
    ):
        mock_resolve.return_value = _make_profile()
        mock_step1.return_value = []
        parent = MagicMock()
        parent.attach_mock(mock_resume, "resume")
        parent.attach_mock(mock_step1, "step1")

        batch_main.run(batch_mode=True, step="all")

        call_names = [c[0] for c in parent.mock_calls]
        self.assertLess(
            call_names.index("resume"), call_names.index("step1"),
        )


class TestChunkedBatchSubmission(unittest.TestCase):
    """チャンク分割送信（256MB 上限対策）と複数バッチ ID の取り回し。"""

    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.comment_generator")
    def test_multiple_chunks_submit_multiple_batches(
        self, mock_gen, mock_sheets,
    ):
        from pathlib import Path as _P
        import tempfile as _tf
        items = _make_batch_items(["001-01-1a.pdf", "002-02-2b.pdf"])
        mock_gen.plan_batch_chunks.return_value = [[items[0]], [items[1]]]
        mock_gen.submit_batch.side_effect = ["msgbatch_1", "msgbatch_2"]
        mock_sheets.BATCH_STATE_SUBMITTED = "投入済み"

        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                batch_ids = batch_main.step2_submit_batch(
                    items, state_target="出力一覧",
                )
                persisted = (_P(tmp) / "batch_id.txt").read_text()

        self.assertEqual(batch_ids, ["msgbatch_1", "msgbatch_2"])
        self.assertEqual(mock_gen.submit_batch.call_count, 2)
        # 1 行 1 ID で永続化
        self.assertEqual(persisted.split(), ["msgbatch_1", "msgbatch_2"])
        # 投入済み記録が両バッチ分
        self.assertEqual(mock_sheets.append_batch_record.call_count, 2)

    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.comment_generator")
    def test_state_record_failure_does_not_block_submission(
        self, mock_gen, mock_sheets,
    ):
        """Sheets への状態記録失敗はランを止めない（fail-soft）。"""
        from pathlib import Path as _P
        import tempfile as _tf
        items = _make_batch_items(["001-01-1a.pdf"])
        mock_gen.plan_batch_chunks.return_value = [items]
        mock_gen.submit_batch.return_value = "msgbatch_1"
        mock_sheets.append_batch_record.side_effect = RuntimeError("quota")
        mock_sheets.BATCH_STATE_SUBMITTED = "投入済み"

        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                batch_ids = batch_main.step2_submit_batch(
                    items, state_target="出力一覧",
                )
        self.assertEqual(batch_ids, ["msgbatch_1"])

    def test_load_batch_ids_multi_line(self):
        from pathlib import Path as _P
        import tempfile as _tf
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                (_P(tmp) / "batch_id.txt").write_text(
                    "msgbatch_1\nmsgbatch_2\n\n"
                )
                self.assertEqual(
                    batch_main._load_batch_ids_from_disk(),
                    ["msgbatch_1", "msgbatch_2"],
                )

    def test_load_batch_ids_legacy_single_line(self):
        """旧形式（改行なし単一 ID）も読める（後方互換）。"""
        from pathlib import Path as _P
        import tempfile as _tf
        with _tf.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", _P(tmp)):
                (_P(tmp) / "batch_id.txt").write_text("msgbatch_legacy")
                self.assertEqual(
                    batch_main._load_batch_ids_from_disk(), ["msgbatch_legacy"],
                )

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_recovery_accepts_comma_separated_batch_ids(
        self, mock_resolve, mock_step3, mock_step4, mock_mark,
    ):
        """``--step results --batch-id id1,id2`` で複数バッチを回収できる。"""
        mock_resolve.return_value = _make_profile()
        mock_step3.side_effect = [
            {"file-1": {"comment": "A"}},
            {"file-2": {"comment": "B"}},
        ]

        batch_main.run(
            batch_mode=True, step="results",
            batch_id="msgbatch_1, msgbatch_2",
        )

        self.assertEqual(mock_step3.call_count, 2)
        called_ids = [c.args[0] for c in mock_step3.call_args_list]
        self.assertEqual(called_ids, ["msgbatch_1", "msgbatch_2"])
        # 回収（is_recovery）なので step4 まで完走し、done 記録される
        mock_step4.assert_called_once()
        mock_mark.assert_called_once_with(
            "出力一覧", ["msgbatch_1", "msgbatch_2"],
        )


class TestStep4CaseMapForProcessedMains(unittest.TestCase):
    """CB-3 スキップでも case_map を構築し、添付資料を恒久ロストさせない。

    前回ランが「メイン記録後・添付コピー前」でクラッシュ → 再実行のとき、
    メインは処理済みスキップだが、添付資料はメインと同じ出力先へコピー
    されなければならない。
    """

    def setUp(self):
        from src.config import LOGS_DIR
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self._att_file = LOGS_DIR / "batch_attachments.json"
        self._att_backup = (
            self._att_file.read_text() if self._att_file.exists() else None
        )

    def tearDown(self):
        if self._att_backup is None:
            self._att_file.unlink(missing_ok=True)
        else:
            self._att_file.write_text(self._att_backup)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_attachment_of_skipped_main_still_copied(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        import json as _json
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        items = _make_batch_items(["001-01-0実践事例.pdf"])
        results = _make_batch_results(1)
        # メインは前回ラン処理済み（CB-3 スキップ対象）
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}
        self._att_file.write_text(_json.dumps([
            {
                "file_id": "id_att",
                "file_name": "001-01-1【添付資料】補足.pdf",
                "management_number": "001-01-1",
            }
        ]))

        batch_main.step4_generate_pdfs(_make_profile(), results, items=items)

        # メインは再アップロードされず、添付資料 1 件だけコピーされる
        upload_names = [
            c.kwargs["file_name"]
            for c in mock_drive.upload_pdf_to_clinic_person.call_args_list
        ]
        self.assertEqual(upload_names, ["001-01-1【添付資料】補足.pdf"])


class TestBatchManagementNumberRoutingE2E(unittest.TestCase):
    """本番のファイル名の形での Batch モード e2e（管理番号の全桁読み + 添付資料の振り分け）。"""

    MAIN_A = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    MAIN_TEAM = "256-04-11-0【B3】チーム実践_接遇改善.pdf"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.logs_dir = Path(self._tmp.name)
        patches = [
            patch.object(batch_main, "LOGS_DIR", self.logs_dir),
            patch("src.batch_main.ensure_fonts"),
            patch("src.batch_main.pdf_merger"),
            patch("src.batch_main.pdf_creator"),
            patch("src.batch_main.gmail_client"),
            patch("src.batch_main.drive_client"),
            patch("src.batch_main.sheets_client"),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.merger, self.drive, self.sheets = mocks[2], mocks[5], mocks[6]
        _install_step4_mocks(self.drive, self.merger, self.sheets)
        self.sheets.get_processed_management_numbers.return_value = set()
        # チーム事例の配布先はマスター未登録（報告者のフォルダのみ）
        self.sheets.lookup_participant_by_management_number.return_value = None

    def _queue_attachments(self, records: list[dict]) -> None:
        (self.logs_dir / "batch_attachments.json").write_text(json.dumps(records))

    @staticmethod
    def _results(*people: tuple[str, str]) -> dict[str, dict[str, str]]:
        return {
            f"item_{i:04d}": {
                "clinic_name": clinic, "person_name": person,
                "sample_title": "事例タイトル", "comment": "コメント本文",
            }
            for i, (clinic, person) in enumerate(people, start=1)
        }

    def _attachment_uploads(self) -> dict[str, tuple[str, str, str]]:
        return {
            c.kwargs["file_name"]: (
                c.kwargs["clinic_number"], c.kwargs["clinic_name"], c.kwargs["person_name"],
            )
            for c in self.drive.upload_pdf_to_clinic_person.call_args_list
            if "【添付資料】" in c.kwargs["file_name"]
        }

    def test_attachments_land_with_their_own_x0_mains(self):
        """256-16-1 / 256-16-2 は 256-16-0 の、256-04-11-1 は 256-04-11-0 のフォルダへ。"""
        self._queue_attachments([
            {"file_id": "a1", "file_name": "256-16-1【添付資料】補足データ.pdf",
             "management_number": "256-16-1"},
            {"file_id": "a2", "file_name": "256-16-2【添付資料】写真.pdf",
             "management_number": "256-16-2"},
            {"file_id": "a3", "file_name": "256-04-11-1【添付資料】議事録.pdf",
             "management_number": "256-04-11-1"},
        ])

        batch_main.step4_generate_pdfs(
            _make_profile(),
            results=self._results(("A歯科", "甲 太郎"), ("B歯科", "乙 花子")),
            items=_make_batch_items([self.MAIN_A, self.MAIN_TEAM]),
        )

        self.assertEqual(self._attachment_uploads(), {
            "256-16-1【添付資料】補足データ.pdf": ("256", "A歯科", "甲 太郎"),
            "256-16-2【添付資料】写真.pdf": ("256", "A歯科", "甲 太郎"),
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })
        rows = [
            (c.kwargs["management_number"], c.kwargs["source_file_name"])
            for c in self.sheets.append_output_record.call_args_list
        ]
        self.assertEqual(rows, [
            ("256-16-0", self.MAIN_A),
            ("256-04-11-0", self.MAIN_TEAM),
            ("256-16-1", "256-16-1【添付資料】補足データ.pdf"),
            ("256-16-2", "256-16-2【添付資料】写真.pdf"),
            ("256-04-11-1", "256-04-11-1【添付資料】議事録.pdf"),
        ])
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 5件 / エラー 0件 / 未取得 0件")

    def test_number_stored_by_old_version_is_recomputed_from_file_name(self):
        """旧バージョンが保存した切り詰めた管理番号（256-04-1）は使わず、ファイル名から求め直す。"""
        self._queue_attachments([
            {"file_id": "a3", "file_name": "256-04-11-1【添付資料】議事録.pdf",
             "management_number": "256-04-1"},
        ])

        batch_main.step4_generate_pdfs(
            _make_profile(),
            results=self._results(("B歯科", "乙 花子")),
            items=_make_batch_items([self.MAIN_TEAM]),
        )

        self.assertEqual(self._attachment_uploads(), {
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })
        att_row = self.sheets.append_output_record.call_args_list[-1].kwargs
        self.assertEqual(att_row["management_number"], "256-04-11-1")

    def test_history_main_via_output_sheet(self):
        """メインが過去の実行で処理済みなら、出力一覧の記録（医院名・個人名）へコピー。"""
        self._queue_attachments([
            {"file_id": "a1", "file_name": "256-16-1【添付資料】補足データ.pdf",
             "management_number": "256-16-1"},
        ])
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={"256-16-0": ("記録歯科", "甲 太郎")}, legacy={},
        )

        batch_main.step4_generate_pdfs(_make_profile(), results={}, items=[])

        self.sheets.get_recorded_main_destinations.assert_called_once_with(
            sheet_name="出力一覧",
        )
        self.assertEqual(self._attachment_uploads(), {
            "256-16-1【添付資料】補足データ.pdf": ("256", "記録歯科", "甲 太郎"),
        })
        upload = self.drive.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertFalse(upload["clinic_name_authoritative"])

    def test_step4_legacy_rows_count_as_processed(self):
        """修正前のタブ（A=256-04-0 / 256-04-1、G 空）への回収・再実行。

        結果がある 256-04-11-0 は CB-3 で再アップロードせず（添付資料の出力先には
        登録）、結果が無い 256-04-03 は「未取得」ではなく処理済みスキップに数える。
        """
        self.sheets.get_processed_management_numbers.return_value = {
            "256-04-0", "256-04-1",
        }
        self.sheets.get_legacy_management_numbers.return_value = {
            "256-04-0", "256-04-1",
        }
        self._queue_attachments([
            {"file_id": "a3", "file_name": "256-04-11-1【添付資料】議事録.pdf",
             "management_number": "256-04-1"},
        ])
        items = _make_batch_items([self.MAIN_TEAM, "256-04-03【B3】読書_感想.pdf"])

        batch_main.step4_generate_pdfs(
            _make_profile(), results=self._results(("B歯科", "乙 花子")), items=items,
        )

        # メインは再アップロードされず、添付資料だけがメインの出力先へ
        self.assertEqual(
            [c.kwargs["file_name"]
             for c in self.drive.upload_pdf_to_clinic_person.call_args_list],
            ["256-04-11-1【添付資料】議事録.pdf"],
        )
        self.assertEqual(self._attachment_uploads(), {
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / 未取得 0件")

    def test_pre_fix_rows_used_only_when_trusted(self):
        """修正前の形式の行は、レコードの ``pre_fix_row_trust`` が ``trusted`` のときだけ使う。

        - 256-16-1: trusted、A=256-16-0 の修正前の行 → その出力先へ
        - 260-01-1（run 139 の形）: メイン 260-01-0 は入力に無い。A=260-01-0 の行は
          宿題 260-01-01 の行 → 送らず添付保留（NOT_FOUND）
        - 256-17-1: 旧バージョンのレコード（キー無し）→ 信用しない側に倒して添付保留
          （NOT_FOUND）
        """
        self._queue_attachments([
            {"file_id": "a1", "file_name": "256-16-1【添付資料】補足データ.pdf",
             "management_number": "256-16-1", "pre_fix_row_trust": "trusted"},
            {"file_id": "a2", "file_name": "260-01-1【添付資料】実践事例①_結果.pdf",
             "management_number": "260-01-1",
             "pre_fix_row_trust": "main_not_in_input"},
            {"file_id": "a3", "file_name": "256-17-1【添付資料】補足データ.pdf",
             "management_number": "256-17-1"},
        ])
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={},
            legacy={
                "256-16-0": ("記録歯科", "甲 太郎"),
                "260-01-0": ("A歯科", "宿題の人"),
                "256-17-0": ("B歯科", "乙 花子"),
            },
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=[])

        self.assertEqual(self._attachment_uploads(), {
            "256-16-1【添付資料】補足データ.pdf": ("256", "記録歯科", "甲 太郎"),
        })
        pending = [
            r.getMessage() for r in log_ctx.records
            if r.getMessage().startswith("添付資料を保留")
        ]
        self.assertEqual(len(pending), 2)
        self.assertTrue(all("にまだありません。" in m for m in pending))
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / 未取得 0件 / 添付保留 2件")

    def test_team_attachment_routes_to_pre_fix_row_of_its_team_main(self):
        """チーム実践 256-04-11-0 は修正前に A=256-04-1 で記録 → 256-04-11-1 はその行へ。"""
        self._queue_attachments([
            {"file_id": "a3", "file_name": "256-04-11-1【添付資料】議事録.pdf",
             "management_number": "256-04-11-1", "pre_fix_row_trust": "trusted"},
        ])
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={}, legacy={"256-04-1": ("B歯科", "乙 花子")},
        )

        batch_main.step4_generate_pdfs(_make_profile(), results={}, items=[])

        self.assertEqual(self._attachment_uploads(), {
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })

    def _ambiguous_message(self, main_mgmt, legacy_key, file_name):
        return (
            f"添付資料を保留（エラーではありません）: メイン実践事例（管理番号 {main_mgmt}）は"
            f"出力一覧「出力一覧」の修正前の形式の行（管理番号 {legacy_key}）で処理済み扱いに"
            "なっていて、出力先の個人フォルダを 1 つに決められません。正しい個人フォルダへ手動で"
            "コピーするか、README「増分処理（重複検知）」の手順でメインを再処理すると"
            f"自動でコピーされます: {file_name}"
        )

    def test_sibling_row_is_not_used_when_main_shares_its_short_number(self):
        """宿題 145-01-07 の修正前の行（A=145-01-0、1 行だけ）があり、Step1 は入力に
        145-01-0 と 145-01-07 の両方を見た（main_shares_number）→ 送らず添付保留（AMBIGUOUS）。"""
        self._queue_attachments([
            {"file_id": "a1", "file_name": "145-01-1【添付資料】補足データ.pdf",
             "management_number": "145-01-1", "pre_fix_row_trust": "main_shares_number"},
        ])
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={}, legacy={"145-01-0": ("A歯科", "宿題の人")},
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=[])

        self.drive.upload_pdf_to_clinic_person.assert_not_called()
        self.assertIn(
            self._ambiguous_message("145-01-0", "145-01-0", "145-01-1【添付資料】補足データ.pdf"),
            [r.getMessage() for r in log_ctx.records],
        )
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / 未取得 0件 / 添付保留 1件")

    def test_pre_fix_rows_that_disagree_leave_attachment_pending(self):
        """trusted でも、A=145-01-0 の修正前の行どうしが食い違えば添付保留（AMBIGUOUS）。"""
        self._queue_attachments([
            {"file_id": "a1", "file_name": "145-01-1【添付資料】補足データ.pdf",
             "management_number": "145-01-1", "pre_fix_row_trust": "trusted"},
        ])
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={}, legacy={"145-01-0": None},
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=[])

        self.drive.upload_pdf_to_clinic_person.assert_not_called()
        self.assertIn(
            self._ambiguous_message("145-01-0", "145-01-0", "145-01-1【添付資料】補足データ.pdf"),
            [r.getMessage() for r in log_ctx.records],
        )
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / 未取得 0件 / 添付保留 1件")

    def test_google_auth_error_during_attachment_copy_stops_step4(self):
        """添付資料コピー中の Google 認証切れは 1 件ずつのエラーにせず Step4 を止める。"""
        from google.auth.exceptions import RefreshError as _RefreshError

        self._queue_attachments([
            {"file_id": "a1", "file_name": "256-16-1【添付資料】補足データ.pdf",
             "management_number": "256-16-1"},
            {"file_id": "a2", "file_name": "256-16-2【添付資料】写真.pdf",
             "management_number": "256-16-2"},
        ])
        self.drive.download_pdf.side_effect = [
            b"%PDF-1.4 fake", _RefreshError("invalid_grant"),
        ]

        with self.assertRaises(PermanentRunFailureError) as ctx:
            batch_main.step4_generate_pdfs(
                _make_profile(),
                results=self._results(("A歯科", "甲 太郎")),
                items=_make_batch_items([self.MAIN_A]),
            )

        # Google トークンの案内を出せるよう、元の RefreshError を原因に持つ
        self.assertIsInstance(ctx.exception.__cause__, _RefreshError)
        self.assertEqual(self.drive.download_pdf.call_count, 2)
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertTrue(marker.startswith("中止（残高/認証/権限エラー）"), marker)


class TestStep1LegacyProcessedRows(unittest.TestCase):
    """step1: 修正前のタブへの再実行で、旧形式の行に記録済みの PDF を再投入しない。"""

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_legacy_recorded_files_are_not_resubmitted(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "256-04-03【B3】読書_感想.pdf"},
            {"id": "id_2", "name": "256-04-08【B3】読書_感想.pdf"},
            {"id": "id_3", "name": "256-16-0【B3】実践事例_医院の取り組み.pdf"},
            {"id": "id_4", "name": "256-05-03【B3】読書_感想.pdf"},
        ]
        # 修正前の行: 256-04-03 を A=256-04-0（G 空）で記録。256-16-0 は完全一致
        mock_sheets.get_processed_management_numbers.return_value = {
            "256-04-0", "256-16-0",
        }
        mock_sheets.get_legacy_management_numbers.return_value = {"256-04-0"}
        mock_sheets.get_recorded_attachment_names.return_value = set()
        _install_step1_mocks(mock_drive, mock_reader)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            items = batch_main.step1_prepare(_make_profile(), test_count=0)

        self.assertEqual(
            [it["pdf_file_name"] for it in items], ["256-05-03【B3】読書_感想.pdf"],
        )
        mock_drive.download_pdf.assert_called_once_with("id_4")


class TestStep1FailFast(unittest.TestCase):
    """step1 の系統的失敗の fail-fast。"""

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_refresh_error_aborts_immediately(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """Google 認証の恒久失敗（RefreshError）は per-item で握りつぶさず
        即停止する（1000 件ぶんの無駄な失敗ループを防ぐ）。"""
        from google.auth.exceptions import RefreshError as _RefreshError
        mock_drive.list_pdfs.return_value = [
            {"id": f"id_{i}", "name": f"00{i}-01-0実践事例.pdf"}
            for i in range(1, 4)
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.side_effect = _RefreshError("token expired")

        with self.assertRaises(_RefreshError):
            batch_main.step1_prepare(_make_profile(), test_count=0)

        # 1 件目で停止し、2 件目以降をダウンロードしに行かない
        self.assertEqual(mock_drive.download_pdf.call_count, 1)

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_all_targets_failed_raises_loudly(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """新規対象があるのに 1 件も準備できないときは緑終了せず停止する。"""
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "001-01-0実践事例.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.side_effect = OSError("network unreachable")

        with self.assertRaises(RuntimeError) as ctx:
            batch_main.step1_prepare(_make_profile(), test_count=0)
        self.assertIn("すべての準備に失敗", str(ctx.exception))


class TestStep4MissingReportAccuracy(unittest.TestCase):
    """回収実行での「コメント未取得」誤報を修正（Phase 23 PR-1a）。

    ``--step results --batch-id`` 回収・自動レジュームは items を
    ``reconstruct_items_from_drive``（Drive 全メイン PDF 再走査）で作るため、
    今回のバッチに含まれない過去処理済み PDF や、そもそも投入されなかった
    PDF が items に混入する。これらを無条件で missing 扱いすると、回収実行の
    完了マーカー「未取得 N件」が実態と乖離する。
    """

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_recovery_scenario_classifies_three_cases_correctly(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        # 001-01-0: 過去ラン処理済み（results に無い・Drive 再走査で混入）
        # 999-99-9: 管理番号抽出不可（Drive 再走査でのみ発生し得る）
        # 003-03-0: 新規・今回のバッチで成功
        items = _make_batch_items([
            "001-01-0旧事例.pdf",
            "noprefixファイル.pdf",
            "003-03-0新規事例.pdf",
        ])
        # _make_batch_items は custom_id=item_0001.. の連番。3件目だけ結果を持つ。
        results = {items[2]["custom_id"]: {
            "clinic_name": "山田歯科", "person_name": "田中太郎",
            "sample_title": "事例タイトル", "comment": "コメント本文",
        }}
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}

        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results, items=items)

        joined = "\n".join(log_ctx.output)
        self.assertNotIn("コメント未取得", joined)
        # メイン処理は 1 件（新規分）だけ upload される
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_true_missing_still_warns(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """投入されたはずなのに結果が無い真の missing は従来通り警告する。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        items = _make_batch_items(["001-01-0新規事例.pdf"])
        mock_sheets.get_processed_management_numbers.return_value = set()

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=items)

        self.assertIn("コメント未取得", "\n".join(log_ctx.output))

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_processed_without_results_skips_silently(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """過去ラン処理済みかつ results 無しは per-item WARNING を出さない。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        items = _make_batch_items(["001-01-0旧事例.pdf"])
        mock_sheets.get_processed_management_numbers.return_value = {"001-01-0"}

        import logging
        logger = logging.getLogger("jissen_comment")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[assignment]
        logger.addHandler(handler)
        try:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=items)
        finally:
            logger.removeHandler(handler)

        warnings = [r for r in records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, [])
        mock_drive.upload_pdf_to_clinic_person.assert_not_called()

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_unsubmitted_no_mgmt_number_skips_without_warning(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """管理番号抽出不可の未投入ファイルは INFO のみで WARNING は出さない。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        items = _make_batch_items(["管理番号なしファイル.pdf"])
        mock_sheets.get_processed_management_numbers.return_value = set()

        import logging
        logger = logging.getLogger("jissen_comment")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[assignment]
        logger.addHandler(handler)
        try:
            batch_main.step4_generate_pdfs(_make_profile(), results={}, items=items)
        finally:
            logger.removeHandler(handler)

        warnings = [r for r in records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, [])


class TestRunPollBudgetSharing(unittest.TestCase):
    """resume フェーズと通常フェーズがポーリング予算を分け合う（Phase 23 PR-1b）。

    従来は両フェーズに ``poll_max_seconds`` を独立に満額渡しており、両方
    走ると合計待機が GHA の 6h ジョブ上限を超えて kill され得た。
    """

    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main._collect_results_for_batches")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main._resume_open_batches")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_collect_receives_reduced_budget_after_resume_consumes_time(
        self, mock_resolve, mock_resume, mock_step1, mock_step2,
        mock_collect, mock_step4,
    ):
        mock_resolve.return_value = _make_profile()
        mock_step1.return_value = _make_batch_items(["001-01-1a.pdf"])
        mock_step2.return_value = ["msgbatch_1"]
        mock_collect.return_value = {}

        # monotonic: run() 冒頭の deadline 計算で 1 回、resume 呼び出し前に
        # _remaining_seconds で 1 回、collect 呼び出し前にもう 1 回。
        # 1 時間経過をシミュレートする。
        clock = {"now": 0.0}

        def _fake_monotonic():
            return clock["now"]

        with patch("src.batch_main.time.monotonic", side_effect=_fake_monotonic):
            def _resume_side_effect(cfg, poll_max_seconds):
                clock["now"] += 3600.0  # resume が 1h 消費

            mock_resume.side_effect = _resume_side_effect
            batch_main.run(
                batch_mode=True, step="all", poll_max_minutes=300,  # 300分=18000秒
            )

        collect_call = mock_collect.call_args
        remaining = collect_call.args[1]
        # 18000 - 3600 = 14400 秒。多少の計算誤差を許容して近似確認。
        self.assertAlmostEqual(remaining, 14400, delta=2)

    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main._collect_results_for_batches")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main._resume_open_batches")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_collect_gets_floor_seconds_when_budget_exhausted(
        self, mock_resolve, mock_resume, mock_step1, mock_step2,
        mock_collect, mock_step4,
    ):
        """resume が予算を使い切っても collect には最低 60 秒が渡る。"""
        mock_resolve.return_value = _make_profile()
        mock_step1.return_value = _make_batch_items(["001-01-1a.pdf"])
        mock_step2.return_value = ["msgbatch_1"]
        mock_collect.return_value = {}

        clock = {"now": 0.0}

        def _fake_monotonic():
            return clock["now"]

        with patch("src.batch_main.time.monotonic", side_effect=_fake_monotonic):
            def _resume_side_effect(cfg, poll_max_seconds):
                clock["now"] += 999999.0  # 予算を大幅に使い切る

            mock_resume.side_effect = _resume_side_effect
            batch_main.run(
                batch_mode=True, step="all", poll_max_minutes=300,
            )

        remaining = mock_collect.call_args.args[1]
        self.assertEqual(remaining, 60)

    def test_remaining_seconds_helper(self):
        with patch("src.batch_main.time.monotonic", return_value=100.0):
            self.assertEqual(batch_main._remaining_seconds(1000.0), 900)
            # deadline 超過時はフロア値
            self.assertEqual(batch_main._remaining_seconds(50.0), 60)


class TestLongRunHardening(unittest.TestCase):
    """長時間・反復動作のハードニング（Phase 23 PR-6）。

    - 一時ディレクトリ掃除の全域化（未ガード区間の例外でもリークしない）
    - disk 由来 JSON（batch_results / batch_attachments）の防御的パース
    - ドラフト OFF 時のディスク逐次解放
    """

    def setUp(self):
        from src.config import LOGS_DIR
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self._att_file = LOGS_DIR / "batch_attachments.json"
        self._att_backup = (
            self._att_file.read_text() if self._att_file.exists() else None
        )

    def tearDown(self):
        if self._att_backup is None:
            self._att_file.unlink(missing_ok=True)
        else:
            self._att_file.write_text(self._att_backup)

    def _make_session_dir(self):
        """mkdtemp を差し替えて掃除の有無を観測できる実ディレクトリを作る。"""
        import tempfile as _tf
        from pathlib import Path as _P
        return _P(_tf.mkdtemp(prefix="test_session_"))

    def _selective_mkdtemp(self, session_dir):
        """session_outputs_dir の mkdtemp だけを差し替える fake を返す。

        step4 はループ内の中間ファイルにも ``tempfile.TemporaryDirectory``
        （内部で mkdtemp を呼ぶ）を使うため、無条件に固定パスを返すと
        TemporaryDirectory の exit がセッションディレクトリを消してしまう。
        prefix で選別し、それ以外は本物に委譲する。
        """
        import tempfile as _tf
        real_mkdtemp = _tf.mkdtemp

        def _fake(*args, **kwargs):
            prefix = kwargs.get("prefix") or (args[2] if len(args) > 2 else None)
            if prefix == "aicomment_batch_outputs_":
                return str(session_dir)
            return real_mkdtemp(*args, **kwargs)

        return _fake

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_corrupt_attachments_json_raises_clear_error_and_cleans_tempdir(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """壊れた batch_attachments.json → 復旧手順つきの運用者向けエラー。
        書き込み・一時ディレクトリ作成より前に検出する（記録の途中で止まらない）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        self._att_file.write_text("{ this is not valid json !!!")

        with patch("src.batch_main.tempfile.mkdtemp") as mock_mkdtemp:
            with self.assertRaises(batch_main.BatchStateError) as ctx:
                batch_main.step4_generate_pdfs(
                    _make_profile(),
                    results=_make_batch_results(1),
                    items=_make_batch_items(["001-01-0事例.pdf"]),
                )

        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertIn("--step prepare", str(ctx.exception))
        mock_mkdtemp.assert_not_called()
        mock_sheets.append_output_record.assert_not_called()

    @patch("src.batch_main._create_grouped_drafts_for_batch")
    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_exception_after_tempdir_creation_still_cleans_tempdir(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
        mock_drafts,
    ):
        """一時ディレクトリ作成後の例外でも、一時ディレクトリは削除される（6a）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_drafts.side_effect = RuntimeError("unexpected")
        session_dir = self._make_session_dir()

        with patch(
            "src.batch_main.tempfile.mkdtemp",
            side_effect=self._selective_mkdtemp(session_dir),
        ):
            with self.assertRaises(RuntimeError):
                batch_main.step4_generate_pdfs(
                    _make_profile(),
                    results=_make_batch_results(1),
                    items=_make_batch_items(["001-01-0事例.pdf"]),
                )

        self.assertFalse(session_dir.exists())

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_success_path_still_cleans_tempdir(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """成功パスの掃除は従来どおり（回帰）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        session_dir = self._make_session_dir()

        with patch(
            "src.batch_main.tempfile.mkdtemp",
            side_effect=self._selective_mkdtemp(session_dir),
        ):
            batch_main.step4_generate_pdfs(
                _make_profile(),
                results=_make_batch_results(1),
                items=_make_batch_items(["001-01-0事例.pdf"]),
            )

        self.assertFalse(session_dir.exists())

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_missing_meta_fields_counted_as_error_not_crash(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """disk 由来の旧形式/手編集 results（フィールド欠落）でも KeyError で
        ラン全体が死なず、per-item エラーとして続行する（6b）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        items = _make_batch_items(["001-01-0欠落.pdf", "002-02-0正常.pdf"])
        results = {
            items[0]["custom_id"]: {"clinic_name": "山田歯科"},  # comment 欠落
            items[1]["custom_id"]: {
                "clinic_name": "山田歯科", "person_name": "田中太郎",
                "sample_title": "事例", "comment": "コメント本文",
            },
        }

        with self.assertLogs("jissen_comment", level="ERROR") as log_ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results, items=items)

        joined = "\n".join(log_ctx.output)
        self.assertIn("comment がありません", joined)
        # 欠落 item はスキップ、正常 item は処理される
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_drafts_off_deletes_outputs_incrementally(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """ENABLE_GMAIL_DRAFTS=False: アップロード成功直後にサブディレクトリが
        消えている（集約下書きフェーズを待たない）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        session_dir = self._make_session_dir()
        observed: dict[str, bool] = {}

        def _drafts_probe(draft_items):
            # 集約下書きフェーズ到達時点で main_* サブディレクトリが残って
            # いないことを観測する
            observed["main_dirs"] = any(
                p.name.startswith("main_") for p in session_dir.iterdir()
            )

        with patch(
            "src.batch_main.tempfile.mkdtemp",
            side_effect=self._selective_mkdtemp(session_dir),
        ), patch(
            "src.batch_main._create_grouped_drafts_for_batch",
            side_effect=_drafts_probe,
        ), patch.object(batch_main.config, "ENABLE_GMAIL_DRAFTS", False):
            batch_main.step4_generate_pdfs(
                _make_profile(),
                results=_make_batch_results(1),
                items=_make_batch_items(["001-01-0事例.pdf"]),
            )

        self.assertFalse(observed["main_dirs"])

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_drafts_on_keeps_outputs_until_draft_creation(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        """ENABLE_GMAIL_DRAFTS=True: 集約下書きフェーズまで出力を保持する
        （現状維持の回帰）。"""
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        session_dir = self._make_session_dir()
        observed: dict[str, bool] = {}

        def _drafts_probe(draft_items):
            observed["main_dirs"] = any(
                p.name.startswith("main_") for p in session_dir.iterdir()
            )

        with patch(
            "src.batch_main.tempfile.mkdtemp",
            side_effect=self._selective_mkdtemp(session_dir),
        ), patch(
            "src.batch_main._create_grouped_drafts_for_batch",
            side_effect=_drafts_probe,
        ), patch.object(batch_main.config, "ENABLE_GMAIL_DRAFTS", True):
            batch_main.step4_generate_pdfs(
                _make_profile(),
                results=_make_batch_results(1),
                items=_make_batch_items(["001-01-0事例.pdf"]),
            )

        self.assertTrue(observed["main_dirs"])


class TestStep1ParallelDownload(unittest.TestCase):
    """step1 ダウンロード並列化（Phase 23 PR-2a）。

    既定 workers=1 は従来の逐次コードパス。workers>1 は ThreadPoolExecutor +
    executor.map（投入順 yield）で、items の順序は targets 順で決定的。
    """

    def _pdf_files(self, n: int) -> list[dict]:
        return [
            {"id": f"id_{i:03d}", "name": f"{i:03d}-01-0事例.pdf"}
            for i in range(1, n + 1)
        ]

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_parallel_preserves_target_order(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """並列でも items の順序は targets 順（チャンク境界の決定論）。"""
        import time as _time
        files = self._pdf_files(5)
        mock_drive.list_pdfs.return_value = files
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()

        def _slow_download(file_id):
            # 先頭ほど遅くする（完了順 ≠ 投入順の状況を作る）
            _time.sleep(0.05 if file_id == "id_001" else 0.0)
            return f"%PDF {file_id}".encode()

        mock_drive.download_pdf.side_effect = _slow_download
        mock_reader.extract_text.side_effect = (
            lambda data: data.decode().replace("%PDF ", "text-")
        )

        items = batch_main.step1_prepare(
            _make_profile(), test_count=0, download_workers=3,
        )

        self.assertEqual(
            [it["pdf_data_id"] for it in items],
            [f["id"] for f in files],
        )
        self.assertEqual(items[0]["pdf_text"], "text-id_001")

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_parallel_single_failure_is_isolated(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """並列中の 1 件失敗は skipped_records に入り、残りは items に入る。"""
        files = self._pdf_files(3)
        mock_drive.list_pdfs.return_value = files
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()

        def _download(file_id):
            if file_id == "id_002":
                raise OSError("network blip")
            return b"%PDF ok"

        mock_drive.download_pdf.side_effect = _download
        mock_reader.extract_text.return_value = "テキスト"

        items = batch_main.step1_prepare(
            _make_profile(), test_count=0, download_workers=3,
        )

        self.assertEqual(
            [it["pdf_data_id"] for it in items], ["id_001", "id_003"],
        )
        import json as _json
        from src.config import LOGS_DIR
        skips = _json.loads((LOGS_DIR / "batch_step1_skips.json").read_text())
        self.assertEqual(
            [s["file_id"] for s in skips if s["reason"] == "download_or_parse_error"],
            ["id_002"],
        )

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_parallel_refresh_error_fails_fast(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        """並列でも RefreshError は fail-fast で伝播する。"""
        from google.auth.exceptions import RefreshError as _RefreshError
        mock_drive.list_pdfs.return_value = self._pdf_files(4)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.side_effect = _RefreshError("expired")

        with self.assertRaises(_RefreshError):
            batch_main.step1_prepare(
                _make_profile(), test_count=0, download_workers=3,
            )

    @patch("src.batch_main.ThreadPoolExecutor")
    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_workers_one_uses_sequential_path(
        self, mock_drive, mock_sheets, mock_reader, mock_executor,
    ):
        """workers=1（既定）は ThreadPoolExecutor を使わない（従来パス温存）。"""
        mock_drive.list_pdfs.return_value = self._pdf_files(2)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.return_value = b"%PDF ok"
        mock_reader.extract_text.return_value = "テキスト"

        items = batch_main.step1_prepare(
            _make_profile(), test_count=0, download_workers=1,
        )

        self.assertEqual(len(items), 2)
        mock_executor.assert_not_called()


class TestStep4RidesOutSheetsOutage(unittest.TestCase):
    """#125 の回帰（Batch step4）: Drive へ保存した後の出力一覧への記録で Sheets が
    HTTP 409（ABORTED）を 1 回返しても、再試行して成功にする。

    本物の sheets_client を使い、Google の Sheets サービスだけをモックする。
    sheets_client の時計と sleep は差し替える（実際には待たない）。
    """

    _FILE = "256-16-0【B3】実践事例_接遇改善.pdf"

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.ensure_fonts")
    def test_http_409_once_is_retried_and_item_succeeds(
        self, mock_fonts, mock_drive, mock_creator, mock_merger,
    ):
        _install_step4_mocks(mock_drive, mock_merger)
        clock = MagicMock()
        clock.monotonic.return_value = 1_000.0
        service = MagicMock()
        spreadsheets = service.spreadsheets.return_value
        spreadsheets.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}}
                for t in ("出力一覧", "出力一覧_医院", "参加者マスター")
            ]
        }
        spreadsheets.values.return_value.get.return_value.execute.return_value = {}
        append_execute = spreadsheets.values.return_value.append.return_value.execute
        append_execute.side_effect = [
            HttpError(httplib2.Response({"status": 409}), b'{"error": {"code": 409}}'),
            {}, {}, {},
        ]

        with patch.object(sheets_client, "time", clock), \
                patch.object(sheets_client, "SPREADSHEET_ID", "sid"), \
                patch("src.sheets_client.get_sheets_service", return_value=service), \
                self.assertLogs("jissen_comment", level="INFO") as logs:
            batch_main.step4_generate_pdfs(
                _make_profile(), results=_make_batch_results(1),
                items=_make_batch_items([self._FILE]),
            )

        joined = "\n".join(logs.output)
        self.assertIn("Step 4完了: 成功 1/1件, エラー 0/1件", joined)
        self.assertIn("HttpError 409", joined)
        self.assertIn("Sheets API 再試行で回復", joined)
        appended = [c.kwargs["body"]["values"] for c in
                    spreadsheets.values.return_value.append.call_args_list]
        self.assertEqual(appended[0][0][0], "256-16-0")
        self.assertEqual(appended[0][0][6], self._FILE)
        self.assertEqual(appended[-1][0][0], "完了")
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)


class TestTeamCaseDistributionBatch(unittest.TestCase):
    """チーム事例の全員配布 e2e（Phase 24・Batch step4）。"""

    def _master(self, mgmt, clinic, person, team="A班"):
        from src.sheets_client import MasterRecord as _MR
        return _MR(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="", email="", team=team,
        )

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_team_item_distributed_before_sheet_record(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_clinic_numbers.return_value = set()
        reporter = self._master("001-01", "山田歯科", "田中太郎")
        team = [
            reporter,
            self._master("002-01", "佐藤歯科", "佐藤花子"),
            self._master("003-01", "鈴木歯科", "鈴木一郎"),
        ]
        mock_sheets.lookup_participant_by_management_number.return_value = reporter
        mock_sheets.find_team_members.return_value = team

        uploads_at_append: list[int] = []

        def _append_probe(**kwargs):
            uploads_at_append.append(
                mock_drive.upload_pdf_to_clinic_person.call_count
            )

        mock_sheets.append_output_record.side_effect = _append_probe

        items = _make_batch_items(["001-01-0【α】チーム実践_接遇改善.pdf"])
        batch_main.step4_generate_pdfs(
            _make_profile(), results=_make_batch_results(1), items=items,
        )

        # 報告者 1 + メンバー 2 = 3 回アップロード。
        # シート記録はメンバー 2 行 + 報告者 1 行を 1 回の追記で、配布完了後（P-031）。
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 3)
        mock_sheets.append_output_record.assert_called_once()
        self.assertEqual(uploads_at_append, [3])
        record = mock_sheets.append_output_record.call_args.kwargs
        self.assertEqual(record["management_number"], "001-01-0")
        self.assertEqual(record["person_name"], "田中太郎")
        # G 列（元ファイル名）はメンバー行も報告者の PDF（管理番号の出どころ）
        self.assertEqual(
            record["source_file_name"], "001-01-0【α】チーム実践_接遇改善.pdf",
        )
        self.assertEqual(
            sorted((r["person_name"], r["sample_name"]) for r in record["member_rows"]),
            [
                ("佐藤花子", f"【チーム配布】{record['sample_name']}"),
                ("鈴木一郎", f"【チーム配布】{record['sample_name']}"),
            ],
        )
        # 医院フォルダURLシートには報告者の医院 + 配布先メンバーの医院も記録
        # される（Phase 27）。
        clinic_rows = [
            c.kwargs
            for c in mock_sheets.append_clinic_folder_record.call_args_list
        ]
        self.assertEqual(
            {r["clinic_number"] for r in clinic_rows}, {"001", "002", "003"},
        )
        # チーム別フォルダにも 1 部保存され、チームフォルダURLシートに記録
        # される（Phase 28）。
        team_parent_call = mock_drive.find_or_create_folder.call_args_list[0]
        self.assertEqual(team_parent_call.args[0], "チーム別")
        self.assertEqual(mock_drive.upload_pdf.call_count, 1)
        team_row = mock_sheets.append_team_folder_record.call_args.kwargs
        self.assertEqual(team_row["team_name"], "A班")
        self.assertEqual(team_row["sheet_name"], "出力一覧_チーム")

    @patch("src.batch_main.pdf_merger")
    @patch("src.batch_main.pdf_creator")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.ensure_fonts")
    def test_non_team_item_not_distributed(
        self, mock_fonts, mock_sheets, mock_drive, mock_creator, mock_merger,
    ):
        _install_step4_mocks(mock_drive, mock_merger, mock_sheets)
        mock_sheets.get_processed_management_numbers.return_value = set()

        items = _make_batch_items(["001-01-0実践事例.pdf"])
        batch_main.step4_generate_pdfs(
            _make_profile(), results=_make_batch_results(1), items=items,
        )

        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)
        mock_sheets.find_team_members.assert_not_called()


class TestReporterFolderAndDraftsOffBatch(unittest.TestCase):
    """Batch step4: チーム事例の報告者のフォルダ / Gmail 下書き OFF の宛先照合。"""

    TEAM = "256-04-11-0【B3】チーム実践_接遇改善.pdf"
    REGULAR = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    # 参加者マスター（本物の照合関数で引く）。256-04-11-0 の報告者は 256-04。
    MASTER = (
        MasterRecord("256-04", "A歯科", "田中太郎", "", "tanaka@example.com", "大阪4班"),
        MasterRecord("257-01", "B歯科", "佐藤花子", "", "", "大阪4班"),
        MasterRecord("258-02", "C歯科", "鈴木一郎", "", "", "大阪4班"),
        MasterRecord("256-16", "A歯科", "山田次郎", "", "", ""),
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.logs_dir = Path(self._tmp.name)
        patches = [
            patch.object(batch_main, "LOGS_DIR", self.logs_dir),
            patch("src.batch_main.ensure_fonts"),
            patch("src.batch_main.pdf_merger"),
            patch("src.batch_main.pdf_creator"),
            patch("src.batch_main.gmail_client"),
            patch("src.batch_main.drive_client"),
            patch("src.batch_main.sheets_client"),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.merger, self.gmail, self.drive, self.sheets = (
            mocks[2], mocks[4], mocks[5], mocks[6],
        )
        _install_step4_mocks(self.drive, self.merger, self.sheets)
        self.sheets.get_processed_management_numbers.return_value = set()
        self.sheets.read_master_records.return_value = list(self.MASTER)
        for name in (
            "lookup_clinic_name", "lookup_participant_by_management_number",
            "find_team_members", "lookup_email_by_clinic_and_person",
        ):
            getattr(self.sheets, name).side_effect = getattr(sheets_client, name)

    def _queue_attachments(self, records: list[dict]) -> None:
        (self.logs_dir / "batch_attachments.json").write_text(json.dumps(records))

    @staticmethod
    def _results(person_from_ai: str) -> dict[str, dict[str, str]]:
        return {"item_0001": {
            "clinic_name": "A歯科", "person_name": person_from_ai,
            "sample_title": "接遇改善", "comment": "コメント本文",
        }}

    def _uploads(self) -> list[tuple[str, str, str]]:
        return [
            (c.kwargs["file_name"], c.kwargs["clinic_number"], c.kwargs["person_name"])
            for c in self.drive.upload_pdf_to_clinic_person.call_args_list
        ]

    def test_team_item_without_ai_name_goes_to_master_reporter(self):
        """AI が報告者名を取れなくても、報告者分は unknown_person ではなくマスターの
        報告者のフォルダへ入り、報告者 + メンバー全員に 1 部ずつ届く。"""
        self._queue_attachments([])

        batch_main.step4_generate_pdfs(
            _make_profile(), results=self._results(""),
            items=_make_batch_items([self.TEAM]),
        )

        self.assertEqual(
            [(cn, person) for _, cn, person in self._uploads()],
            [("256", "田中太郎"), ("257", "佐藤花子"), ("258", "鈴木一郎")],
        )
        self.merger.make_output_filename.assert_called_once_with(
            "A歯科", "田中太郎", "接遇改善",
        )
        record = self.sheets.append_output_record.call_args.kwargs
        self.assertEqual(record["person_name"], "田中太郎")
        self.assertEqual(
            sorted(r["person_name"] for r in record["member_rows"]),
            ["佐藤花子", "鈴木一郎"],
        )

    def test_cb3_skipped_team_main_registers_reporter_for_its_attachment(self):
        """処理済み（CB-3 スキップ）のチーム実践でも、対応表には報告者が入り、
        添付資料はメインと同じ報告者のフォルダへコピーされる。"""
        self.sheets.get_processed_management_numbers.return_value = {"256-04-11-0"}
        self._queue_attachments([{
            "file_id": "a1", "file_name": "256-04-11-1【添付資料】議事録.pdf",
            "management_number": "256-04-11-1", "pre_fix_row_trust": "trusted",
        }])

        batch_main.step4_generate_pdfs(
            _make_profile(), results=self._results(""),
            items=_make_batch_items([self.TEAM]),
        )

        self.assertEqual(
            self._uploads(),
            [("256-04-11-1【添付資料】議事録.pdf", "256", "田中太郎")],
        )
        record = self.sheets.append_output_record.call_args.kwargs
        self.assertEqual(
            (record["management_number"], record["person_name"]),
            ("256-04-11-1", "田中太郎"),
        )

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_drafts_off_step4_never_looks_up_mail(self):
        """下書き OFF の実行では、メイン・添付資料とも宛先メールを照合しない
        （AI の個人名がマスターに無くても、未ヒットの WARNING が出ない）。"""
        self._queue_attachments([{
            "file_id": "a1", "file_name": "256-16-1【添付資料】補足データ.pdf",
            "management_number": "256-16-1", "pre_fix_row_trust": "trusted",
        }])

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            batch_main.step4_generate_pdfs(
                _make_profile(), results=self._results("甲 太郎"),
                items=_make_batch_items([self.REGULAR]),
            )

        self.assertEqual(len(self._uploads()), 2)
        self.sheets.lookup_email_by_clinic_and_person.assert_not_called()
        self.gmail.create_draft.assert_not_called()
        self.assertEqual(
            [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING],
            [],
        )
        self.assertIn(
            "Gmail下書きはOFF（ENABLE_GMAIL_DRAFTS=false）のため宛先 lookup・"
            "下書き作成をスキップ",
            [r.getMessage() for r in logs.records],
        )


def _not_found_error() -> anthropic.NotFoundError:
    request = httpx.Request("GET", "https://api.anthropic.com/v1/messages/batches/x")
    return anthropic.NotFoundError(
        "not found", response=httpx.Response(404, request=request), body=None,
    )


class TestWrongBatchId(unittest.TestCase):
    """存在しない batch_id（入力ミス / 29 日の保持期限切れ）。"""

    @patch("src.batch_main.time.sleep")
    @patch("src.batch_main.comment_generator")
    def test_step3_reraises_not_found_without_polling(self, mock_gen, mock_sleep):
        """404 は待っても直らない → ポーリング期限まで再試行せず即座に送出。"""
        mock_gen.get_batch_status.side_effect = _not_found_error()
        with self.assertRaises(anthropic.NotFoundError):
            batch_main.step3_wait_and_get_results("msgbatch_typo", max_wait=3600)
        mock_gen.get_batch_status.assert_called_once_with("msgbatch_typo")
        mock_sleep.assert_not_called()

    @patch("src.batch_main.step3_wait_and_get_results")
    def test_results_path_maps_not_found_to_operator_input_error(self, mock_step3):
        mock_step3.side_effect = _not_found_error()
        with self.assertRaises(OperatorInputError) as cm:
            batch_main._collect_results_for_batches(["msgbatch_typo"], 600)
        message = str(cm.exception)
        self.assertIn("バッチ ID「msgbatch_typo」が Anthropic 側に見つかりません", message)
        self.assertIn("29日以上経過", message)
        self.assertIsNone(cm.exception.__cause__)
        self.assertTrue(cm.exception.__suppress_context__)

    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.comment_generator")
    def test_run_step_results_with_unknown_batch_id_is_operator_error(
        self, mock_gen, mock_step4,
    ):
        mock_gen.get_batch_status.side_effect = _not_found_error()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)), \
                patch.object(batch_main.discover, "resolve_run_config",
                             return_value=_make_profile()):
            with self.assertRaises(OperatorInputError):
                batch_main.run(
                    batch_mode=True, step="results", batch_id="msgbatch_typo",
                )
        mock_step4.assert_not_called()


class TestBatchPreflightStops(unittest.TestCase):
    """入口での停止: API キー未設定 / 入力フォルダに PDF が 0 件。"""

    @patch("src.batch_main.discover.resolve_run_config")
    def test_missing_api_key_stops_before_drive_or_sheets(self, mock_resolve):
        for step in ("all", "prepare", "submit", "results"):
            with self.subTest(step=step), \
                    patch("src.config.ANTHROPIC_API_KEY", ""):
                with self.assertRaises(OperatorInputError) as cm:
                    batch_main.run(batch_mode=True, step=step, batch_id="b1")
                self.assertIn("ANTHROPIC_API_KEY", str(cm.exception))
        mock_resolve.assert_not_called()

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_step_pdfs_does_not_need_api_key(self, mock_resolve, mock_step4, mock_mark):
        mock_resolve.return_value = _make_profile()
        with patch("src.config.ANTHROPIC_API_KEY", ""), \
                patch.object(batch_main, "_load_results_from_disk", return_value={}):
            batch_main.run(batch_mode=True, step="pdfs")
        mock_step4.assert_called_once()

    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.drive_client")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_empty_input_folder_warns_and_writes_nothing(
        self, mock_resolve, mock_sheets, mock_drive, mock_step2, mock_step3,
    ):
        """#143/#144: PDF 0 件 → 警告して正常終了。未回収バッチの確認は従来どおり先に行う。"""
        mock_resolve.return_value = batch_main.RunConfig(
            display_name="自動検出: 2026新人スタッフ育成塾第3回",
            input_folder_id="in_id",
            output_folder_id="out_id",
            output_sheet_name="2026新人スタッフ育成塾第3回",
            master_sheet_name="参加者マスター(新人スタッフ育成塾)",
            master_sheet_strict=True,
            input_folder_name="2026新人スタッフ育成塾第3回",
        )
        mock_sheets.get_open_batch_ids.return_value = []
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.list_pdfs.return_value = []
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)), \
                patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
                contextlib.redirect_stdout(stdout):
            batch_main.run(batch_mode=True, step="all")
            # 前回分の準備データが残って誤投入されないよう、空の準備データを書く
            self.assertEqual(json.loads((Path(tmp) / "batch_prep.json").read_text()), [])

        self.assertIn(
            "::warning title=入力フォルダに PDF がありません::入力フォルダ"
            "「2026新人スタッフ育成塾第3回」に PDF が 0 件でした。",
            stdout.getvalue(),
        )
        mock_sheets.get_open_batch_ids.assert_called_once()  # resume は先に走る
        mock_step2.assert_not_called()
        mock_step3.assert_not_called()
        mock_sheets.append_completion_marker.assert_not_called()
        mock_sheets.read_master_records.assert_not_called()
        mock_sheets.append_output_record.assert_not_called()


class TestBatchMainReportsStopReasons(unittest.TestCase):
    """``batch_main.main()`` も停止理由を GitHub の実行画面に出す（--no-batch 委譲含む）。"""

    def test_operator_error_exits_1_with_annotation(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            summary = os.path.join(tmp, "summary.md")
            with patch.object(sys, "argv", ["batch_main.py", "--no-batch"]), \
                    patch.object(batch_main, "run",
                                 side_effect=OperatorInputError("入力ミスです")), \
                    patch.dict(os.environ, {"GITHUB_ACTIONS": "true",
                                            "GITHUB_STEP_SUMMARY": summary}), \
                    contextlib.redirect_stdout(stdout):
                with self.assertRaises(SystemExit) as cm:
                    batch_main.main()
            with open(summary, encoding="utf-8") as f:
                summary_text = f.read()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("::error title=実行を中止しました", stdout.getvalue())
        self.assertIn("入力ミスです", summary_text)

    def test_permanent_failure_exits_1_with_balance_guide(self):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["batch_main.py"]), \
                patch.object(batch_main, "run", side_effect=PermanentRunFailureError(
                    "Error code: 400 - credit balance is too low")), \
                patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
                contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as cm:
                batch_main.main()
        self.assertEqual(cm.exception.code, 1)
        out = stdout.getvalue()
        self.assertIn("::error title=AI の残高不足または認証エラーで停止しました", out)
        self.assertIn("詳細: Error code: 400 - credit balance is too low", out)



class TestPrepareImageOnlyPdfs(unittest.TestCase):
    """step1: 文字を読み取れない PDF は PDF ごと AI に渡す（WP5-D）。

    ``pdf_base64`` は該当 PDF の item にだけ載り、batch_prep.json にも保存
    される（別ジョブの ``--step submit`` でもリクエストを再構築できる、CB-1）。
    """

    _TEXT_NAME = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    _SCAN_NAME = "256-17-0【B3】実践事例_スキャン提出.pdf"

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.drive_client")
    def test_text_pdf_item_has_no_pdf_base64(self, mock_drive, mock_reader):
        mock_drive.download_pdf.return_value = b"%PDF-1.7 text"
        mock_reader.extract_text.return_value = _PDF_TEXT
        outcome = batch_main._prepare_one_target(
            {"id": "id_t", "name": self._TEXT_NAME},
        )
        self.assertEqual(outcome["status"], "ok")
        self.assertEqual(outcome["item"]["pdf_text"], _PDF_TEXT)
        self.assertNotIn("pdf_base64", outcome["item"])

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.drive_client")
    def test_scan_pdf_item_carries_pdf_base64(self, mock_drive, mock_reader):
        mock_drive.download_pdf.return_value = b"%PDF-1.7 scan"
        mock_reader.extract_text.return_value = ""
        outcome = batch_main._prepare_one_target(
            {"id": "id_s", "name": self._SCAN_NAME},
        )
        self.assertEqual(outcome["status"], "ok")
        item = outcome["item"]
        self.assertEqual(item["pdf_text"], "")
        self.assertEqual(
            item["pdf_base64"],
            base64.standard_b64encode(b"%PDF-1.7 scan").decode("ascii"),
        )
        self.assertEqual(item["custom_id"], batch_main._custom_id_for_file("id_s"))

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.drive_client")
    def test_oversized_scan_pdf_is_skipped_with_reason(
        self, mock_drive, mock_reader,
    ):
        mock_drive.download_pdf.return_value = b"%PDF-1.7 " + b"x" * 64
        mock_reader.extract_text.return_value = "  "
        with patch.object(comment_generator, "_MAX_PDF_DOCUMENT_BYTES", 32):
            outcome = batch_main._prepare_one_target(
                {"id": "id_big", "name": self._SCAN_NAME},
            )
        self.assertEqual(outcome["status"], "empty_text")
        self.assertEqual(outcome["file_id"], "id_big")
        self.assertIn("大きすぎます", outcome["error"])

        items: list[dict] = []
        skipped: list[dict] = []
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main._consume_prepare_outcome(
                outcome, items, skipped, batch_main.setup_logging(),
            )
        self.assertEqual(items, [])
        self.assertEqual(skipped, [{
            "file_id": "id_big", "file_name": self._SCAN_NAME,
            "reason": "empty_text_extraction", "error": outcome["error"],
        }])
        self.assertIn(
            f"テキスト抽出失敗（空テキスト）: {self._SCAN_NAME} - ",
            "\n".join(log_ctx.output),
        )

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_step1_saves_pdf_base64_only_for_scan_pdf(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        mock_drive.list_pdfs.return_value = [
            {"id": "id_t", "name": self._TEXT_NAME},
            {"id": "id_s", "name": self._SCAN_NAME},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        pdfs = {"id_t": b"%PDF-1.7 text", "id_s": b"%PDF-1.7 scan"}
        mock_drive.download_pdf.side_effect = lambda fid: pdfs[fid]
        mock_reader.extract_text.side_effect = (
            lambda data: _PDF_TEXT if data == pdfs["id_t"] else ""
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(batch_main, "LOGS_DIR", Path(tmp)):
                items = batch_main.step1_prepare(_make_profile(), test_count=0)
                saved = batch_main._load_items_from_disk()

        self.assertEqual(saved, items)
        by_name = {it["pdf_file_name"]: it for it in saved}
        self.assertNotIn("pdf_base64", by_name[self._TEXT_NAME])
        self.assertEqual(
            by_name[self._SCAN_NAME]["pdf_base64"],
            base64.standard_b64encode(pdfs["id_s"]).decode("ascii"),
        )


def _meta_for(title: str = "事例タイトル") -> dict[str, str]:
    """通常モード再生成（generate_comment_with_metadata）の戻り値。"""
    return {
        "clinic_name": "山田歯科", "person_name": "田中太郎",
        "sample_title": title, "comment": "あ" * 150,
    }


class TestStep4SyncFallback(unittest.TestCase):
    """Batch 結果の無い item を Step 4 で通常モード生成し直す（WP5-C）。

    Batch の失敗・使えない出力（failed_ids）は results に載らない。本文
    （pdf_text / pdf_base64）を持つ item は件数・期限の範囲で同期 API で
    生成し直し、成功すれば通常どおり PDF 化・記録する。
    """

    _A = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    _B = "256-17-0【B3】実践事例_スキャン提出.pdf"
    _C = "256-18-0【B3】実践事例_朝礼の改善.pdf"
    # 期限なしで生成し直しを有効にする（run は step=all のときだけ期限を渡す）
    _NO_LIMIT = float("inf")

    def setUp(self):
        patches = [
            patch("src.batch_main.ensure_fonts"),
            patch("src.batch_main.sheets_client"),
            patch("src.batch_main.drive_client"),
            patch("src.batch_main.pdf_creator"),
            patch("src.batch_main.pdf_merger"),
            patch("src.batch_main.comment_generator"),
            patch("src.batch_main.gmail_client"),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        (
            _fonts, self.sheets, self.drive, _creator, self.merger, self.gen,
            _gmail,
        ) = mocks
        _install_step4_mocks(self.drive, self.merger, self.sheets)
        self.sheets.get_processed_management_numbers.return_value = set()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        logs_patch = patch.object(batch_main, "LOGS_DIR", Path(tmp.name))
        logs_patch.start()
        self.addCleanup(logs_patch.stop)

    def _items(self, names: list[str]) -> list[dict]:
        """step1 由来の items（本文つき）。"""
        items = _make_batch_items(names)
        for it in items:
            it["pdf_text"] = _PDF_TEXT
        return items

    def _marker(self) -> str:
        return self.sheets.append_completion_marker.call_args.kwargs["summary"]

    def test_success_is_uploaded_and_recorded(self):
        items = self._items([self._A, self._B])
        items[1]["pdf_text"] = ""
        items[1]["pdf_base64"] = "JVBERi0xLjc="
        self.gen.generate_comment_with_metadata.side_effect = [
            _meta_for("取り組みA"), _meta_for("スキャン提出"),
        ]

        batch_main.step4_generate_pdfs(
            _make_profile(), {}, items=items, fallback_deadline=self._NO_LIMIT,
        )

        calls = self.gen.generate_comment_with_metadata.call_args_list
        self.assertEqual([c.kwargs for c in calls], [
            {"pdf_text": _PDF_TEXT, "pdf_filename": self._A, "pdf_base64": None},
            {"pdf_text": "", "pdf_filename": self._B, "pdf_base64": "JVBERi0xLjc="},
        ])
        self.assertEqual(self.drive.upload_pdf_to_clinic_person.call_count, 2)
        rows = self.sheets.append_output_record.call_args_list
        self.assertEqual(
            [(c.kwargs["management_number"], c.kwargs["sample_name"]) for c in rows],
            [("256-16-0", "取り組みA"), ("256-17-0", "スキャン提出")],
        )
        self.assertEqual(self._marker(), "成功 2件 / エラー 0件 / 未取得 0件")

    def test_failure_is_counted_missing(self):
        items = self._items([self._A])
        self.gen.generate_comment_with_metadata.side_effect = ValueError(
            "コメントが空または規定より極端に短い"
        )
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
            _make_profile(), {}, items=items, fallback_deadline=self._NO_LIMIT,
        )

        joined = "\n".join(log_ctx.output)
        self.assertIn(f"通常モードでの生成し直しに失敗: {self._A}", joined)
        self.assertIn(f"コメント未取得: item_0001 ({self._A})", joined)
        self.sheets.append_output_record.assert_not_called()
        self.assertEqual(self._marker(), "成功 0件 / エラー 0件 / 未取得 1件")

    def test_permanent_failure_halts_then_raises_after_marker(self):
        """残高不足: 以降は再生成せず、取得済み分を PDF 化してマーカー後に停止。"""
        items = self._items([self._A, self._B, self._C])
        results = {items[2]["custom_id"]: _meta_for("朝礼の改善")}
        self.gen.generate_comment_with_metadata.side_effect = (
            PermanentRunFailureError("Error code: 400 - credit balance is too low")
        )

        with self.assertLogs("jissen_comment", level="ERROR") as log_ctx, \
                self.assertRaises(PermanentRunFailureError):
            batch_main.step4_generate_pdfs(
                _make_profile(), results, items=items,
                fallback_deadline=self._NO_LIMIT,
            )

        # 1 件目で止まり、2 件目は API を呼ばない
        self.assertEqual(self.gen.generate_comment_with_metadata.call_count, 1)
        # Batch で取得済みの 3 件目は PDF 化・記録される
        rows = self.sheets.append_output_record.call_args_list
        self.assertEqual([c.kwargs["management_number"] for c in rows], ["256-18-0"])
        # 停止の前に「中止」マーカーが書かれている（通常モードと同じ表記）
        self.assertEqual(
            self._marker(),
            "中止（残高/認証/権限エラー） 成功 1件 / エラー 0件 / 未取得 2件 / "
            "未処理あり・再実行が必要",
        )
        joined = "\n".join(log_ctx.output)
        self.assertIn("1件処理済み", joined)

    def test_no_deadline_means_no_regeneration(self):
        """期限なし（手動の --step pdfs / 回収）は生成し直さない。未読み込みの
        別バッチ（Batch 側で課金済み）の item を通常料金で作り直さないため。"""
        items = self._items([self._A])
        self.gen.generate_comment_with_metadata.return_value = _meta_for()
        batch_main.step4_generate_pdfs(_make_profile(), {}, items=items)
        self.gen.generate_comment_with_metadata.assert_not_called()
        self.sheets.append_output_record.assert_not_called()
        self.assertEqual(self._marker(), "成功 0件 / エラー 0件 / 未取得 1件")

    def test_cap_limits_attempts_and_warns_once(self):
        items = self._items([self._A, self._B, self._C, "256-19-0【B3】実践事例_追加.pdf"])
        self.gen.generate_comment_with_metadata.return_value = _meta_for()

        with patch.object(batch_main, "_SYNC_FALLBACK_MAX_ITEMS", 2), \
                self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
            _make_profile(), {}, items=items, fallback_deadline=self._NO_LIMIT,
        )

        self.assertEqual(self.gen.generate_comment_with_metadata.call_count, 2)
        self.assertEqual(self._marker(), "成功 2件 / エラー 0件 / 未取得 2件")
        limit_warnings = [
            r for r in log_ctx.records if "上限に達しました" in r.getMessage()
        ]
        self.assertEqual(len(limit_warnings), 1)

    def test_past_deadline_skips_fallback(self):
        items = self._items([self._A])
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            batch_main.step4_generate_pdfs(
                _make_profile(), {}, items=items,
                fallback_deadline=time.monotonic() - 1,
            )
        self.gen.generate_comment_with_metadata.assert_not_called()
        self.assertIn("上限に達しました", "\n".join(log_ctx.output))
        self.assertEqual(self._marker(), "成功 0件 / エラー 0件 / 未取得 1件")

    def test_recovery_item_without_text_is_not_attempted(self):
        """Drive 再走査で作った回収用 item（本文なし）は API を呼ばない（P-030）。"""
        items = _make_batch_items([self._A])
        batch_main.step4_generate_pdfs(
            _make_profile(), {}, items=items, fallback_deadline=self._NO_LIMIT,
        )
        self.gen.generate_comment_with_metadata.assert_not_called()
        self.assertEqual(self._marker(), "成功 0件 / エラー 0件 / 未取得 1件")

    def test_processed_item_is_not_attempted(self):
        """CB-3: 出力一覧に記録済みの PDF は再生成しない（二重課金・重複出力防止）。"""
        items = self._items([self._A])
        self.sheets.get_processed_management_numbers.return_value = {"256-16-0"}
        batch_main.step4_generate_pdfs(
            _make_profile(), {}, items=items, fallback_deadline=self._NO_LIMIT,
        )
        self.gen.generate_comment_with_metadata.assert_not_called()
        self.assertEqual(self._marker(), "成功 0件 / エラー 0件 / 未取得 0件")


class TestFallbackDeadlineWiring(unittest.TestCase):
    """通常モード再生成の期限はランの 1 本の deadline（P-033）。"""

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main._collect_results_for_batches")
    @patch("src.batch_main.step2_submit_batch")
    @patch("src.batch_main.step1_prepare")
    @patch("src.batch_main._resume_open_batches")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_run_passes_poll_deadline_to_step4(
        self, mock_resolve, mock_resume, mock_step1, mock_step2,
        mock_collect, mock_step4, mock_mark,
    ):
        mock_resolve.return_value = _make_profile()
        mock_step1.return_value = _make_batch_items(["256-16-0【B3】実践事例_a.pdf"])
        mock_step2.return_value = ["msgbatch_1"]
        mock_collect.return_value = {}
        with patch("src.batch_main.time.monotonic", return_value=1000.0):
            batch_main.run(batch_mode=True, step="all", poll_max_minutes=300)
        self.assertEqual(
            mock_step4.call_args.kwargs["fallback_deadline"], 1000.0 + 300 * 60,
        )

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_resume_does_not_regenerate_in_sync_mode(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        """回収では生成し直さない（結果の無い item は続く step1 が Batch で投入）。"""
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_a"]
        mock_step3.return_value = {"file-1": _meta_for()}
        batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        self.assertIsNone(mock_step4.call_args.kwargs.get("fallback_deadline"))

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main._load_results_from_disk")
    @patch("src.batch_main.discover.resolve_run_config")
    def test_step_pdfs_does_not_regenerate_in_sync_mode(
        self, mock_resolve, mock_load, mock_step4, mock_mark,
    ):
        """手動の --step pdfs は disk の結果が全バッチ分とは限らないため生成し直さない。"""
        mock_resolve.return_value = _make_profile()
        mock_load.return_value = {"file-1": _meta_for()}
        batch_main.run(batch_mode=True, step="pdfs")
        self.assertIsNone(mock_step4.call_args.kwargs["fallback_deadline"])



class _FakeOutputSheet:
    """出力一覧タブの代役（A/B/C/D/G 列）。記録が後続の読み取りに反映される。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, str]] = []

    def append_output_record(self, *, management_number, clinic_name, person_name,
                             sample_name, drive_url, sheet_name,
                             source_file_name="", member_rows=None):
        for m in member_rows or []:
            self.rows.append({"A": management_number, "B": m["clinic_name"],
                              "C": m["person_name"], "D": m["sample_name"],
                              "G": source_file_name})
        self.rows.append({"A": management_number, "B": clinic_name,
                          "C": person_name, "D": sample_name, "G": source_file_name})

    def install(self, mock_sheets) -> None:
        mock_sheets.append_output_record.side_effect = self.append_output_record
        mock_sheets.get_processed_management_numbers.side_effect = (
            lambda sheet_name=None, **_: {r["A"] for r in self.rows}
        )
        mock_sheets.get_recorded_attachment_names.side_effect = (
            lambda sheet_name=None, **_: {r["D"] for r in self.rows}
        )

        def _recorded_mains(sheet_name=None, **_):
            exact = {
                r["A"]: (r["B"], r["C"]) for r in self.rows
                if not r["D"].startswith(("【添付資料】", "【チーム配布】"))
            }
            return RecordedMains(exact=exact, legacy={})

        mock_sheets.get_recorded_main_destinations.side_effect = _recorded_mains


class TestStep4ReviewFixes(unittest.TestCase):
    """独立レビュー（Phase 29）の指摘: 再回収での二重記録・Google 認証切れ・
    読み取りの順序。"""

    _MAIN_A = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    _MAIN_B = "256-17-0【B3】実践事例_朝礼の改善.pdf"
    _ATT_A = "256-16-1【添付資料】補足データ.pdf"

    def setUp(self):
        patches = [
            patch("src.batch_main.ensure_fonts"),
            patch("src.batch_main.sheets_client"),
            patch("src.batch_main.drive_client"),
            patch("src.batch_main.pdf_creator"),
            patch("src.batch_main.pdf_merger"),
            patch("src.batch_main.comment_generator"),
            patch("src.batch_main.gmail_client"),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        (_f, self.sheets, self.drive, _c, self.merger, self.gen, _g) = mocks
        _install_step4_mocks(self.drive, self.merger, self.sheets)
        self.sheet = _FakeOutputSheet()
        self.sheet.install(self.sheets)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        logs_patch = patch.object(batch_main, "LOGS_DIR", Path(tmp.name))
        logs_patch.start()
        self.addCleanup(logs_patch.stop)

    def _queue_attachment(self) -> None:
        (batch_main.LOGS_DIR / "batch_attachments.json").write_text(json.dumps([
            {"file_id": "aA", "file_name": self._ATT_A,
             "management_number": "256-16-1", "pre_fix_row_trust": "trusted"},
        ], ensure_ascii=False))

    def _items_and_results(self):
        items = [{"custom_id": "item_0001", "pdf_data_id": "mA",
                  "pdf_file_name": self._MAIN_A}]
        results = {"item_0001": {"clinic_name": "A歯科", "person_name": "甲 太郎",
                                 "sample_title": "取り組み", "comment": "あ" * 150}}
        return items, results

    def test_rerun_does_not_record_attachments_twice(self):
        """--step pdfs の再実行・回収（Drive 再走査）で、記録済みの添付資料を
        二重に記録しない（P-020 / P-031）。"""
        items, results = self._items_and_results()
        self._queue_attachment()
        batch_main.step4_generate_pdfs(_make_profile(), results, items=items)
        rows_after_first = list(self.sheet.rows)
        self.assertIn(f"【添付資料】{self._ATT_A}", [r["D"] for r in rows_after_first])

        batch_main.step4_generate_pdfs(_make_profile(), results, items=items)
        self.assertEqual(self.sheet.rows, rows_after_first)

    def test_attachment_snapshots_are_read_before_the_first_write(self):
        """添付資料の出力先・重複判定のスナップショットは、記録を始める前に読む
        （読み取りの失敗で記録の途中に止まらない）。"""
        items, results = self._items_and_results()
        self._queue_attachment()
        batch_main.step4_generate_pdfs(_make_profile(), results, items=items)
        names = [c[0] for c in self.sheets.mock_calls]
        first_append = names.index("append_output_record")
        self.assertLess(names.index("get_recorded_main_destinations"), first_append)
        self.assertLess(names.index("get_recorded_attachment_names"), first_append)

    def test_google_auth_failure_stops_step4_with_halt_marker(self):
        """Drive の OAuth トークン失効は 1 件ずつのエラーにせず止める。緑で
        終わってバッチを回収完了にすると、次回に全件を再投入（二重課金）する。"""
        from google.auth.exceptions import RefreshError as _RefreshError

        items = [
            {"custom_id": f"item_{i}", "pdf_data_id": f"id_{i}",
             "pdf_file_name": f"256-{16 + i}-0【B3】実践事例_{i}.pdf"}
            for i in range(3)
        ]
        results = {it["custom_id"]: {"clinic_name": "A歯科", "person_name": "甲 太郎",
                                     "sample_title": "t", "comment": "あ" * 150}
                   for it in items}
        self._queue_attachment()
        self.drive.download_pdf.side_effect = _RefreshError("invalid_grant")

        with self.assertRaises(PermanentRunFailureError) as ctx:
            batch_main.step4_generate_pdfs(_make_profile(), results, items=items)

        self.assertIsInstance(ctx.exception.__cause__, _RefreshError)
        # 1 件目で止まり、残りの PDF・添付資料には進まない
        self.assertEqual(self.drive.download_pdf.call_count, 1)
        self.assertEqual(self.sheet.rows, [])
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(
            marker,
            "中止（残高/認証/権限エラー） 成功 0件 / エラー 0件 / 未取得 0件 / "
            "未処理あり・再実行が必要",
        )

    def test_run_all_keeps_batch_open_when_google_auth_fails_in_step4(self):
        """step=all: step4 が Google 認証切れで止まったら、バッチを回収完了に
        しない（次回の step=all が再投入せずに回収し直す）。"""
        from google.auth.exceptions import RefreshError as _RefreshError

        items = [{"custom_id": "item_0", "pdf_data_id": "id_0",
                  "pdf_file_name": self._MAIN_A, "pdf_text": _PDF_TEXT}]
        results = {"item_0": {"clinic_name": "A歯科", "person_name": "甲 太郎",
                              "sample_title": "t", "comment": "あ" * 150}}
        self.drive.download_pdf.side_effect = _RefreshError("invalid_grant")
        self.sheets.get_open_batch_ids.return_value = []
        with patch.object(batch_main.discover, "resolve_run_config",
                          return_value=_make_profile()), \
                patch.object(batch_main.run_common, "require_anthropic_api_key"), \
                patch.object(batch_main, "step1_prepare", return_value=items), \
                patch.object(batch_main, "step2_submit_batch",
                             return_value=["msgbatch_1"]), \
                patch.object(batch_main, "_collect_results_for_batches",
                             return_value=results), \
                patch.object(batch_main, "_mark_batches_done") as mock_mark:
            with self.assertRaises(PermanentRunFailureError):
                batch_main.run(batch_mode=True, step="all")
        mock_mark.assert_not_called()


class TestBatchOperatorErrors(unittest.TestCase):
    """運用者が対処できる停止は「想定外のエラー」ではなく理由と対処を示す。"""

    def test_disk_loaders_raise_operator_errors(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            for loader in (
                batch_main._load_items_from_disk,
                batch_main._load_results_from_disk,
                batch_main._load_batch_ids_from_disk,
            ):
                with self.subTest(loader=loader.__name__), \
                        self.assertRaises(batch_main.StepInputMissingError) as ctx:
                    loader()
                self.assertIsInstance(ctx.exception, FileNotFoundError)
                self.assertIsInstance(ctx.exception, batch_main.OperatorError)

    def test_still_processing_error_has_its_own_title(self):
        self.assertNotEqual(
            batch_main.BatchStillProcessingError.title,
            batch_main.OperatorError.title,
        )
        self.assertTrue(issubclass(batch_main.BatchStillProcessingError, TimeoutError))

    def test_old_results_file_drops_unusable_short_comments(self):
        """出力ゲート導入前のバージョンが保存した結果の短いコメントは出荷しない。"""
        good = {"clinic_name": "A", "person_name": "甲", "sample_title": "t",
                "comment": "あ" * 150}
        short = dict(good, comment="あ" * 40)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(batch_main, "LOGS_DIR", Path(tmp)):
            (Path(tmp) / "batch_results.json").write_text(
                json.dumps({"c_good": good, "c_short": short}, ensure_ascii=False)
            )
            with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
                loaded = batch_main._load_results_from_disk()
        self.assertEqual(set(loaded), {"c_good"})
        self.assertIn("c_short", "\n".join(log_ctx.output))


class TestStep1PreparationFailures(unittest.TestCase):
    """step1: 系統的な失敗だけを止める。PDF 固有の恒久的な状態は警告して続ける。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(batch_main, "LOGS_DIR", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)

    @patch("src.batch_main.comment_generator")
    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_only_unreadable_oversized_pdfs_do_not_stop_the_run(
        self, mock_drive, mock_sheets, mock_reader, mock_gen,
    ):
        """文字を読み取れず PDF ごと渡すにも大きすぎる PDF しかないときは、止めずに
        空の準備結果を返す（止めると添付資料のコピーも含め毎回止まり続ける）。"""
        from src.comment_generator import UnreadablePdfError

        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "001-01-0【B3】実践事例_スキャン.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_legacy_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.return_value = b"%PDF-1.4 big scan"
        mock_reader.extract_text.return_value = ""
        mock_gen.document_base64_for.side_effect = UnreadablePdfError("20MB 超")

        items = batch_main.step1_prepare(_make_profile(), test_count=0)

        self.assertEqual(items, [])
        skips = json.loads((batch_main.LOGS_DIR / "batch_step1_skips.json").read_text())
        self.assertEqual([s["reason"] for s in skips], ["empty_text_extraction"])

    @patch("src.batch_main.pdf_reader")
    @patch("src.batch_main.sheets_client")
    @patch("src.batch_main.drive_client")
    def test_download_failures_stop_and_point_to_an_existing_skips_file(
        self, mock_drive, mock_sheets, mock_reader,
    ):
        mock_drive.list_pdfs.return_value = [
            {"id": "id_1", "name": "001-01-0【B3】実践事例.pdf"},
        ]
        mock_sheets.get_processed_management_numbers.return_value = set()
        mock_sheets.get_legacy_management_numbers.return_value = set()
        mock_sheets.get_recorded_attachment_names.return_value = set()
        mock_drive.download_pdf.side_effect = OSError("network unreachable")

        with self.assertRaises(batch_main.BatchStateError) as ctx:
            batch_main.step1_prepare(_make_profile(), test_count=0)

        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertIn("network unreachable", str(ctx.exception))
        self.assertTrue((batch_main.LOGS_DIR / "batch_step1_skips.json").exists())


class TestResumeNotFoundAndListMode(unittest.TestCase):

    @patch("src.batch_main.report_warning")
    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_expired_batch_is_shown_in_the_run_summary(
        self, mock_sheets, mock_step3, mock_step4, mock_mark, mock_warn,
    ):
        """保持期間を過ぎて回収できないバッチは、処理し直すことを実行画面にも出す。"""
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_gone"]
        mock_sheets.get_batch_submitted_at.return_value = datetime(2026, 1, 5, 9, 0)
        mock_step3.side_effect = _not_found_error()
        with patch("src.batch_main.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 2, 4, 9, 0)  # 30 日後
            batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        mock_warn.assert_called_once()
        self.assertIn("msgbatch_gone", mock_warn.call_args.args[1])
        self.assertIn("2026-01-05", mock_warn.call_args.args[1])
        mock_sheets.append_batch_record.assert_called_once()

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_missing_batch_within_retention_stops_without_recording(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        """保持期間（29 日）内のバッチが見つからない（API キーのワークスペースを
        変えた等）なら、期限切れと記録して投入し直さず、理由と対処を示して止める。
        記録すると、まだ回収できる結果を捨てて二重に支払うことになる。"""
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_a", "msgbatch_b"]
        mock_sheets.get_batch_submitted_at.return_value = datetime(2026, 1, 5, 9, 0)
        mock_sheets.BATCH_STATE_SHEET_NAME = "_バッチ管理"
        mock_sheets.BATCH_STATE_EXPIRED = "期限切れ(結果喪失)"
        mock_step3.side_effect = _not_found_error()
        with patch("src.batch_main.datetime") as mock_dt, \
                self.assertRaises(batch_main.BatchStateError) as ctx:
            mock_dt.now.return_value = datetime(2026, 1, 20, 9, 0)  # 15 日後
            batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        message = str(ctx.exception)
        self.assertIn("msgbatch_a", message)
        self.assertIn("ANTHROPIC_API_KEY", message)
        self.assertIn("_バッチ管理", message)
        mock_sheets.append_batch_record.assert_not_called()
        mock_step4.assert_not_called()
        mock_mark.assert_not_called()
        # 1 件目で止まり、2 件目の回収には進まない
        self.assertEqual(mock_step3.call_count, 1)

    @patch("src.batch_main._mark_batches_done")
    @patch("src.batch_main.step4_generate_pdfs")
    @patch("src.batch_main.step3_wait_and_get_results")
    @patch("src.batch_main.sheets_client")
    def test_missing_batch_with_unknown_submission_time_stops(
        self, mock_sheets, mock_step3, mock_step4, mock_mark,
    ):
        """投入日時が分からない（記録の形式が読めない等）ときも安全側に止める。"""
        mock_sheets.get_open_batch_ids.return_value = ["msgbatch_a"]
        mock_sheets.get_batch_submitted_at.return_value = None
        mock_step3.side_effect = _not_found_error()
        with self.assertRaises(batch_main.BatchStateError) as ctx:
            batch_main._resume_open_batches(_make_profile(), poll_max_seconds=600)
        self.assertIn("投入日時不明", str(ctx.exception))
        mock_sheets.append_batch_record.assert_not_called()

    @patch("src.batch_main.discover.handle_list_mode")
    def test_quoted_list_keyword_runs_list_mode(self, mock_list):
        batch_main.run(batch_mode=True, target_folder=' "__list__" ')
        mock_list.assert_called_once()


if __name__ == "__main__":
    unittest.main()
