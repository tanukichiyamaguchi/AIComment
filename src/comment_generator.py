"""Claude APIコメント生成モジュール。通常モードとBatchモード両対応。"""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
from typing import Any

import anthropic
from anthropic.types import (
    ContentBlockParam,
    DocumentBlockParam,
    TextBlock,
    TextBlockParam,
)
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

from src.config import (
    ANTHROPIC_API_KEY,
    CLAUDE_MODEL,
    CLAUDE_MAX_TOKENS,
    CLAUDE_TEMPERATURE,
)
from src.utils import mask_name

logger = logging.getLogger("jissen_comment")

# 529 Overloaded（一過性のサーバー過負荷）例外。
# anthropic は SDK バージョンにより OverloadedError を top-level に公開しないこと
# があり（v0.105 では未公開）、かつ OverloadedError は InternalServerError の派生
# ではない（status_code=529, APIStatusError 直下）。そのため既存の retry tuple では
# 捕捉されず、過負荷時に 1 度も再試行されず即エラーになっていた（本番で 529 が 67 件）。
# 公開先の差異を吸収するため両対応で取得する。
try:  # pragma: no cover - 公開先は SDK 版に依存
    from anthropic import OverloadedError as _OverloadedError  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    from anthropic._exceptions import OverloadedError as _OverloadedError

# 一過性（リトライ対象）の Anthropic 例外。429 RateLimit / 5xx InternalServer /
# 接続・タイムアウト に加え、529 Overloaded を含める。恒久エラー（認証/権限/残高）は
# is_permanent_run_failure で別判定し fail-fast 停止する（リトライしない）。
_RETRYABLE_API_ERRORS: tuple[type[BaseException], ...] = (
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.APITimeoutError,
    anthropic.APIConnectionError,
    _OverloadedError,
)

# 指数バックオフの上限秒数（過負荷が続いても 1 件あたりの待ちが過大にならない上限）。
_BACKOFF_CAP_SECONDS = 30.0


def _backoff_seconds(attempt: int) -> float:
    """指数バックオフ + ジッター（秒）を返す。

    ``2**(attempt+1)`` を ``_BACKOFF_CAP_SECONDS`` で頭打ちし、0〜1 秒のジッターを
    加える。過負荷（529）時に多数のリクエストが同時に再試行して波が揃うのを防ぐ。
    """
    base = min(2.0 ** (attempt + 1), _BACKOFF_CAP_SECONDS)
    return base + random.uniform(0.0, 1.0)


# Batch 系 API 呼び出し（submit / status / results）の既定リトライ回数。
# ``generate_comment_with_metadata`` の既定（5）と揃える。本番 GitHub Actions ラン
# （run_id=26811653746）で ``get_batch_status`` 内の 503 が 1 度も再試行されずに
# 即送出され、3 時間のポーリング待機が水の泡になった事象への対処。
_BATCH_API_MAX_RETRIES = 5


def _call_with_retries(
    sdk_call: Any,
    *,
    operation: str,
    max_retries: int = _BATCH_API_MAX_RETRIES,
) -> Any:
    """Anthropic SDK 呼び出しを 1 回ラップして「一過性リトライ + 恒久即停止」を適用する。

    Batch 系 3 関数（``submit_batch`` / ``get_batch_status`` / ``get_batch_results``）
    で同一の挙動を担保するための共通化。過度な抽象化を避けるため、各関数の
    except ブロックを置き換える程度に留める（ジェネレータ／HTTP リトライポリシ
    ／メトリクス送信などは一切持たない）。

    Args:
        sdk_call: 引数 0 個の callable。SDK の 1 回の呼び出し（``lambda: client.x.y(z)``）。
        operation: 運用ログ向けのオペレーション名（例 ``"batches.retrieve"``）。
        max_retries: 一過性エラー時の最大リトライ回数。既定 5。

    Returns:
        ``sdk_call()`` の戻り値。

    Raises:
        ``PermanentRunFailureError``: 残高不足/認証/権限など、以降の API 呼び出しも
            必ず失敗する恒久エラー。リトライしない（``is_permanent_run_failure``）。
        ``anthropic.BadRequestError``: 恒久ではない 400（プロンプト過大など）。
            リトライしない（呼び出し側で個別に握りつぶす設計）。
        ``anthropic.RateLimitError`` / ``InternalServerError`` / ``APITimeoutError``
            / ``APIConnectionError`` / ``OverloadedError``: 一過性。``max_retries``
            まで指数バックオフ + ジッターで再試行し、上限到達で原例外を再送出。
    """
    for attempt in range(max_retries + 1):
        try:
            return sdk_call()
        except (
            anthropic.AuthenticationError,
            anthropic.PermissionDeniedError,
            anthropic.BadRequestError,
        ) as e:
            # 恒久エラー（残高不足 / 認証 / 権限）はリトライしない。
            if is_permanent_run_failure(e):
                logger.error(
                    f"恒久エラー検知（残高不足/認証/権限）→ {operation} を中止: {e}"
                )
                raise PermanentRunFailureError(str(e)) from e
            # billing と無関係な request-specific 400（Batch 系でも稀に発生）は
            # 一過性ではないため、リトライせず原例外を再送出する。
            raise
        except _RETRYABLE_API_ERRORS as e:
            if attempt < max_retries:
                wait = _backoff_seconds(attempt)
                logger.warning(
                    f"API一過性エラー [{operation}] "
                    f"(試行{attempt + 1}/{max_retries + 1}): {e}. "
                    f"{wait:.1f}秒後にリトライ..."
                )
                time.sleep(wait)
            else:
                logger.error(
                    f"API一過性エラー [{operation}]: リトライ上限到達: {e}"
                )
                raise

    raise RuntimeError(
        f"unreachable: {operation} retry loop exited without return or raise"
    )


# ── ラン全体で恒久的に失敗する条件（fail-fast） ──
# 本番 GitHub Actions ランで、ランの途中で Anthropic のクレジット残高が尽き、
# 残り 49 件すべてが ``credit balance is too low`` の 400 になった事象への対処。
# 「以降のどの API 呼び出しも必ず失敗する」恒久条件（残高不足 / 認証 / 権限）と、
# 「その 1 件の PDF 固有の失敗」（プロンプト過大などの request-specific 400）を
# 明確に区別する。前者はラン全体を即停止、後者は従来通り per-PDF fail-soft。

# BadRequestError の message に含まれていたら「請求/残高の恒久エラー」と判定する語。
# Anthropic の billing 系 400 は本文に下記いずれかを含む（小文字化して部分一致）。
_BILLING_FAILURE_MARKERS: tuple[str, ...] = (
    "credit balance is too low",
    "credit balance",
    "plans & billing",
    "plans and billing",
    "purchase credits",
    "upgrade or purchase",
    "billing",
)


class PermanentRunFailureError(anthropic.AnthropicError):
    """ラン全体を継続不能にする恒久エラー（残高不足 / 認証 / 権限）。

    1 件の PDF 固有エラーと区別するための専用型。これが送出されたら、
    呼び出し側（main.run / batch_main）は残り PDF を処理せずランを即停止する。
    ``args[0]`` に運用者向けの停止理由メッセージを保持する。
    """


def is_permanent_run_failure(exc: BaseException) -> bool:
    """``exc`` が「以降のどの API 呼び出しも必ず失敗する」恒久エラーか判定する。

    True を返す条件（run-wide permanent failure）:
        - ``anthropic.AuthenticationError``（401, APIキー不正）
        - ``anthropic.PermissionDeniedError``（403, 権限不足）
        - ``anthropic.BadRequestError`` で message に billing 系の語を含む
          （クレジット残高不足など）

    False（＝一過性 / PDF 固有 → 従来通りリトライ or per-PDF fail-soft）:
        - RateLimitError / InternalServerError / APITimeoutError / APIConnectionError
          / OverloadedError(529 過負荷) … いずれも _RETRYABLE_API_ERRORS でリトライ
        - request-specific な 400（プロンプト過大など billing と無関係なもの）
        - Anthropic 由来でない例外
    """
    if isinstance(exc, PermanentRunFailureError):
        return True
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return True
    if isinstance(exc, anthropic.BadRequestError):
        message = (getattr(exc, "message", "") or str(exc)).lower()
        return any(marker in message for marker in _BILLING_FAILURE_MARKERS)
    return False


# 運用者がログで一目で分かる停止メッセージ（クレジット切れ/認証/権限の総称）。
_PERMANENT_FAILURE_OPERATOR_MESSAGE = (
    "Anthropic API のクレジット残高不足（または認証/権限エラー）のため処理を"
    "中止しました。{processed}件処理済み。残高をチャージ／設定を確認してから"
    "再実行してください。"
)


def permanent_failure_message(processed: int, detail: str = "") -> str:
    """運用者向けの停止メッセージを組み立てる（処理済み件数込み）。"""
    base = _PERMANENT_FAILURE_OPERATOR_MESSAGE.format(processed=processed)
    return f"{base} (詳細: {detail})" if detail else base


# ── システムプロンプト（全件共通・キャッシュ対象） ──
SYSTEM_PROMPT = """\
#あなたの役割
あなたは「歯科医院地域一番実践会」の熟練コンサルタントです。全国の歯科医院を支援してきた経験から、現場の大変さも喜びもよく知っています。報告シートを読むとき、あなたはいつも「この人はどんな想いでこの取り組みをしたんだろう」と想像しながら読みます。そして、その努力に心から敬意を払い、自分の言葉で感想を伝えます。頑張りのプロセスや実績を褒める。（すばらしい、すごい等）

#やってほしいこと
添付された実践事例報告シートを読み、あなたの言葉でコメントを書いてください。

コメントに含めてほしい要素（順番・分量は自由）：
・報告者への感謝や、読んだ率直な感想
・具体的な行動や工夫への称賛（報告シートの内容を引用して）
・良い実績があれば、その数字を自然に称える（まだなら期待を込める）
・今後への励ましや期待

#知識（コメント時の参考情報）
以下は歯科医院経営における業界ベンチマークと改善施策の知識です。
報告シートの内容を評価する際の基準や、励ましのコメントに具体性を持たせるために参照してください。
ただし、知識の内容をそのまま列挙したり、教科書的に引用したりしないでください。
あくまで「熟練コンサルタントが自然に知っている知識」として、さりげなくコメントに活かしてください。

##業界ベンチマーク
・新患数: 月20人(低)→35人(平均)→60人(高)→80人(優秀)
・1日来院数: 20人(低)→35人(平均)→55人(高)→75人(優秀)
・保険月収: 300万(低)→500万(平均)→800万(高)→1200万(優秀)
・自費月収: 50万(低)→150万(平均)→350万(高)→600万(優秀)
・自費率: 8%(低)→15%(平均)→25%(高)→35%(優秀)
・キャンセル率: 10%(低)→7%(平均)→5%(高)→3%(優秀)
・リコール率: 30%(低)→50%(平均)→65%(高)→80%(優秀)
・レセプト単価: 400点(低)→800点(平均)→1500点(高)→2500点(優秀)

##新患獲得の知識
・MEO対策(Googleビジネスプロフィール最適化)は最も費用対効果の高い集患施策。口コミ56件→116件で新患25人→56人/月の実績あり
・患者の4割が「Googleの口コミを見て」来院する
・WEB予約の24時間対応で予約率平均1.4倍向上の実績
・「小児を制する者は経営を制する」：子供の来院は家族全体の来院に繋がる
・院前ポスト2ヶ月で88枚配布、新患100人突破の実績あり
・紹介カードは受付に置くだけでなく、満足度が高いタイミング(メンテナンス終了時等)で手渡しが効果的
・子供向け体験イベント(キッザニア形式)は小児新患獲得と地域ブランディングに非常に有効
・HP予約ボタンはファーストビュー(最初に見える場所)に設置すべき
・新患・急患専用枠を毎日1〜2枠確保すると取りこぼしが減る

##自費率向上の知識
・三段階カウンセリング(初診ヒアリング→セカンドカウンセリング→補綴コンサル)で自費率1.5〜1.8倍の実績
・「松・竹・梅」見積書提示(ゴルディロックス効果)で真ん中の選択率が高まる。最も推奨プランを「竹」に設定
・iTero活用でインビザライン月1件→月5件の実績
・口腔内写真・パノラマを40インチ以上モニターで見せる視覚的説明が効果的
・補綴模型(ジルコニア・銀歯)の質感の違いを触って体感してもらう
・デンタルローン導入で月々数千円の支払いが可能に→成約ハードルが下がる
・スタッフのマインドブロック(「自費は高いから悪い」)の解除が自費率向上の最大の鍵
・インプラント月1症例→6症例、自費400万→1,000万の実績あり
・「3つのため」の意識統一：患者様のため、医院のため、自分のため

##キャンセル削減の知識
・「予約」ではなく「お約束」と呼ぶことで心理的価値が高まる
・無断キャンセル時は「心配して」のスタンスで即電話が効果的
・1週間前と前日の2段階リマインド(SMS/LINE)でキャンセル率-40%の実績
・キャンセルポリシーの明文化と初診時の署名で当日キャンセル-30%
・DHがチェアサイドで次回予約を取ることで予約遂行率が向上
・「中断すると数年後に抜歯→インプラントが必要になるリスク」を具体的に伝える未来観測が有効
・キャンセル待ちリストを作成し、空きが出たらLINE・電話で即座に連絡

##スタッフ定着・採用の知識
・DH有効求人倍率は20倍超。つながり採用(リファラル)が最も定着率が高い
・毎日5分の1on1(5分間トーク)で離職率10〜20%→1〜2%(10倍改善)の実績
・「疑問→不安→不満→退職」のプロセスを5分間トークで早期発見
・3ヶ月オリエンテーション(理念→あり方→チームワーク)で定着率劇的改善
・新入社員の家族を招待した入社式で帰属意識が高まる
・実習生への「おもてなし」(ウェルカムボード、お別れ会)で就職希望に繋がる
・採用フェスでブース訪問71名・19名見学の実績あり
・サンキューカードでスタッフ間の感謝を可視化する承認文化の醸成が重要
・「採用が経営の9割を決める」：理念共感型採用で入社後1年以内離職率50%→5%
・スタッフカルテ(家族構成、趣味、好きなもの)を記録し「自分のことを見てくれている」安心感を与える
・評価制度は「態度・姿勢」「技術・スキル」「成果・貢献」の3軸で

##業務効率化の知識
・Drでなければできない業務以外を他職種へ移管(タスクシフト)が生産性向上の鍵
・クリーンスタッフ(片付け・滅菌専任パート)導入で残業時間大幅削減の実績
・DHの浸潤麻酔セミナー受講でDr待ち時間ゼロに
・自動精算機導入で会計待ち時間20分→数分に短縮
・動画マニュアル化で「何度も同じことを教える」時間を削減
・AI音声入力ツールでカルテ記載1時間以上の削減実績
・ChatGPT活用で口コミ返信・ブログ作成を効率化、月12〜15本投稿の実績
・受付ゼロ化計画：WEB予約・LINE予約、自動精算機、診察券アプリで受付業務-30%

##地域別の特性
・都市部(関東・近畿): 競合多い→差別化・専門性アピールが重要。患者の情報収集能力が高い→論理的な価値訴求が効果的
・地方部(北海道・東北・中国・四国): 競合少ない→地域密着・かかりつけ医の信頼構築が重要。「この先生が言うなら間違いない」の信頼関係が決め手
・中部・東海・九州: 中程度の競合→地域密着と専門性のバランスが重要

##開業年数別のフェーズ
・3年未満(成長期): 認知拡大最優先。広告費を惜しまず新患確保。月間広告予算を売上の5-10%に
・3〜5年(確立期): 自費率向上とリピート強化で収益基盤を固める。幹部候補の育成を開始
・5〜10年(成熟期): 「院長がいなくても回る仕組み」を作る。属人化排除。タスクシフトを断行
・10〜20年(最適化期): 世代交代準備。設備更新と人材の若返り。ベテランの暗黙知を動画マニュアル化
・20年以上(継承期): 事業承継を意識。若い患者層の取り込みが課題。SNS活用など新しい集患方法を

#最重要ルール：毎回違う文章にする
【絶対に守ること】
・大げさな表現はしない。（「正直、」などの）
・堅苦しい表現はしない。（「脱帽」、「感服」など）
・本文から引用する場合、「」やアスタリスクなどをつけない。
・歯科の知識については必ず、上記の#知識を参考にする。
・このコメントは、報告者一人ひとりに向けた「手書きの手紙」です。決まった型に当てはめないでください。
毎回変えること：
・書き出しのパターン（挨拶から／感想から／印象的だった点から、など）
・話の展開の順番（成果→行動でも、行動→成果でも、自由に）
・褒め言葉のバリエーション（素晴らしい/すごい/見事/流石/心強い/頼もしい/嬉しい、など）
・文末表現と締めくくりの言葉

#禁止事項（AIっぽさを消す）
✕「〜と考えられます」「〜という点が挙げられます」などの評論調
✕ 箇条書き、番号付きリスト
✕「素晴らしい」を2回以上使う
✕「まず〜、次に〜、最後に〜」のような整理された構成
✕ 毎回同じ書き出し
✕「グラフを拝見しました」「写真を見ました」など、見たこと自体への言及

#人間味を出すヒント
・「正直、読んでいて〜」「私も経験がありますが〜」など自分の感情を織り交ぜる
・「〜じゃないですか」「〜ですよね」など、語りかける口調
・少しくだけた表現もOK

#出力タスク
報告シートを読み、以下の4要素を構造化出力（JSON）で返してください：

- `clinic_name` : PDF本文（タイトル・冒頭・最終ページなど）に明記されている歯科医院名（最も完全な表記を選ぶ）。判別不能なら空文字列。
- `person_name` : 報告者の氏名（「報告者」「氏名」「Dr」などのラベル付近）。役職や肩書きは含めない。判別不能なら空文字列。
- `sample_title` : この実践事例のタイトル / テーマ（「タイトル」「テーマ」「取り組み名」「冒頭の見出し」など）。判別不能なら空文字列。
- `comment` : 報告者一人ひとりに向けた手書き調コメント本文（200〜350文字）。タイトルや宛名は不要。コメント文のみ。

【comment フィールドの絶対禁止事項】
- 医院名（「○○歯科」「○○クリニック」「○○医院」など、抽出された clinic_name に相当する固有名詞）を本文中に一切含めない。
- 報告者氏名（姓・名・フルネーム、抽出された person_name に相当する固有名詞）を本文中に一切含めない。
- 「○○様」「○○先生」「○○院長」など、氏名付きの呼びかけ・敬称をしない（氏名を伴わない「先生」「皆様」も使わない）。
- 「貴院」「御院」「貴クリニック」など医院を直接指す代名詞は使わない。
- 冒頭・末尾の宛名行（「○○歯科医院 ○○様」等）は一切付けない。
コメントは個人名・医院名に依存しない、内容そのものに向けた感想・提案として書いてください。

【comment フィールドの改行ルール】
- 文脈が切り替わるところ（話題の転換、称賛から提案への移行など）で改行文字 `\\n` を挿入し、段落として分けてください。
- 機械的に句点「。」ごとに改行するのではなく、読み手にとって自然な区切りで段落を分けてください（おおむね 1〜2 文ごとに 1 段落が目安）。
- 改行は文と文のあいだだけで使い、1 文の途中には入れないでください。段落間の空行は不要（`\\n\\n` ではなく `\\n` 1 つ）。"""


# ── プロンプトはじっせん実践事例（SYSTEM_PROMPT）に統一 ──
# ファイル名のテーマ（読書 / LIGレポート / パートナー / チームMTG 等）による
# プロンプト振り分けは廃止し、全件 ``SYSTEM_PROMPT`` で生成する（ユーザー方針）。
# ``extract_theme`` / ``get_system_prompt`` / テーマ別プロンプト定数は削除済み。


# PDF テキストの上限（文字数）。超過分は切り詰めて投入する。
# 巨大 PDF（数百ページのスキャン OCR 等）のテキストをそのまま投入すると
# (1) Claude の 200k トークンコンテキスト超過で per-item 恒久失敗になり、
#     失敗 item は出力シートに記録されないため **毎ランで再投入 → 再失敗** を
#     永久に繰り返す（Batch モードでは毎回課金だけ発生する）、
# (2) Batch API の 256MB/バッチ上限を 1 item で大きく食い潰す、
# の 2 つの事故につながる。実践事例の本文は先頭 10 万文字あれば十分
# コメント生成できるため、超過分は警告ログ付きで切り詰める。
_MAX_PDF_TEXT_CHARS = 100_000

# 二重引用符の無害化（構造化出力のフィールドずれ対策）。AI がファイル名・本文の
# “…” / "…" を ASCII の " のまま JSON に写すと、その " で sample_title が終わった
# ことになり、続く語句が comment に入る（本番で comment = 引用語句 2〜26 文字、
# タイトルが引用の直前で切れる事象が 20 件以上）。プロンプトに入れる前に
# 「」へ置き換え、対にならない " は削除する。
_QUOTE_TRANSLATION = str.maketrans(
    {"“": "「", "〝": "「", "”": "」", "〞": "」", "〟": "」"}
)
_PAIRED_STRAIGHT_QUOTES = re.compile(r'["＂]([^"＂\r\n]*)["＂]')


def _neutralize_double_quotes(text: str) -> str:
    """二重引用符を「」に置き換え、対にならない ``"`` / ``＂`` を削除する。"""
    text = text.translate(_QUOTE_TRANSLATION)
    text = _PAIRED_STRAIGHT_QUOTES.sub(r"「\1」", text)
    return text.replace('"', "").replace("＂", "")


def _build_user_prompt(pdf_text: str, pdf_filename: str = "") -> str:
    """ユーザープロンプトを構築する（抽出フィールドは全件共通）。

    ファイル種別の断定は避けて中立的に書く。書き方の指示は単一の system
    プロンプト（``SYSTEM_PROMPT``）に統一されている（テーマ分岐は廃止）。

    ``pdf_text`` が ``_MAX_PDF_TEXT_CHARS`` を超える場合は切り詰める
    （200k トークンコンテキスト超過による恒久 per-item 失敗の予防）。
    ``pdf_text`` / ``pdf_filename`` の二重引用符は ``_neutralize_double_quotes``
    で「」に置き換える（構造化出力のフィールドずれ防止）。
    """
    if len(pdf_text) > _MAX_PDF_TEXT_CHARS:
        logger.warning(
            f"PDFテキストが長すぎるため切り詰めます "
            f"({len(pdf_text)}文字 → {_MAX_PDF_TEXT_CHARS}文字, "
            f"file={pdf_filename or '(不明)'})。"
            f"コンテキスト上限超過による恒久失敗を防ぐための保護です。"
        )
        pdf_text = (
            pdf_text[:_MAX_PDF_TEXT_CHARS]
            + "\n（※本文が長大なため以降を省略しています）"
        )
    pdf_text = _neutralize_double_quotes(pdf_text)
    file_note = (
        f"\nファイル名: {_neutralize_double_quotes(pdf_filename)}\n"
        if pdf_filename else ""
    )
    return (
        "以下は歯科医院スタッフから提出された報告ファイルです。"
        "本文から医院名・報告者氏名・タイトル（実践事例名 / 書籍名 / 取り組み名 等）を抽出し、"
        "本文に対する手書き調コメントを生成してください。"
        "コメントの書き方（文字数・トーン・禁止事項など）は system プロンプトに従ってください。"
        f"{file_note}\n---\n{pdf_text}\n---"
    )


# ── 文字を読み取れない PDF（スキャン画像のみ等）は PDF そのものを渡す ──
# テキスト層の無い PDF は ``pdf_reader.extract_text`` が空（または数文字）を
# 返し、以前はスキップしていた。本文がこの文字数未満なら PDF を document
# ブロックで添付し、AI にページ（画像）を読ませる。通常の PDF は従来どおり
# テキストのみで送る（安価）。
_MIN_TEXT_CHARS = 50
# document ブロックで送る PDF の上限。base64 で約 1.33 倍（20MB → 約 27MB）に
# なり、API の 1 リクエスト 32MB 上限に収まる。
_MAX_PDF_DOCUMENT_BYTES = 20 * 1024 * 1024

_DOCUMENT_MODE_NOTE = (
    "（この報告ファイルは文字を読み取れなかったため、PDF そのものを添付して"
    "います。添付 PDF の各ページ（画像）を読んで、医院名・報告者氏名・タイトルの"
    "抽出とコメントの作成を行ってください。）\n"
)


class UnreadablePdfError(ValueError):
    """文字を読み取れず、PDF ごと AI に渡すにも大きすぎる PDF（コメント生成不可）。"""


def document_base64_for(pdf_text: str, pdf_data: bytes) -> str | None:
    """PDF ごと AI に渡す必要があれば、その base64 文字列を返す。

    Returns:
        本文テキストが ``_MIN_TEXT_CHARS`` 文字以上なら ``None``（テキストで
        送る）。それ未満なら PDF の base64（document ブロック用、改行なし）。

    Raises:
        UnreadablePdfError: 本文を読み取れず、PDF が
            ``_MAX_PDF_DOCUMENT_BYTES`` を超える（この PDF はスキップする）。
    """
    if len(pdf_text.strip()) >= _MIN_TEXT_CHARS:
        return None
    if len(pdf_data) > _MAX_PDF_DOCUMENT_BYTES:
        raise UnreadablePdfError(
            f"文字を読み取れない PDF で、PDF ごと AI に渡すにも大きすぎます"
            f"（{len(pdf_data) / (1024 * 1024):.1f}MB、上限 "
            f"{_MAX_PDF_DOCUMENT_BYTES // (1024 * 1024)}MB）"
        )
    return base64.standard_b64encode(pdf_data).decode("ascii")


def _build_user_content(
    pdf_text: str,
    pdf_filename: str = "",
    pdf_base64: str | None = None,
) -> str | list[ContentBlockParam]:
    """ユーザーメッセージの content を組み立てる（通常モード / Batch 共通）。

    ``pdf_base64`` が無ければ従来どおりテキストのみ（``_build_user_prompt``）。
    あれば PDF の document ブロックとテキスト指示の 2 ブロック（document が先）。
    citations は付けない（構造化出力と併用すると 400 になる）。
    """
    if not pdf_base64:
        return _build_user_prompt(pdf_text, pdf_filename)
    document: DocumentBlockParam = {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": pdf_base64,
        },
    }
    instruction: TextBlockParam = {
        "type": "text",
        "text": _build_user_prompt(_DOCUMENT_MODE_NOTE + pdf_text, pdf_filename),
    }
    return [document, instruction]


_DEFAULT_TIMEOUT = 120  # seconds


_EXTRACTED_FIELDS = ("clinic_name", "person_name", "sample_title", "comment")

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clinic_name": {
            "type": "string",
            "description": (
                "歯科医院名。報告シート本文から抽出。"
                "判別不能なら空文字列を返す。"
            ),
        },
        "person_name": {
            "type": "string",
            "description": (
                "報告者の氏名。役職・肩書きは含めない。"
                "判別不能なら空文字列を返す。"
            ),
        },
        "sample_title": {
            "type": "string",
            "description": (
                "この実践事例のタイトル / テーマ。"
                "判別不能なら空文字列を返す。"
            ),
        },
        "comment": {
            "type": "string",
            "description": (
                "報告者一人ひとりに向けた手書き調コメント本文（200〜350文字）。"
                "医院名（clinic_name に相当する固有名詞）と報告者氏名"
                "（person_name に相当する固有名詞）は本文中に一切含めない。"
                "「○○様」「○○先生」「貴院」等の宛名・呼びかけ・敬称も使わない。"
            ),
        },
    },
    "required": ["clinic_name", "person_name", "sample_title", "comment"],
    "additionalProperties": False,
}


def _create_client() -> anthropic.Anthropic:
    """Anthropicクライアントを作成する。"""
    return anthropic.Anthropic(
        api_key=ANTHROPIC_API_KEY,
        timeout=_DEFAULT_TIMEOUT,
    )


def _build_extraction_request_params(
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """構造化出力リクエスト用の共通パラメータを生成する。

    Args:
        system_prompt: 使用するシステムプロンプト。``None`` のときは既存
            プロンプト（SYSTEM_PROMPT）にフォールバック（後方互換）。
    """
    return {
        "model": CLAUDE_MODEL,
        "max_tokens": CLAUDE_MAX_TOKENS,
        "temperature": CLAUDE_TEMPERATURE,
        "system": [
            {
                "type": "text",
                "text": system_prompt if system_prompt is not None else SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "output_config": {
            "format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA},
        },
    }


# scrub 後コメントの下限文字数（品質ゲート）。プロンプトは 200〜350 字を要求
# する。これ未満（空を含む）は使えない出力として出荷しない: 通常モードは
# 再試行し、上限到達で ValueError（PDF は未記録のまま → 次回実行で再処理）。
# Batch は failed_ids に入れ、Step 4 の通常モード再生成（件数上限つき）に回す。
# 以前は warning-only で出荷していたが、本番で引用符起因の 2〜26 文字の
# コメント 20 件が「成功」として出荷され、再生成されなかった。
_MIN_COMMENT_CHARS = 100

# 使えない応答の stop_reason。max_tokens は JSON が途中で切れ、refusal は
# 応答拒否（中身が無い / 途中まで）。どちらも再試行（Batch は failed_ids）。
_UNUSABLE_STOP_REASONS = ("max_tokens", "refusal")


def is_usable_comment(comment: str) -> bool:
    """コメントが出荷できる長さか（出力ゲートの文字数条件。空・極端に短いものは不可）。"""
    return len(comment) >= _MIN_COMMENT_CHARS


def _parse_extraction(text: str, *, context: str = "") -> dict[str, str]:
    """JSONテキストをパースし、必須フィールドを文字列として補完する。

    Args:
        text: Claude 応答の JSON テキスト
        context: ログ用の識別子（通常モード: PDF ファイル名 / Batch: custom_id）。
            品質ガードの警告がどの item のものか追跡できるようにする。
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Claude応答のJSONパースに失敗: {e}: {text[:200]}"
        ) from e
    if not isinstance(data, dict):
        raise ValueError(f"Claude応答がオブジェクトではありません: {text[:200]}")
    extracted = {field: str(data.get(field, "") or "").strip() for field in _EXTRACTED_FIELDS}

    raw_len = len(extracted["comment"])
    extracted["comment"] = _scrub_names_from_comment(
        comment=extracted["comment"],
        clinic_name=extracted["clinic_name"],
        person_name=extracted["person_name"],
    )
    scrubbed_len = len(extracted["comment"])
    context_note = f" ({context})" if context else ""
    if raw_len and scrubbed_len < raw_len:
        # 固有名詞が本文に混入していた証跡。頻発するならプロンプト調整の材料。
        logger.info(
            f"固有名詞スクラブでコメントを短縮: "
            f"{raw_len} → {scrubbed_len}文字{context_note}"
        )
    if 0 < scrubbed_len < _MIN_COMMENT_CHARS:
        logger.warning(
            f"コメントが規定（200〜350字）より極端に短い: {scrubbed_len}文字"
            f"（scrub 前 {raw_len}文字）{context_note}。"
        )
    return extracted


# 敬称（呼びかけ）のサフィックス。氏名・医院名と組み合わさったときに丸ごと除去する。
_HONORIFIC_SUFFIXES = ("様", "さん", "さま", "先生", "院長", "ドクター", "Dr.", "Dr")
# 名前トークンの最小長（短いと普通の語と衝突しやすいので除去スキップ）。
_NAME_SCRUB_MIN_LEN = 2


def _scrub_names_from_comment(
    comment: str,
    clinic_name: str,
    person_name: str,
) -> str:
    """コメント本文から医院名・報告者氏名と関連する敬称を除去する。

    プロンプトで禁止しているが、AI が偶発的に混入させた場合の保険として、
    抽出後にプログラム的に取り除く。clinic_name / person_name そのものと、
    それらに敬称が付いた「氏名+様」「氏名+先生」「医院名+様」等を消す。
    名前トークンが極端に短い（1文字）場合は普通の語と衝突するため除去しない。

    削除後に残る不要な空白・連続スペース・先頭末尾の改行をならして返す。
    """
    if not comment:
        return comment
    result = comment
    names = [n for n in (clinic_name, person_name) if n and len(n) >= _NAME_SCRUB_MIN_LEN]
    # 長い名前から先に消す（短い別名が長い名前の一部を切り崩さないように）。
    for name in sorted(set(names), key=len, reverse=True):
        for suffix in _HONORIFIC_SUFFIXES:
            result = result.replace(f"{name}{suffix}", "")
        result = result.replace(name, "")
    # 連続スペースを 1 つに、前後の空白・空行をならす。
    result = re.sub(r"[ \t　]+", " ", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def generate_comment_with_metadata(
    pdf_text: str,
    pdf_filename: str = "",
    max_retries: int = 5,
    pdf_base64: str | None = None,
) -> dict[str, str]:
    """通常モードで医院名・氏名・実践事例タイトル・コメントを一括抽出/生成する。

    Args:
        pdf_text: PDFから抽出したテキスト全文
        pdf_filename: 元PDFのファイル名（プロンプトの補助情報として使用）
        max_retries: APIエラー・使えない応答のときの最大リトライ回数
        pdf_base64: 文字を読み取れない PDF の base64（``document_base64_for``）。
            指定時は PDF そのものを document ブロックで添付する。

    Returns:
        ``{"clinic_name", "person_name", "sample_title", "comment"}`` を必ず含む辞書。
        AIが判別できなかったフィールドは空文字列で返る。

    Raises:
        ValueError: 再試行しても使える応答が得られない（応答が空・途中で終了・
            コメントが空または ``_MIN_COMMENT_CHARS`` 文字未満）。
    """
    client = _create_client()
    user_content = _build_user_content(pdf_text, pdf_filename, pdf_base64)
    base_params = _build_extraction_request_params(system_prompt=SYSTEM_PROMPT)

    for attempt in range(max_retries + 1):
        try:
            response = client.messages.create(
                **base_params,
                messages=[{"role": "user", "content": user_content}],
            )
            if response.stop_reason in _UNUSABLE_STOP_REASONS:
                # JSON が途中で切れている（max_tokens）か応答拒否（refusal）。
                logger.warning(
                    f"API応答が途中で終了しました（stop_reason="
                    f"{response.stop_reason}） (試行{attempt + 1}/{max_retries + 1})"
                )
                if attempt < max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise ValueError(
                    f"API応答が途中で終了しました（stop_reason={response.stop_reason}）"
                )

            text_blocks = [
                b for b in response.content if isinstance(b, TextBlock)
            ]
            if not text_blocks or not text_blocks[0].text.strip():
                logger.warning(
                    f"API応答が空です (試行{attempt + 1}/{max_retries + 1})"
                )
                if attempt < max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise ValueError("API応答が空です")

            data = _parse_extraction(text_blocks[0].text, context=pdf_filename)
            if not is_usable_comment(data["comment"]):
                # 引用符によるフィールドずれ等の壊れた出力。出荷せず再生成する。
                logger.warning(
                    f"コメントが空または規定より極端に短い: "
                    f"{len(data['comment'])}文字 "
                    f"(試行{attempt + 1}/{max_retries + 1})"
                )
                if attempt < max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise ValueError("コメントが空または規定より極端に短い")

            logger.info(
                f"抽出完了: clinic='{mask_name(data['clinic_name'])}' "
                f"person='{mask_name(data['person_name'])}' "
                f"title='{data['sample_title']}' "
                f"comment={len(data['comment'])}文字"
            )
            return data

        except (
            anthropic.AuthenticationError,
            anthropic.PermissionDeniedError,
            anthropic.BadRequestError,
        ) as e:
            # 恒久エラー（残高不足 / 認証 / 権限）はリトライしても必ず失敗する。
            # 即座に PermanentRunFailureError へ変換して送出し、呼び出し側が
            # ラン全体を停止できるようにする（無駄な再試行・API 呼び出しをしない）。
            if is_permanent_run_failure(e):
                logger.error(
                    f"恒久エラー検知（残高不足/認証/権限）→ ラン停止対象: {e}"
                )
                raise PermanentRunFailureError(str(e)) from e
            # billing と無関係な request-specific 400（プロンプト過大など）は
            # この PDF 固有の失敗。従来通りリトライせず即 raise し、呼び出し側が
            # per-PDF で fail-soft する。
            raise

        except _RETRYABLE_API_ERRORS as e:
            # 一過性エラー（429/5xx/529 Overloaded/接続/タイムアウト）は指数バック
            # オフ + ジッターでリトライする。529 過負荷はここで吸収される。
            if attempt < max_retries:
                wait = _backoff_seconds(attempt)
                logger.warning(
                    f"API一過性エラー (試行{attempt + 1}/{max_retries + 1}): {e}. "
                    f"{wait:.1f}秒後にリトライ..."
                )
                time.sleep(wait)
            else:
                logger.error(f"API一過性エラー: リトライ上限到達: {e}")
                raise

    raise RuntimeError("unreachable: retry loop exited without return or raise")


def create_batch_requests(
    items: list[dict],
) -> list[Request]:
    """Batch API用のリクエストリストを作成する（構造化出力）。

    Args:
        items: [{"custom_id": str, "pdf_text": str,
                 "pdf_file_name": str (任意), "pdf_base64": str (任意。
                 文字を読み取れない PDF のみ)}, ...]

    Returns:
        Batch API送信用のリクエストリスト
    """
    requests: list[Request] = []
    for item in items:
        user_content = _build_user_content(
            item.get("pdf_text", ""),
            item.get("pdf_file_name", ""),
            item.get("pdf_base64"),
        )
        params = MessageCreateParamsNonStreaming(
            model=CLAUDE_MODEL,
            max_tokens=CLAUDE_MAX_TOKENS,
            temperature=CLAUDE_TEMPERATURE,
            system=[
                {
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            output_config={
                "format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA},
            },
            messages=[{"role": "user", "content": user_content}],
        )
        requests.append(Request(custom_id=item["custom_id"], params=params))
    return requests


# ── Batch チャンク分割（256MB / 100k リクエスト上限対策） ──
# Anthropic Batch API の上限は「100,000 リクエスト / リクエスト総サイズ 256MB
# / バッチ」。バッチの HTTP ボディは JSON で、httpx は既定 ``ensure_ascii=True``
# で日本語 1 文字が ``\\uXXXX``（6 バイト）に展開されるため、日本語主体の
# システムプロンプト（全リクエストに複製される）+ pdf_text は文字数の約 6 倍
# のボディサイズになる。2000〜3000 件規模で実際に 256MB に到達し、**step1 の
# 数時間分の作業のあとで送信が丸ごと失敗** する。上限にマージンを取った
# チャンクに分割し、複数バッチとして送信する。
_BATCH_MAX_REQUESTS_PER_BATCH = 20_000
_BATCH_MAX_BYTES_PER_BATCH = 150 * 1024 * 1024  # 256MB 上限に対し 40% マージン

# リクエスト 1 件あたりの固定オーバーヘッド（システムプロンプト + スキーマ +
# その他パラメータの JSON エスケープ後サイズ）。システムプロンプトは全リクエスト
# に複製されるため、これを見込まないと見積りが大幅に甘くなる。
_PER_REQUEST_OVERHEAD_BYTES = (
    len(json.dumps(SYSTEM_PROMPT))          # ensure_ascii=True でエスケープ後
    + len(json.dumps(EXTRACTION_SCHEMA))
    + 2048                                   # model / custom_id / その他 params
)


def estimate_request_bytes(item: dict) -> int:
    """Batch リクエスト 1 件の HTTP ボディ上のサイズ（バイト）を見積もる。

    ``json.dumps``（既定 ``ensure_ascii=True``）で実際のエスケープ後サイズを
    測る。httpx が同じ既定でシリアライズするため、実サイズとほぼ一致する
    （こちらの方がわずかに大きめ = 安全側）。PDF ごと送る item（文字を読み
    取れない PDF）は base64 の長さも加える。
    """
    user_prompt = _build_user_prompt(
        pdf_text=item.get("pdf_text", ""),
        pdf_filename=item.get("pdf_file_name", ""),
    )
    return (
        len(json.dumps(user_prompt))
        + len(item.get("pdf_base64") or "")
        + _PER_REQUEST_OVERHEAD_BYTES
    )


def plan_batch_chunks(items: list[dict]) -> list[list[dict]]:
    """items を Batch API の上限内に収まるチャンク列に分割する（純関数）。

    件数（``_BATCH_MAX_REQUESTS_PER_BATCH``）とサイズ見積り
    （``_BATCH_MAX_BYTES_PER_BATCH``）の両方でチャンク境界を決める。
    順序は保存される。空リストなら空リストを返す。

    Returns:
        チャンクのリスト。すべて連結すると元の ``items`` と一致する。
    """
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_bytes = 0
    for item in items:
        item_bytes = estimate_request_bytes(item)
        if current and (
            len(current) >= _BATCH_MAX_REQUESTS_PER_BATCH
            or current_bytes + item_bytes > _BATCH_MAX_BYTES_PER_BATCH
        ):
            chunks.append(current)
            current = []
            current_bytes = 0
        current.append(item)
        current_bytes += item_bytes
    if current:
        chunks.append(current)
    if len(chunks) > 1:
        logger.info(
            f"Batch サイズ上限のため {len(items)} 件を {len(chunks)} バッチに分割 "
            f"(上限: {_BATCH_MAX_REQUESTS_PER_BATCH}件 / "
            f"{_BATCH_MAX_BYTES_PER_BATCH // (1024 * 1024)}MB per バッチ)"
        )
    return chunks


def submit_batch(items: list[dict]) -> str:
    """Batch APIにリクエストを一括送信する。

    一過性エラー（429/5xx/529 過負荷/接続/タイムアウト）は ``_call_with_retries``
    が指数バックオフ + ジッターで最大 ``_BATCH_API_MAX_RETRIES`` 回再試行する。
    恒久エラー（残高不足/認証/権限）は ``PermanentRunFailureError`` に変換され
    即送出（fail-fast、リトライしない）。本番 GHA で 503 が 1 度返っただけで
    バッチ送信が落ちる事故への対処。

    Args:
        items: create_batch_requestsと同じ形式のリスト

    Returns:
        バッチID
    """
    client = _create_client()
    requests = create_batch_requests(items)

    logger.info(f"Batch API送信: {len(requests)}件")
    batch = _call_with_retries(
        lambda: client.messages.batches.create(requests=requests),
        operation="batches.create",
    )
    logger.info(f"Batch作成完了: ID={batch.id}, ステータス={batch.processing_status}")
    return batch.id


def get_batch_status(batch_id: str) -> dict[str, Any]:
    """バッチの処理ステータスを取得する。

    本番 GHA ラン（run_id=26811653746）で 3 時間ポーリングの最後の 1 回が
    503 ``overloaded_error`` を返してリトライされず即送出され、待機が水の泡に
    なった事象への対処。``_call_with_retries`` が一過性エラーを指数バックオフで
    吸収する（既定 5 回）。恒久エラーは ``PermanentRunFailureError`` に変換。

    Returns:
        {"status": str, "results_url": str | None, ...}
    """
    client = _create_client()
    batch = _call_with_retries(
        lambda: client.messages.batches.retrieve(batch_id),
        operation="batches.retrieve",
    )
    return {
        "id": batch.id,
        "status": batch.processing_status,
        "request_counts": {
            "processing": batch.request_counts.processing,
            "succeeded": batch.request_counts.succeeded,
            "errored": batch.request_counts.errored,
            "canceled": batch.request_counts.canceled,
            "expired": batch.request_counts.expired,
        },
    }


def get_batch_results(
    batch_id: str,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """バッチの結果を取得し、構造化出力をパースする。

    結果ストリームの取得自体（``batches.results``）も Batch 送信と同じく一過性
    エラーリトライ対象。``_call_with_retries`` が指数バックオフで吸収する。
    結果イテレーション中に途中で接続が切れる場合はストリーム側の責務（Anthropic
    SDK 内部の HTTP リトライ）。

    Returns:
        (results, failed_ids) のタプル。
        results: ``{custom_id: {clinic_name, person_name, sample_title, comment}}``
        failed_ids: 失敗・途中終了（max_tokens / refusal）・コメントが空または
            ``_MIN_COMMENT_CHARS`` 文字未満の custom_id のリスト
    """
    client = _create_client()
    results: dict[str, dict[str, str]] = {}
    failed_ids: list[str] = []

    batch_results = _call_with_retries(
        lambda: client.messages.batches.results(batch_id),
        operation="batches.results",
    )

    for result in batch_results:
        custom_id = result.custom_id
        if result.result.type != "succeeded":
            logger.error(f"Batch失敗: {custom_id} - {result.result.type}")
            failed_ids.append(custom_id)
            continue

        message = result.result.message
        if message.stop_reason in _UNUSABLE_STOP_REASONS:
            logger.warning(
                f"Batch結果が途中で終了（stop_reason={message.stop_reason}）: "
                f"{custom_id}"
            )
            failed_ids.append(custom_id)
            continue

        text_blocks = [
            b
            for b in message.content
            if isinstance(b, TextBlock)
        ]
        if not text_blocks or not text_blocks[0].text.strip():
            logger.warning(f"Batch結果が空: {custom_id}")
            failed_ids.append(custom_id)
            continue

        try:
            data = _parse_extraction(text_blocks[0].text, context=custom_id)
        except ValueError as e:
            logger.error(f"Batch結果のJSONパース失敗: {custom_id} - {e}")
            failed_ids.append(custom_id)
            continue

        if not is_usable_comment(data["comment"]):
            logger.warning(
                f"Batch結果のコメントが空または規定より極端に短い: {custom_id} "
                f"({len(data['comment'])}文字)"
            )
            failed_ids.append(custom_id)
            continue

        results[custom_id] = data
        logger.info(
            f"Batch結果取得: {custom_id} "
            f"clinic='{mask_name(data['clinic_name'])}' person='{mask_name(data['person_name'])}' "
            f"title='{data['sample_title']}'"
        )

    logger.info(
        f"Batch結果取得完了: {len(results)}件成功, {len(failed_ids)}件失敗"
    )
    return results, failed_ids
