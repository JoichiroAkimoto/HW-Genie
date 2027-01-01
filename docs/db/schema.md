---
layout: page
title: Database Schema
description: HW-Genie のデータベース構成と各テーブルの説明
---

# Database Schema

HW-Genie のデータベース構成と各テーブルの説明です。

## 概要

| 項目 | 値 |
|------|-----|
| DB エンジン | SQLite (Turso Sync レプリカ同期 / turso-serverless 直接リモート接続対応) |
| ファイル | `data/hw_genie.db`（既定。パスは構成により異なる: ローカル `DATABASE_URL` はそのパス、リモート URL 形式は常に `data/hw_genie.remote.db`、`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は `<stem>.remote.db` / `<stem>.write.db`。真のリモート専用接続 `TURSO_REMOTE_ONLY=true` はローカル DB ファイルを持たない。詳細は本文参照） |
| クラウド | Turso `hw-genie-db`（opt-in） |
| ORM | SQLAlchemy 2.x |

真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）は、ローカル DB ファイルやレプリカを持たずに Turso へ直接 HTTP 接続（`sqlite+turso_remote`）する opt-in 構成です。リモート URL 形式の `DATABASE_URL`、またはローカル `DATABASE_URL` + `TURSO_SYNC_URL` を接続先として指定します。`TURSO_SYNC_INTERVAL` / `TURSO_SYNC_ON_CONNECT` / `TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` は無視されます。`hw-genie sync` は何もせず終了（exit 0）し、`hw-genie sync --rebuild` はローカル Turso Sync レプリカがないためエラー終了（exit 1）します。スキーマはリモート HTTP 接続で読み取り・migration・`schema_meta` 更新が直接行われます。

Turso Sync レプリカ構成（ベース構成: ローカル `DATABASE_URL` + `TURSO_SYNC_URL`、またはリモート URL 形式の `DATABASE_URL` で `TURSO_REMOTE_ONLY` 未設定）は opt-in の experimental 構成であり、通常運用のデフォルト推奨ではありません（新機能追加は行わず、破損検知・復旧案内・バックアップ管理を既存利用者向けの安全網として維持します）。`TURSO_READ_REMOTE` / `TURSO_WRITE_REMOTE` はローカル `DATABASE_URL` + `TURSO_SYNC_URL` 構成に付ける修飾設定で、リモート URL 形式の `DATABASE_URL` では無視されます。接続時 pull・commit 時 push・明示 `sync`・`TURSO_SYNC_INTERVAL` による周期同期は Turso の sync(s) の枠と転送量を消費します。特に全量再取得を行う `sync --rebuild` は Turso の sync(s) の枠と転送量を大きく消費します。単一マシンでは plain local SQLite、複数端末共有では真のリモート専用接続または用途を踏まえた opt-in レプリカ構成を選んでください。

## スキーマバージョン

`src/python/hw_genie/core/database.py` の `SCHEMA_VERSION` が現在のスキーマ版です。`schema_meta` テーブルの `key='version'` 行に保存され、`TURSO_SYNC_URL` またはリモート URL 形式の `DATABASE_URL` が設定されている場合は通常の DML として Turso（クラウド側）と同期されるため、同期した端末間で共有されます（plain local SQLite のみの場合はローカル DB のみ）。`TURSO_REMOTE_ONLY=true` の場合はローカル DB ファイルを持たず、`sqlite+turso_remote` の HTTP 接続でクラウドの `schema_meta` を直接読み書きします。`TURSO_WRITE_REMOTE=true` のように書き込み engine が隔離ライターレプリカ（`<stem>.write.db`）を使う構成では、版はそのレプリカから commit 時に primary へ push され、読み取りレプリカは post-sync の pull で受け取ります。

真のリモート専用接続（`TURSO_REMOTE_ONLY=true`）ではローカル DB ファイルを作らず、`init_db` はリモート HTTP 接続で `schema_meta` の版を読み取り、必要ならクラウドへ migration DDL と版の更新を直接実行します。`hw-genie sync` は何もせず終了（exit 0）し、`hw-genie sync --rebuild` はローカル Turso Sync レプリカがないためエラー終了（exit 1）します。以下のローカルファイル・レプリカ同期・`--rebuild`・ダウングレード復旧の説明は plain local SQLite および opt-in の Turso Sync レプリカ構成に適用されます。

```sql
select CAST(value AS INTEGER) from schema_meta where key='version';
```

`init_db` は最初の読み取りより前に、ローカル DB の親ディレクトリ（`data/` 等）を作成します（新規 clone でも `unable to open database file` にならないため）。そのうえで起動時に次の判定を一度だけ行います。

1. 対象 engine のローカル値で判定します。plain local SQLite / Turso Sync レプリカはその**ファイル**から読みます。**レプリカのファイルが未作成の場合は version 0 ではなく「不明」として扱い**、同期を要求します（plain local SQLite は新規作成して migration します）。`schema_meta` の形は、版を読むのと同じ接続で `PRAGMA table_info` を実行して検証します。往復を減らすため正常時は版の SELECT 1回だけですが、**migration に進む値（不明・0・`SCHEMA_VERSION` 未満）のときは必ず検証**し、成功した結果は engine ごとにキャッシュします。stale な非ゼロ版でも形状が不正なら migration を実行せず停止します（不正なまま migration → UPSERT 失敗 → 毎起動 migration のループを防ぐため）。`key` / `value` があり、**PRIMARY KEY が `key` 1列だけ**（`PRIMARY KEY (key, value)` のような複合 PK は `ON CONFLICT(key)` が失敗するため不可）、`key` が**テキスト系（TEXT / CLOB / CHAR / VARCHAR）または無型**（`INTEGER PRIMARY KEY` は rowid 別名になり `'version'` の INSERT が `datatype mismatch` で失敗するため不可。`INT` / `REAL` / `BLOB` なども不可）、`value` が `CAST` で数値として読める型（TEXT / INTEGER / REAL など。無型も可。BLOB は不可）であれば有効です。`key` / `value` 以外に **`NOT NULL` かつデフォルト無しの列**があると版の INSERT が失敗するため、これも形状エラーです。列名は大文字小文字を区別しません。欠落・PK 不一致・型異常・追加 `NOT NULL` 列は `SchemaVersionError` にします。
2. **レプリカ／ローカルファイルの全 engine が `SCHEMA_VERSION` と一致**: 高速パス。`create_all` と `_apply_light_migrations` をスキップし、権威値の読み取りもレプリカの同期も行いません。**この判定はローカル値だけを見るため、レプリカのローカル値が一致していれば primary が新しい版に上がっていても検出されません**（接続時 pull で新しいスキーマを引き込むと、旧コードが動く窓があり、**その1コマンドでは読み書きが失敗し得ます**）。**ローカルファイルを持つ engine が 1 つ以上ある構成**では、ローカルファイルを持たない engine の読み取り値が `None` の場合に「版を確認できない。ローカルスナップショットを信頼する」旨を warning に出します。**ローカルファイルを持たない構成**では全 engine が一致する場合だけ高速パスで、`None` はここを通らず手順 4 の fail closed になります。
3. **既知の値に `SCHEMA_VERSION` より新しいものがある**（全 engine とも）: このクライアントが古いため、migration の前に **`SchemaVersionError`（`RuntimeError` の派生）で起動を止めます**。メッセージには該当 engine の DB パスまたは接続先が入り、ヒントには「HW-Genie を更新する（または一致する DB を復元する）」と表示されます。
4. **1つでも一致しない**: 手順1で読んだ値をそのまま権威値として使います（別の書き込み engine があればその engine、同一なら読み取り engine の値。通常経路では各 engine を1回だけ読み、pre-sync 後の再読と不明時の再読を除きます）。ローカルファイルを持たない engine も同じく手順1の読み取り値を使います。
   - 権威値を読む前に、**version_engine が Turso Sync レプリカの場合だけ**明示同期（非空レプリカは `push()`→`pull()`、空/未作成レプリカは bootstrap の `pull()`→`push()`）を実行してローカルスナップショットを最新化します。新規接続時の自動 pull には依存せず、プールが空でも必ず明示同期します（明示同期の間は自動 pull/push を止めるため、1回の呼び出しで二重に同期しません）。plain local SQLite は同期しません。他のレプリカは書き込み後の同期に任せ、二重同期しません。
   - sync 後はローカル値を読み直し、`SCHEMA_VERSION` に一致した engine は migration をスキップします。
   - **pre-read sync が失敗し、ローカル値が `SCHEMA_VERSION` と異なる場合**は、stale なローカルへ migration を実行せず **`SchemaVersionError`（fail closed）で起動を止めます**。sync 失敗はネットワーク確認と `hw-genie sync` 後の再起動を促し、`--no-sync` の場合は「sync が無効（--no-sync）でローカルが古い」と区別したメッセージにします。
   - 権威値が読めない（`None`）ときは、ローカル値と権威値を1回ずつ再読して同じ判定をやり直します。それでも不明で、**version engine がローカルファイルを持たない場合は、レプリカの有無に関係なく `SchemaVersionError`** にします（版を知らずに共有 DB へ DDL を適用しないため）。このときのヒントは `hw-genie sync` ではなく**接続の確認**を促します。ローカルファイルを持つ **plain local SQLite engine** なら、ローカルスナップショットを根拠に migration を続けます。**Turso Sync レプリカはローカルファイルがあっても版が `None` なら live connection で再読し、それでも `None` なら `SchemaVersionError`（fail closed）**にします。
   - 権威値 **> `SCHEMA_VERSION`**: このクライアントが古いため、**`SchemaVersionError` で起動を止めます**（HW-Genie のアップグレードが必要）。
   - 権威値 == `SCHEMA_VERSION`: **別の書き込み engine が隔離ライターレプリカの場合**は migration も版の書き込みもしません（stale な読み取りレプリカだけを書き込み後の同期で追随させます）。書き込み engine が読み取りと同じレプリカの場合は、ローカル値が古い engine だけを migration します（権威値が一致しているため版は書きません）。
   - 権威値 < `SCHEMA_VERSION` または不明（ローカルファイル engine）: ローカル値が `SCHEMA_VERSION` と異なる engine だけ migration を実行し、成功後に新しい版を書き込みます。

バージョンは権威側（別の書き込み engine があればそちら、なければ読み取り engine）へ、**権威値が `<` または不明のときだけ**書き込みます（既に一致していれば書きません）。UPSERT は保存値を引き上げる方向にのみ更新し（NULL は 0 扱い）、古いクライアントが新しい版を巻き戻すことはありません。最新値のときは no-op です。権威側への書き込みが失敗した場合は warning を出し、次回起動で権威値が古い/不明のままなら migration が再実行されます。書き込み後、**ローカルファイルを持つ他のレプリカ engine をそれぞれ1回明示同期**して新しい行を取り込みます。`TURSO_WRITE_REMOTE=true` の構成で post-sync が失敗した場合、または同期後もレプリカが `SCHEMA_VERSION` でない場合は、**warning ではなく `SchemaVersionError` で起動を止めます**（`hw-genie sync` を促します）。単一レプリカ構成など post-sync が書き込み後の追随だけの場合は、失敗してもデータは失われず次回起動まで遅延する旨を warning で出します。

`TURSO_WRITE_REMOTE=true` で version_engine が隔離ライターレプリカのときは、migration は version_engine だけで行い、読み取りレプリカは post-sync に任せます。**レプリカをローカルで migration するフォールバックは行いません**。`--no-sync` で stale なレプリカがある場合は migration せず `SchemaVersionError`（`hw-genie sync` を要求）にします。未作成のレプリカも同様です。

`TURSO_SYNC_ON_CONNECT=false`（`--no-sync`）はローカル優先の明示モードです。このときはレプリカの明示同期（起動前・バージョン書き込み後とも）を行わず、**そのレプリカについては権威値の検証も行われません**（ローカル値だけで migration を判定します）。隔離ライターレプリカ構成では、その engine 経由の権威読みは行われます。ただし**レプリカ構成で同期が成立せず、ローカル値が `SCHEMA_VERSION` と異なる場合は fail closed**（migration を実行せず `SchemaVersionError`）になります。事前に `hw-genie sync` で最新化してから使ってください。なお `--no-sync` は dry-run には適用されません（dry-run は書き込みが無いため、接続時 pull で最新のレプリカを読みます）。

sync に失敗した場合、権威値が実際より古い可能性があります。レプリカ構成で同期が成立せずローカル値が現在の版と異なる場合、`init_db` は migration を実行せず `SchemaVersionError` で停止します（fail closed）。plain local SQLite ではローカル migration を実行し、DDL は `IF NOT EXISTS` / 重複許容です。

ローカル Turso Sync レプリカの WAL が `unable to checkpoint synced portion of WAL` や `frame_watermark ... is smaller than WAL backfill amount ...` で固まり pull が恒久失敗する（stale replica）場合、`hw-genie sync` では復旧できません（真のリモート専用接続 `TURSO_REMOTE_ONLY=true` はローカルレプリカを持たないため対象外）。また pyturso がローカルレプリカの b-tree / freelist 破損を検知すると、`freelist leaf page 13406 is in use by a b-tree`、`database disk image is malformed`、`2nd reference to page 13406`（例: `Tree 8 page 8 cell 0: 2nd reference to page 14096`）、`parent should have a rightmost pointer` などのエラー（corrupt replica）が発生します。どちらも `hw-genie sync --rebuild` で embedded replica とサイドカーを `*.stale-replica.bak` へ退避し、空レプリカから再 bootstrap します（plain local SQLite は対象外）。明示 `sync` では stale/corrupt のエラーメッセージと `hw-genie sync --rebuild` の案内を表示して exit code 1 になり、接続時 pull や commit 時 push など best-effort 同期では警告を出してローカルキャッシュで継続します。plain local SQLite の破損は `hw-genie sync --rebuild` の対象ではなく、バックアップから復元するか DB ファイルを作り直します。`<path>-info.lock` はロック保持用で退避せず、実行前に他プロセスを停止してください。

`--rebuild` のバックアップは `<source.name>.stale-replica.bak` を世代 0、`.1`, `.2` … を以降の世代として数え、設定済みの各レプリカファイルごとに `mtime` が新しい順（同一 `mtime` は世代番号が大きい方、`stat` 失敗時は世代番号の降順にフォールバック）で `HW_SYNC_BACKUP_KEEP`（既定 3、0 以下で削除無効、不正値は 3）件だけを残して古いものを自動削除します。削除は best-effort（`OSError` 時は警告して rebuild 継続）で、対象は設定済みレプリカの正確なファイル名と世代パターンに一致するファイルのみです。無関係なファイルや `<path>-info.lock` は削除しません。手動整理は他プロセスを停止してから `rm data/*.stale-replica.bak*` のように行います。

ローカル Turso Sync レプリカを stdlib `sqlite3` で操作・変更（スキーマ修復やダウングレードを含む）してはいけません。スキーマ修復やダウングレードは共有 Turso DB を `turso db shell hw-genie-db` で修正し、各端末で `hw-genie sync` を実行します。stdlib `sqlite3` での直接編集は plain local SQLite のみに許可され、Turso Sync レプリカは対象外です。起動ごとの `PRAGMA quick_check` は実行しません（全ページ走査のコストと、破損 b-tree でのネイティブパニックのリスクを避けるため）。破損検知はエラー駆動です。設定済みの Turso Sync レプリカで stale/corrupt エラーを検知したら `hw-genie sync --rebuild` を案内し、plain local SQLite の破損ではバックアップから復元するか DB ファイルを作り直すよう案内します。pyturso の依存制約は `>=0.9.0rc13,<0.10.0` で、現時点では `0.9.0rc13` を継続使用します。上流 `tursodatabase/turso` の 0.9.x 修正リリースおよび freelist / b-tree 破損の追跡を確認し、整合性・回帰テストを検証したうえでアップグレードします。

`hw-genie sync` で復旧できるのは、**権威値を確認できない／ローカルが古い**場合です（ネットワーク回復後に再起動）。保存値が `SCHEMA_VERSION` より**新しすぎる**場合はクライアント側が古いので、sync では直らず **HW-Genie の更新が必要**です。

判定は起動時のみです。sync 直後や同一プロセス内で再判定はされないため、長命プロセス（auth-server 等）はスキーマ変更後に再起動が必要です。

保証範囲は構成で異なります。読み書きが同一のローカルレプリカなら「バージョン書き込み→同一ファイルへの反映と commit 時 push」まで、`TURSO_WRITE_REMOTE=true` の隔離ライターレプリカ構成なら「ライターへの書き込みと commit 時 push→読み取りレプリカの post-sync pull」までを `init_db` が行い、post-sync の失敗は `SchemaVersionError` にします。`--no-sync` または同期失敗時にレプリカが現在の版でなければ migration を実行せず fail closed です（次回 `hw-genie sync` 後に再起動してください）。plain local SQLite のみの構成ではローカル migration がそのまま適用されます。

ダウングレードは非対応です。`SCHEMA_VERSION` を下げると、保存値の方が新しいため通常の起動は `SchemaVersionError` で止まります。`hw-genie sync` は**バージョン判定をスキップして実行できる**ため、復旧手順はこれを前提にします。共有 DB は `turso db shell hw-genie-db`、plain local SQLite のみローカル DB ファイル（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を `sqlite3` で `schema_meta` の `version` を下げ、Turso Sync レプリカ構成では各端末で `hw-genie sync` を実行してから起動し直してください（真のリモート専用接続 `TURSO_REMOTE_ONLY=true` では sync 不要で、共有 DB を修正して再起動します。Turso Sync レプリカは stdlib `sqlite3` で直接編集せず、共有 DB を修正します。共有 DB を直さずローカルレプリカだけを下げると、sync で新しい値に戻ります）。sync は「確認不能／古いローカル」の復旧手段であり、保存値が新しすぎる場合はクライアント更新が必要です。

`schema_meta` が存在するのに `key` / `value` 列が無い、PRIMARY KEY が `key` 1列だけでない（複合 PK を含む）、`key` がテキスト系でも無型でもない（`INTEGER PRIMARY KEY` は rowid 別名で `datatype mismatch`、BLOB 等も不可）、`value` が数値として読めない型（BLOB）、または `key` / `value` 以外に `NOT NULL` かつデフォルト無しの列がある異常形は、毎起動 migration を繰り返す恒久ループや INSERT 失敗を避けるため、**`SchemaVersionError` で起動を止めます**（`value` は `CAST` で読むため INTEGER 等も有効です）。復旧手順:

1. 該当 DB をリストアする。
2. リストアできない場合は、異常な `schema_meta` を持つ DB で作り直す。共有 DB（レプリカ構成の Turso）は `turso db shell hw-genie-db`、plain local SQLite のみローカル DB ファイル（既定 `data/hw_genie.db`、カスタム `DATABASE_URL` ではそのパス）を `sqlite3` で実行する（Turso Sync レプリカは stdlib `sqlite3` で編集せず共有 DB を直す。既存の版情報は失われるため、必要なら手動で `version` 行を再作成する）。

```sql
DROP TABLE schema_meta;
CREATE TABLE schema_meta (key VARCHAR PRIMARY KEY NOT NULL, value VARCHAR NOT NULL);
-- 必要なら（'3' は現在の `SCHEMA_VERSION`。コードの値を確認すること）:
-- INSERT INTO schema_meta(key, value) VALUES('version', '3');
```

共有 DB を直した場合は、Turso Sync レプリカ構成では各端末で `hw-genie sync` を実行してから起動し直してください（真のリモート専用接続 `TURSO_REMOTE_ONLY=true` では sync 不要で、そのまま起動し直します）。plain local SQLite は作り直してから起動すれば、`init_db` が `schema_meta` と各テーブルを作成します（バックアップからリストアできる場合はそちらを優先してください）。Turso Sync レプリカは `sqlite3` で修復・編集せず、共有 DB の修正と `hw-genie sync`、または破損・stale 時は `hw-genie sync --rebuild` で復旧してください。

`key='version'` 行が無ければ、次回起動時の `init_db` が現在の `SCHEMA_VERSION` で作成します。

`SchemaVersionError` の CLI ヒントは原因別です。保存値が新しすぎる場合は HW-Genie の更新、共有スキーマを確認できない（fail closed）場合はネットワーク確認と `hw-genie sync`、共有 DB の権威値を読めない場合は接続確認と `schema_meta` の修復、`schema_meta` の形が不正な場合は構成に応じて「共有 DB を `turso db shell` で直す（Turso Sync レプリカ構成では各端末で `hw-genie sync`、真のリモート専用接続では sync 不要で再起動）」または「ローカル DB をリストア／再作成」を案内します。

`PRAGMA user_version` は未使用です（値は古いまま残っている場合があります）。バージョンの正は `schema_meta` です。

この保護は `schema_meta` を知っているクライアント同士でのみ機能します。旧クライアント（`schema_meta` を導入する前の版）は新しい版を検知できないため、**スキーマ変更時は全端末を更新してください**。

**テーブル・カラム・索引を追加・変更したら `SCHEMA_VERSION` を必ず +1 してください。** 上げ忘れると、既存 DB ではバージョンが一致したままになり、新しいスキーマが適用されません。バージョンを上げた場合、通常は次の1回だけ起動時にマイグレーションが走ります（書き込みまたは sync に失敗してローカル値が古いままの場合のみ、次回も走ります）。

## テーブル定義

### `schema_meta`

スキーマのメタデータを保持する Key-Value テーブル。`init_db` の `create_all` で作成され、`TURSO_SYNC_URL` またはリモート URL 形式の `DATABASE_URL` 設定時は Turso と同期されます（`TURSO_REMOTE_ONLY=true` ではリモート HTTP 接続でクラウドのテーブルを直接読み書きします）。`TURSO_WRITE_REMOTE=true` のように書き込み engine が隔離ライターレプリカを使う構成では、このテーブルはライターで作成・更新して commit 時に push され、読み取りレプリカは post-sync の pull で受け取ります。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `key` | VARCHAR | PK, NOT NULL | メタデータキー |
| `value` | VARCHAR | NOT NULL | 値（文字列） |

`key='version'` 行にスキーマバージョン（`SCHEMA_VERSION`）を保存します。

---

### `accounts`

プレイヤーアカウントの基本情報を保持します。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `player_id` | VARCHAR | UNIQUE, NOT NULL | プレイヤーID（API由来） |
| `alias` | VARCHAR | | アカウント別名（CLIの `--account` で使用） |
| `player_name` | VARCHAR | | プレイヤー名 |
| `level` | INTEGER | | プレイヤーレベル |
| `gold` | INTEGER | | Gold |
| `gems` | INTEGER | | Gems |
| `energy` | INTEGER | | スタミナ |
| `arena_rank` | INTEGER | | アリーナ順位 |
| `grand_rank` | INTEGER | | グランドアリーナ順位 |
| `last_mission_id` | INTEGER | | 最後にレイドしたミッションID |
| `memo` | VARCHAR | | 任意メモ（`auth --memo` で設定） |
| `last_updated` | DATETIME | DEFAULT CURRENT_TIMESTAMP | 最終更新日時 |

---

### `account_configs`

各アカウントの Key-Value 設定ストア。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `account_id` | INTEGER | FK -> accounts.id, NOT NULL | アカウント参照 |
| `config_key` | VARCHAR | NOT NULL | Key（下記参照） |
| `config_value` | JSON | | Value（JSON形式） |

Unique constraint: `(account_id, config_key)`

#### Known `config_key` values

| config_key | config_value の型 | 説明 |
|------------|-------------------|------|
| `"headers"` | `dict[str, str]` | リクエストヘッダー。`x-auth-*` に限らず `Content-Type` 等も保存され得る（キーの大小文字は保持）。`x-auth-signature` は `SessionManager.load` が無視し、`save` 時に除去する（既存行は次回 save まで物理的に残り得る） |
| `"status"` | `str` | `"success"` / `"error"` |
| `"last_updated"` | `str` | ISO-8601 タイムスタンプ |
| `"arena_team_presets"` | `dict[str, dict[str, dict]]` | Arena チームプリセット。`{"arena": {"atk1": {"heroes": [...], "pet": 6008, "favor": {"13": 6003}, "banners": [2]}}}` の形（`pet` / `banners` は任意）。モード別キーを持つ（`save_arena_preset` は1キーだけ書き、CLI が書き込むのは `arena` のみ。Grand Arena の CLI は未実装） |
| `"arena_snapshot"` | `dict[str, dict]` | 直近の `arenaFindEnemies` スナップショット。`arena find-enemies` が保存し、`arena target-watch --from-snapshot` が入力として参照する（`arena snapshot` は表示のみ、`arena attack --from-snapshot` は実験用）。`{"arena": {"saved_at": "2026-10-29T16:10:15+09:00", "own_place": 16, "candidates": [{"user_id": 111, "place": 4, "name": "Bob", "power": 5000, "heroes": [46, 62, 71, 35, 70], "pet": 6008, "banner": 2}]}}`。書き込み時は `heroes` / `pet` / `banner` のキーを常に含むが、値は `null`（`pet` / `banner`）や空配列（`heroes`）になり得る。キー自体を持たない旧スナップショットも読み込める |
| `"challenge_defaults"` | `dict[str, str]` | フレンドリーチャレンジの既定値。`{"user_id": "12345678", "type": "titan"}`。`hw-genie challenge config` で設定し、`send` / `accept` / `list` / `battle` / `multi challenge` が `--user-id` 省略時に使う（`type` は `titan` / `hero`） |
| `"player_{key}"` | 任意 | 読み取り互換用の Player 情報キー（新規書き込みは行われず、`SessionManager.load` が読み取り時のみ参照） |

---

### `asgard_raid_teams`

Asgard（ギルドレイド）のボス戦チーム。アカウント × ボス（`osh` / `maestro`）× slot（1〜5）ごとに 1 行。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `account_id` | INTEGER | FK -> accounts.id (CASCADE), NOT NULL | アカウント参照 |
| `boss` | VARCHAR | NOT NULL | ボスキー（`osh` / `maestro`） |
| `slot` | INTEGER | NOT NULL | チーム枠（1〜5） |
| `heroes` | JSON | NOT NULL | ヒーロー ID の配列（5 体） |
| `pet` | INTEGER | | ペット ID |
| `favor` | JSON | | `{"heroId": patronPetId}` |
| `enabled` | BOOLEAN | NOT NULL, DEFAULT 1 | 実行対象か（デフォルト `true`） |
| `memo` | VARCHAR | | チームメモ（任意） |
| `created_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | 作成日時 |
| `updated_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | 更新日時 |

Unique constraint: `(account_id, boss, slot)`

`hw-genie asgard-raid team set/list/remove` で操作し、`asgard-raid run` / `multi asgard-raid` が `enabled=true` のチームを slot 順に実行します。

---

### `run_logs`

`multi` 実行（CLI 直実行 / Docker）1 回ごとの結果サマリーと出力全文。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `started_at` | DATETIME | NOT NULL | 実行開始時刻（UTC） |
| `finished_at` | DATETIME | NOT NULL | 実行終了時刻（UTC） |
| `mode` | VARCHAR | NOT NULL | ルーチン種別（`daily` / `full` / `quests` / `asgard-shop` / `asgard-raid` / `consumable` / `toe` / `seers-game` / `fates-wish` / `invasion` / `power-tournament` / `gift-up` / `gift-reset` / `skill-up` / `challenge` / `battle` / `arena-watch` / `web-gift`） |
| `status` | VARCHAR | NOT NULL | `ok` / `failed`（通常完了経路では `summarize` の失敗件数が 0 なら `ok`、1 以上なら `failed`。協調キャンセル経路は `accounts[].ok` の集計、キャプチャ内・サマリー構築中の例外はアカウント結果に関わらず `failed`。`accounts[].interrupted` は協調キャンセル影響の有無で `ok` とは独立に決まる。モード別の詳細は [architecture.md](../architecture.md) と [asgard-raid SKILL](../../.agents/skills/asgard-raid/SKILL.md) を参照） |
| `exit_code` | INTEGER | | `run_logs` に記録する終了コード（通常完了経路・協調キャンセル経路では失敗なし 0 / 失敗あり 1、例外経路では `SystemExit` の整数コード / 非整数の `SystemExit` は 1 に正規化 / `KeyboardInterrupt` は 130 / その他の例外は 1） |
| `accounts` | JSON | NOT NULL | アカウント別結果 `[{account, ok, error, interrupted, warnings?}]`（`error` は失敗理由、`interrupted` は協調キャンセルの影響を受けたか、`warnings` は非致命警告の件数。`warnings` は現在 `battle` モードの部分失敗・パース不能/取り込みスキップ時のみ付き、`ok` は true のまま）。通常完了・協調キャンセル経路でサマリー構築に失敗した場合は全アカウントを `ok: false` として `error` に失敗理由を記録する。外側例外処理中はサマリー構築成功なら通常の `_build_run_log_summary` 結果、失敗なら全アカウントを `ok: false` として `error` に元例外の要約を記録する |
| `error_summary` | VARCHAR | | 失敗アカウント一覧とエラー要約（通常完了時は 1 件以上失敗した場合のみ）。通常完了・協調キャンセル経路でサマリー構築が例外なら `failed to build run log summary: <例外>`。外側例外処理中は `error_summary` が元例外の要約（`str(exc) or type(exc).__name__`）。サマリー構築に失敗した場合は `accounts[].error` も同要約、サマリー構築成功時は `accounts` が通常の `_build_run_log_summary` の結果 |
| `log_text` | TEXT | | 出力全文（ANSI 除去済み） |
| `log_file` | VARCHAR | | 対応するログファイルパス（`HWGENIE_LOG_FILE` を設定した場合のみ記録され、未設定・Docker では `NULL`） |
| `hostname` | VARCHAR | | 実行環境識別子（`user@host` 形式。`HWGENIE_HOST` で明示上書き可能。既存行は `NULL`） |

古い行は `record_run_log`（`core/run_log.py`）が記録のたびに
`HW_LOG_KEEP_DAYS`（デフォルト 7 日、`0` で無効化）より古いものを削除します。
閲覧は `hw-genie log ls` / `log show <id>`。

---

### `web_gift`

Web Gift リンクのカタログ。外部ソース（公式コミュニティ API / Solfors / levvvel / hw-simulator）または userscript の `/gifts/observe` から登録されます。同期ソースは公式コミュニティ API の投稿で URL に `nx_source` マーカーを必須とし、補助ソース（levvvel / hw-simulator）の bare URL は `nx_source` 付きの公式 URL へ正規化します（既存クエリは保持し、単一の非空 `nx_source` のみを持つ URL は変更しません。空・空白のみの `nx_source` や重複マーカーは既定値または既存の非空マーカーに整理し、Facebook URL では `payload` 内の空・空白 `nx_source` を既定値へ置換し、`payload` に非空マーカーがあればトップレベルの重複マーカーを除去します。正規化後に URL 長上限（1024 文字）を超える場合は追加クエリを省略した最短の正規 URL にフォールバックします）。`/gifts/observe` は既存行を `nx_source` 無し URL でも更新し、未知の gift は URL（Facebook は `payload` 内）に `nx_source` マーカーがある場合のみ新規登録します（無い場合は 400）。主キーは `(platform, gift_id)`、`platform` は `web` / `facebook`（facebook は記録・識別のみで Web タブには配布しません）。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `platform` | VARCHAR(16) | PK, NOT NULL | `web` / `facebook` |
| `gift_id` | VARCHAR(128) | PK, NOT NULL | ギフト ID（URL の `gift_id`） |
| `url` | VARCHAR(1024) | NOT NULL | 適用 URL（公式 API の `nx_source` を保持し、補助ソースの bare URL は正規化して `nx_source` を補完。正規化後に 1024 文字を超える場合は最短の正規 URL にフォールバック） |
| `source` | VARCHAR(128) | NOT NULL | 寄与したソース名（カンマ区切り） |
| `primary_source` | VARCHAR(64) | NOT NULL | 優先ソース（`community` / `solfors` / `levvvel` / `hw_simulator` / `observe`） |
| `created_at` | DATETIME | | ソースの作成日時（UTC） |
| `expires_at` | DATETIME | NOT NULL, INDEX | 有効期限（UTC）。期限切れは同期時の期限切れ・retention で物理削除（claim は保持） |
| `reward_json` | JSON | NOT NULL | 報酬 `[{code, name, amount}]`。構造化報酬が無い場合は公式投稿タイトルのフォールバック `[{code: null, name: <title>, amount: null}]` を保存し、タイトルも無い真に不明な場合は空配列（表示時に「内容未確認」） |
| `reward_is_title_fallback` | BOOLEAN | NOT NULL, DEFAULT 0 | `reward_json` が公式投稿タイトルのフォールバックかどうか（`1` のときは後続同期で公式タイトル変更を反映し、Solfors 等の構造化/name-only 報酬が一時的に取得できない間は既存報酬を保持する） |
| `expires_explicit` | BOOLEAN | NOT NULL, DEFAULT 0 | `expires_at` が明示期限（投稿本文/補助ソース属性など）かどうか。明示期限は派生期限より優先し、両方明示なら明示期限ソースの優先順、両方派生なら原則として既存と fresh の早い方を採用する（既存が期限切れ `<= now` の場合は fresh の派生期限を採用して復活させる） |
| `explicit_source` | VARCHAR(64) | | 明示期限の由来ソース（`community` / `solfors` / `levvvel` / `hw_simulator` など）。未設定時は `primary_source` を優先度比較に使う |
| `seen_at` | DATETIME | NOT NULL, INDEX | 最後にソースで確認した時刻（UTC）。retention の基準 |
| `updated_at` | DATETIME | NOT NULL | 更新日時（UTC） |

`HW_GIFT_KEEP_DAYS`（既定 7、0 で経過日数による削除を無効化）より古い `seen_at` の行は `core/web_gifts.py::prune_web_gifts` が別トランザクション・best-effort で物理削除します。期限切れ行は `HW_GIFT_KEEP_DAYS` に関わらず即時削除されます。`web_gift` 行を削除しても `web_gift_claim` は削除しません。同期中の期限切れ削除・保護対象 gift の更新・保護対象 gift 判定用の `load_catalog` 読み出し・retention prune は best-effort で、失敗しても警告のみで同期を継続し exit 0 です。

---

### `web_gift_claim`

アカウント×ギフトの受取結果。主キーは `(account_id, platform, gift_id)`。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `account_id` | INTEGER | PK, FK -> accounts.id (CASCADE), NOT NULL | アカウント参照 |
| `platform` | VARCHAR(16) | PK, NOT NULL | `web` / `facebook` |
| `gift_id` | VARCHAR(128) | PK, NOT NULL | ギフト ID |
| `status` | VARCHAR(16) | NOT NULL | `claimed` / `already` / `expired` / `error` |
| `claimed_at` | DATETIME | NOT NULL, INDEX | 記録時刻（UTC） |
| `error` | VARCHAR | | `error` 時の理由 |
| `attempts` | INTEGER | NOT NULL | `error` の連続試行回数（3 回で `/gifts/latest` から除外） |

`claimed` / `already` / `expired` は再試行しません。`error` は `attempts < 3` の間は再配布対象です。`web_gift_claim` は受取履歴として保持され、対応する `web_gift` 行が削除されても（`delete_gifts` / `prune_web_gifts` / 内部 `record_claim(status="expired")` 時を含む）自動削除されません。`record_claim(status="expired")` は内部 API として gift 行のみ期限切れにして削除し、expired claim と他アカウントの claim 履歴は保持しますが、HTTP の `POST /gifts/result` は `expired` を受け付けません。userscript は `expired` を送信せず、`claimed` / `already` / `error` のみ報告します。

---

### `team_configs`

`hw-genie battle import` が取り込んだ戦闘のチーム構成（攻撃側・防衛側の両方）。
同じ構成は `config_hash` で 1 行に集約されます。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `config_hash` | VARCHAR(64) | UNIQUE, NOT NULL | ステータス込みの完全構成ハッシュ（sha256） |
| `lineup_key` | VARCHAR(64) | NOT NULL, INDEX | 編成のみのハッシュ（ヒーロー順＋ペット＋バナー）。パワー/ステータス変化を無視 |
| `format` | VARCHAR(16) | NOT NULL | `team5` など |
| `heroes_summary` | VARCHAR(64) | NOT NULL | 編成順のヒーローID（例 `"13,35,52,61,7"`） |
| `pet_id` | INTEGER | | ペットID（API が「なし」を `0` で返す場合は `NULL`） |
| `banner_id` | INTEGER | | バナーID（API が「なし」を `0` で返す場合は `NULL`） |
| `config_json` | JSON | NOT NULL | 正規化した完全構成（ハッシュの元データ） |
| `completeness` | VARCHAR(16) | NOT NULL | `full`（ステータスあり）/ `ids_only`（ID のみ）/ `partial`（HWA の圧縮取り込みなど一部フィールド欠落） |
| `created_at` | DATETIME | NOT NULL, DEFAULT CURRENT_TIMESTAMP | 作成日時 |

---

### `team_config_heroes`

`team_configs` のスロット行（書き込み専用）。取り込み時に `team_configs` と同時に書き込みますが、現状このテーブルを読むクエリは実装されていません（「ヒーロー X を含む構成」の索引検索は未実装）。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `team_config_id` | INTEGER | FK -> team_configs.id (CASCADE), NOT NULL | 構成参照 |
| `slot` | INTEGER | NOT NULL | リプレイ上の並び順（0 始まり） |
| `hero_id` | INTEGER | NOT NULL, INDEX | ヒーローID |
| `level` / `star` / `power` | INTEGER | | スナップショット値 |

Unique constraint: `(team_config_id, slot)`

---

### `battle_records`

1 行 = 1 戦闘または 1 シミュレーション（`source` は `api_import`（サーバーが生成したリプレイ）/ `hwa_import`（HWA スナップショット）/ `sim`（`battle simulate` の再シミュレーション））。`battle simulate` は観測 seed 行に加え、追加 seed ごとに `source='sim'`・`source_record_id=<battle_id>#seed=<seed>` の行を作るため、1 リプレイが複数行になることがあります。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `account_id` | INTEGER | FK -> accounts.id (CASCADE), NOT NULL | 取り込み元アカウント |
| `battle_type` | VARCHAR(16) | NOT NULL | `arena` / `grand` / `titan_arena`（`toe` / `ga` は CLI の別名で、保存値は `titan_arena` / `grand`。フラグ別の受理値は [README](../../README.md#戦闘ログコーパスbattle) を参照） |
| `source` | VARCHAR(16) | NOT NULL | `api_import` / `hwa_import` / `sim`（`battle simulate`）。`sim` 行は stats / plan の集計から除外 |
| `source_record_id` | VARCHAR(64) | NOT NULL | リプレイID（重複排除キー）。sim の追加 seed 行は `<battle_id>#seed=<seed>` |
| `battle_id` | VARCHAR(64) | | 元の battle ID |
| `occurred_at` | DATETIME | NOT NULL | `startTime`（naive UTC） |
| `ended_at` | DATETIME | | `endTime` |
| `game_version` | VARCHAR(32) | | `result.serverVersion` |
| `attacker_config_id` / `defender_config_id` | INTEGER | FK -> team_configs.id | 構成 |
| `attacker_lineup_key` / `defender_lineup_key` | VARCHAR(64) | NOT NULL | 編成ハッシュ |
| `matchup_key` | VARCHAR(64) | NOT NULL | `(type, attacker lineup, defender lineup)` のハッシュ |
| `attacker_player_id` / `defender_player_id` | VARCHAR(32) | | プレイヤーID |
| `viewer_role` | VARCHAR(16) | | 取り込み元アカウントの立場: `attacker` / `defender` / `unknown`（リプレイの `userId` / `typeId` と `accounts.player_id` を比較。既存行は `NULL`） |
| `seed` | BIGINT | | リプレイ／シミュレーションの seed（sim の追加 seed 行はその seed） |
| `win` / `stars` | BOOLEAN / INTEGER | | 結果（`win` はリプレイの `result.win`。攻撃側 `userId` 視点と仮定） |
| `deterministic` | BOOLEAN | | 決定性の検証結果（未検証は NULL） |
| `authoritative` | BOOLEAN | NOT NULL | サーバー生成なら true（`source='sim'` は false） |
| `engine` | VARCHAR(24) | NOT NULL | `game-server` など |
| `completeness` | VARCHAR(16) | NOT NULL | `full` / `ids_only` / `partial`（`partial` は防衛側が複数編成で先頭のみ保存した場合や HWA の圧縮取り込み） |
| `created_at` | DATETIME | NOT NULL, DEFAULT CURRENT_TIMESTAMP | 作成日時 |

Unique constraint: `(source, source_record_id)`（**グローバル**。アカウント単位ではない。
観測ソース（`api_import` / `hwa_import`）は replay id で重複排除され、
同一リプレイは最初に取り込んだ 1 行だけが残る。ただし `source='hwa_import'` の
`completeness != 'full'` な行に同一 replay id の**完全な**（`completeness = 'full'`）
`api_import` リプレイが後から届いた場合のみ、その行を `api_import` の完全な構成へ
in-place で upgrade する（新しい行は増やさない）。`ids_only` の API リプレイは
HWA のデータを置き換えず重複として扱い、`account_id` / `viewer_role` は upgrade
後も元の HWA 行の値を保持する。別アカウントでの再取り込みは重複としてスキップ
される。このため `battle stats -a <account>` は取り込み元 `account_id` ではなく、
`attacker_player_id` / `defender_player_id` がそのアカウントの `player_id` と
一致する行（関与ベース）を集計する）

Indexes: `(source, source_record_id)` UNIQUE（`_battle_source_uc`）、部分 UNIQUE `(source_record_id) WHERE source <> 'sim'`（`uq_battle_records_observation_source_record_id`）、`(battle_type, game_version, matchup_key)`（`ix_battle_records_matchup`）、`(defender_player_id, occurred_at)`、`(attacker_player_id, occurred_at)`、`(battle_type, defender_lineup_key)`、`(source_record_id)`（両 ID 空間の重複判定用）、`(occurred_at)`（prune 用）、`(account_id)`。索引はモデル定義から導出して作成され、既存索引とは列順・UNIQUE・部分索引の `WHERE` 述語まで比較します。不一致なら `DROP` してモデル定義から再作成します（UNIQUE の定義変更で既存行が重複する場合のみ、警告を出して旧索引を残します。`core/database.py`）。既存行の重複検査では、部分索引の `WHERE` 述語に加えて NULL 許容列を `IS NOT NULL` で絞り、SQLite が NULL 同士を重複とみなさない挙動に合わせます。

複数の防衛編成（`defenders` が 2 件以上のリスト）を含むリプレイは、先頭の編成のみを
保存し、`completeness` を `partial` にして警告ログを出します。

---

### `battle_comparisons`

予測（sim）と実攻撃の突き合わせ。`hw-genie battle simulate` が `source='sim'` 行と取り込み済みリプレイを比較して記録します。

| カラム | 型 | 制約 | 説明 |
|--------|----|------|------|
| `id` | INTEGER | PK, AUTOINCREMENT | 内部ID |
| `account_id` | INTEGER | FK -> accounts.id (CASCADE), NOT NULL | アカウント |
| `predicted_battle_id` / `actual_battle_id` | INTEGER | FK -> battle_records.id, NOT NULL | 比較する 2 行 |
| `expected_win` / `actual_win` | BOOLEAN | | 勝敗 |
| `expected_stars` / `actual_stars` | INTEGER | | スター |
| `mismatch_type` | VARCHAR(16) | NOT NULL | `match` / `win_flip` / `star_delta` / `unknown` |
| `delta_stars` | INTEGER | | スター差 |
| `evaluated_at` | DATETIME | NOT NULL, DEFAULT CURRENT_TIMESTAMP | 評価日時 |

Unique constraint: `(predicted_battle_id, actual_battle_id)`

Indexes: `(account_id)`, `(predicted_battle_id)`（`ix_battle_comparisons_predicted_battle_id`）、`(actual_battle_id)`（`ix_battle_comparisons_actual_battle_id`）。prune は両カラムで comparison を削除するため、それぞれ索引を持ちます。

---

## 型定義

コード上では以下の型でデータ構造を型付けしています（`repository.py`）。

```python
HeadersConfig = dict[str, str]  # Content-Type 等、x-auth-* 以外のヘッダーも保存され得る
# x-auth-signature は保存しない（送信のたびに再計算する使い捨ての値）


class PlayerInfo(TypedDict, total=False):
    id: str
    name: str
    level: int
    gold: int
    gems: int
    energy: int
    arena_rank: int
    grand_rank: int


class AccountData(TypedDict, total=False):
    headers: HeadersConfig
    player: PlayerInfo
    status: str
    last_updated: str
    last_item_raid_mission_id: int
    memo: str
```

## データフロー

### Read

```text
SessionManager.load(alias)
  → SessionRepository.get_data(alias)
    → Account (alias で検索)
    → AccountConfig (account_id で一括取得)
    → 各 config_key を data dict にマージ（`player_*` は読み取り互換行として player_info へ再構成）
    → Account カラムを player_info にオーバーレイ
    → AccountData を返す
  → `x-auth-signature` を除外（読み取り境界）
```

### Write

```text
SessionManager.save(alias, data)
  → `x-auth-signature` を除外（保存境界）
  → SessionRepository.update_config(alias, data)
    → Account: 存在確認 / 作成 → カラム更新
    → AccountConfig: 各 key を upsert
    → commit (write_lock で排他制御)

SessionManager.update_player_statuses(statuses, updated_at)
  → SessionRepository.update_player_statuses(statuses, updated_at=...)
    → 1 トランザクションで全アカウントをまとめて更新（失敗時は全件ロールバック）
    → Account: player カラム更新（headers は読み書きしない）
    → AccountConfig: status = "success" / last_updated = updated_at を upsert
    → 未知 alias は skip
    → commit (write_lock で排他制御、一時エラーは再試行)
```
