---
name: power-tournament
description: HW-Genie を使用して Power Tournament（Hero / Titan）の状態とグループ上位 N 名（既定3、ポイント・パワー・サーバー・最終ログイン・Activity/Titanite/Prestige）をアカウントごとに表示し、受取可能な報酬を受け取ります。
---
# Power Tournament Skill (HW-Genie 版)

## ワークフロー
> **Tip**: 複数アカウントを使用している場合は、事前に `uv run hw-genie auth --list` で正しいアカウント別名を確認してください。`multi` は登録済み全アカウントを対象にします。

1. **確認（読み取りのみ）**:
   ```bash
   uv run hw-genie power-tournament --dry-run -a <アカウント名>
   uv run hw-genie multi power-tournament --dry-run
   ```
   - 開催種別（Titan / Hero）・残り時間・自分の順位/当日ポイント・当日報酬
   - グループ上位 N 名（既定 3、`--top N` で最大 50）の名前・ポイント・最終ログイン
   - 受取可能（claimable）な報酬数
2. **受取実行**（ユーザーが明示的に指示した場合、または定期運用として承認済みの場合）:
   ```bash
   uv run hw-genie power-tournament -a <アカウント名>
   uv run hw-genie multi power-tournament
   ```
   - `currentDayRewards` の `isFarmed == 0` かつ当日ポイントが閾値以上の報酬だけを受け取ります。
   - 受取済み（`NotAvailable` / `already farmed`）は received に含め、未知エラーは failed として未受取に残します。
   - `multi` は報酬受取のみで資源を消費しないため `--yes` は不要です。

## 挙動と注意
- Hero / Titan は `powerTournament_getState` の `type` から自動判定します（`titans` → Titan、`heroes` → Hero）。
- ランキングは `powerTournament_getGroupInfo` の `points` を降順ソートして算出します。同点は同じ順位になります（競技順位: 900, 900, 500 → 1, 1, 3）。userId 昇順は同点内の表示順を決めるためだけに使い、順位を連番で割り当てるものではありません。最終ログインは `users[userId].lastLoginTime`、サーバー番号は `serverId` です。
- パワー（イベント種別）と Activity/Titanite/Prestige は `users` に含まれていればそれを使います。実測した Titan のレスポンスでは基本情報のみのため、パワーは `clanInvites_search`（`args.id` = userId、Hero は `heroesPower` / Titan は `titansPower` の片方で合計はしない）、Activity/Titanite/Prestige は `clanGetInfo {"clanId": ...}` の `membersStat` で補完します（累計値は Week 列）。`getState` の `type` が Titan / Hero のどちらでも判定できない場合は、誤った種別のパワーを出さないよう取得をスキップし警告のみ表示します。
- ランキング取得に失敗しても、状態表示と報酬受取は実行されます。そのアカウントは失敗として exit 1 になります。クラン統計の取得失敗は警告のみで、ランキングは表示されます。
- イベント未開催（`NotAvailable`）は正常終了（exit 0）です。
- 最終ランキング報酬は自動受取しません（`finalRewardFarmed` は表示のみ）。イベント終了後にゲーム内で受け取ってください。
- ランキング表は上位 N 名（既定3）に自分を加えて表示します。自分が上位 N 名に入っている場合は重複させず N 行のまま、入っていない場合は実際の順位で末尾に 1 行追加します（既定4行）。
- 色分け: 1位は黄色、2〜14位は緑。自分の行は Points をシアン＋太字で強調し、`← you` を付けます（名前自体は装飾しません）。
- ヘッダーはアカウント名・種別・順位・残り時間・当日ポイント・当日報酬を1行にまとめ、ランキングを表示できる場合はその下に `ーランキングー` の見出しを表示します。最終ログインは年を省略した `MM-DD HH:MM (経過時間)` 形式です。
- イベント終了間際の監視には `--dry-run` を繰り返し使えます。受取は冪等です。

## 出力例
```
  ℹ️  Alice Power Tournament (Titan) #2 | ⌛1d 5h | Today's Points: 6.0K | Rewards: received 2 / unreceived 1
ーランキングー
  # | Name  | Points | Power | Srv | ⚡Activity T/W | 💎Titanite T/W | ⭐Prestige T/W | Last login
  ------------------------------------------------------------------------------------------------------
  1 | Bob   | 104.5K | 1.2M  | 161 | 1.8K/43.6K    | 321/30.2K      | 520/44.1K      | 11-24 19:05 (2h)
  2 | Alice | 98.7K  | 7.5M  | 161 | 25.0K/123.5K  | 900/21.0K      | 400/39.0K      | 11-24 19:05 (2h) ← you
```

各列の幅は表示内容（ヘッダーと最も長い値）から自動算出されます。`Name` は最大 18 表示幅で切り詰め、名前が短ければ列も狭くなります（上の例は幅が詰まった状態）。`← you` は最終列の後ろに付き、列幅には含みません。

`Power` は `clanInvites_search` の `heroesPower`（Hero）または `titansPower`（Titan）の片方（`users` に同フィールドがあれば優先）。取得失敗時のみ `-`。
`⚡Activity / 💎Titanite / ⭐Prestige T/W` は today/week（week は累計値）です。

## 完了後の報告
- 開催種別・自分の順位/当日ポイント・残り時間・当日報酬（received / unreceived）
- 上位 N 名（既定3、自分を含む）のポイント・パワー・サーバー・最終ログイン、Activity/Titanite/Prestige（Today/Week）
- 受取済み／未受取件数（received / unreceived）と失敗件数
- `multi` の場合はアカウント別ブロック、state を取得できたアカウントがある場合のみ received / unreceived の合計（`--dry-run` 時は claimable も）、失敗一覧

## 注意
- 実在のプレイヤー名・アカウント名をコード・ドキュメント・テストに書かないでください（AGENTS.md の「不変条件」）。例は `Alice` / `Bob` を使います。
- 認証エラー時は新しい `curl` の提供または `auth-server` の起動を促してください。
