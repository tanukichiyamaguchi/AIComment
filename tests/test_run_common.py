"""src/run_common.py: 共通後段処理の単体テスト（Phase 22 追加分）。

対象:
    - ``_chunk_paths_by_size`` / ``_create_draft_with_size_guard``:
      Gmail 25MB/メッセージ上限の添付分割
    - ``InputMains`` / ``resolve_attachment_case`` / ``log_attachment_pending``:
      添付資料（X-k）をメイン（X-0）の出力先へ振り分ける / 添付保留の通知
    - ``resolve_processed_keys``: 修正前の形式の行を考慮した処理済み判定
    - ``passthrough_attachment``: G 列（元ファイル名）と認証エラーの扱い
    - ``resolve_person_name``: 個人フォルダ名（チーム事例はマスターの報告者）
    - ``collect_draft_item`` / ``create_grouped_drafts``: Gmail 下書き OFF なら
      宛先を引かない
"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from google.auth.exceptions import RefreshError

from src import run_common, sheets_client
from src.run_common import AttachmentPending, InputMains, PreFixRowTrust
from src.sheets_client import MasterRecord, RecordedMains

_logger = logging.getLogger("jissen_comment")

TRUSTED = PreFixRowTrust.TRUSTED
SHARED = PreFixRowTrust.MAIN_SHARES_NUMBER
ABSENT = PreFixRowTrust.MAIN_NOT_IN_INPUT


def _write_file(directory: Path, name: str, size: int) -> Path:
    path = directory / name
    path.write_bytes(b"x" * size)
    return path


class TestChunkPathsBySize(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_all_fit_single_chunk(self):
        paths = [_write_file(self.dir, f"{i}.pdf", 100) for i in range(3)]
        chunks, oversized = run_common._chunk_paths_by_size(paths, 1000, _logger)
        self.assertEqual(chunks, [paths])
        self.assertEqual(oversized, [])

    def test_splits_when_total_exceeds_limit(self):
        paths = [_write_file(self.dir, f"{i}.pdf", 400) for i in range(3)]
        chunks, oversized = run_common._chunk_paths_by_size(paths, 1000, _logger)
        # 400+400 = 800 ≤ 1000、+400 で超過 → [2, 1]
        self.assertEqual([len(c) for c in chunks], [2, 1])
        self.assertEqual(oversized, [])
        # 順序保存
        self.assertEqual([p for c in chunks for p in c], paths)

    def test_single_oversized_file_excluded(self):
        big = _write_file(self.dir, "big.pdf", 2000)
        small = _write_file(self.dir, "small.pdf", 100)
        chunks, oversized = run_common._chunk_paths_by_size(
            [big, small], 1000, _logger,
        )
        self.assertEqual(chunks, [[small]])
        self.assertEqual(oversized, [big])

    def test_missing_file_counted_as_zero(self):
        """stat 不能ファイル（テストのダミーパス等）はサイズ 0 として含める。"""
        missing = self.dir / "no_such.pdf"
        chunks, oversized = run_common._chunk_paths_by_size(
            [missing], 1000, _logger,
        )
        self.assertEqual(chunks, [[missing]])
        self.assertEqual(oversized, [])


class TestCreateDraftWithSizeGuard(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_within_limit_creates_single_draft(self):
        gmail = MagicMock()
        paths = [_write_file(self.dir, "a.pdf", 100)]
        run_common._create_draft_with_size_guard(
            gmail, to_email="a@example.com", person_name="田中太郎",
            pdf_paths=paths, logger=_logger,
        )
        gmail.create_draft.assert_called_once()
        self.assertEqual(gmail.create_draft.call_args.kwargs["pdf_paths"], paths)

    def test_over_limit_splits_into_multiple_drafts(self):
        gmail = MagicMock()
        paths = [_write_file(self.dir, f"{i}.pdf", 400) for i in range(3)]
        with patch.object(
            run_common, "_GMAIL_ATTACH_TOTAL_LIMIT_BYTES", 1000,
        ):
            with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
                run_common._create_draft_with_size_guard(
                    gmail, to_email="a@example.com", person_name="田中太郎",
                    pdf_paths=paths, logger=_logger,
                )
        self.assertEqual(gmail.create_draft.call_count, 2)
        self.assertIn("分割", "\n".join(log_ctx.output))

    def test_oversized_single_file_dropped_with_error_log(self):
        """単独で上限超過の PDF は添付から除外され、他は 1 通で作成される。"""
        gmail = MagicMock()
        big = _write_file(self.dir, "big.pdf", 5000)
        small = _write_file(self.dir, "small.pdf", 100)
        with patch.object(
            run_common, "_GMAIL_ATTACH_TOTAL_LIMIT_BYTES", 1000,
        ):
            with self.assertLogs("jissen_comment", level="ERROR") as log_ctx:
                run_common._create_draft_with_size_guard(
                    gmail, to_email="a@example.com", person_name="田中太郎",
                    pdf_paths=[big, small], logger=_logger,
                )
        gmail.create_draft.assert_called_once()
        self.assertEqual(
            gmail.create_draft.call_args.kwargs["pdf_paths"], [small],
        )
        self.assertIn("big.pdf", "\n".join(log_ctx.output))

    def test_all_oversized_creates_no_draft_but_logs_error(self):
        gmail = MagicMock()
        big = _write_file(self.dir, "big.pdf", 5000)
        with patch.object(
            run_common, "_GMAIL_ATTACH_TOTAL_LIMIT_BYTES", 1000,
        ):
            with self.assertLogs("jissen_comment", level="ERROR"):
                run_common._create_draft_with_size_guard(
                    gmail, to_email="a@example.com", person_name="田中太郎",
                    pdf_paths=[big], logger=_logger,
                )
        gmail.create_draft.assert_not_called()


def _recorded(
    exact: dict[str, tuple[str, str]] | None = None,
    legacy: dict[str, tuple[str, str] | None] | None = None,
) -> RecordedMains:
    return RecordedMains(exact=exact or {}, legacy=legacy or {})


class TestInputMains(unittest.TestCase):
    """入力フォルダのメイン一覧から、修正前の行を信用してよいか（PreFixRowTrust）を決める。"""

    def test_trusted_when_main_is_the_only_one_with_its_short_number(self):
        mains = InputMains([
            "256-16-0【B4】実践_事例.pdf",
            "256-15-01【B4】宿題.pdf",
            "256-04-11-0【チーム】実践.pdf",
            "256-04-03【B3】読書_感想.pdf",
        ])
        for code in ("256-16-1", "256-16-2", "256-04-11-1"):
            with self.subTest(code=code):
                self.assertIs(mains.pre_fix_row_trust(code), TRUSTED)

    def test_main_not_in_input(self):
        """run 139 の 260-01-1: 入力に 260-01-0 は無く、同じ短い番号の宿題だけがある。"""
        mains = InputMains([
            "260-01-01【B4】宿題.pdf", "260-01-04-0【チーム】実践.pdf", "260-01-07【B4】宿題.pdf",
        ])
        self.assertIs(mains.pre_fix_row_trust("260-01-1"), ABSENT)

    def test_main_shares_short_number_with_another_main(self):
        cases = {
            # メイン 145-01-0 と宿題 145-01-07 はどちらも 145-01-0
            "145-01-1": ["145-01-0【B4】実践.pdf", "145-01-07【B4】宿題.pdf"],
            # チーム実践 256-04-11-0 と宿題 256-04-12 はどちらも 256-04-1
            "256-04-11-1": ["256-04-11-0【チーム】実践.pdf", "256-04-12【B3】宿題.pdf"],
            # チーム実践 110-01-04-0 と宿題 110-01-01 はどちらも 110-01-0
            "110-01-04-1": ["110-01-04-0【チーム】実践.pdf", "110-01-01【B4】宿題.pdf"],
            # 同じ管理番号のファイルが 2 つ（どちらの行か決められない）
            "256-16-1": ["256-16-0【B4】実践.pdf", "256-16-0【B4】実践_再提出.pdf"],
        }
        for code, names in cases.items():
            with self.subTest(code=code):
                self.assertIs(InputMains(names).pre_fix_row_trust(code), SHARED)


class TestResolveAttachmentCase(unittest.TestCase):
    """添付資料（X-k）の出力先をメイン（X-0）から解決する。"""

    def _sheets(self, master_clinic_name: str = "") -> MagicMock:
        sheets = MagicMock()
        sheets.lookup_clinic_name.return_value = master_clinic_name
        return sheets

    def _resolve(self, case_map, recorded, code, *, trust, sheets=None,
                 master_records=None):
        return run_common.resolve_attachment_case(
            sheets or self._sheets(), master_records or [], case_map, recorded, code,
            pre_fix_row_trust=trust,
        )

    def test_attachment_routes_to_its_x0_main_in_this_run(self):
        """``256-16-2`` は今回処理したメイン ``256-16-0`` の出力先へ。"""
        case_map = {"256-16-0": ("256", "AI抽出歯科", "甲 太郎")}
        for code in ("256-16-1", "256-16-2", "256-16-5"):
            with self.subTest(code=code):
                self.assertEqual(
                    self._resolve(case_map, _recorded(), code, trust=TRUSTED),
                    ("256", "AI抽出歯科", "甲 太郎", False),
                )

    def test_four_segment_attachment_beats_sibling_mains(self):
        """``256-04-11-1`` は ``256-04-11-0`` へ（同じ ``256-04`` の宿題メインではない）。"""
        case_map = {
            "256-04-01": ("256", "A歯科", "乙 花子"),
            "256-04-03": ("256", "A歯科", "乙 花子"),
            "256-04-11-0": ("256", "A歯科", "丙 次郎"),
        }
        self.assertEqual(
            self._resolve(case_map, _recorded(), "256-04-11-1", trust=TRUSTED),
            ("256", "A歯科", "丙 次郎", False),
        )

    def test_history_main_via_output_sheet(self):
        """メインが過去の実行で処理済みなら出力一覧の記録から解決（医院番号は X-0 から）。

        修正後の行（メイン自身の行）は、メインが入力フォルダに無くても使う。
        """
        recorded = _recorded(exact={"39242-01-0": ("記録歯科", "丁 三郎")})
        self.assertEqual(
            self._resolve({}, recorded, "39242-01-1", trust=ABSENT),
            ("39242", "記録歯科", "丁 三郎", False),
        )

    def test_this_run_main_takes_precedence_over_history(self):
        case_map = {"256-16-0": ("256", "今回歯科", "甲 太郎")}
        recorded = _recorded(
            exact={"256-16-0": ("過去歯科", "甲 太郎")},
            legacy={"256-16-0": ("修正前歯科", "甲 太郎")},
        )
        resolved = self._resolve(case_map, recorded, "256-16-1", trust=TRUSTED)
        self.assertEqual(resolved, ("256", "今回歯科", "甲 太郎", False))

    def test_exact_row_wins_over_pre_fix_rows(self):
        """修正後の行（メイン自身の行）は、同じ番号の修正前の行より優先（信用度・食い違いを問わない）。"""
        recorded = _recorded(
            exact={"256-16-0": ("記録歯科", "甲 太郎")},
            legacy={"256-16-0": None},
        )
        for trust in PreFixRowTrust:
            with self.subTest(trust=trust):
                self.assertEqual(
                    self._resolve({}, recorded, "256-16-1", trust=trust),
                    ("256", "記録歯科", "甲 太郎", False),
                )

    def test_not_found_when_main_unknown(self):
        """X-0 がこの実行にも出力一覧にも無ければ NOT_FOUND（添付保留）。

        同じ医院・同じ ``256-15`` の別番号のメインがあっても推定しない。
        """
        case_map = {"256-15-01": ("256", "A歯科", "乙 花子")}
        recorded = _recorded(exact={"256-14-0": ("A歯科", "乙 花子")})
        for trust in PreFixRowTrust:
            with self.subTest(trust=trust):
                self.assertIs(
                    self._resolve(case_map, recorded, "256-15-1", trust=trust),
                    AttachmentPending.NOT_FOUND,
                )

    def test_pre_fix_row_of_another_file_is_not_used_without_main(self):
        """run 139 の 260-01-1: 入力に 260-01-0 が無い → 宿題 260-01-01 の行（A=260-01-0）へは送らない。"""
        recorded = _recorded(legacy={"260-01-0": ("A歯科", "宿題の人")})
        self.assertIs(
            self._resolve({}, recorded, "260-01-1", trust=ABSENT),
            AttachmentPending.NOT_FOUND,
        )

    def test_pre_fix_row_used_when_main_is_unique_and_rows_agree(self):
        """メインが入力フォルダにあり、同じ短い番号のメインが他に無く、行どうしが一致 → その出力先へ。"""
        recorded = _recorded(legacy={"256-16-0": ("記録歯科", "甲 太郎")})
        trust = InputMains(
            ["256-16-0【B4】実践.pdf", "256-16-11-0【チーム】実践.pdf", "256-15-01【B4】宿題.pdf"],
        ).pre_fix_row_trust("256-16-1")
        self.assertIs(trust, TRUSTED)
        self.assertEqual(
            self._resolve({}, recorded, "256-16-1", trust=trust),
            ("256", "記録歯科", "甲 太郎", False),
        )

    def test_sibling_row_is_not_used_when_main_shares_its_short_number(self):
        """宿題 145-01-07 が修正前に A=145-01-0 で記録され、メイン 145-01-0 は未記録。

        行は 1 つで食い違いも無いが、入力フォルダに 145-01-0 と 145-01-07 がある
        ため、その行がメイン自身の行だと言えない → AMBIGUOUS（宿題の人へは送らない）。
        """
        recorded = _recorded(legacy={"145-01-0": ("A歯科", "宿題の人")})
        trust = InputMains(
            ["145-01-0【B4】実践.pdf", "145-01-07【B4】宿題.pdf"],
        ).pre_fix_row_trust("145-01-1")
        self.assertIs(trust, SHARED)
        self.assertIs(
            self._resolve({}, recorded, "145-01-1", trust=trust),
            AttachmentPending.AMBIGUOUS,
        )

    def test_team_main_sharing_short_number_with_homework_is_ambiguous(self):
        """チーム実践 256-04-11-0 と宿題 256-04-12 はどちらも 256-04-1 → AMBIGUOUS。"""
        recorded = _recorded(legacy={"256-04-1": ("B歯科", "乙 花子")})
        trust = InputMains(
            ["256-04-11-0【チーム】実践.pdf", "256-04-12【B3】宿題.pdf"],
        ).pre_fix_row_trust("256-04-11-1")
        self.assertIs(trust, SHARED)
        self.assertIs(
            self._resolve({}, recorded, "256-04-11-1", trust=trust),
            AttachmentPending.AMBIGUOUS,
        )

    def test_ambiguous_when_pre_fix_rows_disagree(self):
        """メインが入力フォルダにあっても、修正前の行どうしが食い違えば AMBIGUOUS。"""
        recorded = _recorded(legacy={"145-01-0": None})
        for trust in (TRUSTED, SHARED):
            with self.subTest(trust=trust):
                self.assertIs(
                    self._resolve({}, recorded, "145-01-1", trust=trust),
                    AttachmentPending.AMBIGUOUS,
                )
        # メインが入力に無ければ、食い違いを見る前に NOT_FOUND
        self.assertIs(
            self._resolve({}, recorded, "145-01-1", trust=ABSENT),
            AttachmentPending.NOT_FOUND,
        )

    def test_team_attachment_uses_truncated_key_of_its_main(self):
        """チーム実践 256-04-11-0 は修正前に A=256-04-1 で記録 → 256-04-11-1 はその行へ。"""
        recorded = _recorded(legacy={
            "256-04-1": ("B歯科", "乙 花子"),
            "256-04-0": ("C歯科", "宿題の人"),
        })
        self.assertEqual(
            self._resolve({}, recorded, "256-04-11-1", trust=TRUSTED),
            ("256", "B歯科", "乙 花子", False),
        )
        self.assertIs(
            self._resolve({}, _recorded(legacy={"256-04-1": None}), "256-04-11-1",
                          trust=TRUSTED),
            AttachmentPending.AMBIGUOUS,
        )

    def test_master_clinic_name_is_authoritative(self):
        """医院名はマスターの標準表記を優先し、そのときだけ authoritative=True。"""
        master_records = [MagicMock()]
        sheets = self._sheets(master_clinic_name="マスター歯科")
        for recorded in (
            _recorded(exact={"256-16-0": ("AI歯科", "甲 太郎")}),
            _recorded(legacy={"256-16-0": ("AI歯科", "甲 太郎")}),
        ):
            with self.subTest(recorded=recorded):
                resolved = self._resolve(
                    {}, recorded, "256-16-1", trust=TRUSTED,
                    sheets=sheets, master_records=master_records,
                )
                self.assertEqual(resolved, ("256", "マスター歯科", "甲 太郎", True))
        sheets.lookup_clinic_name.assert_called_with(master_records, "256")

    def test_recorded_name_is_not_authoritative(self):
        """マスター未登録なら記録 / 今回の医院名で、authoritative=False（AI 名へ改名しない）。"""
        resolved = self._resolve(
            {"256-16-0": ("256", "AI歯科", "甲 太郎")}, _recorded(), "256-16-1",
            trust=TRUSTED,
        )
        self.assertEqual(resolved, ("256", "AI歯科", "甲 太郎", False))


class TestLogAttachmentPending(unittest.TestCase):
    """添付保留の WARNING（両モード共通の文言、メイン X-0 を示す）。"""

    def _message(self, reason: AttachmentPending) -> str:
        with self.assertLogs("jissen_comment", level="WARNING") as logs:
            run_common.log_attachment_pending(
                _logger, "256-04-11-1", "256-04-11-1【添付資料】補足.pdf", "新人育成塾",
                reason,
            )
        self.assertEqual(len(logs.records), 1)
        return logs.records[0].getMessage()

    def test_not_found_names_x0_main_and_sheet(self):
        self.assertEqual(
            self._message(AttachmentPending.NOT_FOUND),
            "添付資料を保留（エラーではありません）: 対応するメイン実践事例"
            "（管理番号 256-04-11-0）が出力一覧「新人育成塾」にまだありません。"
            "メインを同じ入力フォルダに入れて再実行すると自動でコピーされます: "
            "256-04-11-1【添付資料】補足.pdf",
        )

    def test_ambiguous_asks_for_manual_copy_or_reprocessing(self):
        self.assertEqual(
            self._message(AttachmentPending.AMBIGUOUS),
            "添付資料を保留（エラーではありません）: メイン実践事例（管理番号 256-04-11-0）は"
            "出力一覧「新人育成塾」の修正前の形式の行（管理番号 256-04-1）で処理済み扱いに"
            "なっていて、出力先の個人フォルダを 1 つに決められません。正しい個人フォルダへ手動で"
            "コピーするか、README「増分処理（重複検知）」の手順でメインを再処理すると"
            "自動でコピーされます: 256-04-11-1【添付資料】補足.pdf",
        )


class TestResolveProcessedKeys(unittest.TestCase):
    """``resolve_processed_keys``: 完全一致 + 修正前の形式の行への互換。"""

    def _sheets(self, processed: set[str], legacy: set[str]) -> MagicMock:
        sheets = MagicMock()
        sheets.get_processed_management_numbers.return_value = set(processed)
        sheets.get_legacy_management_numbers.return_value = set(legacy)
        return sheets

    def test_new_row_does_not_hide_sibling_homework(self):
        """新形式の ``256-04-03`` の行は ``256-04-08`` を隠さない。"""
        sheets = self._sheets({"256-04-03"}, set())
        result = run_common.resolve_processed_keys(
            sheets, "出力一覧",
            ["256-04-03【B3】読書_感想.pdf", "256-04-08【B3】読書_感想.pdf"], _logger,
        )
        self.assertIn("256-04-03", result)
        self.assertNotIn("256-04-08", result)
        sheets.get_processed_management_numbers.assert_called_once_with(
            sheet_name="出力一覧",
        )
        sheets.get_legacy_management_numbers.assert_called_once_with(
            sheet_name="出力一覧",
        )

    def test_new_exact_row_does_not_hide_longer_code(self):
        """新形式の ``234-02-0`` の行は、後から来た ``234-02-02`` を隠さない。"""
        sheets = self._sheets({"234-02-0"}, set())
        with self.assertNoLogs("jissen_comment", level="WARNING"):
            result = run_common.resolve_processed_keys(
                sheets, "出力一覧", ["234-02-02【B3】読書_感想.pdf"], _logger,
            )
        self.assertNotIn("234-02-02", result)

    def test_legacy_row_hides_files_recorded_under_truncated_key(self):
        """修正前の行（A=256-04-0, G 空）は、旧ルールで 256-04-0 になるファイルを処理済みにする。

        修正前のコードは 256-04-03 と 256-04-08 の両方を 256-04-0 と判定していた
        ので、どちらも処理済み（修正前と同じ判定）。旧管理番号が管理番号と同じ
        ファイル（256-16-0 / 256-17-0）は完全一致で判定する。
        """
        sheets = self._sheets({"256-04-0", "256-16-0"}, {"256-04-0"})
        names = [
            "256-04-03【B3】読書_感想.pdf",
            "256-04-08【B3】読書_感想.pdf",
            "256-16-0【B3】実践事例_取り組み.pdf",
            "256-17-0【B3】実践事例_取り組み.pdf",
            "256-05-03【B3】読書_感想.pdf",
        ]
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            result = run_common.resolve_processed_keys(
                sheets, "出力一覧", names, _logger,
            )
        self.assertTrue({"256-04-03", "256-04-08", "256-16-0"} <= result)
        self.assertNotIn("256-17-0", result)
        self.assertNotIn("256-05-03", result)
        infos = [r for r in logs.records if r.levelname == "INFO"]
        warnings = [r for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(infos), 2)
        self.assertIn("256-04-03【B3】読書_感想.pdf", infos[0].getMessage())
        self.assertEqual(len(warnings), 1)
        self.assertIn("2件", warnings[0].getMessage())
        self.assertIn("出力一覧", warnings[0].getMessage())

    def test_four_segment_team_file_matches_legacy_row(self):
        """修正前は ``256-04-11-0`` を ``256-04-1`` と記録していた → 処理済み扱い。"""
        sheets = self._sheets({"256-04-1"}, {"256-04-1"})
        result = run_common.resolve_processed_keys(
            sheets, "出力一覧", ["256-04-11-0【B3】チーム実践_接遇改善.pdf"], _logger,
        )
        self.assertIn("256-04-11-0", result)


class TestPassthroughAttachment(unittest.TestCase):
    """``passthrough_attachment``: 記録内容と認証エラーの扱い。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _call(self, drive: MagicMock, sheets: MagicMock, stats: dict) -> None:
        run_common.passthrough_attachment(
            drive_module=drive, sheets_module=sheets, logger=_logger, stats=stats,
            collect_draft=MagicMock(), file_id="fid_att",
            file_name="256-16-1【添付資料】補足.pdf", mgmt_num="256-16-1",
            clinic_number="256", clinic_name="A歯科", person_name="甲 太郎",
            output_folder_id="out", output_sheet_name="出力一覧",
            session_outputs_dir=self.dir,
        )

    def test_records_own_code_and_source_file_name(self):
        drive = MagicMock()
        drive.download_pdf.return_value = b"%PDF"
        drive.upload_pdf_to_clinic_person.return_value = {"webViewLink": "url"}
        sheets = MagicMock()
        stats = {"success": 0, "error": 0}

        self._call(drive, sheets, stats)

        kwargs = sheets.append_output_record.call_args.kwargs
        self.assertEqual(kwargs["management_number"], "256-16-1")
        self.assertEqual(kwargs["sample_name"], "【添付資料】256-16-1【添付資料】補足.pdf")
        self.assertEqual(kwargs["source_file_name"], "256-16-1【添付資料】補足.pdf")
        self.assertEqual(stats, {"success": 1, "error": 0})

    def test_google_auth_error_is_raised_not_counted(self):
        """認証切れ（RefreshError）は 1 件ずつのエラーにせず送出する（P-024）。"""
        drive = MagicMock()
        drive.download_pdf.side_effect = RefreshError("invalid_grant")
        stats = {"success": 0, "error": 0}

        with self.assertRaises(RefreshError):
            self._call(drive, MagicMock(), stats)
        self.assertEqual(stats, {"success": 0, "error": 0})

    def test_other_errors_are_counted_per_item(self):
        drive = MagicMock()
        drive.download_pdf.side_effect = RuntimeError("boom")
        stats = {"success": 0, "error": 0}

        with self.assertLogs("jissen_comment", level="ERROR"):
            self._call(drive, MagicMock(), stats)
        self.assertEqual(stats, {"success": 0, "error": 1})


class TestDistributeTeamCopies(unittest.TestCase):
    """``distribute_team_copies``: チーム全員のフォルダへの配布（Phase 24）。"""

    def _rec(self, mgmt, clinic="山田歯科", person="田中太郎", team="A班"):
        return MasterRecord(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="", email="", team=team,
        )

    def _sheets_with(self, records, reporter):
        sheets = MagicMock()
        sheets.lookup_participant_by_management_number.return_value = reporter
        sheets.find_team_members.side_effect = (
            lambda recs, team: [r for r in records if r.team == team]
        )
        return sheets

    def test_distributes_to_all_members_except_reporter(self):
        reporter = self._rec("001-01", person="田中太郎")
        records = [
            reporter,
            self._rec("002-01", clinic="佐藤歯科", person="佐藤花子"),
            self._rec("003-01", clinic="鈴木歯科", person="鈴木一郎"),
        ]
        drive = MagicMock()
        sheets = self._sheets_with(records, reporter)

        drive.upload_pdf_to_clinic_person.return_value = {
            "webViewLink": "https://drive.example/x",
            "clinic_folder_id": "folder_x",
        }

        result = run_common.distribute_team_copies(
            drive, sheets, _logger,
            master_records=records,
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チーム実践_接遇.pdf",
            output_folder_id="root_x",
        )

        self.assertEqual(len(result), 2)
        self.assertEqual(
            {m["person_name"] for m in result}, {"佐藤花子", "鈴木一郎"},
        )
        self.assertTrue(
            all(m["drive_url"] == "https://drive.example/x" for m in result)
        )
        # 医院フォルダURLシート記録用に、メンバーの医院番号と配布先の
        # 医院フォルダ ID も返す（Phase 27）
        self.assertEqual(
            {m["clinic_number"] for m in result}, {"002", "003"},
        )
        self.assertTrue(
            all(m["clinic_folder_id"] == "folder_x" for m in result)
        )
        self.assertEqual(drive.upload_pdf_to_clinic_person.call_count, 2)
        kwargs_list = [
            c.kwargs for c in drive.upload_pdf_to_clinic_person.call_args_list
        ]
        self.assertEqual(
            {k["person_name"] for k in kwargs_list}, {"佐藤花子", "鈴木一郎"},
        )
        # マスター由来の確定名なのでフォルダ名同期を許可
        self.assertTrue(all(k["clinic_name_authoritative"] for k in kwargs_list))
        # 全員に同じファイル名で配布
        self.assertTrue(
            all(k["file_name"] == "チーム実践_接遇.pdf" for k in kwargs_list)
        )

    def test_reporter_not_in_master_falls_back_with_warning(self):
        drive = MagicMock()
        sheets = MagicMock()
        sheets.lookup_participant_by_management_number.return_value = None

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            result = run_common.distribute_team_copies(
                drive, sheets, _logger,
                master_records=[],
                reporter_mgmt_num="999-99-9",
                file_path=Path("/tmp/out.pdf"),
                file_name="チームMTG_議事.pdf",
                output_folder_id="root_x",
            )

        self.assertEqual(result, [])
        drive.upload_pdf_to_clinic_person.assert_not_called()
        self.assertIn("配布先を解決できません", "\n".join(log_ctx.output))

    def test_reporter_with_empty_team_falls_back(self):
        reporter = self._rec("001-01", team="")
        drive = MagicMock()
        sheets = MagicMock()
        sheets.lookup_participant_by_management_number.return_value = reporter

        result = run_common.distribute_team_copies(
            drive, sheets, _logger,
            master_records=[reporter],
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チーム実践_x.pdf",
            output_folder_id="root_x",
        )

        self.assertEqual(result, [])
        drive.upload_pdf_to_clinic_person.assert_not_called()

    def test_member_upload_failure_propagates(self):
        """メンバーへの配布失敗は raise（fail-soft にしない、P-031 契約）。"""
        reporter = self._rec("001-01")
        records = [reporter, self._rec("002-01", person="佐藤花子")]
        drive = MagicMock()
        drive.upload_pdf_to_clinic_person.side_effect = OSError("drive down")
        sheets = self._sheets_with(records, reporter)

        with self.assertRaises(OSError):
            run_common.distribute_team_copies(
                drive, sheets, _logger,
                master_records=records,
                reporter_mgmt_num="001-01-0",
                file_path=Path("/tmp/out.pdf"),
                file_name="チーム実践_x.pdf",
                output_folder_id="root_x",
            )

    def test_member_dicts_carry_clinic_folder_fields(self):
        """戻り値の各メンバー辞書は医院フォルダURLシート記録に必要な
        ``clinic_number`` / ``clinic_folder_id`` を持つ（Phase 27 契約）。"""
        reporter = self._rec("001-01")
        records = [reporter, self._rec("002-01", clinic="佐藤歯科", person="佐藤花子")]
        drive = MagicMock()
        sheets = self._sheets_with(records, reporter)
        drive.upload_pdf_to_clinic_person.return_value = {
            "webViewLink": "https://drive.example/y",
            "clinic_folder_id": "member_clinic_folder",
        }

        result = run_common.distribute_team_copies(
            drive, sheets, _logger,
            master_records=records,
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チームMTG_y.pdf",
            output_folder_id="root_x",
        )

        self.assertEqual(
            result,
            [{
                "clinic_number": "002",
                "clinic_name": "佐藤歯科",
                "person_name": "佐藤花子",
                "drive_url": "https://drive.example/y",
                "clinic_folder_id": "member_clinic_folder",
            }],
        )

    def test_member_without_clinic_name_skipped_with_warning(self):
        reporter = self._rec("001-01")
        records = [reporter, self._rec("002-01", clinic="", person="医院名なし")]
        drive = MagicMock()
        sheets = self._sheets_with(records, reporter)

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            result = run_common.distribute_team_copies(
                drive, sheets, _logger,
                master_records=records,
                reporter_mgmt_num="001-01-0",
                file_path=Path("/tmp/out.pdf"),
                file_name="チーム実践_x.pdf",
                output_folder_id="root_x",
            )

        self.assertEqual(result, [])
        self.assertIn("医院名が空", "\n".join(log_ctx.output))


class TestDistributeToTeamFolder(unittest.TestCase):
    """``distribute_to_team_folder``: チーム別フォルダへの 1 部保存（Phase 28）。"""

    def _rec(self, mgmt, clinic="山田歯科", person="田中太郎", team="大阪4班"):
        return MasterRecord(
            management_number=mgmt, clinic_name=clinic,
            participant_name=person, venue="", email="", team=team,
        )

    def _sheets_with_reporter(self, reporter):
        sheets = MagicMock()
        sheets.lookup_participant_by_management_number.return_value = reporter
        return sheets

    def test_uploads_into_team_folder_under_team_parent(self):
        """出力ルート/チーム別/<チーム名>/ に同名で 1 部アップロードする。"""
        reporter = self._rec("001-01")
        sheets = self._sheets_with_reporter(reporter)
        drive = MagicMock()
        drive.find_or_create_folder.side_effect = ["parent_id", "team_folder_id"]
        drive.upload_pdf.return_value = {
            "id": "file_x", "webViewLink": "https://drive.example/team_copy",
        }

        result = run_common.distribute_to_team_folder(
            drive, sheets, _logger,
            master_records=[reporter],
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チームMTG_月次.pdf",
            output_folder_id="root_x",
        )

        # チーム別（親）→ チーム名（子）の順に find_or_create
        self.assertEqual(
            drive.find_or_create_folder.call_args_list[0].args,
            ("チーム別", "root_x"),
        )
        self.assertEqual(
            drive.find_or_create_folder.call_args_list[1].args,
            ("大阪4班", "parent_id"),
        )
        upload_kwargs = drive.upload_pdf.call_args.kwargs
        self.assertEqual(upload_kwargs["folder_id"], "team_folder_id")
        self.assertEqual(upload_kwargs["file_name"], "チームMTG_月次.pdf")
        self.assertEqual(
            result,
            {
                "team_name": "大阪4班",
                "team_folder_id": "team_folder_id",
                "drive_url": "https://drive.example/team_copy",
            },
        )

    def test_returns_none_when_reporter_not_in_master(self):
        """報告者がマスター未登録なら None（アップロードなし）。"""
        sheets = MagicMock()
        sheets.lookup_participant_by_management_number.return_value = None
        drive = MagicMock()

        result = run_common.distribute_to_team_folder(
            drive, sheets, _logger,
            master_records=[],
            reporter_mgmt_num="999-99-9",
            file_path=Path("/tmp/out.pdf"),
            file_name="チーム実践_x.pdf",
            output_folder_id="root_x",
        )

        self.assertIsNone(result)
        drive.upload_pdf.assert_not_called()
        drive.find_or_create_folder.assert_not_called()

    def test_returns_none_when_team_empty(self):
        """F 列「所属チーム」が空なら None（アップロードなし）。"""
        reporter = self._rec("001-01", team="")
        sheets = self._sheets_with_reporter(reporter)
        drive = MagicMock()

        result = run_common.distribute_to_team_folder(
            drive, sheets, _logger,
            master_records=[reporter],
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チーム実践_x.pdf",
            output_folder_id="root_x",
        )

        self.assertIsNone(result)
        drive.upload_pdf.assert_not_called()

    def test_upload_failure_propagates(self):
        """チーム別フォルダへのアップロード失敗は raise（P-031 契約）。"""
        reporter = self._rec("001-01")
        sheets = self._sheets_with_reporter(reporter)
        drive = MagicMock()
        drive.upload_pdf.side_effect = OSError("drive down")

        with self.assertRaises(OSError):
            run_common.distribute_to_team_folder(
                drive, sheets, _logger,
                master_records=[reporter],
                reporter_mgmt_num="001-01-0",
                file_path=Path("/tmp/out.pdf"),
                file_name="チーム実践_x.pdf",
                output_folder_id="root_x",
            )

    def test_team_name_is_stripped(self):
        """チーム名の前後空白は除去してフォルダ名・戻り値に使う。"""
        reporter = self._rec("001-01", team=" 大阪4班 ")
        sheets = self._sheets_with_reporter(reporter)
        drive = MagicMock()
        drive.find_or_create_folder.side_effect = ["parent_id", "team_folder_id"]
        drive.upload_pdf.return_value = {"id": "f", "webViewLink": "u"}

        result = run_common.distribute_to_team_folder(
            drive, sheets, _logger,
            master_records=[reporter],
            reporter_mgmt_num="001-01-0",
            file_path=Path("/tmp/out.pdf"),
            file_name="チームMTG_y.pdf",
            output_folder_id="root_x",
        )

        self.assertEqual(
            drive.find_or_create_folder.call_args_list[1].args[0], "大阪4班",
        )
        self.assertEqual(result["team_name"], "大阪4班")


class TestTeamFolderRecorder(unittest.TestCase):
    """``TeamFolderRecorder``: チームフォルダURLシート記録のデデュープ（Phase 28）。"""

    def _recorder(self, recorded=None):
        sheets = MagicMock()
        sheets.get_recorded_team_names.return_value = recorded or set()
        return run_common.TeamFolderRecorder(sheets, "出力一覧"), sheets

    def test_records_new_team_once(self):
        recorder, sheets = self._recorder()
        recorder.record("大阪4班", "team_folder_x")
        kwargs = sheets.append_team_folder_record.call_args.kwargs
        self.assertEqual(kwargs["team_name"], "大阪4班")
        self.assertEqual(
            kwargs["team_folder_url"],
            "https://drive.google.com/drive/folders/team_folder_x",
        )
        self.assertEqual(kwargs["sheet_name"], "出力一覧_チーム")

    def test_same_team_recorded_only_once_in_run(self):
        """同一実行内で同じチームを複数回 record → 追記は 1 回のみ。"""
        recorder, sheets = self._recorder()
        recorder.record("大阪4班", "team_folder_x")
        recorder.record("大阪4班", "team_folder_x")
        self.assertEqual(sheets.append_team_folder_record.call_count, 1)

    def test_team_recorded_in_prior_run_not_duplicated(self):
        """前回実行までに記録済みのチームは再記録しない（表記揺れも吸収）。"""
        recorder, sheets = self._recorder(recorded={"大阪 4班"})
        # 半角スペース有無の揺れがあっても同一チームとみなす
        recorder.record("大阪4班", "team_folder_x")
        sheets.append_team_folder_record.assert_not_called()

    def test_empty_team_name_not_recorded(self):
        recorder, sheets = self._recorder()
        recorder.record("", "team_folder_x")
        sheets.append_team_folder_record.assert_not_called()

    def test_append_failure_logged_and_retried_by_later_record(self):
        """索引の行が書けなくても PDF はエラーにしない。同じチームの次の record で再試行。"""
        recorder, sheets = self._recorder()
        sheets.append_team_folder_record.side_effect = [TimeoutError("timed out"), None]

        with self.assertLogs("jissen_comment", level="ERROR") as logs:
            recorder.record("大阪4班", "team_folder_x")  # 例外は出ない

        message = "\n".join(logs.output)
        self.assertIn("チームフォルダURLシート「出力一覧_チーム」への記録に失敗", message)
        self.assertIn("https://drive.google.com/drive/folders/team_folder_x", message)
        self.assertNotIn("大阪4班", message)  # チーム名は伏せる
        recorder.record("大阪4班", "team_folder_x")
        self.assertEqual(sheets.append_team_folder_record.call_count, 2)
        recorder.record("大阪4班", "team_folder_x")  # 記録できた後は追記しない
        self.assertEqual(sheets.append_team_folder_record.call_count, 2)

    def test_refresh_error_propagates(self):
        """Google の認証切れはラン全体の停止のため握らない（P-024）。"""
        recorder, sheets = self._recorder()
        sheets.append_team_folder_record.side_effect = RefreshError("invalid_grant")
        with self.assertRaises(RefreshError):
            recorder.record("大阪4班", "team_folder_x")


class TestClinicFolderRecorder(unittest.TestCase):
    """``ClinicFolderRecorder``: 医院フォルダURLシート記録のデデュープ。

    チーム配布（Phase 27）で同じ医院が複数のチーム事例・複数メンバーから
    繰り返し record() されても、シートには 1 医院 1 行しか追記されないことを
    固定する。
    """

    def _recorder(self, recorded=None):
        sheets = MagicMock()
        sheets.get_recorded_clinic_numbers.return_value = recorded or set()
        return run_common.ClinicFolderRecorder(sheets, "出力一覧"), sheets

    def test_records_new_clinic_once(self):
        recorder, sheets = self._recorder()
        recorder.record("002", "佐藤歯科", "folder_002")
        kwargs = sheets.append_clinic_folder_record.call_args.kwargs
        self.assertEqual(kwargs["clinic_number"], "002")
        self.assertEqual(kwargs["clinic_name"], "佐藤歯科")
        self.assertEqual(
            kwargs["clinic_folder_url"],
            "https://drive.google.com/drive/folders/folder_002",
        )
        self.assertEqual(kwargs["sheet_name"], "出力一覧_医院")

    def test_same_clinic_recorded_only_once_in_run(self):
        """同一実行内で同じ医院を複数回 record → 追記は 1 回のみ。"""
        recorder, sheets = self._recorder()
        recorder.record("002", "佐藤歯科", "folder_002")
        recorder.record("002", "佐藤歯科", "folder_002")
        self.assertEqual(sheets.append_clinic_folder_record.call_count, 1)

    def test_clinic_recorded_in_prior_run_not_duplicated(self):
        """前回実行までに記録済みの医院は再記録しない。"""
        recorder, sheets = self._recorder(recorded={"002"})
        recorder.record("002", "佐藤歯科", "folder_002")
        sheets.append_clinic_folder_record.assert_not_called()

    def test_empty_clinic_number_not_recorded(self):
        """医院番号なし（管理番号抽出不能）は記録しない。"""
        recorder, sheets = self._recorder()
        recorder.record("", "医院名のみ", "folder_x")
        sheets.append_clinic_folder_record.assert_not_called()

    def test_append_failure_logged_and_retried_by_later_record(self):
        """索引の行が書けなくても PDF はエラーにしない。同じ医院の次の record で再試行。"""
        recorder, sheets = self._recorder()
        sheets.append_clinic_folder_record.side_effect = [
            ConnectionResetError(104, "Connection reset by peer"), None,
        ]

        with self.assertLogs("jissen_comment", level="ERROR") as logs:
            recorder.record("256", "佐藤歯科", "folder_256")  # 例外は出ない

        message = "\n".join(logs.output)
        self.assertIn("医院フォルダURLシート「出力一覧_医院」への記録に失敗", message)
        self.assertIn("医院番号 256", message)
        self.assertIn("https://drive.google.com/drive/folders/folder_256", message)
        self.assertNotIn("佐藤歯科", message)  # 医院名は伏せる
        recorder.record("256", "佐藤歯科", "folder_256")
        self.assertEqual(sheets.append_clinic_folder_record.call_count, 2)
        recorder.record("256", "佐藤歯科", "folder_256")  # 記録できた後は追記しない
        self.assertEqual(sheets.append_clinic_folder_record.call_count, 2)

    def test_refresh_error_propagates(self):
        """Google の認証切れはラン全体の停止のため握らない（P-024）。"""
        recorder, sheets = self._recorder()
        sheets.append_clinic_folder_record.side_effect = RefreshError("invalid_grant")
        with self.assertRaises(RefreshError):
            recorder.record("256", "佐藤歯科", "folder_256")


class TestResolvePersonName(unittest.TestCase):
    """``resolve_person_name``: 個人フォルダ名（報告者名）の決め方。

    チーム事例は参加者マスターの報告者（チーム配布と同じ行）、通常の実践事例は
    AI 抽出値。どちらも無ければ unknown_person + WARNING 1 行。通常の実践事例に
    管理番号からの推定はしない（2 番目のセグメントは提出の通し番号）。
    """

    REGULAR = "256-16-0【B3】実践事例_医院の取り組み.pdf"
    TEAM = "256-04-11-0【B3】チーム実践_接遇改善.pdf"
    UNKNOWN_WARNING = (
        "報告者名を PDF 本文から特定できません（個人フォルダ: unknown_person。"
        "必要なら正しい個人フォルダへ手動で移してください）: "
    )

    @staticmethod
    def _rec(mgmt: str, person: str) -> MasterRecord:
        return MasterRecord(
            management_number=mgmt, clinic_name="A歯科",
            participant_name=person, venue="", email="", team="大阪4班",
        )

    def _team(self, records: list[MasterRecord], ai_name: str) -> str:
        return run_common.resolve_person_name(
            sheets_client, records, self.TEAM, "256-04-11-0", ai_name, _logger,
        )

    def test_regular_report_keeps_ai_name_without_master_lookup(self):
        sheets = MagicMock(wraps=sheets_client)
        with self.assertNoLogs("jissen_comment", level="INFO"):
            name = run_common.resolve_person_name(
                sheets, [self._rec("256-16", "佐藤花子")],
                self.REGULAR, "256-16-0", "田中太郎", _logger,
            )
        self.assertEqual(name, "田中太郎")
        sheets.lookup_participant_by_management_number.assert_not_called()

    def test_regular_report_without_ai_name_is_unknown_with_one_warning(self):
        """256-16-0 はマスターの 256-16 に前方一致するが、通常の実践事例の番号は
        提出の通し番号なので人の推定には使わない。"""
        sheets = MagicMock(wraps=sheets_client)
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            name = run_common.resolve_person_name(
                sheets, [self._rec("256-16", "佐藤花子")],
                self.REGULAR, "256-16-0", "", _logger,
            )
        self.assertEqual(name, "unknown_person")
        self.assertEqual(name, run_common.UNKNOWN_PERSON)
        sheets.lookup_participant_by_management_number.assert_not_called()
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [("WARNING", self.UNKNOWN_WARNING + self.REGULAR)],
        )

    def test_team_report_without_ai_name_uses_master_reporter(self):
        """256-04-11-0 は配布と同じ前方一致でマスターの 256-04（報告者）に当たる。"""
        records = [self._rec("256-04", "田中太郎"), self._rec("256-16", "佐藤花子")]
        sheets = MagicMock(wraps=sheets_client)
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            name = run_common.resolve_person_name(
                sheets, records, self.TEAM, "256-04-11-0", "", _logger,
            )
        self.assertEqual(name, "田中太郎")
        sheets.lookup_participant_by_management_number.assert_called_once_with(
            records, "256-04-11-0",
        )
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        message = logs.records[0].getMessage()
        self.assertIn("チーム事例の報告者名を参加者マスターから設定", message)
        self.assertIn("田＊＊＊（AI 抽出: なし）", message)
        self.assertNotIn("田中太郎", message)

    def test_team_report_ai_name_differs_uses_master_reporter_with_masked_info(self):
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            name = self._team([self._rec("256-04", "田中太郎")], "山田花子")
        self.assertEqual(name, "田中太郎")
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        message = logs.records[0].getMessage()
        self.assertIn("田＊＊＊（AI 抽出: 山＊＊＊）", message)
        self.assertNotIn("田中太郎", message)
        self.assertNotIn("山田花子", message)

    def test_team_report_same_name_modulo_spaces_logs_nothing(self):
        for ai_name in ("田中太郎", "田中 太郎", "田中　太郎"):
            with self.subTest(ai_name=ai_name):
                with self.assertNoLogs("jissen_comment", level="INFO"):
                    name = self._team([self._rec("256-04", "田中太郎")], ai_name)
                self.assertEqual(name, "田中太郎")

    def test_team_reporter_not_in_master_falls_back_to_ai_name(self):
        with self.assertNoLogs("jissen_comment", level="INFO"):
            name = self._team([self._rec("257-01", "佐藤花子")], "田中太郎")
        self.assertEqual(name, "田中太郎")

    def test_team_reporter_not_in_master_and_no_ai_name_is_unknown(self):
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            name = self._team([self._rec("257-01", "佐藤花子")], "")
        self.assertEqual(name, "unknown_person")
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [("WARNING", self.UNKNOWN_WARNING + self.TEAM)],
        )

    def test_master_row_without_participant_name_falls_back(self):
        records = [self._rec("256-04", "")]
        with self.assertNoLogs("jissen_comment", level="INFO"):
            self.assertEqual(self._team(records, "田中太郎"), "田中太郎")
        with self.assertLogs("jissen_comment", level="WARNING"):
            self.assertEqual(self._team(records, ""), "unknown_person")


class TestCollectDraftItemToggle(unittest.TestCase):
    """``collect_draft_item``: Gmail 下書きが OFF なら宛先のメールアドレスを引かない
    （未ヒットの WARNING を出さない）。ON の挙動は従来どおり。"""

    PDF = Path("/tmp/out.pdf")

    def _collect(self, sheets: MagicMock, draft_items: list) -> None:
        run_common.collect_draft_item(
            draft_items, [], sheets,
            clinic_number="256", person_name="田中太郎", pdf_path=self.PDF,
        )

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_off_no_lookup_no_log_nothing_appended(self):
        sheets = MagicMock()
        draft_items: list = []
        with self.assertNoLogs("jissen_comment", level="INFO"):
            self._collect(sheets, draft_items)
        sheets.lookup_email_by_clinic_and_person.assert_not_called()
        self.assertEqual(draft_items, [])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_on_looks_up_email_and_appends(self):
        sheets = MagicMock()
        sheets.lookup_email_by_clinic_and_person.return_value = "tanaka@example.com"
        draft_items: list = []
        with self.assertNoLogs("jissen_comment", level="WARNING"):
            self._collect(sheets, draft_items)
        sheets.lookup_email_by_clinic_and_person.assert_called_once_with(
            [], "256", "田中太郎",
        )
        self.assertEqual(draft_items, [{
            "email": "tanaka@example.com", "person_name": "田中太郎",
            "pdf_path": self.PDF, "clinic_number": "256",
        }])

    @patch("src.config.ENABLE_GMAIL_DRAFTS", True)
    def test_on_unregistered_email_warns_and_appends_empty_to(self):
        sheets = MagicMock()
        sheets.lookup_email_by_clinic_and_person.return_value = ""
        draft_items: list = []
        with self.assertLogs("jissen_comment", level="WARNING") as logs:
            self._collect(sheets, draft_items)
        output = "\n".join(logs.output)
        self.assertIn("メール未ヒット → 宛先空で下書き予定", output)
        self.assertNotIn("田中太郎", output)
        self.assertEqual(len(draft_items), 1)
        self.assertEqual(draft_items[0]["email"], "")

    @patch("src.config.ENABLE_GMAIL_DRAFTS", False)
    def test_create_grouped_drafts_off_says_lookup_and_drafts_skipped(self):
        gmail = MagicMock()
        with self.assertLogs("jissen_comment", level="INFO") as logs:
            run_common.create_grouped_drafts([], gmail)
        gmail.create_draft.assert_not_called()
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["Gmail下書きはOFF（ENABLE_GMAIL_DRAFTS=false）のため宛先 lookup・"
             "下書き作成をスキップ"],
        )


if __name__ == "__main__":
    unittest.main()
