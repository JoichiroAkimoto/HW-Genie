---
layout: page
title: Hero Wars RPC API Index
description: Hero Wars RPC API の全体像と機能別ドキュメントへの入り口
---

# Hero Wars RPC API Index (Start Here)

このドキュメントは、Hero Wars API に関する情報の入り口です。
APIの全体像と、機能ごとの詳細ドキュメントへのリンクをまとめています。

---

Hero WarsのAPIは、**「機能ごとに独立したメソッド (`xxxGetAll` や `xxxGetInfo`) を用意し、それらを1つのHTTPリクエストに配列として束ねて送信する」**というRPC（リモートプロシージャコール）スタイルを採用しています。

1つのHTTPリクエスト（`POST /api/`）の中に、`calls`という配列で多数のRPCメソッド呼び出し（APIコール）を詰め込み、サーバーからプレイヤーの全データを一括で取得したり、必要なデータだけをピンポイントで取得したりすることができます。

## 今後の課題 (TODO)
- [x] **Library ID (アイテムID) のマスタデータ取得**: CDN の `lib.json.gz` / locale JSON からアイテム名・ヒーロー名・スキル名等を取得し、`data/library.json` に保存して CLI 表示で名称解決する（[SHOP_API.md](./SHOP_API.html#アイテム報酬-id-について-library-id)）。
- [ ] **各 API の詳細な Request Payload 仕様の追記**: 現在は主要なもののみ。

## カテゴリ別API詳細ドキュメント

詳細仕様は以下のファイルを参照してください:

- [CHAT_API.md](./CHAT_API.html) (チャット機能)
- [USER_API.md](./USER_API.html) (ユーザー・アカウント関連)
- [UNIT_API.md](./UNIT_API.html) (ヒーロー・タイタン・ペット)
- [GUILD_API.md](./GUILD_API.html) (ギルド・PvP関連)
- [ARENA_API.md](./ARENA_API.html) (アリーナ・ランキング・チーム・攻撃候補/範囲チェック・指定攻撃・スナップショット監視・戦闘リプレイ履歴)
- [QUEST_API.md](./QUEST_API.html) (クエスト・ミッション・報酬)
- [POWER_TOURNAMENT_API.md](./POWER_TOURNAMENT_API.html) (Power Tournament: 開催状態・グループランキング・報酬受取)
- [FATES_WISH_API.md](./FATES_WISH_API.html) (Fate's Wish / Wheel of Fortune: Wish Coin spin・Treasure of Fate)
- [INVASION_API.md](./INVASION_API.html) (Invasion: チャプター進行・エンブレム・ストールショップ・ボス戦)
- [SHOP_API.md](./SHOP_API.html) (ショップ・資産関連)
- [ADVENTURE_API.md](./ADVENTURE_API.html) (PVE・アドベンチャー)

## 主なRPCメソッド一覧（概要）

### 1. ユーザー基本情報・設定
プレイヤーの基礎データや設定を取得します。
*   **`userGetInfo`**: プレイヤーID、レベル、経験値、アバターなどの基本情報。
*   **`userGetInfoByIds`**: 複数プレイヤーの情報を ID 指定で一括取得（`args: {"ids": [...]}`、最大300件）。個人チャットの会話相手名の解決などに使用（USER_API.md）。
*   **`getTime`**: サーバー時刻の同期。
*   **`settingsGetAll`**: ゲーム設定（音量、通知設定など）。
*   **`tutorialGetInfo`**: チュートリアルの進行状況。
*   **`mechanicAvailability`**: 特定の機能（タイタン、ペットなど）がアンロックされているかどうかの確認。
*   **`registration`**: ギフトID (`giftId`) が含まれており、ギフト付きリンクを踏んだ際の処理や、セッション開始の登録を兼ねています。

### 2. インベントリ・資産・ショップ
所持アイテムや通貨、購入可能な商品に関連する機能です。
*   **`inventoryGet`**: 所持している全アイテム（装備、ポーション、ルーンなど）のリスト。`response.consumable` が `{libId: 個数}`（詳細は UNIT_API.md）。
*   **`consumableUseLootBox`**: ルートボックス（consumable）の一括消費（`args: {"libId": 215, "amount": 48}`。レスポンスは `response.<消費数>.fragmentScroll` 等。詳細は UNIT_API.md）。
*   **`billingGetAll` / `billingGetLast`**: 課金通貨（エメラルド等）や購入履歴の状態。
*   **`shopGetAll`**: タウンショップ、アリーナショップ、ギルドショップなど、全ショップのラインナップと更新状況。
*   **`heroesMerchantGet`**: ヒーローのソウルストーンショップの状態（推測）。
*   **`specialOffer_getAll`**: 期間限定の課金オファー（x4セールなど）。

### 3. ユニット管理（ヒーロー・タイタン・ペット）
育成キャラクターたちのステータス情報です。
*   **`heroGetAll`**: 全ヒーローのレベル、ランク、スキル、スキン、グリフ、アーティファクト、エレメントギフト（`titanGiftLevel` / `titanCoinsSpent`）等の詳細。
*   **`heroUpgradeSkill`**: ヒーローのスキルを 1 レベル上げる（`args: {"heroId": ..., "skill": tier 1〜4}`。スキルポイント + ゴールドを消費。詳細は UNIT_API.md）。
*   **`titanGetAll`**: 全タイタンのステータス。
*   **`pet_getAll`**: 全ペットのステータス。
*   **`teamGetAll`**: 保存されている防衛チームや攻撃チームの編成情報。
*   **`titanSpirit_getAll`**: タイタンの「精霊（トーテム）」の状況。
*   **`artifactGetChestLevel` / `titanArtifactGetChest`**: アーティファクトチェストのレベルや開封状況。
*   **`heroEnchantRune`**: ヒーローのグリフ（ルーン）強化（`guild_glyph_defaults` で `quests` から実行）。
*   **`heroTitanGiftLevelUp` / `heroTitanGiftDrop`**: エレメントギフトのレベル +1 / 降ろしてコイン全額返却（`hw-genie gift up|reset`。詳細は `UNIT_API.md`）。

### 4. クエスト・ミッション・報酬
デイリー活動や報酬に関連する機能です。
*   **`missionGetAll`**: キャンペーン（ストーリーモード）の各ステージクリア状況（星の数など）。
*   **`questGetAll`**: デイリークエスト、メインクエストの進捗と報酬受け取り状況。
*   **`dailyBonusGetInfo`**: ログインボーナスの状況。
*   **`mailGetAll`**: ゲーム内メール（運営からのお知らせ、報酬配布）。
*   **`battlePass_getInfo`**: バトルパス（シーズンパス）の進捗と報酬。

### 5. ギルド (Clan)・ソーシャル
ギルド活動やチャット機能です。
*   **`clanGetInfo`**: 所属ギルドの情報、メンバーリスト（`args: {"clanId": ...}` で他クランも参照可）、`membersStat` にメンバー別の Activity/Titanite/Prestige。
*   **`clanInvites_search`**: `args: {"id": "<userId>"}` でユーザーを検索し、`heroesPower` / `titansPower` を取得（Power Tournament のパワー補完。詳細は GUILD_API.md）。
*   **`clanWarGetBriefInfo`**: ギルド戦（ゴールドリーグ等）の概要・対戦相手。
*   **`clanRaid_getInfo` / `clanDomination_getInfo`**: ギルドレイド（Asgard）の進捗（`response.shop` にショップ在庫・`coins` に残高・`bossAttempts` に残りボス攻撃回数・`userStats.damage` に累計ダメージ・`stats.bossKilled` に撃破済みボスレベル・`userStats.bossReward` / `damageReward` に受取済み報酬。詳細は GUILD_API.md）。
*   **`clanRaid_shopBuy`**: ギルドレイド（Asgard）のショップ購入（`args: {"slotId": N}`。詳細は GUILD_API.md）。
*   **`clanRaid_startBossBattle` / `clanRaid_endBossBattle`**: ギルドレイド（Asgard）のボス戦。`endBossBattle` に空の `progress` を送ると通常はサーバー側オートバトルで確定する（`afterInvalid: true`）。`afterInvalid` が false / 欠落の場合は未確定（damage 0・replay なし・log なし・通常は `bossAttempts` も減らない。詳細は GUILD_API.md）。CLI の検証・再試行・エラー・キャンセル仕様は asgard-raid スキルを参照。
*   **`clanRaid_farmRatingReward`**: ギルドレイド（Asgard）の週間ランキング報酬（`type`: `standingClan` / `standingUser`、週1回。詳細は GUILD_API.md）。
*   **`clanRaid_farmBossReward` / `clanRaid_farmBossDamageReward`**: ギルドレイド（Asgard）のボス撃破報酬（`level`）とダメージ報酬（`damage`）。未受取分は `clanRaid_getInfo` の `stats.bossKilled` / `userStats.bossReward` / `damageReward` で判定（詳細は GUILD_API.md）。
*   **`clanRaid_logBoss`**: ギルドレイド（Asgard）のボス戦履歴（userId → battleId → attackers / result。`asgard-raid team import-log` の復元元。詳細は GUILD_API.md）。
*   **`chatGetAll`**: チャット履歴取得（chatType指定。個人チャットは `chatType=personal` + 相手の `userId` でスレッド取得、CHAT_API.md）。
*   **`chatGetTalks`**: 個人チャットの会話一覧（直近の相手・最新メッセージ・既読状態。utime 降順、CHAT_API.md）。
*   **`chatSendChallenge`**: 個人チャットの相手にフレンドリーチャレンジを送信（CHAT_API.md）。
*   **`chatAcceptChallenge`**: チャレンジをバトル。受信者・送信者のどちらも実行できる。`messageId` は personal スレッドの challenge メッセージ `id`（双方で共有）、`heroes` は攻撃側チーム（CHAT_API.md）。
*   **`chatServerSubscribe`**: リアルタイムチャット購読。
*   **`userGetAvailableStickers`**: 利用可能なスタンプ一覧。
*   **`friendsGetInfo`**: フレンドリストとギフト交換状況。

### 6. ゲームモード（PvP / PvE）
各コンテンツの攻略状況です。
*   **`arenaGetAll`**: アリーナの順位、防衛編成、報酬タイム。
*   **`arenaFindEnemies` / `arenaCheckTargetRange` / `arenaAttack`**: 攻撃候補の取得（1回最大3件）、攻撃可否チェック（1リクエスト最大3件）、攻撃送信（受理には最新候補への在籍が必要。詳細は ARENA_API.md）。
*   **`battleGetByType`**: 戦闘リプレイ履歴を取得。攻撃/防衛の編成・ステータス（複数の防衛編成は先頭チームのみ保存）、`seed`、勝敗を含み、コーパス取り込みと編成別勝率集計に使う（詳細は ARENA_API.md）。
*   **`towerGetInfo`**: タワーの登頂状況。
*   **`expeditionGet`**: 飛行船（遠征）の進行状況と回収可能な報酬。
*   **`adventure_getActiveData`**: ペットアドベンチャーの進行状況。
*   **`titanArenaCheckForgotten`**: タイタンダンジョンの状況確認。
*   **`grandArena`** (通常はグランドアリーナ用もあります)

### 7. イベント・その他
*   **`eventPicker_getInfo`**: 現在開催中のスペシャルイベント一覧。
*   **`eventPicker_getState` / `eventPicker_startGame` / `eventPicker_playRound` / `eventPicker_finishGame`**: Seer's Game の状態確認・開始・カード引き・終了（詳細は QUEST_API.md の `eventPicker_getState` 節）。
*   **`powerTournament_getState` / `powerTournament_getGroupInfo` / `powerTournament_dailyFarm`**: Power Tournament（Hero / Titan）の開催状態・グループランキング・報酬受取（詳細は [POWER_TOURNAMENT_API.md](./POWER_TOURNAMENT_API.html)）。
*   **`wheelOfFortune_getState` / `wheelOfFortune_getSuperPrizes` / `wheelOfFortune_spin` / `wheelOfFortune_startSuperGame` / `wheelOfFortune_chooseSuperGame`**: Fate's Wish（Wheel of Fortune）の状態確認・Wish Coin spin・Treasure of Fate（詳細は [FATES_WISH_API.md](./FATES_WISH_API.html)）。
*   **`invasion_getInfo` / `invasion_setActiveChapter` / `invasion_rollEmblems` / `invasion_selectEmblem` / `invasion_bossStart` / `invasion_bossEnd` / `invasion_resetChapter`**: Invasion のチャプター進行・エンブレム選択・ボス戦・章サレンダー（詳細は [INVASION_API.md](./INVASION_API.html)）。
*   **`newYear_getInfo`**: （季節イベント）新年イベント等の特定イベント情報。
*   **`gacha_getInfo`**: 英雄の宝箱（ガチャ）の状態。
*   **`rewardedVideo_boxyGetInfo`**: 広告視聴ボーナス（Boxy）の状態。


## Web Gift userscript が観測するレスポンス形状

`src/userscripts/gift-bridge.ts` は捕捉した XHR の `registration` / `mailGetAll` 呼び出しから Web Gift の観測と受取結果を判定します。

### 共通エンベロープ
- リクエスト: `{"calls": [{"name": "registration", "args": {...}, "ident": "reg"}, ...]}`。
- レスポンス: `{"results": [{"ident": "reg", "result": {"response": ...}}, ...]}`。`ident` はリクエストの `ident` と対応付け、無い場合は配列位置、単一コール時は `{"result": ...}` の単一ラッパーも受け付けます。
- エラーは `results[].error`（`{"name": "..."}` または文字列）と、単一 `result` ラッパー内の `result.error` を認識します（トップレベル `error` にもフォールバックします）。

### `registration`
- リクエスト `args.giftId`（または `args.gift_id`）: ギフト ID。`args.user.referrer.type` は userscript の観測では使用しません。Python の `web-gift claim` は `registration` を次のペイロードで送信します（ブラウザ専用のコンテキスト cookie は含めません）。

```json
{
  "calls": [
    {
      "name": "registration",
      "args": {
        "giftId": "<giftId>",
        "user": {
          "sex": "male",
          "email": null,
          "firstName": "",
          "lastName": "",
          "birthday": null,
          "photoUrl": null,
          "referrer": {
            "type": "<gift URL の nx_source または group_posting>",
            "id": null,
            "urlCustomParams": null
          },
          "locale": "en",
          "timeZone": 9,
          "isDelayedUser": false,
          "deviceType": "desktop"
        }
      },
      "ident": "body"
    }
  ]
}
```

- `args.user.referrer.type` はギフト URL のクエリ `nx_source` から取得します。クエリ値は `urllib.parse.parse_qs` でパーセントデコードしてから（`+` は空白になる）扱い、値は trim しません。空または空白のみのデコード値だけを除いた最初の非空白値をデコード後の生の値のまま `GIFT_SOURCE_PATTERN`（`^[A-Za-z0-9_.:-]{1,64}$`）で検査します。無い・空白のみ・その最初の非空白値が一致しない場合（前後に空白がある非空白値も含む）は `group_posting` にフォールバックします（最初の非空白値より後ろの重複値は検査しません）。
- レスポンス成功形状: `results[].result.response`（例: `{"isNewUser": false, "userId": "..."}`）。`error` が無い場合は成功として扱います。
- `error` がある場合は失敗として扱い、`errorName` に `error.name`（オブジェクト形式）または文字列を trim した非空値を保持します。trim 後が空の文字列・空白のみの文字列・空白のみの `error.name`・名前の無いオブジェクトなどは `registration error` にフォールバックします。active claim があれば `error` として結果報告します。

### `mailGetAll`
- レスポンス形状: `results[].ident` で対応する `result.response.mail[]` または `result.response.letters[]`（要素は `id` / `type` / `senderId` / `ctime` / `reward` などを持つメールオブジェクト）。`mail` / `mails` / `messages` / `list` / `letters` 配列も探索します。Python パーサーも `mail` / `mails` / `messages` / `list` / `letters` を受け付けます。`null` 要素は無視し、メールオブジェクトを1件以上含む配列だけを非空のメール一覧として採用します（空配列・`null` のみの配列は後続の有効な一覧に譲る空候補です）。
- パーサー契約（Python / userscript 共通）: 受け付けるメールリストキーは `mail` / `mails` / `messages` / `list` / `letters` で、メールリストキー経由で到達した配列だけをメール一覧として扱います。無関係な配列は無視/拒否し、`results` / `result` / `response` などのラッパー dict は走査して入れ子のメールリストキーを探しますが、メールキー配下の非メールキーやリスト要素へ走査を移すときはメールキー文脈を引き継ぎません。要素は `id` / `type` / `senderId` / `ctime` / `reward` のいずれかを少なくとも1つ持つ dict である必要があり（`result` / `ident` を持つ dict は除外）、`None` 要素は無視/除外します。非 null の非オブジェクト要素や非メール dict 要素は malformed です。空配列または `None` のみの配列は後続の有効な非空一覧に譲る空候補です。malformed のみのペイロードは Python では `ValueError`、userscript ではメール一覧が取得できず `observation.mails` が設定されません（`registration` 観測も無い応答では `null`）。深さ 6 を超える入れ子はメール一覧として受け付けず、走査を止めても malformed にはしません（無関係な深い兄弟は無視されますが、深すぎるメール一覧しか無いペイロードは found/empty 候補が無いため Python では `ValueError`、userscript では `null` になります）。
- Python `web-gift claim` の `mailGetAll` 失敗の定義（`_fetch_freebie_mail_keys`）: ステータスが SUCCESS 以外、detail error（`detail.error`、`detail.result.error`、または `detail.results[]` の各 dict 要素の `error` / `result.error` が非 null）、または malformed なレスポンス形状は `_fetch_freebie_mail_keys` が例外を送出し、`run_web_gift_claim` がそれを `mailGetAll failed: ...` のアカウント単位またはアイテム単位エラーに変換します（`_fetch_freebie_mail_keys` 自体は変換しません）。`_fetch_freebie_mail_keys` が送出する例外は SUCCESS 以外の応答、SUCCESS 応答内の detail error、malformed なレスポンス形状、`call_rpc` からの例外（認証エラーを含む）です。ステータスが SUCCESS 以外の場合のエラー名は `error_name` が文字列なら trim した非空値、空/空白のみ/`None`/非文字列なら `mailGetAll error` です。detail error のエラー名は文字列またはオブジェクトの `error.name` を trim した非空値（`results[]` は先頭から順に検査して最初の非 null エラーを採用）、trim 後が空/空白のみ・非文字列・名前欠落の場合は呼び出しに応じたフォールバック（`registration` は `registration error`、`mailGetAll` は `mailGetAll error`）です。この失敗定義は Python 専用で、userscript は HTTP ステータスや detail error を `mailGetAll` 失敗として扱いません（レスポンス JSON からメール一覧を抽出できた場合だけ `observation.mails` を設定します）。
- `registration` の非 SUCCESS 応答（`ERROR` / `UNEXPECTED` など）は失敗として扱い、エラー名は `error_name` が文字列なら trim した非空値、空/空白のみ/`None`/非文字列なら `registration error` です。
- freebie 判定: `type` が大文字小文字を無視して `"freebie"`、または `senderId` が `-306`（文字列 `"-306"` も可）のメールを freebie とみなします。
- 新着判定は userscript と Python で baseline の扱いが異なります。userscript は baseline が無い場合に `ctime`（秒）が claim 開始時刻付近以降の freebie メールを新着とみなします。Python の `web-gift claim` は常に claim 前に baseline を取得し（`ctime` フォールバックは使いません）、初期 baseline 取得に失敗した場合は最初の `registration` より前のアカウント単位エラーにして何も記録せず残りのリンクも送信しません。処理済みアイテムの後に baseline が無効化された場合（`registration` 失敗または受取後の `mailGetAll` 失敗）は、次アイテムの baseline 再取得失敗をアカウント単位エラーにし、残りの未試行リンクは停止しますが処理済みアイテムの記録は残ります。
- メールキーは双方とも `id` があれば `id`、無ければ `ctime` と `reward` から生成しますが、baseline と比較するキー形式は実装ごとに異なり、baseline を含めて共有されません。Python の `_mail_key` は `ctime` が `None` のとき `""` を使い（`ctime:`）、`reward` はキーソート済みのコンパクト JSON にします。userscript の `mailKey` は `ctime` が `null` または未定義（欠落）のとき `""` を使い（`ctime:`）、`reward` は挿入順の `JSON.stringify` にします。baseline との比較も異なり、userscript は baseline のキーを `Set` にして新規キーの有無だけを見るため、同一キーの重複追加（特に `id` のない同じ `ctime`/`reward` のメールが2件になるケース）は検出できません。Python は `Counter` の多重集合差分（`after_counter - baseline`）で比較するため、同じキーの件数増加も新着として検出します。
