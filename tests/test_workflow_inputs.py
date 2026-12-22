"""generate_comments.yml: 自由入力のワークフロー入力をスクリプトに直接埋め込まない。

``${{ inputs.target_folder }}`` 等を ``run:`` スクリプト本文に展開すると、引用符や
``$(...)`` を含む入力でスクリプトが壊れたり、入力がコマンドとして実行されたり
する。自由入力は ``env:`` 経由（IN_*）で渡し、スクリプトでは環境変数として参照する。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "generate_comments.yml"

_FREE_TEXT_INPUTS = {
    "target_folder": "IN_TARGET_FOLDER",
    "profile": "IN_PROFILE",
    "batch_id": "IN_BATCH_ID",
}


class TestWorkflowFreeTextInputs(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.steps = [
            step
            for job in cls.workflow["jobs"].values()
            for step in job.get("steps", [])
        ]

    def test_free_text_inputs_are_declared(self):
        # PyYAML は ``on:`` キーを真偽値 True として読む
        inputs = self.workflow[True]["workflow_dispatch"]["inputs"]
        for name in _FREE_TEXT_INPUTS:
            self.assertEqual(inputs[name]["type"], "string")

    def test_no_run_script_expands_free_text_inputs(self):
        for step in self.steps:
            script = step.get("run", "")
            for name in _FREE_TEXT_INPUTS:
                with self.subTest(step=step.get("name"), input=name):
                    self.assertIsNone(
                        re.search(r"\$\{\{\s*inputs\." + name + r"\s*\}\}", script),
                    )

    def test_run_step_receives_free_text_inputs_via_env(self):
        step = next(s for s in self.steps if s.get("name") == "Run comment generation")
        env = step["env"]
        for name, var in _FREE_TEXT_INPUTS.items():
            with self.subTest(input=name):
                self.assertEqual(env[var], "${{ inputs.%s }}" % name)
        script = step["run"]
        self.assertIn('"--target-folder=$IN_TARGET_FOLDER"', script)
        self.assertIn('"--profile=$IN_PROFILE"', script)
        self.assertIn('"--batch-id=$IN_BATCH_ID"', script)
        self.assertIn('"${STEP_ARGS[@]}" "${POLL_ARGS[@]}"', script)

    def test_composition_checks_are_kept(self):
        script = next(
            s for s in self.steps if s.get("name") == "Run comment generation"
        )["run"]
        self.assertIn("は Batch モード (batch_mode=true) でのみ使えます", script)
        self.assertIn("step=results を使うときは batch_id 必須", script)

    def test_no_expression_in_script_comments(self):
        """``${{ }}`` はコメント内でも評価される（空の式はワークフローを壊す）。"""
        for step in self.steps:
            for line in step.get("run", "").splitlines():
                if line.strip().startswith("#"):
                    self.assertNotIn("${{", line)


if __name__ == "__main__":
    unittest.main()
