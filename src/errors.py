"""運用者向けの停止エラー型と、GitHub Actions の実行画面への通知。

- ``OperatorError``: 運用者・管理者が直せる「既知の停止条件」。``str(e)`` は
  非エンジニア向けの日本語（何が起きたか + どうすればよいか）。コードの
  バグには使わない（バグは従来どおり Traceback で開発担当に見せる）。
- ``OperatorInputError``: 入力値（target_folder / profile / batch_id）の誤り、
  または GitHub Secret の未設定。``ValueError`` も継承するため、既存の
  ``except ValueError`` / ``assertRaises(ValueError)`` はそのまま動く。
- ``report_fatal_error`` / ``report_warning``: ログに加えて、GitHub Actions の
  アノテーション（実行画面上部の赤/黄の枠）と実行サマリー
  （``$GITHUB_STEP_SUMMARY``）に同じ内容を出す。

標準ライブラリのみに依存する葉モジュール（プロジェクト内を import しない）。
"""

from __future__ import annotations

import logging
import os


class OperatorError(Exception):
    """運用者・管理者が対処できる既知の停止条件（メッセージは非エンジニア向け）。

    ``title`` は実行画面の赤枠（注記）の見出し。停止の性質が「入力・設定の
    誤り」でないもの（例: Batch の処理待ち）はサブクラスで上書きする。
    """

    title = "実行を中止しました（入力・設定の確認が必要です）"


class OperatorInputError(OperatorError, ValueError):
    """入力値の誤り、または GitHub Secret の未設定。"""


def missing_secret_message(secret_name: str) -> str:
    """GitHub Secret が未設定のときの運用者向けメッセージ。"""
    return (
        f"{secret_name}（GitHub Secret）が未設定です。管理者に、リポジトリの "
        f"Settings → Secrets and variables → Actions で {secret_name} を"
        f"登録してもらってから再実行してください。"
    )


def _escape_data(value: str) -> str:
    """ワークフローコマンドのメッセージ部のエスケープ（改行を 1 行に畳む）。"""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(value: str) -> str:
    """ワークフローコマンドのプロパティ値（title=...）のエスケープ。"""
    return _escape_data(value).replace(":", "%3A").replace(",", "%2C")


def _emit(
    command: str,
    title: str,
    message: str,
    summary: str | None,
    logger: logging.Logger,
) -> None:
    """アノテーションと実行サマリーへの出力（GitHub Actions 上でのみ）。"""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(
            f"::{command} title={_escape_property(title)}::{_escape_data(message)}",
            flush=True,
        )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    # Markdown では単独の改行が空白扱いになるため、行末に半角空白 2 つの
    # 強制改行を入れる（``- 名前`` の行がそのまま箇条書きとして表示される）。
    body = (summary or message).replace("\n", "  \n")
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"### {title}\n\n{body}\n")
    except OSError as e:
        logger.warning(
            f"実行サマリーへの書き込みに失敗しました（処理結果には影響しません）: {e}"
        )


def report_fatal_error(
    title: str,
    message: str,
    logger: logging.Logger,
    summary: str | None = None,
) -> None:
    """停止理由をログ・エラーアノテーション・実行サマリーに出す。

    Args:
        title: 見出し（アノテーションのタイトル / サマリーの見出し）。
        message: 本文（ログとアノテーション）。
        logger: 出力先ロガー。
        summary: 実行サマリー用の本文。省略時は ``message``。例外の生の
            テキストや URL・ID を含む本文のときは、それを除いた文面を渡す。
    """
    logger.error(f"{title}: {message}")
    _emit("error", title, message, summary, logger)


def report_warning(title: str, message: str, logger: logging.Logger) -> None:
    """注意事項をログ・警告アノテーション・実行サマリーに出す（処理は継続）。"""
    logger.warning(f"{title}: {message}")
    _emit("warning", title, message, None, logger)
