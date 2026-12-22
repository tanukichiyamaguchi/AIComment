"""依存ロック（constraints.txt）と GitHub Actions 設定のファイル内容テスト。

実行環境に何が入っているかには依存しない（リポジトリ内のファイルだけを見る）。
実際に入ったパッケージとロックの一致は CI の「ロック整合性チェック」
（``python -m scripts.constraints_lock check``）が確認する。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from scripts.constraints_lock import compare, header, parse_pins, render

ROOT = Path(__file__).resolve().parent.parent
LOCK_TEXT = (ROOT / "constraints.txt").read_text(encoding="utf-8")
WORKFLOW_PATHS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# Node 24 で動く最初のメジャー（それ未満は Node 20 で、実行のたびに非推奨警告が出る）。
# 新しいアクションを使うときは、そのタグの action.yml の runs.using が node24 か確認して追加する。
NODE24_MIN_MAJOR = {
    "actions/checkout": 5,
    "actions/setup-python": 6,
    "actions/upload-artifact": 6,
    "google-github-actions/auth": 3,
}


def _logical_lines(path: Path) -> list[str]:
    """requirements 形式のファイルから、コメントと空行を除いた行。"""
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _requirements(path: Path) -> list[Requirement]:
    """``-r`` / ``-c`` などのオプション行を除いた要求（許容範囲）。"""
    return [Requirement(line) for line in _logical_lines(path) if not line.startswith("-")]


def _workflow_steps() -> list[tuple[str, dict]]:
    """全ワークフローの (ファイル名, step) の一覧。"""
    steps = []
    for path in WORKFLOW_PATHS:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in workflow["jobs"].values():
            steps.extend((path.name, step) for step in job.get("steps", []))
    return steps


class TestRequirementsUseLock(unittest.TestCase):
    """どのインストール経路も constraints.txt に従う（-c は requirements ファイル基準の相対パス）。"""

    def test_requirements_first_line_is_constraints(self):
        self.assertEqual(_logical_lines(ROOT / "requirements.txt")[0], "-c constraints.txt")

    def test_dev_requirements_pull_in_requirements(self):
        # requirements-dev.txt だけを入れても、-r 先の -c constraints.txt が効く
        self.assertIn("-r requirements.txt", _logical_lines(ROOT / "requirements-dev.txt"))


class TestLockContent(unittest.TestCase):
    """constraints.txt の中身。"""

    def test_lock_is_exact_pins_in_canonical_form(self):
        # parse_pins は == 以外の行と重複ピンを ValueError にする
        pins = parse_pins(LOCK_TEXT.splitlines())
        self.assertTrue(pins)
        self.assertTrue(header(LOCK_TEXT), "先頭に説明コメント（ヘッダー）があること")
        # 名前正規化・名前順 = deps-refresh の write が書く形（更新時の差分が最小になる）
        self.assertEqual(LOCK_TEXT, render(header(LOCK_TEXT), pins))

    def test_every_requirement_pinned_once_within_range(self):
        pins = parse_pins(LOCK_TEXT.splitlines())
        for req_file in ("requirements.txt", "requirements-dev.txt"):
            for req in _requirements(ROOT / req_file):
                name = canonicalize_name(req.name)
                with self.subTest(file=req_file, requirement=str(req)):
                    self.assertIn(name, pins, f"{name} が constraints.txt でピンされていない")
                    self.assertTrue(
                        req.specifier.contains(Version(pins[name]), prereleases=True),
                        f"ロックの {name}=={pins[name]} が {req_file} の範囲 {req} を満たさない",
                    )

    def test_anthropic_locked_below_1_0(self):
        # SDK 1.x は messages.create() から temperature を削除した（1.x 移行は別フェーズ）
        pins = parse_pins(LOCK_TEXT.splitlines())
        self.assertLess(Version(pins["anthropic"]), Version("1.0"))


class TestWorkflows(unittest.TestCase):
    """.github/workflows/*.yml の Python とアクションのバージョン。"""

    def test_all_workflows_use_same_python_version(self):
        versions = set()
        for workflow, step in _workflow_steps():
            if step.get("uses", "").startswith("actions/setup-python@"):
                with self.subTest(workflow=workflow):
                    self.assertIn("python-version", step.get("with") or {})
                    versions.add(step["with"]["python-version"])
        self.assertEqual(len(versions), 1, f"python-version がワークフロー間で揃っていない: {versions}")

    def test_actions_are_node24_majors(self):
        used = [(workflow, step["uses"]) for workflow, step in _workflow_steps() if "uses" in step]
        self.assertTrue(used)
        for workflow, uses in used:
            action, _, ref = uses.partition("@")
            with self.subTest(workflow=workflow, uses=uses):
                self.assertIn(action, NODE24_MIN_MAJOR, "未確認のアクション（node24 版か確認して表に追加する）")
                major = re.fullmatch(r"v(\d+)(?:\.\d+)*", ref)
                self.assertIsNotNone(major, f"メジャー版タグ（vN）で指定する: {uses}")
                self.assertGreaterEqual(int(major.group(1)), NODE24_MIN_MAJOR[action])


class TestConstraintsLockCheck(unittest.TestCase):
    """CI「ロック整合性チェック」と deps-refresh が使う scripts/constraints_lock の判定。"""

    LOCK = {"anthropic": "0.125.0", "pdfminer-six": "20260107", "pyyaml": "6.0.3"}

    def test_exact_match_has_no_problems(self):
        self.assertEqual(compare(self.LOCK, dict(self.LOCK)), [])

    def test_name_spelling_differences_are_the_same_package(self):
        installed = parse_pins(["PyYAML==6.0.3", "pdfminer.six==20260107", "Anthropic==0.125.0"])
        self.assertEqual(compare(self.LOCK, installed), [])

    def test_installer_tools_are_ignored(self):
        installed = {**self.LOCK, "pip": "25.3", "setuptools": "79.0.1", "wheel": "0.45.1"}
        self.assertEqual(compare(self.LOCK, installed), [])
        self.assertEqual(compare({**self.LOCK, "setuptools": "80.0.0"}, self.LOCK), [])

    def test_unpinned_package_is_reported(self):
        problems = compare(self.LOCK, {**self.LOCK, "httpx": "0.29.0"})
        self.assertEqual(len(problems), 1)
        self.assertIn("httpx==0.29.0", problems[0])

    def test_version_drift_is_reported(self):
        problems = compare(self.LOCK, {**self.LOCK, "anthropic": "0.126.0"})
        self.assertEqual(len(problems), 1)
        self.assertIn("0.125.0", problems[0])
        self.assertIn("0.126.0", problems[0])

    def test_stale_pin_is_reported(self):
        installed = {name: ver for name, ver in self.LOCK.items() if name != "pyyaml"}
        problems = compare(self.LOCK, installed)
        self.assertEqual(len(problems), 1)
        self.assertIn("pyyaml==6.0.3", problems[0])

    def test_lock_rejects_ranges_and_duplicates(self):
        with self.assertRaises(ValueError):
            parse_pins(["anthropic>=0.40.0,<1.0"])
        with self.assertRaises(ValueError):
            parse_pins(["PyYAML==6.0.3", "pyyaml==6.0.3"])

    def test_clear_then_write_round_trips(self):
        # deps-refresh: clear（ヘッダーのみ）→ 最新版インストール → write（ヘッダー + ピン）
        cleared = render(header(LOCK_TEXT), {})
        self.assertEqual(parse_pins(cleared.splitlines()), {})
        self.assertEqual(header(cleared), header(LOCK_TEXT))
        self.assertEqual(render(header(cleared), parse_pins(LOCK_TEXT.splitlines())), LOCK_TEXT)


if __name__ == "__main__":
    unittest.main()
