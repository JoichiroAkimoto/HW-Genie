from collections.abc import Mapping
from typing import Any
from .repository import SessionRepository, AccountData
from .signing import SIGNATURE_HEADER


class SessionManager:
    repo = SessionRepository()

    @classmethod
    def save(cls, account: str, data: AccountData) -> None:
        account = account.strip()
        resolved_account = account
        accounts = cls.list_accounts()
        # 完全一致（トリム済み）を最優先する。``Carol`` と ``carol`` が
        # 別アカウントとして登録されている場合、case-insensitive の最初の一致
        # （id 順）に任せると ``save("carol")`` が Carol 行を書き換えて
        # しまうため。完全一致が無ければ大文字小文字・前後空白を区別せずに
        # 一致する既存エイリアスへ解決し、DB のエイリアス揺れを防ぐ。
        # 未登録ならトリム済みの入力をそのまま使う。
        if account in accounts:
            resolved_account = account
        else:
            match = next((a for a in accounts if a.strip().lower() == account.lower()), None)
            resolved_account = match if match else account

        # PlayerStatus などのオブジェクトを辞書に変換して JSON シリアライズ可能にする
        save_data = data.copy()
        player: Any = save_data.get("player")
        if player and hasattr(player, "to_dict"):
            save_data["player"] = player.to_dict()

        # 読み取り境界（load）と同じ不変条件を保存境界でも担保する。
        # 署名はリクエストごとに再計算する使い捨ての値なので保存しない。
        save_data = cls._drop_signature_header(save_data)

        cls.repo.save_data(resolved_account, save_data)

    @classmethod
    def list_accounts(cls) -> list[str]:
        return cls.repo.list_accounts()

    @classmethod
    def resolve_alias_by_player_ref(cls, ref: str) -> str | None:
        """Resolve an alias from ``player_id`` or a unique player name."""
        return cls.repo.resolve_alias_by_player_ref(ref)

    @classmethod
    def load(cls, account: str = "default") -> AccountData:
        account = account.strip()
        data = cls.repo.get_data(account)

        # もし見つからず、かつ大文字小文字の違いがある可能性を考慮して再検索
        if not data:
            accounts = cls.list_accounts()
            # 大文字小文字および前後の空白を区別せずに一致するものを探す
            match = next((a for a in accounts if a.strip().lower() == account.lower()), None)
            if match:
                data = cls.repo.get_data(match)

        return cls._drop_signature_header(data)

    @staticmethod
    def _drop_signature_header(data: AccountData) -> AccountData:
        """``x-auth-signature`` を除外したデータを返す（load / save 共通）。

        署名は送信のたびに body / request-id から再計算する使い捨ての値で、
        保存済みの値を使い回すと ``Invalid signature`` になる。旧バージョンが
        保存した行には署名が残っているため、読み取り（load）境界で常に除外し、
        書き込み（save）時にも保存対象から外す。``load`` は新しい dict を返す
        だけで DB 行は書き換えないため、既存行の署名は次回 save まで物理的に
        残り得る。

        ``headers`` が dict でない場合は従来どおり何もしない。
        """
        if not data:
            return data
        headers = data.get("headers")
        if not isinstance(headers, dict):
            return data
        cleaned = {
            key: value
            for key, value in headers.items()
            if str(key).lower() != SIGNATURE_HEADER
        }
        if len(cleaned) == len(headers):
            return data
        return {**data, "headers": cleaned}

    @classmethod
    def update_player_statuses(
        cls, statuses: Mapping[str, Mapping[str, Any]], updated_at: str
    ) -> None:
        """Persist fetched player statuses in one transaction (headers untouched)."""
        cls.repo.update_player_statuses(
            {account.strip(): dict(player) for account, player in statuses.items()},
            updated_at=updated_at,
        )

    @classmethod
    def get_last_mission_id(cls, account: str = "default") -> int | None:
        account = account.strip()
        return cls.load(account).get("last_item_raid_mission_id")

    @classmethod
    def set_last_mission_id(cls, mission_id: int | str, account: str = "default") -> None:
        account = account.strip()
        # 文字列（例: "100"）で渡されても int に正規化してから比較・保存する
        mission_id = int(mission_id)
        # 現在値と同値なら書き込みトランザクションをスキップする
        # （WAL 競合リトライの対象を減らす。読み取りのみで済む場合は軽い）
        if cls.get_last_mission_id(account) == mission_id:
            return
        # 大文字小文字および前後の空白を区別せずに正しいエイリアスを特定する
        resolved_account = account
        accounts = cls.list_accounts()
        match = next((a for a in accounts if a.strip().lower() == account.lower()), None)
        if match:
            resolved_account = match
        
        cls.repo.update_config(resolved_account, {"last_item_raid_mission_id": mission_id})

    @classmethod
    def build_item_raid_payload(cls, account: str = "default") -> dict[str, Any] | None:
        """Build an item-raid payload for ``account`` from the stored mission id.

        Returns ``None`` when no mission id is configured for the account
        (item raid should then be skipped). The payload structure (``calls`` /
        ``ident`` / ``context``) lives here so callers (e.g. the parallel
        runner) don't have to know the API request shape.
        """
        account = account.strip()
        mission_id = cls.get_last_mission_id(account)
        if not mission_id:
            return None
        return {
            "mission_id": mission_id,
            "calls": [
                {
                    "name": "missionRaid",
                    "args": {"id": mission_id, "times": 10},
                    "context": {"actionTs": 0},
                    "ident": "body",
                }
            ],
        }
