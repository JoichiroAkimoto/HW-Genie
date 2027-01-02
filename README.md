<h1><img src="docs/assets/hw-genie-icon.png" alt="" width="34" height="34" align="left">HW-Genie 🧞‍♂️</h1>

[![Sponsor](https://img.shields.io/badge/Sponsor-HW--Genie-ea4aaa.svg?style=for-the-badge&logo=github)](https://github.com/sponsors/JoichiroAkimoto)
[![Python Checks](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/python-tests.yml/badge.svg)](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/python-tests.yml)
[![Userscript CI](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/userscript-ci.yml/badge.svg)](https://github.com/JoichiroAkimoto/HW-Genie/actions/workflows/userscript-ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**HW-Genie** は、Hero Wars のプレイを強力にサポートする AI エージェント対応の自動化ツールキットです。
Python による高速な API 自動化 (CLI) と、ブラウザ画面での利便性を高めるユーザースクリプト (Userscript) を統合したハイブリッドな構成を採用しています。

📚 プロジェクトサイト (GitHub Pages): [https://joichiroakimoto.github.io/HW-Genie/](https://joichiroakimoto.github.io/HW-Genie/)

📐 内部構成（モジュール責務・依存方向）: [docs/architecture.md](docs/architecture.md)

📖 CLI リファレンス（コマンド・引数、argparse から自動生成）: [docs/cli.md](docs/cli.md)

<p align="center">
  <img src="docs/assets/hw-genie-demo.gif" alt="HW-Genie demo — auth --list and daily routine" width="800" />
</p>

## 目次

- [主な機能](#主な機能)
- [クイックスタート](#クイックスタート)
  - [一括実行（multi）の例](#一括実行multiの例)
  - [開発中・検証中の機能（Arena / Battle / ToE / Invasion）](#開発中検証中の機能arena--battle--toe--invasion)
  - [認証方法](#認証方法)
  - [AI エージェント連携](#ai-エージェント連携)
- [開発環境](#開発環境)
- [サポート](#サポート)
- [FAQ](#faq)
- [免責事項](#免責事項)
- [ライセンス](#ライセンス)

## 主な機能

- **Daily Routine**: ヒーローレイドとショッピングをワンコマンドで連続実行。アイテムレイドはスタミナ限界、または `--iterations N` で反復回数指定（1 リクエストあたり 10 回 × N）。`multi daily` / `multi full` も同様に `--iterations` で制御可能で、各アカウントの出力は `[account]` 接頭辞付きのコンパクトな1行サマリーに集約され、最後にクエストの成功数・失敗数を含むアカウント別サマリー表を表示します。[daily-raid](.agents/skills/daily-raid/SKILL.md)
- **Hero / Item Raid**: 指定ミッションのヒーローレイド（`--times`、既定 3）と、特定アイテムの繰り返しレイド（スタミナ不足または指定回数まで）。[hero-raid](.agents/skills/hero-raid/SKILL.md) / [item-raid](.agents/skills/item-raid/SKILL.md)
- **Quest Status**: デイリー・週次・ギルド・メイン・イベント等のクエスト状態をカテゴリ別に表示。`--execute` でデイリーの自動完了も可能（アカウントごとの `quest_defaults` / `guild_glyph_defaults` で制御）。`multi quests` で全アカウント一括自動完了、daily / full ルーチンにも統合済み。[quest-status](.agents/skills/quest-status/SKILL.md)
- **Hero Shopping**: ターゲットショップのヒーローソウル購入と、ソウルショップ全アイテム・タウンショップ固定スロット（2,4,5,6）の一括購入。ペットポーションは `shop` では買わず daily / full でのみ購入します。タウン購入はゴールドを消費するため残高に注意してください。[hero-shopping](.agents/skills/hero-shopping/SKILL.md)
- **Asgard Shop / Raid**: Realm Traveler ショップのバフ＋ゴールドバフ自動購入（Osh / Maestro 週を自動判定）と、ボス戦の登録最大 5 チーム自動実行＋週次・撃破・ダメージ報酬の自動受取。攻撃系は `--dry-run` / `--yes` の規約に注意してください。`team import-log` は `--boss` 省略時に現在の週を自動判定し、`team set` は Library キャッシュで ID を検証します。[asgard-shop](.agents/skills/asgard-shop/SKILL.md) / [asgard-raid](.agents/skills/asgard-raid/SKILL.md)
- **Seer's Game**: 開始→カード4択×4→終了を Seer's Coin 枯渇まで自動周回（1ゲーム 25 コイン、毎日1回無料 JST 11:00 リセット。`--dry-run` / `--pick` / `--max-games` 対応）。[seers-game](.agents/skills/seers-game/SKILL.md)
- **Fate's Wish**: Wish Coin をすべて spin（10 個ずつ、残りは 1 個ずつ）し、Vault of Fate をすべて Treasure of Fate（Amira's game）で消費。進行中の選択があれば再開し、`continued` が続く限り `blackBox` を選びます（`--dry-run` 対応）。[fates-wish](.agents/skills/fates-wish/SKILL.md)
- **Invasion**（開発中・実験的）: チャプター1 を Titan / Hero イベント自動判定でエンブレム選択・動的検出したストールショップでのフラグメント購入・ボス戦まで自動で1セット実行。Hero は高 power 英雄を優先編成し、ボス戦はゲームエンジン（Dev userscript ブリッジ）で server-valid な `progress` を計算。`--farm` で章完了・ライフ切れ・同じボスへの3連敗・編成不能・最終ボス手前停止/サレンダー後に章を再エントリーして、イベント勝利数クエストの残り勝利数まで周回可能（`--max-wins N` は `--farm` 必須でクエスト進捗を読まずに N 勝追加、省略時はクエスト完了なら残り0で即終了、quest progress を判定できない場合のみ59勝）。`--battle-delay`（既定30秒）でサーバーの速度検知を回避し、`multi invasion` と最終ボス手前の停止/サレンダーにも対応（`--dry-run` / `--chapter-id` / `--stop-before-last` / `--surrender-before-last` / `--max-wins` / `--engine`）。**ボス戦の `--engine hybrid` は通常版 userscript では動作せず、Dev userscript（auth-server + 1.0.40 以降）が必要**です。Dev 版の干渉リスクは [Dev userscript（ToE / Invasion 自動化・Web Gift 自動受取用・開発中）](#dev-userscript) を参照してください。[invasion](.agents/skills/invasion/SKILL.md)
- **Power Tournament**: Hero / Titan を自動判定し、グループ上位 N 名（既定3）と受取可能な報酬を表示・受取（`--dry-run` / `--top N`）。[power-tournament](.agents/skills/power-tournament/SKILL.md)
- **Element Gift**: 未 MAX を power 降順に 1 体ずつ MAX（レベル 30 = 65,150 コイン）まで上げ続ける `gift up` と、低 power ヒーローのギフトを drop してコインを全額回収する `gift reset`。[element-gift](.agents/skills/element-gift/SKILL.md)
- **Web Gift**: 公式コミュニティ API・Solfors・補助アグリゲーターから Web Gift リンクを収集・正規化し、アカウント別の未取得リンク（有効期限・残り時間・報酬内容）を表示する `web-gift sync` / `status` / `result` / `claim` と `multi web-gift`（`--claim` 対応）。`web-gift claim` は保存済みセッションで `registration` RPC を直接呼び、受取直後の1回の `mailGetAll` freebie メール差分から `claimed` / `already` を記録します（実測で即時反映）。userscript は両版で registration/mailGetAll の観測・`/gifts/observe`・結果報告を行い、通常版は pull と提示のみ（自動遷移なし）、DEV 版はオプトインで経路 A の自動受取を行います。auth-server の `/gifts/*` を介して受取結果を記録します。[web-gift](.agents/skills/web-gift/SKILL.md)
- **Hero Skill Up**: 残りのスキルポイント（`userGetInfo` の `refillable` id=2、自然回復上限 20。20 超の報告値もそのまま消費）を未 MAX スキルへ自動配分する `skill status` / `skill up`（ポイント購入は行わず、`heroUpgradeSkill` のみ送信）。実行後は状態を再読し、実測のスキル変化を RPC 成功回数と照合して報告する。`multi skill-up` は全アカウント一括（書き込みは **`--yes` 必須**）で、`--watch` を付けると既定 10 分間隔（`--interval` 分）で継続実行し、解放済みの未 MAX スキルがなくなった時点・`--max-runs` 到達・セッション切れ・キャンセルで終了します。[hero-skill](.agents/skills/hero-skill/SKILL.md)
- **Consumable**: 所持 consumable の在庫確認（`hw-genie inventory`）と、登録済みアイテムの一括全消費（`consumable run`。1000 上限は分割、マトリョーシカ系は残りが無くなるまで自動反復、`--dry-run` 可）。[consumable](.agents/skills/consumable/SKILL.md)
- **Library**: ゲームマスタ（Library ID 名称）を CDN の index URL またはローカル JSON から `data/library.json` へキャッシュし、クエスト報酬・ショップ・インベントリ・スキルアップ等の ID 表示をアイテム名・ヒーロー名・スキル名に解決します（`hw-genie library sync` / `library status`。未取得 ID は ID 表示へフォールバック）。`data/library.json` は git 管理し、必要時に手動同期して差分をコミットします。[library](.agents/skills/library/SKILL.md)
- **Guild Chat**: ギルドチャット、Area of Conquest（AoC）、個人チャット（PM）の履歴を表形式と要約で表示（`--type` / `--count` / `--raw` / `--json`）。[guild-chat](.agents/skills/guild-chat/SKILL.md) / [docs/api/CHAT_API.md](docs/api/CHAT_API.md)
- **Challenge**: 個人チャットのフレンドリーチャレンジ送信・承諾・バトル（送信側・受信側のどちらでも可、`messageId` 自動特定、`multi challenge` 一括実行）。[challenge](.agents/skills/challenge/SKILL.md) / [docs/api/CHAT_API.md](docs/api/CHAT_API.md)
- **Titan Arena (ToE)**（開発中・実験的）: 状態確認は API のみ。Raid 攻略（`--engine hybrid`）・個別戦（`--engine live`）は Dev userscript（auth-server + ToE ブリッジ）が必要で、**通常版 userscript では動作しません**。v302 以降の個別戦/壁はゲームクライアントでの実戦が必要で、API 単独では攻略できません。Dev 版の干渉リスクは [Dev userscript（ToE / Invasion 自動化・Web Gift 自動受取用・開発中）](#dev-userscript) を参照してください。[titan-arena](.agents/skills/titan-arena/SKILL.md) / [docs/api/GUILD_API.md#titan-arena-toe](docs/api/GUILD_API.md#titan-arena-toe)
- **Arena（開発中）**: 順位・チーム確認、上位プレイヤーへの攻撃、`plan` / `auto` / `target-watch`。実機検証の一部が未完了です。[arena](.agents/skills/arena/SKILL.md) / [docs/api/ARENA_API.md](docs/api/ARENA_API.md)
- **Battle Log Corpus（開発中）**: 戦闘リプレイの取り込み・編成別の勝率集計・再シミュレーション（`battle import` / `battle stats` / `battle simulate`）。[arena スキル](.agents/skills/arena/SKILL.md) / [docs/api/ARENA_API.md](docs/api/ARENA_API.md)
- **Multi Account**: 複数アカウントのレイド・ショッピング・デイリー等の各モードを単一プロセス内でモードに応じた並列度で実行（`hw-genie multi <mode>`）。コマンド例は[一括実行（multi）の例](#一括実行multiの例)、対応モードとオプションは[コンテナ内での全アカウント一括実行（並列・逐次）](#コンテナ内での全アカウント一括実行並列逐次)を参照してください。
- **Version / Help / Completion**: `hw-genie --version` でバージョン表示、`hw-genie help [command...]` で各階層のヘルプ、`hw-genie completion bash|zsh` でシェル補完を生成します（`-a/--account` の値と `multi` のアカウント位置は `hw-genie auth --list-names` で動的補完）。
- **DB Sync / DB Check / Run Log**: `hw-genie sync` でローカル Turso レプリカをクラウドと明示的に同期し、`hw-genie db-check` で壊れた config JSON を検出・一覧表示します（壊れがあれば exit 1）。`multi` 実行の結果サマリーと出力全文は DB の `run_logs` に保存され、`hw-genie log ls` / `log show <id>` で閲覧できます（保持日数は `HW_LOG_KEEP_DAYS`、既定 7 日）。[db-inspect](.agents/skills/db-inspect/SKILL.md)
- **Auth & Session Sync**: `curl` コマンドを利用したセッション情報の管理・更新と、ユーザースクリプトによる自動同期。[hero-wars-auth](.agents/skills/hero-wars-auth/SKILL.md)

## クイックスタート

### 必要なもの

- Python 3.15 系（3.15.x、3.16 未満）が必要です。Python 3.15.3 を推奨しています（`make verify` 内の version sync / CLI drift 検証と CLI リファレンスの生成・検証では 3.15.3 が必須で、ruff / mypy / pytest は 3.15 系の `.venv` で実行します）。
- git と [uv](https://github.com/astral-sh/uv)（クイックスタートで必須。git でリポジトリを取得し、uv で依存導入・`uv run` 実行）
- 自動キャプチャを使う場合: 認証サーバー（Docker / Podman 推奨。ホスト直接起動も可）と Tampermonkey / Violentmonkey 等のユーザースクリプト対応ブラウザ拡張（手動 curl 認証のみなら不要）
- Userscript を開発ビルドする場合: [Bun](https://bun.sh/)（リリース版を使う場合は不要）

DB の状態確認には [turso CLI](https://docs.turso.tech/reference/turso-cli) が便利です（`turso auth login` 後、`turso db shell hw-genie-db "SELECT ..."` でクラウド上の最新データを直接参照できます）。

### 1. リポジトリを取得して依存関係をインストール

```bash
git clone https://github.com/JoichiroAkimoto/HW-Genie.git
cd HW-Genie
uv sync --locked
```

- Turso を使う場合（リモート URL 形式の `DATABASE_URL` + `TURSO_REMOTE_ONLY=true`、ローカル `DATABASE_URL` + `TURSO_SYNC_URL` + `TURSO_REMOTE_ONLY=true`、またはローカル `DATABASE_URL` + `TURSO_SYNC_URL` の opt-in レプリカ構成）や、環境変数を `.env` で設定したい場合は `cp .env.example .env` で作成します（`.env` は git 管理外）。plain local SQLite だけなら `.env` なしでも動きます。ホスト実行時は `.env` がシェル環境変数より優先されますが、Docker Compose の `${VAR}` 補間では逆にシェル環境変数が `.env` より優先されるため、Compose 利用時は同じキーをシェルに残さないでください（または `.env` と一致させてください）。Docker Compose で `.env` の値がコンテナへ渡るのは、`docker-compose.yml` の `environment` で `${VAR}` 補間している変数のみです（`HW_GENIE_AUTH_PORT: 8765` のような固定値は `docker-compose.yml` の編集が必要）。`HWGENIE_TZ` 等を追加する場合は `HWGENIE_TZ: ${HWGENIE_TZ:-}` のように補間で追加するか、ホスト直接実行時に `.env` を使ってください。
- `data/` はリポジトリに含まれるので事前作成は不要です。DB・ログ・セッション等のランタイムデータは未追跡（git 管理外）ですが、Library キャッシュの `data/library.json` は git 追跡され checkout に含まれます（更新は手動同期＋差分コミット運用。[Library マスタを同期](#4-library-マスタを同期推奨)）。
- 既存の `.venv` が古い Python のままの場合は、一度 `.venv` を削除してから `uv sync --locked` を実行してください（`.github/scripts` のテストも含めた同期は[検証](#検証)を参照）。`.python-version`（3.15）は Nix の `python315` と揃えるため minor 固定です。CLI リファレンスの生成・検証は CI と同じ Python 3.15.3 で行います。ローカルで再生成する場合は `uv run --isolated --python 3.15.3 --locked python .github/scripts/generate_cli_reference.py` を実行してください（メインの `.venv` は置き換えません）。生成・検証には Python 3.15.3 が必須で、3.15.3 以外の Python で実行すると exit 2 で失敗します。
- 手動の curl 認証だけを使う場合は、手順2・3（認証サーバーと Userscript）をスキップし、必要なら手順4の Library 同期を行ってから[認証方法](#認証方法)へ進んでください。

### 2. 認証サーバーを起動

常駐利用には Docker / Podman を推奨します。

```bash
# Docker / Podman（推奨）
docker compose up -d auth-server
curl -sS http://127.0.0.1:8765/health   # {"status":"ok"}（起動直後は数秒待ってから）

# またはホストで直接起動（フォアグラウンドで常駐するため、手順3以降は別ターミナルで実行）
uv run hw-genie auth-server
```

- Podman 環境で `docker` コマンドがない場合は `docker compose` を `podman compose` に読み替えてください（Podman Compose プロバイダーが必要です）。
- ポート変更（ホスト直接起動）: 既定は 8765 です。`--port`（例: `uv run hw-genie auth-server --port 9000`）または `.env` の `HW_GENIE_AUTH_PORT` で変更できます（`.env` に値がある場合はシェル環境変数より `.env` が優先されるため、`.env` を編集するか `--port` を指定します）。認証サーバーを使う ToE / Invasion コマンド（`toe attack` / `toe run` / `multi toe` / `invasion` / `multi invasion`）は `--auth-server-url http://127.0.0.1:<port>` を指定してください。
- ポート変更時の連携: 自動キャプチャ（および ToE / Invasion ブリッジ）を使う場合は、`src/userscripts/index.ts` の `AUTH_SERVER_URL` を変更し、Bun で Userscript を再ビルド・再インストールしてください（Docker Compose でも同様）。Docker Compose は 8765 固定のため、変更する場合は `docker-compose.yml` の `ports` / `HW_GENIE_AUTH_PORT` を変更して `docker compose up -d --force-recreate auth-server` を実行します。ホスト直接実行時のバインド先は `HW_GENIE_AUTH_HOST`（既定 `127.0.0.1`）です。
- 管理画面: ホスト直接起動時は `http://127.0.0.1:<port>/ui`（既定ポートなら `http://127.0.0.1:8765/ui`）で、アカウント一覧・実行履歴を閲覧できます（読み取り専用）。Docker 公開ポート経由はポート値に関係なく 403 になるため、ホスト直接起動時に利用してください。

### 3. Userscript をインストールして認証情報をキャプチャ

1. ブラウザに Tampermonkey / Violentmonkey などを導入します。
2. [hw-genie-auth-capture.user.js（最新リリース）](https://github.com/JoichiroAkimoto/HW-Genie/releases/latest/download/hw-genie-auth-capture.user.js) を開いてインストールします。
3. auth-server を起動した状態で Hero Wars を開きます。userscript が認証情報を自動でキャプチャし、`http://localhost:8765` へ送信します。
4. 取得できたか確認します。

```bash
uv run hw-genie auth --list
```

- 認証が反映されない場合は、ログイン済みの Hero Wars タブを再読み込みしてください。userscript がダウンロードされた場合は、Tampermonkey / Violentmonkey のダッシュボードへドラッグ＆ドロップするか、ユーティリティ等からファイルを読み込んでインストールします。
- 手動で登録する場合は `uv run hw-genie auth --curl '...'` を使います（[認証方法](#認証方法)）。
- Userscript の開発ビルドには Bun が必要です（[開発環境](#開発環境) 参照）。`cd src/userscripts && bun install && bash build.sh`、ToE / Invasion 自動化と Web Gift 自動受取をオプトインする Dev 版は `bash build.sh --dev` で生成した `dist/hw-genie-auth-capture-dev.user.js` を使います（Invasion の `--engine hybrid` 実戦には `configGetter` 対応の 1.0.40 以降が必要です）。詳細は [src/userscripts/README.md](src/userscripts/README.md) を参照してください。通常利用はリリース版を使ってください。

<a id="dev-userscript"></a>

#### Dev userscript（ToE / Invasion 自動化・Web Gift 自動受取用・開発中）

ToE の実戦（`--engine hybrid` / `--engine live`）と Invasion のボス戦自動化（`--engine hybrid`）、および Web Gift の経路 A 自動受取は、**通常版 userscript では動作しません**（通常版は Web Gift の pull とパネル提示、手動で開く操作のみ）。これらを使う場合のみ、通常版とは別に配布される **Dev 版 userscript**（`hw-genie-auth-capture-dev.user.js`、`@version ...-dev`）をインストールしてください。通常版と Dev 版は名前空間が分かれており並行インストールできます。DEV 版でも Web Gift 自動受取は `localStorage.setItem("hw-genie-gift-auto-claim", "1")` での明示オプトインが必要です。

| ビルド | 用途 | ToE / Invasion ブリッジ | Web Gift 経路 A 自動受取 |
|---|---|---|---|
| 通常版（`hw-genie-auth-capture.user.js`） | 認証キャプチャ・時刻リロード・Web Gift pull/提示（手動で開くのみ） | 実行しない（`TOE_VARIANT` は NORMAL） | 無効（`GIFT_VARIANT` は NORMAL） |
| Dev 版（`hw-genie-auth-capture-dev.user.js`） | ToE / Invasion 自動化と Web Gift 自動受取の開発・検証用 | 実行する（`TOE_VARIANT` は DEV・開発中） | 有効（`GIFT_VARIANT` は DEV。`hw-genie-gift-auto-claim=1` オプトイン時のみ実行） |

- ビルド時番兵は `TOE_VARIANT`（`__TOE_VARIANT_NORMAL__` / `__TOE_VARIANT_DEV__`）と `GIFT_VARIANT`（`__GIFT_VARIANT_NORMAL__` / `__GIFT_VARIANT_DEV__`）の 2 系統で、`TOE_ENABLED` / `GIFT_AUTO_CLAIM_ENABLED` はそれぞれの派生フラグです。`build.sh` が通常版に DEV 番兵が混入していないことと、DEV 版で両方が書き換わることを検証します。
- コンソールログは通常版が `[HW-Genie]` / `[HW-Genie/ToE]` / `[HW-Genie/Gift]`、DEV 版が `[HW-Genie/ToE Dev]` / `[HW-Genie/Gift Dev]` に分離されます。

> **注意（開発中・干渉リスク）**: ToE / Invasion の自動化と Dev 版 userscript は**開発中・実験的**です。ゲーム更新等により予告なく動作しなくなる可能性があります。また Dev 版はゲームエンジン計算用のフック（`Object.prototype` へのトラップ設置や `/toe/*` polling 等）を有効化するため、**HW Goodwin / HWH など他のユーザースクリプトと干渉し、それらの機能を壊すリスクがあります**。Dev 版は ToE / Invasion や Web Gift 自動受取を使うときだけ有効化し、使い終わったら無効化して通常版に戻してください。

- Dev 版は [Releases](https://github.com/JoichiroAkimoto/HW-Genie/releases) の Pre-release から入手できます（ビルド方法は [src/userscripts/README.md](src/userscripts/README.md)）。
- Invasion の `--engine hybrid` には `configGetter` 対応の Dev 版 1.0.40 以降が必要です。Invasion は `--engine playwright` も選択できますが、別途 Playwright 環境が必要です。
- `--dry-run` や状態取得など API のみで完結する操作は通常版でも動作します。

### 4. Library マスタを同期（推奨）

アイテム名・ヒーロー名・スキル名を CLI 表示に出すため、ゲームマスタの名称キャッシュを作成します。ゲームページのブラウザ DevTools で `window.NXFlashVars.index_url` を確認し、`lib_index` と `locales_index` の URL を指定して同期します（キャッシュは `data/library.json` として git 管理し、Turso には同期しません。定期自動更新は行わず、必要時に手動で同期して差分をコミットしてください）。

```bash
uv run hw-genie library sync \
  --lib-index-url '<NXFlashVars.index_url.lib_index>' \
  --locales-index-url '<NXFlashVars.index_url.locales_index>' \
  --locale en
uv run hw-genie library status
```

- Docker Compose の場合は `docker compose run --rm cli hw-genie library sync ...` で同じ操作ができ、`./data` にキャッシュが保存されます。
- ゲーム更新で index hash が変わった場合は新しい URL で再実行してください。未同期でも ID 表示で動作します。
- 取得元は `data/library.json` に保存されるため、URL が有効な間は `uv run hw-genie library sync` だけで再同期できます。`data/library.json` は 1 行の minified JSON なので、整形して差分を確認してからコミットしてください（例: `diff -u <(git show HEAD:data/library.json | python3 -m json.tool) <(python3 -m json.tool data/library.json)`）。

### 5. 動作確認と最初の実行

```bash
uv run hw-genie --help
uv run hw-genie --version
uv run hw-genie auth --list --fresh   # 最新ステータスを取得して表示
uv run hw-genie multi quests --dry-run  # 実ゲーム操作なし（計画のみ。初回は既定設定を DB に初期化）
```

実際にルーチンを実行する場合は `uv run hw-genie multi daily`（全アカウント）や `uv run hw-genie multi daily Alice --parallel 2`（アカウント指定）を使います。コマンド例は[一括実行（multi）の例](#一括実行multiの例)を参照してください。

### 一括実行（multi）の例

```bash
# 全アカウント / アカウント指定
uv run hw-genie multi daily --parallel 4
uv run hw-genie multi daily Alice --parallel 2
uv run hw-genie multi full Alice --iterations 5

# --yes 不要の実操作（Invasion は確認なしで実行）
uv run hw-genie multi invasion --farm --max-wins 59

# dry-run（実ゲーム操作なし。multi は終了時に run_logs を書き込みます）
uv run hw-genie multi quests --dry-run  # 初回は既定設定を DB に初期化
uv run hw-genie multi asgard-raid --dry-run
uv run hw-genie multi seers-game --dry-run
uv run hw-genie multi invasion --dry-run
uv run hw-genie multi power-tournament --dry-run
uv run hw-genie multi consumable --dry-run
uv run hw-genie multi fates-wish --dry-run
uv run hw-genie multi skill-up --dry-run
uv run hw-genie multi challenge --dry-run
uv run hw-genie multi gift-up --dry-run
uv run hw-genie multi gift-reset --dry-run
uv run hw-genie multi arena-watch --once --dry-run  # 要: 各アカウントの保存済みスナップショットとチームプリセット（--team 省略時は既定または唯一のプリセット）

# 実操作に --yes が必要なモード（アカウント省略時は全アカウント対象）
# asgard-raid / gift-up / gift-reset / skill-up / challenge（arena-watch は --execute 時のみ）
uv run hw-genie multi gift-up --yes --parallel 2
uv run hw-genie multi gift-reset --yes --max-power 100000
uv run hw-genie multi asgard-raid --yes
uv run hw-genie multi skill-up --yes
uv run hw-genie multi skill-up --yes --watch  # 既定 10 分間隔で継続（--interval MINUTES / --max-runs N）
uv run hw-genie multi challenge --yes

# --dry-run 非対応（実行すると実操作になる）: daily / full / asgard-shop / toe / battle
# 書き込みを伴うモードは、--dry-run に対応していれば先に付けて確認してください。
```

### 開発中・検証中の機能（Arena / Battle / ToE / Invasion）

Arena・戦闘ログコーパス・Titan Arena（ToE）・Invasion は実装済みですが、ゲーム側の仕様・実機 DOM・戦闘計算の検証が一部未完了のため**開発中**です。特に ToE / Invasion の実戦は Dev userscript が必要で、通常版 userscript では動作しません。Dev 版の干渉リスクは [Dev userscript（ToE / Invasion 自動化・Web Gift 自動受取用・開発中）](#dev-userscript) を参照してください。以下は代表的なコマンド例で、最新の制約・オプションは各スキルと API ドキュメントを参照してください。

<details>
<summary>Arena（確認・チーム・攻撃 / auto / target-watch）</summary>

```bash
uv run hw-genie arena status -a Alice
uv run hw-genie arena top -a Alice --limit 20
uv run hw-genie arena team set auto -a Alice --from-saved --default
uv run hw-genie arena attack -a Alice --rank 10 --team auto --dry-run
# 実行前に --dry-run を外すと実攻撃（順位・チームを確認してから）
uv run hw-genie arena attack -a Alice --rank 10 --team auto
uv run hw-genie arena auto -a Alice --min-samples 3 --min-win-rate 1.0 --dry-run
uv run hw-genie arena target-watch -a Alice --target-heroes 46 62 71 35 70 --min-gap 15 --once  # 既定は60秒間隔で継続監視（--onceで1回、--max-polls Nで上限）
```

- `arena attack` は既定で実攻撃（予行は `--dry-run`）です。`arena auto` / `arena target-watch` / `multi arena-watch` は既定 dry-run で、`--execute` を付けるまで攻撃しません。攻撃対象は「自分より上位」「最新の `arenaFindEnemies` 候補に存在」「`arenaCheckTargetRange=true`」を満たす必要があります（`--from-snapshot` は保存候補を使う実験的例外で、`arena attack --from-snapshot --force` と、内部的に forced で `--min-gap` も無視する `arena target-watch --from-snapshot` は範囲チェックを回避します。`--force` は `arena attack` で `--from-snapshot` 併用時のみ有効で、自分より上位の制約は維持されます）。
- 編成ルール・候補取得・`multi arena-watch --execute` の `--yes` 等の詳細: [arena スキル](.agents/skills/arena/SKILL.md) / [docs/api/ARENA_API.md](docs/api/ARENA_API.md)

</details>

<a id="戦闘ログコーパスbattle"></a>

<details>
<summary>戦闘ログコーパス（battle）</summary>

```bash
uv run hw-genie battle import -a Alice --type arena --limit 20
uv run hw-genie battle stats -a Alice --min-samples 2
uv run hw-genie battle simulate -a Alice --type arena --limit 5 --dry-run
uv run hw-genie battle watch -a Alice --once
uv run hw-genie battle prune --days 90  # 既定 dry-run。実削除は --execute（コーパス全体対象）
```

- 戦闘リプレイの保存、編成単位の勝率集計、ヘッドレス Chromium での再シミュレーション用です。`battle simulate` の前に `uv sync --all-packages --extra playwright` と `uv run playwright install chromium` が必要です。battle type の別名は `toe` → `titan_arena`、`ga` → `grand` で、`--type` は `arena` / `grand` / `titan_arena` / `toe`、`--types` / `--battle-types` は `arena` / `grand`（`ga` 可）のみを受け付けます（`titan_arena` / `toe` は拒否）。
- 詳細: [arena スキル](.agents/skills/arena/SKILL.md) / [docs/api/ARENA_API.md](docs/api/ARENA_API.md) / [docs/db/schema.md](docs/db/schema.md)

</details>

<details>
<summary>Titan Arena（ToE）</summary>

```bash
uv run hw-genie toe status -a Alice
uv run hw-genie toe attack -a Alice --dry-run
uv run hw-genie toe run -a Alice --engine hybrid  # 要 Dev userscript（auth-server + ToE ブリッジ）
uv run hw-genie toe run -a Alice --engine live    # 要 Dev userscript・前面のゲームタブ
```

- v302 以降の個別戦・壁はゲームクライアントでの実戦（`--engine live`）が必要で、API 単独では攻略できません。`multi toe` は `--dry-run` 非対応です。
- `--engine hybrid` / `--engine live` は Dev userscript が必要で、通常版では動作しません。Dev 版は HW Goodwin / HWH など他スクリプトと干渉するリスクがあるため、ToE 実行時のみ有効化してください。
- 詳細: [titan-arena スキル](.agents/skills/titan-arena/SKILL.md) / [docs/api/GUILD_API.md#titan-arena-toe](docs/api/GUILD_API.md#titan-arena-toe)

</details>

<details>
<summary>Invasion（開発中・実験的）</summary>

```bash
uv run hw-genie invasion -a Alice --dry-run
uv run hw-genie invasion -a Alice --farm
uv run hw-genie multi invasion --dry-run
```

- ボス戦の `--engine hybrid` は Dev userscript（1.0.40 以降）+ auth-server が必要で、通常版 userscript では動作しません。Dev 版は HW Goodwin / HWH など他スクリプトと干渉するリスクがあるため、Invasion 実行時のみ有効化してください。
- 詳細: [invasion スキル](.agents/skills/invasion/SKILL.md) / [docs/api/INVASION_API.md](docs/api/INVASION_API.md)

</details>

### Challenge（フレンドリーチャレンジ）

個人チャットのフレンドリーチャレンジ（`chatSendChallenge` / `chatAcceptChallenge`）を自動化します。送信するのは**対象（防御側）チーム**で、既定では保存チームの先頭 1 体を使います。バトルは保存チーム全員で実行します。

```bash
uv run hw-genie challenge config -a Alice --user-id 11111111 --type titan
uv run hw-genie challenge send -a Alice
uv run hw-genie challenge accept -a Bob --user-id 22222222
uv run hw-genie challenge battle -a Alice --user-id 11111111
uv run hw-genie challenge battle -a Alice --accept-account Bob
uv run hw-genie challenge battle -a Alice --dry-run
uv run hw-genie multi challenge --yes
```

- 対象は `--user-id` > `challenge_defaults.user_id` > エラー、type は `--type` > `challenge_defaults.type` > `titan` の順で解決します。`messageId` は personal スレッドの `challenge` メッセージ `id` から自動特定します。チャレンジは**受信者・送信者のどちらもバトルできます**（送信反映まで数秒かかる場合は `battle` が `--wait` 既定10秒までポーリングします）。`multi challenge` は各アカウントから実メッセージを送るため `--yes` 必須です。詳細: [challenge スキル](.agents/skills/challenge/SKILL.md) / [docs/api/CHAT_API.md](docs/api/CHAT_API.md)

### Web Gift リンク（web-gift）

Hero Wars の Web Gift リンクを公式コミュニティ API・Solfors・補助アグリゲーター（levvvel / hw-simulator）から収集して DB にカタログ化し、有効期限内で未取得のリンクを表示・配布します。

```bash
uv run hw-genie web-gift sync --dry-run       # 取得・マージのみ（DB 書き込みなし）
uv run hw-genie web-gift sync                 # カタログ同期 + retention
uv run hw-genie web-gift status -a Alice      # 同期後に未取得リンクを表示
uv run hw-genie web-gift status -a Alice --raw
uv run hw-genie web-gift claim -a Alice --dry-run  # 受取計画のみ（RPC・書き込みなし）
uv run hw-genie web-gift claim -a Alice       # 同期後に保存済みセッションで直接 RPC 受取
uv run hw-genie web-gift result -a Alice      # 受取結果の一覧
uv run hw-genie multi web-gift --dry-run
uv run hw-genie multi web-gift
uv run hw-genie multi web-gift --claim --dry-run
uv run hw-genie multi web-gift --claim
```

- マージキーは `(platform, gift_id)`。公式 API の URL（`nx_source` 保持）・作成日時・期限を優先し、Solfors の報酬内容を補完します。`status != normal` のアフィリエイト行は除外し、Facebook 版はカタログに記録するだけで Web タブには配布しません。
- `web-gift claim` は実実行時に保存済みセッションを確認し（保存済みヘッダー dict が存在し `x-auth-*` キーが1つ以上あれば ready、ない場合や `x-auth-*` キーが1つもない場合は `Session not found`）、カタログ同期後に `get_pending_gifts` が返す有効期限内・未受取の Web リンクを1件ずつ、そのセッションの `x-auth-*` ヘッダーで `registration{giftId}` に直接 POST します。ブラウザのタブやリロードは不要で、`registration` 自体はセッションを無効化・ローテーションしません（保存済みヘッダーは引き続き利用可能ですが、自然失効は `HWAuthError` として表面化します）。受取前に `mailGetAll` の freebie メール（`type=freebie` または `senderId=-306`）のキーと件数の多重集合（`Counter` 差分）を取得し、`registration` 成功直後の `mailGetAll` と比較して（id なしの重複メールも検出し）、新しい freebie メールが増えていれば `claimed`、増えていなければ `already` を `web_gift_claim` に記録します。判定は受取直後の1回の `mailGetAll` 差分で行います（実測で即時反映）。`registration` エラー（例外・失敗応答・SUCCESS 応答内の detail error を含む）や受取後の `mailGetAll` 失敗（例外・失敗応答・SUCCESS 応答内の detail error（`detail.error` または `detail.result.error`）を含む）は、そのリンクを `error`（attempts 加算）として記録して他のリンクへ継続し、baseline を無効化します。baseline が無効化された後は次のリンクの `registration` 前に baseline を再取得し、その再取得に失敗した場合はアカウント単位のエラーとして終了して残りの未試行リンクは記録しません。`mailGetAll` の初回取得に失敗した場合もアカウント単位のエラーとして終了し、リンクを登録しません。受取履歴の `record_claim` に失敗した場合はそのリンクを結果に残してアカウントエラーとし、残りのリンクを処理せず終了します。単体 `web-gift claim` はアカウントエラー時も処理済みの項目を表で表示してからエラーを1回だけ表示し exit 1 します。`--raw` のアカウント単位エラー（`result.error`）はエラー行のみを stderr に出力して JSON を出さず exit 1、項目単位エラー（`result.failed > 0`）は JSON を stdout に出力した後にエラー行を stderr に出力して exit 1 します。`multi web-gift --claim` のサマリーはアカウントエラー時も処理済みの claimed / already 件数と項目エラー・アカウントエラーを表示します。`--dry-run` は保存済みカタログを読み、`planned` の一覧だけを表示して同期・RPC・DB 書き込みを行わず、セッション不要です（`multi web-gift --claim --dry-run` のサマリーはアカウント別の planned な gift_id 一覧を表示します）。`multi web-gift --claim` は全対象アカウントへ同様に実行します（`--dry-run` は同期・セッション不要、実実行は保存済みセッションが必要で、カタログ同期は ready なアカウントがあるとき 1 回だけ行います）。無料ギフトの受取のみのため `--yes` は不要です（`multi power-tournament` の報酬受取と同様の例外）。
- `web-gift claim` / `multi web-gift --claim` の exit 条件: 項目エラー（`registration` / `mailGetAll` 失敗）、baseline エラー、`record_claim` 失敗、セッションなし、認証切れ（`HWAuthError`）は exit 1 です。全項目が `claimed` / `already`（dry-run は `planned`）なら exit 0 です。同期ソースの失敗（全ソース失敗を含む）は警告のみで claim を継続し、exit は claim 結果で決まります。単体 `web-gift claim` の `--raw` / `--json` では同期警告を stderr に出力します（`multi web-gift` には `--raw` / `--json` はありません）。
- 同期ソースの登録ルール: 公式コミュニティ API の投稿は URL に `nx_source` マーカーがある gift のみ候補にし、bare な `?gift_id=...` はスキップします。補助ソース（levvvel / hw-simulator）の bare URL は `nx_source` 付きの公式 URL へ正規化します（既存クエリパラメータは保持します。単一の非空 `nx_source` のみを持つ URL は変更しません。空・空白のみの `nx_source` や重複マーカーは既定値または既存の非空マーカーに整理し、Facebook URL では `payload` 内の空・空白 `nx_source` を既定値へ置換し、`payload` に非空マーカーがあればトップレベルの重複マーカーを除去します。正規化後に URL 長上限（1024 文字）を超える場合は追加クエリを省略した最短の正規 URL にフォールバックします）。
- `web-gift sync` は全ソース失敗時に exit 1、`web-gift status` / `multi web-gift` はソース失敗（全ソース失敗を含む）を警告のみとして保存済みカタログを表示し exit 0 です。同期中の期限切れ削除・保護対象 gift の更新・retention prune・保護対象 gift 判定用の同期中 `load_catalog` 失敗などの補助的な処理は best-effort で、失敗しても警告のみで継続し exit 0 です。一方、カタログの `upsert_catalog` 失敗・同期全体が例外終了する場合・アカウント解決失敗・status 表示時のカタログ読み出し失敗（`get_pending_gifts` 等）は exit 1 です。
- 期限は、まず各ソースの明示期限（公式本文の「until/till/... <date> <time> UTC」、`created_at` がある投稿/ソースの「works N hours」、Solfors の `expires_at`/`expires`、補助ソースの `data-gift-expires-at` や日時指定）をソース優先度順で採用します。`created_at` が無い投稿/ソースの「works N hours」は `now` 基準の派生期限（明示扱いにしない）で、補助ソース等の明示期限があればそちらを優先します。明示期限が無い場合は `created_at + 48h`、`created_at` も無ければ観測時刻 + 24h を派生期限とし、同期で既存の未来の派生期限は延長しません。期限切れリンクは提示せず、`web_gift` 行は同期時の期限切れ・retention で物理削除します（`web_gift_claim` は受取履歴として保持し、gift 行削除時に自動削除しません）。`/gifts/result` は `expired` を受け付けません。古い行は `HW_GIFT_KEEP_DAYS`（既定 7、0 で経過日数による削除を無効化）で削除します（期限切れ行は常に即時削除）。
- auth-server の `GET /gifts/latest?account=<alias>` / `POST /gifts/result` / `POST /gifts/observe` を userscript が利用します。`/gifts/observe` は既存カタログ行を `nx_source` 無し URL でも更新しますが、未知の gift は URL（Facebook は `payload` 内）に `nx_source` マーカーがある場合のみ新規登録され、無い場合は 400 になります。通常版・DEV 版のどちらも registration/mailGetAll の観測、`/gifts/observe`、受取結果の報告を行います。通常版は pull とパネル提示のみ（自動遷移なし、パネルは gift_id・残り時間・報酬を1行表示し期限と全文はホバー表示、`×` でタブセッション中非表示にできます）、DEV 版は `localStorage.setItem("hw-genie-gift-auto-claim", "1")` でオプトインした場合に限り、表示中タブで経路 A（gift URL への遷移）を 1 tick 1 件ずつ実行します。共有リロード制限・`hw-genie-gift-auto-claim-paused`・visibilityState で抑制されます。現在の Web タブ（`www.hero-wars.com`）の URL に `gift_id` が付いている場合や `registration` の `args.giftId` を観測した場合は、active claim を採用/更新して `/gifts/observe` に通知し（現在の URL が `www.hero-wars.com` かつ同じ `gift_id` のときのみその href、それ以外は公式 URL。Facebook URL / `payload` はカタログ側の識別用で userscript は facebook 上では実行されません。同じページロード中は、成功または恒久 4xx は gift ごとに 1 回（恒久 4xx 後は同一ページで再観測しない）、一時的な失敗（408/429/5xx・ネットワーク）は再試行します。観測は best-effort で、恒久 4xx は無視して結果報告や pending キューをブロックしません）、`registration` / `mailGetAll` の観測から受取結果（`claimed` / `already` / `error`）を報告します。userscript は `expired` を送信しません。
- **定期実行**: `web-gift sync` は冪等なので 30〜60 分間隔での実行を推奨します（Solfors は20〜30分で反映）。スケジューラ（cron / systemd timer / CI scheduled workflow / automation など）は実行環境に合わせて選び、`uv run hw-genie web-gift sync` を定期実行してください（コンテナ環境ではコンテナ経由）。実行にはリポジトリの `.env` と DB への書き込み権限が必要です。詳細は [web-gift スキル](.agents/skills/web-gift/SKILL.md) を参照してください。

### その他のセットアップ（Nix / direnv）

[direnv](https://direnv.net/) を使用すると、ディレクトリに移動するだけで `.env` の読み込み、Nix flake（`has nix` の場合）と `.venv` の有効化が自動で行われます。

```bash
cp copy.envrc .envrc
direnv allow
uv sync --locked
```

- Nix がインストール済みの環境では、flake が Python 3.15 や uv、turso-cli 等のツールを Nix 経由で自動的に提供します。Nix 未インストールの場合は [Nix](https://nixos.org/) を導入してください（例: `curl --proto '=https' --tlsv1.2 -sSf -L https://install.determinate.systems/nix | sh -s -- install`）。

- 有効化後は `uv run` を付けずに直接 `hw-genie` や `pytest`、`ruff` を実行でき、`uv run --locked` での実行も可能です。`.venv` 作成前に direnv が評価された場合は `direnv reload` またはシェル再起動後に有効になります。
- 初回実行前と依存関係（`pyproject.toml` / `uv.lock`）の更新後は、事前に `uv sync`（Nix 環境では `uv sync --locked`）を一度実行してください。`.github/scripts` のテストも含めた開発環境の同期は[検証](#検証)を参照してください。既存の `.envrc` を手動で作成している場合は、`copy.envrc` の最新版（`.env` の `dotenv` 読み込みを含む）を `.envrc` に反映してください。含まれていないと `TURSO_*` 等が未設定となります。

### worktree での開発

`git worktree` の作業ツリーには `.env` / `.envrc` / `.venv` / `data/` 内の未追跡・gitignore 対象（DB・ログ・セッション等のランタイムデータ）がありません。一方で `data/library.json` は git 追跡されているため、worktree の checkout にも含まれます（更新は手動同期＋差分コミット運用）。そのため Nix / direnv 環境の `uv` や `hw-genie` はそのままでは使えません。worktree のルートで次を実行すると、main worktree の設定を引き継ぎつつ worktree 専用の `.venv` を準備します。

```bash
./scripts/setup_worktree.sh
```

- スクリプトは main worktree の `.env` に symlink を張ります（`--copy-env` でコピー）。既存の `.env` / `.envrc` は変更しません。
- `.envrc` は main worktree のもの、無ければ `copy.envrc` からコピーし、`direnv` があれば `direnv allow .` を実行します。
- `direnv` / `uv` / `nix` の利用可能な経路で `uv sync --locked --group ci` を実行し、`hw_genie` がこの worktree のソースを import することを確認します。`--no-sync` で依存同期と import 元確認を省略できます。
- 実行後はシェルを開き直すか `direnv reload` して `.venv` を有効化し、`make doctor` と `uv run hw-genie --version` などで確認してください。
- **main worktree の `.venv` や `data/` を共有しないでください**。`.venv` を共有すると editable install が main のソースを実行し、`data/` を共有すると WAL・ロック・スキーマ差で壊れる恐れがあります。worktree のローカル DB は初回の `sync` と任意のコマンド 1 回で初期化されます（[db-inspect](.agents/skills/db-inspect/SKILL.md)）。
- `.env` は main と共有されるため、worktree から書き込むと main に反映されます。`.env` に書かれたキーはシェル環境変数より優先されます。独立した設定が必要なら `--copy-env` を使ってください。不要になった worktree では `unlink .env`（コピーの場合は `ls -la .env` で実体を確認してから削除）で解除し、`rm` で main の `.env` を誤削除しないよう注意してください。
- main / worktree の並行実行・アカウント単位の制約は [AGENTS.md](AGENTS.md)（複数アカウント・複数タスク）を参照してください。

### Docker での実行 (推奨)

環境構築なしでコンテナを使用して認証サーバーや一括実行を起動できます。以下の `docker` コマンドは、`docker` コマンドがない Podman 環境では `docker` を `podman` に読み替えてください（例: `docker compose` → `podman compose`、`docker run` → `podman run`。Podman Compose プロバイダーが必要です）。

> **イメージの取得**: Docker イメージは GitHub Actions でビルドされ GHCR（`ghcr.io/joichiroakimoto/hw-genie`）に公開されています（main → `latest`、バージョンタグ → `vX.Y.Z`）。ローカルに無い場合は自動 pull され、ローカルビルドは原則不要です（pull 失敗時のみフォールバックでローカルビルド。フォールバック後は `docker compose pull` を実行するまで最新化されません）。初回公開時は GHCR パッケージの可視性を public に変更してください（private のままだと匿名 pull が失敗します。一度 public にすれば、以後の push も public のままです）。最新イメージへ更新するには、常時起動する認証サーバーは `docker compose pull && docker compose up -d auth-server` を実行します。`cli` は `auth-server` と同じイメージを共有しているため、この pull で更新されたイメージが次回の `docker compose run --rm cli ...` からも使われます（`docker compose --profile bulk pull` でも取得できますが、profile は取得対象のサービスを決めるだけで、同じイメージを使う `auth-server` も pull されます。また `--profile bulk` を付けて `up -d` すると `cli` も起動しますが、既定 command は `hw-genie --help` のため即終了します）。

> **コンテナ実行時の権限**: コンテナは起動時に bind mount 先（`./data`）の所有者へ UID/GID を自動調整するため、Docker / Podman（rootless・rootful）で `userns_mode` や `--user` の追加設定は不要です。`data/` は `data/.gitignore` ごとリポジトリに含まれるため、clone 直後からそのまま使えます（削除した場合は `mkdir -p data`、root 所有になっている場合は `chown -R "$(id -u):$(id -g)" data`）。

```bash
# 1. 認証サーバーの起動（イメージは初回に自動取得される）
docker compose up -d auth-server

# 2. ログの確認
docker compose logs -f
```

> **Security Note**: 認証サーバーは認証なしでセッション更新・設定書き込み（`/auto-buy/targets`）を受け付けるため、Docker 公開ポートはホストのループバック（`127.0.0.1:8765`）に限定されています（コンテナ内は `0.0.0.0` バインドですが、外部からは到達しません）。ホスト直接実行でも既定は `127.0.0.1` バインドです。データベース (`hw_genie.db`) は `./data` ディレクトリに保存・永続化されます。
>
> **コンテナ内のデバッグ**:
> - イメージは Chainguard の最小 Python イメージ（distroless 相当）ベースのためコンテナ内にシェルがありません（`docker compose exec auth-server sh` 等の対話シェルは不可）。ログは `docker compose logs -f` で確認できます。
> - DB やソースファイルはホスト側の bind mount（`./data`・`./src/python/hw_genie`）、実行中コンテナの環境変数は `docker inspect` / `podman inspect` で確認できます。環境変数には `TURSO_AUTH_TOKEN` 等の秘匿値が含まれるため、出力を共有・スクリーンショットしないでください。
> - コンテナ内の Python から確認する場合は `docker compose exec auth-server /usr/bin/python3 /opt/launcher/entrypoint.py /usr/bin/python3 -c "..."` を使います（`exec` は ENTRYPOINT を通らないため、entrypoint を明示的に経由して UID を調整します）。rootless Podman では crun の `write to /proc/self/oom_score_adj` 権限エラーで `exec` が失敗する場合があり、その場合は `docker compose run --rm --no-deps auth-server /usr/bin/python3 -c "..."` で一時コンテナを起動します（実行中の auth-server と同じ DB レプリカを開くため、書き込み確認は読み取り専用にするか auth-server を停止してから行ってください）。
> - `docker run` で直接起動する場合は、ホストポートを公開する前にコンテナ内のバインドを `0.0.0.0` にし、DB の永続化先をマウントしてください（例: `docker run -d --name hw-genie -e HW_GENIE_AUTH_HOST=0.0.0.0 -p 127.0.0.1:8765:8765 -v "$PWD/data:/app/data:z" ghcr.io/joichiroakimoto/hw-genie:latest`。`data/` を削除している場合は先に `mkdir -p data` を実行）。SELinux Enforcing 環境の `:z` を含め、rootless/rootful や Docker/Podman を問わず追加の UID 設定は不要です。

#### コンテナ内での全アカウント一括実行（並列・逐次）

全アカウントの一括実行は、1 つのコンテナプロセス内で全アカウントをモードに応じた並列度で実行する `hw-genie multi <mode>` コマンドで行います（並列度は下記「並列度（`--parallel` / `HW_MAX_PARALLEL`）」を参照）。プロセス内並列のため、Turso Sync レプリカ（ローカルファイル + Turso Sync）をそのまま共有でき、`wal_insert_begin failed` の WAL 競合を回避できます（issue #47 の「案 E」）。

```bash
# 全アカウント / アカウント指定（汎用 cli サービスで hw-genie から指定する）
docker compose run --rm cli hw-genie multi daily
docker compose run --rm cli hw-genie multi daily --parallel 4 account1 account2
docker compose run --rm cli hw-genie multi full

# その他のサブコマンド
docker compose run --rm cli hw-genie multi quests --dry-run
docker compose run --rm cli hw-genie auth --list
docker compose run --rm cli hw-genie library sync \
  --lib-index-url '<NXFlashVars.index_url.lib_index>' \
  --locales-index-url '<NXFlashVars.index_url.locales_index>' \
  --locale en
docker compose run --rm cli hw-genie library status
docker compose run --rm cli hw-genie multi seers-game --dry-run

# ホスト上で直接実行する場合
uv run hw-genie multi daily --parallel 4 account1 account2
uv run hw-genie multi full
```

- 任意の `hw-genie` サブコマンドは汎用 `cli` サービスで実行します。`docker compose run --rm cli hw-genie <args...>` の形で `hw-genie` から指定します（サービス側の既定 command は `hw-genie --help` で、引数指定時に置き換わります）。
- `docker compose run` は **サービス名の後ろに渡した引数で service の command 全体を置き換えます**。必ず `hw-genie` から完全に指定してください（`docker compose run --rm cli multi daily` のように `hw-genie` を省略すると、`multi` の実行に置き換わって失敗します）。
- シェル関数にしておくと `hw-genie` と同じ感覚で呼べます:
  ```bash
  hwgenie() { docker compose run --rm cli hw-genie "$@"; }
  hwgenie multi daily --parallel 4 account1 account2
  hwgenie multi quests --dry-run
  hwgenie auth --list
  ```
  別ディレクトリから呼ぶ場合は `-f <repo>/docker-compose.yml` を指定します（例: `hwgenie() { docker compose -f /path/to/HW-Genie/docker-compose.yml run --rm cli hw-genie "$@"; }`）。
- Compose の環境変数は、`.env` の値をコンテナへ渡すには `docker-compose.yml` 側で `${VAR}` 補間が必要です。DB 接続系の共通環境変数（`auth-server` も使用）は `x-db-env`、`cli` 固有の環境変数（`HW_MAX_PARALLEL` / `HWGENIE_*` 等）は `cli.environment` に追加してください。`${VAR}` 補間しない固定値はそのままコンテナへ渡ります。`cli` は `TURSO_SYNC_INTERVAL` を無効化しています。コンテナ内から認証サーバーへ接続するコマンド（`multi toe` の `--engine hybrid` / `--engine live` や `multi invasion` の `--engine hybrid` 等）は `--auth-server-url http://auth-server:8765` を指定します。
- `multi daily` / `multi full` はステータス取得を1回に集約し（クエストのギルド日付境界判定にも再利用）、ソウルストーン換金もクエスト後に1回だけ実行します。クエスト・換金前に取得した有効なステータスは終了時に全アカウント分をまとめて DB へ保存し、`auth --list` の表示にも反映されます（ステータス取得に失敗したアカウント、無効なステータスのアカウント、またはルーチンが失敗・中断したアカウント（途中キャンセルを含む）は旧値のままで、`Last update` は保存時刻。保存に失敗してもルーチン自体は成功扱い）。`full` は `DEFAULT_HERO_MISSION_IDS`（54件）のヒーローレイドを1回実行し、ヒーローソウル・ソウルショップ非ヒーロー・ペットポーション・タウン固定枠を1回のショップでまとめて購入します。
- その他の単機能モード: `multi quests`（デイリークエスト自動完了のみ。daily / full は実行後に各アカウントの `quest_defaults.enabled` クエストと `guild_glyph_defaults.enabled` のグリフ強化を自動実行します）、`multi asgard-shop`（Osh / Maestro 週を自動判定）、`multi asgard-raid`（登録済みチームを slot 順に実行し週次ランキング報酬を受取。攻撃回数を消費するため **`--yes` 必須**。`--dry-run`・キャンセル時の報酬取扱い等の詳細は [asgard-raid](.agents/skills/asgard-raid/SKILL.md) を参照）、`multi arena-watch`（保存済み候補を監視し out-of-band のときだけ攻撃。既定 dry-run、`--execute` 時は **`--yes` 必須**）、`multi seers-game`、`multi fates-wish`、`multi invasion`、`multi power-tournament`、`multi consumable`、`multi battle`、`multi toe`、`multi web-gift`、`multi challenge`（各アカウントから実メッセージを送るため **`--yes` 必須**）、`multi gift-up` / `multi gift-reset` / `multi skill-up`（書き込みは **`--yes` 必須**）。各モードのオプション・exit 条件は該当スキル（[quest-status](.agents/skills/quest-status/SKILL.md)、[asgard-shop](.agents/skills/asgard-shop/SKILL.md)、[asgard-raid](.agents/skills/asgard-raid/SKILL.md)、[arena](.agents/skills/arena/SKILL.md)、[seers-game](.agents/skills/seers-game/SKILL.md)、[fates-wish](.agents/skills/fates-wish/SKILL.md)、[invasion](.agents/skills/invasion/SKILL.md)、[power-tournament](.agents/skills/power-tournament/SKILL.md)、[web-gift](.agents/skills/web-gift/SKILL.md)、[consumable](.agents/skills/consumable/SKILL.md)、[titan-arena](.agents/skills/titan-arena/SKILL.md)、[challenge](.agents/skills/challenge/SKILL.md)、[element-gift](.agents/skills/element-gift/SKILL.md)、[hero-skill](.agents/skills/hero-skill/SKILL.md)）を参照してください。
- `multi <mode> --dry-run`: 対応は `quests` / `consumable` / `seers-game` / `fates-wish` / `invasion` / `power-tournament` / `web-gift` / `gift-up` / `gift-reset` / `skill-up` / `challenge` / `asgard-raid` / `arena-watch` のみ。`daily` / `full` / `asgard-shop` / `toe` / `battle` では exit 2。
- 呼び出し形式: `hw-genie multi <mode> [accounts...] [mode-options] [--parallel N] [--debug] [--quiet]`（例: `hw-genie multi toe --engine live --parallel 1 Alice`、`hw-genie multi daily Alice --iterations 5`）。`<mode>` は必須で18モードのいずれか、モード固有オプションはモードより後ろに置きます。`--parallel` / `--debug` / `--quiet` はモードの前後どちらに置いても構いません（正規形はモード後）。ロングオプションは完全な綴りで記述します（省略形は受け付けません）。モード省略（裸の `multi`）、モード固有オプションの前置、および他のモードのオプションは起動前にエラー（exit 2）になります。
- 並列度（`--parallel` / `HW_MAX_PARALLEL`）: `--parallel` 明示時はそちらが優先され、`HW_MAX_PARALLEL` は `--parallel` 未指定時のみ使われます。`multi asgard-raid` は常に `HW_MAX_PARALLEL` を参照せず、`--parallel` 未指定時は常に逐次（1）です。`multi asgard-raid` の実実行では `--parallel N`（2以上）明示時のみ並列（1は逐次）、`multi asgard-raid` の `--dry-run` では1以上の指定値を無視して常に逐次、`multi asgard-raid` は実実行・`--dry-run` を問わず `--parallel` 1未満を exit 2 とします。`multi asgard-raid` 以外の実実行では、`--parallel` 未指定時は `HW_MAX_PARALLEL`（0 以下 / 未設定 = アカウント数 = 事実上無制限）、`--parallel` 指定時はその値（0 以下は unbounded）を同時実行数として使います。`multi arena-watch --dry-run` は `--parallel`（未指定なら `HW_MAX_PARALLEL`）を尊重し、dry-run 対応モードのうち `arena-watch` 以外はすべて逐次です（`asgard-raid` は `--parallel` 1未満を exit 2 とし、その他は指定値を無視して常に1。詳細は各スキル、`asgard-raid` は [asgard-raid](.agents/skills/asgard-raid/SKILL.md) を参照）。
- 週次自動化（cron / systemd timer など）の実行手順・終了コード・ログ確認は [asgard-raid スキルの週次自動化レシピ](.agents/skills/asgard-raid/SKILL.md#週次自動化レシピ) を参照してください（`multi asgard-raid --dry-run` → `multi asgard-raid --yes`、逐次実行を維持）。
- `--quiet`: runner の進捗・ステップ表示を抑止します（結果サマリーとエラーは表示します。ルーチン内の print によるステップ出力は抑止されませんが、logger の INFO 出力は抑止されます。`--debug` を同時指定した場合は quiet は無効になります）。
- `--json` 対応（単体コマンドのみ。`multi` 配下は対応しません）: `auth --list` / `--list-names`、`log ls` / `log show`、`db-check`、`arena status` / `arena top`、`quests`、`chat`、`power-tournament`、`web-gift status` / `web-gift result` / `web-gift claim`（`--raw` の別名）、`gift status`、`skill status`、`inventory`、`library sync` / `library status`。失敗アカウントがある場合はサマリー後に再実行コマンドを表示します。

### Turso の利用

#### 運用構成の選び方

通常運用では次の構成を推奨します:

- **単一マシン / 開発**: plain local SQLite（ローカル SQLite の `DATABASE_URL` + `TURSO_SYNC_URL` 未設定。既定例 `DATABASE_URL=sqlite:///./data/hw_genie.db`）。ローカルレプリカを持たず、sync(s) の枠を消費する心配がなく、DB ファイルを直接バックアップ・分析できます。
- **複数端末で共有**: 真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）を推奨します。リモート URL 形式の `DATABASE_URL`（例: `libsql://[your-db].turso.io?auth_token=...`）に `TURSO_REMOTE_ONLY=true` を設定するか、ローカル `DATABASE_URL` + `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` に `TURSO_REMOTE_ONLY=true` を付けます。ローカルレプリカを作らず、Turso へ直接 HTTP 接続（`turso-serverless` ドライバ、`sqlite+turso_remote`）するため、sync(s) の枠を消費せず、ローカル DB ファイルも作成されません。`TURSO_REMOTE_ONLY=true` ではローカルレプリカや周期同期は作られず、`TURSO_SYNC_INTERVAL` / `TURSO_SYNC_ON_CONNECT` / `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視されます（`TURSO_SYNC_URL` はリモート URL 形式の `DATABASE_URL` が無い場合の接続先としてのみ使用）。`hw-genie sync` は何もせず終了（`Nothing to sync`、exit 0）し、`hw-genie sync --rebuild` はローカル Turso Sync レプリカがないためエラー終了（exit 1）します。
- **Turso Sync レプリカ（opt-in / experimental）**: `TURSO_REMOTE_ONLY` を付けない Turso 構成（ローカル `DATABASE_URL` + `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`、またはリモート URL 形式の `DATABASE_URL`）は、ローカル Turso Sync レプリカを作って pull/push する **opt-in の experimental 構成**です（通常運用のデフォルト推奨ではなく、新機能追加は行わず、破損検知・復旧案内・バックアップ管理を安全網として維持します）。`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` はローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成に付ける修飾設定で、リモート URL 形式の `DATABASE_URL` では無視されます。ローカル `DATABASE_URL` 構成で `TURSO_SYNC_URL` 未設定時は効果を持ちません（`TURSO_READ_REMOTE=true` は警告を出してローカルファイルにフォールバックし、`TURSO_WRITE_REMOTE=true` は無効）。レプリカのパスは設定で異なります:
  - リモート URL 形式の `DATABASE_URL`: 常に `data/hw_genie.remote.db` を使います。
  - ローカル `DATABASE_URL` + `TURSO_SYNC_URL`（`TURSO_READ_REMOTE` 無効）: そのローカルファイル自体（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を使います。
  - `TURSO_READ_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成で `<stem>.remote.db` を使います（リモート URL 形式の `DATABASE_URL` 使用時を除く。`TURSO_SYNC_URL` 未設定時は警告を出してローカルファイルにフォールバックします）。
  - `TURSO_WRITE_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` かつ `TURSO_READ_REMOTE` 無効のときのみ書き込み用に `<stem>.write.db` を使います（リモート URL 形式の `DATABASE_URL` 使用時を除く）。

Turso Sync レプリカは分析スキャンやオフライン閲覧には向きますが、通常の読み書き運用では次に注意してください:

- 接続時 pull・commit 時 push・明示 `sync`・`TURSO_SYNC_INTERVAL` による周期同期などで sync(s) の枠を消費します。`sync --rebuild` は全量再取得のため特に sync(s) の枠と転送量を消費します。
- ローカルレプリカ由来の WAL 競合・stale/corrupt 破損・バックアップ管理の負担が生じ得ます。
- 書き込み中心の用途では、ローカルレプリカを持たずクラウドを唯一のソースにする真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）を利用してください。

Turso を使用する場合は、[.env.example](.env.example) をコピーして `.env` を作成し、`TURSO_REMOTE_ONLY=true`（真のリモート専用接続）、または `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`・リモート URL 形式の `DATABASE_URL`（opt-in / experimental の Turso Sync レプリカ）を設定します。真のリモート専用接続は `turso-serverless`、Turso Sync レプリカは pyturso ドライバを使用します。pyturso は `>=0.9.0rc13,<0.10.0` を要求します（`core/database.py` の Turso Sync 実装が 0.9.0rc13 以降の同期プロトコルに依存）。0.9 系の安定版・修正版は同じ範囲で自動採用し、0.10 系へ上げる際は別途互換性を確認します（ローカルレプリカ破損の追跡は [#320](https://github.com/JoichiroAkimoto/HW-Genie/issues/320)）。`.env` が存在する場合、ホスト実行時は同じキーのシェル環境変数より `.env` の値が優先されるため、設定は `.env` を編集してください（Docker Compose の補間はシェル優先なので、同じキーをシェルに残さないでください）。下の設定例で、ローカル SQLite の `DATABASE_URL` とリモート URL の `DATABASE_URL` は同時に有効にせず、どちらか一方だけを有効にします。

```dotenv
# 真のリモート専用接続（ローカルレプリカなし、sync(s) の枠を消費しない）
DATABASE_URL=libsql://[your-db].turso.io?auth_token=[your-token]
TURSO_REMOTE_ONLY=true

# Turso Sync レプリカ（opt-in / experimental。ローカルファイル data/hw_genie.db を同期）
# DATABASE_URL=sqlite:///./data/hw_genie.db
# TURSO_SYNC_URL=libsql://[your-db].turso.io
# TURSO_AUTH_TOKEN=[your-token]
```

ローカル `DATABASE_URL` と `TURSO_SYNC_URL` を使う場合も、`TURSO_REMOTE_ONLY=true` を設定すれば `TURSO_SYNC_URL` をリモート接続先として真のリモート専用接続になり、ローカル `DATABASE_URL` のファイルは使われません。

入力 URL は `libsql://` / `turso://` / `https://` / `http://`（`http://` は `localhost` / `127.0.0.1` / `::1` のループバックホストのみ。それ以外はトークン漏洩防止のため拒否）と `sqlite+libsql://` 形式を受け付けます（`auth_token` / `authToken` クエリや `<token>@host` ユーザー情報のトークンは `connect_args` へ分離します）。ローカルの `DATABASE_URL` は `sqlite:///./data/hw_genie.db` のほか、`sqlite+libsql:///` / `sqlite+turso_sync:///` 形式も受け付けます。

#### 明示的同期

`uv run hw-genie sync` で、ローカルレプリカの変更を Turso クラウドへ push し、リモートの変更を pull します（非空レプリカは `push()`→`pull()`、空/未作成レプリカは bootstrap の `pull()`→`push()`）。同期対象の Turso Sync レプリカ engine がない場合（plain local SQLite のみや真のリモート専用接続 `TURSO_REMOTE_ONLY=true` 等）は何もせず終了します（`Nothing to sync`、exit 0）。`hw-genie sync --rebuild` はローカル Turso Sync レプリカがない構成（plain local SQLite や `TURSO_REMOTE_ONLY=true`）ではエラー終了（exit 1）し、ファイルは変更されません。明示同期が失敗した場合は **exit code 1** を返します。

`sync` はスキーマバージョン判定をスキップして実行されるため、他のコマンドが `SchemaVersionError` で fail closed している状態のうち、**権威値を確認できない／ローカルスナップショットが古い**場合の復旧手段として使えます。sync 成功後は通常のコマンドを再実行してください。保存値が `SCHEMA_VERSION` より新しすぎる場合はクライアントが古いため、sync では復旧せず HW-Genie の更新が必要です。

スキーマ更新後に `TURSO_SYNC_ON_CONNECT=false`（`--no-sync`）を使うと、レプリカが `SCHEMA_VERSION` に追従できず **fail closed（`SchemaVersionError`、exit code 1）** になることがあります。その場合は先に `uv run hw-genie sync` でレプリカを最新化してください。`SCHEMA_VERSION` を下げた（ダウングレード）場合も通常起動は fail closed になりますが、`sync` 自体はバージョン判定をスキップして実行できるため、対象 DB の `schema_meta.version` を下げた後に `uv run hw-genie sync` を実行して復旧できます。Turso Sync レプリカ構成（`TURSO_SYNC_URL` またはリモート URL 形式の `DATABASE_URL` で `TURSO_REMOTE_ONLY` 未設定）では**共有 DB（Turso）側**の版を下げてください（ローカル Turso Sync レプリカを stdlib `sqlite3` で直接編集せず、ローカルレプリカだけを下げても `sync` で戻ります）。plain local SQLite の場合はローカル DB ファイル（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を直接下げます。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）では共有 DB（Turso）を `turso db shell hw-genie-db` で修正して再起動します（`--no-sync` / `sync` は関係なく、`sync` は何もせず終了し `sync --rebuild` はエラー終了します）。

ローカル Turso Sync レプリカの WAL checkpoint が失敗し続け、pull が `unable to checkpoint synced portion of WAL` で恒久失敗する（stale replica）ことがあります。また pyturso がローカルレプリカの b-tree / freelist 破損を検知すると、`freelist leaf page 13406 is in use by a b-tree`、`database disk image is malformed`、`2nd reference to page 13406`（例: `Tree 8 page 8 cell 0: 2nd reference to page 14096`）、`parent should have a rightmost pointer` などのエラー（corrupt replica）が発生します。どちらも検知時は `hw-genie sync --rebuild` を案内する警告が出てローカルキャッシュで継続するか失敗し、明示 `sync` では `✗ Sync failed: local Turso Sync replica is stale ...` または `✗ Sync failed: local Turso Sync replica appears corrupt ...` に `hw-genie sync --rebuild` の案内が付いて表示され exit code 1 になります。トップレベルまで到達した stale/corrupt エラーでも同じ復旧手順を表示して exit code 1 で終了します。ローカル Turso Sync レプリカの stale/corrupt の場合は次のコマンドでローカルレプリカを再作成してください:

```bash
uv run hw-genie sync --rebuild
```

plain local SQLite の破損（`database disk image is malformed` 等）は `hw-genie sync --rebuild` の対象ではありません。バックアップから復元するか、DB ファイルを作り直してください。

`--rebuild` はローカル Turso Sync レプリカ（embedded replica のみ。隔離ライター用の `<stem>.write.db`、`TURSO_READ_REMOTE` 用の `<stem>.remote.db`、リモート URL 形式の `DATABASE_URL` 用の `data/hw_genie.remote.db` も含む。`<stem>` の読み替えはリモート URL 形式の `DATABASE_URL` には適用されません）とサイドカー（`-wal` / `-shm` / `-info` / `-changes` / `-wal-revert` 等）を衝突しない `*.stale-replica.bak` 名へ退避し、エンジンキャッシュをリセットしてから空レプリカを Turso から再 bootstrap します。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）はローカル Sync レプリカを持たないため `--rebuild` はエラー終了（exit 1）し、ファイルは変更されません（`hw-genie sync` 自体は何もせず exit 0）。再 bootstrap は全量再取得のため sync(s) の枠と転送量を消費します。世代は `<source.name>.stale-replica.bak` を 0、`.1`, `.2` … を 1, 2 … として数えます。バックアップは各レプリカファイルごとに `mtime` が新しい順（同一 `mtime` は世代番号が大きい方、`stat` 失敗時は世代番号の降順にフォールバック）で `HW_SYNC_BACKUP_KEEP`（既定 3、0 以下で削除無効、不正値は 3）件だけを残し、古いバックアップを自動削除します。削除は best-effort で、`OSError` 時は警告を出して rebuild を継続します。対象は設定済みレプリカの正確なファイル名と世代パターンに一致するバックアップのみで、無関係なファイルやロックファイルは削除しません。退避先のパスはコマンド出力に表示されます。plain local SQLite は対象外で、ファイルを退避・削除することはありません。`<path>-info.lock` はプロセス間ロック取得用で退避対象に含めません。実行前に auth-server や別 CLI などレプリカを使う他プロセスを停止してください。古いバックアップを手動で整理する場合は、同じく他プロセスを停止してから `rm data/*.stale-replica.bak*` のように削除してください。

#### 実行ログの確認

`multi` 実行（CLI 直実行 / Docker）は、終了時に結果サマリーと出力全文を DB の `run_logs` テーブルへ保存します（best-effort: DB 書き込みが失敗しても実行自体は中断されません）。Turso 同期を利用している場合、別ホストからも同じログを確認できます。

```bash
uv run hw-genie log ls          # 直近の実行一覧（--limit N で件数指定）
uv run hw-genie log show 42     # ID 指定で詳細（メタデータ + 出力全文）
```

保持日数は `HW_LOG_KEEP_DAYS`（デフォルト 7 日、`0` で無効化）です。各レコードには実行環境識別子（`ユーザー名@ホスト名`）が自動記録され、Turso 同期で混在する複数環境の実行を切り分けられます（`log ls` の最終列・`log show` の `Host:` 行で確認）。識別子は `HWGENIE_HOST`（明示指定）が最優先で、Docker 実行時はホストのシェル環境変数が Compose 補間で自動反映されるため `.env` の設定は不要です（WSL・Mac・Linux は `USER` / `HOSTNAME`、ネイティブ Windows は `USERNAME` / `COMPUTERNAME` が自動反映。ホスト名は bash 実行時のみで、zsh 等では `HOSTNAME` が環境変数にならないため `.env` の `HWGENIE_HOST` 指定を推奨）。ユーザー名は `HWGENIE_USER` → `HWGENIE_USER_UNIX` → `USER` → `USERNAME` → `getpass.getuser()`、ホスト名は `HWGENIE_MACHINE` → `HWGENIE_MACHINE_UNIX` → `COMPUTERNAME` → `HOSTNAME` → `socket.gethostname()` の順で取得します（取得できない場合は `unknown` にフォールバック）。[docs/db/schema.md の `run_logs`](docs/db/schema.md#run_logs) の通り、`log_file` 列には `HWGENIE_LOG_FILE` を設定した場合のみそのパスが記録されます（未設定・Docker では `NULL`）。

#### Turso Sync レプリカの利用

`TURSO_SYNC_URL` を設定すると、ローカルの SQLite ファイルをリモート DB の **Turso Sync レプリカ**として動作させられます。前述のとおり、Turso Sync レプリカは opt-in の experimental 構成であり通常運用のデフォルト推奨ではありません（複数端末共有では真のリモート専用接続 `TURSO_REMOTE_ONLY=true` を推奨し、レプリカには新機能追加を行わず安全網のみ維持します）。接続時にリモートの変更を pull し、commit 時にローカルの変更を push します（自動 pull/push と明示 `sync` は sync(s) の枠を消費します）。設定例（`DATABASE_URL` / `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` / `TURSO_SYNC_ON_CONNECT` / `TURSO_WRITE_REMOTE` 等と各項目の説明）は [.env.example](.env.example) を参照してください。設定例の補足として、運用上の注意点は次のとおりです:

- `TURSO_SYNC_INTERVAL` は長時間稼働のプロセス用です: 設定するとバックグラウンドスレッドが一定間隔で push/pull します（周期実行は sync(s) の枠を継続的に消費します）。短命な CLI コマンドでは不要です（新鮮さは接続時 pull と commit 時 push が担保します）。`docker-compose.yml` の `cli` サービスでは無効化しています。
- 自動同期 (`TURSO_SYNC_ON_CONNECT=true`、既定) では、レプリカ接続のたびに `pull()` をブロック実行し、commit のたびに `push()` を実行します。`false` にすると自動の pull/push を止めますが、明示 `hw-genie sync` は実行できます。
- 書き込みの隔離 (`TURSO_WRITE_REMOTE=true`): ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成で `TURSO_READ_REMOTE` が無効な場合のみ、`SessionRepository` の書き込み系メソッド（`update_config` 等）は読み取り用レプリカとは別の隔離ライターレプリカ（`<stem>.write.db`、例: `data/hw_genie.write.db`）を使い、commit のたびに push します。読み取りは引き続きローカルレプリカ（`TURSO_SYNC_ON_CONNECT` で最新化）を使用します。`TURSO_READ_REMOTE=true`（`TURSO_SYNC_URL` 設定時）併用時は読み書きとも隔離レプリカ `<stem>.remote.db` を共有し、リモート URL 形式の `DATABASE_URL` 構成は常に `data/hw_genie.remote.db` を読み書きとも共有するため、どちらも `TURSO_WRITE_REMOTE` は効果を持ちません（リモート URL では `TURSO_SYNC_URL` も無視されます）。`TURSO_WRITE_REMOTE` 未設定時は読み書きとも同じレプリカ経由で動作します。
- WAL 競合の自動リトライ: 同一プロセス内では接続時 pull / commit 時 push と書き込みトランザクションが共有ロック（RLock）で直列化され、プロセス間の競合のみ指数バックオフ付きで自動リトライされます（非競合エラーは即時失敗）。頻発する場合は `TURSO_READ_REMOTE=true` の隔離レプリカ構成（ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成で `<stem>.remote.db` を使い、チェックアウトごとに pull、ホスト CLI のレプリカとは別ファイル）に切り替えることで構造的に回避できます。リモート URL 形式の `DATABASE_URL` 構成では `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視されます（警告もローカルフォールバックもありません）。ローカル `DATABASE_URL` 構成で `TURSO_SYNC_URL` 未設定の場合は `TURSO_READ_REMOTE=true` が警告してローカルファイルにフォールバックし、`TURSO_WRITE_REMOTE=true` は効果を持ちません。
- ローカルレプリカを直接変更しない: ローカル Turso Sync レプリカを stdlib `sqlite3` で操作・変更（スキーマ修復やダウングレードを含む）しないでください。スキーマ修復やダウングレードは共有 Turso DB を `turso db shell hw-genie-db` で修正し、各端末で `hw-genie sync` を実行します。plain local SQLite は共有 Turso DB と別のローカル専用構成で、直接編集の対象は plain local SQLite のみです。ローカルレプリカの破損・stale からの復旧は `hw-genie sync --rebuild` を使います。参照時も書き込み・スキーマ変更は禁止で、他プロセスを停止してから行ってください。
- 破損検知と `PRAGMA quick_check`: 起動ごとの `PRAGMA quick_check` は実行しません（全ページ走査のコストと、破損 b-tree に対するネイティブ側パニックのリスクを避けるため）。破損検知はエラー駆動です。設定済みの Turso Sync レプリカで stale/corrupt エラーを検知したら `hw-genie sync --rebuild` を案内し、plain local SQLite の破損ではバックアップから復元するか DB ファイルを作り直すよう案内します。
- pyturso のバージョン方針: 依存制約は `>=0.9.0rc13,<0.10.0` です。現時点では `0.9.0rc13` を継続使用し、上流の 0.9.x 修正リリースと freelist / b-tree 破損の追跡（`tursodatabase/turso`）を確認して、整合性・回帰テストを検証したうえでアップグレードします。

<details>
<summary>実装メモ・パス解決の詳細（クリックで展開）</summary>

- パス解決: plain local SQLite（`TURSO_SYNC_URL` なしの `sqlite://`）では、`sqlite:///./data/hw_genie.db`（`./` 付き相対・推奨）が `PKG_ROOT/data/hw_genie.db`、`sqlite:////abs/path.db`（4スラッシュ）が絶対パス、それ以外の3スラッシュ（例: `sqlite:///foo.db`）は SQLAlchemy/SQLite の標準どおり cwd 相対です（`./` 以外の `../` や `.hidden` は PKG_ROOT に変換せず、クエリパラメータは保持します）。一方、plain local SQLite でも `sqlite+libsql:///` / `sqlite+turso_sync:///` / `sqlite+turso:///` および hostless の `libsql:///` / `turso:///` は Turso 系ローカル URL として同じ規則で解決されます: `./` 付きは `PKG_ROOT` 基準、4スラッシュは絶対パス、`./` なしの3スラッシュ（例: `sqlite+libsql:///foo.db` / `sqlite+libsql:///data/hw_genie.db`）はリテラル絶対パス `/foo.db` / `/data/...` です（`../` や `.hidden` も PKG_ROOT に変換しません）。例外として、`TURSO_SYNC_URL` 未設定のローカル URL 変換時のみ、非メモリの `file:` URI（例: `sqlite+libsql:///file:db?mode=file&cache=shared`）は絶対パスへ展開せず `sqlite:///file:...&uri=true` へ scheme 変換のみ行い、SQLite URI として名前・パス・クエリ（`mode` / `cache` / `uri=false` 等）を保持します（plain local SQLite の `sqlite:///file:...` と同一規則）。Turso Sync レプリカ（`TURSO_SYNC_URL` あり）も同じ規則で、`sqlite+libsql:///./data/hw_genie.db` / `sqlite:///./data/hw_genie.db`（`./` 付き）が `PKG_ROOT/data/hw_genie.db`、4スラッシュが絶対パス、`./` なしの3スラッシュはリテラル絶対パスとして解決されます。ただしレプリカ構成では非メモリの `file:` URI は同期対象の実ファイルパス（絶対パス）へ展開し、`mode` / `cache` 等の対応外クエリは保持されません（`Ignoring unsupported DATABASE_URL query parameter ...` 警告として破棄）。`mode=memory` 等のインメモリ判定になる `file:` URI は同期レプリカではエラーになります。`./` 付き相対パスはコンテナ(/app/data)とホスト(リポジトリの data/)で同じ .env が使えます。
- リモート URL のみ指定する構成: `TURSO_REMOTE_ONLY` 未設定で `DATABASE_URL=libsql://...` の場合は `data/hw_genie.remote.db` を隔離レプリカとして使い、チェックアウトごとに pull します。`TURSO_REMOTE_ONLY=true` の場合はローカルレプリカを作らず、Turso へ直接 HTTP 接続します。
- 既存レプリカのメタデータ移行: `<db>-info` が数値 `version` を持ち、かつ `generation` または `durable_frame_num` を持つ旧 libSQL 形式の場合、初回接続時に `<db>-info` / `<db>-changes` を `*.pre-pyturso.bak` へ退避し、DB ファイルを維持したまま pyturso の同期メタデータを再初期化してクラウドから pull します。
- 実装メモ: `hw_genie/core/database.py` の `TursoReplicaDialect` が pyturso の `TursoSyncDialect` を拡張し、接続時 pull・commit 時 push・隔離レプリカの checkout 時 pull を担います。`sqlite+turso_sync://` スキームを内部的に使用します。真のリモート専用接続では `TursoRemoteDialect`（`sqlite+turso_remote://` スキーム）が `SQLiteDialect_pysqlite` を拡張し、`turso-serverless` でリモートへ直接 HTTP 接続します（トークンは URL ではなく `connect_args` で渡します）。

</details>

### 表示・運用の環境変数

| 変数 | 既定値 | 説明 |
| --- | --- | --- |
| `HWGENIE_TZ` | `UTC` | `auth --list` の `Last update` 列の表示タイムゾーン（IANA 名、例: `Asia/Tokyo`）。DB には常に UTC で保存され、表示時のみ変換されます。 |
| `HW_LOG_KEEP_DAYS` | `7` | DB 上の実行ログ（`run_logs` テーブル）の保持日数。`hw-genie multi <mode>` 実行が記録のたびに古い行を削除します。`0` で削除を無効化。 |
| `HW_GIFT_KEEP_DAYS` | `7` | Web Gift カタログ（`web_gift`）の保持日数。`0` で経過日数による削除を無効化、不正値は既定 7 にフォールバック。期限切れ行は同期時に即時物理削除します（`/gifts/result` は `expired` を受け付けません）。`web_gift_claim` は受取履歴として保持され、gift 行削除では削除しません。 |
| `HW_SYNC_BACKUP_KEEP` | `3` | `sync --rebuild` がレプリカファイルごとに保持する `*.stale-replica.bak*` バックアップの件数。保持順は `mtime` が新しい順（同一 `mtime` は世代番号が大きい方、`stat` 失敗時は世代番号降順にフォールバック）。`0` 以下で自動削除を無効化、不正値は既定 3 にフォールバック。 |
| `TURSO_REMOTE_ONLY` | `false` | `true` で真のリモート専用接続（ローカルレプリカなし）を有効化する。リモート URL 形式の `DATABASE_URL` または `TURSO_SYNC_URL` を接続先として必須とし、`TURSO_SYNC_INTERVAL` / `TURSO_SYNC_ON_CONNECT` / `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視される（`TURSO_SYNC_URL` はリモート URL 形式の `DATABASE_URL` が無い場合の接続先としてのみ使用）。`hw-genie sync` は何もせず終了（exit 0）、`sync --rebuild` はローカル Turso Sync レプリカがないためエラー終了（exit 1）。詳細は「Turso の利用」を参照。 |

### 認証方法

#### 方法1: 手動 (curl コピー)

1. ブラウザの DevTools → Network タブから `api/` へのリクエストを右クリック → `Copy as cURL`
2. ターミナルで実行:

```bash
uv run hw-genie auth --curl 'PASTE_CURL_COMMAND_HERE'
uv run hw-genie auth --list          # 認証情報の保存時（auth / auth --list --fresh / auth-server のキャプチャ等）または multi daily/full のステータス保存時のキャッシュを表示
uv run hw-genie auth --list --fresh  # 最新ステータスを取得して DB を更新してから表示（全アカウント並列。-a で単一指定可）
```

`auth` の JSON 出力（`--curl` / `--update` / `--info`）と、フラグなしで保存済みヘッダーを表示する経路は、秘匿ヘッダー（`x-auth-*` / `authorization` / `cookie`）を伏字（`***`）で表示します（DB に保存される値は実際のトークンのままです）。`Memo` 列は切り捨てられず、端末幅に応じて複数行に折り返して全文表示されます（改行入りメモはそのまま継続行として表示）。幅は `COLUMNS` 環境変数で固定することもできます。

#### 方法2: 自動キャプチャ (推奨)

1. 認証サーバーを起動します（[手順2](#2-認証サーバーを起動)）。
2. Tampermonkey / Violentmonkey などのユーザースクリプトマネージャーに、[リリース版 Userscript](https://github.com/JoichiroAkimoto/HW-Genie/releases/latest/download/hw-genie-auth-capture.user.js) をインストールします。
3. Hero Wars を開くと自動的に認証情報がキャプチャされ、セッションが更新されます。
4. `uv run hw-genie auth --list` で取得済みアカウントを確認できます。手順の詳細は[クイックスタート](#クイックスタート)も参照してください。

**ポート変更**: 既定は 8765 です。ホスト直接起動時は `--port` または `.env` の `HW_GENIE_AUTH_PORT` で変更し、Docker Compose は `docker-compose.yml` の `ports` / `HW_GENIE_AUTH_PORT` を変更してコンテナを再作成し、Userscript は `src/userscripts/index.ts` の `AUTH_SERVER_URL` を変更して再ビルド・再インストールします。認証サーバーを使う ToE / Invasion コマンド（`toe attack` / `toe run` / `multi toe` / `invasion` / `multi invasion`）は `--auth-server-url` を指定します。詳細は[クイックスタート](#クイックスタート)の手順2を参照してください。管理画面はホスト直接起動時のみ利用できます。

**起動方法の使い分け**: 認証サーバーはホスト直接実行（`uv run hw-genie auth-server`）と Docker 実行（`docker compose up -d auth-server`）のどちらでも起動できます。キャプチャ機能に違いはありません。ホスト直接実行はローカルでの一時利用・開発時に、Docker 実行は常駐・長時間運用に向きます。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）ではホスト CLI とコンテナともローカル DB ファイルを使わず Turso へ直接接続するため、共有レプリカの WAL 競合は発生しません（`docker-compose.yml` の `x-db-env` は `TURSO_REMOTE_ONLY` を補間し、auth-server に固定された `TURSO_READ_REMOTE=true` は remote-only では無視されます）。ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成（ホスト側で `TURSO_READ_REMOTE=true` を有効にしていない場合）では、コンテナの auth-server は `TURSO_READ_REMOTE=true` の隔離レプリカ（`<stem>.remote.db`、既定 `data/hw_genie.remote.db`）を使い、ホスト CLI のレプリカ（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）との WAL 競合を構造的に回避できます。リモート URL 形式の `DATABASE_URL` 構成（`TURSO_REMOTE_ONLY` 未設定）ではホスト CLI とコンテナが同じ `data/hw_genie.remote.db` を共有するため、同時に書き込む場合は注意してください。Turso 未設定の plain local SQLite 構成ではホスト CLI と同じローカル DB ファイルを使うため、同時に書き込む場合は注意してください。

**管理画面**: 認証サーバーの `http://127.0.0.1:8765/ui` でアカウント一覧（セッションは表示しません）と実行履歴（`run_logs`。行をクリックするとログ全文）を閲覧できます（読み取り専用で、設定変更はできません）。画面と API（`/api/ui/*`）はループバック接続のみ許可されるため、ホスト直接実行では利用できますが、Docker 公開ポート経由では接続元がブリッジのゲートウェイ IP と判定されて 403 になります（Docker 常駐時はホスト上の CLI / DB で確認してください）。

> **リクエスト署名**: ゲーム API は `X-Request-Id` とリクエストボディに紐づく `X-Auth-Signature` を検証します。HW-Genie は送信直前に保存済みの `x-auth-token` / `x-auth-session-id` から署名を再計算するため（`src/python/hw_genie/core/signing.py`）、キャプチャした署名値の中身は使いません。キャプチャ経路では `x-auth-signature` が必須ヘッダーとして存在チェックされるため、取り込み時に欠けているとエラーになります。キャプチャしたヘッダーをそのまま別リクエストへ流用すると `Invalid signature` になります。

### AI エージェント連携

本リポジトリの `.agents/skills/` を読み込ませることで、Gemini CLI や Claude Code 等の AI エージェントツールから自然言語でレイド等を指示できます。スキルの探し方と開発ルールは [AGENTS.md](AGENTS.md)、実行手順・引数・注意点は各 `.agents/skills/*/SKILL.md` を参照してください。

## 開発環境

- **Backend**: Python 3.15 (Ruff, mypy, pytest)
- **Frontend**: TypeScript (Bun, Vite)

### 検証

開発環境の不足（Python / uv / Python 3.15.3 / 実行依存 / 開発依存 / `ci` 依存グループ / DB 設定 / DB パスの権限等）は `make doctor`、コード変更後の最終検証は `make verify` で確認できます。`make doctor` は uv が未導入でも起動でき（プロジェクトの `.venv` があればその Python、なければ `python3 scripts/dev_doctor.py` で実行）、uv と Python 3.15.3 の有無は内部で確認します。`make verify` は CI の Python Checks と同じコマンドで、`uv sync --locked --group ci`（ローカルは `.python-version` の 3.15 系、CI は `UV_PYTHON=3.15.3` で同期）のうえ、ruff check . / mypy / pytest を `uv run --locked --group ci`、version sync / CLI reference drift の検証を `uv run --isolated --python 3.15.3 --locked`（メインの `.venv` は置き換えない）で一括実行します。

レビューや修正の内側ループでは、軽量な `make verify-fast`（ruff + mypy）を使い、`PYTEST_TARGETS` で対象を絞った pytest も実行できます。コミット前・PR 前・共有コード変更後の最終確認では `make verify` を1回実行してください。

```bash
make doctor
make verify-fast PYTEST_TARGETS="src/python/tests/test_auth_refresh.py"
make verify
```

`dev` / `ci` グループの責務はルート `pyproject.toml` の `dependency-groups` のコメントを参照してください。`make setup` と `make verify` は開始時に `uv sync --locked --group ci` を実行し、`make sync` は `uv sync --locked`（exact sync）で `ci` グループを削除します。`make test` / `make test-cov` / `make lint` / `make format` も `uv run --locked --group ci` を使います。`src/python` の通常開発（実行・開発依存のみ）なら `make sync`、`.github/scripts` のテストや `ci` 依存（google-genai / unidiff）まで含める場合は `make setup` または `make verify` を使ってください。`git pull` 後は用途に応じて `make setup` / `make sync` のどちらか一方だけを実行してください（両方実行すると `ci` グループを削除してから再導入する無駄が生じます）。

### 依存関係の更新

依存関係は Dependabot が月次で更新 PR を出します。patch アップデート（`uv` エコシステムのみ）は `.github/workflows/dependabot-auto-merge.yml` が auto-merge を有効化し、CI（Python Checks の `test`）成功後に自動マージされます（リポジトリ設定で **Allow auto-merge** と **main の保護（Rulesets の `Main Protection` 等）／必須チェック `test`** が必要。本リポジトリは設定済み。`github-actions` の更新と minor / major は手動マージ）。`nix` エコシステム（flake.lock）の更新も月次で PR が出ますが、CI に Nix 環境の検証が無いため自動マージ対象外とし、手動で devShell が起動すること（`direnv exec . bash -c 'uv --version'` 等）を確認してマージしてください。`docker` エコシステム（Dockerfile のベースイメージ digest）の更新も月次で PR が出て、Docker イメージビルド CI（PR でも起動）で検証されますが、自動マージ対象外のため手動マージです。`python` イメージは semver 更新を ignore して digest のみを追従し、Python 系の更新（builder・Chainguard runtime・`PYTHON_VERSION`・`requires-python` の整合を含む）は手動で行います（不一致は entrypoint の起動時バージョン検証と Docker smoke で検出）。マージ後に `git pull` したら、用途に応じた依存同期（`make setup` / `make sync`）は[検証](#検証)を参照してください。

> **⚠️ リポジトリ設定と自動マージの注意**: 設定は **先に** main の保護（Rulesets の `Main Protection` 等）で必須チェック `test` を強制し、**その後に** Allow auto-merge を有効にしてください。Allow auto-merge だけが有効で必須チェックが無い場合は CI を待たずに **即時マージ** される危険があるため、必ずこの順序を守ってください。本リポジトリは Ruleset と Allow auto-merge の両方が **設定済み** です。
>
> 自動マージ対象は `uv` エコシステムの patch のみで、`github-actions` の更新は手動マージです（GITHUB_TOKEN には workflow ファイル変更のマージ権限がなく、`test` が検証するのは `python-tests.yml` の契約のみで、他 workflow や Actions の実行妥当性は検証しないため）。workflow 導入前に作成済みの open PR は自動対象外なので、`gh workflow run '.github/workflows/dependabot-auto-merge.yml' -f pr_number=<番号>` で処理するか、手動で `gh pr merge --auto --squash <PR>` を実行してください。`workflow_dispatch` は patch 判定をスキップする手動オーバーライドですが、uv PR のみ受け付けます。初回自動マージ後は main への push ワークフロー（Docker ビルド等）が起動することも確認してください（GITHUB_TOKEN 経由のマージで push ワークフローが起動しない可能性の運用確認）。

実行依存は `src/python/pyproject.toml` の `dependencies`、開発依存はルート `pyproject.toml` の `dependency-groups` に定義します（グループの責務は同ファイルのコメント、同期手順は[検証](#検証)を参照）。新規依存の追加は `uv add --project src/python <pkg>` で行ってください。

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

`-a` / `--account` オプションでプレイヤー名を指定します。`-a` / `--account` と `--debug`・`--quiet` はトップレベル先頭を含む任意の階層に置けます（正規形は葉の直前。同じオプションを複数階層に書いた場合は最後の指定が勝ちます）。アカウントを受け付けない `log` / `auth-server` / `multi`（`multi` は位置引数 accounts で指定）/ `sync` / `db-check` / `completion` / `library` は `-a/--account` を受け付けません。登録アカウントが 1 件のみの場合は自動選択されます。複数アカウントを扱う場合は `hw-genie multi <mode>` を使います。
</details>

<details>
<summary><strong>Q. 複数端末から同じ DB を使いたい</strong></summary>

各端末で同じ Turso リモート URL を `.env` の `DATABASE_URL`（例: `libsql://[your-db].turso.io?auth_token=...`。`.env` がある場合はシェル環境変数より優先されるため `.env` を編集）に指定し、`TURSO_REMOTE_ONLY=true` を設定する真のリモート専用接続を推奨します（ローカル `DATABASE_URL` + `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` に `TURSO_REMOTE_ONLY=true` を付けても同じくリモート専用接続になります。トークンは URL の `auth_token` クエリでも指定できます）。真のリモート専用接続はローカルレプリカを作らず、`hw-genie sync` は何もせず終了（exit 0）、`sync --rebuild` はエラー終了（exit 1）します。`TURSO_REMOTE_ONLY` を付けない Turso 構成（リモート URL 形式の `DATABASE_URL`、またはローカル `DATABASE_URL` + `TURSO_SYNC_URL`）は Turso Sync レプリカを作って pull/push する **opt-in / experimental 構成** です。`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` はローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成に付ける修飾設定で、リモート URL 形式の `DATABASE_URL` では無視されます。ローカル `DATABASE_URL` 構成で `TURSO_SYNC_URL` 未設定時は効果を持ちません（`TURSO_READ_REMOTE=true` は警告を出してローカルファイルにフォールバックし、`TURSO_WRITE_REMOTE=true` は無効）。レプリカのパスは設定で異なります:

- リモート URL 形式の `DATABASE_URL`: 常に `data/hw_genie.remote.db` を使います。
- ローカル `DATABASE_URL` + `TURSO_SYNC_URL`（`TURSO_READ_REMOTE` 無効）: そのローカルファイル自体（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を使います。
- `TURSO_READ_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成で `<stem>.remote.db` を使います（リモート URL 形式の `DATABASE_URL` 使用時は無視され、このパスを使いません。`TURSO_SYNC_URL` 未設定時は警告を出してローカルファイルにフォールバックします）。
- `TURSO_WRITE_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` かつ `TURSO_READ_REMOTE` 無効のときのみ書き込み用に `<stem>.write.db` を使います（リモート URL 形式の `DATABASE_URL` 使用時は無視され、このパスを使いません）。

Turso Sync レプリカ構成では接続時 pull・commit 時 push・明示 `sync` などで sync(s) の枠を消費します。詳細は「Turso の利用」の「運用構成の選び方」を参照してください。
</details>

## 免責事項

- 本ツールは **非公式** の自動化ツールであり、Hero Wars の開発・運営元（Nexters 等）とは一切関係ありません。
- ゲームの利用規約に反する可能性があるため、**自己責任** で使用してください。
- 本ツールの使用により生じたいかなる損害・不利益についても、作者は責任を負いません。

## ライセンス

[MIT License](LICENSE)
