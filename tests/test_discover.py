"""src/discover.py: フォルダ自動検出システムの単体テスト。

主に次を検証する:
    - ``list_input_subfolders``: 通常 / 空 / pagination（>1000 件）
    - ``resolve_context``: 正常解決 / 表記揺れ・引用符・Drive URL の吸収 /
       見つからない・URL・Secret 未設定の OperatorInputError /
       参加者マスターの事前チェック（読み取りのみ・最初の書き込みより前）
    - ``resolve_master_sheet_name``: 名寄せ（最長一致）と停止時のメッセージ
    - ``list_target_folder_names``: ソート済み / 空ディレクトリ
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from src import discover
from src.errors import OperatorError, OperatorInputError
from src.run_common import MasterSheetEmptyError

# 本番の DRIVE_INPUT_ROOT 直下と同じ形のフォルダ名（F2 #140 のログより）。
_PRODUCTION_FOLDERS = [
    "2026-18CDCSS",
    "2026スーパースタッフ育成塾",
    "2026新人スタッフ育成塾第1回",
    "2026新人スタッフ育成塾第2回",
    "2026新人スタッフ育成塾第3回",
    "テスト新人育成塾",
    "経営塾ベーシック",
    "経営塾ベーシック_再実行",
]

# F1 #135 の状況: 失敗した実行が自動作成した空タブ ``参加者マスター(スパスタ)``
# が残っており、target ``スパスタ育成塾`` で最長一致として選ばれてしまっていた。
_F1_TAB_COUNTS = {
    "参加者マスター(スパスタ)": 0,
    "参加者マスター(2026スーパースタッフ育成塾)": 260,
    "参加者マスター(経営塾ベーシック)": 150,
}


class TestListInputSubfolders(unittest.TestCase):

    def test_returns_folders_in_single_page(self):
        """1 ページに収まる通常ケース。"""
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": [
                {"id": "id_a", "name": "2024_Q1_実践事例"},
                {"id": "id_b", "name": "2024_Q2_実践事例"},
            ]
            # nextPageToken なし → 1 ループで終了
        }

        result = discover.list_input_subfolders("root_id", service=service)

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["id"], "id_a")
        self.assertEqual(result[1]["name"], "2024_Q2_実践事例")
        # 1 ページで終わるので files().list は 1 回だけ
        self.assertEqual(service.files.return_value.list.call_count, 1)

    def test_returns_empty_list_when_no_folders(self):
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        result = discover.list_input_subfolders("root_id", service=service)

        self.assertEqual(result, [])

    def test_follows_pagination_across_multiple_pages(self):
        """P-010 ルール: nextPageToken を辿って全ページを取得する。

        1 ページ目に 1000 件 + nextPageToken="page2"、
        2 ページ目に 500 件 + nextPageToken なし → 全 1500 件返す。
        """
        service = MagicMock()
        page1 = {
            "files": [{"id": f"id_{i}", "name": f"folder_{i:04d}"} for i in range(1000)],
            "nextPageToken": "page2",
        }
        page2 = {
            "files": [{"id": f"id_{i}", "name": f"folder_{i:04d}"} for i in range(1000, 1500)],
            # nextPageToken なし
        }
        service.files.return_value.list.return_value.execute.side_effect = [page1, page2]

        result = discover.list_input_subfolders("root_id", service=service)

        self.assertEqual(len(result), 1500)
        # 2 ページ取得 → list 呼び出しも 2 回
        self.assertEqual(service.files.return_value.list.call_count, 2)
        # 2 回目の呼び出しに pageToken="page2" が渡されている
        second_call_kwargs = service.files.return_value.list.call_args_list[1].kwargs
        self.assertEqual(second_call_kwargs.get("pageToken"), "page2")

    def test_passes_shared_drive_flags(self):
        """共有ドライブ対応: supportsAllDrives / includeItemsFromAllDrives が必須。"""
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        discover.list_input_subfolders("root_id", service=service)

        list_kwargs = service.files.return_value.list.call_args.kwargs
        self.assertTrue(list_kwargs.get("supportsAllDrives"))
        self.assertTrue(list_kwargs.get("includeItemsFromAllDrives"))

    def test_passes_num_retries_for_transient_errors(self):
        """一過性エラー対策: files.list.execute に num_retries が渡る（P-017）。"""
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        discover.list_input_subfolders("root_id", service=service)

        list_execute = service.files.return_value.list.return_value.execute
        self.assertEqual(
            list_execute.call_args.kwargs.get("num_retries"),
            discover.GOOGLE_API_NUM_RETRIES,
        )

    def test_query_filters_to_folder_mime_type_only(self):
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        discover.list_input_subfolders("parent_xxx", service=service)

        query = service.files.return_value.list.call_args.kwargs["q"]
        self.assertIn("parent_xxx", query)
        self.assertIn("application/vnd.google-apps.folder", query)
        self.assertIn("trashed=false", query)

    def test_raises_on_empty_input_root_id(self):
        with self.assertRaises(ValueError):
            discover.list_input_subfolders("", service=MagicMock())


class TestResolveContext(unittest.TestCase):

    def setUp(self):
        # 参加者マスタータブの事前チェックは各テストのフォルダ名（2024… / X）に
        # 一致する非空タブがある前提にする（ここではフォルダ解決を検証する）。
        patcher = patch(
            "src.discover.sheets_client.list_master_sheet_tabs",
            return_value={"参加者マスター(2024)": 5, "参加者マスター(X)": 3},
        )
        self.mock_list_tabs = patcher.start()
        self.addCleanup(patcher.stop)

    def _service_with_folders(self, folders: list[dict]) -> MagicMock:
        """list_input_subfolders 用のレスポンスを返すサービスを作る。"""
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": folders
        }
        # find_or_create_folder は新規作成パスに入った場合の戻り値
        service.files.return_value.create.return_value.execute.return_value = {
            "id": "created_output_id"
        }
        return service

    def test_resolves_normal_case(self):
        service = self._service_with_folders([
            {"id": "input_id_q1", "name": "2024_Q1_実践事例"},
            {"id": "input_id_q2", "name": "2024_Q2_実践事例"},
        ])

        ctx = discover.resolve_context(
            target_folder="2024_Q1_実践事例",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )

        self.assertEqual(ctx.target_folder_name, "2024_Q1_実践事例")
        self.assertEqual(ctx.input_folder_id, "input_id_q1")
        # 出力フォルダ ID は find_or_create_folder（同じ service 経由）が返した値
        # ここでは output_root の list で「2024_Q1_実践事例」は見つからない
        # （input_root と output_root の files() は同じ mock を共有しているが、
        #  output_folder 用の find_or_create で作成パスに入って "created_output_id"）
        self.assertEqual(ctx.output_sheet_name, "2024_Q1_実践事例")

    def test_resolves_with_whitespace_variation(self):
        """表記揺れ（半角空白の有無）を吸収する。"""
        service = self._service_with_folders([
            {"id": "input_id", "name": "2024 Q1 実践事例"},  # 半角スペース入り
        ])

        ctx = discover.resolve_context(
            target_folder="2024Q1実践事例",  # スペースなし
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )

        # マッチした場合は Drive 上の元表記を採用
        self.assertEqual(ctx.target_folder_name, "2024 Q1 実践事例")
        self.assertEqual(ctx.input_folder_id, "input_id")
        # シートタブ名も Drive 上の元表記から派生する
        self.assertEqual(ctx.output_sheet_name, "2024 Q1 実践事例")

    def test_resolves_with_fullwidth_variation(self):
        """全角/半角の表記揺れも吸収する（NFKC 正規化）。"""
        service = self._service_with_folders([
            {"id": "input_id", "name": "２０２４Q1"},  # 全角数字
        ])

        ctx = discover.resolve_context(
            target_folder="2024Q1",  # 半角数字
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )

        # 元表記（全角）を採用
        self.assertEqual(ctx.target_folder_name, "２０２４Q1")
        self.assertEqual(ctx.input_folder_id, "input_id")

    def test_raises_when_target_not_found(self):
        service = self._service_with_folders([
            {"id": "x", "name": "別のフォルダ"},
            {"id": "y", "name": "もうひとつ"},
        ])

        with self.assertRaises(ValueError) as cm:
            discover.resolve_context(
                target_folder="存在しないフォルダ",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=service,
            )
        # エラーメッセージに利用可能な候補が含まれている
        message = str(cm.exception)
        self.assertIn("存在しないフォルダ", message)
        self.assertIn("別のフォルダ", message)
        self.assertIn("もうひとつ", message)

    def test_raises_when_target_folder_empty(self):
        with self.assertRaises(ValueError):
            discover.resolve_context(
                target_folder="",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=MagicMock(),
            )

    def test_whitespace_or_quotes_only_is_operator_input_error(self):
        """空白・引用符だけの入力は「空」として停止（プロファイルへ黙って倒さない）。"""
        service = MagicMock()
        for value in ("   ", "\u3000", '""', " 「」 "):
            with self.subTest(value=value):
                with self.assertRaises(OperatorInputError) as cm:
                    discover.resolve_context(
                        target_folder=value,
                        input_root_id="input_root",
                        output_root_id="output_root",
                        spreadsheet_id="spreadsheet_xxx",
                        service_drive=service,
                    )
                self.assertIn("target_folder が空です", str(cm.exception))
        service.files.assert_not_called()

    def test_missing_secrets_are_operator_input_errors_naming_the_secret(self):
        """ID が空なら、設定すべき GitHub Secret 名を示して停止する。"""
        cases = {
            "DRIVE_INPUT_ROOT": ("", "output_root", "spreadsheet_xxx"),
            "DRIVE_OUTPUT_ROOT": ("input_root", "", "spreadsheet_xxx"),
            "SPREADSHEET_ID": ("input_root", "output_root", ""),
        }
        for secret, (in_root, out_root, ssid) in cases.items():
            with self.subTest(secret=secret):
                service = MagicMock()
                with self.assertRaises(OperatorInputError) as cm:
                    discover.resolve_context(
                        target_folder="x",
                        input_root_id=in_root,
                        output_root_id=out_root,
                        spreadsheet_id=ssid,
                        service_drive=service,
                    )
                message = str(cm.exception)
                self.assertIn(secret, message)
                self.assertIn("GitHub Secret", message)
                self.assertIsInstance(cm.exception, ValueError)
                service.files.assert_not_called()

    def test_quoted_and_padded_input_resolves(self):
        """コピー＆ペーストで紛れ込んだ前後の空白・改行・引用符を吸収する。"""
        for value in (
            "  2024_Q1_実践事例 \n",
            '"2024_Q1_実践事例"',
            "「2024_Q1_実践事例」",
            "『 2024_Q1_実践事例 』",
            "“2024_Q1_実践事例”",
            "'2024_Q1_実践事例'",
        ):
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "input_id_q1", "name": "2024_Q1_実践事例"},
                    {"id": "input_id_q2", "name": "2024_Q2_実践事例"},
                ])
                ctx = discover.resolve_context(
                    target_folder=value,
                    input_root_id="input_root",
                    output_root_id="output_root",
                    spreadsheet_id="spreadsheet_xxx",
                    service_drive=service,
                )
                self.assertEqual(ctx.input_folder_id, "input_id_q1")
                self.assertEqual(ctx.target_folder_name, "2024_Q1_実践事例")

    def test_exact_name_with_edge_brackets_resolves(self):
        """名前の端に 「」『』 などがあるフォルダも、そのままの名前で選べる（実在する
        フォルダ名との一致を、囲みの引用符を外すより先に試す）。囲みの組だけを外す
        ので、それを引用符で囲んだ入力も同じフォルダになる。"""
        self.mock_list_tabs.return_value = {
            "参加者マスター(経営塾)": 10, "参加者マスター(スパスタ)": 5,
        }
        cases = [
            # (入力, Drive 上のフォルダ名)
            ("経営塾「実践編」", "経営塾「実践編」"),
            ("『スパスタ』育成塾", "『スパスタ』育成塾"),
            (" 経営塾「実践編」 ", "経営塾「実践編」"),
            ("「経営塾「実践編」」", "経営塾「実践編」"),
            ('"『スパスタ』育成塾"', "『スパスタ』育成塾"),
            ("「経営塾」", "経営塾"),
            (' "経営塾" ', "経営塾"),
        ]
        for value, folder_name in cases:
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "input_id", "name": folder_name},
                    {"id": "other_id", "name": "経営塾ベーシック"},
                ])
                ctx = discover.resolve_context(
                    target_folder=value,
                    input_root_id="input_root",
                    output_root_id="output_root",
                    spreadsheet_id="spreadsheet_xxx",
                    service_drive=service,
                )
                self.assertEqual(ctx.input_folder_id, "input_id")
                self.assertEqual(ctx.target_folder_name, folder_name)

    def test_exact_name_wins_over_quote_stripping(self):
        """「経営塾」と 経営塾 の両方があれば、入力どおりの名前のフォルダを選ぶ。"""
        self.mock_list_tabs.return_value = {"参加者マスター(経営塾)": 10}
        for value, expected_id in (("「経営塾」", "quoted_id"), ("経営塾", "plain_id")):
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "plain_id", "name": "経営塾"},
                    {"id": "quoted_id", "name": "「経営塾」"},
                ])
                ctx = discover.resolve_context(
                    target_folder=value,
                    input_root_id="input_root",
                    output_root_id="output_root",
                    spreadsheet_id="spreadsheet_xxx",
                    service_drive=service,
                )
                self.assertEqual(ctx.input_folder_id, expected_id)

    def test_url_inside_input_is_never_echoed(self):
        """URL を含む入力（<…>・前置き・?usp=sharing 付き）も URL として扱い、
        メッセージ（実行画面の Summary に残る）に URL・Drive の ID を出さない。"""
        for value in (
            "<https://drive.google.com/drive/folders/ROOT_FOLDER_ID>",
            "URL: https://drive.google.com/drive/folders/ROOT_FOLDER_ID",
            "フォルダ https://drive.google.com/drive/folders/ROOT_FOLDER_ID?usp=sharing",
        ):
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "child", "name": "2024_Q1_実践事例"},
                ])
                with self.assertRaises(OperatorInputError) as cm:
                    discover.resolve_context(
                        target_folder=value,
                        input_root_id="ROOT_FOLDER_ID",
                        output_root_id="output_root",
                        spreadsheet_id="spreadsheet_xxx",
                        service_drive=service,
                    )
                message = str(cm.exception)
                self.assertNotIn("ROOT_FOLDER_ID", message)
                self.assertNotIn("https://", message)
                self.assertIn("URL（drive.google.com）", message)
                self.assertIn("- 2024_Q1_実践事例", message)

    def test_drive_folder_url_inside_input_resolves(self):
        """直下フォルダの Drive URL は、前後に文字や <> があってもそのフォルダに解決。"""
        for value in (
            "<https://drive.google.com/drive/folders/input_id_q2>",
            "URL: https://drive.google.com/drive/folders/input_id_q2",
            "フォルダ https://drive.google.com/drive/folders/input_id_q2?usp=sharing",
        ):
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "input_id_q1", "name": "2024_Q1_実践事例"},
                    {"id": "input_id_q2", "name": "2024_Q2_実践事例"},
                ])
                ctx = discover.resolve_context(
                    target_folder=value,
                    input_root_id="input_root",
                    output_root_id="output_root",
                    spreadsheet_id="spreadsheet_xxx",
                    service_drive=service,
                )
                self.assertEqual(ctx.input_folder_id, "input_id_q2")

    def test_drive_id_in_not_found_message_is_masked(self):
        """フォルダ ID らしい並び（20 文字以上の英数字・_・-）はメッセージで（ID）に伏せる。"""
        drive_id = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456"
        for value in (drive_id, f"経営塾 {drive_id}"):
            with self.subTest(value=value):
                service = self._service_with_folders([
                    {"id": "child", "name": "2024_Q1_実践事例"},
                ])
                with self.assertRaises(OperatorInputError) as cm:
                    discover.resolve_context(
                        target_folder=value,
                        input_root_id="input_root",
                        output_root_id="output_root",
                        spreadsheet_id="spreadsheet_xxx",
                        service_drive=service,
                    )
                message = str(cm.exception)
                self.assertNotIn(drive_id, message)
                self.assertIn("（ID）", message)
                self.assertIn("見つかりません", message)

    def test_drive_folder_url_of_direct_child_resolves(self):
        """直下フォルダの Drive URL（/folders/<id> / ?id=<id>）はそのフォルダに解決。"""
        for url in (
            "https://drive.google.com/drive/folders/input_id_q2?usp=sharing",
            "https://drive.google.com/drive/u/0/folders/input_id_q2",
            "drive.google.com/open?id=input_id_q2",
        ):
            with self.subTest(url=url):
                service = self._service_with_folders([
                    {"id": "input_id_q1", "name": "2024_Q1_実践事例"},
                    {"id": "input_id_q2", "name": "2024_Q2_実践事例"},
                ])
                ctx = discover.resolve_context(
                    target_folder=url,
                    input_root_id="input_root",
                    output_root_id="output_root",
                    spreadsheet_id="spreadsheet_xxx",
                    service_drive=service,
                )
                self.assertEqual(ctx.input_folder_id, "input_id_q2")
                self.assertEqual(ctx.target_folder_name, "2024_Q2_実践事例")

    def test_other_url_is_rejected_without_echoing_it(self):
        """F2 (#140): Google フォームの URL → ホスト名だけ示して停止（URL 全体は出さない）。"""
        service = self._service_with_folders(
            [{"id": f"id_{i}", "name": n} for i, n in enumerate(_PRODUCTION_FOLDERS)]
        )
        url = (
            "https://docs.google.com/forms/d/e/1FAIpQLScxdD9cqeDw01ulhjGTfZtZ-"
            "NpJ2CRPiL8i93M3UGQp_m8f3Q/viewform?usp=dialog"
        )
        with self.assertRaises(OperatorInputError) as cm:
            discover.resolve_context(
                target_folder=url,
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=service,
            )
        message = str(cm.exception)
        self.assertIn("URL（docs.google.com）", message)
        self.assertIn("フォルダの『名前』を入力してください", message)
        self.assertNotIn("1FAIpQLSc", message)
        self.assertNotIn("viewform", message)
        for name in _PRODUCTION_FOLDERS:
            self.assertIn(f"- {name}", message)
        # 停止は書き込み・マスター確認より前
        service.files.return_value.create.assert_not_called()
        self.mock_list_tabs.assert_not_called()

    def test_drive_url_outside_input_root_is_rejected_without_echoing_id(self):
        """直下以外（親フォルダ自体など）の Drive URL は停止。ID は表示しない。"""
        service = self._service_with_folders([
            {"id": "input_id_q1", "name": "2024_Q1_実践事例"},
        ])
        with self.assertRaises(OperatorInputError) as cm:
            discover.resolve_context(
                target_folder="https://drive.google.com/drive/folders/ROOT_FOLDER_ID",
                input_root_id="ROOT_FOLDER_ID",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=service,
            )
        message = str(cm.exception)
        self.assertIn("URL（drive.google.com）", message)
        self.assertIn("直下にあるフォルダの URL だけ", message)
        self.assertNotIn("ROOT_FOLDER_ID", message)
        self.assertIn("- 2024_Q1_実践事例", message)

    def test_real_folder_name_wins_over_url_detection(self):
        """URL に見える名前でも、実在するフォルダ名と一致すればそのフォルダ。"""
        service = self._service_with_folders([
            {"id": "input_id", "name": "www.2024研修"},
        ])
        ctx = discover.resolve_context(
            target_folder="www.2024研修",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )
        self.assertEqual(ctx.input_folder_id, "input_id")

    def test_not_found_suggests_similar_names_and_lists_all(self):
        """見つからないとき「もしかして」と全フォルダ名を示す（自動選択はしない）。"""
        service = self._service_with_folders(
            [{"id": f"id_{i}", "name": n} for i, n in enumerate(_PRODUCTION_FOLDERS)]
        )
        with self.assertRaises(OperatorInputError) as cm:
            discover.resolve_context(
                target_folder="2026新人育成塾第2回",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=service,
            )
        message = str(cm.exception)
        self.assertIn("「2026新人育成塾第2回」", message)
        maybe_line = next(
            line for line in message.splitlines() if line.startswith("もしかして")
        )
        self.assertTrue(
            maybe_line.startswith("もしかして: 「2026新人スタッフ育成塾第2回」"),
            maybe_line,
        )
        for name in _PRODUCTION_FOLDERS:
            self.assertIn(f"- {name}", message)
        service.files.return_value.create.assert_not_called()
        self.mock_list_tabs.assert_not_called()

    def test_not_found_when_input_root_has_no_subfolders(self):
        service = self._service_with_folders([])
        with self.assertRaises(OperatorInputError) as cm:
            discover.resolve_context(
                target_folder="新人育成塾",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="spreadsheet_xxx",
                service_drive=service,
            )
        message = str(cm.exception)
        self.assertIn("フォルダが 1 つもありません", message)
        self.assertNotIn("もしかして", message)

    def test_reuses_existing_output_folder(self):
        """OUTPUT_ROOT 配下に同名フォルダが既存なら再利用（drive_client 経由）。"""
        service = MagicMock()
        # 1 回目の list（list_input_subfolders）→ input フォルダ
        # 2 回目の list（drive_client.find_or_create_folder）→ output フォルダ既存
        service.files.return_value.list.return_value.execute.side_effect = [
            {"files": [{"id": "input_id", "name": "X"}]},
            {"files": [{"id": "existing_output_id", "name": "X"}]},
        ]

        ctx = discover.resolve_context(
            target_folder="X",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )

        self.assertEqual(ctx.output_folder_id, "existing_output_id")
        # 既存があれば create は呼ばれない
        service.files.return_value.create.assert_not_called()

    def test_creates_output_folder_when_not_found(self):
        """OUTPUT_ROOT 配下に同名フォルダが無ければ新規作成する。"""
        service = MagicMock()
        # input には存在 / output には無いので create に進む
        service.files.return_value.list.return_value.execute.side_effect = [
            {"files": [{"id": "input_id", "name": "X"}]},  # input root の list
            {"files": []},  # output root の list（empty → create に進む）
        ]
        service.files.return_value.create.return_value.execute.return_value = {
            "id": "new_output_id"
        }

        ctx = discover.resolve_context(
            target_folder="X",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="spreadsheet_xxx",
            service_drive=service,
        )

        self.assertEqual(ctx.output_folder_id, "new_output_id")
        # create が 1 回呼ばれ、parent_id は output_root
        create_call = service.files.return_value.create.call_args
        self.assertEqual(create_call.kwargs["body"]["parents"], ["output_root"])
        self.assertEqual(create_call.kwargs["body"]["name"], "X")


class TestListTargetFolderNames(unittest.TestCase):

    def test_returns_sorted_names(self):
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": [
                {"id": "a", "name": "zebra"},
                {"id": "b", "name": "apple"},
                {"id": "c", "name": "mango"},
            ]
        }

        result = discover.list_target_folder_names("root_id", service=service)

        self.assertEqual(result, ["apple", "mango", "zebra"])

    def test_returns_empty_when_no_folders(self):
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        result = discover.list_target_folder_names("root_id", service=service)

        self.assertEqual(result, [])

    def test_japanese_names_sorted_by_unicode(self):
        """日本語フォルダ名も sorted() で安定順序になる（Unicode コードポイント順）。"""
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": [
                {"id": "a", "name": "実践事例_2024_Q3"},
                {"id": "b", "name": "実践事例_2024_Q1"},
                {"id": "c", "name": "実践事例_2024_Q2"},
            ]
        }

        result = discover.list_target_folder_names("root_id", service=service)

        self.assertEqual(result, [
            "実践事例_2024_Q1",
            "実践事例_2024_Q2",
            "実践事例_2024_Q3",
        ])


class TestServiceInjection(unittest.TestCase):
    """テスト時に外部から渡した service を尊重する（Drive 認証を実行しない）。"""

    @patch("src.discover.drive_client.get_drive_service")
    def test_list_input_subfolders_uses_injected_service(self, mock_get):
        """service 引数があれば drive_client.get_drive_service は呼ばれない。"""
        injected = MagicMock()
        injected.files.return_value.list.return_value.execute.return_value = {
            "files": []
        }

        discover.list_input_subfolders("root_id", service=injected)

        mock_get.assert_not_called()


class TestRunConfigFromDiscovered(unittest.TestCase):
    """自動検出モードは ``resolve_context`` が名寄せ・確認済みのタブ名をそのまま使う。

    ``参加者マスター(<フォルダ名>)`` を推測で補う fallback は廃止（実在しない
    タブ名を返すと、読み取り時の自動作成で空タブが残り、後の名寄せで誤って
    選ばれる: F1 #135）。
    """

    def test_master_sheet_name_is_copied_verbatim(self):
        ctx = discover.DiscoveredContext(
            target_folder_name="新人育成塾_2026_Q1",
            input_folder_id="in_id",
            output_folder_id="out_id",
            output_sheet_name="新人育成塾_2026_Q1",
            master_sheet_name="参加者マスター(新人育成塾)",
        )
        cfg = discover.RunConfig.from_discovered(ctx)
        self.assertEqual(cfg.master_sheet_name, "参加者マスター(新人育成塾)")
        self.assertTrue(cfg.master_sheet_strict)
        self.assertEqual(cfg.input_folder_name, "新人育成塾_2026_Q1")

    def test_discovered_context_requires_master_sheet_name(self):
        """``master_sheet_name`` は必須（既定値で推測タブ名が入る余地を無くす）。"""
        with self.assertRaises(TypeError):
            discover.DiscoveredContext(  # type: ignore[call-arg]
                target_folder_name="新人育成塾",
                input_folder_id="in_id",
                output_folder_id="out_id",
                output_sheet_name="新人育成塾",
            )

    def test_from_profile_keeps_strict_false_for_backward_compat(self):
        """プロファイルモードは strict=False（共有タブの 1 枚使い回し運用を維持）。"""
        from src.profile import ProfileConfig
        profile = ProfileConfig(
            name="jissen_default",
            display_name="既定",
            document_type="jissen_practice_case",
            period="default",
            input_folder_id="in",
            output_folder_id="out",
            output_sheet_name="出力一覧",
            master_sheet_name=discover.MASTER_SHEET_NAME,
            prompt_template="jissen_practice_case",
        )
        cfg = discover.RunConfig.from_profile(profile)
        self.assertFalse(cfg.master_sheet_strict)
        self.assertEqual(cfg.input_folder_name, "")


class TestResolveMasterSheetName(unittest.TestCase):
    """``resolve_master_sheet_name``: フォルダ名 → 既存タブ名の名寄せ（純関数）。

    フォルダ名が既存タブ ``参加者マスター(<セミナー名>)`` のセミナー名を
    含む場合、対応するタブを返す。複数マッチは最長一致。マッチなし、または
    最長一致のタブが 0 件なら ``MasterSheetEmptyError``（既存タブの一覧と
    対処方法つき）。
    """

    def test_returns_matching_tab_when_folder_contains_seminar_name(self):
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾_2026_Q1",
            tab_counts={"参加者マスター(新人育成塾)": 12},
        )
        self.assertEqual(result, "参加者マスター(新人育成塾)")

    def test_exact_folder_name_match(self):
        """フォルダ名がセミナー名と完全一致するケース（既存挙動の互換）。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾",
            tab_counts={"参加者マスター(新人育成塾)": 12},
        )
        self.assertEqual(result, "参加者マスター(新人育成塾)")

    def test_picks_longest_match_when_multiple_seminars_match(self):
        """複数のセミナー名がフォルダ名に含まれるとき、最長一致を採用する。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾2026_Q1",
            tab_counts={
                "参加者マスター(新人育成塾)": 30,
                "参加者マスター(新人育成塾2026)": 12,  # より具体的
            },
        )
        self.assertEqual(result, "参加者マスター(新人育成塾2026)")

    def test_same_length_matches_are_deterministic(self):
        """同長マッチは文字列順で最大のものを採用（再走で同じ結果）。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="AB_資料",  # "A"・"B" のどちらも含む
            tab_counts={"参加者マスター(A)": 1, "参加者マスター(B)": 1},
        )
        # "A" と "B" は同じ長さなので、文字列順で大きい "B" を採用
        self.assertEqual(result, "参加者マスター(B)")

    def test_ignores_non_master_format_tabs(self):
        """``参加者マスター(...)`` 形式でない混入タブは無視する。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾_Q1",
            tab_counts={
                "シート1": 3,
                "出力一覧": 3,
                "参加者マスター(新人育成塾)": 12,
                "参加者マスター": 3,  # 括弧なし → 形式不一致
            },
        )
        self.assertEqual(result, "参加者マスター(新人育成塾)")

    def test_ignores_empty_seminar_name_in_tab(self):
        """``参加者マスター()`` のような空セミナー名タブは無視する（誤マッチ防止）。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾_Q1",
            tab_counts={"参加者マスター()": 9, "参加者マスター(新人育成塾)": 12},
        )
        self.assertEqual(result, "参加者マスター(新人育成塾)")

    def test_no_match_raises_with_all_tabs_and_remedy(self):
        """マッチなし → 推測のタブ名を返さず停止。既存タブ全件と対処方法を示す。"""
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="未登録セミナー_Q1",
                tab_counts={
                    "参加者マスター(新人育成塾)": 120,
                    "参加者マスター(経営塾ベーシック)": 150,
                },
            )
        message = str(cm.exception)
        self.assertIsInstance(cm.exception, OperatorError)
        self.assertIn("「未登録セミナー_Q1」に対応する参加者マスタータブがありません", message)
        self.assertIn("Drive・スプレッドシートには何も書き込まずに停止しました", message)
        self.assertIn("半角 ( ) 内のセミナー名が、入力フォルダ名に含まれていること", message)
        self.assertIn("- 参加者マスター(新人育成塾) … 120件", message)
        self.assertIn("- 参加者マスター(経営塾ベーシック) … 150件", message)
        self.assertIn("「参加者マスター(未登録セミナー_Q1)」", message)
        self.assertIn(
            "管理番号 / 医院名 / 参加者名 / 申し込み会場 / メールアドレス / 所属チーム",
            message,
        )
        self.assertIn("同じ target_folder「未登録セミナー_Q1」で再実行", message)
        self.assertIn("フォルダ名を変える必要はありません", message)
        # 似ていないタブに「名前が最も近い」注記はつけない
        self.assertNotIn("名前が最も近いタブ", message)

    def test_no_master_tabs_at_all_raises(self):
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="新人育成塾", tab_counts={},
            )
        self.assertIn("参加者マスタータブ（「参加者マスター(…)」という名前のタブ）が 1 つもありません", str(cm.exception))

    def test_f1_junk_empty_tab_is_never_used(self):
        """F1 #135: 失敗実行が残した空タブ ``(スパスタ)`` が最長一致でも使わず停止。

        空タブを名指しし、件数つきの全タブ（名前が近い順）と、名前が最も近い
        非空タブへの「流用しないこと」注記を示す。
        """
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="スパスタ育成塾", tab_counts=_F1_TAB_COUNTS,
            )
        message = str(cm.exception)
        self.assertIn(
            "対応する参加者マスタータブ「参加者マスター(スパスタ)」に、参加者が 1 件も"
            "入力されていません", message,
        )
        self.assertIn(
            "- 参加者マスター(スパスタ) … 0件 ← 一致したが空（不要なら削除、使うなら"
            "参加者を入力）。削除すると、あてはまるタブはなくなります", message,
        )
        self.assertIn(
            "- 参加者マスター(2026スーパースタッフ育成塾) … 260件 ← 名前が最も近いタブ"
            "（別セミナーの名簿なら流用しないこと）", message,
        )
        self.assertIn("- 参加者マスター(経営塾ベーシック) … 150件", message)
        # 名前が近い順
        self.assertLess(
            message.index("- 参加者マスター(スパスタ)"),
            message.index("- 参加者マスター(2026スーパースタッフ育成塾)"),
        )
        self.assertLess(
            message.index("- 参加者マスター(2026スーパースタッフ育成塾)"),
            message.index("- 参加者マスター(経営塾ベーシック)"),
        )
        self.assertIn("「参加者マスター(スパスタ育成塾)」", message)
        self.assertIn("フォルダ名を変える必要はありません", message)

    def test_empty_longest_match_does_not_fall_back_to_shorter_match(self):
        """最長一致が 0 件でも、短い一致（別の期の名簿かもしれない）へ黙って倒さない。"""
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="2026新人育成塾第2回",
                tab_counts={
                    "参加者マスター(新人育成塾第2回)": 0,
                    "参加者マスター(新人育成塾)": 120,
                },
            )
        self.assertIn(
            "削除すると「参加者マスター(新人育成塾)」（120件）が使われます",
            str(cm.exception),
        )

    def test_hint_when_folder_name_is_inside_a_seminar_name(self):
        """フォルダ名がタブの ( ) 内に含まれる（向きが逆）ときはヒントを出す。"""
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="スーパースタッフ育成塾",
                tab_counts={"参加者マスター(2026スーパースタッフ育成塾)": 260},
            )
        message = str(cm.exception)
        self.assertIn("ヒント", message)
        self.assertIn("向きが逆", message)
        self.assertIn("名前が最も近いタブ", message)

    def test_empty_variant_does_not_hide_populated_tab_of_same_seminar(self):
        """正規化後に同じセミナー名になるタブ（全角/半角の表記揺れ）では、空のタブが
        参加者の入ったタブを隠さない（タブの並び順によらず、件数の多いタブを使う）。"""
        populated = "参加者マスター(新人育成塾2026)"
        empty = "参加者マスター(新人育成塾２０２６)"
        for tab_counts in ({populated: 120, empty: 0}, {empty: 0, populated: 120}):
            with self.subTest(order=list(tab_counts)):
                self.assertEqual(
                    discover.resolve_master_sheet_name("新人育成塾2026_Q1", tab_counts),
                    populated,
                )

    def test_all_empty_variants_stop_with_true_hints(self):
        """同じセミナー名のタブがすべて空なら従来どおり停止（後のタブを空の一致タブ
        として示す）。「削除すると…」は残る表記揺れのタブを示し、同じセミナー名の
        タブを「向きが逆」とは言わない。"""
        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_master_sheet_name(
                target_folder_name="新人育成塾2026",
                tab_counts={
                    "参加者マスター(新人育成塾2026)": 0,
                    "参加者マスター(新人育成塾２０２６)": 0,
                },
            )
        message = str(cm.exception)
        self.assertIn(
            "- 参加者マスター(新人育成塾２０２６) … 0件 ← 一致したが空（不要なら削除、"
            "使うなら参加者を入力）。削除すると「参加者マスター(新人育成塾2026)」（0件）が"
            "使われます", message,
        )
        self.assertNotIn("あてはまるタブはなくなります", message)
        self.assertNotIn("向きが逆", message)


class TestResolveContextUsesMasterTabNameResolver(unittest.TestCase):
    """``resolve_context`` が既存マスタータブを列挙し、名寄せ結果を
    ``DiscoveredContext.master_sheet_name`` に格納する（停止時は書き込み前）。
    """

    def _service_with_folders(self, folders: list[dict]) -> MagicMock:
        service = MagicMock()
        service.files.return_value.list.return_value.execute.return_value = {
            "files": folders
        }
        service.files.return_value.create.return_value.execute.return_value = {
            "id": "created_output_id"
        }
        return service

    @patch("src.discover.sheets_client.list_master_sheet_tabs")
    def test_uses_resolved_master_tab_when_folder_contains_seminar_name(
        self, mock_list_tabs,
    ):
        """フォルダ名 ``新人育成塾_2026_Q1`` + タブ ``参加者マスター(新人育成塾)``
        → ``master_sheet_name = '参加者マスター(新人育成塾)'``。
        """
        mock_list_tabs.return_value = {"参加者マスター(新人育成塾)": 12}
        service = self._service_with_folders([
            {"id": "input_id", "name": "新人育成塾_2026_Q1"},
        ])

        ctx = discover.resolve_context(
            target_folder="新人育成塾_2026_Q1",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="ssid",
            service_drive=service,
        )

        self.assertEqual(ctx.master_sheet_name, "参加者マスター(新人育成塾)")
        mock_list_tabs.assert_called_once_with("ssid")

    @patch("src.discover.drive_client.find_or_create_folder")
    @patch("src.discover.sheets_client.list_master_sheet_tabs")
    def test_raises_before_output_folder_when_no_seminar_matches(
        self, mock_list_tabs, mock_find_or_create,
    ):
        """マッチなし → 出力フォルダを作る前に停止（ゴミを残さない）。"""
        mock_list_tabs.return_value = {"参加者マスター(経営塾)": 40}
        service = self._service_with_folders([
            {"id": "input_id", "name": "新規セミナー"},
        ])

        with self.assertRaises(MasterSheetEmptyError):
            discover.resolve_context(
                target_folder="新規セミナー",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="ssid",
                service_drive=service,
            )
        mock_find_or_create.assert_not_called()
        service.files.return_value.create.assert_not_called()

    @patch("src.discover.drive_client.find_or_create_folder")
    @patch("src.discover.sheets_client.list_master_sheet_tabs")
    def test_tab_listing_failure_propagates(self, mock_list_tabs, mock_find_or_create):
        """タブ列挙の失敗は握りつぶさない（名寄せできないまま進めない）。"""
        mock_list_tabs.side_effect = RuntimeError("Sheets API unavailable")
        service = self._service_with_folders([
            {"id": "input_id", "name": "新人育成塾_Q1"},
        ])

        with self.assertRaises(RuntimeError):
            discover.resolve_context(
                target_folder="新人育成塾_Q1",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="ssid",
                service_drive=service,
            )
        mock_find_or_create.assert_not_called()

    @patch("src.discover.sheets_client.list_master_sheet_tabs")
    def test_run_config_uses_resolved_master_sheet_name(self, mock_list_tabs):
        """``RunConfig.from_discovered`` が ``ctx.master_sheet_name`` を採用する。"""
        mock_list_tabs.return_value = {"参加者マスター(新人育成塾)": 12}
        service = self._service_with_folders([
            {"id": "input_id", "name": "新人育成塾_2026_Q1"},
        ])

        ctx = discover.resolve_context(
            target_folder="新人育成塾_2026_Q1",
            input_root_id="input_root",
            output_root_id="output_root",
            spreadsheet_id="ssid",
            service_drive=service,
        )
        cfg = discover.RunConfig.from_discovered(ctx)

        self.assertEqual(cfg.master_sheet_name, "参加者マスター(新人育成塾)")
        self.assertTrue(cfg.master_sheet_strict)


class TestPreflightHasNoSideEffects(unittest.TestCase):
    """F1: マスタータブ不備での停止は、Drive・スプレッドシートへの最初の書き込み
    より前（出力フォルダ・空タブ・中止マーカー等のゴミを残さない）。

    実 ``sheets_client.list_master_sheet_tabs`` をモック Sheets サービス上で動かし、
    書き込み系 API が 1 回も呼ばれないことを確かめる。
    """

    @patch("src.discover.drive_client.find_or_create_folder")
    @patch("src.sheets_client.get_sheets_service")
    def test_f1_data_raises_before_any_write(self, mock_get_sheets, mock_find_or_create):
        sheets = MagicMock()
        sheets.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [
                {"properties": {"title": t}}
                for t in ["出力一覧", "スパスタ育成塾", *_F1_TAB_COUNTS]
            ]
        }
        sheets.spreadsheets.return_value.values.return_value.batchGet.return_value\
            .execute.return_value = {
                "valueRanges": [
                    {"range": "'参加者マスター(スパスタ)'!A2:B1000"},  # ヘッダーのみ
                    {"values": [["256-04-01", "三浦歯科医院"]] * 260},
                    {"values": [["300-01-01", "山本歯科"]] * 150},
                ]
            }
        mock_get_sheets.return_value = sheets
        drive = MagicMock()
        drive.files.return_value.list.return_value.execute.return_value = {
            "files": [{"id": "input_id", "name": "スパスタ育成塾"}]
        }

        with self.assertRaises(MasterSheetEmptyError) as cm:
            discover.resolve_context(
                target_folder="スパスタ育成塾",
                input_root_id="input_root",
                output_root_id="output_root",
                spreadsheet_id="ssid",
                service_drive=drive,
            )

        self.assertIn("「参加者マスター(スパスタ)」", str(cm.exception))
        mock_find_or_create.assert_not_called()
        drive.files.return_value.create.assert_not_called()
        sheets.spreadsheets.return_value.batchUpdate.assert_not_called()
        values = sheets.spreadsheets.return_value.values.return_value
        values.update.assert_not_called()
        values.append.assert_not_called()
        values.batchGet.assert_called_once()


class TestResolveMasterSheetNameNormalization(unittest.TestCase):
    """名寄せの NFKC 正規化（全角/半角・空白の表記揺れで HARD FAIL しない）。"""

    def test_fullwidth_digits_in_tab_match_halfwidth_folder(self):
        """タブ側 ``新人育成塾２０２６``（全角）× フォルダ側 ``新人育成塾2026``。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾2026_Q1",
            tab_counts={"参加者マスター(新人育成塾２０２６)": 1},
        )
        self.assertEqual(result, "参加者マスター(新人育成塾２０２６)")

    def test_space_variation_in_seminar_name(self):
        """タブ側 ``新人 育成塾``（空白入り）× フォルダ側 ``新人育成塾_Q1``。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="新人育成塾_Q1",
            tab_counts={"参加者マスター(新人 育成塾)": 1},
        )
        self.assertEqual(result, "参加者マスター(新人 育成塾)")

    def test_fullwidth_folder_matches_halfwidth_tab(self):
        """フォルダ側が全角英数でもタブ（半角）にマッチする。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="ＪＩＳＳＥＮ塾＿2026",
            tab_counts={"参加者マスター(JISSEN塾)": 1},
        )
        self.assertEqual(result, "参加者マスター(JISSEN塾)")

    def test_returned_tab_name_keeps_original_notation(self):
        """返り値は元のタブ表記のまま（正規化形ではない）。"""
        result = discover.resolve_master_sheet_name(
            target_folder_name="経営塾2026",
            tab_counts={"参加者マスター(経営塾　２０２６)": 1},
        )
        self.assertEqual(result, "参加者マスター(経営塾　２０２６)")


class TestCleanCliText(unittest.TestCase):
    """``clean_cli_text``: ワークフロー入力の前後の空白・引用符を取り除く。"""

    def test_strips_whitespace_and_quotes(self):
        cases = {
            "  スパスタ育成塾  ": "スパスタ育成塾",
            "\tスパスタ育成塾\n": "スパスタ育成塾",
            '"スパスタ育成塾"': "スパスタ育成塾",
            "'スパスタ育成塾'": "スパスタ育成塾",
            "「スパスタ育成塾」": "スパスタ育成塾",
            "『スパスタ育成塾』": "スパスタ育成塾",
            "“スパスタ育成塾”": "スパスタ育成塾",
            "‘スパスタ育成塾’": "スパスタ育成塾",
            ' 「 "スパスタ育成塾" 」 ': "スパスタ育成塾",
            "＂スパスタ育成塾＂": "スパスタ育成塾",  # 全角 " は NFKC で半角に
            "\u3000スパスタ育成塾\u3000": "スパスタ育成塾",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(discover.clean_cli_text(raw), expected)

    def test_keeps_inner_quotes_and_spaces(self):
        self.assertEqual(
            discover.clean_cli_text("新人「基礎」育成塾 2026"), "新人「基礎」育成塾 2026",
        )

    def test_strips_only_enclosing_pairs(self):
        """外すのは前後で組になっている引用符だけ（名前の端の括弧は残す）。"""
        cases = {
            "経営塾「実践編」": "経営塾「実践編」",
            "『スパスタ』育成塾": "『スパスタ』育成塾",
            '"経営塾「実践編」"': "経営塾「実践編」",
            "「経営塾「実践編」」": "経営塾「実践編」",
            "”経営塾”": "経営塾",  # IME で両側が同じ向きになった “ ”
            '“経営塾"': "経営塾",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(discover.clean_cli_text(raw), expected)

    def test_only_quotes_or_spaces_become_empty(self):
        for raw in ("", "   ", '""', "「」", " 『 』 ", '"', "「", " 」」 "):
            with self.subTest(raw=raw):
                self.assertEqual(discover.clean_cli_text(raw), "")


class TestHandleListMode(unittest.TestCase):

    def test_raises_operator_input_error_when_input_root_not_set(self):
        """``__list__`` で DRIVE_INPUT_ROOT 未設定 → 緑で終わらせず理由を示して停止。"""
        with patch("src.config.DRIVE_INPUT_ROOT", ""):
            with self.assertRaises(OperatorInputError) as cm:
                discover.handle_list_mode()
        self.assertIn("DRIVE_INPUT_ROOT", str(cm.exception))

    @patch("src.discover.list_target_folder_names", return_value=["a", "b"])
    def test_lists_names_when_input_root_set(self, mock_list):
        with patch("src.config.DRIVE_INPUT_ROOT", "root_id"):
            discover.handle_list_mode()
        mock_list.assert_called_once_with("root_id")


if __name__ == "__main__":
    unittest.main()
