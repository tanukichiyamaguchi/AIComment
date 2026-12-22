"""ユーティリティモジュール。ログ設定・フォント自動ダウンロード・ファイル名整形。"""

from __future__ import annotations

import difflib
import logging
import logging.handlers
import re
import sys
import unicodedata

from src.config import LOG_LEVEL, LOG_FILE, LOGS_DIR, ASSETS_DIR, FONT_REGULAR, FONT_BOLD


# ログファイル肥大化対策（P-023）。1000 PDF 規模の連続実行で
# logs/jissen_comment.log が GB 級まで膨らみ artifact upload と Codespaces
# disk を圧迫する事故が発生したため、100MB × 5 世代でローテーションする。
_LOG_MAX_BYTES = 100 * 1024 * 1024  # 100MB
_LOG_BACKUP_COUNT = 5


def setup_logging() -> logging.Logger:
    """アプリケーション全体のロガーを設定する。

    既に初期化済みなら再設定せずに既存ロガーを返す（多重ハンドラ防止）。
    ファイル出力は ``RotatingFileHandler`` で 100MB × 5 世代に制限する。

    pdfplumber が使う pdfminer の WARNING（``Could not get FontBBox …`` 等、
    PDF のフォント情報の不備で出るが抽出結果には影響しない）は出さない。
    本番では 1 実行で約 9,000 行とログの半分を占め、運用者が見るべき警告を
    埋もれさせていた（P-043）。pdfminer の ERROR 以上はそのまま出る。
    """
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    logger = logging.getLogger("jissen_comment")
    logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))

    # 二重初期化防止: ハンドラを既に持っている場合はそのまま返す。
    # ``run()`` から多段で setup_logging() が呼ばれてもログが多重化しない。
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # コンソール出力
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    # ファイル出力（ローテーション付き）
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE,
        encoding="utf-8",
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def mask_name(name: str) -> str:
    """氏名・医院名をマスクする（ログ出力用）。

    ログは GHA アーティファクトとして 30 日間保持され、リポジトリの read
    権限保持者は誰でもダウンロードできる。個人を特定できる氏名（および
    医院名）を平文で残さないため、先頭 1 文字 + ``＊`` に伏せる。
    先頭 1 文字を残すのは、運用者が「どの人の件か」をシート・Drive と
    突き合わせる手がかりのため（``mask_email`` と同じ思想）。

    マスクは **ログ専用**。シート・ファイル名・Drive フォルダ名は業務データ
    なので平文のまま（そこを伏せると成果物が壊れる）。
    """
    if not name:
        return "＊"
    return name[0] + "＊" * max(len(name) - 1, 1)


def mask_email(email: str) -> str:
    """メールアドレスをマスクする（ログ出力用）。"""
    if "@" not in email:
        return "***"
    local, domain = email.rsplit("@", 1)
    if len(local) <= 2:
        masked_local = "*" * len(local)
    else:
        masked_local = local[0] + "*" * (len(local) - 2) + local[-1]
    return f"{masked_local}@{domain}"


# Forbidden chars: path separators, Windows-illegal chars, and non-whitespace
# control characters. Whitespace controls (\t \n \r) are intentionally excluded
# so that the subsequent whitespace-collapse step turns them into single spaces.
_FORBIDDEN_FILENAME_CHARS = re.compile(
    r'[\\/:*?"<>|\x00-\x08\x0b\x0c\x0e-\x1f]'
)


def sanitize_filename(
    name: str,
    fallback: str = "untitled",
    max_length: int = 100,
) -> str:
    """ファイル名として安全な文字列に整形する。

    - パス区切り（``/`` ``\\``）と Windows / Drive で問題を起こす特殊文字を除去
    - タブ・改行などの空白制御文字は空白に変換し、連続する空白を1つにまとめる
    - 先頭・末尾の空白とドットを除去
    - 空になったら ``fallback`` を返す
    - ``max_length`` で切り詰め

    Args:
        name: 元の文字列
        fallback: 整形後に空になった場合の代替文字列
        max_length: 上限文字数

    Returns:
        ファイル名として使える文字列
    """
    if not isinstance(name, str):
        name = str(name)
    cleaned = _FORBIDDEN_FILENAME_CHARS.sub("", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:max_length]


# PDF のファイル名先頭に埋め込まれた管理番号のパターン。
# ``<3〜5桁>-<2桁>`` に、ハイフン + 数字のセグメントが 0 個以上続く。本番の実形:
#   - 実践事例 ``256-16-0【B3】実践事例_…``（3 セグメント、末尾 0）
#   - 宿題 ``256-04-03【B3】読書_…``（3 番目が 2 桁）
#   - チーム実践 ``256-04-11-0【B3】チーム実践_…``（4 セグメント）
#   - 添付資料 ``256-16-1【添付資料】…`` / ``256-04-11-1【添付資料】…``（メイン X-0 に対する X-1, X-2…）
#   - CDC 医院見学レポート ``001-01医院見学…``（2 セグメント）
#   - 5 桁医院番号 ``39242-01-0…``
# どのセグメントも **数字の途中で止めない**（末尾の ``(?!\d)``）。数字の途中で
# 切れる名前（例 ``001-012…``）は先頭の一部を返さず空文字列（= 管理番号なし
# スキップで目に見える）にする。先頭セグメントの ``(...)`` は
# ``extract_clinic_number`` が医院番号として再利用する。
_MANAGEMENT_NUMBER_PATTERN = re.compile(r"^(\d{3,5})-\d{2}(?:-\d+)*(?!\d)")

# 修正前（3 番目のセグメントを 1 桁しか読まない）の旧ルール。``256-04-03`` を
# ``256-04-0`` に、``256-04-11-0`` を ``256-04-1`` に切り詰めていた。
# 修正前に出力一覧シートへ書かれた行（A 列が切り詰め値）を解釈する用途**だけ**に使う。
# 新しく書く管理番号には絶対に使わないこと。
_LEGACY_MANAGEMENT_NUMBER_PATTERN = re.compile(r"^(\d{3,5})-\d{2}(?:-\d)?")


def extract_management_number(filename: str) -> str:
    """PDFファイル名の先頭から管理番号（先頭のコード全体）を抽出する。

    管理番号は ``<医院番号 3〜5桁>-<2桁>`` に ``-<数字>`` のセグメントが 0 個以上
    続くコード全体。例:

    - ``256-16-0【B3】実践事例_….pdf`` → ``256-16-0``
    - ``256-04-03【B3】読書_….pdf`` → ``256-04-03``（2 桁のセグメントも全部読む）
    - ``256-04-11-0【B3】チーム実践_….pdf`` → ``256-04-11-0``
    - ``256-16-1【添付資料】….pdf`` → ``256-16-1``（添付資料は自分自身のコード）
    - ``001-01医院見学レポート.pdf`` → ``001-01``（CDC 医院見学レポート）
    - ``39242-01-0….pdf`` → ``39242-01-0``（5 桁医院番号）

    数字の途中で止まる一部だけを返すことはない。``001-012….pdf`` のように
    形が崩れた名前は空文字列を返す（呼び出し側で空文字列を検知して
    warning ログを出し、管理番号なしとしてスキップすること）。

    Args:
        filename: PDF のファイル名

    Returns:
        抽出した管理番号。先頭がパターンに合致しない場合は空文字列。
    """
    if not isinstance(filename, str):
        filename = str(filename)
    match = _MANAGEMENT_NUMBER_PATTERN.match(filename)
    return match.group(0) if match else ""


def extract_legacy_management_number(filename: str) -> str:
    """修正前の旧ルールで管理番号を抽出する（旧形式の出力一覧の行の解釈専用）。

    旧ルールは 3 番目のセグメントを 1 桁しか読まないため、``256-04-03…`` →
    ``256-04-0``、``256-04-11-0…`` → ``256-04-1`` のように切り詰める。修正前に
    出力一覧シートへ記録された A 列の値は、この関数の戻り値と一致する。
    新しく記録・比較する管理番号には ``extract_management_number`` を使うこと。

    Args:
        filename: PDF のファイル名

    Returns:
        旧ルールでの管理番号。先頭がパターンに合致しない場合は空文字列。
    """
    if not isinstance(filename, str):
        filename = str(filename)
    match = _LEGACY_MANAGEMENT_NUMBER_PATTERN.match(filename)
    return match.group(0) if match else ""


def main_number_for_attachment(code: str) -> str:
    """添付資料の管理番号から、対応するメイン実践事例の管理番号を求める。

    添付資料は ``X-1``, ``X-2``… と名付けられ、メインは ``X-0``。セグメントが
    3 個以上で末尾が 1 桁なら末尾を ``0`` に置き換える:
    ``256-16-2`` → ``256-16-0``、``256-04-11-1`` → ``256-04-11-0``、
    ``39242-01-1`` → ``39242-01-0``。それ以外（``001-01-0`` / 2 セグメント
    ``001-01`` / 末尾が 2 桁の ``256-04-11``）はそのまま返す。

    Args:
        code: ``extract_management_number`` で得た添付資料の管理番号

    Returns:
        メイン実践事例の管理番号
    """
    segments = code.split("-")
    if len(segments) >= 3 and len(segments[-1]) == 1:
        return "-".join(segments[:-1] + ["0"])
    return code


def extract_clinic_number(filename: str) -> str:
    """PDFファイル名先頭の管理番号から医院番号（最初のハイフンより前）を抽出する。

    管理番号（``extract_management_number`` 参照）の先頭セグメント（3〜5桁）が医院番号。
    例: ``256-16-0【B3】実践事例_….pdf`` → ``256``、``256-04-11-0….pdf`` → ``256``、
    ``39242-01-0….pdf`` → ``39242``、``001-01医院見学レポート.pdf`` → ``001``。
    管理番号がファイル名先頭から抽出できない場合は空文字列を返す。

    Args:
        filename: PDF のファイル名

    Returns:
        抽出した医院番号（3〜5桁の数字文字列）。
        先頭がパターンに合致しない場合は空文字列。
    """
    if not isinstance(filename, str):
        filename = str(filename)
    match = _MANAGEMENT_NUMBER_PATTERN.match(filename)
    return match.group(1) if match else ""


# 添付資料 PDF をファイル名から識別するためのマーカー（全角の隅付き括弧込み）。
# このマーカーを含む PDF は実践事例の補足資料であり、AI 処理（テキスト抽出 /
# Claude API 呼び出し / コメントページ生成 / PDF 結合）を一切せず、
# メイン実践事例 PDF と同じ出力フォルダへ元ファイルのままコピーする。
_ATTACHMENT_MARKER = "【添付資料】"


def is_attachment_filename(filename: str) -> bool:
    """ファイル名が添付資料を示すか判定する。

    ファイル名に「【添付資料】」（全角の【】込み）を含む PDF は、
    実践事例の補足資料。AI 処理せず、メインと同じ出力フォルダに
    元ファイルのままコピーする対象。

    Args:
        filename: PDF のファイル名

    Returns:
        ファイル名に添付資料マーカーを含むなら True。
    """
    if not isinstance(filename, str):
        filename = str(filename)
    return _ATTACHMENT_MARKER in filename


# チーム事例のファイル名マーカー。``XXX-YY-Z【α】チーム実践_タイトル.pdf`` /
# ``XXX-YY-Z【α】チームMTG_タイトル.pdf`` のように、管理番号プレフィックスの
# 後にこの語を含むファイルは「チーム全員のフォルダへ配布する」対象になる
# （参加者マスター F 列「所属チーム」で配布先を解決する）。
_TEAM_FILE_MARKERS = ("チーム実践_", "チームMTG_")


def is_team_filename(filename: str) -> bool:
    """ファイル名がチーム事例（全員配布の対象）を示すか判定する。

    ファイル名に「チーム実践_」または「チームMTG_」を含む PDF は、報告者と
    同じチーム（参加者マスター F 列）の全メンバーのフォルダへコメント入り
    PDF をコピーする対象。ファイル名からチーム名自体は判別できないため、
    配布先の解決はマスターの管理番号 → 所属チームの lookup で行う。

    Args:
        filename: PDF のファイル名

    マーカーの照合は ``normalize_name_for_match`` 後の文字列で行う（全角/半角・
    空白の違いを無視。例: ``チームMTG _…`` / ``チームＭＴＧ＿…`` もチーム事例）。

    Returns:
        ファイル名にチーム事例マーカーを含むなら True。
    """
    if not isinstance(filename, str):
        filename = str(filename)
    # 全角/半角・空白の揺れを吸収して照合する（本番に ``チームMTG _…``
    # のように「_」の前へ空白が入ったファイル名があり、完全一致では
    # チーム事例と認識されず全員配布が漏れていた）。
    key = normalize_name_for_match(filename)
    return any(
        normalize_name_for_match(marker) in key for marker in _TEAM_FILE_MARKERS
    )


def normalize_name_for_match(name: str) -> str:
    """医院名・氏名のマッチング用に正規化する。

    AIが抽出する医院名・氏名は、同じ医院/人物でも軽微な表記揺れ
    （半角/全角、空白の有無）が発生する。Driveフォルダの重複作成を防ぐため、
    ルックアップ時のみこの正規化済み形で比較する。

    変換内容:
        - NFKC 正規化（全角英数字・記号を半角に統一）
        - 全種類の空白文字（半角・全角・タブ等）をすべて除去

    変換しないこと（保守的判定のため）:
        - 大文字小文字（"WKWK" と "wkwk" は別物として扱う）
        - 句読点・記号（"森本歯科" と "森本歯科クリニック" は別物）

    マッチング比較**専用**で、表示・保存には使わない（元の表記を保持する）。
    """
    if not isinstance(name, str):
        name = str(name)
    nfkc = unicodedata.normalize("NFKC", name)
    return re.sub(r"\s+", "", nfkc)


def suggest_similar_names(
    query: str,
    candidates: list[str],
    limit: int = 3,
) -> list[str]:
    """``query`` に似た名前を ``candidates`` から最大 ``limit`` 件選ぶ（表示専用）。

    ``normalize_name_for_match`` 後の文字列で比較し、類似度（difflib の ratio）が
    0.6 以上、またはどちらかがもう一方を含むものを類似度の高い順に返す。
    同率は ``candidates`` の順序を保つ。エラーメッセージの「もしかして」表示に
    使うだけで、自動選択には使わない（取り違えで別セミナーを処理しないため）。
    """
    key = normalize_name_for_match(query)
    if not key:
        return []
    scored: list[tuple[float, str]] = []
    for name in candidates:
        candidate_key = normalize_name_for_match(name)
        if not candidate_key:
            continue
        ratio = difflib.SequenceMatcher(None, key, candidate_key).ratio()
        if ratio >= 0.6 or key in candidate_key or candidate_key in key:
            scored.append((ratio, name))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [name for _, name in scored[:limit]]


# フォントダウンロードのリトライ設定（CI / 本番の一時的ネットワーク障害対策）。
# assets/*.ttf は .gitignore のため fresh checkout（CI）では毎回ダウンロードが
# 走る。GitHub raw の一時的な 5xx / タイムアウトでテストや本番が落ちないよう、
# 指数バックオフでリトライする（GOOGLE_API_NUM_RETRIES と同じ思想、P-017）。
_FONT_DOWNLOAD_MAX_ATTEMPTS = 4
_FONT_DOWNLOAD_BACKOFF_BASE = 2.0


def ensure_fonts() -> None:
    """NotoSansJPフォントが存在しない場合、GitHub から自動ダウンロードする。

    ``assets/*.ttf`` は .gitignore のため fresh checkout では存在せず、PDF 生成
    時に都度ダウンロードする。一時的なネットワーク障害（GitHub raw の 5xx /
    タイムアウト）で落ちないよう、指数バックオフで
    ``_FONT_DOWNLOAD_MAX_ATTEMPTS`` 回までリトライする。全試行失敗で RuntimeError。
    """
    import time

    import requests

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    missing = [f for f in [FONT_REGULAR, FONT_BOLD] if not f.exists()]
    if not missing:
        return

    logger = logging.getLogger("jissen_comment")

    # NotoSansJP-Regular.ttf はリポジトリにコミット済み。Regular/Bold は同一の
    # variable font なので、ローカルに片方があれば不足分はその実体を複製して
    # 作る（ネットワーク不要）。これで CI / 本番とも実行時ダウンロードに依存せず
    # 安定する。両方とも無い場合のみ、従来どおり GitHub からダウンロードする。
    source = next((f for f in (FONT_REGULAR, FONT_BOLD) if f.exists()), None)
    if source is not None:
        data = source.read_bytes()
        for font_path in missing:
            font_path.write_bytes(data)
            logger.info(f"フォントをローカル複製で生成: {font_path.name}（DL不要）")
        return

    logger.info("NotoSansJPフォントをダウンロード中...")

    # GitHub の google/fonts リポジトリから Variable font を直接取得し、
    # Regular/Bold 両方に同じファイルを使う（1 ファイルで全ウェイトを含む）。
    variable_font_url = (
        "https://github.com/google/fonts/raw/main/ofl/notosansjp/"
        "NotoSansJP%5Bwght%5D.ttf"
    )

    last_err: Exception | None = None
    for attempt in range(1, _FONT_DOWNLOAD_MAX_ATTEMPTS + 1):
        try:
            response = requests.get(variable_font_url, timeout=60)
            response.raise_for_status()
            font_data = response.content
            for font_path in [FONT_REGULAR, FONT_BOLD]:
                if not font_path.exists():
                    font_path.write_bytes(font_data)
                    logger.info(f"フォント保存: {font_path.name}")
            logger.info("フォントのダウンロード完了")
            return
        except Exception as e:  # 一時障害含め全てリトライ対象（最後に送出）
            last_err = e
            if attempt < _FONT_DOWNLOAD_MAX_ATTEMPTS:
                sleep_for = _FONT_DOWNLOAD_BACKOFF_BASE * (2 ** (attempt - 1))
                logger.warning(
                    f"フォントのダウンロード失敗 "
                    f"(試行 {attempt}/{_FONT_DOWNLOAD_MAX_ATTEMPTS}, "
                    f"{sleep_for:.0f}秒後に再試行): {e}"
                )
                time.sleep(sleep_for)

    logger.error(f"フォントのダウンロードに失敗: {last_err}")
    raise RuntimeError(
        f"NotoSansJPフォントのダウンロードに失敗しました"
        f"（{_FONT_DOWNLOAD_MAX_ATTEMPTS}回試行）。"
        f"手動で {ASSETS_DIR} にフォントファイルを配置してください。"
    ) from last_err
