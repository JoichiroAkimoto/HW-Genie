---
name: asgard-raid
description: HW-Genie を使用して、Asgard（ギルドレイド）のボス戦（Osh / Maestro 週）でアカウントごとに登録した最大5チームを自動実行します。
---
# Asgard ボス戦 (HW-Genie 版)

## 概要

`clanRaid_startBossBattle` / `clanRaid_endBossBattle` を使って Asgard のボス戦を自動化します。チームはアカウント × ボス（`osh` / `maestro`）× slot（1〜5）ごとに専用テーブル `asgard_raid_teams` へ保存します。週は `clanRaid_getInfo` の `shop` に含まれる buffId シグネチャ（Osh: 61〜81 / Maestro: 112〜133）で自動判定します。shop が空（全 slot 購入済み等）の場合は、同じ週の buffId を持つ `buffs` をフォールバックに使います。

- **チーム登録**: `team set <1-5> --boss osh|maestro --heroes <5体> [--pet N] [--favor HERO=PATRON ...] [--disabled] [--memo TEXT]`。`enabled` はチームごとでデフォルト `true`。`--disabled` を付けたチームは実行時にスキップされます。ヒーロー／ペット／パトロン ID は Library キャッシュ（マスタ）と照合し、未登録 ID があれば保存前にエラーになります。Library キャッシュが無い場合は警告を表示して照合をスキップし、オフラインでも保存できます（`hw-genie library sync` でキャッシュを作成）。キャッシュに専用の `heroMaster` / `pet` カテゴリが無い（または空）場合、影響するカテゴリ（ペットは照合対象の ID があるとき）について警告を表示して統合 `hero` マップへフォールバックします。ヒーロー名が一切無い場合は警告を表示して照合をスキップします。
- **実行**: `run` は週を自動判定し、`enabled=true` のチームを slot 昇順で実行します。通常は次の2コールです（未確定 `end` 時は、その slot 開始時点の想定残回数（実行前の `bossAttempts` − 既に確定した消費数）と `bossAttempts` が一致したときのみ同じ slot で start/end を最大2回再試行し、間に `clanRaid_getInfo` で確認）。
  1. `clanRaid_startBossBattle`（`heroes` / `pet` / `favor`）— 攻撃を開始します（`bossAttempts` は対応する `end`（同じ slot の end）が `afterInvalid=true` で確定したときに1減ります）。
  2. `clanRaid_endBossBattle` に **空の `progress`** を送信（`args: {"result":{"win":false,"stars":0},"progress":[]}`）。通常はサーバーがクライアント側シミュレーションの不備とみなし、**サーバー側オートバトル**で結果を確定します（レスポンスの `result.afterInvalid: true`。実機検証済み serverVersion 300, 2026-11-17）。`afterInvalid` が false / 欠落の場合は未確定として下記の再試行・エラー判定に従います。
- **重要**: `end` を送らないとバトルは未確定のまま残り、`clanRaid_getInfo` を何度読んでも `userStats.damage` は増えず、`bossAttempts` も減りません。空 `progress` の `end` が `afterInvalid=false` / 欠落を返した場合も未確定で、通常は `bossAttempts` も減りません（実測）。ただし `bossAttempts` が想定残回数より減っている場合は消費済みとしてエラーになります。必ず `end`（空 progress）を送り、未確定時は CLI の再試行/エラー判定に従ってください。
- **スコア表示**: `afterInvalid=true` で確定した `end` レスポンスの `result.damage`（defender ごとの damage）を合計し、チーム別 damage / 合計 damage / `bossAttempts` の前後 / `userStats.damage`・`points` の前後を表示します。実行後スコアはサマリーとログ（`asgard-raid score (...)`）に残ります。
- **週間ランキング報酬**: ボス戦の最後に `clanRaid_farmRatingReward` を `standingClan`（ギルド）→ `standingUser`（個人）の順で受け取ります。週1回のため、受取済みなどのエラーは**スキップ扱い**にしてラン全体を失敗にしません（認証エラーのみ再送出）。
- **ボス撃破・ダメージ報酬**: ボス戦の後に `clanRaid_getInfo` を再取得し、`stats.bossKilled`（撃破済みレベル）と `userStats.bossReward` / `damageReward`（受取済み）を比較して、未受取分だけ `clanRaid_farmBossReward`（`{"level": N}`）と `clanRaid_farmBossDamageReward`（`{"damage": N}`）を1件ずつ呼びます。ダメージ報酬の全しきい値（15,000〜10,000,000）は尺度が API から返らないためコード側の固定表です。受取済み・利用不可・通信エラーは**スキップ扱い**（認証エラーのみ再送出）。ボス未挑戦・全チームスキップ・週判定不能でも、未受取報酬があれば受け取ります。
- **`--dry-run`**: 週判定、実行予定チーム、未受取のボス撃破／ダメージ報酬の表示のみ（攻撃も報酬受取もしません）。`multi asgard-raid --dry-run` のサマリーは未受取件数を `bossN? dmgN?` で表示します。
- **ログからの復元**: `team import-log [--boss osh|maestro] [--user-id ID] [--overwrite] [--dry-run] [--latest]`。`--boss` 省略時は `clanRaid_getInfo` から現在の週のボスを自動判定し、表示してから進みます（週を判定できない場合は `userGetInfo` や `clanRaid_logBoss` を呼ばず、`--boss osh` / `--boss maestro` の明示を促すエラーになります）。`clanRaid_logBoss` の自分の戦闘履歴を攻撃順に読み、`attackers` の `type="hero"`（`favorPetId`、無ければ `petId` が favor）と `type="pet"` から heroes / pet / favor を復元して slot 1..N に登録します。既存 slot はデフォルトでスキップし、`--overwrite` で置換します（`enabled` / `memo` は保持）。履歴が6件以上ある場合は slot 対応が曖昧になるためエラーになりますが、`--latest` を付けると**直近5件**を攻撃順に slot 1..5 へ割り当てます。`--user-id` 省略時は `userGetInfo` で自分の player ID を解決します。
- **停止条件**: `start` 失敗（初回の `NotAvailable` はスキップ、有効チームが1件以上あり、そのすべてが初回 `NotAvailable` ならエラー、再試行時の `start` 失敗（`NotAvailable` を含む）はエラーで停止）、`end` 失敗、または未確定 end の検証・再試行失敗/キャンセルで残りチームを停止します（認証切れは `HWAuthError` として上位へ）。残り `bossAttempts` が 0 以下の場合は、キャンセル要求がないときに限り後続の有効チームを攻撃せず `no attempts left` としてスキップし、後続 disabled チームの記録までは走査を続けます（キャンセル済みなら後述のとおり `skipped (cancelled)`）。チームが0件・attempts 0 以下でも週間報酬・ボス報酬の受け取りと実行後スコアの取得は行います。
- **`multi asgard-raid`**:
  - 実行: 全アカウントで実行し、攻撃回数を消費するため **`--yes` 必須**（`--dry-run` は `--yes` 不要）。他アカウント実行中のキャンセルで pending のまま終了したアカウントは runner 専用の pending-interrupt マーカー（`InterruptedError` サブクラス、メッセージ `interrupted by user`）として ok + `interrupted`（Note は実実行 `interrupted`、`--dry-run` では `dry-run; interrupted`）になります。worker 自身に由来する plain `InterruptedError`（例: worker の `KeyboardInterrupt` が runner で `InterruptedError("interrupted by user")` に変換されたもの）は pending マーカーと区別され、`asgard-raid` では ok=False・`interrupted=False` の実失敗になります（ToE / Invasion の協調キャンセル互換とは異なります）。
  - 並列度: 既定は1アカウントずつ逐次実行であり、`HW_MAX_PARALLEL` は常に適用されません。実実行では `--parallel N`（N が2以上）を明示した場合のみ並列、`--parallel 1` は逐次、1未満は exit 2。`--dry-run` では1未満は exit 2、1以上は指定値を無視して常に逐次実行します。
  - サマリー Note: 理由順は `skipped already used` → `no attempts left` → `disabled` → `cancelled` → `unknown reason` 固定で、同じ理由の複数 slot は `slot 1, slot 2` とカンマ区切りです。
    - 基本 Note: チームが空の場合、ボス週判定不能（`boss` なし）の実実行は `week not detected`、それ以外の空チームは `no teams registered`、dry-run は `dry-run`（空チームは `dry-run; no teams registered`）、それ以外は `-` です。エラーが返った場合はエラー文言、失敗チームがある場合は `N team(s) failed` が基本 Note を置き換え、その後に skip note を `; ` で追記します。
    - 実実行の有効（enabled）チームの SKIPPED は、`skip_reason` が `disabled` なら disabled、それ以外で `is_cancelled`（`cancelled=True` または `skip_reason=cancelled`）なら `cancelled: slot N`（単体 CLI は `skipped (cancelled)`）に集約します。それ以外の既知の理由（`no attempts left` / `already used`（multi サマリー表示は `skipped already used`、単体 CLI 表示は `skipped (already used)`））は各バケット、未設定・空文字・未知文字列は `unknown reason: slot N`（単体 CLI は `skipped (unknown reason)`）に集約します。disabled チームや `skip_reason=disabled` は `cancelled=True` 等でも常に `disabled: slot N` / `skipped (disabled)` に集約します。
    - `skipped already used` は通常表示しますが、全有効 slot が初回 `NotAvailable` のエラー時のみエラー文言に置き換えて非表示にします（disabled チームのスキップがあれば `disabled: slot N` のみ併記）。
    - 試行中に残回数が尽きた場合は `no attempts left: slot N`（複数は `no attempts left: slot 1, slot 2`）で、キャンセルスキップと併存し得ます。開始時点で0以下の場合は、有効チームが `no attempts left` でスキップされキャンセルが無ければ `no attempts left`（disabled チームがあれば `disabled: slot N` も併記）、全チーム disabled なら `disabled: slot N` のみ、キャンセルスキップが含まれる場合は `no attempts left` 系を出さず `cancelled: slot N`（disabled があれば `disabled: slot N` も併記）になります。ただしエラーや失敗チームがある場合はエラー/失敗文言を優先し、これらの `no attempts left: slot N` 抑止は適用しません（`no attempts left: slot N` の内訳を併記します）。
    - 通常の成功 run でも disabled チームがあれば `disabled: slot N` を併記します。キャンセル・エラーで停止した場合は停止までに走査した disabled チームのみを併記し、停止位置より後ろの disabled チームは走査しないため Note にも含めません（例: slot 1 のキャンセル・エラーと slot 2 disabled では `cancelled: slot 1` / slot 1 のエラーのみ）。

### 未確定・使用済みチーム

- 初回 `start` が `NotAvailable`（使用済みヒーロー/チーム等）を返した slot は単体 CLI 表示で `skipped (already used)`（multi サマリーでは `skipped already used`）として次の slot へ進みます（他エラーは停止。有効チームが1件以上あり、そのすべてが初回 `NotAvailable` の場合はエラー）。
- `end` の `result.afterInvalid` が true でない場合、そのバトルは未確定で damage 0 / replay なし / `clanRaid_logBoss` に記録なし / 通常は `bossAttempts` も減りません（実測）。`bossAttempts` が想定残回数と一致しない場合（減少=消費済み、増加=想定外）はエラーになります。
  - 再試行条件: `clanRaid_getInfo` で `bossAttempts` がその slot 開始時点の想定残回数（実行前の `bossAttempts` − 既に確定した消費数）と一致したときのみ同じ slot を最大2回再試行します。
  - エラー条件: 消費済み・実行前不明・確認不能・再試行尽き・想定残回数より増加・再試行時の `start` 失敗（`NotAvailable` を含む。`NotAvailable` は `end not auto-simulated (retry start NotAvailable)`、その他は `... (retry start failed: X)`）はエラーとして残りを停止します。
- 未確定 `end` のキャンセル判定:
  - 協調キャンセルの対象: `multi asgard-raid` と単体 `hw-genie asgard-raid run` の両方が、同じ共有キャンセルイベント `runner.is_cancelled()` を使います。したがって下記のキャンセルタイミング／境界（slot 送信前キャンセル → `skipped (cancelled)`、未確定 end の検証中キャンセル → `cancelled after unresolved end (<detail>)` エラー、`start` 送信後は必ず `end` を送信、停止後の週間報酬・ボス報酬受取と実行後スコア取得）は両者で共通です。ラッパーだけが異なります:
    - `multi asgard-raid`: `cmd_multi` の 1回目 Ctrl+C は `request_cancel()` の後に `KeyboardInterrupt` を送出して runner の部分結果回収へ移します（ok / `interrupted` 判定は `multi asgard-raid` の説明を参照）。
    - 単体 `hw-genie asgard-raid run`: `main._cooperative_sigint` が 1回目 Ctrl+C で `request_cancel()` のみを行い `KeyboardInterrupt` を送出しないため、進行中の `start` / `end` RPC を中断させずに停止境界まで進みます。クリーンな停止（`result.error` なし・`failed_count == 0`・`interrupted` True）はサマリーと `Interrupted by user (Ctrl+C); stopped cleanly.` を表示して exit 0、未確定 end のキャンセルやその他のエラーは `HWCliError` で exit 1、2回目 Ctrl+C は `SIG_DFL` を戻して `SystemExit(130)`（exit 130）で強制中断します。通常の実行終了時には元の SIGINT ハンドラを復元し、強制中断では `SIG_DFL` を維持します。いずれの場合も `reset_cancel()` で共有キャンセルフラグをクリアします。
  - キャンセルタイミング: 検証前・検証待機中・検証 RPC 呼び出し中〜結果受領・再試行条件一致から検証関数復帰前・終端エラー確定直前までのキャンセルは未確定エラーとして記録して停止し、検証関数がリトライ可（`None`）を返した後〜再試行 `start` 送信前のキャンセルは `skipped (cancelled)` で停止します（enabled slot の初回 start 前キャンセルも同じ）。検証開始時・検証待機中（sleep 完了後）・検証 `getInfo` 前・検証 RPC 結果受領後（リトライ可能経路で検証関数が `None` を返す前）のキャンセルは詳細なしの `cancelled after unresolved end` になります。終端エラー（消費済み・実行前不明・確認不能・再試行尽き・想定残回数より増加）の詳細が決まった後にキャンセルされた場合は `cancelled after unresolved end (<detail>)` のように詳細を併記します（例: `(attempt consumed)` / `(retries exhausted)` / `(bossAttempts before run unknown)`）。
  - 失敗経路（初回 `start` / `end` / 再試行 `start`）: 初回 `start` の `NotAvailable` は単体 CLI 表示で `skipped (already used)`・multi サマリーは `skipped already used` として次へ進みますが、有効チームが1件以上あり全有効 slot が初回 `NotAvailable` の場合はエラー（Note は `all enabled teams were skipped (start NotAvailable)`（定数 `ALL_ENABLED_TEAMS_SKIPPED_ERROR`）、run-log は `ok=False`）になります。その他の初回 `start` 失敗は単体 CLI チーム表示で `start failed: X`、multi Note / run-log は `start failed for slot N: X` のエラーになります。これらの失敗経路自体ではキャンセル判定を行わないため、キャンセル要求があってもその場では `interrupted` フラグは付かず通常のエラー/スキップになります（初回 `NotAvailable` で後続 enabled slot があれば次 slot の先頭でキャンセル判定され得ます）。`end` 失敗・再試行 `start` 失敗で停止する経路でもキャンセル判定を行わず、キャンセル要求があっても `interrupted` フラグは付かず通常のエラーになります。
  - その他のキャンセル境界: キャンセル判定は enabled slot のループ内で行うため、チーム0件・全チーム disabled では cancelled の記録・`interrupted` フラグは付きません（全 disabled の disabled `SKIPPED` 自体は記録されます）。`selected` が決まった実実行（`--boss` 明示で週判定不能の場合を含む）では、初回 `clanRaid_getInfo` 中にキャンセルされても RPC 完了後に先行する disabled slot を `disabled` として記録した上で、最初の enabled slot を `skipped (cancelled)` として記録します（`--boss` 未指定でボス未確定（`selected is None`）の実実行ではチームループに入らないため cancelled を記録せず、報酬受取・スコア取得は行います。dry-run は早期 return し記録しません）。初回・再試行を問わず `start` 送信後〜`end` 送信前はキャンセル判定を行わず、`end` は必ず送ります。`end` 成功後は `afterInvalid=true` なら確定結果として扱い、`afterInvalid=false` / 欠落でキャンセルされていれば直後の検証前判定で未確定エラーになり、キャンセルされていなければ検証・再試行へ進みます（キャンセルされていない場合、実行前 `bossAttempts` が不明なら検証・再試行せず即座に `end not auto-simulated (bossAttempts before run unknown)` の未確定エラー）。
  - 停止後の報酬: キャンセルで停止した場合も、その時点までの成果に対する週間報酬・ボス報酬の受取と実行後スコアの取得は行います。
- 検証のための sleep と検証 `clanRaid_getInfo` は、実行前 `bossAttempts` が判明している場合のみ行います（inter-slot sleep と pre-reward sleep は下記の条件で実行します）。検証 sleep 開始前に既にキャンセル済みなら sleep しません。検証 sleep 中にキャンセルされた場合は sleep 完了後に検証 RPC へ進まず未確定エラーにします。キャンセルされていなければ `end` → 検証 `clanRaid_getInfo` の前に1回 sleep します。実行前 `bossAttempts` が不明な場合は、検証開始時のキャンセルなら詳細なしの `cancelled after unresolved end`、詳細（`bossAttempts before run unknown`）が確定した後のキャンセルなら `cancelled after unresolved end (bossAttempts before run unknown)` を併記、キャンセルされていなければ検証のための sleep も検証 `getInfo` も行わず即座に `end not auto-simulated (bossAttempts before run unknown)` の未確定エラーになります。検証後の再試行 `start` 前には追加 sleep を入れません（初期 `getInfo` → `start` と同じ扱い）。
- 成功した slot の後も、キャンセルされておらず、残り `bossAttempts`（`attempts_before − spent_attempts`、実行前不明なら残あり扱い）と実際に次に start する enabled slot がある場合のみ、次 slot の `start` 前に sleep します（後続に start する enabled slot が無い（残りが disabled のみ）・残回数 0 以下・sleep 開始時点で既にキャンセル済み・単一 slot では inter-slot sleep しません。inter-slot sleep 中にキャンセルされた場合は待機完了後に次の enabled slot を `skipped (cancelled)` として記録します（間に disabled があれば disabled は通常どおり走査・記録）。初回 `start` が `NotAvailable` でスキップされた後も同じ条件で次 slot の `start` 前に sleep します。`selected` が決まった実実行では（`--boss` 明示で週判定不能の場合・チーム0件・全 disabled を含む）、チーム処理の後、週間報酬受取前に必ず1回 `sleep` します（キャンセル・エラー結果で停止した場合・チーム0件・全 disabled でも同様。ただし例外送出時は pre-reward sleep に到達しません）。`--boss` 未指定でボス未確定（`selected is None`）の実実行だけがチームループと pre-reward `sleep` を行わずに報酬受取へ進みます。
- `start` レスポンスの `battle` が無い・空 dict・dict 以外の場合は警告して `end` を送信し、その時点の直近の successful `start` で `battle` が欠落していた場合、`end` 失敗・未確定エラー（検証前・待機中・検証 RPC 呼び出し中〜結果受領後・再試行判定前・終端エラー確定直前のキャンセル（詳細併記を含む）、再試行時の `start` 失敗/`NotAvailable` を含む）の詳細末尾に `start response missing battle` を付記します。

## ワークフロー

> **Tip**: 複数アカウントを使う場合は `uv run hw-genie auth --list` でアカウント別名を確認してください。

1. チームを登録（例: Maestro の slot 1）:
   ```bash
   uv run hw-genie asgard-raid team set 1 \
     --boss maestro -a <account> \
     --heroes 50 60 58 51 72 --pet 6005 \
     --favor 50=6005 --favor 51=6001 --favor 58=6008 --favor 60=6006 --favor 72=6002 \
     --memo "template"
   ```
2. 登録内容を確認:
   ```bash
   uv run hw-genie asgard-raid team list -a <account>
   uv run hw-genie asgard-raid team list -a <account> --boss maestro
   ```
3. 既存の戦闘履歴からチームを復元（`clanRaid_logBoss`）:
   ```bash
   # --boss 省略時は現在の週のボスを自動判定（まず dry-run で復元内容を確認）
   uv run hw-genie asgard-raid team import-log -a <account> --dry-run
   # ボスを明示する場合
   uv run hw-genie asgard-raid team import-log --boss maestro -a <account> --dry-run
   # 既存 slot を埋めない（デフォルト） / 置換する
   uv run hw-genie asgard-raid team import-log --boss maestro -a <account>
   uv run hw-genie asgard-raid team import-log --boss maestro -a <account> --overwrite
   # 履歴が6件以上あるときは直近5件を使う
   uv run hw-genie asgard-raid team import-log --boss maestro -a <account> --latest
   # 別プレイヤーの履歴を指定
   uv run hw-genie asgard-raid team import-log --boss maestro -a <account> --user-id <playerId>
   ```
4. 実行前に計画だけ確認（攻撃なし。未受取のボス撃破／ダメージ報酬も表示）:
   ```bash
   uv run hw-genie asgard-raid run -a <account> --dry-run
   ```
5. 実行:
   ```bash
   uv run hw-genie asgard-raid run -a <account>
   # 週の自動判定が外れる場合のみ明示
   uv run hw-genie asgard-raid run -a <account> --boss osh
   ```
6. 全アカウント一括（攻撃回数を消費するため `--yes` 必須）:
   ```bash
   uv run hw-genie multi asgard-raid --dry-run
   uv run hw-genie multi asgard-raid --yes
   ```
7. チームの削除:
   ```bash
   uv run hw-genie asgard-raid team remove 1 --boss maestro -a <account>
   ```

## 週次自動化レシピ

cron / systemd timer / OpenCode automation で週次実行する場合の標準手順です。実際の週次リセット時刻に合わせてスケジュールを設定してください（下記の曜日・時刻はプレースホルダーです）。

1. まず dry-run で対象アカウントと未受取報酬をプレビュー:
   ```bash
   uv run hw-genie multi asgard-raid --dry-run
   ```
2. 問題なければ実実行（攻撃回数を消費するため **`--yes` 必須**）:
   ```bash
   uv run hw-genie multi asgard-raid --yes
   ```
3. 実行結果は `uv run hw-genie log ls`（詳細は `uv run hw-genie log show <id>`）で確認します。

- 並列度: `multi asgard-raid` は既定で1アカウントずつ逐次実行し、`HW_MAX_PARALLEL` を参照しません。レートリミット回避のため `--parallel` は省略（または `1`）のままにしてください。
- 終了コード:
  - `multi asgard-raid`: `0` = 成功、`1` = 実失敗、`130` = 1回目・2回目いずれの Ctrl+C でも中断（1回目は `request_cancel()` 後に `KeyboardInterrupt` で部分結果を回収し、`run_logs` は `status=failed` / `exit_code=130`）。
  - 単体 `hw-genie asgard-raid run`: `0` = 成功および1回目 Ctrl+C によるクリーン停止、`1` = 未確定 end の検証中キャンセル（`cancelled after unresolved end`）等の実失敗、`130` = 2回目 Ctrl+C による強制中断。
- cron の例（曜日・時刻と `<ABS_PATH_TO_UV>` は環境に合わせて置換。cron の PATH は最小構成のため `uv` の絶対パスを指定するか、crontab 内で `PATH=...` を設定してください）:
  ```cron
  <MM> <HH> * * <weekday> cd /path/to/HW-Genie && <ABS_PATH_TO_UV> run hw-genie multi asgard-raid --yes
  ```
  `--dry-run` は手順 1 の手動プレビューで使い、無人 cron では実行しません（余分な `clanRaid_getInfo` 呼び出しと `run_logs` 記録を避けるため）。

## 注意

- チームはボスごとに独立です。Osh 週と Maestro 週で同じ slot を使っても上書きされません。
- `team set` は同一 `(account, boss, slot)` を上書きします。登録し直す際は `--disabled` / `--memo` もその回の指定が正になります。
- `--favor` の hero は `--heroes` に含まれる必要があります。hero は5体ちょうど・重複不可です。
- 攻撃回数（`bossAttempts`）は `endBossBattle` が `afterInvalid=true` でバトルを確定したときに1減ります（`afterInvalid=false` / 欠落の未確定バトルでは通常は減らない（実測）。想定残回数と一致しない場合（減少=消費済み、増加=想定外）はエラー）。未確定 end の再試行・エラー条件・キャンセル・`battle` 欠落サフィックスの詳細は [未確定・使用済みチーム](#未確定使用済みチーム) を参照してください。`end` 自体を送れなかった場合はゲーム側で状態を確認してください。
