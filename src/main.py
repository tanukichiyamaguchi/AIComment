"""通常モードのエントリポイント。

PDFを読み取り、Claude APIで医院名・氏名・実践事例タイトル・コメントを抽出/生成し、
コメント付きPDFをDriveに「医院名/個人名/」階層で保存し、出力一覧シートに記録する。
事前のスプレッドシート入力（Sheet1）は不要。

管理番号は実践事例 PDF のファイル名先頭のコード全体（例 ``256-16-0`` /
``256-04-03`` / ``256-04-11-0`` / CDC の ``001-01``）から抽出する。

実行モード:
    1. プロファイル（``--profile <name>``）— ``profiles/<name>.yaml`` を読み込み、
       入力フォルダ・出力フォルダ・出力シート名を切り替える。
       既存挙動を完全維持する後方互換モード。
    2. フォルダ自動検出（``--target-folder <name>``）— ``DRIVE_INPUT_ROOT``
       配下の同名サブフォルダを auto-discover し、出力フォルダ・シートタブを
       自動派生する。Secret/YAML 追加なしで新セミナーに対応。
    3. ``--target-folder __list__`` — 候補名を列挙して即終了（ユーザー向け補助）。

    両方省略時は ``--profile jissen_default``（既存挙動）。
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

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
from src import discover, drive_client, gmail_client, run_common, sheets_client
from src import pdf_reader, comment_generator, pdf_creator, pdf_merger
from src.comment_generator import (
    PermanentRunFailureError,
    UnreadablePdfError,
    permanent_failure_message,
)
from src.sheets_client import MasterRecord, RecordedMains


def run(
    test_count: int = 0,
    profile_name: str | None = None,
    target_folder: str | None = None,
    max_runtime_minutes: int = 320,
) -> None:
    """通常モードのメイン処理。

    増分処理（重複検知）対応:
        入力フォルダに PDF を継続追加して再実行する運用で、出力先の重複を
        防ぐ。管理番号（ファイル名先頭のコード全体）をキーに、出力一覧
        シートに既存の PDF は download / Claude API 呼び出しの前に無条件で
        スキップする（修正前の切り詰めた管理番号の行は
        ``run_common.resolve_processed_keys`` が解釈する）。管理番号を持たない PDF は重複検知が原理的に不可能な
        ため、毎回再処理せず警告つきでスキップする（fail-loud）。
        既に処理済みの PDF を再処理したい場合は、出力一覧シートの該当行を
        手動で削除すれば、その管理番号は「未処理」扱いに戻り次回実行で
        再処理される。

    添付資料パススルー対応:
        ファイル名に「【添付資料】」を含む PDF は実践事例の補足資料であり、
        AI 処理（テキスト抽出 / Claude API / コメントページ生成 / 結合）を
        一切しない。入力をファイル名で「メイン」と「添付資料」に早期分類し、
        添付資料は別経路で処理する（lessons.md P-016）。メイン PDF を処理
        するループで管理番号 → ``(医院名, 個人名)`` の対応表を作り、添付資料
        （``X-1``, ``X-2``…）はメイン（``X-0``）と同じ ``<医院名>/<個人名>/``
        フォルダへ元ファイル名のままコピーし、出力一覧シートにも記録する。
        メインが過去の実行で処理済みなら出力一覧シートの記録から出力先を引く。
        メインが見つからない添付資料は「添付保留」（エラーではない）として
        残し、メイン処理後の再実行でコピーする。両経路が合流するのは出力
        （Drive / シート）だけ。

    Args:
        test_count: 新規 PDF を N 件まで処理（0=全件処理）。重複・管理番号
            なしを除外した「処理対象の新規 PDF」に対して適用される。
        profile_name: プロファイル名（``profiles/<name>.yaml``）。
            省略時かつ ``target_folder`` も無指定なら ``jissen_default``。
        target_folder: フォルダ自動検出モードのフォルダ名。
            ``__list__`` 指定時は候補列挙のみ行い即 return。
        max_runtime_minutes: 実行時間バジェット（分、0=無制限）。通常モードは
            1 件ずつ逐次処理のため、1000 件規模では GHA の 6h ジョブ上限
            （timeout-minutes: 360）を超えてジョブ kill され、**下書き作成前の
            成果物が失われる**。バジェット到達でループを安全に打ち切り、
            処理済み分の下書き作成・完了マーカーまで完走させる（未処理分は
            出力一覧シート未記録のため、再実行の増分処理で自然に続きから
            処理される）。既定 320 分 = GHA 上限に 40 分のマージン。
    """
    logger = setup_logging()
    logger.info("=== じっせん君コメントシステム（通常モード）開始 ===")

    if target_folder and discover.clean_cli_text(target_folder) == "__list__":
        discover.handle_list_mode(logger)
        return

    # API キー未設定は PDF ごとのループ内だと 1 件ずつのエラーとして握られる
    # ため、Drive/Sheets に触れる前に停止する。
    run_common.require_anthropic_api_key()

    cfg = discover.resolve_run_config(profile_name, target_folder)
    logger.info(cfg.display_name)

    ensure_fonts()

    logger.info("Step 1: PDF一覧取得")
    pdf_files = drive_client.list_pdfs(folder_id=cfg.input_folder_id)
    logger.info(f"PDF一覧: {len(pdf_files)}件")
    if not pdf_files:
        # 入力フォルダが空: 警告を出して正常終了。完了マーカーやシートタブは
        # 作らない（「成功 0 件」の緑ランで空フォルダが見過ごされるのを防ぐ）。
        run_common.report_no_input_pdfs(cfg.input_folder_name, logger)
        return

    stats = {
        "success": 0,
        "skip": 0,
        "skip_no_number": 0,
        "skip_processed": 0,
        "skip_attachment_pending": 0,
        "error": 0,
    }

    main_files, attachment_files = run_common.split_main_and_attachments(
        pdf_files, logger,
    )

    # 重複判定（増分処理）— download / Claude API 呼び出しの前に実施する。
    # 管理番号はファイル名から取れるため、コストのかかる処理に入る前に分類できる。
    # 重複スキップは無条件（bypass なし）。再処理が必要なら出力シートの行を手動削除する。
    # この集合は実行開始時の 1 スナップショット。メイン処理が同一実行内の添付資料
    # 判定に影響しないよう、ループ中は更新しない。修正前の形式（管理番号を
    # 切り詰めて記録）の行に記録済みの PDF も処理済みとして含める。
    processed = run_common.resolve_processed_keys(
        sheets_client, cfg.output_sheet_name,
        [f["name"] for f in main_files], logger,
    )

    # 添付資料の重複判定（記録済みの ``【添付資料】<元名>``）と出力先解決
    # （過去の実行で記録済みのメイン）に使うスナップショット。添付資料が
    # あるときだけ、アップロードを始める前に読む（アップロード〜実行終了の
    # 間に Sheets の読み取りを挟まない）。出力一覧の修正前の形式の行を信用して
    # よいかは、入力フォルダのメイン全件（処理済みかどうかを問わない）から決める。
    recorded_attachments: set[str] = set()
    recorded_mains = RecordedMains(exact={}, legacy={})
    input_mains = run_common.InputMains(f["name"] for f in main_files)
    if attachment_files:
        recorded_attachments = sheets_client.get_recorded_attachment_names(
            sheet_name=cfg.output_sheet_name,
        )
        recorded_mains = sheets_client.get_recorded_main_destinations(
            sheet_name=cfg.output_sheet_name,
        )

    # 医院フォルダURLシート（``<出力シート名>_医院``）への記録は
    # ClinicFolderRecorder が担う（記録済みスナップショット + 実行内重複防止）。
    clinic_recorder = run_common.ClinicFolderRecorder(
        sheets_client, cfg.output_sheet_name,
    )

    # チームフォルダURLシート（``<出力シート名>_チーム``）への記録は
    # TeamFolderRecorder が担う（チーム事例の「チーム別」フォルダ保存、Phase 28）。
    team_recorder = run_common.TeamFolderRecorder(
        sheets_client, cfg.output_sheet_name,
    )

    # 参加者マスターシートをループ開始前に 1 回だけ読み込む。医院名の標準化
    # （フォルダ命名・各種シート列）と Gmail 下書きの TO ルックアップを兼ねる
    # スナップショット。プロファイルモードはシート未作成なら自動作成（ヘッダー
    # のみ）+ 空リスト。target_folder モード（``master_sheet_strict=True``）は
    # 作成しない（空タブが後の名寄せで誤って選ばれる事故を防ぐ）。メイン経路と
    # 添付資料経路で共有する（毎回読まない）。
    master_records: list[MasterRecord] = sheets_client.read_master_records(
        sheet_name=cfg.master_sheet_name,
        create_if_missing=not cfg.master_sheet_strict,
    )
    # target_folder モードのタブ有無・件数は resolve_run_config の事前チェックで
    # 確認済み。ここで空なのは実行中に削除 / 空にされた場合だけ（PDF 処理
    # ループに入る前に停止。マーカー等は書かず、main() が理由を表示する）。
    run_common.require_non_empty_master(
        master_records, cfg.master_sheet_name,
        cfg.master_sheet_strict, logger,
    )

    targets, skip_no_number, skip_processed = run_common.select_new_targets(
        main_files, processed, logger,
    )
    stats["skip_no_number"] += skip_no_number
    stats["skip_processed"] += skip_processed

    if test_count > 0:
        targets = targets[:test_count]
        logger.info(f"テストモード: 新規対象を{test_count}件に制限")

    logger.info(f"処理対象: {len(targets)}件のPDF（新規）")

    # メイン処理ループで構築する管理番号 → (医院番号, 医院名, 個人名) の
    # 対応表。添付資料（X-1…）はこの表をメインの管理番号（X-0）で引いて、
    # メインと同じ出力フォルダへコピーする。医院番号と医院名（AI 抽出の生の値）を別々に保持し、添付
    # 資料アップロード時にメインと同じ ``find_or_create_clinic_folder`` を
    # 通じて同じ医院フォルダ（医院番号で識別）に合流させる（P-019）。
    case_map: dict[str, tuple[str, str, str]] = {}

    # ラン全体を停止する恒久エラー（残高不足 / 認証 / 権限）を検知したら、
    # この変数に例外を入れてループを break する。以降の添付資料パススルーも
    # スキップし、既に成功した分の下書き作成と一時ファイル削除だけ行う。
    # 例外クラスは直接 import する（comment_generator モジュールがテストで
    # モックされても except 節が壊れないよう、モジュール経由参照を避ける）。
    run_halted: PermanentRunFailureError | None = None

    # Gmail 下書きは PDF 処理ループの最後にまとめて作成する。同じメール
    # アドレスを持つ複数 PDF を 1 通の下書きに集約するため、ループ中は
    # ``(email, person_name, pdf_path)`` を ``draft_items`` に蓄積するだけ。
    # PDF ファイルはループ終了まで生存させる必要があるので、セッション
    # スコープの ``session_outputs_dir``（後述）に書き出す。
    draft_items: list[dict[str, Any]] = []

    def _collect_draft_item(
        clinic_number: str,
        person_name: str,
        pdf_path: Path,
    ) -> None:
        """Gmail 下書き用の (メール, 個人名, PDF) を ``draft_items`` に蓄積する。

        実装は ``run_common.collect_draft_item`` に委譲する（Batch モードと
        共通、fail-soft）。
        """
        run_common.collect_draft_item(
            draft_items, master_records, sheets_client,
            clinic_number=clinic_number,
            person_name=person_name,
            pdf_path=pdf_path,
        )

    # セッションスコープの出力ディレクトリ。各 PDF の最終出力をここに書き出し、
    # ループ終了後の集約下書き作成まで生存させる（メールアドレスで集約するため
    # 全 PDF が処理し終わるまで一時ファイルを保持する必要がある）。コメント
    # ページ等の中間ファイルは従来通り iteration スコープの tempdir に置く。
    # ``with`` ブロックで囲むと既存ループ全体に追加インデントが入るため、
    # ``mkdtemp`` + 関数末尾の ``shutil.rmtree`` でクリーンアップする。
    session_outputs_dir = Path(tempfile.mkdtemp(prefix="aicomment_outputs_"))

    # Gmail 下書きが OFF のときは、出力 PDF を集約下書きまで保持する必要が
    # 無い。アップロード成功のたびにサブディレクトリを即削除し、大量ランで
    # /tmp が圧迫されるのを防ぐ（長時間・大量ラン対策）。
    keep_outputs = config.ENABLE_GMAIL_DRAFTS

    # 一時ディレクトリの掃除は mkdtemp 直後からの try/finally で保証する。
    # 以前は末尾のドラフト作成呼び出しだけを finally が包んでおり、メイン
    # ループ〜添付資料ループの未ガード箇所で例外が出ると rmtree に到達せず、
    # ローカル/Codespaces の反復実行で一時ディレクトリが蓄積した。
    try:

        # 実行時間バジェット（GHA 6h ジョブ kill による成果物ロスト防止）。
        deadline = (
            time.monotonic() + max_runtime_minutes * 60
            if max_runtime_minutes > 0 else None
        )
        time_budget_hit = False

        for i, pdf_file in enumerate(targets, start=1):
            if deadline is not None and time.monotonic() > deadline:
                time_budget_hit = True
                logger.warning(
                    f"実行時間バジェット（{max_runtime_minutes}分）に到達しました。"
                    f"残り {len(targets) - i + 1} 件はループを打ち切り、処理済み分の"
                    f"下書き作成・完了マーカーを完走させます。未処理分は再実行の"
                    f"増分処理で続きから処理されます。"
                )
                break

            file_id = pdf_file["id"]
            file_name = pdf_file["name"]
            logger.info(f"--- [{i}/{len(targets)}] {file_name} ---")

            try:
                pdf_data = drive_client.download_pdf(file_id)
                pdf_text = pdf_reader.extract_text(pdf_data)
                # 文字を読み取れない PDF（スキャン画像のみ等）は PDF ごと AI に
                # 渡す。大きすぎて渡せない PDF だけスキップする。
                try:
                    pdf_base64 = comment_generator.document_base64_for(
                        pdf_text, pdf_data,
                    )
                except UnreadablePdfError as e:
                    logger.warning(f"テキスト抽出失敗: {file_name} - {e}")
                    stats["skip"] += 1
                    continue
                if pdf_base64:
                    logger.info(
                        f"文字を読み取れない PDF のため、PDF ごと AI に渡します: "
                        f"{file_name}"
                    )

                metadata = comment_generator.generate_comment_with_metadata(
                    pdf_text=pdf_text,
                    pdf_filename=file_name,
                    pdf_base64=pdf_base64,
                )
                clinic_name_from_ai = metadata["clinic_name"] or "unknown_clinic"
                sample_title = metadata["sample_title"] or Path(file_name).stem
                comment = metadata["comment"]

                # 医院番号（管理番号の先頭セグメント）を抽出する。医院フォルダの
                # 識別は医院番号のみで行うため（P-019）、医院番号と医院名を別々に
                # ``upload_pdf_to_clinic_person`` に渡す。医院番号が空（管理番号
                # なし）の場合は ``find_or_create_clinic_folder`` 側で旧来の名前
                # ベース照合にフォールバックする。
                clinic_number = extract_clinic_number(file_name)
                mgmt_num = extract_management_number(file_name)

                # 医院名は参加者マスターの標準表記を最優先、未登録なら AI 抽出値で
                # 代用（警告ログは resolve_clinic_name 内）。以後すべての医院名
                # 用途で ``clinic_name`` 変数を使う。
                clinic_name, clinic_name_is_authoritative = (
                    run_common.resolve_clinic_name(
                        sheets_client, master_records,
                        clinic_number, clinic_name_from_ai, logger,
                    )
                )
                # 報告者名（個人フォルダ名）: チーム事例は参加者マスターの報告者、
                # それ以外は AI 抽出値。どちらも無ければ unknown_person（警告ログ
                # は resolve_person_name 内）。以後すべての個人名用途で使う。
                person_name = run_common.resolve_person_name(
                    sheets_client, master_records, file_name, mgmt_num,
                    metadata["person_name"], logger,
                )

                output_filename = pdf_merger.make_output_filename(
                    clinic_name, person_name, sample_title
                )

                # 中間ファイル（コメントページ）は iteration スコープの tempdir、
                # 最終出力 PDF は session_outputs_dir に書き出してループ終了後
                # まで生存させる。同じ個人の複数 PDF を 1 通の下書きに集約する
                # ため。
                pdf_subdir = session_outputs_dir / f"main_{i:05d}"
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
                        output_root_folder_id=cfg.output_folder_id,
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
                    if is_team_filename(file_name):
                        team_members = run_common.distribute_team_copies(
                            drive_client, sheets_client, logger,
                            master_records=master_records,
                            reporter_mgmt_num=mgmt_num,
                            file_path=output_path,
                            file_name=output_filename,
                            output_folder_id=cfg.output_folder_id,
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
                            output_folder_id=cfg.output_folder_id,
                        )
                        if team_result is not None:
                            team_recorder.record(
                                team_result["team_name"],
                                team_result["team_folder_id"],
                            )
                        # メンバー分も出力一覧シートに記録する（報告者と同じ
                        # 管理番号・sample_name に【チーム配布】マーカーを付与し、
                        # 添付資料の【添付資料】マーカーと同じ見分け方にする）。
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

                    # 管理番号は処理対象選定時に抽出・検証済み（空でないことが保証される）。
                    # チーム事例はメンバーの行（member_rows）が先、報告者の行が最後。
                    sheets_client.append_output_record(
                        management_number=mgmt_num,
                        clinic_name=clinic_name,
                        person_name=person_name,
                        sample_name=sample_title,
                        drive_url=upload_result["webViewLink"],
                        sheet_name=cfg.output_sheet_name,
                        source_file_name=file_name,
                        member_rows=member_rows,
                    )

                    # 医院フォルダURLシートに医院を記録（同一医院は 1 行のみ）。
                    clinic_recorder.record(
                        clinic_number, clinic_name,
                        upload_result["clinic_folder_id"],
                    )

                # Gmail 下書きはここで作らず、 ``draft_items`` に蓄積する。
                # ループ終了後にメールアドレスでグルーピングして 1 通にまとめる。
                _collect_draft_item(
                    clinic_number=clinic_number,
                    person_name=person_name,
                    pdf_path=output_path,
                )

                # 添付資料パススルー用の対応表を構築。このメイン（X-0）の添付資料
                # （X-1…）を同じ出力フォルダへコピーするために使う。医院名は
                # 既にマスター標準化済みの値が入っているため、添付資料経路は
                # この表をそのまま再利用すれば同じフォルダ・同じ列値になる。
                case_map[mgmt_num] = (clinic_number, clinic_name, person_name)

                logger.info(
                    f"完了: {mgmt_num} / {mask_name(clinic_name)} / "
                    f"{mask_name(person_name)} / {sample_title}"
                )
                stats["success"] += 1

                # ドラフト OFF なら出力 PDF はもう不要（Drive 保存済み）。
                # 逐次削除してディスク滞留を防ぐ。
                if not keep_outputs:
                    shutil.rmtree(pdf_subdir, ignore_errors=True)

            except PermanentRunFailureError as e:
                # ラン全体で恒久的に失敗する条件（残高不足 / 認証 / 権限）を検知。
                # 以降のどの PDF も必ず同じエラーになるため、残りを処理せず即停止する
                # （無駄な API 呼び出し + エラーログの乱立を防ぐ）。既に成功・記録
                # 済みの件は影響なし。未処理分は出力一覧シート未記録なので、残高
                # チャージ後の再実行で処理対象として拾える。
                run_halted = e
                logger.error(
                    permanent_failure_message(
                        processed=stats["success"], detail=str(e),
                    )
                )
                break

            except RefreshError as e:
                # Google 認証の恒久失敗（OAuth トークン失効/取り消し）。Anthropic の
                # 恒久エラーと同様、以降の全 PDF も必ず失敗するため即停止する
                # （per-item fail-soft で数百件のエラーログを乱立させない）。
                run_halted = run_common.google_auth_halt(e)
                logger.error(str(run_halted))
                break

            except Exception as e:
                logger.error(f"処理エラー: {file_name} - {e}", exc_info=True)
                stats["error"] += 1

        # ── 添付資料パススルー経路 ──
        # 添付資料 PDF は AI 処理（テキスト抽出 / Claude API / コメントページ生成
        # / 結合）を一切せず、メイン（X-0）と同じ出力フォルダへ元ファイル
        # のままコピーする。メイン処理が完了した後にまとめて処理する。
        # ラン停止中（恒久エラー検知）は添付資料も処理せずスキップする。
        if run_halted is not None:
            logger.warning(
                "恒久エラーのためラン停止中: 添付資料パススルーをスキップします"
                f"（未処理 {len(attachment_files)}件）"
            )
        # 添付資料の重複判定は「その添付資料自体が出力一覧シートに記録済みか」
        # （``【添付資料】<元名>`` マーカー）で行う。以前の「メインの管理番号が
        # 処理済みなら添付もスキップ」方式は、メイン処理後に添付だけ後から Drive
        # に追加されたケース等で添付資料が恒久ロストする欠陥があった。
        # 記録済み集合は実行開始時のスナップショット（recorded_attachments）。
        if attachment_files and run_halted is None:
            logger.info(f"--- 添付資料パススルー: {len(attachment_files)}件 ---")
        for pdf_file in [] if run_halted is not None else attachment_files:
            file_id = pdf_file["id"]
            file_name = pdf_file["name"]
            mgmt_num = extract_management_number(file_name)

            if not mgmt_num:
                logger.warning(
                    f"管理番号をファイル名から抽出できないため添付資料をスキップ"
                    f"（先頭が 256-16-1 のような管理番号でない）: {file_name}"
                )
                stats["skip_no_number"] += 1
                continue

            if f"【添付資料】{file_name}" in recorded_attachments:
                logger.info(f"記録済みのため添付資料をスキップ: {mgmt_num} ({file_name})")
                stats["skip_processed"] += 1
                continue

            # 出力先はこの添付資料のメイン（X-0）から解決する: この実行で処理した
            # メイン（case_map）→ 過去の実行で出力一覧に記録済みのメイン
            # （recorded_mains。修正前の形式の行は、それがメイン自身の行だと
            # 言えるときだけ）。見つからなければ添付保留（エラーではない）。
            resolved = run_common.resolve_attachment_case(
                sheets_client, master_records, case_map, recorded_mains, mgmt_num,
                pre_fix_row_trust=input_mains.pre_fix_row_trust(mgmt_num),
            )
            if isinstance(resolved, run_common.AttachmentPending):
                run_common.log_attachment_pending(
                    logger, mgmt_num, file_name, cfg.output_sheet_name, resolved,
                )
                stats["skip_attachment_pending"] += 1
                continue

            clinic_number, clinic_name, person_name, authoritative = resolved
            try:
                run_common.passthrough_attachment(
                    drive_module=drive_client,
                    sheets_module=sheets_client,
                    logger=logger,
                    stats=stats,
                    collect_draft=_collect_draft_item,
                    file_id=file_id,
                    file_name=file_name,
                    mgmt_num=mgmt_num,
                    clinic_number=clinic_number,
                    clinic_name=clinic_name,
                    person_name=person_name,
                    output_folder_id=cfg.output_folder_id,
                    output_sheet_name=cfg.output_sheet_name,
                    session_outputs_dir=session_outputs_dir,
                    # マスター由来の確定名なら既存フォルダ名の同期を許可
                    clinic_name_authoritative=authoritative,
                )
            except RefreshError as e:
                # メインのループと同じく、中止マーカーを書いてから停止する。
                run_halted = run_common.google_auth_halt(e)
                logger.error(str(run_halted))
                break
            # ドラフト OFF なら添付コピーの一時ファイルも逐次削除
            # （ディスク滞留防止）。
            if not keep_outputs:
                shutil.rmtree(
                    session_outputs_dir / f"attach_{file_id}", ignore_errors=True,
                )

        # ── 集約下書き作成 ──
        # メイン + 添付資料ループで蓄積した ``draft_items`` をメールアドレスで
        # グルーピングし、グループごとに 1 通の Gmail 下書きを作成する。同じ
        # 個人の複数 PDF が 1 通の下書きに集約される（複数添付）。メールが
        # 空の項目は集約せず、PDF ごとに宛先空の下書きを作る（手動補完前提）。
        # Gmail 下書きの ON/OFF 判定は ``_create_grouped_drafts_for_run`` 内で行う
        # （ENABLE_GMAIL_DRAFTS=false ならスキップ）。一時ファイル削除は必ず行う。
        # 既に成功した分の下書き作成と一時ファイル削除は、ラン停止時でも行う
        # （完了済みの成果物は運用者に届ける）。
        _create_grouped_drafts_for_run(draft_items, gmail_client)
    finally:
        # PDF 一時ファイルは下書き作成が終わったので削除（例外経路でも必ず）
        shutil.rmtree(session_outputs_dir, ignore_errors=True)

    # 添付保留（メイン未処理の添付資料）はエラーでもスキップでもないため、
    # 件数があるときだけ別枠で示す。
    pending = stats["skip_attachment_pending"]
    logger.info("=== 処理完了 ===")
    logger.info(
        f"成功: {stats['success']}件（メイン + 添付資料）, "
        f"テキスト抽出失敗: {stats['skip']}件, "
        f"管理番号なしスキップ: {stats['skip_no_number']}件, "
        f"処理済みスキップ: {stats['skip_processed']}件, "
        f"エラー: {stats['error']}件"
        + (f", 添付保留: {pending}件" if pending else "")
    )

    # 出力一覧シートの最終行に「完了」マーカーを 1 行追加（運用者がシート上で
    # 一目で完了を把握できるように）。書き込み自体は fail-soft（ログ・本処理は
    # 既に終わっているため、マーカー失敗で例外を上げない）。ラン停止時は
    # 「中止」マーカーにして、シート上でも停止が分かるようにする。
    if run_halted is not None:
        marker_summary = (
            f"中止（残高/認証/権限エラー） 成功 {stats['success']}件 / "
            f"未処理あり・再実行が必要"
        )
    elif time_budget_hit:
        marker_summary = (
            f"時間切れ部分完了 成功 {stats['success']}件 / "
            f"エラー {stats['error']}件 / 未処理あり・再実行で続きから処理"
        )
    else:
        marker_summary = (
            f"成功 {stats['success']}件 / "
            f"エラー {stats['error']}件 / "
            f"スキップ {stats['skip'] + stats['skip_no_number'] + stats['skip_processed']}件"
        )
    if pending:
        marker_summary += f" / 添付保留 {pending}件"
    run_common.append_completion_marker_safe(
        sheets_client, cfg.output_sheet_name, marker_summary, logger,
    )

    # ラン全体を停止する恒久エラーを検知していた場合、ここで再送出して
    # プロセスを異常終了させる（GitHub Actions のジョブを失敗で終わらせ、
    # 運用者に再実行を促す）。成果物の flush とマーカー追記は上で完了済み。
    if run_halted is not None:
        raise run_halted


def _create_grouped_drafts_for_run(
    draft_items: list[dict[str, Any]],
    gmail_module: Any,
) -> None:
    """``draft_items`` をメールアドレスでグループ化して下書きを作成する。

    実装は ``run_common.create_grouped_drafts`` に委譲する（Batch モードと
    共通、P-023）。``gmail_module`` はテスト注入用に引数で受ける。
    """
    run_common.create_grouped_drafts(draft_items, gmail_module)


def main() -> None:
    parser = argparse.ArgumentParser(description="じっせん君コメントシステム（通常モード）")
    parser.add_argument(
        "--test-count", type=int, default=0,
        help="テスト件数（0=全件処理）。重複・管理番号なしを除外した新規 PDF に適用",
    )
    parser.add_argument(
        "--max-runtime-minutes", type=int, default=320,
        help=(
            "実行時間バジェット（分、0=無制限）。到達でループを安全に打ち切り、"
            "処理済み分の下書き・完了マーカーまで完走させる（GHA 6h kill 対策）"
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
    # 表示する。argparse の使い方エラー（終了コード 2）はこの外側のまま。
    with run_common.fatal_errors_reported():
        run(
            test_count=args.test_count,
            profile_name=args.profile,
            target_folder=args.target_folder,
            max_runtime_minutes=args.max_runtime_minutes,
        )


if __name__ == "__main__":
    main()
