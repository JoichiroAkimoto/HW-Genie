---
layout: page
title: Invasion API Reference
description: Invasion のチャプター進行・エンブレム・ストールショップ・ボス戦 API
---

# Invasion API Reference

Invasion はチャプターごとにボスを順番に攻略するイベントです。Titan ストールと
Hero ストールの 2 種類があり、`invasion_getInfo.fragments` の ID 帯
（Titan: `4000..4499`、Hero: `1..999`）で見分けます。ストールショップの shopId は
イベントごとに変わるため `shopGetAll` から動的に検出します（例: Titan `2064`、
Hero `9967`）。ボス戦の `progress` はサーバーが再シミュレーションして検証するため、
クライアント側のゲームエンジンで計算した正確な値を送る必要があります。

`hw-genie invasion` / `multi invasion` の運用手順は
[invasion スキル](../../.agents/skills/invasion/SKILL.md) を参照してください。

## Endpoint

```
POST https://heroes-wb.nextersglobal.com/api/
Content-Type: application/json; charset=UTF-8
```

`HWClient.call` は `context` を含む call の `context.actionTs` を現在時刻へ更新します。
HW-Genie の Invasion リクエストは `context` を含めず、単一コールを `ident: "body"` で送ります。

---

## invasion_getInfo - 現在の状態取得

### Request

```json
{"calls": [{"name": "invasion_getInfo", "args": {}, "ident": "body"}]}
```

### Response Structure

```json
{
  "results": [{
    "ident": "body",
    "result": {
      "response": {
        "id": 3961000034,
        "bestPlace": 0,
        "comics": [],
        "actions": [
          {
            "type": "boss",
            "startDate": 1797213600,
            "endDate": 1797818400,
            "payload": {
              "id": 2758,
              "wins": 0,
              "loses": 0,
              "level": 80,
              "state": 1
            }
          },
          {
            "type": "boss",
            "startDate": 1797213600,
            "endDate": 1797818400,
            "payload": {
              "id": 2759,
              "wins": 0,
              "loses": 0,
              "level": 85,
              "state": 1,
              "prevBossDefeated": false
            }
          }
        ],
        "phases": [],
        "fragments": {"4050": 3, "4051": 3, "4054": 3, "4010": 0},
        "lives": 3,
        "abyssProgress": 0,
        "abyssLastThreshold": 0,
        "abyssRatingBonus": 0,
        "activeChapterId": 3961000024,
        "farmedChapters": ["3961000024"],
        "finishedChapters": ["3961000024"],
        "emblems": [],
        "emblemState": {
          "capitalBossEntry": 0,
          "blackFridayEntryTime": 0,
          "blackFridayEntryBoss": 0,
          "freeRefreshCount": 0,
          "elevationUnitIds": []
        },
        "rolledEmblems": [],
        "emblemRerollsUsed": 0,
        "emblemRerollsLeft": 0,
        "farmedRewards": []
      }
    }
  }],
  "date": 1797809134
}
```

| フィールド | 説明 |
|---|---|
| `actions[]` | チャプター内のアクション。`type == "boss"` の `payload.id` がボス ID。`wins > 0` は撃破済み。先頭ボス以外は `prevBossDefeated == true` のとき挑戦可能 |
| `id` | イベント ID。下 2 桁が `34` の場合、イベント ID - 10 がチャプター 1 の ID（例: `3961000034` -> `3961000024`、`3121000034` -> `3121000024`） |
| `fragments` | Invasion 内ユニットのフラグメントレベル。Titan は `4000..4499` 帯（例: `4050`）、Hero は `1..999` 帯（例: `10` / `41`）。精霊スキルは `45xx`。`0` は未所持 |
| `lives` | 残りライフ（初期値 3） |
| `activeChapterId` | 現在のチャプター ID（例: Titan `3961000024`、Hero `3121000024`） |
| `farmedChapters` / `finishedChapters` | 過去にファーム / クリアしたチャプター ID の履歴 |
| `emblems` / `rolledEmblems` | 選択済みエンブレム / ロール済み候補 |

Hero イベントでは `fragments` が `{"10": 3, "41": 3}` のように Hero ID 帯になり、
`actions[].payload.id` も Hero イベント用のボス ID（例: `2623` から始まる 9 ボス）に
なります。`invasion_getInfo` 自体の形は Titan / Hero で共通です。
`activeChapterId` と `id` の両方から対象チャプターを解決できない場合は、
HW-Genie は `--chapter-id` の明示指定を求めて失敗します。

---

## invasion_setActiveChapter - チャプター切り替え

```json
{"calls": [{"name": "invasion_setActiveChapter", "args": {"chapterId": 3961000024}, "ident": "body"}]}
```

`response.invasion` に切り替え後の Invasion 状態、`response.reward` に現在の報酬表示が入ります。
同じチャプター ID を指定すると進行状態（フラグメント・ボス wins）が初期化されることがあるため、
進行中の実行では不要に送りません（観測例: 購入済みフラグメントが 6 -> 3 に戻る）。
一方、`--farm` では意図的な再エントリー（進行リセット＆ライフ回復）のために
章完了・ライフ切れ・同じボスへの連続敗北（3回）・編成不能・最終ボス手前停止
（`--stop-before-last`）/サレンダー（`--surrender-before-last`）後にこの RPC を
送ります。

---

## invasion_rollEmblems / invasion_selectEmblem - エンブレム

ボス撃破後に候補が得られると `invasion_rollEmblems` が 3 件の `emblemIds` を返します。
無い場合は空配列です（`rerollsUsed` / `rerollsLeft` は 0）。

```json
{"calls": [{"name": "invasion_rollEmblems", "args": {}, "ident": "body"}]}
```

```json
{"results": [{"ident": "body", "result": {"response": {"emblemIds": [8006, 8009, 8008], "rerollsUsed": 0, "rerollsLeft": 0}}}]}
```

候補があれば 1 件を `invasion_selectEmblem` で選択します。

```json
{"calls": [{"name": "invasion_selectEmblem", "args": {"emblemId": 8008}, "ident": "body"}]}
```

---

## ストールショップ（shopId はイベントごとに変動）

### shopGetAll - Invasion ショップの検出

`shopGetAll` の応答は `shopId` をキーにした辞書で、各ショップの `slots` に
`invasionFragment*` の報酬が含まれます。HW-Genie はここから Invasion ショップを
動的に選びます（例: Titan `2064`、Hero `9967`）。イベント種別が確定している場合は
同じ種別のショップを優先し、未確定の場合も Hero / Titan の既知種別ショップを
Pet / Skill 専用ショップより優先します（Pet / Skill のみのショップは他に無い
場合のみ選びます）。

```json
{"calls": [{"name": "shopGetAll", "args": {}, "ident": "body"}]}
```

```
response: {
  "2064": {"id": 2064, "slots": {"1": {"reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}}}, "...": {}}},
  "9967": {"id": 9967, "slots": {"1": {"reward": {"invasionFragmentHero": {"4": 1, "46": 1}}}, "3": {"reward": {"invasionFragmentHeroRand": [1, 1]}}}}
}
```

### shopGet / shopRefresh - 在庫取得・更新

```json
{"calls": [{"name": "shopGet", "args": {"shopId": 2064}, "ident": "body"}]}
```

```json
{"calls": [{"name": "shopRefresh", "args": {"shopId": 2064}, "ident": "body"}]}
```

Hero イベントでは検出した shopId（例: `9967`）を `shopId` に指定します。

`response.slots` は `"1"` からの連番辞書で、各 slot に `id` / `reward` / `bought` / `cost` があります。
ストールレベルが上がると枠が増えます（level 3 で 8 枠）。`shopRefresh` はストールコイン
（coin ID `1080`）を 3 消費します（例: 110 -> 107）。

```json
{
  "id": 2064,
  "slots": {
    "1": {
      "id": 1,
      "pinned": false,
      "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
      "bought": false,
      "cost": {"coin": {"1080": 24}},
      "amountAvailable": null,
      "originalCost": null,
      "purchaseDisabled": null
    },
    "5": {
      "id": 5,
      "pinned": false,
      "reward": {"invasionFragmentTitanRand": [1, 1]},
      "bought": false,
      "cost": {"coin": {"1080": 14}},
      "amountAvailable": null,
      "originalCost": null,
      "purchaseDisabled": null
    }
  },
  "availableUntil": 0,
  "level": 0,
  "refreshTime": 0
}
```

| 報酬キー | 内容 |
|---|---|
| `invasionFragmentTitan` | 指定チタンのフラグメントを `{titanId: amount}` 加算（`amount` は 1 または 2）。ユニットごとに最大レベル 7 |
| `invasionFragmentTitanRand` | ランダムなチタンのフラグメント `[count, ?]` |
| `invasionFragmentHero` | 指定ヒーローのフラグメントを `{heroId: amount}` 加算。ユニットごとに最大レベル 7 |
| `invasionFragmentHeroRand` | ランダムなヒーローのフラグメント `[count, ?]` |
| `invasionFragmentSkill` | 指定の精霊スキルフラグメントを `{skillId: amount}` 加算（検出専用・購入対象外） |
| `invasionFragmentSkillRand` | ランダムな精霊スキルフラグメント `[count, ?]`（検出専用・購入対象外） |
| `invasionFragmentPet` | 指定ペットフラグメント `{petId: amount}`（検出専用・購入対象外） |
| `invasionFragmentPetRand` | ランダムなペットフラグメント `[count, ?]`（検出専用・購入対象外） |

Titan / Hero の特定・ランダム枠が購入対象です。Pet / Skill 系は Invasion ショップの
検出（`shopGetAll` からの動的選択）には使いますが、HW-Genie では購入しません。

### shopBuy - 購入

```json
{"calls": [{"name": "shopBuy", "args": {"shopId": 2064, "slot": 1, "cost": {"coin": {"1080": 24}}, "reward": {}}, "ident": "body"}]}
```

```
response: {"invasionFragmentTitan": {"4050": 1, "4051": 1}, "quests": [...]}
```

`cost` は slot の値をそのまま送ります。`reward` は空オブジェクトでも受理され、応答の
`invasionFragmentTitan`（Hero では `invasionFragmentHero`）に実際に加算された
フラグメントが返ります。`quests` 同梱は無視します。

---

## invasion_bossStart - ボス戦開始

```json
{
  "calls": [{
    "name": "invasion_bossStart",
    "args": {
      "id": 2758,
      "chapterId": 3961000024,
      "heroes": [4054, 4014, 4051, 4050, 4010],
      "favor": {},
      "firstSpiritElement": "distortion",
      "firstSpiritSkills": {},
      "secondSpiritElement": "fire",
      "secondSpiritSkills": {}
    },
    "ident": "body"
  }]
}
```

Hero イベントでは精霊引数（`firstSpiritElement` / `firstSpiritSkills` /
`secondSpiritElement` / `secondSpiritSkills`）を付けず、`heroes` に Hero ID を並べます。

```json
{
  "calls": [{
    "name": "invasion_bossStart",
    "args": {
      "id": 2623,
      "chapterId": 3121000024,
      "heroes": [4, 46, 10, 2, 41],
      "favor": {}
    },
    "ident": "body"
  }]
}
```

Response は通常のバトル開始データ（Titan: `type: "invasion_boss_2758"`、
`effects.battleConfig: "invasion_titan"`、Hero: `type: "invasion_boss_2623"`、
`effects.battleConfig: "invasion"`、`attackers` / `defenders` / `seed` / `startTime`
など）です。`firstSpiritSkills` は `{"elemental": <skillId>, "primal": <skillId>}` 形式で、
未指定なら `{}` です。失敗が続くと `NotAvailable`（`too many tries`）が返ります。

---

## invasion_bossEnd - ボス戦結果送信

`progress` はサーバーが再シミュレーションして検証します。固定の `progress` を送ると
現行サーバー（`serverVersion: 308`）では
`{"error": true, "reason": "invalidBattle", "serverVersion": 308}` で拒否されます。
ゲームクライアントのバトル設定 getter は Titan ストールで `get_invasionTitan`、
Hero ストールで `get_invasion` です（`InvasionActionDescBoss` が選択）。
userscript ブリッジへはジョブの `configGetter` でこの getter を明示します。

```json
{
  "calls": [{
    "name": "invasion_bossEnd",
    "args": {
      "id": 2758,
      "result": {"win": true, "stars": 3, "serverVersion": 308},
      "progress": [{
        "v": 308,
        "b": 0,
        "seed": 8888,
        "attackers": {
          "input": ["auto", 0, 0, "auto", 0, 0],
          "heroes": {
            "0": {"hp": 4010262, "energy": 800, "isDead": false},
            "1": {"hp": 2072229, "energy": 800, "isDead": false},
            "2": {"hp": 5082798, "energy": 800, "isDead": false},
            "3": {"hp": 5067687, "energy": 600, "isDead": false},
            "4": {"hp": 2108454, "energy": 1000, "isDead": false}
          }
        },
        "defenders": {"input": [], "heroes": {}}
      }]
    },
    "ident": "body"
  }]
}
```

成功応答の `response` には `replay`（`startTime` / `seed` / `result` / `reward` / `progress` /
`quests` など）と `reward`（例: `{"coin": {"1080": 36}}`）が入ります。`progress` の `v` と
`result.serverVersion` は同じバトルエンジン版です。エラー時は `response.error == true` と
`response.reason`（`invalidBattle` など）になります。

---

## invasion_resetChapter - 章のサレンダー

現在のチャプターをリセットしてサレンダーします。引数はありません。
`--surrender-before-last` で最終ボス手前から実行します。

```json
{"calls": [{"name": "invasion_resetChapter", "args": {}, "ident": "body"}]}
```

---

## 参考: ゲーム側で定義されているが CLI 未使用のメソッド

`invasion_fragmentSell` / `invasion_emblemElevationUnlock` / `invasion_bossRaid` /
`invasion_bossSkip` はゲームのコマンド定義に存在しますが、HW-Genie の自動化では
使用していません。
