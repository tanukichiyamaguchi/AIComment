"""テスト共通フィクスチャ。

プロセス内キャッシュ（実運用では 1 ラン = 1 プロセスで安全）はテストプロセス
では全テストが共有してしまうため、テストごとに必ずリセットする。autouse
フィクスチャは unittest.TestCase ベースのテストにも適用される。
"""

from __future__ import annotations

import pytest

from src import config, drive_client, sheets_client


@pytest.fixture(autouse=True)
def _reset_module_caches():
    """モジュールレベルのキャッシュをテストごとにクリアする。

    Sheets 書き込み throttle の記録（直近 60 秒の write 時刻）も消す。残すと
    別テストの書き込みが積み上がり、throttle が実際に sleep してしまう。
    """
    sheets_client._reset_ensured_sheets_cache()
    sheets_client.reset_service_cache()
    sheets_client.reset_master_records_cache()
    sheets_client._SHEETS_WRITE_TIMES.clear()
    drive_client.reset_folder_caches()
    drive_client.reset_service_cache()
    yield
    sheets_client._reset_ensured_sheets_cache()
    sheets_client.reset_service_cache()
    sheets_client.reset_master_records_cache()
    sheets_client._SHEETS_WRITE_TIMES.clear()
    drive_client.reset_folder_caches()
    drive_client.reset_service_cache()


@pytest.fixture(autouse=True)
def _dummy_anthropic_api_key(monkeypatch):
    """``run()`` 冒頭の API キー確認を通すためのダミー値（実 API は呼ばない）。

    CI・開発環境には ``ANTHROPIC_API_KEY`` が無いため、未設定のままだと
    ``run()`` を呼ぶ既存テストが入口の確認で止まる。未設定時の挙動を確かめる
    テストは個別に空文字へ差し替える。
    """
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "sk-ant-test-dummy")


@pytest.fixture(autouse=True)
def _isolate_github_actions_env(monkeypatch):
    """CI（GitHub Actions）上でも、テストが本物のアノテーション・実行サマリーに
    書き込まないようにする（必要なテストは個別に環境変数を設定する）。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
