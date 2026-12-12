---
name: arena
description: HW-Genie を使用して Arena の状態・ランキングとチームプリセットを確認し、戦闘ログからの攻撃編成提案（arena plan）・自アカウント除外付きの自動選択（arena auto）・防衛監視攻撃（arena target-watch）・指定プレイヤーへの攻撃を行います。
---
# Arena (HW-Genie 版)
## 概要
Arena の順位・攻撃回数・保存チームを確認し、名前付きチームプリセットを作成して、**自分より上位** のプレイヤーを `--rank` または `--user-id` で指定して攻撃します。

- **対象は上位のみ**: 同順位・下位・順位不明のプレイヤーは攻撃しません（安全側で拒否）。
- **攻撃可能性の条件（通常攻撃）**: 攻撃には「最新の `arenaFindEnemies` 候補にいること」と「`arenaCheckTargetRange` が true」の **両方** が必要です。範囲チェックが true でも候補外なら `arenaAttack` は `NotAvailable` になります（実機確認済み）。
- **範囲チェックのウィンドウ**: 順位/リーグ依存です。トップ帯（22位/34位）では ±21 でしたが、**Grand Arena 51位では5〜50位まで true**（46位上）でした。±21 を固定ルールにせず、常に `arenaCheckTargetRange` の実レスポンスに従います。
- **候補の範囲**: トップ帯（Arena 16〜19位）では1〜13位上が中心でしたが、**Grand Arena 51位では18〜24位（27〜33位上）** が候補に現れました（読み取り確認）。CLI は「-13位まで」のような固定制限を設けず、候補への登場と範囲チェックで判定します。候補は呼び出しごとに変わるため、`--candidate-retries N`（デフォルト10）で `arenaFindEnemies` を追加リクエストして対象の登場を待てます（`0` で初回のみ）。
- **ランキング**: `topGet` はトップ50のみ（ページングなし）。`--user-id` は対象が `topGet` または現在の候補に存在し、順位を解決できる場合のみ使用できます（順位不明は拒否。候補解決にも `--candidate-retries` が効きます）。
- **チーム**: `--heroes`（ちょうど5体・重複なし・ID < 6000）/ `--pet`（>= 6000）/ `--banner` / `--favor HERO=PATRON`（繰り返し可）。未指定フィールドは **フィールド単位で** プリセット → ゲーム保存チームの順に補完されます（例: プリセットが heroes だけでも保存チームの pet/banner を引き継ぎます）。`--banner 0` は「バナーなし」として扱い、`banners` を送信しません。
- **favor**: 明示 `--favor` が最優先。なければプリセット → 同モードの保存 favor（`teamGetFavor.arena`）から選択ヒーローに一致する分だけを使い、欠落ヒーローは警告されます。他モードの favor は流用しません。favor が空の場合は payload から省略されます（部分マップは可）。
- **`--dry-run`**: 読み取り API・`arenaFindEnemies`（必要ならリトライ）・`arenaCheckTargetRange` を実行し、`arenaAttack` は **絶対に送りません**。候補外なら実攻撃でも失敗するため、dry-run の時点で exit 1 になります。
- **実攻撃がデフォルト**: `--dry-run` を付けない場合は攻撃します（`--yes` はありません）。`arenaAttack` は **1回だけ** 送信し、自動リトライしません。タイムアウト等で結果不明の場合は exit 1 で「ゲーム側で確認してから再実行」を促します（攻撃回数を二重消費しないため）。
- **`arena plan`（読み取り専用）**: 取り込み済みの戦闘コーパス（`hw-genie battle import`）から、対象の現在の防衛編成に対する攻撃編成の勝率を返します。`arenaAttack` は送りません。対象の現在編成は `topGet` を優先し、編成が5体揃わない場合は `arenaFindEnemies` の候補取得にフォールバックします。同一防衛者（`defender_player_id`）の履歴を優先し、サンプル不足なら同一編成の他防衛者・他アカウントの履歴にフォールバックします。順位付けは `recommended` を第一キーにし、その中で Wilson 下限（同点はサンプル数）で行います。`--min-samples` / `--min-win-rate` を満たす候補だけが `recommended` になり、そのうち5体・重複なしの編成だけを `REC` / `Recommended:` として提示します。`--json` は `recommended` と `sendable`（5体・重複なしで送信可能）を別フラグで返し、`attacker_player_id` も含みます。該当が無ければ推奨なしの警告を出し、攻撃コマンドは提示しません。

## ワークフロー
> **Tip**: 複数アカウントでは `uv run hw-genie auth --list` で正しいアカウント名を確認してください。

1. 状態確認（読み取りのみ）:
   ```bash
   uv run hw-genie arena status -a Alice
   ```
2. ランキング確認:
   ```bash
   uv run hw-genie arena top -a Alice --limit 20
   uv run hw-genie arena top -a Alice --raw
   ```
3. チームプリセット作成:
   ```bash
   # 現在のゲーム保存チームを取り込む（--default で --team 省略時の既定に）
   uv run hw-genie arena team set atk1 -a Alice --from-saved --default

   # 直接指定（favor は必要な分だけ）
   uv run hw-genie arena team set atk1 -a Alice \
     --heroes 29 13 73 71 35 --pet 6008 --banner 2 \
     --favor 13=6003 --favor 29=6011

   uv run hw-genie arena team list -a Alice   # 既定チームに * が付く
   uv run hw-genie arena team remove atk1 -a Alice
   ```
4. 攻撃前の予行確認（攻撃しません。候補外ならこの時点で失敗します）:
   ```bash
   uv run hw-genie arena attack -a Alice --rank 10 --team atk1 --dry-run
   uv run hw-genie arena attack -a Alice --user-id 11111111 --dry-run

   # 候補の更新回数を増やす（対象が候補に現れにくい場合）
   uv run hw-genie arena attack -a Alice --rank 10 --team atk1 --dry-run --candidate-retries 20
   ```
5. 実攻撃（攻撃回数を消費します）:
   ```bash
   uv run hw-genie arena attack -a Alice --rank 10 --team atk1
   uv run hw-genie arena attack -a Alice --rank 10 \
     --heroes 29 13 73 71 35 --pet 6008 --banner 2 --favor 13=6003
   ```
6. スナップショットの保存と確認（`target-watch --from-snapshot` の入力。スナップショットを保持したまま順位変動を確認）:
   ```bash
   # 候補を1回取得して account_configs.arena_snapshot に保存
   uv run hw-genie arena find-enemies -a Alice

   # 保存した候補と現在の自分/相手の順位・CheckTargetRange を表示
   # （arenaFindEnemies は呼ばない）
   uv run hw-genie arena snapshot -a Alice

   # スナップショットの相手を、候補を更新せずに攻撃
   uv run hw-genie arena attack -a Alice --from-snapshot --rank 10 --team atk1 --dry-run
   uv run hw-genie arena attack -a Alice --from-snapshot --rank 10 --team atk1
   ```
7. 全アカウントで out-of-band を待ち受ける（`--capture` で開始時に取得→監視を1コマンドで実行。付けない場合は各アカウントで手順6の `find-enemies` を先に実行）:
   ```bash
   # 開始前に各アカウントで候補を1回取得・保存して監視（既定 dry-run）
   uv run hw-genie multi arena-watch --capture --once
   # 防衛一致の上位3件を監視し、out-of-band で実攻撃（--yes 必須）
   uv run hw-genie multi arena-watch --capture \
     --target-heroes 46 62 71 35 70 --interval 60 --max-polls 240 --execute --yes
   ```
   `multi arena-watch` はアカウントごとの `arena_snapshot` を使い、`arenaFindEnemies` を再取得しません。`--team` を省略するとアカウントごとに `arena_defaults.team`（`arena team set <name> --default`）→ プリセットが1件だけならそれ、の順で解決します（0件 or 複数で既定未設定はエラー）。`--capture` は監視開始前に `find-enemies` を1回実行して保存するだけで攻撃せず、監視中の再取得もしません。攻撃するのは現在の順位の最大攻撃幅を超えた（out-of-band）ときだけです。`--dry-run` は `--execute` より優先し、`no-attack` / `dry-run` / 受理拒否は失敗に数えません。

## 事前計算（読み取り）とメンテナンス（書き込み）

> 注意: `battle simulate` は既定で sim/comparison 行を書き込みます（`--dry-run` はどちらも書き込みません）。`battle prune` は既定 dry-run（実削除は `--execute`）です。`battle simulate` はヘッドレス Chromium を使うため、事前に `uv sync --all-packages --extra playwright` と `uv run playwright install chromium` を実行してください。

過去の戦闘ログから「この防衛編成にはこの攻撃編成が勝っている」を引けます。`arenaAttack` は送りません。

```bash
# 1) 戦闘リプレイを取り込む（重複は自動スキップ）
uv run hw-genie battle import -a Alice --type arena --limit 20

# 1b) HWA の *.json.gz スナップショットから一括取り込み（既定は直近90日）
uv run hw-genie battle import-hwa -a Alice \
  --source /path/to/hwa-db-2026-10-30.json.gz --types arena,grand --days 90 --no-sync

# 1c) 5分ごとに新規リプレイを自動取り込み（既定では削除なし。--prune で --keep-days より古い行を削除。
#     削除は全アカウント共通（corpus-wide）で、-a/--account は取り込み元の指定にだけ効く）
uv run hw-genie battle watch -a Alice --interval 300

# 1c2) 1パスだけ実行（取得例外があった type が1つ以上なら exit 1。パース不能は skipped で exit 0。--json は results.<type>.fetched（パース成功件数）/ .filtered（cutoff 除外）とトップレベル prune_skipped を返す）
uv run hw-genie battle watch -a Alice --once --json

# 1d) 全アカウント一括（--prune 指定時だけ、処理できたバトルが1件以上かつ --keep-days > 0 のとき1回 prune。
#     部分失敗アカウントは警告と件数を表示し、failed には数えない）
uv run hw-genie multi battle --parallel 2 --prune --keep-days 90

# 2) 対象の現在の防衛編成に対する攻撃編成ランキング
uv run hw-genie arena plan -a Alice --rank 10 --min-samples 3 --min-win-rate 1.0

# 3) ギルド除外＋最上位ターゲットで gate を満たすときだけ攻撃（既定 dry-run）
uv run hw-genie arena auto -a Alice --min-samples 3 --min-win-rate 1.0
uv run hw-genie arena auto -a Alice --execute --max-attacks 5

# 3b) 事前取得した3人を監視し、指定防衛編成・15位以上の差で1回だけ攻撃
# （既定 dry-run、--dry-run は別名。team は手順3の --default があれば省略可）
uv run hw-genie arena target-watch -a Alice \
  --target-heroes 46 62 71 35 70 --min-gap 15
uv run hw-genie arena target-watch -a Alice \
  --target-heroes 46 62 71 35 70 --min-gap 15 --execute

# 4) REC が出たら、表示されたコマンドで攻撃（まず --dry-run）
uv run hw-genie arena attack -a Alice --user-id 11111111 \
  --heroes 1 2 3 4 5 --pet 6001 --banner 2 --dry-run

# 統計的勝率（Arena/Grand は get_pvp、ToE は get_titanClanPvp を自動使用）
uv run hw-genie battle simulate -a Alice --type arena --limit 5 --seeds 10 --dry-run

# 一部リプレイの失敗を許容し、Turso 同期を最後に1回だけ実行
uv run hw-genie battle simulate -a Alice --type arena --limit 5 --allow-partial --no-sync

# WAF で headless が止まる環境では通常ウィンドウ（timeout 既定120秒）
uv run hw-genie battle simulate -a Alice --type arena --limit 1 --dry-run --headed

# 90日より古いデータを削除（既定 dry-run、実削除は --execute。コーパス全体が対象で -a/--account は不可）
uv run hw-genie battle prune --days 90
```

- 同一防衛者（`defender_player_id`）の履歴を優先し、サンプル不足なら同一編成の他防衛者・他アカウントの履歴にフォールバックします。
- 順位付けは `recommended` を第一キーにし、その中で Wilson 下限（同点はサンプル数）です（1勝0敗の「100%」が3勝0敗より上に来ないようにするため）。
- ゲートは `--min-samples`（既定3）と `--min-win-rate`（既定1.0）。満たさない候補は `recommended` になりません。`REC` / `Recommended:` は、そのうち5体・重複なしの編成だけに付きます。該当が無ければ推奨なしの警告だけを表示します。
- `arena auto` は `--candidate-retries` の各取得結果を累積した候補プールから**player_id を解決できた登録自アカウントとギルドメンバーを除外**し（解決できない登録行は警告のみで除外されません）、上位順にゲートを満たす攻撃編成を探します。自アカウントの攻撃履歴のみを参照し、除外集合はイテレーションごとに再取得します。gate を満たすプランが見つからない場合は候補を再取得します（`--candidate-retries`、既定10回）。既定では **`same_defender` プランのみ**を使い、同一防衛編成の他プレイヤー戦しかない場合は攻撃しません（`--allow-same-lineup` でフォールバック可。編成が同じでも実ステータス/favorが異なると勝率は再現されません）。防衛者ごとに推奨（`recommended`）プランを順にすべて試し、解決後の編成が `attacker_lineup_key` と一致した最初のプランを使います。すべての推奨プランが使用できない場合のみそのターゲットをスキップします。攻撃編成はプランのヒーロー・ペット・バナー・favor をそのまま使います（favor はプランが参照した最新の勝利編成の `favorPetId`。ログに無いヒーローは favor なしで送信し、保存済みチームの favor は流用しません。勝率は `lineup_key` 単位の集計で favor が異なる観測も含むため、favor は最新勝利編成による再現である点に注意）。クラン情報が取れない・形式不正の場合は攻撃しません。`--max-attacks` の既定は1です。`--execute` を付けるまで攻撃しません（`--dry-run` は既定の別名です）。既定の dry-run も実攻撃と同じ preflight を通し、失敗した候補は次へ進みます（全候補失敗なら exit 1、1件でも通れば exit 0）。攻撃済み・gate を満たすプランなし・編成不一致のターゲットは同じ実行内で再選択・再クエリしません。`NotEnough` / `Refillable` / クールダウン中（`cooldown > 0`）で送信されなかった攻撃は回数に数えず停止、結果不明の通信エラーは即中断します。送信後にサーバーが拒否した場合（`NotAvailable` 等）は再送せず警告で停止し、preflight 失敗とは区別します（最終メッセージで「送信しなかった」と断定しません）。負けは既定で停止（`--no-stop-on-loss` で継続）。
- `arena target-watch` は既定モードで `arenaFindEnemies` から、**その時点で防衛ヒーロー集合が `--target-heroes` と一致する候補だけ**を最大3人選びます（`--capture-retries`、既定10回まで再取得。3人未満は警告、0人は停止）。`--team` を省略すると、アカウントの `arena_defaults.team`（`arena team set <name> --default` で保存）→ プリセットが1件だけならそれ、の順で解決します。既定未設定でプリセットが0件なら作成案内（`hw-genie arena team set <name> --from-saved`）を表示してエラーになり、既定未設定でプリセットが複数あればプリセット名の一覧と `--team <name>` / `hw-genie arena team set <name> --default` の案内を表示してエラーになります。既定が設定済みでそのプリセットが存在しない場合は、プリセットの件数にかかわらず、既定のプリセットが存在しない旨のエラー（別の既定チームの設定（`hw-genie arena team set <name> --default`）または `--team` の指定を促すもの）になります。選んだ3人は実行中だけ保持し、共有スナップショットは上書きしません。既定モードの攻撃条件は「対象が最新候補にいる」「防衛一致」「差が `--min-gap`（既定15）以上」で、live は送信直前に自アカウント/ギルドメンバーを再判定して除外します。**`--from-snapshot` は開始時から `arenaFindEnemies` を再取得せず**、`arena find-enemies` の保存候補と `findEnemies` 以外の読み取り（`topGet` / `arenaGetAll` / `clanGetInfo` など）だけで順位・防衛を監視し、**現在の順位の最大攻撃幅を超えた（out-of-band）ときだけ**保存候補へ攻撃します（対象は現在のトップ50、上位のみ、防衛一致、自アカウント/ギルド除外を維持）。snapshotモードでは `--min-gap` / `--capture-retries` は不要で、既定以外の `--min-gap` を渡すと無視される旨の警告が出ます（手動は `arena attack --from-snapshot --force`）。実測の `arena attack --from-snapshot` 50位→19位は rank50 のバンド内であり、out-of-bandは検証アカウントの rank29→10（19位上 > バンド最大13、`CheckTargetRange=true`）で受理・勝利を確認済みです。`CheckTargetRange=false` での受理は未検証です。**player_id を解決できた自分の登録アカウントとギルドメンバー（`clanGetInfo.members`）は除外**し（player_id を解決できない登録行は警告のみで除外されません）、開始時と各ポーリングで再確認します（`clanGetInfo` と攻撃の数秒間で加入した場合は追従不可。全ターゲットが除外されたら停止し、自動再取得はしません）。`--interval` の既定は60秒（攻撃は約1分に1回）。4時間なら `--interval 60 --max-polls 240`。`--max-polls N` はポーリング回数の上限で、実時間はおよそ `(N-1) × interval` に初回取得・API時間を加えたものです。`--once` は1ポーリングで終了します。Ctrl+C は次のポーリング前に停止し、送信中の `arenaAttack` は取り消せません。戻り値の履歴は1ターゲット1件で、`mode` / `dry_run` / `attacked` / `win` を持ち、`error` は preflight 失敗時のみ付きます（サーバーの受理拒否は `attacked=false` + `warning` で、preflight 失敗とは別カウントで、再送しません）。preflight 失敗は「preflight failed」と表示して再試行し、同一ターゲットで3回失敗すると打ち切って exit 1 です（live も同じ）。dry-run で preflight を1件以上試行して全て失敗し検証済みが0件の場合も exit 1 です。加えて、準備段階の `ArenaError`（保存スナップショットなし・防衛一致0件・プリセット不明・初期 status 取得失敗など）と `ArenaAttackUncertain`（送信後の結果不明）でも exit 1 です。それ以外（preflight を試行しなかった `--once` の条件一致なし、`--max-polls` 到達、ポーリング失敗による停止など）は警告のみで exit 0、1件でも通れば exit 0 です。既定モードの dry-run 完了時は `Dry-run: preflight passed; no arenaAttack was sent.`、`--from-snapshot` は range の結果を明示する別文言（`Dry-run: snapshot preflight passed; the range check returned true|false ... (force). No arenaAttack was sent (dry-run).`）で、range false でも送信を止めません（target-watch に `--force` フラグはなく、snapshot モードが内部的に forced です。range の表示は live `Range check: not allowed (forced: snapshot mode; sending anyway)` / dry-run `Range check: not allowed (forced: snapshot mode; would be sent on a live run)`）。クールダウン中は `Cooldown: {n}s; no arenaAttack would be sent until it expires.` を併記します。受理済みで勝敗が取れない場合は `Attack result: win=unknown` と表示し、`None->None` は出しません。結果・警告の表示は runner 側の1経路だけで、送信関数は表示しません（二重表示なし）。
- 候補の有効性: 既定モードの攻撃が受理されるのは**直近の `arenaFindEnemies` に含まれる候補**です。今回試した3RPC（`topGet` / `arenaGetAll` / `arenaCheckTargetRange`）を挟んでも失効しませんでした（実攻撃で確認済み。他RPCは未検証）が、再度 `arenaFindEnemies` を呼ぶとリストが更新されるため、既定モードは同じポーリングの最新リストに対して即座に攻撃し、古いリストの候補は最新リストに再登場しない限り攻撃しません。`--from-snapshot` は `arenaFindEnemies` を更新しないため、保存候補をそのまま監視・攻撃します（対象はトップ50にいる必要あり）。
- **防衛編成は読み取り専用**で、`arenaSetHeroes` は送りません。攻撃前後の `arenaGetAll.arenaHeroes` をヒーロー集合＋ペットで比較し、変わった場合は警告します（自動復元なし）。`--from-snapshot` で保存済み候補を再利用できます。同一ターゲットで preflight エラーが3回（初回＋2回）に達したら打ち切り、受理拒否は1回で停止（再送しない）。結果不明の通信エラーは即中断します（`--once` は1回で終了）。
- `arena status` は防衛編成（`arenaGetAll.arenaHeroes`）と保存済み攻撃編成（`teamGetAll.arena`）を分けて表示します。
- 攻撃可能な上位幅は順位帯依存です（外部情報の候補出現バンド: 1〜14位=順位-1、15〜49位=最大13、50〜99位=最大33、100位以上=最大55。例: 50位は17〜23/37〜48位、100位は45〜55/65〜75/85〜95位）。`arenaCheckTargetRange` の窓はこれより広いことがあり（実測: 22位は ±21）、実測では29位から10位（差19）へ `CheckTargetRange=true` で勝った反例もあります。`--min-gap` が現在の順位で不可能な場合は警告します。出典: [docs/api/ARENA_API.md](../../../docs/api/ARENA_API.md#攻撃可能範囲外部情報)。
- `arena plan` / `arena auto` の `--game-version` で特定のサーバーバージョンの戦闘だけに絞り込めます（既定は全バージョン）。
- `arena plan` は対象の現在編成を `topGet` から優先取得し、編成が5体揃わない場合は `arenaFindEnemies`（候補）にフォールバックします（`--json` を汚さないよう候補更新の進捗表示は抑制）。どちらにも編成が無い場合のみエラーになります。
- コーパスが空の場合は `battle import` を先に実行してください。
- `battle stats` の `-a/--account` は取り込み元ではなく関与ベース（攻撃側/防衛側のどちらかにそのアカウントがいる行）で集計し、勝率は常に攻撃側視点です。`battleGetByType` の `limit` は最大20で、重複は replay id で自動スキップします。複数の防衛編成を含むリプレイは先頭チームのみ保存し、`completeness=partial` になります。
- `battle import` / `battle import-hwa` / `battle simulate` の `--no-sync` は、書き込み中の Turso 同期を抑止し最後に1回だけ同期します。`battle import-hwa` の `--source <path>` は必須で、`--types`（既定 `arena,grand`）は対象セクションをカンマ区切りで指定します。期間は `--days N`（既定90日、`0` は全期間）と `--since YYYY-MM-DD`（UTC、その日以降）で排他です。`--offset N`（既定0）は cutoff 適用後にスキップする件数、`--limit N`（既定なし）は cutoff と offset の適用後に処理する最大件数、`--batch-size N`（既定500）は DB 書き込みのバッチサイズです。`battle import-hwa` はストリーミング取り込みで、HWA の partial 行は後の完全な API 取り込みで同一行へ upgrade します。
- `battle watch` は既定で削除しません。`--prune` 指定時だけ各パス後に `--keep-days`（既定90日）より古い行を削除し、cutoff より古いリプレイは取り込み前にスキップします（`--keep-days 0` は全保持）。全 type の取得が失敗したパスでは `prune_skipped`（`"all battle types failed"`）となり、削除しません。認証切れ（`HWAuthError`）でも exit 1 で終了します（回り続けません）。
- `multi battle` は `--battle-types` / `--battle-limit`（最大20）/ `--prune` / `--keep-days`（`--prune` 時のみ有効）に対応します（`--keep-days 0` は全保持、`--no-prune` はありません＝既定が削除なし）。`--prune` 時の条件と部分失敗の扱いは手順1dのとおりです。
- battle type の別名は `toe` → `titan_arena`、`ga` → `grand` です。`--type` は `arena` / `grand` / `titan_arena` / `toe` を、`--types` / `--battle-types` は `arena` / `grand`（`ga` 可）だけを受け付け、`titan_arena` / `toe` は拒否します。
- `battle prune` はコーパス全体が対象で `-a/--account` を受け付けません（指定すると exit 2、`battle prune is corpus-wide; --account is not supported`）。既定は dry-run で、`--execute` を付けたときだけ `--days N`（既定90）より古い battle 行と comparison を削除します（`team_configs` は残します）。`--days 0` は全削除なので注意してください。
- `battle simulate` の getter は自動解決します（arena/grand → `get_pvp`、titan_arena → `get_titanClanPvp`）。`pvp_manual` / `challenge` → `get_pvpManual` は内部マッピングで、CLI の `--config-getter` で選べるのは `get_pvp` / `get_pvpManual` / `get_titanClanPvp` です。未知 type・type と getter の不一致・seed 欠落は失敗として扱います。`battle config-getters` はゲームページから getter 一覧を取得します。
- `--allow-partial` を付けると一部リプレイの失敗を許容して exit 0 にし、既定では1件でも失敗すると exit 1 になります。`--battle-id` 指定時は、無関係なリプレイのパース失敗では exit 1 になりません。`--json` は `processed` / `succeeded` / `failed` / `seeds` / `sweep_seeds` / `sweep_wins` などを返し、パース不能なリプレイは `battle_id: "-"` の失敗として `failed` と `processed` に含めます。
- `--seeds N` は観測seed＋N-1個の決定的seedで再シミュレーションし、`sweep_*` を返します。追加seedは `source='sim'` の別行として保存され、stats/plan から除外されます。アリーナのseedはサーバーが選ぶため、予測は「全seedで勝つ」ではなく統計的な保証になります。未取り込みのリプレイは、比較用の観測行を確保するため `source="api_import"` として自動取り込みされます（`--dry-run` では書き込みません）。
- AWS WAF でヘッドレス実行がブロックされる環境では、`--headed` / `--timeout` が必要な場合があり、ライブの browser parity が未検証になることがあります。

## 注意
- **まず `--dry-run`**: ターゲット解決・候補確認・範囲チェック・チーム内容を確認してから実攻撃してください。
- **上位のみ**: `--rank` / `--user-id` が自分以上、または順位を解決できない場合は exit 1 で攻撃しません。
- **候補必須（通常攻撃）**: `--rank` / `--user-id` とも、対象が `topGet`（トップ50）または `arenaFindEnemies` の候補に存在する必要があります。実攻撃は最新の候補にいる相手しか受理されません。`--candidate-retries` を増やしても見つからない場合は exit 1 で攻撃しません。
- **13位・±21という固定上限はありません**: トップ帯では候補は1〜13位上が中心ですが、GA 51位では27〜33位上も候補になりました。CLI は候補と `arenaCheckTargetRange` の実レスポンスだけで判定します。
- **`arena attack --from-snapshot` は実験用**: `arenaFindEnemies` を呼ばず、保存済み候補に `arenaAttack` を送ります。`--rank N` / `--user-id ID` は**保存済みスナップショットの順位・候補**に対して解決されるため、現在の `arena top` と一致するとは限りません（攻撃前に `arena snapshot` で確認してください）。上位のみは常に現在の `topGet` で再チェックし、対象が現在のトップ50にいない場合は順位を検証できないため攻撃しません。`arenaCheckTargetRange` が false の場合は既定で停止します。検証で必要な時だけ `--force` を付けてください（`--from-snapshot` との併用時のみ有効）。`--candidate-retries` は使いません。
- **スナップショットの保存先**: アカウントごとに `account_configs` の `config_key="arena_snapshot"`。`arena snapshot` は `topGet`（トップ50）で現在順位を表示するだけで、候補リストは更新しません。`OOB` 列は現在順位の最大攻撃幅を超えているかの診断用（固定ルールではない）。
- **攻撃回数**: `NotEnough` / `Refillable` は攻撃せず警告して exit 0 です（`Refillable 5` はクールダウン、`Refillable 6` は回数切れとして扱い、クールダウン時は残り時間も表示）。`arena status` で残回数とクールダウンを確認できます。
- **常駐サービスは未対応**: 常駐の自動周回は提供しません。`arena auto` は明示実行の単発コマンド、`arena target-watch` は明示実行の監視ループ（既定60秒間隔、`--once` で1ポーリング）、`multi arena-watch` は全アカウントの保存候補を1プロセスで監視する明示実行コマンド（既定 dry-run、`--execute` は `--yes` 必須）です。
- API 仕様の詳細は `docs/api/ARENA_API.md` を参照してください。
