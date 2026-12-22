"""main.py のエントリポイントテスト：``--profile`` 引数のパースと
プロファイル経由での各 client 呼び出しを検証する。
``--target-folder`` 引数の自動検出モードもここでテストする。
"""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import httplib2
from googleapiclient.errors import HttpError

from src import comment_generator
from src import main as main_module
from src import sheets_client
from src.comment_generator import PermanentRunFailureError
from src.discover import DiscoveredContext
from src.errors import OperatorInputError
from src.profile import ProfileConfig
from src.sheets_client import MasterRecord, RecordedMains


def _make_profile(**overrides) -> ProfileConfig:
    """テスト用 ProfileConfig ファクトリ。"""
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


class TestArgparseProfile(unittest.TestCase):

    def test_default_profile_is_jissen_default(self):
        """``--profile`` ``--target-folder`` 両方省略時、``run()`` には
        ``profile_name=None`` / ``target_folder=None`` で渡り、``run()`` 内で
        ``jissen_default`` にフォールバックする（後方互換）。
        """
        with patch.object(sys, "argv", ["main.py"]), \
             patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertIsNone(kwargs["profile_name"])
        self.assertIsNone(kwargs["target_folder"])
        self.assertEqual(kwargs["test_count"], 0)

    def test_explicit_profile_passed_to_run(self):
        """``--profile jissen_2024_q3`` が ``run()`` に伝搬する。"""
        with patch.object(
            sys, "argv", ["main.py", "--profile", "jissen_2024_q3"],
        ), patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["profile_name"], "jissen_2024_q3")

    def test_test_count_passed_to_run(self):
        with patch.object(
            sys, "argv", ["main.py", "--test-count", "3"],
        ), patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["test_count"], 3)


def _install_run_mocks(
    mock_drive, mock_gen, mock_reader, mock_creator, mock_merger,
    *, pdf_files: list[dict],
    mock_sheets_client=None,
) -> None:
    """``main.run()`` の処理ループを 1 周以上回すための標準モック。

    ``mock_sheets_client`` が渡された場合、参加者マスター系のデフォルト戻り値
    （未登録扱いで AI 抽出値にフォールバック / メール未登録）も同時設定する。
    """
    mock_drive.list_pdfs.return_value = pdf_files
    mock_drive.download_pdf.return_value = b"%PDF-1.4 fake"
    mock_drive.upload_pdf_to_clinic_person.return_value = {
        "webViewLink": "https://drive.google.com/fake",
        "clinic_folder_id": "clinic_folder_fake",
    }
    mock_reader.extract_text.return_value = "PDFテキスト"
    # 文字を読み取れる PDF（PDF ごと渡さない）
    mock_gen.document_base64_for.return_value = None
    mock_gen.generate_comment_with_metadata.return_value = {
        "clinic_name": "山田歯科",
        "person_name": "田中太郎",
        "sample_title": "事例タイトル",
        "comment": "コメント本文",
    }
    mock_merger.make_output_filename.return_value = "out.pdf"
    if mock_sheets_client is not None:
        # 既定: マスター未登録 → AI 抽出値で代用 / メール未登録 → 宛先空で下書き
        mock_sheets_client.read_master_records.return_value = []
        mock_sheets_client.lookup_clinic_name.return_value = ""
        mock_sheets_client.lookup_email_by_clinic_and_person.return_value = ""
        # 既定: 出力一覧に記録済みのメイン・修正前の形式の行は無し
        mock_sheets_client.get_recorded_main_destinations.return_value = (
            RecordedMains(exact={}, legacy={})
        )
        mock_sheets_client.get_legacy_management_numbers.return_value = set()




class TestRunUsesProfile(unittest.TestCase):
    """``run()`` がプロファイルから入力フォルダ・出力フォルダ・シートを受け取り、
    管理番号は PDF ファイル名先頭から抽出することを検証する。"""

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    @patch("src.main.ensure_fonts")
    def test_passes_profile_input_folder_to_drive_client(
        self,
        mock_ensure_fonts,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
    ):
        mock_load_profile.return_value = _make_profile(
            input_folder_id="profile_input_id",
        )
        mock_drive_client.list_pdfs.return_value = []

        main_module.run(test_count=0, profile_name="jissen_default")

        mock_drive_client.list_pdfs.assert_called_once_with(
            folder_id="profile_input_id",
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_passes_profile_sheet_name_to_append_record(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """プロファイルの ``output_sheet_name`` が ``append_output_record`` に伝搬する。"""
        mock_load_profile.return_value = _make_profile(
            output_sheet_name="実践事例_2024Q1_出力一覧",
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "001-01-0実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_2024_q1")

        call_kwargs = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(call_kwargs["sheet_name"], "実践事例_2024Q1_出力一覧")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_management_number_extracted_from_pdf_filename(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """管理番号は PDF ファイル名先頭のコード全体から抽出され、自動採番しない。"""
        mock_load_profile.return_value = _make_profile()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "012-03-4実践事例タイトル.pdf"},
                {"id": "id_2", "name": "012-03-5_別の事例.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        mgmt_nums = [
            c.kwargs["management_number"]
            for c in mock_sheets_client.append_output_record.call_args_list
        ]
        self.assertEqual(mgmt_nums, ["012-03-4", "012-03-5"])

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_unextractable_filename_is_skipped_with_warning(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """先頭が管理番号でないファイルはスキップされ、warning が出る（増分処理）。

        管理番号を持たない PDF は重複検知が原理的に不可能なため、毎回再処理
        せずスキップして可視化する（Q1=B / fail-loud）。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "管理番号なし.pdf"}],
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")

        # スキップされるため append / download / Claude 呼び出しは一切なし
        mock_sheets_client.append_output_record.assert_not_called()
        mock_drive_client.download_pdf.assert_not_called()
        mock_gen.generate_comment_with_metadata.assert_not_called()
        # warning にファイル名が含まれる（サイレントにしない）
        joined = "\n".join(log_ctx.output)
        self.assertIn("管理番号なし.pdf", joined)


class TestRunIncrementalDedup(unittest.TestCase):
    """``run()`` の増分処理（重複検知）。

    管理番号をキーに、出力一覧シートに既存の PDF は download / Claude API
    呼び出しの前に無条件でスキップする（bypass なし）。再処理が必要な場合は
    出力一覧シートの該当行を手動削除すれば、その管理番号は次回実行で再処理
    される。
    """

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_processed_pdf_is_skipped_before_download(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """処理済み管理番号の PDF はスキップされ、download / Claude を呼ばない。"""
        mock_load_profile.return_value = _make_profile()
        # 001-01-0 は処理済み、001-01-1 は新規
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "001-01-0",
        }
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0既存.pdf"},
                {"id": "id_2", "name": "001-01-1新規.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 新規 1 件だけ処理される
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 1)
        appended = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(appended["management_number"], "001-01-1")
        # download は新規 1 件分のみ（処理済みは download すらしない＝コスト削減）
        self.assertEqual(mock_drive_client.download_pdf.call_count, 1)
        mock_drive_client.download_pdf.assert_called_once_with("id_2")
        # 重複判定は出力シート単位
        mock_sheets_client.get_processed_management_numbers.assert_called_once_with(
            sheet_name="出力一覧",
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_all_processed_pdfs_are_skipped_unconditionally(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """全 PDF が処理済みなら無条件でスキップされ、download / Claude を呼ばない。

        重複スキップに bypass はない。再処理は出力シートの行を手動削除して行う。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "001-01-0",
            "001-01-1",
        }
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0既存.pdf"},
                {"id": "id_2", "name": "001-01-1既存.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 処理済みは無条件スキップ → append / download / Claude は一切なし
        mock_sheets_client.append_output_record.assert_not_called()
        mock_drive_client.download_pdf.assert_not_called()
        mock_gen.generate_comment_with_metadata.assert_not_called()

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_test_count_applies_to_new_targets_only(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """``test_count`` は重複・管理番号なしを除外した新規 PDF に適用される。"""
        mock_load_profile.return_value = _make_profile()
        # 001-01-0 は処理済み。新規候補は 001-01-1 / 001-01-2 / 001-01-3。
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "001-01-0",
        }
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_0", "name": "001-01-0既存.pdf"},
                {"id": "id_x", "name": "管理番号なし.pdf"},
                {"id": "id_1", "name": "001-01-1新規.pdf"},
                {"id": "id_2", "name": "001-01-2新規.pdf"},
                {"id": "id_3", "name": "001-01-3新規.pdf"},
            ],
        )

        with self.assertLogs("jissen_comment", level="WARNING"):
            main_module.run(test_count=2, profile_name="jissen_default")

        # test_count=2 → 新規候補（3 件）の先頭 2 件のみ処理
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)
        mgmt_nums = [
            c.kwargs["management_number"]
            for c in mock_sheets_client.append_output_record.call_args_list
        ]
        self.assertEqual(mgmt_nums, ["001-01-1", "001-01-2"])


class TestRunAttachmentPassthrough(unittest.TestCase):
    """``run()`` の添付資料パススルー（AI 処理せず出力へコピー）。

    ファイル名に「【添付資料】」を含む PDF は実践事例の補足資料であり、
    AI 処理（テキスト抽出 / Claude API / コメントページ生成 / 結合）を
    一切せず、メイン実践事例 PDF（``X-0``）と同じ ``<医院名>/<個人名>/``
    フォルダへ元ファイル名のままコピーする（添付資料は ``X-1``, ``X-2``…）。
    出力一覧シートにも記録する。
    """

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_copied_to_same_folder_as_main(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """添付資料（001-01-1）はメイン（001-01-0）と同じ医院/個人フォルダにコピーされる。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足データ.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # upload は 2 回（メイン + 添付資料）。両方とも同じ医院番号 001 + 同じ
        # AI 抽出医院名で呼ばれ、find_or_create_clinic_folder が同じ
        # 医院フォルダへ合流させる（P-019）。
        self.assertEqual(
            mock_drive_client.upload_pdf_to_clinic_person.call_count, 2
        )
        for call in mock_drive_client.upload_pdf_to_clinic_person.call_args_list:
            self.assertEqual(call.kwargs["clinic_number"], "001")
            self.assertEqual(call.kwargs["clinic_name"], "山田歯科")
            self.assertEqual(call.kwargs["person_name"], "田中太郎")
            self.assertEqual(
                call.kwargs["output_root_folder_id"], "output_folder_yyy"
            )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_not_sent_to_claude_api(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """添付資料は Claude API に投げられない（generate_comment_with_metadata
        がメイン分しか呼ばれず、添付資料のファイル名では呼ばれない）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足データ.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # Claude API はメイン 1 件分のみ
        self.assertEqual(mock_gen.generate_comment_with_metadata.call_count, 1)
        called_filenames = [
            c.kwargs["pdf_filename"]
            for c in mock_gen.generate_comment_with_metadata.call_args_list
        ]
        self.assertNotIn(
            "001-01-1【添付資料】補足データ.pdf", called_filenames
        )
        # コメントページ生成・マージも添付資料に対しては行われない（メイン1件分のみ）
        self.assertEqual(mock_creator.create_comment_page.call_count, 1)
        self.assertEqual(mock_merger.merge_pdfs.call_count, 1)

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_recorded_in_sheet_with_prefix(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """添付資料は出力一覧シートに「【添付資料】<元名>」で記録される。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足データ.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # append は 2 回。添付資料行は sample_name が「【添付資料】<元名>」、
        # 管理番号は添付資料自身のコード、医院名・個人名はメインと同じ。
        # G 列（元ファイル名）はそれぞれのファイル名。
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)
        main_call = mock_sheets_client.append_output_record.call_args_list[0]
        self.assertEqual(main_call.kwargs["source_file_name"], "001-01-0実践事例.pdf")
        att_call = mock_sheets_client.append_output_record.call_args_list[1]
        self.assertEqual(
            att_call.kwargs["sample_name"],
            "【添付資料】001-01-1【添付資料】補足データ.pdf",
        )
        self.assertEqual(att_call.kwargs["management_number"], "001-01-1")
        self.assertEqual(
            att_call.kwargs["source_file_name"], "001-01-1【添付資料】補足データ.pdf",
        )
        self.assertEqual(att_call.kwargs["clinic_name"], "山田歯科")
        self.assertEqual(att_call.kwargs["person_name"], "田中太郎")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_output_filename_is_original(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """添付資料の出力ファイル名は元のまま（make_output_filename を使わない）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足データ.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 添付資料 upload の file_name は元ファイル名そのまま
        att_upload = mock_drive_client.upload_pdf_to_clinic_person.call_args_list[1]
        self.assertEqual(
            att_upload.kwargs["file_name"],
            "001-01-1【添付資料】補足データ.pdf",
        )
        # make_output_filename は添付資料には使われない（メイン1件分のみ）
        self.assertEqual(mock_merger.make_output_filename.call_count, 1)

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_without_main_is_pending_not_error(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """メイン（X-0）がこの実行にも出力一覧にも無い添付資料は「添付保留」。

        エラーにはせず、WARNING でメインの管理番号（X-0）を示す。完了マーカーは
        「エラー 0件」のまま「添付保留 1件」を別枠で示す。参加者マスターの番号
        から個人を推定しない（別の番号体系のため、誤った人のフォルダに入る）。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_attachment_names.return_value = set()
        # 添付資料 002-02-1 のメイン 002-02-0 は入力にも出力一覧にも無い
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "002-02-1【添付資料】補足.pdf"},
            ],
        )

        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")

        # メイン 1 件だけ append、保留の添付資料は append されない
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 1)
        appended = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(appended["management_number"], "001-01-0")
        # 保留の添付資料は download されない（メイン不在判定が先）
        mock_drive_client.download_pdf.assert_called_once_with("id_main")
        mock_sheets_client.lookup_participant_by_management_number.assert_not_called()
        warnings = [r.getMessage() for r in log_ctx.records if r.levelname == "WARNING"]
        self.assertIn(
            "添付資料を保留（エラーではありません）: 対応するメイン実践事例"
            "（管理番号 002-02-0）が出力一覧「出力一覧」にまだありません。"
            "メインを同じ入力フォルダに入れて再実行すると自動でコピーされます: "
            "002-02-1【添付資料】補足.pdf",
            warnings,
        )
        summary_lines = [r.getMessage() for r in log_ctx.records if "成功: " in r.getMessage()]
        self.assertIn("添付保留: 1件", summary_lines[-1])
        self.assertIn("エラー: 0件", summary_lines[-1])
        marker = mock_sheets_client.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(
            marker, "成功 1件 / エラー 0件 / スキップ 0件 / 添付保留 1件",
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_with_processed_mgmt_number_skipped(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """記録済みマーカーを持つ添付資料はスキップされる。

        重複判定は「その添付資料自体が ``【添付資料】<元名>`` で出力一覧
        シートに記録済みか」で行う（メインの管理番号共有 dedup による
        恒久ロストの防止）。
        """
        mock_load_profile.return_value = _make_profile()
        # 001-01-0 は前回処理済みで、添付資料も前回コピー済み（記録あり）
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "001-01-0",
        }
        mock_sheets_client.get_recorded_attachment_names.return_value = {
            "【添付資料】001-01-1【添付資料】補足.pdf",
        }
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # メインも添付資料も処理済みスキップ → append / download なし
        mock_sheets_client.append_output_record.assert_not_called()
        mock_drive_client.download_pdf.assert_not_called()

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_test_count_does_not_apply_to_attachments(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """``test_count`` はメイン PDF にのみ適用される。添付資料は対応する
        メインがこの実行で処理されていれば test_count に関わらずコピーされる。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_m1", "name": "001-01-0実践事例.pdf"},
                {"id": "id_m2", "name": "001-02-0実践事例.pdf"},
                {"id": "id_a1", "name": "001-01-1【添付資料】補足.pdf"},
            ],
        )

        # test_count=1 → メインは 001-01-0 のみ処理。添付資料 001-01-1 は
        # 対応メイン（001-01-0）が処理されたのでコピーされる。
        main_module.run(test_count=1, profile_name="jissen_default")

        # append は 2 回（メイン 001-01-0 + 添付資料 001-01-1）
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)
        mgmt_nums = [
            c.kwargs["management_number"]
            for c in mock_sheets_client.append_output_record.call_args_list
        ]
        self.assertEqual(mgmt_nums, ["001-01-0", "001-01-1"])


class TestRunClinicNumberFolder(unittest.TestCase):
    """``run()`` の医院番号付きフォルダ名 + 医院フォルダURLシート記録。

    医院フォルダ名は ``<医院番号>_<医院名>``（医院番号 = 管理番号の先頭
    セグメント）。医院フォルダURLシート（``<出力シート名>_医院``）に
    医院番号 / 医院名 / フォルダURL を記録し、同一医院は 1 行のみ。
    """

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_clinic_number_and_name_passed_separately(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gen, mock_reader, mock_creator, mock_merger, mock_ensure_fonts,
    ):
        """``upload_pdf_to_clinic_person`` に医院番号と医院名が別引数で渡る
        （P-019: 医院フォルダの識別は医院番号のみ、医院名は AI 抽出の生の値）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        upload_kwargs = (
            mock_drive_client.upload_pdf_to_clinic_person.call_args.kwargs
        )
        # 医院番号は別引数として 012、医院名は AI 抽出の生の値（プレフィックス無し）
        self.assertEqual(upload_kwargs["clinic_number"], "012")
        self.assertEqual(upload_kwargs["clinic_name"], "山田歯科")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_clinic_folder_url_recorded_in_clinic_sheet(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gen, mock_reader, mock_creator, mock_merger, mock_ensure_fonts,
    ):
        """医院フォルダURLシート（``<出力シート名>_医院``）に医院が記録される。"""
        mock_load_profile.return_value = _make_profile(output_sheet_name="出力一覧")
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_drive_client.upload_pdf_to_clinic_person.return_value = {
            "webViewLink": "https://drive.google.com/fake",
            "clinic_folder_id": "clinic_xyz",
        }
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )
        mock_drive_client.upload_pdf_to_clinic_person.return_value = {
            "webViewLink": "https://drive.google.com/fake",
            "clinic_folder_id": "clinic_xyz",
        }

        main_module.run(test_count=0, profile_name="jissen_default")

        # 医院シート名は <出力シート名>_医院
        snapshot_call = (
            mock_sheets_client.get_recorded_clinic_numbers.call_args.kwargs
        )
        self.assertEqual(snapshot_call["sheet_name"], "出力一覧_医院")
        # append_clinic_folder_record が医院番号 / 医院名 / フォルダURL で呼ばれる
        rec_call = mock_sheets_client.append_clinic_folder_record.call_args.kwargs
        self.assertEqual(rec_call["clinic_number"], "012")
        self.assertEqual(rec_call["clinic_name"], "山田歯科")
        self.assertEqual(
            rec_call["clinic_folder_url"],
            "https://drive.google.com/drive/folders/clinic_xyz",
        )
        self.assertEqual(rec_call["sheet_name"], "出力一覧_医院")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_same_clinic_recorded_only_once(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gen, mock_reader, mock_creator, mock_merger, mock_ensure_fonts,
    ):
        """同一医院番号の PDF が複数あっても医院シートには 1 行のみ記録される。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        # 医院番号 005 が 2 件、007 が 1 件
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "005-01-0実践事例A.pdf"},
                {"id": "id_2", "name": "005-01-1実践事例B.pdf"},
                {"id": "id_3", "name": "007-02-0実践事例C.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # append_clinic_folder_record は医院番号ごとに 1 回（005 と 007）
        recorded = [
            c.kwargs["clinic_number"]
            for c in mock_sheets_client.append_clinic_folder_record.call_args_list
        ]
        self.assertEqual(sorted(recorded), ["005", "007"])

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_already_recorded_clinic_is_not_appended_again(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gen, mock_reader, mock_creator, mock_merger, mock_ensure_fonts,
    ):
        """医院シートに既に記録済みの医院番号は再追記されない（スナップショット）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        # 医院番号 012 は前回実行で既に医院シートに記録済み
        mock_sheets_client.get_recorded_clinic_numbers.return_value = {"012"}
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 出力一覧シートには記録されるが、医院シートには追記されない
        mock_sheets_client.append_output_record.assert_called_once()
        mock_sheets_client.append_clinic_folder_record.assert_not_called()

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_uses_same_clinic_number(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gen, mock_reader, mock_creator, mock_merger, mock_ensure_fonts,
    ):
        """添付資料もメインと同じ医院番号 + 医院名で
        ``upload_pdf_to_clinic_person`` が呼ばれる（同じ医院フォルダへ合流、P-019）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "088-01-0実践事例.pdf"},
                {"id": "id_att", "name": "088-01-1【添付資料】補足.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # メイン・添付資料ともに同じ医院番号 088 + 同じ医院名で呼ばれる
        for call in mock_drive_client.upload_pdf_to_clinic_person.call_args_list:
            self.assertEqual(call.kwargs["clinic_number"], "088")
            self.assertEqual(call.kwargs["clinic_name"], "山田歯科")
        # 出力一覧シートの医院名列は AI 抽出値（医院番号なし）
        for call in mock_sheets_client.append_output_record.call_args_list:
            self.assertEqual(call.kwargs["clinic_name"], "山田歯科")


class TestRunMasterSheetIntegration(unittest.TestCase):
    """``run()`` の参加者マスター統合（医院名標準化 + Gmail 下書き作成）。

    PDF アップロード成功後 + シート追記後、参加者マスターシートから
    管理番号でメールアドレスを引き Gmail 下書きを作成する。CC は使わない。
    医院名は管理番号 prefix（医院番号）で標準表記を引き、未登録なら AI
    抽出値で代用 + 警告ログ。メール未登録時は下書きスキップ + 警告ログ。
    例外時は処理を止めず次の PDF へ進む（fail-soft）。
    """

    def _master_record(
        self, management_number, clinic_name, email,
        participant_name="田中太郎", venue="",
    ):
        """テスト用 MasterRecord。

        ``management_number`` は ``xxx-yy`` 形式（例 ``012-03``）で渡す。
        医院コードは property で先頭セグメントから派生する。
        ``participant_name`` のデフォルトは ``_install_run_mocks`` の AI
        抽出名と一致させ、突合がヒットするようにしてある。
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
    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_gmail_draft_created_with_master_email_no_cc(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """管理番号 hit → TO=マスターのメール、CC=None で create_draft。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = [
            self._master_record(
                "012-03", "標準医院名", "tanaka@example.com",
            ),
        ]
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        mock_gmail_client.create_draft.assert_called_once()
        kwargs = mock_gmail_client.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "tanaka@example.com")
        self.assertIsNone(kwargs["cc_email"])  # CC は使わない
        self.assertEqual(kwargs["person_name"], "田中太郎")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_clinic_name_from_master_replaces_ai_value(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """医院名 lookup hit → マスター標準名でフォルダ作成・シート記録。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = [
            self._master_record("012-03", "標準医院名", "t@example.com"),
        ]
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # AI 抽出値は「山田歯科」だが、フォルダ作成・出力シート行・医院シート行
        # すべて「標準医院名」（マスターの値）に統一される
        upload_kwargs = mock_drive_client.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload_kwargs["clinic_name"], "標準医院名")
        append_kwargs = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(append_kwargs["clinic_name"], "標準医院名")
        rec_kwargs = mock_sheets_client.append_clinic_folder_record.call_args.kwargs
        self.assertEqual(rec_kwargs["clinic_name"], "標準医院名")

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_clinic_name_falls_back_to_ai_with_warning(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """医院名 lookup ミス → AI 抽出値で代用 + 警告ログ（PDF 処理は続行）。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = []  # マスター空
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")

        # AI 抽出値「山田歯科」がフォルダ命名・シート列に伝搬する
        upload_kwargs = mock_drive_client.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(upload_kwargs["clinic_name"], "山田歯科")
        append_kwargs = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(append_kwargs["clinic_name"], "山田歯科")
        # 警告ログには医院番号と AI 抽出値が含まれる
        joined = "\n".join(log_ctx.output)
        self.assertIn("参加者マスター未登録", joined)
        self.assertIn("012", joined)
        # PII ログマスク（PR-5）: 医院名は先頭1文字+＊で伏せられる
        self.assertIn("山＊", joined)
        self.assertNotIn("山田歯科", joined)

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_draft_created_with_empty_to_when_email_unregistered(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """メール lookup ミス → 宛先空で create_draft 呼ばれる + 警告ログ。

        手動で宛先を入れてもらうための運用前提。誤発送防止と見落とし防止を
        両立させる（PDF 処理は引き続き完了する）。
        """
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = []  # 未登録
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[{"id": "id_1", "name": "012-03-4実践事例.pdf"}],
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")

        # create_draft は呼ばれる（宛先空で）
        mock_gmail_client.create_draft.assert_called_once()
        kwargs = mock_gmail_client.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "")
        self.assertEqual(kwargs["person_name"], "田中太郎")
        # 警告ログに「メール未ヒット → 宛先空で下書き予定」 + 医院管理番号が含まれる
        joined = "\n".join(log_ctx.output)
        self.assertIn("メール未ヒット", joined)
        self.assertIn("012", joined)
        # PDF アップロード・シート追記は通常通り完了する（fail-soft）
        mock_drive_client.upload_pdf_to_clinic_person.assert_called_once()
        mock_sheets_client.append_output_record.assert_called_once()

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_draft_creation_exception_does_not_stop_processing(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """create_draft が例外を投げても次の PDF に進む（fail-soft）。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = [
            self._master_record("001-01", "三浦歯科医院", "p1@example.com"),
            self._master_record("002-01", "山本歯科", "p2@example.com"),
        ]
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        # create_draft は最初の呼び出しで例外
        mock_gmail_client.create_draft.side_effect = [
            RuntimeError("Gmail API down"),
            "draft_ok_2",
        ]
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0実践事例.pdf"},
                {"id": "id_2", "name": "002-01-0実践事例.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 両方の PDF が処理される（最初の Gmail 失敗で停止しない）
        self.assertEqual(mock_drive_client.upload_pdf_to_clinic_person.call_count, 2)
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)
        # create_draft は両方の PDF で呼ばれる
        self.assertEqual(mock_gmail_client.create_draft.call_count, 2)

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_master_records_read_once_for_whole_run(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """read_master_records はループ前に 1 回だけ呼ばれる（ループ内で再読しない）。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = []
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0実践事例A.pdf"},
                {"id": "id_2", "name": "002-01-0実践事例B.pdf"},
                {"id": "id_3", "name": "003-01-0実践事例C.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 3 件処理しても read_master_records は 1 回だけ
        self.assertEqual(mock_sheets_client.read_master_records.call_count, 1)

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_path_also_creates_gmail_draft(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """添付資料経路の PDF も同じメールアドレスのグループにまとめられる。

        メイン PDF + 添付資料 PDF が同じ個人 (=同じメールアドレス) のものなら、
        個別に下書きを作らず 1 通の下書きに両方添付される。
        """
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = [
            self._master_record("001-01", "三浦歯科医院", "tanaka@example.com"),
        ]
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[
                {"id": "id_m", "name": "001-01-0実践事例.pdf"},
                {"id": "id_a", "name": "001-01-0【添付資料】補足.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # メイン + 添付資料が同じ tanaka@example.com に集約 → 下書きは 1 通
        mock_gmail_client.create_draft.assert_called_once()
        kwargs = mock_gmail_client.create_draft.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "tanaka@example.com")
        self.assertEqual(kwargs["person_name"], "田中太郎")
        self.assertIsNone(kwargs["cc_email"])
        # 添付ファイルは 2 件（メイン PDF + 添付資料 PDF）
        self.assertEqual(len(kwargs["pdf_paths"]), 2)

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.gmail_client")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_master_records_shared_with_attachment_path(
        self, mock_load_profile, mock_drive_client, mock_sheets_client,
        mock_gmail_client, mock_gen, mock_reader, mock_creator, mock_merger,
        mock_ensure_fonts,
    ):
        """master_records は 1 回読み込みでメイン + 添付資料経路で共有される。"""
        from src import sheets_client as real_sheets_client

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        mock_sheets_client.read_master_records.return_value = [
            self._master_record("001-01", "三浦歯科医院", "tanaka@example.com"),
        ]
        mock_sheets_client.lookup_clinic_name.side_effect = (
            lambda recs, cn: real_sheets_client.lookup_clinic_name(recs, cn)
        )
        mock_sheets_client.lookup_email_by_clinic_and_person.side_effect = (
            lambda recs, cn, pn: real_sheets_client.lookup_email_by_clinic_and_person(recs, cn, pn)
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            pdf_files=[
                {"id": "id_m", "name": "001-01-0実践事例.pdf"},
                {"id": "id_a", "name": "001-01-0【添付資料】補足.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # メイン + 添付資料 = 2 件処理しても read_master_records は 1 回のみ
        self.assertEqual(mock_sheets_client.read_master_records.call_count, 1)


class TestArgparseTargetFolder(unittest.TestCase):
    """``--target-folder`` 引数のパースと ``--profile`` との排他制御。"""

    def test_target_folder_passed_to_run(self):
        """``--target-folder 2024_Q1`` が ``run()`` に伝搬する。"""
        with patch.object(
            sys, "argv", ["main.py", "--target-folder", "2024_Q1_実践事例"],
        ), patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "2024_Q1_実践事例")
        self.assertIsNone(kwargs["profile_name"])

    def test_target_folder_list_marker_passed(self):
        """``--target-folder __list__`` は run() にそのまま渡る（run 内で分岐）。"""
        with patch.object(
            sys, "argv", ["main.py", "--target-folder", "__list__"],
        ), patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "__list__")

    def test_profile_and_target_folder_are_mutually_exclusive(self):
        """``--profile`` と ``--target-folder`` の同時指定は argparse がエラー終了。"""
        with patch.object(
            sys, "argv",
            ["main.py", "--profile", "jissen_2024_q1",
             "--target-folder", "anything"],
        ):
            with self.assertRaises(SystemExit):
                main_module.main()

    def test_test_count_passes_alongside_target_folder(self):
        with patch.object(
            sys, "argv",
            ["main.py", "--target-folder", "x", "--test-count", "7"],
        ), patch.object(main_module, "run") as mock_run:
            main_module.main()
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs["target_folder"], "x")
        self.assertEqual(kwargs["test_count"], 7)


class TestRunListMode(unittest.TestCase):
    """``--target-folder __list__`` で候補列挙して即終了する。"""

    @patch("src.main.drive_client")
    @patch("src.main.sheets_client")
    @patch("src.discover.list_target_folder_names")
    @patch("src.main.ensure_fonts")
    def test_list_mode_returns_before_processing(
        self,
        mock_ensure_fonts,
        mock_list_names,
        mock_sheets_client,
        mock_drive_client,
    ):
        """``__list__`` モードは ``list_target_folder_names`` を呼んだ後 return。

        - ``ensure_fonts`` は呼ばれない（フォント DL は不要）
        - ``drive_client.list_pdfs`` は呼ばれない
        - ``sheets_client.append_output_record`` も呼ばれない
        """
        mock_list_names.return_value = ["a", "b"]

        with patch("src.config.DRIVE_INPUT_ROOT", "fake_root_id"):
            main_module.run(target_folder="__list__")

        mock_list_names.assert_called_once_with("fake_root_id")
        mock_ensure_fonts.assert_not_called()
        mock_drive_client.list_pdfs.assert_not_called()
        mock_sheets_client.append_output_record.assert_not_called()

    @patch("src.main.drive_client")
    @patch("src.main.sheets_client")
    @patch("src.discover.list_target_folder_names")
    @patch("src.main.ensure_fonts")
    def test_list_mode_returns_when_input_root_not_set(
        self,
        mock_ensure_fonts,
        mock_list_names,
        mock_sheets_client,
        mock_drive_client,
    ):
        """DRIVE_INPUT_ROOT が空なら OperatorInputError（緑の空振りで終わらせない）。"""
        with patch("src.config.DRIVE_INPUT_ROOT", ""):
            with self.assertRaises(OperatorInputError) as cm:
                main_module.run(target_folder="__list__")

        self.assertIn("DRIVE_INPUT_ROOT", str(cm.exception))
        mock_list_names.assert_not_called()
        mock_drive_client.list_pdfs.assert_not_called()


class TestRunUsesTargetFolder(unittest.TestCase):
    """``--target-folder`` 指定時、``resolve_context`` 経由で設定が解決される。"""

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.resolve_context")
    def test_target_folder_resolves_context_and_uses_it(
        self,
        mock_resolve_context,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """``target_folder`` 指定時、``discover.resolve_context`` が呼ばれ、
        その戻り値の各 ID / シート名が ``drive_client`` / ``sheets_client``
        に正しく伝搬する。管理番号はファイル名先頭から抽出する。
        """
        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="2024_Q1_実践事例",
            input_folder_id="auto_input_id",
            output_folder_id="auto_output_id",
            output_sheet_name="2024_Q1_実践事例",
            master_sheet_name="参加者マスター(2024_Q1_実践事例)",
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "007-08-9実践事例.pdf"}],
        )
        # target_folder モードは master_sheet_strict=True なので、空マスターだと
        # HARD FAIL する。本テストは context 解決の伝搬を見るのが目的なので
        # ダミー 1 行で HARD FAIL を回避する。
        from src.sheets_client import MasterRecord
        mock_sheets_client.read_master_records.return_value = [
            MasterRecord(
                management_number="007-08",
                clinic_name="標準医院名",
                participant_name="田中太郎",
                venue="",
                email="t@example.com",
            ),
        ]

        with patch("src.config.DRIVE_INPUT_ROOT", "input_root"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "output_root"), \
             patch("src.config.SPREADSHEET_ID", "sheet_xxx"):
            main_module.run(test_count=0, target_folder="2024_Q1_実践事例")

        # resolve_context が target_folder と 3 つの ROOT/ID で呼ばれた
        resolve_kwargs = mock_resolve_context.call_args.kwargs
        self.assertEqual(resolve_kwargs["target_folder"], "2024_Q1_実践事例")
        self.assertEqual(resolve_kwargs["input_root_id"], "input_root")
        self.assertEqual(resolve_kwargs["output_root_id"], "output_root")
        self.assertEqual(resolve_kwargs["spreadsheet_id"], "sheet_xxx")

        # drive_client.list_pdfs が context の input_folder_id を受け取る
        mock_drive_client.list_pdfs.assert_called_once_with(
            folder_id="auto_input_id",
        )

        # sheets_client.append_output_record が context のシート名と
        # ファイル名抽出の管理番号を受ける
        sheets_kwargs = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(sheets_kwargs["sheet_name"], "2024_Q1_実践事例")
        self.assertEqual(sheets_kwargs["management_number"], "007-08-9")

        # target_folder モードは事前チェック済みのタブを読むだけ（自動作成しない）
        mock_sheets_client.read_master_records.assert_called_once_with(
            sheet_name="参加者マスター(2024_Q1_実践事例)",
            create_if_missing=False,
        )

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    @patch("src.discover.resolve_context")
    @patch("src.main.ensure_fonts")
    def test_target_folder_overrides_profile(
        self,
        mock_ensure_fonts,
        mock_resolve_context,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
    ):
        """``target_folder`` 指定時は ``load_profile`` は呼ばれない（profile より優先）。"""
        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="x",
            input_folder_id="x_in",
            output_folder_id="x_out",
            output_sheet_name="x",
            master_sheet_name="参加者マスター(x)",
        )
        mock_drive_client.list_pdfs.return_value = []

        with patch("src.config.DRIVE_INPUT_ROOT", "ir"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "or"), \
             patch("src.config.SPREADSHEET_ID", "sid"):
            main_module.run(
                test_count=0,
                profile_name=None,
                target_folder="x",
            )

        mock_load_profile.assert_not_called()
        mock_resolve_context.assert_called_once()

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    @patch("src.discover.resolve_context")
    @patch("src.main.ensure_fonts")
    def test_no_target_folder_no_profile_uses_jissen_default(
        self,
        mock_ensure_fonts,
        mock_resolve_context,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
    ):
        """両引数省略時は ``load_profile("jissen_default")`` が呼ばれる（既存挙動）。"""
        mock_load_profile.return_value = _make_profile()
        mock_drive_client.list_pdfs.return_value = []

        main_module.run(test_count=0)

        mock_load_profile.assert_called_once_with("jissen_default")
        mock_resolve_context.assert_not_called()


class TestCreateGroupedDraftsForRun(unittest.TestCase):
    """F-06 / pdf_paths 型 回帰防止: グループ化 + 下書き作成の挙動。"""

    def _items(self, *triples):
        """``[(email, person_name, pdf_path), ...]`` を draft_items に変換。"""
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
    def test_single_person_single_email_uses_name_as_is(self):
        gmail = MagicMock()
        items = self._items(("a@example.com", "山田太郎", "/tmp/a.pdf"))
        main_module._create_grouped_drafts_for_run(items, gmail)
        gmail.create_draft.assert_called_once()
        call = gmail.create_draft.call_args
        self.assertEqual(call.kwargs["person_name"], "山田太郎")
        self.assertEqual(call.kwargs["pdf_paths"], ["/tmp/a.pdf"])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_multiple_persons_same_email_uses_combined_name(self):
        """同一メール × 別人 → 'X ほかN名' 形式 + WARNING。"""
        gmail = MagicMock()
        items = self._items(
            ("shared@example.com", "山田太郎", "/tmp/a.pdf"),
            ("shared@example.com", "鈴木花子", "/tmp/b.pdf"),
        )
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            main_module._create_grouped_drafts_for_run(items, gmail)
        gmail.create_draft.assert_called_once()
        call = gmail.create_draft.call_args
        # sorted set なので 鈴木花子 < 山田太郎 の順だが、安定して "ほか1名" を含む
        self.assertIn("ほか1名", call.kwargs["person_name"])
        self.assertEqual(
            sorted(call.kwargs["pdf_paths"]), ["/tmp/a.pdf", "/tmp/b.pdf"]
        )
        self.assertTrue(any("異なる個人名" in m for m in cm.output))

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_empty_email_creates_separate_draft_with_list_pdf_paths(self):
        """メール空 → 項目ごとに 1 通、pdf_paths は list でラップされる。"""
        gmail = MagicMock()
        items = self._items(("", "山田太郎", "/tmp/a.pdf"))
        main_module._create_grouped_drafts_for_run(items, gmail)
        gmail.create_draft.assert_called_once()
        call = gmail.create_draft.call_args
        self.assertEqual(call.kwargs["to_email"], "")
        # F: pdf_paths は list[Path] 型一貫性のためリストで渡す
        self.assertIsInstance(call.kwargs["pdf_paths"], list)
        self.assertEqual(call.kwargs["pdf_paths"], ["/tmp/a.pdf"])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_three_persons_same_email_says_hoka_2_mei(self):
        gmail = MagicMock()
        items = self._items(
            ("g@example.com", "山田太郎", "/tmp/a.pdf"),
            ("g@example.com", "鈴木花子", "/tmp/b.pdf"),
            ("g@example.com", "佐藤次郎", "/tmp/c.pdf"),
        )
        with self.assertLogs("jissen_comment", level="WARNING"):
            main_module._create_grouped_drafts_for_run(items, gmail)
        call = gmail.create_draft.call_args
        self.assertIn("ほか2名", call.kwargs["person_name"])


class TestGmailDraftsToggle(unittest.TestCase):
    """ENABLE_GMAIL_DRAFTS による下書き作成 ON/OFF（通常モード）。"""

    @staticmethod
    def _item():
        return {
            "email": "a@example.com",
            "person_name": "田中太郎",
            "pdf_path": "/tmp/x.pdf",
        }

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_drafts_skipped_when_disabled(self):
        """OFF のとき create_draft は一度も呼ばれない。"""
        mock_gmail = MagicMock()
        main_module._create_grouped_drafts_for_run([self._item()], mock_gmail)
        mock_gmail.create_draft.assert_not_called()

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_drafts_created_when_enabled(self):
        """ON のとき従来どおり create_draft が呼ばれる。"""
        mock_gmail = MagicMock()
        main_module._create_grouped_drafts_for_run([self._item()], mock_gmail)
        mock_gmail.create_draft.assert_called_once()


class TestRunFailFastOnPermanentError(unittest.TestCase):
    """ラン全体で恒久的に失敗する条件（クレジット残高不足 / 認証 / 権限）を
    検知したら、残り PDF を処理せずランを即停止する（無駄な API 呼び出し +
    エラーログの乱立を防ぐ）。本番で 49 件すべてが
    ``credit balance is too low`` の 400 になった事象への根本対処。

    PDF 固有の 400（プロンプト過大など）はラン全体を止めず、従来通り
    per-PDF で fail-soft（ログ + stats['error'] + continue）する。
    """

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_permanent_failure_halts_run_and_skips_remaining(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """2 件目で残高不足（恒久エラー）を検知したら、3 件目以降を処理しない。

        - 1 件目: 成功（API 呼び出し + download される）
        - 2 件目: ``PermanentRunFailureError`` → ランを停止
        - 3 件目: download / Claude を一切呼ばない（無駄打ちしない）
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-1新規.pdf"},
                {"id": "id_2", "name": "001-01-2新規.pdf"},
                {"id": "id_3", "name": "001-01-3新規.pdf"},
            ],
        )
        # main.py は PermanentRunFailureError / permanent_failure_message を
        # 直接 import 済み（comment_generator モジュールのモックに依存しない）。
        # 2 件目で恒久エラー（残高不足）を送出させる。
        success_meta = {
            "clinic_name": "山田歯科",
            "person_name": "田中太郎",
            "sample_title": "事例タイトル",
            "comment": "コメント本文",
        }
        mock_gen.generate_comment_with_metadata.side_effect = [
            success_meta,
            PermanentRunFailureError("credit balance is too low"),
        ]

        # 恒久エラーは run() の外へ再送出される（GHA ジョブを失敗させる）。
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            with self.assertRaises(PermanentRunFailureError):
                main_module.run(test_count=0, profile_name="jissen_default")

        # 3 件目は処理対象に入らない: Claude は 2 回だけ呼ばれる（成功 + 恒久）。
        self.assertEqual(
            mock_gen.generate_comment_with_metadata.call_count, 2,
        )
        # download も 2 件分（3 件目はダウンロードすらしない＝無駄打ちなし）。
        self.assertEqual(mock_drive_client.download_pdf.call_count, 2)
        downloaded_ids = [
            c.args[0] for c in mock_drive_client.download_pdf.call_args_list
        ]
        self.assertEqual(downloaded_ids, ["id_1", "id_2"])
        # 成功した 1 件だけがシートに記録される。
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 1)
        # 運用者向けの停止メッセージがログに出ている。
        joined = "\n".join(logs.output)
        self.assertIn("中止", joined)
        self.assertIn("残高", joined)

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_request_specific_400_does_not_halt_run(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """PDF 固有の 400（恒久ではない）は per-PDF fail-soft。ランは続行する。

        2 件目で一般的な ValueError（PDF 固有失敗の代理）が出ても、3 件目は
        通常通り処理される（download / Claude が呼ばれる）。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-1新規.pdf"},
                {"id": "id_2", "name": "001-01-2新規.pdf"},
                {"id": "id_3", "name": "001-01-3新規.pdf"},
            ],
        )
        success_meta = {
            "clinic_name": "山田歯科",
            "person_name": "田中太郎",
            "sample_title": "事例タイトル",
            "comment": "コメント本文",
        }
        # 2 件目だけ PDF 固有エラー（恒久ではない）。1・3 件目は成功。
        mock_gen.generate_comment_with_metadata.side_effect = [
            success_meta,
            ValueError("コメントが空です"),
            success_meta,
        ]

        main_module.run(test_count=0, profile_name="jissen_default")

        # 3 件すべて Claude に投げられる（恒久ではないので止めない）。
        self.assertEqual(
            mock_gen.generate_comment_with_metadata.call_count, 3,
        )
        self.assertEqual(mock_drive_client.download_pdf.call_count, 3)
        # 成功した 2 件（1・3 件目）がシートに記録される。
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)


class TestRunHardFailOnEmptyMasterInTargetFolderMode(unittest.TestCase):
    """target_folder モードで参加者マスタータブが不在 / 0 件のとき、PDF 処理
    ループに入る前に ``MasterSheetEmptyError`` で即停止し、出力一覧シートに
    「中止」マーカーを 1 行追記する。

    プロファイルモード（共有 ``参加者マスター`` を 1 枚使い回す既存運用）は
    ``master_sheet_strict=False`` なので、空マスターでも停止しない（既存挙動）。
    """

    def _master_record(
        self,
        management_number: str,
        clinic_name: str = "標準医院名",
        participant_name: str = "田中太郎",
        venue: str = "",
        email: str = "",
    ):
        from src.sheets_client import MasterRecord
        return MasterRecord(
            management_number=management_number,
            clinic_name=clinic_name,
            participant_name=participant_name,
            venue=venue,
            email=email,
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.resolve_context")
    def test_target_folder_mode_halts_when_master_emptied_mid_run(
        self,
        mock_resolve_context,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """事前チェック後にタブが空にされた → ループ前に停止。マーカーは書かない
        （停止理由は main() が GitHub の実行画面に表示する）。"""
        from src.discover import DiscoveredContext
        from src.run_common import MasterSheetEmptyError
        import src.main as main_module

        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="新人育成塾",
            input_folder_id="auto_in",
            output_folder_id="auto_out",
            output_sheet_name="新人育成塾",
            master_sheet_name="参加者マスター(新人育成塾)",
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "256-04-03【B3】読書_感想.pdf"}],
        )
        # 実行中に空になった状態を模擬
        mock_sheets_client.read_master_records.return_value = []

        with patch("src.config.DRIVE_INPUT_ROOT", "input_root"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "output_root"), \
             patch("src.config.SPREADSHEET_ID", "sheet_xxx"):
            with self.assertRaises(MasterSheetEmptyError) as cm:
                main_module.run(test_count=0, target_folder="新人育成塾")

        self.assertIn("参加者マスター(新人育成塾)", str(cm.exception))
        self.assertIn("同じ target_folder で再実行", str(cm.exception))
        # PDF download も Claude 呼び出しも append_output_record も
        # 一度も起きない（ループ前に止まる）
        mock_drive_client.download_pdf.assert_not_called()
        mock_gen.generate_comment_with_metadata.assert_not_called()
        mock_sheets_client.append_output_record.assert_not_called()
        # 「中止」マーカーも書かない（P-028 改訂: 停止理由は GitHub の実行画面へ）
        mock_sheets_client.append_completion_marker.assert_not_called()
        # タブの自動作成もしない
        mock_sheets_client.read_master_records.assert_called_once_with(
            sheet_name="参加者マスター(新人育成塾)", create_if_missing=False,
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_profile_mode_does_not_halt_on_empty_master(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """プロファイルモード（``master_sheet_strict=False``）はマスター空でも
        従来通り処理続行する（既存運用の後方互換性を維持）。
        """
        from src.profile import ProfileConfig
        import src.main as main_module

        mock_load_profile.return_value = ProfileConfig(
            name="jissen_default",
            display_name="既定",
            document_type="jissen_practice_case",
            period="default",
            input_folder_id="in_id",
            output_folder_id="out_id",
            output_sheet_name="出力一覧",
            master_sheet_name="参加者マスター",
            prompt_template="jissen_practice_case",
        )
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "007-08-9実践事例.pdf"}],
        )
        # マスターは空。だが strict=False なので停止しない。
        mock_sheets_client.read_master_records.return_value = []

        main_module.run(test_count=0, profile_name="jissen_default")

        # 通常通り Claude が呼ばれ、シートに 1 行追記される
        self.assertEqual(mock_gen.generate_comment_with_metadata.call_count, 1)
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 1)


class TestRunTimeBudget(unittest.TestCase):
    """実行時間バジェット（GHA 6h ジョブ kill による成果物ロスト防止）。"""

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_budget_exceeded_stops_loop_but_finishes_tail(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """バジェット到達でループを打ち切り、完了マーカーまで完走する。

        2 件目の処理前に deadline を超えるよう ``time.monotonic`` を進める。
        1 件目は処理済み、2 件目は未処理（再実行で拾われる）。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0事例.pdf"},
                {"id": "id_2", "name": "002-02-0事例.pdf"},
            ],
        )

        # 1 tick = 10 分。deadline チェック（ループ先頭）が 2 回目で超過する。
        clock = {"now": 0.0}

        def _fake_monotonic():
            clock["now"] += 600.0
            return clock["now"]

        with patch("src.main.time.monotonic", side_effect=_fake_monotonic):
            with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
                main_module.run(
                    test_count=0, profile_name="jissen_default",
                    max_runtime_minutes=15,
                )

        # 1 件目だけ処理され、2 件目は打ち切り
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 1)
        joined = "\n".join(log_ctx.output)
        self.assertIn("実行時間バジェット", joined)
        # 完了マーカーは「時間切れ部分完了」
        marker = mock_sheets_client.append_completion_marker.call_args.kwargs
        self.assertIn("時間切れ部分完了", marker["summary"])

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_zero_budget_disables_deadline(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0事例.pdf"},
                {"id": "id_2", "name": "002-02-0事例.pdf"},
            ],
        )
        main_module.run(
            test_count=0, profile_name="jissen_default",
            max_runtime_minutes=0,
        )
        self.assertEqual(mock_sheets_client.append_output_record.call_count, 2)


class TestRunGoogleAuthFailFast(unittest.TestCase):
    """Google 認証の恒久失敗（RefreshError）で即停止する。"""

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_refresh_error_halts_run_with_marker(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        from google.auth.exceptions import RefreshError as _RefreshError
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": f"id_{i}", "name": f"00{i}-01-0事例.pdf"}
                for i in range(1, 4)
            ],
        )
        mock_drive_client.download_pdf.side_effect = _RefreshError("expired")

        with self.assertRaises(PermanentRunFailureError) as cm:
            main_module.run(test_count=0, profile_name="jissen_default")

        # 元の RefreshError を __cause__ に残す（main() が Google トークンの案内を出す）
        self.assertIsInstance(cm.exception.__cause__, _RefreshError)

        # 1 件目で停止（3 件ぶん失敗ループしない）
        self.assertEqual(mock_drive_client.download_pdf.call_count, 1)
        # 「中止」マーカーが追記される
        marker = mock_sheets_client.append_completion_marker.call_args.kwargs
        self.assertIn("中止", marker["summary"])


class TestAttachmentHistoryMain(unittest.TestCase):
    """メインが過去の実行で処理済みの添付資料は、出力一覧の記録から出力先を引く。"""

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_attachment_of_past_run_main_copied_via_output_sheet(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """メイン 256-16-0 は過去に処理済み、添付資料 256-16-1 だけが後から追加。

        出力一覧のメインの行（医院名・個人名）へコピーする。参加者マスターの
        番号（別の番号体系）では個人を推定しない。
        """
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "256-16-0",
        }
        mock_sheets_client.get_recorded_attachment_names.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "256-16-0【B3】実践事例_医院の取り組み.pdf"},
                {"id": "id_att", "name": "256-16-1【添付資料】補足データ.pdf"},
            ],
        )
        mock_sheets_client.get_recorded_main_destinations.return_value = RecordedMains(
            exact={"256-16-0": ("記録歯科", "甲 太郎")}, legacy={},
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 記録済みスナップショットは実行開始時に 1 回だけ読む
        mock_sheets_client.get_recorded_main_destinations.assert_called_once_with(
            sheet_name="出力一覧",
        )
        mock_gen.generate_comment_with_metadata.assert_not_called()
        upload_calls = mock_drive_client.upload_pdf_to_clinic_person.call_args_list
        self.assertEqual(len(upload_calls), 1)
        kwargs = upload_calls[0].kwargs
        self.assertEqual(kwargs["file_name"], "256-16-1【添付資料】補足データ.pdf")
        self.assertEqual(kwargs["clinic_number"], "256")
        self.assertEqual(kwargs["clinic_name"], "記録歯科")
        self.assertEqual(kwargs["person_name"], "甲 太郎")
        # マスター未登録 → 記録の医院名（AI 抽出名かもしれない）でフォルダ名を変えない
        self.assertFalse(kwargs["clinic_name_authoritative"])
        mock_sheets_client.lookup_participant_by_management_number.assert_not_called()
        appended = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(appended["management_number"], "256-16-1")
        self.assertEqual(
            appended["sample_name"], "【添付資料】256-16-1【添付資料】補足データ.pdf",
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_master_clinic_name_is_used_and_authoritative(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """医院名はマスターの標準表記を優先し、そのときだけフォルダ名の同期を許可。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = {
            "256-16-0",
        }
        mock_sheets_client.get_recorded_attachment_names.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_att", "name": "256-16-1【添付資料】補足データ.pdf"},
            ],
        )
        mock_sheets_client.get_recorded_main_destinations.return_value = RecordedMains(
            exact={"256-16-0": ("AI抽出歯科", "甲 太郎")}, legacy={},
        )
        mock_sheets_client.lookup_clinic_name.return_value = "マスター歯科"

        main_module.run(test_count=0, profile_name="jissen_default")

        kwargs = mock_drive_client.upload_pdf_to_clinic_person.call_args.kwargs
        self.assertEqual(kwargs["clinic_name"], "マスター歯科")
        self.assertTrue(kwargs["clinic_name_authoritative"])


_RUN_PATCHES = (
    patch("src.main.ensure_fonts"),
    patch("src.main.pdf_merger"),
    patch("src.main.pdf_creator"),
    patch("src.main.pdf_reader"),
    patch("src.main.comment_generator"),
    patch("src.main.sheets_client"),
    patch("src.main.drive_client"),
    patch("src.discover.load_profile"),
)


class TestManagementNumberRoutingE2E(unittest.TestCase):
    """本番のファイル名の形での通常モード e2e（管理番号の全桁読み + 添付資料の振り分け）。"""

    def setUp(self):
        mocks = [p.start() for p in _RUN_PATCHES]
        for p in _RUN_PATCHES:
            self.addCleanup(p.stop)
        (
            _fonts, self.merger, self.creator, self.reader, self.gen,
            self.sheets, self.drive, self.load_profile,
        ) = mocks
        self.load_profile.return_value = _make_profile()
        self.sheets.get_processed_management_numbers.return_value = set()
        self.sheets.get_recorded_attachment_names.return_value = set()

    def _install(self, names: list[str]) -> None:
        _install_run_mocks(
            self.drive, self.gen, self.reader, self.creator, self.merger,
            mock_sheets_client=self.sheets,
            pdf_files=[{"id": f"id_{i}", "name": n} for i, n in enumerate(names)],
        )

    def test_attachments_land_with_their_own_x0_mains(self):
        """256-16-1 / 256-16-2 は 256-16-0 の、256-04-11-1 は 256-04-11-0 のフォルダへ。"""
        self._install([
            "256-16-0【B3】実践事例_医院の取り組み.pdf",
            "256-04-11-0【B3】チーム実践_接遇改善.pdf",
            "256-16-1【添付資料】補足データ.pdf",
            "256-16-2【添付資料】写真.pdf",
            "256-04-11-1【添付資料】議事録.pdf",
        ])
        metas = {
            "256-16-0【B3】実践事例_医院の取り組み.pdf": ("A歯科", "甲 太郎"),
            "256-04-11-0【B3】チーム実践_接遇改善.pdf": ("B歯科", "乙 花子"),
        }

        def _meta(pdf_text, pdf_filename, pdf_base64=None):
            clinic, person = metas[pdf_filename]
            return {
                "clinic_name": clinic, "person_name": person,
                "sample_title": "事例タイトル", "comment": "コメント本文",
            }

        self.gen.generate_comment_with_metadata.side_effect = _meta
        # チーム事例の配布先はマスター未登録（報告者のフォルダのみ）
        self.sheets.lookup_participant_by_management_number.return_value = None

        main_module.run(test_count=0, profile_name="jissen_default")

        uploads = {
            c.kwargs["file_name"]: (
                c.kwargs["clinic_number"], c.kwargs["clinic_name"], c.kwargs["person_name"],
            )
            for c in self.drive.upload_pdf_to_clinic_person.call_args_list
            if "【添付資料】" in c.kwargs["file_name"]
        }
        self.assertEqual(uploads, {
            "256-16-1【添付資料】補足データ.pdf": ("256", "A歯科", "甲 太郎"),
            "256-16-2【添付資料】写真.pdf": ("256", "A歯科", "甲 太郎"),
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })
        rows = [
            (c.kwargs["management_number"], c.kwargs["source_file_name"])
            for c in self.sheets.append_output_record.call_args_list
        ]
        self.assertEqual(rows, [
            ("256-16-0", "256-16-0【B3】実践事例_医院の取り組み.pdf"),
            ("256-04-11-0", "256-04-11-0【B3】チーム実践_接遇改善.pdf"),
            ("256-16-1", "256-16-1【添付資料】補足データ.pdf"),
            ("256-16-2", "256-16-2【添付資料】写真.pdf"),
            ("256-04-11-1", "256-04-11-1【添付資料】議事録.pdf"),
        ])
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 5件 / エラー 0件 / スキップ 0件")

    def test_rerun_into_pre_fix_tab_does_not_reprocess_legacy_rows(self):
        """修正前のタブ（256-04-03 を A=256-04-0・G 空で記録）への再実行。

        旧ルールで 256-04-0 になるファイルは処理済みのまま（重複出力・二重課金
        しない）。完全一致の 256-16-0 も処理済み。新しい 256-05-03 だけ処理する。
        """
        self._install([
            "256-04-03【B3】読書_感想.pdf",
            "256-04-08【B3】読書_感想.pdf",
            "256-16-0【B3】実践事例_医院の取り組み.pdf",
            "256-05-03【B3】読書_感想.pdf",
        ])
        self.sheets.get_processed_management_numbers.return_value = {
            "256-04-0", "256-16-0",
        }
        self.sheets.get_legacy_management_numbers.return_value = {"256-04-0"}

        main_module.run(test_count=0, profile_name="jissen_default")

        processed_names = [
            c.kwargs["pdf_filename"]
            for c in self.gen.generate_comment_with_metadata.call_args_list
        ]
        self.assertEqual(processed_names, ["256-05-03【B3】読書_感想.pdf"])
        rows = self.sheets.append_output_record.call_args_list
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kwargs["management_number"], "256-05-03")
        self.assertEqual(rows[0].kwargs["source_file_name"], "256-05-03【B3】読書_感想.pdf")
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / スキップ 3件")

    def test_google_auth_error_during_attachment_copy_stops_run(self):
        """添付資料コピー中の Google 認証切れは 1 件ずつのエラーにせず実行を止める。"""
        import tempfile as _tf
        from pathlib import Path as _P

        from google.auth.exceptions import RefreshError as _RefreshError

        self._install([
            "256-16-0【B3】実践事例_医院の取り組み.pdf",
            "256-16-1【添付資料】補足データ.pdf",
            "256-16-2【添付資料】写真.pdf",
        ])
        self.drive.download_pdf.side_effect = [
            b"%PDF-1.4 fake", _RefreshError("invalid_grant"),
        ]
        session_dir = _P(_tf.mkdtemp(prefix="test_session_auth_"))
        real_mkdtemp = _tf.mkdtemp

        def _fake(*args, **kwargs):
            if kwargs.get("prefix") == "aicomment_outputs_":
                return str(session_dir)
            return real_mkdtemp(*args, **kwargs)

        with patch("src.main.tempfile.mkdtemp", side_effect=_fake):
            with self.assertRaises(PermanentRunFailureError) as ctx:
                main_module.run(test_count=0, profile_name="jissen_default")

        # Google トークンの案内を出せるよう、元の RefreshError を原因に持つ
        self.assertIsInstance(ctx.exception.__cause__, _RefreshError)
        # 2 件目の添付資料には進まない（同じ失敗を繰り返さない）
        self.assertEqual(self.drive.download_pdf.call_count, 2)
        self.assertFalse(session_dir.exists())
        # シート上でも停止が分かる「中止」マーカー（メインのループと同じ）
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertTrue(marker.startswith("中止（残高/認証/権限エラー）"), marker)


class TestMainImageOnlyPdfs(unittest.TestCase):
    """文字を読み取れない PDF（スキャン画像のみ等）の扱い（通常モード）。

    本文テキストが 50 文字以上ならテキストのみ（pdf_base64=None）、未満なら
    PDF ごと AI に渡す。PDF ごと渡すにも大きすぎるものだけスキップする。
    """

    def setUp(self):
        mocks = [p.start() for p in _RUN_PATCHES]
        for p in _RUN_PATCHES:
            self.addCleanup(p.stop)
        (
            _fonts, self.merger, self.creator, self.reader, self.gen,
            self.sheets, self.drive, self.load_profile,
        ) = mocks
        self.load_profile.return_value = _make_profile()
        self.sheets.get_processed_management_numbers.return_value = set()
        self.sheets.get_recorded_attachment_names.return_value = set()
        gmail_patch = patch("src.main.gmail_client")
        gmail_patch.start()
        self.addCleanup(gmail_patch.stop)

    def test_text_pdf_scan_pdf_and_oversized_scan_pdf(self):
        names = [
            "256-16-0【B3】実践事例_医院の取り組み.pdf",
            "256-17-0【B3】実践事例_スキャン提出.pdf",
            "256-18-0【B3】実践事例_大きなスキャン.pdf",
        ]
        _install_run_mocks(
            self.drive, self.gen, self.reader, self.creator, self.merger,
            mock_sheets_client=self.sheets,
            pdf_files=[{"id": f"id_{i}", "name": n} for i, n in enumerate(names)],
        )
        pdfs = {
            "id_0": b"%PDF-1.7 text layer",
            "id_1": b"%PDF-1.7 scan",
            "id_2": b"%PDF-1.7 " + b"x" * 64,
        }
        texts = {
            pdfs["id_0"]: (
                "新患の方への声かけを毎日続け、予約の取りこぼしを減らす取り組みを"
                "受付と診療室の全員で半年間続けました。"
            ),
            pdfs["id_1"]: "",
            pdfs["id_2"]: " \n ",
        }
        self.drive.download_pdf.side_effect = lambda fid: pdfs[fid]
        self.reader.extract_text.side_effect = lambda data: texts[data]
        # 判定は本物の document_base64_for（モジュールは mock 化されているため委譲）
        self.gen.document_base64_for.side_effect = (
            comment_generator.document_base64_for
        )

        with patch.object(comment_generator, "_MAX_PDF_DOCUMENT_BYTES", 32), \
                self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")

        sent = {
            c.kwargs["pdf_filename"]: c.kwargs["pdf_base64"]
            for c in self.gen.generate_comment_with_metadata.call_args_list
        }
        self.assertEqual(sent, {
            names[0]: None,
            names[1]: base64.standard_b64encode(pdfs["id_1"]).decode("ascii"),
        })
        self.assertEqual(self.sheets.append_output_record.call_count, 2)
        messages = [r.getMessage() for r in log_ctx.records]
        self.assertIn(
            f"文字を読み取れない PDF のため、PDF ごと AI に渡します: {names[1]}",
            messages,
        )
        skip_lines = [m for m in messages if m.startswith("テキスト抽出失敗: ")]
        self.assertEqual(len(skip_lines), 1)
        self.assertTrue(skip_lines[0].startswith(f"テキスト抽出失敗: {names[2]} - "))
        self.assertIn("大きすぎます", skip_lines[0])
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 2件 / エラー 0件 / スキップ 1件")


class TestAttachmentPreFixRows(unittest.TestCase):
    """出力一覧の修正前の形式の行（G 列が空）からの添付資料の出力先解決（通常モード）。

    修正前の行の A 列は切り詰めた番号で、別のファイルの行かもしれない。メイン（X-0）の
    PDF がこの入力フォルダにあり、同じ短い番号になるメインが他に無く、その番号の行どうしが
    一致するときだけ使う。
    """

    def setUp(self):
        mocks = [p.start() for p in _RUN_PATCHES]
        for p in _RUN_PATCHES:
            self.addCleanup(p.stop)
        (
            _fonts, self.merger, self.creator, self.reader, self.gen,
            self.sheets, self.drive, self.load_profile,
        ) = mocks
        self.load_profile.return_value = _make_profile()
        self.sheets.get_recorded_attachment_names.return_value = set()

    def _run(self, names, *, processed, legacy_rows):
        """修正前のタブ（``processed`` の A 列はすべて G 空の行）への再実行。"""
        _install_run_mocks(
            self.drive, self.gen, self.reader, self.creator, self.merger,
            mock_sheets_client=self.sheets,
            pdf_files=[{"id": f"id_{i}", "name": n} for i, n in enumerate(names)],
        )
        self.sheets.get_processed_management_numbers.return_value = set(processed)
        self.sheets.get_legacy_management_numbers.return_value = set(processed)
        self.sheets.get_recorded_main_destinations.return_value = RecordedMains(
            exact={}, legacy=legacy_rows,
        )
        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            main_module.run(test_count=0, profile_name="jissen_default")
        return [r.getMessage() for r in log_ctx.records]

    def _uploads(self):
        return {
            c.kwargs["file_name"]: (
                c.kwargs["clinic_number"], c.kwargs["clinic_name"], c.kwargs["person_name"],
            )
            for c in self.drive.upload_pdf_to_clinic_person.call_args_list
        }

    def test_unique_main_in_folder_and_rows_agree_routes_there(self):
        """メイン 256-16-0（修正前に記録済み）が入力にあり、同じ短い番号のメインが他に無く、
        行が一致 → その出力先へ。"""
        self._run(
            ["256-16-0【B3】実践事例_医院の取り組み.pdf", "256-16-1【添付資料】補足データ.pdf"],
            processed={"256-16-0"},
            legacy_rows={"256-16-0": ("記録歯科", "甲 太郎")},
        )

        self.gen.generate_comment_with_metadata.assert_not_called()
        self.assertEqual(self._uploads(), {
            "256-16-1【添付資料】補足データ.pdf": ("256", "記録歯科", "甲 太郎"),
        })
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 1件 / エラー 0件 / スキップ 1件")

    def test_team_attachment_routes_to_pre_fix_row_of_its_team_main(self):
        """チーム実践 256-04-11-0 は修正前に A=256-04-1 で記録 → 256-04-11-1 はその行へ。"""
        self._run(
            ["256-04-11-0【B3】チーム実践_接遇改善.pdf", "256-04-11-1【添付資料】議事録.pdf"],
            processed={"256-04-1"},
            legacy_rows={"256-04-1": ("B歯科", "乙 花子")},
        )

        self.gen.generate_comment_with_metadata.assert_not_called()
        self.assertEqual(self._uploads(), {
            "256-04-11-1【添付資料】議事録.pdf": ("256", "B歯科", "乙 花子"),
        })

    def test_main_not_in_folder_is_not_routed_to_another_files_row(self):
        """run 139 の 260-01-1: メイン 260-01-0 は入力に無く、A=260-01-0 の行は宿題 260-01-01 の行。

        その行へは送らず、添付保留（NOT_FOUND）にする。
        """
        messages = self._run(
            ["260-01-01【B2】パートナー_感想.pdf", "260-01-1【添付資料】実践事例①_結果.pdf"],
            processed={"260-01-0"},
            legacy_rows={"260-01-0": ("A歯科", "宿題の人")},
        )

        self.drive.upload_pdf_to_clinic_person.assert_not_called()
        self.sheets.append_output_record.assert_not_called()
        self.assertIn(
            "添付資料を保留（エラーではありません）: 対応するメイン実践事例"
            "（管理番号 260-01-0）が出力一覧「出力一覧」にまだありません。"
            "メインを同じ入力フォルダに入れて再実行すると自動でコピーされます: "
            "260-01-1【添付資料】実践事例①_結果.pdf",
            messages,
        )
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / スキップ 1件 / 添付保留 1件")

    def _assert_ambiguous(self, messages, main_mgmt, legacy_key, file_name):
        self.drive.upload_pdf_to_clinic_person.assert_not_called()
        self.sheets.append_output_record.assert_not_called()
        self.assertIn(
            f"添付資料を保留（エラーではありません）: メイン実践事例（管理番号 {main_mgmt}）は"
            f"出力一覧「出力一覧」の修正前の形式の行（管理番号 {legacy_key}）で処理済み扱いに"
            "なっていて、出力先の個人フォルダを 1 つに決められません。正しい個人フォルダへ手動で"
            "コピーするか、README「増分処理（重複検知）」の手順でメインを再処理すると"
            f"自動でコピーされます: {file_name}",
            messages,
        )

    def test_homework_row_is_not_used_when_main_shares_its_short_number(self):
        """宿題 145-01-07 が修正前に A=145-01-0 で記録され、メイン 145-01-0 は未記録。

        行は 1 つで食い違いも無いが、入力に 145-01-0 と 145-01-07 があるため、その行が
        メイン自身の行だと言えない → 宿題の人へは送らず添付保留（AMBIGUOUS）。
        """
        messages = self._run(
            [
                "145-01-0【B3】実践事例_取り組み.pdf",
                "145-01-07【B3】医院見学_感想.pdf",
                "145-01-1【添付資料】補足データ.pdf",
            ],
            processed={"145-01-0"},
            legacy_rows={"145-01-0": ("A歯科", "宿題の人")},
        )

        self._assert_ambiguous(
            messages, "145-01-0", "145-01-0", "145-01-1【添付資料】補足データ.pdf",
        )
        summary = [m for m in messages if m.startswith("成功:")][-1]
        self.assertIn("エラー: 0件, 添付保留: 1件", summary)
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / スキップ 2件 / 添付保留 1件")

    def test_team_main_sharing_short_number_with_homework_is_ambiguous(self):
        """チーム実践 256-04-11-0 と宿題 256-04-12 はどちらも修正前は A=256-04-1 → 添付保留。"""
        messages = self._run(
            [
                "256-04-11-0【B3】チーム実践_接遇改善.pdf",
                "256-04-12【B3】読書_感想.pdf",
                "256-04-11-1【添付資料】議事録.pdf",
            ],
            processed={"256-04-1"},
            legacy_rows={"256-04-1": ("B歯科", "乙 花子")},
        )

        self._assert_ambiguous(
            messages, "256-04-11-0", "256-04-1", "256-04-11-1【添付資料】議事録.pdf",
        )
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / スキップ 2件 / 添付保留 1件")

    def test_rows_that_disagree_leave_attachment_pending_as_ambiguous(self):
        """メイン 145-01-0 だけが入力にあるが、A=145-01-0 の修正前の行どうしが食い違う
        （過去に処理した宿題 145-01-07 の行もある）→ 添付保留（AMBIGUOUS）。"""
        messages = self._run(
            ["145-01-0【B3】実践事例_取り組み.pdf", "145-01-1【添付資料】補足データ.pdf"],
            processed={"145-01-0"},
            legacy_rows={"145-01-0": None},
        )

        self._assert_ambiguous(
            messages, "145-01-0", "145-01-0", "145-01-1【添付資料】補足データ.pdf",
        )
        marker = self.sheets.append_completion_marker.call_args.kwargs["summary"]
        self.assertEqual(marker, "成功 0件 / エラー 0件 / スキップ 1件 / 添付保留 1件")


class TestTempDirCleanupOnException(unittest.TestCase):
    """未ガード区間の例外でも一時ディレクトリが掃除される（Phase 23 PR-6a）。

    以前は finally がドラフト作成呼び出しだけを包んでおり、メインループ後の
    添付資料経路など per-item の try に包まれていない箇所で落ちると
    session_outputs_dir がリークしていた。
    """

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_exception_after_main_loop_still_cleans_tempdir(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        import tempfile as _tf
        from pathlib import Path as _P

        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_main", "name": "001-01-0実践事例.pdf"},
                {"id": "id_att", "name": "001-01-1【添付資料】補足.pdf"},
            ],
        )

        session_dir = _P(_tf.mkdtemp(prefix="test_session_main_"))
        real_mkdtemp = _tf.mkdtemp

        def _fake(*args, **kwargs):
            prefix = kwargs.get("prefix") or (args[2] if len(args) > 2 else None)
            if prefix == "aicomment_outputs_":
                return str(session_dir)
            return real_mkdtemp(*args, **kwargs)

        # main ループ後の添付資料経路（per-item の try の外）で例外を注入する。
        with patch("src.main.tempfile.mkdtemp", side_effect=_fake), patch(
            "src.run_common.resolve_attachment_case",
            side_effect=RuntimeError("unexpected"),
        ):
            with self.assertRaises(RuntimeError):
                main_module.run(test_count=0, profile_name="jissen_default")

        # 例外経路でも一時ディレクトリが掃除されている
        self.assertFalse(session_dir.exists())


class TestTeamCaseDistribution(unittest.TestCase):
    """チーム事例の全員配布 e2e（Phase 24・通常モード）。"""

    def _master(self, mgmt, clinic, person, team="A班"):
        from src.sheets_client import MasterRecord as _MR
        return _MR(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="", email="", team=team,
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_team_file_distributed_to_all_members_before_sheet_record(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        mock_sheets_client.get_recorded_clinic_numbers.return_value = set()
        reporter = self._master("001-01", "山田歯科", "田中太郎")
        team = [
            reporter,
            self._master("002-01", "佐藤歯科", "佐藤花子"),
            self._master("003-01", "鈴木歯科", "鈴木一郎"),
        ]
        # distribute_team_copies が使う lookup / find をチーム構成で応答させる
        mock_sheets_client.lookup_participant_by_management_number.return_value = (
            reporter
        )
        mock_sheets_client.find_team_members.return_value = team
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0【α】チーム実践_接遇改善.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # 報告者 1 + メンバー 2（報告者除外）= 計 3 回アップロード
        self.assertEqual(
            mock_drive_client.upload_pdf_to_clinic_person.call_count, 3,
        )
        member_names = {
            c.kwargs["person_name"]
            for c in mock_drive_client.upload_pdf_to_clinic_person.call_args_list
        }
        self.assertEqual(member_names, {"田中太郎", "佐藤花子", "鈴木一郎"})
        # シート記録は 1 回の追記: 報告者の行 + メンバー 2 行（報告者除外。
        # member_rows が先に書かれる）。一部の行だけ残る記録を作らない。
        mock_sheets_client.append_output_record.assert_called_once()
        record = mock_sheets_client.append_output_record.call_args.kwargs
        self.assertEqual(record["management_number"], "001-01-0")
        self.assertEqual(record["person_name"], "田中太郎")
        self.assertEqual(record["sample_name"], "事例タイトル")
        # G 列（元ファイル名）はメンバー行も報告者の PDF（管理番号の出どころ）
        self.assertEqual(
            record["source_file_name"], "001-01-0【α】チーム実践_接遇改善.pdf",
        )
        # メンバー分は各メンバー自身の医院・氏名・URL、【チーム配布】マーカー付き
        self.assertEqual(
            sorted(
                (r["clinic_name"], r["person_name"], r["sample_name"], r["drive_url"])
                for r in record["member_rows"]
            ),
            [
                ("佐藤歯科", "佐藤花子", "【チーム配布】事例タイトル",
                 "https://drive.google.com/fake"),
                ("鈴木歯科", "鈴木一郎", "【チーム配布】事例タイトル",
                 "https://drive.google.com/fake"),
            ],
        )

        # 医院フォルダURLシートには報告者の医院 + 配布先メンバーの医院も記録
        # される（Phase 27: 配布で作られた医院フォルダの URL がどのシートにも
        # 残らない欠落の解消）。
        clinic_rows = [
            c.kwargs
            for c in mock_sheets_client.append_clinic_folder_record.call_args_list
        ]
        self.assertEqual(
            {r["clinic_number"] for r in clinic_rows}, {"001", "002", "003"},
        )

        # チーム別フォルダにも 1 部保存され（チーム別/<チーム名>/ 直下に PDF
        # 直置き）、チームフォルダURLシートに記録される（Phase 28）。
        team_parent_call = mock_drive_client.find_or_create_folder.call_args_list[0]
        self.assertEqual(team_parent_call.args[0], "チーム別")
        self.assertEqual(mock_drive_client.upload_pdf.call_count, 1)
        team_row = mock_sheets_client.append_team_folder_record.call_args.kwargs
        self.assertEqual(team_row["team_name"], "A班")
        self.assertEqual(team_row["sheet_name"], "出力一覧_チーム")

        # 順序契約（P-031）: 配布アップロードは全てシート記録より前
        parent = MagicMock()
        # attach_mock は事後では使えないため、呼び出し順を mock_calls の
        # タイムライン比較で検証する（両 mock とも同一テスト内で記録済み）。
        # ここでは「append 呼び出し時点で upload が 3 回済んでいた」ことを
        # side_effect 検証で担保する代わりに、上の件数 assert +
        # 実装位置（配線コード）で担保する。
        del parent

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_distribution_happens_before_sheet_record(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """append_output_record 呼び出し時点で配布 3 回が完了している（P-031）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        reporter = self._master("001-01", "山田歯科", "田中太郎")
        team = [
            reporter,
            self._master("002-01", "佐藤歯科", "佐藤花子"),
            self._master("003-01", "鈴木歯科", "鈴木一郎"),
        ]
        mock_sheets_client.lookup_participant_by_management_number.return_value = (
            reporter
        )
        mock_sheets_client.find_team_members.return_value = team

        uploads_at_append: list[int] = []

        def _append_probe(**kwargs):
            uploads_at_append.append(
                mock_drive_client.upload_pdf_to_clinic_person.call_count
            )

        mock_sheets_client.append_output_record.side_effect = _append_probe
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[
                {"id": "id_1", "name": "001-01-0【α】チームMTG_月次.pdf"},
            ],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        # メンバー 2 行 + 報告者 1 行を 1 回の append_output_record で記録。
        # その時点でアップロードは既に 3 回完了している（P-031）。
        self.assertEqual(uploads_at_append, [3])
        self.assertEqual(
            len(mock_sheets_client.append_output_record.call_args.kwargs["member_rows"]),
            2,
        )

    @patch("src.main.ensure_fonts")
    @patch("src.main.pdf_merger")
    @patch("src.main.pdf_creator")
    @patch("src.main.pdf_reader")
    @patch("src.main.comment_generator")
    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.load_profile")
    def test_non_team_file_not_distributed(
        self,
        mock_load_profile,
        mock_drive_client,
        mock_sheets_client,
        mock_gen,
        mock_reader,
        mock_creator,
        mock_merger,
        mock_ensure_fonts,
    ):
        """通常事例は配布されない（回帰）。"""
        mock_load_profile.return_value = _make_profile()
        mock_sheets_client.get_processed_management_numbers.return_value = set()
        _install_run_mocks(
            mock_drive_client, mock_gen, mock_reader, mock_creator, mock_merger,
            mock_sheets_client=mock_sheets_client,
            pdf_files=[{"id": "id_1", "name": "001-01-0実践事例.pdf"}],
        )

        main_module.run(test_count=0, profile_name="jissen_default")

        self.assertEqual(
            mock_drive_client.upload_pdf_to_clinic_person.call_count, 1,
        )
        mock_sheets_client.find_team_members.assert_not_called()


# 参加者マスター（本物の照合関数で引く）。チーム実践 256-04-11-0 の報告者は 256-04。
_WP6_MASTER = (
    MasterRecord("256-04", "A歯科", "田中太郎", "", "tanaka@example.com", "大阪4班"),
    MasterRecord("257-01", "B歯科", "佐藤花子", "", "", "大阪4班"),
    MasterRecord("258-02", "C歯科", "鈴木一郎", "", "", "大阪4班"),
    MasterRecord("256-16", "A歯科", "山田次郎", "", "", ""),
)


class TestReporterFolderAndDraftsOffE2E(unittest.TestCase):
    """通常モード e2e: チーム事例の報告者のフォルダ / Gmail 下書き OFF の宛先照合。"""

    TEAM = "256-04-11-0【B3】チーム実践_接遇改善.pdf"
    REGULAR = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    ATTACHMENT = "256-16-1【添付資料】補足データ.pdf"

    def setUp(self):
        patches = (*_RUN_PATCHES, patch("src.main.gmail_client"))
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        (
            _fonts, self.merger, self.creator, self.reader, self.gen,
            self.sheets, self.drive, self.load_profile, self.gmail,
        ) = mocks
        self.load_profile.return_value = _make_profile()
        self.sheets.get_processed_management_numbers.return_value = set()
        self.sheets.get_recorded_attachment_names.return_value = set()

    def _install(self, names: list[str], person_from_ai: str) -> None:
        _install_run_mocks(
            self.drive, self.gen, self.reader, self.creator, self.merger,
            mock_sheets_client=self.sheets,
            pdf_files=[{"id": f"id_{i}", "name": n} for i, n in enumerate(names)],
        )
        self.gen.generate_comment_with_metadata.return_value = {
            "clinic_name": "A歯科", "person_name": person_from_ai,
            "sample_title": "接遇改善", "comment": "コメント本文",
        }
        self.sheets.read_master_records.return_value = list(_WP6_MASTER)
        for name in (
            "lookup_clinic_name", "lookup_participant_by_management_number",
            "find_team_members", "lookup_email_by_clinic_and_person",
        ):
            getattr(self.sheets, name).side_effect = getattr(sheets_client, name)

    def test_team_report_without_ai_name_goes_to_master_reporter(self):
        """AI が報告者名を取れなくても、報告者分は unknown_person ではなくマスターの
        報告者のフォルダへ入り、報告者 + メンバー全員に 1 部ずつ届く。"""
        self._install([self.TEAM], person_from_ai="")

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            main_module.run(test_count=0, profile_name="jissen_default")

        uploads = [
            (c.kwargs["clinic_number"], c.kwargs["person_name"])
            for c in self.drive.upload_pdf_to_clinic_person.call_args_list
        ]
        self.assertEqual(
            uploads, [("256", "田中太郎"), ("257", "佐藤花子"), ("258", "鈴木一郎")],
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
        output = "\n".join(logs.output)
        self.assertIn("チーム事例の報告者名を参加者マスターから設定", output)
        self.assertNotIn("報告者名を PDF 本文から特定できません", output)

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_drafts_off_run_never_looks_up_mail(self):
        """下書き OFF の実行では、メイン・添付資料とも宛先メールを照合しない
        （AI の個人名がマスターに無くても、未ヒットの WARNING が出ない）。"""
        self._install([self.REGULAR, self.ATTACHMENT], person_from_ai="甲 太郎")

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            main_module.run(test_count=0, profile_name="jissen_default")

        self.assertEqual(self.drive.upload_pdf_to_clinic_person.call_count, 2)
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


class TestRunRidesOutSheetsOutage(unittest.TestCase):
    """#125 の回帰: Drive へ保存した後に Sheets が一時的に止まっても、出力一覧への
    記録を再試行して成功にする（以前はエラー計上・未記録のまま残った）。

    本物の sheets_client を使い、Google の Sheets サービスだけをモックする。
    sheets_client の時計と sleep は差し替える（実際には待たない）。
    """

    _FILE = "256-16-0【B3】実践事例_接遇改善.pdf"

    def setUp(self):
        self.now = 50_000.0
        clock = MagicMock()
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self._advance
        for p in (
            patch.object(sheets_client, "time", clock),
            patch.object(sheets_client, "SPREADSHEET_ID", "sid"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _advance(self, seconds: float) -> None:
        self.now += seconds

    def _service(self, append_failures: list[BaseException], seconds_each: float):
        """出力一覧・医院シート・参加者マスターがある Sheets。values.append は
        先頭から ``append_failures`` を送出し（1 回 ``seconds_each`` 秒）、以後は成功。
        """
        service = MagicMock()
        spreadsheets = service.spreadsheets.return_value
        spreadsheets.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}}
                for t in ("出力一覧", "出力一覧_医院", "参加者マスター")
            ]
        }
        spreadsheets.values.return_value.get.return_value.execute.return_value = {}
        failures = list(append_failures)

        def _append_execute(*args, **kwargs):
            if failures:
                self.now += seconds_each
                raise failures.pop(0)
            return {}

        spreadsheets.values.return_value.append.return_value.execute.side_effect = (
            _append_execute
        )
        return service

    def _run(self, service):
        with patch("src.discover.load_profile", return_value=_make_profile()), \
                patch("src.main.drive_client") as mock_drive, \
                patch("src.main.comment_generator") as mock_gen, \
                patch("src.main.pdf_reader") as mock_reader, \
                patch("src.main.pdf_creator") as mock_creator, \
                patch("src.main.pdf_merger") as mock_merger, \
                patch("src.main.ensure_fonts"), \
                patch("src.main.gmail_client"), \
                patch("src.sheets_client.get_sheets_service", return_value=service):
            _install_run_mocks(
                mock_drive, mock_gen, mock_reader, mock_creator, mock_merger,
                pdf_files=[{"id": "id_1", "name": self._FILE}],
            )
            main_module.run(test_count=0, profile_name="jissen_default")
        return mock_drive

    def _assert_recorded_without_error(self, service, mock_drive):
        appended = [
            c.kwargs["body"]["values"]
            for c in service.spreadsheets.return_value.values.return_value
            .append.call_args_list
        ]
        output_rows = [rows for rows in appended if rows[0][0] == "256-16-0"]
        self.assertEqual(len(output_rows), 1)
        self.assertEqual(output_rows[0][0][6], self._FILE)
        marker = appended[-1][0]
        self.assertEqual(marker[0], "完了")
        self.assertTrue(marker[2].startswith("成功 1件 / エラー 0件"), marker[2])
        # Drive への保存は 1 回だけ（記録のためにやり直していない）
        self.assertEqual(mock_drive.upload_pdf_to_clinic_person.call_count, 1)

    def test_http_409_once_is_retried_and_item_succeeds(self):
        """#125 の 2 件目: HttpError 409（ABORTED）は以前は再試行されなかった。"""
        service = self._service([_http_error(409)], seconds_each=0.5)

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            mock_drive = self._run(service)

        self._assert_recorded_without_error(service, mock_drive)
        joined = "\n".join(logs.output)
        self.assertIn("Sheets API 一過性エラー（1回目", joined)
        self.assertIn("HttpError 409", joined)
        self.assertIn("Sheets API 再試行で回復", joined)
        self.assertNotIn("処理エラー", joined)

    def test_timeout_storm_shorter_than_budget_is_ridden_out(self):
        """#125 の 1 件目: 60 秒のタイムアウトが約 10〜13 分続いた後に回復 → 記録できる。"""
        storm = [TimeoutError("The read operation timed out")] * 8
        service = self._service(storm, seconds_each=60.0)

        with self.assertLogs("jissen_comment", level="WARNING") as logs:
            mock_drive = self._run(service)

        self._assert_recorded_without_error(service, mock_drive)
        retries = [line for line in logs.output if "Sheets API 一過性エラー（" in line]
        self.assertEqual(len(retries), 8)
        self.assertIn("TimeoutError", retries[-1])
        self.assertGreaterEqual(self.now - 50_000.0, 8 * 60)
        self.assertLess(self.now - 50_000.0, sheets_client._SHEETS_WRITE_RETRY_BUDGET_S)


def _http_error(status: int) -> HttpError:
    return HttpError(
        httplib2.Response({"status": status}),
        b'{"error": {"code": %d, "status": "ABORTED"}}' % status,
    )


class TestMainReportsStopReasons(unittest.TestCase):
    """``main()`` が停止理由を GitHub の実行画面（アノテーション + サマリー）に出す。"""

    def _run_main(self, side_effect, tmp_dir: str):
        summary = os.path.join(tmp_dir, "summary.md")
        env = {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": summary}
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["main.py", "--target-folder", "x"]), \
             patch.object(main_module, "run", side_effect=side_effect), \
             patch.dict(os.environ, env), \
             contextlib.redirect_stdout(stdout):
            try:
                main_module.main()
            except BaseException as e:  # noqa: BLE001 — 終了の仕方そのものを検証する
                raised: BaseException | None = e
            else:
                raised = None
        summary_text = ""
        if os.path.exists(summary):
            with open(summary, encoding="utf-8") as f:
                summary_text = f.read()
        return raised, stdout.getvalue(), summary_text

    def test_operator_error_exits_1_with_annotation_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            raised, out, summary = self._run_main(
                OperatorInputError("target_folder「x」が見つかりません。\n- a\n- b"), tmp,
            )
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 1)
        self.assertTrue(raised.__suppress_context__)
        self.assertIn("::error title=実行を中止しました", out)
        self.assertIn("見つかりません。%0A- a%0A- b", out)
        self.assertIn("### 実行を中止しました（入力・設定の確認が必要です）", summary)
        self.assertIn("見つかりません。  \n- a  \n- b", summary)

    def test_unexpected_error_is_reraised_without_its_text_in_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            raised, out, summary = self._run_main(
                KeyError("secret-detail-https://example.com/x"), tmp,
            )
        self.assertIsInstance(raised, KeyError)
        self.assertIn("::error title=想定外のエラーで停止しました", out)
        self.assertIn("KeyError（詳細はジョブログの Traceback", summary)
        self.assertNotIn("secret-detail", summary)

    def test_usage_error_still_exits_2(self):
        with patch.object(
            sys, "argv", ["main.py", "--profile", "a", "--target-folder", "b"],
        ), patch.object(main_module, "run") as mock_run, \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                main_module.main()
        self.assertEqual(cm.exception.code, 2)
        mock_run.assert_not_called()


class TestRunPreflightStops(unittest.TestCase):
    """入口での停止: API キー未設定 / 入力フォルダに PDF が 0 件。"""

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.resolve_context")
    @patch("src.main.ensure_fonts")
    def test_missing_api_key_stops_before_any_drive_or_sheets_call(
        self, mock_ensure_fonts, mock_resolve_context, mock_drive_client,
        mock_sheets_client,
    ):
        with patch("src.config.ANTHROPIC_API_KEY", ""):
            with self.assertRaises(OperatorInputError) as cm:
                main_module.run(test_count=0, target_folder="新人育成塾")
        self.assertIn("ANTHROPIC_API_KEY", str(cm.exception))
        mock_resolve_context.assert_not_called()
        mock_drive_client.list_pdfs.assert_not_called()
        self.assertEqual(mock_sheets_client.mock_calls, [])

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.resolve_context")
    @patch("src.main.ensure_fonts")
    def test_list_mode_does_not_need_api_key(
        self, mock_ensure_fonts, mock_resolve_context, mock_drive_client,
        mock_sheets_client,
    ):
        with patch("src.config.ANTHROPIC_API_KEY", ""), \
             patch("src.config.DRIVE_INPUT_ROOT", "root"), \
             patch("src.discover.list_target_folder_names", return_value=["a"]):
            main_module.run(target_folder="__list__")

    @patch("src.main.sheets_client")
    @patch("src.main.drive_client")
    @patch("src.discover.resolve_context")
    @patch("src.main.ensure_fonts")
    def test_empty_input_folder_warns_and_writes_nothing(
        self, mock_ensure_fonts, mock_resolve_context, mock_drive_client,
        mock_sheets_client,
    ):
        """#143/#144: PDF 0 件 → 警告して正常終了。完了マーカー・シートタブは作らない。"""
        mock_resolve_context.return_value = DiscoveredContext(
            target_folder_name="2026新人スタッフ育成塾第3回",
            input_folder_id="in_id",
            output_folder_id="out_id",
            output_sheet_name="2026新人スタッフ育成塾第3回",
            master_sheet_name="参加者マスター(新人スタッフ育成塾)",
        )
        mock_drive_client.list_pdfs.return_value = []
        stdout = io.StringIO()
        with patch("src.config.DRIVE_INPUT_ROOT", "ir"), \
             patch("src.config.DRIVE_OUTPUT_ROOT", "or"), \
             patch("src.config.SPREADSHEET_ID", "sid"), \
             patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
             contextlib.redirect_stdout(stdout):
            main_module.run(test_count=0, target_folder="2026新人スタッフ育成塾第3回")

        self.assertIn(
            "::warning title=入力フォルダに PDF がありません::入力フォルダ"
            "「2026新人スタッフ育成塾第3回」に PDF が 0 件でした。",
            stdout.getvalue(),
        )
        mock_sheets_client.append_completion_marker.assert_not_called()
        mock_sheets_client.append_output_record.assert_not_called()
        mock_sheets_client.read_master_records.assert_not_called()



class TestListModeKeyword(unittest.TestCase):

    @patch("src.main.discover.handle_list_mode")
    def test_quoted_list_keyword_runs_list_mode(self, mock_list):
        """入力欄の説明どおり引用符付きで "__list__" と入れても一覧モードになる。"""
        main_module.run(target_folder=' "__list__" ')
        mock_list.assert_called_once()


if __name__ == "__main__":
    unittest.main()
