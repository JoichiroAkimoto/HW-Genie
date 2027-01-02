---
layout: page
title: Architecture
description: HW-Genie のモジュール責務と依存方向（CLI → runner → commands → API）
---

# アーキテクチャマップ

新機能を追加するときに「どこに何を置くか」を判断するための入口です。実装の詳細は各モジュールの docstring とテストを正とし、この文書は依存方向・境界・データの置き場所の概要を示します。

この文書の `.html` リンクは GitHub Pages 用です。GitHub 上で読む場合は同じディレクトリの `.md` を参照してください。

## 全体像

```mermaid
flowchart LR
    USER["利用者 / AI エージェント"] --> CLI["main.py<br/>argparse・ディスパッチ"]
    CLI -->|"単一アカウント"| CMD["commands/*"]
    CLI -->|"multi"| RUN["runner.py<br/>スレッドプール"]
    RUN --> CMD
    CMD --> CLIENT["core/client.py<br/>HWClient"]
    CMD --> SESSION["core/session_manager.py"]
    CMD --> LIB["core/library.py<br/>Library ID 名称解決"]
    RUN --> LIB
    LIB --> LCACHE[("data/library.json<br/>git 管理キャッシュ（checkout に含まれる・Turso 同期対象外・手動同期＋差分コミット）")]
    CLI -->|"library sync/status"| LIB
    RUN --> SESSION
    CLIENT --> SIGN["core/signing.py"]
    CLIENT --> SESSION
    SESSION --> REPO["core/repository.py"]
    REPO --> DB["core/database.py"]
    CMD --> BLOG["core/battle_log.py"]
    RUN --> BLOG
    CLI -.->|"multi のみ"| RLOG["core/run_log.py"]
    BLOG --> DB
    RLOG --> DB
    CLIENT -->|"署名付き POST"| API[("Hero Wars API")]
    DB -->|"DATABASE_URL=sqlite:///…（既定・plain）"| LOCAL[("ローカル SQLite<br/>data/hw_genie.db")]
    DB <-->|"TURSO_SYNC_URL / リモートURL DATABASE_URL + TURSO_REMOTE_ONLY 未設定<br/>（Turso Sync レプリカ。リモートURLは隔離レプリカ）"| TURSO[("Turso")]
    DB <-->|"TURSO_REMOTE_ONLY=true（直接 HTTP、ローカルファイルなし）<br/>リモートURL DATABASE_URL または TURSO_SYNC_URL"| TURSO
    DB -.->|"隔離レプリカ: TURSO_WRITE_REMOTE=true（書き用 <stem>.write.db）<br/>TURSO_READ_REMOTE=true（read/write 用 <stem>.remote.db）"| TURSO
    BROWSER["ブラウザ（Userscript）"] -->|"捕捉したヘッダー"| AUTHSRV["commands/auth_server.py"]
    AUTHSRV --> AUTH["core/auth.py"]
    AUTH --> SESSION
```

## モジュール責務

| モジュール | 責務 | 主な依存先 |
| :--- | :--- | :--- |
| [main.py][main] | CLI ツリーの定義（`_build_parser`）、共通オプションの正規化、`init_db()`、`args.func` へのディスパッチ、単一アカウント向けハンドラ、`multi`（`cmd_multi`）のモード分岐と `run_logs` 記録 | `commands/*`, `runner.py`, `battle/engine.py`, `core/*` |
| [runner.py][runner] | `multi` の実行基盤。並列度は `main.cmd_multi` がモード別に決定した `max_parallel`（未指定時は通常 `runner` 側で `HW_MAX_PARALLEL` を解決するが、`multi asgard-raid` は `main` 側で既定 1 を設定し環境変数を適用しない。詳細は実行フロー参照）でアカウントごとの routine をスレッドプールで実行し、要約表・キャンセル・認証再取得を担う | `commands/*`, `battle/engine.py`, `core/client.py`, `core/session_manager.py`, `core/battle_log.py`, `core/library.py` |
| [commands/*][commands] | 機能単位の実装。`HWClient` を受け取り、RPC の組み立てと表示を行う。CLI と `multi` の双方から呼ばれる | `core/client.py`, `core/session_manager.py`, `core/battle_log.py`, `core/library.py`, 機能別の `core/*`（`shop` / `inventory` / `consumables` / `hwa_log` / `utils` / `web_gifts`）, `core/database.py`（一部）, `runner.py`（`is_cancelled` と `commands/web_gifts.py` による `runner.multi_headers_ready` の遅延 import により commands ↔ runner は相互依存） |
| [core/client.py][client] | `HWClient.call`（payload の前処理・リトライ・署名付き送信）、`sleep()`（レート制限）、`ResponseStatus` / `Emojis` / `HWAuthError`、アカウント解決 | `core/signing.py`, `core/session_manager.py` |
| [core/signing.py][signing] | 送信するバイト列に対するリクエスト署名の計算 | なし |
| [core/session_manager.py][session_manager] | アカウント単位のヘッダー・設定の保存と読み出し。署名ヘッダーの除去など境界の正規化 | `core/repository.py`, `core/signing.py` |
| [core/repository.py][repository] | DB アクセス（アカウント設定・Asgard チーム）と一時エラーの再試行 | `core/database.py` |
| [core/database.py][database] | ORM モデル、engine / session factory の遅延初期化、スキーマ版と migration、Turso との同期（Turso Sync レプリカ / `TURSO_REMOTE_ONLY=true` の直接 HTTP 接続） | `core/utils.py`（`PKG_ROOT`）, SQLAlchemy, pyturso, turso-serverless |
| [core/auth.py][auth] | `curl` からのヘッダー抽出、セッション情報の更新、プレイヤー情報の取得 | `core/client.py`, `core/session_manager.py` |
| [core/battle_log.py][battle_log] | 戦闘ログ・チーム構成の取り込み、正規化、照合統計 | `core/database.py` |
| [core/hwa_log.py][hwa_log] | HWAssistant スナップショットの取り込み | `core/battle_log.py`, `core/database.py` |
| [core/run_log.py][run_log] | 実行履歴（`run_logs`）の記録・一覧 | `core/database.py` |
| [core/web_gifts.py][web_gifts] | Web Gift リンクの外部ソース取得・正規化・マージ、期限/報酬補完、retention、claim 記録 | `core/database.py`, `requests` |
| [core/shop.py][shop] / [core/inventory.py][inventory] | ショップ・在庫の取得と解釈の共通ヘルパー | `core/client.py`（`core/inventory.py` は `core/consumables.py` にも依存） |
| [core/consumables.py][consumables] | consumable の libId → `(名前, メソッド)` 定義レジストリ（名称は `core/library.py` のマスタ優先、レジストリへフォールバック） | `core/library.py`（遅延 import） |
| [core/library.py][library] | Library ID マスタ（lib / locale JSON）の取得、git 管理する `data/library.json` キャッシュ（手動同期＋差分コミット）、ID→名称解決 | `core/utils.py`（`PKG_ROOT`）, `requests`（HTTP 取得） |
| [core/utils.py][utils] | 表示幅・色・タイムゾーンなどの表示ユーティリティ、パッケージルート解決（`find_pkg_root` / `PKG_ROOT`） | なし |
| [core/reload_schedule.py][reload_schedule] | Userscript に返すリロード時刻の計算 | なし |
| [battle/engine.py][battle_engine] | 戦闘の推定・シミュレーション（ToE の live 対戦用ブリッジ / Invasion の progress 計算 / Playwright エンジンを含む） | `runner.py`（`is_cancelled` の遅延 import により engine ↔ runner は相互依存）。`main.py` / `runner.py` から定数・エンジン取得の import は engine への一方向 |
| [commands/auth_server.py][auth_server] + [`src/userscripts/`][userscripts] | ブラウザ側で認証ヘッダーを捕捉して DB に渡す経路、ToE / Invasion のジョブキュー、Web Gift の `/gifts/*` 配布。`gift-bridge.ts` は両版で registration/mailGetAll を観測して `/gifts/observe` と結果報告を行い、通常版は pull/提示のみ（自動遷移なし）、DEV 版はオプトインで経路 A の自動受取。`commands/web_gifts.py` の `web-gift claim` は保存済みセッションで `registration` / `mailGetAll` を直接 RPC 実行して受取結果を記録する | `core/auth.py`, `core/client.py`, `core/database.py`, `core/reload_schedule.py`, `core/web_gifts.py` |

## 実行フロー

### 単一コマンド

1. `main()` が `_build_parser()` で CLI ツリーを構築し、`parse_args` のあと `_normalize_parsed_args` で共通オプションを補う。
2. `init_db()` がスキーマ版を確認し、必要なら migration と Turso 同期を行う。`completion` と `library` は DB に触れず、`sync` は版の強制検査を外して復旧経路として動く。
3. `args.func`（`main.py` の `cmd_*`。多くはここから `commands/*` を呼ぶ）が処理する。

### API 呼び出し

1. 保存済みのヘッダーを DB から読み、`HWClient` を組み立てる。
2. `HWClient.call` が `actionTs` / リクエスト ID を更新し、payload を compact JSON に直列化する。
3. `HWClient.call` が `core/signing.py` で送信するバイト列から署名を計算し、`data=` で POST する。
4. レスポンスは `HWResponse` / `ResponseStatus` に正規化し、認証切れは `HWAuthError` として CLI の終了コード 1 に写像する。

### 複数アカウント（`multi`）

1. `runner.run_all_accounts` がアカウントごとの routine をスレッドプールに投入する（並列度は `--parallel`。未指定時は `runner` 側で `HW_MAX_PARALLEL` を解決する。`multi asgard-raid` の既定は `max_parallel=1` で `HW_MAX_PARALLEL` を無視し、`--parallel` は1未満を exit 2 で拒否する。実実行では指定値（1=逐次、2以上=並列）を使い、`--dry-run` は1未満のみ拒否して常に `max_parallel=1`。他モードの実実行では `--parallel` 0以下を `resolve_max_parallel` の unbounded として扱う。dry-run 対応モードのうち `arena-watch` は実実行と同じ `--parallel` を使い、それ以外は `max_parallel=1` 固定）。
2. routine は `commands/*` を呼び、成功・失敗をアカウント単位で隔離する。
3. 最後に要約表を描画する。中断は共有キャンセルイベントで伝播する。
   - `cooperative_wait` が有効な routine（ToE / asgard-raid / arena-watch / invasion）に加え、prefix 出力を有効にした `daily` / `full` も実行中のワーカーを待って完了結果を取り込む（`[account]` 接頭辞付き stdout をワーカー終了まで維持するため、`cooperative_wait` の指定に関わらず待つ）。
   - 待機対象でない running ワーカーと pending の future は、runner 専用の pending-interrupt マーカー（`InterruptedError` サブクラス、メッセージ `interrupted by user`）として記録する。
   - `hero_raid` / `item_raid` / `hero_shopping` / `quests` / `daily_raid` は共有キャンセルイベント（`runner.is_cancelled()`）をステップ間で確認し、未送信の操作を残さないように協調停止する。
   - invasion は `battle_delay` の待機中・`hybrid` の calc ポーリング中・calc 完了後（`invasion_bossEnd` 送信前）・次の状態変更 RPC を送る前などの協調キャンセル検知点で、未送信の状態変更 RPC を残したまま `InvasionResult(interrupted=True)` を返し、partial result（wins / buys / cycles）を保持したまま要約の `⏸ Interrupted` 扱い（失敗にしない）と `run_logs` の `interrupted` フラグに反映する。
   - `asgard-raid` の規則は [asgard-raid SKILL](../.agents/skills/asgard-raid/SKILL.md) を参照:
     - 未送信 slot 前および検証関数が `None` を返した後〜再試行 `start` 送信前のキャンセルは `SKIPPED`（単体 CLI は `skipped (cancelled)`、multi サマリーは `cancelled: slot N`）で、multi の run-log では ok + `interrupted`。未確定 `end` のキャンセルは failed + `interrupted`。詳細なしの `cancelled after unresolved end` になるのは検証開始前・検証待機中（sleep 完了後）・検証 `getInfo` 前・リトライ可能経路で検証結果受領後〜検証関数が `None` を返す前までで、端末エラー（消費済み・確認不能・再試行尽き・増加）の詳細が確定した後は実原因を `cancelled after unresolved end (<detail>)` に併記する（詳細条件は [asgard-raid SKILL](../.agents/skills/asgard-raid/SKILL.md) を参照）。
     - 初回 `start` 失敗・`end` 失敗・再試行 `start` 失敗の経路自体ではキャンセル判定なし（初回 `NotAvailable` で後続 enabled slot があれば次 slot の先頭で判定され得る）。
     - pending-interrupt マーカーは ToE / Invasion / `asgard-raid` のみ ok で他モードは failed + `interrupted=true`。
     - worker `KeyboardInterrupt` は plain `InterruptedError` として扱い、`asgard-raid` は failed + `interrupted=false`、ToE / Invasion は ok + `interrupted=true`、その他モードは failed + `interrupted=false`。

## データの置き場所

| データ | 実体 | 読み書きの入口 |
| :--- | :--- | :--- |
| 認証ヘッダー・プレイヤー情報・アカウント設定・Asgard チーム | `accounts`（プレイヤー情報）/ `account_configs`（headers・設定）/ `asgard_raid_teams` | `SessionManager` / `SessionRepository` |
| 実行履歴 | `run_logs` | `core/run_log.py` |
| Web Gift カタログ・受取結果 | `web_gift` / `web_gift_claim` | `core/web_gifts.py`, `commands/web_gifts.py`, `commands/auth_server.py` |
| 戦闘ログ・チーム構成 | `battle_records` / `battle_comparisons` / `team_configs` / `team_config_heroes` | `core/battle_log.py` |
| スキーマ版 | `schema_meta` | `core/database.py` |
| Library ID 名称マスタ | `data/library.json`（git 追跡され checkout に含まれる。Turso 同期対象外。手動同期＋差分コミット） | `core/library.py`（`hw-genie library sync`） |

`data/` 内の DB・ログ・セッション等のランタイムデータは未追跡（gitignore 対象）ですが、`data/library.json` は git 追跡され checkout に含まれます。Library キャッシュは自動更新せず、必要時に手動で同期して差分をコミットします。

DB の構成、正とレプリカの関係、同期と migration は [DB スキーマ](./db/schema.html) を参照してください。`TURSO_REMOTE_ONLY=true` の真のリモート専用接続では、ローカル DB ファイルやレプリカを持たず、リモート URL 形式の `DATABASE_URL` または `TURSO_SYNC_URL` へ `sqlite+turso_remote` で直接 HTTP 接続します（`TURSO_SYNC_INTERVAL` / `TURSO_SYNC_ON_CONNECT` / `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視され、`hw-genie sync` は何もせず exit 0、`sync --rebuild` はエラー終了 exit 1）。`TURSO_REMOTE_ONLY` を付けない場合、`TURSO_SYNC_URL` またはリモート URL 形式の `DATABASE_URL` による Turso Sync レプリカ構成になり（リモート URL 形式の `DATABASE_URL` は `data/hw_genie.remote.db` の隔離レプリカを checkout ごとに pull）、`TURSO_WRITE_REMOTE=true` で書きを隔離ライターレプリカ（`<stem>.write.db`、例: `data/hw_genie.write.db`）へ分離できます（ローカル `DATABASE_URL` + `TURSO_SYNC_URL` かつ `TURSO_READ_REMOTE` 無効時のみ）。`TURSO_READ_REMOTE=true` では読み書きとも隔離レプリカ（`<stem>.remote.db`、checkout ごとに pull）を使い、リモート URL 形式の `DATABASE_URL` でも読み書きとも同じ隔離レプリカ `<stem>.remote.db` を共有します（これらの構成では `TURSO_WRITE_REMOTE` は効果を持たず、リモート URL では `TURSO_SYNC_URL` も無視されます。README「Turso Sync レプリカの利用」を参照）。

## ゲーム API とプロダクト仕様の境界

| 場所 | 主に書くこと | 重複させないこと |
| :--- | :--- | :--- |
| [docs/api/](./api/INDEX.html) | Hero Wars の RPC 仕様（メソッド名、payload、レスポンス例、未解明事項） | HW-Genie の CLI 引数・運用手順（既存の CLI 節は整理対象） |
| `README.md` / `.agents/skills/*/SKILL.md` | HW-Genie のプロダクト仕様（コマンド、引数、出力、安全ルール、実行例） | ゲーム側 RPC の詳細仕様（署名方式の要約は README の「認証方法」節にある） |
| [docs/db/schema.md](./db/schema.html) | DB のテーブル構成、migration、同期の挙動 | ゲーム API の仕様 |
| [AGENTS.md][agents] | 入口とハードルール（不変条件・検証手順） | 個別コマンドの詳細 |

新しい RPC を初めて使うときは `docs/api/` に仕様を追記し、コマンドとして公開したら `README.md` と SKILL に利用方法を書きます。同じ説明を複数の場所に増やさないでください。

## 新規コマンドを追加するとき

1. `commands/<feature>.py` にハンドラを置く。`--dry-run` では状態を変更する RPC を送らない（計画に必要な読み取りは行う）。
2. `main.py` の `_build_parser()` に葉を追加する。説明・実行例・共通オプションの付け方は既存の葉に合わせる。
3. 複数アカウントで回すなら `runner.py` に routine を追加し、`main.py` の `multi` サブパーサと `cmd_multi` にモードを登録する。
4. `src/python/tests/test_<feature>.py` を追加する。RPC のモックは `dummy_responses.py` を使う。
5. `.agents/skills/<name>/SKILL.md` を作る。frontmatter の `name` はディレクトリ名と一致させ、`description` は 20 文字以上にする（`.github/scripts/tests/test_agent_docs.py` が検証する）。作成したスキルは `README.md` の機能一覧からリンクする。
6. 新しい RPC は `docs/api/`、DB 変更は [docs/db/schema.md](./db/schema.html) と `SCHEMA_VERSION` を更新する。
7. [AGENTS.md の開発ルール][agents-dev]にある必須検証を通す。

## 関連ドキュメント

- [README][readme] — セットアップと使い方
- [AGENTS.md][agents] — 開発ルールと不変条件
- [Hero Wars RPC API](./api/INDEX.html) — ゲーム側の API 仕様
- [DB スキーマ](./db/schema.html) — テーブル構成と migration
- `.agents/skills/*/SKILL.md` — コマンド別の運用手順

[main]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/main.py
[runner]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/runner.py
[commands]: https://github.com/JoichiroAkimoto/HW-Genie/tree/main/src/python/hw_genie/commands
[client]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/client.py
[signing]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/signing.py
[session_manager]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/session_manager.py
[repository]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/repository.py
[database]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/database.py
[auth]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/auth.py
[battle_log]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/battle_log.py
[hwa_log]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/hwa_log.py
[run_log]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/run_log.py
[web_gifts]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/web_gifts.py
[shop]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/shop.py
[inventory]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/inventory.py
[consumables]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/consumables.py
[library]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/library.py
[utils]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/utils.py
[reload_schedule]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/core/reload_schedule.py
[battle_engine]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/battle/engine.py
[auth_server]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/src/python/hw_genie/commands/auth_server.py
[userscripts]: https://github.com/JoichiroAkimoto/HW-Genie/tree/main/src/userscripts
[readme]: https://github.com/JoichiroAkimoto/HW-Genie
[agents]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/AGENTS.md
[agents-dev]: https://github.com/JoichiroAkimoto/HW-Genie/blob/main/AGENTS.md#開発ルール
