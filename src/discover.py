"""Drive フォルダ自動検出システム。

INPUT_ROOT 配下のサブフォルダから動的に処理対象を解決し、
出力フォルダ・スプレッドシートタブを自動派生する。

設計コンセプト（Convention over Configuration）:
    [現状] プロファイル YAML + Secret 追加が新セミナーごとに必要
    [新規] INPUT_ROOT 直下のサブフォルダを auto-discover、出力フォルダ・
           シートタブを自動派生

ユーザーの作業:
    1. Drive で ``DRIVE_INPUT_ROOT`` 配下にサブフォルダ作成
    2. そのフォルダに PDF をアップロード
    3. ワークフロー実行時に ``target_folder: <フォルダ名>`` と入力

システムが自動でやること:
    1. ``DRIVE_INPUT_ROOT`` 配下から ``target_folder`` 名のフォルダを検索
       （``normalize_name_for_match`` で表記揺れ吸収。前後の空白・引用符や、
       直下フォルダの Drive URL も受け付ける）
    2. 使う参加者マスタータブを決め、空でないことを確認（読み取りのみ。
       見つからなければ何も書き込まずに停止し、既存タブの一覧を表示する）
    3. ``DRIVE_OUTPUT_ROOT`` 配下に同名フォルダを作成（既存ならスキップ）
    4. ``SPREADSHEET_ID`` に同名タブを作成（既存ならスキップ）
    5. 既存処理パイプライン（PDF 取得 → Claude API → コメント PDF 生成
       → 結合 → Drive 保存 → Sheets 追記）を実行

管理番号は採番せず、実践事例 PDF のファイル名先頭のコード全体（例 ``256-16-0`` /
``256-04-03`` / ``256-04-11-0``）から抽出する（``src.utils.extract_management_number``
を参照）。

後方互換性:
    既存の ``--profile`` モード（``jissen_default`` / ``jissen_2024_q1`` 等）
    と既存の ``DRIVE_FOLDER_ID`` / ``DRIVE_OUTPUT_FOLDER_ID`` などの Secret は
    引き続き使用可能。本モジュールは追加機能であり、既存挙動を一切変更しない。
"""

from __future__ import annotations

import difflib
import logging
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass
from typing import Any

from src import drive_client, sheets_client
from src.config import GOOGLE_API_NUM_RETRIES, MASTER_SHEET_NAME
from src.errors import OperatorInputError, missing_secret_message
from src.profile import ProfileConfig, load_profile
from src.run_common import MasterSheetEmptyError
from src.utils import normalize_name_for_match, suggest_similar_names

logger = logging.getLogger("jissen_comment")


@dataclass(frozen=True)
class DiscoveredContext:
    """target_folder から解決された実行コンテキスト。

    Attributes:
        target_folder_name: 元の表記（ログ・表示用）。Drive 上のフォルダ名そのまま。
        input_folder_id: 入力サブフォルダの Drive ID。
        output_folder_id: 出力サブフォルダの Drive ID（自動作成済み）。
        output_sheet_name: スプレッドシートのタブ名。
        master_sheet_name: 参照すべき参加者マスタータブ名。``resolve_context`` が
            既存タブの名寄せ（``resolve_master_sheet_name``）で決定する
            （実在し、参加者が 1 件以上あるタブ）。
    """
    target_folder_name: str
    input_folder_id: str
    output_folder_id: str
    output_sheet_name: str
    master_sheet_name: str


@dataclass(frozen=True)
class RunConfig:
    """main / batch_main の実行時に使う、プロファイル / 自動検出のどちらでも
    統一的に扱える設定。``step1_prepare`` / ``step4_generate_pdfs`` がこの
    インターフェースだけに依存することで、分岐コードを最小化する。

    ``master_sheet_name`` は参加者マスターシート名（医院名標準化 + Gmail
    下書きの TO ルックアップ用）。自動検出モードでは ``resolve_context`` が
    既存の ``参加者マスター(<セミナー名>)`` タブから名寄せで決める。セミナー
    ごとに 1 タブで運用する想定で、対象セミナーの参加者を独立したタブで保持する。

    ``master_sheet_strict`` は「タブ不在 / 0 件」を HARD FAIL にする運用フラグ。
    自動検出モードでは ``True``（マスタータブ準備漏れを即停止で検知し、
    タブの自動作成もしない）、プロファイルモードでは ``False``（共有
    ``参加者マスター`` を 1 枚で使い回す既存運用の互換性維持）。

    ``input_folder_name`` は入力フォルダの表示名（自動検出モードのみ。
    プロファイルモードはフォルダ ID しか持たないため空）。
    """
    display_name: str
    input_folder_id: str
    output_folder_id: str
    output_sheet_name: str
    master_sheet_name: str = MASTER_SHEET_NAME
    master_sheet_strict: bool = False
    input_folder_name: str = ""

    @classmethod
    def from_profile(cls, profile: ProfileConfig) -> "RunConfig":
        return cls(
            display_name=(
                f"プロファイル: {profile.display_name} ({profile.name}, "
                f"document_type={profile.document_type}, period={profile.period})"
            ),
            input_folder_id=profile.input_folder_id,
            output_folder_id=profile.output_folder_id,
            output_sheet_name=profile.output_sheet_name,
            master_sheet_name=profile.master_sheet_name,
            master_sheet_strict=False,
        )

    @classmethod
    def from_discovered(cls, ctx: DiscoveredContext) -> "RunConfig":
        # 参加者マスタータブ名は ``resolve_context`` 内で
        # ``resolve_master_sheet_name`` により既存タブの名寄せ（フォルダ名が
        # セミナー名を含むかの部分一致 + 最長一致）で決定・空でないことまで
        # 確認済み（見つからなければ resolve_context が停止している）。
        return cls(
            display_name=f"自動検出: {ctx.target_folder_name}",
            input_folder_id=ctx.input_folder_id,
            output_folder_id=ctx.output_folder_id,
            output_sheet_name=ctx.output_sheet_name,
            master_sheet_name=ctx.master_sheet_name,
            master_sheet_strict=True,
            input_folder_name=ctx.target_folder_name,
        )


def resolve_run_config(
    profile_name: str | None,
    target_folder: str | None,
) -> RunConfig:
    """``profile_name`` / ``target_folder`` のどちらが指定されたかで設定を解決する。

    優先順位: target_folder > profile_name > "jissen_default"（後方互換）。
    両方指定はエントリポイントの argparse 排他で防止されている。
    """
    if target_folder:
        from src.config import DRIVE_INPUT_ROOT, DRIVE_OUTPUT_ROOT, SPREADSHEET_ID
        ctx = resolve_context(
            target_folder=target_folder,
            input_root_id=DRIVE_INPUT_ROOT,
            output_root_id=DRIVE_OUTPUT_ROOT,
            spreadsheet_id=SPREADSHEET_ID,
        )
        return RunConfig.from_discovered(ctx)

    return RunConfig.from_profile(load_profile(profile_name or "jissen_default"))


def handle_list_mode(logger_: logging.Logger | None = None) -> None:
    """``--target-folder __list__`` の処理。候補名を列挙してログ出力する。

    Raises:
        OperatorInputError: ``DRIVE_INPUT_ROOT`` が未設定（候補を列挙できない
            ため、成功扱いで終わらせず停止理由を表示する）。
    """
    log = logger_ or logger
    from src.config import DRIVE_INPUT_ROOT
    if not DRIVE_INPUT_ROOT:
        raise OperatorInputError(missing_secret_message("DRIVE_INPUT_ROOT"))
    names = list_target_folder_names(DRIVE_INPUT_ROOT)
    log.info(f"利用可能な target_folder ({len(names)} 件): {names}")


def list_input_subfolders(
    input_root_id: str,
    service: Any | None = None,
) -> list[dict[str, str]]:
    """INPUT_ROOT 配下のサブフォルダを全件取得する（pageToken 対応）。

    Args:
        input_root_id: 親フォルダの Drive ID
        service: 既存の Drive API サービス（指定されない場合は新規構築）

    Returns:
        ``[{"id": "...", "name": "..."}, ...]`` 形式のリスト。順序は API 戻り順。

    Notes:
        - Drive API は 1 ページ最大 1000 件しか返さないため、``nextPageToken``
          を必ずループで辿る（lessons.md P-010）。
        - 共有ドライブ対応のため ``supportsAllDrives=True`` /
          ``includeItemsFromAllDrives=True`` を渡す。
    """
    if not input_root_id:
        raise ValueError("input_root_id が空です")

    service = service or drive_client.get_drive_service()
    query = (
        f"'{input_root_id}' in parents "
        f"and mimeType='application/vnd.google-apps.folder' "
        f"and trashed=false"
    )

    all_folders: list[dict[str, str]] = []
    page_token: str | None = None
    while True:
        response = service.files().list(
            q=query,
            fields="nextPageToken, files(id, name)",
            pageSize=drive_client.DRIVE_PAGE_SIZE,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=GOOGLE_API_NUM_RETRIES)
        all_folders.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    logger.info(
        f"Drive: INPUT_ROOT 配下サブフォルダ {len(all_folders)} 件を検出 "
        f"(parent={input_root_id})"
    )
    return all_folders


# 入力を囲んでいたら取り除く引用符（コピー＆ペーストで紛れ込みやすいもの）。
# 外すのは前後で組になっているときだけ: 「」『』 と、" “ ” どうし・' ‘ ’ どうし
# （IME やコピー元で向きが揃わないことがあるため、同じ種類なら向きは問わない）。
_QUOTE_CHARS = "\"'「」『』“”‘’"
_BRACKET_PAIRS = {"「": "」", "『": "』"}
_DOUBLE_QUOTES = "\"“”"
_SINGLE_QUOTES = "'‘’"

# エラーメッセージで DRIVE_INPUT_ROOT を指す呼び方（README の用語に合わせる）。
_INPUT_ROOT_LABEL = "入力用の親フォルダ（DRIVE_INPUT_ROOT）"

# URL らしい入力: ``https://`` 等のスキーム付き / ``www.`` 始まり / ``ドメイン/…``。
_URL_LIKE_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.\-]*://|www\.|[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.[a-z]{2,}/)",
    re.IGNORECASE,
)
# 入力の途中にある URL（``<https://…>`` / ``URL: https://…`` のような貼り付け）。
_URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# Drive のフォルダ ID らしい並び（英数字・_・- が 20 文字以上）。
_ID_LIKE_RE = re.compile(r"[A-Za-z0-9_\-]{20,}")
_DRIVE_FOLDER_PATH_RE = re.compile(r"/folders/([A-Za-z0-9_\-]+)")

_MASTER_TAB_PREFIX = "参加者マスター("
_MASTER_TAB_SUFFIX = ")"
_MASTER_HEADER_TEXT = "管理番号 / 医院名 / 参加者名 / 申し込み会場 / メールアドレス / 所属チーム"


def _is_enclosing_pair(first: str, last: str) -> bool:
    """``first`` と ``last`` が、入力を囲む引用符の組か。"""
    return (
        _BRACKET_PAIRS.get(first) == last
        or (first in _DOUBLE_QUOTES and last in _DOUBLE_QUOTES)
        or (first in _SINGLE_QUOTES and last in _SINGLE_QUOTES)
    )


def clean_cli_text(value: str) -> str:
    """ワークフロー入力の文字列を整える（NFKC → 前後の空白・囲みの引用符を除去）。

    コピー＆ペーストで紛れ込みやすい前後の空白・改行と、``"名前"`` /
    ``「名前」`` のような囲みの引用符の組を取り除く（重なっていても繰り返し除去）。
    外すのは前後で組になっている引用符だけで、``経営塾「実践編」`` のように名前の
    端にある括弧は残す。空白と引用符だけの入力は空文字にする。
    """
    text = unicodedata.normalize("NFKC", value).strip()
    while len(text) >= 2 and _is_enclosing_pair(text[0], text[-1]):
        text = text[1:-1].strip()
    if all(char in _QUOTE_CHARS or char.isspace() for char in text):
        return ""
    return text


def resolve_context(
    target_folder: str,
    input_root_id: str,
    output_root_id: str,
    spreadsheet_id: str,
    service_drive: Any | None = None,
    service_sheets: Any | None = None,
) -> DiscoveredContext:
    """``target_folder`` 名から実行コンテキストを解決する。

    手順（書き込みは 3 だけ。1・2 で停止したときは Drive・スプレッドシートに
    何も残らない）:
        1. ``INPUT_ROOT`` 配下から ``target_folder`` のフォルダを探す（読み取り。
           ``_match_target_folder``）。
        2. 参加者マスタータブの一覧と件数を読み、使うタブを決める（読み取り。
           ``resolve_master_sheet_name``。無い / 空なら停止）。
        3. ``OUTPUT_ROOT`` 配下に同名フォルダを find_or_create。
        出力シートのタブ名はフォルダ名と同じ（実際の作成は append 時に
        ``sheets_client`` が冪等に行う。ここでは名前だけ決める）。

    Args:
        target_folder: ユーザー指定のフォルダ名（表記揺れ・前後の空白や囲みの
            引用符、直下フォルダの Drive URL を許容）
        input_root_id: 入力 ROOT の Drive ID
        output_root_id: 出力 ROOT の Drive ID
        spreadsheet_id: 出力先スプレッドシートの ID（タブ名は actual_name と同じ）
        service_drive: 既存の Drive API サービス（テスト時の注入用）
        service_sheets: 既存の Sheets API サービス（テスト時の注入用、
            本関数では未使用だが API 一貫性のため受ける）

    Returns:
        ``DiscoveredContext``

    Raises:
        OperatorInputError: ``target_folder`` が空・見つからない・URL、または
            各種 Secret が未設定（``ValueError`` のサブクラス）。
        MasterSheetEmptyError: 使える参加者マスタータブが無い / 空。
    """
    target = clean_cli_text(target_folder or "")
    if not target:
        raise OperatorInputError(
            "target_folder が空です（空白や引用符だけが入力されています）。"
            "処理するフォルダの名前を入力してください。"
        )
    for secret_name, value in (
        ("DRIVE_INPUT_ROOT", input_root_id),
        ("DRIVE_OUTPUT_ROOT", output_root_id),
        ("SPREADSHEET_ID", spreadsheet_id),
    ):
        if not value:
            raise OperatorInputError(missing_secret_message(secret_name))

    # 1. INPUT_ROOT 配下のサブフォルダから対象を特定（読み取りのみ）
    folders = list_input_subfolders(input_root_id, service_drive)
    matched = _match_target_folder(target_folder, folders)
    actual_name = matched["name"]  # Drive 上の元表記を採用（表示優先）
    input_folder_id = matched["id"]

    matched_by_name = normalize_name_for_match(actual_name) in {
        normalize_name_for_match(target_folder), normalize_name_for_match(target),
    }
    if not matched_by_name:
        logger.info(f"Drive: target_folder の URL からフォルダを特定 (実体='{actual_name}')")
    elif actual_name != target_folder:
        logger.info(
            f"Drive: target_folder 表記揺れを検知 "
            f"(要求='{target_folder}', 実体='{actual_name}')"
        )

    # 2. 参加者マスタータブの名寄せ + 空チェック（読み取りのみ）。最初の書き込み
    #    （3 の出力フォルダ作成）より前に行い、停止時にゴミを残さない。
    #    タブ一覧の取得失敗は握りつぶさない（名寄せ不能のまま進めない）。
    tab_counts = sheets_client.list_master_sheet_tabs(spreadsheet_id)
    master_sheet_name = resolve_master_sheet_name(actual_name, tab_counts)

    # 3. 出力フォルダを find_or_create（既存の drive_client.find_or_create_folder
    #    を流用し、同じ表記揺れ吸収ロジックで重複作成を防ぐ）
    output_folder_id = drive_client.find_or_create_folder(
        folder_name=actual_name,
        parent_id=output_root_id,
        service=service_drive,
    )

    # シートタブ名 = フォルダ名（簡素優先）。実際の addSheet は
    # sheets_client._ensure_output_sheet が append 時に冪等実行する。
    output_sheet_name = actual_name

    ctx = DiscoveredContext(
        target_folder_name=actual_name,
        input_folder_id=input_folder_id,
        output_folder_id=output_folder_id,
        output_sheet_name=output_sheet_name,
        master_sheet_name=master_sheet_name,
    )
    logger.info(
        f"フォルダ自動検出: target='{actual_name}' "
        f"input={input_folder_id} output={output_folder_id} "
        f"sheet='{output_sheet_name}' master='{master_sheet_name}'"
    )
    return ctx


def _folder_listing(names: list[str]) -> str:
    """直下フォルダ名の一覧（``- 名前`` の箇条書き）。無ければその旨の案内。"""
    if not names:
        return (
            f"{_INPUT_ROOT_LABEL}の直下にフォルダが 1 つもありません。Drive で"
            f"セミナーごとのフォルダを作り、PDF をアップロードしてから実行して"
            f"ください（フォルダがあるのに表示されない場合は、DRIVE_INPUT_ROOT の"
            f"フォルダ ID が正しいか管理者に確認してください）。"
        )
    bullets = "\n".join(f"- {name}" for name in names)
    return f"{_INPUT_ROOT_LABEL}の直下にあるフォルダ:\n{bullets}"


def _parse_url_target(text: str) -> tuple[str, str]:
    """URL らしい入力から (ホスト名, Drive フォルダ ID) を取り出す（無ければ空）。"""
    try:
        parts = urllib.parse.urlsplit(text if "://" in text else f"https://{text}")
        host = (parts.hostname or "").lower()
    except ValueError:
        return "", ""
    if host != "drive.google.com":
        return host, ""
    path_match = _DRIVE_FOLDER_PATH_RE.search(parts.path)
    if path_match:
        return host, path_match.group(1)
    return host, urllib.parse.parse_qs(parts.query).get("id", [""])[0]


def _url_in(text: str) -> str:
    """入力のうち URL の部分（全体が URL らしければ全体、途中に ``https://…`` が
    あればその部分。無ければ空文字）。"""
    if _URL_LIKE_RE.match(text):
        return text
    found = _URL_IN_TEXT_RE.search(text)
    return found.group(0) if found else ""


def _mask_for_message(text: str) -> str:
    """入力をメッセージに示す前に、URL を（URL）、Drive の ID らしい並びを（ID）に
    置き換える（メッセージは実行画面の Summary に残るため）。"""
    return _ID_LIKE_RE.sub("（ID）", _URL_IN_TEXT_RE.sub("（URL）", text))


def _match_target_folder(
    target_folder: str,
    folders: list[dict[str, str]],
) -> dict[str, str]:
    """ワークフロー入力 ``target_folder`` に対応する INPUT_ROOT 直下のフォルダを返す。

    1. フォルダ名の一致（``normalize_name_for_match``: 全角/半角・空白を無視）。
       まず入力のままで照合し、外れたときだけ囲みの引用符を外した名前
       （``clean_cli_text``）で照合し直す（``経営塾「実践編」`` のように名前の端に
       括弧があるフォルダも、そのままの名前で選べる）。実在するフォルダ名が常に
       最優先（URL 判定より先）。
    2. URL を含む入力（全体が URL らしい / 途中に ``https://…`` がある）: 直下
       フォルダの Drive URL（``/folders/<id>`` / ``?id=<id>``）ならそのフォルダ
       （追加の API 呼び出しなし）。それ以外の URL は停止。URL 全体はメッセージに
       出さない（Drive の URL には親フォルダの ID が含まれ得るため、ホスト名だけ示す）。
    3. 見つからない: 似た名前（もしかして）と全フォルダ名を示して停止。似た
       名前を自動で選ぶことはしない（別セミナーの取り違え防止）。入力を示すときも
       URL・ID らしい並びは伏せる（``_mask_for_message``）。

    Raises:
        OperatorInputError: 対応するフォルダが無い。
    """
    target = clean_cli_text(target_folder)
    for candidate in (target_folder, target):
        candidate_key = normalize_name_for_match(candidate)
        for folder in folders:
            if normalize_name_for_match(folder["name"]) == candidate_key:
                return folder

    names = sorted(f["name"] for f in folders)
    url = _url_in(target)
    if url:
        host, folder_id = _parse_url_target(url)
        if folder_id:
            for folder in folders:
                if folder["id"] == folder_id:
                    return folder
        what = f"URL（{host}）" if host else "URL"
        drive_note = (
            "Google ドライブの URL で指定できるのは、入力用の親フォルダの直下に"
            "あるフォルダの URL だけです。"
            if host == "drive.google.com" else ""
        )
        raise OperatorInputError(
            f"target_folder に {what}が入力されています。フォルダの『名前』を"
            f"入力してください（下の一覧のどれか）。{drive_note}\n"
            f"{_folder_listing(names)}"
        )

    lines = [
        f"target_folder「{_mask_for_message(target)}」という名前のフォルダが、"
        f"{_INPUT_ROOT_LABEL}の直下に見つかりません。"
    ]
    suggestions = suggest_similar_names(target, names)
    if suggestions:
        lines.append("もしかして: " + " / ".join(f"「{n}」" for n in suggestions))
    if names:
        lines.append(
            "下の一覧からフォルダ名をコピーして target_folder に入力し、再実行して"
            "ください（全角/半角・前後の空白の違いは自動で吸収します）。"
        )
    lines.append(_folder_listing(names))
    raise OperatorInputError("\n".join(lines))


def _seminar_key(tab: str) -> str:
    """``参加者マスター(<セミナー名>)`` 形式のタブ名から比較用のセミナー名を返す。

    形式外のタブ名・( ) 内が空のタブは空文字。比較は
    ``normalize_name_for_match``（NFKC + 全空白除去）後に行い、全角/半角・
    空白の表記揺れ（例: タブ側 ``新人育成塾２０２６`` とフォルダ側
    ``新人育成塾2026``）で名寄せを外さない（P-009 と同じ方針）。
    """
    if not (tab.startswith(_MASTER_TAB_PREFIX) and tab.endswith(_MASTER_TAB_SUFFIX)):
        return ""
    return normalize_name_for_match(
        tab[len(_MASTER_TAB_PREFIX):-len(_MASTER_TAB_SUFFIX)]
    )


def _matching_master_tabs(folder_name: str, tab_counts: dict[str, int]) -> list[str]:
    """セミナー名がフォルダ名に含まれるタブを、採用の優先順に返す。

    優先順は ( ) 内の長い順（より具体的なセミナー名を優先）、同じ長さなら
    文字列順で後のもの（決定論的。再走しても同じ結果）。正規化後に同じ
    セミナー名になるタブ（同一セミナーの表記揺れ）は 1 つにまとめ、参加者の
    件数が最も多いタブを採る（空の表記揺れのタブが、参加者の入ったタブを
    隠さないように）。件数が同じ（すべて空など）なら後のタブ。
    """
    normalized_folder = normalize_name_for_match(folder_name)
    seminar_to_tab: dict[str, str] = {}
    for tab, count in tab_counts.items():
        seminar = _seminar_key(tab)
        if seminar and (
            seminar not in seminar_to_tab
            or count >= tab_counts[seminar_to_tab[seminar]]
        ):
            seminar_to_tab[seminar] = tab
    matched = [s for s in seminar_to_tab if s in normalized_folder]
    matched.sort(key=lambda s: (len(s), s), reverse=True)
    return [seminar_to_tab[s] for s in matched]


def resolve_master_sheet_name(
    target_folder_name: str,
    tab_counts: dict[str, int],
) -> str:
    """target_folder 名から、参照すべき参加者マスタータブ名を解決する（純関数）。

    スプレッドシート上に既存の ``参加者マスター(<セミナー名>)`` 形式タブが
    複数ある運用で、入力フォルダ名がそのセミナー名を**含む**場合に対応する
    マスタータブへ自動的に振り向ける（例: タブ ``参加者マスター(新人育成塾)``
    があり、Drive 入力フォルダが ``新人育成塾_2026_Q1`` のように同じセミナー
    名を含む全フォルダでそのマスタータブを参照する）。

    Args:
        target_folder_name: Drive 上の入力フォルダ名（``DiscoveredContext.target_folder_name``）。
        tab_counts: ``{タブ名: 参加者件数}``（``sheets_client.list_master_sheet_tabs``
            の戻り値）。

    Returns:
        マッチしたマスタータブ名（実在し、参加者が 1 件以上ある）。

    Raises:
        MasterSheetEmptyError: マッチするタブが無い、または最長一致のタブが
            0 件。0 件のときに短い一致へ黙って切り替えることはしない（別の期・
            別セミナーの名簿である可能性があるため）。メッセージには既存タブの
            一覧と対処方法を含める。

    マッチ判定:
        - ``参加者マスター(`` と ``)`` を取り除いた中身（セミナー名）が
          ``target_folder_name`` に部分一致する（``_seminar_key`` で正規化して比較）。
          返すタブ名は元の表記。
        - 複数マッチした場合は **最長一致** を採用（より具体的なセミナー名を優先）。
        - 長さが同じなら文字列順で最後のもの（決定論的）。
        - 正規化後に同じセミナー名になるタブ（全角/半角などの表記揺れ）が複数
          あれば、参加者の件数が最も多いタブ（すべて空なら後のタブで停止）。
    """
    matches = _matching_master_tabs(target_folder_name, tab_counts)
    if matches and tab_counts[matches[0]] > 0:
        return matches[0]
    raise MasterSheetEmptyError(
        _format_master_error(target_folder_name, tab_counts, matches)
    )


def _format_master_error(
    folder_name: str,
    tab_counts: dict[str, int],
    matches: list[str],
) -> str:
    """参加者マスタータブが使えないときの運用者向けメッセージ（純関数）。

    ``matches`` は ``_matching_master_tabs`` の結果（先頭が採用候補 = 空のタブ）。
    既存タブを全件、名前が近い順に件数つきで並べ、空の一致タブ・名前が最も
    近いタブに注記をつける。
    """
    folder_key = normalize_name_for_match(folder_name)
    empty_match = matches[0] if matches else ""
    # 空の一致タブを削除したら次に使われるタブ。削除後のタブで選び直す（同じ
    # セミナー名の表記揺れのタブも含めて、「削除すると…」の案内を常に正しくする）。
    next_match = ""
    if empty_match:
        remaining = {t: n for t, n in tab_counts.items() if t != empty_match}
        next_match = next(iter(_matching_master_tabs(folder_name, remaining)), "")

    def similarity(tab: str) -> float:
        return difflib.SequenceMatcher(None, folder_key, _seminar_key(tab)).ratio()

    def is_similar(tab: str) -> bool:
        seminar = _seminar_key(tab)
        return bool(seminar) and (
            similarity(tab) >= 0.6 or seminar in folder_key or folder_key in seminar
        )

    def is_reversed(tab: str) -> bool:
        """フォルダ名が ( ) 内に含まれるが、( ) 内のほうが長い（向きが逆）。"""
        seminar = _seminar_key(tab)
        return bool(folder_key) and folder_key in seminar and seminar != folder_key

    ordered = sorted(tab_counts, key=lambda t: (-similarity(t), t))

    if empty_match:
        lines = [
            f"入力フォルダ「{folder_name}」に対応する参加者マスタータブ"
            f"「{empty_match}」に、参加者が 1 件も入力されていません。"
        ]
    else:
        lines = [
            f"入力フォルダ「{folder_name}」に対応する参加者マスタータブがありません。"
        ]
    lines += [
        "Drive・スプレッドシートには何も書き込まずに停止しました。",
        "",
        "使われるタブの決まり: タブ名「参加者マスター(…)」の半角 ( ) 内の"
        "セミナー名が、入力フォルダ名に含まれていること（全角/半角・空白の違いは"
        "無視。複数あてはまるときは ( ) 内が最も長いタブ）。",
        "",
    ]

    if ordered:
        lines.append("スプレッドシートにある参加者マスタータブ（名前が近い順）:")
        closest_marked = False
        for tab in ordered:
            line = f"- {tab} … {tab_counts[tab]}件"
            if tab == empty_match:
                after_delete = (
                    f"削除すると「{next_match}」（{tab_counts[next_match]}件）が"
                    f"使われます"
                    if next_match else "削除すると、あてはまるタブはなくなります"
                )
                line += (
                    f" ← 一致したが空（不要なら削除、使うなら参加者を入力）。"
                    f"{after_delete}"
                )
            elif not closest_marked and tab_counts[tab] > 0 and is_similar(tab):
                line += " ← 名前が最も近いタブ（別セミナーの名簿なら流用しないこと）"
                closest_marked = True
            lines.append(line)
    else:
        lines.append(
            "スプレッドシートに参加者マスタータブ（「参加者マスター(…)」という"
            "名前のタブ）が 1 つもありません。"
        )

    reversed_match = next((t for t in ordered if is_reversed(t)), "")
    if reversed_match:
        lines += [
            "",
            f"ヒント: 入力フォルダ名「{folder_name}」は「{reversed_match}」の"
            f" ( ) 内に含まれていますが、向きが逆です（( ) 内の文字がフォルダ名に"
            f"含まれている必要があります）。",
        ]

    new_tab = f"{_MASTER_TAB_PREFIX}{folder_name}{_MASTER_TAB_SUFFIX}"
    create_step = (
        f"新しいタブ「{new_tab}」を作り（かっこは半角。( ) 内は入力フォルダ名に"
        f"含まれる文字にします）、1 行目に見出し「{_MASTER_HEADER_TEXT}」、2 行目"
        f"以降に参加者を入力する"
    )
    rerun = (
        f"同じ target_folder「{folder_name}」で再実行してください。"
        f"フォルダ名を変える必要はありません。"
    )
    lines.append("")
    if empty_match:
        lines += [
            f"対処: 次のどちらかを行ってから、{rerun}",
            f"- 「{empty_match}」の 2 行目以降に参加者を入力する",
            f"- {create_step}",
        ]
    else:
        lines.append(f"対処: {create_step}。その後、{rerun}")
    return "\n".join(lines)


def list_target_folder_names(
    input_root_id: str,
    service: Any | None = None,
) -> list[str]:
    """target_folder 候補名のリストを返す（ログ表示・``__list__`` モード用）。

    Args:
        input_root_id: 入力 ROOT の Drive ID
        service: 既存の Drive API サービス

    Returns:
        サブフォルダ名のソート済みリスト（重複は API 仕様上ないが念のため
        unique 化はしない — Drive 側で同名フォルダが存在する状態自体が運用上の
        問題なので、見えるままにする）。
    """
    return sorted(f["name"] for f in list_input_subfolders(input_root_id, service))
