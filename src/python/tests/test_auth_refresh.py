"""auth --list --fresh (refresh_all_accounts) のテスト。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hw_genie.core import auth as auth_module
from hw_genie.core.client import (
    AccountNotFoundError,
    CurlExtractionError,
    HWCliError,
    SessionNotFoundError,
    SessionUpdateError,
    session_not_found_message,
)
from hw_genie.core.session_manager import SessionManager
from hw_genie.main import cmd_auth


def _save_accounts():
    """テスト用に 2 アカウントを DB へ保存する。アカウント名は任意（実在しなくてよい）。"""
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}})
    SessionManager.save("Bob", {"player": {"id": "b1", "name": "Bob"}})


def _success_info(name: str, player_id: str = "p1") -> dict:
    return {
        "headers": {"x-auth-token": "your-token"},
        "status": "success",
        "player": auth_module.PlayerStatus(
            id=player_id, name=name, level=130, gold=100, gems=10, energy=5, arena_rank=1, grand_rank=2
        ),
    }


def test_refresh_all_accounts_success():
    """全アカウントが成功した場合は error が None になる。"""
    with patch.object(
        auth_module, "load_session_headers", return_value={"x-auth-token": "your-token"}
    ), patch.object(
        auth_module, "get_user_info", side_effect=lambda headers: _success_info("Alice")
    ) as mock_fetch, patch.object(auth_module, "save_session") as mock_save:
        results = auth_module.refresh_all_accounts(["Alice"])

    assert results == [("Alice", None)]
    mock_fetch.assert_called_once()
    # 対象アカウントのみ 1 回の保存（"default" や実名への余分な書き込みなし）
    assert mock_save.call_count == 1
    assert mock_save.call_args[0][1] == "Alice"


def test_refresh_all_accounts_default_alias_renames_to_player_name():
    """alias=default でも対象は実名へリネームされる（旧 default エイリアスの解消）。

    player_id は UNIQUE 制約のため、実名で保存すると同じ行の alias が
    実名に更新され "default" が消滅する。
    """
    info = _success_info("Alice")
    with patch.object(
        auth_module, "load_session_headers", return_value={"x-auth-token": "your-token"}
    ), patch.object(auth_module, "get_user_info", return_value=info) as mock_fetch, patch.object(
        auth_module, "save_session"
    ) as mock_save:
        results = auth_module.refresh_all_accounts(["default"])

    assert results == [("default", None)]
    mock_fetch.assert_called_once()
    assert mock_save.call_count == 1
    assert mock_save.call_args[0] == (info, "Alice")  # 実名で保存され default は解消


def test_refresh_one_default_renames_alias_to_player_name():
    """実 DB で _refresh_one("default") が alias を実名へリネームする（回帰防止）。

    旧 "default" エイリアスは実名保存により player_id の UNIQUE 制約で
    同じ行の alias が実名に更新される。
    """
    SessionManager.save("default", {"player": {"id": "d1", "name": "Old", "level": 100}})
    assert "default" in SessionManager.list_accounts()

    with patch.object(
        auth_module, "load_session_headers", return_value={"x-auth-token": "your-token"}
    ), patch.object(auth_module, "get_user_info", return_value=_success_info("Alice", "d1")):
        err = auth_module._refresh_one("default")

    assert err is None
    accounts = SessionManager.list_accounts()
    assert "default" not in accounts  # default エイリアスは解消される
    assert "Alice" in accounts  # 実名エイリアスになる
    assert SessionManager.load("Alice")["player"]["name"] == "Alice"  # 値は更新される


def test_refresh_all_accounts_missing_session():
    """セッション未登録のアカウントはエラーメッセージになる。"""
    with patch.object(
        auth_module, "load_session_headers", return_value=None
    ), patch.object(auth_module, "get_user_info") as mock_fetch, patch.object(
        auth_module, "save_session"
    ) as mock_save:
        results = auth_module.refresh_all_accounts(["Ghost"])

    assert results == [("Ghost", session_not_found_message("Ghost"))]
    mock_fetch.assert_not_called()
    mock_save.assert_not_called()


def test_refresh_all_accounts_api_error():
    """API エラー（セッション失効等）はメッセージとして捕捉され、保存しない。"""
    with patch.object(
        auth_module, "load_session_headers", return_value={"x-auth-token": "your-token"}
    ), patch.object(
        auth_module, "get_user_info",
        return_value={"status": "error", "message": "Auth failed"},
    ), patch.object(auth_module, "save_session") as mock_save:
        results = auth_module.refresh_all_accounts(["Alice"])

    assert results == [("Alice", "Alice: Auth failed")]
    mock_save.assert_not_called()


def test_refresh_all_accounts_exception_is_isolated():
    """1 アカウントの例外が他アカウントの更新を妨げない。"""

    def fake_fetch(headers):
        if headers["x-auth-token"] == "Bad":
            raise RuntimeError("boom")
        return _success_info("OK")

    with patch.object(
        auth_module, "load_session_headers", side_effect=lambda acc: {"x-auth-token": acc}
    ), patch.object(auth_module, "get_user_info", side_effect=fake_fetch), patch.object(
        auth_module, "save_session"
    ) as mock_save:
        results = auth_module.refresh_all_accounts(["OK", "Bad"])

    by_account = dict(results)
    assert by_account["OK"] is None
    assert by_account["Bad"] == "boom"
    # OK は保存され、Bad は保存されない
    assert mock_save.call_count == 1
    assert mock_save.call_args[0][1] == "OK"


def test_refresh_all_accounts_empty_message_exception_reports_type():
    """空メッセージの例外は例外型名で失敗として報告される。"""
    with patch.object(
        auth_module, "load_session_headers", return_value={"x-auth-token": "your-token"}
    ), patch.object(auth_module, "get_user_info", side_effect=lambda h: (_ for _ in ()).throw(RuntimeError())), patch.object(
        auth_module, "save_session"
    ) as mock_save:
        results = auth_module.refresh_all_accounts(["Alice"])

    assert results == [("Alice", "RuntimeError")]
    mock_save.assert_not_called()


def test_refresh_all_accounts_empty():
    """アカウント 0 件は空リストを返す。"""
    assert auth_module.refresh_all_accounts([]) == []


def test_wal_writes_share_single_process_lock():
    """update_config と接続時 pull / commit 時 push は同一のリエントラントロックで直列化される。

    --fresh の並列更新は複数スレッドが同一ローカルレプリカの WAL に書き込む
    ため、ロックが共有されていないと wal_insert_begin failed が毎回発生する。
    書き込みパスの commit は commit 時 push() を再入するため RLock である必要がある。
    """
    from hw_genie.core import database as db_module
    from hw_genie.core import repository as repo_module

    assert repo_module._wal_io_lock is db_module._wal_io_lock
    lock = repo_module._wal_io_lock
    lock.acquire()
    lock.acquire()  # リエントラント: 素の Lock だとここでデッドロック
    lock.release()
    lock.release()


def test_update_session_with_headers_none_alias_uses_real_name():
    """account_alias=None（-a なし / auth server 経由）でもクラッシュせず実名で保存される。"""
    info = _success_info("Alice", "a1")
    with patch.object(auth_module, "get_user_info", return_value=info) as mock_fetch, patch.object(
        auth_module, "save_session"
    ) as mock_save:
        result = auth_module.update_session_with_headers({"x-auth-token": "t"}, None)

    assert result["status"] == "success"
    # 実名 1 回のみ保存（None エイリアスでは追加保存しない）
    mock_fetch.assert_called_once()
    assert mock_save.call_count == 1
    assert mock_save.call_args[0] == (info, "Alice")


def test_update_session_with_headers_explicit_alias_saves_both_or_alias():
    """-a で別名を指定すると実名と別名の両方を保存する。"""
    info = _success_info("Alice", "a1")
    with patch.object(auth_module, "get_user_info", return_value=info), patch.object(
        auth_module, "save_session"
    ) as mock_save:
        auth_module.update_session_with_headers({"x-auth-token": "t"}, "sub1")

    saved_accounts = [call.args[1] for call in mock_save.call_args_list]
    assert saved_accounts == ["Alice", "sub1"]


def test_update_session_with_headers_default_alias_does_not_save_default():
    """account_alias="default"（旧エイリアス）は実名のみ保存され、default 行は作られない。"""
    info = _success_info("Alice", "a1")
    with patch.object(auth_module, "get_user_info", return_value=info), patch.object(
        auth_module, "save_session"
    ) as mock_save:
        auth_module.update_session_with_headers({"x-auth-token": "t"}, "default")

    saved_accounts = [call.args[1] for call in mock_save.call_args_list]
    assert saved_accounts == ["Alice"]  # default は保存されない


def test_cmd_auth_multi_account_no_arg_raises_ambiguity(capsys):
    """複数アカウント登録済みで -a なしの情報表示は AccountAmbiguityError になる。"""
    from hw_genie.core.client import AccountAmbiguityError

    _save_accounts()
    args = SimpleNamespace(
        account=None, curl=None, update=None, memo=None, info=True,
        list=False, list_names=False, fresh=False,
    )
    with pytest.raises(AccountAmbiguityError):
        cmd_auth(args)


def test_cmd_auth_curl_first_registration_no_account_arg(capsys):
    """DB 空の状態で --curl（-a なし）を実行すると、実名で登録できる（初回登録がブロックされない）。"""
    args = SimpleNamespace(
        account=None, curl='curl -H "x-auth-token: t" https://example.com',
        update=None, memo=None, info=False, list=False, list_names=False, fresh=False,
    )
    with patch("hw_genie.main.extract_headers_from_curl", return_value={"x-auth-token": "t"}), patch(
        "hw_genie.core.auth.get_user_info", return_value=_success_info("NewPlayer", "np1")
    ):
        cmd_auth(args)

    # 実名で DB に保存される（default エイリアスは作られない）
    accounts = SessionManager.list_accounts()
    assert "NewPlayer" in accounts
    assert "default" not in accounts
    out = capsys.readouterr().out
    assert "Successfully updated session for NewPlayer" in out


def test_cmd_auth_curl_with_explicit_alias(capsys):
    """--curl に -a を付けると、実名と別名の両方ではなく別名で保存される。"""
    args = SimpleNamespace(
        account="sub1", curl='curl -H "x-auth-token: t" https://example.com',
        update=None, memo=None, info=False, list=False, list_names=False, fresh=False,
    )
    with patch("hw_genie.main.extract_headers_from_curl", return_value={"x-auth-token": "t"}), patch(
        "hw_genie.core.auth.get_user_info", return_value=_success_info("NewPlayer", "np1")
    ):
        cmd_auth(args)

    # player_id の UNIQUE 制約により別名 1 行だけになる（実名行は作られない）
    accounts = SessionManager.list_accounts()
    assert "sub1" in accounts
    assert "NewPlayer" not in accounts
    assert "default" not in accounts


def test_cmd_auth_display_redacts_auth_headers_case_insensitively(capsys):
    """``auth`` の情報表示はキーの大小文字を無視して x-auth-* を伏字にする。

    ``--update '{"X-Auth-Token": ...}'`` のように大文字キーで保存された
    トークンも平文表示しない（既存の小文字キーの挙動は維持）。
    """
    SessionManager.save(
        "Alice",
        {
            "player": {"id": "redact_id", "name": "Alice"},
            "headers": {
                "X-Auth-Token": "secret-uppercase-token",
                "x-auth-session-id": "secret-session",
                "Content-Type": "application/json; charset=UTF-8",
            },
        },
    )
    args = SimpleNamespace(
        account="Alice", curl=None, update=None, memo=None, info=False,
        list=False, list_names=False, fresh=False,
    )
    cmd_auth(args)

    out = capsys.readouterr().out
    assert '"X-Auth-Token": "***"' in out
    assert '"x-auth-session-id": "***"' in out
    # 秘匿値は平文で出さない
    assert "secret-uppercase-token" not in out
    assert "secret-session" not in out
    # x-auth-* 以外のヘッダーは従来どおりそのまま表示する
    assert '"Content-Type": "application/json; charset=UTF-8"' in out


def test_prepare_info_for_json_redacts_auth_headers_without_mutating_input():
    """_prepare_info_for_json は x-auth-* のみ伏字にし、入力 dict を変更しない。"""
    from hw_genie.main import _prepare_info_for_json

    original_headers = {
        "x-auth-token": "SECRET",
        "X-Auth-Session-Id": "S",
        "Content-Type": "application/json",
    }
    info = {"headers": original_headers, "status": "success"}

    output = _prepare_info_for_json(info)

    assert output["headers"] == {
        "x-auth-token": "***",
        "X-Auth-Session-Id": "***",
        "Content-Type": "application/json",
    }
    # 入力 dict（と入れ子の headers）は変更されない
    assert original_headers == {
        "x-auth-token": "SECRET",
        "X-Auth-Session-Id": "S",
        "Content-Type": "application/json",
    }
    assert info["headers"] is original_headers
    assert output is not info


def test_prepare_info_for_json_converts_player_and_keeps_other_keys():
    """player の to_dict 変換は従来どおり行われる（ヘッダー伏字と併用）。"""
    from hw_genie.main import _prepare_info_for_json

    info = _success_info("Alice")
    output = _prepare_info_for_json(info)

    assert output["player"]["name"] == "Alice"
    assert output["headers"]["x-auth-token"] == "***"
    assert info["headers"]["x-auth-token"] == "your-token"


def test_cmd_auth_info_redacts_headers_in_stdout(capsys):
    """--info 経路の JSON 出力にもトークンが平文で出ない。"""
    _save_accounts()
    info = _success_info("Alice")
    info["headers"] = {"x-auth-token": "SECRET", "Content-Type": "application/json"}
    args = SimpleNamespace(
        account="Alice", curl=None, update=None, memo=None, info=True,
        list=False, list_names=False, fresh=False,
    )
    with patch(
        "hw_genie.main.load_session",
        return_value={"headers": {"x-auth-token": "SECRET"}},
    ), patch("hw_genie.main.update_session_with_headers", return_value=info):
        cmd_auth(args)

    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert '"x-auth-token": "***"' in out
    assert '"Content-Type": "application/json"' in out
    # 表示用の伏字が保存用データ（info）に波及しない
    assert info["headers"]["x-auth-token"] == "SECRET"


def test_cmd_auth_curl_redacts_headers_in_stdout(capsys):
    """--curl 経路の JSON 出力にもトークンが平文で出ない。"""
    info = _success_info("NewPlayer", "np2")
    info["headers"] = {"x-auth-token": "SECRET"}
    args = SimpleNamespace(
        account=None, curl='curl -H "x-auth-token: t" https://example.com',
        update=None, memo=None, info=False, list=False, list_names=False, fresh=False,
    )
    with patch(
        "hw_genie.main.extract_headers_from_curl", return_value={"x-auth-token": "t"}
    ), patch("hw_genie.main.update_session_with_headers", return_value=info):
        cmd_auth(args)

    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert '"x-auth-token": "***"' in out


def test_cmd_auth_update_redacts_headers_in_stdout(capsys):
    """--update 経路の JSON 出力にもトークンが平文で出ない。"""
    info = _success_info("Alice")
    info["headers"] = {"x-auth-token": "SECRET", "Content-Type": "application/json"}
    args = SimpleNamespace(
        account="Alice", curl=None,
        update='{"x-auth-token": "SECRET"}', memo=None, info=False,
        list=False, list_names=False, fresh=False,
    )
    with patch("hw_genie.main.update_session_with_headers", return_value=info):
        cmd_auth(args)

    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert '"x-auth-token": "***"' in out
    assert '"Content-Type": "application/json"' in out
    # 表示用の伏字が保存用データ（info）に波及しない
    assert info["headers"]["x-auth-token"] == "SECRET"


def test_redact_headers_covers_authorization_and_cookie():
    """authorization / cookie も伏字にし、それ以外は保持し、入力を変更しない。"""
    from hw_genie.main import _redact_headers

    headers = {
        "Authorization": "Bearer SECRET",
        "Cookie": "session=SECRET",
        "X-Auth-Token": "SECRET",
        "Content-Type": "application/json",
    }

    redacted = _redact_headers(headers)

    assert redacted == {
        "Authorization": "***",
        "Cookie": "***",
        "X-Auth-Token": "***",
        "Content-Type": "application/json",
    }
    assert headers["Authorization"] == "Bearer SECRET"
    assert headers["Cookie"] == "session=SECRET"
    assert headers["X-Auth-Token"] == "SECRET"


def test_cmd_auth_fresh_requires_list():
    """--fresh 単体（--list なし）は HWCliError を送出する。"""
    args = SimpleNamespace(fresh=True, list=False, list_names=False, account=None)
    with pytest.raises(HWCliError, match="--fresh requires --list"):
        cmd_auth(args)


def test_cmd_auth_fresh_with_account_refreshes_only_that_account(capsys, monkeypatch):
    """--list --fresh -a Alice は Alice のみ最新化して表示する。"""
    _save_accounts()
    monkeypatch.delenv("HW_MAX_PARALLEL", raising=False)
    with patch(
        "hw_genie.core.auth.refresh_all_accounts",
        return_value=[("Alice", None)],
    ) as mock_refresh:
        args = SimpleNamespace(fresh=True, list=True, list_names=False, account="Alice")
        cmd_auth(args)

    mock_refresh.assert_called_once_with(["Alice"], max_parallel=1)
    out = capsys.readouterr()
    assert "Alice" in out.out
    assert "Bob" in out.out


def test_cmd_auth_fresh_failure_shows_warning_and_old_values(capsys):
    """取得失敗時は stderr に警告し、DB の旧値で一覧表示を続行する。"""
    _save_accounts()
    with patch(
        "hw_genie.core.auth.refresh_all_accounts",
        return_value=[("Alice", "Alice: Auth failed"), ("Bob", None)],
    ):
        args = SimpleNamespace(fresh=True, list=True, list_names=False, account=None)
        cmd_auth(args)

    captured = capsys.readouterr()
    assert "Could not refresh 1 account(s)" in captured.err
    assert "Alice: Auth failed" in captured.err
    # 一覧は表示される（失敗アカウントも旧値のまま）
    assert "Name" in captured.out
    assert "Bob" in captured.out


def test_cmd_auth_fresh_with_list_names_is_rejected():
    """--fresh と --list-names の併用は HWCliError を送出する。"""
    args = SimpleNamespace(fresh=True, list=False, list_names=True, account=None)
    with pytest.raises(HWCliError, match="--fresh cannot be combined with --list-names"):
        cmd_auth(args)


def test_cmd_auth_fresh_list_with_list_names_is_rejected():
    """--fresh --list --list-names の 3 併用も --fresh が黙って無視されずエラーになる。"""
    args = SimpleNamespace(fresh=True, list=True, list_names=True, account=None)
    with pytest.raises(HWCliError, match="--fresh cannot be combined with --list-names"):
        cmd_auth(args)


def test_cmd_auth_list_without_fresh_skips_refresh(capsys):
    """--fresh なしの --list は refresh_all_accounts を呼ばない。"""
    _save_accounts()
    with patch(
        "hw_genie.core.auth.refresh_all_accounts",
    ) as mock_refresh:
        args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
        cmd_auth(args)

    mock_refresh.assert_not_called()
    assert "Bob" in capsys.readouterr().out


def test_cmd_auth_list_labels_updated_column_as_last_update(capsys, monkeypatch):
    """--list の保存時刻列は認証情報またはステータスの保存時点であることを見出しで示す。"""
    import re

    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    _save_accounts()
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)
    out = capsys.readouterr().out
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    header = next(
        line for line in out.splitlines() if ansi.sub("", line).lstrip().startswith("Name")
    )
    cells = [cell.strip() for cell in ansi.sub("", header).split(" | ")]
    assert "Last update (Asia/Tokyo)" in cells
    assert "Updated (" not in ansi.sub("", out)


def test_cmd_auth_fresh_reflects_new_values_in_table(capsys):
    """--fresh の取得結果が DB を経由して一覧表に反映される（配線の検証）。"""

    def fake_refresh(accounts, max_parallel=4):
        # refresh_all_accounts の実挙動を模し、実 DB へ書き込む
        for acc in accounts:
            SessionManager.save(
                acc,
                {"player": {"id": "a1" if acc == "Alice" else "b1",
                            "name": acc, "gold": 31415926}},
            )
        return [(acc, None) for acc in accounts]

    _save_accounts()
    with patch(
        "hw_genie.core.auth.refresh_all_accounts",
        side_effect=fake_refresh,
    ):
        args = SimpleNamespace(fresh=True, list=True, list_names=False, account=None)
        cmd_auth(args)

    out = capsys.readouterr().out
    assert "31.4M" in out


def test_cmd_auth_list_never_truncates_long_memo(capsys, monkeypatch):
    """幅が広い端末では長い Memo が「...」なしで全文表示される。"""
    # 列幅は HWGENIE_TZ に依存するため、.env 有無に関わらず決定的にする
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    monkeypatch.setenv("COLUMNS", "120")
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}, "memo": "x" * 50})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    # 全文が欠落なく表示される（50 文字すべて）
    assert out.replace(" ", "").count("x") == 50
    # どの行も Memo 列幅（ヘッダーから導出）を超えない＝折り返し境界が正しい
    header = out.splitlines()[1]
    memo_col_width = len(header) - header.rindex(" | ") - 3
    assert "x" * (memo_col_width + 1) not in out
    assert "..." not in out


def test_cmd_auth_list_continuation_rows_blank_fixed_columns(capsys, monkeypatch):
    """継続行は固定列が空白埋めになり、アカウント名は1行目のみ。"""
    monkeypatch.setenv("COLUMNS", "120")
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}, "memo": "first line\nsecond line\nthird line"})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    for fragment in ("first line", "second line", "third line"):
        assert fragment in out
    assert out.count("Alice") == 1
    # 継続行は Name 列が空（"Alice" の5幅ぶん）で始まる
    assert "\n" + " " * 5 + " |" in out


def test_cmd_auth_list_wraps_memo_on_narrow_terminal(capsys, monkeypatch):
    """狭い端末では Memo が複数行に折り返され、内容が欠落しない。"""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("COLUMNS", "60")
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}, "memo": "ABC DEF GHI JKL MNO"})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    for fragment in ("ABC DEF", "GHI JKL", "MNO"):
        assert fragment in out
    # メモ全体は 19 幅あるため、列幅 ≤10 なら必ず折り返しが発生する
    # （ヘッダーから導出し、列幅が広がって空回りするのを防ぐ）
    hdr = out.splitlines()[1]
    memo_col = len(hdr) - hdr.rindex(" | ") - 3
    assert memo_col <= 10
    assert "..." not in out


def test_cmd_auth_list_memo_width_floors_at_ten(capsys, monkeypatch):
    """Memo 列は最小 10 幅でクランプされ、それより狭い端末でも同じ描画になる。"""
    # 列幅は HWGENIE_TZ に依存するため、.env 有無に関わらず決定的にする
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    memo = "x" * 50
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}, "memo": memo})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)

    # 固定列合計はヘッダーだけで 45 幅を超えるため、COLUMNS=40/60 はどちらも
    # フロア 10 に張り付く（ヘッダー改名等で固定列が多少変わっても成立する堅牢な値）
    monkeypatch.setenv("COLUMNS", "40")
    cmd_auth(args)
    out_40 = capsys.readouterr().out

    monkeypatch.setenv("COLUMNS", "60")  # フロア 10 に張り付く
    cmd_auth(args)
    out_60 = capsys.readouterr().out

    assert out_40 == out_60
    assert out_60.replace(" ", "").count("x") == 50


def test_cmd_auth_list_columns_are_content_driven(capsys, monkeypatch):
    """固定列幅は最長セルに合わせて調整され、名前は省略されない。"""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)

    SessionManager.save("Al", {"player": {"id": "a1", "name": "Al"}})
    cmd_auth(args)
    short = capsys.readouterr().out
    # Name 列 = max(ヘッダー "Name"=4, "Al"=2) = 4 → 最初の「 | 」は 4 文字目
    assert short.splitlines()[1].index(" | ") == 4

    SessionManager.save(
        "AQuiteLongAccountName",
        {"player": {"id": "a2", "name": "AQuiteLongAccountName"}},
    )
    cmd_auth(args)
    long = capsys.readouterr().out
    # 長い名前は省略されず全文表示され、Name 列が内容に合わせて伸びる
    assert "AQuiteLongAccountName" in long
    assert long.splitlines()[1].index(" | ") >= 20


def test_cmd_auth_list_plain_when_not_tty(capsys, monkeypatch):
    """非 TTY（パイプ・ログ）では ANSI コードが出力されない。"""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice", "level": 130, "energy": 5000, "arena_rank": 1}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)
    assert "\033[" not in capsys.readouterr().out


def test_cmd_auth_list_colors_when_supported(capsys, monkeypatch):
    """TTY ではヘッダー・名前・順位・エネルギー超過が意味別に色付けされる。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice", "level": 130, "energy": 5000, "arena_rank": 1, "grand_rank": 5}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    assert "\033[1;36m" in out  # ヘッダー太字+シアン
    assert "\033[1m" in out  # 名前太字
    assert "\033[33m" in out  # Arena 1位 = 金
    assert "\033[32m" in out  # GA 5位 = 緑
    assert "\033[31m" in out  # Energy 5000 > 上限 190 = 赤


def test_cmd_auth_list_colors_string_and_float_ranks(capsys, monkeypatch):
    """文字列・float の順位も数値化されて色付く。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}})
    raw = {
        "player": {
            "id": "a1",
            "name": "Alice",
            "level": 130,
            "energy": 39,
            "arena_rank": "1",
            "grand_rank": 5.0,
        }
    }
    monkeypatch.setattr(
        SessionManager, "load", classmethod(lambda cls, account="default": raw)
    )
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    assert "\033[33m" in out  # Arena "1" = 金
    assert "\033[32m" in out  # GA 5.0 = 緑


def test_cmd_auth_list_rule_width_matches_plain_header(capsys, monkeypatch):
    """罫線はプレーンなヘッダー幅と一致する（ANSI コードを幅に数えない）。"""
    import re

    from hw_genie.core.utils import display_width

    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice", "level": 130, "energy": 39, "arena_rank": 2}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    lines = capsys.readouterr().out.splitlines()
    header_idx = next(i for i, line in enumerate(lines) if "\033[1;36m" in line)
    rule_line = lines[header_idx + 1]
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    assert display_width(ansi.sub("", lines[header_idx])) == display_width(ansi.sub("", rule_line))


def test_cmd_auth_list_continuation_same_color_as_first_line(capsys, monkeypatch):
    """継続行は 1 行目と同じ色（非ゼブラ行では dim にならない）。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    monkeypatch.setenv("COLUMNS", "120")
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice"}, "memo": "first line\nsecond line"})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    lines = capsys.readouterr().out.splitlines()
    continuation = next(line for line in lines if "second line" in line)
    assert "\033[2m" not in continuation


def test_cmd_auth_list_zebra_dims_even_rows(capsys, monkeypatch):
    """偶数番目のアカウント行は dim されるが、色付きセルは色を保つ。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice", "level": 130, "energy": 39, "arena_rank": 2}})
    SessionManager.save("Bob", {"player": {"id": "b1", "name": "Bob", "level": 130, "energy": 5000, "arena_rank": 1}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    lines = capsys.readouterr().out.splitlines()
    first = next(line for line in lines if "Alice" in line)
    second = next(line for line in lines if "Bob" in line)
    assert first.startswith("\033[1m") and not first.startswith("\033[1;2m")
    # ゼブラ行: 名前は dim されるが、Arena 1位=金 と Energy 超過=赤 は dim されない
    assert second.startswith("\033[1;2m")
    assert "\033[2m" in second  # 無色セル（Gold 等）は dim
    assert "\033[33m" in second
    assert "\033[2;33m" not in second
    assert "\033[31m" in second
    assert "\033[2;31m" not in second


def test_cmd_auth_list_registration_order(capsys, monkeypatch):
    """auth --list は名前順ではなく登録順（id 順）で表示される。"""
    monkeypatch.setenv("HWGENIE_TZ", "Asia/Tokyo")
    SessionManager.save("Zulu", {"player": {"id": "z1", "name": "Zulu"}})
    SessionManager.save("Alpha", {"player": {"id": "a1", "name": "Alpha"}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    lines = capsys.readouterr().out.splitlines()
    zulu_idx = next(i for i, line in enumerate(lines) if "Zulu" in line)
    alpha_idx = next(i for i, line in enumerate(lines) if "Alpha" in line)
    assert zulu_idx < alpha_idx


def test_cmd_auth_list_energy_not_red_below_cap(capsys, monkeypatch):
    """上限以下の Energy は赤にならない（低スタミナは無色）。"""
    monkeypatch.setattr("hw_genie.core.utils.supports_color", lambda stream=None: True)
    SessionManager.save("Alice", {"player": {"id": "a1", "name": "Alice", "level": 130, "energy": 39, "arena_rank": 2}})
    args = SimpleNamespace(fresh=False, list=True, list_names=False, account=None)
    cmd_auth(args)

    out = capsys.readouterr().out
    assert "\033[31m" not in out
    assert "\033[32m" in out  # Arena 2位 = 緑 は付く


def test_cmd_auth_curl_without_headers_raises_curl_extraction():
    """x-auth-* を含まない curl では CurlExtractionError を送出する。"""
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account=None,
        memo=None, curl="curl https://example.invalid/", update=None,
    )
    with pytest.raises(CurlExtractionError, match="Could not extract x-auth-"):
        cmd_auth(args)


def test_cmd_auth_memo_unregistered_raises_account_not_found(monkeypatch):
    """--memo 対象が DB に無い場合は AccountNotFoundError を送出する。"""
    monkeypatch.setattr(SessionManager, "load", classmethod(lambda cls, account: None))
    monkeypatch.setattr("hw_genie.main.resolve_account", lambda account: "Ghost")
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account="Ghost",
        memo="hi", curl=None, update=None,
    )
    with pytest.raises(AccountNotFoundError, match="not found in database"):
        cmd_auth(args)


def test_cmd_auth_display_missing_session_raises_session_not_found(monkeypatch):
    """表示時にセッションが無い場合は SessionNotFoundError を送出する。"""
    monkeypatch.setattr("hw_genie.main.resolve_account", lambda account: "Ghost")
    monkeypatch.setattr("hw_genie.main.load_session", lambda account: None)
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account="Ghost",
        memo=None, curl=None, update=None, info=False,
    )
    with pytest.raises(SessionNotFoundError, match="Session not found for account 'Ghost'"):
        cmd_auth(args)


def test_cmd_auth_update_unparsable_json_raises_curl_extraction():
    """不正な JSON の --update では CurlExtractionError を送出する。"""
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account=None,
        memo=None, curl=None, update="{not json",
    )
    with pytest.raises(CurlExtractionError, match="Failed to parse headers"):
        cmd_auth(args)


@pytest.mark.parametrize("payload", ["123", "[]", "null"])
def test_cmd_auth_update_nonobject_json_raises_curl_extraction(payload):
    """JSON オブジェクトでない --update では CurlExtractionError を送出する。"""
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account=None,
        memo=None, curl=None, update=payload,
    )
    with pytest.raises(CurlExtractionError, match="expected a JSON object"):
        cmd_auth(args)


def test_cmd_auth_update_failure_raises_session_update(monkeypatch):
    """セッション更新が失敗ステータスを返した場合は SessionUpdateError を送出する。"""
    monkeypatch.setattr(
        "hw_genie.main.update_session_with_headers",
        lambda headers, account: {"status": "error", "message": "boom-api-error"},
    )
    args = SimpleNamespace(
        fresh=False, list=False, list_names=False, account=None,
        memo=None, curl=None, update='{"x-auth-token": "t"}',
    )
    with pytest.raises(SessionUpdateError, match="boom-api-error"):
        cmd_auth(args)
