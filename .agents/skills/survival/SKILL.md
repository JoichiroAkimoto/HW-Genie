---
name: survival
description: HW-Genie を使用して、キャンペーンの一日一回ミッション（Survival Campaign、mission ID 219）を、実行可能か確認してから 1 回だけ実行します。
---
# Survival Campaign (HW-Genie 版)
## 概要
`missionGetAll` の `id=219` を読み、`triesSpent == 0` のときだけサバイバルミッションを実行します。チームはゲームの保存チーム `teamGetAll.mission` と `teamGetFavor.mission` をそのまま使い、`missionStart` → ゲーム内エンジンで `progress` 計算 → `missionEnd` の順に進みます。

- **実行可否**: `triesSpent > 0` なら送信せずにスキップします（終了コード 0）。`missionGetAll` に ID が無い場合はエラーです。
- **戦闘 progress**: `missionEnd` の `progress` はサーバーがクライアント戦闘ログとして検証します（serverVersion 304 実測）。空配列・`null`・省略・他アカウントのログ・手組みの値は `Invalid battle` になり、`triesSpent` は消費されません。そのため ToE と同じ auth-server ブリッジ（userscript の `BattlePresets` / `BattleInstantPlay`）で計算します。
- **失敗時**: ブリッジが応答しない、シミュレーションに失敗した場合（dummy loss を含む）、`missionStart` が失敗、`missionEnd` が `Invalid battle` などの場合は `missionEnd` を送らず（または送信済みの失敗として）報告します。失敗した `Invalid battle` は当日の挑戦回数を消費しません。
- **実装**: `src/python/hw_genie/commands/survival.py`。API 仕様は `docs/api/QUEST_API.md` の `missionStart` / `missionEnd` を参照。

## ワークフロー
> **Tip**: 複数アカウントでは `-a` で実名を指定します。`uv run hw-genie auth --list` で別名を確認できます。

1. まず可用性とチームを確認します（`missionStart` / `missionEnd` は送りません）。
   ```bash
   uv run hw-genie survival -a Alice --dry-run
   ```
2. 実行します（対話確認あり。自動実行は `--yes`）。
   ```bash
   uv run hw-genie survival -a Alice
   uv run hw-genie survival -a Alice --yes
   ```
3. ブリッジの接続先・待ち時間を変える場合:
   ```bash
   uv run hw-genie survival -a Alice --yes \
     --bridge-url http://127.0.0.1:8765 --bridge-timeout 180
   ```
4. ゲーム更新で `Invalid battle` になる場合はバトル設定を切り替えて再試行します（既定は `get_pve`。`battle.battleConfig` に対応した userscript が必要）。
   ```bash
   uv run hw-genie survival -a Alice --yes --battle-config get_missionBoss
   ```

## 前提
- `auth-server` が起動し、対象アカウントのゲームタブで userscript が動作している必要があります（ToE の hybrid と同じブリッジ）。ブリッジが無い場合は実行せず、当日の挑戦回数は減りません。
- `/health` は auth-server 自体の応答だけを確認するもので、userscript がポーリングしているかまでは判定しません。そのため最初の試行は `--bridge-timeout` の満了まで待つことがあります。
- `missionStart` 後にブリッジが失敗した場合、ゲーム内ではミッションが開始されたまま残ることがあります。その状態では次の `missionStart` が失敗するため、ゲームタブを再読み込みしてから再実行してください。
- ミッション ID は既定 219。別 ID を試す場合だけ `--mission-id` を指定します。
