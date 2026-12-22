"""Batchモードのエントリポイント。50%割引で大量PDFを一括処理する。

事前のスプレッドシート入力（Sheet1）は不要。Drive上の全PDFを取得し、
Claude APIで医院名・氏名・実践事例タイトル・コメントを抽出/生成、
コメント付きPDFをDriveに「医院名/個人名/」階層で保存し、出力一覧シートに記録する。

管理番号は実践事例 PDF のファイル名先頭のコード全体（例 ``256-16-0`` /
``256-04-03`` / ``256-04-11-0`` / CDC の ``001-01``）から抽出する。

実行モード:
    1. プロファイル（``--profile <name>``）— ``profiles/<name>.yaml`` を読み込み、
       入力フォルダ・出力フォルダ・出力シート名を切り替える。
       既存挙動を完全維持する後方互換モード。
    2. フォルダ自動検出（``--target-folder <name>``）— ``DRIVE_INPUT_ROOT``
       配下の同名サブフォルダを auto-discover し、出力フォルダ・シートタブを
       自動派生する。Secret/YAML 追加なしで新セミナーに対応。
    3. ``--target-folder __list__`` — 候補名を列挙して即終了。

    両方省略時は ``--profile jissen_default``（既存挙動）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
from google.auth.exceptions import RefreshError

from src.utils import (
    setup_logging,
    ensure_fonts,
    extract_clinic_number,
    extract_management_number,
    is_team_filename,
    mask_name,
)
from src import config
from src.config import LOGS_DIR
from src import discover, drive_client, gmail_client, run_common, sheets_client
from src import pdf_reader, comment_generator, pdf_creator, pdf_merger
from src.comment_generator import (
    PermanentRunFailureError,
    UnreadablePdfError,
    is_usable_comment,
    permanent_failure_message,
)
from src.discover import RunConfig
from src.errors import OperatorError, OperatorInputError, report_warning
from src.profile import ProfileConfig
from src.sheets_client import MasterRecord, RecordedMains


# 添付資料 PDF の情報（file id / file name / 管理番号）を Step1→Step4 で
# 受け渡すための JSON ファイル。``batch_prep.json``（メイン PDF の準備データ）
# とは別ファイルにして、既存の prep 形式を壊さずに passthrough 情報を運ぶ。
_BATCH_ATTACHMENTS_FILE = "batch_attachments.json"
_BATCH_RESULTS_FILE = "batch_results.json"


class BatchStateError(OperatorError, RuntimeError):
    """Batch の途中状態（logs/ のファイル・準備結果）が原因の停止。運用者が対処できる。"""


class StepInputMissingError(OperatorError, FileNotFoundError):
    """手動のステップ実行に必要な logs/ のファイルが無い（前のステップが先に必要）。"""


class BatchStillProcessingError(OperatorError, TimeoutError):
    """待機時間内にバッチが終わらなかった（Anthropic 側で処理は続いている）。"""

    title = "Batch の処理が終わらないため中断しました（再実行で続きから回収します）"


def _atomic_write_json(target: Path, payload: Any) -> None:
    """JSON を atomic に書き出す（write → fsync → rename）。

    途中クラッシュ時に半端な内容のファイルが残るのを防ぐ（P-023）。
    1000 PDF 規模の連続実行で batch_prep.json が読み取り不可能な状態で
    残ると Step2/Step4 が立ち上がれなくなる事故への対策。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    tmp.replace(target)


def _load_items_from_disk() -> list[dict]:
    """``batch_prep.json`` を読み込んで items を復元する（CB-1 / CB-2）。

    別 GHA 実行から ``--step submit`` / ``--step pdfs`` で再開する際、
    in-memory の items が無いケースでこの関数で永続化済みの items を
    ロードする。``pdf_text`` が含まれている前提（CB-1）。
    """
    prep_file = LOGS_DIR / "batch_prep.json"
    if not prep_file.exists():
        raise StepInputMissingError(
            f"{prep_file} がありません。--step prepare を先に実行してください"
        )
    return json.loads(prep_file.read_text())


def _save_results_to_disk(results: dict[str, dict[str, str]]) -> None:
    """``step3`` の結果を JSON に永続化する（CB-2）。"""
    _atomic_write_json(LOGS_DIR / _BATCH_RESULTS_FILE, results)


def _load_results_from_disk() -> dict[str, dict[str, str]]:
    """``batch_results.json`` から step3 の結果をロードする（CB-2）。"""
    results_file = LOGS_DIR / _BATCH_RESULTS_FILE
    if not results_file.exists():
        raise StepInputMissingError(
            f"{results_file} がありません。--step results を先に実行してください"
        )
    results: dict[str, dict[str, str]] = json.loads(results_file.read_text())
    # 出力ゲート導入前のバージョンが保存したファイルには、極端に短いコメントが
    # 残り得る。出荷せず「結果なし」として扱う（出力一覧に記録しないので、
    # 次回の step=all で処理し直される）。空のコメントは step4 がエラーにする。
    unusable = [
        cid for cid, meta in results.items()
        if meta.get("comment") and not is_usable_comment(meta["comment"])
    ]
    if unusable:
        setup_logging().warning(
            f"{results_file} の {len(unusable)}件はコメントが短すぎて使えないため"
            f"出力しません: {', '.join(unusable)}"
        )
    return {cid: m for cid, m in results.items() if cid not in unusable}


# Anthropic Batch の custom_id 制約（英数・``_``・``-`` のみ / 最大 64 文字）。
_CUSTOM_ID_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def _custom_id_for_file(file_id: str) -> str:
    """Drive file id から決定的な custom_id を生成する（CB-4 / 回収の要）。

    位置依存の連番（``item_0001``…）だと、回収時の Drive 再走査で並び順・
    重複除外がずれて Anthropic 結果（``batch_results.json`` の key）と突合できない。
    file id 由来の安定 ID にすることで、同一 Drive ファイルは投入時と再走査時で
    必ず同じ custom_id になり、結果と確実に紐づく。

    Anthropic の custom_id 制約（``^[A-Za-z0-9_-]{1,64}$``）に収まらない場合
    （file id が想定外に長い / 異文字を含む）は、SHA-256 ハッシュにフォール
    バックする（同じ file id なら必ず同じ値＝決定的）。
    """
    candidate = f"file-{file_id}"
    if len(candidate) <= 64 and _CUSTOM_ID_SAFE.match(candidate):
        return candidate
    digest = hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:48]
    return f"file-{digest}"


def reconstruct_items_from_drive(
    profile: ProfileConfig | RunConfig,
) -> list[dict]:
    """Drive を再走査して step4 用の items を再構築する（CB-4 / 回収）。

    ``batch_prep.json`` が無い回収シナリオ（別 GHA ジョブでバッチ投入し、
    結果回収を新しいジョブで行う＝logs/ アーティファクトが復元されない）向け。

    step4 が必要とするのは ``custom_id`` / ``pdf_data_id`` / ``pdf_file_name``
    のみ（``pdf_text`` は step2 のプロンプト用で step4 では不要）。よって本文の
    ダウンロード・テキスト抽出は一切行わず、Drive のファイル一覧＋ファイル名分類
    だけで軽量に items を再構築する。``custom_id`` は ``_custom_id_for_file`` で
    安定生成するため、投入時と同じ ID を再現でき ``batch_results.json`` と突合できる。

    重複判定（処理済みスキップ）はここでは行わない。メイン PDF の重複は step4 の
    CB-3 が管理番号で弾き、添付資料はメイン（``X-0``）の ``case_map`` /
    出力一覧の記録で出力先を解決するため、回収時は「Drive にある全ファイル」を
    素直に再構築すればよい（冪等性は step4 側が担保）。添付資料情報は step4 の ``_process_attachments``
    が disk から読むため、``batch_attachments.json`` もここで再構築する。
    """
    logger = setup_logging()
    logger.info("=== Drive 再走査による items 再構築（回収）===")

    pdf_files = drive_client.list_pdfs(folder_id=profile.input_folder_id)
    main_files, attachment_files = run_common.split_main_and_attachments(pdf_files)

    items = [
        {
            "custom_id": _custom_id_for_file(f["id"]),
            "pdf_data_id": f["id"],
            "pdf_file_name": f["name"],
        }
        for f in main_files
    ]

    # 添付資料は管理番号を持つものだけ（``_process_attachments`` が管理番号から
    # メイン X-0 を引くため）。重複判定はかけない（step4 が冪等に処理する）。
    input_mains = run_common.InputMains(f["name"] for f in main_files)
    attachment_records = [
        _attachment_record(f, input_mains)
        for f in attachment_files
        if extract_management_number(f["name"])
    ]
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(LOGS_DIR / _BATCH_ATTACHMENTS_FILE, attachment_records)

    logger.info(
        f"Drive 再走査で再構築: メイン {len(items)}件 / "
        f"添付資料 {len(attachment_records)}件（custom_id は file id 由来で安定・"
        f"本文 DL なし）"
    )
    return items


def _resolve_items_for_step4(
    profile: ProfileConfig | RunConfig,
) -> list[dict]:
    """step4 用の items を解決する（disk 優先 → Drive 再走査フォールバック）。

    ``batch_prep.json`` が非空ならそれを使う（step1 が作った厳密な items。旧
    positional custom_id のバッチもこれで復元可能）。無い / 空のときは Drive を
    再走査して再構築する（``reconstruct_items_from_drive``、CB-4 回収シナリオ）。
    """
    logger = setup_logging()
    prep_file = LOGS_DIR / "batch_prep.json"
    if prep_file.exists():
        items = json.loads(prep_file.read_text())
        if items:
            logger.info(f"items を batch_prep.json からロード ({len(items)}件)")
            return items
        logger.warning(
            "batch_prep.json が空のため Drive 再走査で items を再構築します（回収）"
        )
    else:
        logger.info(
            "batch_prep.json が無いため Drive 再走査で items を再構築します（回収）"
        )
    return reconstruct_items_from_drive(profile)


def _prepare_one_target(pdf_file: dict) -> dict:
    """メイン PDF 1 件のダウンロード + テキスト抽出を行い、結果タグ付きで返す。

    並列実行（``ThreadPoolExecutor``）のワーカー。共有状態（カウンタ・
    ``items`` / ``skipped_records``）には触れず、判定に必要な情報をすべて
    戻り値に載せる（集計はメインスレッドの消費ループが行う）。

    スレッド安全性: ``drive_client.download_pdf`` は呼び出しごとに
    thread-local のサービスを使い（PR-2b）、``pdf_reader.extract_text`` と
    ``comment_generator.document_base64_for`` は bytes 入力のステートレス関数。
    共有可変状態は無い。

    文字を読み取れない PDF（スキャン画像のみ等）は item に ``pdf_base64`` を
    載せ、PDF ごと AI に渡す（batch_prep.json にも pdf_text と同様に保存され、
    別ジョブの ``--step submit`` でもリクエストを再構築できる。CB-1）。

    Returns:
        ``{"status": "ok", "file_name", "item"}`` /
        ``{"status": "empty_text", "file_id", "file_name", "error"}``
        （文字を読み取れず PDF ごと渡すにも大きすぎる）/
        ``{"status": "error", "file_id", "file_name", "error"}``

    Raises:
        RefreshError: Google 認証の恒久失敗。fail-fast 契約のため握らず
            伝播させる（呼び出し側がランを即停止する）。
    """
    file_id = pdf_file["id"]
    file_name = pdf_file["name"]
    try:
        pdf_data = drive_client.download_pdf(file_id)
        pdf_text = pdf_reader.extract_text(pdf_data)
        pdf_base64 = comment_generator.document_base64_for(pdf_text, pdf_data)
    except RefreshError:
        raise
    except UnreadablePdfError as e:
        return {
            "status": "empty_text",
            "file_id": file_id,
            "file_name": file_name,
            "error": str(e),
        }
    except Exception as e:
        return {
            "status": "error",
            "file_id": file_id,
            "file_name": file_name,
            "error": str(e),
        }
    item = {
        # custom_id は Drive file id 由来の安定 ID。回収時の Drive 再走査
        # でも同じ ID を再現でき batch_results.json と確実に突合できる
        # （CB-4）。
        "custom_id": _custom_id_for_file(file_id),
        "pdf_data_id": file_id,  # 後でダウンロードし直す用
        "pdf_file_name": file_name,
        "pdf_text": pdf_text,
    }
    if pdf_base64:
        item["pdf_base64"] = pdf_base64
    return {"status": "ok", "file_name": file_name, "item": item}


def _consume_prepare_outcome(
    outcome: dict,
    items: list[dict],
    skipped_records: list[dict],
    logger: Any,
) -> None:
    """``_prepare_one_target`` の結果を items / skips に振り分ける（メインスレッド専用）。"""
    if outcome["status"] == "ok":
        items.append(outcome["item"])
    elif outcome["status"] == "empty_text":
        detail = outcome.get("error", "")
        logger.warning(
            f"テキスト抽出失敗（空テキスト）: {outcome['file_name']}"
            + (f" - {detail}" if detail else "")
        )
        skipped_records.append({
            "file_id": outcome["file_id"],
            "file_name": outcome["file_name"],
            "reason": "empty_text_extraction",
            "error": detail,
        })
    else:  # "error"
        logger.warning(
            f"PDF処理失敗: {outcome['file_name']} - {outcome['error']}"
        )
        skipped_records.append({
            "file_id": outcome["file_id"],
            "file_name": outcome["file_name"],
            "reason": "download_or_parse_error",
            "error": outcome["error"],
        })


def _attachment_record(pdf_file: dict, input_mains: run_common.InputMains) -> dict:
    """``batch_attachments.json`` に保存する添付資料 1 件分のレコード。

    ``pre_fix_row_trust``: 出力一覧の修正前の形式の行を、この添付資料のメイン
    （``X-0``）の行として信用してよいか（``run_common.PreFixRowTrust`` の値）。
    Step4 には入力フォルダのメイン一覧が無いため、ここ（全メインの一覧がある時点）
    で決めて保存する。
    """
    mgmt_num = extract_management_number(pdf_file["name"])
    return {
        "file_id": pdf_file["id"],
        "file_name": pdf_file["name"],
        "management_number": mgmt_num,
        "pre_fix_row_trust": input_mains.pre_fix_row_trust(mgmt_num).value,
    }


def _stored_pre_fix_row_trust(record: dict) -> run_common.PreFixRowTrust:
    """``batch_attachments.json`` のレコードから ``PreFixRowTrust`` を読む。

    キーが無い・値が不明なレコード（旧バージョンが保存したもの）は、修正前の
    行を信用しない側（``MAIN_NOT_IN_INPUT``。保留の理由は NOT_FOUND）に倒す。
    """
    try:
        return run_common.PreFixRowTrust(record.get("pre_fix_row_trust"))
    except ValueError:
        return run_common.PreFixRowTrust.MAIN_NOT_IN_INPUT


def step1_prepare(
    profile: ProfileConfig | RunConfig,
    test_count: int = 0,
    download_workers: int | None = None,
) -> list[dict]:
    """Step 1: 準備 — PDF取得・重複判定・テキスト抽出。

    増分処理（重複検知）対応:
        管理番号（ファイル名先頭のコード全体）をキーに、出力一覧シートに
        既存の PDF（修正前の切り詰めた管理番号の行に記録済みのものを含む、
        ``run_common.resolve_processed_keys``）はスキップ対象に分類し
        ``items`` に含めない（無条件、bypass なし）。Batch API に投げない＝
        コスト削減になる。管理番号を持たない
        PDF も同様にスキップする（重複検知が原理的に不可能なため）。
        既に処理済みの PDF を再処理したい場合は、出力一覧シートの該当行を
        手動で削除すれば、その管理番号は「未処理」扱いに戻り次回実行で
        再処理される。

    添付資料パススルー対応:
        ファイル名に「【添付資料】」を含む PDF は実践事例の補足資料であり、
        Claude API に投げない。メイン PDF のみを ``items`` に入れて従来通り
        バッチ投入し、添付資料の情報（file id / file name / 管理番号）は
        ``batch_attachments.json`` に別途保存して Step4 に引き継ぐ
        （lessons.md P-016）。添付資料にも重複判定（処理済みスキップ・
        管理番号なしスキップ）をこの時点で適用し、スキップ対象は保存しない。

    Args:
        profile: 実行時設定（``ProfileConfig`` または ``RunConfig``）。
            後方互換のため ``ProfileConfig`` を受けるが、内部では ``RunConfig``
            と同じフィールドのみ参照する。
        test_count: 新規 PDF を N 件まで処理（0=全件処理）。重複・管理番号
            なしを除外した「処理対象の新規 PDF」に対して適用される。
        download_workers: ダウンロード + テキスト抽出の並列度。None なら
            ``config.STEP1_DOWNLOAD_WORKERS``（既定 1 = 従来の逐次実行）。
            2 以上で ``ThreadPoolExecutor`` により並列化する（items の順序は
            targets 順で決定的）。8 以下推奨（Drive quota への配慮）。

    Returns:
        Batch APIに投入可能なアイテムのリスト
    """
    logger = setup_logging()
    logger.info("=== Step 1: 準備 ===")

    # target_folder モードの参加者マスタータブ（有無・件数）は、
    # ``discover.resolve_run_config`` の事前チェックで Batch API 投入前・最初の
    # 書き込み前に確認済み（--step submit / 未回収バッチの回収も同じ経路を通る）。

    pdf_files = drive_client.list_pdfs(folder_id=profile.input_folder_id)
    logger.info(f"PDF一覧: {len(pdf_files)}件")
    if not pdf_files:
        # 入力フォルダが空: 警告を出し、以降は空の準備データ（batch_prep.json
        # 等）を書いて 0 件で返す（前回の準備データが残って誤投入されるのを
        # 防ぐ）。完了マーカーやシートタブは作らない。
        run_common.report_no_input_pdfs(
            getattr(profile, "input_folder_name", ""), logger,
        )

    # 添付資料は Claude API に投げず、Step4 で出力へコピーするだけなので、
    # メインのバッチ投入経路（items）には含めない。
    main_files, attachment_files = run_common.split_main_and_attachments(
        pdf_files, logger,
    )

    # 重複判定（増分処理）— Batch API への投入前に実施する。
    # 管理番号はファイル名から取れるため、download / Claude 投入の前に分類できる。
    # 重複スキップは無条件（bypass なし）。再処理が必要なら出力シートの行を手動削除する。
    processed = run_common.resolve_processed_keys(
        sheets_client, profile.output_sheet_name,
        [f["name"] for f in main_files], logger,
    )

    skipped_records: list[dict] = []  # M-2: manifest 出力用
    targets, skip_no_number, skip_processed = run_common.select_new_targets(
        main_files, processed, logger, skipped_records,
    )

    if test_count > 0:
        targets = targets[:test_count]
        logger.info(f"テストモード: 新規対象を{test_count}件に制限")
    logger.info(
        f"処理対象: {len(targets)}件のPDF（新規） / "
        f"管理番号なしスキップ {skip_no_number}件, "
        f"処理済みスキップ {skip_processed}件"
    )

    # 添付資料の情報を収集し batch_attachments.json に保存（Step4 で使用）。
    # 重複判定は「その添付資料自体が出力一覧シートに記録済みか」で行う
    # （``【添付資料】<元名>`` マーカーの存在チェック）。以前の「メインの管理
    # 番号が処理済みなら添付もスキップ」方式は、(1) メイン処理後に添付だけ
    # 後から Drive に追加されたケース、(2) メイン記録後・添付コピー前の
    # クラッシュ再実行、のどちらでも添付資料が **恒久ロスト** する欠陥があった。
    # 管理番号なしスキップは従来通り（出力先を解決できないため）。
    recorded_attachments = sheets_client.get_recorded_attachment_names(
        sheet_name=profile.output_sheet_name,
    )
    # 入力フォルダのメイン全件（処理済みかどうかを問わない）。添付資料ごとに、
    # 出力一覧の修正前の形式の行をメイン X-0 の行として信用してよいかを保存する。
    input_mains = run_common.InputMains(f["name"] for f in main_files)
    attachment_records: list[dict] = []
    for pdf_file in attachment_files:
        file_name = pdf_file["name"]
        mgmt_num = extract_management_number(file_name)
        if not mgmt_num:
            logger.warning(
                f"管理番号をファイル名から抽出できないため添付資料をスキップ"
                f"（先頭が 256-16-1 のような管理番号でない）: {file_name}"
            )
            continue
        if f"【添付資料】{file_name}" in recorded_attachments:
            logger.info(
                f"記録済みのため添付資料をスキップ: {mgmt_num} ({file_name})"
            )
            continue
        attachment_records.append(_attachment_record(pdf_file, input_mains))

    items: list[dict] = []
    skip_extract_fail = 0  # M-2: テキスト抽出失敗を可視化
    skip_download_error = 0

    workers = (
        download_workers if download_workers is not None
        else config.STEP1_DOWNLOAD_WORKERS
    )
    if workers > 1 and len(targets) > 1:
        # 並列パス: ダウンロード + 抽出は I/O バウンドで、逐次だと 1000 件で
        # 15〜50 分かかる。``executor.map`` は **投入順に** 結果を yield する
        # ため items の順序は targets 順で決定的（``plan_batch_chunks`` の
        # チャンク境界が再走でも安定する）。カウンタ・skipped_records・items
        # への追記はこの消費ループ（メインスレッド）でのみ行う（ロック不要）。
        logger.info(f"Step 1: {workers} 並列でダウンロード + テキスト抽出")
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            for i, outcome in enumerate(
                executor.map(_prepare_one_target, targets), start=1,
            ):
                logger.info(f"[{i}/{len(targets)}] {outcome['file_name']}")
                _consume_prepare_outcome(
                    outcome, items, skipped_records, logger,
                )
                if outcome["status"] == "empty_text":
                    skip_extract_fail += 1
                elif outcome["status"] == "error":
                    skip_download_error += 1
        except RefreshError:
            # Google 認証の恒久失敗（トークン失効/取り消し）。以降の全 item も
            # 必ず同じエラーになるため即停止する（fail-fast、P-024 と同方針）。
            # 残りの未実行タスクはキャンセルして速やかに抜ける。
            executor.shutdown(wait=False, cancel_futures=True)
            logger.error(
                "Google 認証エラー（OAuth トークン失効の可能性）を検知。"
                "GOOGLE_OAUTH_TOKEN_JSON を再発行して再実行してください。"
            )
            raise
        finally:
            executor.shutdown(wait=True)
    else:
        # 逐次パス（既定）: 従来と同一の挙動・同一のログ形式。
        for i, pdf_file in enumerate(targets, start=1):
            logger.info(f"[{i}/{len(targets)}] {pdf_file['name']}")
            try:
                outcome = _prepare_one_target(pdf_file)
            except RefreshError:
                logger.error(
                    "Google 認証エラー（OAuth トークン失効の可能性）を検知。"
                    "GOOGLE_OAUTH_TOKEN_JSON を再発行して再実行してください。"
                )
                raise
            _consume_prepare_outcome(outcome, items, skipped_records, logger)
            if outcome["status"] == "empty_text":
                skip_extract_fail += 1
            elif outcome["status"] == "error":
                skip_download_error += 1

    skips_file = LOGS_DIR / "batch_step1_skips.json"
    # 新規対象があるのに 1 件も準備できず、取得・読み込みのエラーを含む場合は
    # 異常（ネットワーク断・権限剥奪・全 PDF 破損など系統的な障害の兆候）。
    # 「0 件投入 → 成功 0 件で緑終了」という無言の空振りを防ぎ、loud に停止
    # する（P-001）。文字を読み取れず PDF ごと渡すにも大きすぎるだけの PDF
    # （抽出失敗）は、その PDF 固有の恒久的な状態なので止めない（通常モードと
    # 同じく警告してスキップ。止めると、その 1 件のせいで添付資料のコピーも
    # 含めて毎回の実行が止まり続ける）。
    if targets and not items and skip_download_error:
        _atomic_write_json(skips_file, skipped_records)
        example = next(
            (r for r in skipped_records
             if r.get("reason") == "download_or_parse_error"),
            None,
        )
        raise BatchStateError(
            f"Step 1: 新規対象 {len(targets)} 件すべての準備に失敗しました"
            f"（取得エラー {skip_download_error} / 抽出失敗 {skip_extract_fail}）。"
            f"Drive の共有設定・ネットワーク・PDF の破損を確認してください"
            + (
                f"（例: {example['file_name']}: {example['error']}）"
                if example else ""
            )
            + "。"
        )

    logger.info(
        f"Step 1完了: メイン {len(items)}件が処理可能 / "
        f"添付資料 {len(attachment_records)}件をパススルー予約 / "
        f"スキップ内訳 (管理番号なし {skip_no_number}, 処理済み {skip_processed}, "
        f"抽出失敗 {skip_extract_fail}, 取得エラー {skip_download_error})"
    )

    # 準備データをJSONに保存（Step 4でも使用）
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    prep_file = LOGS_DIR / "batch_prep.json"
    # CB-1 対策: pdf_text を **保存する**。これがないと step=submit を別 GHA
    # 実行で行うとき Batch API に空 prompt を投げてしまう（過去バグ）。
    # 1000 PDF × 30KB ≒ 30MB。許容範囲。
    _atomic_write_json(prep_file, items)
    logger.info(f"準備データ保存: {prep_file} ({len(items)} items, pdf_text 含む)")

    # 添付資料の情報を別ファイルに保存（既存の prep 形式を壊さない）。
    # Step4 がこのファイルを読み、メインと同じフォルダへコピーする。
    attachments_file = LOGS_DIR / _BATCH_ATTACHMENTS_FILE
    _atomic_write_json(attachments_file, attachment_records)
    logger.info(f"添付資料データ保存: {attachments_file}")

    # M-2: スキップされた PDF の manifest を別ファイルに出力。1000 PDF 規模で
    # 何件がどの理由で消えたかを後追いできるようにする。
    _atomic_write_json(skips_file, skipped_records)
    logger.info(f"スキップ記録: {skips_file} ({len(skipped_records)} 件)")

    return items


def _persist_batch_ids(batch_ids: list[str]) -> None:
    """``logs/batch_id.txt`` にバッチ ID を 1 行 1 ID で atomic に書き出す。

    書き込みは ``.tmp`` → ``rename`` の atomic write で、書き込み途中
    クラッシュで空ファイル / 半端な内容を残さない（P-023 と同じ方針）。
    """
    batch_id_file = LOGS_DIR / "batch_id.txt"
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = batch_id_file.with_suffix(batch_id_file.suffix + ".tmp")
    tmp.write_text("\n".join(batch_ids) + "\n")
    tmp.replace(batch_id_file)


def _load_batch_ids_from_disk() -> list[str]:
    """``logs/batch_id.txt`` からバッチ ID リストを読む（1 行 1 ID）。"""
    batch_id_file = LOGS_DIR / "batch_id.txt"
    if not batch_id_file.exists():
        raise StepInputMissingError(
            f"{batch_id_file} がありません。--batch-id で回収対象のバッチ ID を"
            f"明示指定するか、--step all で最初から実行してください"
            f"（未回収バッチはスプレッドシートの "
            f"'{sheets_client.BATCH_STATE_SHEET_NAME}' タブでも確認できます）。"
        )
    return [
        line.strip()
        for line in batch_id_file.read_text().splitlines()
        if line.strip()
    ]


def step2_submit_batch(
    items: list[dict],
    state_target: str | None = None,
) -> list[str]:
    """Step 2: Batch API送信（サイズ上限に応じて複数バッチへ自動分割）。

    チャンク分割:
        Anthropic Batch API の上限（100k リクエスト / 256MB per バッチ）に
        収まるよう ``comment_generator.plan_batch_chunks`` で分割し、チャンク
        ごとに 1 バッチとして送信する（通常規模では 1 バッチのまま）。

    バッチID永続化（CB-2 / 再開可能性）:
        Anthropic Batch API は **29 日間** 結果を保持する。``step3`` 以降で
        一過性エラー / GHA タイムアウト / プロセス強制終了などで落ちても、
        ``logs/batch_id.txt``（1 行 1 ID）を読み戻して
        ``python -m src.batch_main --step results --batch-id <id[,id2...]>`` で
        結果取得フェーズから再開できる（既にバッチは Anthropic 側で課金確定済み）。
        GHA は ``logs/`` を ``actions/upload-artifact`` で 30 日保管するため、
        Job が失敗してもアーティファクトから batch_id を取り出せる。

    バッチ状態のスプレッドシート記録（二重課金防止）:
        GHA ランナーは ephemeral のため、``batch_id.txt`` はジョブ kill 後の
        再実行では存在しない。``state_target``（出力一覧シート名）を渡すと、
        投入したバッチ ID をスプレッドシートの ``_バッチ管理`` タブにも記録し、
        次回 ``step=all`` 実行が未回収バッチを検知して **再投入せず回収から
        再開** できるようにする。記録失敗はランを止めない（fail-soft、
        ``batch_id.txt`` + アーティファクトの復旧経路は残る）。

    Args:
        items: step1_prepareの戻り値
        state_target: バッチ状態記録用の出力一覧シート名（None なら記録しない）

    Returns:
        バッチIDのリスト（分割なしなら 1 要素）
    """
    logger = setup_logging()
    logger.info("=== Step 2: Batch API送信 ===")

    chunks = comment_generator.plan_batch_chunks(items)
    batch_ids: list[str] = []
    for idx, chunk in enumerate(chunks, start=1):
        if len(chunks) > 1:
            logger.info(f"--- バッチ {idx}/{len(chunks)} ({len(chunk)}件) ---")
        batch_id = comment_generator.submit_batch(chunk)
        batch_ids.append(batch_id)

        # 送信のたびに永続化する（後続チャンクの送信失敗時も、送信済み分の
        # ID は disk / Sheets に残り回収可能にする）。
        _persist_batch_ids(batch_ids)
        if state_target:
            try:
                sheets_client.append_batch_record(
                    state_target, batch_id, sheets_client.BATCH_STATE_SUBMITTED,
                )
            except Exception as e:
                logger.warning(
                    f"バッチ状態のスプレッドシート記録に失敗"
                    f"（batch_id.txt とアーティファクトから復旧可能）: {e}"
                )

    logger.info(
        f"バッチID保存: {LOGS_DIR / 'batch_id.txt'} → {batch_ids} "
        f"（29日間 Anthropic 側で保持。--step results --batch-id "
        f"{','.join(batch_ids)} で再開可能）"
    )
    return batch_ids


# step3 の既定最大待機（秒）。Anthropic Batch の処理窓は最大 24h だが、GHA の
# ジョブ上限は 6h（timeout-minutes: 360）のため、24h 待つ設定はジョブ kill
# （ログ・アーティファクト保全はされるが exit 経路を通らない）で終わるだけ。
# 5h で自発的にタイムアウトさせ、明確なメッセージと共に非ゼロ終了する。
# 投入済みバッチは ``_バッチ管理`` タブに記録済みなので、次の ``step=all``
# 再実行が自動で回収から再開する（再投入・二重課金なし）。
_DEFAULT_POLL_MAX_WAIT_SECONDS = 5 * 60 * 60

# Anthropic が Batch の結果を保持する期間（作成から 29 日）。未回収のバッチが
# 見つからないとき、これより新しければ「期限切れ」とは決めつけない。
_BATCH_RESULTS_RETENTION = timedelta(days=29)

# ポーリング残量計算の最小フロア（秒）。deadline を過ぎていても 0 を渡すと
# ポーリングが一度も試行されずに即タイムアウトしてしまうため、最低 60 秒は
# 確保する（step3_wait_and_get_results / _resume_open_batches の per-batch
# 計算と同じフロア）。
_MIN_POLL_SECONDS = 60


def _remaining_seconds(deadline: float) -> int:
    """``deadline``（``time.monotonic()`` 基準）までの残り秒数を返す。

    ``run()`` は ``_resume_open_batches`` と ``_collect_results_for_batches``
    の両方にポーリング予算を渡すが、両者に ``poll_max_seconds`` を独立に
    満額渡すと合計待機が GHA の 6h ジョブ上限を超えてジョブ kill される
    （resume の回収と新規バッチの回収は同じランの中で直列に起きるため、
    本来は 1 つの予算を分け合うべき）。``run()`` が 1 本の deadline を持ち、
    本関数経由で「その時点で残っている予算」を都度計算して渡す。
    """
    return max(int(deadline - time.monotonic()), _MIN_POLL_SECONDS)


def step3_wait_and_get_results(
    batch_id: str,
    poll_interval: int = 60,
    max_wait: int = _DEFAULT_POLL_MAX_WAIT_SECONDS,
) -> dict[str, dict[str, str]]:
    """Step 3: バッチ結果をポーリングで取得する（構造化出力をパース済み）。

    多層防御の例外耐性:
        本番 GHA ラン（run_id=26811653746, 3h22m）で、3 時間ポーリングの最後に
        ``get_batch_status`` 内の ``client.messages.batches.retrieve(batch_id)`` が
        503 ``overloaded_error`` を返し、リトライされず即 Traceback。3 時間の
        待機が水の泡になった。対策は二段構え：
            1. ``comment_generator.get_batch_status`` 内で一過性エラーを
               指数バックオフリトライ（既定 5 回）。
            2. **更にその上**、本ループでも一過性例外を捕捉して
               ``poll_interval`` 待って continue する。1 関数のリトライ上限を
               超えても、ポーリングそのものは継続できるようにする。
               ``PermanentRunFailureError`` と ``anthropic.NotFoundError``
               （バッチが存在しない）だけは即 raise（fail-fast、PR #46 と
               同じ方針）。``max_wait`` の制限は維持。

    Args:
        batch_id: バッチID
        poll_interval: ポーリング間隔（秒）
        max_wait: 最大待機時間（秒）

    Returns:
        ``{custom_id: {clinic_name, person_name, sample_title, comment}}``
    """
    logger = setup_logging()
    logger.info(f"=== Step 3: バッチ結果取得 (ID: {batch_id}) ===")

    elapsed = 0
    while elapsed < max_wait:
        try:
            status = comment_generator.get_batch_status(batch_id)
        except (PermanentRunFailureError, anthropic.NotFoundError):
            # 恒久エラー（残高不足/認証/権限）と「バッチが存在しない」（404:
            # batch_id の入力ミス / 29 日の保持期限切れ）は待っても直らない。
            # 即 raise して呼び出し側に判断させる（PR #46 / lessons P-024。
            # NotFound は回収時は入力エラー、自動レジュームでは期限切れ扱い）。
            raise
        except Exception as e:
            # 一過性エラーが内側のリトライ上限を超えて漏れてきたケース。
            # ループそのものは続行する（多層防御）。warning ログを出し、
            # ``poll_interval`` 待ってから次イテレーションへ。
            logger.warning(
                f"バッチ状態取得が一過性失敗（リトライ済み）。"
                f"{poll_interval}秒後に再試行します: {e}"
            )
            time.sleep(poll_interval)
            elapsed += poll_interval
            continue

        logger.info(f"バッチステータス: {status['status']} ({status['request_counts']})")

        if status["status"] == "ended":
            break

        time.sleep(poll_interval)
        elapsed += poll_interval

    if elapsed >= max_wait:
        logger.error(
            f"バッチ結果待機タイムアウト ({max_wait}秒)。バッチは Anthropic 側で"
            f"処理継続中です（29日間保持・追加課金なし）。次回の step=all 実行が"
            f"未回収バッチ ({batch_id}) を自動検知して回収から再開します"
            f"（または --step results --batch-id {batch_id} で手動回収）。"
        )
        raise BatchStillProcessingError(
            f"Batch（{batch_id}）が {max_wait // 60} 分待っても終わりませんでした。"
            f"Anthropic 側で処理は続いており、追加の料金はかかりません。しばらく"
            f"（目安 1〜数時間）おいてから同じ設定で再実行すると、再投入せずに"
            f"このバッチの結果を回収して続きから処理します。"
        )

    results, failed_ids = comment_generator.get_batch_results(batch_id)
    logger.info(
        f"Step 3完了: {len(results)}件成功"
        + (f", {len(failed_ids)}件失敗 ({', '.join(failed_ids)})" if failed_ids else "")
    )
    # CB-2: step4 を別 GHA 実行から呼ぶケースに備えて結果を永続化する。
    _save_results_to_disk(results)
    logger.info(f"バッチ結果保存: {LOGS_DIR / _BATCH_RESULTS_FILE}")
    return results


def _collect_results_for_batches(
    batch_ids: list[str],
    poll_max_seconds: int = _DEFAULT_POLL_MAX_WAIT_SECONDS,
) -> dict[str, dict[str, str]]:
    """複数バッチの結果を順に回収し、マージした results を返す。

    チャンク分割送信（``step2_submit_batch``）に対応する回収側。custom_id は
    Drive file id 由来でバッチ間で衝突しないため、単純マージでよい。マージ後の
    全体を ``batch_results.json`` に保存し直す（step4 の disk 復元用）。

    ``poll_max_seconds`` は **全体** の残り時間として扱う（バッチごとに満額
    待つと GHA の 6h を超えるため）。
    """
    logger = setup_logging()
    merged: dict[str, dict[str, str]] = {}
    deadline = time.monotonic() + poll_max_seconds
    for idx, batch_id in enumerate(batch_ids, start=1):
        if len(batch_ids) > 1:
            logger.info(f"--- バッチ回収 {idx}/{len(batch_ids)}: {batch_id} ---")
        remaining = max(int(deadline - time.monotonic()), 60)
        try:
            merged.update(step3_wait_and_get_results(batch_id, max_wait=remaining))
        except anthropic.NotFoundError:
            raise OperatorInputError(
                f"バッチ ID「{batch_id}」が Anthropic 側に見つかりません（入力ミス、"
                f"または投入から29日以上経過して結果が削除済み）。batch_id 欄の値"
                f"（msgbatch_ で始まる ID）を確認して再実行してください。結果が"
                f"削除済みの場合は、batch_id を空にして step=all で実行すると、"
                f"未処理の PDF があらためて投入されます。"
            ) from None
    if len(batch_ids) > 1:
        _save_results_to_disk(merged)
        logger.info(
            f"複数バッチの結果をマージして保存: {len(merged)}件 "
            f"({len(batch_ids)}バッチ)"
        )
    return merged


# ── Batch で結果が得られなかった item の通常モード再生成（Step 4） ──
# Batch の失敗・期限切れ・使えない出力（max_tokens / refusal / コメントが空
# または極端に短い）は results に無く、以前は「コメント未取得」のまま同じ
# ランでは再生成されなかった。Step 4 で通常モード（同期 API、既存の再試行
# つき）で生成し直す。通常料金（Batch の 2 倍）と時間がかかるため、件数と
# ランの deadline（P-033）で打ち切る。
_SYNC_FALLBACK_MAX_ITEMS = 30


class _SyncFallback:
    """Batch 結果の無い item を通常モードで生成し直す（件数・期限つき）。

    残高不足・認証エラー（``PermanentRunFailureError``）を受けたら ``halted``
    に保持して以降は API を呼ばない。Step 4 は取得済み分の PDF 化を続け、
    完了マーカーを書いてから ``halted`` を送出する。
    """

    def __init__(self, deadline: float | None) -> None:
        # deadline が None なら生成し直しをしない。手動の --step pdfs / 回収・
        # レジュームでは、まだ読み込んでいない別バッチの item（Batch 側で課金
        # 済み）まで通常料金で作り直してしまい得るため、step=all でこの実行が
        # 投入した分の結果を全部読み込んだときだけ使う。
        self.deadline = deadline
        self.attempted = 0
        self.halted: PermanentRunFailureError | None = None
        self._limit_warned = False

    def generate(self, item: dict, logger: Any) -> dict[str, str] | None:
        """item のコメントを生成して返す。生成しない / できないときは None。"""
        if self.deadline is None or self.halted is not None:
            return None
        if not (item.get("pdf_text") or item.get("pdf_base64")):
            # Drive 再走査で作った回収用 item（本文なし）。未記録のまま残せば
            # 同じ step=all ランの step1 が再投入する（P-030）。
            return None
        if (
            self.attempted >= _SYNC_FALLBACK_MAX_ITEMS
            or time.monotonic() > self.deadline
        ):
            if not self._limit_warned:
                self._limit_warned = True
                logger.warning(
                    f"通常モードでの生成し直しは件数（{_SYNC_FALLBACK_MAX_ITEMS}件）"
                    f"または実行時間の上限に達しました。残りは「コメント未取得」の"
                    f"ままにします（出力一覧シートに記録されないため、次回の実行で"
                    f"あらためて処理されます）。"
                )
            return None
        self.attempted += 1
        file_name = item.get("pdf_file_name", "")
        logger.info(
            f"Batch でコメントを取得できなかったため、通常モードで生成し直します: "
            f"{file_name}"
        )
        try:
            return comment_generator.generate_comment_with_metadata(
                pdf_text=item.get("pdf_text", ""),
                pdf_filename=file_name,
                pdf_base64=item.get("pdf_base64"),
            )
        except PermanentRunFailureError as e:
            # P-024: 例外クラスは直接 import したものを使う（モック耐性）。
            self.halted = e
            logger.error(
                f"AI の残高不足または認証エラーのため、通常モードでの生成し直しを"
                f"中止します。Batch で取得済みのコメントは PDF 化を続け、最後に"
                f"エラーで停止します: {e}"
            )
            return None
        except Exception as e:
            logger.error(f"通常モードでの生成し直しに失敗: {file_name} - {e}")
            return None


def step4_generate_pdfs(
    profile: ProfileConfig | RunConfig,
    results: dict[str, dict[str, str]],
    items: list[dict] | None = None,
    fallback_deadline: float | None = None,
) -> None:
    """Step 4: PDF生成 → Drive保存 → 出力一覧シート追記。

    Batch 結果の無い item（失敗・期限切れ・使えない出力）は ``_SyncFallback``
    で通常モードにより生成し直す（最大 ``_SYNC_FALLBACK_MAX_ITEMS`` 件、
    ``fallback_deadline``（``time.monotonic()`` 基準）まで）。残高不足・認証
    エラーで中止した場合は、取得済み分の PDF 化と完了マーカーの後に
    ``PermanentRunFailureError`` を送出する。

    添付資料パススルー対応:
        メイン PDF の結果処理ループで管理番号 → ``(医院名, 個人名)`` の対応表
        を構築する。ループ後、``batch_attachments.json`` を読み、各添付資料
        （``X-1``…）をメイン（``X-0``）の対応表、無ければ出力一覧シートの
        記録済みメインで引いて、メインと同じ ``<医院名>/<個人名>/``
        フォルダへ元ファイル名のままコピーし、出力一覧シートに記録する
        （lessons.md P-016）。メインが見つからない添付資料は「添付保留」
        （エラーではない）として残す。``batch_attachments.json`` が存在
        しない（添付資料ゼロ）場合は何もしない。

    Args:
        profile: 実行時設定（``ProfileConfig`` または ``RunConfig``）
        results: ``{custom_id: {clinic_name, person_name, sample_title, comment}}``
        items: 準備データ（Noneの場合はファイルから読み込み）
        fallback_deadline: 通常モード再生成の期限。None なら生成し直しをしない
            （step=all の新規投入分以外。``_SyncFallback`` 参照）
    """
    logger = setup_logging()
    logger.info("=== Step 4: PDF生成 & Drive保存 ===")

    ensure_fonts()

    if items is None:
        items = _resolve_items_for_step4(profile)

    # CB-4: バッチ結果があるのに処理対象 items を 1 件も解決できないのは異常
    # （別ジョブで死んだ回収で batch_prep.json が無く Drive 再走査も 0 件、
    # プロファイル / 対象フォルダの取り違え等）。黙って「成功 0 件」を書くと回収
    # 失敗が隠れてしまうため、ここで loud に停止する（無言の no-op を撲滅）。
    if results and not items:
        raise BatchStateError(
            "step4: バッチ結果は存在しますが処理対象 items を 1 件も解決できません"
            "（batch_prep.json も Drive 再走査も 0 件）。プロファイル / 対象フォルダが"
            "バッチ投入時と一致しているか確認してください（無言の成功 0 件を防止）。"
        )

    # CB-3: Step4 開始時に **再度** 処理済み管理番号をスナップショットする。
    # Step1 のスナップショット (`processed`) は items の決定に使ったが、
    # Step4 が途中クラッシュして再実行されたとき、前回 Step4 で書き込んだ行が
    # 加わって `processed` セットが拡大している可能性がある。Step1 を再実行
    # しない経路（--step pdfs 単独）でも、ここで再取得することで Drive/Sheets
    # の重複書き込みを防ぐ（P-023）。修正前の形式（管理番号を切り詰めて記録）の
    # 行に記録済みの PDF も含める（CB-3 スキップと結果なし分岐の両方で使う）。
    step4_processed = run_common.resolve_processed_keys(
        sheets_client, profile.output_sheet_name,
        [it.get("pdf_file_name", "") for it in items], logger,
    )
    if step4_processed:
        logger.info(
            f"Step4 開始時の処理済みスナップショット: "
            f"{len(step4_processed)} 件（重複処理を防ぐため）"
        )

    stats = {
        "success": 0, "error": 0, "missing": 0,
        "skip_already_processed": 0, "skip_unsubmitted": 0,
        "skip_attachment_pending": 0,
    }

    # 添付資料パススルー用の対応表。メイン PDF の処理ループで構築し、
    # ループ後に添付資料をこの表で引いて同じ出力フォルダへコピーする。
    # (医院番号, 医院名, 個人名) — 医院番号と医院名（AI 抽出の生の値）を別々
    # に保持し、添付資料アップロード時にメインと同じ
    # ``find_or_create_clinic_folder`` を通じて同じ医院フォルダ（医院番号で
    # 識別）に合流させる（P-019）。
    case_map: dict[str, tuple[str, str, str]] = {}

    # 医院フォルダURLシート（``<出力シート名>_医院``）への記録は
    # ClinicFolderRecorder が担う（記録済みスナップショット + 実行内重複防止）。
    clinic_recorder = run_common.ClinicFolderRecorder(
        sheets_client, profile.output_sheet_name,
    )

    # チームフォルダURLシート（``<出力シート名>_チーム``）への記録は
    # TeamFolderRecorder が担う（チーム事例の「チーム別」フォルダ保存、Phase 28）。
    team_recorder = run_common.TeamFolderRecorder(
        sheets_client, profile.output_sheet_name,
    )

    # 参加者マスターシートを Step4 開始時に 1 回だけ読み込む。医院名の標準化
    # （フォルダ命名・各種シート列）と Gmail 下書きの TO ルックアップを兼ねる
    # スナップショット。プロファイルモードはシート未作成なら自動作成（ヘッダー
    # のみ）+ 空リスト。target_folder モード（``master_sheet_strict=True``）は
    # 作成しない。メイン経路と添付資料経路（``_process_attachments``）で共有する
    # （毎回読まない）。``ProfileConfig`` は ``master_sheet_strict`` を持たない
    # ので getattr で fallback（後方互換）。
    master_strict = getattr(profile, "master_sheet_strict", False)
    master_records: list[MasterRecord] = sheets_client.read_master_records(
        sheet_name=profile.master_sheet_name,
        create_if_missing=not master_strict,
    )
    # target_folder モードのタブ有無・件数は resolve_run_config の事前チェックで
    # 確認済み。ここで空なのは実行中に削除 / 空にされた場合だけ（停止。
    # マーカー等は書かず、main() が理由を表示する）。
    run_common.require_non_empty_master(
        master_records, profile.master_sheet_name, master_strict, logger,
    )
    # 添付資料の予約と、その出力先・重複判定に使う出力一覧のスナップショットは
    # 書き込みを始める前に読む（通常モードと同じ順序。読み取りに失敗しても
    # 記録の途中では止まらず、何も書かずに止まる）。
    attachment_records = _load_attachment_records()
    recorded_mains = RecordedMains(exact={}, legacy={})
    recorded_attachments: set[str] = set()
    if attachment_records:
        recorded_mains = sheets_client.get_recorded_main_destinations(
            sheet_name=profile.output_sheet_name,
        )
        recorded_attachments = sheets_client.get_recorded_attachment_names(
            sheet_name=profile.output_sheet_name,
        )

    # Gmail 下書きは Step4 末尾でまとめて作成する（同じメールアドレスを持つ
    # 複数 PDF を 1 通に集約するため）。ループ中は draft_items に蓄積するだけ。
    # PDF ファイルは集約まで生存させる必要があるので session_outputs_dir に書く。
    session_outputs_dir = Path(tempfile.mkdtemp(prefix="aicomment_batch_outputs_"))
    draft_items: list[dict[str, Any]] = []

    # Gmail 下書きが OFF のときは、出力 PDF を集約下書きまで保持する必要が
    # 無い。アップロード成功のたびにサブディレクトリを即削除し、1000 件 ×
    # 数 MB の結合 PDF が /tmp に滞留してディスクを圧迫するのを防ぐ
    # （長時間・大量ラン対策）。ON のときは従来通り集約添付まで保持する。
    keep_outputs = config.ENABLE_GMAIL_DRAFTS

    # Batch 結果の無い item を通常モードで生成し直す（件数・期限つき）。
    fallback = _SyncFallback(fallback_deadline)
    # Google 認証の恒久失敗（OAuth トークン失効）で止めたときの停止理由。
    google_halt: PermanentRunFailureError | None = None

    # 一時ディレクトリの掃除は mkdtemp 直後からの try/finally で保証する。
    # 以前は末尾のドラフト作成呼び出しだけを finally が包んでおり、メイン
    # ループ・添付経路の per-item try に包まれていない箇所（disk 由来 JSON の
    # 不正・results のフィールド欠落など）で例外が出ると rmtree に到達せず、
    # ローカル/Codespaces の反復実行で一時ディレクトリが蓄積した。
    try:

        for item in items:
            custom_id = item["custom_id"]
            pdf_file_name = item.get("pdf_file_name", "")
            # mgmt_num はどちらの分岐（results 有無）でも必要なため先に抽出する。
            mgmt_num = extract_management_number(pdf_file_name)

            meta = results.get(custom_id)
            if meta is None:
                # results に無い item は 3 通りに分類する。回収実行
                # （``--step results --batch-id`` / 自動レジューム）では items が
                # ``reconstruct_items_from_drive`` による Drive 全件再走査で作られる
                # ため、「今回のバッチには含まれない過去処理済み PDF」や「そもそも
                # 投入されなかった PDF」が items に混入する。これらを無条件で
                # missing 扱いすると、1000 件規模の回収実行で無関係な PDF が大量に
                # 「コメント未取得」警告 + missing 集計され、完了マーカーの
                # 「未取得 N 件」が実態と乖離する（過去に処理済みなのに「未取得」に
                # 見える）。
                if mgmt_num and mgmt_num in step4_processed:
                    # 過去ラン（または今回の別バッチ）で処理済み。CB-3 と同じ判定
                    # だが結果を伴わないため per-item ログは出さない（回収実行での
                    # ログ洪水を防ぐ）。
                    stats["skip_already_processed"] += 1
                    continue
                if not mgmt_num:
                    # 管理番号を抽出できないファイル（Drive 再走査でのみ発生し得る。
                    # step1 の通常経路では select_new_targets が事前に除外済み）。
                    logger.info(
                        f"未投入ファイルをスキップ（管理番号抽出不可のため投入対象"
                        f"外だった可能性）: {pdf_file_name}"
                    )
                    stats["skip_unsubmitted"] += 1
                    continue
                # 投入されたはずなのに結果が無い（Batch の失敗・期限切れ・使えない
                # 出力）。通常モードで生成し直し、できなければ真の missing。
                meta = fallback.generate(item, logger)
                if meta is None:
                    logger.warning(f"コメント未取得: {custom_id} ({pdf_file_name})")
                    stats["missing"] += 1
                    continue

            # results は通常 ``_parse_extraction`` が全フィールドを保証するが、
            # 回収経路では disk（``batch_results.json``）から読むため、旧形式・
            # 手編集のファイルだとフィールドが欠落し得る。KeyError で per-item
            # try の外から抜けてラン全体が死なないよう .get で防御する。
            clinic_name_from_ai = meta.get("clinic_name", "") or "unknown_clinic"
            sample_title = (
                meta.get("sample_title", "") or Path(pdf_file_name).stem or "untitled"
            )
            comment = meta.get("comment", "")
            if not comment:
                # comment 欠落/空はこの item の恒久異常（コメントページを空で
                # 作らない）。per-item エラーとして計上し続行する。
                logger.error(
                    f"バッチ結果に comment がありません（disk 上の "
                    f"batch_results.json が不正な可能性）: {custom_id} "
                    f"({pdf_file_name})"
                )
                stats["error"] += 1
                continue

            # 医院番号（管理番号の先頭セグメント）を抽出する。医院フォルダの識別
            # は医院番号のみで行うため（P-019）、医院番号と医院名を別々に
            # ``upload_pdf_to_clinic_person`` に渡す。医院番号が空の場合は
            # ``find_or_create_clinic_folder`` 側で旧来の名前ベース照合に
            # フォールバックする。
            clinic_number = extract_clinic_number(pdf_file_name)
            if not mgmt_num:
                logger.warning(
                    f"管理番号をファイル名から抽出できません"
                    f"（先頭が 256-16-0 / 256-04-03 / 001-01 のような管理番号でない）: "
                    f"{pdf_file_name}"
                )

            # 報告者名（個人フォルダ名）: チーム事例は参加者マスターの報告者、
            # それ以外は AI 抽出値。どちらも無ければ unknown_person（警告ログは
            # resolve_person_name 内）。CB-3 より前に決め、処理済みスキップの
            # メインでも添付資料の対応表がメインと同じ個人フォルダを指すようにする。
            person_name = run_common.resolve_person_name(
                sheets_client, master_records, pdf_file_name, mgmt_num,
                meta.get("person_name") or "", logger,
            )

            # CB-3: Step4 開始時のスナップショットに mgmt_num が含まれていれば
            # 前回 Step4 で処理済み（Drive アップロード + Sheets 追記 + 下書き想定）。
            # 再処理すると Drive / Sheets / Gmail で重複が出るためスキップ。
            # ただし case_map（添付資料パススルー用の対応表）には **登録する**。
            # 前回ランが「メイン記録後・添付コピー前」でクラッシュした場合、この
            # 登録が無いと添付資料が対応表を引けず恒久ロストになる（AI 抽出結果
            # ``meta`` はバッチ結果に残っているため、アップロードなしで医院名解決
            # だけ行える）。
            if mgmt_num and mgmt_num in step4_processed:
                logger.info(
                    f"Step4 スキップ（処理済み再実行検知）: {mgmt_num} "
                    f"({pdf_file_name})"
                )
                resolved_name, _ = run_common.resolve_clinic_name(
                    sheets_client, master_records,
                    extract_clinic_number(pdf_file_name), clinic_name_from_ai,
                    logger,
                )
                case_map[mgmt_num] = (
                    extract_clinic_number(pdf_file_name), resolved_name, person_name
                )
                stats["skip_already_processed"] += 1
                continue

            # 医院名は参加者マスターの標準表記を最優先、未登録なら AI 抽出値で
            # 代用（警告ログは resolve_clinic_name 内）。以後すべての医院名
            # 用途で ``clinic_name`` 変数を使う。
            clinic_name, clinic_name_is_authoritative = (
                run_common.resolve_clinic_name(
                    sheets_client, master_records,
                    clinic_number, clinic_name_from_ai, logger,
                )
            )

            output_filename = pdf_merger.make_output_filename(
                clinic_name, person_name, sample_title
            )

            try:
                pdf_data = drive_client.download_pdf(item["pdf_data_id"])

                # 中間ファイルは iteration スコープ、最終出力は session_outputs_dir
                # に書いてループ終了後の集約下書き作成まで生存させる。
                pdf_subdir = session_outputs_dir / f"main_{custom_id}"
                pdf_subdir.mkdir(parents=True, exist_ok=True)
                output_path = pdf_subdir / output_filename

                with tempfile.TemporaryDirectory() as tmpdir:
                    comment_page_path = Path(tmpdir) / "comment_page.pdf"
                    pdf_creator.create_comment_page(
                        comment=comment,
                        clinic_name=clinic_name,
                        person_name=person_name,
                        output_path=comment_page_path,
                    )

                    pdf_merger.merge_pdfs(
                        original_pdf_data=pdf_data,
                        comment_page_path=comment_page_path,
                        output_path=output_path,
                    )

                    upload_result = drive_client.upload_pdf_to_clinic_person(
                        file_path=output_path,
                        output_root_folder_id=profile.output_folder_id,
                        clinic_number=clinic_number,
                        clinic_name=clinic_name,
                        person_name=person_name,
                        file_name=output_filename,
                        # マスター由来の確定医院名なら既存フォルダ名も同期させる
                        clinic_name_authoritative=clinic_name_is_authoritative,
                    )

                    # チーム事例（チーム実践_ / チームMTG_）は、同じチームの
                    # 全メンバーのフォルダにも同じ PDF を配布する。シート記録
                    # より **前** に行う（配布失敗 → 記録なし → 再実行で配布
                    # からやり直し。逆順だと配布漏れが恒久化する、P-031）。
                    member_rows: list[dict[str, str]] = []
                    if is_team_filename(pdf_file_name):
                        team_members = run_common.distribute_team_copies(
                            drive_client, sheets_client, logger,
                            master_records=master_records,
                            reporter_mgmt_num=mgmt_num,
                            file_path=output_path,
                            file_name=output_filename,
                            output_folder_id=profile.output_folder_id,
                        )
                        # 医院/個人フォルダとは別に「チーム別/<所属チーム>/」
                        # フォルダにも 1 部保存し、チームフォルダURLシートに
                        # 記録する（チーム軸の出力面、Phase 28）。
                        team_result = run_common.distribute_to_team_folder(
                            drive_client, sheets_client, logger,
                            master_records=master_records,
                            reporter_mgmt_num=mgmt_num,
                            file_path=output_path,
                            file_name=output_filename,
                            output_folder_id=profile.output_folder_id,
                        )
                        if team_result is not None:
                            team_recorder.record(
                                team_result["team_name"],
                                team_result["team_folder_id"],
                            )
                        # メンバー分も出力一覧シートに記録する(報告者と同じ
                        # 管理番号・sample_name に【チーム配布】マーカーを付与し、
                        # 添付資料の【添付資料】マーカーと同じ見分け方にする)。
                        # 報告者の行と 1 回の追記でまとめて書く（下の
                        # append_output_record。一部の行だけ残る中途半端な記録を
                        # 作らない）。あわせてメンバーの医院フォルダも医院フォルダ
                        # URLシートに記録する（配布で新規作成された医院フォルダの
                        # URL がどのシートにも残らない欠落の解消。同一医院は
                        # ClinicFolderRecorder が 1 行にデデュープする）。
                        member_rows = [
                            {
                                "clinic_name": member["clinic_name"],
                                "person_name": member["person_name"],
                                "sample_name": f"【チーム配布】{sample_title}",
                                "drive_url": member["drive_url"],
                            }
                            for member in team_members
                        ]
                        for member in team_members:
                            clinic_recorder.record(
                                member["clinic_number"],
                                member["clinic_name"],
                                member["clinic_folder_id"],
                            )

                    # チーム事例はメンバーの行（member_rows）が先、報告者の行が最後。
                    sheets_client.append_output_record(
                        management_number=mgmt_num,
                        clinic_name=clinic_name,
                        person_name=person_name,
                        sample_name=sample_title,
                        drive_url=upload_result["webViewLink"],
                        sheet_name=profile.output_sheet_name,
                        source_file_name=pdf_file_name,
                        member_rows=member_rows,
                    )
                    # 医院フォルダURLシートに医院を記録（同一医院は 1 行のみ）。
                    clinic_recorder.record(
                        clinic_number, clinic_name,
                        upload_result["clinic_folder_id"],
                    )

                # Gmail 下書きはここで作らず draft_items に蓄積する。ループ終了後
                # にメールアドレスでグルーピングして 1 通にまとめる。
                _collect_draft_item_batch(
                    draft_items=draft_items,
                    master_records=master_records,
                    clinic_number=clinic_number,
                    person_name=person_name,
                    pdf_path=output_path,
                )

                # 添付資料パススルー用の対応表を構築。医院名は既にマスター標準化
                # 済みの値が入っているため、添付資料経路はこの表をそのまま再利用
                # すれば同じフォルダ・同じ列値になる。
                if mgmt_num:
                    case_map[mgmt_num] = (
                        clinic_number, clinic_name, person_name
                    )
                logger.info(
                    f"完了: {mgmt_num} / {mask_name(clinic_name)} / "
                    f"{mask_name(person_name)} / {sample_title}"
                )
                stats["success"] += 1

                # ドラフト OFF なら出力 PDF はもう不要（Drive 保存済み）。
                # 逐次削除してディスク滞留を防ぐ。
                if not keep_outputs:
                    shutil.rmtree(pdf_subdir, ignore_errors=True)

            except RefreshError as e:
                # Google 認証の恒久失敗。以降の Drive 操作もすべて失敗するため、
                # 1 件ずつのエラーにせず止める（通常モードと同じ）。中止マーカーを
                # 書いてから送出するので _mark_batches_done に進まず、次回の
                # step=all がこのバッチを再回収する（再投入・二重課金はしない）。
                google_halt = run_common.google_auth_halt(e)
                logger.error(str(google_halt))
                break

            except Exception as e:
                logger.error(
                    f"処理エラー: {custom_id} ({pdf_file_name}) - {e}",
                    exc_info=True,
                )
                stats["error"] += 1

        # ── 添付資料パススルー経路 ──
        # batch_attachments.json を読み、各添付資料（X-1…）をメイン（X-0）から
        # 解決して、メインと同じ出力フォルダへ元ファイル名のままコピーする。AI 処理
        # （Claude API / コメントページ生成 / 結合）は一切しない。ファイルが
        # 存在しない（添付資料ゼロ）場合は何もしない。添付資料 PDF も同じ
        # session_outputs_dir / draft_items に蓄積される（同じ個人宛グループに合流）。
        if google_halt is None:
            try:
                _process_attachments(
                    profile, attachment_records, recorded_mains,
                    recorded_attachments, case_map, stats, master_records,
                    session_outputs_dir, draft_items,
                    keep_outputs=keep_outputs,
                )
            except RefreshError as e:
                google_halt = run_common.google_auth_halt(e)
                logger.error(str(google_halt))

        # ── 集約下書き作成 ──
        # メイン + 添付資料経路で蓄積した draft_items をメールアドレスでグルーピング
        # し、グループごとに 1 通の Gmail 下書きを作成する。Gmail 下書きの ON/OFF
        # 判定は ``_create_grouped_drafts_for_batch`` 内で行う。一時ファイル削除は必ず行う。
        # Google 認証が切れていれば添付資料・下書きも必ず失敗するため行わない。
        if google_halt is None:
            _create_grouped_drafts_for_batch(draft_items)
        else:
            logger.warning(
                "Google 認証エラーのため、残りの添付資料のコピーと下書き作成を"
                "行わずに停止します"
            )
    finally:
        shutil.rmtree(session_outputs_dir, ignore_errors=True)

    total = stats["success"] + stats["error"] + stats["missing"]
    # 添付保留（メイン未処理の添付資料）はエラーではないため、件数があるときだけ
    # 別枠で示す。
    pending = stats["skip_attachment_pending"]
    pending_note = f" / 添付保留 {pending}件" if pending else ""
    if fallback.attempted:
        logger.info(
            f"通常モードでの生成し直し: {fallback.attempted}件を試行（上限 "
            f"{_SYNC_FALLBACK_MAX_ITEMS}件。結果は下の成功・未取得の件数に"
            f"含まれます）"
        )
    logger.info(
        f"Step 4完了: 成功 {stats['success']}/{total}件, "
        f"エラー {stats['error']}/{total}件, "
        f"未取得 {stats['missing']}/{total}件 "
        f"(処理済みスキップ {stats['skip_already_processed']}件, "
        f"未投入スキップ {stats['skip_unsubmitted']}件)"
        f"{pending_note}"
    )

    # 出力一覧シートの最終行に「完了」マーカーを 1 行追加（fail-soft）。
    # ラン停止時は通常モードと同じく「中止」マーカーにする。
    halted = google_halt or fallback.halted
    counts = (
        f"成功 {stats['success']}件 / "
        f"エラー {stats['error']}件 / "
        f"未取得 {stats['missing']}件"
        f"{pending_note}"
    )
    run_common.append_completion_marker_safe(
        sheets_client,
        profile.output_sheet_name,
        (
            f"中止（残高/認証/権限エラー） {counts} / 未処理あり・再実行が必要"
            if halted is not None else counts
        ),
        logger,
    )

    # 残高不足・認証エラー（Anthropic / Google）で止まっていたら、取得済み分の
    # PDF 化とマーカーを済ませた今、ランを失敗として止める（_mark_batches_done
    # に進まないため、次回の step=all が同じバッチを安全に再回収する）。
    if halted is not None:
        if google_halt is None:
            logger.error(
                permanent_failure_message(
                    processed=stats["success"], detail=str(halted),
                )
            )
        raise halted


def _collect_draft_item_batch(
    draft_items: list[dict[str, Any]],
    master_records: list[MasterRecord],
    clinic_number: str,
    person_name: str,
    pdf_path: Path,
) -> None:
    """Gmail 下書き用の (メール, 個人名, PDF) を ``draft_items`` に蓄積する。

    実装は ``run_common.collect_draft_item`` に委譲する（通常モードと共通、
    fail-soft）。
    """
    run_common.collect_draft_item(
        draft_items, master_records, sheets_client,
        clinic_number=clinic_number,
        person_name=person_name,
        pdf_path=pdf_path,
    )


def _create_grouped_drafts_for_batch(
    draft_items: list[dict[str, Any]],
) -> None:
    """``draft_items`` をメールアドレスでグループ化して下書きを作成する。

    実装は ``run_common.create_grouped_drafts`` に委譲する（通常モードと
    共通、P-023）。``gmail_client`` は呼び出し時のモジュール属性を渡す
    （テストのモジュールパッチを生かすため）。
    """
    run_common.create_grouped_drafts(draft_items, gmail_client)


def _load_attachment_records() -> list[dict]:
    """``batch_attachments.json``（step1 / Drive 再走査が予約した添付資料）を読む。

    ファイルが無ければ空リスト。壊れていれば復旧手順つきの ``BatchStateError``。
    """
    attachments_file = LOGS_DIR / _BATCH_ATTACHMENTS_FILE
    if not attachments_file.exists():
        return []
    try:
        records: list[dict] = json.loads(attachments_file.read_text())
    except json.JSONDecodeError as e:
        # atomic write（P-023）により通常は起きないが、手編集・部分コピー等で
        # 壊れた場合に生の Traceback で終わらせず、復旧手順つきで loud に停止
        # する（P-001）。
        raise BatchStateError(
            f"添付資料データが壊れています: {attachments_file}。"
            f"このファイルを削除するか、--step prepare を再実行して"
            f"作り直してください（元エラー: {e}）"
        ) from e
    return records


def _process_attachments(
    profile: ProfileConfig | RunConfig,
    attachment_records: list[dict],
    recorded_mains: RecordedMains,
    recorded_attachments: set[str],
    case_map: dict[str, tuple[str, str, str]],
    stats: dict[str, int],
    master_records: list[MasterRecord],
    session_outputs_dir: Path,
    draft_items: list[dict[str, Any]],
    keep_outputs: bool = True,
) -> None:
    """予約済みの添付資料を、メインと同じ出力先へコピーする。

    AI 処理（Claude API / コメントページ生成 / 結合）は一切しない。元 PDF の
    バイト列をそのまま再アップロードし、出力一覧シートに「【添付資料】<元名>」
    で記録する。出力先は添付資料（``X-1``…）のメイン（``X-0``）から
    ``run_common.resolve_attachment_case`` で解決する（この実行の ``case_map``
    → 出力一覧シートの記録済みメイン。修正前の形式の行は、レコードの
    ``pre_fix_row_trust`` が ``trusted`` のときだけ）。見つからない添付資料は「添付保留」
    （``stats['skip_attachment_pending']``、エラーではない）。

    出力一覧に記録済みの添付資料（``【添付資料】<元名>``）はコピーしない。
    回収（Drive 再走査）・``--step pdfs`` の再実行・旧バージョンの予約ファイル
    のどれで予約されていても、同じ添付資料を二重に記録しない（P-020 / P-031）。

    Args:
        profile: 実行時設定（出力フォルダ ID / シート名を参照）
        attachment_records: ``_load_attachment_records`` の結果
        recorded_mains: 出力一覧の記録済みメイン（Step4 開始時に読んだもの）
        recorded_attachments: 出力一覧の記録済み添付資料の実践事例名
            （``【添付資料】<元名>``。Step4 開始時に読んだもの）
        case_map: メイン処理で構築した管理番号 →
            ``(医院番号, 医院名, 個人名)`` の対応表
        stats: Step4 の統計 dict（``success`` / ``error`` /
            ``skip_attachment_pending`` をインプレース更新）
        master_records: Step4 開始時に読み込んだ参加者マスタースナップショット。
            メイン経路と共有する（毎回読まない）。
    """
    logger = setup_logging()
    if not attachment_records:
        logger.info("添付資料 0 件")
        return

    def _collect(clinic_number: str, person_name: str, pdf_path: Path) -> None:
        """添付資料経路の下書き蓄積（``draft_items`` / ``master_records`` を束縛）。"""
        _collect_draft_item_batch(
            draft_items=draft_items,
            master_records=master_records,
            clinic_number=clinic_number,
            person_name=person_name,
            pdf_path=pdf_path,
        )

    pending_records = [
        r for r in attachment_records
        if f"【添付資料】{r['file_name']}" not in recorded_attachments
    ]
    already = len(attachment_records) - len(pending_records)
    if already:
        logger.info(f"記録済みのため添付資料 {already}件をスキップ")

    logger.info(f"--- 添付資料パススルー: {len(pending_records)}件 ---")
    for record in pending_records:
        file_id = record["file_id"]
        file_name = record["file_name"]
        # 管理番号はファイル名から求め直す（旧バージョンが batch_attachments.json
        # に保存した切り詰めた値は使わない）。
        mgmt_num = extract_management_number(file_name)
        if not mgmt_num:
            logger.warning(
                f"管理番号をファイル名から抽出できないため添付資料をスキップ"
                f"（先頭が 256-16-1 のような管理番号でない）: {file_name}"
            )
            continue

        resolved = run_common.resolve_attachment_case(
            sheets_client, master_records, case_map, recorded_mains, mgmt_num,
            pre_fix_row_trust=_stored_pre_fix_row_trust(record),
        )
        if isinstance(resolved, run_common.AttachmentPending):
            run_common.log_attachment_pending(
                logger, mgmt_num, file_name, profile.output_sheet_name, resolved,
            )
            stats["skip_attachment_pending"] += 1
            continue

        clinic_number, clinic_name, person_name, authoritative = resolved
        run_common.passthrough_attachment(
            drive_module=drive_client,
            sheets_module=sheets_client,
            logger=logger,
            stats=stats,
            collect_draft=_collect,
            file_id=file_id,
            file_name=file_name,
            mgmt_num=mgmt_num,
            clinic_number=clinic_number,
            clinic_name=clinic_name,
            person_name=person_name,
            output_folder_id=profile.output_folder_id,
            output_sheet_name=profile.output_sheet_name,
            session_outputs_dir=session_outputs_dir,
            # マスター由来の確定名なら既存フォルダ名の同期を許可
            clinic_name_authoritative=authoritative,
        )
        # ドラフト OFF なら添付コピーの一時ファイルも逐次削除（ディスク滞留防止）。
        if not keep_outputs:
            shutil.rmtree(
                session_outputs_dir / f"attach_{file_id}", ignore_errors=True,
            )


def _has_queued_attachments() -> bool:
    """``batch_attachments.json`` にパススルー予約済みの添付資料があるか。"""
    return bool(_load_attachment_records())


def _mark_batches_done(target_sheet_name: str, batch_ids: list[str]) -> None:
    """回収が完了したバッチを ``_バッチ管理`` タブに記録する（fail-soft）。

    記録に失敗しても、次回 ``step=all`` が同じバッチを再回収するだけで、
    Step4 の CB-3 重複ガード（処理済み管理番号スキップ）により出力の重複は
    起きない（安全側に倒れる）。
    """
    logger = setup_logging()
    for bid in batch_ids:
        try:
            sheets_client.append_batch_record(
                target_sheet_name, bid, sheets_client.BATCH_STATE_DONE,
            )
        except Exception as e:
            logger.warning(
                f"バッチ回収完了の記録に失敗（次回実行で再回収されるが、"
                f"CB-3 重複ガードにより出力は重複しない）: {bid}: {e}"
            )


def _resume_open_batches(
    profile: ProfileConfig | RunConfig,
    poll_max_seconds: int = _DEFAULT_POLL_MAX_WAIT_SECONDS,
) -> None:
    """未回収バッチ（投入済み・回収未完了）を検知し、回収から再開する。

    ``step=all`` の冒頭で呼ぶ。GHA ランが step3/step4 の途中で kill された後の
    再実行は、GHA ランナーが ephemeral のため ``batch_id.txt`` を持たず、従来は
    全件を **再投入**（＝Anthropic への二重課金）していた。スプレッドシートの
    ``_バッチ管理`` タブから未回収バッチを検知し、再投入せず結果回収 → PDF 生成
    を先に完走させる。回収後は通常フロー（step1〜）に続き、回収分は出力一覧
    シート記録済みのため重複判定で自然にスキップされる。

    - バッチがまだ処理中 → ``step3`` のポーリングで待つ（タイムアウト時は
      非ゼロ終了し、次回実行が再び回収から再開する）
    - バッチが Anthropic 側に見つからない:
        - 投入から結果の保持期間（29 日）を過ぎている → ``期限切れ`` として
          記録し、警告を表示して先へ進む（該当分は再投入対象に戻る）
        - 保持期間内（または投入日時が分からない）→ 何も記録せずに停止する。
          API キーを別のワークスペースのものに変えた等で、まだ回収できる結果を
          捨てて投入し直す（二重課金）ことを防ぐ
    - ``_バッチ管理`` タブの読み取り失敗 → 停止する（「未回収なし」とみなして
      続けると、未回収バッチの item を再投入して二重課金になり得るため）
    """
    logger = setup_logging()
    # 読み取りに失敗したら止める（「未回収なし」とみなして続けると、この後の
    # step1 が未回収バッチの item を再投入して二重課金になり得る）。
    open_ids = sheets_client.get_open_batch_ids(profile.output_sheet_name)
    if not open_ids:
        return

    logger.warning(
        f"未回収バッチ {len(open_ids)} 件を検出: {open_ids}。"
        f"再投入せず結果回収から再開します（二重課金防止）。"
    )
    recovered: dict[str, dict[str, str]] = {}
    consumed: list[str] = []
    deadline = time.monotonic() + poll_max_seconds
    for bid in open_ids:
        remaining = max(int(deadline - time.monotonic()), 60)
        try:
            recovered.update(
                step3_wait_and_get_results(bid, max_wait=remaining)
            )
            consumed.append(bid)
        except anthropic.NotFoundError as e:
            submitted_at = sheets_client.get_batch_submitted_at(
                profile.output_sheet_name, bid,
            )
            if (
                submitted_at is None
                or datetime.now() - submitted_at < _BATCH_RESULTS_RETENTION
            ):
                when = (
                    f"{submitted_at:%Y-%m-%d} に投入" if submitted_at
                    else "投入日時不明"
                )
                raise BatchStateError(
                    f"未回収のバッチ {bid}（{when}）が Anthropic 側に見つかりません。"
                    f"結果の保持期間（29 日）内のバッチが見つからないのは、"
                    f"ANTHROPIC_API_KEY が別のワークスペースのキーに変わった場合など"
                    f"です。元のキーに戻して同じ設定で再実行すると、投入し直さずに"
                    f"結果を回収します（二重に支払わないよう、このまま投入し直す"
                    f"ことはしません）。バッチを削除した等で回収できないと分かって"
                    f"いる場合は、スプレッドシートの「{sheets_client.BATCH_STATE_SHEET_NAME}」"
                    f"タブに「（今の日時） / {profile.output_sheet_name} / {bid} / "
                    f"{sheets_client.BATCH_STATE_EXPIRED}」の 4 列の行を追加してから"
                    f"再実行してください。"
                ) from e
            report_warning(
                "保持期間を過ぎた未回収のバッチを処理し直します",
                f"バッチ {bid}（{submitted_at:%Y-%m-%d} に投入）は、結果の保持期間"
                f"（29 日）を過ぎて回収できません。回収できないものとして記録し、"
                f"未処理分はこの後の通常フローで投入し直します。",
                logger,
            )
            try:
                sheets_client.append_batch_record(
                    profile.output_sheet_name, bid,
                    sheets_client.BATCH_STATE_EXPIRED,
                )
            except Exception as e:
                logger.warning(f"期限切れバッチの記録に失敗: {bid}: {e}")

    if recovered:
        # 回収では通常モードでの生成し直しはしない（結果の無い item は出力一覧に
        # 記録されないため、この後の step1 が Batch で投入し直す）。
        step4_generate_pdfs(profile, recovered, items=None)
    _mark_batches_done(profile.output_sheet_name, consumed)
    logger.info(
        f"未回収バッチの回収が完了 ({len(consumed)}/{len(open_ids)}件)。"
        f"通常フローに続きます。"
    )


def run(
    batch_mode: bool = True,
    test_count: int = 0,
    batch_id: str | None = None,
    step: str = "all",
    profile_name: str | None = None,
    target_folder: str | None = None,
    poll_max_minutes: int = 300,
) -> None:
    """Batchモードのメイン処理。

    Args:
        batch_mode: Batch API使用（Falseなら通常モードにフォールバック）
        test_count: 新規 PDF を N 件まで処理（0=全件）。重複・管理番号なしを
            除外した「処理対象の新規 PDF」に対して適用される。
        batch_id: 既存のバッチID（Step 3から再開する場合）。チャンク分割で
            複数バッチになった場合はカンマ区切りで複数指定できる。
        step: 実行するステップ ("all", "prepare", "submit", "results", "pdfs")
        profile_name: プロファイル名（``profiles/<name>.yaml``）。
            省略時かつ ``target_folder`` も無指定なら ``jissen_default``。
        target_folder: フォルダ自動検出モードのフォルダ名。
            ``__list__`` 指定時は候補列挙のみ行い即 return。
        poll_max_minutes: step3 ポーリングの最大待機（分）。GHA の 6h 上限内で
            自発的にタイムアウトさせるための値（既定 300 分 = 5h）。
    """
    logger = setup_logging()
    logger.info("=== じっせん君コメントシステム（Batchモード）開始 ===")

    if target_folder and discover.clean_cli_text(target_folder) == "__list__":
        discover.handle_list_mode(logger)
        return

    if not batch_mode:
        from src.main import run as run_normal
        run_normal(
            test_count=test_count,
            profile_name=profile_name,
            target_folder=target_folder,
        )
        return

    # Anthropic を使う step は、API キー未設定なら Drive/Sheets に触れる前に停止。
    if step in ("all", "prepare", "submit", "results"):
        run_common.require_anthropic_api_key()

    cfg = discover.resolve_run_config(profile_name, target_folder)
    logger.info(cfg.display_name)

    items: list[dict] | None = None
    results: dict[str, dict[str, str]] | None = None
    batch_ids: list[str] = (
        [b.strip() for b in batch_id.split(",") if b.strip()]
        if batch_id else []
    )
    poll_max_seconds = poll_max_minutes * 60
    # run() 全体で 1 本の deadline を持つ。resume（回収）フェーズと通常フェーズの
    # 結果待ちが両方走ると合計待機時間が GHA の 6h ジョブ上限を超え得るため、
    # 「このラン全体でポーリングに使ってよい予算」を 1 つに固定し、各フェーズは
    # ``_remaining_seconds`` でその時点の残量を取得する（P-030 と同じ思想:
    # 予算枯渇時は安全にタイムアウトし、次回実行の自動レジュームに引き継ぐ）。
    poll_deadline = time.monotonic() + poll_max_seconds

    # 回収判定: 明示的に ``--batch-id`` を渡した ``results`` 実行だけを「回収」と
    # みなし、step4 まで完走させる。``batch_id`` を ``batch_id.txt`` から補完する
    # discrete な ``results``（batch-orchestrator の 1000 件分割運用）では step4 を
    # 走らせない＝長時間ポーリング直後に PDF 生成を始めて GHA 6h を超える事故を
    # 防ぐ。``batch_ids`` はこの後の results ブロックで補完され得るため、補完前の
    # 「明示指定だったか」をここで確定させる。
    is_recovery = step == "results" and bool(batch_ids)

    # 未回収バッチの自動レジューム（``step=all`` のみ）。ジョブ kill 後の
    # 再実行で全件再投入 → 二重課金になるのを防ぐ。
    if step == "all":
        _resume_open_batches(cfg, _remaining_seconds(poll_deadline))

    if step in ("all", "prepare"):
        items = step1_prepare(cfg, test_count=test_count)

    # 新規 0 件（全 PDF 処理済み）は増分運用の定常状態。従来はこの後の
    # results ブロックが ``batch_id.txt``（存在しない）を読もうとして
    # FileNotFoundError で赤ランになっていた。正常終了する（入力フォルダが
    # 空のケースも同じ経路。警告は step1 が表示済み）。
    # ただし step1 が添付資料をパススルー予約していれば（メインは処理済みで
    # 添付資料だけ後から追加された等）、Step4 の添付資料経路だけ走らせてから
    # 終了する（以前は予約した添付資料が黙って捨てられていた）。
    if step == "all" and items is not None and not items:
        if _has_queued_attachments():
            logger.info(
                "新規メインは 0 件です。予約済みの添付資料だけをコピーします"
            )
            step4_generate_pdfs(cfg, {}, items=[])
            return
        logger.info(
            "新規処理対象が 0 件のため、以降のステップをスキップして正常終了"
            "します"
        )
        return

    if step in ("all", "submit"):
        # CB-2: step=submit を別 GHA 実行から呼ぶケース。in-memory items が
        # 無ければ batch_prep.json から復元する（CB-1 で pdf_text 込みで保存）。
        if items is None:
            items = _load_items_from_disk()
            logger.info(f"items を batch_prep.json からロード ({len(items)}件)")
        if not items:
            logger.info("処理対象が0件のため、バッチ送信をスキップします")
        else:
            batch_ids = step2_submit_batch(
                items, state_target=cfg.output_sheet_name,
            )

    if step in ("all", "results"):
        if not batch_ids:
            batch_ids = _load_batch_ids_from_disk()
        results = _collect_results_for_batches(
            batch_ids, _remaining_seconds(poll_deadline),
        )

    if step in ("all", "pdfs") or is_recovery:
        # CB-2: step=pdfs / 回収を別 GHA 実行から呼ぶケース。in-memory results が
        # 無ければ disk（batch_results.json、step3 が永続化）から復元する。
        # CB-4: items の解決は step4 に委譲する（batch_prep.json があればそれを
        # 優先、無ければ Drive 再走査で再構築）。``--step results --batch-id`` で
        # 死んだジョブから回収する場合、batch_prep.json は別ジョブにしか無いため、
        # ここでは in-memory items（=None）をそのまま渡し step4 で解決させる。
        if results is None:
            results = _load_results_from_disk()
            logger.info(f"results を batch_results.json からロード ({len(results)}件)")
        # 通常モードでの生成し直しは、この step=all で投入した分の結果を全部
        # 読み込んだときだけ（手動の --step pdfs / 回収では、未読み込みの別
        # バッチの item を二重に支払って作り直し得るため行わない）。
        step4_generate_pdfs(
            cfg, results, items=items,
            fallback_deadline=poll_deadline if step == "all" else None,
        )
        # 回収完了をバッチ状態管理タブに記録（fail-soft）。step=pdfs 単独実行
        # では batch_ids が空のため no-op。
        _mark_batches_done(cfg.output_sheet_name, batch_ids)

    logger.info("=== Batchモード処理完了 ===")


def main() -> None:
    parser = argparse.ArgumentParser(description="じっせん君コメントシステム（Batchモード）")
    parser.add_argument(
        "--no-batch", action="store_true",
        help="通常モードで実行",
    )
    parser.add_argument(
        "--test-count", type=int, default=0,
        help="テスト件数（0=全件処理）。重複・管理番号なしを除外した新規 PDF に適用",
    )
    parser.add_argument(
        "--batch-id", type=str, default=None,
        help="既存バッチID（結果取得から再開）。複数はカンマ区切り",
    )
    parser.add_argument(
        "--step", type=str, default="all",
        choices=["all", "prepare", "submit", "results", "pdfs"],
        help="実行するステップ",
    )
    parser.add_argument(
        "--poll-max-minutes", type=int, default=300,
        help=(
            "step3 ポーリングの最大待機（分）。GHA の 6h 上限内で自発的に"
            "タイムアウトさせる（既定 300 分）。タイムアウトしても投入済み"
            "バッチは次回 step=all 実行が自動回収する"
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--profile", type=str, default=None,
        help=(
            "プロファイル名（profiles/<name>.yaml）。"
            "省略時かつ --target-folder も無指定なら jissen_default（既存挙動）"
        ),
    )
    group.add_argument(
        "--target-folder", type=str, default=None,
        help=(
            "DRIVE_INPUT_ROOT 配下のサブフォルダ名（フォルダ自動検出モード）。"
            "'__list__' で候補を列挙して即終了"
        ),
    )
    args = parser.parse_args()

    # 停止理由（入力ミス・設定漏れ・残高/認証エラー）を GitHub の実行画面に
    # 表示する（--no-batch で通常モードへ委譲する場合も含む）。argparse の
    # 使い方エラー（終了コード 2）はこの外側のまま。
    with run_common.fatal_errors_reported():
        run(
            batch_mode=not args.no_batch,
            test_count=args.test_count,
            batch_id=args.batch_id,
            step=args.step,
            profile_name=args.profile,
            target_folder=args.target_folder,
            poll_max_minutes=args.poll_max_minutes,
        )


if __name__ == "__main__":
    main()
