"""依存ロック（constraints.txt）の整合性チェックと再生成。CI から使う小道具。

constraints.txt = CI で検証済みの全パッケージの正確なバージョン。requirements.txt 先頭の
``-c constraints.txt`` により、どの ``pip install -r requirements.txt`` もこのロックに従う。

使い方（リポジトリ直下で実行。標準ライブラリのみで動く）:
  python -m scripts.constraints_lock check  # 入っているパッケージとロックが完全一致か（CI「ロック整合性チェック」）
  python -m scripts.constraints_lock clear  # 先頭のコメント（ヘッダー）だけ残してピンを外す（CI deps-refresh）
  python -m scripts.constraints_lock write  # 入っているパッケージを名前順でロックに書き出す（CI deps-refresh）

パッケージ名は PEP 503 で正規化して比べる（大文字小文字と ``_`` ``-`` ``.`` の違いは同じ名前）。
pip / setuptools / wheel はランナーの Python に最初から入っているインストーラなのでロック対象外。
"""

from __future__ import annotations

import argparse
import importlib.metadata
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

LOCK_PATH = Path(__file__).resolve().parent.parent / "constraints.txt"

# ランナー（setup-python）の Python に同梱のインストーラ類。入っていてもピンが無くてもよい。
IGNORED = frozenset({"pip", "setuptools", "wheel", "distribute"})


def normalize(name: str) -> str:
    """PEP 503 の名前正規化（例: ``PyYAML`` → ``pyyaml``、``pdfminer.six`` → ``pdfminer-six``）。"""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pins(lines: Iterable[str]) -> dict[str, str]:
    """``名前==バージョン`` 行を ``{正規化名: バージョン}`` にする。コメント行・空行は読み飛ばす。

    完全固定でない行（範囲指定など）や同じパッケージの重複はロックとして不正なので ValueError。
    """
    pins: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, version = line.partition("==")
        if not sep or not name.strip() or not version.strip():
            raise ValueError(f"ロックには `名前==バージョン` の行だけを書きます: {line!r}")
        key = normalize(name.strip())
        if key in pins:
            raise ValueError(f"同じパッケージのピンが 2 回あります: {key}")
        pins[key] = version.strip()
    return pins


def installed_versions() -> dict[str, str]:
    """この Python に入っている全パッケージ（``pip freeze`` と同じメタデータ）を ``{正規化名: バージョン}`` で。

    同じ名前が複数の場所にあるときは、import で実際に使われる先頭（sys.path 順）を採る。
    """
    found: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.name
        if name:
            found.setdefault(normalize(name), dist.version)
    return found


def compare(locked: Mapping[str, str], installed: Mapping[str, str]) -> list[str]:
    """ロックと実際の差分を説明文のリストで返す（空なら完全一致）。インストーラ類は比べない。"""
    problems: list[str] = []
    for name in sorted(installed.keys() - locked.keys() - IGNORED):
        problems.append(f"ロックに無いパッケージが入っています: {name}=={installed[name]}")
    for name in sorted((installed.keys() & locked.keys()) - IGNORED):
        if installed[name] != locked[name]:
            problems.append(
                f"ロックと違うバージョンが入っています: {name}（ロック {locked[name]} / 実際 {installed[name]}）"
            )
    for name in sorted(locked.keys() - installed.keys() - IGNORED):
        problems.append(f"どの依存からも使われていない古いピンがあります: {name}=={locked[name]}")
    return problems


def header(text: str) -> str:
    """ロック先頭のコメント部分（最初のピン行の手前まで）。"""
    lines: list[str] = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def render(head: str, pins: Mapping[str, str]) -> str:
    """ヘッダー + 空行 + 名前順のピン行（constraints.txt の正規形）。"""
    parts = [head] if head else []
    if pins:
        parts.append("\n".join(f"{name}=={pins[name]}" for name in sorted(pins)))
    return "\n\n".join(parts) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="依存ロック constraints.txt の整合性チェック / 再生成")
    parser.add_argument("command", choices=["check", "clear", "write"])
    args = parser.parse_args(argv)

    text = LOCK_PATH.read_text(encoding="utf-8")
    if args.command == "clear":
        LOCK_PATH.write_text(render(header(text), {}), encoding="utf-8")
        print("constraints.txt のピンを外しました（ヘッダーのみ）")
        return 0

    installed = {name: ver for name, ver in installed_versions().items() if name not in IGNORED}
    if args.command == "write":
        LOCK_PATH.write_text(render(header(text), installed), encoding="utf-8")
        print(f"constraints.txt に {len(installed)} パッケージのピンを書き出しました")
        return 0

    problems = compare(parse_pins(text.splitlines()), installed)
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        print(
            "constraints.txt と実際に入ったパッケージが一致しません。ロックを更新するときは"
            " CI ワークフローを手動実行し、成果物 constraints-candidate を使ってください"
            "（README「セットアップ」参照）。"
        )
        return 1
    print(f"ロック整合性 OK: {len(installed)} パッケージすべて constraints.txt と一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
