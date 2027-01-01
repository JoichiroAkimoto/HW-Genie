---
name: db-inspect
description: HW-Genie のデータベース（Turso クラウド / ローカルレプリカ）のテーブル構造やデータを確認します。機能開発時の状態確認やデバッグに使用します。
---

# DB インスペクション (HW-Genie 版)

## 前提条件

- 本プロジェクトのルートディレクトリにいること
- Turso 構成の DB を確認する場合は、`.env` に `TURSO_REMOTE_ONLY=true`（真のリモート専用接続。リモート URL 形式の `DATABASE_URL` または `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` が必要）または `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`（ローカルレプリカ同期。リモート URL 形式の `DATABASE_URL` でも可）が設定されていること（plain local SQLite のみの構成では設定不要で、`DATABASE_URL` のローカルファイル（既定は `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を直接参照する）
- 真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）はローカル DB ファイルを作らず Turso へ直接 HTTP 接続するため、sync(s) の枠を消費せず、`hw-genie sync` は何もせず終了（exit 0）、`sync --rebuild` はエラー終了（exit 1）する。Turso Sync レプリカ構成（ローカル `DATABASE_URL` + `TURSO_SYNC_URL`、またはリモート URL 形式の `DATABASE_URL` で `TURSO_REMOTE_ONLY` 未設定）は opt-in の experimental 構成であり、通常運用のデフォルト推奨ではない（単一マシンなら plain local SQLite、複数端末共有では `TURSO_REMOTE_ONLY=true` の真のリモート専用接続を推奨し、レプリカには新機能追加を行わず安全網のみ維持する）。Turso Sync レプリカ構成では接続時 pull・commit 時 push・明示 `sync`・`TURSO_SYNC_INTERVAL` による周期同期が Turso の sync(s) の枠を消費する。特に全量再取得の `sync --rebuild` は Turso の sync(s) の枠を大きく消費する
- **worktree / 新規クローンで動かす場合**: `.env` は `.gitignore` 済みのため checkout に含まれない。linked worktree では `./scripts/setup_worktree.sh` を実行するか main worktree の `.env` へのシンボリックリンクを張る。新規クローンでは `.env.example` から `.env` を作成するか環境変数として注入する（`.env` が存在すると `.env` に記載された `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` が優先されるため、これらを注入で上書きするのは `.env` が無い場合のみ。`.env` に無いキーは注入可能。下記「worktree / 新規クローンでの準備」）

## DB 構成

```
Turso Cloud (hw-genie-db)  ←→  ローカルレプリカ
    　　　| 常に最新                     ↑ uv run hw-genie sync で最新化
    　　　| Turso アカウント所有者のみ       パスは設定により異なる（下記「確認対象のローカル DB ファイル」参照）
    　　　└ turso db shell で直接アクセス可能   通常: data/hw_genie.db（既定）
```

`TURSO_REMOTE_ONLY=true` の真のリモート専用接続ではローカルレプリカを持たず、Turso Cloud へ直接アクセスします（`uv run hw-genie sync` は不要・何もせず終了、`sync --rebuild` はエラー終了）。

| テーブル | 用途 |
|----------|------|
| `accounts` | プレイヤーアカウント情報（レベル、ゴールド、エネルギー等） |
| `account_configs` | アカウント別の Key-Value 設定（認証ヘッダー、レイド状態等） |

## worktree / 新規クローンでの準備

- **linked worktree**: 作業ツリーには `.env` が無いため、worktree のルートで `./scripts/setup_worktree.sh` を実行するか、main worktree の `.env` に symlink を張ってください。セットアップ手順と注意点は [README の worktree での開発](../../../README.md#worktree-での開発) を参照してください。
- **新規クローン**: リポジトリルートで `.env.example` をコピーして `.env` を作成するか、必要な環境変数（`TURSO_REMOTE_ONLY` / `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` またはリモート URL 形式の `DATABASE_URL`）をシェルから注入してください。手順は [README のクイックスタート](../../../README.md#クイックスタート) を参照してください。
- `core/database.py` は `.env` に記載されたキーのみを `os.environ` に上書きします（`.env` 読み込み処理）。そのため symlink / コピーした `.env` が存在する場合、`.env` 記載のキー（`DATABASE_URL` / `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` / `TURSO_REMOTE_ONLY` 等）はシェルから上書きしても効きません。独立した設定を使う場合は `--copy-env` または `cp` でコピーした `.env` を直接編集してください。一方、`.env` に載っていないキー（例: `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` / `TURSO_SYNC_INTERVAL`）は `.env` が存在してもシェルから注入できます。
- `find_pkg_root`（`core/utils.py`、`PKG_ROOT` として公開）は worktree の `.git` ファイル（`gitdir:` ポインタ）にも対応しているため、リンクを貼れば DB パス解決は worktree 内で正しく動きます。

## 操作方法

### 1. ローカル DB（Turso Sync レプリカ / plain local SQLite）の確認（推奨・全員可能）

`.env` の `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`（またはリモート URL 形式の `DATABASE_URL`）があれば、Turso CLI のセットアップなしで DB を確認できます。plain local SQLite のみの構成では Turso 設定は不要で、既定の `DATABASE_URL` では `data/hw_genie.db` を、カスタム `DATABASE_URL` ではそのパスをそのまま参照します（`uv run hw-genie sync` は何もせず終了します）。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）ではローカル DB ファイルを持たないためローカル `sqlite3` では確認できず、下記「2. Turso クラウドを直接確認」の `turso db shell` 等で直接確認します（`uv run hw-genie sync` は何もせず終了、`sync --rebuild` はエラー終了します）。

**確認対象のローカル DB ファイル**: plain local SQLite では `DATABASE_URL` のローカルファイル自体（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を参照する。ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成（`TURSO_READ_REMOTE` 無効）でも同じくそのローカルファイル（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を参照する。レプリカ構成のパスは設定で異なります（`TURSO_REMOTE_ONLY=true` はローカル DB ファイルを持ちません）:

- `TURSO_REMOTE_ONLY=true`: ローカル DB ファイルなし（`DATABASE_URL` のローカルパスやレプリカファイルは作られません）。`turso db shell` 等でクラウドを直接確認します。
- リモート URL 形式の `DATABASE_URL`（`TURSO_REMOTE_ONLY` 未設定）: 常に `data/hw_genie.remote.db`（カスタム `DATABASE_URL` のパスは反映されません。`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視されます）。
- `TURSO_READ_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成で `<stem>.remote.db`（既定 `data/hw_genie.remote.db`）。`TURSO_SYNC_URL` 未設定時は警告を出してローカルファイルにフォールバックします（リモート URL 形式の `DATABASE_URL` 使用時を除く）。
- ローカル `DATABASE_URL` + `TURSO_SYNC_URL`（`TURSO_READ_REMOTE` 無効）: そのローカルファイル自体（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）。
- `TURSO_WRITE_REMOTE=true`: ローカル `DATABASE_URL` + `TURSO_SYNC_URL` かつ `TURSO_READ_REMOTE` 無効時のみ書き込み用に `<stem>.write.db`（既定 `data/hw_genie.write.db`。リモート URL 形式の `DATABASE_URL` 使用時を除く）。

リモート URL 形式の `DATABASE_URL` 構成（常に `data/hw_genie.remote.db`）と、`TURSO_SYNC_URL` 設定時の `TURSO_READ_REMOTE=true` 構成（ローカル `DATABASE_URL` の `<stem>.remote.db`）では読み書きとも同じ `remote.db` を共有し、`TURSO_WRITE_REMOTE` は効果を持ちません（リモート URL では `TURSO_SYNC_URL` も無視されます）。`sqlite3` で見る対象を設定に合わせて選んでください（`<stem>` の読み替えはローカル `DATABASE_URL` + `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` の経路にのみ適用され、リモート URL 形式の `DATABASE_URL` には適用されません）:

> **警告**: Turso Sync レプリカを stdlib `sqlite3` で書き込み・変更（`UPDATE` / `DELETE` / DDL / `PRAGMA` によるスキーマ変更や修復・ダウングレードを含む）しないでください。pyturso の同期 WAL 状態と競合してレプリカを破損・stale にします。共有 DB のスキーマ修復は `turso db shell hw-genie-db` で行い、Turso Sync レプリカ構成では各端末で `uv run hw-genie sync` を実行します（真のリモート専用接続 `TURSO_REMOTE_ONLY=true` ではローカルレプリカがないため sync 不要です）。ローカル Turso Sync レプリカの破損・stale からの復旧は `uv run hw-genie sync --rebuild` を使います（真のリモート専用接続ではエラー終了し対象外）。`sqlite3` は読み取り専用の確認手段としてのみ使い、他プロセスがレプリカを使用していないときに実行してください（plain local SQLite だけは直接編集の対象です）。

```bash
# 同期してから（Turso Sync レプリカ engine が無ければ何もせず終了。plain local SQLite / TURSO_REMOTE_ONLY=true も対象外。TURSO_REMOTE_ONLY=true で sync --rebuild はエラー終了）
uv run hw-genie sync

# 確認対象のローカル DB ファイル（設定により異なる）:
#   TURSO_REMOTE_ONLY=true: ローカル DB ファイルなし（下の「2. Turso クラウドを直接確認」を参照）
#   リモート URL DATABASE_URL: 常に data/hw_genie.remote.db
#   ローカル DATABASE_URL + TURSO_SYNC_URL（TURSO_READ_REMOTE 無効）: そのローカルファイル自体（既定 data/hw_genie.db）
#   TURSO_READ_REMOTE=true: ローカル DATABASE_URL + TURSO_SYNC_URL 構成で <stem>.remote.db（未設定時は警告してローカルファイルにフォールバック。リモート URL DATABASE_URL では無視）
#   TURSO_WRITE_REMOTE=true: ローカル DATABASE_URL + TURSO_SYNC_URL かつ TURSO_READ_REMOTE 無効時のみ <stem>.write.db（リモート URL DATABASE_URL では無視）
#   <stem> の読み替えはローカル DATABASE_URL の TURSO_READ_REMOTE / TURSO_WRITE_REMOTE 経路のみ（リモート URL には適用しない）
DB=data/hw_genie.db

# sqlite3 で参照（読み取りのみ。書き込み・スキーマ変更は禁止）
sqlite3 "$DB" "SELECT * FROM accounts;"
sqlite3 "$DB" ".tables"
sqlite3 "$DB" ".schema accounts"
```

新規 DB（レプリカ未作成）では `hw-genie sync` はスナップショットを取得するだけで、テーブルを作りません。`schema_meta` が無い場合は、任意の `hw-genie` コマンド（例: `uv run hw-genie auth --list`）を1回実行して `init_db` を通してください。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）でも同じく任意のコマンドで `init_db` がクラウドにスキーマを作成・migration します（`hw-genie sync` は不要）。

### 2. Turso クラウドを直接確認（アカウント所有者のみ）

Turso の無料プランでは、DB 作成者のアカウントでログインした場合のみアクセスできます。

```bash
# turso CLI が必要
turso db shell hw-genie-db ".schema"
turso db shell hw-genie-db "SELECT * FROM accounts;"
turso db shell hw-genie-db "SELECT * FROM account_configs WHERE account_id = 1;"
```

### 3. スキーマバージョンの確認と復旧

`schema_meta` の `version` は上記「1.」の `hw-genie sync` でローカルへ取り込みます。`hw-genie sync` は明示同期（非空レプリカは `push()`→`pull()`、空/未作成レプリカは bootstrap の `pull()`→`push()`）を実行し、失敗すると exit code 1 で終了します（接続時 pull の成否に依存しません）。またバージョン判定をスキップして実行されるため、他のコマンドが `SchemaVersionError` で fail closed している状態のうち、**権威値を確認できない／ローカルが古い**場合に限り復旧に使えます（保存値が新しすぎる場合はクライアント更新が必要です）。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）では `schema_meta` はクラウド側を直接読み書きするため `hw-genie sync` は不要で、`turso db shell hw-genie-db` で直接確認します。

ローカル Turso Sync レプリカの pull が `unable to checkpoint synced portion of WAL` や `frame_watermark ... is smaller than WAL backfill amount ...` で恒久失敗する（stale replica）場合、または pyturso が b-tree / freelist 破損（`database disk image is malformed`、`freelist leaf page 13406 is in use by a b-tree`、`2nd reference to page 13406`、`parent should have a rightmost pointer` 等。corrupt replica）を検知した場合は、`hw-genie sync --rebuild` で embedded replica とサイドカーを `*.stale-replica.bak` へ退避し、空レプリカから再 bootstrap します（plain local SQLite と真のリモート専用接続 `TURSO_REMOTE_ONLY=true` は対象外。バックアップ先は出力に表示されます。`<path>-info.lock` は退避対象外なので、実行前に他プロセスを停止してください）。

`--rebuild` のバックアップは `<source.name>.stale-replica.bak` を世代 0、`.1`, `.2` … を以降の世代として、設定済みレプリカファイルごとに `HW_SYNC_BACKUP_KEEP`（既定 3、0 以下で削除無効、不正値は 3）件だけを残し、古いものを best-effort で自動削除します（保持順は `mtime` が新しい順、同一 `mtime` は世代番号が大きい方、`stat` 失敗時は世代番号降順。削除失敗時は警告して rebuild 継続）。無関係なファイルやロックファイルは削除しません。手動で古いバックアップを整理する場合は、他プロセスを停止してから `rm data/*.stale-replica.bak*` のように削除します。破損検知はエラー駆動で、起動ごとの `PRAGMA quick_check` は実行しません（走査コストと破損 b-tree でのネイティブパニック回避のため）。pyturso は `>=0.9.0rc13,<0.10.0` 制約で `0.9.0rc13` を継続使用し、上流 0.9.x 修正と整合性・回帰テストを確認してから更新します。

```bash
# ローカルスナップショットのバージョン（確認対象パスは上記「1.」の設定別条件と同じ。
# TURSO_REMOTE_ONLY=true はローカルファイルなし、下の turso db shell で直接確認。
# リモート URL DATABASE_URL は常に data/hw_genie.remote.db、
# TURSO_READ_REMOTE=true + TURSO_SYNC_URL はローカル DATABASE_URL の <stem>.remote.db）
DB=data/hw_genie.db
sqlite3 "$DB" "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"

# 共有 DB（アカウント所有者のみ）
turso db shell hw-genie-db "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"
```

`SchemaVersionError` が出た場合はメッセージとヒントに従ってください。保存値が新しすぎる場合は HW-Genie を更新します（`hw-genie sync` では復旧しません）。共有スキーマを確認できない／ローカルが古い場合は、ネットワークを確認して `uv run hw-genie sync` を実行してから再起動します（真のリモート専用接続では sync 不要）。`schema_meta` に `value` 列が無い、`key` が PRIMARY KEY でない、`key` がテキスト系（TEXT / CLOB / CHAR / VARCHAR）でも無型でもない（`INTEGER PRIMARY KEY` は rowid 別名で `datatype mismatch`）、または `value` が数値として読めない型（BLOB 等）の場合は、**共有 DB（Turso Sync レプリカ構成）なら `turso db shell hw-genie-db` で `schema_meta` を直してから各端末で `hw-genie sync`**、**真のリモート専用接続なら `turso db shell hw-genie-db` で直して再起動（sync 不要）**、**plain local SQLite ならリストアまたは再作成**を行います（[docs/db/schema.md](../../../docs/db/schema.md#スキーマバージョン)）。

### 4. 壊れた config JSON の確認（db-check）

`account_configs` の壊れた JSON 行は、読み取り時に警告付きでスキップされるため、日常操作は続行できます。壊れた行の有無と箇所は次で確認します（壊れた行が1件でもあれば exit 1）:

```bash
uv run hw-genie db-check
```

## AI エージェント向け

機能開発時の DB 確認は以下の手順で行ってください。

```bash
# 1. 最新の状態に同期（この1コマンドだけ。詳細は上記「1.」）
#    TURSO_REMOTE_ONLY=true では sync 不要（何もせず終了。sync --rebuild はエラー終了）で、クラウドを直接確認する
uv run hw-genie sync

# 確認対象: 既定 / ローカル DATABASE_URL + TURSO_SYNC_URL（TURSO_READ_REMOTE 無効）はそのローカルファイル自体（既定 data/hw_genie.db）
#           TURSO_REMOTE_ONLY=true はローカル DB ファイルなし（turso db shell 等でクラウドを直接確認）
#           リモート URL DATABASE_URL は常に data/hw_genie.remote.db
#           TURSO_READ_REMOTE=true はローカル DATABASE_URL + TURSO_SYNC_URL 構成で <stem>.remote.db（未設定時は警告してローカルファイルにフォールバック。リモート URL DATABASE_URL では無視）
#           TURSO_WRITE_REMOTE=true はローカル DATABASE_URL + TURSO_SYNC_URL かつ TURSO_READ_REMOTE 無効時のみ <stem>.write.db（リモート URL DATABASE_URL では無視）
#           ※ <stem> の読み替えはローカル DATABASE_URL の TURSO_READ_REMOTE / TURSO_WRITE_REMOTE 経路のみ（リモート URL には適用しない）
DB=data/hw_genie.db

# 2. スキーマ確認（参照のみ。Turso Sync レプリカへの書き込み・スキーマ変更は禁止）
sqlite3 "$DB" ".schema"

# 3. データ確認
sqlite3 "$DB" "SELECT * FROM accounts;"
sqlite3 "$DB" "SELECT * FROM account_configs;"

# 4. スキーマバージョン（コードの SCHEMA_VERSION と一致していれば最新）
sqlite3 "$DB" "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"
```

`schema_meta` の行が無い、または `schema_meta` テーブル自体が `.tables` に出ない場合は、sync が未了（`--no-sync` や sync 失敗を含む）か、隔離ライターレプリカ構成（`TURSO_WRITE_REMOTE=true`）で読み取りレプリカへの反映がまだ済んでいない可能性があります。
まず `uv run hw-genie sync` でレプリカを最新化してください（`sync` はバージョン判定をスキップするため、他のコマンドが `SchemaVersionError` で fail closed していても実行できます）。その後、任意の `hw-genie` コマンド（例: `uv run hw-genie auth --list`）で `init_db` を通します。真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）では `sync` 不要で、任意の `hw-genie` コマンドが `init_db` をクラウドへ直接適用します。

この SQL はローカルスナップショットの値です。他端末の更新を見るには先に `hw-genie sync` を実行してください（真のリモート専用接続では常にクラウドの最新値を直接読みます）。Turso Sync レプリカの修復・スキーマ変更は `turso db shell hw-genie-db` と `hw-genie sync`、破損・stale 時は `hw-genie sync --rebuild` を使い、stdlib `sqlite3` で書き換えないでください。

スキーマ（テーブル・カラム・索引）を変更した場合は、`src/python/hw_genie/core/database.py` の `SCHEMA_VERSION` を +1 してください。一致したままにするとマイグレーションがスキップされ、既存 DB に変更が適用されません（[docs/db/schema.md](../../../docs/db/schema.md#スキーマバージョン)）。
