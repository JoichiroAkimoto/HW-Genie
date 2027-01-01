---
layout: page
title: Fate's Wish API Reference
description: Fate's Wish（Wheel of Fortune）の状態確認・Wish Coin spin・Treasure of Fate API
---

# Fate's Wish API Reference

Fate's Wish（Wheel of Fortune）は Wish Coin を消費して `wheelOfFortune_spin` を回し、獲得した Vault of Fate を使って Amira の Treasure of Fate（`wheelOfFortune_startSuperGame` → `wheelOfFortune_chooseSuperGame`）を進めるイベントです。

`hw-genie fates-wish` / `multi fates-wish` はこの API を使って、所持している Wish Coin をすべて spin し、Vault of Fate をすべて Treasure of Fate に使います（詳細は [fates-wish スキル](../../.agents/skills/fates-wish/SKILL.md)）。

## Endpoint

```
POST https://heroes-wb.nextersglobal.com/api/
Content-Type: application/json; charset=UTF-8
```

`HWClient.call` は送信時に、各 call に `context` が含まれている場合のみその `context.actionTs` を現在時刻に更新します。HW-Genie の Fate's Wish リクエストは下記のように `context` を含めずに送信するため、`actionTs` は付与されません。`ident` は単一コールなら `body` で構いません。

---

## 状態確認

### Request

HW-Genie は状態確認で `wheelOfFortune_getState` と `wheelOfFortune_getSuperPrizes` を個別の単一コール（各リクエストに 1 call、`ident: "body"`）として送信します。

```json
{"calls": [{"name": "wheelOfFortune_getState", "args": {}, "ident": "body"}]}
```

```json
{"calls": [{"name": "wheelOfFortune_getSuperPrizes", "args": {}, "ident": "body"}]}
```

### Response Structure (`wheelOfFortune_getState`)

```json
{
  "results": [{
    "ident": "body",
    "result": {
      "response": {
        "event": {
          "id": 3115000001,
          "state": "idle",
          "totalSpins": 30,
          "tutorialCompleted": true,
          "superGame": null
        },
        "wheelTicketBalance": 9,
        "superGameTicketBalance": 0,
        "spinResults": [
          {"reward": {"consumable": {"85": 2000}}}
        ],
        "superGameResult": null,
        "tutorialResources": null
      }
    }
  }]
}
```

| フィールド | 説明 |
|---|---|
| `event.state` | `idle`（待機中）/ `choosing`（Treasure of Fate の選択中） |
| `event.totalSpins` | 累計 spin 回数 |
| `event.superGame` | `choosing` 中の選択情報（`currentStep`、`currentRegularReward`、`forceBlackBox`）。待機中は `null` |
| `wheelTicketBalance` | 所持 Wish Coin 数。`wheelOfFortune_spin` で消費する |
| `superGameTicketBalance` | 所持 Vault of Fate 数。`wheelOfFortune_startSuperGame` で消費する |
| `spinResults` | 直近 spin の報酬一覧。`[{"reward": {"<category>": {"<id>": <amount>}}}]` 形式 |
| `superGameResult` | Treasure of Fate の結果。`null` または `{"type": "continued" \| "blackBox", "receivedReward": ..., "blackBoxContained": ...}` |

### Response Structure (`wheelOfFortune_getSuperPrizes`)

```json
{
  "results": [{
    "ident": "body",
    "result": {
      "response": {
        "entries": [
          {
            "userId": 12345678,
            "userName": "Bob",
            "avatarId": 1234,
            "reward": {"coin": {"3961001091": 100}},
            "refusedReward": {"consumable": {"44": 14}},
            "timestamp": 1700000000
          }
        ]
      }
    }
  }]
}
```

直近の super prize 獲得履歴（獲得報酬 `reward` と見送り報酬 `refusedReward`）を返します。実行そのものには使いません。

---

## wheelOfFortune_spin - Wish Coin を消費して spin

### Request

```json
{"calls": [{"name": "wheelOfFortune_spin", "args": {"count": 10}, "ident": "body"}]}
```

- `count` は **1 または 10**（2〜9 は `NotAvailable` を返す）。
- 実機確認（2026-12-19）: 残りが 10 未満のときに `count=8/9` を送ると `NotAvailable` が返るため、`count=1` を残り回数分送って消費する。
- 残高より多い `count`（例: 残り 9 に対して `count=10`）は `NotEnough`（`description: "Not enough wheel tickets"`）で、コインは消費されない。残高 0 で回す場合も同様に `NotEnough` になる。

### Response

`wheelOfFortune_getState` と同じ `response` 形状を返します（`event` の `state` / `totalSpins`、`wheelTicketBalance` / `superGameTicketBalance`、今回 spin の `spinResults`、`superGameResult`）。イベントクエストの `quests` が同梱されることがありますが、ツールは `questFarm` せず無視します。

---

## Treasure of Fate（Amira's game）

Vault of Fate（`superGameTicketBalance`）を 1 つ消費してゲームを開始し、箱を選び続けます。

### wheelOfFortune_startSuperGame - 開始

```json
{"calls": [{"name": "wheelOfFortune_startSuperGame", "args": {}, "ident": "body"}]}
```

Response の `event.state` は `choosing` になり、`event.superGame.currentStep` と `currentRegularReward` が返ります。`superGameTicketBalance` が 0 のときに開始しようとすると `NotEnough` になります。

### wheelOfFortune_chooseSuperGame - 箱を選ぶ

```json
{"calls": [{"name": "wheelOfFortune_chooseSuperGame", "args": {"choice": "blackBox"}, "ident": "body"}]}
```

- `choice` は `blackBox` を指定します。
- Response の `superGameResult.type` が `"continued"` の間は選択を継続でき、`event.state` は `choosing` のままです。再度 `chooseSuperGame` を送ります。
- 最終的には `superGameResult.type` が `"blackBox"` などに確定し、`superGameResult.receivedReward` に獲得報酬、`event.state` が `idle`、`event.superGame` が `null` になります。

```json
{
  "superGameResult": {
    "type": "blackBox",
    "receivedReward": {"battlePassExp": {"3096000901": 1000}},
    "blackBoxContained": null
  }
}
```

### 状態遷移の要点

- `event.state == "choosing"` は Treasure of Fate が進行中。`getState` でこの状態を観測した場合は、新規開始ではなく `chooseSuperGame` から再開して完了させます。
- `superGameResult.type == "continued"` はあと数回選択できる状態、`type != "continued"` かつ `event.state == "idle"` で 1 ゲーム完了です。
- 表示に使う `superGameResult` は `wheelOfFortune_getState` 応答のものだけです（表示専用で報酬集計には含めません）。`wheelOfFortune_startSuperGame`・`wheelOfFortune_spin` 応答の `superGameResult` と、`wheelOfFortune_chooseSuperGame` の `type == "continued"` 応答の `receivedReward` は表示も集計もしません（`chooseSuperGame` の `type` は継続判定にのみ使用します）。最終的な `wheelOfFortune_chooseSuperGame` 応答の `receivedReward` は、下記の条件を満たす場合のみ集計します。spin 応答以外の `spinResults` は無視します。
- 報酬集計に含めるのは、`wheelOfFortune_spin` 応答の `spinResults[].reward` と、最終的な `wheelOfFortune_chooseSuperGame` 応答（`superGameResult.type != "continued"` かつ `event.state == "idle"` の検証を通過し、`superGameTicketBalance` の残高ガードを満たした場合）の `superGameResult.receivedReward` のみです。残高ガードは、spin では `wheelTicketBalance` が要求した `count` だけちょうど減ること（一致しない場合は失敗として停止し、その spin の報酬は集計しません）、新規開始では開始時にちょうど 1 減ることと選択中に変化しないこと、進行中の `choosing` を再開する場合（`wheelOfFortune_getState` や spin 応答で観測した場合を含む）は選択中に変化しないことを確認します。集計形式は `{"<category>": {"<id>": <amount>}}` です。
