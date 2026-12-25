---
layout: page
title: Shop & Reward API Reference
---

# Shop & Reward API Reference

## 概要
ショップ、課金オファー、ギフト、広告ボーナス、およびガチャ（ヒーローの宝箱）に関するAPIリファレンスです。

共通エンドポイント:
```
POST https://heroes-wb.nextersglobal.com/api/
```

---

## 主要メソッド

### shopGetAll - 全ショップ陳列情報
タウンショップ、アリーナショップ、ギルドショップなど、ゲーム内の全ショップのラインナップと現在の更新状況を取得します。

### Request Arguments
| 引数 | 型 | 必須 | 説明 |
|------|-----|------|------|
| (なし) | - | - | - |

### Response Structure
```json
{
  "results": [{
    "ident": "shop",
    "result": {
      "response": {
        "1": {
          "id": 1,
          "slots": {
            "1": {
              "id": 1,
              "reward": { "consumable": { "id": amount } },
              "bought": false,
              "cost": { "starmoney": amount }
            }
          }
        }
      }
    }
  }]
}
```

---

### heroesMerchantGet - ヒーロー商人（ソウルストーンショップ）
ヒーローのソウルストーンショップの状態を取得します。

> 注: 現在の API レスポンスでは null が返されます。

---

### specialOffer_getAll - スペシャルオファー
期間限定の課金パッケージやイベントオファーの情報を取得します。

### Response Structure
```json
{
  "results": [{
    "ident": "offer",
    "result": {
      "response": [
        {
          "id": "...",
          "localeIdent": "...",
          "type": "addBilling",
          "offerType": "bundle"
        }
      ]
    }
  }]
}
```

---

### rewardedVideo_boxyGetInfo - 広告ボーナス (Boxy)
動画広告視聴による報酬（Boxy）の取得状況（視聴回数、残り回数等）を取得します。

### Response Structure
```json
{
  "results": [{
    "ident": "boxy",
    "result": {
      "response": {
        "rewards": [...],
        "boxes": [...],
        "generateTime": 1707760802
      }
    }
  }]
}
```

---

## アイテム・報酬 ID について (Library ID)
ゲーム内の各アイテムや報酬は、`libId` (Library ID) と呼ばれる数値 ID で管理されています。

| ID | 名称 (例) | 備考 |
|----|-----------|------|
| **17** | スタミナポーション (120) | `consumableUseStamina` で使用 |
| **1** | ゴールド | リソース ID |
| **5** | ソウルコイン | ショップ通貨 |

### 名称マスタの取得元
ID の名称は RPC では返らず、ゲームクライアントが CDN から取得する
`lib.json.gz`（ID・カテゴリ・`nameLocaleId` 等のメタデータ）と
`<locale>.json.gz`（`LIB_*_NAME_*` の翻訳辞書）に分かれています。
ゲームページの `window.NXFlashVars.index_url` に以下の index URL があります。

| キー | 内容 |
|------|------|
| `lib_index` | `lib/index.lib.<hash>.json.gz`。エントリ `lib.json.gz` の `path` / `size` / `md5` を持つ |
| `locales_index` | `locales/index.locales.<hash>.json.gz`。エントリ `<locale>.json.gz` の `path` / `size` / `md5` を持つ |

代表的な locale キー: ヒーロー・タイタン・ペットは `LIB_HERO_NAME_<id>`、
スキルは `LIB_SKILL_<id>`、アイテムは `LIB_CONSUMABLE_NAME_<id>` /
`LIB_GEAR_NAME_<id>` / `LIB_SCROLL_NAME_<id>` / `LIB_COIN_NAME_<id>` など。
`consumable` のように `nameLocaleId` が別 ID を指す場合はそちらを優先します。

HW-Genie は `hw-genie library sync` で index 経由（またはローカルファイル）から
名称だけを `data/library.json` に保存し、CLI 表示では API を呼ばずに参照します。
未取得・未登録の ID は従来どおり ID 表示にフォールバックします。

---

## 補足メソッド
*   **`billingGetLast`**: 直近の決済情報（購入履歴）。
*   **`zeppelinGiftGet`**: ツェッペリンギフトの取得状況。
*   **`banner_getAll`**: ゲーム内に表示されるバナー広告のリスト。
*   **`gacha_getInfo`**: ヒーローの宝箱（ガチャ）の提供確率や天井カウントなどの状態。
