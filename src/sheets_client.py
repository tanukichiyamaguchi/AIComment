"""Google Sheets APIクライアント。読み書きとステータス管理。"""

from __future__ import annotations

import collections
import json
import logging
import random
import re
import ssl
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from googleapiclient.discovery import build

# 例外クラスは直接 import する（P-024: モジュール属性経由で参照しない）。
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from src.utils import extract_management_number, mask_name, normalize_name_for_match
from src.config import (
    GOOGLE_CREDENTIALS_JSON,
    GOOGLE_SCOPES,
    MASTER_SHEET_NAME,
    OUTPUT_SHEET_NAME,
    SPREADSHEET_ID,
)

logger = logging.getLogger("jissen_comment")


# Sheets API write throttle（P-023）。
# Google Sheets API は **1 ユーザーあたり 60 write requests/min** が
# ハード上限。1000 PDF 規模の連続実行で append_output_record / append_clinic_*
# が短時間に集中して 429 quota_exceeded を踏むと、batch_main の Step4 が
# 途中失敗 → 半端に処理済み行が残るリスクがある。
#
# 28 writes / 60 sec に抑える理由: GHA の concurrency group は target_folder
# 単位のため、**異なるフォルダの 2 ランが同時実行** されると同一ユーザー
# quota を分け合う。28/分 × 2 ラン = 56/分 < 60/分 で、2 ラン同時でも
# ハード上限を超えない（3 ラン以上の同時実行は 429 リトライ頼みになるため
# 運用上避けること）。1000 行の書き込みでも約 36 分であり、PDF 生成時間
# （数時間）に比べ十分小さい。
_SHEETS_MAX_WRITES_PER_60S = 28
_SHEETS_WRITE_TIMES: collections.deque[float] = collections.deque()
_SHEETS_WRITE_LOCK = threading.Lock()


def _throttle_sheets_write() -> None:
    """Sheets write 直前に呼び、過去 60 秒の write 数が閾値超なら sleep する。

    Quota 超過 (429) を能動的に防ぐ。``_execute`` の再試行は一過性エラー対策で
    あり、quota の自衛策ではないため別途必要（P-017 補強）。再試行も quota を
    消費するため、``_execute`` が書き込みの **試行ごと** に呼ぶ。
    """
    with _SHEETS_WRITE_LOCK:
        now = time.monotonic()
        # 60 秒経過した古い記録を捨てる
        while _SHEETS_WRITE_TIMES and now - _SHEETS_WRITE_TIMES[0] >= 60:
            _SHEETS_WRITE_TIMES.popleft()
        if len(_SHEETS_WRITE_TIMES) >= _SHEETS_MAX_WRITES_PER_60S:
            sleep_for = 60.0 - (now - _SHEETS_WRITE_TIMES[0]) + 0.5
            if sleep_for > 0:
                logger.info(
                    f"Sheets quota throttle: {sleep_for:.1f}秒 sleep "
                    f"(直近60秒 {len(_SHEETS_WRITE_TIMES)} writes)"
                )
                time.sleep(sleep_for)
                # sleep 後は最古を 1 つ捨てる
                if _SHEETS_WRITE_TIMES:
                    _SHEETS_WRITE_TIMES.popleft()
        _SHEETS_WRITE_TIMES.append(time.monotonic())


# ── Sheets API の再試行（P-017 / #125）──
# Sheets へのリクエストはすべて ``_execute`` を通し、一過性エラーを「時間の枠」の
# 中で再試行する（再試行はここだけが持つ。googleapiclient 内蔵の回数指定リトライは
# 使わない = 再試行を二重にしない）。#125 では Sheets が約 12.5 分止まり、内蔵
# リトライ（タイムアウト 60 秒 × 6 回 + 待ち 62 秒以内、409 ABORTED は再試行しない）
# が先に尽きて、Drive へ保存済みの 2 件が出力一覧に記録されずエラーになった。
# 書き込みは 15 分まで粘る（記録できないと Drive 保存済みの PDF がエラー扱いになる）。
# 書き込みの直前にタブを準備する読み取り（``_ensure_sheet_with_header``）も同じ
# 15 分（準備の読み取りだけ先に諦めると、書き込みを粘る意味がなくなる）。
# 未回収バッチの確認（``get_open_batch_ids``）も同じ 15 分（見落とすと再投入 =
# 二重課金になる）。それ以外の読み取りは実行開始時のスナップショット取得などで、
# まだ何も書いていないため 2 分。
_SHEETS_WRITE_RETRY_BUDGET_S = 900
_SHEETS_READ_RETRY_BUDGET_S = 120

# 一過性とみなす HTTP ステータス（これ以外は 5xx と、回数制限の 403 のみ）。
# 409 は Sheets の ABORTED（同時更新の競合）、408 はリクエストタイムアウト、
# 429 は quota 超過。
_TRANSIENT_HTTP_STATUSES = frozenset({408, 409, 429})

# 再試行する 403 の理由（googleapiclient の内蔵リトライと同じ 2 つ）。
_RATE_LIMIT_403_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


def _is_rate_limit_403(content: bytes) -> bool:
    """HTTP 403 の本文が回数制限（``rateLimitExceeded`` / ``userRateLimitExceeded``）か。

    googleapiclient 2.202.0 の内蔵リトライ（``http._should_retry_response``）と
    同じ場所を読む（内蔵リトライをやめても再試行の対象を減らさないため）:

    - 本文が JSON の object なら ``error`` の中の ``errors`` → ``status`` →
      ``message`` のうち最初にあるキーの値。``errors`` はリストの先頭要素の
      ``reason``（例 ``{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}``）。
      ``error.details`` は読まない（googleapiclient も読まない）。
    - 本文が JSON の配列なら ``[0].error.errors.reason``。

    JSON でない・形が違うなど読めない本文は False（恒久エラー扱い）。この関数は
    ``_execute`` が例外を分類する途中で呼ぶため、どんな本文でも例外を出さない。
    """
    try:
        data = json.loads(content.decode("utf-8"))
        if isinstance(data, dict):
            error = data["error"]
            keyword = next(
                (kw for kw in ("errors", "status", "message") if kw in error), None,
            )
            reason = error[keyword] if keyword else None
            if isinstance(reason, list) and reason:
                reason = reason[0]
                if isinstance(reason, dict):
                    reason = reason.get("reason")
        else:
            reason = data[0]["error"]["errors"]["reason"]
    except Exception:  # 想定外の本文はすべて「読めない」= 恒久エラー扱い
        return False
    return isinstance(reason, str) and reason in _RATE_LIMIT_403_REASONS


def is_transient_google_error(exc: BaseException) -> bool:
    """待って再試行すれば成功し得る Google API の一過性エラーか。

    True: HTTP 408 / 409 / 429 / 5xx、本文の理由が ``rateLimitExceeded`` /
    ``userRateLimitExceeded`` の HTTP 403（``_is_rate_limit_403``。googleapiclient の
    内蔵リトライと同じ判定）、タイムアウト（``TimeoutError`` = ``socket.timeout``。
    #125 の「The read operation timed out」）、接続断（``ConnectionError``）、
    ``ssl.SSLError``、httplib2 の通信エラー（DNS 解決失敗など）、google-auth の
    ``TransportError``（トークン更新時の通信エラー）。

    False: それ以外（400 / 401 / 404、回数制限以外の 403（権限なしなど）と本文を
    読めない 403 などの恒久エラー、Google の認証切れ ``RefreshError``（ラン全体の
    即停止、P-024）、コードのバグ）。
    """
    if isinstance(exc, HttpError):
        status = exc.status_code
        if status == 403:
            return _is_rate_limit_403(exc.content)
        return status in _TRANSIENT_HTTP_STATUSES or status >= 500
    return isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            ssl.SSLError,
            HttpLib2Error,
            TransportError,
        ),
    )


def _execute(
    request: Any, *, write: bool = False, budget_s: float | None = None,
) -> Any:
    """Sheets API のリクエストを実行する（一過性エラーは時間の枠内で再試行）。

    sheets_client の Sheets 呼び出しはすべてここを通す（再試行の唯一の持ち主）。
    書き込み（``write=True``）は試行ごとに ``_throttle_sheets_write`` を呼ぶ
    （P-023: 再試行も quota を消費する）。

    一過性エラー（``is_transient_google_error``）なら、最初の試行からの経過時間が
    枠（書き込み ``_SHEETS_WRITE_RETRY_BUDGET_S`` / 読み取り
    ``_SHEETS_READ_RETRY_BUDGET_S``。``budget_s`` を渡すとその秒数）未満の間は
    ``min(4 * 2**(k-1), 60)`` 秒 × 0.5〜1.0（k = 失敗回数）待って再試行し、枠を
    過ぎたら最後の例外を送出する。``budget_s`` は書き込みの直前にタブを準備する
    読み取りや未回収バッチの確認が書き込みと同じ枠を使うためのもので、throttle の
    有無は ``write`` だけで決まる（読み取りは throttle しない）。恒久エラーは
    再試行せず即送出する。待機と時計は ``time`` モジュール経由で参照する（テストで
    差し替えて実際には待たない）。

    受け入れたトレードオフ（書き込みの再試行による重複行）: サーバーが追記を
    反映した後に応答が失われる（タイムアウト / 5xx）と、再試行で同じ行が 2 回
    書かれることがある。重複した行は内容が同じ（出力一覧なら A 列の管理番号・
    G 列の元ファイル名も同じ）なので、重複処理を防ぐ判定（処理済みの管理番号
    など）には影響しない。行を失う（Drive 保存済みの PDF が出力一覧に記録され
    ない）より重複のほうがよいため、許容する。タブの作成（addSheet）で同じことが
    起きたときの「already exists」は ``_ensure_sheet_with_header`` が作成済み
    として扱う。
    """
    if budget_s is not None:
        budget = budget_s
    else:
        budget = _SHEETS_WRITE_RETRY_BUDGET_S if write else _SHEETS_READ_RETRY_BUDGET_S
    started = time.monotonic()
    failures = 0
    while True:
        if write:
            _throttle_sheets_write()
        try:
            result = request.execute()
        except Exception as exc:
            if not is_transient_google_error(exc):
                raise
            failures += 1
            elapsed = time.monotonic() - started
            kind = (
                f"HttpError {exc.status_code}" if isinstance(exc, HttpError)
                else type(exc).__name__
            )
            if elapsed >= budget:
                logger.warning(
                    f"Sheets API 一過性エラーが {budget:.0f} 秒以内に解消しないため再試行を"
                    f"打ち切り（{failures}回目, 経過 {elapsed:.0f}秒）: {kind}"
                )
                raise
            wait = min(4 * 2 ** (failures - 1), 60) * random.uniform(0.5, 1.0)
            logger.warning(
                f"Sheets API 一過性エラー（{failures}回目, 経過 {elapsed:.0f}秒）: "
                f"{kind} → {wait:.1f}秒後に再試行"
            )
            time.sleep(wait)
            continue
        if failures:
            logger.info(
                f"Sheets API 再試行で回復（{failures}回失敗の後に成功, "
                f"経過 {time.monotonic() - started:.0f}秒）"
            )
        return result


@dataclass
class ClinicRecord:
    """スプレッドシートの1行分のデータ。"""
    row_number: int  # 1-indexed (ヘッダー除く)
    clinic_name: str  # A列: 医院名
    person_name: str  # B列: 氏名
    email: str  # C列: メールアドレス
    status: str  # D列: ステータス


def _get_credentials() -> Any:
    """環境に応じた認証情報を取得する。"""
    try:
        import google.colab.auth  # type: ignore
        google.colab.auth.authenticate_user()
        from google.auth import default
        creds, _ = default(scopes=GOOGLE_SCOPES)
        return creds
    except ImportError:
        pass

    if GOOGLE_CREDENTIALS_JSON:
        from google.oauth2 import service_account
        info = json.loads(GOOGLE_CREDENTIALS_JSON)
        return service_account.Credentials.from_service_account_info(
            info, scopes=GOOGLE_SCOPES
        )

    # ADC（Workload Identity 連携 / gcloud auth）
    try:
        from google.auth import default
        creds, _ = default(scopes=GOOGLE_SCOPES)
        return creds
    except Exception:
        pass

    raise RuntimeError("Google認証情報が見つかりません")


def get_sheets_service() -> Any:
    """Sheets APIサービスを構築する。"""
    creds = _get_credentials()
    return build("sheets", "v4", credentials=creds)


# ── サービスの thread-local キャッシュ ──
# ``build()`` + 認証情報生成 + 初回トークンリフレッシュのコストを排除する
# （drive_client と同じパターン）。Sheets の書き込みは throttle 済みの
# メインスレッドのみだが、実装を drive 側と揃えて thread-local にする。
_SERVICE_TLS = threading.local()


def _cached_sheets_service() -> Any:
    """thread-local にキャッシュした Sheets サービスを返す（初回のみ構築）。"""
    service = getattr(_SERVICE_TLS, "service", None)
    if service is None:
        service = get_sheets_service()
        _SERVICE_TLS.service = service
    return service


def reset_service_cache() -> None:
    """サービスキャッシュをクリアする（テスト用）。"""
    global _SERVICE_TLS
    _SERVICE_TLS = threading.local()


def _a1(sheet_name: str) -> str:
    """A1 記法の範囲指定用にタブ名を単一引用符で囲む（内部の ``'`` は ``''``）。"""
    return "'" + sheet_name.replace("'", "''") + "'"


def _range(sheet_name: str, cells: str) -> str:
    """タブ名とセル範囲から A1 記法の範囲（``'タブ名'!A2:G``）を作る。

    範囲はすべてここで作る。出力一覧のタブ名は入力フォルダ名そのもの（運用者が
    自由に付ける）で ``'`` や ``!`` を含み得るため、タブ名は常に ``_a1`` で囲む
    （囲まないと、事前チェックを通ったタブが最初の書き込みの後の読み取りで
    HTTP 400 になる）。
    """
    return f"{_a1(sheet_name)}!{cells}"


def read_records(
    spreadsheet_id: str | None = None,
    sheet_name: str = "Sheet1",
) -> list[ClinicRecord]:
    """スプレッドシートから全レコードを読み取る。

    Args:
        spreadsheet_id: スプレッドシートID
        sheet_name: シート名

    Returns:
        ClinicRecordのリスト
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")

    service = _cached_sheets_service()
    range_name = _range(sheet_name, "A:D")

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=range_name,
    ))

    rows = result.get("values", [])
    if not rows:
        logger.warning("スプレッドシートにデータがありません")
        return []

    # ヘッダー行をスキップ
    records = []
    for i, row in enumerate(rows[1:], start=2):
        # 列が足りない場合は空文字で補完
        while len(row) < 4:
            row.append("")

        clinic_name, person_name, email, status = row[0], row[1], row[2], row[3]

        if not clinic_name or not person_name:
            continue

        email_clean = email.strip()
        if email_clean and not _validate_email(email_clean):
            logger.warning(f"Sheets: 行{i} メールアドレスの形式が不正のためスキップ")
            email_clean = ""

        records.append(ClinicRecord(
            row_number=i,
            clinic_name=clinic_name.strip(),
            person_name=person_name.strip(),
            email=email_clean,
            status=status.strip(),
        ))

    logger.info(f"Sheets: {len(records)}件のレコードを取得")
    return records


def get_unprocessed_records(
    spreadsheet_id: str | None = None,
    sheet_name: str = "Sheet1",
) -> list[ClinicRecord]:
    """ステータスが「未処理」または空のレコードのみ取得する。"""
    records = read_records(spreadsheet_id, sheet_name)
    unprocessed = [r for r in records if r.status in ("", "未処理")]
    logger.info(f"Sheets: 未処理レコード {len(unprocessed)}件 / 全{len(records)}件")
    return unprocessed


def update_status(
    row_number: int,
    status: str,
    spreadsheet_id: str | None = None,
    sheet_name: str = "Sheet1",
) -> None:
    """指定行のステータス（D列）を更新する。

    Args:
        row_number: 行番号（1-indexed、ヘッダー含む）
        status: 新しいステータス文字列
        spreadsheet_id: スプレッドシートID
        sheet_name: シート名
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")

    service = _cached_sheets_service()
    range_name = _range(sheet_name, f"D{row_number}")

    _execute(service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=range_name,
        valueInputOption="RAW",
        body={"values": [[status]]},
    ), write=True)

    logger.info(f"Sheets: 行{row_number}のステータスを「{status}」に更新")


def _validate_email(email: str) -> bool:
    """簡易メールアドレスバリデーション。"""
    pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    return bool(re.match(pattern, email))


# G 列「元ファイル名」は記録した PDF のファイル名（来歴）。A 列の管理番号が
# そのファイル名から再現できる行 = 修正後の行、再現できない行（G 列なし・空）
# = 管理番号を切り詰めて記録していた修正前の行、と見分けるために使う
# （``get_legacy_management_numbers``）。
_OUTPUT_HEADER = [
    "管理番号", "医院名", "個人名", "実践事例名", "Drive URL", "処理日時", "元ファイル名",
]

# 医院フォルダURLシートのヘッダー（3列）。出力一覧シート（7列）とは別タブで、
# 医院ごとに 1 行、医院フォルダの Drive URL を記録する。
_CLINIC_SHEET_HEADER = ["医院番号", "医院名", "医院フォルダURL"]

# チームフォルダURLシート（``<出力シート名>_チーム``）のヘッダー（2列）。
# チーム事例をチーム別フォルダ（``チーム別/<所属チーム>/``）へも保存する
# Phase 28 で、チームフォルダの URL を運用者が一覧できるようにする。
_TEAM_SHEET_HEADER = ["チーム名", "チームフォルダURL"]


def _sheet_titles(service: Any, spreadsheet_id: str, budget_s: float) -> list[str]:
    """スプレッドシートのタブ名の一覧（読み取りの再試行の枠は ``budget_s`` 秒）。"""
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ), budget_s=budget_s)
    return [s["properties"]["title"] for s in meta.get("sheets", [])]


def _ensure_sheet_with_header(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    header: list[str],
    extend_header: bool = False,
    read_budget_s: float | None = None,
) -> bool:
    """指定シートが無ければ作成し、ヘッダー行が空なら書き込む（汎用ヘルパー）。

    出力一覧シート（7列）と医院フォルダURLシート（3列）と参加者マスター
    シート（5列）の 3 種類で使う。ヘッダーの列数は ``header`` の長さから動的に
    決める（A1 から N 列ぶん）。

    Args:
        service: Sheets API サービス
        spreadsheet_id: スプレッドシートID
        sheet_name: シート名（タブ名）
        header: ヘッダー行（列数はこのリスト長から決まる）
        extend_header: True のとき、既存のヘッダー行が ``header`` から最後の
            1 列を除いたもの（列追加前の旧ヘッダー）と **完全に一致** する場合に限り、
            新しいヘッダー全体を書き込む。運用者が編集したヘッダーには触れない。
        read_budget_s: タブ一覧・ヘッダー行の読み取りの再試行の枠（秒）。省略時は
            書き込みと同じ枠（``_SHEETS_WRITE_RETRY_BUDGET_S``）: 出力一覧・医院・
            チーム・``_バッチ管理`` への追記の直前に呼ぶため、準備の読み取りだけ
            2 分で諦めて Drive 保存済みの PDF の記録を落とさない。実行開始時に読む
            参加者マスター（``_ensure_master_sheet``）は通常の読み取りの枠を渡す
            （まだ何も書いていないので早く諦めてよい）。読み取りは throttle しない。

    Returns:
        本呼び出しでタブを **新規作成** したなら True、既存タブを再利用したなら
        False。呼び出し側が「初回作成かどうか」で警告レベルを切り替えるために使う
        （参加者マスターのサイレント空読み事故対策、P-022）。

    作成の応答が失われたとき:
        タブの作成（addSheet）がサーバーで反映された後に応答が失われる
        （タイムアウト / 5xx）と、``_execute`` の再試行は恒久エラーの HTTP 400
        「already exists」になる。このときはタブ一覧を読み直し、タブがあれば作成
        済みとして続ける（ヘッダーはいつもどおり確かめる）。新しいタブの最初の
        記録（Drive 保存済みの PDF の行）を落とさないため。読み直した一覧に無い
        「already exists」（大文字小文字だけが違う既存タブとの衝突など）は送出する。

    プロセス内キャッシュ:
        一度 ensure に成功した (spreadsheet_id, sheet_name) は
        ``_ENSURED_SHEETS`` に記録し、以後の呼び出しは API を叩かず即 False を
        返す。``append_output_record`` が 1 行ごとに本関数を呼ぶ設計のため、
        キャッシュが無いと 1000 行の書き込みで **2000 回超の read リクエスト**
        が発生し、Sheets の read quota（60/分/ユーザー、throttle 対象外）を
        確実に食い潰して 429 ストームになる。
    """
    cache_key = (spreadsheet_id, sheet_name)
    if cache_key in _ENSURED_SHEETS:
        return False
    if read_budget_s is None:
        read_budget_s = _SHEETS_WRITE_RETRY_BUDGET_S

    was_created = sheet_name not in _sheet_titles(
        service, spreadsheet_id, read_budget_s,
    )
    if was_created:
        try:
            _execute(service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={
                    "requests": [
                        {"addSheet": {"properties": {"title": sheet_name}}}
                    ]
                },
            ), write=True)
        except HttpError as exc:
            # 作成は反映されたが応答が失われ、再試行が 400「already exists」に
            # なった（docstring「作成の応答が失われたとき」）。
            already_exists = exc.status_code == 400 and "already exists" in exc.reason
            if not already_exists or sheet_name not in _sheet_titles(
                service, spreadsheet_id, read_budget_s,
            ):
                raise
            logger.info(
                f"Sheets: シート作成の応答が失われましたが、作成済みを確認しました "
                f"({sheet_name})"
            )
        else:
            logger.info(f"Sheets: シートを新規作成 ({sheet_name})")

    # ヘッダー range は列数に合わせて A1:<最終列>1 を組み立てる。
    last_col = chr(ord("A") + len(header) - 1)
    header_range = _range(sheet_name, f"A1:{last_col}1")
    current = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=header_range,
    ), budget_s=read_budget_s)
    current_values = current.get("values")
    extend = bool(
        extend_header and current_values and current_values[0] == header[:-1]
    )
    if not current_values or extend:
        _execute(service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=header_range,
            valueInputOption="RAW",
            body={"values": [header]},
        ), write=True)
        if extend:
            logger.info(
                f"Sheets: シートのヘッダーに「{header[-1]}」列を追加 ({sheet_name})"
            )
        else:
            logger.info(f"Sheets: シートのヘッダーを書き込み ({sheet_name})")

    _ENSURED_SHEETS.add(cache_key)
    return was_created


# ensure 済みシートのプロセス内キャッシュ（(spreadsheet_id, sheet_name)）。
# ``_ensure_sheet_with_header`` の docstring 参照。テストでは
# ``_reset_ensured_sheets_cache()`` でクリアする。
_ENSURED_SHEETS: set[tuple[str, str]] = set()


def _reset_ensured_sheets_cache() -> None:
    """ensure 済みシートキャッシュをクリアする（テスト用）。"""
    _ENSURED_SHEETS.clear()


def _ensure_output_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
) -> None:
    """出力一覧シート（7列）が無ければ作成し、ヘッダー行を書き込む。

    修正前の 6 列ヘッダーのままのタブには G 列「元ファイル名」の見出しを足す。
    """
    _ensure_sheet_with_header(
        service, spreadsheet_id, sheet_name, _OUTPUT_HEADER, extend_header=True
    )


def _ensure_clinic_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
) -> None:
    """医院フォルダURLシート（3列）が無ければ作成し、ヘッダー行を書き込む。"""
    _ensure_sheet_with_header(
        service, spreadsheet_id, sheet_name, _CLINIC_SHEET_HEADER
    )


def _ensure_team_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
) -> None:
    """チームフォルダURLシート（2列）が無ければ作成し、ヘッダー行を書き込む。"""
    _ensure_sheet_with_header(
        service, spreadsheet_id, sheet_name, _TEAM_SHEET_HEADER
    )


def get_processed_management_numbers(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> set[str]:
    """出力一覧シートの A列（管理番号）から、処理済み管理番号の集合を返す。

    重複検知（増分処理）に使う。入力フォルダに PDF を継続的に追加して
    ワークフローを再実行するとき、既に出力済みの管理番号を事前に把握し、
    download / Claude API 呼び出しの前にスキップ判定するためのキー集合。

    Args:
        spreadsheet_id: スプレッドシートID（省略時は設定値 ``SPREADSHEET_ID``）
        sheet_name: シート名（省略時は設定値 ``OUTPUT_SHEET_NAME``）

    Returns:
        処理済み管理番号の集合。空セル・ヘッダー行は除外する。
        シートが未作成（``_ensure_output_sheet`` 前）の場合や
        ``values`` キーが無い場合は空集合を返す。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()

    # 出力一覧シートがまだ作成されていない（初回実行）場合、A2:A の取得は
    # 400 エラーになる。シート一覧を先に確認し、未作成なら空集合で返す。
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        logger.info(
            f"Sheets: 出力一覧シート未作成のため処理済み管理番号は0件 ({sheet_name})"
        )
        return set()

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A2:A"),
    ))

    rows = result.get("values", [])
    processed = {
        row[0].strip()
        for row in rows
        if row and row[0] and row[0].strip()
    }
    logger.info(
        f"Sheets: 処理済み管理番号 {len(processed)}件を取得 ({sheet_name})"
    )
    return processed


# 出力一覧の D 列「実践事例名」がこれで始まる行は、メイン実践事例の行ではない
# （添付資料の行・チーム配布の行）。
_NON_MAIN_ROW_MARKERS = ("【添付資料】", "【チーム配布】")


def _is_main_row(management_number: str, sample_name: str) -> bool:
    """出力一覧の行（strip 済みの A 列・D 列）がメイン実践事例の行か。

    A 列が管理番号そのもの（空・「完了」マーカー・メモでない）で、D 列が
    ``【添付資料】`` / ``【チーム配布】`` で始まらない行。修正前の行の判定
    （``get_legacy_management_numbers``）と記録済みメインの出力先
    （``get_recorded_main_destinations``）が同じ規則を使うためのもの。
    """
    return (
        bool(management_number)
        and extract_management_number(management_number) == management_number
        and not sample_name.startswith(_NON_MAIN_ROW_MARKERS)
    )


def get_legacy_management_numbers(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> set[str]:
    """出力一覧シートのうち、修正前の形式で記録された行の A 列（管理番号）の集合を返す。

    修正前のコードは管理番号を切り詰めて記録していた（``256-04-03`` を
    ``256-04-0`` として記録）。修正後の行は G 列「元ファイル名」から A 列の
    管理番号が再現できる（``extract_management_number(G) == A``）。再現できない
    行（G 列が空・メモ書き・A 列が切り詰めのまま）を修正前の行とみなす。
    ``run_common.resolve_processed_keys`` が、こうした行に記録済みの PDF を
    再処理しないために使う。

    メイン実践事例の行だけを見る（``_is_main_row``。``get_recorded_main_destinations``
    と同じ除外）: 添付資料の行・チーム配布の行・A 列が管理番号でない行（「完了」
    マーカー・メモ）は数えない。修正前の添付資料の行の A 列は添付資料自身の番号
    （``256-04-1【添付資料】…`` なら ``256-04-1``）で、数えると旧ルールで同じ番号に
    なる未処理のメイン（``256-04-12【B3】読書…`` / ``256-04-11-0【B3】チーム実践…``）
    が処理済みと判定され、永久にスキップされる。

    Returns:
        修正前の行の管理番号の集合。シート未作成なら空集合。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        return set()

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A2:G"),
    ))
    legacy: set[str] = set()
    for row in result.get("values", []):
        cells = (list(row) + [""] * 7)[:7]
        mgmt = (cells[0] or "").strip()
        sample_name = (cells[3] or "").strip()
        source_file_name = (cells[6] or "").strip()
        if (
            _is_main_row(mgmt, sample_name)
            and extract_management_number(source_file_name) != mgmt
        ):
            legacy.add(mgmt)
    logger.info(
        f"Sheets: 修正前の形式の行の管理番号 {len(legacy)}件を取得 ({sheet_name})"
    )
    return legacy


class RecordedMains(NamedTuple):
    """出力一覧シートに記録済みのメイン実践事例の出力先（``get_recorded_main_destinations``）。

    Attributes:
        exact: 修正後の行（G 列「元ファイル名」から A 列の管理番号が再現できる =
            その PDF 自身の行）。``{管理番号: (医院名, 個人名)}``。同じ管理番号の
            行が複数あれば後の行。
        legacy: 修正前の形式の行（それ以外）。A 列は切り詰めた番号のことがあり
            （宿題 ``256-04-03`` の行が ``256-04-0``）、別のファイルの行かもしれない。
            ``{A 列の値: (医院名, 個人名)}``。同じ A 列の行どうしで出力先が
            食い違えば値は None（出力先を 1 つに決められない）。
    """

    exact: dict[str, tuple[str, str]]
    legacy: dict[str, tuple[str, str] | None]


def get_recorded_main_destinations(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> RecordedMains:
    """出力一覧シートに記録済みのメイン実践事例の出力先（医院名・個人名）を返す。

    過去の実行でメイン（``X-0``）を処理済みで、添付資料（``X-1``…）だけが
    後から入力フォルダに入ったとき、添付資料をメインと同じ
    ``<医院>/<個人>/`` フォルダへコピーするために使う
    （``run_common.resolve_attachment_case``）。

    添付資料の行（D 列が ``【添付資料】`` で始まる）・チーム配布の行
    （``【チーム配布】``）・管理番号でない A 列（「完了」マーカー等）は除き
    （``_is_main_row``）、残りを G 列「元ファイル名」で修正後の行と修正前の
    形式の行に分ける（``RecordedMains``）。

    Returns:
        ``RecordedMains``。シート未作成なら両方とも空。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        return RecordedMains(exact={}, legacy={})

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A2:G"),
    ))
    exact: dict[str, tuple[str, str]] = {}
    legacy: dict[str, tuple[str, str] | None] = {}
    for row in result.get("values", []):
        cells = (list(row) + [""] * 7)[:7]
        mgmt = (cells[0] or "").strip()
        sample_name = (cells[3] or "").strip()
        source_file_name = (cells[6] or "").strip()
        if not _is_main_row(mgmt, sample_name):
            continue
        destination = (cells[1] or "", cells[2] or "")
        if extract_management_number(source_file_name) == mgmt:
            exact[mgmt] = destination
        elif mgmt not in legacy:
            legacy[mgmt] = destination
        elif legacy[mgmt] != destination:
            legacy[mgmt] = None  # 同じ番号の修正前の行どうしで出力先が食い違う
    ambiguous = sum(1 for value in legacy.values() if value is None)
    logger.info(
        f"Sheets: 記録済みメイン実践事例 {len(exact)}件 + 修正前の形式の行の番号 "
        f"{len(legacy)}件（うち出力先が食い違う番号 {ambiguous}件）を取得 ({sheet_name})"
    )
    return RecordedMains(exact=exact, legacy=legacy)


def get_recorded_attachment_names(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> set[str]:
    """出力一覧シートの D列（実践事例名）から記録済み添付資料マーカーの集合を返す。

    添付資料は出力一覧シートに ``【添付資料】<元ファイル名>`` の形式で記録される
    （``run_common.passthrough_attachment``）。添付資料の重複判定を「メインの
    管理番号が処理済みか」ではなく「その添付資料自体が記録済みか」で行うための
    スナップショット。メイン処理後に添付資料だけ後から Drive へ追加されるケース
    や、メイン記録後・添付コピー前にクラッシュしたケースでも、添付資料を
    取りこぼさない（管理番号共有 dedup による恒久ロストの防止）。

    Returns:
        ``【添付資料】`` で始まる D 列値の集合。シート未作成なら空集合。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        return set()

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "D2:D"),
    ))
    rows = result.get("values", [])
    recorded = {
        row[0].strip()
        for row in rows
        if row and row[0] and row[0].strip().startswith("【添付資料】")
    }
    logger.info(
        f"Sheets: 記録済み添付資料 {len(recorded)}件を取得 ({sheet_name})"
    )
    return recorded


def append_output_record(
    management_number: str,
    clinic_name: str,
    person_name: str,
    sample_name: str,
    drive_url: str,
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
    processed_at: str | None = None,
    source_file_name: str = "",
    member_rows: list[dict[str, str]] | None = None,
) -> None:
    """出力一覧シートに1行追加する（管理番号 / 医院名 / 個人名 / 実践事例名 / Drive URL / 処理日時 / 元ファイル名）。

    Args:
        management_number: 管理番号（PDF ファイル名先頭から抽出済み。
            抽出できなかった場合は空文字列）
        clinic_name: 医院名
        person_name: 個人名
        sample_name: 実践事例名（元PDFファイル名）
        drive_url: アップロードしたPDFのDrive閲覧URL
        spreadsheet_id: スプレッドシートID（省略時は設定値）
        sheet_name: シート名（省略時は設定値 ``OUTPUT_SHEET_NAME``）
        processed_at: 処理日時文字列（省略時は現在時刻 ISO形式）
        source_file_name: 元ファイル名（G 列）。管理番号 ``management_number`` を
            抽出した PDF のファイル名（メイン = その PDF、チーム配布 = 報告者の PDF、
            添付資料 = その添付資料）。重複判定で修正前の行と見分けるのに使う。
        member_rows: チーム事例の配布先メンバーの行（各 ``clinic_name`` /
            ``person_name`` / ``sample_name`` / ``drive_url``）。報告者の行より前に、
            報告者の行と **同じ 1 回の追記** で書く（管理番号・処理日時・元ファイル名は
            報告者と同じ）。行ごとに追記すると、報告者の行だけ書けなかったときに
            同じ管理番号のメンバー行が残り、次の実行でその PDF が処理済みと判定されて
            報告者の行が欠けたままになる。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME
    processed_at = processed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    rows = [
        [
            management_number,
            member["clinic_name"],
            member["person_name"],
            member["sample_name"],
            member["drive_url"],
            processed_at,
            source_file_name,
        ]
        for member in member_rows or []
    ]
    rows.append([
        management_number,
        clinic_name,
        person_name,
        sample_name,
        drive_url,
        processed_at,
        source_file_name,
    ])

    service = _cached_sheets_service()
    _ensure_output_sheet(service, spreadsheet_id, sheet_name)

    _execute(service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A:G"),
        # RAW: 各値を入力された文字列のまま格納する。USER_ENTERED だと
        # 処理日時 "2026-05-21 14:28:42" が日付シリアル値（46163.23... など）に
        # 変換され、列の書式次第で生の数値が表示されてしまう。
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ), write=True)

    for row in rows:
        logger.info(
            f"Sheets: 出力一覧に追加 ({row[0]} / {mask_name(row[1])} / "
            f"{mask_name(row[2])} / {row[3]})"
        )


def append_completion_marker(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
    completed_at: str | None = None,
    summary: str = "",
) -> None:
    """出力一覧シートの最終行に「完了」マーカー行を 1 行追加する。

    全 PDF 処理が終わったことを運用者がシート上で一目で把握できるようにする
    （ログを開かなくても完了が分かる）。出力一覧シートの末尾に
    A 列に ``"完了"``、B 列に処理日時、C 列に件数サマリーを書く。

    Args:
        spreadsheet_id: スプレッドシートID（省略時は設定値）
        sheet_name: シート名（省略時は ``OUTPUT_SHEET_NAME``）
        completed_at: 完了日時文字列（省略時は現在時刻）
        summary: 件数サマリー（例 ``"成功 42件 / エラー 0件"``）。空でもよい。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME
    completed_at = completed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    service = _cached_sheets_service()
    _ensure_output_sheet(service, spreadsheet_id, sheet_name)

    _execute(service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A:F"),
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [["完了", completed_at, summary, "", "", ""]]},
    ), write=True)
    logger.info(
        f"Sheets: 完了マーカーを追記 ({sheet_name}, {completed_at}, {summary})"
    )


# ── バッチ状態管理シート（未回収バッチの検知 / 二重投入・二重課金防止） ──
# Anthropic Batch は投入後 24h 以内に処理され、結果は 29 日保持される。
# GHA ランが step3（ポーリング）/ step4（PDF生成）の途中で kill されると、
# 次の ``step=all`` 再実行は「何も記録されていない」ため全件を **再投入** して
# しまい、課金が倍増する（GHA ランナーは ephemeral で logs/batch_id.txt が
# 残らない）。バッチ ID をスプレッドシート（このシステム唯一の永続ストア）
# に記録し、再実行時に未回収バッチを検知して回収から自動再開する。
BATCH_STATE_SHEET_NAME = "_バッチ管理"
_BATCH_STATE_HEADER = ["記録日時", "対象シート", "バッチID", "状態"]
BATCH_STATE_SUBMITTED = "投入済み"
BATCH_STATE_DONE = "回収完了"
BATCH_STATE_EXPIRED = "期限切れ(結果喪失)"


def append_batch_record(
    target_sheet_name: str,
    batch_id: str,
    status: str,
    spreadsheet_id: str | None = None,
) -> None:
    """バッチ状態管理シートに 1 行追記する（append-only の状態遷移ログ）。

    Args:
        target_sheet_name: このバッチが紐づく出力一覧シート名（target_folder
            単位の識別キー）
        batch_id: Anthropic バッチ ID（``msgbatch_...``）
        status: ``BATCH_STATE_SUBMITTED`` / ``BATCH_STATE_DONE`` /
            ``BATCH_STATE_EXPIRED``
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")

    service = _cached_sheets_service()
    _ensure_sheet_with_header(
        service, spreadsheet_id, BATCH_STATE_SHEET_NAME, _BATCH_STATE_HEADER
    )

    recorded_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _execute(service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_range(BATCH_STATE_SHEET_NAME, "A:D"),
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [[recorded_at, target_sheet_name, batch_id, status]]},
    ), write=True)
    logger.info(
        f"Sheets: バッチ状態を記録 ({target_sheet_name} / {batch_id} / {status})"
    )


def _batch_state_rows(
    target_sheet_name: str,
    spreadsheet_id: str | None,
) -> list[tuple[str, str, str]]:
    """``_バッチ管理`` タブのうち ``target_sheet_name`` の行を
    ``(記録日時, バッチID, 状態)`` で返す（記録順）。タブ未作成なら空リスト。

    読み取りの再試行は書き込みと同じ枠（``_SHEETS_WRITE_RETRY_BUDGET_S``）:
    読めずに未回収バッチを見落とすと再投入（二重課金）になるため、通常の読み取り
    の 2 分では諦めない。枠を過ぎても読めなければ例外を送出する（空リストを
    返して「未回収なし」に見せることはしない）。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")

    service = _cached_sheets_service()
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ), budget_s=_SHEETS_WRITE_RETRY_BUDGET_S)
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if BATCH_STATE_SHEET_NAME not in existing_titles:
        return []

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(BATCH_STATE_SHEET_NAME, "A2:D"),
    ), budget_s=_SHEETS_WRITE_RETRY_BUDGET_S)

    rows: list[tuple[str, str, str]] = []
    for row in result.get("values", []):
        # 列: [記録日時, 対象シート, バッチID, 状態]
        if len(row) < 4:
            continue
        recorded_at, target, batch_id, status = (str(c).strip() for c in row[:4])
        if target == target_sheet_name and batch_id:
            rows.append((recorded_at, batch_id, status))
    return rows


def get_open_batch_ids(
    target_sheet_name: str,
    spreadsheet_id: str | None = None,
) -> list[str]:
    """未回収（投入済みだが回収完了/期限切れ記録が無い）バッチ ID を返す。

    ``step=all`` 実行の冒頭で呼び、未回収バッチがあれば **再投入せず** 結果
    回収から再開する（二重課金防止）。判定は append-only ログの集約:
    同じバッチ ID に ``回収完了`` / ``期限切れ`` 行が 1 つでもあれば closed。
    読み取りの再試行は書き込みと同じ枠（``_batch_state_rows``）。

    Returns:
        未回収バッチ ID のリスト（投入記録の出現順）。シート未作成なら空。
    """
    # 挿入順を保持する重複除去キーとして dict を使う（Python 3.7+ の dict は
    # 挿入順を保持する）。以前は list + ``not in``（線形探索）で、append-only
    # ログが年単位で増え続けると重複チェックが O(n²) になっていた
    # （``_バッチ管理`` タブは行を削除しない設計のため行数は増加し続ける）。
    submitted: dict[str, None] = {}
    closed: set[str] = set()
    for _recorded_at, batch_id, status in _batch_state_rows(
        target_sheet_name, spreadsheet_id,
    ):
        if status == BATCH_STATE_SUBMITTED:
            submitted.setdefault(batch_id, None)
        elif status in (BATCH_STATE_DONE, BATCH_STATE_EXPIRED):
            closed.add(batch_id)

    open_ids = [b for b in submitted if b not in closed]
    if open_ids:
        logger.warning(
            f"Sheets: 未回収バッチを検出 ({target_sheet_name}): {open_ids}"
        )
    return open_ids


def get_batch_submitted_at(
    target_sheet_name: str,
    batch_id: str,
    spreadsheet_id: str | None = None,
) -> datetime | None:
    """``_バッチ管理`` に記録された、そのバッチの投入日時（最初の「投入済み」行）。

    記録日時は ``append_batch_record`` が書いた ``%Y-%m-%d %H:%M:%S``（実行環境の
    時刻）。行が無い・読めない形式なら None（呼び出し側は「新しいかもしれない」
    として安全側に扱う）。
    """
    for recorded_at, bid, status in _batch_state_rows(
        target_sheet_name, spreadsheet_id,
    ):
        if bid == batch_id and status == BATCH_STATE_SUBMITTED:
            try:
                return datetime.strptime(recorded_at, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    return None


def get_recorded_clinic_numbers(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> set[str]:
    """医院フォルダURLシートの A列（医院番号）から記録済み医院番号の集合を返す。

    重複記録防止に使う。医院フォルダURLシートに既に行がある医院番号は、
    同じ実行内・後続実行で再度追記しないための事前スナップショット。

    Args:
        spreadsheet_id: スプレッドシートID（省略時は設定値 ``SPREADSHEET_ID``）
        sheet_name: 医院シート名（``<出力シート名>_医院``）。
            省略時は設定値 ``OUTPUT_SHEET_NAME``。

    Returns:
        記録済み医院番号の集合。空セル・ヘッダー行は除外する。
        シートが未作成（``_ensure_clinic_sheet`` 前）の場合や
        ``values`` キーが無い場合は空集合を返す。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()

    # 医院シートがまだ作成されていない（初回実行）場合、A2:A の取得は
    # 400 エラーになる。シート一覧を先に確認し、未作成なら空集合で返す。
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        logger.info(
            f"Sheets: 医院フォルダURLシート未作成のため記録済み医院番号は0件 "
            f"({sheet_name})"
        )
        return set()

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A2:A"),
    ))

    rows = result.get("values", [])
    recorded = {
        row[0].strip()
        for row in rows
        if row and row[0] and row[0].strip()
    }
    logger.info(
        f"Sheets: 記録済み医院番号 {len(recorded)}件を取得 ({sheet_name})"
    )
    return recorded


def append_clinic_folder_record(
    clinic_number: str,
    clinic_name: str,
    clinic_folder_url: str,
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> None:
    """医院フォルダURLシートに1行追加する（医院番号 / 医院名 / 医院フォルダURL）。

    シートが無ければヘッダー付きで自動作成する。重複記録の防止は呼び出し側の
    責務（``get_recorded_clinic_numbers`` で事前スナップショットを取る）。

    Args:
        clinic_number: 医院番号（管理番号の先頭セグメント、3〜5桁）
        clinic_name: 医院名（参加者マスターから引いた標準表記。空なら AI 抽出値）
        clinic_folder_url: 医院フォルダの Drive 閲覧 URL
        spreadsheet_id: スプレッドシートID（省略時は設定値）
        sheet_name: 医院シート名（``<出力シート名>_医院``）。
            省略時は設定値 ``OUTPUT_SHEET_NAME``。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()
    _ensure_clinic_sheet(service, spreadsheet_id, sheet_name)

    _execute(service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A:C"),
        # RAW: 各値を入力された文字列のまま格納する（医院番号の先頭ゼロや
        # URL が数式・数値に解釈されないようにする）。
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={
            "values": [
                [clinic_number, clinic_name, clinic_folder_url]
            ]
        },
    ), write=True)

    logger.info(
        f"Sheets: 医院フォルダURLシートに追加 "
        f"({clinic_number} / {clinic_name} / {clinic_folder_url})"
    )


def get_recorded_team_names(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> set[str]:
    """チームフォルダURLシートの A列（チーム名）から記録済みチーム名の集合を返す。

    重複記録防止に使う。チームフォルダURLシートに既に行があるチームは、
    同じ実行内・後続実行で再度追記しないための事前スナップショット。
    値はそのまま（strip のみ）返す。表記揺れの正規化は呼び出し側
    （``run_common.TeamFolderRecorder``）の責務。

    Args:
        spreadsheet_id: スプレッドシートID（省略時は設定値 ``SPREADSHEET_ID``）
        sheet_name: チームシート名（``<出力シート名>_チーム``）。
            省略時は設定値 ``OUTPUT_SHEET_NAME``。

    Returns:
        記録済みチーム名の集合。空セル・ヘッダー行は除外する。
        シートが未作成（``_ensure_team_sheet`` 前）の場合や
        ``values`` キーが無い場合は空集合を返す。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()

    # チームシートがまだ作成されていない（初回実行）場合、A2:A の取得は
    # 400 エラーになる。シート一覧を先に確認し、未作成なら空集合で返す。
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id
    ))
    existing_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if sheet_name not in existing_titles:
        logger.info(
            f"Sheets: チームフォルダURLシート未作成のため記録済みチームは0件 "
            f"({sheet_name})"
        )
        return set()

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A2:A"),
    ))

    rows = result.get("values", [])
    recorded = {
        row[0].strip()
        for row in rows
        if row and row[0] and row[0].strip()
    }
    logger.info(
        f"Sheets: 記録済みチーム {len(recorded)}件を取得 ({sheet_name})"
    )
    return recorded


def append_team_folder_record(
    team_name: str,
    team_folder_url: str,
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
) -> None:
    """チームフォルダURLシートに1行追加する（チーム名 / チームフォルダURL）。

    シートが無ければヘッダー付きで自動作成する。重複記録の防止は呼び出し側の
    責務（``get_recorded_team_names`` で事前スナップショットを取る）。

    Args:
        team_name: 所属チーム名（参加者マスター F 列の表記そのまま）
        team_folder_url: チームフォルダ（``チーム別/<チーム名>/``）の Drive 閲覧 URL
        spreadsheet_id: スプレッドシートID（省略時は設定値）
        sheet_name: チームシート名（``<出力シート名>_チーム``）。
            省略時は設定値 ``OUTPUT_SHEET_NAME``。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or OUTPUT_SHEET_NAME

    service = _cached_sheets_service()
    _ensure_team_sheet(service, spreadsheet_id, sheet_name)

    _execute(service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A:B"),
        # RAW: 各値を入力された文字列のまま格納する（チーム名や URL が
        # 数式・数値に解釈されないようにする）。
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={
            "values": [
                [team_name, team_folder_url]
            ]
        },
    ), write=True)

    logger.info(
        f"Sheets: チームフォルダURLシートに追加 "
        f"({mask_name(team_name)} / {team_folder_url})"
    )


# ── 参加者マスターシート（医院名標準化 + Gmail 下書き用ルックアップ表） ──


@dataclass
class MasterRecord:
    """参加者マスターシートの 1 行。

    1 行 per 個人。同じ医院（例 ``101``）には複数参加者がいる場合
    ``101-01``、``101-02`` … と並ぶ。医院名は重複記入されている前提。

    Attributes:
        management_number: A 列、管理番号（``101-01`` のような ``xxx-yy`` 形式）。
            先頭セグメント（``-`` の前）が医院コードで、PDF ファイル名から
            抽出した医院コードと突合する。
        clinic_name: B 列、医院名（標準表記。「開業準備中」等の固定文字列も入る）
        participant_name: C 列、参加者名（個人特定の突合キー）
        venue: D 列、申し込み会場（参照用）
        email: E 列、メールアドレス
        team: F 列、所属チーム（任意）。チーム事例（ファイル名に
            ``チーム実践_`` / ``チームMTG_`` を含む PDF）を、同じチームの
            全メンバーのフォルダへ配布するための突合キー。空なら配布なし
            （報告者のみ = 従来動作）。既存の 5 列タブは F が無いだけで
            そのまま動く（後方互換）。
    """
    management_number: str
    clinic_name: str
    participant_name: str
    venue: str
    email: str
    team: str = ""

    @property
    def clinic_number(self) -> str:
        """管理番号 ``101-01`` から医院コード ``101`` を派生させる。

        ``-`` を含まない管理番号は、そのまま医院コードとみなす（``101`` のみ
        が入っているケースをサポート）。空文字なら空文字を返す。
        """
        if not self.management_number:
            return ""
        return self.management_number.split("-", 1)[0]


_MASTER_SHEET_HEADER = [
    "管理番号", "医院名", "参加者名", "申し込み会場", "メールアドレス", "所属チーム"
]


# 個人名の表記揺れ吸収用文字テーブル。NFKC で吸収しきれない、
# ユーザー入力でよく混ざるパターンを最低限カバーする。
# - 全角/半角スペース、タブ、ノーブレークスペースは全削除
# - カタカナはひらがなに統一（半角カナは NFKC で全角に変換済み）
_WHITESPACE_PATTERN = re.compile(r"[\s　 ]+")


def _katakana_to_hiragana(text: str) -> str:
    """全角カタカナを全角ひらがなに変換する。"""
    result = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:  # ァ..ヶ
            result.append(chr(code - 0x60))
        else:
            result.append(ch)
    return "".join(result)


def _normalize_person_name(name: str) -> str:
    """個人名を突合用に強めに正規化する。

    手順:
        1. NFKC 正規化（全角/半角・互換文字を統一。半角カナ→全角カナも含む）
        2. 全種類の空白を削除（半角/全角/タブ/ノーブレーク）
        3. カタカナ → ひらがな統一（``ヤマダ`` と ``やまだ`` を一致扱い）
        4. 小文字化（ローマ字名の大文字小文字差を吸収）

    旧字体/新字体（``髙`` ↔ ``高`` 等）は変換しないため、マスター側で
    新字体に統一しておくのが前提。ファジーマッチで 1 文字差まで救う。

    Args:
        name: 比較対象の個人名

    Returns:
        正規化後の文字列。空入力なら空文字。
    """
    if not name:
        return ""
    normalized = unicodedata.normalize("NFKC", name)
    normalized = _WHITESPACE_PATTERN.sub("", normalized)
    normalized = _katakana_to_hiragana(normalized)
    return normalized.lower()


def _levenshtein_distance(a: str, a_other: str) -> int:
    """2 文字列のレーベンシュタイン距離（編集距離）を返す。

    Wagner-Fischer の動的計画法。文字列長が短い前提（個人名は通常 10 文字
    以下）なので素朴な O(len(a) * len(b)) 実装で十分。

    Args:
        a: 比較元
        a_other: 比較先

    Returns:
        編集距離（挿入/削除/置換 = それぞれコスト 1）。
    """
    if a == a_other:
        return 0
    if not a:
        return len(a_other)
    if not a_other:
        return len(a)

    previous = list(range(len(a_other) + 1))
    for i, ch_a in enumerate(a, start=1):
        current = [i] + [0] * len(a_other)
        for j, ch_b in enumerate(a_other, start=1):
            cost = 0 if ch_a == ch_b else 1
            current[j] = min(
                current[j - 1] + 1,       # 挿入
                previous[j] + 1,          # 削除
                previous[j - 1] + cost,   # 置換
            )
        previous = current
    return previous[-1]


def _is_master_record_row(row: list[Any]) -> bool:
    """参加者マスターの 1 行がレコードか（管理番号・医院名のどちらかが空白以外）。

    ``read_master_records`` の読み飛ばし規則と ``list_master_sheet_tabs`` の
    件数計算で共有する（両者の件数が食い違わないように）。
    """
    return any((cell or "").strip() for cell in row[:2])


def list_master_sheet_tabs(
    spreadsheet_id: str | None = None,
) -> dict[str, int]:
    """``参加者マスター(...)`` 形式のタブを全列挙し、各タブの参加者件数を返す。

    target_folder モードの事前チェック（``discover.resolve_context``）で、
    どのマスタータブを使うか・それが空でないかを **書き込み前に** 判定するのに
    使う。タブ名の一致判定は呼び出し側で行う。読み取り専用（タブの作成や
    ヘッダーの書き込みは一切しない）。

    件数は 2 行目以降で A 列（管理番号）か B 列（医院名）が空白以外の行数
    （``read_master_records`` が読み込むレコード数と同じ規則）。全タブ分を
    ``values().batchGet`` 1 回で取得する。

    Returns:
        ``{タブ名: 件数}``（API 戻り順）。該当タブが無ければ空 dict。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")

    service = _cached_sheets_service()
    meta = _execute(service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
    ))
    titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    tabs = [
        t for t in titles
        if t.startswith("参加者マスター(") and t.endswith(")")
    ]

    counts: dict[str, int] = {}
    if tabs:
        response = _execute(service.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id,
            ranges=[_range(t, "A2:B") for t in tabs],
        ))
        # valueRanges は ranges と同じ順序で 1 対 1 に返る（API 仕様）。
        for tab, value_range in zip(
            tabs, response.get("valueRanges", []), strict=True,
        ):
            counts[tab] = sum(
                1 for row in value_range.get("values", [])
                if _is_master_record_row(row)
            )

    listing = ", ".join(f"{t}={n}件" for t, n in counts.items()) or "なし"
    logger.info(
        f"Sheets: 参加者マスタータブ候補 {len(counts)} 件: {listing}"
    )
    return counts


def _ensure_master_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
) -> bool:
    """参加者マスターシート（5列）が無ければ作成し、ヘッダー行を書き込む。

    本タブを「**今回の呼び出しで**」新規作成した場合は、運用者が見落とさない
    よう WARNING を出す。マスタータブが空のまま実行されると Gmail 下書きの TO が
    全件空になる事故（過去発生）の再発防止（P-022）。

    Returns:
        本呼び出しで新規作成したなら True。既存タブを再利用したなら False。
    """
    # 実行開始時の読み取り（まだ何も書いていない）なので、準備の読み取りも
    # 通常の読み取りの枠（2 分）で諦める。
    was_created = _ensure_sheet_with_header(
        service, spreadsheet_id, sheet_name, _MASTER_SHEET_HEADER,
        read_budget_s=_SHEETS_READ_RETRY_BUDGET_S,
    )
    if was_created:
        logger.warning(
            f"参加者マスタータブ '{sheet_name}' をスプレッドシート "
            f"{spreadsheet_id} に新規作成しました（ヘッダーのみの空タブ）。"
            f"このまま PDF 処理を実行すると、参加者の lookup が全件失敗し、"
            f"Gmail 下書きの TO が全件空になります。"
            f"スプレッドシートのタブにデータを投入してから再実行してください。"
        )
    return was_created


# 参加者マスターのプロセス内キャッシュ（key = (spreadsheet_id, sheet_name)）。
# batch モードは未回収バッチの回収（resume）と通常フローの step4 で同じタブを
# 2 回読み得る。「同一ラン内でマスターは不変」という既存前提（Step4 docstring の
# 「スナップショット」・``find_or_create_clinic_folder`` のコメント）に従い
# メモ化する。1 ラン = 1 プロセスなので staleness は問題にならない。
_MASTER_CACHE: dict[tuple[str, str], list["MasterRecord"]] = {}


def reset_master_records_cache() -> None:
    """参加者マスターキャッシュをクリアする（テスト用）。"""
    _MASTER_CACHE.clear()


def read_master_records(
    spreadsheet_id: str | None = None,
    sheet_name: str | None = None,
    *,
    create_if_missing: bool = True,
) -> list[MasterRecord]:
    """参加者マスターシートを全件読み取る（プロセス内メモ化つき）。

    シートが存在しなければ自動作成（ヘッダーのみ書き込む）して空リストを返す
    （``create_if_missing=False`` のときは作成せず WARNING を出して空リスト）。
    形式不正のメール (``_validate_email`` で False) は警告して空扱い、行自体は
    残す（医院名 lookup には使えるため）。医院管理番号も医院名も両方空の行は
    空行として読み飛ばす。

    同一プロセス内の 2 回目以降はキャッシュを返す（同一ラン内でマスターは
    不変というスナップショット前提）。

    Args:
        spreadsheet_id: スプレッドシート ID。省略時は ``config.SPREADSHEET_ID``。
        sheet_name: タブ名。省略時は ``MASTER_SHEET_NAME``。
        create_if_missing: False ならタブを自動作成しない（読み取り専用）。
            target_folder モードは、空タブを作ると後の名寄せで誤って選ばれる
            ため False で呼ぶ。プロファイルモードは従来どおり True。

    Returns:
        全行を ``MasterRecord`` のリストで返す。空行はスキップ。
    """
    spreadsheet_id = spreadsheet_id or SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("SPREADSHEET_IDが設定されていません")
    sheet_name = sheet_name or MASTER_SHEET_NAME

    cache_key = (spreadsheet_id, sheet_name)
    cached = _MASTER_CACHE.get(cache_key)
    if cached is not None:
        return cached

    service = _cached_sheets_service()
    if create_if_missing:
        _ensure_master_sheet(service, spreadsheet_id, sheet_name)
    else:
        meta = _execute(service.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
        ))
        titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
        if sheet_name not in titles:
            logger.warning(
                f"Sheets: 参加者マスタータブ '{sheet_name}' がありません"
                f"（自動作成はしません）"
            )
            return []

    result = _execute(service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=_range(sheet_name, "A:F"),
    ))

    rows = result.get("values", [])
    if not rows:
        # ヘッダーすら無い状態（API は完全空のシートでは values キーを返さない）。
        # 直前に作成したなら _ensure_master_sheet が WARNING 済みなので INFO で OK。
        logger.info(
            f"Sheets: 参加者マスターシートが空 (ヘッダーのみ): {sheet_name}"
        )
        empty: list[MasterRecord] = []
        _MASTER_CACHE[cache_key] = empty
        return empty

    records: list[MasterRecord] = []
    # ヘッダー行はスキップ（A1 はヘッダー）
    for i, row in enumerate(rows[1:], start=2):
        # 列が足りない場合は空文字で補完
        while len(row) < 6:
            row.append("")

        management_number = (row[0] or "").strip()
        clinic_name = (row[1] or "").strip()
        participant_name = (row[2] or "").strip()
        venue = (row[3] or "").strip()
        email = (row[4] or "").strip()
        team = (row[5] or "").strip()

        # 管理番号も医院名も両方空の行は無視（空行 / コメント行扱い）
        if not _is_master_record_row(row):
            continue

        if email and not _validate_email(email):
            logger.warning(
                f"Sheets: 参加者マスター 行{i} メールアドレスの形式が不正のため空扱い"
            )
            email = ""

        records.append(MasterRecord(
            management_number=management_number,
            clinic_name=clinic_name,
            participant_name=participant_name,
            venue=venue,
            email=email,
            team=team,
        ))

    if not records:
        # ヘッダーは存在するが行が無いケース。Gmail 下書きの TO が全件空に
        # なるため、サイレントに INFO で流すのではなく WARNING を出す（P-022）。
        logger.warning(
            f"Sheets: 参加者マスター '{sheet_name}' は 0 件です（ヘッダーのみ）。"
            f"このまま PDF 処理を実行すると Gmail 下書きの TO が全件空になります。"
        )
    else:
        logger.info(
            f"Sheets: 参加者マスター {len(records)}件を取得 ({sheet_name})"
        )
    _MASTER_CACHE[cache_key] = records
    return records


def _normalize_clinic_number(clinic_number: str) -> str:
    """医院番号を比較用に正規化（先頭ゼロ除去）。

    PDF ファイル名と参加者マスターで医院番号のゼロパディング桁数が異なる
    ケース（``"001"`` と ``"00001"`` を同一医院として扱う）を吸収するため、
    先頭ゼロを除去してから比較する。空文字は空文字を返す。``"000"`` のような
    全部ゼロのケースは ``"0"`` を返す（lstrip 後が空になるのを避ける）。
    """
    if not clinic_number:
        return ""
    stripped = clinic_number.lstrip("0")
    return stripped or "0"


# ファジー一致を許可する個人名の最小文字数（正規化後）。1-2 文字の CJK 名は
# Levenshtein 距離 1 で他人を誤って巻き込むリスクが高い（例: ``木`` ↔ ``林``
# は距離 1 で同一クリニックの別人を誤マッチする）ため、短すぎる名前では
# ファジー一致を無効化し、完全一致のみ採用する（P-022）。
_FUZZY_MIN_LENGTH = 3


def lookup_clinic_name(
    records: list[MasterRecord],
    clinic_number: str,
) -> str:
    """医院コードから標準医院名を引く。

    A 列の管理番号 (``101-01`` 等) の先頭セグメント (``101``) が
    ``clinic_number`` と一致する最初の行の ``clinic_name`` を返す。複数行
    ある場合は最初に見つかった値を使う（同一医院は同じ医院名で登録されて
    いる前提）。一致行がない、または医院名が空文字なら空文字を返す。

    Args:
        records: ``read_master_records`` の戻り値
        clinic_number: 医院コード（``101`` のような数字部分）

    Returns:
        標準医院名。未登録なら空文字。呼び出し側は空文字なら AI 抽出値で代用。
    """
    if not clinic_number:
        return ""

    norm_target = _normalize_clinic_number(clinic_number)
    for r in records:
        if (
            _normalize_clinic_number(r.clinic_number) == norm_target
            and r.clinic_name
        ):
            return r.clinic_name
    return ""


def find_team_members(
    records: list[MasterRecord],
    team: str,
) -> list[MasterRecord]:
    """指定チームに所属する参加者マスター行を全件返す。

    チーム事例（``チーム実践_`` / ``チームMTG_``）を、報告者と同じチームの
    全メンバーのフォルダへ配布するための配布先解決。チーム名の比較は
    ``normalize_name_for_match``（NFKC + 全空白除去）で行い、全角/半角・
    空白の表記揺れ（``A班`` と ``Ａ班`` 等）を吸収する（P-009: 比較は
    正規化形・保持は元表記）。

    Args:
        records: ``read_master_records`` の戻り値
        team: 報告者の所属チーム（F 列の値）

    Returns:
        同じチームの ``MasterRecord`` リスト（報告者自身も含む）。
        ``team`` が空なら空リスト。同一人物とみなせる行
        （医院番号 + 正規化参加者名が同じ）は 1 件に重複除去する。
    """
    if not team:
        return []
    target = normalize_name_for_match(team)

    members: list[MasterRecord] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        if not record.team:
            continue
        if normalize_name_for_match(record.team) != target:
            continue
        key = (
            record.clinic_number,
            normalize_name_for_match(record.participant_name),
        )
        if key in seen:
            continue
        seen.add(key)
        members.append(record)
    return members


def lookup_participant_by_management_number(
    records: list[MasterRecord],
    pdf_management_number: str,
) -> MasterRecord | None:
    """PDF の管理番号（例 ``256-04-11-0``）から参加者マスターの行を引く。

    マスターの管理番号は個人単位の ``NNN-NN``（2 セグメント）、PDF の管理番号
    は提出単位のコード全体。前方一致
    （``pdf_mgmt == master_mgmt`` または ``pdf_mgmt.startswith(master_mgmt + "-")``）
    で個人行を特定する。

    PDF の ``NNN-NN`` が個人のキーとして正しいのは **チーム事例だけ**（ユーザー
    確認済みの運用で、チーム事例の PDF の ``NNN-NN`` はマスターの個人番号と一致
    する）。チーム事例の報告者の特定（``run_common.resolve_person_name`` /
    ``distribute_team_copies`` / ``distribute_to_team_folder``。3 か所とも同じ
    キーで引くので、報告者のフォルダと配布先が食い違わない）にだけ使う。
    通常の実践事例・添付資料では 2 番目のセグメントが提出の通し番号で、個人番号
    ではない（実測で約 3 割が別人になる）。個人の推定やフォールバックに使わないこと。

    Returns:
        マッチした ``MasterRecord``。複数マッチ時は管理番号が最長の行
        （最も具体的な行）。マッチ無しなら None。
    """
    if not pdf_management_number:
        return None
    pdf_mgmt = pdf_management_number.strip()

    best: MasterRecord | None = None
    for r in records:
        master_mgmt = (r.management_number or "").strip()
        if not master_mgmt:
            continue
        if pdf_mgmt == master_mgmt or pdf_mgmt.startswith(master_mgmt + "-"):
            if best is None or len(master_mgmt) > len(
                (best.management_number or "").strip()
            ):
                best = r
    return best


def lookup_email_by_clinic_and_person(
    records: list[MasterRecord],
    clinic_number: str,
    person_name: str,
) -> str:
    """医院コード + 個人名から参加者のメールアドレスを引く。

    突合手順:
        1. 管理番号 (A 列) の先頭セグメントが ``clinic_number`` と一致する
           行に絞り込む（``101-01`` の管理番号は医院コード ``101`` として扱う）
        2. 個人名 (C 列) を ``_normalize_person_name`` で正規化して
           比較（NFKC + 全空白除去 + ひらがな統一 + 小文字化）
        3. 完全一致行が 1 件 → そのメールを返す
        4. 完全一致行が 2 件以上 → 警告ログ + 先頭採用
        5. 完全一致なし → Levenshtein 距離 ≤ 1 でファジー一致を試行
        6. ファジー一致 1 件 → そのメールを返す（fuzzy match ログを残す）
        7. ファジー一致 2 件以上 → 警告ログ + 先頭採用
        8. ヒットなし → 空文字を返す（呼び出し側は宛先空で下書きを作る）

    Args:
        records: ``read_master_records`` の戻り値
        clinic_number: 医院コード（``001`` のような数字部分）
        person_name: PDF 本文から AI 抽出した個人名

    Returns:
        メールアドレス。未登録、または空文字なら空文字を返す。
    """
    if not clinic_number or not person_name:
        return ""

    norm_clinic_target = _normalize_clinic_number(clinic_number)
    candidates = [
        r for r in records
        if _normalize_clinic_number(r.clinic_number) == norm_clinic_target
    ]
    if not candidates:
        logger.warning(
            f"参加者マスター: 医院管理番号 {clinic_number} に該当行なし "
            f"(PDF 個人名={mask_name(person_name)})"
        )
        return ""

    normalized_target = _normalize_person_name(person_name)

    # 完全一致（正規化後）
    exact = [
        r for r in candidates
        if _normalize_person_name(r.participant_name) == normalized_target
    ]
    if len(exact) == 1:
        return exact[0].email
    if len(exact) > 1:
        logger.warning(
            f"参加者マスター: 医院 {clinic_number} に同姓同名複数ヒット "
            f"({mask_name(person_name)} で {len(exact)}件) → 先頭採用"
        )
        return exact[0].email

    # ファジー一致を試す前に、個人名が短すぎる（1-2 文字 CJK 等）場合は
    # 距離 1 で他人を誤マッチするリスクが高いため、ファジー一致をスキップ
    # して完全一致のみ採用する（P-022）。
    if len(normalized_target) < _FUZZY_MIN_LENGTH:
        logger.warning(
            f"参加者マスター: 個人名 {mask_name(person_name)} が短すぎてファジー一致を"
            f"スキップ (医院 {clinic_number} 内に完全一致なし、誤マッチ防止のため"
            f"距離 1 候補は採用しない)"
        )
        return ""

    # ファジー一致（Levenshtein 距離 ≤ 1）
    fuzzy = [
        r for r in candidates
        if _levenshtein_distance(
            _normalize_person_name(r.participant_name), normalized_target
        ) <= 1
    ]
    if len(fuzzy) == 1:
        logger.info(
            f"参加者マスター: ファジー一致採用 "
            f"(PDF={mask_name(person_name)} ↔ "
            f"マスター={mask_name(fuzzy[0].participant_name)})"
        )
        return fuzzy[0].email
    if len(fuzzy) > 1:
        logger.warning(
            f"参加者マスター: 医院 {clinic_number} にファジー候補複数 "
            f"({mask_name(person_name)} で {len(fuzzy)}件) → 先頭採用 "
            f"({fuzzy[0].participant_name!r})"
        )
        return fuzzy[0].email

    logger.warning(
        f"参加者マスター: 医院 {clinic_number} 内に "
        f"個人名 {person_name!r} に一致する参加者なし"
    )
    return ""
