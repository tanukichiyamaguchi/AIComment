"""comment_generator モジュールのテスト（構造化出力 + 抽出版）。"""

import base64
import json
import logging
import unittest
from unittest.mock import MagicMock, patch

import anthropic
import httpx
from anthropic.types import Message, TextBlock
from anthropic.types.messages import MessageBatchIndividualResponse

from src import comment_generator

from src.comment_generator import (
    EXTRACTION_SCHEMA,
    SYSTEM_PROMPT,
    PermanentRunFailureError,
    UnreadablePdfError,
    _backoff_seconds,
    _build_extraction_request_params,
    _build_user_content,
    _build_user_prompt,
    _neutralize_double_quotes,
    _OverloadedError,
    _parse_extraction,
    _RETRYABLE_API_ERRORS,
    _scrub_names_from_comment,
    create_batch_requests,
    document_base64_for,
    estimate_request_bytes,
    generate_comment_with_metadata,
    get_batch_results,
    get_batch_status,
    is_permanent_run_failure,
    submit_batch,
)


def _overloaded_error() -> Exception:
    """本番で観測された 529 Overloaded（一過性のサーバー過負荷）を再現する。"""
    return _OverloadedError(
        message="Overloaded",
        response=MagicMock(status_code=529, headers={}),
        body={"type": "error", "error": {"type": "overloaded_error"}},
    )


def _internal_server_error_503() -> anthropic.InternalServerError:
    """本番 Batch ラン（run_id=26811653746）で観測された 503 を再現する。

    ``get_batch_status()`` 内の ``client.messages.batches.retrieve(batch_id)`` が
    3 時間ポーリングの最終ループで以下を投げ、リトライされずに 3 時間ぶんの
    待機が水の泡になった。本テストの存在意義は「これが起きてもリトライで
    吸収できる」ことの回帰防止。
    """
    return anthropic.InternalServerError(
        message=(
            "Error code: 503 - {'type':'overloaded_error',"
            "'message':'API key validation is temporarily unavailable. "
            "Please retry.'}"
        ),
        response=MagicMock(status_code=503, headers={}),
        body={
            "type": "overloaded_error",
            "message": "API key validation is temporarily unavailable. Please retry.",
        },
    )


def _text_block(text: str) -> TextBlock:
    return TextBlock(type="text", text=text, citations=None)


def _message(text: str, stop_reason: str = "end_turn") -> Message:
    """SDK の Message（本物の型）。``text`` が空なら content なし。"""
    return Message.model_validate({
        "id": "msg_test", "type": "message", "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })


def _batch_entry(
    custom_id: str, text: str, stop_reason: str = "end_turn",
) -> MessageBatchIndividualResponse:
    """Batch 結果ストリームの succeeded エントリ（本物の型）。"""
    return MessageBatchIndividualResponse.model_validate({
        "custom_id": custom_id,
        "result": {
            "type": "succeeded",
            "message": _message(text, stop_reason).model_dump(),
        },
    })


def _credit_balance_error() -> anthropic.BadRequestError:
    """本番で観測された「クレジット残高不足」400 を再現する。"""
    body = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": (
                "Your credit balance is too low to access the Anthropic API. "
                "Please go to Plans & Billing to upgrade or purchase credits."
            ),
        },
    }
    return anthropic.BadRequestError(
        message=body["error"]["message"],
        response=MagicMock(status_code=400, headers={}),
        body=body,
    )


def _auth_error() -> anthropic.AuthenticationError:
    return anthropic.AuthenticationError(
        message="invalid x-api-key",
        response=MagicMock(status_code=401, headers={}),
        body=None,
    )


def _permission_error() -> anthropic.PermissionDeniedError:
    return anthropic.PermissionDeniedError(
        message="Request not allowed",
        response=MagicMock(status_code=403, headers={}),
        body=None,
    )


def _request_specific_bad_request() -> anthropic.BadRequestError:
    """特定 PDF 固有の 400（プロンプト過大など）。ラン全体を止めてはいけない。"""
    return anthropic.BadRequestError(
        message="prompt is too long: 250000 tokens > 200000 maximum",
        response=MagicMock(status_code=400, headers={}),
        body=None,
    )


# 品質ゲート（_MIN_COMMENT_CHARS = 100 文字）を満たす、本番相当の長さのコメント。
_GOOD_COMMENT = (
    "新患の方への声かけを毎日続けたことで、予約の取りこぼしが目に見えて減ったのが"
    "本当に頼もしいですね。\n受付と診療室で情報を共有する仕組みを自分たちで作り上げた"
    "ところに、チームの力を感じました。小さな工夫の積み重ねが数字に表れているのは、"
    "諦めずに続けてきた証拠だと思います。\nこれからの成長がとても楽しみです。"
)


def _valid_payload(comment: str = _GOOD_COMMENT) -> str:
    return json.dumps(
        {
            "clinic_name": "三浦歯科医院",
            "person_name": "白川 蓮",
            "sample_title": "AI活用インプラント新患獲得",
            "comment": comment,
        },
        ensure_ascii=False,
    )


class TestSystemPromptAndSchema(unittest.TestCase):

    def test_system_prompt_describes_structured_output_task(self):
        self.assertIn("出力タスク", SYSTEM_PROMPT)
        self.assertIn("clinic_name", SYSTEM_PROMPT)
        self.assertIn("person_name", SYSTEM_PROMPT)
        self.assertIn("sample_title", SYSTEM_PROMPT)
        self.assertIn("comment", SYSTEM_PROMPT)

    def test_extraction_schema_requires_all_four_fields(self):
        self.assertEqual(
            set(EXTRACTION_SCHEMA["required"]),
            {"clinic_name", "person_name", "sample_title", "comment"},
        )
        self.assertFalse(EXTRACTION_SCHEMA["additionalProperties"])

    def test_build_user_prompt_includes_pdf_text_and_filename(self):
        prompt = _build_user_prompt("本文テキスト", "事例.pdf")
        self.assertIn("本文テキスト", prompt)
        self.assertIn("事例.pdf", prompt)

    def test_build_user_prompt_without_filename(self):
        prompt = _build_user_prompt("本文テキスト")
        self.assertIn("本文テキスト", prompt)
        self.assertNotIn("ファイル名", prompt)


class TestParseExtraction(unittest.TestCase):

    def test_parses_valid_json(self):
        data = _parse_extraction(_valid_payload())
        self.assertEqual(data["clinic_name"], "三浦歯科医院")
        self.assertEqual(data["person_name"], "白川 蓮")
        self.assertEqual(data["sample_title"], "AI活用インプラント新患獲得")
        self.assertTrue(data["comment"])

    def test_missing_fields_become_empty_strings(self):
        partial = json.dumps({"comment": "C"}, ensure_ascii=False)
        data = _parse_extraction(partial)
        self.assertEqual(data["clinic_name"], "")
        self.assertEqual(data["person_name"], "")
        self.assertEqual(data["sample_title"], "")
        self.assertEqual(data["comment"], "C")

    def test_invalid_json_raises_value_error(self):
        with self.assertRaises(ValueError):
            _parse_extraction("not json {")

    def test_non_object_raises_value_error(self):
        with self.assertRaises(ValueError):
            _parse_extraction(json.dumps(["a", "b"]))

    def test_strips_whitespace_in_string_fields(self):
        payload = json.dumps(
            {"clinic_name": "  X  ", "person_name": "Y", "sample_title": "Z", "comment": "  C  "},
            ensure_ascii=False,
        )
        data = _parse_extraction(payload)
        self.assertEqual(data["clinic_name"], "X")
        self.assertEqual(data["comment"], "C")


class TestGenerateCommentWithMetadata(unittest.TestCase):

    @patch("src.comment_generator._create_client")
    def test_returns_parsed_metadata_on_success(self, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.content = [_text_block(_valid_payload())]
        mock_client.messages.create.return_value = mock_response

        data = generate_comment_with_metadata("PDF全文", pdf_filename="x.pdf")

        self.assertEqual(data["clinic_name"], "三浦歯科医院")
        self.assertEqual(data["person_name"], "白川 蓮")
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        mock_client.messages.create.assert_called_once()

        # 構造化出力パラメータが渡っていること
        kwargs = mock_client.messages.create.call_args.kwargs
        self.assertIn("output_config", kwargs)
        self.assertEqual(
            kwargs["output_config"]["format"]["type"], "json_schema"
        )

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_retries_on_rate_limit_then_succeeds(self, mock_sleep, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        success = MagicMock()
        success.content = [_text_block(_valid_payload())]
        mock_client.messages.create.side_effect = [
            anthropic.RateLimitError(
                message="rate limit",
                response=MagicMock(status_code=429, headers={}),
                body=None,
            ),
            success,
        ]
        data = generate_comment_with_metadata("PDF全文")
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_raises_when_retries_exhausted(self, mock_sleep, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = anthropic.APIConnectionError(
            request=MagicMock()
        )
        with self.assertRaises(anthropic.APIConnectionError):
            generate_comment_with_metadata("PDF全文", max_retries=2)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_retries_on_overloaded_529_then_succeeds(self, mock_sleep, mock_create_client):
        """529 Overloaded（一過性過負荷）はリトライして成功できること。

        本番で 67 件失敗した事象の回帰防止。OverloadedError は InternalServerError の
        派生ではないため、明示的に retry 対象へ含めていないと 1 度も再試行されず即失敗する。
        """
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        success = MagicMock()
        success.content = [_text_block(_valid_payload())]
        mock_client.messages.create.side_effect = [
            _overloaded_error(),
            _overloaded_error(),
            success,
        ]
        data = generate_comment_with_metadata("PDF全文")
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        self.assertEqual(mock_sleep.call_count, 2)  # 2回失敗 → 2回リトライ前 sleep

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_raises_when_overloaded_exhausted(self, mock_sleep, mock_create_client):
        """529 がリトライ上限まで続いたら最終的に送出（per-PDF fail-soft に委ねる）。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = _overloaded_error()
        with self.assertRaises(_OverloadedError):
            generate_comment_with_metadata("PDF全文", max_retries=3)
        self.assertEqual(mock_sleep.call_count, 3)

    def test_overloaded_error_is_in_retryable_set(self):
        """529 Overloaded が確実にリトライ対象集合に含まれること。"""
        self.assertIn(_OverloadedError, _RETRYABLE_API_ERRORS)
        # 恒久エラー（認証/権限）はリトライ対象に含めない
        self.assertNotIn(anthropic.AuthenticationError, _RETRYABLE_API_ERRORS)

    def test_overloaded_not_classified_as_permanent(self):
        """529 は恒久エラーではない（fail-fast 停止の対象にしない）。"""
        self.assertFalse(is_permanent_run_failure(_overloaded_error()))


class TestBackoffSeconds(unittest.TestCase):
    """指数バックオフ + ジッターの境界。"""

    def test_first_attempt_in_range(self):
        for _ in range(50):
            w = _backoff_seconds(0)
            self.assertGreaterEqual(w, 2.0)
            self.assertLess(w, 3.0)  # 2 + [0,1)

    def test_capped_at_max(self):
        # 大きな attempt でも _BACKOFF_CAP_SECONDS(30) + ジッター(<1) を超えない
        for _ in range(50):
            w = _backoff_seconds(20)
            self.assertGreaterEqual(w, 30.0)
            self.assertLess(w, 31.0)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_raises_value_error_when_comment_empty(self, mock_sleep, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.content = [_text_block(_valid_payload(""))]
        mock_client.messages.create.return_value = mock_response
        with self.assertRaises(ValueError):
            generate_comment_with_metadata("PDF全文", max_retries=1)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_raises_value_error_when_response_content_empty(self, mock_sleep, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_response = MagicMock()
        mock_response.content = []
        mock_client.messages.create.return_value = mock_response
        with self.assertRaises(ValueError):
            generate_comment_with_metadata("PDF全文", max_retries=1)


class TestIsPermanentRunFailure(unittest.TestCase):
    """``is_permanent_run_failure`` は「以降のどの API 呼び出しも必ず失敗する」
    恒久条件（残高不足 / 認証 / 権限）だけを True と判定する。一過性エラーや
    PDF 固有の 400 は False（＝従来通り per-PDF fail-soft / リトライ）。"""

    def test_credit_balance_too_low_is_permanent(self):
        self.assertTrue(is_permanent_run_failure(_credit_balance_error()))

    def test_authentication_error_is_permanent(self):
        self.assertTrue(is_permanent_run_failure(_auth_error()))

    def test_permission_denied_error_is_permanent(self):
        self.assertTrue(is_permanent_run_failure(_permission_error()))

    def test_request_specific_bad_request_is_not_permanent(self):
        # プロンプト過大など、その PDF 固有の 400 はラン全体を止めない。
        self.assertFalse(is_permanent_run_failure(_request_specific_bad_request()))

    def test_rate_limit_error_is_not_permanent(self):
        # 一過性。リトライ対象であり、ラン停止条件ではない。
        rate = anthropic.RateLimitError(
            message="rate limit",
            response=MagicMock(status_code=429, headers={}),
            body=None,
        )
        self.assertFalse(is_permanent_run_failure(rate))

    def test_internal_server_error_is_not_permanent(self):
        err = anthropic.InternalServerError(
            message="overloaded",
            response=MagicMock(status_code=500, headers={}),
            body=None,
        )
        self.assertFalse(is_permanent_run_failure(err))

    def test_billing_wording_variants_are_permanent(self):
        # message 表現が変わっても billing 系の語を含めば恒久扱い。
        for msg in (
            "Your credit balance is too low.",
            "Please go to Plans & Billing to upgrade.",
            "billing issue: purchase credits to continue",
        ):
            err = anthropic.BadRequestError(
                message=msg,
                response=MagicMock(status_code=400, headers={}),
                body=None,
            )
            self.assertTrue(
                is_permanent_run_failure(err), f"should be permanent: {msg!r}"
            )

    def test_non_anthropic_exception_is_not_permanent(self):
        self.assertFalse(is_permanent_run_failure(ValueError("boom")))


class TestGenerateCommentRaisesPermanentImmediately(unittest.TestCase):
    """``generate_comment_with_metadata`` は恒久エラーを **リトライせず** 即座に
    ``PermanentRunFailureError`` として送出する（無駄な API 再試行をしない）。"""

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_credit_balance_raises_permanent_without_retry(
        self, mock_sleep, mock_create_client,
    ):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = _credit_balance_error()

        with self.assertRaises(PermanentRunFailureError):
            generate_comment_with_metadata("PDF全文", max_retries=3)

        # 恒久エラーはリトライしない（1 回だけ呼ぶ・sleep しない）
        self.assertEqual(mock_client.messages.create.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_authentication_error_raises_permanent_without_retry(
        self, mock_sleep, mock_create_client,
    ):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = _auth_error()

        with self.assertRaises(PermanentRunFailureError):
            generate_comment_with_metadata("PDF全文", max_retries=3)
        self.assertEqual(mock_client.messages.create.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_request_specific_bad_request_still_raises_bad_request(
        self, mock_sleep, mock_create_client,
    ):
        # PDF 固有の 400 は従来通り BadRequestError のまま raise（per-PDF で
        # 呼び出し側が握りつぶす）。PermanentRunFailureError には変換しない。
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = _request_specific_bad_request()

        with self.assertRaises(anthropic.BadRequestError) as ctx:
            generate_comment_with_metadata("PDF全文", max_retries=2)
        self.assertNotIsInstance(ctx.exception, PermanentRunFailureError)
        # 恒久ではない 400 もリトライしない（即 raise）→ create は 1 回
        self.assertEqual(mock_client.messages.create.call_count, 1)


class TestCreateBatchRequests(unittest.TestCase):

    def test_creates_one_request_per_item_with_structured_output(self):
        items = [
            {
                "custom_id": "item_0001",
                "pdf_text": "本文1",
                "pdf_file_name": "事例1.pdf",
            },
            {
                "custom_id": "item_0002",
                "pdf_text": "本文2",
                "pdf_file_name": "事例2.pdf",
            },
        ]
        requests = create_batch_requests(items)
        self.assertEqual(len(requests), 2)
        for req, expected_id in zip(requests, ["item_0001", "item_0002"]):
            self.assertEqual(req["custom_id"], expected_id)
            params = req["params"]
            self.assertIn("output_config", params)
            self.assertEqual(
                params["output_config"]["format"]["type"], "json_schema"
            )
            # キャッシュ制御も保たれていること
            self.assertEqual(
                params["system"][0]["cache_control"]["type"], "ephemeral"
            )

    def test_empty_input_returns_empty_list(self):
        self.assertEqual(create_batch_requests([]), [])


class TestScrubNamesFromComment(unittest.TestCase):
    """comment 本文から医院名・氏名・敬称を除去する保険ロジック。

    プロンプトで禁止しているが AI が偶発混入させた場合に備え、抽出後の
    sanitize を ``_parse_extraction`` の戻り値に必ず通す。
    """

    def test_removes_clinic_name_inline(self):
        result = _scrub_names_from_comment(
            comment="三浦歯科医院の取り組みは素晴らしい内容です。",
            clinic_name="三浦歯科医院",
            person_name="白川 蓮",
        )
        self.assertNotIn("三浦歯科医院", result)

    def test_removes_person_name_with_honorific(self):
        result = _scrub_names_from_comment(
            comment="白川 蓮様、自費率向上の取り組みが見事でした。",
            clinic_name="三浦歯科医院",
            person_name="白川 蓮",
        )
        self.assertNotIn("白川 蓮", result)
        self.assertNotIn("白川 蓮様", result)

    def test_removes_sensei_honorific(self):
        result = _scrub_names_from_comment(
            comment="白川 蓮先生のアプローチが印象的でした。",
            clinic_name="",
            person_name="白川 蓮",
        )
        self.assertNotIn("白川 蓮", result)
        self.assertNotIn("先生", result)

    def test_does_not_alter_clean_comment(self):
        original = "実践内容が素晴らしい構成で、特に集患の改善が明確に出ていました。"
        result = _scrub_names_from_comment(
            comment=original,
            clinic_name="三浦歯科医院",
            person_name="白川 蓮",
        )
        self.assertEqual(result, original)

    def test_empty_comment_returns_empty(self):
        self.assertEqual(
            _scrub_names_from_comment("", "三浦歯科医院", "白川 蓮"), ""
        )

    def test_single_char_name_is_not_scrubbed(self):
        """1 文字氏名は普通の語と衝突するため除去スキップ。"""
        original = "森を歩くような落ち着いた進行でした。"
        result = _scrub_names_from_comment(
            comment=original, clinic_name="", person_name="森",
        )
        self.assertEqual(result, original)

    def test_parse_extraction_strips_names(self):
        """``_parse_extraction`` の戻り値の comment が sanitized 済みであること。"""
        payload = json.dumps({
            "clinic_name": "三浦歯科医院",
            "person_name": "白川 蓮",
            "sample_title": "AI活用",
            "comment": "三浦歯科医院の白川 蓮様、素晴らしい取り組みでした。",
        })
        data = _parse_extraction(payload)
        self.assertNotIn("三浦歯科医院", data["comment"])
        self.assertNotIn("白川 蓮", data["comment"])
        # clinic_name / person_name 自体はメタデータとして保持される
        self.assertEqual(data["clinic_name"], "三浦歯科医院")
        self.assertEqual(data["person_name"], "白川 蓮")


class TestSystemPromptForbidsNames(unittest.TestCase):
    """SYSTEM_PROMPT に「comment 内で医院名・氏名を使わない」明示が
    含まれていることの回帰防止（プロンプト更新が事故で消えないように）。"""

    def test_prompt_explicitly_forbids_clinic_name_in_comment(self):
        self.assertIn("医院名", SYSTEM_PROMPT)
        self.assertIn("禁止", SYSTEM_PROMPT)

    def test_prompt_explicitly_forbids_honorific_address(self):
        # 「○○様」「○○先生」を禁じる文言があること
        self.assertTrue(
            "様" in SYSTEM_PROMPT and "先生" in SYSTEM_PROMPT,
            "プロンプトに敬称 (様/先生) 禁止の明示が必要",
        )


class TestSystemPromptIsFixedRegardlessOfFilename(unittest.TestCase):
    """ファイル名に関わらず常に ``SYSTEM_PROMPT`` を使う（テーマ分岐廃止）。

    旧仕様: ファイル名の ``】`` 直後の文字列（読書 / LIGレポート / パートナー /
    チームMTG / チーム実践）に応じて専用プロンプトに振り分けていた。
    新仕様: ユーザー方針により分岐は廃止し、全件 ``SYSTEM_PROMPT`` で生成する。
    """

    def test_extraction_request_params_use_default_when_omitted(self):
        params = _build_extraction_request_params()
        self.assertEqual(params["system"][0]["text"], SYSTEM_PROMPT)
        self.assertEqual(params["system"][0]["cache_control"]["type"], "ephemeral")

    def test_batch_requests_use_default_for_all_filenames(self):
        """旧テーマ判定にヒットしていたファイル名でも常に ``SYSTEM_PROMPT`` になる。"""
        items = [
            {
                "custom_id": "item_0001",
                "pdf_file_name": "101-01-02【B1】読書_本_田中.pdf",
                "pdf_text": "...",
            },
            {
                "custom_id": "item_0002",
                "pdf_file_name": "101-13【B1】LIGレポート _x.pdf",
                "pdf_text": "...",
            },
            {
                "custom_id": "item_0003",
                "pdf_file_name": "101-01-01【B1】パートナー_x.pdf",
                "pdf_text": "...",
            },
            {
                "custom_id": "item_0004",
                "pdf_file_name": "110-01-13【B1】チームMTG_x.pdf",
                "pdf_text": "...",
            },
            {
                "custom_id": "item_0005",
                "pdf_file_name": "ただの実践事例.pdf",
                "pdf_text": "...",
            },
        ]
        reqs = create_batch_requests(items)
        self.assertEqual(len(reqs), 5)
        sys_texts = [r["params"]["system"][0]["text"] for r in reqs]
        for text in sys_texts:
            self.assertEqual(text, SYSTEM_PROMPT)


class TestBatchApiRetriesOnTransientErrors(unittest.TestCase):
    """Batch 系 3 関数（``submit_batch`` / ``get_batch_status`` /
    ``get_batch_results``）の一過性エラーリトライ回帰防止。

    本番 GitHub Actions ラン（run_id=26811653746, branch=main, 3h22m）で、
    ``get_batch_status`` 内の ``client.messages.batches.retrieve(batch_id)`` が
    503 ``overloaded_error`` を 1 回返しただけで、リトライされずに即送出され、
    ``step3_wait_and_get_results`` の ``while`` ループを抜けて Traceback。
    3 時間ぶんのポーリング待機が水の泡になった。

    Batch 系 3 関数はいずれも ``generate_comment_with_metadata`` と同じ
    ``_RETRYABLE_API_ERRORS`` 集合を用いた指数バックオフリトライを持たねばならない。
    """

    # ── submit_batch ──

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_submit_batch_retries_on_503_then_succeeds(
        self, mock_sleep, mock_create_client,
    ):
        """503 InternalServerError は指数バックオフでリトライして成功する。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        success = MagicMock(id="batch_ok", processing_status="in_progress")
        mock_client.messages.batches.create.side_effect = [
            _internal_server_error_503(),
            _internal_server_error_503(),
            success,
        ]
        items = [{
            "custom_id": "item_0001",
            "pdf_text": "本文",
            "pdf_file_name": "x.pdf",
        }]
        batch_id = submit_batch(items)
        self.assertEqual(batch_id, "batch_ok")
        self.assertEqual(mock_client.messages.batches.create.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_submit_batch_retries_on_overloaded_529_then_succeeds(
        self, mock_sleep, mock_create_client,
    ):
        """529 Overloaded もリトライ対象に含まれること（既存 generate 系と同じ）。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        success = MagicMock(id="batch_ok2", processing_status="in_progress")
        mock_client.messages.batches.create.side_effect = [
            _overloaded_error(),
            success,
        ]
        items = [{"custom_id": "i1", "pdf_text": "t", "pdf_file_name": "n.pdf"}]
        batch_id = submit_batch(items)
        self.assertEqual(batch_id, "batch_ok2")
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_submit_batch_raises_when_retries_exhausted(
        self, mock_sleep, mock_create_client,
    ):
        """一過性エラーがリトライ上限を超えたら原例外を再送出（PermanentRunFailure には変換しない）。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.create.side_effect = _internal_server_error_503()
        items = [{"custom_id": "i1", "pdf_text": "t", "pdf_file_name": "n.pdf"}]
        with self.assertRaises(anthropic.InternalServerError) as ctx:
            submit_batch(items)
        self.assertNotIsInstance(ctx.exception, PermanentRunFailureError)
        # 既定 max_retries=5 → 5 回 sleep, 6 回 create
        self.assertEqual(mock_client.messages.batches.create.call_count, 6)
        self.assertEqual(mock_sleep.call_count, 5)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_submit_batch_credit_balance_raises_permanent_without_retry(
        self, mock_sleep, mock_create_client,
    ):
        """既存挙動：残高不足は即 PermanentRunFailureError、リトライしない。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.create.side_effect = _credit_balance_error()
        items = [{"custom_id": "i1", "pdf_text": "t", "pdf_file_name": "n.pdf"}]
        with self.assertRaises(PermanentRunFailureError):
            submit_batch(items)
        self.assertEqual(mock_client.messages.batches.create.call_count, 1)
        mock_sleep.assert_not_called()

    # ── get_batch_status ──

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_status_retries_on_503_then_succeeds(
        self, mock_sleep, mock_create_client,
    ):
        """本番事象の中核：retrieve() の 503 がリトライ吸収されて返る。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        rc = MagicMock(
            processing=10, succeeded=57, errored=0, canceled=0, expired=0,
        )
        ok = MagicMock(id="batch_ok", processing_status="ended", request_counts=rc)
        mock_client.messages.batches.retrieve.side_effect = [
            _internal_server_error_503(),
            ok,
        ]
        status = get_batch_status("batch_xx")
        self.assertEqual(status["status"], "ended")
        self.assertEqual(status["request_counts"]["succeeded"], 57)
        self.assertEqual(mock_client.messages.batches.retrieve.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_status_raises_when_retries_exhausted(
        self, mock_sleep, mock_create_client,
    ):
        """リトライ上限超過時は原例外を再送出（上位のポーリングループが受ける）。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.retrieve.side_effect = _internal_server_error_503()
        with self.assertRaises(anthropic.InternalServerError):
            get_batch_status("batch_xx")
        # max_retries=5 既定 → 6 attempts, 5 sleeps
        self.assertEqual(mock_client.messages.batches.retrieve.call_count, 6)
        self.assertEqual(mock_sleep.call_count, 5)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_status_authentication_raises_permanent(
        self, mock_sleep, mock_create_client,
    ):
        """既存挙動の保持: 401 は PermanentRunFailureError に変換、リトライなし。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.retrieve.side_effect = _auth_error()
        with self.assertRaises(PermanentRunFailureError):
            get_batch_status("batch_xx")
        self.assertEqual(mock_client.messages.batches.retrieve.call_count, 1)
        mock_sleep.assert_not_called()

    # ── get_batch_results ──

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_results_retries_on_503_then_succeeds(
        self, mock_sleep, mock_create_client,
    ):
        """results() の 503 もリトライで吸収される。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client

        # 成功時は結果ストリームを返す（空イテラブルで十分：実体パースは別テスト責務）。
        mock_client.messages.batches.results.side_effect = [
            _internal_server_error_503(),
            iter([]),
        ]
        results, failed_ids = get_batch_results("batch_xx")
        self.assertEqual(results, {})
        self.assertEqual(failed_ids, [])
        self.assertEqual(mock_client.messages.batches.results.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_results_raises_when_retries_exhausted(
        self, mock_sleep, mock_create_client,
    ):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.results.side_effect = _internal_server_error_503()
        with self.assertRaises(anthropic.InternalServerError):
            get_batch_results("batch_xx")
        self.assertEqual(mock_client.messages.batches.results.call_count, 6)
        self.assertEqual(mock_sleep.call_count, 5)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_get_batch_results_credit_balance_raises_permanent(
        self, mock_sleep, mock_create_client,
    ):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.results.side_effect = _credit_balance_error()
        with self.assertRaises(PermanentRunFailureError):
            get_batch_results("batch_xx")
        self.assertEqual(mock_client.messages.batches.results.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_submit_batch_apiconnection_is_retried(
        self, mock_sleep, mock_create_client,
    ):
        """接続エラーも一過性扱いで吸収できる（generate と同じ集合）。"""
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        success = MagicMock(id="batch_ok3", processing_status="in_progress")
        mock_client.messages.batches.create.side_effect = [
            anthropic.APIConnectionError(request=MagicMock()),
            success,
        ]
        items = [{"custom_id": "i1", "pdf_text": "t", "pdf_file_name": "n.pdf"}]
        batch_id = submit_batch(items)
        self.assertEqual(batch_id, "batch_ok3")
        self.assertEqual(mock_sleep.call_count, 1)


class TestPdfTextTruncation(unittest.TestCase):
    """``_build_user_prompt``: 巨大 PDF テキストの切り詰めガード。

    200k トークンコンテキスト超過 → per-item 恒久失敗 → 毎ラン再投入・再失敗
    ループ（課金だけ発生）を防ぐ。
    """

    def test_short_text_passes_through_unchanged(self):
        prompt = comment_generator._build_user_prompt("短いテキスト", "a.pdf")
        self.assertIn("短いテキスト", prompt)
        self.assertNotIn("以降を省略", prompt)

    def test_oversized_text_truncated_with_warning(self):
        huge = "あ" * (comment_generator._MAX_PDF_TEXT_CHARS + 1000)
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            prompt = comment_generator._build_user_prompt(huge, "huge.pdf")
        self.assertIn("以降を省略", prompt)
        # 切り詰め後の本文は上限 + マーカー程度に収まる
        self.assertLess(
            len(prompt),
            comment_generator._MAX_PDF_TEXT_CHARS + 500,
        )
        joined = "\n".join(log_ctx.output)
        self.assertIn("huge.pdf", joined)
        self.assertIn("切り詰め", joined)

    def test_boundary_exact_limit_not_truncated(self):
        text = "あ" * comment_generator._MAX_PDF_TEXT_CHARS
        prompt = comment_generator._build_user_prompt(text, "b.pdf")
        self.assertNotIn("以降を省略", prompt)


class TestPlanBatchChunks(unittest.TestCase):
    """``plan_batch_chunks``: 256MB / 100k リクエスト上限のチャンク分割。"""

    def _item(self, custom_id: str, text_len: int = 10) -> dict:
        return {
            "custom_id": custom_id,
            "pdf_text": "あ" * text_len,
            "pdf_file_name": f"{custom_id}.pdf",
        }

    def test_empty_items_returns_empty(self):
        self.assertEqual(comment_generator.plan_batch_chunks([]), [])

    def test_small_items_single_chunk(self):
        items = [self._item(f"id_{i}") for i in range(10)]
        chunks = comment_generator.plan_batch_chunks(items)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0], items)

    def test_splits_by_request_count(self):
        items = [self._item(f"id_{i}", text_len=1) for i in range(5)]
        with patch.object(
            comment_generator, "_BATCH_MAX_REQUESTS_PER_BATCH", 2,
        ):
            chunks = comment_generator.plan_batch_chunks(items)
        self.assertEqual([len(c) for c in chunks], [2, 2, 1])
        # 順序が保存され、結合すると元と一致する
        flattened = [i for c in chunks for i in c]
        self.assertEqual(flattened, items)

    def test_splits_by_byte_size(self):
        # 1 item あたりのサイズ見積りを実測し、2 item でちょうど超える上限を設定
        items = [self._item(f"id_{i}", text_len=1000) for i in range(4)]
        per_item = comment_generator.estimate_request_bytes(items[0])
        with patch.object(
            comment_generator, "_BATCH_MAX_BYTES_PER_BATCH",
            int(per_item * 2.5),
        ):
            chunks = comment_generator.plan_batch_chunks(items)
        self.assertEqual([len(c) for c in chunks], [2, 2])

    def test_estimate_includes_system_prompt_overhead(self):
        """見積りは全リクエストに複製されるシステムプロンプト分を含む。"""
        item = self._item("id_x", text_len=0)
        estimated = comment_generator.estimate_request_bytes(item)
        # SYSTEM_PROMPT の JSON エスケープ後サイズより必ず大きい
        self.assertGreater(
            estimated,
            len(json.dumps(comment_generator.SYSTEM_PROMPT)),
        )

    def test_single_oversized_item_still_gets_own_chunk(self):
        """上限超の単一 item も落とさず単独チャンクにする（送信で判定させる）。"""
        items = [self._item("big", text_len=5000), self._item("small")]
        per_item = comment_generator.estimate_request_bytes(items[0])
        with patch.object(
            comment_generator, "_BATCH_MAX_BYTES_PER_BATCH",
            per_item - 1,
        ):
            chunks = comment_generator.plan_batch_chunks(items)
        self.assertEqual([len(c) for c in chunks], [1, 1])


class TestCommentQualityGuard(unittest.TestCase):
    """scrub 後コメントの品質ガード。

    ``_parse_extraction`` は短いコメントを WARNING で可視化して返す。出荷の
    可否は呼び出し側のゲートが決める（通常モードは再試行、Batch は
    failed_ids。旧 Phase 23 PR-3a の warning-only 契約は WP5-B で廃止）。
    """

    def _payload(self, comment: str, clinic: str = "山田歯科医院") -> str:
        return json.dumps({
            "clinic_name": clinic,
            "person_name": "田中太郎",
            "sample_title": "事例",
            "comment": comment,
        }, ensure_ascii=False)

    def test_scrub_reduction_logs_info_with_context(self):
        """scrub で短くなったら INFO ログ（文字数 + context）が出る。"""
        comment = "山田歯科医院の" + "あ" * 200
        with self.assertLogs("jissen_comment", level="INFO") as log_ctx:
            data = comment_generator._parse_extraction(
                self._payload(comment), context="001-01-0.pdf",
            )
        joined = "\n".join(log_ctx.output)
        self.assertIn("固有名詞スクラブ", joined)
        self.assertIn("001-01-0.pdf", joined)
        self.assertNotIn("山田歯科医院", data["comment"])

    def test_short_comment_after_scrub_warns_but_returns(self):
        """scrub 後 100 字未満 → WARNING が出るが dict は正常返却（raise しない）。"""
        comment = "山田歯科医院" + "あ" * 50  # scrub 後 50 字
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            data = comment_generator._parse_extraction(
                self._payload(comment), context="item_x",
            )
        joined = "\n".join(log_ctx.output)
        self.assertIn("極端に短い", joined)
        self.assertIn("item_x", joined)
        self.assertEqual(len(data["comment"]), 50)

    def test_normal_length_comment_no_warning(self):
        """200 字以上（固有名詞なし）は警告なし。"""
        comment = "あ" * 250
        logger = logging.getLogger("jissen_comment")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[assignment]
        logger.addHandler(handler)
        try:
            data = comment_generator._parse_extraction(self._payload(comment))
        finally:
            logger.removeHandler(handler)
        warnings = [r for r in records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, [])
        self.assertEqual(len(data["comment"]), 250)

    def test_empty_after_scrub_no_short_warning(self):
        """scrub 後 0 字は「短い」警告の対象外（呼び出し側の空判定に委ねる）。"""
        comment = "山田歯科医院"  # scrub で全消し → 0 字
        logger = logging.getLogger("jissen_comment")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[assignment]
        logger.addHandler(handler)
        try:
            data = comment_generator._parse_extraction(self._payload(comment))
        finally:
            logger.removeHandler(handler)
        short_warnings = [
            r for r in records
            if r.levelno >= logging.WARNING and "極端に短い" in r.getMessage()
        ]
        self.assertEqual(short_warnings, [])
        self.assertEqual(data["comment"], "")

    @patch("src.comment_generator._create_client")
    def test_short_comment_marked_failed_in_batch_results(
        self, mock_create_client,
    ):
        """scrub 後 100 字未満のコメントは出荷せず failed_ids に入れる（WP5-B）。

        旧契約（warning-only で出荷）の反転。本番で 2〜26 文字のコメント 20 件が
        「成功」として出荷され、再生成されなかった。failed_ids に入れれば
        results に載らず、Step 4 の通常モード再生成（件数上限つき）に回る。
        """
        payload = self._payload("山田歯科医院" + "あ" * 60)

        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.results.return_value = iter(
            [_batch_entry("file-abc", payload)]
        )

        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            results, failed_ids = get_batch_results("batch_xx")

        self.assertEqual(failed_ids, ["file-abc"])
        self.assertEqual(results, {})
        joined = "\n".join(log_ctx.output)
        self.assertIn("Batch結果のコメントが空または規定より極端に短い: file-abc (60文字)", joined)



# 本番のファイル名の形（タイトルに “…” を含む）。
_QUOTED_FILENAME = "212-05-0【B3】実践事例_案内1枚で“〇〇”を伝える…_医院.pdf"
_DOUBLE_QUOTE_CHARS = ('"', "＂", "“", "”", "〝", "〞", "〟")


class TestNeutralizeDoubleQuotes(unittest.TestCase):
    """二重引用符の無害化（WP5-A、構造化出力のフィールドずれの根本対策）。

    AI がタイトルの “…” / "…" を ASCII の " のまま写すと、その " で
    sample_title が終わったことになり、引用語句が comment に入る（本番で
    sample_title='歯を治すだけの歯科から、' / comment='食べる力' 等 20 件）。
    """

    def test_curly_quotes_become_kagikakko(self):
        self.assertEqual(
            _neutralize_double_quotes("歯を治すだけの歯科から、“食べる力”を育てる"),
            "歯を治すだけの歯科から、「食べる力」を育てる",
        )

    def test_paired_ascii_quotes_become_kagikakko(self):
        self.assertEqual(
            _neutralize_double_quotes('案内1枚で"違い"を伝える'),
            "案内1枚で「違い」を伝える",
        )

    def test_fullwidth_and_double_prime_quotes(self):
        self.assertEqual(
            _neutralize_double_quotes("＂朝礼＂と〝笑顔〟と〝挨拶〞"),
            "「朝礼」と「笑顔」と「挨拶」",
        )

    def test_stray_quotes_are_dropped(self):
        self.assertEqual(_neutralize_double_quotes('模型の高さは5"です'), "模型の高さは5です")
        self.assertEqual(_neutralize_double_quotes("＂のみ"), "のみ")
        # 3 個目の " は対にならないので削除
        self.assertEqual(_neutralize_double_quotes('a"b"c"d'), "a「b」cd")
        # 行をまたぐ " は対とみなさない（両方削除）
        self.assertEqual(
            _neutralize_double_quotes('"一行目\n二行目"'), "一行目\n二行目",
        )

    def test_quote_free_text_unchanged(self):
        text = "256-16-0【B3】実践事例_「笑顔」で伝える…_T’s DENTAL.pdf\n本文です。"
        self.assertEqual(_neutralize_double_quotes(text), text)

    def test_user_prompt_has_no_double_quotes(self):
        text = '受付で"違い"を伝える案内を作りました。“食べる力”を育てます。'
        prompt = _build_user_prompt(text, _QUOTED_FILENAME)
        for q in _DOUBLE_QUOTE_CHARS:
            self.assertNotIn(q, prompt)
        self.assertIn("案内1枚で「〇〇」を伝える…_医院.pdf", prompt)
        self.assertIn("受付で「違い」を伝える案内", prompt)
        self.assertIn("「食べる力」を育てます", prompt)

    @patch("src.comment_generator._create_client")
    def test_sync_request_has_no_double_quotes(self, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.return_value = _message(_valid_payload())
        generate_comment_with_metadata('"違い"の本文', pdf_filename=_QUOTED_FILENAME)
        content = mock_client.messages.create.call_args.kwargs["messages"][0]["content"]
        for q in _DOUBLE_QUOTE_CHARS:
            self.assertNotIn(q, content)

    def test_batch_request_has_no_double_quotes(self):
        reqs = create_batch_requests([{
            "custom_id": "file-q", "pdf_text": '"違い"の本文',
            "pdf_file_name": _QUOTED_FILENAME,
        }])
        content = reqs[0]["params"]["messages"][0]["content"]
        for q in _DOUBLE_QUOTE_CHARS:
            self.assertNotIn(q, content)


# 本番で出荷されたフィールドずれの応答（タイトルが引用の直前で切れ、comment が引用語句）。
_SHIFTED_PAYLOAD = json.dumps({
    "clinic_name": "三浦歯科医院",
    "person_name": "白川 蓮",
    "sample_title": "歯を治すだけの歯科から、",
    "comment": "食べる力",
}, ensure_ascii=False)


class TestUsableOutputGate(unittest.TestCase):
    """使えない出力は出荷しない（WP5-B）: 通常モードは再試行、Batch は failed_ids。"""

    def _client(self, mock_create_client, responses) -> MagicMock:
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.side_effect = responses
        return mock_client

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_shifted_payload_is_retried_and_second_used(
        self, mock_sleep, mock_create_client,
    ):
        client = self._client(mock_create_client, [
            _message(_SHIFTED_PAYLOAD), _message(_valid_payload()),
        ])
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            data = generate_comment_with_metadata(
                "本文", pdf_filename=_QUOTED_FILENAME,
            )
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        self.assertEqual(data["sample_title"], "AI活用インプラント新患獲得")
        self.assertEqual(client.messages.create.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)
        self.assertIn(
            "コメントが空または規定より極端に短い: 4文字 (試行1/6)",
            "\n".join(log_ctx.output),
        )

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_short_comment_raises_after_retries(
        self, mock_sleep, mock_create_client,
    ):
        client = self._client(
            mock_create_client, [_message(_SHIFTED_PAYLOAD)] * 3,
        )
        with self.assertRaisesRegex(ValueError, "コメントが空または規定より極端に短い"):
            generate_comment_with_metadata("本文", max_retries=2)
        self.assertEqual(client.messages.create.call_count, 3)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_max_tokens_and_refusal_are_retried(
        self, mock_sleep, mock_create_client,
    ):
        """途中で切れた JSON（max_tokens）・応答拒否（refusal）は解析せず再試行。"""
        truncated = _valid_payload()[:40]
        client = self._client(mock_create_client, [
            _message(truncated, stop_reason="max_tokens"),
            _message("", stop_reason="refusal"),
            _message(_valid_payload()),
        ])
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            data = generate_comment_with_metadata("本文")
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        self.assertEqual(client.messages.create.call_count, 3)
        joined = "\n".join(log_ctx.output)
        self.assertIn("stop_reason=max_tokens", joined)
        self.assertIn("stop_reason=refusal", joined)
        self.assertNotIn("JSONパース", joined)

    @patch("src.comment_generator._create_client")
    @patch("src.comment_generator.time.sleep")
    def test_unusable_stop_reason_raises_after_retries(
        self, mock_sleep, mock_create_client,
    ):
        client = self._client(
            mock_create_client,
            [_message(_valid_payload()[:40], stop_reason="max_tokens")] * 2,
        )
        with self.assertRaisesRegex(ValueError, "stop_reason=max_tokens"):
            generate_comment_with_metadata("本文", max_retries=1)
        self.assertEqual(client.messages.create.call_count, 2)

    @patch("src.comment_generator._create_client")
    def test_batch_unusable_results_go_to_failed_ids(self, mock_create_client):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.batches.results.return_value = iter([
            _batch_entry("file-ok", _valid_payload()),
            _batch_entry("file-maxtok", _valid_payload()[:40], "max_tokens"),
            _batch_entry("file-refusal", "", "refusal"),
            _batch_entry("file-shifted", _SHIFTED_PAYLOAD),
        ])
        with self.assertLogs("jissen_comment", level="WARNING") as log_ctx:
            results, failed_ids = get_batch_results("batch_xx")
        self.assertEqual(list(results), ["file-ok"])
        self.assertEqual(results["file-ok"]["comment"], _GOOD_COMMENT)
        self.assertEqual(
            failed_ids, ["file-maxtok", "file-refusal", "file-shifted"],
        )
        joined = "\n".join(log_ctx.output)
        self.assertIn("Batch結果が途中で終了（stop_reason=max_tokens）: file-maxtok", joined)
        self.assertIn("Batch結果が途中で終了（stop_reason=refusal）: file-refusal", joined)
        self.assertIn("極端に短い: file-shifted (4文字)", joined)


class TestDocumentMode(unittest.TestCase):
    """文字を読み取れない PDF は PDF ごと document ブロックで送る（WP5-D）。"""

    _SCAN_NAME = "256-17-0【B3】実践事例_スキャン提出.pdf"

    def test_text_pdf_stays_text_mode(self):
        self.assertIsNone(document_base64_for("あ" * 50, b"%PDF-1.7"))

    def test_short_text_returns_single_line_base64(self):
        pdf = b"%PDF-1.7\n" + bytes(range(256)) * 4
        # 前後の空白は数えない（49 文字）
        b64 = document_base64_for("\n  " + "あ" * 49 + "  \n", pdf)
        self.assertIsInstance(b64, str)
        self.assertEqual(base64.b64decode(b64), pdf)
        self.assertNotIn("\n", b64)

    def test_oversized_unreadable_pdf_raises(self):
        with patch.object(comment_generator, "_MAX_PDF_DOCUMENT_BYTES", 10):
            self.assertIsNotNone(document_base64_for("", b"x" * 10))  # 上限ちょうどは可
            with self.assertRaises(UnreadablePdfError) as ctx:
                document_base64_for("", b"x" * 11)
        self.assertIn("大きすぎます", str(ctx.exception))
        self.assertIsInstance(ctx.exception, ValueError)

    def test_document_cap_fits_api_request_limit(self):
        """base64（4/3 倍）にしても API の 1 リクエスト 32MB 上限に収まる。"""
        b64_bytes = comment_generator._MAX_PDF_DOCUMENT_BYTES * 4 // 3
        self.assertLess(b64_bytes + 1024 * 1024, 32 * 1024 * 1024)

    def test_build_user_content_text_mode_is_plain_prompt(self):
        self.assertEqual(
            _build_user_content("本文テキスト", "a.pdf", None),
            _build_user_prompt("本文テキスト", "a.pdf"),
        )

    def test_build_user_content_document_mode_shape(self):
        content = _build_user_content("", self._SCAN_NAME, "JVBERi0xLjc=")
        self.assertIsInstance(content, list)
        self.assertEqual(len(content), 2)
        # document が先、citations なし（構造化出力と併用すると 400）
        self.assertEqual(content[0], {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": "JVBERi0xLjc=",
            },
        })
        self.assertEqual(content[1]["type"], "text")
        text = content[1]["text"]
        self.assertIn("添付 PDF の各ページ（画像）を読んで", text)
        self.assertIn(self._SCAN_NAME, text)

    @patch("src.comment_generator._create_client")
    def test_sync_request_sends_document_with_structured_output(
        self, mock_create_client,
    ):
        mock_client = MagicMock()
        mock_create_client.return_value = mock_client
        mock_client.messages.create.return_value = _message(_valid_payload())
        data = generate_comment_with_metadata(
            "", pdf_filename=self._SCAN_NAME, pdf_base64="JVBERi0xLjc=",
        )
        self.assertEqual(data["comment"], _GOOD_COMMENT)
        kwargs = mock_client.messages.create.call_args.kwargs
        content = kwargs["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "document")
        self.assertEqual(content[0]["source"]["data"], "JVBERi0xLjc=")
        self.assertNotIn("citations", content[0])
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")

    def test_batch_requests_send_document_only_for_scan_items(self):
        reqs = create_batch_requests([
            # 旧 batch_prep.json の形（pdf_base64 キーなし）もそのまま組み立てられる
            {"custom_id": "file-text", "pdf_text": "本文", "pdf_file_name": "a.pdf"},
            {"custom_id": "file-scan", "pdf_text": "", "pdf_file_name": self._SCAN_NAME,
             "pdf_base64": "JVBERi0xLjc="},
        ])
        self.assertIsInstance(reqs[0]["params"]["messages"][0]["content"], str)
        params = reqs[1]["params"]
        content = list(params["messages"])[0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0]["type"], "document")
        self.assertNotIn("citations", content[0])
        self.assertEqual(params["output_config"]["format"]["type"], "json_schema")

    def test_estimate_request_bytes_counts_base64(self):
        item = {"custom_id": "c", "pdf_text": "", "pdf_file_name": "a.pdf"}
        scan = dict(item, pdf_base64="A" * 4000)
        self.assertEqual(
            estimate_request_bytes(scan) - estimate_request_bytes(item), 4000,
        )


class TestDocumentBlockThroughRealSdk(unittest.TestCase):
    """本物の SDK で document ブロック + 構造化出力のリクエストを送る（通信なし）。

    HTTP は ``httpx.MockTransport`` で横取りし、外部には一切送らない。SDK が
    この組み合わせを受け付け、期待どおりの JSON ボディ（通常モード /
    Batch）を組み立てることを確認する。
    """

    _B64 = base64.standard_b64encode(b"%PDF-1.7\n%scan\n").decode("ascii")

    def _client(self, handler) -> anthropic.Anthropic:
        return anthropic.Anthropic(
            api_key="sk-ant-test-dummy",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    @patch("src.comment_generator.time.sleep")
    def test_messages_create_body(self, mock_sleep):
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(
                200, json=_message(_valid_payload()).model_dump(mode="json"),
            )

        with patch.object(
            comment_generator, "_create_client",
            return_value=self._client(handler),
        ):
            data = generate_comment_with_metadata(
                "", pdf_filename=_QUOTED_FILENAME, max_retries=0,
                pdf_base64=self._B64,
            )

        self.assertEqual(data["comment"], _GOOD_COMMENT)
        self.assertEqual([r.url.path for r in sent], ["/v1/messages"])
        body = json.loads(sent[0].content)
        content = body["messages"][0]["content"]
        self.assertEqual(content[0], {
            "type": "document",
            "source": {
                "type": "base64", "media_type": "application/pdf",
                "data": self._B64,
            },
        })
        self.assertEqual(content[1]["type"], "text")
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")

    @patch("src.comment_generator.time.sleep")
    def test_batches_create_body(self, mock_sleep):
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={
                "id": "msgbatch_test", "type": "message_batch",
                "processing_status": "in_progress",
                "request_counts": {
                    "processing": 1, "succeeded": 0, "errored": 0,
                    "canceled": 0, "expired": 0,
                },
                "created_at": "2026-12-22T00:00:00Z",
                "expires_at": "2026-12-23T00:00:00Z",
                "ended_at": None, "archived_at": None,
                "cancel_initiated_at": None, "results_url": None,
            })

        with patch.object(
            comment_generator, "_create_client",
            return_value=self._client(handler),
        ):
            batch_id = submit_batch([{
                "custom_id": "file-scan", "pdf_text": "",
                "pdf_file_name": _QUOTED_FILENAME, "pdf_base64": self._B64,
            }])

        self.assertEqual(batch_id, "msgbatch_test")
        self.assertEqual([r.url.path for r in sent], ["/v1/messages/batches"])
        params = json.loads(sent[0].content)["requests"][0]["params"]
        content = params["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "document")
        self.assertEqual(content[0]["source"]["data"], self._B64)
        self.assertNotIn("citations", content[0])
        self.assertEqual(params["output_config"]["format"]["type"], "json_schema")


if __name__ == "__main__":
    unittest.main()
