"""ai_review.py のヘルパー関数（リトライ・PR コメント取得・ファイル全文取得・メタデータ抽出・モデル解決）のテスト。"""

import base64
import datetime
import html
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
from contextlib import ExitStack
from unittest import mock

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import ai_review  # noqa: E402
from ai_review import (  # noqa: E402
    _extract_details_blocks,
    _generate_with_opencode,
    _is_opencode_model_id,
    _is_review_output_valid,
    _opencode_variant,
    build_system_instruction,
    resolve_model,
    strip_review_metadata,
)


MODEL_CONFIG = {
    "flash-lite": {
        "name": "gemini-3.5-flash-lite",
        "aliases": [
            "gemini-3.5-flash-lite",
            "gemini-flash-lite-latest",
            "gemini-flash-lite",
        ],
        "input_cost_per_1m": 0.30,
        "output_cost_per_1m": 2.50,
        "max_diff_chars": 2000000,
    },
    "flash": {
        "name": "gemini-3.8-flash",
        "aliases": ["gemini-3.8-flash", "gemini-flash-latest", "gemini-flash"],
        "input_cost_per_1m": 0.75,
        "output_cost_per_1m": 3.75,
        "max_diff_chars": 2000000,
        "provider": "gemini",
        "thinking_level": "MEDIUM",
    },
    "gemma": {
        "name": "gemma-4-31b-it",
        "aliases": ["gemma-latest", "gemma"],
        "input_cost_per_1m": 0.0,
        "output_cost_per_1m": 0.0,
        "max_diff_chars": 500000,
    },
}


def test_build_system_instruction_includes_cutoff_rule():
    """学習カットオフ起因の誤断定を防ぐため、「要確認」化・断定禁止ルールが含まれる。"""
    instruction = build_system_instruction()
    assert "知識カットオフ" in instruction
    assert "断定しない" in instruction
    assert "要確認" in instruction
    # 極性を固定して検証する: カットオフ起因の指摘は「クリティカルとして扱わない」旨が
    # 明記されていなければならない（「扱う」へ逆転した場合に検知できるよう否定語で断言）
    assert "として扱わないでください" in instruction


def test_build_system_instruction_markers_used_by_flow():
    """レビューの流れで参照される 【✅ APPROVE】/【🔴 CHANGES_REQUESTED】 判定と出力フォーマットが維持されている。"""
    instruction = build_system_instruction()
    assert "【✅ APPROVE】" in instruction
    assert "【🔴 CHANGES_REQUESTED】" in instruction
    assert "**判定**" in instruction
    assert "**要約**" in instruction


def test_build_system_instruction_does_not_assert_and_does_not_miss_repo_evidence():
    """「断定禁止」がリポジトリ内で確認できる根拠の評価まで無効化しない。

    知識カットオフに影響されない根拠（差分内の import 不整合、他ワークフロー
    での同一 Action の利用実績など実リポジトリ由来の事実）は、通常のレビュー
    根拠として扱える旨が明記されていること（過剰な要確認化による偽陰性を防ぐ）。
    """
    instruction = build_system_instruction()
    assert "リポジトリ" in instruction
    assert "差分" in instruction
    # 例外節の極性も固定する: リポジトリ内の根拠は「通常のレビュー根拠として扱い」
    # 評価する旨でなければならない（「扱わない」へ逆転した場合に検知できる）
    assert "通常のレビュー根拠として扱い" in instruction


def test_extract_details_nested_is_not_truncated():
    """入れ子の <details> を含む本文から、実行情報ブロックのみを正しく除去する。"""
    html = (
        "### 🤖 AI コードレビュー\n\n"
        "<details><summary>懸念点の詳細</summary>\n"
        "<details><summary>さらに深い説明</summary>ネスト内容</details>\n"
        "外側内容</details>\n\n"
        "<details open><summary>⚡ 今回の実行情報</summary>\n"
        "- **モデル**: `gemini-3.8-flash`\n"
        "</details>\n\n<!-- ai-pr-reviewer-comment -->"
    )
    kept, blocks = _extract_details_blocks(html, "実行情報")
    # 入れ子の details は保持され、実行情報ブロックのみ抽出される
    assert "懸念点の詳細" in kept
    assert "さらに深い説明" in kept
    assert "今回の実行情報" in "".join(blocks)
    assert "実行情報" not in kept


def test_strip_review_metadata_separates_exec_info():
    review = (
        "<details open><summary>⚡ 今回の実行情報</summary>\n"
        "- **モデル**: `gemini-3.8-flash`\n"
        "</details>\n\n"
        "### 🤖 AI コードレビュー\n\n"
        "本文です。\n\n<!-- ai-pr-reviewer-comment -->"
    )
    body, exec_info = strip_review_metadata(review)
    assert "本文です。" in body
    assert "実行情報" in exec_info
    assert "ai-pr-reviewer-comment" not in body
    assert "AI コードレビュー" not in body


def test_strip_review_metadata_removes_previous_exec_info():
    review = (
        "<details><summary>📝 前回の実行情報</summary>\n古い情報</details>\n\n"
        "<details open><summary>⚡ 今回の実行情報</summary>\n今回情報</details>\n\n"
        "### 🤖 AI コードレビュー\n\n本文\n<!-- ai-pr-reviewer-comment -->"
    )
    body, exec_info = strip_review_metadata(review)
    assert "前回の実行情報" not in body
    assert "今回情報" in exec_info
    assert "本文" in body


def test_strip_review_metadata_prefers_current_over_quoted():
    """AI が古い実行情報を引用して複数ブロックを出した場合、「今回」を優先する。"""
    review = (
        "<details open><summary>⚡ 実行情報</summary>\n最初の引用ブロック</details>\n\n"
        "<details open><summary>⚡ 今回の実行情報</summary>\n今回情報</details>\n\n"
        "### 🤖 AI コードレビュー\n\n本文\n<!-- ai-pr-reviewer-comment -->"
    )
    body, exec_info = strip_review_metadata(review)
    assert "今回情報" in exec_info
    assert "最初の引用ブロック" not in exec_info
    # 今回以外の実行情報ブロックは本文からも除去される（重複防止）
    assert "最初の引用ブロック" not in body


def test_strip_review_metadata_excludes_prefixed_blocks():
    """「📝」を含むブロックは exec_info に採用しない。"""
    review = (
        "<details open><summary>📝 前回の実行情報</summary>\n古い</details>\n\n"
        "<details open><summary>⚡ 今回の実行情報</summary>\n今回</details>\n\n"
        "本文\n<!-- ai-pr-reviewer-comment -->"
    )
    _, exec_info = strip_review_metadata(review)
    assert "今回" in exec_info
    assert "古い" not in exec_info


def test_strip_review_metadata_empty():
    assert strip_review_metadata("") == ("", "")


def test_resolve_model_by_key():
    # 設定キー入力は正規名へ解決される（エイリアスではない）
    info, name = resolve_model("flash-lite", MODEL_CONFIG)
    assert name == "gemini-3.5-flash-lite"
    assert info["input_cost_per_1m"] == 0.30


def test_resolve_model_by_self_alias_returns_canonical():
    # "gemini-flash-lite" は flash-lite のエイリアス → 正式名へ正規化される
    # （API v1 はエイリアスを解決しないため、エイリアスを API へ渡さない）
    info, name = resolve_model("gemini-flash-lite", MODEL_CONFIG)
    assert name == "gemini-3.5-flash-lite"
    assert info["input_cost_per_1m"] == 0.30


def test_resolve_model_exact_alias_does_not_become_unknown():
    # "gemini-flash" は flash の厳密エイリアス → 未知にならず正式名へ正規化
    info, name = resolve_model("gemini-flash", MODEL_CONFIG)
    assert info["input_cost_per_1m"] == 0.75
    assert name == "gemini-3.8-flash"


def test_resolve_model_by_alias():
    info, name = resolve_model("gemini-flash-lite-latest", MODEL_CONFIG)
    # エイリアス指定: 正式名へ正規化、価格は flash-lite 相当
    assert name == "gemini-3.5-flash-lite"
    assert info["input_cost_per_1m"] == 0.30


def test_resolve_model_by_name():
    info, name = resolve_model("gemini-3.8-flash", MODEL_CONFIG)
    assert name == "gemini-3.8-flash"


def test_resolve_model_unknown_keyword_fallback():
    # "gemini-flash-latest-xyz" は flash のエイリアスを一意に含むため flash 相当
    info, name = resolve_model("gemini-flash-latest-xyz", MODEL_CONFIG)
    assert info["input_cost_per_1m"] == 0.75  # flash 相当
    assert name == "gemini-flash-latest-xyz"
    # 部分一致でも provider / thinking_level は一致エントリから引き継がれる
    assert info["provider"] == "gemini"
    assert info["thinking_level"] == "MEDIUM"


def test_resolve_model_partial_match_preserves_openrouter_provider():
    """実 models.json の部分一致でも provider / reasoning_effort が保持される。"""
    config = _prod_model_config()
    info, name = resolve_model("openrouter/free-xyz", config)
    assert name == "openrouter/free-xyz"
    assert info.get("provider") == "openrouter"
    assert info.get("reasoning_effort") == "high"


def test_resolve_model_ambiguous_input_is_unknown():
    # "gemini" のように複数モデルに曖昧にマッチする入力は意図しない推測を
    # 避けるため未知（コスト不明）として扱う
    info, name = resolve_model("gemini", MODEL_CONFIG)
    assert info["input_cost_per_1m"] is None
    assert info["output_cost_per_1m"] is None
    assert name == "gemini"


def test_resolve_model_unknown_cost_is_none():
    info, name = resolve_model("some-unknown-model", MODEL_CONFIG)
    # 未知モデルはコスト不明(None)とし、高コストを安価と誤認しない
    assert info["input_cost_per_1m"] is None
    assert info["output_cost_per_1m"] is None
    assert info["max_diff_chars"] == 500000
    assert name == "some-unknown-model"


def test_models_json_valid():
    """models.json が正しい構造であることを確認。"""
    path = os.path.join(os.path.dirname(__file__), "..", "models.json")
    with open(path) as f:
        config = json.load(f)
    for key, info in config.items():
        assert "name" in info
        assert "input_cost_per_1m" in info
        assert "output_cost_per_1m" in info
        assert "max_diff_chars" in info
        assert isinstance(info.get("aliases", []), list)


def test_models_json_uses_explicit_gemini_model_ids():
    """models.json の Gemini モデルは API v1 で解決可能な明示的 GA ID を使う。

    google-genai 3.x では Gemini Developer API の既定が v1 になり、``-latest``
    系エイリアスは 404 を返す。このテストは各エントリの ``name`` フィールド
    そのものを検証する（エイリアスは対象外）。既定の flash-lite / flash と
    helium / hydrogen の ``name`` が明示 ID であり、provider=gemini の全エントリの
    ``name`` が ``-latest`` / ``-preview`` を含まないことを確認する。
    """
    path = os.path.join(os.path.dirname(__file__), "..", "models.json")
    with open(path) as f:
        config = json.load(f)
    assert config["flash"]["name"] == "gemini-3.8-flash"
    assert config["flash-lite"]["name"] == "gemini-3.5-flash-lite"
    assert config["helium"]["name"] == "gemini-helium"
    assert config["hydrogen"]["name"] == "gemini-4-hydrogen"
    for key, info in config.items():
        if info.get("provider") != "gemini":
            continue
        name = info["name"]
        assert not name.endswith("-latest"), f"{key}: {name} must not be a -latest alias"
        assert "-preview" not in name, f"{key}: {name} must not be a preview model"


def test_resolve_model_hydrogen_alias():
    """実 models.json で hydrogen を解決すると正式名と thinking_level が返る。"""
    path = os.path.join(os.path.dirname(__file__), "..", "models.json")
    with open(path) as f:
        config = json.load(f)
    info, name = resolve_model("hydrogen", config)
    assert name == "gemini-4-hydrogen"
    assert info["thinking_level"] == "HIGH"
    # "gemini-hydrogen" エイリアスも同じ正式名へ正規化される
    assert resolve_model("gemini-hydrogen", config)[1] == "gemini-4-hydrogen"


def test_resolve_model_helium_alias():
    """実 models.json で helium を解決すると正式名と thinking_level が返る。"""
    config = _prod_model_config()
    info, name = resolve_model("helium", config)
    assert name == "gemini-helium"
    assert info["thinking_level"] == "HIGH"
    # 旧来の略記エイリアスも公式 ID へ正規化され、provider 設定を保持する
    for alias in ("gemini-helium", "gemini-4-helium"):
        alias_info, alias_name = resolve_model(alias, config)
        assert alias_name == "gemini-helium"
        assert alias_info["provider"] == "gemini"
        assert alias_info["thinking_level"] == "HIGH"


def _prod_model_config():
    path = os.path.join(os.path.dirname(__file__), "..", "models.json")
    with open(path) as f:
        return json.load(f)


def test_default_model_key_is_helium():
    """既定は Gemini チェーンの先頭（Helium）。DeepSeek はその後（gemini-3.8-flash の次）。"""
    assert ai_review.DEFAULT_MODEL_KEY == "helium"
    assert ai_review.OPENCODE_FALLBACK_MODEL_KEYS == (
        "opencode-go-deepseek-flash",
        "opencode-deepseek-free",
    )
    config = _prod_model_config()
    assert [resolve_model(k, config)[1] for k in ai_review.OPENCODE_FALLBACK_MODEL_KEYS] == [
        "opencode-go/deepseek-v4.1-flash",
        "opencode/deepseek-v4.1-flash-free",
    ]


def test_workflow_default_model_matches_python_constant():
    """workflow と Python で既定モデル・Gemini 連鎖順が二重管理されていないことを担保する。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "workflows", "ai-pr-reviewer.yml")
    with open(path, encoding="utf-8") as f:
        workflow_text = f.read()
        workflow = yaml.safe_load(workflow_text)
    key = ai_review.DEFAULT_MODEL_KEY
    workflow_on = workflow.get("on", workflow.get(True))
    model_input = workflow_on["workflow_dispatch"]["inputs"]["model"]
    assert model_input["default"] == key
    assert f"inputs.model || '{key}'" in workflow_text
    options = model_input["options"]
    chain = ai_review.GEMINI_FALLBACK_CHAIN
    assert chain[0] == key
    positions = []
    for model_key in chain:
        assert model_key in options
        positions.append(options.index(model_key))
    assert positions == sorted(positions)


# 旧モデル ID は workflow に残さない（deny-list の第1要素で接頭辞も検出できる）。
# 変更履歴は PR 本文に書く。
DEPRECATED_MODEL_IDS = ("gemini-3.1-flash-lite",)


def test_workflow_timeout_and_python_budget_share_one_variable():
    """ジョブ制限と Python 側予算が同じ repo variable から導出される。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "workflows", "ai-pr-reviewer.yml")
    with open(path, encoding="utf-8") as f:
        workflow = f.read()
    assert "timeout-minutes: ${{ fromJSON(vars.REVIEW_TIMEOUT_MINUTES || '15') }}" in workflow
    assert "REVIEW_TIMEOUT_MINUTES: ${{ vars.REVIEW_TIMEOUT_MINUTES || '15' }}" in workflow
    expected = float(os.environ.get("REVIEW_TIMEOUT_MINUTES", "15") or 15) * 60
    assert ai_review.JOB_TIMEOUT_SECONDS == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 120.0),
        ("", 120.0),
        ("  ", 120.0),
        ("90", 90.0),
        ("0", 0.001),
        ("-5", 0.001),
        ("0.0001", 0.001),
    ],
)
def test_parse_gemini_timeout_enforces_minimum(raw, expected):
    """GEMINI_TIMEOUT は未設定なら既定値、0 以下や 1ms 未満は下限へ丸める。"""
    parsed = ai_review._parse_gemini_timeout(raw)
    assert parsed == expected
    assert int(parsed * 1000) >= 1
    assert ai_review.GEMINI_TIMEOUT == ai_review._parse_gemini_timeout(
        os.environ.get("GEMINI_TIMEOUT")
    )


def test_workflow_verifies_cli_install():
    """固定バージョン／チェックサムを指定した導入結果を検証する。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "workflows", "ai-pr-reviewer.yml")
    with open(path, encoding="utf-8") as f:
        workflow = f.read()
    assert "OPENCODE_CLI_SHA256: ${{ vars.OPENCODE_CLI_SHA256 }}" in workflow
    assert '"$installed" != "$OPENCODE_CLI_VERSION"' in workflow
    assert "sha256sum -c -" in workflow
    assert "OpenCode CLI is not installed; skipping verification" in workflow
    assert "OPENCODE_CLI_VERSION: ${{ vars.OPENCODE_CLI_VERSION }}" in workflow
    assert "Smoke test OpenCode CLI" in workflow
    assert 'help_out=$("$bin" run --help) || {' in workflow
    assert "OpenCode CLI --help failed; removing binary for fallback." in workflow
    assert 'grep -Fq -- "$flag" <<<"$help_out"' in workflow
    assert "for flag in --agent --model --file --standalone --archived; do" in workflow
    assert 'rm -rf "$HOME/.opencode/bin"  # 検証失敗バイナリは実行もキャッシュもしない' in workflow
    assert '|| reject "OpenCode CLI --version failed"' in workflow
    assert "set -o pipefail" in workflow
    assert "Verify OpenCode config schema" in workflow
    assert "'\"effect\": \"deny\"'" in workflow
    assert "OpenCode CLI did not accept the tool-deny config" in workflow
    assert "sha256sum -c -; then" in workflow
    assert "opencode-${{ env.OPENCODE_CLI_VERSION }}-${{ env.OPENCODE_CLI_SHA256 }}" in workflow
    assert 'if [ ! -x "$bin" ]; then' in workflow


def test_workflow_cleans_up_leftover_opencode_processes():
    """レビュー前後の cleanup は github-hosted のみで SIGTERM→待機→SIGKILL を実行する。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "workflows", "ai-pr-reviewer.yml")
    with open(path, encoding="utf-8") as f:
        workflow = yaml.safe_load(f)
    steps = next(
        job["steps"]
        for job in workflow["jobs"].values()
        if any(step.get("name") == "Run AI Review" for step in job.get("steps", []))
    )
    names = [step.get("name") for step in steps]
    run_idx = names.index("Run AI Review")
    before_idx = names.index("Clean up setup OpenCode processes")
    after_idx = names.index("Clean up leftover OpenCode processes")
    assert before_idx < run_idx < after_idx
    for idx in (before_idx, after_idx):
        step = steps[idx]
        assert "always()" in step["if"]
        assert "runner.environment == 'github-hosted'" in step["if"]
        assert step["continue-on-error"] is True
        run = step["run"]
        assert "if pkill -x opencode; then" in run
        assert run.index("if pkill -x opencode; then") < run.index("sleep 1") < run.index(
            "pkill -9 -x opencode || true"
        )


def test_manual_opencode_action_uses_latest():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "workflows", "opencode.yml")
    with open(path, encoding="utf-8") as f:
        workflow = f.read()
    assert "anomalyco/opencode/github@latest" in workflow


def test_workflows_have_no_stale_model_ids():
    workflows_dir = os.path.join(os.path.dirname(__file__), "..", "..", "workflows")
    for name in sorted(os.listdir(workflows_dir)):
        if not name.endswith((".yml", ".yaml")):
            continue
        with open(os.path.join(workflows_dir, name), encoding="utf-8") as f:
            text = f.read()
        for stale in DEPRECATED_MODEL_IDS:
            assert stale not in text, f"{name} still contains stale model ID: {stale}"


def test_gemini_model_chain_default_order():
    chain = ai_review._gemini_model_chain("helium", _prod_model_config())
    assert [name for _, _, name in chain] == [
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]
    assert [info["thinking_level"] for _, info, _ in chain] == [
        "HIGH",
        "HIGH",
        "HIGH",
        "MEDIUM",
    ]


def test_gemini_model_chain_starts_at_selected_model():
    config = _prod_model_config()
    assert [name for _, _, name in ai_review._gemini_model_chain("hydrogen", config)] == [
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]
    assert [name for _, _, name in ai_review._gemini_model_chain("flash-lite", config)] == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]
    assert [name for _, _, name in ai_review._gemini_model_chain("flash", config)] == [
        "gemini-3.8-flash",
    ]


@pytest.mark.parametrize("model_key", ["helium", "gemini-helium", "gemini-4-helium"])
def test_gemini_model_chain_resolves_helium_aliases(model_key):
    chain = ai_review._gemini_model_chain(model_key, _prod_model_config())
    assert [name for _, _, name in chain] == [
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]


def test_gemini_model_chain_resolves_hydrogen_alias():
    chain = ai_review._gemini_model_chain("gemini-4-hydrogen", _prod_model_config())
    assert [name for _, _, name in chain] == [
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]


def test_gemini_model_chain_non_chain_models_are_alone():
    config = _prod_model_config()
    for key in ("gemma", "openrouter/free"):
        assert len(ai_review._gemini_model_chain(key, config)) == 1


class _FakeResponse:
    def __init__(self, text="ok"):
        self.text = text


class _CodeError(Exception):
    """HTTP ステータスコード（e.code）を持つ例外のフェイク。"""

    def __init__(self, code):
        super().__init__("some message")
        self.code = code


def _fake_client(*exceptions):
    """指定した順に例外を送出し、その後 _FakeResponse を返す fake client。"""
    return mock.Mock(
        models=mock.Mock(
            generate_content=mock.Mock(side_effect=[*exceptions, _FakeResponse()])
        )
    )


def test_generate_with_model_chain_falls_back(monkeypatch):
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            if model == "gemini-4-hydrogen":
                raise Exception("429 RESOURCE_EXHAUSTED")
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [
        ("hydrogen", {"name": "gemini-4-hydrogen", "thinking_level": "HIGH"}, "gemini-4-hydrogen"),
        ("flash-lite", {"name": "gemini-3.5-flash-lite", "thinking_level": "HIGH"}, "gemini-3.5-flash-lite"),
    ]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1"], "prompt", "system", None
    )
    assert calls == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
    assert resp is not None
    assert name == "gemini-3.5-flash-lite"
    assert info["name"] == "gemini-3.5-flash-lite"
    assert thinking is not None
    assert exc is None
    assert resp._retry_count == 1


def test_generate_with_model_chain_rotates_keys(monkeypatch):
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            if len(calls) == 1:
                raise Exception("401 invalid key")
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [("hydrogen", {"name": "gemini-4-hydrogen", "thinking_level": "HIGH"}, "gemini-4-hydrogen")]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1", "k2"], "prompt", "system", None
    )
    assert calls == ["gemini-4-hydrogen", "gemini-4-hydrogen"]
    assert name == "gemini-4-hydrogen"
    assert exc is None
    assert resp._retry_count == 1


def test_gemini_model_chain_unknown_is_alone():
    """未知モデルは連鎖を持たず単独で返る。"""
    chain = ai_review._gemini_model_chain("some-unknown-model", _prod_model_config())
    assert len(chain) == 1
    assert chain[0][2] == "some-unknown-model"


def test_generate_with_model_chain_returns_last_exc(monkeypatch):
    """全滅したら最後の例外を返し、結果系はすべて None になる。"""

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            raise Exception("404 NOT_FOUND")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [("hydrogen", {"name": "gemini-4-hydrogen", "thinking_level": "HIGH"}, "gemini-4-hydrogen")]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1"], "prompt", "system", None
    )
    assert resp is None
    assert name is None
    assert info is None
    assert thinking is None
    assert exc is not None
    assert "404" in str(exc)


@pytest.mark.parametrize("mode", ["raises_on_text", "partial_text"])
def test_generate_with_model_chain_treats_max_tokens_as_failure(monkeypatch, mode):
    """Gemini の MAX_TOKENS（本文空・途中本文の双方）は失敗とし次モデルへ進む。"""
    class TokenLimitedResponse:
        candidates = [types.SimpleNamespace(finish_reason="FinishReason.MAX_TOKENS")]

        @property
        def text(self):
            if mode == "raises_on_text":
                raise ValueError("MAX_TOKENS")
            return "**判定**: 【✅ APPROVE】途中"

    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            if model == "gemini-4-hydrogen":
                return TokenLimitedResponse()
            return _FakeResponse("gemini-3.5-flash-lite の完全な本文")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [
        ("hydrogen", {"name": "gemini-4-hydrogen", "thinking_level": "HIGH"}, "gemini-4-hydrogen"),
        ("flash-lite", {"name": "gemini-3.5-flash-lite", "thinking_level": "HIGH"}, "gemini-3.5-flash-lite"),
    ]
    resp, name, _info, _thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1", "k2"], "prompt", "system", None
    )
    assert exc is None
    assert name == "gemini-3.5-flash-lite"
    assert resp.text == "gemini-3.5-flash-lite の完全な本文"
    # MAX_TOKENS は同一モデルの別キーでは改善しないため、hydrogen を 2 回呼ばない。
    assert calls == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]


def test_generate_with_model_chain_all_max_tokens_returns_failure(monkeypatch):
    """全 Gemini モデルが MAX_TOKENS なら response=None と理由付き例外を返す。"""
    class TokenLimitedResponse:
        candidates = [types.SimpleNamespace(finish_reason="MAX_TOKENS")]
        text = "**判定**: 【✅ APPROVE】途中まで"

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            return TokenLimitedResponse()

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [
        ("hydrogen", {"name": "gemini-4-hydrogen"}, "gemini-4-hydrogen"),
        ("flash", {"name": "gemini-3.8-flash"}, "gemini-3.8-flash"),
    ]
    resp, name, _info, _thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1"], "prompt", "system", None
    )
    assert resp is None and name is None
    assert isinstance(exc, RuntimeError)
    assert "finish_reason: MAX_TOKENS" in str(exc)


def test_generate_with_model_chain_preserves_text_error_reason(monkeypatch):
    """Gemini で text 読み取り例外の原因を last_exc のメッセージと __cause__ に残す。"""
    class EmptyResponse:
        candidates = [types.SimpleNamespace(finish_reason="STOP")]

        @property
        def text(self):
            raise ValueError("blocked empty response")

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            return EmptyResponse()

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    chain = [("hydrogen", {"name": "gemini-4-hydrogen"}, "gemini-4-hydrogen")]
    resp, _name, _info, _thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1", "k2"], "prompt", "system", None
    )
    assert resp is None
    assert "finish_reason: STOP" in str(exc)
    assert "blocked empty response" in str(exc)
    assert isinstance(exc.__cause__, ValueError)
    assert "blocked empty response" in str(exc.__cause__)


def test_generate_with_model_chain_sets_http_timeout(monkeypatch):
    """GEMINI_TIMEOUT の上書きが HTTP タイムアウトと境界判定の両方に使われる。"""
    seen_http_options = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            seen_http_options.append(http_options)
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 90.0)
    # reserve 50 + timeout 90 = 140 ちょうどなので試行が許可される
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _start: 140.0)
    chain = [("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium")]
    resp, name, _info, _thinking, exc = ai_review._generate_with_model_chain(
        chain,
        ["k1"],
        "prompt",
        "system",
        None,
        start_time=datetime.datetime.now(),
        reserve_seconds=50.0,
    )
    assert resp is not None
    assert name == "gemini-helium"
    assert exc is None
    assert len(seen_http_options) == 1
    assert seen_http_options[0] is not None
    assert seen_http_options[0].timeout == 90000


def test_generate_with_model_chain_http_timeout_has_positive_minimum(monkeypatch):
    """環境変数の下限丸め後も HTTP タイムアウトが 1ms 以上になる。"""
    seen_http_options = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            seen_http_options.append(http_options)
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", ai_review._parse_gemini_timeout("-5"))
    chain = [("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium")]
    resp, _name, _info, _thinking, exc = ai_review._generate_with_model_chain(
        chain, ["k1"], "prompt", "system", None
    )
    assert resp is not None
    assert exc is None
    assert len(seen_http_options) == 1
    assert seen_http_options[0] is not None
    assert seen_http_options[0].timeout >= 1


@pytest.mark.parametrize(
    ("left", "expected_calls"),
    [(110.0, ["gemini-helium"]), (109.9, [])],
)
def test_generate_with_model_chain_budget_boundary(monkeypatch, left, expected_calls):
    """予備＋タイムアウトちょうどは許可し、わずかでも下回れば打ち切る。"""
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _start: left)
    chain = [("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium")]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain,
        ["k1"],
        "prompt",
        "system",
        None,
        start_time=datetime.datetime.now(),
        reserve_seconds=50.0,
    )
    assert calls == expected_calls
    if expected_calls:
        assert resp is not None
        assert name == "gemini-helium"
        assert info is not None
        assert thinking is not None
        assert exc is None
    else:
        assert resp is None
        assert name is None
        assert info is None
        assert thinking is None
        assert isinstance(exc, ai_review.GeminiChainBudgetExceeded)


def test_generate_with_model_chain_skips_attempt_without_budget(monkeypatch):
    """残時間が予備＋1 試行分に満たない場合は API を呼ばず連鎖を打ち切る。"""
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            return _FakeResponse("ok")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _start: 100.0)
    chain = [("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium")]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain,
        ["k1"],
        "prompt",
        "system",
        None,
        start_time=datetime.datetime.now(),
        reserve_seconds=50.0,
    )
    assert calls == []
    assert resp is None
    assert name is None
    assert info is None
    assert thinking is None
    assert isinstance(exc, ai_review.GeminiChainBudgetExceeded)
    assert exc.last_error is None


def test_generate_with_model_chain_stops_mid_chain_when_budget_drops(monkeypatch):
    """1 回目の失敗後に予算が尽きたら残りのキーを試さず予算例外を返す。"""
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            raise Exception("429 RESOURCE_EXHAUSTED")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", mock.Mock(side_effect=[200.0, 100.0]))
    chain = [("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium")]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain,
        ["k1", "k2"],
        "prompt",
        "system",
        None,
        start_time=datetime.datetime.now(),
        reserve_seconds=50.0,
    )
    assert calls == ["gemini-helium"]
    assert resp is None
    assert name is None
    assert info is None
    assert thinking is None
    assert isinstance(exc, ai_review.GeminiChainBudgetExceeded)
    assert isinstance(exc.last_error, Exception)
    assert "429" in str(exc)


def test_generate_with_model_chain_stops_before_next_model_when_budget_drops(monkeypatch):
    """1 モデル目の失敗後に予算が尽きたら次のモデルへ移らず打ち切る。"""
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            raise Exception("429 RESOURCE_EXHAUSTED")

    class FakeClient:
        def __init__(self, api_key, http_options=None):
            self.models = FakeModels()

    monkeypatch.setattr(ai_review.genai, "Client", FakeClient)
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", mock.Mock(side_effect=[200.0, 100.0]))
    chain = [
        ("helium", {"name": "gemini-helium", "thinking_level": "HIGH"}, "gemini-helium"),
        ("hydrogen", {"name": "gemini-4-hydrogen", "thinking_level": "HIGH"}, "gemini-4-hydrogen"),
    ]
    resp, name, info, thinking, exc = ai_review._generate_with_model_chain(
        chain,
        ["k1"],
        "prompt",
        "system",
        None,
        start_time=datetime.datetime.now(),
        reserve_seconds=50.0,
    )
    assert calls == ["gemini-helium"]
    assert resp is None
    assert name is None
    assert info is None
    assert thinking is None
    assert isinstance(exc, ai_review.GeminiChainBudgetExceeded)
    assert isinstance(exc.last_error, Exception)
    assert "429" in str(exc)


def test_generate_with_retry_succeeds_first_try():
    client = _fake_client()
    resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    assert client.models.generate_content.call_count == 1


def test_generate_with_retry_retries_429():
    client = _fake_client(Exception("429 Too Many Requests"))
    with mock.patch("ai_review.time.sleep") as mock_sleep, mock.patch(
        "ai_review.random.uniform", return_value=0.5
    ):
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    # 1 回目の失敗で 30s + ジッター 0.5s → 2 回目で成功
    assert client.models.generate_content.call_count == 2
    mock_sleep.assert_called_once_with(30.5)


def test_generate_with_retry_429_exponential_backoff_and_jitter():
    client = _fake_client(
        Exception("429 Too Many Requests"),
        Exception("429 Too Many Requests"),
        Exception("429 Too Many Requests"),
    )
    with mock.patch("ai_review.time.sleep") as mock_sleep, mock.patch(
        "ai_review.random.uniform", return_value=1.0
    ):
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    assert client.models.generate_content.call_count == 4
    # 30s → 60s → 120s（各 + ジッター 1.0s）
    assert mock_sleep.call_args_list == [
        mock.call(31.0),
        mock.call(61.0),
        mock.call(121.0),
    ]


def test_generate_with_retry_retries_5xx():
    client = _fake_client(Exception("503 Service Unavailable"))
    with mock.patch("ai_review.time.sleep") as mock_sleep:
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    assert client.models.generate_content.call_count == 2
    mock_sleep.assert_called_once_with(5)


def test_generate_with_retry_5xx_exponential_backoff():
    client = _fake_client(
        Exception("502 Bad Gateway"),
        Exception("503 Service Unavailable"),
    )
    with mock.patch("ai_review.time.sleep") as mock_sleep:
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    assert client.models.generate_content.call_count == 3
    # 5s → 10s
    assert mock_sleep.call_args_list == [mock.call(5), mock.call(10)]


def test_generate_with_retry_raises_on_non_retryable():
    client = _fake_client(Exception("400 Bad Request"))
    with mock.patch("ai_review.time.sleep") as mock_sleep:
        with pytest.raises(Exception, match="400 Bad Request"):
            ai_review._generate_with_retry(client, "model", "prompt", None)
    assert client.models.generate_content.call_count == 1
    mock_sleep.assert_not_called()


def test_generate_with_retry_raises_after_max_retries():
    client = mock.Mock(
        models=mock.Mock(
            generate_content=mock.Mock(
                side_effect=Exception("503 Service Unavailable")
            )
        )
    )
    with mock.patch("ai_review.time.sleep"):
        with pytest.raises(Exception, match="503 Service Unavailable"):
            ai_review._generate_with_retry(client, "model", "prompt", None)
    # 初回 + 5 回リトライの計 6 試行で打ち切る
    assert client.models.generate_content.call_count == ai_review.MAX_ATTEMPTS


def test_is_retryable_api_error_by_code():
    """HTTP ステータスコード（e.code）でリトライ可否を判定する。"""
    assert ai_review._is_retryable_api_error(_CodeError(429)) == (True, 429)
    assert ai_review._is_retryable_api_error(_CodeError(500)) == (True, 500)
    assert ai_review._is_retryable_api_error(_CodeError(503)) == (True, 503)
    assert ai_review._is_retryable_api_error(_CodeError(400)) == (False, None)


def test_generate_with_retry_429_backoff_capped():
    """429 バックオフは上限（120 秒）で cap される。"""
    client = _fake_client(
        Exception("429 Too Many Requests"),
        Exception("429 Too Many Requests"),
        Exception("429 Too Many Requests"),
        Exception("429 Too Many Requests"),
    )
    with mock.patch("ai_review.time.sleep") as mock_sleep, mock.patch(
        "ai_review.random.uniform", return_value=0.0
    ):
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    # 30 → 60 → 120（cap）→ 120（cap）→ 成功
    assert mock_sleep.call_args_list == [
        mock.call(30.0),
        mock.call(60.0),
        mock.call(120.0),
        mock.call(120.0),
    ]


def test_generate_with_retry_uses_error_code():
    """e.code 属性を持つ例外はコードで判定してリトライする。"""
    client = _fake_client(_CodeError(429))
    with mock.patch("ai_review.time.sleep") as mock_sleep, mock.patch(
        "ai_review.random.uniform", return_value=0.0
    ):
        resp = ai_review._generate_with_retry(client, "model", "prompt", None)
    assert resp.text == "ok"
    assert client.models.generate_content.call_count == 2
    mock_sleep.assert_called_once_with(30)


def test_is_retryable_api_error_message_fallback():
    """code 属性を持たない例外はメッセージ文字列で判定する（フォールバック）。"""
    assert ai_review._is_retryable_api_error(Exception("429 Too Many Requests")) == (
        True,
        429,
    )
    assert ai_review._is_retryable_api_error(Exception("503 Service Unavailable")) == (
        True,
        503,
    )
    # 本文に "500" を含む非リトライエラーはフォールバックでも誤判定しない
    assert ai_review._is_retryable_api_error(
        Exception("quota 5000 exceeded")
    ) == (False, None)


def test_is_retryable_api_error_non_retryable():
    assert ai_review._is_retryable_api_error(Exception("400 Bad Request")) == (
        False,
        None,
    )
    assert ai_review._is_retryable_api_error(ValueError("boom")) == (False, None)


def test_fetch_pr_metadata_returns_title_and_body():
    payload = json.dumps({"title": "feat: 新機能", "body": "概要です"})
    with mock.patch(
        "ai_review.subprocess.check_output", return_value=payload.encode()
    ) as mock_run:
        result = ai_review._fetch_pr_metadata("owner/repo", "42")
    mock_run.assert_called_once_with(
        [
            "gh",
            "pr",
            "view",
            "42",
            "--repo",
            "owner/repo",
            "--json",
            "title,body",
        ]
    )
    assert "タイトル: feat: 新機能" in result
    assert "概要です" in result


def test_fetch_pr_metadata_empty_on_error():
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=Exception("gh error")
    ):
        assert ai_review._fetch_pr_metadata("owner/repo", "42") == ""


def _comment_api_responses(issue_comments, inline_comments=None, reviews=None):
    """_fetch_pr_comments 用の API レスポンスモック。

    3 つのエンドポイント（issues comments / pulls comments / pulls reviews）を
    呼び出し順に返す。コマンドは ["gh", "api", "--paginate", "URL"] なので
    URL は cmd[3]。
    """
    inline_comments = inline_comments or []
    reviews = reviews or []

    def fake_run(cmd, **kwargs):
        url = cmd[3]
        if "issues/" in url:
            return json.dumps(issue_comments).encode()
        if "pulls/" in url and "/comments" in url:
            return json.dumps(inline_comments).encode()
        if "pulls/" in url and "/reviews" in url:
            return json.dumps(reviews).encode()
        raise Exception(f"unexpected url: {url}")

    return fake_run


def test_fetch_pr_comments_skips_bot_marker():
    payload = json.dumps(
        [
            {"user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->既存レビュー"},
            {"user": {"login": "alice"}, "body": "修正しました"},
            {"user": {"login": "bob"}, "body": "   "},
        ]
    )
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_comment_api_responses(
            issue_comments=json.loads(payload)
        )
    ) as mock_run:
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "bot" not in result
    assert "既存レビュー" not in result
    assert "alice" in result
    assert "修正しました" in result
    # bot のマーカーコメントは更新対象として返す
    assert existing is not None
    assert existing["user"]["login"] == "bot"
    # ページネーションで全コメントを取得する
    assert "--paginate" in mock_run.call_args_list[0][0][0]


def test_fetch_pr_comments_returns_existing_comment():
    """bot のマーカーコメントを existing_comment として返す。"""
    issue_comments = [
        {"id": 1, "user": {"login": "alice"}, "body": "確認します"},
        {"id": 2, "user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->前回レビュー"},
    ]
    with mock.patch(
        "ai_review.subprocess.check_output",
        side_effect=_comment_api_responses(issue_comments=issue_comments),
    ):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "確認します" in result
    assert "前回レビュー" not in result
    assert existing == {"id": 2, "user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->前回レビュー"}


def test_fetch_pr_comments_ignores_failure_marker():
    """失敗レビューは正常レビューの更新対象にも previous_review にも入れない。"""
    issue_comments = [
        {
            "id": 3,
            "user": {"login": "bot"},
            "body": (
                "<!-- ai-review-failure-comment -->\n"
                "<!-- ai-pr-reviewer-comment -->失敗レビュー本文"
            ),
        },
        {
            "id": 2,
            "user": {"login": "bot"},
            "body": "<!-- ai-pr-reviewer-comment -->正常レビュー本文",
        },
    ]
    with mock.patch(
        "ai_review.subprocess.check_output",
        side_effect=_comment_api_responses(issue_comments=issue_comments),
    ):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert existing["id"] == 2
    assert failure["id"] == 3
    assert "失敗レビュー本文" not in result


def test_fetch_pr_comments_includes_inline_and_reviews():
    """インラインコードレビューコメントとレビュー本体も取得する。"""
    issue_comments = [
        {"id": 1, "user": {"login": "alice"}, "body": "トップレベルコメント"},
        {"id": 2, "user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->既存レビュー"},
    ]
    inline_comments = [
        {"user": {"login": "bob"}, "body": "ここが問題", "path": "src/app.py", "line": 42},
        {"user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->既存"},
    ]
    reviews = [
        {"user": {"login": "carol"}, "body": "レビューサマリ", "state": "APPROVED"},
        {"user": {"login": "bot"}, "body": "<!-- ai-pr-reviewer-comment -->既存レビュー"},
    ]
    with mock.patch(
        "ai_review.subprocess.check_output",
        side_effect=_comment_api_responses(
            issue_comments=issue_comments,
            inline_comments=inline_comments,
            reviews=reviews,
        ),
    ):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "トップレベルコメント" in result
    assert "bob" in result
    assert "src/app.py:42" in result
    assert "ここが問題" in result
    assert "carol" in result
    assert "APPROVED" in result
    assert "レビューサマリ" in result
    # bot のマーカーコメントは既存として返す（ユーザーコメントには含めない）
    assert existing is not None
    assert existing["id"] == 2
    assert "既存" not in result
    assert "既存レビュー" not in result


def test_fetch_pr_comments_inline_line_fallback():
    """インラインコメントの line が None の場合、original_line にフォールバックする。"""
    issue_comments = []
    inline_comments = [
        {"user": {"login": "bob"}, "body": "コメント", "path": "src/app.py", "line": None, "original_line": 10},
        {"user": {"login": "carol"}, "body": "パスなしコメント", "path": "", "line": None},
    ]
    reviews = []
    with mock.patch(
        "ai_review.subprocess.check_output",
        side_effect=_comment_api_responses(
            issue_comments=issue_comments,
            inline_comments=inline_comments,
            reviews=reviews,
        ),
    ):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "src/app.py:10" in result
    assert "インライン" in result
    assert existing is None


def test_fetch_pr_comments_empty_on_error():
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=Exception("gh error")
    ):
        assert ai_review._fetch_pr_comments("owner/repo", "42") == ("", None, None)


def test_fetch_pr_comments_partial_failure_still_returns_issue_comments():
    """インライン/レビュー取得が失敗しても、Issue コメントは返す。"""
    issue_comments = [{"user": {"login": "alice"}, "body": "トップレベル"}]
    call_count = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps(issue_comments).encode()
        raise Exception("inline fetch failed")

    with mock.patch("ai_review.subprocess.check_output", side_effect=fake_run):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "トップレベル" in result
    assert existing is None
    # 部分失敗の注記が含まれる
    assert "インラインコードレビューコメントの取得に失敗" in result
    assert "レビュー本体の取得に失敗" in result


def test_fetch_pr_comments_partial_failure_notes_only_failed_endpoint():
    """インラインのみ失敗した場合、レビュー本体の注記は付かない。"""
    issue_comments = [{"user": {"login": "alice"}, "body": "トップレベル"}]
    reviews = [{"user": {"login": "carol"}, "body": "サマリ", "state": "APPROVED"}]
    call_count = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps(issue_comments).encode()
        if call_count == 2:
            raise Exception("inline fetch failed")
        return json.dumps(reviews).encode()

    with mock.patch("ai_review.subprocess.check_output", side_effect=fake_run):
        result, existing, failure = ai_review._fetch_pr_comments("owner/repo", "42")
    assert "インラインコードレビューコメントの取得に失敗" in result
    assert "レビュー本体の取得に失敗" not in result
    assert "サマリ" in result


def _git_show_responses(contents):
    """_fetch_file_contents 用の git レスポンスモック。

    - fetch: ["git", "fetch", "origin", "refs/pull/42/head:refs/remotes/pull/42/head"]
      → 成功を返す
    - show: ["git", "show", "refs/remotes/pull/42/head:{path}"] → パスに対応する内容
    """

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git" and cmd[1] == "fetch":
            return b""
        spec = cmd[2]
        for path, data in contents.items():
            if spec == f"refs/remotes/pull/42/head:{path}":
                return data.encode()
        raise Exception(f"not found: {spec}")

    return fake_run


def test_failed_publish_keeps_old_failure_comment(tmp_path, monkeypatch):
    """成功レビューの投稿が失敗したら古い失敗レビューは残す。"""
    deleted = mock.Mock()
    monkeypatch.setattr(ai_review, "_delete_failure_comment", deleted)
    def failed_publish(text, repo, pr, existing):
        (tmp_path / "review.md").write_text(text, encoding="utf-8")
        return False

    monkeypatch.setattr(ai_review, "_publish_review", failed_publish)
    _run_main_default_priority(
        tmp_path, monkeypatch, existing_failure={"id": 2, "body": "古い失敗レビュー"}
    )
    deleted.assert_not_called()


def test_delete_failure_comment_uses_delete_api():
    with mock.patch("ai_review.subprocess.check_output") as check_output:
        ai_review._delete_failure_comment("owner/repo", {"id": 7})
    assert check_output.call_args.args[0] == [
        "gh",
        "api",
        "-X",
        "DELETE",
        "repos/owner/repo/issues/comments/7",
    ]


def test_fetch_file_contents_includes_all_within_limit():
    paths = ["a.py", "b.py"]
    contents = {"a.py": "print('a')", "b.py": "print('b')"}

    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ) as mock_run:
        result = ai_review._fetch_file_contents("42", paths, limit=100000)
    assert "### a.py" in result
    assert "print('a')" in result
    assert "### b.py" in result
    assert "print('b')" in result
    assert mock_run.call_count == 3  # fetch 1 + show 2


def test_fetch_file_contents_truncates_when_over_limit():
    paths = ["big.py", "small.py"]
    contents = {"big.py": "x" * 300, "small.py": "y"}

    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ) as mock_run:
        result = ai_review._fetch_file_contents("42", paths, limit=400)
    # big.py (300) + small.py (1) = 301 < 400 なので両方含まれる
    assert "### big.py" in result
    assert "### small.py" in result
    assert "省略" not in result
    assert mock_run.call_count == 3  # fetch 1 + show 2


def test_fetch_file_contents_budget_exceeded_truncates_head():
    paths = ["big.py", "small.py"]
    contents = {"big.py": "x" * 300, "small.py": "y"}

    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ) as mock_run:
        result = ai_review._fetch_file_contents("42", paths, limit=250)
    # 合計超過時: ヘッダは全文保持され、big.py は先頭トランケート、small.py は全文含まれる
    assert "### big.py" in result
    assert "省略: バッファ上限超過" in result
    assert "### small.py" in result
    assert "y" in result
    assert "x" * 300 not in result
    assert mock_run.call_count == 3  # fetch 1 + show 2


def test_fetch_file_contents_greedy_reallocates_to_large_files():
    """小さいファイルの余剰枠が大きいファイルへ再分配される。

    実測（limit=200）: 均等枠のみなら large.py 本文は 70 文字。
    greedy 再分配後は large.py 本文が 130 文字になる（出力全体の 'l' 数は
    small.py パスの 'l' を含めて 133）。閾値 100 で両者を確実に弁別できる。
    """
    paths = ["small.py", "large.py"]
    # small は 10 文字、large は 1000 文字。limit=200 では均等枠は 70 程度。
    contents = {"small.py": "s" * 10, "large.py": "l" * 1000}

    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ):
        result = ai_review._fetch_file_contents("42", paths, limit=200)
    # small.py は全文採用（10 文字）され、余剰が large.py に再分配される
    assert "### small.py" in result
    assert "s" * 10 in result
    assert "### large.py" in result
    # 再分配なし（出力全体の 'l' 数は 73）では通らない閾値で、再分配を実証する
    assert result.count("l") > 100
    assert len(result) <= 200


def test_fetch_file_contents_skips_missing_and_empty(monkeypatch):
    # CI では GITHUB_REPOSITORY が設定され API フォールバックが走るため、
    # このテストでは git のみの挙動に固定する。
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    paths = ["missing.py", "empty.py"]
    contents = {"empty.py": "   "}

    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ) as mock_run:
        result = ai_review._fetch_file_contents("42", paths, limit=1000)
    assert "### missing.py" not in result
    assert "### empty.py" not in result
    assert result == ""
    assert mock_run.call_count == 3  # fetch 1 + show 2


def test_fetch_file_contents_total_stays_within_budget():
    """ファイル数が多くても合計出力はバッファ上限を超えない。"""
    n_files = 50
    paths = [f"file_{i}.py" for i in range(n_files)]
    contents = {f"file_{i}.py": "z" * 1000 for i in range(n_files)}

    limit = 2000
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ):
        result = ai_review._fetch_file_contents("42", paths, limit=limit)
    # 全ファイルのヘッダは保持され、合計は上限以内
    assert "### file_0.py" in result
    assert "### file_49.py" in result
    assert len(result) <= limit


def test_fetch_file_contents_tiny_budget_never_exceeds():
    """本文枠が 0 になる極端なケース（ヘッダだけで上限に近い）でも上限を超えない。"""
    n_files = 10
    paths = [f"dir/very/long/path/file_{i}.py" for i in range(n_files)]
    contents = {f"dir/very/long/path/file_{i}.py": "x" * 500 for i in range(n_files)}

    # ヘッダ（約 30 文字 × 10）で 300 文字。limit=100 では本文枠が 0 になる
    limit = 100
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ):
        result = ai_review._fetch_file_contents("42", paths, limit=limit)
    assert len(result) <= limit


def test_fetch_file_contents_separator_counted_in_budget():
    """join セパレータ（\n\n）もバッファ上限に計上される。

    entries 合計 = (11+116) + (11+117) = 255。limit=256 では旧実装（セパレータ未計上、
    255 <= 256 で高速経路→257 文字返却）なら違反になる境界値。セパレータ計上
    （257 > 256 → トランケート経路）なら上限内に収まる。
    """
    paths = ["a.py", "b.py"]
    contents = {"a.py": "x" * 116, "b.py": "y" * 117}

    limit = 256
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ):
        result = ai_review._fetch_file_contents("42", paths, limit=limit)
    assert len(result) <= limit


def test_fetch_file_contents_fetch_failure_falls_back():
    """fetch 失敗（CalledProcessError）でも警告のみで続行し、show は試みる。"""
    paths = ["a.py"]
    contents = {"a.py": "content a"}
    call_count = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        if cmd[0] == "git" and cmd[1] == "fetch":
            raise subprocess.CalledProcessError(
                128, cmd, stderr=b"fatal: couldn't find remote ref"
            )
        spec = cmd[2]
        for path, data in contents.items():
            if spec == f"refs/remotes/pull/42/head:{path}":
                return data.encode()
        raise Exception(f"not found: {spec}")

    with mock.patch("ai_review.subprocess.check_output", side_effect=fake_run) as mock_run:
        result = ai_review._fetch_file_contents("42", paths, limit=1000)
    assert "### a.py" in result
    assert "content a" in result
    assert mock_run.call_count == 2  # fetch 失敗 1 + show 1


def test_fetch_file_contents_fetch_oserror_does_not_abort():
    """fetch が OSError（git 不在等）でも abort せず show に進む。"""
    paths = ["a.py"]
    contents = {"a.py": "content a"}

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git" and cmd[1] == "fetch":
            raise OSError("git binary not found")
        spec = cmd[2]
        for path, data in contents.items():
            if spec == f"refs/remotes/pull/42/head:{path}":
                return data.encode()
        raise Exception(f"not found: {spec}")

    with mock.patch("ai_review.subprocess.check_output", side_effect=fake_run):
        result = ai_review._fetch_file_contents("42", paths, limit=1000)
    assert "### a.py" in result
    assert "content a" in result


def test_fetch_file_contents_falls_back_to_gh_api(monkeypatch):
    """git が使えない環境では Contents API からファイル全文を取得する。"""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    encoded = base64.b64encode(b"api content").decode()

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            raise OSError("git binary not found")
        if cmd[0] == "gh" and cmd[1] == "api":
            assert "repos/owner/repo/contents/a.py?ref=refs/pull/42/head" in cmd[2]
            return encoded
        raise AssertionError(cmd)

    with mock.patch("ai_review.subprocess.check_output", side_effect=fake_run):
        result = ai_review._fetch_file_contents("42", ["a.py"], limit=1000)
    assert "### a.py" in result
    assert "api content" in result


def test_fetch_file_contents_counts_header_in_budget():
    """ヘッダ行・区切り文字もバッファ上限に計上される。"""
    paths = ["big.py"]
    contents = {"big.py": "x" * 300}

    # 本文 300 + ヘッダ "### big.py\n" (11) = 311 > 250 なのでトランケートされる
    with mock.patch(
        "ai_review.subprocess.check_output", side_effect=_git_show_responses(contents)
    ):
        result = ai_review._fetch_file_contents("42", paths, limit=250)
    assert "省略" in result
    # トランケートされるため、元の 300 文字全部は含まれない（先頭部分は残る）
    assert "x" * 300 not in result
    assert "x" in result
    assert len(result) <= 250


# ---------------------------------------------------------------------------
# Thinking Config & Execution Metadata Tests
# ---------------------------------------------------------------------------


def test_build_thinking_config_defaults_to_none():
    """未設定時は None を返し API のデフォルト挙動に委ねる（HIGH 強制を廃止）。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        config = ai_review._build_thinking_config({})
        assert config is None


def test_build_thinking_config_effort_option():
    """--effort 値（effort 引数）が環境変数・models.json より優先される。"""
    with mock.patch.dict(os.environ, {"GEMINI_THINKING_LEVEL": "LOW"}):
        config = ai_review._build_thinking_config({"thinking_level": "MEDIUM"}, "HIGH")
        assert config is not None
        assert str(config.thinking_level).upper().endswith("HIGH")

    with mock.patch.dict(os.environ, {}, clear=True):
        config = ai_review._build_thinking_config({"thinking_level": "MEDIUM"}, "minimal")
        assert config is not None
        assert str(config.thinking_level).upper().endswith("MINIMAL")

        # OFF 系は無効化（None）
        assert ai_review._build_thinking_config({}, "off") is None

        # "auto" は未指定扱い → models.json の設定へフォールバック
        config_auto = ai_review._build_thinking_config({"thinking_level": "LOW"}, "auto")
        assert config_auto is not None
        assert str(config_auto.thinking_level).upper().endswith("LOW")


def test_parse_comment_option():
    """``--flag value`` を行頭/空白区切りで抽出し、末尾の読点を除去する。"""
    text = "@gemini-cli /quick-review --model gemini-flash-latest --effort high,"
    assert ai_review._parse_comment_option(text, "model") == "gemini-flash-latest"
    assert ai_review._parse_comment_option(text, "effort") == "high"

    # openrouter 名（スラッシュ・コロン）も許容
    assert (
        ai_review._parse_comment_option("--model openrouter/free", "model")
        == "openrouter/free"
    )
    # 前置空白必須（"x--model" は無視）
    assert ai_review._parse_comment_option("x--model foo", "model") is None
    # 未指定は None
    assert ai_review._parse_comment_option("/quick-review", "effort") is None


def test_build_thinking_config_uses_model_info():
    """models.json に thinking_level がある場合はそのレベルが使われる。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        config_high = ai_review._build_thinking_config({"thinking_level": "HIGH"})
        assert config_high is not None
        assert str(config_high.thinking_level).upper().endswith("HIGH")

        config_med = ai_review._build_thinking_config({"thinking_level": "MEDIUM"})
        assert config_med is not None
        assert str(config_med.thinking_level).upper().endswith("MEDIUM")


def test_build_thinking_config_disabled_for_unsupported_models():
    """thinking_level が null または false のモデル（Gemma 等）は None を返す。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        config_none = ai_review._build_thinking_config({"thinking_level": None})
        assert config_none is None

        config_false = ai_review._build_thinking_config({"thinking_level": False})
        assert config_false is None

        config_off = ai_review._build_thinking_config({"thinking_level": "OFF"})
        assert config_off is None


def test_build_thinking_config_env_override():
    """環境変数 GEMINI_THINKING_LEVEL が最優先で適用される。"""
    with mock.patch.dict(os.environ, {"GEMINI_THINKING_LEVEL": "LOW"}):
        config = ai_review._build_thinking_config({"thinking_level": "HIGH"})
        assert config is not None
        assert str(config.thinking_level).upper().endswith("LOW")

    with mock.patch.dict(os.environ, {"GEMINI_THINKING_LEVEL": "OFF"}):
        config = ai_review._build_thinking_config({"thinking_level": "HIGH"})
        assert config is None


def test_get_thinking_level_display():
    """ThinkingConfig から表示用レベル文字列が取得できる。"""
    assert ai_review._get_thinking_level_display(None) is None
    cfg = ai_review._build_thinking_config({"thinking_level": "HIGH"})
    assert ai_review._get_thinking_level_display(cfg) == "HIGH"


def test_models_json_per_model_default_effort():
    """models.json の既定: helium=HIGH / flash=MEDIUM / flash-lite=HIGH / openrouter=high。"""
    cfg = ai_review.load_model_config()
    with mock.patch.dict(os.environ, {}, clear=True):
        helium_cfg = ai_review._build_thinking_config(cfg["helium"])
        assert helium_cfg is not None
        assert str(helium_cfg.thinking_level).upper().endswith("HIGH")

        flash_cfg = ai_review._build_thinking_config(cfg["flash"])
        assert flash_cfg is not None
        assert str(flash_cfg.thinking_level).upper().endswith("MEDIUM")

        lite_cfg = ai_review._build_thinking_config(cfg["flash-lite"])
        assert lite_cfg is not None
        assert str(lite_cfg.thinking_level).upper().endswith("HIGH")

        # --effort はモデル既定より優先
        override = ai_review._build_thinking_config(cfg["flash-lite"], "MINIMAL")
        assert override is not None
        assert str(override.thinking_level).upper().endswith("MINIMAL")

    assert cfg["openrouter-free"].get("reasoning_effort") == "high"


def test_thinking_effort_display():
    """実行情報の思考レベル表示は既定/指定/無効化のいずれも出所付きで常時分かる。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        # models.json 既定（flash=MEDIUM / lite=HIGH）
        assert ai_review._thinking_effort_display({"thinking_level": "MEDIUM"}, None) == "MEDIUM （既定）"
        assert ai_review._thinking_effort_display({"thinking_level": "HIGH"}, None) == "HIGH （既定）"
        # --effort 指定は出所を明示
        assert ai_review._thinking_effort_display({"thinking_level": "MEDIUM"}, "low") == "LOW （--effort 指定）"
        # 設定なしは API 既定扱い
        assert ai_review._thinking_effort_display({}, None) == "未設定（API 既定）"
        # 明示無効化（models.json の null / --effort off）は OFF として表示
        assert ai_review._thinking_effort_display({"thinking_level": None}, None) == "OFF （既定）"
        assert ai_review._thinking_effort_display({}, "off") == "OFF （--effort 指定）"

    # 環境変数由来は「既定」扱い
    with mock.patch.dict(os.environ, {"GEMINI_THINKING_LEVEL": "LOW"}):
        assert ai_review._thinking_effort_display({}, None) == "LOW （既定）"


def test_resolve_effort_display_gemini_path():
    """OpenRouter 未使用時は Gemini 向け解決（models.json 既定 / --effort 指定）を表示。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        assert ai_review._resolve_effort_display(
            used_openrouter=False,
            or_used_effort=None,
            initial_reasoning_effort=None,
            thinking_effort=None,
            model_info={"thinking_level": "HIGH"},
        ) == "HIGH （既定）"
        assert ai_review._resolve_effort_display(
            used_openrouter=False,
            or_used_effort=None,
            initial_reasoning_effort=None,
            thinking_effort="low",
            model_info={"thinking_level": "HIGH"},
        ) == "LOW （--effort 指定）"


def test_resolve_effort_display_openrouter_fallback_divergence():
    """Gemini 全滅→OpenRouter フォールバック成功で reasoning 未送信の回帰。

    model_info に Gemini 用の thinking_level が残っていても Gemini レベルを
    表示せず、実送信どおり「reasoning なし」を出す。
    """
    with mock.patch.dict(os.environ, {}, clear=True):
        assert ai_review._resolve_effort_display(
            used_openrouter=True,
            or_used_effort=None,
            initial_reasoning_effort="high",
            thinking_effort="HIGH",
            model_info={"name": "openrouter/free", "thinking_level": "HIGH"},
        ) == "reasoning なし（モデル既定）"


def test_resolve_effort_display_openrouter_used_effort():
    """実際に送った reasoning.effort を出所付きで表示する。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        # --effort 未指定（models.json 由来）は「既定」
        assert ai_review._resolve_effort_display(
            used_openrouter=True,
            or_used_effort="high",
            initial_reasoning_effort="high",
            thinking_effort=None,
            model_info={"reasoning_effort": "high"},
        ) == "reasoning: high （既定）"
        # --effort 指定が実際に使われた場合のみ --effort 帰属
        assert ai_review._resolve_effort_display(
            used_openrouter=True,
            or_used_effort="high",
            initial_reasoning_effort="high",
            thinking_effort="HIGH",
            model_info={"reasoning_effort": "high"},
        ) == "reasoning: high （--effort 指定）"


def test_resolve_effort_display_openrouter_source_attribution():
    """auto / 不正値が models.json にフォールバックした場合は --effort に帰属しない。"""
    with mock.patch.dict(os.environ, {}, clear=True):
        # --effort auto → models.json の reasoning_effort "high" が実送信された
        assert ai_review._resolve_effort_display(
            used_openrouter=True,
            or_used_effort="high",
            initial_reasoning_effort="high",
            thinking_effort="auto",
            model_info={"reasoning_effort": "high"},
        ) == "reasoning: high （既定）"
        # --effort が OpenRouter 不正値 → models.json の値が実送信された
        assert ai_review._resolve_effort_display(
            used_openrouter=True,
            or_used_effort="high",
            initial_reasoning_effort="high",
            thinking_effort="bogus",
            model_info={"reasoning_effort": "high"},
        ) == "reasoning: high （既定）"


def test_openrouter_reasoning_resolution():
    """--effort > models.json reasoning_effort > 未指定 の解決順。"""
    assert ai_review._openrouter_reasoning("HIGH", {"reasoning_effort": "low"}) == "high"
    assert ai_review._openrouter_reasoning(None, {"reasoning_effort": "high"}) == "high"
    # auto はモデル既定へフォールバック、off は明示的なパラメータなし
    assert ai_review._openrouter_reasoning("auto", {"reasoning_effort": "high"}) == "high"
    assert ai_review._openrouter_reasoning("off", {"reasoning_effort": "high"}) is None
    assert ai_review._openrouter_reasoning(None, {}) is None
    # OpenRouter が受け付けない値は無視
    assert ai_review._openrouter_reasoning("bogus", {}) is None


def test_run_openrouter_pass_retries_without_reasoning():
    """effort 付きで全モデル失敗時は reasoning なしの 2 パス目が走る。"""
    calls: list[tuple[str, str | None]] = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append((model, reasoning_effort))
        if reasoning_effort is not None:
            raise Exception("400 reasoning unsupported")
        return ai_review.OpenRouterResponse(text="ok")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"], "p", "s", ["k"], "high"
        )
    assert resp is not None and resp.text == "ok"
    assert used_model == "a"
    assert used_effort is None  # 1 パス目全滅 → 2 パス目（reasoning なし）で成功
    assert exc is None
    # 1 パス目: 全モデル high で失敗 → 2 パス目: 先頭 a が成功
    assert calls == [("a", "high"), ("b", "high"), ("a", None)]


def test_run_openrouter_pass_single_pass_without_effort():
    """effort 未指定なら 1 パスだけで完了する（既存挙動のまま）。"""
    calls: list[tuple[str, str | None]] = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append((model, reasoning_effort))
        raise Exception("boom")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"], "p", "s", ["k"], None
        )
    assert resp is None and used_model is None and used_effort is None
    assert exc is not None
    assert calls == [("a", None), ("b", None)]


def test_run_openrouter_pass_reports_used_effort():
    """1 パス目で成功した場合は実際に送った effort が返る。"""

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        return ai_review.OpenRouterResponse(text="ok")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"], "p", "s", ["k"], "high"
        )
    assert resp is not None and used_model == "a"
    assert used_effort == "high"
    assert exc is None


def _openrouter_stream_mock(data: dict) -> mock.MagicMock:
    """_generate_with_openrouter 用の httpx.stream 戻り値モック（CM＋iter_bytes）。"""
    resp = mock.MagicMock()
    resp.status_code = 200
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    resp.iter_bytes.return_value = [body]
    resp.raise_for_status.return_value = None
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = resp
    ctx.__exit__.return_value = False
    return ctx


def _openrouter_status_mock(status: int, body: str) -> mock.MagicMock:
    """429/5xx 用の CM 形 httpx.stream モック（iter_bytes に本文を流す）。"""
    resp = mock.MagicMock()
    resp.status_code = status
    resp.iter_bytes.return_value = [body.encode("utf-8")]
    resp.raise_for_status.return_value = None
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = resp
    ctx.__exit__.return_value = False
    return ctx


class _TimedKeys(list):
    """指定インデックスのキーを取り出す直前に時計を進めるテスト用キー列。"""

    def __init__(self, keys: list[str], advance_at: int, clock: dict, new_time: float):
        super().__init__(keys)
        self._advance_at = advance_at
        self._clock = clock
        self._new_time = new_time

    def __iter__(self):
        for idx, key in enumerate(super().__iter__()):
            if idx == self._advance_at:
                self._clock["now"] = self._new_time
            yield key


def test_openrouter_fallback_models_default_order():
    """既定 chain は個別 :free 2 モデル → 動的ルーターの順（ルーターは最後の安全網）。"""
    expected = [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "nvidia/nemotron-3.5-lightning:free",
        "openrouter/free",
    ]
    assert ai_review.OPENROUTER_FALLBACK_MODELS == expected
    with mock.patch.dict(os.environ, {}, clear=True):
        assert ai_review._get_openrouter_fallback_models() == expected
    assert expected[-1] == "openrouter/free"


def test_openrouter_fallback_models_env_override_and_gemma_filter():
    """env 上書きと gemma 除外フィルタは維持される。"""
    with mock.patch.dict(
        os.environ,
        {
            "OPENROUTER_FALLBACK_MODELS": (
                "some/gemma:free, custom/model:free , openrouter/free"
            )
        },
        clear=True,
    ):
        assert ai_review._get_openrouter_fallback_models() == [
            "custom/model:free",
            "openrouter/free",
        ]


def test_reasoning_payload_per_model():
    """effort 対応モデルと非対応モデルで reasoning ペイロードを切り替える。"""
    # 明記モデル＋未知モデル（env 指定を含む）は既存互換の effort 経路
    assert ai_review._reasoning_payload(
        "nvidia/nemotron-3-ultra-550b-a55b:free", "high"
    ) == {"effort": "high", "exclude": True}
    assert ai_review._reasoning_payload("custom/unknown-model:free", "medium") == {
        "effort": "medium",
        "exclude": True,
    }
    # effort 非対応の明記モデルは enabled + exclude（effort を送らない）
    assert ai_review._reasoning_payload(
        "nvidia/nemotron-3.5-lightning:free", "high"
    ) == {"enabled": True, "exclude": True}
    assert ai_review._reasoning_payload(
        "nvidia/nemotron-3.5-super-vl:free", "high"
    ) == {"enabled": True, "exclude": True}
    # 2 パス目（reasoning なし再試行）ではどのモデルにも送らない
    assert (
        ai_review._reasoning_payload("nvidia/nemotron-3-ultra-550b-a55b:free", None) is None
    )
    assert ai_review._reasoning_payload("nvidia/nemotron-3.5-lightning:free", None) is None


def test_generate_with_openrouter_payload_reasoning_and_max_tokens():
    """リクエスト payload に reasoning（exclude 付き）と max_tokens=16000 が入る。"""
    data = {
        "choices": [{"message": {"content": "レビュー本文"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 20},
        },
        "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        resp = ai_review._generate_with_openrouter(
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "prompt",
            "system",
            ["key"],
            reasoning_effort="high",
        )
    payload = post.call_args.kwargs["json"]
    assert ai_review.OPENROUTER_DEFAULT_MAX_TOKENS == 16000
    assert payload["max_tokens"] == 16000
    assert payload["reasoning"] == {"effort": "high", "exclude": True}
    assert payload["model"] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    # reasoning トークン数が実行メタデータ用に保持される
    assert resp.usage_metadata.thoughts_token_count == 20
    assert resp.text == "レビュー本文"


def test_generate_with_openrouter_non_effort_model_payload():
    """effort 非対応モデルには effort を送らず enabled + exclude を送る。"""
    data = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {},
        "model": "nvidia/nemotron-3.5-lightning:free",
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        ai_review._generate_with_openrouter(
            "nvidia/nemotron-3.5-lightning:free", "p", "s", ["k"], reasoning_effort="high"
        )
    reasoning = post.call_args.kwargs["json"]["reasoning"]
    assert reasoning == {"enabled": True, "exclude": True}
    assert "effort" not in reasoning


def test_reasoning_display_value_from_payload():
    """表示値は実際に送る reasoning ペイロードから導出する（単一情報源）。"""
    assert (
        ai_review._reasoning_display_value({"effort": "high", "exclude": True}) == "high"
    )
    assert (
        ai_review._reasoning_display_value({"enabled": True, "exclude": True})
        == ai_review.OPENROUTER_REASONING_ENABLED_DISPLAY
    )
    assert ai_review._reasoning_display_value(None) is None


def test_run_openrouter_pass_non_effort_model_display_integration():
    """lightning が勝った場合、実行情報に high も「reasoning なし」も出ない。"""
    lightning = "nvidia/nemotron-3.5-lightning:free"

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        return ai_review.OpenRouterResponse(text="ok")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            [lightning, "openrouter/free"], "p", "s", ["k"], "high"
        )
    assert resp is not None and used_model == lightning and exc is None
    display = ai_review._resolve_effort_display(
        used_openrouter=True,
        or_used_effort=used_effort,
        initial_reasoning_effort="high",
        thinking_effort="HIGH",
        model_info={"name": lightning},
    )
    assert "有効" in display
    assert "high" not in display.lower()
    assert "reasoning なし" not in display
    # effort 経路は従来どおり表示される（回帰防止）
    assert ai_review._resolve_effort_display(
        used_openrouter=True,
        or_used_effort="high",
        initial_reasoning_effort="high",
        thinking_effort="HIGH",
        model_info={"reasoning_effort": "high"},
    ) == "reasoning: high （--effort 指定）"


def test_generate_with_openrouter_choices_text_body():
    """choices[0].text のみのレスポンスも本文として採用する（従来互換）。"""
    data = {"choices": [{"text": "本文です", "finish_reason": "stop"}], "usage": {}}
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        resp = ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], None)
    assert resp.text == "本文です"


def test_generate_with_openrouter_list_content_text_parts_only():
    """list 型 content は text パートのみ連結し、reasoning パートは無視する。"""
    data = {
        "choices": [
            {
                "message": {
                    "content": [
                        {"type": "text", "text": "指摘1。\n"},
                        {"type": "reasoning", "text": "Let me think..."},
                        {"type": "text", "text": "指摘2。"},
                    ]
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {},
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        resp = ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], None)
    assert resp.text == "指摘1。\n指摘2。"
    assert "Let me think" not in resp.text


def test_generate_with_openrouter_router_payload():
    """安全網の openrouter/free にも effort + exclude の reasoning を送る。"""
    data = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {},
        "model": "openrouter/free",
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], "high")
    assert post.call_args.kwargs["json"]["reasoning"] == {
        "effort": "high",
        "exclude": True,
    }


def test_generate_with_openrouter_ignores_reasoning_only_body():
    """content が空で reasoning 系フィールドだけある場合は本文に使わず例外にする。"""
    data = {
        "choices": [
            {
                "message": {
                    "content": "",
                    "reasoning": "Let me carefully review the diff...",
                    "reasoning_details": [
                        {"type": "reasoning.text", "text": "内部の調査メモ"}
                    ],
                },
                "reasoning": "choices 直下の reasoning",
                "finish_reason": "stop",
            }
        ],
        "usage": {},
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        with pytest.raises(Exception, match="empty content"):
            ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], "high")


def test_generate_with_openrouter_length_finish_reason_message():
    """本文が空で finish_reason=length なら例外メッセージにその旨を含める。"""
    data = {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {},
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        with pytest.raises(Exception, match="length"):
            ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], "high")


def test_run_openrouter_pass_empty_content_falls_back_to_next_model():
    """空本文の例外は次のモデルへフォールバックし、ルーターまで試す。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        if model == "nvidia/nemotron-3-ultra-550b-a55b:free":
            raise Exception("OpenRouter returned empty content")
        return ai_review.OpenRouterResponse(text="ok")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            [
                "nvidia/nemotron-3-ultra-550b-a55b:free",
                "nvidia/nemotron-3.5-lightning:free",
                "openrouter/free",
            ],
            "p",
            "s",
            ["k"],
            "high",
        )
    assert resp is not None and resp.text == "ok"
    assert used_model == "nvidia/nemotron-3.5-lightning:free"
    assert exc is None
    assert calls == [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "nvidia/nemotron-3.5-lightning:free",
    ]


def test_run_openrouter_pass_all_empty_content_fails():
    """ルーターまで本文が空ならフォールバック全体を失敗させる。"""

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        raise Exception("OpenRouter returned empty content")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["openrouter/free"], "p", "s", ["k"], "high"
        )
    assert resp is None and used_model is None and used_effort is None
    assert exc is not None and "empty content" in str(exc)


def test_build_system_instruction_output_contract():
    """思考の露出禁止・最大 8 件・2 文以内・前置き不要の出力契約が含まれる。"""
    instruction = build_system_instruction()
    assert "出力契約" in instruction
    assert "内省モノローグ" in instruction
    assert "最大 8 件" in instruction
    assert "2 文以内" in instruction
    assert "前置き" in instruction


def test_build_execution_metadata_comprehensive():
    """実行メタデータにモデル、実バージョン、思考レベル、変更規模、コミットリンク、Actions ログが含まれる。"""
    mock_usage = mock.MagicMock()
    mock_usage.prompt_token_count = 10000
    mock_usage.candidates_token_count = 1500
    mock_usage.thoughts_token_count = 1000

    mock_resp = mock.MagicMock()
    mock_resp.model_version = "gemini-2.5-flash-001"
    mock_resp.usage_metadata = mock_usage
    mock_resp._retry_count = 1

    model_info = {
        "name": "gemini-flash-latest",
        "input_cost_per_1m": 1.50,
        "output_cost_per_1m": 9.00,
        "thinking_level": "HIGH",
    }
    thinking_cfg = ai_review._build_thinking_config(model_info)

    metadata = ai_review.build_execution_metadata(
        model_name="gemini-flash-latest",
        resolved_model_name="gemini-2.5-flash",
        model_info=model_info,
        response=mock_resp,
        thinking_config=thinking_cfg,
        files_modified_count=3,
        lines_added=120,
        lines_deleted=45,
        duration=4.5,
        repo="JoichiroAkimoto/HW-Genie",
        server_url="https://github.com",
        run_id="123456",
        commit_sha="a1b2c3d",
    )

    assert "⚡ 今回の実行情報" in metadata
    # モデル名と実バージョンと正規名
    assert "gemini-flash-latest" in metadata
    assert "gemini-2.5-flash-001" in metadata
    assert "思考: `HIGH`" in metadata
    # 出所付き表示（呼び出し側が渡した effort_display がそのまま使われる）
    metadata_annotated = ai_review.build_execution_metadata(
        model_name="gemini-flash-latest",
        resolved_model_name="gemini-2.5-flash",
        model_info=model_info,
        response=mock_resp,
        thinking_config=thinking_cfg,
        effort_display="HIGH （既定）",
        files_modified_count=3,
        duration=4.5,
    )
    assert "思考: `HIGH （既定）`" in metadata_annotated
    # 対象コミットリンクと Actions ログリンク
    assert "https://github.com/JoichiroAkimoto/HW-Genie/commit/a1b2c3d" in metadata
    assert "https://github.com/JoichiroAkimoto/HW-Genie/actions/runs/123456" in metadata
    # 変更規模
    assert "3 ファイル (+120 / -45 行)" in metadata
    # トークン内訳（思考トークン含む）
    assert "うち思考=`1,000`" in metadata
    # コスト計算 ($0.015000 + $0.013500 = $0.028500)
    assert "$0.028500" in metadata
    # リトライ回数
    assert "APIリトライ" in metadata
    assert "1 回" in metadata


def test_build_execution_metadata_unknown_cost_and_no_thinking():
    """Thinking なし・コスト不明モデルでも実行情報には思考レベル（未設定）が常時表示される。"""
    mock_resp = mock.MagicMock()
    mock_resp.model_version = None
    mock_resp.usage_metadata = None
    mock_resp._retry_count = 0

    model_info = {
        "name": "custom-model",
        "input_cost_per_1m": None,
        "output_cost_per_1m": None,
    }

    metadata = ai_review.build_execution_metadata(
        model_name="custom-model",
        resolved_model_name="custom-model",
        model_info=model_info,
        response=mock_resp,
        thinking_config=None,
        files_modified_count="N/A",
        duration=2.0,
    )

    assert "`custom-model`" in metadata
    assert "思考: `未設定（API 既定）`" in metadata
    assert "(取得できませんでした)" in metadata


# ---------------------------------------------------------------------------
# Review comment posting tests
# ---------------------------------------------------------------------------


REST_POST_CMD = [
    "gh",
    "api",
    "-X",
    "POST",
    "repos/owner/repo/issues/42/comments",
    "-F",
    "body=@review.md",
]


def _transient_post_error(cmd, message="GraphQL error: Service Unavailable (HTTP 503)"):
    return subprocess.CalledProcessError(1, cmd, stderr=message)


def _set_review_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("MODEL_KEY", "flash-lite")
    monkeypatch.delenv("ADDITIONAL_CONTEXT", raising=False)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    return summary


def test_post_review_comment_uses_rest_post_for_new_comment(tmp_path, monkeypatch):
    """新規コメントは GraphQL (gh pr comment) ではなく REST POST で投稿する。"""
    monkeypatch.chdir(tmp_path)
    with mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
        assert ai_review._post_review_comment("owner/repo", "42", None) is True
    run.assert_called_once()
    assert run.call_args.args[0] == REST_POST_CMD
    assert run.call_args.kwargs["check"] is True
    # capture_output が外されると CalledProcessError の本文が空になり、
    # 実 CI で一時エラーのリトライが効かなくなるため、両方を固定する。
    assert run.call_args.kwargs["capture_output"] is True
    assert run.call_args.kwargs["text"] is True


def test_post_review_comment_warning_includes_captured_error_body(
    tmp_path, monkeypatch, capsys
):
    """capture_output で拾った gh api のエラー本文が警告に残る（実 CI と同じ挙動）。"""
    monkeypatch.chdir(tmp_path)

    def fake_run(cmd, **kwargs):
        assert kwargs["capture_output"] is True and kwargs["text"] is True
        raise subprocess.CalledProcessError(
            1,
            cmd,
            output="stdout detail",
            stderr="GraphQL error: Service Unavailable (HTTP 503)\nsecond line",
        )

    with mock.patch("ai_review.subprocess.run", side_effect=fake_run) as run, mock.patch(
        "ai_review.time.sleep"
    ) as sleep:
        assert ai_review._post_review_comment("owner/repo", "42", None) is False
    assert run.call_count == ai_review.COMMENT_POST_ATTEMPTS
    assert sleep.call_args_list == [mock.call(2), mock.call(4)]
    out = capsys.readouterr().out
    assert "::warning::GitHub API Error (POST):" in out
    assert "GraphQL error: Service Unavailable (HTTP 503)" in out
    assert "stdout detail" in out
    assert "second line" in out
    # ::warning:: は 1 行で出力する必要がある（改行でコマンドが壊れるのを防ぐ）
    assert "\nsecond line" not in out


def test_post_review_comment_retries_graphql_transient_error_via_rest(tmp_path, monkeypatch):
    """GraphQL 一時エラー文言が出ても REST 経路でリトライして回復する。"""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            raise _transient_post_error(cmd)
        return mock.Mock(returncode=0)

    monkeypatch.chdir(tmp_path)
    calls = []
    with mock.patch("ai_review.subprocess.run", side_effect=fake_run) as run, mock.patch(
        "ai_review.time.sleep"
    ) as sleep:
        assert ai_review._post_review_comment("owner/repo", "42", None) is True
    assert [call.args[0] for call in run.call_args_list] == [REST_POST_CMD, REST_POST_CMD]
    sleep.assert_called_once_with(ai_review.COMMENT_POST_DELAYS[0])


def test_post_review_comment_retries_503_with_short_backoff(tmp_path, monkeypatch):
    """5xx は 2s/4s の短いバックオフで最大 3 回まで再試行する。"""
    monkeypatch.chdir(tmp_path)
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _transient_post_error(cmd, "HTTP 503 Service Unavailable")
        return mock.Mock(returncode=0)

    with mock.patch("ai_review.subprocess.run", side_effect=fake_run) as run, mock.patch(
        "ai_review.time.sleep"
    ) as sleep:
        assert ai_review._post_review_comment("owner/repo", "42", None) is True
    assert run.call_count == 3
    assert sleep.call_args_list == [mock.call(2), mock.call(4)]


def test_post_review_comment_does_not_retry_non_transient_error(tmp_path, monkeypatch):
    """404 等の恒久エラーは即座に諦め、リトライ待機しない。"""
    monkeypatch.chdir(tmp_path)
    with mock.patch(
        "ai_review.subprocess.run",
        side_effect=lambda cmd, **kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, cmd, stderr="HTTP 404 Not Found")
        ),
    ) as run, mock.patch("ai_review.time.sleep") as sleep:
        assert ai_review._post_review_comment("owner/repo", "42", None) is False
    assert run.call_count == 1
    sleep.assert_not_called()


def test_post_review_comment_updates_existing_comment_via_rest_patch(tmp_path, monkeypatch):
    """既存コメントの更新は REST PATCH 経路を維持する。"""
    monkeypatch.chdir(tmp_path)
    with mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
        assert ai_review._post_review_comment("owner/repo", "42", {"id": 987}) is True
    assert run.call_args.args[0] == [
        "gh",
        "api",
        "-X",
        "PATCH",
        "repos/owner/repo/issues/comments/987",
        "-F",
        "body=@review.md",
    ]


def test_publish_review_keeps_review_on_final_post_failure(tmp_path, monkeypatch, capsys):
    """投稿が最終失敗しても review.md と step summary を残し、例外を投げない。"""
    summary = _set_review_env(monkeypatch, tmp_path)
    with mock.patch(
        "ai_review.subprocess.run",
        side_effect=lambda cmd, **kwargs: (_ for _ in ()).throw(_transient_post_error(cmd)),
    ) as run, mock.patch("ai_review.time.sleep") as sleep:
        assert (
            ai_review._publish_review(
                "### 🤖 AI コードレビュー\n\n生成本文", "owner/repo", "42", None
            )
            is False
        )
    assert run.call_count == ai_review.COMMENT_POST_ATTEMPTS
    assert sleep.call_args_list == [mock.call(2), mock.call(4)]
    assert "生成本文" in (tmp_path / "review.md").read_text(encoding="utf-8")
    saved_summary = summary.read_text(encoding="utf-8")
    assert "生成本文" in saved_summary
    assert "投稿" in saved_summary
    assert "::warning::" in capsys.readouterr().out


def test_write_review_failure_summary_escapes_llm_html(tmp_path, monkeypatch):
    """LLM 本文の HTML（特に </details>）をエスケープし、summary の構造を壊さない。"""
    summary = _set_review_env(monkeypatch, tmp_path)
    review_text = "本文</details>脆弱 <b>太字</b>"
    ai_review._write_review_failure_summary(review_text)
    saved = summary.read_text(encoding="utf-8")
    # 生の summary の閉じタグはラッパーの 1 つだけ（LLM 本文由来は残らない）
    assert saved.count("</details>") == 1
    assert "&lt;/details&gt;" in saved
    assert "&lt;b&gt;" in saved
    # HTML エンティティを戻せば本文を完全に取り出せる
    assert review_text in html.unescape(saved)


def test_publish_review_keeps_review_in_summary_when_file_write_fails(
    tmp_path, monkeypatch, capsys
):
    """review.md が書けない場合も step summary に本文を残し、check を落とさない。"""
    summary = _set_review_env(monkeypatch, tmp_path)
    (tmp_path / "review.md").mkdir()  # ファイルではなくディレクトリにして open() を失敗させる
    with mock.patch("ai_review.subprocess.run") as run:
        assert (
            ai_review._publish_review("保存失敗時の本文", "owner/repo", "42", None) is False
        )
    run.assert_not_called()
    assert "保存失敗時の本文" in summary.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "step summary" in out


def _patch_review_dependencies(generation_result):
    """main() の生成フェーズを差し替える共通モック（diff は 1 ファイルの最小差分）。"""
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    return (
        mock.patch.object(ai_review, "_collect_gemini_keys", return_value=["key"]),
        mock.patch.object(ai_review, "_collect_openrouter_keys", return_value=[]),
        mock.patch.object(ai_review.subprocess, "check_output", return_value=diff.encode()),
        mock.patch.object(ai_review, "_fetch_pr_metadata", return_value=""),
        mock.patch.object(ai_review, "_fetch_pr_comments", return_value=("", None, None)),
        mock.patch.object(ai_review, "_fetch_file_contents", return_value=""),
        mock.patch.object(ai_review, "_generate_with_model_chain", return_value=generation_result),
    )


def test_main_publishes_failure_review_when_generation_fails(tmp_path, monkeypatch):
    """生成が全滅してもコメントを失わず、失敗レビューを投稿して警告として成功終了する。"""
    _set_review_env(monkeypatch, tmp_path)
    patches = _patch_review_dependencies((None, None, None, None, Exception("503 Service Unavailable")))
    with mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
        for patcher in patches:
            patcher.start()
        try:
            with pytest.raises(SystemExit) as excinfo:
                ai_review.main()
        finally:
            for patcher in reversed(patches):
                patcher.stop()
    assert excinfo.value.code == 0
    assert run.called
    assert "生成に失敗しました" in (tmp_path / "review.md").read_text(encoding="utf-8")


def test_main_does_not_fail_when_comment_posting_fails(tmp_path, monkeypatch):
    """生成成功後の投稿失敗は警告のみで check を落とさない。"""
    summary = _set_review_env(monkeypatch, tmp_path)
    response = _FakeResponse("生成本文")
    generation = (
        response,
        "gemini-test-flash",
        {"name": "gemini-test-flash", "input_cost_per_1m": None, "output_cost_per_1m": None},
        None,
        None,
    )
    patches = _patch_review_dependencies(generation)
    with mock.patch(
        "ai_review.subprocess.run",
        side_effect=lambda cmd, **kwargs: (_ for _ in ()).throw(_transient_post_error(cmd)),
    ) as run, mock.patch("ai_review.time.sleep"):
        for patcher in patches:
            patcher.start()
        try:
            ai_review.main()  # SystemExit を出さないこと
        finally:
            for patcher in reversed(patches):
                patcher.stop()
    assert run.call_count == ai_review.COMMENT_POST_ATTEMPTS
    assert "生成本文" in (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "生成本文" in summary.read_text(encoding="utf-8")


def test_main_new_comment_uses_rest_post_not_gh_pr_comment(tmp_path, monkeypatch):
    """main() の新規コメント経路では gh pr comment を呼ばず REST POST を使う。"""
    _set_review_env(monkeypatch, tmp_path)
    generation = (
        _FakeResponse("生成本文"),
        "gemini-test-flash",
        {"name": "gemini-test-flash", "input_cost_per_1m": None, "output_cost_per_1m": None},
        None,
        None,
    )
    patches = _patch_review_dependencies(generation)
    with mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0)) as run:
        for patcher in patches:
            patcher.start()
        try:
            ai_review.main()  # SystemExit を出さないこと
        finally:
            for patcher in reversed(patches):
                patcher.stop()
    commands = [call.args[0] for call in run.call_args_list]
    assert commands == [REST_POST_CMD]
    assert not any(cmd[:3] == ["gh", "pr", "comment"] for cmd in commands)
    assert run.call_args.kwargs["capture_output"] is True


# ---------------------------------------------------------------------------
# OpenRouter フォールバックの reasoning / キー回転 / 途中終了通知
# ---------------------------------------------------------------------------


def test_openrouter_fallback_reasoning_uses_openrouter_free_default():
    """Gemini プライマリに reasoning_effort が無くても openrouter-free の既定を使う。"""
    config = {"openrouter-free": {"reasoning_effort": "high"}}
    assert ai_review._openrouter_fallback_reasoning(None, config) == "high"
    assert ai_review._openrouter_fallback_reasoning("auto", config) == "high"
    # 明示 --effort が最優先、off 系は尊重
    assert ai_review._openrouter_fallback_reasoning("low", config) == "low"
    assert ai_review._openrouter_fallback_reasoning("off", config) is None
    # 設定が無ければ None（従来どおり）
    assert ai_review._openrouter_fallback_reasoning(None, {}) is None


def _run_main_gemini_to_openrouter(
    tmp_path, monkeypatch, additional_context=None, *, response=None, or_stream_payloads=None, or_requests=None
):
    """hydrogen プライマリ + Gemini 全滅 -> OpenRouter 成功を main() で再現する。"""
    _set_review_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MODEL_KEY", "hydrogen")
    # effort 伝播を検証するため、モデルは 1 件に絞って予算を確保する。
    monkeypatch.setenv("OPENROUTER_FALLBACK_MODELS", "openrouter/free")
    if additional_context is None:
        monkeypatch.delenv("ADDITIONAL_CONTEXT", raising=False)
    else:
        monkeypatch.setenv("ADDITIONAL_CONTEXT", additional_context)

    if response is None:
        response = ai_review.OpenRouterResponse(text="OpenRouter 本文")
    seen_efforts = []

    def fake_generate(model, prompt, system_instruction, keys, reasoning_effort=None, **kwargs):
        seen_efforts.append(reasoning_effort)
        return response

    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(ai_review, "_collect_gemini_keys", return_value=["key"]))
        stack.enter_context(
            mock.patch.object(ai_review, "_collect_openrouter_keys", return_value=["or-key"])
        )
        stack.enter_context(
            mock.patch.object(ai_review.subprocess, "check_output", return_value=diff.encode())
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_pr_metadata", return_value=""))
        stack.enter_context(
            mock.patch.object(ai_review, "_fetch_pr_comments", return_value=("", None, None))
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_file_contents", return_value=""))
        stack.enter_context(
            mock.patch.object(
                ai_review,
                "_generate_with_model_chain",
                return_value=(None, None, None, None, Exception("Gemini 全滅")),
            )
        )
        if or_stream_payloads is not None:
            requests = or_requests if or_requests is not None else []

            def fake_stream(*args, **kwargs):
                idx = len(requests)
                requests.append(kwargs.get("json") or {})
                return _openrouter_stream_mock(or_stream_payloads[idx])

            stack.enter_context(mock.patch("httpx.stream", side_effect=fake_stream))
        else:
            stack.enter_context(
                mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate)
            )
        run_pass = stack.enter_context(
            mock.patch.object(
                ai_review, "_run_openrouter_pass", wraps=ai_review._run_openrouter_pass
            )
        )
        stack.enter_context(
            mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0))
        )
        ai_review.main()  # SystemExit を出さないこと
    return run_pass, seen_efforts, (tmp_path / "review.md").read_text(encoding="utf-8")


def test_main_openrouter_fallback_sends_default_reasoning_without_effort(tmp_path, monkeypatch):
    """--effort 未指定でも openrouter-free の high がフォールバックで送られる。"""
    run_pass, seen, review = _run_main_gemini_to_openrouter(tmp_path, monkeypatch)
    assert run_pass.call_count == 1
    # 第 5 引数が reasoning_effort（プライマリ hydrogen の None ではない）
    assert run_pass.call_args.args[4] == "high"
    assert seen == ["high"]
    assert "reasoning: high （既定）" in review
    # 配線検証: フォールバック _run_openrouter_pass に start_time/reserve_seconds を渡す
    assert run_pass.call_args.kwargs["start_time"] is not None
    assert run_pass.call_args.kwargs["reserve_seconds"] == ai_review.POST_FALLBACK_MARGIN_SECONDS


def test_main_openrouter_fallback_honors_explicit_effort(tmp_path, monkeypatch):
    """明示 --effort はフォールバックでも最優先され、表示にも出所が出る。"""
    run_pass, seen, review = _run_main_gemini_to_openrouter(
        tmp_path, monkeypatch, "@gemini-cli /quick-review --effort low"
    )
    assert run_pass.call_args.args[4] == "low"
    assert seen == ["low"]
    assert "reasoning: low （--effort 指定）" in review


def test_main_openrouter_fallback_respects_effort_off(tmp_path, monkeypatch):
    """--effort off はフォールバックでも reasoning を送らない。"""
    run_pass, seen, review = _run_main_gemini_to_openrouter(
        tmp_path, monkeypatch, "@gemini-cli /quick-review --effort off"
    )
    assert run_pass.call_args.args[4] is None
    assert seen == [None]
    assert "reasoning なし" in review


def test_generate_with_openrouter_empty_content_does_not_rotate_keys():
    """空本文はキーを変えても改善しないため、残りキーを回さない。"""
    data = {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}], "usage": {}}
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        with pytest.raises(Exception, match="empty content"):
            ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k1", "k2"], "high")
    assert post.call_count == 1


@pytest.mark.parametrize(
    ("content", "finish_reason", "expected"),
    [
        ("", "stop", "empty content"),
        ("", "length", "finish_reason: length"),
        ("途中までの本文", "length", "finish_reason: length"),
    ],
)
def test_run_openrouter_pass_empty_or_length_skips_keys_of_same_model(
    content, finish_reason, expected
):
    """空本文/length は同一モデルの残りキーを飛ばし、次のモデルへ移る。"""
    data = {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {},
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        resp, model, used_effort, exc = ai_review._run_openrouter_pass(
            ["model-a", "model-b"], "p", "s", ["k1", "k2", "k3"], None
        )
    assert resp is None and model is None and used_effort is None
    assert exc is not None and expected in str(exc)
    assert post.call_count == 2  # モデルごとに 1 回だけ（キー回転なし）


@pytest.mark.parametrize(
    ("content", "finish_reason"),
    [("", "length"), ("途中までの本文", "length"), ("途中", " LENGTH ")],
)
def test_generate_with_openrouter_length_finish_reason_raises_without_rotation(
    content, finish_reason
):
    """本文の有無・大小文字にかかわらず finish_reason=length は生成失敗としキー回転しない。"""
    data = {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {
            "completion_tokens": 16000,
            "completion_tokens_details": {"reasoning_tokens": 14500},
        },
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)) as post:
        with pytest.raises(Exception, match="finish_reason: length") as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["k1", "k2"], "high"
            )
    assert getattr(excinfo.value, "no_retry", False) is True
    assert "completion_tokens=16000" in str(excinfo.value)
    assert "reasoning_tokens=14500" in str(excinfo.value)
    assert post.call_count == 1


def test_generate_with_openrouter_normal_finish_reason_returns_text():
    """通常終了（stop）なら本文を返す。"""
    data = {
        "choices": [{"message": {"content": "完全な本文"}, "finish_reason": "stop"}],
        "usage": {},
    }
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        resp = ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], "high")
    assert resp.text == "完全な本文"


def test_run_openrouter_pass_falls_back_to_next_model_on_nonempty_length():
    """本文あり length も失敗扱いとなり、次のモデルの完全な本文を返す。"""
    length_data = {
        "choices": [
            {"message": {"content": "**判定**: 【✅ APPROVE】途中"}, "finish_reason": "length"}
        ],
        "usage": {},
    }
    ok_data = {
        "choices": [{"message": {"content": "完全なレビュー本文"}, "finish_reason": "stop"}],
        "usage": {},
    }
    with mock.patch(
        "httpx.stream",
        side_effect=[_openrouter_stream_mock(length_data), _openrouter_stream_mock(ok_data)],
    ) as post:
        resp, model, _effort, exc = ai_review._run_openrouter_pass(
            ["model-a", "model-b"], "p", "s", ["k1", "k2"], None
        )
    assert resp is not None and resp.text == "完全なレビュー本文"
    assert model == "model-b" and exc is None
    assert post.call_count == 2


def test_main_openrouter_fallback_discards_partial_length_and_uses_next_pass(
    tmp_path, monkeypatch
):
    """実レスポンス形式の途中本文を破棄し、reasoning なし次パスの完全本文を投稿する。"""
    length_data = {
        "choices": [
            {"message": {"content": "**判定**: 【✅ APPROVE】途中までの本文"}, "finish_reason": "length"}
        ],
        "usage": {},
    }
    ok_data = {
        "choices": [
            {"message": {"content": "- **判定**: 【✅ APPROVE】\n- **要約**: 完全なレビュー本文"}, "finish_reason": "stop"}
        ],
        "usage": {},
    }
    or_requests: list[dict] = []
    _, _, review = _run_main_gemini_to_openrouter(
        tmp_path,
        monkeypatch,
        or_stream_payloads=[length_data, ok_data],
        or_requests=or_requests,
    )
    assert "- **判定**: 【✅ APPROVE】" in review
    assert "完全なレビュー本文" in review
    assert "途中までの本文" not in review
    assert len(or_requests) == 2
    assert or_requests[0].get("reasoning") is not None
    assert "reasoning" not in or_requests[1]


def test_opencode_model_id_validation():
    """opencode / opencode-go の接頭辞と安全な文字だけを受理する。"""
    assert _is_opencode_model_id("opencode/deepseek-v4.1-flash-free")
    assert _is_opencode_model_id("opencode-go/future-model")
    assert not _is_opencode_model_id("opencode/../etc/passwd")
    assert not _is_opencode_model_id("gemini-4-hydrogen")
    assert not _is_opencode_model_id("opencode/evil;rm")


def test_resolve_model_undeclared_opencode_model_needs_no_predefinition():
    """事前定義のない opencode モデルもコスト不明・variant なしで解決できる。"""
    info, name = resolve_model("opencode/future-model", _prod_model_config())
    assert name == "opencode/future-model"
    assert info["provider"] == "opencode"
    assert info["input_cost_per_1m"] is None
    assert info["variants"] == []


def test_resolve_model_opencode_go_deepseek_flash():
    """Go の有料 DeepSeek は正式名・コスト・variant を保持して解決される。"""
    info, name = resolve_model("opencode-go/deepseek-v4.1-flash", _prod_model_config())
    assert name == "opencode-go/deepseek-v4.1-flash"
    assert info["provider"] == "opencode"
    assert info["input_cost_per_1m"] == 0.15
    assert info["output_cost_per_1m"] == 0.6
    assert info["variants"] == ["low", "high", "max"]
    assert info["default_variant"] == "high"


def test_prod_model_diff_limits():
    """全モデルの差分上限を固定する。

    Gemini 系と OpenCode 経路は入力枠 / 240 秒制限に合わせて 400,000 字、
    フォールバック連鎖 2 番目の無料 DeepSeek は縮小再試行のため 250,000 字。
    OpenRouter 無料経路（openrouter-free）はモデル別上限 500,000 字のまま。
    ただしプロンプト総量予算（PROMPT_TOTAL_CHAR_BUDGET）で頭セクション分が
    差し引かれるため、実効上限は総量予算で決まる。
    """
    expected = {
        "flash": 400000,
        "flash-lite": 400000,
        "helium": 400000,
        "hydrogen": 400000,
        "gemma": 400000,
        "openrouter-free": 500000,
        "opencode-deepseek-free": 250000,
        "opencode-hy4-free": 400000,
        "opencode-go-hy4-free": 400000,
        "opencode-go-deepseek-flash": 400000,
    }
    config = _prod_model_config()
    assert {k: v["max_diff_chars"] for k, v in config.items()} == expected


def test_load_model_config_fallback_caps_match_prod(monkeypatch):
    """models.json が読めない場合もフォールバック連鎖の定義は本番設定と一致する。"""
    prod = _prod_model_config()

    def failing_open(*args, **kwargs):
        raise OSError("missing")

    monkeypatch.setattr(ai_review, "open", failing_open, raising=False)
    fallback = ai_review.load_model_config()
    common_fields = (
        "name",
        "aliases",
        "input_cost_per_1m",
        "output_cost_per_1m",
        "provider",
        "max_diff_chars",
    )
    for key in ai_review.GEMINI_FALLBACK_CHAIN:
        for field in (*common_fields, "thinking_level"):
            assert fallback[key][field] == prod[key][field], (key, field)
    for key in ai_review.OPENCODE_FALLBACK_MODEL_KEYS:
        for field in (*common_fields, "variants", "default_variant"):
            assert fallback[key][field] == prod[key][field], (key, field)
        resolved_info, _ = resolve_model(key, fallback)
        assert resolved_info["max_diff_chars"] == prod[key]["max_diff_chars"]


def test_opencode_variant_default_and_effort():
    """既定 variant と --effort の上書き、表示の出所を検証する。"""
    info = _prod_model_config()["opencode-deepseek-free"]
    assert _opencode_variant(info, None) == ("high", "high （既定）")
    variant, display = _opencode_variant(info, "max")
    assert variant == "max"
    assert display.startswith("max ")
    assert "（--effort 指定）" in display


def test_opencode_variant_unsupported_effort_falls_back_to_default():
    """非対応 effort はレビューを止めず、既定 variant とその旨を表示する。"""
    info = _prod_model_config()["opencode-hy4-free"]
    variant, display = _opencode_variant(info, "medium")
    assert variant == "high"
    assert display == "high （--effort medium は非対応のため既定）"
    assert "(既定)（" not in display
    assert _opencode_variant(info, "none")[0] == "none"


def test_opencode_variant_off_without_none_variant():
    """none variant が無いモデルでも --effort off はエラーにせず実送信を表示する。"""
    info = _prod_model_config()["opencode-deepseek-free"]
    variant, display = _opencode_variant(info, "off")
    assert variant is None
    assert "OFF 指定（variant 非対応のためモデル既定）" == display


def test_opencode_variant_for_undeclared_model_uses_effort():
    """未定義モデルでも安全な effort なら #variant として渡す。"""
    info, _ = resolve_model("opencode/future-model", _prod_model_config())
    variant, display = _opencode_variant(info, "xhigh")
    assert variant == "xhigh"
    assert "（--effort 指定）" in display
    assert _opencode_variant(info, "bad;variant")[0] is None


def test_generate_with_opencode_requires_api_key(monkeypatch):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    info = _prod_model_config()["opencode-hy4-free"]
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        _generate_with_opencode("opencode/hy4-flash-free", "prompt", "system", None, info)


def test_generate_with_opencode_passes_variant_and_attached_prompt(monkeypatch):
    """--model に #variant を付け、プロンプトは --file の一時ファイルで渡す。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setenv("GH_TOKEN", "must-not-leak")
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-leak")
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = dict(kwargs["env"])
        captured["cwd"] = kwargs.get("cwd")
        captured["stdin"] = kwargs.get("stdin")
        captured["encoding"] = kwargs.get("encoding")
        captured["key"] = kwargs["env"]["OPENCODE_API_KEY"]
        attached = cmd[cmd.index("--file") + 1]
        assert attached == "prompt.txt"
        attached_abs = os.path.join(kwargs["cwd"], attached)
        with open(attached_abs, encoding="utf-8") as f:
            captured["attached"] = f.read()
        captured["attached_path"] = attached_abs
        agent_path = os.path.join(
            kwargs["cwd"], ".opencode", "agents", "reviewer.md"
        )
        with open(agent_path, encoding="utf-8") as f:
            captured["agent"] = f.read()
        config_path = os.path.join(kwargs["cwd"], "opencode.json")
        with open(config_path, encoding="utf-8") as f:
            captured["config"] = json.load(f)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="**判定**: 【✅ APPROVE】\n**要約**: 問題なし\n",
            stderr="",
        )

    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", fake_run)
    info = _prod_model_config()["opencode-deepseek-free"]
    resp, display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", "【差分】xyz", "system instruction", "max", info
    )

    assert "**判定**" in resp.text
    assert resp.model_version == "opencode/deepseek-v4.1-flash-free#max"
    assert display.startswith("max ")
    assert captured["cmd"][:4] == ["opencode", "run", "--standalone", "--archived"]
    assert captured["cmd"][captured["cmd"].index("--agent") + 1] == "reviewer"
    assert captured["cmd"][-1] == ai_review.OPENCODE_PROMPT
    assert "system instruction" in captured["agent"]  # システム指示は agent 側に分離
    assert captured["config"]["permissions"] == [
        {"action": "*", "resource": "*", "effect": "deny"}
    ]
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == (
        "opencode/deepseek-v4.1-flash-free#max"
    )
    assert captured["attached"] == "【差分】xyz"
    assert captured["key"] == "secret"
    # GH_TOKEN / 他プロバイダのキーはサブプロセスへ渡さない（許可リスト方式）。
    for leaked in ("GH_TOKEN", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        assert leaked not in captured["env"]
    assert "PATH" in captured["env"]
    assert "HOME" in captured["env"]
    assert captured["env"].get("HTTPS_PROXY") == "http://proxy.example:8080"
    # 一時ディレクトリを cwd にし、stdin を閉じる（リポジトリ／対話チャネルを触らせない）。
    assert captured["cwd"] == os.path.dirname(captured["attached_path"])
    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["encoding"] == "utf-8"
    assert not os.path.exists(captured["attached_path"])  # 一時ディレクトリは後始末される


def _record_opencode_call(cmd, kwargs, seen, outcome):
    """``opencode run`` の selector と添付プロンプト内容を記録して outcome を返す。"""
    attached = cmd[cmd.index("--file") + 1]
    with open(os.path.join(kwargs["cwd"], attached), encoding="utf-8") as f:
        content = f.read()
    seen.append((cmd[cmd.index("--model") + 1], content))
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def _capturing_opencode_run(outcomes, seen):
    queue = list(outcomes)

    def fake_run(cmd, **kwargs):
        return _record_opencode_call(cmd, kwargs, seen, queue.pop(0))

    return fake_run


def test_generate_with_opencode_empty_output_raises(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    monkeypatch.setattr(
        ai_review, "_run_opencode_subprocess",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    info = _prod_model_config()["opencode-hy4-free"]
    with pytest.raises(RuntimeError, match="empty or invalid output"):
        _generate_with_opencode("opencode/hy4-flash-free", "p", "s", None, info)


def test_generate_with_opencode_retries_invalid_output(monkeypatch):
    """判定セクションの無い stdout は 1 回再試行し、改善なければ例外にする。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    bad = subprocess.CompletedProcess([], 0, stdout="\x1b[2KInstalling...\n", stderr="")
    seen = []
    run = mock.Mock(side_effect=lambda cmd, **kwargs: _record_opencode_call(cmd, kwargs, seen, bad))
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", run)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    info = _prod_model_config()["opencode-deepseek-free"]
    with pytest.raises(RuntimeError, match="empty or invalid output"):
        _generate_with_opencode("opencode/deepseek-v4.1-flash-free", "x" * 2000, "s", None, info)
    assert run.call_count == 2
    assert seen[1][0].endswith("#low")
    assert seen[1][1] == "x" * 1000


def test_review_output_contract_and_ansi_strip():
    assert _is_review_output_valid("**判定**: 【✅ APPROVE】\n**要約**: ok")
    assert not _is_review_output_valid("**判定**: 【✅ APPROVE】")  # 要約が無いのは不正
    assert not _is_review_output_valid(" Installing... done ")
    assert "\x1b" not in ai_review._strip_ansi("\x1b[2K**判定**: 【✅ APPROVE】")
    cleaned = ai_review._sanitize_review_output(
        "Installing...\n**判定**: 【✅ APPROVE】\n**要約**: ok\nTools: read, bash\n╰───",
        "oc_sk_test_123",
    )
    assert "Installing" not in cleaned
    assert "Tools:" not in cleaned
    assert "╰" not in cleaned
    assert "**要約**: ok" in cleaned
    cleaned_with_blank = ai_review._sanitize_review_output(
        "**判定**: 【✅ APPROVE】\n**要約**: ok\n\nTools: read, bash", ""
    )
    assert "Tools:" not in cleaned_with_blank
    for log_line in ("╭────", "│ tool output", "╰────", "Tools: bash"):
        trimmed = ai_review._sanitize_review_output(
            f"**判定**: 【✅ APPROVE】\n**要約**: ok\n\n{log_line}", ""
        )
        assert log_line not in trimmed
        assert "**要約**: ok" in trimmed


def _run_main_opencode(
    tmp_path,
    monkeypatch,
    additional_context=None,
    *,
    model_key="opencode/deepseek-v4.1-flash-free",
    opencode_key="secret",
    opencode_error=None,
    gemini_error=None,
    openrouter_keys=("or-key",),
):
    """OpenCode プライマリを main() レベルで再現する。"""
    _set_review_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MODEL_KEY", model_key)
    if additional_context is None:
        monkeypatch.delenv("ADDITIONAL_CONTEXT", raising=False)
    else:
        monkeypatch.setenv("ADDITIONAL_CONTEXT", additional_context)
    if opencode_key is None:
        monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENCODE_API_KEY", opencode_key)

    oc_response = ai_review.OpenCodeResponse(text="OpenCode 本文")

    def fake_opencode(*args, **kwargs):
        if opencode_error is not None:
            raise opencode_error
        return oc_response, "high （既定）"

    gemini_response = _FakeResponse("Gemini 本文")
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(ai_review, "_collect_gemini_keys", return_value=["key"]))
        stack.enter_context(
            mock.patch.object(
                ai_review, "_collect_openrouter_keys", return_value=list(openrouter_keys)
            )
        )
        stack.enter_context(
            mock.patch.object(ai_review.subprocess, "check_output", return_value=diff.encode())
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_pr_metadata", return_value=""))
        stack.enter_context(
            mock.patch.object(ai_review, "_fetch_pr_comments", return_value=("", None, None))
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_file_contents", return_value=""))
        oc = stack.enter_context(
            mock.patch.object(ai_review, "_generate_with_opencode", side_effect=fake_opencode)
        )
        gc = stack.enter_context(
            mock.patch.object(
                ai_review,
                "_generate_with_model_chain",
                return_value=(
                    (None, None, None, None, gemini_error)
                    if gemini_error
                    else (
                        gemini_response,
                        "gemini-4-hydrogen",
                        {
                            "name": "gemini-4-hydrogen",
                            "input_cost_per_1m": 1.50,
                            "output_cost_per_1m": 7.50,
                            "max_diff_chars": 2000000,
                            "thinking_level": "HIGH",
                        },
                        None,
                        None,
                    )
                ),
            )
        )
        orp = stack.enter_context(
            mock.patch.object(
                ai_review,
                "_run_openrouter_pass",
                return_value=(
                    ai_review.OpenRouterResponse(text="OR 本文"),
                    "openrouter/free",
                    "high",
                    None,
                ),
            )
        )
        stack.enter_context(
            mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0))
        )
        ai_review.main()
    return oc, gc, orp, (tmp_path / "review.md").read_text(encoding="utf-8")


def test_main_opencode_success_does_not_call_other_providers(tmp_path, monkeypatch):
    oc, gc, orp, review = _run_main_opencode(tmp_path, monkeypatch)
    assert oc.call_count == 1
    assert gc.call_count == 0
    assert orp.call_count == 0
    assert "OpenCode 本文" in review
    assert "high （既定）" in review
    assert "追加コスト: $0" in review
    assert "取得できませんでした" not in review
    # 配線検証: OpenCode primary _generate_with_opencode に start_time/reserve_seconds を渡す
    assert oc.call_args.kwargs["start_time"] is not None
    assert oc.call_args.kwargs["reserve_seconds"] == (
        ai_review.OPENROUTER_TIMEOUT + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )


def test_main_paid_opencode_model_does_not_report_zero_cost(tmp_path, monkeypatch):
    """有料モデルでは実行情報に $0（無料モデル）と表示しない。"""
    oc, gc, orp, review = _run_main_opencode(
        tmp_path, monkeypatch, model_key="opencode-go/deepseek-v4.1-flash"
    )
    assert oc.call_count == 1
    assert gc.call_count == 0
    assert "有料モデル" in review
    assert "0.15" in review
    assert "$0（無料モデル）" not in review


def test_main_opencode_failure_falls_back_to_gemini(tmp_path, monkeypatch):
    oc, gc, orp, review = _run_main_opencode(
        tmp_path, monkeypatch, opencode_error=RuntimeError("CLI unavailable")
    )
    assert oc.call_count == 1
    assert gc.call_count == 1
    assert gc.call_args.kwargs["reserve_seconds"] == (
        ai_review.OPENROUTER_TIMEOUT + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )
    assert orp.call_count == 0
    assert "Gemini 本文" in review
    assert "OpenCode 失敗 → Gemini チェーン" in review


def test_main_opencode_failure_then_gemini_failure_falls_back_to_openrouter(
    tmp_path, monkeypatch
):
    """OpenCode 失敗 -> Gemini 全滅 -> OpenRouter の 3 段連鎖を担保する。"""
    oc, gc, orp, review = _run_main_opencode(
        tmp_path,
        monkeypatch,
        opencode_error=RuntimeError("CLI unavailable"),
        gemini_error=Exception("Gemini exhausted"),
    )
    assert oc.call_count == 1
    assert gc.call_count == 1
    assert orp.call_count == 1
    assert "OR 本文" in review
    assert "reasoning: high （既定）" in review


def test_main_insufficient_budget_skips_all_providers(tmp_path, monkeypatch):
    """残時間が無ければ全 provider を飛ばし、失敗レビューを投稿して警告として成功終了する。"""
    monkeypatch.setattr(ai_review, "JOB_TIMEOUT_SECONDS", 1.0)
    with pytest.raises(SystemExit) as excinfo:
        _run_main_opencode(
            tmp_path,
            monkeypatch,
            gemini_error=ai_review.GeminiChainBudgetExceeded(),
        )
    assert excinfo.value.code == 0
    failure_text = (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "生成に失敗しました" in failure_text
    assert "OpenCode 予算不足" in failure_text
    assert "Gemini 予算不足" in failure_text


def test_main_opencode_without_key_falls_back_to_helium(tmp_path, monkeypatch):
    oc, gc, orp, review = _run_main_opencode(tmp_path, monkeypatch, opencode_key=None)
    assert oc.call_count == 0
    assert gc.call_count == 1
    assert gc.call_args.args[0][0][0] == "helium"
    assert gc.call_args.kwargs["reserve_seconds"] == (
        ai_review.OPENROUTER_TIMEOUT + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )
    assert "Gemini 本文" in review


def test_main_opencode_without_key_or_openrouter_reserves_post_margin_only(
    tmp_path, monkeypatch
):
    oc, gc, orp, review = _run_main_opencode(
        tmp_path, monkeypatch, opencode_key=None, openrouter_keys=()
    )
    assert oc.call_count == 0
    assert gc.call_count == 1
    assert gc.call_args.kwargs["reserve_seconds"] == ai_review.POST_FALLBACK_MARGIN_SECONDS
    assert orp.call_count == 0
    assert "Gemini 本文" in review


def test_main_rejects_unsafe_opencode_model_from_comment(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as excinfo:
        _run_main_opencode(
            tmp_path,
            monkeypatch,
            "@gemini-cli /quick-review --model opencode/../evil",
        )
    assert excinfo.value.code == 1


def test_main_allows_undeclared_opencode_model_from_comment(tmp_path, monkeypatch):
    """事前定義のない opencode モデルもコメントから指定できる。"""
    oc, _, _, review = _run_main_opencode(
        tmp_path, monkeypatch, "@gemini-cli /quick-review --model opencode/future-model"
    )
    assert oc.call_count == 1
    assert oc.call_args.args[0] == "opencode/future-model"
    assert "OpenCode 本文" in review


def test_main_rejects_unsafe_comment_options_without_truncation(tmp_path, monkeypatch):
    """--model / --effort の途中切り詰めで危険文字列が通らないようにする。"""
    with pytest.raises(SystemExit) as excinfo:
        _run_main_opencode(
            tmp_path,
            monkeypatch,
            "@gemini-cli /quick-review --model opencode/evil;rm",
        )
    assert excinfo.value.code == 1
    with pytest.raises(SystemExit) as excinfo:
        _run_main_opencode(
            tmp_path,
            monkeypatch,
            "@gemini-cli /quick-review --effort high;rm",
        )
    assert excinfo.value.code == 1


def test_generate_with_opencode_redacts_api_key(monkeypatch):
    """CLI stdout にキーが混入しても PR コメントへ出さない。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_test_123")
    stdout = "Installing...\n**判定**: 【✅ APPROVE】\n**要約**: key=oc_sk_test_123\n"
    monkeypatch.setattr(
        ai_review, "_run_opencode_subprocess",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=""),
    )
    info = _prod_model_config()["opencode-hy4-free"]
    resp, _ = _generate_with_opencode("opencode/hy4-flash-free", "p", "s", None, info)
    assert "oc_sk_test_123" not in resp.text
    assert "[REDACTED]" in resp.text
    assert "Installing..." not in resp.text


def test_generate_with_opencode_retries_transient_failure(monkeypatch):
    """429/5xx 等の一時失敗は 1 回だけ、縮小プロンプトと降格 variant で再試行する。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    transient = mock.Mock(returncode=1, stderr="HTTP 429 rate limit", stdout="")
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: 問題なし\n", stderr=""
    )
    seen = []
    run = mock.Mock(
        side_effect=_capturing_opencode_run([transient, success], seen)
    )
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", run)
    sleep = mock.Mock()
    monkeypatch.setattr(ai_review.time, "sleep", sleep)

    info = _prod_model_config()["opencode-deepseek-free"]
    resp, _ = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", "x" * 2000, "s", None, info
    )
    assert "**判定**" in resp.text
    assert resp._retry_count == 1
    assert resp.prompt_shrunk is True
    assert run.call_count == 2
    assert seen[1][0].endswith("#low")
    assert seen[1][1] == "x" * 1000
    sleep.assert_called_once_with(ai_review.OPENCODE_RETRY_DELAY)


def test_single_line_truncate_strips_newlines():
    assert ai_review._single_line_truncate("line1\nline2\rline3") == "line1 line2 line3"


def test_workflow_command_safe_escapes_percent_and_newlines():
    assert (
        ai_review._workflow_command_safe("100% done\nnext\rline")
        == "100%25 done next line"
    )
    # 既にエスケープ済みに見える文字列も % を二重化して注入を防ぐ。
    assert ai_review._workflow_command_safe("x%0Ay") == "x%250Ay"


def _run_main_default_priority(
    tmp_path,
    monkeypatch,
    *,
    gemini_error=None,
    opencode_error=None,
    openrouter_failure=False,
    openrouter_error=None,
    existing_comment=None,
    existing_failure=None,
    openrouter_keys=None,
    real_gemini_chain=False,
    or_calls=None,
):
    """既定（Gemini -> Go DeepSeek -> 無料 DeepSeek -> OpenRouter）の連鎖を再現する。

    ``openrouter_keys=None`` で既定の 1 キーの挙動、``[]`` でキーなしの挙動を切り替える。
    """
    _set_review_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MODEL_KEY", "hydrogen")
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.delenv("ADDITIONAL_CONTEXT", raising=False)

    errors = (
        list(opencode_error)
        if isinstance(opencode_error, (list, tuple))
        else [opencode_error]
    )

    def fake_opencode(*args, **kwargs):
        if errors:
            err = errors.pop(0)
            if isinstance(err, ai_review.OpenCodeResponse):
                return err, "high （既定）"
            if err is not None:
                raise err
        return ai_review.OpenCodeResponse(text="OpenCode 本文"), "high （既定）"

    gemini_result = (
        (None, None, None, None, gemini_error)
        if gemini_error
        else (_FakeResponse("Gemini 本文"), "gemini-4-hydrogen", {"name": "gemini-4-hydrogen"}, None, None)
    )
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(ai_review, "_collect_gemini_keys", return_value=["key"]))
        stack.enter_context(
            mock.patch.object(
                ai_review,
                "_collect_openrouter_keys",
                return_value=list(openrouter_keys) if openrouter_keys is not None else ["or-key"],
            )
        )
        stack.enter_context(
            mock.patch.object(ai_review.subprocess, "check_output", return_value=diff.encode())
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_pr_metadata", return_value=""))
        stack.enter_context(
            mock.patch.object(
                ai_review,
                "_fetch_pr_comments",
                return_value=("", existing_comment, existing_failure),
            )
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_file_contents", return_value=""))
        if real_gemini_chain:
            gc = None
        else:
            gc = stack.enter_context(
                mock.patch.object(
                    ai_review, "_generate_with_model_chain", return_value=gemini_result
                )
            )
        oc = stack.enter_context(
            mock.patch.object(ai_review, "_generate_with_opencode", side_effect=fake_opencode)
        )
        or_result = (
            (
                None,
                None,
                None,
                openrouter_error
                if openrouter_error is not None
                else Exception("OpenRouter exhausted"),
            )
            if openrouter_failure
            else (
                ai_review.OpenRouterResponse(text="OR 本文"),
                "openrouter/free",
                "high",
                None,
            )
        )
        if or_calls is not None:

            def fake_or(*args, **kwargs):
                or_calls.append((args, kwargs))
                return or_result

            orp = stack.enter_context(
                mock.patch.object(ai_review, "_run_openrouter_pass", side_effect=fake_or)
            )
        else:
            orp = stack.enter_context(
                mock.patch.object(ai_review, "_run_openrouter_pass", return_value=or_result)
            )
        stack.enter_context(
            mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0))
        )
        ai_review.main()
    return gc, oc, orp, (tmp_path / "review.md").read_text(encoding="utf-8")


def test_default_priority_gemini_then_go_deepseek(tmp_path, monkeypatch):
    """gemini-3.8-flash 全滅後は Go 版 DeepSeek が先に走る。"""
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path, monkeypatch, gemini_error=Exception("Gemini exhausted")
    )
    assert gc.call_count == 1
    assert oc.call_count == 1
    assert orp.call_count == 0
    assert oc.call_args.args[0] == "opencode-go/deepseek-v4.1-flash"
    assert "OpenCode 本文" in review
    # 配線検証: OpenCode フォールバック _generate_with_opencode に start_time/reserve_seconds を渡す
    assert oc.call_args.kwargs["start_time"] is not None
    assert oc.call_args.kwargs["reserve_seconds"] == (
        ai_review.OPENROUTER_TIMEOUT + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )


def test_default_priority_go_deepseek_failure_then_free_deepseek(tmp_path, monkeypatch):
    """Go 版が失敗したら無料 DeepSeek に落ちる。"""
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path,
        monkeypatch,
        gemini_error=Exception("Gemini exhausted"),
        opencode_error=[RuntimeError("Go key unavailable"), None],
    )
    assert gc.call_count == 1
    assert oc.call_count == 2
    assert [c.args[0] for c in oc.call_args_list] == [
        "opencode-go/deepseek-v4.1-flash",
        "opencode/deepseek-v4.1-flash-free",
    ]
    assert orp.call_count == 0
    assert "OpenCode 本文" in review


def test_default_priority_deepseek_failure_then_openrouter(tmp_path, monkeypatch):
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path,
        monkeypatch,
        gemini_error=Exception("Gemini exhausted"),
        opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
    )
    assert gc.call_count == 1
    assert oc.call_count == 2
    assert orp.call_count == 1
    assert "OR 本文" in review
    assert "openrouter/free" in review
    assert "opencode-go/deepseek-v4.1-flash 失敗" in review
    assert "opencode/deepseek-v4.1-flash-free 失敗" in review


def test_default_priority_second_model_shrunk_only_within_reduced_budget(
    tmp_path, monkeypatch
):
    """初回失敗で残時間が満額予算未満でも、2 番目は縮小単回で到達できる。"""
    monkeypatch.setattr(
        ai_review,
        "_time_left_seconds",
        mock.Mock(side_effect=[1000, 1000, 400, 400, 400]),
    )
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path,
        monkeypatch,
        gemini_error=Exception("Gemini exhausted"),
        opencode_error=[
            RuntimeError("Go failed"),
            ai_review.OpenCodeResponse(text="OpenCode 本文", prompt_shrunk=True),
        ],
    )
    assert gc.call_count == 1
    assert oc.call_count == 2
    assert oc.call_args_list[0].kwargs.get("shrunk_only", False) is False
    assert oc.call_args_list[1].kwargs["shrunk_only"] is True
    assert orp.call_count == 0
    assert "OpenCode 本文" in review
    assert "OpenCode 予算不足" not in review
    assert "切り詰められました" in review


def test_all_providers_fail_still_publishes_review(tmp_path, monkeypatch, capsys):
    """全プロバイダ失敗でも review.md に失敗レビューを残し、警告として成功終了する。"""
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
        )
    assert excinfo.value.code == 0
    failure_review = (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "生成に失敗しました" in failure_review
    assert "opencode/deepseek-v4.1-flash-free 失敗" in failure_review
    assert "最後のプロバイダエラー: `OpenRouter exhausted`" in failure_review
    out = capsys.readouterr().out
    assert "::warning::AI review skipped" in out


def test_redact_secret_text_masks_all_configured_secrets():
    """失敗理由の表示から重複・部分一致を含む設定済みシークレットをすべてマスクする。"""
    text = "auth failed: abcdef / abc / key1 / key1"
    assert (
        ai_review._redact_secret_text(
            text, ["abc", "abcdef", "key1", "key1", ""]
        )
        == "auth failed: [REDACTED] / [REDACTED] / [REDACTED] / [REDACTED]"
    )
    # 置換結果 [REDACTED] の一部に一致するシークレットがあっても再置換しない。
    assert ai_review._redact_secret_text("abcdef", ["abcdef", "ED"]) == "[REDACTED]"
    # 空白のみの値は本文中の空白を置換しない。
    assert ai_review._redact_secret_text("a b c", ["   ", "\t"]) == "a b c"


def test_markdown_inline_code_handles_backticks_and_padding():
    """インラインコード化でバッククォートを動的に増やし、端の空白を保つ。"""
    assert (
        ai_review._markdown_inline_code("@user [x](https://example.com)")
        == "`@user [x](https://example.com)`"
    )
    assert ai_review._markdown_inline_code("a `b` c") == "``a `b` c``"
    assert ai_review._markdown_inline_code("`lead") == "`` `lead ``"
    assert ai_review._markdown_inline_code(" a ") == "`  a  `"
    assert ai_review._markdown_inline_code(" ") == "` `"
    assert ai_review._markdown_inline_code("   ") == "`   `"
    assert ai_review._markdown_inline_code("") == ""


def test_all_providers_fail_redacts_secrets_in_review_and_warning(
    tmp_path, monkeypatch, capsys
):
    """全プロバイダ失敗時の失敗理由で設定済みキーを本文・ログの両方でマスクする。"""
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            openrouter_error=Exception("auth failed 100%: or-key / secret"),
        )
    assert excinfo.value.code == 0
    failure_review = (tmp_path / "review.md").read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "or-key" not in failure_review
    assert "secret" not in failure_review
    assert "auth failed 100%: [REDACTED] / [REDACTED]" in failure_review
    assert "100%25" not in failure_review
    assert "[REDACTED]" in failure_review
    assert "::warning::Last provider error:" in out
    assert "or-key" not in out
    assert "secret" not in out
    assert "100%25" in out
    assert "[REDACTED]" in out


def test_all_providers_fail_wraps_failure_detail_in_inline_code(
    tmp_path, monkeypatch, capsys
):
    """失敗理由の HTML / Markdown 記法をインラインコード内に閉じ込める。"""
    detail = "@user <b>boom</b> `tick` [x](https://example.com)"
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            openrouter_error=Exception(detail),
        )
    assert excinfo.value.code == 0
    failure_review = (tmp_path / "review.md").read_text(encoding="utf-8")
    expected_code = f"``{detail}``"
    assert f"最後のプロバイダエラー: {expected_code}" in failure_review
    out = capsys.readouterr().out
    assert detail in out


def test_all_providers_fail_redacts_secret_across_truncation_boundary(
    tmp_path, monkeypatch, capsys
):
    """1000 文字境界をまたぐシークレットでも部分文字列を本文・ログに残さない。"""
    long_error = "x" * 998 + "or-key"
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            openrouter_error=Exception(long_error),
        )
    assert excinfo.value.code == 0
    failure_review = (tmp_path / "review.md").read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "or-k" not in failure_review
    assert "or-key" not in failure_review
    assert "x" * 998 + "[R" in failure_review
    assert "or-k" not in out
    assert "or-key" not in out
    assert "x" * 998 + "[R" in out


@pytest.mark.parametrize("empty_error", ["", "   ", " " * 1001 + "boom"])
def test_all_providers_fail_omits_blank_error_detail(
    tmp_path, monkeypatch, capsys, empty_error
):
    """最後のプロバイダエラーが空・空白のみ（切り詰め後を含む）なら見出し行と警告ログを出さない。"""
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            openrouter_error=Exception(empty_error),
        )
    assert excinfo.value.code == 0
    failure_review = (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "最後のプロバイダエラー" not in failure_review
    out = capsys.readouterr().out
    assert "::warning::Last provider error:" not in out


def test_all_providers_fail_and_publish_failed_exits_1(tmp_path, monkeypatch, capsys):
    """失敗レビューすら投稿できない場合は失敗終了する（published=False）。"""

    def failed_publish(text, repo, pr, existing):
        (tmp_path / "review.md").write_text(text, encoding="utf-8")
        return False

    monkeypatch.setattr(ai_review, "_publish_review", failed_publish)
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
        )
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "::error::Failed to publish the failure review comment" in out
    assert "::warning::AI review skipped" not in out
    assert "see the failure comment on the PR" not in out


def test_openrouter_fallback_budget_trims_models_and_attempts(
    tmp_path, monkeypatch
):
    """既定予算 300 のまま残時間が少ない時だけパス・モデル・試行を削る。"""
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 100.0)
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path, monkeypatch, gemini_error=Exception("Gemini exhausted")
    )
    assert orp.call_count == 1
    assert orp.call_args.kwargs["max_attempts"] == 1
    # reasoning パスを落とし、先頭モデル＋安全網ルーターだけを残す。
    assert orp.call_args.args[4] is None
    assert orp.call_args.args[0] == ["openrouter/free"]
    assert "OR 本文" in review
    assert "OpenCode 予算不足 → OpenRouter" in review


@pytest.mark.parametrize(("time_left", "expected_budget"), [(600.0, 300.0), (200.0, 170.0)])
def test_main_openrouter_fallback_passes_total_budget_seconds(
    tmp_path, monkeypatch, time_left, expected_budget
):
    """main の OpenRouter フォールバックは or_budget を総予算として渡す。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_FALLBACK_BUDGET", 300.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: time_left)
    or_calls = []
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            or_calls=or_calls,
        )
    assert excinfo.value.code == 0
    assert len(or_calls) == 1
    assert or_calls[0][1]["budget_seconds"] == expected_budget


def test_opencode_budget_exhausted_without_openrouter_keys_reports_timeout_end(
    tmp_path, monkeypatch
):
    """OR キー無しで OpenCode 予算が尽きたら「→ 終了」になり OR ブロックに入らない。"""
    or_calls = []
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 100.0)
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            openrouter_keys=[],
            or_calls=or_calls,
        )
    assert excinfo.value.code == 0
    assert or_calls == []
    review = (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "OpenCode 予算不足 → 終了" in review
    assert "→ OpenRouter" not in review
    assert "生成に失敗しました" in review


def test_effort_off_keeps_model_and_skips_reasoning_with_full_budget(
    tmp_path, monkeypatch
):
    """モデル 1 件固定・予算充足なら reasoning を送らず削減もしない。"""
    run_pass, seen, review = _run_main_gemini_to_openrouter(
        tmp_path, monkeypatch, "@gemini-cli /quick-review --effort off"
    )
    assert len(run_pass.call_args.args[0]) == 1  # テスト用に 1 モデルへ絞っている
    assert seen == [None]
    assert "reasoning: " not in review


def test_openrouter_max_attempts_limits_retries(monkeypatch):
    """max_attempts=1 なら 429 でも 1 回で打ち切る。"""
    resp = _openrouter_status_mock(429, "rate limit")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(Exception, match="OpenRouter API Error 429"):
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["key"], max_attempts=1
            )
        assert post.call_count == 1
        post.reset_mock()
        with pytest.raises(Exception, match="OpenRouter API Error 429"):
            ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["key"])
        assert post.call_count == ai_review.MAX_ATTEMPTS


def test_build_review_prompt_respects_model_diff_limit():
    """フォールバック先の上限で差分が切り詰められる。"""
    prompt, truncated = ai_review._build_review_prompt(
        "meta", "comments", "files", "previous", "x" * 600000, 500000
    )
    marker = ai_review._DIFF_TRUNCATION_MARKER
    assert truncated
    assert "x" * (500000 - len(marker)) in prompt
    assert "x" * 500000 not in prompt
    assert marker in prompt


def test_build_review_prompt_total_budget_bounds_prompt():
    """頭が大きくても見出しと差分の一部が残り、総量は総量予算内に収まる。"""
    prompt, truncated = ai_review._build_review_prompt(
        "meta", "c" * 400000, "f" * 200000, "previous", "x" * 600000, 400000
    )
    assert truncated
    assert len(prompt) <= ai_review.PROMPT_TOTAL_CHAR_BUDGET
    assert "【差分 (diff)】" in prompt
    assert "x" * 1000 in prompt
    assert "【前回のレビュー結果】" in prompt
    assert "previous" in prompt


def test_build_review_prompt_total_budget_exact_boundary():
    """頭がちょうど残量予算のケースでも総量を超えず、切り詰め扱いにならない。"""
    heading_len = len("---\n【差分 (diff)】\n")
    desired = 1000
    base, _ = ai_review._build_review_prompt("meta", "c", "files", "previous", "", 400000)
    base_pre_len = len(base) - heading_len - 1
    target_pre_len = ai_review.PROMPT_TOTAL_CHAR_BUDGET - desired - heading_len - 1
    comments = "c" * (target_pre_len - base_pre_len + 1)
    prompt, truncated = ai_review._build_review_prompt(
        "meta", comments, "files", "previous", "x" * desired, 400000
    )
    assert not truncated
    assert len(prompt) == ai_review.PROMPT_TOTAL_CHAR_BUDGET


def test_build_review_prompt_truncates_file_contents_before_previous_review():
    """頭が超過する場合はファイル全文から削り、前回レビューを全文保持する。"""
    previous = "PREVIOUS-REVIEW-" + "p" * 3000
    prompt, truncated = ai_review._build_review_prompt(
        "meta", "c" * 5000, "f" * 200000, previous, "x" * 600000, 400000
    )
    assert truncated
    assert len(prompt) <= ai_review.PROMPT_TOTAL_CHAR_BUDGET
    assert "【変更ファイルの全文】" in prompt
    assert "【前回のレビュー結果】" in prompt
    assert previous in prompt
    assert "【差分 (diff)】" in prompt


def test_build_review_prompt_partially_truncates_previous_review():
    """ファイル全文だけでは収まらない場合は前回レビューを見出し付きで部分保持する。"""
    previous = "PREVIOUS-REVIEW-" + "p" * 3000
    prompt, truncated = ai_review._build_review_prompt(
        "meta", "c" * 198000, "f" * 1000, previous, "x" * 600000, 400000
    )
    files_header = "【変更ファイルの全文】（差分では省略された文脈を確認するための参考情報）\n"
    marker = ai_review._PROMPT_TRUNCATION_MARKER
    assert truncated
    assert len(prompt) <= ai_review.PROMPT_TOTAL_CHAR_BUDGET
    assert files_header + marker in prompt
    assert "【前回のレビュー結果】\nPREVIOUS-REVIEW-" in prompt
    assert "p" * 100 in prompt
    assert "p" * 2000 not in prompt
    assert marker in prompt


def test_build_review_prompt_total_budget_with_oversized_or_negative_max_diff():
    """上限設定が総量予算を超える／負数でも総量は予算内に収まる。"""
    prompt, _ = ai_review._build_review_prompt(
        "meta", "comments", "files", "previous", "x" * 800000, 700000
    )
    assert len(prompt) <= ai_review.PROMPT_TOTAL_CHAR_BUDGET
    prompt_neg, _ = ai_review._build_review_prompt(
        "meta", "comments", "files", "previous", "x" * 1000, -5
    )
    assert len(prompt_neg) <= ai_review.PROMPT_TOTAL_CHAR_BUDGET
    assert "x" * 10 not in prompt_neg


def test_truncate_diff_under_limit_unchanged():
    """上限内なら差分はそのまま返る。"""
    diff = "diff --git a/a.py b/a.py\n+x\n"
    assert ai_review._truncate_diff(diff, 1000) == diff
    assert ai_review._truncate_diff(diff, 0) == ""


def test_truncate_diff_allocates_per_file():
    """後半ファイルが丸ごと消えず、小さいファイルは全文保持される。"""
    def chunk(name, ch, n):
        return f"diff --git a/{name} b/{name}\n" + ch * n + "\n"

    diff = chunk("a.py", "a", 1000) + chunk("b.py", "b", 1000) + chunk("c.py", "c", 10)
    out = ai_review._truncate_diff(diff, 300)
    assert len(out) <= 300
    assert "diff --git a/a.py b/a.py\n" in out
    assert "diff --git a/b.py b/b.py\n" in out
    assert "c" * 10 in out
    assert out.count("以下省略") == 2
    assert out.index("a.py") < out.index("b.py") < out.index("c.py")


def test_truncate_diff_single_chunk_marker_and_tiny_limit():
    """境界なし差分はマーカー付き先頭切り。上限がマーカー以下の場合は裸の先頭切り。"""
    diff = "x" * 1000
    marker = ai_review._DIFF_TRUNCATION_MARKER
    assert ai_review._truncate_diff(diff, 100) == "x" * (100 - len(marker)) + marker
    assert ai_review._truncate_diff(diff, 5) == diff[:5]


def test_truncate_diff_exact_limit_and_crlf():
    """ちょうど上限では不変。CRLF 差分でもヘッダが保持される。"""
    diff = "diff --git a/a.py b/a.py\r\n+x\r\n"
    assert ai_review._truncate_diff(diff, len(diff)) == diff
    big = diff + "diff --git a/b.py b/b.py\r\n" + "y" * 500 + "\r\n"
    out = ai_review._truncate_diff(big, 120)
    assert len(out) <= 120
    assert "diff --git a/a.py b/a.py\r\n" in out
    assert "diff --git a/b.py b/b.py\r\n" in out


def test_truncate_diff_preamble_and_placeholder_preserved():
    """先頭 preamble と lock 注記行は切り詰め時も全文残る。"""
    placeholder = "[注: `package-lock.json` は 変更 されました]\n"
    diff = (
        "preamble line\n"
        + placeholder
        + "diff --git a/a.py b/a.py\n" + "a" * 1000 + "\n"
        + "diff --git a/b.py b/b.py\n" + "b" * 1000 + "\n"
    )
    out = ai_review._truncate_diff(diff, 300)
    assert len(out) <= 300
    assert "preamble line\n" in out
    assert placeholder in out
    assert "diff --git a/a.py b/a.py\n" in out
    assert "diff --git a/b.py b/b.py\n" in out
    assert out.index("package-lock.json") < out.index("a.py") < out.index("b.py")
    # 小さな上限でも placeholder と最初の diff ヘッダは全文保持される。
    out200 = ai_review._truncate_diff(diff, 200)
    assert len(out200) <= 200
    assert placeholder in out200
    assert "diff --git a/a.py b/a.py\n" in out200


def test_truncate_diff_headers_exceed_limit_falls_back():
    """ヘッダ合計が上限を超える場合は先頭切りに戻る。"""
    diff = (
        "diff --git a/a.py b/a.py\n" + "a" * 100 + "\n"
        + "diff --git a/b.py b/b.py\n" + "b" * 100 + "\n"
    )
    assert ai_review._truncate_diff(diff, 10) == diff[:10]


def test_failure_review_does_not_overwrite_existing_comment(
    tmp_path, monkeypatch
):
    """生成全滅時は既存レビューを上書きせず、失敗レビューを別投稿し警告として成功終了する。"""
    published = {}

    def fake_publish(text, repo, pr, existing):
        published["existing"] = existing
        (tmp_path / "review.md").write_text(text, encoding="utf-8")
        return True

    old_failure = {"id": 2, "body": "古い失敗レビュー"}
    monkeypatch.setattr(ai_review, "_publish_review", fake_publish)
    with pytest.raises(SystemExit) as excinfo:
        _run_main_default_priority(
            tmp_path,
            monkeypatch,
            gemini_error=Exception("Gemini exhausted"),
            opencode_error=[RuntimeError("Go failed"), RuntimeError("Free failed")],
            openrouter_failure=True,
            existing_comment={"id": 1, "body": "既存の正常レビュー"},
            existing_failure=old_failure,
        )
    assert excinfo.value.code == 0
    assert published["existing"] == old_failure  # 失敗レビュー同士は PATCH で更新
    failure_text = (tmp_path / "review.md").read_text(encoding="utf-8")
    assert "生成に失敗しました" in failure_text
    assert ai_review.FAILURE_MARKER in failure_text


def test_opencode_budget_reserves_post_and_openrouter_margin():
    """OpenCode 予算に投稿用と OpenRouter 最低試行分が含まれることを直接検証。"""
    expected_with_keys = (
        ai_review.OPENCODE_ATTEMPT_BUDGET
        + 2 * ai_review.OPENROUTER_TIMEOUT
        + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )
    assert ai_review._opencode_budget(["k1", "k2"]) == expected_with_keys
    assert ai_review._opencode_budget([]) == (
        ai_review.OPENCODE_ATTEMPT_BUDGET + ai_review.POST_FALLBACK_MARGIN_SECONDS
    )


@pytest.mark.parametrize(
    ("opencode_possible", "openrouter_possible", "expected"),
    [
        (True, True, 500.0),
        (True, False, 500.0),
        (False, True, 70.0),
        (False, False, ai_review.POST_FALLBACK_MARGIN_SECONDS),
    ],
)
def test_gemini_chain_reserve_seconds_prefers_available_fallback(
    opencode_possible, openrouter_possible, expected
):
    """連鎖後に残す予算は OpenCode 優先、次に OpenRouter、無ければ投稿予備のみ。"""
    assert (
        ai_review._gemini_chain_reserve_seconds(
            opencode_fallback_possible=opencode_possible,
            openrouter_fallback_possible=openrouter_possible,
            opencode_budget=500.0,
            openrouter_min_budget=70.0,
        )
        == expected
    )


def test_openrouter_budget_counts_all_models(tmp_path, monkeypatch):
    """3 モデル分の予算が無い場合は安全網ルーター 1 件に削る。"""
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 330.0)
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path, monkeypatch, gemini_error=Exception("Gemini exhausted")
    )
    assert orp.call_count == 1
    assert orp.call_args.args[0] == ["openrouter/free"]
    assert "OR 本文" in review


def test_openrouter_attempts_handles_zero_timeout(monkeypatch):
    """OPENROUTER_TIMEOUT=0 でもゼロ除算しない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.0)
    assert ai_review._openrouter_attempts(300, 1, 2) >= 1


@pytest.mark.parametrize(
    ("budget", "key_count", "pass_count", "model_count", "expected"),
    [
        (184, 1, 1, 1, 1),  # 境界 -1: (60+125) - 1 = 184、1 には丸められる
        (185, 1, 1, 1, 1),  # 境界: (60+125)*1 = 185、ちょうど 1 回
        (300, 1, 1, 1, 1),  # 割り切れない: 300 // 185 = 1、余り 115
        (365, 1, 1, 1, 1),  # 割り切れない: 365 // 185 = 1
        (370, 1, 1, 1, 2),  # 境界: (60+125)*2 = 370、ちょうど 2 回
        (300, 2, 1, 1, 1),  # key_count スケーリング: per_round=120, +125 = 245、300//245=1
        (600, 1, 2, 1, 1),  # pass_count スケーリング: per_round=120, +250 = 370、600//370=1
        (300, 0, 0, 0, 1),  # ゼロ値は max(1, ...) で下限まで丸める
    ],
)
def test_openrouter_attempts_includes_backoff(
    monkeypatch, budget, key_count, pass_count, model_count, expected
):
    """429 バックオフを含めた見積もりで試行回数が抑えられる（具体値で assert）。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60)
    monkeypatch.setattr(ai_review, "RETRY_MAX_DELAY_429", 120)
    assert ai_review._openrouter_attempts(budget, key_count, pass_count, model_count) == expected


def test_openrouter_attempts_backoff_boundary_exact_divide(monkeypatch):
    """ちょうど割り切れる予算ではその商が返り、1 未満なら 1 に丸める。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60)
    monkeypatch.setattr(ai_review, "RETRY_MAX_DELAY_429", 120)
    per_round = 185
    budget = per_round * 2
    assert ai_review._openrouter_attempts(budget, 1, 1, 1) == 2
    assert ai_review._openrouter_attempts(per_round - 1, 1, 1, 1) == 1


def test_openrouter_attempts_key_count_scaling(monkeypatch):
    """キー数を増やすと 1 試行あたりの見積もりが増え、試行回数が減る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60)
    monkeypatch.setattr(ai_review, "RETRY_MAX_DELAY_429", 120)
    one_key = ai_review._openrouter_attempts(1000, 1, 1, 1)
    three_keys = ai_review._openrouter_attempts(1000, 3, 1, 1)
    assert one_key == 5
    assert three_keys == 3
    assert three_keys < one_key


def test_run_openrouter_pass_respects_time_budget(monkeypatch):
    """残時間が予備以下ならモデルを試さず即座に打ち切る。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        return ai_review.OpenRouterResponse(text="ok")

    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 10.0)
    start = datetime.datetime.now()
    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"],
            "p",
            "s",
            ["k"],
            None,
            start_time=start,
            reserve_seconds=30.0,
        )
    assert resp is None
    assert calls == []
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    assert exc.last_error is None


def test_run_openrouter_pass_forwards_budget_kwargs():
    """``_generate_with_openrouter`` へ start_time / reserve_seconds を転送する。"""
    calls = []
    start = datetime.datetime.now()
    seen_kwargs: dict = {}

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        seen_kwargs.update(kwargs)
        return ai_review.OpenRouterResponse(text="ok")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a"],
            "p",
            "s",
            ["k"],
            None,
            max_attempts=3,
            start_time=start,
            reserve_seconds=42.0,
        )
    assert resp is not None and exc is None
    assert calls == ["a"]
    assert seen_kwargs["start_time"] is start
    assert seen_kwargs["reserve_seconds"] == 42.0


def test_run_openrouter_pass_total_budget_is_shared_across_models(monkeypatch):
    """budget_seconds は全モデル・全パスで共有し、尽きたら次モデルを試さない。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    seen: list[float | None] = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        seen.append(kwargs.get("budget_seconds"))
        clock["now"] += 5.0
        raise Exception(f"{model} failed")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"],
            "p",
            "s",
            ["k"],
            "high",
            budget_seconds=3.0,
        )
    assert resp is None and model is None and used_effort is None
    assert seen == [3.0]
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    assert isinstance(exc.last_error, Exception)
    assert "a failed" in str(exc.last_error)


def test_generate_with_openrouter_budget_seconds_caps_wallclock(monkeypatch):
    """ジョブ残時間が長くても budget_seconds で応答取得の壁時超過を打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 600.0)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def hanging_stream(*args, **kwargs):
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        raise AssertionError("stream should have been released")

    started = time.monotonic()
    try:
        with mock.patch("httpx.stream", side_effect=hanging_stream) as stream:
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=datetime.datetime.now(datetime.timezone.utc),
                    max_attempts=1,
                    budget_seconds=0.3,
                )
        assert time.monotonic() - started < 2.0
        assert entered.wait(1.5)
        assert stream.call_count == 1
        assert isinstance(excinfo.value.last_error, TimeoutError)
    finally:
        release.set()
        assert exited.wait(2.0)


def test_run_openrouter_pass_builtin_timeouterror_is_normal_error():
    """ソケット等の builtin ``TimeoutError`` は予算打ち切りではなく通常エラーで次モデルへ。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        raise TimeoutError("socket timeout")

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"], "p", "s", ["k"], None
        )
    assert resp is None
    assert calls == ["a", "b"]
    assert type(exc) is TimeoutError


def test_run_openrouter_pass_budget_exceeded_preserves_last_error(monkeypatch):
    """予算打ち切り時の ``last_error`` が呼び出し側へ保持される。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        raise Exception("429 rate limited")

    def fake_time_left(_start):
        return 200.0 if len(calls) < 1 else 10.0

    start = datetime.datetime.now()
    monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"],
            "p",
            "s",
            ["k"],
            None,
            start_time=start,
            reserve_seconds=30.0,
        )
    assert resp is None
    assert calls == ["a"]
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    assert exc.last_error is not None
    assert "429 rate limited" in str(exc.last_error)


def test_run_openrouter_pass_inner_budget_exceeded_keeps_prior_last_error(monkeypatch):
    """内側の開始直後打ち切り（``last_error=None``）では保持済みのエラーを優先する。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        if len(calls) == 1:
            raise Exception("first model failed")
        raise ai_review.OpenRouterBudgetExceeded(None)

    def fake_time_left(_start):
        # パスゲート側・内側ゲート側ともに「残時間は十分」にして内側の例外だけを踏む。
        return 500.0

    start = datetime.datetime.now()
    monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"],
            "p",
            "s",
            ["k"],
            None,
            start_time=start,
            reserve_seconds=30.0,
        )
    assert resp is None
    assert calls == ["a", "b"]
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    assert isinstance(exc.last_error, Exception)
    assert "first model failed" in str(exc.last_error)


def test_prefer_last_error_unit():
    """集約ラッパーの代表条件を独立に検証する。"""
    prior = ValueError("prior error")
    # 予算打ち切りかつ未保持の場合は prior で包み直す。
    wrapped = ai_review._prefer_last_error(ai_review.OpenRouterBudgetExceeded(None), prior)
    assert isinstance(wrapped, ai_review.OpenRouterBudgetExceeded)
    assert wrapped.last_error is prior
    wrapped_oc = ai_review._prefer_last_error(ai_review.OpenCodeBudgetExceeded(None), prior)
    assert isinstance(wrapped_oc, ai_review.OpenCodeBudgetExceeded)
    assert wrapped_oc.last_error is prior
    # 通常エラーはそのまま返す。
    normal = RuntimeError("x")
    assert ai_review._prefer_last_error(normal, prior) is normal
    # 保持済みの打ち切りは prior で上書きしない。
    held = ai_review.OpenRouterBudgetExceeded(ValueError("held"))
    assert ai_review._prefer_last_error(held, prior) is held
    # prior が無ければ incoming をそのまま返す。
    incoming = ai_review.OpenRouterBudgetExceeded(None)
    assert ai_review._prefer_last_error(incoming, None) is incoming
    # incoming が None ならそのまま返す。
    assert ai_review._prefer_last_error(None, prior) is None


@pytest.mark.parametrize(
    ("left_first", "left_second", "expected_calls"),
    [
        # 等号境界: reserve 30 + リクエスト 60 = 90 ちょうどなら試行できる
        (90.0, 90.0, ["a", "b"]),
        # 1 回目は境界ぴったり、2 回目は 1 未満なら 1 モデルで打ち切る
        (90.0, 89.9, ["a"]),
        # start_time=None はゲートを素通りする
        (None, None, ["a", "b"]),
    ],
)
def test_run_openrouter_pass_stops_when_budget_drops(
    monkeypatch, left_first, left_second, expected_calls
):
    """残時間が境界以下ならモデル試行を打ち切る（等号通過・None 素通り）。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        raise Exception("boom")

    start = datetime.datetime.now()
    if left_first is None:
        with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
            resp, model, used_effort, exc = ai_review._run_openrouter_pass(
                ["a", "b"],
                "p",
                "s",
                ["k"],
                None,
                start_time=None,
                reserve_seconds=30.0,
            )
    else:
        # 第 n 回目の _time_left_seconds 値で分岐する（呼び出し回数に密結合させない）。
        def fake_time_left(_start):
            return left_first if not calls else left_second

        monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
        with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
            resp, model, used_effort, exc = ai_review._run_openrouter_pass(
                ["a", "b"],
                "p",
                "s",
                ["k"],
                None,
                start_time=start,
                reserve_seconds=30.0,
            )
    assert calls == expected_calls
    assert resp is None
    if len(expected_calls) < 2:
        assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    else:
        assert not isinstance(exc, ai_review.OpenRouterBudgetExceeded)


def test_run_openrouter_pass_second_pass_hits_budget(monkeypatch):
    """2 パス目（reasoning なし）に入っても予算不足なら打ち切る。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append((model, reasoning_effort))
        raise Exception("boom")

    def fake_time_left(_start):
        # calls 進捗基準で分岐する（呼び出し回数カウンタに依存させない）。
        return 200.0 if len(calls) < 2 else 10.0

    start = datetime.datetime.now()
    monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"],
            "p",
            "s",
            ["k"],
            "high",
            start_time=start,
            reserve_seconds=30.0,
        )
    # 1 パス目 a,b は失敗し、2 パス目先頭で予算打ち切りへ入る
    assert calls == [("a", "high"), ("b", "high")]
    assert resp is None
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)


def test_generate_with_opencode_budget_boundary_and_none(monkeypatch):
    """left == reserve + OPENCODE_TIMEOUT 等号通過と start_time=None 素通り。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
    )
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", lambda cmd, **kwargs: success)
    info = _prod_model_config()["opencode-deepseek-free"]
    start = datetime.datetime.now()
    # 等号ケース: left == reserve + OPENCODE_TIMEOUT
    monkeypatch.setattr(
        ai_review, "_time_left_seconds", lambda _s: 30.0 + ai_review.OPENCODE_TIMEOUT
    )
    resp, _display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free",
        "p",
        "s",
        None,
        info,
        start_time=start,
        reserve_seconds=30.0,
    )
    assert "**判定**" in resp.text
    # start_time=None はゲートを素通りする
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 0.0)
    resp2, _display2 = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free",
        "p",
        "s",
        None,
        info,
        start_time=None,
        reserve_seconds=30.0,
    )
    assert "**判定**" in resp2.text


def test_generate_with_openrouter_backoff_respects_time_budget(monkeypatch):
    """バックオフ前に対象時間が無ければスリープせず打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    resp = _openrouter_status_mock(429, "rate limit")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    # attempt 開始ゲート（reserve 30 + リクエスト 60 = 90）は通るが、
    # バックオフゲートは残時間では通らない。残時間 90 で attempt 0 の1回だけ呼ばれる。
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 90.0)
    start = datetime.datetime.now()
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=start,
                reserve_seconds=30.0,
            )
        assert post.call_count == 1
        ai_review.time.sleep.assert_not_called()


def test_generate_with_openrouter_backoff_success_when_budget_allows(monkeypatch):
    """残時間に余裕があればバックオフ後に元の 429 で失敗する（スリープする）。"""
    resp = _openrouter_status_mock(429, "rate limit")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 500.0)
    monkeypatch.setattr(ai_review.random, "uniform", lambda *a, **k: 0.0)
    start = datetime.datetime.now()
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(Exception, match="OpenRouter API Error 429"):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=start,
                reserve_seconds=30.0,
            )
        # 1 回目で 429 → バックオフ → 2 回目も 429 … 最終的には全試行で失敗
        assert post.call_count == ai_review.MAX_ATTEMPTS
        ai_review.time.sleep.assert_called()


def test_generate_with_openrouter_backoff_5xx_timeout_when_budget_tight(monkeypatch):
    """5xx でもバックオフ＋次リクエスト分の時間が無ければ打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    resp = _openrouter_status_mock(503, "service unavailable")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    # attempt 開始ゲート（reserve 30 + リクエスト 60 = 90）は通るが、
    # バックオフゲート（90 + delay 5 = 95）は通らない。残時間 90 で打ち切る。
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 90.0)
    start = datetime.datetime.now()
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=start,
                reserve_seconds=30.0,
            )
        assert post.call_count == 1
        ai_review.time.sleep.assert_not_called()


def test_generate_with_openrouter_httpx_wallclock_cutoff(monkeypatch):
    """httpx streaming 受信が遅いと wall-clock 超過で即打ち切りになる。

    datetime 残時間と monotonic を共に進める scripted セマンティクスで、
    deadline 迄は通過・超過後はチャンク単位で切断されることを確認する。
    """
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    data = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    resp = mock.MagicMock()
    resp.status_code = 200
    resp.iter_bytes.return_value = [body[:5], body[5:], body[5:]]
    resp.raise_for_status.return_value = None
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = resp
    ctx.__exit__.return_value = False
    # scripted セマンティクス: monotonic と datetime 残時間が共に 60 -> 0 へ
    # 前進する。呼び出し回数に依存せず、deadline 超過後のチャンクで切断する。
    base_mono = 1000.0
    base_time = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    time_left = {"v": 60.0}
    consumed = 0

    def fake_time_left(_start):
        return time_left["v"]

    def fake_monotonic():
        # monotonic は time_left と同じだけ前進する（残時間 0 なら deadline）。
        return base_mono + (60.0 - time_left["v"])

    def fake_iter_bytes():
        nonlocal consumed
        for chunk in resp.iter_bytes.return_value:
            consumed += 1
            if consumed == 2:
                # 2 チャンク目相当で deadline を迎える: 残時間を 0 に落とす。
                time_left["v"] = 0.0
            yield chunk

    resp.iter_bytes.side_effect = fake_iter_bytes
    monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
    monkeypatch.setattr(ai_review.time, "monotonic", fake_monotonic)
    start = base_time
    with mock.patch("httpx.stream", return_value=ctx) as stream:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded):
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["key"], start_time=start
            )
    assert stream.call_count == 1
    assert consumed == 2
    assert resp.iter_bytes.call_count == 1


def test_generate_with_openrouter_urllib_wallclock_cutoff(monkeypatch):
    """urllib 経路でもチャンク読み受信が wall-clock 超過で即打ち切りになる。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])

    class ChunkedResponse:
        status = 200
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

        def __init__(self):
            self._chunks = [self.body[:4], self.body[4:]]
            self.read_calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            self.read_calls += 1
            if self._chunks:
                # チャンク受信時に deadline（1060）を超える時刻へ進める。
                clock["now"] = 1100.0
                return self._chunks.pop(0)
            return b""

    start = datetime.datetime.now(datetime.timezone.utc)
    chunked = ChunkedResponse()
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch(
            "urllib.request.urlopen", return_value=chunked
        ) as urlopen:
            with pytest.raises(ai_review.OpenRouterBudgetExceeded):
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], start_time=start
                )
            assert urlopen.call_count == 1
            assert chunked.read_calls == 1


def test_generate_with_openrouter_httpx_pre_header_wallclock_cutoff(monkeypatch):
    """応答ヘッダ到着前にブロックしても wall-clock 超過で呼び出し元を打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.3)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def hanging_stream(*args, **kwargs):
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        raise AssertionError("stream should have been released after cutoff")

    started = time.monotonic()
    try:
        with mock.patch("httpx.stream", side_effect=hanging_stream) as stream:
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], max_attempts=1
                )
        assert time.monotonic() - started < 2.0
        assert entered.wait(1.5)
        assert stream.call_count == 1
        assert isinstance(excinfo.value.last_error, TimeoutError)
        assert isinstance(excinfo.value.__cause__, ai_review._WallClockExpired)
    finally:
        release.set()
        assert exited.wait(2.0)


def test_generate_with_openrouter_urllib_pre_header_wallclock_cutoff(monkeypatch):
    """urllib 経路でも応答待ちのブロックを wall-clock 超過で打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.3)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def hanging_urlopen(*args, **kwargs):
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        raise AssertionError("urlopen should have been released after cutoff")

    started = time.monotonic()
    try:
        with mock.patch.dict(sys.modules, {"httpx": None}):
            with mock.patch(
                "urllib.request.urlopen", side_effect=hanging_urlopen
            ) as urlopen:
                with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                    ai_review._generate_with_openrouter(
                        "openrouter/free", "p", "s", ["key"], max_attempts=1
                    )
        assert time.monotonic() - started < 2.0
        assert entered.wait(1.5)
        assert urlopen.call_count == 1
        assert isinstance(excinfo.value.last_error, TimeoutError)
        assert isinstance(excinfo.value.__cause__, ai_review._WallClockExpired)
    finally:
        release.set()
        assert exited.wait(2.0)


def test_run_with_wallclock_returns_value_and_propagates_error():
    """_run_with_wallclock は正常値を返し、worker の例外を再送出する。"""
    assert ai_review._run_with_wallclock(1.0, lambda: 42) == 42

    def fail():
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        ai_review._run_with_wallclock(1.0, fail)

    class Fatal(BaseException):
        pass

    def fatal():
        raise Fatal("fatal")

    with pytest.raises(Fatal, match="fatal"):
        ai_review._run_with_wallclock(1.0, fatal)


def test_run_with_wallclock_times_out_and_cleans_up_worker(monkeypatch):
    """_run_with_wallclock は timeout で _WallClockExpired を送出する。"""
    abandoned: list[threading.Thread] = []
    monkeypatch.setattr(ai_review, "_abandoned_workers", abandoned)
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def block():
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        return 1

    try:
        with pytest.raises(ai_review._WallClockExpired):
            ai_review._run_with_wallclock(0.2, block)
        assert entered.wait(1.5)
    finally:
        release.set()
        assert exited.wait(2.0)
        for worker in list(abandoned):
            worker.join(timeout=1.0)
        abandoned.clear()


def test_run_with_wallclock_timeout_runs_cleanup_and_reaps_within_grace(monkeypatch):
    """タイムアウト時に cleanup が呼ばれ、grace 内に終了した worker は登録されない。"""
    abandoned: list[threading.Thread] = []
    monkeypatch.setattr(ai_review, "_abandoned_workers", abandoned)
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    monkeypatch.setattr(ai_review, "_ABANDONED_WORKER_GRACE_SECONDS", 1.0)
    release = threading.Event()
    cleaned = threading.Event()

    def block():
        release.wait(5.0)
        return 1

    def cleanup():
        cleaned.set()
        release.set()

    with pytest.raises(ai_review._WallClockExpired):
        ai_review._run_with_wallclock(0.05, block, cleanup=cleanup)

    assert cleaned.is_set()
    assert abandoned == []


def test_run_with_wallclock_timeout_cleanup_exception_keeps_timeout(monkeypatch):
    """cleanup が例外を送出しても元のタイムアウトの _WallClockExpired が送出される。"""
    abandoned: list[threading.Thread] = []
    monkeypatch.setattr(ai_review, "_abandoned_workers", abandoned)
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    monkeypatch.setattr(ai_review, "_ABANDONED_WORKER_GRACE_SECONDS", 0.05)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()

    def block():
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()

    def failing_cleanup():
        raise RuntimeError("cleanup failed")

    try:
        with pytest.raises(ai_review._WallClockExpired):
            ai_review._run_with_wallclock(0.05, block, cleanup=failing_cleanup)
        assert entered.is_set()
    finally:
        release.set()
        assert exited.wait(2.0)
        for worker in list(abandoned):
            worker.join(timeout=1.0)
        abandoned.clear()


def test_run_with_wallclock_abandoned_limit_blocks_new_worker(monkeypatch):
    """放棄 worker が上限以上なら新しい worker を起動せず _WallClockExpired を送出する。"""
    release = threading.Event()
    live_workers = [threading.Thread(target=release.wait, daemon=True) for _ in range(2)]
    finished_worker = threading.Thread(target=lambda: None)
    finished_worker.start()
    finished_worker.join(1.0)
    for worker in live_workers:
        worker.start()

    abandoned = [finished_worker, *live_workers]
    monkeypatch.setattr(ai_review, "_abandoned_workers", abandoned)
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    monkeypatch.setattr(ai_review, "_MAX_ABANDONED_WORKERS", 2)
    fn = mock.Mock(return_value=1)

    try:
        with pytest.raises(ai_review._WallClockExpired):
            ai_review._run_with_wallclock(0.05, fn)
        fn.assert_not_called()
    finally:
        release.set()
        for worker in live_workers:
            worker.join(1.0)


def test_run_with_wallclock_propagates_original_traceback_without_context():
    """worker 内の例外フレームを保ったまま再送出し、余計な context 連鎖を抑制する。"""

    def _inner_worker_failure():
        raise ValueError("worker boom")

    def _outer_worker_call():
        _inner_worker_failure()

    with pytest.raises(ValueError, match="worker boom") as excinfo:
        ai_review._run_with_wallclock(1.0, _outer_worker_call)

    frame_names = []
    tb = excinfo.value.__traceback__
    while tb is not None:
        frame_names.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert "_inner_worker_failure" in frame_names
    assert "_outer_worker_call" in frame_names
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True


def test_run_with_wallclock_preserves_worker_cause():
    """worker 内で ``raise ... from cause`` された ``__cause__`` を保持して再送出する。"""
    cause = RuntimeError("root cause")

    def _inner_chained_failure():
        try:
            raise OSError("outer context")
        except OSError:
            raise ValueError("inner") from cause

    with pytest.raises(ValueError, match="inner") as excinfo:
        ai_review._run_with_wallclock(1.0, _inner_chained_failure)

    assert excinfo.value.__cause__ is cause
    assert excinfo.value.__suppress_context__ is True
    assert isinstance(excinfo.value.__context__, OSError)
    tb = excinfo.value.__traceback__
    frame_names = []
    while tb is not None:
        frame_names.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert "_inner_chained_failure" in frame_names
    assert "_run_with_wallclock" in frame_names


def test_run_with_wallclock_preserves_wallclock_error_cause():
    """worker 内で生成した ``_openrouter_wallclock_exceeded`` の ``__cause__`` も消えない。"""
    prior = ValueError("prior rate limit")
    expected = ai_review._openrouter_wallclock_exceeded(prior)

    def raise_wallclock():
        raise expected

    with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
        ai_review._run_with_wallclock(1.0, raise_wallclock)
    assert excinfo.value is expected
    assert excinfo.value.__cause__ is prior
    assert excinfo.value.__suppress_context__ is True


def test_generate_with_openrouter_httpx_invalid_json_keeps_cause(monkeypatch):
    """httpx worker 内の ``json.loads`` 失敗が ``JSONDecodeError`` を ``__cause__`` に保つ。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    ctx = _openrouter_stream_mock({})
    ctx.__enter__.return_value.iter_bytes.return_value = [b"{broken json"]
    with mock.patch("httpx.stream", return_value=ctx):
        with pytest.raises(Exception, match="OpenRouter invalid JSON") as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["key"], start_time=None, max_attempts=1
            )
    assert isinstance(excinfo.value.__cause__, json.JSONDecodeError)
    assert excinfo.value.__suppress_context__ is True


def test_generate_with_openrouter_urllib_worker_cause_preserved(monkeypatch):
    """urllib worker 内の ``from`` 付き例外が ``_generate_with_openrouter`` 経由でも ``__cause__`` を保つ。"""
    prior = RuntimeError("previous attempt failed")
    inner_exc = ai_review._openrouter_wallclock_exceeded(prior)
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)

    class FailingResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            raise inner_exc

    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", return_value=FailingResponse()):
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], start_time=None, max_attempts=1
                )
    assert excinfo.value is inner_exc
    assert excinfo.value.__cause__ is prior


def test_run_with_wallclock_concurrent_reservation_limit(monkeypatch):
    """並行呼び出しでも in-flight 予約込みの上限を超えず、完了後に予約が解放される。"""
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(ai_review, "_abandoned_workers", [])
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    monkeypatch.setattr(ai_review, "_MAX_ABANDONED_WORKERS", 2)

    release = threading.Event()
    two_entered = threading.Event()
    entered_count = 0
    entered_lock = threading.Lock()

    def blocking():
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            if entered_count == 2:
                two_entered.set()
        release.wait(5.0)
        return "ok"

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(ai_review._run_with_wallclock, 5.0, blocking)
            second = pool.submit(ai_review._run_with_wallclock, 5.0, blocking)
            assert two_entered.wait(2.0)
            rejected = [
                pool.submit(ai_review._run_with_wallclock, 5.0, blocking)
                for _ in range(3)
            ]
            for fut in rejected:
                with pytest.raises(ai_review._WallClockExpired):
                    fut.result(timeout=2.0)
            assert entered_count == 2
            release.set()
            assert first.result(timeout=2.0) == "ok"
            assert second.result(timeout=2.0) == "ok"
        assert ai_review._active_workers == 0
        assert ai_review._abandoned_workers == []
    finally:
        release.set()


def test_run_with_wallclock_reservation_released_on_start_failure(monkeypatch):
    """``worker.start()`` 自体が失敗しても予約カウンタがリークしない。"""
    monkeypatch.setattr(ai_review, "_abandoned_workers", [])
    monkeypatch.setattr(ai_review, "_active_workers", 0)

    with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start failed")):
        with pytest.raises(RuntimeError, match="start failed"):
            ai_review._run_with_wallclock(1.0, lambda: 1)
    assert ai_review._active_workers == 0


def test_run_with_wallclock_abandoned_timeout_moves_reservation_to_abandoned(monkeypatch):
    """タイムアウトで放棄登録された worker は ``_active_workers`` から ``_abandoned_workers`` へ移る。"""
    abandoned: list[threading.Thread] = []
    monkeypatch.setattr(ai_review, "_abandoned_workers", abandoned)
    monkeypatch.setattr(ai_review, "_active_workers", 0)
    release = threading.Event()

    try:
        with pytest.raises(ai_review._WallClockExpired):
            ai_review._run_with_wallclock(0.05, release.wait)
        assert len(abandoned) == 1
        assert ai_review._active_workers == 0
    finally:
        release.set()
        for worker in list(abandoned):
            worker.join(timeout=2.0)


def test_generate_with_openrouter_httpx_timeout_clamped_to_remaining(monkeypatch):
    """残時間が OPENROUTER_TIMEOUT より短いリクエストは timeout を残時間で clamp する。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    rate_limited = _openrouter_status_mock(429, "rate limit")
    ok = _openrouter_stream_mock(
        {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    )

    def advance_on_exit(*args):
        # 初キーの 429 応答終了後に deadline（1120）まで残り 50 秒へ進める。
        clock["now"] = 1070.0
        return False

    rate_limited.__exit__.side_effect = advance_on_exit
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", side_effect=[rate_limited, ok]) as stream:
        resp = ai_review._generate_with_openrouter(
            "openrouter/free", "p", "s", ["k1", "k2"], start_time=start
        )
    assert resp.text == "ok"
    assert stream.call_args_list[0].kwargs["timeout"] == 60.0
    assert stream.call_args_list[1].kwargs["timeout"] == 50.0


def test_generate_with_openrouter_urllib_timeout_clamped_to_remaining(monkeypatch):
    """urllib 経路でも残時間が短い場合は urlopen timeout を残時間で clamp する。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")

    class Response:
        def __init__(self, status: int, chunks: list[bytes], advance: bool = False):
            self.status = status
            self._chunks = list(chunks)
            self._advance = advance
            self.sock = mock.MagicMock()
            self.fp = types.SimpleNamespace(raw=types.SimpleNamespace(_sock=self.sock))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if self._advance:
                # 初キーの 429 応答終了後に deadline（1120）まで残り 50 秒へ進める。
                clock["now"] = 1070.0
            return False

        def read(self, n=-1):
            return self._chunks.pop(0) if self._chunks else b""

    responses = [
        Response(429, [b'{"error":"rate"}'], advance=True),
        Response(200, [body]),
    ]
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch(
            "urllib.request.urlopen", side_effect=responses
        ) as urlopen:
            resp = ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["k1", "k2"], start_time=start
            )
    assert resp.text == "ok"
    assert urlopen.call_args_list[0].kwargs["timeout"] == 60.0
    assert urlopen.call_args_list[1].kwargs["timeout"] == 50.0
    responses[0].sock.settimeout.assert_called_once_with(60.0)
    responses[1].sock.settimeout.assert_called_once_with(50.0)


def test_generate_with_openrouter_httpx_error_body_overshoot_is_capped(monkeypatch):
    """上限を超える単一チャンクでも保持本文を上限バイト数に切り詰める。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 500.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    resp = mock.MagicMock()
    resp.status_code = 400
    resp.raise_for_status.return_value = None
    consumed = {"n": 0}

    def fake_iter_bytes():
        consumed["n"] += 1
        yield b"x" * 4096
        consumed["n"] += 1
        yield b"y"

    resp.iter_bytes.side_effect = fake_iter_bytes
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = resp
    ctx.__exit__.return_value = False
    seen = {}
    real_loads = ai_review.json.loads

    def fake_loads(text):
        seen["length"] = len(text)
        return real_loads(text)

    monkeypatch.setattr(ai_review.json, "loads", fake_loads)
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", return_value=ctx):
        with pytest.raises(Exception, match="invalid JSON"):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=start,
                max_attempts=1,
            )
    assert consumed["n"] == 1
    assert seen["length"] == ai_review.OPENROUTER_ERROR_BODY_MAX_BYTES


def test_generate_with_openrouter_logs_clamped_timeout(monkeypatch, capsys):
    """attempt ログには clamp 後の実際の送信 timeout を表示する。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    real_budget_allows = ai_review._budget_allows

    def budget_allows_advancing(*args, **kwargs):
        # attempt ゲート通過時に deadline（1120）まで残り 50 秒へ進める。
        clock["now"] = 1070.0
        return real_budget_allows(*args, **kwargs)

    monkeypatch.setattr(ai_review, "_budget_allows", budget_allows_advancing)
    ok = _openrouter_stream_mock(
        {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    )
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", return_value=ok) as stream:
        resp = ai_review._generate_with_openrouter(
            "openrouter/free", "p", "s", ["key"], start_time=start
        )
    assert resp.text == "ok"
    assert stream.call_args.kwargs["timeout"] == 50.0
    out = capsys.readouterr().out
    assert "OpenRouter attempt 1/6 (model=openrouter/free, timeout=50.0s)" in out


def test_generate_with_openrouter_urllib_http_error_body_timeout_clamped(monkeypatch):
    """HTTPError 本文読み取り前にソケットタイムアウトを残時間で clamp する。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    sock = mock.MagicMock()
    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=lambda n=-1: b"",
        close=lambda: None,
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)

    def raise_he(*args, **kwargs):
        # HTTPError 捕捉後の残時間が deadline（1120）まで 50 秒になる時点へ進める。
        clock["now"] = 1070.0
        raise he

    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=raise_he):
            with pytest.raises(Exception, match="OpenRouter API Error 429"):
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=start,
                    max_attempts=1,
                )
    sock.settimeout.assert_called_once_with(50.0)


def test_generate_with_openrouter_httpx_response_after_deadline_aborts(monkeypatch):
    """レスポンス取得時点で deadline 超過なら本文を読まず打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    ctx = _openrouter_stream_mock(
        {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    )
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])

    def fake_stream(*args, **kwargs):
        # レスポンス取得完了時点で deadline（1060）を超過している状態にする。
        clock["now"] = 1100.0
        return ctx

    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", side_effect=fake_stream) as stream:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded):
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["key"], start_time=start
            )
    assert stream.call_count == 1
    ctx.__enter__.return_value.iter_bytes.assert_not_called()


def test_generate_with_openrouter_urllib_http_error_body_wallclock_cutoff(monkeypatch):
    """HTTPError 本文読み取りのブロックも wall-clock 超過で打ち切る。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.3)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    closed = {"value": False}

    def blocking_read(n=-1):
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        raise OSError("released")

    inner = types.SimpleNamespace(
        read=blocking_read,
        close=lambda: closed.update(value=True),
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    timers = []
    real_arm_deadline_timer = ai_review._arm_deadline_timer

    def recording_timer(seconds, resp):
        timer = real_arm_deadline_timer(seconds, resp)
        timers.append(timer)
        return timer

    monkeypatch.setattr(ai_review, "_arm_deadline_timer", recording_timer)
    started = time.monotonic()
    try:
        with mock.patch.dict(sys.modules, {"httpx": None}):
            with mock.patch("urllib.request.urlopen", side_effect=he):
                with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                    ai_review._generate_with_openrouter(
                        "openrouter/free", "p", "s", ["key"], max_attempts=1
                    )
        assert time.monotonic() - started < 2.0
        assert entered.wait(1.5)
        assert excinfo.value.last_error is he
        assert isinstance(excinfo.value.__cause__, ai_review._WallClockExpired)
        assert closed["value"] is True
        assert timers
        assert all(timer.finished.is_set() for timer in timers)
    finally:
        release.set()
        assert exited.wait(2.0)


def test_generate_with_openrouter_http_error_cleanup_shutdowns_without_close(monkeypatch):
    """HTTPError 本文のタイムアウト cleanup はソケット shutdown のみ行い、close は外側 finally に任せる。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.3)
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    sock = mock.MagicMock()
    close_calls: list[str] = []
    cleanup_shutdown_deltas: list[int] = []
    cleanup_close_counts: list[int] = []

    def blocking_read(n=-1):
        entered.set()
        try:
            release.wait(5.0)
        finally:
            exited.set()
        raise OSError("released")

    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=blocking_read,
        close=lambda: close_calls.append("close"),
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    real_run = ai_review._run_with_wallclock

    def run_and_check_cleanup(timeout, fn, *, cleanup=None):
        def wrapped_cleanup():
            assert cleanup is not None
            before = sock.shutdown.call_count
            cleanup()
            cleanup_shutdown_deltas.append(sock.shutdown.call_count - before)
            cleanup_close_counts.append(len(close_calls))

        return real_run(timeout, fn, cleanup=wrapped_cleanup)

    monkeypatch.setattr(ai_review, "_run_with_wallclock", run_and_check_cleanup)
    try:
        with mock.patch.dict(sys.modules, {"httpx": None}):
            with mock.patch("urllib.request.urlopen", side_effect=he):
                with pytest.raises(ai_review.OpenRouterBudgetExceeded):
                    ai_review._generate_with_openrouter(
                        "openrouter/free", "p", "s", ["key"], max_attempts=1
                    )
        assert entered.is_set()
        assert cleanup_shutdown_deltas and cleanup_shutdown_deltas[0] > 0
        assert cleanup_close_counts and cleanup_close_counts[0] == 0
        assert close_calls == ["close"]
    finally:
        release.set()
        assert exited.wait(2.0)


def test_generate_with_openrouter_http_error_cleanup_no_socket_close_counts(monkeypatch):
    """ソケット未取得時は cleanup のフォールバック close 1 回と外側 finally の 1 回に収まる。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 0.3)
    close_calls: list[str] = []
    cleanup_close_counts: list[int] = []

    inner = types.SimpleNamespace(
        read=lambda n=-1: b"",
        close=lambda: None,
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    original_close = he.close

    def recording_close():
        close_calls.append("close")
        original_close()

    he.close = recording_close  # type: ignore[method-assign]
    real_run = ai_review._run_with_wallclock

    def run_and_call_cleanup_only(timeout, fn, *, cleanup=None):
        # HTTPError 本文読み取りの cleanup を 1 回実行し、フォールバック close の回数を記録する。
        if getattr(fn, "__name__", "") == "_read_error_body":
            assert cleanup is not None
            cleanup()
            cleanup_close_counts.append(len(close_calls))
        return real_run(timeout, fn, cleanup=cleanup)

    monkeypatch.setattr(ai_review, "_run_with_wallclock", run_and_call_cleanup_only)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=he):
            with pytest.raises(Exception, match="OpenRouter API Error 429"):
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], start_time=None, max_attempts=1
                )
    assert cleanup_close_counts == [1]
    assert close_calls == ["close", "close"]


def test_generate_with_openrouter_urllib_http_error_body_cutoff_becomes_budget(monkeypatch):
    """HTTPError 本文読み取り中の切断例外が deadline 超過なら BudgetExceeded になる。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    sock = mock.MagicMock()

    def read_fail(n=-1):
        # 本文読み取り中に deadline（1060）を超過する時刻へ進めて切断される。
        clock["now"] = 1100.0
        raise OSError("socket closed by watchdog")

    closed = {"value": False}
    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=read_fail,
        close=lambda: closed.update(value=True),
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=he):
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=start,
                    max_attempts=1,
                )
    assert excinfo.value.last_error is he
    assert isinstance(excinfo.value.__cause__, OSError)
    assert closed["value"] is True


def test_generate_with_openrouter_urllib_http_error_after_deadline_keeps_he(monkeypatch):
    """HTTPError 捕捉直後に deadline 超過なら ``he`` を ``last_error`` に保持する。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    sock = mock.MagicMock()
    closed = {"value": False}
    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=lambda n=-1: b"",
        close=lambda: closed.update(value=True),
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)

    def raise_he(*args, **kwargs):
        # HTTPError 捕捉時の変換ゲートで deadline（1060）を超過させる。
        clock["now"] = 1100.0
        raise he

    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=raise_he):
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=start,
                    max_attempts=1,
                )
    assert excinfo.value.last_error is he
    assert excinfo.value.__cause__ is he
    assert closed["value"] is True


def test_generate_with_openrouter_urllib_http_error_body_chunk_deadline_keeps_he(monkeypatch):
    """HTTPError 本文のチャンク受信後に deadline 超過した場合も ``he`` を保持する。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    sock = mock.MagicMock()
    chunks = [b"error body"]

    def read_chunk(n=-1):
        if chunks:
            # チャンク受信後の deadline チェックで deadline（1060）を超過させる。
            clock["now"] = 1100.0
            return chunks.pop(0)
        return b""

    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=read_chunk,
        close=lambda: None,
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=he):
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=start,
                    max_attempts=1,
                )
    assert excinfo.value.last_error is he


def test_generate_with_openrouter_urllib_http_error_body_read_is_capped_and_closed(monkeypatch):
    """HTTPError 本文は上限バイト数で打ち切り、``he`` をクローズする。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 500.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    sock = mock.MagicMock()
    reads: list[int] = []
    closed = {"value": False}

    def read_body(n=-1):
        reads.append(n)
        return b"x" * n

    def close_body():
        closed["value"] = True

    inner = types.SimpleNamespace(
        fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock)),
        read=read_body,
        close=close_body,
    )
    he = urllib.error.HTTPError("http://example.invalid", 429, "rate", {}, inner)
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=he):
            with pytest.raises(Exception, match="OpenRouter API Error 429"):
                ai_review._generate_with_openrouter(
                    "openrouter/free",
                    "p",
                    "s",
                    ["key"],
                    start_time=start,
                    max_attempts=1,
                )
    assert reads == [ai_review.OPENROUTER_ERROR_BODY_MAX_BYTES]
    assert closed["value"] is True


def test_openrouter_httpx_success_json_does_not_run_redaction(monkeypatch):
    """正常な 200 JSON 応答ではエラー本文マスクの正規表現処理を走らせない。"""
    spy = mock.Mock(wraps=ai_review._redact_secret_text)
    monkeypatch.setattr(ai_review, "_redact_secret_text", spy)
    data = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
    with mock.patch("httpx.stream", return_value=_openrouter_stream_mock(data)):
        resp = ai_review._generate_with_openrouter("openrouter/free", "p", "s", ["k"], "high")
    assert resp.text == "ok"
    spy.assert_not_called()


def _boundary_secret_error_body(api_key: str) -> str:
    # 旧実装ではキー先頭 10 文字が 500 文字切り詰めに残る位置に配置し、
    # 切り詰め前マスク後は [REDACTED]（10 文字）が 500 文字内に収まるようにする。
    return "x" * 490 + api_key + " trailing-body"


def test_openrouter_httpx_error_and_invalid_json_redact_before_500_cutoff(
    monkeypatch, capsys
):
    """httpx の 5xx 本文・不正 JSON 抜粋でも切り詰め前マスクでキー片を残さない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    api_key = "sk-live-boundary-secret-987"
    body = _boundary_secret_error_body(api_key)

    for label, ctx in (
        ("5xx", _openrouter_status_mock(503, body)),
        ("invalid-json", _openrouter_status_mock(200, body)),
    ):
        with mock.patch("httpx.stream", return_value=ctx):
            with pytest.raises(Exception) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", [api_key], max_attempts=1
                )
        msg = str(excinfo.value)
        assert "sk-live" not in msg, label
        assert api_key not in msg, label
        assert "[REDACTED]" in msg, label
        out = capsys.readouterr().out
        assert "sk-live" not in out, label


@pytest.mark.parametrize("via_http_error", [False, True])
def test_openrouter_urllib_error_body_redacts_before_500_cutoff(
    monkeypatch, capsys, via_http_error
):
    """urllib の 5xx 本文・HTTPError 本文でも切り詰め前マスクでキー片を残さない。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    api_key = "sk-live-boundary-secret-987"
    raw = _boundary_secret_error_body(api_key).encode("utf-8")

    if via_http_error:
        reads = {"n": 0}

        def reader(n=-1):
            reads["n"] += 1
            return raw if reads["n"] == 1 else b""

        inner = types.SimpleNamespace(read=reader, close=lambda: None)
        outcome: object = urllib.error.HTTPError(
            "https://example.invalid", 503, "err", {}, inner
        )
    else:
        class UrlResponse:
            status = 503

            def __init__(self):
                self._sent = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                if self._sent:
                    return b""
                self._sent = True
                return raw

        outcome = UrlResponse()

    urlopen_patch = (
        mock.patch("urllib.request.urlopen", side_effect=outcome)
        if via_http_error
        else mock.patch("urllib.request.urlopen", return_value=outcome)
    )
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with urlopen_patch:
            with pytest.raises(Exception) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", [api_key], max_attempts=1
                )
    msg = str(excinfo.value)
    assert "sk-live" not in msg
    assert api_key not in msg
    assert "[REDACTED]" in msg
    out = capsys.readouterr().out
    assert "sk-live" not in out


def test_openrouter_urllib_str_http_error_fallback_redacts_before_cutoff(
    monkeypatch, capsys
):
    """HTTPError 本文読み取り失敗時の str(he) フォールバックも切り詰め前マスクを適用する。"""
    import urllib.error

    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    api_key = "sk-live-boundary-secret-987"

    class BrokenHTTPError(urllib.error.HTTPError):
        def __str__(self):
            return _boundary_secret_error_body(api_key)

    def fail_read(n=-1):
        raise OSError("error body read failed")

    inner = types.SimpleNamespace(read=fail_read, close=lambda: None)
    he = BrokenHTTPError("https://example.invalid", 503, "err", {}, inner)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=he):
            with pytest.raises(Exception) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", [api_key], max_attempts=1
                )
    msg = str(excinfo.value)
    assert "sk-live" not in msg
    assert api_key not in msg
    assert "[REDACTED]" in msg
    out = capsys.readouterr().out
    assert "sk-live" not in out


def test_openrouter_error_body_masks_all_configured_keys(monkeypatch, capsys):
    """実行中キー以外の設定済みキーが本文に含まれても切り詰め前マスクで隠す。"""
    key_used = "sk-current-request-key-111"
    other_key = "sk-other-boundary-secret-222"
    body = _boundary_secret_error_body(other_key)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    with mock.patch("httpx.stream", return_value=_openrouter_status_mock(503, body)) as stream:
        with pytest.raises(Exception) as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", [key_used, other_key], max_attempts=1
            )
    msg = str(excinfo.value)
    assert "sk-other" not in msg and other_key not in msg
    assert "[REDACTED]" in msg
    assert stream.call_count == 2  # 2 キーとも試行（本文の他キーと誤認しないこと）
    out = capsys.readouterr().out
    assert "sk-other" not in out


def test_arm_deadline_timer_shuts_down_socket_without_closing_response():
    """deadline タイマー発火時はソケット shutdown のみ行い close はメインスレッドに委ねる。"""
    sock = mock.MagicMock()

    class FakeResp:
        def __init__(self):
            self.fp = types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock))
            self.closed = False

        def close(self):
            self.closed = True

    resp = FakeResp()
    timer = ai_review._arm_deadline_timer(0.01, resp)
    timer.join(2.0)
    sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    assert resp.closed is False


def test_arm_deadline_timer_closes_response_when_socket_unavailable():
    """ソケットを取得できないレスポンスはフォールバックとして close する。"""

    class FakeResp:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    resp = FakeResp()
    timer = ai_review._arm_deadline_timer(0.01, resp)
    timer.join(2.0)
    assert resp.closed is True


def test_cancel_deadline_timer_prevents_cutoff():
    """正常終了時に cancel されたタイマーは shutdown / close を実行しない。"""
    sock = mock.MagicMock()

    class FakeResp:
        def __init__(self):
            self.fp = types.SimpleNamespace(raw=types.SimpleNamespace(_sock=sock))
            self.closed = False

        def close(self):
            self.closed = True

    resp = FakeResp()
    timer = ai_review._arm_deadline_timer(0.05, resp)
    ai_review._cancel_deadline_timer(timer)
    time.sleep(0.1)
    sock.shutdown.assert_not_called()
    assert resp.closed is False


def test_arm_deadline_timer_unblocks_blocking_socket_read():
    """shutdown オーバーライドを避け、base の shutdown でブロック中 read を解放する。"""
    sock_a, sock_b = socket.socketpair()
    override_calls: list[int] = []

    class SpySocket(socket.socket):
        def shutdown(self, how):
            override_calls.append(how)
            raise AssertionError("override shutdown must not be called")

    spy = SpySocket(fileno=sock_a.detach())
    spy.settimeout(2.0)
    try:

        class FakeResp:
            def __init__(self):
                self.fp = types.SimpleNamespace(
                    raw=types.SimpleNamespace(_sock=spy)
                )

        timer = ai_review._arm_deadline_timer(0.05, FakeResp())
        data = spy.recv(1)
        timer.join(1.0)
        assert data == b""
        assert override_calls == []
    finally:
        spy.close()
        sock_b.close()


def test_generate_with_openrouter_wallclock_body_gate_skips_remaining_keys(monkeypatch):
    """body 確定後に deadline 超過したら次キーを送信せず打ち切る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    data = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    body = json.dumps(data).encode("utf-8")
    stream_ctx = _openrouter_stream_mock(data)

    def fake_iter_bytes():
        # チャンクの deadline チェック通過後、次のイテレーション要求で
        # body 確定後チェックが deadline（1120）を超える時刻へ進める。
        yield body
        clock["now"] = 1200.0

    stream_ctx.__enter__.return_value.iter_bytes.side_effect = fake_iter_bytes
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", return_value=stream_ctx) as stream:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded):
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["k1", "k2"], start_time=start
            )
    assert stream.call_count == 1
    assert stream_ctx.__enter__.return_value.iter_bytes.call_count == 1


def test_generate_with_openrouter_key_gate_skips_second_key(monkeypatch):
    """初キーを 429 で高速失敗させ、キーの合間に超過すると 2 キー目を送らない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    rate_limited = _openrouter_status_mock(429, "rate limit")
    # 初キーの 429 が失敗に回った後、2 キー目を取り出す時点で超過させる。
    keys = _TimedKeys(["k1", "k2"], advance_at=1, clock=clock, new_time=5000.0)
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", return_value=rate_limited) as stream:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", keys, start_time=start
            )
    assert stream.call_count == 1
    assert excinfo.value.last_error is not None
    assert "429" in str(excinfo.value.last_error)


def test_generate_with_openrouter_logs_attempt_on_send(monkeypatch, capsys):
    """通常経路（start_time=None）で attempt 開始ログが出る。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    resp = _openrouter_status_mock(429, "rate limit")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(Exception, match="OpenRouter API Error 429"):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=None,
            )
    assert post.call_count == ai_review.MAX_ATTEMPTS
    out = capsys.readouterr().out
    assert "OpenRouter attempt 1/6 (model=openrouter/free, timeout=60.0s)" in out


def test_generate_with_openrouter_key_gate_suppresses_attempt_log(monkeypatch, capsys):
    """key ゲートで即打ち切り時は attempt ログを出さない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 120.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    # 最初のキーを取り出す時点（key ゲート前）で超過させる。
    keys = _TimedKeys(["k1"], advance_at=0, clock=clock, new_time=5000.0)
    start = datetime.datetime.now(datetime.timezone.utc)
    with pytest.raises(ai_review.OpenRouterBudgetExceeded):
        ai_review._generate_with_openrouter(
            "openrouter/free", "p", "s", keys, start_time=start
        )
    out = capsys.readouterr().out
    assert "OpenRouter attempt 1/" not in out


def test_generate_with_openrouter_httpx_generic_exception_becomes_budget(monkeypatch):
    """httpx 汎用例外は deadline 超過時に ``OpenRouterBudgetExceeded`` へ変換される。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])

    def fake_stream(*args, **kwargs):
        # 送信開始後に deadline（1060）を超過してから例外を発生させる。
        clock["now"] = 5000.0
        raise RuntimeError("connection reset by peer")

    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", side_effect=fake_stream):
        with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free", "p", "s", ["key"], start_time=start
            )
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert "connection reset by peer" in str(excinfo.value.__cause__)


def test_generate_with_openrouter_urllib_socket_timeout_is_normal_error(monkeypatch):
    """urllib の builtin ``TimeoutError`` は deadline 未超過なら BudgetExceeded に変換されない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 500.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    start = datetime.datetime.now(datetime.timezone.utc)

    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("socket timeout")):
            with pytest.raises(TimeoutError) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], start_time=start, max_attempts=1
                )
    assert type(excinfo.value) is TimeoutError


def test_generate_with_openrouter_urllib_generic_exception_becomes_budget(monkeypatch):
    """urllib 汎用例外は deadline 超過時に ``OpenRouterBudgetExceeded`` へ変換される。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 60.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])

    def fake_urlopen(*args, **kwargs):
        # 送信開始後に deadline（1060）を超過してから例外を発生させる。
        clock["now"] = 5000.0
        raise OSError("connection reset")

    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch.dict(sys.modules, {"httpx": None}):
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen) as urlopen:
            with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
                ai_review._generate_with_openrouter(
                    "openrouter/free", "p", "s", ["key"], start_time=start
                )
    urlopen.assert_called_once()
    assert isinstance(excinfo.value.__cause__, OSError)
    assert "connection reset" in str(excinfo.value.__cause__)


def test_generate_with_openrouter_none_start_time_allows_full_attempts(monkeypatch, capsys):
    """``start_time is None`` でも正規の全 attempts まで走り、早期打ち切りにならない。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    resp = _openrouter_status_mock(429, "rate limit")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    with mock.patch("httpx.stream", return_value=resp) as post:
        with pytest.raises(Exception, match="OpenRouter API Error 429"):
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=None,
            )
    assert post.call_count == ai_review.MAX_ATTEMPTS
    out = capsys.readouterr().out
    assert "OpenRouter attempt 6/6" in out


def test_generate_with_openrouter_429_budget_keeps_last_error_and_cause(monkeypatch):
    """429/5xx が deadline 直後に BudgetExceeded へ化ける際 ``last_error``/``__cause__`` を保持する。"""
    monkeypatch.setattr(ai_review, "OPENROUTER_TIMEOUT", 60.0)
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _s: 500.0)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    clock = {"now": 1000.0}
    monkeypatch.setattr(ai_review.time, "monotonic", lambda: clock["now"])
    first = _openrouter_status_mock(429, "first-429")
    second = _openrouter_status_mock(503, "second-503")

    def advance_on_exit(*args):
        # 2 回目の 503 応答終了時に deadline（1500）を超過させ、
        # except 変換点で BudgetExceeded へ化けさせる。
        clock["now"] = 5000.0
        return False

    second.__exit__.side_effect = advance_on_exit
    start = datetime.datetime.now(datetime.timezone.utc)
    with mock.patch("httpx.stream", side_effect=[first, second]) as stream:
        with pytest.raises(ai_review.OpenRouterBudgetExceeded) as excinfo:
            ai_review._generate_with_openrouter(
                "openrouter/free",
                "p",
                "s",
                ["key"],
                start_time=start,
                max_attempts=3,
            )
    assert stream.call_count == 2
    assert excinfo.value.last_error is not None
    assert "first-429" in str(excinfo.value.last_error)
    assert excinfo.value.__cause__ is not excinfo.value.last_error
    assert "second-503" in str(excinfo.value.__cause__)


def test_run_openrouter_pass_budget_exceeded_stops_without_next_model(monkeypatch):
    """``OpenRouterBudgetExceeded`` は次モデルへ行かず即返す。"""
    calls = []

    def fake_generate(model, prompt, sys_instr, keys, reasoning_effort=None, **kwargs):
        calls.append(model)
        raise ai_review.OpenRouterBudgetExceeded(ValueError("prior"))

    with mock.patch.object(ai_review, "_generate_with_openrouter", fake_generate):
        resp, used_model, used_effort, exc = ai_review._run_openrouter_pass(
            ["a", "b"], "p", "s", ["k"], None
        )
    assert resp is None
    assert calls == ["a"]
    assert isinstance(exc, ai_review.OpenRouterBudgetExceeded)
    assert isinstance(exc.last_error, ValueError)


def test_generate_with_opencode_respects_time_budget(monkeypatch):
    """残時間が予備+1試行分に満たなければ attempt を開始せず打ち切る。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda start: 10.0)
    start = datetime.datetime.now()
    info = _prod_model_config()["opencode-deepseek-free"]
    with mock.patch("ai_review._run_opencode_subprocess") as run:
        with pytest.raises(ai_review.OpenCodeBudgetExceeded):
            _generate_with_opencode(
                "opencode/deepseek-v4.1-flash-free",
                "p",
                "s",
                None,
                info,
                start_time=start,
                reserve_seconds=30.0,
            )
        run.assert_not_called()


def test_generate_with_opencode_retry_sleep_respects_budget(monkeypatch):
    """リトライ待機前に reserve が確保できなければスリープせず打ち切る。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    seen = []
    timeout = subprocess.TimeoutExpired(["opencode"], ai_review.OPENCODE_TIMEOUT)
    run = mock.Mock(side_effect=_capturing_opencode_run([timeout, timeout], seen))
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", run)
    sleep = mock.Mock()
    monkeypatch.setattr(ai_review.time, "sleep", sleep)
    info = _prod_model_config()["opencode-deepseek-free"]
    start = datetime.datetime.now()

    def fake_time_left(_start):
        # 1 回目は attempt 開始ゲートを通し（reserve 30 + OPENCODE_TIMEOUT）、
        # 2 回目以降はリトライゲート（reserve + RETRY_DELAY + TIMEOUT）を切って
        # スリープせず打ち切る。
        if not seen:
            return 30.0 + ai_review.OPENCODE_TIMEOUT
        return 29.0

    monkeypatch.setattr(ai_review, "_time_left_seconds", fake_time_left)
    with pytest.raises(ai_review.OpenCodeBudgetExceeded) as excinfo:
        _generate_with_opencode(
            "opencode/deepseek-v4.1-flash-free",
            "x" * 2000,
            "s",
            None,
            info,
            start_time=start,
            reserve_seconds=30.0,
        )
    assert run.call_count == 1
    sleep.assert_not_called()
    assert isinstance(excinfo.value.last_error, subprocess.TimeoutExpired)

    # 境界値: reserve < left < reserve + OPENCODE_RETRY_DELAY + OPENCODE_TIMEOUT では
    # リトライゲートでスリープせず打ち切る。
    reserve = 30.0
    needed = reserve + ai_review.OPENCODE_RETRY_DELAY + ai_review.OPENCODE_TIMEOUT
    boundary_left = reserve + (needed - reserve) / 2
    seen.clear()
    run.reset_mock()
    sleep.reset_mock()
    monkeypatch.setattr(ai_review, "_time_left_seconds", lambda _start, _left=boundary_left: _left if seen else 30.0 + ai_review.OPENCODE_TIMEOUT)
    with pytest.raises(ai_review.OpenCodeBudgetExceeded) as excinfo2:
        _generate_with_opencode(
            "opencode/deepseek-v4.1-flash-free",
            "x" * 2000,
            "s",
            None,
            info,
            start_time=start,
            reserve_seconds=reserve,
        )
    assert reserve < boundary_left < needed
    assert run.call_count == 1
    sleep.assert_not_called()
    assert excinfo2.value.last_error is not None


def test_opencode_cli_missing_skips_remaining_fallback_models(
    tmp_path, monkeypatch
):
    """CLI 不在なら 2 本目を試さず OpenRouter へ進む。"""
    gc, oc, orp, review = _run_main_default_priority(
        tmp_path,
        monkeypatch,
        gemini_error=Exception("Gemini exhausted"),
        opencode_error=[FileNotFoundError("opencode")],
    )
    assert oc.call_count == 1
    assert orp.call_count == 1
    assert "OR 本文" in review


def test_opencode_timeout_budget_fits_job_limit():
    """最大構成の OpenCode 予算がジョブ制限未満であること。"""
    max_budget = ai_review._opencode_budget(["k1", "k2", "k3"])
    assert max_budget < ai_review.JOB_TIMEOUT_SECONDS


def test_opencode_transient_detection_uses_word_boundaries():
    assert ai_review._is_opencode_transient("HTTP 429 too many requests")
    assert ai_review._is_opencode_transient("HTTP 503 service unavailable")
    assert ai_review._is_opencode_transient("connection reset by peer")
    assert not ai_review._is_opencode_transient("context 50000 tokens")
    assert not ai_review._is_opencode_transient("HTTP-1500 error")
    assert not ai_review._is_opencode_transient("401 unauthorized")


def test_generate_with_opencode_does_not_retry_auth_error(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_test_123")
    run = mock.Mock(
        return_value=mock.Mock(
            returncode=1,
            stderr="401 " + "x" * 991 + "oc_sk_test_123" + "y" * 20,
            stdout="",
        )
    )
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", run)
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    info = _prod_model_config()["opencode-deepseek-free"]
    with pytest.raises(RuntimeError, match="401") as excinfo:
        _generate_with_opencode("opencode/deepseek-v4.1-flash-free", "p", "s", None, info)
    assert "oc_sk_test_123" not in str(excinfo.value)
    assert "oc_sk_test" not in str(excinfo.value)  # 境界をまたいで一部も残さない
    assert "[RED" in str(excinfo.value)  # 境界でマーカー自体が切れてもキーは残らない
    assert run.call_count == 1


def test_generate_with_opencode_retries_timeout_once_then_raises(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    timeout = subprocess.TimeoutExpired(["opencode"], ai_review.OPENCODE_TIMEOUT)
    seen = []
    run = mock.Mock(side_effect=_capturing_opencode_run([timeout, timeout], seen))
    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", run)
    sleep = mock.Mock()
    monkeypatch.setattr(ai_review.time, "sleep", sleep)
    info = _prod_model_config()["opencode-deepseek-free"]
    with pytest.raises(subprocess.TimeoutExpired):
        _generate_with_opencode(
            "opencode/deepseek-v4.1-flash-free", "x" * 2000, "s", None, info
        )
    assert run.call_count == 2
    assert seen[1][0].endswith("#low")
    assert seen[1][1] == "x" * 1000
    sleep.assert_called_once_with(ai_review.OPENCODE_RETRY_DELAY)


def test_generate_with_opencode_timeout_retries_shrunk_prompt(monkeypatch):
    """タイムアウト時はプロンプト半分・variant 降格で再試行し、表示にも出す。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    seen = []

    def fake_run(cmd, **kwargs):
        attached = cmd[cmd.index("--file") + 1]
        with open(os.path.join(kwargs["cwd"], attached), encoding="utf-8") as f:
            content = f.read()
        seen.append((cmd[cmd.index("--model") + 1], content))
        if len(seen) == 1:
            raise subprocess.TimeoutExpired(cmd, ai_review.OPENCODE_TIMEOUT)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
        )

    monkeypatch.setattr(ai_review, "_run_opencode_subprocess", fake_run)
    info = _prod_model_config()["opencode-deepseek-free"]
    resp, display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", "x" * 2000, "s", None, info
    )
    assert seen[0][0].endswith("#high")
    assert seen[0][1] == "x" * 2000
    assert seen[1][0].endswith("#low")
    assert seen[1][1] == "x" * 1000
    assert resp.model_version.endswith("#low")
    assert resp._retry_count == 1
    assert "縮小" in display
    assert "high （既定）" in display


def test_generate_with_opencode_timeout_shrinks_only_diff_section(monkeypatch):
    """実プロンプト形状では頭は保持され、差分セクションだけが半分になる。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    diff = (
        "diff --git a/a.py b/a.py\n" + "a" * 3000 + "\n【差分 (diff)】\n" + "b" * 3000 + "\n"
    )
    prompt, _ = ai_review._build_review_prompt(
        "meta", "comments", "FILEMARKER-CONTENT", "previous", diff, 400000
    )
    separator = "\n---\n【差分 (diff)】\n"
    head = prompt[: prompt.index(separator) + len(separator)]
    seen = []
    timeout = subprocess.TimeoutExpired(["opencode"], ai_review.OPENCODE_TIMEOUT)
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
    )
    monkeypatch.setattr(
        ai_review, "_run_opencode_subprocess",
        _capturing_opencode_run([timeout, success], seen),
    )
    info = _prod_model_config()["opencode-deepseek-free"]
    resp, _display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", prompt, "s", None, info
    )
    assert seen[0][1] == prompt
    assert seen[1][1].startswith(head)
    assert "FILEMARKER-CONTENT" in seen[1][1]
    assert len(seen[1][1]) == len(head) + (len(prompt) - len(head)) // 2
    assert resp.prompt_shrunk is True


def test_shrunk_prompt_ignores_fake_heading_in_diff():
    """コメント側・差分本文側の見出しもどきに惑わされず、実差分後尾を半分にする。"""
    diff = "diff --git a/a.py b/a.py\n" + "a" * 3000 + "\n【差分 (diff)】\n" + "b" * 3000
    comments = "comments\n---\n【差分 (diff)】\nFAKE-IN-COMMENTS"
    prompt, _ = ai_review._build_review_prompt(
        "meta", comments, "files", "previous", diff, 400000
    )
    separator = "\n---\n【差分 (diff)】\n"
    head = prompt[: prompt.rindex(separator) + len(separator)]
    shrunk = ai_review._shrunk_prompt(prompt)
    assert shrunk.startswith(head)
    assert "FAKE-IN-COMMENTS" in shrunk
    assert len(shrunk) == len(head) + (len(prompt) - len(head)) // 2


def test_generate_with_opencode_small_prompt_retry_display(monkeypatch):
    """縮小も降格も起きない再試行では元の表示をそのまま出す。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    seen = []
    timeout = subprocess.TimeoutExpired(["opencode"], ai_review.OPENCODE_TIMEOUT)
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
    )
    monkeypatch.setattr(
        ai_review, "_run_opencode_subprocess",
        _capturing_opencode_run([timeout, success], seen),
    )
    info = _prod_model_config()["opencode-deepseek-free"]
    resp, display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", "x" * 500, "s", "low", info
    )
    assert seen[1][1] == "x" * 500
    assert seen[1][0].endswith("#low")
    assert resp.prompt_shrunk is False
    assert display == "low （--effort 指定）"


def test_generate_with_opencode_variant_downgrade_on_retry(monkeypatch):
    """再試行時の variant 降格: 定義済みは利用可能な最大位、未定義は none を下限にしない。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
    )

    def run_case(model_name, info, effort):
        seen = []
        timeout = subprocess.TimeoutExpired(["opencode"], ai_review.OPENCODE_TIMEOUT)
        monkeypatch.setattr(
            ai_review, "_run_opencode_subprocess",
            _capturing_opencode_run([timeout, success], seen),
        )
        _generate_with_opencode(model_name, "x" * 2000, "s", effort, info)
        return seen

    prod = _prod_model_config()
    deepseek = prod["opencode-deepseek-free"]
    assert run_case("opencode/deepseek-v4.1-flash-free", deepseek, "max")[1][0].endswith("#high")
    assert run_case("opencode/deepseek-v4.1-flash-free", deepseek, "low")[1][0].endswith("#low")
    hy4 = prod["opencode-hy4-free"]
    assert run_case("opencode/hy4-flash-free", hy4, None)[1][0].endswith("#none")
    undeclared, _ = resolve_model("opencode/future-model", prod)
    assert run_case("opencode/future-model", undeclared, "high")[1][0].endswith("#medium")
    assert run_case("opencode/future-model", undeclared, "medium")[1][0].endswith("#low")
    assert run_case("opencode/future-model", undeclared, "low")[1][0].endswith("#low")
    defined_medium = {
        "name": "opencode/custom",
        "variants": ["low", "medium", "high", "max"],
        "default_variant": "high",
    }
    assert run_case("opencode/custom", defined_medium, "medium")[1][0].endswith("#low")


def test_generate_with_opencode_shrunk_only_single_attempt(monkeypatch):
    """shrunk_only では縮小プロンプトと降格 variant で 1 回だけ試す。"""
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.setattr(ai_review.time, "sleep", mock.Mock())
    seen = []
    success = subprocess.CompletedProcess(
        [], 0, stdout="**判定**: 【✅ APPROVE】\n**要約**: ok\n", stderr=""
    )
    monkeypatch.setattr(
        ai_review, "_run_opencode_subprocess", _capturing_opencode_run([success], seen)
    )
    info = _prod_model_config()["opencode-deepseek-free"]
    resp, display = _generate_with_opencode(
        "opencode/deepseek-v4.1-flash-free", "x" * 2000, "s", None, info, shrunk_only=True
    )
    assert len(seen) == 1
    assert seen[0][0].endswith("#low")
    assert seen[0][1] == "x" * 1000
    assert resp.prompt_shrunk is True
    assert resp._retry_count == 0
    assert "前段失敗・残時間制約のため" in display
    assert "初回失敗のため" not in display


def test_run_opencode_subprocess_without_capture_returns_none_streams(tmp_path):
    """capture_output=False では subprocess.run と同様に stdout/stderr が None になる。"""
    result = ai_review._run_opencode_subprocess(
        [sys.executable, "-c", "pass"],
        capture_output=False,
        encoding="utf-8",
        timeout=10.0,
        env=os.environ.copy(),
        check=False,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0
    assert result.stdout is None
    assert result.stderr is None


def test_run_opencode_subprocess_replaces_invalid_utf8(tmp_path):
    """非 UTF-8 バイト混入でも出力全体を失わず errors=replace で回収する。"""
    result = ai_review._run_opencode_subprocess(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(b'before\\xffafter')",
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=10.0,
        env=os.environ.copy(),
        check=False,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0
    assert "before" in result.stdout
    assert "after" in result.stdout
    assert "\ufffd" in result.stdout


def test_kill_process_group_quietly_ignores_non_positive_pgid(monkeypatch):
    """pgid が 0 以下なら killpg を呼ばない（誤って自グループを殺さない）。"""
    calls = []
    monkeypatch.setattr(ai_review.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    ai_review._kill_process_group_quietly(0)
    ai_review._kill_process_group_quietly(-1)
    assert calls == []


def _wait_process_gone_or_zombie(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        if not out or out.startswith("Z"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX killpg is required")
def test_run_opencode_subprocess_kills_leftover_child_on_exit(tmp_path):
    """正常終了した OpenCode CLI が残した同グループの子プロセスを回収する。"""
    # 子プロセスには stdout/stderr を継承させ、パイプが開いたままでも親の終了と
    # 出力回収を妨げないことを確認する。
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
    )
    started = time.monotonic()
    result = ai_review._run_opencode_subprocess(
        [sys.executable, "-c", script],
        capture_output=True,
        encoding="utf-8",
        timeout=10.0,
        env=os.environ.copy(),
        check=False,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
    )
    assert time.monotonic() - started < 5.0
    assert result.returncode == 0
    child_pid = int(result.stdout.strip())
    assert _wait_process_gone_or_zombie(child_pid)


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX killpg is required")
def test_run_opencode_subprocess_kills_process_group_on_timeout(tmp_path):
    """タイムアウト時に親と同グループの子プロセスを終了し TimeoutExpired を送出する。"""
    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)\n"
        f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as f:\n"
        "    f.write(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        ai_review._run_opencode_subprocess(
            [sys.executable, "-c", script],
            capture_output=True,
            encoding="utf-8",
            timeout=2.0,
            env=os.environ.copy(),
            check=False,
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
        )
    assert time.monotonic() - started < 8.0
    assert "started" in (excinfo.value.stdout or "")
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    assert _wait_process_gone_or_zombie(child_pid)


def test_execution_metadata_shrunk_retry_label():
    """縮小再試行では汎用の API リトライ表示ではなく専用ラベルを出す。"""
    resp = ai_review.OpenCodeResponse(
        text="**判定**: 【✅ APPROVE】\n**要約**: ok\n",
        model_version="opencode-go/deepseek-v4.1-flash#low",
        retry_count=1,
        prompt_shrunk=True,
    )
    metadata = ai_review.build_execution_metadata(
        model_name="opencode-go/deepseek-v4.1-flash",
        resolved_model_name="opencode-go/deepseek-v4.1-flash",
        model_info=_prod_model_config()["opencode-go-deepseek-flash"],
        response=resp,
        thinking_config=None,
        files_modified_count="N/A",
        duration=1.0,
    )
    assert "縮小プロンプト再試行" in metadata
    assert "APIリトライ" not in metadata


def test_default_priority_gemini_success_skips_other_providers(tmp_path, monkeypatch):
    gc, oc, orp, review = _run_main_default_priority(tmp_path, monkeypatch)
    assert gc.call_count == 1
    assert gc.call_args.kwargs["reserve_seconds"] == ai_review._opencode_budget(["or-key"])
    assert oc.call_count == 0
    assert orp.call_count == 0
    assert "Gemini 本文" in review


def test_default_priority_gemini_budget_exhausted_skips_to_opencode(
    tmp_path, monkeypatch
):
    """OpenCode 予算が残っていれば Gemini は API を呼ばず予算不足で打ち切り OpenCode へ進む。"""
    monkeypatch.setattr(ai_review, "GEMINI_TIMEOUT", 60.0)
    monkeypatch.setattr(
        ai_review, "_time_left_seconds", lambda _start: ai_review._opencode_budget(["or-key"])
    )
    monkeypatch.setattr(
        ai_review.genai,
        "Client",
        mock.Mock(side_effect=AssertionError("Gemini API must not be called")),
    )
    with mock.patch.object(
        ai_review, "_build_review_prompt", wraps=ai_review._build_review_prompt
    ) as build_prompt:
        gc, oc, orp, review = _run_main_default_priority(
            tmp_path, monkeypatch, real_gemini_chain=True
        )
    assert gc is None
    assert oc.call_count == 1
    assert orp.call_count == 0
    # 初回構築 + OpenCode フォールバック時の再構築のみ（Gemini 予算不足時の再構築は無し）
    assert build_prompt.call_count == 2
    assert "OpenCode 本文" in review
    assert "Gemini 予算不足" in review
    assert "Gemini チェーン全滅" not in review


def _run_main_openrouter_primary(tmp_path, monkeypatch, *, openrouter_result=None):
    _set_review_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MODEL_KEY", "openrouter/free")
    monkeypatch.setenv("OPENCODE_API_KEY", "secret")
    monkeypatch.delenv("ADDITIONAL_CONTEXT", raising=False)
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(ai_review, "_collect_gemini_keys", return_value=["key"]))
        stack.enter_context(
            mock.patch.object(ai_review, "_collect_openrouter_keys", return_value=["or-key"])
        )
        stack.enter_context(
            mock.patch.object(ai_review.subprocess, "check_output", return_value=diff.encode())
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_pr_metadata", return_value=""))
        stack.enter_context(
            mock.patch.object(ai_review, "_fetch_pr_comments", return_value=("", None, None))
        )
        stack.enter_context(mock.patch.object(ai_review, "_fetch_file_contents", return_value=""))
        gc = stack.enter_context(
            mock.patch.object(ai_review, "_generate_with_model_chain", return_value=(None, None, None, None, None))
        )
        oc = stack.enter_context(
            mock.patch.object(
                ai_review,
                "_generate_with_opencode",
                return_value=(ai_review.OpenCodeResponse(text="暗黙に呼ばれた"), "high"),
            )
        )
        orp = stack.enter_context(
            mock.patch.object(
                ai_review,
                "_run_openrouter_pass",
                return_value=openrouter_result
                if openrouter_result is not None
                else (
                    ai_review.OpenRouterResponse(text="OR 本文"),
                    "openrouter/free",
                    "high",
                    None,
                ),
            )
        )
        stack.enter_context(
            mock.patch("ai_review.subprocess.run", return_value=mock.Mock(returncode=0))
        )
        ai_review.main()
    return gc, oc, orp, (tmp_path / "review.md").read_text(encoding="utf-8")


def test_openrouter_primary_skips_opencode_fallback(tmp_path, monkeypatch):
    gc, oc, orp, review = _run_main_openrouter_primary(tmp_path, monkeypatch)
    assert gc.call_count == 0
    assert oc.call_count == 0
    assert orp.call_count == 1
    assert "暗黙に呼ばれた" not in review
    assert "OR 本文" in review
    # 配線検証: OpenRouter primary _run_openrouter_pass に start_time/reserve_seconds を渡す
    assert orp.call_args.kwargs["start_time"] is not None
    assert orp.call_args.kwargs["reserve_seconds"] == ai_review.POST_FALLBACK_MARGIN_SECONDS


def test_openrouter_primary_none_last_error_does_not_crash(tmp_path, monkeypatch, capsys):
    """通常エラーを未保持の打ち切りでも失敗レビューの投稿まで崩れない。"""
    with pytest.raises(SystemExit) as excinfo:
        _run_main_openrouter_primary(
            tmp_path,
            monkeypatch,
            openrouter_result=(None, None, None, ai_review.OpenRouterBudgetExceeded(None)),
        )
    assert excinfo.value.code == 0
    review = (tmp_path / "review.md").read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "OpenRouter 予算不足" in review
    assert "生成に失敗しました" in review
    assert "::warning::Last provider error: insufficient time budget for OpenRouter" in out

