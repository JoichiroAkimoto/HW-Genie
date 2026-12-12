<h1><img src="docs/assets/hw-genie-icon.png" alt="" width="34" height="34" align="left">HW-Genie 🧞‍♂️</h1>

[![Sponsor](https://img.shields.io/badge/Sponsor-HW--Genie-ea4aaa.svg?style=for-the-badge&logo=github)](https://github.com/sponsors/JoichiroAkimoto)
[![Python Checks](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/python-tests.yml/badge.svg)](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/python-tests.yml)
[![Userscript CI](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/userscript-ci.yml/badge.svg)](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/userscript-ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**HW-Genie** は、Hero Wars のプレイを強力にサポートする AI エージェント対応の自動化ツールキットです。
Python による高速な API 自動化 (CLI) と、ブラウザ画面での利便性を高めるユーザースクリプト (Userscript) を統合したハイブリッドな構成を採用しています。

📚 プロジェクトサイト (GitHub Pages): [https://joichiroakimoto.github.io/HW-Genie/](https://joichiroakimoto.github.io/HW-Genie/)

<p align="center">
  <img src="docs/assets/hw-genie-demo.gif" alt="HW-Genie demo — auth --list and daily routine" width="800" />
</p>

## 目次

- [主な機能](#主な機能)
- [クイックスタート](#クイックスタート)
  - [認証方法](#認証方法)
  - [AI エージェント連携](#ai-エージェント連携)
- [開発環境](#開発環境)
- [サポート](#サポート)
- [FAQ](#faq)
- [免責事項](#免責事項)
- [ライセンス](#ライセンス)

## 主な機能

- **Daily Routine**: ヒーローレイドとショッピングをワンコマンドで連続実行（アイテムレイドはスタミナ限界、または `--iterations N` で反復回数指定 = 1 リクエストあたり 10 回 × N）。`multi daily` / `multi full` も同様に `--iterations` で制御可能。
- **Hero Raid**: 指定したミッションのヒーローレイドを実行（`--times` で回数指定、デフォルト 3）。
- **Item Raid**: 特定のアイテムを目的とした繰り返しレイドの自動化（スタミナ不足または指定回数に達するまで）。
- **Quest Status**: 現在のクエスト（デイリー・週次・ギルド・メイン・イベント etc.）の状態をカテゴリ別に取得・表示。`--execute` でデイリーの自動完了も可能（実行可否はアカウントごとの `quest_defaults` enabled フラグで制御、`--edit-defaults` の対話的ウィザードで設定、`hw-genie quests`）。ギルド活動のグリフ強化（`heroEnchantRune`）は `guild_glyph_defaults.enabled` で制御し、`clanGetInfo` の `stat.activityForRuneAvailable` が true の日だけ 1 回実行（`--set-default glyph ...` で設定）。`multi quests` で全アカウント一括自動完了（`--dry-run` 予行可）、daily / full ルーチンにも統合済み。
- **Hero Shopping**: ターゲットショップでのヒーローソウル購入と、ソウルショップでの全アイテム・タウンショップの固定スロット（2,4,5,6）の一括購入（余剰ソウルの自動換金対応）。ペットポーションは `hw-genie shop` では買わず、`daily` / `full` ルーチンでのみ購入する。タウン購入はゴールドを消費するため残高に注意。
- **Asgard Shop**: Asgard（ギルドレイド）の Realm Traveler ショップで Valor Emblem を使ったバフとゴールドバフを自動購入（`hw-genie asgard-shop` / `multi asgard-shop`。Osh 週は固定優先度、Maestro 週は優先度 S→A→B の組み合わせ最適化で購入。判定不能な週はスキップ、`--dry-run` で計画表示のみ、`--gold` / `--no-gold` でゴールドバフ購入を常時 on / off（デフォルトは週依存: Osh 週 off / Maestro 週 on））。
- **Asgard Raid**: Asgard（ギルドレイド）のボス戦を自動化（`hw-genie asgard-raid team set <1-5> --boss osh|maestro --heroes ... --pet ... --favor ... [--disabled] [--memo ...]` でボスごとに最大5チームを専用テーブル `asgard_raid_teams` に保存し、`hw-genie asgard-raid run` / `multi asgard-raid` で有効なチームを slot 順に実行。`asgard-raid team import-log` で `clanRaid_logBoss` の戦闘履歴から heroes / pet / favor を復元して登録可能。週は `clanRaid_getInfo` の shop（空なら `buffs`）から自動判定し `--boss` で上書き可。各チームは `clanRaid_startBossBattle` → 空 progress の `clanRaid_endBossBattle` でサーバー側オートバトル（`afterInvalid: true`）として確定し、チーム別ダメージ・合計ダメージ・残り `bossAttempts` を表示。最後に週間ランキング報酬（`standingClan` / `standingUser`）に加え、`clanRaid_getInfo` の `stats.bossKilled` と `userStats.bossReward` / `damageReward` から未受取のボス撃破報酬（`clanRaid_farmBossReward`）とダメージ報酬（`clanRaid_farmBossDamageReward`）を検出して自動受取（受取済み等はスキップ）。実行後スコアはサマリーとログに残る。`--dry-run` は攻撃も報酬受取もせず、未受取報酬を含む計画表示のみ。`multi asgard-raid` は攻撃回数を消費するため `--yes` 必須。詳細は `.agents/skills/asgard-raid/SKILL.md` / `docs/api/GUILD_API.md`）。
- **Seer's Game**: Seer's Game（開始→カード4択×4→終了）を Seer's Coin 枯渇まで自動周回（`hw-genie seers-game` / `multi seers-game`。1ゲーム 25 コイン、毎日1回無料（JST 11:00 リセット）。ツールは無料/有料を区別せず枯渇まで回す。`--dry-run` で状態・残高表示のみ、`--pick N`（デフォルト 2、live の `event.size` に対して検証）/ `--max-games N` 対応）。
- **Power Tournament**: Power Tournament（Hero / Titan を自動判定）の状態とグループ上位 N 名（既定3。ポイント・パワー・サーバー・最終ログイン・Activity/Titanite/Prestige の Today/Week）をアカウントごとに表示し、受取可能な報酬を `powerTournament_dailyFarm` で受取（`hw-genie power-tournament` / `multi power-tournament`。`--dry-run` で読み取りのみ、`--top N` で上位件数変更。表の列幅は内容に応じて自動調整。上位 N 名に自分を加えて表示（自分が N 名内なら重複なし、範囲外なら実際の順位で N+1 行目に追加、既定4行）。1位は黄色、2〜14位は緑、自分の行は Points をシアン＋太字で強調。ヘッダーはアカウント名を `[名前]` で囲み、種別・順位・残り時間・当日ポイント・当日報酬を1行にまとめる。最終ログインは年を省略し経過時間を併記。マルチはアカウントごとに独立したブロックで表示し、state を取得できたアカウントがあればサマリーに received / unreceived の合計（`--dry-run` 時は claimable も）を表示。パワーは `clanInvites_search` の `heroesPower`（Hero）/ `titansPower`（Titan）の片方で合計せず、種別が判定できない場合は取得をスキップして警告、Activity/Titanite/Prestige は `clanGetInfo.membersStat` で補完。最終ランキング報酬は自動受取せず、イベント終了後にゲーム内で受取）。
- **Element Gift**: エレメントギフト（`heroTitanGiftLevelUp` / `heroTitanGiftDrop`）の一括操作（`hw-genie gift status` / `gift up` / `gift reset`。月 1 のパワー競走イベント用で、up は未 MAX ヒーローを power 降順に 1 体ずつ MAX（レベル 30 = 65,150 コイン）までコインが続くところまで、reset は実行時点の power（ギフト込み）が `--max-power`（既定 100,000）以下のヒーローを drop してコインを全額回収。状態は DB に持たず毎回 `heroGetAll` を読むので手動操作が挟まっても計画が追随する。`--limit N` / `--dry-run` / y/N 確認（`--yes` でスキップ）、`multi gift-up` / `multi gift-reset` で全アカウント一括（`--yes` 必須）。詳細は `.agents/skills/element-gift/SKILL.md` / `docs/api/UNIT_API.md`）。
- **Consumable**: 所持 consumable の在庫確認（`hw-genie inventory`。名前付き表示・`--all`/`--min`/`--raw`）と、レジストリ登録済みアイテムの一括全消費（`hw-genie consumable run` / `multi consumable`。対象は `CONSUMABLE_USE_TARGETS` に固定登録、在庫は実行時に `inventoryGet` で自動取得して全量消費、在庫 0 はスキップ。1000 上限アイテム（Random Crystal 等）は 1 リクエスト 1000 個ずつに分割、マトリョーシカ系アイテムは残りが無くなるまで「在庫取得 → 全消費 → 残り確認」ラウンドを自動繰り返し。`--dry-run` で予行確認可）。
- **Guild Chat**: チャット（`chatGetAll`）の履歴取得・表示（`hw-genie chat`。最新50件を表形式（`Time | Sender | Message`）と統計・要約で出力。`HWGENIE_TZ` 準拠、`--type` / `--count` / `--last-id` / `--raw` / `--json`。`--type clanDomination` で Area of Conquest（AoC）の参加者チャットを最新50件取得（表は古い→新しい。`--last-id` は使用不可）。個人チャット（PM）は `--type personal` で会話一覧（`chatGetTalks`、最新順・相手名自動解決）、`--type personal --user-id <相手ID>` で個別スレッドを取得。`docs/api/CHAT_API.md` 参照）。
- **Challenge**: 個人チャットのフレンドリーチャレンジを自動化（`hw-genie challenge send` / `accept` / `list` / `battle` / `config`。送信は対象（防御側）1 体、バトルは保存チーム全員で実行。対象 UserID はアカウント設定 `challenge_defaults` に保存でき、`--user-id` 省略時に使われる。`chatAcceptChallenge` に必要な `messageId` は personal スレッドの `challenge` メッセージ `id` から自動特定し、`replay.data.challengeId` でバトル済みを判定。`battle --user-id` はドキュメントと同じ「送信 → 同一アカウントでバトル」、`battle --accept-account` は受信側アカウントにバトルさせる。`multi challenge` で各アカウントの既定値を使って一括実行。`--dry-run` 対応。`docs/api/CHAT_API.md` 参照）。
- **Titan Arena (ToE)**: **（実験的機能・開発途中）** v302 以降の個別戦/壁はゲームクライアント実戦（`--engine live`）が必要で、minify 名がゲーム更新ごとに変わるため再ピンが必要です。API 単独では個別戦/壁を攻略できません（レイドのみ API）。以下は Titan Arena の壁/プレイヤー rival を自動選択して攻略（`hw-genie toe status` / `attack` / `run`。`--rival` / `--titans` 省略時は `titanArenaGetStatus`（`attackScore < 250` で最低スコアの壁優先）/ `teamGetAll.titan_arena` から自動解決、`--dry-run` / `--threshold` / `--engine hybrid` 対応。v302 以降の個別戦・壁は `--engine live`（ゲームタブ内の実戦で proof を生成。Dev userscript 1.0.38+ / タブを前面に保持。sim を含む全 ToE ジョブは可視タブがないと claim しない）で攻略。`canRaid=true` の Tier は live では扱わないため、先に `--engine hybrid` でレイドを消化してから再実行する。`--rounds R` で rival が閾値未満の間チームローテーションを最大 R 周繰り返す（max 保持・seed 再抽選で無害）。`run` は新 Tier で Raid を最初に実行し、レイドが検証可能な結果を返せない場合は個別バトルへフォールバック。負けは既定で毎回バンクし（attackScore はバトルスコアの max 保持なので劣る負けは無害）、勝ちのないパスでもバンクでスコアが伸びている間はパスを継続する。`--no-end-on-loss` で「ベスト更新時のみ」バンクの高速掃引、`--no-bank-best-loss` は改善バンクを無効化（+1 の best-loss fallback は廃止）。`--progress line` の進捗は Tier 内の rival 位置（例: `T7 3/9`）を表示。詳細は `docs/api/GUILD_API.md#titan-arena-toe`）。
- **Arena (targeted attack)**: 自分より上位の指定プレイヤーをチーム指定で攻撃（`hw-genie arena status` / `top` / `plan` / `auto` / `target-watch` / `find-enemies` / `snapshot` / `team` / `attack`。`--rank` または `--user-id`、`--team` プリセット / `--heroes`・`--pet`・`--banner`・`--favor` の直接指定、`--dry-run` で攻撃なしの候補確認、`--candidate-retries` で候補リスト更新回数を指定。`topGet` はトップ50のみ。戦闘ログから攻撃編成を提案する `plan`、自アカウント/ギルドを除外して自動選択する `auto`、指定防衛を監視して1回攻撃する `target-watch` も利用可能。通常攻撃は「最新の `arenaFindEnemies` 候補」かつ「`arenaCheckTargetRange` が true」の両方を満たす相手のみ。範囲チェックのウィンドウは順位/リーグ依存（22位/34位では ±21、GA 51位では5〜50位）。`find-enemies` は候補を1回取得して保存し（`target-watch --from-snapshot` の入力）、`snapshot` は保存候補と現在順位を表示するだけ（`arenaFindEnemies` は呼ばず `--force` もない）、`attack --from-snapshot`（実験用）は保存候補へ攻撃する（上位のみは現在の `topGet` で強制、range false は `--force` 指定時のみ送信）。詳細は `.agents/skills/arena/SKILL.md` / `docs/api/ARENA_API.md`）。
- **Battle Log Corpus**: `battleGetByType` から Arena / Grand Arena / ToE の戦闘リプレイ（攻撃・防衛の編成/ステータス、seed、結果）を取り込み、編成単位の勝率を集計（`hw-genie battle import` / `battle stats`。`battle import` は `--type` / `--limit` / `--offset` / `--dry-run` / `--no-sync` / `--json`、`battle stats` は `--type` / `--defender-id` / `--by defender|matchup` / `--min-samples` / `--game-version` / `--limit` / `--json`）。複数の防衛編成を含むリプレイは先頭チームのみ保存し、`completeness=partial` になります。
- **Multi Account**: 複数アカウントのレイド・ショッピング・デイリークエスト・consumable 消費を単一プロセス内で並列実行（`hw-genie multi <mode>`）。
- **Version / Help / Completion**: `hw-genie --version` でバージョン表示、`hw-genie help [command...]` で各階層のヘルプ表示（例: `hw-genie help arena plan`）、`hw-genie completion bash|zsh` でパーサ木から生成したシェル補完スクリプトを表示します（`-a/--account` の値と `multi` のアカウント位置は `hw-genie auth --list-names` で動的補完。bash では空白を含むアカウント名は単語分割のため補完対象外になり、zsh では行単位で1候補として保持されます）。
- **DB Sync**: `hw-genie sync` でローカル Turso レプリカをクラウドと明示的に同期（`-a/--account` は受け付けない。指定できる共通オプションは `--debug` / `--quiet` のみ）。
- **DB Check**: `hw-genie db-check` で全アカウントの `account_configs` を走査し、壊れた config JSON（手動編集ミス等）を検出・一覧表示（壊れがあれば exit 1。`-a/--account` は受け付けない。指定できる共通オプションは `--debug` / `--quiet` のみ）。壊れた行は読み取り時に警告付きでスキップされるため日常操作は続行可能。
- **Run Log**: `multi` 実行（hwda / hwsa / Docker / 別ホストの CLI 直実行）の結果サマリーと出力全文を DB（`run_logs` テーブル）に保存し、Turso 同期経由で全環境から閲覧可能（`hw-genie log ls` / `log show <id>`。実行環境識別子 `ユーザー名@ホスト名` を自動記録。保持日数は `HW_LOG_KEEP_DAYS`、デフォルト 7 日）。
- **Auth & Session Sync**: `curl` コマンドを利用したセッション情報の管理・更新。ユーザースクリプトを使用した自動同期機能に対応。

## クイックスタート

### Python CLI (hw-genie)

Python 3.13 と [uv](https://github.com/astral-sh/uv) の使用を推奨しています。

> **開発者向け**: DB の状態確認には [turso CLI](https://docs.turso.tech/reference/turso-cli) が便利です。`turso auth login` で認証後、`turso db shell hw-genie-db "SELECT ..."` で Turso クラウド上の最新データを直接参照できます。

```bash
# 1. 依存関係のインストール (初回のみ)
uv sync

# 2. 実行 (ルートディレクトリから直接可能)
uv run hw-genie --help
uv run hw-genie --version
uv run hw-genie help arena plan
uv run hw-genie completion bash > _hwgenie

# デバッグログを表示する場合 (--debug はトップレベル先頭を含む任意の階層に配置可能、正規形は葉の直前)
uv run hw-genie auth --list --debug
```

### Arena（確認・チーム・攻撃）

```bash
# 状態・ランキング
uv run hw-genie arena status -a Alice
uv run hw-genie arena top -a Alice --limit 20

# 攻撃チームのプリセット
uv run hw-genie arena team set auto -a Alice --from-saved --default
uv run hw-genie arena team set auto -a Alice \
  --heroes 29 13 73 71 35 --pet 6008 --banner 2 --favor 13=6003

# 戦闘ログから対象の防衛編成に対する攻撃編成を提案（読み取りのみ）
uv run hw-genie arena plan -a Alice --rank 10 --min-samples 3

# 攻撃（まず --dry-run）
uv run hw-genie arena attack -a Alice --rank 10 --team auto --dry-run
uv run hw-genie arena attack -a Alice --rank 10 --team auto
```

- 攻撃できるのは**自分より上位**の相手だけです。通常攻撃は**最新の `arenaFindEnemies` 候補にいること**と `arenaCheckTargetRange=true` の両方が必要です（例外: `arena attack --from-snapshot` と `arena target-watch --from-snapshot` は保存候補を使い、`arenaFindEnemies` を再取得しません）。`--dry-run` は候補確認・範囲チェックまでで、`arenaAttack` は送りません。
- `arena plan` はゲートを満たす `recommended` のうち5体・重複なしの編成だけを推奨（`Recommended:`）として提示し、該当が無ければ推奨なしの警告を出します（`arenaAttack` は送りません）。`--json` は `recommended`（ゲート充足）と `sendable`（5体・重複なしで送信可能）を別フラグで返し、`attacker_player_id` も含みます。
- 攻撃可能な上位幅は順位帯で変わります（下の折りたたみ参照）。`topGet` はトップ50のみです。
- 詳細: [.agents/skills/arena/SKILL.md](.agents/skills/arena/SKILL.md) / [docs/api/ARENA_API.md](docs/api/ARENA_API.md)

<details><summary>チーム・攻撃・スナップショットの詳細</summary>

- `--heroes` はちょうど5体（重複なし・ID < 6000）。`--pet` / `--banner` / `--favor HERO=PATRON` は任意です。
- プリセットは `arena team list -a <account>` / `arena team remove <name> -a <account>` で確認・削除できます。`arena team set <name> ... --default` は `--team` 省略時に使う既定チームを保存し、`list` は既定に `*` を付けます（既定のプリセットを `remove` すると既定も消えます）。
- 優先順位は「直接指定 > `--team` プリセット > ゲーム保存チーム」。heroes / pet / banner はフィールド単位で補完します。`--banner 0` は「バナーなし」です。
- 通常攻撃は候補にいる相手だけ受理されます（`--from-snapshot` は保存候補を使う例外）。`--candidate-retries N`（既定10）で `arenaFindEnemies` を追加取得できます。
- `arena find-enemies` は候補を1回取得して保存します（`arena target-watch --from-snapshot` の入力）。`arena snapshot` は保存候補と現在順位を表示するだけで（`arenaFindEnemies` は呼ばず、`--force` もありません）、`arena attack --from-snapshot` は保存候補へ攻撃します（`--rank N` は保存スナップショットの順位で解決。現在トップ50在籍と上位のみを再確認し、`arenaCheckTargetRange=false` は `--force` 指定時のみ送信）。
- 範囲ウィンドウは順位/リーグ依存です。±21 を固定ルールにせず、`arenaCheckTargetRange` の結果を優先してください。
- `NotEnough` / `Refillable` は攻撃せず警告して終了します。`arenaAttack` は1回だけ送信し、結果不明時は再攻撃せずゲーム側での確認を促します。
- 防衛編成は `arena status` の「Defense team」で確認できます。攻撃で防衛を変更するAPI（`arenaSetHeroes`）はこのツールから送信しません。

</details>

<details><summary>順位帯ごとの攻撃可能範囲（外部情報）の要点</summary>

- 攻撃可能な上位幅は順位帯で広がります（15〜49位は最大13、50〜99位は最大33、100位以上は最大55、1〜14位は順位-1）。外部情報ではバンド間は攻撃不可とされますが、実測では29位から10位（差19）へ `CheckTargetRange=true` で勝った反例があります。
- 順位帯の表は外部情報の候補出現バンドです。実測の候補出現はこれと一致しましたが、受理はこれに限りません（29位→10位の反例）。`arenaCheckTargetRange` の窓はこれより広いことがあり、実測では22位の窓が ±21（1〜43位）でした。最終判定は候補レスポンスと `CheckTargetRange` です。
- 順位帯ごとの表と出典は [docs/api/ARENA_API.md の「攻撃可能範囲（外部情報）」](docs/api/ARENA_API.md#攻撃可能範囲外部情報) を参照してください。

</details>

### 戦闘ログコーパス（battle）

```bash
uv run hw-genie battle import -a Alice --type arena --limit 20
uv run hw-genie battle stats -a Alice --min-samples 2
uv run hw-genie battle simulate -a Alice --type arena --limit 5 --dry-run
uv run hw-genie battle watch -a Alice --once
# 90日超を削除（--prune 指定時のみ。既定は削除なし）
uv run hw-genie multi battle --parallel 2 --prune --keep-days 90
```

- `battleGetByType` のリプレイ（攻撃/防衛の編成・ステータス、seed、勝敗）を保存し、防衛編成ごとの勝率や攻撃編成ランキング（`arena plan`）に使います。複数の防衛編成を含むリプレイは先頭チームのみ保存し、`completeness=partial` になります。
- `battleGetByType` の `limit` は最大20です。重複は replay id で自動スキップします。
- `battle import` / `battle import-hwa` / `battle simulate` の `--no-sync` は書き込み中の Turso 同期を内部で抑止し、最後に1回だけ同期します。
- HWAの `*.json.gz` も `battle import-hwa` で取り込めます。通常運用は `battle watch` または `multi battle` でAPIから自動保存できます。
- `battle simulate` は常駐ヘッドレス Chromium を使うため、事前に `uv sync --all-packages --extra playwright` と `uv run playwright install chromium` が必要です。

<details><summary>battle の詳細</summary>

- `battle stats -a Alice` の `-a` は「関与」ベースです（攻撃側/防衛側のどちらかにそのアカウントがいる行）。勝率は常に攻撃側視点です。
- `battle import-hwa --source <path> [--types arena,grand] [--days 90|--since YYYY-MM-DD] [--offset N] [--limit N] [--batch-size 500] [--no-sync]` はストリーミング取り込みです。HWAのpartial行は、後からの完全なAPI取り込みで同一行をupgradeします。
- `battle watch` は既定で削除しません。`--prune` 指定時だけ各パス後に `--keep-days`（既定90日）より古い行を削除し、cutoff より古いリプレイは取り込み前にスキップします（`--keep-days 0` は全保持）。削除は**全アカウント共通（corpus-wide）**で、`-a/--account` は取り込み元の指定にだけ効きます。`--json` はパスごとに1行で、`results.<type>.fetched`（パースに成功した取得件数。パース不能は同階層の `skipped`）/ `results.<type>.filtered`（cutoff で除外した件数）/ トップレベルの `prune_skipped`（全 type 失敗時に prune しなかった理由）などを出力します。`--once` は1パスで終了し、取得例外があった type が1つ以上なら exit 1、認証切れ（`HWAuthError`）も exit 1 です（回り続けません）。パース不能なリプレイは `skipped` 扱いで exit 0 です。
- `multi battle` は `--prune` を付けたときだけ、全アカウント分を取り込んだ後に1回pruneします（追加条件は「処理できたバトルが1件以上（`inserted + upgraded + duplicates > 0`）」かつ「`--keep-days > 0`」。prune は全アカウント共通（corpus-wide）です）。部分失敗（一部 type の取得失敗やパース不能・取り込みエラー）のアカウントは `Errors` 列に警告件数を出して処理件数を表示し、`failed` には数えません（`failed` は全 type 失敗など API/worker の失敗のみ）。`--battle-types` / `--battle-limit`（最大20）/ `--prune` / `--keep-days`（`--prune` 時のみ有効）に対応し、`--keep-days 0` は全保持です。`--no-prune` はありません（既定が削除なし）。
- battle type の別名は `toe` → `titan_arena`、`ga` → `grand` です。受理するフラグが異なり、`--type` は `arena` / `grand` / `titan_arena` / `toe` を、`--types` / `--battle-types` は `arena` / `grand`（`ga` 可）だけを受け付けます（`titan_arena` / `toe` は拒否）。
- `battle prune` はコーパス全体が対象で、`-a/--account` を受け付けません（指定すると exit 2、`battle prune is corpus-wide; --account is not supported`）。既定 dry-run です。`--execute` を付けたときだけ `--days N`（既定90）より古いbattle行とcomparisonを削除します（`team_configs` は残します）。`--days 0` は全削除なので注意してください。
- `multi power-tournament` など他のモードは [multi 節](#コンテナ内での全アカウント一括実行並列) を参照してください。

</details>

### 自動攻略（arena auto）

```bash
# ギルド・自アカウントを除外し、ログのゲートを満たす相手を提案（既定 dry-run）
uv run hw-genie arena auto -a Alice --min-samples 3 --min-win-rate 1.0
uv run hw-genie arena auto -a Alice --execute --max-attacks 5
```

- 各取得結果を累積した候補プールから**自分より上位・5体編成・player_id を解決できた登録自アカウント/ギルドメンバー以外**を選び、上位順にゲートを満たす攻撃編成を探します（player_id を解決できない登録行は警告のみで除外されません）。自アカウントの攻撃履歴のみを参照し、除外集合はイテレーションごとに再取得します。
- 既定では `same_defender`（同一防衛者の実戦）プランのみ。`--allow-same-lineup` で同一防衛編成の他プレイヤー戦まで許可しますが、実ステータスやfavorが異なるため勝率は再現されないことがあります。
- プランが見つからない場合は `--candidate-retries`（既定10）まで候補を再取得します。負けは既定で停止します（`--no-stop-on-loss` で継続）。`--max-attacks` の既定は1です。

<details><summary>arena auto の詳細</summary>

- 攻撃編成はプランのheroes / pet / banner / favorをそのまま使い、解決後の編成が `attacker_lineup_key` と一致しない場合は攻撃しません。favorは最新の勝利編成から取得し、保存チームのfavorは流用しません。
- ゲートは `--min-samples` / `--min-win-rate` です。`--game-version` は絞り込みで、ゲートには含みません。`same_defender` プランがなくても、`--allow-same-lineup` がなければ攻撃しません。
- 攻撃した／プランがない／編成不一致のターゲットは同じ実行内で再選択しません。`NotEnough` / `Refillable` / クールダウン中（`cooldown > 0`）は送信せず攻撃回数に数えず停止し、結果不明の通信エラーは中断します。送信後にサーバーが拒否した場合（`NotAvailable` 等）は再送せず警告で停止し、preflight 失敗とは区別します（拒否時のメッセージは「送信しなかった」と断定しません）。
- 既定の dry-run も実攻撃と同じ preflight（現在順位・候補在籍・`arenaCheckTargetRange`・自アカウント/ギルド除外）を通します。preflight に失敗した候補は次の候補へ進み、全候補が失敗したときだけ exit 1 です（1件でも通れば exit 0）。
- `--execute` を付けるまで攻撃しません（`--dry-run` は既定の別名です）。

</details>

### ターゲット監視（arena target-watch）

`arena target-watch` は明示実行の**監視ループ**です（既定60秒間隔、`--once` で1ポーリング。常駐サービスではありません）。`arena auto` は単発コマンドです。

```bash
# 既定チーム（arena team set <name> --default で保存）を使う場合は --team 省略可
# 既定モード: 最新候補を更新しながら、防衛一致＋--min-gap以上で1回攻撃
uv run hw-genie arena target-watch -a Alice \
  --target-heroes 46 62 71 35 70 --min-gap 15 --execute

# snapshotモード: 事前取得した候補を保持し、現在の最大攻撃幅を超えたら1回攻撃
uv run hw-genie arena find-enemies -a Alice
uv run hw-genie arena target-watch -a Alice \
  --target-heroes 46 62 71 35 70 --from-snapshot --interval 60 --max-polls 240 --execute
```

- `--team` を省略すると、アカウントの `arena_defaults.team`（`arena team set <name> --default` で保存）→ プリセットが1件だけならそれ、の順で解決します。プリセットが0件、または複数あって既定未設定ならエラーになります（後者はプリセット名の一覧と `--team` / `arena team set <name> --default` の案内を表示）。

- `player_id` を解決できた登録自アカウントとギルドメンバーは開始時・各ポーリングで除外し、live の攻撃送信直前にも再判定します（`player_id` を解決できない登録行は警告のみで除外されません）。
- `--execute` を付けるまで攻撃しません（既定 dry-run。`--dry-run` は明示的な別名です）。
- dry-run も実攻撃と同じ preflight を通します。既定モードの完了文言は `Dry-run: preflight passed; no arenaAttack was sent.`、`--from-snapshot` は range の結果を明示する別文言（`Dry-run: snapshot preflight passed; ...`）です。range は forced（false でも送信を止めない。target-watch に `--force` フラグはありません）で、表示は live `Range check: not allowed (forced: snapshot mode; sending anyway)` / dry-run `Range check: not allowed (forced: snapshot mode; would be sent on a live run)` です。クールダウン中は残り時間を併記します。**exit 1 は、同一ターゲットで preflight が3回失敗した場合（live も同じ）と、dry-run で preflight を1件以上試行して全て失敗し検証済みが0件の場合に加え、準備段階の `ArenaError`（保存スナップショットなし・防衛一致0件・プリセット不明・初期 status 取得失敗など）と `ArenaAttackUncertain`（送信後の結果不明）です**。それ以外（preflight を試行しなかった `--once` の条件一致なし、`--max-polls` 到達など）は警告のみで exit 0 です。送信後にサーバーが拒否した場合（`NotAvailable` 等）は `ArenaAttackRejected` として preflight 失敗と区別し、再送せず `attacked=false` + `warning` で停止します（`error` は付きません）。文言と履歴キーは [.agents/skills/arena/SKILL.md](.agents/skills/arena/SKILL.md) を参照してください。
- 既定モードは最新の `arenaFindEnemies` 候補にいること、防衛ヒーロー集合の一致、`--min-gap`（既定15）以上を満たすと1回だけ攻撃します。
- `--once` は1ポーリングで終了します（監視を続けません）。
- `--from-snapshot` は **`arenaFindEnemies` を再取得しません**。現在の順位の最大攻撃幅を超えた（out-of-band）ときだけ、保存候補へ1回攻撃します。`--min-gap` / `--capture-retries` は不要で、既定以外の `--min-gap` を渡すと無視される旨の警告が出ます。対象は現在のトップ50にいる必要があります。
- 4時間監視は `--interval 60 --max-polls 240`。`Ctrl+C` は次のポーリング前に停止し、送信中の `arenaAttack` は取り消せません。

<details><summary>target-watch の詳細</summary>

- 既定モードは `--capture-retries`（既定10）まで `arenaFindEnemies` を再取得して、防衛一致候補を最大3人集めます。3人未満は警告、0人は停止します。
- snapshotモードは `arena find-enemies` の保存候補を使い、`topGet` / `arenaGetAll` などで順位・防衛を監視します。共有スナップショットは上書きしません。out-of-bandなら現在の `arenaCheckTargetRange` が false でも送信します（上位のみ・防衛一致・除外は維持）。`topGet` の防衛が変わっていれば攻撃しません。
- **out-of-band 受理の確認例**: 2026-11-26、検証アカウントが rank29 から保存候補 rank10（19位上 > 現在のバンド最大13）へ findEnemies 非更新で攻撃し、`CheckTargetRange=true` で **WIN 29→10**。`CheckTargetRange=false` のまま受理されるかは別途未検証です。
- 参考: `arena attack --from-snapshot` の50位→19位は rank50 のバンド内（17〜23位）でした。
- 対象がトップ50外になると順位を検証できないため攻撃しません。100位以上のワイドバンドでも、トップ50外の相手は現状扱えません。
- `--max-polls N` はポーリング回数の上限で、実時間はおよそ `(N-1) × --interval` に初回取得/API時間を加えたものです。
- 詳細: [.agents/skills/arena/SKILL.md](.agents/skills/arena/SKILL.md)

</details>

### リプレイ再シミュレーション（Oracle パリティ）

```bash
uv run hw-genie battle simulate -a Alice --type arena --limit 10 --dry-run
uv run hw-genie battle simulate -a Alice --type arena --limit 5 --seeds 10 --dry-run
```

- 常駐ヘッドレスPlaywrightでリプレイを再シミュレーションし、実結果との一致/不一致を `battle_comparisons` に記録します。
- getterは自動解決します（arena/grand → `get_pvp`、titan_arena → `get_titanClanPvp`）。`pvp_manual` / `challenge` → `get_pvpManual` は内部マッピングで、CLI の `--config-getter` で選べるのは `get_pvp` / `get_pvpManual` / `get_titanClanPvp` です。未知 type・type と getter の不一致・seed 欠落は失敗として扱います。
- `--allow-partial` を付けると一部リプレイの失敗を許容して exit 0 にし、既定では1件でも失敗すると exit 1 になります。`--no-sync` は書き込み中の Turso 同期を抑止し、最後に1回だけ同期します。`--battle-id` 指定時は、無関係なリプレイのパース失敗では exit 1 になりません。
- `--dry-run` はシミュレーションだけを行い、**`sim` 行も `battle_comparisons` 行も書き込みません**（取り込みも行いません）。例はまず `--dry-run` で確認してください。
- この環境ではAWS WAFによりライブのbrowser parityが未検証です。`--headed` / `--timeout` が必要な場合があります。

<details><summary>Oracle の詳細</summary>

- `--seeds N` は観測seed＋N-1個の決定的seedで再シミュレーションし、`sweep_*` を返します。追加seedは `source='sim'` の別行として保存され、stats/planから除外されます。
- `--json` は `processed`（成功＋失敗の総数）/ `succeeded` / `failed` / `seeds` / `sweep_seeds` / `sweep_wins` などを返します。パース不能なリプレイは警告し、`battle_id: "-"` の失敗として `failed` と `processed` に含めます（`--battle-id` 指定時は無関係なパース失敗を除外）。
- sim行は `battle stats` / `arena plan` に混ざりません。未取り込みリプレイは比較用に `api_import` として自動取り込みされます（`--dry-run` では書き込みません）。
- `battle config-getters` はゲームページからgetter一覧を取得します。WAFでブロックされる場合は `--headed` と `--timeout` を付けてください。
- アリーナのseedはサーバーが選ぶため、予測は「全seedで勝つ」ではなく統計的保証になります。

</details>

### Challenge（フレンドリーチャレンジ）

個人チャットのフレンドリーチャレンジ（`chatSendChallenge` / `chatAcceptChallenge`）を自動化します。
送信するのは**対象（防御側）チーム**で、既定では `teamGetAll` の保存チーム（`challenge_titan` / `challenge`）の先頭 1 体を使います。バトルは保存チーム全員で実行し、`--heroes` / `--accept-heroes` で上書きできます。

```bash
# 対象 UserID / type をアカウント設定に保存（以後 --user-id を省略可能）
uv run hw-genie challenge config -a Alice --user-id 11111111 --type titan
uv run hw-genie challenge config -a Alice          # 現在値を表示
uv run hw-genie challenge config -a Alice --clear  # 削除

# チャレンジ送信（--user-id 省略時は challenge_defaults.user_id を使用。対象1体）
uv run hw-genie challenge send -a Alice --user-id 11111111 --type titan
uv run hw-genie challenge send -a Alice

# チャレンジ一覧（messageId の確認。送信した pending も表示）
uv run hw-genie challenge list -a Alice --user-id 11111111

# 受信した未承諾チャレンジをバトル（messageId は自動特定）
uv run hw-genie challenge accept -a Bob --user-id 22222222

# 自分が送った未承諾チャレンジを同じアカウントでバトル
uv run hw-genie challenge accept -a Alice --user-id 11111111 --sent

# ドキュメントと同じ2ステップを1コマンドで（送信 → 同一アカウントでバトル）
uv run hw-genie challenge battle -a Alice --user-id 11111111
uv run hw-genie challenge battle -a Alice   # 保存済みの対象を使用

# 受信側の別アカウントにバトルさせる場合（送信元 -a / 承諾側 --accept-account）
uv run hw-genie challenge battle -a Alice --accept-account Bob

# 予行確認（書き込みなし。teamGetAll などの読み取りのみ）
uv run hw-genie challenge battle -a Alice --dry-run

# 全アカウントで一括（各アカウントの challenge_defaults を使用。--yes 必須）
uv run hw-genie multi challenge --dry-run
uv run hw-genie multi challenge --yes
uv run hw-genie multi challenge --user-id 11111111 --yes  # 共通の対象で上書き
```

- 対象の解決順は `--user-id` > `challenge_defaults.user_id` > エラー。type は `--type` > `challenge_defaults.type` > `titan`。`challenge_defaults` は `account_configs` に保存され、リポジトリには実IDを含めません。
- `messageId` は personal スレッド（`chatGetAll` + `chatType=personal` + `userId=<相手>`）にある `challenge` メッセージの `id` です。`replay` メッセージの `data.challengeId` に同じ id が現れているチャレンジはバトル済みとして扱い、`accept` は未処理の最新 1 件を自動選択します。
- チャレンジは**受信者・送信者のどちらもバトルできます**。送信者側のバトルは、攻撃側 = 自分の保存チーム全員、防御側 = 送信時に指定した対象チーム（既定 1 体）になります。`challenge battle --user-id` はこの送信者側フローです。
- チャレンジ送信後、スレッドへの反映に数秒かかることがあります。`battle` は `--wait`（既定 10 秒）までポーリングします。
- `multi challenge` は各アカウントから実メッセージを送るため、`--yes` がない限り実行しません（`--dry-run` は読み取りのみ）。既定値がないアカウントは失敗として報告されます。
- API 仕様: `docs/api/CHAT_API.md` / エージェント向け手順: `.agents/skills/challenge/SKILL.md`

### Tips: direnv による自動有効化

[direnv](https://direnv.net/) を使用すると、ディレクトリに移動するだけで自動的に仮想環境が有効化され、`bin/` 内の便利スクリプトへパスが通ります。

```bash
# テンプレートをコピーして .envrc を作成し、実行を許可
cp copy.envrc .envrc
direnv allow
```

`copy.envrc` は `.env` を自動で読み込むため、Turso 接続設定等の環境変数が
コマンド実行時に正しく展開されます。既存の `.envrc` を手動で作成している場合は、
`copy.envrc` の最新版を `.envrc` に反映してください（`.env` の `dotenv` 読み込みが
含まれていないと `TURSO_*` 等が未設定となります）。

有効化後は `uv run` を付けずに直接 `hw-genie` や `pytest`, `ruff` を実行できるほか、並列処理スクリプト（`hwda` や `hwsa` など）も直接コマンドとして実行可能です（Nix 環境でも `uv sync` 後に `.venv` が有効化されていれば直接実行でき、`.venv` 作成前に direnv が評価された場合は `direnv reload` またはシェル再起動後に有効になります。`uv run --locked` での実行も可能です。詳細は「Nix を使用する場合」を参照）。`hwda` / `hwsa` は起動時に仮想環境を再同期しない `uv run --no-sync` で実行されるため、依存関係（`pyproject.toml` / `uv.lock`）を更新した場合や初回実行前は、事前に `uv sync` を一度実行してください（未同期だと `.venv` 未作成時は起動失敗、依存更新後は実行時エラーになります）。

### Nix を使用する場合 (任意・Nix ユーザー向け)

[Nix](https://nixos.org/) がインストール済みの環境では、`direnv` が Python 3.13 や uv、turso-cli 等のツールを Nix 経由で自動的に提供します。

```bash
# 1. Nix のインストール（未インストールの場合）
curl --proto '=https' --tlsv1.2 -sSf -L https://install.determinate.systems/nix | sh -s -- install

# 2. テンプレートから .envrc を作成して許可
cp copy.envrc .envrc
direnv allow

# 3. 依存関係の同期（初回のみ、または pyproject.toml/uv.lock 更新後）
uv sync --locked

# 4. コマンドは uv run --locked 経由で実行
uv run --locked hw-genie --help
uv run --locked pytest
uv run --locked ruff check .
```

> Nix 環境で `hwda` / `hwsa` を使用する場合も、事前に **ステップ3 の `uv sync --locked`** を済ませておいてください（両スクリプトは `uv run --no-sync` で起動するため）。

> Nix の有無にかかわらず、`.venv` が存在すれば `source .venv/bin/activate` で有効化します（なければ何もしません）。したがって Nix 環境でも `uv sync` 後は裸の `hw-genie` を直接実行できます（`.venv` 作成前に direnv が評価された初回セットアップでは、`direnv reload` またはシェル再起動後に有効になります。`uv run --locked hw-genie` での実行も可能です）。

### Docker での実行 (推奨)

環境構築なしでコンテナを使用して認証サーバーや一括実行を起動できます。

> **イメージの取得**: Docker イメージは GitHub Actions でビルドされ GHCR
> （`ghcr.io/joichiroakimoto/hw-genie`）に公開されています（コード更新時の main → `latest`、
> バージョンタグ → `vX.Y.Z`）。ローカルに無い場合は自動 pull され、
> ローカルビルドは原則不要です（pull 失敗時のみフォールバックでローカルビルド。
> フォールバック後は `docker compose pull` を実行するまで最新化されません）。
> 初回公開時、GHCR パッケージの可視性はデフォルトで **private** のため、
> パッケージ設定で一度 public に変更してください（未設定だと匿名 pull が失敗します。
> 一度 public にすれば、以後の push も public のままです）。
> 最新イメージへ更新するには:
>
>     docker compose pull
>     docker compose up -d
>
> hwda / hwsa（bulk プロファイル）も更新する場合は `--profile bulk` を付けます
> （例: `docker compose --profile bulk pull`）。

```bash
# 1. 認証サーバーの起動（イメージは初回に自動取得される）
docker compose up -d auth-server

# 2. ログの確認
docker compose logs -f
```

> **Security Note**: 認証サーバーを Docker 経由で起動する場合、コンテナ外部からのアクセスを許可するために `0.0.0.0` にバインドされます。公開サーバーで実行する場合は、ファイアウォール等で適切にアクセス制限を行ってください。

データベース (`hw_genie.db`) は `./data` ディレクトリに保存・永続化されます。

#### コンテナ内での全アカウント一括実行（並列）

`hwda` / `hwsa` 相当の処理は、1 つのコンテナプロセス内で全アカウントを並列（スレッドプール）実行する `hw-genie multi <mode>` コマンドで行います。プロセス内並列のため、libSQL の Embedded Replica（ローカルファイル + Turso Syncs）をそのまま共有でき、`wal_insert_begin failed` の WAL 競合を回避できます（issue #47 の「案 E」）。

```bash
# 認証サーバーとは別に、全アカウントのデイリーを並列実行するサービスを起動
docker compose --profile bulk up -d hwda

# あるいは都度実行（指定アカウントのみ / 同時実行数を制限）
# サービスの command に既に `multi daily`/`multi full` が含まれるため、
# 渡すのはアカウント名と --parallel のみ（multi daily は重複指定しない）
docker compose run --rm hwda --parallel 4 account1 account2
docker compose run --rm hwsa
# ホスト上で直接実行する場合は bin/hwda・bin/hwsa を使う
bin/hwda --parallel 4 account1 account2
bin/hwsa
```

- `hwda` サービス: `hw-genie multi daily`（全アカウントのデイリールーチン）
- `hwsa` サービス: `hw-genie multi full`（ヒーローレイド + ショップ + デイリー）
- `multi quests`: 全アカウントのデイリークエスト自動完了のみ（`--dry-run` で予行確認可）。daily / full は実行後に各アカウントの `quest_defaults.enabled` クエストと `guild_glyph_defaults.enabled` のグリフ強化（`heroEnchantRune`）を自動実行します（enabled のみ、初期状態は無効）
- `multi asgard-shop`: 全アカウントの Asgard ショップ自動購入のみ（Osh / Maestro 週を自動判定、`--gold` / `--no-gold` でゴールドバフ購入を常時 on / off）
- `multi asgard-raid`: 全アカウントの Asgard ボス戦（登録済みチームを slot 順に実行し、最後に週次ランキング報酬を受け取り）のみ（週を自動判定、攻撃回数を消費するため **`--yes` 必須**、`--dry-run` で計画表示のみ）
- `multi arena-watch`: 全アカウントで保存済みアリーナ候補を監視し、**現在の順位の最大攻撃幅を超えた（out-of-band）ときだけ** `arenaAttack` を送ります（既定 dry-run。`--execute` は全アカウントで攻撃するため **`--yes` 必須**、`--dry-run` は `--execute` より優先）。事前に各アカウントで `arena find-enemies -a <acct>` を実行して候補を保存してください（`--capture` を付けると監視開始前に各アカウントで1回だけ取得・保存するため個別実行は不要。`--capture` は `find-enemies` 1回＋保存のみで攻撃せず、監視中は再取得しません）。`--target-heroes H1..H5` を省略すると各アカウントの最上位候補1件を、指定すると防衛一致の上位3件までを監視します（基準は保存時の防衛集合）。`--team` を省略すると各アカウントで `arena_defaults.team`（`arena team set <name> --default`）→ プリセットが1件だけならそれ、の順に解決します。`--interval`（既定60秒）/ `--max-polls` / `--once` 対応。`no-attack` / `dry-run` / 受理拒否（`rejected`）は失敗に数えず、設定不足などのエラー行があると exit 1。
- `multi seers-game`: 全アカウントの Seer's Game 自動周回のみ（`--pick` / `--max-games` 対応、`--dry-run` で予行確認可）
- `multi power-tournament`: 全アカウントの Power Tournament 状態確認・グループ上位表示・受取可能報酬の受取のみ（`--top` 対応、`--dry-run` で読み取りのみ）
- `multi consumable`: 全アカウントの登録済み consumable 一括消費のみ（1000 上限アイテムは分割、マトリョーシカ系は残りが無くなるまで自動繰り返し。`--dry-run` で予行確認可、`--lib` / `--method` で対象・メソッド上書き）
- `multi battle`: 全アカウントの arena/grand 戦闘ログを一括取り込みし、`--prune` 指定時だけ実行後に1回 prune（追加条件は処理できたバトルが1件以上（`inserted + upgraded + duplicates > 0`）かつ `--keep-days > 0`。`--battle-types` / `--battle-limit` / `--prune` / `--keep-days` 対応、`--keep-days 0` は全保持。prune は corpus-wide で、部分失敗アカウントは警告扱い）
- `multi toe`: 全アカウントの Titan Arena Tier 自動攻略のみ（`--engine`（`hybrid` は RAID、`live` は個別/壁の実戦）/ `--seeds`（既定 10） / `--threshold` / `--max-attempts` / `--rounds`（live で rival が閾値未満の間チームローテーションを周回）/ `--end-on-loss` / `--no-end-on-loss` / `--no-bank-best-loss` 対応、他モード同様 `--parallel`・`HW_MAX_PARALLEL` で同時実行数制御（`live` は各アカウントのゲームタブが描画されている必要があり、別ウィンドウで同時表示できない場合は `--parallel 1`）、Ctrl+C で中断した場合は実行中アカウントの部分サマリー（Won/Tier/Left）を保持して表示、2回目で強制終了）
- `multi gift-up` / `multi gift-reset`: 全アカウントのエレメントギフト一括 MAX 化／低 power ヒーローのギフト drop（コイン全額回収）のみ（未 MAX は power 降順に 1 体ずつレベル 30 まで。`--limit` は両モード対応で既定は gift-up=コインが続く限り／gift-reset=閾値以下の全対象、`--max-power`（既定 100,000）は `gift-reset` のみ対応で `gift-up` に指定すると worker 起動前に exit 2、他モード同様 `--parallel`・`HW_MAX_PARALLEL` で同時実行数制御、`--dry-run` で予行確認可（アカウント別サマリ表 `Account | ✅ Done | 💰 Coins | 🪙 Left | ⏭️ Blocked | ❌ Failed | ℹ️ Note` に計画体数・計画コインが載り、`Failed` は計数専用・理由は `Note` 列）。書き込みは非対話で全アカウントに及ぶため **`--yes` 必須**（無いと worker を起動せず exit 2）、dry-run は読み取りのみなので `--yes` 不要で逐次実行に強制、実行中の失敗は失敗計上なので exit 1（3 分類の打ち切り契約は **`gift-up` のみ**: コイン枯れ `NotEnough` ＝打ち切り／既知のヒーロー個別業務エラー `NotAvailable` ＝その体だけ失敗で継続／未知エラー名・transport 失敗＝打ち切り＝安全側。`gift-reset` は drop が資源を消費しないため、非認証の失敗（`NotEnough` を含む）はその体を失敗計上して次へ継続し、失敗が残れば exit 1、認証切れだけは即中断））
- `multi <mode> --dry-run`: 対応は `quests` / `consumable` / `seers-game` / `power-tournament` / `gift-up` / `gift-reset` / `challenge` / `asgard-raid` / `arena-watch` のみ。`daily` / `full` / `asgard-shop` / `toe` / `battle` では exit 2。
- 呼び出し形式: `hw-genie multi <mode> [accounts...] [mode-options] [--parallel N] [--debug]`（例: `hw-genie multi toe --engine live --parallel 1 Alice`、`hw-genie multi daily Alice --iterations 5`）。`<mode>` は必須で14モードのいずれか、モード固有オプションはモードより後ろに置きます。`--parallel` / `--debug` はモードの前後どちらに置いても構いません（正規形はモード後）。ロングオプションは完全な綴りで記述します（省略形は受け付けません。全コマンド共通で、例: `multi toe --eng hybrid` や `toe run --eng hybrid` はエラーになります）。モード省略（裸の `multi`）、モード固有オプションの前置（例: `multi --engine live toe`）、および他のモードのオプション（例: `multi daily --pick 3`）は起動前にエラー（exit 2）になります。
- `--quiet`: 進捗・ステップログを抑止します（結果サマリーとエラーは表示します。`--debug` を同時指定した場合は quiet は無効になり、進捗表示も INFO ログも抑止されません）。抑止されるのは runner の進捗表示と INFO レベルのログのみで、各ルーチン内部のステップ表示や単体コマンドの結果表示は抑止しません。
- `--json` 対応（単体コマンドのみ。`multi` 配下は並列出力が混ざるため対応しません）: `auth --list` / `--list-names`、`log ls` / `log show`、`db-check`、`arena status` / `arena top`、`quests`、`chat`、`power-tournament`、`gift status`、`inventory`。`arena top`・`gift status`・`inventory` では従来の `--raw` の別名として `--json` を使えます（出力は従来の `--raw` と同じ）。`quests --json` は表示用の構造化一覧で、`--raw` の生レスポンス JSON とは別物です。
- 失敗時の再実行: 失敗アカウントがある場合、サマリー後に失敗アカウント一覧と再実行コマンド（元のコマンドからアカウントだけを取り除き、失敗アカウントを末尾に付けた形）を表示します。
- 同時実行数は環境変数 `HW_MAX_PARALLEL` で制限（0 / 未設定 = アカウント数 = 事実上無制限）

### libSQL (Turso) の利用

libSQL (Turso) を使用する場合は、環境変数 `DATABASE_URL` を指定します。

```bash
export DATABASE_URL="sqlite+libsql://[your-db].turso.io?auth_token=[your-token]"
```

#### ローカルでの libSQL サーバーの起動

Docker を使用してローカルに libSQL サーバー (`sqld`) を起動し、接続テストを行うことができます。

```bash
# 1. サーバーの起動
docker run -d -p 8080:8080 -p 5001:5001 ghcr.io/tursodatabase/libsql-server:latest

# 2. 接続先の設定
export DATABASE_URL="libsql://localhost:8080"

# 3. 実行
uv run hw-genie --help
```

#### 明示的同期

`uv run hw-genie sync` で、ローカルレプリカを Turso クラウドと明示的に同期できます。`TURSO_SYNC_URL` 未設定時は何もせず終了します。明示 `sync()` が失敗した場合は **exit code 1** を返します。

```bash
uv run hw-genie sync
```

`sync` はスキーマバージョン判定をスキップして実行されるため、他のコマンドが `SchemaVersionError` で fail closed している状態のうち、**権威値を確認できない／ローカルスナップショットが古い**場合の復旧手段として使えます。sync 成功後は通常のコマンドを再実行してください。保存値が `SCHEMA_VERSION` より新しすぎる場合はクライアントが古いため、sync では復旧せず HW-Genie の更新が必要です。

スキーマ更新後に `TURSO_SYNC_ON_CONNECT=false`（`--no-sync`）を使うと、レプリカが `SCHEMA_VERSION` に追従できず **fail closed（`SchemaVersionError`、exit code 1）** になることがあります。その場合は先に `uv run hw-genie sync` でレプリカを最新化してください。

`SCHEMA_VERSION` を下げた（ダウングレード）場合も通常起動は fail closed になりますが、`sync` 自体はバージョン判定をスキップして実行できるため、対象 DB の `schema_meta.version` を下げた後に `uv run hw-genie sync` を実行して復旧できます。レプリカ構成（`TURSO_SYNC_URL`）では**共有 DB（Turso）側**の版を下げてください。ローカルレプリカだけを下げても、`sync` で新しい共有値に戻ります。ローカル専用 DB の場合は `data/hw_genie.db` を直接下げます。

#### 実行ログの確認

`multi` 実行（hwda / hwsa / CLI 直実行 / Docker）は、終了時に結果サマリーと出力全文を
DB の `run_logs` テーブルへ保存します（best-effort: DB 書き込みが失敗しても実行自体は
中断されません）。Turso 同期を利用している場合、別ホストからも同じログを確認できます。

```bash
uv run hw-genie log ls          # 直近の実行一覧（--limit N で件数指定）
uv run hw-genie log show 42     # ID 指定で詳細（メタデータ + 出力全文）
```

保持日数は `HW_LOG_KEEP_DAYS`（デフォルト 7 日、`0` で無効化）。フルログのファイル
（`data/logs/`）は従来どおり `bin/hwda` / `bin/hwsa` が保存します。

各レコードには実行環境識別子（`ユーザー名@ホスト名`、例: `alice@alice-mac`）が自動記録され、
Turso 同期で混在する複数環境の実行を切り分けられます（`log ls` の最終列・`log show` の
`Host:` 行で確認）。識別子は次の優先順位で決まります:

1. `HWGENIE_HOST`（明示指定）→ 最優先（例: `HWGENIE_HOST=win-pc uv run hw-genie multi daily`）
2. Docker 実行時はホストのシェル環境変数が Compose 補間で自動反映されるため、`.env` の設定は不要
   - WSL・Mac・Linux（シェル実行）: `USER` / `HOSTNAME` が自動反映
     （ホスト名は bash 実行時のみ。zsh 等では `HOSTNAME` が環境変数にならないため、
     `.env` の `HWGENIE_HOST` 指定を推奨）
   - ネイティブ Windows（PowerShell / cmd）: `USERNAME` / `COMPUTERNAME` が自動反映
3. 環境変数: ユーザーは `HWGENIE_USER` → `HWGENIE_USER_UNIX` → `USER` → `USERNAME` → `getpass.getuser()`、
   ホストは `HWGENIE_MACHINE` → `HWGENIE_MACHINE_UNIX` → `COMPUTERNAME` → `HOSTNAME` → `socket.gethostname()`
   （取得できない場合は `unknown` にフォールバック）

また `log_file` 列には、ラッパーが `HWGENIE_LOG_FILE` を export した場合のみファイル
パスが記録されます（現行は `bin/hwda` / `bin/hwsa`。CLI 直実行・Docker では `NULL`）。

#### Turso Embedded Replicas (Syncs) の利用

`TURSO_SYNC_URL` を設定すると、ローカルの SQLite ファイルをリモート DB の
**Embedded Replica (同期レプリカ)** として動作させられます。ローカルファイルへの
読み書きは高速で、バックグラウンドでリモートと自動同期されます。

```bash
# ローカルレプリカの保存先。"./" 付きの相対パスはプロジェクトルート(PKG_ROOT)基準で
# 解決されるため、コンテナ(/app/data)とホスト(リポジトリの data/)で同じ .env が使える。
export DATABASE_URL="sqlite+libsql:///./data/hw_genie.db"
export TURSO_SYNC_URL="libsql://[your-db].turso.io"
export TURSO_AUTH_TOKEN="[your-token]"
# バックグラウンド同期間隔（秒）。注意: 設定すると接続オープン直後に libSQL が
# バックグラウンド sync を走らせ、複数接続を並列に使うコマンド (auth --list
# --fresh 等) で WAL 競合を頻発させるため、短命なホスト CLI では設定しないこと。
# 長時間稼働の hwda/hwsa コンテナ用は docker-compose.yml で個別指定する。
# export TURSO_SYNC_INTERVAL="30"
# 接続ごとに明示的に sync() する (デフォルト true)。短時間のCLIコマンド
# (auth --list 等) は接続直後にクエリを投げるため、バックグラウンド同期が
# 完了する前に古いデータを読むのを防ぎます。常駐コンテナでは false にして
# sync_interval 任せにする方が効率的です。
export TURSO_SYNC_ON_CONNECT="true"
# 複数端末から書き込む場合は、write をリモートプライマリに直接行うよう推奨。
# 各端末のローカルレプリカ同士で書き込み競合するのを防ぐ。
export TURSO_WRITE_REMOTE="true"
```

<details>
<summary><strong>動作の詳細・実装メモ</strong>（クリックで展開）</summary>

> **実装メモ**: `sqlalchemy-libsql` 0.2.0 の標準ダイアレクトはローカルファイル時に
> `sync_url` 等を破棄してしまうため、`hw_genie/core/database.py` の
> `TursoReplicaDialect` がこれらを `libsql_experimental.connect` へ転送します。
> `sqlite+libsql://` スキームをそのまま利用できます。
>
> **接続時同期の重要性**: バックグラウンド同期 (`sync_interval`) はプロセスが
> 生存している間しか動きません。`auth --list` のような短時間コマンドは接続直後に
> クエリを投げるため、同期完了前に古いローカルレプリカを読む可能性があります。
> `TURSO_SYNC_ON_CONNECT=true` (既定) にすると、レプリカ接続のたびに
> `conn.sync()` をブロック実行し、必ず最新状態を読み込みます。他端末で書いた
> 変更を即座に反映したい場合はこの設定を有効にしてください。
>
> **書き込みはリモート直接 (`TURSO_WRITE_REMOTE=true`)**: 複数端末から書き込む構成では、
> 各端末のローカルレプリカがそれぞれリモートへ push し競合する恐れがあります。
> `TURSO_WRITE_REMOTE=true` にすると、`SessionRepository` の書き込み系メソッド
> (`update_config` 等) はローカルレプリカではなく**リモートプライマリへ直接**書き込みます。
> 読み取りは引き続きローカルレプリカ (`TURSO_SYNC_ON_CONNECT` で最新化) を使用するため、
> 端末間で一貫性が保たれます。未設定時は読み書きとも従来のレプリカ経由で動作します。
>
> **WAL 競合の自動リトライ**: ローカルレプリカは同一マシン上の複数プロセス
> （並列起動した CLI・常駐 auth-server・`multi` 等）で共有されるため、SQLite WAL の
> 単一ライター制約により稀に `wal_insert_begin failed` が発生します。同一プロセス内では
> 接続時 `sync()` と書き込みトランザクションが共有ロック（RLock）で直列化され、
> プロセス間の競合のみ指数バックオフ付きで自動リトライされます（非競合エラーは即時失敗）。
> 頻発する場合は `TURSO_READ_REMOTE=true` と `TURSO_WRITE_REMOTE=true` を併用した
> 完全リモート構成（ローカルファイル不使用）に切り替えることで構造的に回避できます。
> **`TURSO_SYNC_INTERVAL` は設定しないこと**: 設定すると libSQL が接続オープン直後に
> バックグラウンド sync を走らせ、複数接続を並列に使うコマンド（`auth --list --fresh` 等）で
> WAL 競合を毎回招きます（新鮮さは接続時 sync が担保）。長時間稼働の hwda/hwsa コンテナ用にのみ
> docker-compose.yml で個別指定しています。
>
> **パス指定**: `DATABASE_URL` のローカルファイルパスは以下の通り解決されます。
> - `sqlite+libsql:///./data/hw_genie.db` → `PKG_ROOT/data/hw_genie.db`（相対・推奨）
> - `sqlite+libsql:////abs/path.db` （4スラッシュ）→ そのまま絶対パス
> - `sqlite+libsql:///data/hw_genie.db` （3スラッシュ, `./` なし）→ リテラル絶対パス `/data/...`

</details>

### 表示・運用の環境変数

| 変数 | 既定値 | 説明 |
| --- | --- | --- |
| `HWGENIE_TZ` | `UTC` | `auth --list` の `Updated` 列の表示タイムゾーン（IANA 名、例: `Asia/Tokyo`）。DB には常に UTC で保存され、表示時のみ変換されます。 |
| `HW_LOG_KEEP_DAYS` | `7` | `bin/hwda` / `bin/hwsa` が `data/logs/` の古いログ（`hwda_*.log` / `hwsa_*.log`）を自動削除する保持日数。DB 上の実行ログ（`run_logs` テーブル）の保持日数も兼ねる（`hw-genie multi <mode>` 実行が記録のたびに古い行を削除）。`0` で削除を無効化。 |

### 認証方法

#### 方法1: 手動 (curl コピー)

1. ブラウザの DevTools → Network タブから `api/` へのリクエストを右クリック → `Copy as cURL`
2. ターミナルで実行:
```bash
hw-genie auth --curl 'PASTE_CURL_COMMAND_HERE'
```

`auth` の JSON 出力（`--curl` / `--update` / `--info`）と、フラグなしで保存済み
ヘッダーを表示する経路は、秘匿ヘッダー（`x-auth-*` / `authorization` / `cookie`）を
伏字（`***`）で表示します（DB に保存される値は実際のトークンのままです）。

**最新ステータスの一覧取得**: `auth --list` は DB のキャッシュ値を表示します。
ゲームサーバーから最新ステータスを取得して DB を更新してから表示するには `--fresh` を併用します
（全アカウント並列、`-a` で特定アカウントのみ指定可能）:
```bash
hw-genie auth --list --fresh
```
`Memo` 列は切り捨てられず、端末幅に応じて複数行に折り返して全文表示されます
（改行入りメモはそのまま継続行として表示）。幅は `COLUMNS` 環境変数で固定することもできます。

#### 方法2: 自動キャプチャ (推奨)

1. 認証サーバーを起動:
```bash
hw-genie auth-server
```
2. ブラウザに Userscript (`src/userscripts/index.ts`) を Tampermonkey 等にインストール
3. Hero Wars を開くと自動的に認証情報がキャプチャされ、セッションが更新されます

**ポート変更**: 環境変数 `HW_GENIE_AUTH_PORT` で変更可能（デフォルト: 8765）
```bash
HW_GENIE_AUTH_PORT=9000 hw-genie auth-server
```

**起動方法の使い分け**: 認証サーバーはホスト直接実行（上記 `hw-genie auth-server`）と Docker 実行（`docker compose up -d auth-server`）のどちらでも起動できます。

| 方法 | 推奨ケース | 備考 |
| --- | --- | --- |
| ホスト直接実行 (`hw-genie auth-server`) | ローカルでの一時利用・開発時 | ローカルレプリカをそのまま使用 |
| Docker 実行 (`docker compose up -d auth-server`) | 常駐・長時間運用 | コンテナ内では完全リモート構成（`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE=true`）になり、ホスト CLI との WAL 競合を構造的に回避 |

どちらも認証キャプチャ機能に違いはありません。常駐させる場合は Docker 実行がおすすめです。

> **リクエスト署名（2026-11 のゲーム更新対応）**: ゲーム API は `X-Request-Id` と
> リクエストボディに紐づく `X-Auth-Signature` を検証します。HW-Genie は送信直前に
> 保存済みの `x-auth-token` / `x-auth-session-id` から署名を再計算するため
> （`src/python/hw_genie/core/signing.py`）、キャプチャした署名値の中身は使いません。
> ただしキャプチャ経路では `x-auth-signature` が必須ヘッダーとして存在チェックされる
> ため、取り込み時に欠けているとエラーになります。
> 以前のように「捕捉したヘッダーをそのまま別リクエストへ流用」すると
> `Invalid signature` になります。

### AI エージェント連携

本リポジトリの `.agents/skills/` を読み込ませることで、Gemini CLI や Claude Code 等の AI エージェントツールから自然言語でレイド等を指示できます。スキルの探し方と開発ルールは [AGENTS.md](AGENTS.md)、実行手順・引数・注意点は各 `.agents/skills/*/SKILL.md` を参照してください。

## 開発環境

- **Backend**: Python 3.13 (Ruff, pytest)
- **Frontend**: TypeScript (Bun, Vite)

### 依存関係の更新

依存関係は Dependabot が月次で更新 PR を出します。patch アップデート（`uv` エコシステムのみ）は `.github/workflows/dependabot-auto-merge.yml` が auto-merge を有効化し、CI（Python Checks の `test`）成功後に自動マージされます（リポジトリ設定で **Allow auto-merge** と **main の保護（Rulesets の `Main Protection` 等）／必須チェック `test`** が必要。本リポジトリは設定済み。`github-actions` の更新と minor / major は手動マージ）。マージ後に `git pull` したら `uv sync --locked`（または `make sync`）を 1 回実行してください。

> **⚠️ リポジトリ設定と自動マージの注意**: 設定は **先に** main の保護（Rulesets の `Main Protection` 等）で必須チェック `test` を強制し、**その後に** Allow auto-merge を有効にしてください。Allow auto-merge だけが有効で必須チェックが無い場合は CI を待たずに **即時マージ** される危険があるため、必ずこの順序を守ってください。本リポジトリは Ruleset と Allow auto-merge の両方が **設定済み** です。
>
> 自動マージ対象は `uv` エコシステムの patch のみで、`github-actions` の更新は手動マージです（GITHUB_TOKEN には workflow ファイル変更のマージ権限がなく、`test` も workflow 構文を検証しないため）。workflow 導入前に作成済みの open PR は自動対象外なので、`gh workflow run '.github/workflows/dependabot-auto-merge.yml' -f pr_number=<番号>` で処理するか、手動で `gh pr merge --auto --squash <PR>` を実行してください。`workflow_dispatch` は patch 判定をスキップする手動オーバーライドですが、uv PR のみ受け付けます。初回自動マージ後は main への push ワークフロー（Docker ビルド等）が起動することも確認してください（GITHUB_TOKEN 経由のマージで push ワークフローが起動しない可能性の運用確認）。

```bash
git pull
make sync   # = uv sync --locked（依存のダウンロードはこの時だけ）
```

`hwda` / `hwsa` は `uv run --no-sync` で起動するため、未同期のまま実行すると実行時エラーになります（起動時に未同期を検出して警告を表示します）。実行依存は `src/python/pyproject.toml` の `dependencies`、開発依存はルート `pyproject.toml` の `dependency-groups`（`dev`）に定義します。新規依存の追加は `uv add --project src/python <pkg>` で行ってください。

## サポート

HW-Genie の開発を継続・改善するために、[GitHub Sponsors](https://github.com/sponsors/JoichiroAkimoto) でのご支援を受け付けています（README 冒頭の **[Sponsor]** バッジから）。
支援金は主に**開発時間の確保・インフラ費用（Turso DB 等）・ライブラリ更新の継続**に充てられます。ご無理のない範囲で応援していただければ幸いです。

## FAQ

<details>
<summary><strong>Q. 認証情報が古くなってエラーが出ます</strong></summary>

`hw-genie auth --curl '...'` で新しい curl コマンドを渡すか、認証サーバー + Userscript の自動キャプチャを利用してください。

</details>

<details>
<summary><strong>Q. アカウントはどうやって指定しますか</strong></summary>

`-a` / `--account` オプションでプレイヤー名を指定します。`-a` / `--account` と `--debug`・`--quiet` はトップレベル先頭を含む任意の階層に置けます（正規形は葉の直前。例: `hw-genie arena status -a Alice`、`hw-genie arena -a Alice status`、`hw-genie -a Alice arena status` のいずれも可）。同じオプションを複数階層に書いた場合は最後の指定が勝ちます。アカウントを受け付けない `log` / `auth-server` / `multi`（`multi` は位置引数 accounts で指定）は `-a/--account` を受け付けません。登録アカウントが 1 件のみの場合は自動選択されます。複数アカウントを扱う場合は `hw-genie multi <mode>` を使います。

</details>

<details>
<summary><strong>Q. 複数端末から同じ DB を使いたい</strong></summary>

各端末で同じ Turso リモート URL を `DATABASE_URL`（例: `sqlite+libsql://[your-db].turso.io?auth_token=...`）に指定すれば、そのまま共有できます（デフォルト構成が Turso リモート直結のため追加設定は不要）。ローカルファイルをキャッシュとして高速化したい場合のみ Embedded Replicas（`TURSO_SYNC_URL`）を設定してください。詳細は「libSQL (Turso) の利用」を参照してください。

</details>

## 免責事項

- 本ツールは **非公式** の自動化ツールであり、Hero Wars の開発・運営元（Nexters 等）とは一切関係ありません。
- ゲームの利用規約に反する可能性があるため、**自己責任** で使用してください。
- 本ツールの使用により生じたいかなる損害・不利益についても、作者は責任を負いません。

## ライセンス

[MIT License](LICENSE)
