"""src/errors.py（運用者向けエラー型・通知）と run_common.fatal_errors_reported のテスト。"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

import httplib2
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from src import errors, run_common
from src.comment_generator import PermanentRunFailureError
from src.errors import OperatorError, OperatorInputError


_LOGGER = logging.getLogger("jissen_comment")


class _GitHubEnv:
    """GITHUB_ACTIONS / GITHUB_STEP_SUMMARY を設定し、stdout を捕捉する。"""

    def __init__(self, actions: bool = True, summary: bool = True):
        self._actions = actions
        self._summary = summary
        self.stdout = io.StringIO()
        self.summary_path = ""

    def __enter__(self) -> "_GitHubEnv":
        self._stack = contextlib.ExitStack()
        tmp = self._stack.enter_context(tempfile.TemporaryDirectory())
        env = {}
        if self._actions:
            env["GITHUB_ACTIONS"] = "true"
        if self._summary:
            self.summary_path = os.path.join(tmp, "step_summary.md")
            env["GITHUB_STEP_SUMMARY"] = self.summary_path
        self._stack.enter_context(patch.dict(os.environ, env))
        self._stack.enter_context(contextlib.redirect_stdout(self.stdout))
        return self

    def summary(self) -> str:
        if not self.summary_path or not os.path.exists(self.summary_path):
            return ""
        with open(self.summary_path, encoding="utf-8") as f:
            return f.read()

    def __exit__(self, *exc_info) -> None:
        # 一時ディレクトリを消す前にサマリーを読めるよう、内容を退避しておく
        self.summary_text = self.summary()
        self._stack.__exit__(*exc_info)


class TestErrorTypes(unittest.TestCase):

    def test_operator_input_error_is_also_value_error(self):
        e = OperatorInputError("入力ミス")
        self.assertIsInstance(e, OperatorError)
        self.assertIsInstance(e, ValueError)
        self.assertEqual(str(e), "入力ミス")

    def test_missing_secret_message_names_the_secret(self):
        message = errors.missing_secret_message("SPREADSHEET_ID")
        self.assertIn("SPREADSHEET_ID（GitHub Secret）が未設定です", message)
        self.assertIn("Settings → Secrets and variables → Actions", message)


class TestReportFatalError(unittest.TestCase):

    def test_logs_annotation_and_summary_with_escaping(self):
        with self.assertLogs("jissen_comment", level="ERROR") as logs, \
                _GitHubEnv() as gh:
            errors.report_fatal_error(
                "停止: 理由, その他", "100% 失敗\n- a\n- b", _LOGGER,
            )
        self.assertIn("停止: 理由, その他: 100% 失敗", logs.output[0])
        self.assertEqual(
            gh.stdout.getvalue(),
            "::error title=停止%3A 理由%2C その他::100%25 失敗%0A- a%0A- b\n",
        )
        # 改行は Markdown の強制改行（行末の半角空白 2 つ）にして箇条書きを保つ
        self.assertEqual(
            gh.summary_text,
            "### 停止: 理由, その他\n\n100% 失敗  \n- a  \n- b\n",
        )

    def test_carriage_return_is_escaped_in_annotation(self):
        with self.assertLogs("jissen_comment", level="ERROR"), _GitHubEnv() as gh:
            errors.report_fatal_error("停止", "a\r\nb", _LOGGER)
        self.assertEqual(gh.stdout.getvalue(), "::error title=停止::a%0D%0Ab\n")

    def test_summary_text_can_differ_from_annotation(self):
        """生の例外テキスト等はアノテーションだけに出し、サマリーには出さない。"""
        with self.assertLogs("jissen_comment", level="ERROR"), _GitHubEnv() as gh:
            errors.report_fatal_error(
                "停止", "案内\n詳細: secret-detail", _LOGGER, summary="案内",
            )
        self.assertIn("secret-detail", gh.stdout.getvalue())
        self.assertNotIn("secret-detail", gh.summary_text)
        self.assertIn("案内", gh.summary_text)

    def test_outside_github_actions_only_logs(self):
        with self.assertLogs("jissen_comment", level="ERROR") as logs, \
                _GitHubEnv(actions=False, summary=False) as gh:
            errors.report_fatal_error("停止", "理由", _LOGGER)
        self.assertEqual(gh.stdout.getvalue(), "")
        self.assertEqual(len(logs.output), 1)

    def test_annotation_requires_github_actions_true(self):
        with self.assertLogs("jissen_comment", level="ERROR"), \
                _GitHubEnv(actions=False, summary=True) as gh:
            errors.report_fatal_error("停止", "理由", _LOGGER)
        self.assertEqual(gh.stdout.getvalue(), "")
        self.assertIn("### 停止", gh.summary_text)

    def test_appends_to_existing_summary(self):
        with self.assertLogs("jissen_comment", level="WARNING"), _GitHubEnv() as gh:
            errors.report_warning("注意 1", "一つ目", _LOGGER)
            errors.report_fatal_error("停止 2", "二つ目", _LOGGER)
        self.assertEqual(
            gh.summary_text, "### 注意 1\n\n一つ目\n### 停止 2\n\n二つ目\n",
        )

    def test_summary_write_failure_is_fail_soft(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = os.path.join(tmp, "no-such-dir", "summary.md")
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": bad_path}), \
                    self.assertLogs("jissen_comment", level="WARNING") as logs:
                errors.report_fatal_error("停止", "理由", _LOGGER)  # 例外を出さない
        self.assertTrue(any("実行サマリーへの書き込みに失敗" in m for m in logs.output))


class TestReportWarning(unittest.TestCase):

    def test_warning_annotation_and_summary(self):
        with self.assertLogs("jissen_comment", level="WARNING") as logs, \
                _GitHubEnv() as gh:
            errors.report_warning("入力フォルダに PDF がありません", "0 件でした。", _LOGGER)
        self.assertEqual(logs.records[0].levelno, logging.WARNING)
        self.assertEqual(
            gh.stdout.getvalue(),
            "::warning title=入力フォルダに PDF がありません::0 件でした。\n",
        )
        self.assertIn("### 入力フォルダに PDF がありません\n\n0 件でした。", gh.summary_text)


class TestFatalErrorsReported(unittest.TestCase):
    """``run_common.fatal_errors_reported``: main() 用の停止理由表示。"""

    def _raise_inside(self, exc: BaseException) -> tuple[BaseException, _GitHubEnv]:
        with _GitHubEnv() as gh, self.assertLogs("jissen_comment", level="ERROR"):
            try:
                with run_common.fatal_errors_reported():
                    raise exc
            except BaseException as e:  # noqa: BLE001 — 送出のされ方を検証する
                raised = e
        return raised, gh

    def test_operator_error_becomes_exit_1_without_traceback(self):
        raised, gh = self._raise_inside(OperatorInputError("フォルダ名を確認してください"))
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 1)
        # Traceback（元の例外の連鎖）を出さない
        self.assertIsNone(raised.__cause__)
        self.assertTrue(raised.__suppress_context__)
        self.assertIn(
            "::error title=実行を中止しました（入力・設定の確認が必要です）::"
            "フォルダ名を確認してください",
            gh.stdout.getvalue(),
        )
        self.assertIn("フォルダ名を確認してください", gh.summary_text)

    def test_permanent_failure_shows_balance_guide_detail_only_in_annotation(self):
        raised, gh = self._raise_inside(
            PermanentRunFailureError("Error code: 400 - credit balance is too low"),
        )
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 1)
        out = gh.stdout.getvalue()
        self.assertIn("::error title=AI の残高不足または認証エラーで停止しました::", out)
        self.assertIn("詳細: Error code: 400 - credit balance is too low", out)
        self.assertIn("続きから処理されます", gh.summary_text)
        self.assertNotIn("credit balance", gh.summary_text)

    def test_google_refresh_error_shows_token_guide(self):
        raised, gh = self._raise_inside(RefreshError("invalid_grant: Token has been expired"))
        self.assertIsInstance(raised, SystemExit)
        self.assertEqual(raised.code, 1)
        self.assertIn("::error title=Google の認証が切れたため停止しました::", gh.stdout.getvalue())
        self.assertIn("GOOGLE_OAUTH_TOKEN_JSON", gh.summary_text)
        self.assertIn("scripts/generate_oauth_token.py", gh.summary_text)
        self.assertNotIn("invalid_grant", gh.summary_text)

    def test_permanent_failure_caused_by_refresh_error_shows_token_guide(self):
        """main.run は RefreshError を PermanentRunFailureError に包む（__cause__ で判別）。"""
        wrapped = PermanentRunFailureError("Google 認証エラー（OAuth トークン失効の可能性）")
        wrapped.__cause__ = RefreshError("expired")
        raised, gh = self._raise_inside(wrapped)
        self.assertIsInstance(raised, SystemExit)
        self.assertIn("Google の認証が切れたため停止しました", gh.stdout.getvalue())
        self.assertNotIn("AI の残高不足", gh.stdout.getvalue())

    def test_unexpected_error_is_reraised_and_summary_has_only_its_type(self):
        original = KeyError("drive-id-1AbCdEf https://drive.google.com/x")
        raised, gh = self._raise_inside(original)
        self.assertIs(raised, original)  # Traceback と終了コード 1 は従来どおり
        out = gh.stdout.getvalue()
        self.assertIn("::error title=想定外のエラーで停止しました（開発担当に連絡してください）::KeyError: ", out)
        self.assertIn(
            "KeyError（詳細はジョブログの Traceback を開発担当に共有してください）",
            gh.summary_text,
        )
        self.assertNotIn("drive-id-1AbCdEf", gh.summary_text)
        self.assertNotIn("https://", gh.summary_text)

    def test_operator_error_subclass_sets_its_own_title(self):
        """停止の性質が入力・設定の誤りでないもの（Batch の処理待ち等）は見出しを変える。"""

        class _StillRunning(OperatorError):
            title = "Batch の処理が終わらないため中断しました"

        raised, gh = self._raise_inside(_StillRunning("しばらくして再実行してください"))
        self.assertIsInstance(raised, SystemExit)
        self.assertIn(
            "::error title=Batch の処理が終わらないため中断しました::"
            "しばらくして再実行してください",
            gh.stdout.getvalue(),
        )

    def test_transient_google_error_is_not_reported_as_a_bug(self):
        """再試行の時間内に回復しなかった Google 側の一時障害は「開発担当に連絡」と
        案内せず、時間をおいた再実行を案内する（Traceback はログに残す）。"""
        original = HttpError(
            httplib2.Response({"status": "503"}), b'{"error": {"message": "unavailable"}}',
        )
        raised, gh = self._raise_inside(original)
        self.assertIs(raised, original)
        out = gh.stdout.getvalue()
        self.assertIn("::error title=Google に接続できず停止しました（一時的な障害）::", out)
        self.assertNotIn("開発担当", out)
        self.assertIn("再実行してください", gh.summary_text)
        self.assertNotIn("HttpError", gh.summary_text)

    def test_google_auth_halt_keeps_the_refresh_error_as_cause(self):
        """メインの処理ループで Google 認証が切れたときの停止例外（Batch / 通常モード共通）。"""
        cause = RefreshError("invalid_grant")
        halt = run_common.google_auth_halt(cause)
        self.assertIsInstance(halt, PermanentRunFailureError)
        self.assertIs(halt.__cause__, cause)
        self.assertIn("GOOGLE_OAUTH_TOKEN_JSON", str(halt))
        raised, gh = self._raise_inside(halt)
        self.assertIn("Google の認証が切れたため停止しました", gh.stdout.getvalue())

    def test_unexpected_error_annotation_is_first_line_up_to_300_chars(self):
        raised, gh = self._raise_inside(RuntimeError("x" * 500 + "\n2 行目"))
        self.assertIsInstance(raised, RuntimeError)
        line = gh.stdout.getvalue().strip()
        self.assertTrue(line.endswith("::RuntimeError: " + "x" * 300), line[-60:])
        self.assertNotIn("2 行目", line)

    def test_keyboard_interrupt_and_system_exit_pass_through(self):
        for exc in (KeyboardInterrupt(), SystemExit(3)):
            with self.subTest(exc=type(exc).__name__):
                with _GitHubEnv() as gh:
                    with self.assertRaises(type(exc)) as cm:
                        with run_common.fatal_errors_reported():
                            raise exc
                self.assertIs(cm.exception, exc)
                self.assertEqual(gh.stdout.getvalue(), "")
                self.assertEqual(gh.summary_text, "")

    def test_no_exception_reports_nothing(self):
        with _GitHubEnv() as gh:
            with run_common.fatal_errors_reported():
                pass
        self.assertEqual(gh.stdout.getvalue(), "")
        self.assertEqual(gh.summary_text, "")


if __name__ == "__main__":
    unittest.main()
