---
name: db-inspect
description: HW-Genie のデータベース（Turso クラウド / ローカルレプリカ）のテーブル構造やデータを確認します。機能開発時の状態確認やデバッグに使用します。
---

# DB インスペクション (HW-Genie 版)

## 前提条件

- 本プロジェクトのルートディレクトリにいること
- `.env` に `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`、またはリモート URL 形式の `DATABASE_URL` が設定されていること（通常は既に設定済み）
- **worktree / 新規クローンで動かす場合**: `.env` は `.gitignore` 済みのため checkout に含まれない。main worktree の `.env` へのシンボリックリンクを貼るか、環境変数として注入する（`.env` が存在すると `.env` に記載された `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` が優先されるため、これらを注入で上書きするのは `.env` が無い場合のみ。`.env` に無いキーは注入可能。下記「worktree での準備」）

## DB 構成

```
Turso Cloud (hw-genie-db)  ←→  ローカルレプリカ
    　　　| 常に最新                     ↑ uv run hw-genie sync で最新化
    　　　| Turso アカウント所有者のみ       通常: data/hw_genie.db
    　　　└ turso db shell で直接アクセス可能   隔離: <stem>.remote.db（既定データは data/hw_genie.remote.db。リモートURL DATABASE_URL / TURSO_READ_REMOTE=true）
```

| テーブル | 用途 |
|----------|------|
| `accounts` | プレイヤーアカウント情報（レベル、ゴールド、エネルギー等） |
| `account_configs` | アカウント別の Key-Value 設定（認証ヘッダー、レイド状態等） |

## worktree での準備

`git worktree` の作業ツリーや新規クローンには `.env` が無いため、そのままでは
Turso 接続（sync / リモート確認）ができません。最初に `.env` を用意してください。

```bash
# worktree のルートディレクトリで実行（main worktree の .env を共有・追従する）
ln -s /path/to/main-worktree/.env .env
```

- シンボリックリンク方式は main の `.env` を共有するため、更新に自動で追従します。
  独立した設定にしたい場合は `cp` でコピーしてください（main の更新に追従しない）。
- `core/database.py` は `.env` に記載されたキーのみを `os.environ` に上書きします（`.env` 読み込み処理）。そのため symlink / コピーした `.env` が存在する場合、`.env` 記載のキー（`DATABASE_URL` / `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN` 等）はシェルから上書きしても効きません。独立した設定を使う場合は `cp` でコピーした `.env` を直接編集してください。一方、`.env` に載っていないキー（例: `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` / `TURSO_SYNC_INTERVAL`）は `.env` が存在してもシェルから注入できます。
- `.env` は `.gitignore` 済みなので、リンク/コピーしても git の差分やコミットに
  含まれません。不要になったら worktree 側で `unlink .env`（symlink のみ削除）で
  解除できます。**`rm` は使わないこと**: カレントを間違えると main の `.env`
  実体を削除してしまう恐れがあります。`cp` でコピーした場合は、解除前に
  `ls -la .env` で実ファイル（`-` 始まり）かリンク（`l` 始まり）かを必ず確認してください。
- 注意: リンク経由の書き込みは main の `.env` に反映されます（読み取り用途が基本）。
- なお、`find_pkg_root`（`core/utils.py`、`PKG_ROOT` として公開）は worktree の
  `.git` ファイル（`gitdir:` ポインタ）にも対応しているため、リンクを貼れば DB パス解決は worktree 内で正しく動きます。

## 操作方法

### 1. ローカルレプリカの確認（推奨・全員可能）

`.env` の `TURSO_SYNC_URL` / `TURSO_AUTH_TOKEN`（またはリモート URL 形式の `DATABASE_URL`）があれば、Turso CLI のセットアップなしで DB を確認できます。

**確認対象のローカル DB ファイル**: 既定のレプリカは `data/hw_genie.db`。リモート URL 形式の `DATABASE_URL` または `TURSO_READ_REMOTE=true` の隔離レプリカは一般には `<stem>.remote.db`（既定の `hw_genie.db` の場合は `data/hw_genie.remote.db`）です（両構成では読み書きとも同じ `remote.db` を共有し、`TURSO_WRITE_REMOTE` は効果を持ちません。リモート URL では `TURSO_SYNC_URL` も無視されます）。`TURSO_WRITE_REMOTE=true` の隔離ライターレプリカは、ローカル `DATABASE_URL` + `TURSO_SYNC_URL` かつ `TURSO_READ_REMOTE` 無効時のみ一般には `<stem>.write.db`（既定の `hw_genie.db` の場合は `data/hw_genie.write.db`）です。`sqlite3` で見る対象を設定に合わせて選んでください（カスタム `DATABASE_URL` の場合は `<stem>` を読み替えてください）:

```bash
# 同期してから（Turso Sync レプリカ engine が無ければ何もせず終了）
uv run hw-genie sync

# 既定のローカルレプリカ。隔離レプリカ構成では DB=data/hw_genie.remote.db にする
# （カスタム DATABASE_URL の場合は <stem>.remote.db に読み替える）
DB=data/hw_genie.db

# sqlite3 で参照
sqlite3 "$DB" "SELECT * FROM accounts;"
sqlite3 "$DB" ".tables"
sqlite3 "$DB" ".schema accounts"
```

新規 DB（レプリカ未作成）では `hw-genie sync` はスナップショットを取得するだけで、テーブルを作りません。`schema_meta` が無い場合は、任意の `hw-genie` コマンド（例: `uv run hw-genie auth --list`）を1回実行して `init_db` を通してください。

### 2. Turso クラウドを直接確認（アカウント所有者のみ）

Turso の無料プランでは、DB 作成者のアカウントでログインした場合のみアクセスできます。

```bash
# turso CLI が必要
turso db shell hw-genie-db ".schema"
turso db shell hw-genie-db "SELECT * FROM accounts;"
turso db shell hw-genie-db "SELECT * FROM account_configs WHERE account_id = 1;"
```

### 3. スキーマバージョンの確認と復旧

`schema_meta` の `version` は上記「1.」の `hw-genie sync` でローカルへ取り込みます。`hw-genie sync` は明示同期（`push()`→`pull()`）を実行し、失敗すると exit code 1 で終了します（接続時 pull の成否に依存しません）。またバージョン判定をスキップして実行されるため、他のコマンドが `SchemaVersionError` で fail closed している状態のうち、**権威値を確認できない／ローカルが古い**場合に限り復旧に使えます（保存値が新しすぎる場合はクライアント更新が必要です）。

```bash
# ローカルスナップショットのバージョン（隔離レプリカ構成では DB=data/hw_genie.remote.db。
# カスタム DATABASE_URL の場合は <stem>.remote.db に読み替える）
DB=data/hw_genie.db
sqlite3 "$DB" "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"

# 共有 DB（アカウント所有者のみ）
turso db shell hw-genie-db "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"
```

`SchemaVersionError` が出た場合はメッセージとヒントに従ってください。保存値が新しすぎる場合は HW-Genie を更新します（`hw-genie sync` では復旧しません）。共有スキーマを確認できない／ローカルが古い場合は、ネットワークを確認して `uv run hw-genie sync` を実行してから再起動します。`schema_meta` に `value` 列が無い、`key` が PRIMARY KEY でない、`key` がテキスト系（TEXT / CLOB / CHAR / VARCHAR）でも無型でもない（`INTEGER PRIMARY KEY` は rowid 別名で `datatype mismatch`）、または `value` が数値として読めない型（BLOB 等）の場合は、**共有 DB（レプリカ構成）なら `turso db shell hw-genie-db` で `schema_meta` を直してから各端末で `hw-genie sync`**、**プレーンなローカル DB ならリストアまたは再作成**を行います（[docs/db/schema.md](../../../docs/db/schema.md#スキーマバージョン)）。

### 4. 壊れた config JSON の確認（db-check）

`account_configs` の壊れた JSON 行は、読み取り時に警告付きでスキップされるため、日常操作は続行できます。壊れた行の有無と箇所は次で確認します（壊れた行が1件でもあれば exit 1）:

```bash
uv run hw-genie db-check
```

## AI エージェント向け

機能開発時の DB 確認は以下の手順で行ってください。

```bash
# 1. 最新の状態に同期（この1コマンドだけ。詳細は上記「1.」）
uv run hw-genie sync

# 確認対象: 既定 data/hw_genie.db / 隔離レプリカ(TURSO_READ_REMOTE / リモートURL DATABASE_URL)は
#           一般には <stem>.remote.db（既定データは data/hw_genie.remote.db）
#           隔離ライター(ローカルDATABASE_URL+TURSO_SYNC_URLでREAD_REMOTE無効かつWRITE_REMOTE=true)は
#           一般には <stem>.write.db（既定データは data/hw_genie.write.db）
#           ※ カスタム DATABASE_URL の場合は <stem> を読み替える
DB=data/hw_genie.db

# 2. スキーマ確認
sqlite3 "$DB" ".schema"

# 3. データ確認
sqlite3 "$DB" "SELECT * FROM accounts;"
sqlite3 "$DB" "SELECT * FROM account_configs;"

# 4. スキーマバージョン（コードの SCHEMA_VERSION と一致していれば最新）
sqlite3 "$DB" "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version';"
```

`schema_meta` の行が無い、または `schema_meta` テーブル自体が `.tables` に出ない場合は、sync が未了（`--no-sync` や sync 失敗を含む）か、隔離ライターレプリカ構成（`TURSO_WRITE_REMOTE=true`）で読み取りレプリカへの反映がまだ済んでいない可能性があります。
まず `uv run hw-genie sync` でレプリカを最新化してください（`sync` はバージョン判定をスキップするため、他のコマンドが `SchemaVersionError` で fail closed していても実行できます）。その後、任意の `hw-genie` コマンド（例: `uv run hw-genie auth --list`）で `init_db` を通します。

この SQL はローカルスナップショットの値です。他端末の更新を見るには先に `hw-genie sync` を実行してください。

スキーマ（テーブル・カラム・索引）を変更した場合は、`src/python/hw_genie/core/database.py` の `SCHEMA_VERSION` を +1 してください。一致したままにするとマイグレーションがスキップされ、既存 DB に変更が適用されません（[docs/db/schema.md](../../../docs/db/schema.md#スキーマバージョン)）。
