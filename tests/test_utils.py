"""utils モジュールのテスト。"""

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src import utils as utils_mod
from src.utils import (
    extract_clinic_number,
    extract_legacy_management_number,
    extract_management_number,
    main_number_for_attachment,
    is_attachment_filename,
    mask_email,
    normalize_name_for_match,
    sanitize_filename,
    is_team_filename,
    mask_name,
    suggest_similar_names,
)


class TestMaskEmail(unittest.TestCase):

    def test_masks_local_part(self):
        self.assertEqual(mask_email("yamada@example.com"), "y****a@example.com")

    def test_short_local_part_fully_masked(self):
        self.assertEqual(mask_email("ab@example.com"), "**@example.com")

    def test_invalid_returns_placeholder(self):
        self.assertEqual(mask_email("not-an-email"), "***")


class TestSanitizeFilename(unittest.TestCase):

    def test_keeps_safe_japanese_text(self):
        self.assertEqual(
            sanitize_filename("AI活用インプラント新患獲得"),
            "AI活用インプラント新患獲得",
        )

    def test_strips_path_separators(self):
        self.assertEqual(sanitize_filename("a/b\\c"), "abc")

    def test_strips_windows_forbidden_chars(self):
        self.assertEqual(sanitize_filename('a:b*c?d"e<f>g|h'), "abcdefgh")

    def test_collapses_whitespace(self):
        self.assertEqual(sanitize_filename("a    b\t\nc"), "a b c")

    def test_strips_leading_trailing_spaces_and_dots(self):
        self.assertEqual(sanitize_filename("  ..hello..  "), "hello")

    def test_returns_fallback_when_empty_after_sanitize(self):
        self.assertEqual(sanitize_filename("////"), "untitled")
        self.assertEqual(sanitize_filename("...", fallback="X"), "X")
        self.assertEqual(sanitize_filename("   "), "untitled")

    def test_truncates_to_max_length(self):
        result = sanitize_filename("あ" * 200, max_length=10)
        self.assertEqual(len(result), 10)
        self.assertEqual(result, "あ" * 10)

    def test_non_string_is_coerced(self):
        self.assertEqual(sanitize_filename(123), "123")  # type: ignore[arg-type]


class TestNormalizeNameForMatch(unittest.TestCase):
    """医院名・氏名のマッチング用正規化のテスト。"""

    def test_removes_halfwidth_space(self):
        self.assertEqual(
            normalize_name_for_match("医療法人 かがやき歯科クリニック"),
            "医療法人かがやき歯科クリニック",
        )

    def test_removes_fullwidth_space(self):
        self.assertEqual(
            normalize_name_for_match("医療法人　かがやき歯科クリニック"),
            "医療法人かがやき歯科クリニック",
        )

    def test_idempotent_on_clean_name(self):
        self.assertEqual(
            normalize_name_for_match("医療法人かがやき歯科クリニック"),
            "医療法人かがやき歯科クリニック",
        )

    def test_clinic_name_with_space_matches_without(self):
        a = normalize_name_for_match("医療法人社団wkwk 森本歯科クリニック")
        b = normalize_name_for_match("医療法人社団wkwk森本歯科クリニック")
        self.assertEqual(a, b)

    def test_person_name_with_space_matches_without(self):
        self.assertEqual(
            normalize_name_for_match("白川 蓮"),
            normalize_name_for_match("白川蓮"),
        )

    def test_fullwidth_alphanum_to_halfwidth(self):
        # NFKC で全角英数字 → 半角に正規化される
        self.assertEqual(
            normalize_name_for_match("ＡＢＣ１２３"),
            "ABC123",
        )

    def test_fullwidth_and_halfwidth_alpha_match(self):
        self.assertEqual(
            normalize_name_for_match("ｗｋｗｋ歯科"),
            normalize_name_for_match("wkwk歯科"),
        )

    def test_collapses_multiple_whitespaces(self):
        self.assertEqual(
            normalize_name_for_match("医療法人  社団   wkwk\t森本"),
            "医療法人社団wkwk森本",
        )

    def test_genuinely_different_names_stay_different(self):
        # 語が違うものは別物として扱う（保守的）
        self.assertNotEqual(
            normalize_name_for_match("森本歯科"),
            normalize_name_for_match("森本歯科クリニック"),
        )

    def test_case_sensitive(self):
        # 大文字小文字は維持する（"WKWK" と "wkwk" は別物）
        self.assertNotEqual(
            normalize_name_for_match("WKWK歯科"),
            normalize_name_for_match("wkwk歯科"),
        )

    def test_non_string_is_coerced(self):
        self.assertEqual(normalize_name_for_match(123), "123")  # type: ignore[arg-type]


class TestExtractManagementNumber(unittest.TestCase):
    """PDFファイル名先頭からの管理番号抽出のテスト。

    管理番号は先頭のコード全体: ``<3〜5桁>-<2桁>`` に ``-<数字>`` のセグメントが
    0 個以上続く（例 ``256-16-0`` / ``256-04-03`` / ``256-04-11-0`` /
    CDC の ``001-01`` / 5 桁医院番号の ``39242-01-0``）。数字の途中で止めた
    一部は返さず、形が崩れた名前は空文字列。先頭セグメント（= 医院番号）が
    3〜5 桁可変。
    """

    def test_extracts_from_title_directly_after_code(self):
        """``001-01-0実践事例.pdf`` → ``001-01-0``（コード直後にタイトル）。"""
        self.assertEqual(
            extract_management_number("001-01-0実践事例タイトル.pdf"),
            "001-01-0",
        )

    def test_extracts_when_separated_by_underscore(self):
        """``001-01-0_実践事例.pdf`` → ``001-01-0``（区切り文字がアンダースコア）。"""
        self.assertEqual(
            extract_management_number("001-01-0_実践事例.pdf"),
            "001-01-0",
        )

    def test_extracts_all_nines(self):
        """``999-99-9.pdf`` → ``999-99-9``（全桁が 9）。"""
        self.assertEqual(extract_management_number("999-99-9.pdf"), "999-99-9")

    def test_extracts_exactly_eight_chars_without_extension(self):
        """先頭8文字ちょうど・拡張子なし ``001-01-0`` → ``001-01-0``。"""
        self.assertEqual(extract_management_number("001-01-0"), "001-01-0")

    def test_returns_empty_when_starts_with_non_digit(self):
        """先頭が数字でない ``実践事例.pdf`` → 空文字列。"""
        self.assertEqual(extract_management_number("実践事例.pdf"), "")

    def test_returns_empty_when_first_group_too_short(self):
        """先頭グループの桁数不足 ``01-01-0.pdf`` → 空文字列。"""
        self.assertEqual(extract_management_number("01-01-0.pdf"), "")

    def test_extracts_four_digit_first_group(self):
        """先頭グループが 4 桁 ``0001-01-0.pdf`` → ``0001-01-0``。

        医院番号（先頭セグメント）は 3〜5 桁可変なので 4 桁も有効。
        """
        self.assertEqual(
            extract_management_number("0001-01-0.pdf"), "0001-01-0"
        )

    def test_extracts_five_digit_first_group(self):
        """先頭グループが 5 桁 ``00001-01-0.pdf`` → ``00001-01-0``（5桁も有効）。"""
        self.assertEqual(
            extract_management_number("00001-01-0.pdf"), "00001-01-0"
        )

    def test_returns_empty_when_first_group_six_digits(self):
        """先頭グループが 6 桁 ``000001-01-0.pdf`` → 空文字列（6桁は無効）。

        先頭セグメント ``\\d{3,5}`` は最大 5 桁 ``00000`` までしか取れず、
        その直後にハイフンが必要なところで ``1`` が来るためマッチしない。
        """
        self.assertEqual(extract_management_number("000001-01-0.pdf"), "")

    def test_returns_empty_for_empty_string(self):
        """空文字列 ``""`` → 空文字列。"""
        self.assertEqual(extract_management_number(""), "")

    def test_returns_empty_for_fullwidth_hyphen(self):
        """ハイフンが全角 ``００１ー０１ー０`` → 空文字列（半角数字/ハイフンのみ対象）。"""
        self.assertEqual(extract_management_number("００１ー０１ー０.pdf"), "")

    def test_non_string_input_is_coerced(self):
        """非文字列入力（int 等）は str に変換される。

        int ``1234567`` は ``"1234567"`` となり、``123`` の後にハイフンが
        ないためマッチせず空文字列を返す。
        """
        self.assertEqual(extract_management_number(1234567), "")  # type: ignore[arg-type]

    def test_returns_empty_when_second_group_wrong_length(self):
        """中央グループが 1 桁 ``001-1-0.pdf`` → 空文字列。"""
        self.assertEqual(extract_management_number("001-1-0.pdf"), "")

    def test_reads_multi_digit_segment_in_full(self):
        """``001-01-09extra.pdf`` → ``001-01-09``（3 番目のセグメントを全部読む）。

        旧ルールは 1 桁だけ読んで ``001-01-0`` に切り詰め、``001-01-08`` 等の
        別ファイルと同じ管理番号になっていた（処理済みと誤判定される）。
        """
        self.assertEqual(
            extract_management_number("001-01-09extra.pdf"),
            "001-01-09",
        )

    def test_returns_empty_when_only_partial_pattern(self):
        """ハイフンが欠落 ``00101-0.pdf`` → 空文字列。"""
        self.assertEqual(extract_management_number("00101-0.pdf"), "")

    def test_extracts_with_leading_zeros(self):
        """先頭ゼロを含む ``000-00-0実践.pdf`` → ``000-00-0``。"""
        self.assertEqual(extract_management_number("000-00-0実践.pdf"), "000-00-0")

    def test_extracts_two_segment_cdc_report(self):
        """CDC 医院見学レポート ``001-01医院見学レポート.pdf`` → ``001-01``。

        3 番目のセグメント（``-N``）が無い 2 セグメント形式。従来は空文字列を
        返してスキップされていたが、CDC の医院見学レポートを出力対象にするため
        2 セグメントも管理番号として拾う。
        """
        self.assertEqual(
            extract_management_number("001-01医院見学レポート.pdf"), "001-01"
        )

    def test_extracts_two_segment_bare(self):
        """2 セグメントのみ・拡張子なし ``001-01`` → ``001-01``。"""
        self.assertEqual(extract_management_number("001-01"), "001-01")

    def test_extracts_two_segment_with_underscore(self):
        """区切りがアンダースコア ``001-01_見学.pdf`` → ``001-01``。"""
        self.assertEqual(extract_management_number("001-01_見学.pdf"), "001-01")

    def test_extracts_two_segment_five_digit_clinic(self):
        """5 桁医院番号の 2 セグメント ``00123-45CDC.pdf`` → ``00123-45``。"""
        self.assertEqual(
            extract_management_number("00123-45CDC.pdf"), "00123-45"
        )

    def test_three_segment_not_truncated_to_two(self):
        """3 セグメント ``001-01-0実践.pdf`` は ``001-01`` で止めず ``001-01-0``。

        3 番目のセグメントを任意化しても、ある場合は貪欲に取り込むことを固定する
        （2 セグメント対応で既存の 3 セグメント抽出が退行しないことの回帰テスト）。
        """
        self.assertEqual(
            extract_management_number("001-01-0実践.pdf"), "001-01-0"
        )


    def test_production_shapes(self):
        """本番のファイル名の形（コード部分）がすべてコード全体で読まれる。"""
        cases = {
            "256-16-0【B3】実践事例_医院の取り組み.pdf": "256-16-0",
            "256-04-03【B3】読書_感想.pdf": "256-04-03",
            "256-04-08【B3】読書_感想.pdf": "256-04-08",
            "256-04-11-0【B3】チーム実践_接遇改善.pdf": "256-04-11-0",
            "256-16-1【添付資料】補足データ.pdf": "256-16-1",
            "256-04-11-1【添付資料】補足データ.pdf": "256-04-11-1",
            "39242-01-0【B3】実践事例_取り組み.pdf": "39242-01-0",
            "39242-01-1【添付資料】補足.pdf": "39242-01-1",
            "001-01医院見学レポート.pdf": "001-01",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(extract_management_number(name), expected)

    def test_returns_empty_instead_of_prefix_when_digits_run_on(self):
        """数字の途中で止まる名前 ``001-012….pdf`` は一部（``001-01``）を返さず空文字列。

        一部だけを返すと別ファイルと同じ管理番号になり得るため、管理番号なし
        スキップ（警告）で目に見えるようにする。
        """
        self.assertEqual(extract_management_number("001-012実践事例.pdf"), "")
        self.assertEqual(extract_management_number("001-01-0-実践.pdf"), "001-01-0")


class TestExtractLegacyManagementNumber(unittest.TestCase):
    """修正前の旧ルール（出力一覧の旧形式の行の解釈専用）のテスト。"""

    def test_truncates_like_the_old_rule(self):
        """旧ルールは 3 番目のセグメントを 1 桁しか読まない（修正前の A 列の値を再現）。"""
        cases = {
            "256-04-03【B3】読書_感想.pdf": "256-04-0",
            "256-04-08【B3】読書_感想.pdf": "256-04-0",
            "256-04-11-0【B3】チーム実践_接遇改善.pdf": "256-04-1",
            "256-16-0【B3】実践事例_取り組み.pdf": "256-16-0",
            "001-01医院見学レポート.pdf": "001-01",
            "実践事例.pdf": "",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(extract_legacy_management_number(name), expected)


class TestMainNumberForAttachment(unittest.TestCase):
    """添付資料の管理番号 → メイン実践事例の管理番号（``X-k`` → ``X-0``）のテスト。"""

    def test_replaces_single_digit_last_segment_with_zero(self):
        cases = {
            "256-16-1": "256-16-0",
            "256-16-2": "256-16-0",
            "256-04-11-1": "256-04-11-0",
            "39242-01-1": "39242-01-0",
            "256-16-0": "256-16-0",
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                self.assertEqual(main_number_for_attachment(code), expected)

    def test_keeps_codes_that_are_not_x_k(self):
        """2 セグメント・末尾 2 桁はそのまま返す。"""
        for code in ("001-01", "256-04-11", "256-04-03"):
            with self.subTest(code=code):
                self.assertEqual(main_number_for_attachment(code), code)


class TestExtractClinicNumber(unittest.TestCase):
    """PDFファイル名先頭の管理番号からの医院番号抽出のテスト。

    医院番号 = 管理番号の先頭セグメント（最初のハイフンより前、3〜5 桁）。
    例: ``001-01-0実践事例.pdf`` → ``001``。
    """

    def test_extracts_three_digit_clinic_number(self):
        """3桁医院番号 ``001-01-0実践事例.pdf`` → ``001``。"""
        self.assertEqual(
            extract_clinic_number("001-01-0実践事例タイトル.pdf"), "001"
        )

    def test_extracts_four_digit_clinic_number(self):
        """4桁医院番号 ``0012-34-5.pdf`` → ``0012``。"""
        self.assertEqual(extract_clinic_number("0012-34-5.pdf"), "0012")

    def test_extracts_five_digit_clinic_number(self):
        """5桁医院番号 ``00123-45-6.pdf`` → ``00123``。"""
        self.assertEqual(extract_clinic_number("00123-45-6.pdf"), "00123")

    def test_extracts_when_separated_by_underscore(self):
        """区切りがアンダースコア ``012-03-4_別の事例.pdf`` → ``012``。"""
        self.assertEqual(extract_clinic_number("012-03-4_別の事例.pdf"), "012")

    def test_extracts_from_two_segment_cdc_report(self):
        """CDC 医院見学レポート ``001-01医院見学レポート.pdf`` → ``001``。

        3 番目のセグメントが無い 2 セグメント形式でも医院番号を抽出できる。
        """
        self.assertEqual(
            extract_clinic_number("001-01医院見学レポート.pdf"), "001"
        )

    def test_returns_empty_when_no_management_number(self):
        """先頭が管理番号でない ``実践事例.pdf`` → 空文字列。"""
        self.assertEqual(extract_clinic_number("実践事例.pdf"), "")

    def test_returns_empty_when_first_group_too_short(self):
        """先頭グループが 2 桁 ``01-01-0.pdf`` → 空文字列。"""
        self.assertEqual(extract_clinic_number("01-01-0.pdf"), "")

    def test_returns_empty_when_first_group_six_digits(self):
        """先頭グループが 6 桁 ``000001-01-0.pdf`` → 空文字列（6桁は無効）。"""
        self.assertEqual(extract_clinic_number("000001-01-0.pdf"), "")

    def test_returns_empty_for_empty_string(self):
        """空文字列 → 空文字列。"""
        self.assertEqual(extract_clinic_number(""), "")

    def test_returns_empty_for_fullwidth_hyphen(self):
        """ハイフンが全角 ``００１ー０１ー０.pdf`` → 空文字列（半角のみ対象）。"""
        self.assertEqual(extract_clinic_number("００１ー０１ー０.pdf"), "")

    def test_non_string_input_is_coerced(self):
        """非文字列入力（int 等）は str に変換される。

        int ``1234567`` は ``"1234567"`` となり、``123`` の後にハイフンが
        ないためマッチせず空文字列を返す。
        """
        self.assertEqual(extract_clinic_number(1234567), "")  # type: ignore[arg-type]

    def test_extracts_from_four_segment_name(self):
        """4 セグメントのチーム実践 ``256-04-11-0….pdf`` → ``256``。"""
        self.assertEqual(
            extract_clinic_number("256-04-11-0【B3】チーム実践_接遇改善.pdf"), "256"
        )
        self.assertEqual(
            extract_clinic_number("256-04-11-1【添付資料】補足.pdf"), "256"
        )

    def test_clinic_number_matches_management_number_prefix(self):
        """医院番号は管理番号の先頭ハイフンより前の部分と一致する。"""
        filename = "00123-45-6実践事例.pdf"
        mgmt = extract_management_number(filename)
        clinic = extract_clinic_number(filename)
        self.assertEqual(mgmt, "00123-45-6")
        self.assertEqual(clinic, "00123")
        self.assertEqual(mgmt.split("-")[0], clinic)


class TestIsAttachmentFilename(unittest.TestCase):
    """添付資料ファイル名判定のテスト。

    ファイル名に「【添付資料】」（全角の隅付き括弧込み）を含む PDF は、
    実践事例の補足資料。AI 処理せずメインと同じ出力フォルダにコピーする対象。
    """

    def test_detects_marker_at_start(self):
        """先頭にマーカーがあるファイル名 → True。"""
        self.assertTrue(
            is_attachment_filename("【添付資料】001-01-0補足.pdf")
        )

    def test_detects_marker_in_middle(self):
        """ファイル名の途中にマーカーがあっても → True。"""
        self.assertTrue(
            is_attachment_filename("001-01-0【添付資料】補足データ.pdf")
        )

    def test_detects_marker_without_extension(self):
        """拡張子なしでもマーカーを含めば → True。"""
        self.assertTrue(is_attachment_filename("【添付資料】補足"))

    def test_returns_false_for_main_practice_case(self):
        """マーカーを含まないメイン実践事例 PDF → False。"""
        self.assertFalse(
            is_attachment_filename("001-01-0実践事例タイトル.pdf")
        )

    def test_returns_false_for_empty_string(self):
        """空文字列 → False。"""
        self.assertFalse(is_attachment_filename(""))

    def test_partial_bracket_does_not_match(self):
        """隅付き括弧が欠けた「添付資料」だけでは → False（全角【】が必須）。"""
        self.assertFalse(is_attachment_filename("001-01-0添付資料.pdf"))

    def test_halfwidth_bracket_does_not_match(self):
        """半角の括弧 [添付資料] では → False（全角の【】のみ対象）。"""
        self.assertFalse(is_attachment_filename("001-01-0[添付資料].pdf"))

    def test_non_string_input_is_coerced(self):
        """非文字列入力（int 等）は str に変換される。

        int ``12345`` は ``"12345"`` となり、マーカーを含まないため False。
        """
        self.assertFalse(is_attachment_filename(12345))  # type: ignore[arg-type]


class TestEnsureFontsRetry(unittest.TestCase):
    """``ensure_fonts`` のリトライ挙動のテスト（CI のフォントダウンロード flaky 対策）。

    ``assets/*.ttf`` は .gitignore のため fresh checkout（CI）では存在せず、PDF
    テストが実ネットワークダウンロードに依存して一時障害で落ちていた。指数
    バックオフのリトライで一時失敗を吸収する。
    """

    def test_retries_then_succeeds(self):
        """途中まで失敗しても、リトライ上限内で成功すればダウンロードできる。"""
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td) / "reg.ttf"
            bold = Path(td) / "bold.ttf"
            resp_ok = MagicMock()
            resp_ok.content = b"FONTDATA"
            resp_ok.raise_for_status.return_value = None
            # 2 回失敗 → 3 回目成功
            outcomes = [ConnectionError("boom"), TimeoutError("slow"), resp_ok]

            def fake_get(url, timeout=None):
                result = outcomes.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

            with patch.object(utils_mod, "FONT_REGULAR", reg), \
                    patch.object(utils_mod, "FONT_BOLD", bold), \
                    patch("requests.get", side_effect=fake_get) as mock_get, \
                    patch("time.sleep") as mock_sleep:
                utils_mod.ensure_fonts()

            self.assertTrue(reg.exists())
            self.assertTrue(bold.exists())
            self.assertEqual(reg.read_bytes(), b"FONTDATA")
            self.assertEqual(mock_get.call_count, 3)
            # 失敗 2 回 → リトライ前 sleep が 2 回
            self.assertEqual(mock_sleep.call_count, 2)

    def test_raises_runtime_error_after_all_attempts_fail(self):
        """全試行が失敗したら RuntimeError を送出し、ファイルは作らない。"""
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td) / "reg.ttf"
            bold = Path(td) / "bold.ttf"
            with patch.object(utils_mod, "FONT_REGULAR", reg), \
                    patch.object(utils_mod, "FONT_BOLD", bold), \
                    patch("requests.get", side_effect=ConnectionError("down")) as mock_get, \
                    patch("time.sleep"):
                with self.assertRaises(RuntimeError):
                    utils_mod.ensure_fonts()
            self.assertFalse(reg.exists())
            self.assertEqual(
                mock_get.call_count, utils_mod._FONT_DOWNLOAD_MAX_ATTEMPTS
            )

    def test_no_download_when_fonts_already_present(self):
        """フォントが既に存在すれば早期 return し、ネットワークを叩かない。"""
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td) / "reg.ttf"
            bold = Path(td) / "bold.ttf"
            reg.write_bytes(b"existing")
            bold.write_bytes(b"existing")
            with patch.object(utils_mod, "FONT_REGULAR", reg), \
                    patch.object(utils_mod, "FONT_BOLD", bold), \
                    patch("requests.get") as mock_get:
                utils_mod.ensure_fonts()
            mock_get.assert_not_called()

    def test_derives_missing_weight_from_local_without_download(self):
        """片方のフォントがローカルにあれば、不足分は複製で作りネットを叩かない。

        NotoSansJP-Regular.ttf はリポジトリにコミット済み。Regular/Bold は同一
        variable font なので、Bold が無くても Regular の実体から複製して生成する
        （実行時ダウンロードを廃止し CI/本番を安定化）。
        """
        with tempfile.TemporaryDirectory() as td:
            reg = Path(td) / "reg.ttf"
            bold = Path(td) / "bold.ttf"
            reg.write_bytes(b"VARFONT")  # コミット済み Regular を模す
            # bold は存在しない → Regular から複製されるはず
            with patch.object(utils_mod, "FONT_REGULAR", reg), \
                    patch.object(utils_mod, "FONT_BOLD", bold), \
                    patch("requests.get") as mock_get:
                utils_mod.ensure_fonts()
            self.assertTrue(bold.exists())
            self.assertEqual(bold.read_bytes(), b"VARFONT")  # Regular と同一実体
            mock_get.assert_not_called()  # ネットワーク不要


class TestMaskName(unittest.TestCase):
    """``mask_name``: 氏名・医院名のログ用マスク（Phase 23 PR-5）。

    ログは 30 日保持の GHA アーティファクトに残るため、個人を特定できる
    氏名（および医院名）を平文で出さない。先頭 1 文字は運用者の突合手がかり
    として残す（mask_email と同じ思想）。
    """

    def test_typical_japanese_name(self):
        self.assertEqual(mask_name("田中太郎"), "田＊＊＊")

    def test_clinic_name(self):
        self.assertEqual(mask_name("山田歯科医院"), "山＊＊＊＊＊")

    def test_single_char_name_still_masked(self):
        # 1 文字でも必ず ＊ を付ける（完全平文を残さない）
        self.assertEqual(mask_name("田"), "田＊")

    def test_empty_returns_placeholder(self):
        self.assertEqual(mask_name(""), "＊")

    def test_ascii_name(self):
        self.assertEqual(mask_name("Taro"), "T＊＊＊")


class TestIsTeamFilename(unittest.TestCase):
    """``is_team_filename``: チーム事例（全員配布対象）の判定（Phase 24）。"""

    def test_team_practice_marker(self):
        self.assertTrue(
            is_team_filename("001-01-0【α】チーム実践_接遇改善.pdf")
        )

    def test_team_mtg_marker(self):
        self.assertTrue(
            is_team_filename("012-03-4【β】チームMTG_月次振り返り.pdf")
        )

    def test_normal_case_is_false(self):
        self.assertFalse(is_team_filename("001-01-0実践事例タイトル.pdf"))

    def test_similar_words_without_underscore_are_false(self):
        # 「チーム」を含むだけ（マーカー末尾の _ が無い）は対象外
        self.assertFalse(is_team_filename("001-01-0チームワーク向上事例.pdf"))
        self.assertFalse(is_team_filename("001-01-0チームMTGまとめ.pdf"))

    def test_non_string_input(self):
        self.assertFalse(is_team_filename(None))

    def test_production_variant_with_space_before_underscore(self):
        # 本番 11/6 の実ファイル名の形（「チームMTG _」）。従来は完全一致で
        # 判定していたためチーム事例と認識されず、全員配布が漏れていた。
        self.assertTrue(
            is_team_filename("256-04-11-0【B3】チームMTG _定例ミーティング_医院.pdf")
        )
        self.assertTrue(is_team_filename("256-04-11-0【B3】チーム実践 _タイトル.pdf"))

    def test_full_width_variants(self):
        self.assertTrue(is_team_filename("256-04-11-0【B3】チームＭＴＧ＿タイトル.pdf"))
        self.assertTrue(is_team_filename("256-04-11-0【B3】チーム 実践＿タイトル.pdf"))

    def test_space_variant_without_underscore_is_false(self):
        self.assertFalse(is_team_filename("001-01-0チームMTG まとめ.pdf"))


class TestSuggestSimilarNames(unittest.TestCase):
    """``suggest_similar_names``: 「もしかして」候補（表示専用）。"""

    # 本番の DRIVE_INPUT_ROOT 直下と同じ形のフォルダ名
    FOLDERS = sorted([
        "2026-18CDCSS",
        "2026スーパースタッフ育成塾",
        "2026新人スタッフ育成塾第1回",
        "2026新人スタッフ育成塾第2回",
        "2026新人スタッフ育成塾第3回",
        "テスト新人育成塾",
        "経営塾ベーシック",
        "経営塾ベーシック_再実行",
    ])

    def test_calibration_cases_rank_intended_folder_first(self):
        cases = {
            "2026新人育成塾第2回": "2026新人スタッフ育成塾第2回",
            "経営塾ベーシック再実行": "経営塾ベーシック_再実行",
            "スーパースタッフ育成塾": "2026スーパースタッフ育成塾",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                result = suggest_similar_names(query, self.FOLDERS)
                self.assertTrue(result, f"no suggestion for {query}")
                self.assertEqual(result[0], expected)

    def test_limit_and_order_by_similarity(self):
        result = suggest_similar_names("2026新人育成塾第2回", self.FOLDERS, limit=2)
        self.assertEqual(
            result, ["2026新人スタッフ育成塾第2回", "2026新人スタッフ育成塾第1回"],
        )

    def test_width_and_spaces_are_ignored(self):
        self.assertEqual(
            suggest_similar_names("経営塾 ベーシック＿再実行", self.FOLDERS)[0],
            "経営塾ベーシック_再実行",
        )

    def test_unrelated_or_empty_query_gives_nothing(self):
        self.assertEqual(suggest_similar_names("", self.FOLDERS), [])
        self.assertEqual(suggest_similar_names("   ", self.FOLDERS), [])
        self.assertEqual(
            suggest_similar_names(
                "https://docs.google.com/forms/d/e/abc/viewform", self.FOLDERS,
            ),
            [],
        )

    def test_containment_counts_even_when_ratio_is_low(self):
        """短い入力でも、候補に含まれていれば候補にする（どちら向きの包含でも）。"""
        self.assertEqual(
            suggest_similar_names("新人", ["2026新人スタッフ育成塾第1回", "経営塾"]),
            ["2026新人スタッフ育成塾第1回"],
        )
        self.assertEqual(
            suggest_similar_names("2026新人スタッフ育成塾第1回_追加分", ["新人スタッフ育成塾"]),
            ["新人スタッフ育成塾"],
        )


class TestSetupLoggingSilencesPdfminer(unittest.TestCase):
    """``setup_logging``: pdfminer の WARNING（``Could not get FontBBox …``。本番で
    1 実行約 9,000 行）は出さず、ERROR 以上は残す。"""

    def test_pdfminer_warnings_suppressed_errors_kept(self):
        pdfminer_logger = logging.getLogger("pdfminer")
        self.addCleanup(pdfminer_logger.setLevel, pdfminer_logger.level)
        pdfminer_logger.setLevel(logging.NOTSET)

        utils_mod.setup_logging()

        # FontBBox の警告を出すロガー（pdfminer.pdffont）は親の設定を継ぐ
        font_logger = logging.getLogger("pdfminer.pdffont")
        self.assertFalse(font_logger.isEnabledFor(logging.WARNING))
        self.assertTrue(font_logger.isEnabledFor(logging.ERROR))


if __name__ == "__main__":
    unittest.main()
