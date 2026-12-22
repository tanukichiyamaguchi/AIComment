"""sheets_client モジュールの新規追加関数のテスト。"""

from __future__ import annotations

import json
import re
import socket
from datetime import datetime
import ssl
import unittest
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError

from src import sheets_client
from src.utils import extract_legacy_management_number


def _build_service_with_sheets(existing_sheet_titles: list[str]) -> MagicMock:
    """get/batchUpdate/values.update/values.append を持つ Sheets サービスのモック。"""
    service = MagicMock()
    service.spreadsheets.return_value.get.return_value.execute.return_value = {
        "sheets": [
            {"properties": {"title": title}} for title in existing_sheet_titles
        ]
    }
    # ヘッダー range は最初は空（書き込みが必要）
    service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {}
    return service


class TestAppendOutputRecord(unittest.TestCase):

    @patch("src.sheets_client.get_sheets_service")
    def test_creates_sheet_and_writes_header_when_missing(
        self, mock_get_service
    ):
        service = _build_service_with_sheets(["Sheet1"])
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="000001",
            clinic_name="三浦歯科医院",
            person_name="白川 蓮",
            sample_name="新患獲得.pdf",
            drive_url="https://drive.google.com/file/d/abc/view",
            spreadsheet_id="sheet_id_xxx",
            sheet_name="出力一覧",
            processed_at="2026-05-01 12:00:00",
            source_file_name="000001【B3】実践事例_新患獲得.pdf",
        )

        # addSheet が呼ばれた
        batch_update_call = service.spreadsheets.return_value.batchUpdate.call_args
        body = batch_update_call.kwargs["body"]
        add_sheet_request = body["requests"][0]["addSheet"]
        self.assertEqual(add_sheet_request["properties"]["title"], "出力一覧")

        # ヘッダー書き込み + データ追加 の両方が values.update / values.append で呼ばれた
        update_call = service.spreadsheets.return_value.values.return_value.update.call_args
        self.assertIn("'出力一覧'!A1:G1", update_call.kwargs["range"])
        header_values = update_call.kwargs["body"]["values"][0]
        self.assertEqual(
            header_values,
            [
                "管理番号", "医院名", "個人名", "実践事例名", "Drive URL", "処理日時",
                "元ファイル名",
            ],
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertIn("'出力一覧'!A:G", append_call.kwargs["range"])
        appended_row = append_call.kwargs["body"]["values"][0]
        self.assertEqual(
            appended_row,
            [
                "000001",
                "三浦歯科医院",
                "白川 蓮",
                "新患獲得.pdf",
                "https://drive.google.com/file/d/abc/view",
                "2026-05-01 12:00:00",
                "000001【B3】実践事例_新患獲得.pdf",
            ],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_skips_sheet_creation_when_already_exists(self, mock_get_service):
        service = _build_service_with_sheets(["Sheet1", "出力一覧"])
        # ヘッダー（7 列）が既にあると見せかける
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [list(sheets_client._OUTPUT_HEADER)]
        }
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="000042",
            clinic_name="A",
            person_name="B",
            sample_name="x.pdf",
            drive_url="url",
            spreadsheet_id="sid",
            sheet_name="出力一覧",
            processed_at="2026-05-01",
        )

        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        service.spreadsheets.return_value.values.return_value.update.assert_not_called()
        service.spreadsheets.return_value.values.return_value.append.assert_called_once()

    @patch("src.sheets_client.get_sheets_service")
    def test_uses_default_sheet_name_when_omitted(self, mock_get_service):
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["管理番号"]]
        }
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="000001",
            clinic_name="A",
            person_name="B",
            sample_name="x.pdf",
            drive_url="url",
            spreadsheet_id="sid",
            processed_at="2026-05-01",
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertIn(sheets_client.OUTPUT_SHEET_NAME, append_call.kwargs["range"])

    def test_raises_when_spreadsheet_id_missing(self):
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.append_output_record(
                    management_number="000001",
                    clinic_name="A",
                    person_name="B",
                    sample_name="x.pdf",
                    drive_url="url",
                )

    @patch("src.sheets_client.get_sheets_service")
    def test_appends_seven_columns_with_source_file_name(self, mock_get_service):
        """append_output_record が 7 項目（管理番号・G 列の元ファイル名含む）で書き込む。"""
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["管理番号"]]
        }
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="000123",
            clinic_name="クリニック",
            person_name="山田",
            sample_name="title.pdf",
            drive_url="https://drive.example/view",
            spreadsheet_id="sid",
            sheet_name="出力一覧",
            processed_at="2026-05-17 10:00:00",
            source_file_name="256-04-03【B3】読書_感想.pdf",
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertEqual(append_call.kwargs["range"], "'出力一覧'!A:G")
        appended_row = append_call.kwargs["body"]["values"][0]
        self.assertEqual(len(appended_row), 7)
        self.assertEqual(appended_row[0], "000123")
        self.assertEqual(appended_row[1], "クリニック")
        self.assertEqual(appended_row[2], "山田")
        self.assertEqual(appended_row[3], "title.pdf")
        self.assertEqual(appended_row[4], "https://drive.example/view")
        self.assertEqual(appended_row[5], "2026-05-17 10:00:00")
        self.assertEqual(appended_row[6], "256-04-03【B3】読書_感想.pdf")
        # RAW で書き込むこと。USER_ENTERED だと処理日時が日付シリアル値に
        # 変換され、生の数値（46163.23... 等）として表示されてしまう。
        self.assertEqual(append_call.kwargs["valueInputOption"], "RAW")


    @patch("src.sheets_client.get_sheets_service")
    def test_source_file_name_defaults_to_blank(self, mock_get_service):
        """``source_file_name`` 省略時は G 列が空文字（7 項目は維持）。"""
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [list(sheets_client._OUTPUT_HEADER)]
        }
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="256-16-0", clinic_name="A", person_name="B",
            sample_name="x", drive_url="url", spreadsheet_id="sid",
            sheet_name="出力一覧", processed_at="2026-05-17",
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertEqual(append_call.kwargs["body"]["values"][0][6], "")

    @patch("src.sheets_client.get_sheets_service")
    def test_extends_old_six_column_header_with_source_file_name(
        self, mock_get_service
    ):
        """修正前の 6 列ヘッダーそのままのタブには G 列の見出し（A1:G1）を足す。"""
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [
                ["管理番号", "医院名", "個人名", "実践事例名", "Drive URL", "処理日時"]
            ]
        }
        mock_get_service.return_value = service

        sheets_client.append_output_record(
            management_number="256-16-0", clinic_name="A", person_name="B",
            sample_name="x", drive_url="url", spreadsheet_id="sid",
            sheet_name="出力一覧", processed_at="2026-05-17",
            source_file_name="256-16-0【B3】実践事例_x.pdf",
        )

        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        update = service.spreadsheets.return_value.values.return_value.update
        update.assert_called_once()
        self.assertEqual(update.call_args.kwargs["range"], "'出力一覧'!A1:G1")
        self.assertEqual(
            update.call_args.kwargs["body"]["values"][0],
            list(sheets_client._OUTPUT_HEADER),
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_never_touches_edited_header(self, mock_get_service):
        """運用者が編集したヘッダー（旧 6 列と完全一致しない）は書き換えない。"""
        edited_headers = [
            ["管理番号", "医院名", "個人名", "実践事例名", "Drive URL", "処理日時", "メモ"],
            ["管理番号", "医院", "個人名", "実践事例名", "Drive URL", "処理日時"],
            ["管理番号", "医院名", "個人名", "実践事例名", "Drive URL"],
        ]
        for header in edited_headers:
            with self.subTest(header=header):
                sheets_client._reset_ensured_sheets_cache()
                sheets_client.reset_service_cache()
                service = _build_service_with_sheets(["出力一覧"])
                service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
                    "values": [header]
                }
                mock_get_service.return_value = service

                sheets_client.append_output_record(
                    management_number="256-16-0", clinic_name="A", person_name="B",
                    sample_name="x", drive_url="url", spreadsheet_id="sid",
                    sheet_name="出力一覧", processed_at="2026-05-17",
                )

                service.spreadsheets.return_value.values.return_value.update.assert_not_called()


class TestGetProcessedManagementNumbers(unittest.TestCase):
    """``get_processed_management_numbers``（増分処理の重複検知キー取得）。"""

    @staticmethod
    def _build_service(
        existing_sheet_titles: list[str],
        a_column_values: list[list[str]] | None,
    ) -> MagicMock:
        """シート一覧と A2:A の値を持つ Sheets サービスのモック。

        ``a_column_values`` が ``None`` のとき ``values`` キー無しを再現する。
        """
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}} for t in existing_sheet_titles
            ]
        }
        get_result: dict = {}
        if a_column_values is not None:
            get_result["values"] = a_column_values
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = get_result
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_set_of_management_numbers(self, mock_get_service):
        """複数行の A列から管理番号の集合を返す。"""
        service = self._build_service(
            ["出力一覧"],
            [["001-01-0"], ["001-01-1"], ["002-03-4"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, {"001-01-0", "001-01-1", "002-03-4"})
        # A2:A（ヘッダー除外）で取得していること
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["range"], "'出力一覧'!A2:A")

    @patch("src.sheets_client.get_sheets_service")
    def test_excludes_empty_and_whitespace_cells(self, mock_get_service):
        """空セル・空白のみセル・空行は集合から除外される。"""
        service = self._build_service(
            ["出力一覧"],
            [["001-01-0"], [""], ["   "], [], ["002-03-4"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, {"001-01-0", "002-03-4"})

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_sheet_not_created(self, mock_get_service):
        """出力一覧シートが未作成なら空集合（values.get を呼ばない）。"""
        service = self._build_service(["Sheet1"], None)
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, set())
        service.spreadsheets.return_value.values.return_value.get.assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_only_header(self, mock_get_service):
        """ヘッダー行のみ（A2:A が空）なら空集合。"""
        service = self._build_service(["出力一覧"], [])
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, set())

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_values_key_missing(self, mock_get_service):
        """``values`` キーが無いレスポンスでも空集合を返す（KeyError にしない）。"""
        service = self._build_service(["出力一覧"], None)
        # シートは存在するが values.get が空 dict を返す状態にする
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {}
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, set())

    @patch("src.sheets_client.get_sheets_service")
    def test_uses_default_sheet_name_when_omitted(self, mock_get_service):
        """``sheet_name`` 省略時は ``OUTPUT_SHEET_NAME`` にフォールバックする。"""
        service = self._build_service(
            [sheets_client.OUTPUT_SHEET_NAME], [["003-04-5"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_processed_management_numbers(
            spreadsheet_id="sid",
        )

        self.assertEqual(result, {"003-04-5"})
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertIn(sheets_client.OUTPUT_SHEET_NAME, get_call.kwargs["range"])

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.get_processed_management_numbers()


class TestAppendClinicFolderRecord(unittest.TestCase):
    """``append_clinic_folder_record``（医院フォルダURLシートへの 1 行追記）。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_creates_sheet_and_writes_three_column_header_when_missing(
        self, mock_get_service
    ):
        """医院シート未作成なら作成し、3 列ヘッダーを書き込む。"""
        service = _build_service_with_sheets(["Sheet1"])
        mock_get_service.return_value = service

        sheets_client.append_clinic_folder_record(
            clinic_number="001",
            clinic_name="三浦歯科医院",
            clinic_folder_url="https://drive.google.com/drive/folders/abc",
            spreadsheet_id="sheet_id_xxx",
            sheet_name="出力一覧_医院",
        )

        # addSheet が呼ばれた
        batch_update_call = service.spreadsheets.return_value.batchUpdate.call_args
        add_sheet = batch_update_call.kwargs["body"]["requests"][0]["addSheet"]
        self.assertEqual(add_sheet["properties"]["title"], "出力一覧_医院")

        # ヘッダーは 3 列（医院番号 / 医院名 / 医院フォルダURL）、range は A1:C1
        update_call = service.spreadsheets.return_value.values.return_value.update.call_args
        self.assertIn("'出力一覧_医院'!A1:C1", update_call.kwargs["range"])
        self.assertEqual(
            update_call.kwargs["body"]["values"][0],
            ["医院番号", "医院名", "医院フォルダURL"],
        )

        # データ行は A:C に append
        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertIn("'出力一覧_医院'!A:C", append_call.kwargs["range"])
        appended_row = append_call.kwargs["body"]["values"][0]
        self.assertEqual(
            appended_row,
            ["001", "三浦歯科医院",
             "https://drive.google.com/drive/folders/abc"],
        )
        # RAW で書き込む（医院番号の先頭ゼロや URL を保持）
        self.assertEqual(append_call.kwargs["valueInputOption"], "RAW")

    @patch("src.sheets_client.get_sheets_service")
    def test_skips_sheet_creation_when_already_exists(self, mock_get_service):
        """医院シートが既にありヘッダーもあれば addSheet / ヘッダー書き込みなし。"""
        service = _build_service_with_sheets(["Sheet1", "出力一覧_医院"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["医院番号", "医院名", "医院フォルダURL"]]
        }
        mock_get_service.return_value = service

        sheets_client.append_clinic_folder_record(
            clinic_number="002",
            clinic_name="山本歯科",
            clinic_folder_url="https://drive.google.com/drive/folders/def",
            spreadsheet_id="sid",
            sheet_name="出力一覧_医院",
        )

        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        service.spreadsheets.return_value.values.return_value.update.assert_not_called()
        service.spreadsheets.return_value.values.return_value.append.assert_called_once()

    @patch("src.sheets_client.get_sheets_service")
    def test_appends_exactly_three_columns(self, mock_get_service):
        """append される行は医院番号 / 医院名 / 医院フォルダURL の 3 列。"""
        service = _build_service_with_sheets(["出力一覧_医院"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["医院番号"]]
        }
        mock_get_service.return_value = service

        sheets_client.append_clinic_folder_record(
            clinic_number="00123",
            clinic_name="クリニック",
            clinic_folder_url="https://drive.google.com/drive/folders/ghi",
            spreadsheet_id="sid",
            sheet_name="出力一覧_医院",
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        appended_row = append_call.kwargs["body"]["values"][0]
        self.assertEqual(len(appended_row), 3)
        self.assertEqual(appended_row[0], "00123")
        self.assertEqual(appended_row[1], "クリニック")
        self.assertEqual(
            appended_row[2], "https://drive.google.com/drive/folders/ghi"
        )

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.append_clinic_folder_record(
                    clinic_number="001",
                    clinic_name="A",
                    clinic_folder_url="url",
                )

    @patch("src.sheets_client.get_sheets_service")
    def test_does_not_break_output_sheet_seven_column_header(
        self, mock_get_service
    ):
        """医院シート（3 列）作成は出力一覧シート（7 列）ヘッダーを壊さない。

        汎用ヘルパー ``_ensure_sheet_with_header`` が列数をヘッダー長から
        決めるため、医院シートは A1:C1、出力一覧シートは A1:G1 と独立する。
        """
        service = _build_service_with_sheets(["出力一覧"])
        mock_get_service.return_value = service

        # 出力一覧シートに 1 行追記 → ヘッダーは 7 列
        sheets_client.append_output_record(
            management_number="001-01-0",
            clinic_name="A",
            person_name="B",
            sample_name="x.pdf",
            drive_url="url",
            spreadsheet_id="sid",
            sheet_name="出力一覧",
            processed_at="2026-05-21",
        )
        output_update = service.spreadsheets.return_value.values.return_value.update.call_args
        self.assertEqual(len(output_update.kwargs["body"]["values"][0]), 7)
        self.assertIn("A1:G1", output_update.kwargs["range"])


class TestGetRecordedClinicNumbers(unittest.TestCase):
    """``get_recorded_clinic_numbers``（医院シート重複防止のキー取得）。"""

    @staticmethod
    def _build_service(
        existing_sheet_titles: list[str],
        a_column_values: list[list[str]] | None,
    ) -> MagicMock:
        """シート一覧と A2:A の値を持つ Sheets サービスのモック。

        ``a_column_values`` が ``None`` のとき ``values`` キー無しを再現する。
        """
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}} for t in existing_sheet_titles
            ]
        }
        get_result: dict = {}
        if a_column_values is not None:
            get_result["values"] = a_column_values
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = get_result
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_set_of_clinic_numbers(self, mock_get_service):
        """複数行の A列から医院番号の集合を返す。"""
        service = self._build_service(
            ["出力一覧_医院"],
            [["001"], ["002"], ["00123"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_clinic_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧_医院",
        )

        self.assertEqual(result, {"001", "002", "00123"})
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["range"], "'出力一覧_医院'!A2:A")

    @patch("src.sheets_client.get_sheets_service")
    def test_excludes_empty_and_whitespace_cells(self, mock_get_service):
        """空セル・空白のみセル・空行は集合から除外される。"""
        service = self._build_service(
            ["出力一覧_医院"],
            [["001"], [""], ["   "], [], ["002"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_clinic_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧_医院",
        )

        self.assertEqual(result, {"001", "002"})

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_sheet_not_created(self, mock_get_service):
        """医院シートが未作成なら空集合（values.get を呼ばない）。"""
        service = self._build_service(["Sheet1"], None)
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_clinic_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧_医院",
        )

        self.assertEqual(result, set())
        service.spreadsheets.return_value.values.return_value.get.assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_only_header(self, mock_get_service):
        """ヘッダー行のみ（A2:A が空）なら空集合。"""
        service = self._build_service(["出力一覧_医院"], [])
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_clinic_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧_医院",
        )

        self.assertEqual(result, set())

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_values_key_missing(self, mock_get_service):
        """``values`` キーが無いレスポンスでも空集合を返す（KeyError にしない）。"""
        service = self._build_service(["出力一覧_医院"], None)
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {}
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_clinic_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧_医院",
        )

        self.assertEqual(result, set())

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.get_recorded_clinic_numbers()


class TestAppendTeamFolderRecord(unittest.TestCase):
    """``append_team_folder_record``（チームフォルダURLシートへの 1 行追記、Phase 28）。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_creates_sheet_and_writes_two_column_header_when_missing(
        self, mock_get_service
    ):
        """チームシート未作成なら作成し、2 列ヘッダーを書き込む。"""
        service = _build_service_with_sheets(["Sheet1"])
        mock_get_service.return_value = service

        sheets_client.append_team_folder_record(
            team_name="大阪4班",
            team_folder_url="https://drive.google.com/drive/folders/team_abc",
            spreadsheet_id="sheet_id_xxx",
            sheet_name="出力一覧_チーム",
        )

        # addSheet が呼ばれた
        batch_update_call = service.spreadsheets.return_value.batchUpdate.call_args
        add_sheet = batch_update_call.kwargs["body"]["requests"][0]["addSheet"]
        self.assertEqual(add_sheet["properties"]["title"], "出力一覧_チーム")

        # ヘッダーは 2 列（チーム名 / チームフォルダURL）、range は A1:B1
        update_call = service.spreadsheets.return_value.values.return_value.update.call_args
        self.assertIn("'出力一覧_チーム'!A1:B1", update_call.kwargs["range"])
        self.assertEqual(
            update_call.kwargs["body"]["values"][0],
            ["チーム名", "チームフォルダURL"],
        )

        # データ行は A:B に append、RAW で書き込む
        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertIn("'出力一覧_チーム'!A:B", append_call.kwargs["range"])
        self.assertEqual(
            append_call.kwargs["body"]["values"][0],
            ["大阪4班", "https://drive.google.com/drive/folders/team_abc"],
        )
        self.assertEqual(append_call.kwargs["valueInputOption"], "RAW")

    @patch("src.sheets_client.get_sheets_service")
    def test_skips_sheet_creation_when_already_exists(self, mock_get_service):
        """チームシートが既にありヘッダーもあれば addSheet / ヘッダー書き込みなし。"""
        service = _build_service_with_sheets(["Sheet1", "出力一覧_チーム"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["チーム名", "チームフォルダURL"]]
        }
        mock_get_service.return_value = service

        sheets_client.append_team_folder_record(
            team_name="大阪7班",
            team_folder_url="https://drive.google.com/drive/folders/team_def",
            spreadsheet_id="sid",
            sheet_name="出力一覧_チーム",
        )

        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        service.spreadsheets.return_value.values.return_value.update.assert_not_called()
        service.spreadsheets.return_value.values.return_value.append.assert_called_once()

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.append_team_folder_record(
                    team_name="大阪4班",
                    team_folder_url="url",
                )


class TestGetRecordedTeamNames(unittest.TestCase):
    """``get_recorded_team_names``（チームシート重複防止のキー取得、Phase 28）。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_set_of_team_names(self, mock_get_service):
        """複数行の A列からチーム名の集合を返す（strip 済み）。"""
        service = TestGetRecordedClinicNumbers._build_service(
            ["出力一覧_チーム"],
            [["大阪4班"], ["大阪7班 "], ["大阪1班"]],
        )
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_team_names(
            spreadsheet_id="sid", sheet_name="出力一覧_チーム",
        )

        self.assertEqual(result, {"大阪4班", "大阪7班", "大阪1班"})
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["range"], "'出力一覧_チーム'!A2:A")

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_set_when_sheet_not_created(self, mock_get_service):
        """チームシートが未作成なら空集合（values.get を呼ばない）。"""
        service = TestGetRecordedClinicNumbers._build_service(["Sheet1"], None)
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_team_names(
            spreadsheet_id="sid", sheet_name="出力一覧_チーム",
        )

        self.assertEqual(result, set())
        service.spreadsheets.return_value.values.return_value.get.assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_excludes_empty_cells_and_handles_missing_values_key(
        self, mock_get_service
    ):
        """空セル除外 + ``values`` キー欠落でも KeyError にしない。"""
        service = TestGetRecordedClinicNumbers._build_service(
            ["出力一覧_チーム"],
            [["大阪4班"], [""], []],
        )
        mock_get_service.return_value = service
        self.assertEqual(
            sheets_client.get_recorded_team_names(
                spreadsheet_id="sid", sheet_name="出力一覧_チーム",
            ),
            {"大阪4班"},
        )

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.get_recorded_team_names()


# ─────────────────────────────────────────────────────────────────────
# Sheets API の再試行（``_execute`` / ``is_transient_google_error``、#125）
# ─────────────────────────────────────────────────────────────────────


def _http_error(status: int, content: bytes | None = None) -> HttpError:
    """googleapiclient が送出するのと同じ形の ``HttpError``（本文は省略可）。"""
    if content is None:
        content = b'{"error": {"code": %d, "message": "error %d"}}' % (status, status)
    return HttpError(httplib2.Response({"status": status}), content)


# 回数制限の 403（googleapiclient の内蔵リトライが再試行していたもの）。
# Google API の JSON エラー本文の 2 つの形: object（error.errors[0].reason）と
# 配列（[0].error.errors.reason）。
_RATE_LIMIT_403 = (
    b'{"error": {"errors": [{"domain": "usageLimits", "reason": "rateLimitExceeded",'
    b' "message": "Rate Limit Exceeded"}], "code": 403, "message": "Rate Limit Exceeded"}}'
)
_USER_RATE_LIMIT_403 = (
    b'{"error": {"errors": [{"domain": "usageLimits", "reason": "userRateLimitExceeded",'
    b' "message": "User Rate Limit Exceeded"}], "code": 403,'
    b' "message": "User Rate Limit Exceeded"}}'
)
_RATE_LIMIT_403_LIST_SHAPE = (
    b'[{"error": {"code": 403, "message": "Rate Limit Exceeded",'
    b' "errors": {"reason": "rateLimitExceeded"}}}]'
)


# ─────────────────────────────────────────────────────────────────────
# 範囲を API と同じく読むメモリ上の Sheets（タブ名の引用符・タブ作成の再試行の検証用）
# ─────────────────────────────────────────────────────────────────────

# A1 記法の範囲: ``'タブ名'!セル``（タブ名の中の ' は ''）か、引用符なしの ``タブ名!セル``。
# Sheets API は ' や ! を含むタブ名を、引用符で囲まない範囲では読めない（HTTP 400）。
_A1_RANGE = re.compile(
    r"^(?:'((?:[^']|'')+)'|([^'!]+))!([A-Z])(\d*)(?::([A-Z])(\d*))?$"
)


def _unparsable_range() -> HttpError:
    """読めない範囲・無いタブの範囲への HTTP 400（Sheets API と同じ）。"""
    return _http_error(400, b'{"error": {"code": 400, "message": "Unable to parse range"}}')


def _already_exists(title: str) -> HttpError:
    """addSheet で同名のタブがあるときの HTTP 400（Sheets API と同じ文面）。"""
    message = (
        f'Invalid requests[0].addSheet: A sheet with the name "{title}" already exists.'
        " Please enter another name."
    )
    return _http_error(400, json.dumps({"error": {"code": 400, "message": message}}).encode())


def _lazy_request(run: Callable[[], Any]) -> MagicMock:
    """``execute()`` のたびに ``run()`` を呼ぶリクエスト（再試行のたびに評価し直す）。"""
    request = MagicMock()
    request.execute.side_effect = lambda *args, **kwargs: run()
    return request


def _fake_sheets(tabs: dict[str, list[list[str]]]) -> MagicMock:
    """``tabs``（タブ名 → 行のリスト）をメモリ上に持つ Sheets サービスのモック。

    範囲は API と同じく読む（引用符で囲まれていない ' や ! を含むタブ名・無いタブは
    HTTP 400）。values.get / batchGet は範囲の行・列を返し、values.update は範囲の
    位置へ書き、values.append は末尾に足し、batchUpdate の addSheet はタブを作る
    （同名のタブがあれば ``_already_exists``）。
    """
    service = MagicMock()
    spreadsheets = service.spreadsheets.return_value
    values = spreadsheets.values.return_value

    def _locate(range_: str) -> tuple[list[list[str]], int, int | None, int, int]:
        """範囲 → (タブの行, 先頭行, 末尾行の次 or None, 先頭列, 末尾列の次)。"""
        match = _A1_RANGE.match(range_)
        if match is None:
            raise _unparsable_range()
        quoted, plain, first_col, first_row, last_col, last_row = match.groups()
        title = plain if quoted is None else quoted.replace("''", "'")
        if title not in tabs:
            raise _unparsable_range()
        top = int(first_row) - 1 if first_row else 0
        if last_col is None:  # 1 セル（例 D2）
            bottom = top + 1 if first_row else None
        else:
            bottom = int(last_row) if last_row else None
        left = ord(first_col) - ord("A")
        right = ord(last_col or first_col) - ord("A") + 1
        return tabs[title], top, bottom, left, right

    def _read(range_: str) -> list[list[str]]:
        rows, top, bottom, left, right = _locate(range_)
        return [list(row[left:right]) for row in rows[top:bottom]]

    def _get(range_: str) -> dict:
        rows = _read(range_)
        return {"values": rows} if rows else {}  # 空なら API も values を返さない

    def _write(range_: str, body: dict) -> dict:
        rows, top, _bottom, left, _right = _locate(range_)
        for offset, new_row in enumerate(body["values"]):
            while len(rows) <= top + offset:
                rows.append([])
            row = rows[top + offset]
            row.extend([""] * (left - len(row)))
            row[left:left + len(new_row)] = list(new_row)
        return {}

    def _append(range_: str, body: dict) -> dict:
        rows = _locate(range_)[0]
        rows.extend(list(row) for row in body["values"])
        return {}

    def _add_sheet(body: dict) -> dict:
        title = body["requests"][0]["addSheet"]["properties"]["title"]
        if title in tabs:
            raise _already_exists(title)
        tabs[title] = []
        return {}

    spreadsheets.get.side_effect = lambda **kw: _lazy_request(
        lambda: {"sheets": [{"properties": {"title": t}} for t in tabs]}
    )
    spreadsheets.batchUpdate.side_effect = lambda **kw: _lazy_request(
        lambda: _add_sheet(kw["body"])
    )
    values.get.side_effect = lambda **kw: _lazy_request(lambda: _get(kw["range"]))
    values.batchGet.side_effect = lambda **kw: _lazy_request(
        lambda: {"valueRanges": [{"values": _read(r)} for r in kw["ranges"]]}
    )
    values.update.side_effect = lambda **kw: _lazy_request(
        lambda: _write(kw["range"], kw["body"])
    )
    values.append.side_effect = lambda **kw: _lazy_request(
        lambda: _append(kw["range"], kw["body"])
    )
    return service


class _FakeClock:
    """``sheets_client.time`` の代わり。sleep は実際には待たず時計を進めるだけ。"""

    def __init__(self) -> None:
        self.now = 10_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestIsTransientGoogleError(unittest.TestCase):
    """一過性エラー（待てば成功し得る）と恒久エラーの分類表。"""

    def test_classification_table(self):
        cases = [
            (_http_error(408), True),
            (_http_error(409), True),   # Sheets ABORTED（#125 の 2 件目）
            (_http_error(429), True),
            (_http_error(500), True),
            (_http_error(502), True),
            (_http_error(503), True),
            (_http_error(504), True),
            (TimeoutError("The read operation timed out"), True),  # #125 の 1 件目
            (socket.timeout("timed out"), True),
            (ConnectionResetError(104, "Connection reset by peer"), True),
            (ConnectionRefusedError(111, "Connection refused"), True),
            (ssl.SSLError("EOF occurred in violation of protocol"), True),
            (httplib2.ServerNotFoundError("Unable to find the server"), True),
            (TransportError("connection aborted"), True),
            (_http_error(400), False),
            (_http_error(401), False),
            (_http_error(403), False),
            (_http_error(404), False),
            (RefreshError("invalid_grant: Token has been expired or revoked."), False),
            (ValueError("bad"), False),
            (KeyError("sheets"), False),
            (RuntimeError("bug"), False),
        ]
        for exc, expected in cases:
            with self.subTest(exc=repr(exc)):
                self.assertIs(sheets_client.is_transient_google_error(exc), expected)

    def test_403_only_rate_limit_reasons_are_transient(self):
        """403 は googleapiclient の内蔵リトライと同じ規則: 理由が回数制限のときだけ。"""
        cases = [
            # 回数制限（object の形 / 配列の形）→ 再試行
            ("rateLimitExceeded", _RATE_LIMIT_403, True),
            ("userRateLimitExceeded", _USER_RATE_LIMIT_403, True),
            ("配列の形", _RATE_LIMIT_403_LIST_SHAPE, True),
            # errors が無ければ status、それも無ければ message の値そのもの
            ("message の値", b'{"error": {"code": 403, "message": "rateLimitExceeded"}}',
             True),
            ("status が message より先",
             b'{"error": {"code": 403, "status": "PERMISSION_DENIED",'
             b' "message": "rateLimitExceeded"}}', False),
            # 回数制限以外の 403 → 恒久
            ("権限なし（Sheets v4）",
             b'{"error": {"code": 403, "message": "The caller does not have permission",'
             b' "status": "PERMISSION_DENIED"}}', False),
            ("スコープ不足",
             b'{"error": {"code": 403, "message": "Request had insufficient authentication'
             b' scopes.", "errors": [{"message": "Insufficient Permission", "domain":'
             b' "global", "reason": "insufficientPermissions"}], "status":'
             b' "PERMISSION_DENIED"}}', False),
            # error.details は読まない（googleapiclient も読まない）
            ("details の理由",
             b'{"error": {"code": 403, "message": "Quota exceeded", "status":'
             b' "PERMISSION_DENIED", "details": [{"@type":'
             b' "type.googleapis.com/google.rpc.ErrorInfo", "reason":'
             b' "RATE_LIMIT_EXCEEDED", "domain": "googleapis.com"}]}}', False),
            # 読めない本文 → 恒久（例外も出さない）
            ("HTML", b"<html><body>403 Forbidden</body></html>", False),
            ("空", b"", False),
            ("UTF-8 でない", b"\xff\xfe\x00", False),
            ("error が文字列", b'{"error": "rateLimitExceeded"}', False),
            ("error が数値", b'{"error": 5}', False),
            ("errors が空", b'{"error": {"code": 403, "errors": []}}', False),
            ("配列の形で errors がリスト",
             b'[{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}]', False),
            ("reason がリスト",
             b'{"error": {"errors": [{"reason": ["rateLimitExceeded"]}]}}', False),
            ("null", b"null", False),
            ("空の配列", b"[]", False),
        ]
        for name, content, expected in cases:
            with self.subTest(name):
                self.assertIs(
                    sheets_client.is_transient_google_error(_http_error(403, content)),
                    expected,
                )


class TestSheetsExecuteRetry(unittest.TestCase):
    """``_execute``: 一過性エラーを時間の枠（書き込み 900 秒 / 読み取り 120 秒）で再試行。

    時計と sleep は ``_FakeClock`` に差し替える（実際には待たない）。
    """

    def setUp(self):
        self.clock = _FakeClock()
        patches = [
            patch.object(sheets_client, "time", self.clock),
            patch.object(sheets_client.random, "uniform", return_value=1.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        throttle = patch.object(sheets_client, "_throttle_sheets_write")
        self.throttle = throttle.start()
        self.addCleanup(throttle.stop)

    def _request(self, *outcomes, seconds_per_attempt: float = 0.0):
        """``execute()`` が outcomes を順に返す（例外なら送出する）リクエスト。

        ``seconds_per_attempt`` で 1 回の試行にかかる時間（例: HTTP の 60 秒
        タイムアウト）を時計に足す。
        """
        remaining = list(outcomes)

        def _execute_once(*args, **kwargs):
            self.clock.now += seconds_per_attempt
            outcome = remaining.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        request = MagicMock()
        request.execute.side_effect = _execute_once
        return request

    def test_409_retried_then_succeeds(self):
        """#125: HTTP 409（ABORTED）は googleapiclient では再試行されなかった。"""
        request = self._request(_http_error(409), {"updates": 1})

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            result = sheets_client._execute(request, write=True)

        self.assertEqual(result, {"updates": 1})
        self.assertEqual(request.execute.call_count, 2)
        # googleapiclient 内蔵の再試行（num_retries）は使わない = 再試行を二重にしない
        request.execute.assert_called_with()
        self.assertEqual(self.clock.sleeps, [4.0])
        joined = "\n".join(logs.output)
        self.assertIn("Sheets API 一過性エラー（1回目, 経過 0秒）: HttpError 409", joined)
        self.assertIn("4.0秒後に再試行", joined)
        self.assertIn("Sheets API 再試行で回復", joined)

    def test_success_without_retry_logs_nothing(self):
        request = self._request({"values": []})
        with self.assertNoLogs("jissen_comment", level="INFO"):
            self.assertEqual(sheets_client._execute(request), {"values": []})
        self.assertEqual(self.clock.sleeps, [])

    def test_timeout_storm_retried_until_write_budget_then_raised(self):
        """タイムアウト（1 試行 60 秒）が続くと、経過 900 秒を過ぎた失敗で諦める。"""
        storm = [TimeoutError("The read operation timed out")] * 30
        request = self._request(*storm, seconds_per_attempt=60.0)

        with self.assertLogs("jissen_comment", level="WARNING") as logs:
            with self.assertRaises(TimeoutError):
                sheets_client._execute(request, write=True)

        # 待ち 4, 8, 16, 32, 60, 60, ... と 60 秒の試行 → 10 回目（経過 960 秒）で打ち切り
        self.assertEqual(request.execute.call_count, 10)
        self.assertEqual(self.clock.sleeps, [4, 8, 16, 32, 60, 60, 60, 60, 60])
        self.assertEqual(self.clock.now - 10_000.0, 960.0)
        self.assertIn("再試行を打ち切り（10回目, 経過 960秒）: TimeoutError", logs.output[-1])

    def test_read_uses_shorter_budget(self):
        """読み取りは 120 秒で諦める（同じタイムアウトの嵐で 2 回目の失敗で打ち切り）。"""
        storm = [TimeoutError("The read operation timed out")] * 30
        request = self._request(*storm, seconds_per_attempt=60.0)

        with self.assertRaises(TimeoutError):
            sheets_client._execute(request)

        self.assertEqual(request.execute.call_count, 2)
        self.assertEqual(self.clock.sleeps, [4])

    def test_outage_shorter_than_write_budget_is_ridden_out(self):
        """#125 の再現: 約 12.5 分のタイムアウトの後に回復 → 例外なしで記録できる。"""
        outcomes = [TimeoutError("The read operation timed out")] * 9 + [{"ok": True}]
        request = self._request(*outcomes, seconds_per_attempt=60.0)

        self.assertEqual(sheets_client._execute(request, write=True), {"ok": True})
        self.assertEqual(request.execute.call_count, 10)

    def test_permanent_errors_raised_immediately_without_retry(self):
        for exc in (
            _http_error(400), _http_error(401), _http_error(403), _http_error(404),
            RefreshError("invalid_grant"), ValueError("bug"),
        ):
            with self.subTest(exc=repr(exc)):
                self.clock.sleeps.clear()
                request = self._request(exc, {"never": "reached"})
                with self.assertRaises(type(exc)) as cm:
                    sheets_client._execute(request, write=True)
                self.assertIs(cm.exception, exc)
                self.assertEqual(request.execute.call_count, 1)
                self.assertEqual(self.clock.sleeps, [])

    def test_other_transient_errors_retried(self):
        for exc in (
            _http_error(429), _http_error(500), _http_error(503),
            _http_error(403, _RATE_LIMIT_403), _http_error(403, _USER_RATE_LIMIT_403),
            ConnectionResetError(104, "Connection reset by peer"),
            ssl.SSLError("EOF occurred in violation of protocol"),
            TransportError("token refresh: connection aborted"),
        ):
            with self.subTest(exc=repr(exc)):
                request = self._request(exc, {"ok": True})
                self.assertEqual(sheets_client._execute(request), {"ok": True})
                self.assertEqual(request.execute.call_count, 2)

    def test_backoff_grows_to_60_seconds_with_jitter(self):
        """待ち時間は min(4 * 2**(k-1), 60) × 0.5〜1.0。"""
        request = self._request(*([_http_error(503)] * 6), {"ok": True})
        with patch.object(sheets_client.random, "uniform", return_value=0.5) as jitter:
            sheets_client._execute(request, write=True)
        jitter.assert_called_with(0.5, 1.0)
        self.assertEqual(self.clock.sleeps, [2, 4, 8, 16, 30, 30])

    def test_write_throttles_once_per_attempt(self):
        """P-023: 再試行も quota を使うため、書き込みは試行ごとに throttle する。"""
        request = self._request(_http_error(409), _http_error(503), {"ok": True})
        sheets_client._execute(request, write=True)
        self.assertEqual(request.execute.call_count, 3)
        self.assertEqual(self.throttle.call_count, 3)

    def test_read_is_not_throttled(self):
        request = self._request(_http_error(503), {"ok": True})
        sheets_client._execute(request)
        self.throttle.assert_not_called()

    def test_budget_override_extends_a_read_without_throttling_it(self):
        """``budget_s``: 読み取りに書き込みと同じ枠を使わせる（throttle はしない）。"""
        storm = [TimeoutError("The read operation timed out")] * 3 + [{"ok": True}]
        request = self._request(*storm, seconds_per_attempt=60.0)

        result = sheets_client._execute(
            request, budget_s=sheets_client._SHEETS_WRITE_RETRY_BUDGET_S,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(request.execute.call_count, 4)  # 経過 192 秒の失敗も再試行
        self.throttle.assert_not_called()


class TestSetupReadsBeforeWriteUseWriteBudget(unittest.TestCase):
    """追記の直前にタブを準備する読み取り（タブ一覧・ヘッダー行）は書き込みと同じ
    15 分の枠で再試行する（2 分で諦めると、Drive 保存済みの PDF の記録が落ちる）。
    再投入（二重課金）を防ぐ未回収バッチの確認も同じ枠。実行開始時に読む参加者
    マスターは 2 分のまま。
    """

    def setUp(self):
        self.clock = _FakeClock()
        for p in (
            patch.object(sheets_client, "time", self.clock),
            patch.object(sheets_client.random, "uniform", return_value=1.0),
        ):
            p.start()
            self.addCleanup(p.stop)
        throttle = patch.object(sheets_client, "_throttle_sheets_write")
        self.throttle = throttle.start()
        self.addCleanup(throttle.stop)

    def _stormy(self, result: dict, timeouts: int):
        """``timeouts`` 回タイムアウト（1 回 60 秒）してから ``result`` を返す execute。"""
        outcomes: list = [TimeoutError("The read operation timed out")] * timeouts
        outcomes.append(result)

        def _execute_once(*args, **kwargs):
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                self.clock.now += 60.0
                raise outcome
            return outcome

        return MagicMock(side_effect=_execute_once)

    def _service(self, title: str, header: list[str], timeouts: int) -> MagicMock:
        """タブ一覧・ヘッダー行の読み取りがそれぞれ ``timeouts`` 回タイムアウトする。"""
        service = MagicMock()
        spreadsheets = service.spreadsheets.return_value
        spreadsheets.get.return_value.execute = self._stormy(
            {"sheets": [{"properties": {"title": title}}]}, timeouts,
        )
        values = spreadsheets.values.return_value
        values.get.return_value.execute = self._stormy({"values": [header]}, timeouts)
        values.append.return_value.execute.return_value = {}
        return service

    def test_storm_longer_than_read_budget_is_ridden_out_then_append_succeeds(self):
        writes = [
            ("append_output_record", "出力一覧", sheets_client._OUTPUT_HEADER,
             lambda: sheets_client.append_output_record(
                 management_number="256-16-0", clinic_name="三浦歯科医院",
                 person_name="白川 蓮", sample_name="接遇改善", drive_url="url",
                 spreadsheet_id="sid", sheet_name="出力一覧",
                 source_file_name="256-16-0【B3】実践事例_接遇改善.pdf",
             )),
            ("append_completion_marker", "出力一覧", sheets_client._OUTPUT_HEADER,
             lambda: sheets_client.append_completion_marker(
                 spreadsheet_id="sid", sheet_name="出力一覧", summary="成功 1件",
             )),
            ("append_clinic_folder_record", "出力一覧_医院",
             sheets_client._CLINIC_SHEET_HEADER,
             lambda: sheets_client.append_clinic_folder_record(
                 clinic_number="256", clinic_name="三浦歯科医院",
                 clinic_folder_url="url", spreadsheet_id="sid",
                 sheet_name="出力一覧_医院",
             )),
            ("append_team_folder_record", "出力一覧_チーム",
             sheets_client._TEAM_SHEET_HEADER,
             lambda: sheets_client.append_team_folder_record(
                 team_name="A班", team_folder_url="url", spreadsheet_id="sid",
                 sheet_name="出力一覧_チーム",
             )),
            ("append_batch_record", sheets_client.BATCH_STATE_SHEET_NAME,
             sheets_client._BATCH_STATE_HEADER,
             lambda: sheets_client.append_batch_record(
                 "出力一覧", "msgbatch_1", sheets_client.BATCH_STATE_SUBMITTED,
                 spreadsheet_id="sid",
             )),
        ]
        for name, title, header, write in writes:
            with self.subTest(name):
                sheets_client._reset_ensured_sheets_cache()
                sheets_client.reset_service_cache()
                self.throttle.reset_mock()
                started = self.clock.now
                # 各読み取り: 60 秒のタイムアウト 3 回 + 待ち 4・8・16 秒 → 208 秒で成功
                service = self._service(title, list(header), timeouts=3)

                with patch.object(
                    sheets_client, "get_sheets_service", return_value=service,
                ):
                    write()  # 2 分の枠なら 2 回目の失敗（経過 124 秒）で送出していた

                spreadsheets = service.spreadsheets.return_value
                self.assertEqual(spreadsheets.get.return_value.execute.call_count, 4)
                self.assertEqual(
                    spreadsheets.values.return_value.get.return_value.execute.call_count,
                    4,
                )
                append = spreadsheets.values.return_value.append
                append.assert_called_once()
                self.assertTrue(append.call_args.kwargs["range"].startswith(f"'{title}'!"))
                self.assertEqual(self.clock.now - started, 2 * 208)
                # 準備の読み取りは throttle しない（追記の 1 回だけ）
                self.assertEqual(self.throttle.call_count, 1)

    def test_open_batch_lookup_rides_out_storm_longer_than_read_budget(self):
        """未回収バッチの確認（再投入 = 二重課金の防止）は 2 分で諦めない。"""
        service = MagicMock()
        spreadsheets = service.spreadsheets.return_value
        # タブ一覧・状態行の読み取りが、それぞれ 60 秒のタイムアウト 3 回の後に成功
        spreadsheets.get.return_value.execute = self._stormy(
            {"sheets": [{"properties": {"title": sheets_client.BATCH_STATE_SHEET_NAME}}]}, 3,
        )
        spreadsheets.values.return_value.get.return_value.execute = self._stormy(
            {"values": [["2026-12-01 10:00:00", "出力一覧", "msgbatch_1",
                         sheets_client.BATCH_STATE_SUBMITTED]]}, 3,
        )
        started = self.clock.now

        with patch.object(sheets_client, "get_sheets_service", return_value=service):
            open_ids = sheets_client.get_open_batch_ids("出力一覧", spreadsheet_id="sid")

        self.assertEqual(open_ids, ["msgbatch_1"])
        self.assertEqual(spreadsheets.get.return_value.execute.call_count, 4)
        self.assertEqual(
            spreadsheets.values.return_value.get.return_value.execute.call_count, 4,
        )
        # 2 分の枠なら 2 回目の失敗（経過 124 秒）で送出していた
        self.assertEqual(self.clock.now - started, 2 * 208)
        self.throttle.assert_not_called()  # 読み取りは throttle しない

    def test_master_setup_read_at_run_start_keeps_read_budget(self):
        """実行開始時の参加者マスター（タブが無ければ作る）は 2 分で諦める。"""
        service = self._service("参加者マスター", list(sheets_client._MASTER_SHEET_HEADER), 3)

        with patch.object(sheets_client, "get_sheets_service", return_value=service):
            with self.assertRaises(TimeoutError):
                sheets_client.read_master_records(
                    spreadsheet_id="sid", sheet_name="参加者マスター",
                )

        self.assertEqual(
            service.spreadsheets.return_value.get.return_value.execute.call_count, 2,
        )
        self.assertEqual(self.clock.now - 10_000.0, 124.0)  # 60 + 4 + 60


class TestAddSheetCommittedButResponseLost(unittest.TestCase):
    """タブの作成（addSheet）がサーバーで反映された後に応答が失われる（タイムアウト /
    5xx）と、``_execute`` の再試行は恒久エラーの 400「already exists」になる。タブ一覧を
    読み直してタブがあれば作成済みとして続ける（新しいタブの最初の記録を落とさない。
    その PDF は Drive に保存済み）。
    """

    def setUp(self):
        self.clock = _FakeClock()
        self.tabs: dict[str, list[list[str]]] = {}
        self.service = _fake_sheets(self.tabs)
        for p in (
            patch.object(sheets_client, "time", self.clock),
            patch.object(sheets_client.random, "uniform", return_value=1.0),
            patch.object(sheets_client, "_throttle_sheets_write"),
            patch.object(sheets_client, "get_sheets_service", return_value=self.service),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.add_sheet_attempts = 0

    def _add_sheet_fails_with(self, first_error: Callable[[str], BaseException]) -> None:
        """addSheet の 1 回目は ``first_error(タイトル)`` を送出し、以降は通常どおり。"""

        def _add_sheet(**kwargs):
            title = kwargs["body"]["requests"][0]["addSheet"]["properties"]["title"]

            def run():
                self.add_sheet_attempts += 1
                if title in self.tabs:
                    raise _already_exists(title)
                if self.add_sheet_attempts == 1:
                    raise first_error(title)
                self.tabs[title] = []
                return {}

            return _lazy_request(run)

        self.service.spreadsheets.return_value.batchUpdate.side_effect = _add_sheet

    def _append_first_record(self) -> None:
        sheets_client.append_output_record(
            management_number="256-16-0", clinic_name="三浦歯科医院",
            person_name="白川 蓮", sample_name="接遇改善", drive_url="url",
            spreadsheet_id="sid", sheet_name="新セミナー",
            processed_at="2026-12-01 10:00:00",
            source_file_name="256-16-0【B3】実践事例_接遇改善.pdf",
        )

    def test_first_record_on_new_tab_is_written(self):
        def _committed_then_response_lost(title: str) -> BaseException:
            self.tabs[title] = []  # 作成はサーバーで反映された
            return TimeoutError("The read operation timed out")  # が、応答は失われた

        self._add_sheet_fails_with(_committed_then_response_lost)

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            self._append_first_record()

        self.assertEqual(self.tabs["新セミナー"], [
            list(sheets_client._OUTPUT_HEADER),
            ["256-16-0", "三浦歯科医院", "白川 蓮", "接遇改善", "url",
             "2026-12-01 10:00:00", "256-16-0【B3】実践事例_接遇改善.pdf"],
        ])
        self.assertEqual(self.add_sheet_attempts, 2)  # 応答の喪失 → 再試行で 400
        # タブ一覧を読み直して作成済みを確かめた（最初の確認 + 読み直し）
        self.assertEqual(self.service.spreadsheets.return_value.get.call_count, 2)
        self.assertIn("作成済みを確認", "\n".join(logs.output))

    def test_other_400_from_add_sheet_is_raised(self):
        """「already exists」以外の 400 は従来どおり送出する（タブ一覧も読み直さない）。"""
        error = _http_error(
            400,
            b'{"error": {"code": 400, "message": "Invalid requests[0].addSheet:'
            b' Sheet name is invalid."}}',
        )
        self._add_sheet_fails_with(lambda title: error)

        with self.assertRaises(HttpError) as cm:
            self._append_first_record()

        self.assertIs(cm.exception, error)
        self.assertNotIn("新セミナー", self.tabs)
        self.assertEqual(self.service.spreadsheets.return_value.get.call_count, 1)
        self.service.spreadsheets.return_value.values.return_value.append.assert_not_called()

    def test_already_exists_but_not_listed_is_raised(self):
        """「already exists」でも読み直したタブ一覧に無ければ作成済みとみなさない
        （例: 大文字小文字だけが違う既存タブとの衝突）。"""
        self._add_sheet_fails_with(_already_exists)

        with self.assertRaises(HttpError) as cm:
            self._append_first_record()

        self.assertIn("already exists", cm.exception.reason)
        self.assertNotIn("新セミナー", self.tabs)
        self.assertEqual(self.service.spreadsheets.return_value.get.call_count, 2)
        self.service.spreadsheets.return_value.values.return_value.append.assert_not_called()


class TestEverySheetsCallGoesThroughExecute(unittest.TestCase):
    """sheets_client の Sheets 呼び出しはすべて ``_execute`` を通る（再試行の漏れなし）。

    すべての ``execute()`` を「奇数回目は 409、偶数回目は成功」にすると、どの
    呼び出しも 1 回目が 409 になる。``_execute`` を通らない呼び出しが 1 つでも
    あれば、その 409 がそのまま送出されて失敗する。
    """

    def setUp(self):
        self.clock = _FakeClock()
        for p in (
            patch.object(sheets_client, "time", self.clock),
            patch.object(sheets_client, "SPREADSHEET_ID", "sid"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _flaky_service(self, existing_titles: list[str], values_result: dict) -> MagicMock:
        service = MagicMock()
        spreadsheets = service.spreadsheets.return_value
        values = spreadsheets.values.return_value
        results = {
            spreadsheets.get: {
                "sheets": [{"properties": {"title": t}} for t in existing_titles]
            },
            spreadsheets.batchUpdate: {},
            values.get: values_result,
            values.update: {},
            values.append: {},
            values.batchGet: {"valueRanges": [{"values": [["101-01", "三浦歯科"]]}]},
        }
        self.execute_mocks = []
        for method, result in results.items():
            calls = {"n": 0}

            def _execute_once(*args, _calls=calls, _result=result, **kwargs):
                self.assertEqual((args, kwargs), ((), {}))  # num_retries なし
                _calls["n"] += 1
                if _calls["n"] % 2 == 1:
                    raise _http_error(409)
                return _result

            method.return_value.execute.side_effect = _execute_once
            self.execute_mocks.append(method.return_value.execute)
        return service

    def test_every_read_and_write_retries_a_409(self):
        new_tab_calls = [
            ("append_output_record", lambda: sheets_client.append_output_record(
                management_number="256-16-0", clinic_name="三浦歯科医院",
                person_name="白川 蓮", sample_name="接遇改善", drive_url="url",
                source_file_name="256-16-0【B3】実践事例_接遇改善.pdf",
            )),
            ("append_completion_marker", lambda: sheets_client.append_completion_marker(
                summary="成功 1件 / エラー 0件",
            )),
            ("append_batch_record", lambda: sheets_client.append_batch_record(
                "出力一覧", "msgbatch_1", sheets_client.BATCH_STATE_SUBMITTED,
            )),
            ("append_clinic_folder_record", lambda: sheets_client.append_clinic_folder_record(
                clinic_number="256", clinic_name="三浦歯科医院",
                clinic_folder_url="url", sheet_name="出力一覧_医院",
            )),
            ("append_team_folder_record", lambda: sheets_client.append_team_folder_record(
                team_name="A班", team_folder_url="url", sheet_name="出力一覧_チーム",
            )),
            ("read_master_records(作成あり)", lambda: sheets_client.read_master_records(
                sheet_name="参加者マスター(新規)",
            )),
            ("update_status", lambda: sheets_client.update_status(2, "処理済み")),
        ]
        existing_tab_calls = [
            ("read_records", lambda: sheets_client.read_records()),
            ("get_processed_management_numbers",
             lambda: sheets_client.get_processed_management_numbers()),
            ("get_legacy_management_numbers",
             lambda: sheets_client.get_legacy_management_numbers()),
            ("get_recorded_main_destinations",
             lambda: sheets_client.get_recorded_main_destinations()),
            ("get_recorded_attachment_names",
             lambda: sheets_client.get_recorded_attachment_names()),
            ("get_open_batch_ids", lambda: sheets_client.get_open_batch_ids("出力一覧")),
            ("get_recorded_clinic_numbers",
             lambda: sheets_client.get_recorded_clinic_numbers(sheet_name="出力一覧")),
            ("get_recorded_team_names",
             lambda: sheets_client.get_recorded_team_names(sheet_name="出力一覧")),
            ("list_master_sheet_tabs", lambda: sheets_client.list_master_sheet_tabs()),
            ("read_master_records(作成なし)", lambda: sheets_client.read_master_records(
                sheet_name="参加者マスター(既存)", create_if_missing=False,
            )),
        ]
        cases = [(name, call, []) for name, call in new_tab_calls] + [
            (name, call, ["出力一覧", "_バッチ管理", "参加者マスター(既存)"])
            for name, call in existing_tab_calls
        ]
        for name, call, titles in cases:
            with self.subTest(name):
                sheets_client._reset_ensured_sheets_cache()
                sheets_client.reset_service_cache()
                sheets_client.reset_master_records_cache()
                with patch.object(
                    sheets_client, "get_sheets_service",
                    return_value=self._flaky_service(titles, {}),
                ):
                    call()  # 409 が漏れれば HttpError で失敗する
                executed = sum(m.call_count for m in self.execute_mocks)
                self.assertGreater(executed, 0)
                # どの呼び出しも「409 → 成功」の 2 回ずつ
                for m in self.execute_mocks:
                    self.assertEqual(m.call_count % 2, 0, name)


class TestAppendOutputRecordMemberRows(unittest.TestCase):
    """チーム事例: メンバーの行と報告者の行を 1 回の values.append で書く。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_members_first_reporter_last_in_one_append(self, mock_get_service):
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [list(sheets_client._OUTPUT_HEADER)]
        }
        mock_get_service.return_value = service
        reporter_file = "256-04-11-0【B3】チーム実践_接遇改善.pdf"

        with self.assertLogs("jissen_comment", level="INFO") as logs:
            sheets_client.append_output_record(
                management_number="256-04-11-0",
                clinic_name="三浦歯科医院",
                person_name="白川 蓮",
                sample_name="接遇改善",
                drive_url="https://drive/reporter",
                spreadsheet_id="sid",
                sheet_name="出力一覧",
                source_file_name=reporter_file,
                member_rows=[
                    {"clinic_name": "佐藤歯科", "person_name": "佐藤 花子",
                     "sample_name": "【チーム配布】接遇改善", "drive_url": "https://drive/m1"},
                    {"clinic_name": "鈴木歯科", "person_name": "鈴木 一郎",
                     "sample_name": "【チーム配布】接遇改善", "drive_url": "https://drive/m2"},
                ],
            )

        append = service.spreadsheets.return_value.values.return_value.append
        append.assert_called_once()
        self.assertEqual(append.call_args.kwargs["range"], "'出力一覧'!A:G")
        rows = append.call_args.kwargs["body"]["values"]
        self.assertEqual(
            [row[1:5] for row in rows],
            [
                ["佐藤歯科", "佐藤 花子", "【チーム配布】接遇改善", "https://drive/m1"],
                ["鈴木歯科", "鈴木 一郎", "【チーム配布】接遇改善", "https://drive/m2"],
                ["三浦歯科医院", "白川 蓮", "接遇改善", "https://drive/reporter"],
            ],
        )
        for row in rows:
            self.assertEqual(len(row), 7)
            self.assertEqual(row[0], "256-04-11-0")  # 報告者の管理番号
            self.assertEqual(row[6], reporter_file)  # G 列は報告者の PDF
        self.assertEqual(len({row[5] for row in rows}), 1)  # 処理日時は共通
        # ログは 1 行ずつ（氏名・医院名は伏せる）
        mask = sheets_client.mask_name
        added = [line for line in logs.output if "出力一覧に追加" in line]
        self.assertEqual(len(added), 3)
        self.assertIn(
            f"(256-04-11-0 / {mask('佐藤歯科')} / {mask('佐藤 花子')} / 【チーム配布】接遇改善)",
            added[0],
        )
        self.assertIn(
            f"(256-04-11-0 / {mask('三浦歯科医院')} / {mask('白川 蓮')} / 接遇改善)",
            added[2],
        )
        self.assertNotIn("佐藤 花子", "\n".join(logs.output))

    @patch("src.sheets_client.get_sheets_service")
    def test_without_member_rows_writes_single_row(self, mock_get_service):
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [list(sheets_client._OUTPUT_HEADER)]
        }
        mock_get_service.return_value = service

        for member_rows in (None, []):
            with self.subTest(member_rows=member_rows):
                sheets_client.append_output_record(
                    management_number="256-16-0", clinic_name="A", person_name="B",
                    sample_name="x", drive_url="url", spreadsheet_id="sid",
                    sheet_name="出力一覧", processed_at="2026-05-17",
                    member_rows=member_rows,
                )
                append = service.spreadsheets.return_value.values.return_value.append
                self.assertEqual(len(append.call_args.kwargs["body"]["values"]), 1)


# ─────────────────────────────────────────────────────────────────────
# 参加者マスターシート（医院名標準化 + Gmail 下書き用ルックアップ表）
# ─────────────────────────────────────────────────────────────────────


def _build_master_sheet_service(
    existing_sheet_titles: list[str],
    values: list[list[str]] | None,
) -> MagicMock:
    """参加者マスターシート読み取り用の Sheets サービス mock を作る。

    ``values`` は ``A:E`` の全行（ヘッダー含む）を表す。``None`` 指定で
    ``values`` キー無しを再現する。
    """
    service = MagicMock()
    service.spreadsheets.return_value.get.return_value.execute.return_value = {
        "sheets": [
            {"properties": {"title": t}} for t in existing_sheet_titles
        ]
    }
    # _ensure_sheet_with_header はヘッダー range で values.get を呼び、
    # その後 read_master_records が A:E で values.get を呼ぶ。両方を同じ
    # mock で返すと「ヘッダーは既にある」「データもこの内容」と見せかけられる。
    get_result: dict = {}
    if values is not None:
        get_result["values"] = values
    service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = get_result
    return service


class TestReadMasterRecords(unittest.TestCase):
    """``read_master_records``（参加者マスターシート読み取り）。

    A 列は「管理番号」（``101-01`` のような ``xxx-yy`` 形式）であり、
    先頭セグメント（``-`` の前）が医院コードで、PDF ファイル名先頭の
    医院コードと突合する。
    """

    @patch("src.sheets_client.get_sheets_service")
    def test_reads_records_from_existing_sheet(self, mock_get_service):
        """既存シートから複数行を読み取り MasterRecord のリストを返す。"""
        service = _build_master_sheet_service(
            ["参加者マスター"],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
                ["101-01", "三浦歯科医院", "白川 蓮", "東京会場", "ren@example.com"],
                ["101-02", "三浦歯科医院", "鈴木 一郎", "東京会場", "ichiro@example.com"],
                ["102-01", "山本歯科", "田中 太郎", "大阪会場", "tanaka@example.com"],
            ],
        )
        mock_get_service.return_value = service

        records = sheets_client.read_master_records(
            spreadsheet_id="sid", sheet_name="参加者マスター",
        )

        self.assertEqual(len(records), 3)
        self.assertEqual(records[0].management_number, "101-01")
        self.assertEqual(records[0].clinic_number, "101")  # 派生プロパティ
        self.assertEqual(records[0].clinic_name, "三浦歯科医院")
        self.assertEqual(records[0].participant_name, "白川 蓮")
        self.assertEqual(records[0].venue, "東京会場")
        self.assertEqual(records[0].email, "ren@example.com")
        self.assertEqual(records[2].management_number, "102-01")
        self.assertEqual(records[2].clinic_number, "102")
        self.assertEqual(records[2].email, "tanaka@example.com")

    @patch("src.sheets_client.get_sheets_service")
    def test_creates_sheet_when_not_exists_and_returns_empty(
        self, mock_get_service
    ):
        """シートが存在しなければ自動作成し（ヘッダー書き込み）空リストを返す。"""
        service = _build_master_sheet_service(["Sheet1"], None)
        mock_get_service.return_value = service

        records = sheets_client.read_master_records(
            spreadsheet_id="sid", sheet_name="参加者マスター",
        )

        batch_update_call = service.spreadsheets.return_value.batchUpdate.call_args
        add_sheet_request = batch_update_call.kwargs["body"]["requests"][0]["addSheet"]
        self.assertEqual(
            add_sheet_request["properties"]["title"], "参加者マスター"
        )
        update_call = service.spreadsheets.return_value.values.return_value.update.call_args
        # F 列「所属チーム」追加（Phase 24）でヘッダーは 6 列
        self.assertIn("'参加者マスター'!A1:F1", update_call.kwargs["range"])
        self.assertEqual(
            update_call.kwargs["body"]["values"][0],
            ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
        )
        self.assertEqual(records, [])

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_rows_are_skipped(self, mock_get_service):
        """管理番号も医院名も空の行は読み飛ばす。"""
        service = _build_master_sheet_service(
            ["参加者マスター"],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
                ["101-01", "三浦歯科医院", "白川 蓮", "東京会場", "ren@example.com"],
                ["", "", "", "", ""],  # 空行
                ["102-01", "山本歯科", "田中 太郎", "大阪会場", "tanaka@example.com"],
            ],
        )
        mock_get_service.return_value = service

        records = sheets_client.read_master_records(
            spreadsheet_id="sid", sheet_name="参加者マスター",
        )

        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].management_number, "101-01")
        self.assertEqual(records[1].management_number, "102-01")

    @patch("src.sheets_client.get_sheets_service")
    def test_invalid_email_warns_but_row_remains(self, mock_get_service):
        """形式不正のメールは空扱い + warning。行自体は残る（医院名 lookup 用）。"""
        service = _build_master_sheet_service(
            ["参加者マスター"],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
                ["101-01", "三浦歯科", "白川 蓮", "東京会場", "not-an-email"],
            ],
        )
        mock_get_service.return_value = service

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            records = sheets_client.read_master_records(
                spreadsheet_id="sid", sheet_name="参加者マスター",
            )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].management_number, "101-01")
        self.assertEqual(records[0].clinic_name, "三浦歯科")
        self.assertEqual(records[0].email, "")
        joined = "\n".join(log_ctx.output)
        self.assertIn("メールアドレス", joined)
        self.assertIn("形式が不正", joined)

    @patch("src.sheets_client.get_sheets_service")
    def test_uses_default_sheet_name_when_omitted(self, mock_get_service):
        """sheet_name 省略時は MASTER_SHEET_NAME にフォールバックする。"""
        service = _build_master_sheet_service(
            [sheets_client.MASTER_SHEET_NAME],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
                ["101-01", "A", "B", "東京", "b@example.com"],
            ],
        )
        mock_get_service.return_value = service

        sheets_client.read_master_records(spreadsheet_id="sid")

        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertIn(sheets_client.MASTER_SHEET_NAME, get_call.kwargs["range"])

    @patch("src.sheets_client.get_sheets_service")
    def test_uses_default_spreadsheet_id_when_omitted(self, mock_get_service):
        """spreadsheet_id 省略時は ``SPREADSHEET_ID`` を使う。"""
        service = _build_master_sheet_service(
            ["参加者マスター"],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
            ],
        )
        mock_get_service.return_value = service

        with patch.object(sheets_client, "SPREADSHEET_ID", "default_sid"):
            sheets_client.read_master_records(sheet_name="参加者マスター")

        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["spreadsheetId"], "default_sid")

    def test_raises_when_spreadsheet_id_missing(self):
        """``SPREADSHEET_ID`` 未設定 + 引数省略なら ValueError。"""
        with patch.object(sheets_client, "SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.read_master_records()


class TestLookupClinicName(unittest.TestCase):
    """``lookup_clinic_name`` の医院コード前方一致挙動。

    A 列の管理番号 ``101-01`` から派生する ``clinic_number == "101"`` を使う。
    """

    def _records(self) -> list[sheets_client.MasterRecord]:
        return [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科医院",
                participant_name="白川 蓮",
                venue="東京",
                email="ren@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="101-02",
                clinic_name="三浦歯科医院",
                participant_name="鈴木 一郎",
                venue="東京",
                email="ichiro@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="102-01",
                clinic_name="山本歯科",
                participant_name="田中 太郎",
                venue="大阪",
                email="tanaka@example.com",
            ),
        ]

    def test_exact_match_returns_clinic_name(self):
        """医院コードに一致する最初の行の医院名を返す。"""
        records = self._records()
        self.assertEqual(
            sheets_client.lookup_clinic_name(records, "101"), "三浦歯科医院"
        )
        self.assertEqual(
            sheets_client.lookup_clinic_name(records, "102"), "山本歯科"
        )

    def test_multiple_rows_returns_first_clinic_name(self):
        """同じ医院コードの複数行がある場合、最初に見つかった値を返す。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科医院",
                participant_name="A",
                venue="",
                email="",
            ),
            sheets_client.MasterRecord(
                management_number="101-02",
                clinic_name="三浦歯科",  # 表記揺れ。順序的に拾われない
                participant_name="B",
                venue="",
                email="",
            ),
        ]
        self.assertEqual(
            sheets_client.lookup_clinic_name(records, "101"), "三浦歯科医院"
        )

    def test_no_match_returns_empty_string(self):
        """一致行がない（医院コードが未登録）→ 空文字。"""
        records = self._records()
        self.assertEqual(sheets_client.lookup_clinic_name(records, "999"), "")

    def test_empty_clinic_name_returns_empty_string(self):
        """一致行はあるが医院名が空 → 空文字。"""
        records = [
            sheets_client.MasterRecord(
                management_number="103-01",
                clinic_name="",
                participant_name="X",
                venue="",
                email="x@example.com",
            ),
        ]
        self.assertEqual(sheets_client.lookup_clinic_name(records, "103"), "")

    def test_management_number_without_hyphen_treated_as_clinic_code(self):
        """ハイフンなしの管理番号は医院コードとして直接扱われる。"""
        records = [
            sheets_client.MasterRecord(
                management_number="103",  # ハイフンなし
                clinic_name="あいうえ歯科",
                participant_name="X",
                venue="",
                email="x@example.com",
            ),
        ]
        self.assertEqual(sheets_client.lookup_clinic_name(records, "103"), "あいうえ歯科")


class TestNormalizePersonName(unittest.TestCase):
    """``_normalize_person_name`` の正規化規則を検証する。"""

    def test_strips_all_whitespace_variants(self):
        """半角/全角スペース・タブ・ノーブレークスペース全削除。"""
        self.assertEqual(
            sheets_client._normalize_person_name("山田 太郎"),
            sheets_client._normalize_person_name("山田太郎"),
        )
        self.assertEqual(
            sheets_client._normalize_person_name("山田　太郎"),  # 全角
            sheets_client._normalize_person_name("山田太郎"),
        )
        self.assertEqual(
            sheets_client._normalize_person_name("山田\t太郎"),
            sheets_client._normalize_person_name("山田太郎"),
        )

    def test_nfkc_handles_halfwidth_kana(self):
        """半角カナ → 全角カナ（NFKC）→ ひらがな。"""
        self.assertEqual(
            sheets_client._normalize_person_name("ﾔﾏﾀﾞ"),  # 半角
            sheets_client._normalize_person_name("ヤマダ"),
        )

    def test_katakana_normalized_to_hiragana(self):
        """カタカナとひらがなが同一視される。"""
        self.assertEqual(
            sheets_client._normalize_person_name("ヤマダタロウ"),
            sheets_client._normalize_person_name("やまだたろう"),
        )

    def test_lowercases_romaji(self):
        """ローマ字名の大文字小文字差を吸収。"""
        self.assertEqual(
            sheets_client._normalize_person_name("Taro Yamada"),
            sheets_client._normalize_person_name("taro yamada"),
        )

    def test_empty_input(self):
        self.assertEqual(sheets_client._normalize_person_name(""), "")


class TestLevenshteinDistance(unittest.TestCase):
    """``_levenshtein_distance`` の編集距離計算を検証する。"""

    def test_identical_strings_zero(self):
        self.assertEqual(
            sheets_client._levenshtein_distance("山田太郎", "山田太郎"), 0
        )

    def test_single_substitution_one(self):
        # 一文字違い（置換）
        self.assertEqual(
            sheets_client._levenshtein_distance("山田太郎", "山田太朗"), 1
        )

    def test_single_insertion_one(self):
        # 一文字追加
        self.assertEqual(
            sheets_client._levenshtein_distance("山田", "山田太"), 1
        )

    def test_single_deletion_one(self):
        # 一文字削除
        self.assertEqual(
            sheets_client._levenshtein_distance("山田太", "山田"), 1
        )

    def test_completely_different_strings(self):
        self.assertEqual(
            sheets_client._levenshtein_distance("ABC", "XYZ"), 3
        )

    def test_empty_strings(self):
        self.assertEqual(sheets_client._levenshtein_distance("", ""), 0)
        self.assertEqual(sheets_client._levenshtein_distance("abc", ""), 3)
        self.assertEqual(sheets_client._levenshtein_distance("", "abc"), 3)


class TestLookupEmailByClinicAndPerson(unittest.TestCase):
    """``lookup_email_by_clinic_and_person`` の医院 + 個人名突合挙動。

    完全一致 → ファジー一致（1 文字差）→ 不一致 の 3 段階。
    """

    def _records(self) -> list[sheets_client.MasterRecord]:
        return [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科医院",
                participant_name="白川 蓮",
                venue="東京",
                email="ren@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="101-02",
                clinic_name="三浦歯科医院",
                participant_name="鈴木 一郎",
                venue="東京",
                email="ichiro@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="102-01",
                clinic_name="山本歯科",
                participant_name="田中 太郎",
                venue="大阪",
                email="tanaka@example.com",
            ),
        ]

    def test_exact_match_returns_email(self):
        """医院コードと個人名（正規化後完全一致）でメールを返す。"""
        records = self._records()
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "白川 蓮"
            ),
            "ren@example.com",
        )
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(
                records, "102", "田中 太郎"
            ),
            "tanaka@example.com",
        )

    def test_whitespace_difference_still_matches(self):
        """空白の有無は同一人物とみなす（正規化で吸収）。"""
        records = self._records()
        # PDF 抽出値にスペースが入っていない
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "白川蓮"
            ),
            "ren@example.com",
        )
        # PDF 抽出値に全角スペースが入っている
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "白川　蓮"
            ),
            "ren@example.com",
        )

    def test_katakana_hiragana_difference_still_matches(self):
        """カタカナとひらがな差は同一視される。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="クリニック",
                participant_name="ヤマダタロウ",  # マスターはカタカナ
                venue="",
                email="kana@example.com",
            ),
        ]
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "やまだたろう"  # PDF からはひらがな
            ),
            "kana@example.com",
        )

    def test_fuzzy_match_one_char_difference(self):
        """1 文字違いの個人名はファジー一致でメールを返す。"""
        records = self._records()
        # "白川 蓮" → "白川 連"（蓮 → 連 の 1 文字違い）
        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "白川 連"
            )
        self.assertEqual(email, "ren@example.com")
        joined = "\n".join(log_ctx.output)
        self.assertIn("ファジー一致", joined)

    def test_two_char_difference_does_not_match(self):
        """2 文字以上違うとファジー一致でも採用しない。"""
        records = self._records()
        # "白川 蓮" → "黒田 蓮"（白→黒, 川→田 の 2 文字違い）
        with self.assertLogs("jissen_comment", level="WARNING"):
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "黒田 蓮"
            )
        self.assertEqual(email, "")

    def test_same_name_in_same_clinic_warns_and_picks_first(self):
        """同じ医院に同姓同名複数 → 警告 + 先頭採用。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科",
                participant_name="山田 太郎",
                venue="",
                email="first@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="101-02",
                clinic_name="三浦歯科",
                participant_name="山田 太郎",  # 同姓同名
                venue="",
                email="second@example.com",
            ),
        ]
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "山田 太郎"
            )
        self.assertEqual(email, "first@example.com")
        joined = "\n".join(log_ctx.output)
        self.assertIn("同姓同名", joined)

    def test_clinic_number_match_required(self):
        """医院コードが一致しない行のメールは引かない。"""
        records = self._records()
        # 個人名は 102 の田中太郎、医院は 101 を指定 → ヒットしない
        with self.assertLogs("jissen_comment", level="WARNING"):
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "田中 太郎"
            )
        self.assertEqual(email, "")

    def test_no_match_returns_empty(self):
        """医院コードが未登録 → 空文字 + 警告。"""
        records = self._records()
        with self.assertLogs("jissen_comment", level="WARNING"):
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "999", "山田 太郎"
            )
        self.assertEqual(email, "")

    def test_empty_inputs_return_empty(self):
        records = self._records()
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(records, "", "白川 蓮"),
            "",
        )
        self.assertEqual(
            sheets_client.lookup_email_by_clinic_and_person(records, "101", ""),
            "",
        )


class TestFuzzyMatchShortNameGuard(unittest.TestCase):
    """F-01 回帰防止: 1-2 文字 CJK 名は Levenshtein 距離 1 で他人を誤マッチ
    するリスクが高いため、ファジー一致をスキップして完全一致のみ採用する。
    """

    def _short_name_records(self) -> list[sheets_client.MasterRecord]:
        return [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="森林歯科",
                participant_name="林",
                venue="東京",
                email="hayashi@example.com",
            ),
            sheets_client.MasterRecord(
                management_number="101-02",
                clinic_name="森林歯科",
                participant_name="森",
                venue="東京",
                email="mori@example.com",
            ),
        ]

    def test_one_char_target_does_not_fuzzy_match(self):
        """AI 抽出 '木' に対し、距離 1 で '林' / '森' に当たるが
        誤マッチ防止のためファジー一致を採用しない。空文字 + WARNING。"""
        records = self._short_name_records()
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "木"
            )
        self.assertEqual(email, "")
        self.assertTrue(
            any("短すぎてファジー一致をスキップ" in m for m in cm.output)
        )

    def test_two_char_target_does_not_fuzzy_match(self):
        """正規化後 2 文字も短すぎる扱い（完全一致のみ）。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="森林歯科",
                participant_name="山田",
                venue="東京",
                email="yamada@example.com",
            ),
        ]
        with self.assertLogs("jissen_comment", level="WARNING"):
            email = sheets_client.lookup_email_by_clinic_and_person(
                records, "101", "山口"  # 距離 1 だが 2 文字なので不採用
            )
        self.assertEqual(email, "")

    def test_three_char_target_still_fuzzy_matches(self):
        """3 文字以上は従来通りファジー一致が効く（誤マッチ率が十分低い）。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="森林歯科",
                participant_name="山田太郎",
                venue="東京",
                email="yamada@example.com",
            ),
        ]
        email = sheets_client.lookup_email_by_clinic_and_person(
            records, "101", "山田 太朗"  # 「郎」→「朗」距離 1
        )
        self.assertEqual(email, "yamada@example.com")

    def test_exact_match_still_works_for_short_names(self):
        """完全一致は短い名前でも有効（誤マッチでない）。"""
        records = self._short_name_records()
        email = sheets_client.lookup_email_by_clinic_and_person(
            records, "101", "林"
        )
        self.assertEqual(email, "hayashi@example.com")


class TestClinicNumberNormalization(unittest.TestCase):
    """F-02 回帰防止: 医院番号のゼロパディング桁数違いを吸収する。
    PDF 側 ``"00101"`` と マスター側 ``"101"`` を同一医院として扱う。
    """

    def test_normalize_clinic_number_strips_leading_zeros(self):
        self.assertEqual(sheets_client._normalize_clinic_number("001"), "1")
        self.assertEqual(sheets_client._normalize_clinic_number("00101"), "101")
        self.assertEqual(sheets_client._normalize_clinic_number("101"), "101")
        self.assertEqual(sheets_client._normalize_clinic_number(""), "")
        # 全部ゼロ → "0"（lstrip 後の空文字を避ける）
        self.assertEqual(sheets_client._normalize_clinic_number("000"), "0")

    def test_lookup_clinic_name_matches_across_padding(self):
        """マスターに '101-01' があり、PDF 側が '00101' でも医院名がヒットする。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科医院",
                participant_name="山田太郎",
                venue="東京",
                email="yamada@example.com",
            ),
        ]
        self.assertEqual(
            sheets_client.lookup_clinic_name(records, "00101"),
            "三浦歯科医院",
        )
        # 逆方向: マスター 5 桁、PDF 3 桁
        records2 = [
            sheets_client.MasterRecord(
                management_number="00101-01",
                clinic_name="三浦歯科医院",
                participant_name="山田太郎",
                venue="東京",
                email="yamada@example.com",
            ),
        ]
        self.assertEqual(
            sheets_client.lookup_clinic_name(records2, "101"),
            "三浦歯科医院",
        )

    def test_lookup_email_matches_across_padding(self):
        """メール lookup も桁数違いを吸収する。"""
        records = [
            sheets_client.MasterRecord(
                management_number="101-01",
                clinic_name="三浦歯科医院",
                participant_name="山田太郎",
                venue="東京",
                email="yamada@example.com",
            ),
        ]
        email = sheets_client.lookup_email_by_clinic_and_person(
            records, "00101", "山田太郎"
        )
        self.assertEqual(email, "yamada@example.com")


class TestEnsureMasterSheetWarnsOnCreation(unittest.TestCase):
    """F-05/F-11 回帰防止: マスタータブを **新規作成** した瞬間に
    INFO ではなく WARNING を出して、運用者にデータ未投入を視認させる。
    """

    def test_returns_true_when_creating_new_tab(self):
        """既存タブに含まれない名前を渡すと、addSheet が走り True を返す。"""
        service = _build_service_with_sheets(existing_sheet_titles=[])
        was_created = sheets_client._ensure_sheet_with_header(
            service, "SHEET_ID", "参加者マスター", ["管理番号", "医院名"]
        )
        self.assertTrue(was_created)
        service.spreadsheets.return_value.batchUpdate.assert_called_once()

    def test_returns_false_when_reusing_existing_tab(self):
        """既存タブを再利用するときは False を返し、addSheet は呼ばれない。"""
        service = _build_service_with_sheets(
            existing_sheet_titles=["参加者マスター"]
        )
        was_created = sheets_client._ensure_sheet_with_header(
            service, "SHEET_ID", "参加者マスター", ["管理番号", "医院名"]
        )
        self.assertFalse(was_created)
        service.spreadsheets.return_value.batchUpdate.assert_not_called()

    def test_ensure_master_sheet_emits_warning_on_creation(self):
        """マスタータブを新規作成したら WARNING を 1 件以上出す。"""
        service = _build_service_with_sheets(existing_sheet_titles=[])
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            was_created = sheets_client._ensure_master_sheet(
                service, "SHEET_ID", "参加者マスター"
            )
        self.assertTrue(was_created)
        self.assertTrue(
            any(
                "参加者マスタータブ" in m and "新規作成" in m and "WARNING" in m
                for m in cm.output
            )
        )

    def test_ensure_master_sheet_no_warning_when_existing(self):
        """既存タブ再利用なら WARNING を出さない（INFO のみ）。"""
        service = _build_service_with_sheets(
            existing_sheet_titles=["参加者マスター"]
        )
        # WARNING 以上のログが出ないことを assertNoLogs で確認（Python 3.10+）
        # 互換のため try/except で吸収
        try:
            with self.assertNoLogs("jissen_comment", level="WARNING"):
                was_created = sheets_client._ensure_master_sheet(
                    service, "SHEET_ID", "参加者マスター"
                )
            self.assertFalse(was_created)
        except AttributeError:
            # Python 3.9 以下: assertNoLogs が無いので INFO ハンドラを直接見る
            was_created = sheets_client._ensure_master_sheet(
                service, "SHEET_ID", "参加者マスター"
            )
            self.assertFalse(was_created)


class TestSheetsWriteThrottle(unittest.TestCase):
    """P-023: Sheets API rate limit (60/min) を能動的に抑える throttle ヘルパー。"""

    def setUp(self):
        # 各テスト前にグローバルキューをクリア
        sheets_client._SHEETS_WRITE_TIMES.clear()

    def test_under_threshold_does_not_sleep(self):
        """閾値未満なら sleep しない。"""
        with patch("src.sheets_client.time.sleep") as mock_sleep:
            for _ in range(10):
                sheets_client._throttle_sheets_write()
        mock_sleep.assert_not_called()

    def test_above_threshold_sleeps(self):
        """閾値（50）に達したら次の write は sleep する。"""
        # 直近 50 件の write を直前タイムスタンプで埋める
        import time as _time
        now = _time.monotonic()
        for _ in range(sheets_client._SHEETS_MAX_WRITES_PER_60S):
            sheets_client._SHEETS_WRITE_TIMES.append(now)
        with patch("src.sheets_client.time.sleep") as mock_sleep:
            sheets_client._throttle_sheets_write()
        mock_sleep.assert_called_once()
        # sleep 引数は正の数（60 - 経過時間 + 0.5）
        sleep_for = mock_sleep.call_args.args[0]
        self.assertGreater(sleep_for, 0)

    def test_old_writes_expire(self):
        """60 秒以上前の write はキューから除去される。"""
        # 100 秒前の write を 100 件入れても、throttle 後は新しい 1 件だけ残る。
        # 注意: throttle は time.monotonic()（絶対値は環境依存。起動直後の CI ランナー
        # では 60 未満になり得る）で経過判定する。「大昔」を絶対値 0.0 で表すと
        # monotonic()<60 の環境では「60 秒以上前」と判定されず失敗するため、必ず
        # 現在からの相対値で古さを表す（P-025: monotonic 前提の時刻はテストでも相対化）。
        import time as _time
        old = _time.monotonic() - 100.0
        for _ in range(100):
            sheets_client._SHEETS_WRITE_TIMES.append(old)
        with patch("src.sheets_client.time.sleep") as mock_sleep:
            sheets_client._throttle_sheets_write()
        # 古い記録は全部捨てられ、新しい 1 件だけ残る
        self.assertEqual(len(sheets_client._SHEETS_WRITE_TIMES), 1)
        mock_sleep.assert_not_called()


class TestReadMasterRecordsEmptyWarning(unittest.TestCase):
    """F-05/F-11 回帰防止: ``read_master_records`` が 0 件返すケースで、
    タブ新規作成時 OR ヘッダーのみ既存タブ時に WARNING を出すこと。
    """

    @patch.object(sheets_client, "get_sheets_service")
    @patch.object(sheets_client, "SPREADSHEET_ID", "SHEET_ID")
    def test_warning_on_freshly_created_tab(self, mock_get_service):
        """新規作成タブ → _ensure_master_sheet が WARNING を出す。"""
        service = _build_service_with_sheets(existing_sheet_titles=[])
        # values.get は完全空 → ``values`` キー無し
        service.spreadsheets.return_value.values.return_value.get.return_value\
            .execute.return_value = {}
        mock_get_service.return_value = service
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            records = sheets_client.read_master_records(sheet_name="参加者マスター")
        self.assertEqual(records, [])
        self.assertTrue(
            any("新規作成" in m for m in cm.output),
            f"WARNING with 新規作成 not found in: {cm.output}",
        )

    @patch.object(sheets_client, "get_sheets_service")
    @patch.object(sheets_client, "SPREADSHEET_ID", "SHEET_ID")
    def test_warning_on_existing_empty_tab(self, mock_get_service):
        """既存タブだがヘッダーのみ（0 件）→ WARNING を出す。"""
        service = _build_service_with_sheets(
            existing_sheet_titles=["参加者マスター"]
        )
        # values.get はヘッダー行のみ
        service.spreadsheets.return_value.values.return_value.get.return_value\
            .execute.return_value = {
                "values": [["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス"]]
            }
        mock_get_service.return_value = service
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            records = sheets_client.read_master_records(sheet_name="参加者マスター")
        self.assertEqual(records, [])
        self.assertTrue(
            any("0 件" in m or "0件" in m for m in cm.output),
            f"WARNING about 0 records not found in: {cm.output}",
        )


class TestAppendCompletionMarker(unittest.TestCase):
    """``append_completion_marker`` は出力一覧シート末尾に「完了」行を 1 行追加する。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_appends_completion_row_with_summary(self, mock_get_service):
        service = _build_service_with_sheets(["出力一覧"])
        service.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
            "values": [["管理番号"]]  # ヘッダーあり
        }
        mock_get_service.return_value = service

        sheets_client.append_completion_marker(
            spreadsheet_id="sid",
            sheet_name="出力一覧",
            completed_at="2026-05-29 04:30:00",
            summary="成功 42件 / エラー 0件",
        )

        append_call = service.spreadsheets.return_value.values.return_value.append.call_args
        self.assertIn("'出力一覧'!A:F", append_call.kwargs["range"])
        row = append_call.kwargs["body"]["values"][0]
        # 1 列目は「完了」、2 列目は日時、3 列目はサマリー、残りは空
        self.assertEqual(row[0], "完了")
        self.assertEqual(row[1], "2026-05-29 04:30:00")
        self.assertEqual(row[2], "成功 42件 / エラー 0件")
        self.assertEqual(row[3:], ["", "", ""])

    @patch("src.sheets_client.get_sheets_service")
    def test_raises_when_spreadsheet_id_missing(self, mock_get_service):
        with patch("src.sheets_client.SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.append_completion_marker(sheet_name="出力一覧")


class TestListMasterSheetTabs(unittest.TestCase):
    """``list_master_sheet_tabs``: ``参加者マスター(...)`` 形式のタブと件数を列挙。

    target_folder モードの事前チェック用。読み取り専用で、件数は
    ``read_master_records`` と同じ規則（A 列か B 列が空白以外の行）で数える。
    """

    def _service(
        self,
        titles: list[str],
        value_ranges: list[dict] | None = None,
    ) -> MagicMock:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}} for t in titles
            ]
        }
        service.spreadsheets.return_value.values.return_value.batchGet\
            .return_value.execute.return_value = {"valueRanges": value_ranges or []}
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_only_master_format_tabs_with_counts(self, mock_get_service):
        mock_get_service.return_value = self._service(
            [
                "シート1",
                "出力一覧",
                "参加者マスター(新人育成塾)",
                "参加者マスター(経営塾ベーシック)",
                "参加者マスター",  # 括弧なし → 除外
                "メールアドレス一覧",
            ],
            [
                {"values": [["101-01", "三浦歯科医院"], ["101-02", "三浦歯科医院"]]},
                {"values": [["300-01", "山本歯科"]]},
            ],
        )
        result = sheets_client.list_master_sheet_tabs("ssid")
        self.assertEqual(
            result,
            {"参加者マスター(新人育成塾)": 2, "参加者マスター(経営塾ベーシック)": 1},
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_reads_all_tabs_with_one_quoted_batch_get(self, mock_get_service):
        """件数は values().batchGet 1 回で取得。タブ名は単一引用符で囲む（' は ''）。"""
        service = self._service(
            ["参加者マスター(新人育成塾)", "参加者マスター(O'Brien塾)"],
            [{}, {}],
        )
        mock_get_service.return_value = service
        sheets_client.list_master_sheet_tabs("ssid")
        batch_get = service.spreadsheets.return_value.values.return_value.batchGet
        batch_get.assert_called_once()
        self.assertEqual(batch_get.call_args.kwargs["spreadsheetId"], "ssid")
        self.assertEqual(
            batch_get.call_args.kwargs["ranges"],
            ["'参加者マスター(新人育成塾)'!A2:B", "'参加者マスター(O''Brien塾)'!A2:B"],
        )
        # 再試行は _execute が持つ（googleapiclient の num_retries は渡さない）
        batch_get.return_value.execute.assert_called_once_with()

    @patch("src.sheets_client.get_sheets_service")
    def test_header_only_and_blank_rows_count_as_zero(self, mock_get_service):
        mock_get_service.return_value = self._service(
            ["参加者マスター(スパスタ)", "参加者マスター(新人育成塾)"],
            [
                {"range": "'参加者マスター(スパスタ)'!A2:B1000"},  # ヘッダーのみ
                {"values": [[], ["", " "], ["  ", ""], ["101-01"], ["", "三浦歯科"]]},
            ],
        )
        result = sheets_client.list_master_sheet_tabs("ssid")
        self.assertEqual(
            result, {"参加者マスター(スパスタ)": 0, "参加者マスター(新人育成塾)": 2},
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_is_read_only(self, mock_get_service):
        """タブの作成・ヘッダー書き込み・追記を一切しない。"""
        service = self._service(["参加者マスター(新人育成塾)"], [{}])
        mock_get_service.return_value = service
        sheets_client.list_master_sheet_tabs("ssid")
        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        values = service.spreadsheets.return_value.values.return_value
        values.update.assert_not_called()
        values.append.assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_empty_without_batch_get_when_no_master_tabs(self, mock_get_service):
        service = self._service(["シート1", "出力一覧"])
        mock_get_service.return_value = service
        self.assertEqual(sheets_client.list_master_sheet_tabs("ssid"), {})
        service.spreadsheets.return_value.values.return_value.batchGet\
            .assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_raises_when_spreadsheet_id_missing(self, mock_get_service):
        with patch("src.sheets_client.SPREADSHEET_ID", ""):
            with self.assertRaises(ValueError):
                sheets_client.list_master_sheet_tabs()

    def test_count_matches_read_master_records(self):
        """件数は read_master_records が読むレコード数と一致する（判定規則の共有）。

        範囲を API と同じく読む ``_fake_sheets`` で、' や ! を含むタブ名でも確かめる
        （事前チェックが数えたタブを、次の読み取りが引用符なしの範囲で読むと 400）。
        """
        header = ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"]
        rows = [
            ["101-01", "三浦歯科医院", "白川 蓮", "東京", "ren@example.com"],
            ["", "", "", "", ""],          # 空行
            ["", "", "名前だけ", "", ""],  # 管理番号・医院名とも空 → 対象外
            ["102-01", "", "", "", ""],   # 管理番号のみ
            ["", "山本歯科", "", "", ""],  # 医院名のみ
            [" ", "\u3000", "", "", ""],  # 空白だけ
            [],
        ]
        for tab in (
            "参加者マスター(新人育成塾)",
            "参加者マスター(O'Brien塾)",
            "参加者マスター(経営塾!2026)",
        ):
            with self.subTest(tab=tab):
                sheets_client.reset_service_cache()
                sheets_client.reset_master_records_cache()
                service = _fake_sheets({tab: [header, *[list(r) for r in rows]]})
                with patch.object(sheets_client, "get_sheets_service", return_value=service):
                    counts = sheets_client.list_master_sheet_tabs("ssid")
                    records = sheets_client.read_master_records(
                        spreadsheet_id="ssid", sheet_name=tab, create_if_missing=False,
                    )
                self.assertEqual(counts[tab], len(records))
                self.assertEqual(len(records), 3)


class TestReadMasterRecordsWithoutCreate(unittest.TestCase):
    """``read_master_records(create_if_missing=False)``（target_folder モード）。

    タブを自動作成しない（空タブが後の名寄せで誤って選ばれる F1 の連鎖を断つ）。
    """

    @patch("src.sheets_client.get_sheets_service")
    def test_missing_tab_returns_empty_with_warning_and_never_writes(
        self, mock_get_service,
    ):
        service = _build_master_sheet_service(["出力一覧"], None)
        mock_get_service.return_value = service
        with self.assertLogs("jissen_comment", level="WARNING") as cm:
            records = sheets_client.read_master_records(
                spreadsheet_id="sid", sheet_name="参加者マスター(新人育成塾)",
                create_if_missing=False,
            )
        self.assertEqual(records, [])
        self.assertTrue(any("参加者マスター(新人育成塾)" in m for m in cm.output))
        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        values = service.spreadsheets.return_value.values.return_value
        values.update.assert_not_called()
        values.get.assert_not_called()

    @patch("src.sheets_client.get_sheets_service")
    def test_existing_tab_is_read_without_header_check_or_write(self, mock_get_service):
        service = _build_master_sheet_service(
            ["参加者マスター(新人育成塾)"],
            [
                ["管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"],
                ["256-04-01", "三浦歯科医院", "白川 蓮", "東京会場", "ren@example.com"],
            ],
        )
        mock_get_service.return_value = service
        records = sheets_client.read_master_records(
            spreadsheet_id="sid", sheet_name="参加者マスター(新人育成塾)",
            create_if_missing=False,
        )
        self.assertEqual([r.management_number for r in records], ["256-04-01"])
        service.spreadsheets.return_value.batchUpdate.assert_not_called()
        values = service.spreadsheets.return_value.values.return_value
        values.update.assert_not_called()
        # values.get はデータ範囲の 1 回だけ（ヘッダー確認の読み取りもしない）
        self.assertEqual(values.get.call_count, 1)


class TestRangesQuoteTheTabName(unittest.TestCase):
    """範囲はすべてタブ名を単一引用符で囲む（``_range``）。出力一覧のタブ名は入力
    フォルダ名そのもの（運用者が自由に付ける）なので ' や ! を含み得る。範囲を API と
    同じく読む ``_fake_sheets`` では、囲まない範囲は HTTP 400（以前は事前チェックの
    ``list_master_sheet_tabs`` だけが囲んでいて、最初の書き込みの後の読み取りで止まった）。
    """

    @patch.object(sheets_client, "_throttle_sheets_write")
    def test_write_then_read_back_on_tab_names_with_quote_and_bang(self, _throttle):
        for name in ("経営塾'26", "経営塾!春", "O'Brien塾!2026"):
            with self.subTest(name=name):
                sheets_client._reset_ensured_sheets_cache()
                sheets_client.reset_service_cache()
                tabs: dict[str, list[list[str]]] = {}
                clinic_tab, team_tab = f"{name}_医院", f"{name}_チーム"
                with patch.object(
                    sheets_client, "get_sheets_service", return_value=_fake_sheets(tabs),
                ):
                    sheets_client.append_output_record(
                        management_number="256-16-0", clinic_name="三浦歯科医院",
                        person_name="白川 蓮", sample_name="接遇改善", drive_url="url",
                        spreadsheet_id="sid", sheet_name=name,
                        source_file_name="256-16-0【B3】実践事例_接遇改善.pdf",
                    )
                    sheets_client.append_clinic_folder_record(
                        "256", "三浦歯科医院", "url", spreadsheet_id="sid",
                        sheet_name=clinic_tab,
                    )
                    sheets_client.append_team_folder_record(
                        "A班", "url", spreadsheet_id="sid", sheet_name=team_tab,
                    )
                    sheets_client.append_completion_marker(
                        spreadsheet_id="sid", sheet_name=name, summary="成功 1件",
                    )
                    # 再実行の冒頭と同じ読み取りで、書いた行が読める
                    self.assertEqual(
                        sheets_client.get_processed_management_numbers(
                            spreadsheet_id="sid", sheet_name=name,
                        ),
                        {"256-16-0", "完了"},
                    )
                    self.assertEqual(
                        sheets_client.get_legacy_management_numbers(
                            spreadsheet_id="sid", sheet_name=name,
                        ),
                        set(),
                    )
                    self.assertEqual(
                        sheets_client.get_recorded_main_destinations(
                            spreadsheet_id="sid", sheet_name=name,
                        ).exact,
                        {"256-16-0": ("三浦歯科医院", "白川 蓮")},
                    )
                    self.assertEqual(
                        sheets_client.get_recorded_attachment_names(
                            spreadsheet_id="sid", sheet_name=name,
                        ),
                        set(),
                    )
                    self.assertEqual(
                        sheets_client.get_recorded_clinic_numbers(
                            spreadsheet_id="sid", sheet_name=clinic_tab,
                        ),
                        {"256"},
                    )
                    self.assertEqual(
                        sheets_client.get_recorded_team_names(
                            spreadsheet_id="sid", sheet_name=team_tab,
                        ),
                        {"A班"},
                    )
                self.assertEqual(tabs[name][0], list(sheets_client._OUTPUT_HEADER))
                self.assertEqual(len(tabs[name]), 3)  # ヘッダー + 記録 + 完了


class TestBatchStateRecords(unittest.TestCase):
    """``append_batch_record`` / ``get_open_batch_ids``: 未回収バッチの検知。

    GHA ジョブ kill 後の ``step=all`` 再実行が投入済みバッチを再投入（二重
    課金）しないための、スプレッドシート永続の状態遷移ログ。
    """

    def _service_with_state_rows(self, rows: list[list[str]]) -> MagicMock:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "_バッチ管理"}}]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {"values": rows}
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_open_when_submitted_without_done(self, mock_get_service):
        mock_get_service.return_value = self._service_with_state_rows([
            ["2026-01-01 00:00:00", "出力A", "msgbatch_1", "投入済み"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            ["msgbatch_1"],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_closed_when_done_recorded(self, mock_get_service):
        mock_get_service.return_value = self._service_with_state_rows([
            ["t1", "出力A", "msgbatch_1", "投入済み"],
            ["t2", "出力A", "msgbatch_1", "回収完了"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            [],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_closed_when_expired_recorded(self, mock_get_service):
        mock_get_service.return_value = self._service_with_state_rows([
            ["t1", "出力A", "msgbatch_1", "投入済み"],
            ["t2", "出力A", "msgbatch_1", "期限切れ(結果喪失)"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            [],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_filters_by_target_sheet(self, mock_get_service):
        """別フォルダ（別出力シート）のバッチは対象外。"""
        mock_get_service.return_value = self._service_with_state_rows([
            ["t1", "出力A", "msgbatch_a", "投入済み"],
            ["t2", "出力B", "msgbatch_b", "投入済み"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力B", spreadsheet_id="ssid"),
            ["msgbatch_b"],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_multiple_open_batches_preserve_order(self, mock_get_service):
        """チャンク分割で複数バッチが未回収の場合、投入順で返す。"""
        mock_get_service.return_value = self._service_with_state_rows([
            ["t1", "出力A", "msgbatch_1", "投入済み"],
            ["t2", "出力A", "msgbatch_2", "投入済み"],
            ["t3", "出力A", "msgbatch_3", "投入済み"],
            ["t4", "出力A", "msgbatch_2", "回収完了"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            ["msgbatch_1", "msgbatch_3"],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_duplicate_submitted_rows_deduped_preserving_first_order(
        self, mock_get_service,
    ):
        """append-only ログに同一バッチの重複投入済み行があっても、初出順で
        1 回だけ返す（dict ベースの重複除去が list 版と同じ挙動であることの
        回帰確認、Phase 23 PR-1c）。"""
        mock_get_service.return_value = self._service_with_state_rows([
            ["t1", "出力A", "msgbatch_1", "投入済み"],
            ["t2", "出力A", "msgbatch_2", "投入済み"],
            ["t3", "出力A", "msgbatch_1", "投入済み"],  # 重複行
            ["t4", "出力A", "msgbatch_3", "投入済み"],
        ])
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            ["msgbatch_1", "msgbatch_2", "msgbatch_3"],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_when_state_sheet_missing(self, mock_get_service):
        """``_バッチ管理`` タブ未作成（初回運用）なら空リスト。"""
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "出力一覧"}}]
        }
        mock_get_service.return_value = service
        self.assertEqual(
            sheets_client.get_open_batch_ids("出力A", spreadsheet_id="ssid"),
            [],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_submitted_at_is_the_first_submitted_row_of_the_target(
        self, mock_get_service,
    ):
        """投入日時は、その出力シートのそのバッチの最初の「投入済み」行の記録日時。"""
        mock_get_service.return_value = self._service_with_state_rows([
            ["2026-01-02 08:00:00", "出力B", "msgbatch_1", "投入済み"],
            ["2026-01-05 09:30:00", "出力A", "msgbatch_1", "投入済み"],
            ["2026-01-06 10:00:00", "出力A", "msgbatch_1", "投入済み"],
        ])
        self.assertEqual(
            sheets_client.get_batch_submitted_at(
                "出力A", "msgbatch_1", spreadsheet_id="ssid",
            ),
            datetime(2026, 1, 5, 9, 30),
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_submitted_at_is_none_when_unknown(self, mock_get_service):
        """記録が無い・日時の形式が読めないときは None（呼び出し側が安全側に扱う）。"""
        cases = {
            "記録なし": [["2026-01-05 09:30:00", "出力A", "msgbatch_9", "投入済み"]],
            "形式が違う": [["2026/01/05", "出力A", "msgbatch_1", "投入済み"]],
            "回収完了の行だけ": [["2026-01-05 09:30:00", "出力A", "msgbatch_1", "回収完了"]],
        }
        for label, rows in cases.items():
            with self.subTest(label):
                mock_get_service.return_value = self._service_with_state_rows(rows)
                sheets_client.reset_service_cache()
                self.assertIsNone(sheets_client.get_batch_submitted_at(
                    "出力A", "msgbatch_1", spreadsheet_id="ssid",
                ))

    @patch("src.sheets_client._throttle_sheets_write")
    @patch("src.sheets_client.get_sheets_service")
    def test_append_batch_record_appends_row(
        self, mock_get_service, mock_throttle,
    ):
        service = self._service_with_state_rows([])
        mock_get_service.return_value = service
        sheets_client.append_batch_record(
            "出力A", "msgbatch_9", sheets_client.BATCH_STATE_SUBMITTED,
            spreadsheet_id="ssid",
        )
        append_call = service.spreadsheets.return_value.values.return_value.append
        row = append_call.call_args.kwargs["body"]["values"][0]
        self.assertEqual(row[1], "出力A")
        self.assertEqual(row[2], "msgbatch_9")
        self.assertEqual(row[3], "投入済み")
        # 書き込みは 1 回ずつ throttle する（ヘッダーが空なのでヘッダー書き込み + 追記）
        self.assertEqual(mock_throttle.call_count, 2)


class TestGetRecordedAttachmentNames(unittest.TestCase):
    """``get_recorded_attachment_names``: 添付資料の記録済みマーカー取得。"""

    def _service(self, d_values: list[list[str]], has_sheet: bool = True) -> MagicMock:
        service = MagicMock()
        titles = ["出力一覧"] if has_sheet else ["別シート"]
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": t}} for t in titles]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {"values": d_values}
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_only_attachment_markers(self, mock_get_service):
        mock_get_service.return_value = self._service([
            ["実践事例タイトル"],
            ["【添付資料】001-01-0補足.pdf"],
            [""],
            ["【添付資料】002-02-0資料.pdf"],
        ])
        result = sheets_client.get_recorded_attachment_names(
            spreadsheet_id="ssid", sheet_name="出力一覧",
        )
        self.assertEqual(result, {
            "【添付資料】001-01-0補足.pdf",
            "【添付資料】002-02-0資料.pdf",
        })

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_when_sheet_missing(self, mock_get_service):
        mock_get_service.return_value = self._service([], has_sheet=False)
        result = sheets_client.get_recorded_attachment_names(
            spreadsheet_id="ssid", sheet_name="出力一覧",
        )
        self.assertEqual(result, set())



def _output_rows_service(rows: list[list[str]], has_sheet: bool = True) -> MagicMock:
    """出力一覧タブの有無と values.get の行を持つ Sheets サービスのモック。"""
    service = MagicMock()
    titles = ["出力一覧"] if has_sheet else ["別シート"]
    service.spreadsheets.return_value.get.return_value.execute.return_value = {
        "sheets": [{"properties": {"title": t}} for t in titles]
    }
    service.spreadsheets.return_value.values.return_value.get.return_value \
        .execute.return_value = {"values": rows}
    return service


class TestGetLegacyManagementNumbers(unittest.TestCase):
    """``get_legacy_management_numbers``: 修正前の形式で記録された行の A 列。"""

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_rows_whose_a_is_not_reproduced_by_g(self, mock_get_service):
        """G 列から A 列が再現できない行（G 空・メモ・切り詰めたままの A）だけを返す。"""
        service = _output_rows_service([
            # 修正前の行（G 列なし）: 256-04-03 を 256-04-0 として記録していた
            ["256-04-0", "A歯科", "甲", "読書感想", "url", "2026-11-01"],
            # 修正前の行（G 列が空文字）
            ["256-04-1", "A歯科", "甲", "チーム実践", "url", "2026-11-01", ""],
            # 運用者のメモが G 列に入った行
            ["256-05-0", "A歯科", "甲", "x", "url", "2026-11-01", "メモ"],
            # G 列を手で埋めたが A 列は切り詰めたまま
            ["256-06-0", "A歯科", "甲", "x", "url", "2026-11-01",
             "256-06-03【B3】読書_感想.pdf"],
            # 修正後の行（G から A が再現できる）
            ["256-04-03", "A歯科", "甲", "読書感想", "url", "2026-12-01",
             "256-04-03【B3】読書_感想.pdf"],
            ["256-16-1", "A歯科", "甲", "【添付資料】256-16-1【添付資料】補足.pdf", "url",
             "2026-12-01", "256-16-1【添付資料】補足.pdf"],
            # 空行・A 列空
            [],
            ["", "", "", "", "", "", ""],
        ])
        mock_get_service.return_value = service

        result = sheets_client.get_legacy_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, {"256-04-0", "256-04-1", "256-05-0", "256-06-0"})
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["range"], "'出力一覧'!A2:G")

    @patch("src.sheets_client.get_sheets_service")
    def test_ignores_attachment_team_and_marker_rows(self, mock_get_service):
        """添付資料・チーム配布の行と、A 列が管理番号でない行（完了マーカー・メモ）は
        数えない（``get_recorded_main_destinations`` と同じ除外）。

        修正前の添付資料の行の A 列は添付資料自身の番号（``256-04-1【添付資料】…`` なら
        ``256-04-1``）。数えると、旧ルールで同じ ``256-04-1`` になる未処理のメイン
        （``256-04-12【B3】読書…`` / ``256-04-11-0【B3】チーム実践…``）が処理済みと
        判定され、永久にスキップされる。
        """
        mock_get_service.return_value = _output_rows_service([
            # 修正前の添付資料の行（G 列なし）: メイン 256-04-0 の添付資料
            ["256-04-1", "A歯科", "甲", "【添付資料】256-04-1【添付資料】補足資料.pdf",
             "url", "2026-11-01"],
            # 修正前のチーム配布の行（G 列なし）
            ["256-05-1", "B歯科", "乙", "【チーム配布】チーム実践", "url", "2026-11-01"],
            # 完了マーカー（中止のときも A 列は「完了」）と運用者のメモ
            ["完了", "2026-11-01 10:00:00", "成功 3件 / エラー 0件", "", "", ""],
            ["完了", "2026-11-02 10:00:00", "中止（参加者マスタータブ未準備）", "", "", ""],
            ["11/1 分は再処理済み"],
            # 修正前のメインの行は従来どおり数える
            ["256-04-0", "A歯科", "甲", "読書感想", "url", "2026-11-01"],
        ])

        result = sheets_client.get_legacy_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, {"256-04-0"})
        for unprocessed in (
            "256-04-12【B3】読書_感想.pdf", "256-04-11-0【B3】チーム実践_接遇.pdf",
        ):
            with self.subTest(unprocessed=unprocessed):
                self.assertNotIn(extract_legacy_management_number(unprocessed), result)

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_when_sheet_missing(self, mock_get_service):
        service = _output_rows_service([], has_sheet=False)
        mock_get_service.return_value = service

        result = sheets_client.get_legacy_management_numbers(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, set())
        service.spreadsheets.return_value.values.return_value.get.assert_not_called()


class TestGetRecordedMainDestinations(unittest.TestCase):
    """``get_recorded_main_destinations``: 記録済みメインの (医院名, 個人名)。

    修正後の行（G 列の元ファイル名から A 列が再現できる）は ``exact``、それ以外
    （修正前の形式の行）は ``legacy`` に分ける。修正前の行の A 列は切り詰めた番号の
    ことがあり別のファイルの行かもしれないため、同じ番号の行どうしで出力先が
    食い違えば None（1 つに決められない）にする。
    """

    def _get(self, mock_get_service, rows):
        service = _output_rows_service(rows)
        mock_get_service.return_value = service
        result = sheets_client.get_recorded_main_destinations(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )
        return service, result

    @patch("src.sheets_client.get_sheets_service")
    def test_returns_main_rows_only(self, mock_get_service):
        """添付資料・チーム配布・完了マーカーの行を除き、メインの行だけを返す。"""
        service, result = self._get(mock_get_service, [
            ["256-16-0", "A歯科", "甲 太郎", "実践事例タイトル", "url", "t",
             "256-16-0【B3】実践事例_x.pdf"],
            ["256-16-1", "A歯科", "甲 太郎", "【添付資料】256-16-1【添付資料】補足.pdf", "url",
             "t", "256-16-1【添付資料】補足.pdf"],
            ["256-04-11-0", "B歯科", "乙 花子", "チーム実践タイトル", "url", "t",
             "256-04-11-0【B3】チーム実践_x.pdf"],
            ["256-04-11-0", "C歯科", "丙 次郎", "【チーム配布】チーム実践タイトル", "url",
             "t", "256-04-11-0【B3】チーム実践_x.pdf"],
            # 修正前の形式の添付資料・チーム配布の行も除く
            ["256-17-1", "D歯科", "丁", "【添付資料】256-17-1【添付資料】補足.pdf", "url", "t"],
            ["256-04-1", "E歯科", "戊", "【チーム配布】チーム実践タイトル", "url", "t"],
            ["完了", "2026-12-01 10:00:00", "成功 3件 / エラー 0件", "", "", ""],
            [],
        ])

        self.assertEqual(result, sheets_client.RecordedMains(
            exact={
                "256-16-0": ("A歯科", "甲 太郎"),
                "256-04-11-0": ("B歯科", "乙 花子"),
            },
            legacy={},
        ))
        get_call = service.spreadsheets.return_value.values.return_value.get.call_args
        self.assertEqual(get_call.kwargs["range"], "'出力一覧'!A2:G")

    @patch("src.sheets_client.get_sheets_service")
    def test_splits_exact_and_pre_fix_rows(self, mock_get_service):
        """G 列から A 列が再現できない行（G 空・メモ・切り詰めたままの A）は legacy。"""
        _, result = self._get(mock_get_service, [
            # 修正前の行（G 列なし）: メイン 256-16-0 自身の行
            ["256-16-0", "A歯科", "甲 太郎", "実践事例タイトル", "url", "t"],
            # 修正前の行: 宿題 256-04-03 を 256-04-0 として記録
            ["256-04-0", "B歯科", "乙 花子", "読書感想", "url", "t", ""],
            # 修正前の行: チーム実践 256-04-11-0 を 256-04-1 として記録
            ["256-04-1", "C歯科", "丙 次郎", "チーム実践タイトル", "url", "t"],
            # G 列を手で埋めたが A 列は切り詰めたまま
            ["256-05-0", "D歯科", "丁", "読書感想", "url", "t", "256-05-03【B3】読書_感想.pdf"],
            # 修正後の行
            ["256-17-0", "E歯科", "戊", "実践事例タイトル", "url", "t",
             "256-17-0【B3】実践事例_x.pdf"],
        ])

        self.assertEqual(result.exact, {"256-17-0": ("E歯科", "戊")})
        self.assertEqual(result.legacy, {
            "256-16-0": ("A歯科", "甲 太郎"),
            "256-04-0": ("B歯科", "乙 花子"),
            "256-04-1": ("C歯科", "丙 次郎"),
            "256-05-0": ("D歯科", "丁"),
        })

    @patch("src.sheets_client.get_sheets_service")
    def test_pre_fix_rows_that_disagree_are_ambiguous(self, mock_get_service):
        """同じ番号の修正前の行どうしで出力先が食い違えば None、一致すればその出力先。

        run 139 の形: 宿題 260-01-01 と 260-01-07（同じ人）と チーム実践 260-01-04-0
        （別の人）が、どれも A=260-01-0 で記録されている。
        """
        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            _, result = self._get(mock_get_service, [
                ["260-01-0", "A歯科", "甲 太郎", "パートナー", "url", "t"],
                ["260-01-0", "A歯科", "甲 太郎", "読書", "url", "t"],
                ["260-01-0", "A歯科", "乙 花子", "チーム実践", "url", "t"],
                # 一致する 2 行 → その出力先
                ["145-01-0", "B歯科", "丙 次郎", "実践事例", "url", "t"],
                ["145-01-0", "B歯科", "丙 次郎", "医院見学", "url", "t"],
                # 食い違いの後に一致する行が来ても None のまま
                ["110-01-0", "C歯科", "丁", "実践事例", "url", "t"],
                ["110-01-0", "C歯科", "戊", "読書", "url", "t"],
                ["110-01-0", "C歯科", "丁", "読書", "url", "t"],
            ])

        self.assertEqual(result.legacy, {
            "260-01-0": None,
            "145-01-0": ("B歯科", "丙 次郎"),
            "110-01-0": None,
        })
        self.assertEqual(result.exact, {})
        self.assertIn(
            "Sheets: 記録済みメイン実践事例 0件 + 修正前の形式の行の番号 3件"
            "（うち出力先が食い違う番号 2件）を取得 (出力一覧)",
            [r.getMessage() for r in log_ctx.records],
        )

    @patch("src.sheets_client.get_sheets_service")
    def test_pads_short_rows_and_exact_last_row_wins(self, mock_get_service):
        """列が欠けた行は空文字で補い、修正後の行の同じ管理番号は後の行を採用する。"""
        _, result = self._get(mock_get_service, [
            ["256-16-0", "旧歯科", "甲 太郎", "タイトル", "url", "t",
             "256-16-0【B3】実践事例_x.pdf"],
            ["256-16-0", "A歯科", "甲 太郎", "タイトル（再処理）", "url", "t",
             "256-16-0【B3】実践事例_x.pdf"],
            ["256-17-0", "A歯科"],
        ])

        self.assertEqual(result.exact, {"256-16-0": ("A歯科", "甲 太郎")})
        self.assertEqual(result.legacy, {"256-17-0": ("A歯科", "")})

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_when_sheet_missing(self, mock_get_service):
        service = _output_rows_service([], has_sheet=False)
        mock_get_service.return_value = service

        result = sheets_client.get_recorded_main_destinations(
            spreadsheet_id="sid", sheet_name="出力一覧",
        )

        self.assertEqual(result, sheets_client.RecordedMains(exact={}, legacy={}))
        service.spreadsheets.return_value.values.return_value.get.assert_not_called()


class TestLookupParticipantByManagementNumber(unittest.TestCase):
    """``lookup_participant_by_management_number``: PDF 管理番号 → マスター行。"""

    def _record(self, mgmt: str, clinic: str = "山田歯科", person: str = "田中太郎"):
        return sheets_client.MasterRecord(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="東京", email="a@example.com",
        )

    def test_prefix_match_pdf_mgmt_to_master_individual(self):
        """PDF ``001-01-0``（3セグメント）→ マスター ``001-01``（個人単位）。"""
        records = [self._record("001-01"), self._record("002-02", person="別人")]
        found = sheets_client.lookup_participant_by_management_number(
            records, "001-01-0",
        )
        assert found is not None
        self.assertEqual(found.participant_name, "田中太郎")

    def test_exact_match(self):
        records = [self._record("001-01")]
        found = sheets_client.lookup_participant_by_management_number(
            records, "001-01",
        )
        assert found is not None
        self.assertEqual(found.management_number, "001-01")

    def test_longest_match_wins(self):
        """``001`` と ``001-01`` の両方が前方一致するとき、より具体的な行を採用。"""
        records = [
            self._record("001", person="医院代表"),
            self._record("001-01", person="田中太郎"),
        ]
        found = sheets_client.lookup_participant_by_management_number(
            records, "001-01-0",
        )
        assert found is not None
        self.assertEqual(found.participant_name, "田中太郎")

    def test_no_false_prefix_match(self):
        """``001-01`` は ``001-011-0`` にマッチしない（セグメント境界）。"""
        records = [self._record("001-01")]
        self.assertIsNone(
            sheets_client.lookup_participant_by_management_number(
                records, "001-011-0",
            )
        )

    def test_none_when_not_found_or_empty(self):
        records = [self._record("001-01")]
        self.assertIsNone(
            sheets_client.lookup_participant_by_management_number(records, "999-99-9")
        )
        self.assertIsNone(
            sheets_client.lookup_participant_by_management_number(records, "")
        )


class TestEnsuredSheetsCache(unittest.TestCase):
    """``_ensure_sheet_with_header`` のプロセス内キャッシュ。

    1000 行の追記で 1 行ごとに read×2（メタ + ヘッダー）を発行すると Sheets の
    read quota（60/分・throttle 対象外）を食い潰すため、ensure 済みシートは
    2 回目以降 API を呼ばない。
    """

    def _service(self) -> MagicMock:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "出力一覧"}}]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {"values": [["ヘッダー"]]}
        return service

    def test_second_ensure_skips_api_calls(self):
        service = self._service()
        first = sheets_client._ensure_sheet_with_header(
            service, "ssid", "出力一覧", ["A", "B"],
        )
        calls_after_first = service.spreadsheets.return_value.get.call_count
        second = sheets_client._ensure_sheet_with_header(
            service, "ssid", "出力一覧", ["A", "B"],
        )
        self.assertFalse(first)
        self.assertFalse(second)
        # 2 回目はメタ取得 API を一切呼ばない
        self.assertEqual(
            service.spreadsheets.return_value.get.call_count, calls_after_first,
        )

    def test_cache_is_per_sheet(self):
        service = self._service()
        sheets_client._ensure_sheet_with_header(service, "ssid", "出力一覧", ["A"])
        calls_after_first = service.spreadsheets.return_value.get.call_count
        sheets_client._ensure_sheet_with_header(service, "ssid", "別シート", ["A"])
        self.assertGreater(
            service.spreadsheets.return_value.get.call_count, calls_after_first,
        )


class TestMasterRecordsMemoization(unittest.TestCase):
    """read_master_records のプロセス内メモ化（Phase 23 PR-2c）。

    batch の step1 strict ガード + step4 の二重読みを 1 読みに削減する
    （同一ラン内でマスターは不変というスナップショット前提）。
    """

    def _service(self) -> MagicMock:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "参加者マスター"}}]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {
                "values": [
                    ["管理番号", "医院名", "参加者名", "会場", "メール"],
                    ["001-01", "山田歯科", "田中太郎", "東京", "a@example.com"],
                ]
            }
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_second_read_hits_cache(self, mock_get_service):
        mock_get_service.return_value = self._service()
        first = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        calls_after_first = mock_get_service.call_count
        second = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        self.assertIs(first, second)
        # 2 回目はサービス構築も API も呼ばれない
        self.assertEqual(mock_get_service.call_count, calls_after_first)

    @patch("src.sheets_client.get_sheets_service")
    def test_cache_is_per_sheet(self, mock_get_service):
        mock_get_service.return_value = self._service()
        sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター(A)",
        )
        values_get = (
            mock_get_service.return_value.spreadsheets.return_value
            .values.return_value.get
        )
        calls_after_first = values_get.call_count
        sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター(B)",
        )
        self.assertGreater(values_get.call_count, calls_after_first)

    @patch("src.sheets_client.get_sheets_service")
    def test_reset_forces_reread(self, mock_get_service):
        mock_get_service.return_value = self._service()
        sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        values_get = (
            mock_get_service.return_value.spreadsheets.return_value
            .values.return_value.get
        )
        calls_after_first = values_get.call_count
        sheets_client.reset_master_records_cache()
        sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        self.assertGreater(values_get.call_count, calls_after_first)

    @patch("src.sheets_client.get_sheets_service")
    def test_empty_sheet_result_is_also_cached(self, mock_get_service):
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "参加者マスター"}}]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {}
        mock_get_service.return_value = service
        first = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        calls_after_first = mock_get_service.call_count
        second = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        self.assertEqual(first, [])
        self.assertIs(first, second)
        self.assertEqual(mock_get_service.call_count, calls_after_first)


class TestMasterRecordTeamColumn(unittest.TestCase):
    """参加者マスター F 列「所属チーム」の読み取り（Phase 24・後方互換）。"""

    def _service(self, rows: list[list[str]]) -> MagicMock:
        service = MagicMock()
        service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": "参加者マスター"}}]
        }
        service.spreadsheets.return_value.values.return_value.get.return_value \
            .execute.return_value = {"values": rows}
        return service

    @patch("src.sheets_client.get_sheets_service")
    def test_six_column_row_reads_team(self, mock_get_service):
        mock_get_service.return_value = self._service([
            ["管理番号", "医院名", "参加者名", "会場", "メール", "所属チーム"],
            ["001-01", "山田歯科", "田中太郎", "東京", "a@example.com", "A班"],
        ])
        records = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        self.assertEqual(records[0].team, "A班")

    @patch("src.sheets_client.get_sheets_service")
    def test_five_column_row_backward_compat(self, mock_get_service):
        """既存の 5 列タブ（F 列なし）は team='' で読める（後方互換）。"""
        mock_get_service.return_value = self._service([
            ["管理番号", "医院名", "参加者名", "会場", "メール"],
            ["001-01", "山田歯科", "田中太郎", "東京", "a@example.com"],
        ])
        records = sheets_client.read_master_records(
            spreadsheet_id="ssid", sheet_name="参加者マスター",
        )
        self.assertEqual(records[0].team, "")


class TestFindTeamMembers(unittest.TestCase):
    """``find_team_members``: チーム配布先の解決（Phase 24）。"""

    def _rec(self, mgmt, clinic="山田歯科", person="田中太郎", team=""):
        return sheets_client.MasterRecord(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="", email="", team=team,
        )

    def test_returns_all_members_of_team(self):
        records = [
            self._rec("001-01", person="田中太郎", team="A班"),
            self._rec("002-01", clinic="佐藤歯科", person="佐藤花子", team="A班"),
            self._rec("003-01", clinic="鈴木歯科", person="鈴木一郎", team="B班"),
        ]
        members = sheets_client.find_team_members(records, "A班")
        self.assertEqual(
            [m.participant_name for m in members], ["田中太郎", "佐藤花子"],
        )

    def test_normalized_match_absorbs_width_variation(self):
        """全角/半角・空白の表記揺れを吸収する（Ａ班 と A班、P-009）。"""
        records = [
            self._rec("001-01", person="田中太郎", team="Ａ班"),
            self._rec("002-01", clinic="佐藤歯科", person="佐藤花子", team="A 班"),
        ]
        members = sheets_client.find_team_members(records, "A班")
        self.assertEqual(len(members), 2)

    def test_empty_team_rows_excluded(self):
        records = [
            self._rec("001-01", team="A班"),
            self._rec("002-01", clinic="佐藤歯科", person="個人参加", team=""),
        ]
        members = sheets_client.find_team_members(records, "A班")
        self.assertEqual(len(members), 1)

    def test_empty_team_query_returns_empty(self):
        records = [self._rec("001-01", team="")]
        self.assertEqual(sheets_client.find_team_members(records, ""), [])

    def test_duplicate_person_rows_deduped(self):
        """同一人物（医院番号+正規化名が同じ）の重複行は 1 件に。"""
        records = [
            self._rec("001-01", person="田中太郎", team="A班"),
            self._rec("001-01", person="田中 太郎", team="A班"),  # 空白揺れの重複行
        ]
        members = sheets_client.find_team_members(records, "A班")
        self.assertEqual(len(members), 1)


if __name__ == "__main__":
    unittest.main()
