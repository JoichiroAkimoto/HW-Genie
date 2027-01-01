---
name: fates-wish
description: HW-Genie を使用して Fate's Wish（Wheel of Fortune）の Wish Coin をすべて spin し、Vault of Fate をすべて Treasure of Fate（Amira's game）で消費します。
---
# Fate's Wish (HW-Genie 版)

## 概要
`wheelOfFortune_getState` で状態と残高を確認し、Wish Coin（`wheelTicketBalance`）をすべて spin、Vault of Fate（`superGameTicketBalance`）をすべて Treasure of Fate に使います。

- **spin**: `wheelOfFortune_spin` を 1 リクエストあたり最大 10 個で実行します。API が受理する `count` は **1 と 10** で、2〜9 は `NotAvailable` を返すため、残りが 10 個未満のときは 1 個ずつ送ってすべて消費します（実機確認: 残り 8/9 個で `count=8/9` は `NotAvailable`、`count=1` は成功）。
- **Treasure of Fate**: 進行中（`event.state == "choosing"`）のゲームがあれば先に `wheelOfFortune_chooseSuperGame`（`choice="blackBox"`）で完了させます。その後 `superGameTicketBalance` が残っているだけ `wheelOfFortune_startSuperGame` を開始し、`choosing` の間は `chooseSuperGame` を繰り返します。`superGameResult.type == "continued"` は継続可能なので、最終結果（例: `blackBox`）が出て `state == "idle"` になるまで選択します。新規開始では開始応答で `superGameTicketBalance` がちょうど 1 減ることを要求し、`choosing` 中は `chooseSuperGame` のすべての応答（`continued` 応答を含む）で残高が変化しないことを要求します。増加・2 以上の減少・選択中の任意の変化は失敗（exit 1）として停止します。
- **枯渇・エラー時の挙動**: `wheelOfFortune_spin` と `wheelOfFortune_startSuperGame` の `NotEnough` は正常停止として扱い失敗にしません（exit 0）。`wheelOfFortune_chooseSuperGame` は `NotEnough` を含むすべての ERROR を失敗（exit 1）として扱います。spin 応答では `wheelTicketBalance` が要求した `count` だけちょうど減ることを要求し、一致しない場合は失敗（exit 1）として停止してその spin の報酬は集計しません。spin / `startSuperGame` / `chooseSuperGame` の通信・パース・スキーマ/レスポンス検証失敗（`UNEXPECTED`、必須フィールド欠落、状態/type/reward フィールドの不正、負の報酬、`startSuperGame` の開始状態が `choosing` 以外、`chooseSuperGame` の状態/type 不一致など）はすべて `FatesWishReadError` となり失敗（exit 1）します。認証エラーは `HWAuthError` のまま上位へ伝播します。`wheelOfFortune_getSuperPrizes` の失敗（`UNEXPECTED` を含む）は警告のみで、exit code には影響しません。
- **状態確認**: `wheelOfFortune_getState` と `wheelOfFortune_getSuperPrizes` を読み取ります。`getSuperPrizes` が失敗した場合も警告を表示して処理を続け、super prizes 件数は `-` と表示します。`getState` に含まれる既存の `superGameResult` は表示のみで、報酬サマリには集計しません。報酬は spin の `spinResults` と、Treasure of Fate の最終結果（`type != "continued"` かつ `state == "idle"`）1 回分の `superGameResult.receivedReward` を集計します。`quests` 同梱は無視します（`questFarm` しません）。

## ワークフロー
> **Tip**: 複数アカウントを使用している場合は、事前に `uv run hw-genie auth --list` で正しいアカウント別名を確認することを推奨します。
> 旧コマンド名 `fats-wish` / `multi fats-wish` も互換エイリアスとして受け付けます（正式名は `fates-wish`）。

1. 現況確認（読み取りのみ、spin も Treasure of Fate も実行しない）:
   ```bash
   uv run hw-genie fates-wish -a Alice --dry-run
   ```
   `event.state`（`choosing` なら進行中の Treasure of Fate あり）、`wheelTicketBalance`（Wish Coins）、`superGameTicketBalance`（Vault of Fate）、`superGameResult`（type と receivedReward 概要。表示のみで報酬集計には含めない）、super prizes の件数（0 件でも `0`、取得失敗時は `-`）を表示し、実行計画を出します。
2. すべて実行（Wish Coin を spin → 得られた Vault of Fate で Treasure of Fate）:
   ```bash
   uv run hw-genie fates-wish -a Alice
   ```
3. 全アカウント一括:
   ```bash
   uv run hw-genie multi fates-wish --dry-run
   uv run hw-genie multi fates-wish
   ```

## 引数
| コマンド | 引数 | 説明 |
|---|---|---|
| `fates-wish` / `multi fates-wish` | `--dry-run` | 状態・残高・実行計画の表示のみ。操作 RPC（spin / startSuperGame / chooseSuperGame）は送らない |
| `multi fates-wish` | accounts（位置引数） / `--parallel N` / `--debug` / `--quiet` | 対象アカウントと並列数。`--dry-run` は逐次実行 |

## 出力と終了コード
- 単体実行の最終サマリ: `Spins: N coin(s) in R request(s)`、`Treasure of Fate: G game(s) (C choice(s))`、実行後の Wish Coins / Vault of Fate 残高、集計報酬（`format_reward_key` でライブラリの名称へ解決し、未登録は `category:id xN` のまま）、失敗数と停止理由。
- `--dry-run` は状態と「Wish Coins を何リクエストで spin するか」「Vault of Fate で何ゲーム実行するか」を表示し、`Dry-run: no spins or super games executed.` で終了します。
- 終了コード: `wheelOfFortune_spin` / `wheelOfFortune_startSuperGame` の `NotEnough` による枯渇停止は 0 ゲーム/0 spin でも exit 0。`wheelOfFortune_getState` の失敗（`UNEXPECTED`・API エラー・検証失敗）は `run_fates_wish` が `FatesWishReadError` を捕捉して `result.error` に記録し、単体 CLI では `HWCliError` 経由で exit 1、`multi fates-wish` では該当アカウントを失敗として記録します（`FatesWishReadError` は送出しません）。spin / `startSuperGame` / `chooseSuperGame` の通信・パース・スキーマ/レスポンス検証失敗（`UNEXPECTED`、必須フィールド欠落、状態/type/reward フィールドの不正、負の報酬、`startSuperGame` の開始状態が `choosing` 以外、`chooseSuperGame` の状態/type 不一致など）は `FatesWishReadError` として exit 1、spin / `startSuperGame` の `NotEnough` 以外の ERROR、`chooseSuperGame` のすべての ERROR（`NotEnough` を含む）、および残高ガード違反（spin 応答で `wheelTicketBalance` が要求した `count` だけちょうど減らない、新規開始で `superGameTicketBalance` がちょうど 1 減らない、`choosing` 中のいずれかの `chooseSuperGame` 応答で `superGameTicketBalance` が変化する）は、`FatesWishReadError` ではなく `failed` 件数と `last_error` に記録され exit 1。spin の残高不一致ではその spin の報酬は集計しません。`wheelOfFortune_getSuperPrizes` の失敗（`UNEXPECTED` を含む）は警告のみで exit code には影響しません。
- `multi fates-wish` のサマリ表は `Account | 🎡 Spins | 🎁 Games | ❌ Failed | ℹ️ Note`。`Failed` 列は失敗操作の計数、`Note` にエラー理由・状態・報酬を表示します。報酬は Note 内で最大2個/行（横幅が長くなる場合は早めに改行）で複数行表示します。全アカウントの報酬合計がある場合は表の下に `🎁 Total rewards: ...` を表示します。

## 実装
- ロジック: `src/python/hw_genie/commands/fates_wish.py`（状態取得・spin ループ・Treasure of Fate の start/choose ループ・結果集計）
- API 仕様: [docs/api/FATES_WISH_API.md](../../../docs/api/FATES_WISH_API.md)
- multi: `runner.fates_wish_routine` / `runner.summarize_fates_wish`（結果は `run_logs` に保存されます）

## 注意
- 実在のプレイヤー名・アカウント名をコード・ドキュメント・テストに書かないでください（AGENTS.md の「不変条件」）。例は `Alice` / `Bob` を使います。
- 認証エラー時は新しい `curl` の提供または `auth-server` の起動を促してください。
