"""ヒーロースキルポイントの余りを未 MAX スキルへ自動配分（`heroUpgradeSkill`）。

スキルポイントは `userGetInfo` の `refillable`（id=2、自然回復上限 20、5 分で 1 回復）が
サーバー側の正で、ポイントの購入は一切行わない。API が報告した非負の残量は 20 を
超えていてもそのまま消費対象にする（切り捨てない）。未 MAX のスキルは `heroGetAll` の
各ヒーローの `skills` と `level` から判定し、スキル上限はヒーローのレベルと同じ。
`heroUpgradeSkill` の `skill` 引数は tier（1〜4）で、`heroGetAll.skills` の通常スキル
（アセンションスキル `8xxx` を除く）ちょうど 4 件をレスポンス順に tier 1〜4 として扱う。
4 件でないヒーローは形が想定外として `SkillReadError` にする（fail closed）。
tier はヒーローの `color` で解放条件（1, 2, 4, 7）を満たすものだけを対象にする。

状態は DB に持たず、実行のたびに `userGetInfo` + `heroGetAll` を読み直す。
1 レベル上げ = `heroUpgradeSkill` 1 コール（1 レベル）。ポイント残高の範囲で、
現在レベルが低いスキルから順に配分する。実行後は状態を再読し、通常スキルの
レベル変化を RPC 成功回数と照合して実測値で報告する。購入 API は呼ばない。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from hw_genie.core.client import (
    ApiAction,
    AUTH_ERROR_NAMES,
    Emojis,
    HWAuthError,
    HWClient,
    Messages,
    ResponseStatus,
)
from hw_genie.core.library import resolve_name
from hw_genie.core.utils import display_width, pad

logger = logging.getLogger(__name__)

#: スキルポイントの `userGetInfo.refillable` id（実測: 自然回復上限 20）。
SKILL_POINTS_REFILLABLE_ID = 2
#: スキルポイントの自然回復上限（5 分で 1 回復、UI 表示の上限）。
#: API が 20 を超える残量を報告した場合は正の報告値としてそのまま使い、切り捨てない。
SKILL_POINTS_MAX = 20
#: tier 1〜4 の解放に必要なヒーロー color（白・緑・青・紫）。
SKILL_TIER_COLORS = (1, 2, 4, 7)
#: 通常スキルの数（`heroGetAll.skills` の先頭から tier 1〜4 に対応）。
MAX_SKILL_TIERS = len(SKILL_TIER_COLORS)
#: アセンションスキルの ID は 8xxx 台（通常 4 スキルと混ぜない）。
ASCENSION_SKILL_ID_FLOOR = 8000


class SkillReadError(Exception):
    """`userGetInfo` / `heroGetAll` の読み取り・パース失敗（認証エラーは除く）。"""


@dataclass(frozen=True)
class SkillLevel:
    """ヒーロー 1 スキル分のレベル情報。"""

    skill_id: int
    tier: int
    level: int
    max_level: int

    @property
    def deficit(self) -> int:
        return max(0, self.max_level - self.level)


@dataclass(frozen=True)
class HeroSkillState:
    """`heroGetAll` 1 件から抽出した、スキル判定に必要な項目だけ。"""

    hero_id: int
    level: int
    color: int
    skills: tuple[SkillLevel, ...]


@dataclass(frozen=True)
class SkillSnapshot:
    """スキルアップ計画に必要なアカウント状態。"""

    points: int
    gold: int | None
    heroes: tuple[HeroSkillState, ...]


@dataclass(frozen=True)
class SkillUpAction:
    """1 スキルへまとめて振るレベルアップ計画。"""

    hero_id: int
    skill_id: int
    tier: int
    levels: int
    from_level: int
    to_level: int


@dataclass
class SkillRunResult:
    """1 アカウント 1 実行の結果（`multi` サマリーと run_logs に載せる）。"""

    upgrades: int = 0
    targets: int = 0
    heroes: int = 0
    #: 実行前の残り必要レベル合計（未解放スキルを含む）。読み取り失敗なら None。
    deficit_before: int | None = None
    #: 実行後（または dry-run の計画後）の残り必要レベル合計。不明なら None。
    deficit_after: int | None = None
    #: 実行前の残りポイント。状態読み取りに失敗して不明なら None。
    points_before: int | None = None
    #: 実行後（または dry-run の計画後）の残りポイント。最終再読に失敗したら None。
    points_after: int | None = None
    gold_before: int | None = None
    gold_after: int | None = None
    gold_spent: int | None = None
    failed: int = 0
    error: str | None = None
    details: list[str] = field(default_factory=list)
    #: 成功/計画時の短い対象要約（multi サマリーの Note 用）。
    summary: str | None = None

    @property
    def is_failure(self) -> bool:
        return bool(self.error) or self.failed > 0


# ---------------------------------------------------------------- パース


def _as_int(value: Any) -> int | None:
    """int（または整数文字列）だけを int に変換する（bool・float・不正値は None）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _error_name(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("name") or error.get("message") or "unknown")
    return str(error)


def parse_skill_points(payload: Any) -> int:
    """`userGetInfo.response` の `refillable` からスキルポイント（id=2）を読む。

    非負の報告値は自然回復上限 20 を超えていてもそのまま返す（購入・切り捨てなし）。
    """
    if not isinstance(payload, dict):
        raise SkillReadError("userGetInfo response is not an object")
    refillable = payload.get("refillable")
    if not isinstance(refillable, list):
        raise SkillReadError("userGetInfo response has no refillable list")
    for item in refillable:
        if not isinstance(item, dict):
            continue
        if _as_int(item.get("id")) != SKILL_POINTS_REFILLABLE_ID:
            continue
        amount = _as_int(item.get("amount"))
        if amount is None or amount < 0:
            raise SkillReadError(
                f"skill points (refillable id {SKILL_POINTS_REFILLABLE_ID}) amount is unreadable"
            )
        return amount
    raise SkillReadError(
        f"userGetInfo has no refillable id {SKILL_POINTS_REFILLABLE_ID} (skill points)"
    )


def parse_gold(payload: Any) -> int | None:
    """`userGetInfo.response.gold` を表示用に読む（読めなければ None）。"""
    if not isinstance(payload, dict):
        return None
    gold = _as_int(payload.get("gold"))
    if gold is None or gold < 0:
        return None
    return gold


def parse_heroes(payload: Any) -> tuple[HeroSkillState, ...]:
    """`heroGetAll.response` を `HeroSkillState` のタプルにする。

    `skills` の通常キー（8xxx 未満）がちょうど 4 件あることを必須とし、
    レスポンス順に tier 1〜4 とみなす。各スキルの上限をヒーローの `level` とする。
    通常スキルが 4 件でない場合や形が読めない場合は `SkillReadError` にする
    （MAX 済みと誤認して何もしない事故を避ける）。
    """
    if not isinstance(payload, dict):
        raise SkillReadError("heroGetAll response is not an object")
    heroes: list[HeroSkillState] = []
    for raw_id, data in payload.items():
        if not isinstance(data, dict):
            continue
        hero_type = data.get("type")
        if hero_type is not None and hero_type != "hero":
            continue
        hero_id = _as_int(data.get("id", raw_id))
        if hero_id is None or hero_id < 0:
            raise SkillReadError(f"heroGetAll hero id is unreadable ({raw_id!r})")
        level = _as_int(data.get("level"))
        if level is None or level <= 0:
            raise SkillReadError(f"hero {_hero_label(hero_id)} level is unreadable")
        color = _as_int(data.get("color"))
        if color is None or color < 0:
            raise SkillReadError(f"hero {_hero_label(hero_id)} color is unreadable")
        raw_skills = data.get("skills")
        if not isinstance(raw_skills, dict):
            raise SkillReadError(f"hero {_hero_label(hero_id)} skills is not an object")

        normal_skills: list[tuple[int, int]] = []
        for raw_skill_id, raw_level in raw_skills.items():
            skill_id = _as_int(raw_skill_id)
            if skill_id is None or skill_id < 0:
                raise SkillReadError(
                    f"hero {_hero_label(hero_id)} has unreadable skill id {raw_skill_id!r}"
                )
            if skill_id >= ASCENSION_SKILL_ID_FLOOR:
                continue
            skill_level = _as_int(raw_level)
            if skill_level is None or skill_level < 0:
                raise SkillReadError(
                    f"hero {_hero_label(hero_id)} skill {_skill_label(skill_id)} "
                    "level is unreadable"
                )
            normal_skills.append((skill_id, skill_level))
        if len(normal_skills) != MAX_SKILL_TIERS:
            raise SkillReadError(
                f"hero {_hero_label(hero_id)} has {len(normal_skills)} normal skills "
                f"(expected {MAX_SKILL_TIERS})"
            )
        skills = tuple(
            SkillLevel(skill_id=skill_id, tier=index, level=skill_level, max_level=level)
            for index, (skill_id, skill_level) in enumerate(normal_skills, start=1)
        )
        heroes.append(HeroSkillState(hero_id=hero_id, level=level, color=color, skills=skills))
    heroes.sort(key=lambda hero: hero.hero_id)
    return tuple(heroes)


def _unwrap(detail: Any, ident: str) -> dict[str, Any]:
    """`HWClient.call` の batch 応答から `ident` の `response` を取り出す。"""
    if not isinstance(detail, dict):
        raise SkillReadError(f"unexpected response format for {ident}")
    entry = detail.get(ident)
    if not isinstance(entry, dict):
        raise SkillReadError(f"missing {ident} in batched response")
    if entry.get("error") is not None:
        name = _error_name(entry["error"])
        if name in AUTH_ERROR_NAMES:
            raise HWAuthError(Messages.AUTH_ERROR)
        raise SkillReadError(f"{ident} failed ({name})")
    inner = entry.get("result")
    if not isinstance(inner, dict):
        raise SkillReadError(f"no result object for {ident}")
    response = inner.get("response")
    if not isinstance(response, dict):
        raise SkillReadError(f"no response object for {ident}")
    return response


def fetch_snapshot(client: HWClient) -> SkillSnapshot:
    """`userGetInfo` + `heroGetAll` を 1 リクエストで読み、スキル状態を返す。"""
    payload = {
        "calls": [
            {"name": ApiAction.USER_GET_INFO, "args": {}, "context": {"actionTs": 0}, "ident": "user"},
            {"name": ApiAction.HERO_GET_ALL, "args": {}, "context": {"actionTs": 0}, "ident": "heroes"},
        ]
    }
    res = client.call(payload)
    if res.status != ResponseStatus.SUCCESS:
        raise SkillReadError(f"skill state read failed ({res.error_name or res.status.value})")
    user = _unwrap(res.detail, "user")
    heroes_payload = _unwrap(res.detail, "heroes")
    points = parse_skill_points(user)
    gold = parse_gold(user)
    heroes = parse_heroes(heroes_payload)
    if not heroes:
        raise SkillReadError("heroGetAll returned no heroes")
    return SkillSnapshot(points=points, gold=gold, heroes=heroes)


# ---------------------------------------------------------------- 計画


def tier_unlocked(tier: int, color: int) -> bool:
    """tier がヒーローの color で解放済みか。"""
    if not 1 <= tier <= MAX_SKILL_TIERS:
        return False
    return color >= SKILL_TIER_COLORS[tier - 1]


def unmaxed_skills(snapshot: SkillSnapshot) -> list[tuple[HeroSkillState, SkillLevel]]:
    """解放済みで現在レベル < 上限のスキルを、配分順に返す。

    配分順は「現在レベルが低い順 → heroId → tier」。
    """
    candidates: list[tuple[HeroSkillState, SkillLevel]] = []
    for hero in snapshot.heroes:
        for skill in hero.skills:
            if skill.skill_id >= ASCENSION_SKILL_ID_FLOOR:
                continue
            if tier_unlocked(skill.tier, hero.color) and skill.deficit > 0:
                candidates.append((hero, skill))
    candidates.sort(key=lambda pair: (pair[1].level, pair[0].hero_id, pair[1].tier))
    return candidates


def total_deficit(snapshot: SkillSnapshot, *, include_locked: bool = False) -> int:
    """未 MAX スキルをすべて MAX にするためのレベル合計。

    既定では今すぐ振れる解放済みスキルだけを数える。``include_locked=True``
    では未解放 tier も含め、現在レベルから上限（ヒーロー level）までの不足分を
    合算する。アセンションスキル（8xxx）は対象外。
    """
    if include_locked:
        return sum(
            skill.deficit
            for hero in snapshot.heroes
            for skill in hero.skills
            if skill.skill_id < ASCENSION_SKILL_ID_FLOOR
        )
    return sum(skill.deficit for _hero, skill in unmaxed_skills(snapshot))


def plan_up(snapshot: SkillSnapshot, limit: int | None = None) -> list[SkillUpAction]:
    """スキルポイント（と任意の上限制限）の範囲でスキルアップ計画を作る。"""
    budget = snapshot.points
    if limit is not None:
        budget = min(budget, max(0, limit))
    if budget <= 0:
        return []
    actions: list[SkillUpAction] = []
    remaining = budget
    for hero, skill in unmaxed_skills(snapshot):
        if remaining <= 0:
            break
        levels = min(remaining, skill.deficit)
        if levels <= 0:
            continue
        actions.append(
            SkillUpAction(
                hero_id=hero.hero_id,
                skill_id=skill.skill_id,
                tier=skill.tier,
                levels=levels,
                from_level=skill.level,
                to_level=skill.level + levels,
            )
        )
        remaining -= levels
    return actions


# ---------------------------------------------------------------- 表示


def format_skill_points(points: int) -> str:
    """スキルポイントを `N/20` 形式（自然上限超えは `N (natural cap 20)`）にする。"""
    if points <= SKILL_POINTS_MAX:
        return f"{points}/{SKILL_POINTS_MAX}"
    return f"{points} (natural cap {SKILL_POINTS_MAX})"


def _hero_label(hero_id: int) -> str:
    """ヒーロー名がキャッシュにあれば ``ID (名前)``、なければ ID を返す。"""
    name = resolve_name("hero", hero_id)
    return f"{hero_id} ({name})" if name else str(hero_id)


def _skill_label(skill_id: int) -> str:
    """スキル名がキャッシュにあれば ``ID (名前)``、なければ ID を返す。"""
    name = resolve_name("skill", skill_id)
    return f"{skill_id} ({name})" if name else str(skill_id)


def _snapshot_json(snapshot: SkillSnapshot, account: str) -> dict[str, Any]:
    return {
        "account": account,
        "skillPoints": snapshot.points,
        "maxSkillPoints": SKILL_POINTS_MAX,
        "gold": snapshot.gold,
        "heroes": [
            {
                "heroId": hero.hero_id,
                "level": hero.level,
                "color": hero.color,
                "skills": [
                    {
                        "skillId": skill.skill_id,
                        "tier": skill.tier,
                        "level": skill.level,
                        "maxLevel": skill.max_level,
                        "unlocked": tier_unlocked(skill.tier, hero.color),
                    }
                    for skill in hero.skills
                ],
            }
            for hero in snapshot.heroes
        ],
    }


def print_status(client: HWClient, account: str, raw: bool = False) -> None:
    """スキルポイント残高と未 MAX スキルを表示する。"""
    snapshot = fetch_snapshot(client)
    if raw:
        print(json.dumps(_snapshot_json(snapshot, account), ensure_ascii=False, indent=2))
        return
    candidates = unmaxed_skills(snapshot)
    deficit = total_deficit(snapshot)
    actions = plan_up(snapshot)
    planned = sum(action.levels for action in actions)
    planned_heroes = len({action.hero_id for action in actions})
    gold_text = f"{snapshot.gold:,}" if snapshot.gold is not None else "?"
    print(f"\n=== Hero skill status: {account} ===")
    print(
        f"  skill points (refillable id {SKILL_POINTS_REFILLABLE_ID}): "
        f"{format_skill_points(snapshot.points)} | gold: {gold_text}"
    )
    print(
        f"  unmaxed: {len(candidates)} skill(s) on "
        f"{len({hero.hero_id for hero, _skill in candidates})} hero(es) | "
        f"total levels needed: {deficit:,}"
    )
    print(
        f"  up    : {planned} level(s) on {len(actions)} skill(s) / {planned_heroes} hero(es) "
        f"planned now | {max(0, snapshot.points - planned)} point(s) left after plan"
    )
    if candidates:
        hero_width = max(
            [4, *(display_width(_hero_label(hero.hero_id)) for hero, _ in candidates)]
        )
        skill_width = max(
            [5, *(display_width(_skill_label(skill.skill_id)) for _, skill in candidates)]
        )
        print("  unmaxed skills (plan order):")
        for hero, skill in candidates:
            print(
                f"    hero {pad(_hero_label(hero.hero_id), hero_width)} lv {hero.level} "
                f"skill {pad(_skill_label(skill.skill_id), skill_width)} "
                f"(tier {skill.tier}) {skill.level}/{skill.max_level} "
                f"(-{skill.deficit})"
            )


# ---------------------------------------------------------------- 実行


def _skill_level_map(snapshot: SkillSnapshot) -> dict[tuple[int, int], int]:
    """通常スキルの `(heroId, skillId) -> 現在レベル` 辞書。"""
    return {
        (hero.hero_id, skill.skill_id): skill.level
        for hero in snapshot.heroes
        for skill in hero.skills
    }


def _measured_level_changes(
    initial: SkillSnapshot, final: SkillSnapshot
) -> dict[tuple[int, int], int]:
    """通常スキルのレベル変化（final - initial、変化のないキーは含めない）。

    初回・最終の両方に存在する通常スキルだけを比較する。通常スキルが 4 件に
    満たない最終応答は `parse_heroes` が `SkillReadError` にするためここには
    届かず、最終再読失敗のフォールバック（RPC 成功回数）になる。ヒーロー自体が
    欠落した場合など、パースは通るが対象スキルが最終に無い場合は変化なしと
    して扱うため、confirmed との照合で不一致になる。
    """
    before = _skill_level_map(initial)
    after = _skill_level_map(final)
    changes: dict[tuple[int, int], int] = {}
    for key, before_level in before.items():
        after_level = after.get(key)
        if after_level is None:
            continue
        delta = after_level - before_level
        if delta != 0:
            changes[key] = delta
    return changes


def _format_change_map(changes: dict[tuple[int, int], int]) -> str:
    """レベル変化辞書を照合エラー用の短い文字列にする。"""
    if not changes:
        return "none"
    return ", ".join(
        f"hero {_hero_label(hero_id)} skill {_skill_label(skill_id)} {delta:+d}"
        for (hero_id, skill_id), delta in sorted(changes.items())
    )


def skill_up_payload(hero_id: int, tier: int) -> dict[str, Any]:
    """1 スキルを 1 レベル上げる `heroUpgradeSkill` の単一コール。"""
    return {
        "calls": [
            {
                "name": ApiAction.HERO_UPGRADE_SKILL,
                "args": {"heroId": hero_id, "skill": tier},
                "context": {"actionTs": 0},
                "ident": "body",
            }
        ]
    }


def _single_call_result(res: Any) -> tuple[bool, str | None]:
    """単一コール応答を (成功したか, エラー名) に正規化する。"""
    if res.status == ResponseStatus.SUCCESS:
        return True, None
    name = res.error_name
    if name is None:
        name = res.status.value if hasattr(res.status, "value") else str(res.status)
    return False, str(name)


def _confirm(text: str, confirm: bool) -> bool:
    """y/N で本実行を確認する。入力が読めない環境では実行しない。"""
    if confirm:
        return True
    try:
        answer = input(f"   {Emojis.WARNING}{text}? [y/N] ")
    except (EOFError, OSError):
        print(
            f"   {Emojis.ERROR}No interactive input available; re-run with --yes to proceed unattended."
        )
        return False
    return answer.strip().lower() in ("y", "yes")


def _nothing_reason(snapshot: SkillSnapshot, candidates: list[tuple[HeroSkillState, SkillLevel]]) -> str:
    if not candidates:
        return "no unmaxed skill"
    if snapshot.points <= 0:
        return "no skill points"
    return "nothing to upgrade within limit"


def run_skill_up(
    client: HWClient,
    account_alias: str | None = None,
    dry_run: bool = False,
    confirm: bool = False,
    limit: int | None = None,
) -> SkillRunResult:
    """残りスキルポイントを未 MAX スキルへ自動配分する。

    書き込みは `heroUpgradeSkill` のみ（スキルポイント購入 API は呼ばない）。
    1 レベル = 1 コールを順次送り、エラー・認証切れ・transport 失敗は即停止する。
    `max_retries=0` で送り、タイムアウト時に同じスキルアップを重複実行しない。
    実行後は `userGetInfo` + `heroGetAll` を読み直し、通常スキルの実測変化を
    RPC 成功回数と照合して実測値を報告する。
    """
    account = account_alias or "<account>"
    result = SkillRunResult()
    try:
        snapshot = fetch_snapshot(client)
    except SkillReadError as exc:
        result.error = str(exc)
        print(f"{Emojis.ERROR}[{account}] skill up: state read failed: {exc}")
        return result

    result.points_before = snapshot.points
    result.gold_before = snapshot.gold
    initial_deficit = total_deficit(snapshot, include_locked=True)
    result.deficit_before = initial_deficit
    candidates = unmaxed_skills(snapshot)
    actions = plan_up(snapshot, limit)
    planned = sum(action.levels for action in actions)
    planned_heroes = len({action.hero_id for action in actions})
    gold_text = f"{snapshot.gold:,}" if snapshot.gold is not None else "?"
    print(
        f"\n{Emojis.START}[{account}] Hero skill up "
        f"(skill points {format_skill_points(snapshot.points)}, gold {gold_text})"
    )

    if not actions:
        print(f"  {Emojis.INFO}Nothing to run: {_nothing_reason(snapshot, candidates)}")
        result.points_after = snapshot.points
        result.gold_after = snapshot.gold
        result.gold_spent = 0 if snapshot.gold is not None else None
        result.deficit_after = initial_deficit
        return result

    print(
        f"  plan: {planned} level(s) on {len(actions)} skill(s) / {planned_heroes} hero(es) "
        f"(spend {planned} of {snapshot.points} point(s))"
    )
    hero_width = max(
        [4, *(display_width(_hero_label(action.hero_id)) for action in actions)]
    )
    skill_width = max(
        [5, *(display_width(_skill_label(action.skill_id)) for action in actions)]
    )
    for action in actions:
        print(
            f"    hero {pad(_hero_label(action.hero_id), hero_width)} "
            f"skill {pad(_skill_label(action.skill_id), skill_width)} "
            f"(tier {action.tier}) {action.from_level} -> {action.to_level} "
            f"(+{action.levels})"
        )
    if dry_run:
        result.upgrades = planned
        result.targets = len(actions)
        result.heroes = planned_heroes
        result.points_after = max(0, snapshot.points - planned)
        result.deficit_after = initial_deficit - planned
        result.summary = ", ".join(
            f"{_hero_label(action.hero_id)}:{_skill_label(action.skill_id)} +{action.levels}"
            for action in actions
        )
        print(f"  {Emojis.INFO}dry-run: nothing executed.")
        return result

    if not _confirm(
        f"Spend {planned} skill point(s) to upgrade {len(actions)} skill(s)",
        confirm,
    ):
        print(f"  {Emojis.INFO}Cancelled by user.")
        result.error = "skipped by user"
        result.points_after = snapshot.points
        result.gold_after = snapshot.gold
        result.gold_spent = 0 if snapshot.gold is not None else None
        result.deficit_after = initial_deficit
        return result

    confirmed_changes: dict[tuple[int, int], int] = {}
    auth_error: HWAuthError | None = None
    stopped_early = False
    for index, action in enumerate(actions, start=1):
        applied_here = 0
        failed_now = False
        for _ in range(action.levels):
            try:
                res = client.call(
                    skill_up_payload(action.hero_id, action.tier), max_retries=0
                )
            except HWAuthError as exc:
                auth_error = exc
                result.failed += 1
                detail = (
                    f"hero {_hero_label(action.hero_id)} skill {_skill_label(action.skill_id)} "
                    f"(tier {action.tier}) partial: {applied_here}/{action.levels} (auth error)"
                )
                result.details.append(detail)
                result.error = detail
                print(
                    f"  {Emojis.ERROR}[{index}/{len(actions)}] hero {_hero_label(action.hero_id)} "
                    f"skill {_skill_label(action.skill_id)} (tier {action.tier}): "
                    f"partial: {applied_here}/{action.levels} level(s) applied; auth error; stopping."
                )
                failed_now = True
                break
            client.sleep()
            ok, error_name = _single_call_result(res)
            if ok:
                applied_here += 1
                key = (action.hero_id, action.skill_id)
                confirmed_changes[key] = confirmed_changes.get(key, 0) + 1
                continue
            error_name = error_name or "unknown"
            if error_name in AUTH_ERROR_NAMES:
                auth_error = HWAuthError(Messages.AUTH_ERROR)
                result.failed += 1
                detail = (
                    f"hero {_hero_label(action.hero_id)} skill {_skill_label(action.skill_id)} "
                    f"(tier {action.tier}) partial: {applied_here}/{action.levels} (auth error)"
                )
                result.details.append(detail)
                result.error = f"hero {_hero_label(action.hero_id)} skill {_skill_label(action.skill_id)}: {error_name}"
                print(
                    f"  {Emojis.ERROR}[{index}/{len(actions)}] hero {_hero_label(action.hero_id)} "
                    f"skill {_skill_label(action.skill_id)} (tier {action.tier}): "
                    f"partial: {applied_here}/{action.levels} level(s) applied; auth error; stopping."
                )
                failed_now = True
                break
            result.failed += 1
            detail = (
                f"hero {_hero_label(action.hero_id)} skill {_skill_label(action.skill_id)} (tier {action.tier}) "
                f"partial: {applied_here}/{action.levels} ({error_name})"
            )
            result.details.append(detail)
            result.error = f"hero {_hero_label(action.hero_id)} skill {_skill_label(action.skill_id)}: {error_name}"
            print(
                f"  {Emojis.ERROR}[{index}/{len(actions)}] hero {_hero_label(action.hero_id)} "
                f"skill {_skill_label(action.skill_id)} (tier {action.tier}): "
                f"{applied_here}/{action.levels} level(s) applied ({error_name}); stopping."
            )
            failed_now = True
            break
        if failed_now:
            stopped_early = True
            break
        print(
            f"  {Emojis.SUCCESS}[{index}/{len(actions)}] hero {_hero_label(action.hero_id)} "
            f"skill {_skill_label(action.skill_id)} (tier {action.tier}): +{action.levels} level(s) "
            f"({action.from_level} -> {action.to_level})"
        )

    result.upgrades = sum(confirmed_changes.values())
    result.targets = len(confirmed_changes)
    result.heroes = len({hero_id for hero_id, _skill_id in confirmed_changes})
    result.summary = ", ".join(
        f"{_hero_label(hero_id)}:{_skill_label(skill_id)} +{delta}"
        for (hero_id, skill_id), delta in sorted(confirmed_changes.items())
    )

    final_snapshot: SkillSnapshot | None = None
    final_auth_error: HWAuthError | None = None
    if auth_error is None:
        try:
            final_snapshot = fetch_snapshot(client)
        except HWAuthError as exc:
            final_auth_error = exc
            logger.warning("skill up: final state read failed: %s", exc)
            print(f"  {Emojis.WARNING}final state read failed: {exc}")
        except SkillReadError as exc:
            logger.warning("skill up: final state read failed: %s", exc)
            print(f"  {Emojis.WARNING}final state read failed: {exc}")
    else:
        logger.warning("skill up: skipping final state read after auth error")
    if final_snapshot is not None:
        result.points_after = final_snapshot.points
        result.gold_after = final_snapshot.gold
        result.deficit_after = total_deficit(final_snapshot, include_locked=True)
        if snapshot.gold is not None and final_snapshot.gold is not None:
            result.gold_spent = max(0, snapshot.gold - final_snapshot.gold)
        measured_changes = _measured_level_changes(snapshot, final_snapshot)
        positive_changes = {
            key: delta for key, delta in measured_changes.items() if delta > 0
        }
        result.upgrades = sum(positive_changes.values())
        result.targets = len(positive_changes)
        result.heroes = len({hero_id for hero_id, _skill_id in positive_changes})
        if measured_changes != confirmed_changes:
            detail = (
                "measured skill changes mismatch: "
                f"measured [{_format_change_map(measured_changes)}], "
                f"confirmed [{_format_change_map(confirmed_changes)}]"
            )
            result.details.append(detail)
            if result.error is None:
                result.error = detail
            print(f"  {Emojis.WARNING}{detail}")
    points_after_text = "?" if result.points_after is None else str(result.points_after)
    gold_spent_text = "?" if result.gold_spent is None else f"{result.gold_spent:,}"
    gold_after_text = "?" if result.gold_after is None else f"{result.gold_after:,}"
    print(
        f"  {Emojis.FINISH}[{account}] skill up done: {result.upgrades} level(s) on "
        f"{result.targets} skill(s) / {result.heroes} hero(es), skill points "
        f"{snapshot.points} -> {points_after_text}, gold spent {gold_spent_text} "
        f"(balance {gold_after_text})"
    )
    if result.error:
        if stopped_early:
            print(f"  {Emojis.WARNING}Stopped early: {result.error}. Re-run `skill status` to see the rest.")
        else:
            print(f"  {Emojis.WARNING}Verification failed: {result.error}")
    if auth_error is not None:
        raise auth_error
    if final_auth_error is not None:
        raise final_auth_error
    return result
