"""CLI handlers for the battle log corpus.

Covers ``battle import`` / ``stats`` / ``simulate`` / ``config-getters`` /
``import-hwa`` / ``watch`` / ``prune``.
"""
from __future__ import annotations

import json
import math
import random
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table
from sqlalchemy.exc import SQLAlchemyError

from hw_genie.battle.engine import (
    BattleEngine,
    BattleEstimate,
    BridgeError,
    OracleStartupError,
    PersistentPlaywrightBattleEngine,
    SIMULATE_CONFIG_GETTERS,
    config_getter_for,
    normalize_battle_type,
)
from hw_genie.core.battle_log import (
    BattleLogError,
    ImportStats,
    MatchupStat,
    ParsedBattle,
    PruneStats,
    SimulationComparison,
    build_battle_payload,
    compare_result,
    delete_stale_sim_seeds,
    import_battles,
    parse_battle_replays,
    prune_battles,
    query_matchups,
    record_comparison,
    upsert_simulation,
)
from hw_genie.core.client import (
    BATTLE_GET_MAX_LIMIT,
    Emojis,
    HWAuthError,
    HWClient,
    HWResponse,
    ResponseStatus,
)
from hw_genie.core.hwa_log import HwaImportStats, import_hwa_file

_console = Console()


def _format_dt(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.strftime("%Y-%m-%d %H:%M")


def _payload(res: HWResponse) -> dict[str, Any]:
    if not res.is_success:
        status = (
            res.status.value
            if isinstance(res.status, ResponseStatus)
            else str(res.status)
        )
        raise BattleLogError(
            f"battleGetByType failed ({res.error_name or status}): {res.detail}"
        )
    return res.detail if isinstance(res.detail, dict) else {}


def _validate_timeout(timeout: float) -> float:
    if not math.isfinite(timeout) or timeout < 1:
        raise BattleLogError("--timeout must be a finite number >= 1 second")
    return timeout


def _print_skips(errors: list[str], limit: int = 10) -> None:
    """Print the first ``limit`` skip reasons and state how many were hidden."""
    for error in errors[:limit]:
        print(f"  {Emojis.WARNING}skip {error}")
    if len(errors) > limit:
        remaining = len(errors) - limit
        print(
            f"  {Emojis.INFO}... and {remaining} more "
            "(use --json for the full list)"
        )


def _sync_replica_once() -> bool:
    """Sync the local Turso replica once (push then pull), warning on stderr when it fails.

    The lazy import of ``main`` avoids a module cycle. Quiet mode keeps stdout
    JSON-clean for ``--json`` callers; ``_sync_replica`` reports masked failure
    detail and recovery guidance to stderr and retains the masked failure
    message per thread. This helper consumes that failure to avoid duplicate
    output. When ``_sync_replica`` returns ``False`` without a recorded failure
    message, this helper prints a generic warning on stderr; when a failure
    message was recorded, it was already reported by ``_sync_replica`` itself.
    """
    try:
        from hw_genie.main import _sync_replica, consume_sync_replica_failure
    except Exception as exc:  # pragma: no cover - main is normally loaded
        print(
            f"{Emojis.WARNING}replica sync unavailable ({exc}); run `hw-genie sync`.",
            file=sys.stderr,
        )
        return False
    consume_sync_replica_failure()
    if _sync_replica(quiet=True):
        return True
    failure = consume_sync_replica_failure()
    if failure is not None:
        # _sync_replica already printed the masked detail and recovery guidance.
        return False
    print(
        f"{Emojis.WARNING}replica sync failed; the local snapshot may be stale "
        "until the next successful `hw-genie sync`",
        file=sys.stderr,
    )
    return False


@contextmanager
def _suppress_remote_sync(enabled: bool) -> Iterator[None]:
    """Suppress automatic replica sync on this thread and sync once at the end."""
    if not enabled:
        yield
        return
    from hw_genie.core.database import _suspend_on_connect_sync

    # _suspend_on_connect_sync uses a thread-local depth count (no env change,
    # no lock). Run the terminal explicit sync on this thread while the
    # suppression is still active; sync_engine_once nests the same thread-local
    # suppression so its connection does not auto-sync a second time.
    with _suspend_on_connect_sync():
        try:
            yield
        finally:
            _sync_replica_once()


def validate_battle_limit(limit: int) -> int:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= BATTLE_GET_MAX_LIMIT
    ):
        raise BattleLogError(
            "battleGetByType --limit must be between "
            f"1 and {BATTLE_GET_MAX_LIMIT} (got {limit!r})."
        )
    return limit


def run_battle_import(
    client: HWClient,
    account_alias: str,
    *,
    battle_type: str = "arena",
    limit: int = 20,
    offset: int = 0,
    dry_run: bool = False,
    as_json: bool = False,
    no_sync: bool = False,
) -> ImportStats:
    """Fetch replays from the API and store them in the corpus."""
    limit = validate_battle_limit(limit)
    res = client.battle_get_by_type(battle_type, limit=limit, offset=offset)
    parse_errors: list[str] = []
    pairs = parse_battle_replays(
        _payload(res), battle_type=battle_type, on_error=parse_errors.append
    )
    parsed = [battle for _, battle in pairs]
    with _suppress_remote_sync(no_sync and not dry_run):
        stats = import_battles(account_alias, parsed, dry_run=dry_run)
    if parse_errors:
        stats.merge(ImportStats(skipped=len(parse_errors), errors=list(parse_errors)))

    if as_json:
        print(
            json.dumps(
                {
                    "account": account_alias,
                    "battle_type": battle_type,
                    "limit": limit,
                    "offset": offset,
                    "dry_run": dry_run,
                    "total": stats.total,
                    "inserted": stats.inserted,
                    "duplicates": stats.duplicates,
                    "upgraded": stats.upgraded,
                    "team_configs_inserted": stats.team_configs_inserted,
                    "skipped": stats.skipped,
                    "errors": stats.errors,
                },
                ensure_ascii=False,
            )
        )
        return stats

    prefix = "[dry-run] would import" if dry_run else "imported"
    label = Emojis.INFO if dry_run else Emojis.SUCCESS
    print(
        f"{label}{prefix}: {stats.inserted} battle(s) "
        f"(fetched {stats.total}, duplicates {stats.duplicates}, "
        f"upgraded {stats.upgraded}, "
        f"new team configs {stats.team_configs_inserted}, skipped {stats.skipped})"
    )
    if stats.total == 0:
        print(
            f"{Emojis.WARNING}No replays returned. "
            "Check --type / --limit / --offset."
        )
    _print_skips(stats.errors)
    return stats


def _render_stats(
    rows: list[MatchupStat], *, by: str, battle_type: str | None
) -> None:
    title = f"{battle_type or 'All'} matchup stats (grouped by {by})"
    table = Table(title=title, box=box.SIMPLE_HEAVY)
    table.add_column("Type", style="cyan", no_wrap=True)
    if by == "defender":
        table.add_column("Defender", style="magenta", no_wrap=True)
    table.add_column("Attacker lineup", style="green")
    table.add_column("Defender lineup", style="yellow")
    table.add_column("N", justify="right")
    table.add_column("W", justify="right")
    table.add_column("Rate", justify="right")
    table.add_column("Last seen", no_wrap=True)

    for row in rows:
        rate = f"{row.win_rate * 100:.0f}%"
        rate_style = "green" if row.win_rate >= 0.999 else "yellow" if row.win_rate >= 0.8 else "red"
        cells = [row.battle_type]
        if by == "defender":
            cells.append(row.defender_player_id or "-")
        cells.extend(
            [
                row.attacker_heroes or "-",
                row.defender_heroes or "-",
                str(row.battles),
                str(row.wins),
                f"[{rate_style}]{rate}[/{rate_style}]",
                _format_dt(row.last_seen),
            ]
        )
        table.add_row(*cells)
    _console.print(table)


def run_battle_stats(
    *,
    account_alias: str | None = None,
    battle_type: str | None = None,
    defender_id: str | None = None,
    game_version: str | None = None,
    by: str = "defender",
    min_samples: int = 1,
    limit: int = 25,
    as_json: bool = False,
) -> list[MatchupStat]:
    """Print win rates aggregated by defender or by lineup matchup.

    ``account_alias`` filters by involvement (the player was attacker or
    defender), not by who imported the replay.
    """
    rows = query_matchups(
        account_alias=account_alias,
        battle_type=battle_type,
        defender_id=defender_id,
        game_version=game_version,
        by=by,
        min_samples=min_samples,
        limit=limit,
    )
    if as_json:
        print(
            json.dumps(
                [
                    {
                        "battle_type": row.battle_type,
                        "defender_player_id": row.defender_player_id,
                        "matchup_key": row.matchup_key,
                        "attacker_heroes": row.attacker_heroes,
                        "defender_heroes": row.defender_heroes,
                        "battles": row.battles,
                        "wins": row.wins,
                        "win_rate": round(row.win_rate, 4),
                        "last_seen": row.last_seen.isoformat() if row.last_seen else None,
                    }
                    for row in rows
                ],
                ensure_ascii=False,
            )
        )
        return rows

    if not rows:
        print(
            f"{Emojis.WARNING}No matching battles in the corpus. "
            "Run `battle import` or relax the filters."
        )
        return rows
    _render_stats(rows, by=by, battle_type=battle_type)
    return rows


def _result_label(win: bool | None, stars: int | None) -> str:
    if win is None:
        return "-"
    label = "W" if win else "L"
    return f"{label} {stars}★" if stars is not None else label


def run_battle_config_getters(
    client: HWClient,
    *,
    as_json: bool = False,
    headless: bool = True,
    timeout: float = 30.0,
) -> dict:
    """List ``BattleConfigStorage`` getters from the game page.

    Use ``headless=False`` when a WAF challenge blocks the headless browser.
    """
    _validate_timeout(timeout)
    with PersistentPlaywrightBattleEngine(
        headers=client.get_headers(),
        headless=headless,
        timeout=timeout,
    ) as engine:
        data = engine.list_config_getters()

    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return data

    static_keys = data.get("staticKeys") or []
    properties = data.get("properties") or []
    print(f"{Emojis.INFO}staticKeys ({len(static_keys)}):")
    for key in static_keys:
        print(f"  {key}")
    print(f"{Emojis.INFO}properties ({len(properties)}):")
    for prop in properties:
        print(f"  {prop}")
    return data


def _resolve_config_getter(battle_type: str, config_getter: str | None) -> str:
    """Validate ``--config-getter`` and return the getter actually used."""
    if config_getter is not None and config_getter not in SIMULATE_CONFIG_GETTERS:
        raise BattleLogError(
            "--config-getter must be one of "
            f"{', '.join(SIMULATE_CONFIG_GETTERS)} (got {config_getter!r})."
        )
    try:
        expected = config_getter_for(battle_type)
    except ValueError as exc:
        raise BattleLogError(str(exc)) from exc
    if expected not in SIMULATE_CONFIG_GETTERS:
        raise BattleLogError(
            f"--type {battle_type} maps to unsupported config getter {expected}; "
            f"supported getters: {', '.join(SIMULATE_CONFIG_GETTERS)}."
        )
    if config_getter is None:
        return expected
    titan = expected == "get_titanClanPvp"
    if titan and config_getter != "get_titanClanPvp":
        raise BattleLogError(
            f"--type {battle_type} requires get_titanClanPvp "
            f"(got {config_getter!r})."
        )
    if not titan and config_getter == "get_titanClanPvp":
        raise BattleLogError(
            f"--type {battle_type} cannot use get_titanClanPvp; omit "
            "--config-getter to use the automatic mapping."
        )
    return config_getter


def _seed_values(base_seed: int, seeds: int) -> list[int]:
    """Observed seed first, then deterministic extra seeds for the sweep."""
    if seeds <= 1:
        return [base_seed]
    rng = random.Random(base_seed)
    return [base_seed] + [rng.getrandbits(32) for _ in range(seeds - 1)]


def _simulate_payloads(
    engine: BattleEngine, payload: dict[str, Any], seed_values: list[int]
) -> list[tuple[int, BattleEstimate, float]]:
    estimates: list[tuple[int, BattleEstimate, float]] = []
    for seed_value in seed_values:
        sim_payload = dict(payload)
        sim_payload["seed"] = seed_value
        started = perf_counter()
        estimate = engine.calc(sim_payload)
        estimates.append((seed_value, estimate, perf_counter() - started))
    return estimates


def _persist_simulation(
    account_alias: str,
    parsed: ParsedBattle,
    base_seed: int,
    estimates: list[tuple[int, BattleEstimate, float]],
    engine_name: str,
) -> SimulationComparison:
    # Ensure the observed row exists so the comparison has an FK target
    # (duplicates are skipped by import_battles, and an HWA partial row may be
    # upgraded in place instead).
    stats = import_battles(account_alias, [parsed])
    if stats.inserted + stats.duplicates + stats.upgraded < 1:
        detail = "; ".join(stats.errors) or "unknown import error"
        raise BattleLogError(
            f"battle {parsed.source_record_id}: replay could not "
            f"be stored in the corpus ({detail})"
        )
    _, observed, observed_elapsed = estimates[0]
    upsert_simulation(
        account_alias,
        replace(
            parsed,
            seed=base_seed,
            win=observed.win,
            stars=observed.stars,
        ),
        engine=engine_name,
    )
    # Extra seeds are stored as separate sim rows (excluded from stats and
    # planning) so the sweep is auditable.
    for seed_value, estimate, _ in estimates[1:]:
        upsert_simulation(
            account_alias,
            replace(
                parsed,
                source_record_id=f"{parsed.source_record_id}#seed={seed_value}",
                seed=seed_value,
                win=estimate.win,
                stars=estimate.stars,
            ),
            engine=engine_name,
        )
    keep_ids = {
        f"{parsed.source_record_id}#seed={seed_value}"
        for seed_value, _, _ in estimates[1:]
    }
    delete_stale_sim_seeds(parsed.source_record_id, keep_ids)
    comparison = record_comparison(parsed.source_record_id)
    if comparison is None:
        raise BattleLogError(
            f"battle {parsed.source_record_id}: comparison could "
            "not be recorded (imported or sim row is missing)"
        )
    return replace(comparison, elapsed_seconds=observed_elapsed)


def _simulate_pair(
    engine: BattleEngine,
    raw: dict[str, Any],
    parsed: ParsedBattle,
    *,
    account_alias: str,
    battle_type: str,
    seeds: int,
    dry_run: bool,
    engine_name: str,
) -> tuple[SimulationComparison, list[int]]:
    payload = build_battle_payload(raw, battle_type)
    payload_type = normalize_battle_type(payload.get("type") or battle_type)
    if payload_type != normalize_battle_type(battle_type):
        raise BattleLogError(
            f"type_mismatch: replay type {payload_type!r} does not match "
            f"--type {battle_type!r}"
        )
    if parsed.seed is None:
        # Never fabricate seed=0: it would record a made-up parity result.
        raise BattleLogError("seed_missing: replay has no seed")
    base_seed = int(parsed.seed)
    seed_values = _seed_values(base_seed, seeds)
    estimates = _simulate_payloads(engine, payload, seed_values)
    if dry_run:
        _, observed, observed_elapsed = estimates[0]
        comparison = compare_result(
            parsed,
            observed.win,
            observed.stars,
            elapsed_seconds=observed_elapsed,
        )
    else:
        comparison = _persist_simulation(
            account_alias, parsed, base_seed, estimates, engine_name
        )
    sweep_total = len(estimates)
    sweep_wins = sum(1 for _, estimate, _ in estimates if estimate.win)
    return (
        replace(
            comparison,
            sweep_seeds=sweep_total,
            sweep_wins=sweep_wins,
            sweep_win_rate=sweep_wins / sweep_total if sweep_total else 0.0,
        ),
        seed_values,
    )


def _run_simulations(
    engine: BattleEngine,
    engine_name: str,
    pairs: list[tuple[dict[str, Any], ParsedBattle]],
    *,
    account_alias: str,
    battle_type: str,
    seeds: int,
    dry_run: bool,
) -> tuple[list[SimulationComparison], list[tuple[str, str]], list[int]]:
    comparisons: list[SimulationComparison] = []
    failures: list[tuple[str, str]] = []
    seeds_used: list[int] = []
    for raw, parsed in pairs:
        try:
            comparison, seed_values = _simulate_pair(
                engine,
                raw,
                parsed,
                account_alias=account_alias,
                battle_type=battle_type,
                seeds=seeds,
                dry_run=dry_run,
                engine_name=engine_name,
            )
        except OracleStartupError:
            # The page could not start: every remaining battle would fail the
            # same way, so abort instead of relaunching Chromium N times.
            raise
        except (BridgeError, BattleLogError, SQLAlchemyError) as exc:
            # Expected per-battle failures; the rest of the batch still runs.
            failures.append((parsed.source_record_id, str(exc)))
            continue
        comparisons.append(comparison)
        seeds_used.extend(seed_values)
    return comparisons, failures, seeds_used


def _report_parity(
    comparisons: list[SimulationComparison],
    failures: list[tuple[str, str]],
    *,
    account_alias: str,
    battle_type: str,
    dry_run: bool,
    as_json: bool,
    engine_name: str | None,
    config_getter: str,
    seeds: int,
    seeds_used: list[int],
) -> None:
    matched = sum(1 for comparison in comparisons if comparison.matched)
    # Without ``--battle-id``, every fetched replay ends up either in
    # ``comparisons`` or ``failures`` (parse errors use the ``-`` placeholder
    # id), so the totals always add up. With ``--battle-id`` only the requested
    # replay is compared, so unparseable *other* replays are not reported here.
    processed = len(comparisons) + len(failures)
    sweep_total = sum(comparison.sweep_seeds for comparison in comparisons)
    sweep_wins = sum(comparison.sweep_wins for comparison in comparisons)
    if as_json:
        print(
            json.dumps(
                {
                    "account": account_alias,
                    "battle_type": battle_type,
                    "dry_run": dry_run,
                    "engine": engine_name,
                    "config_getter": config_getter,
                    "processed": processed,
                    "succeeded": len(comparisons),
                    "matched": matched,
                    "failed": len(failures),
                    "seeds": seeds_used,
                    "sweep_seeds": sweep_total,
                    "sweep_wins": sweep_wins,
                    "results": [asdict(comparison) for comparison in comparisons],
                    "failures": [
                        {"battle_id": failed_id, "error": error}
                        for failed_id, error in failures
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not comparisons:
        if failures:
            all_parse = all(failed_id == "-" for failed_id, _ in failures)
            message = (
                "No parseable replays returned."
                if all_parse
                else "No replays could be simulated."
            )
            print(f"{Emojis.ERROR}{message}")
        else:
            print(
                f"{Emojis.WARNING}No replays returned. "
                "Check --type / --limit / --offset."
            )
        for failed_id, error in failures:
            print(f"  {Emojis.ERROR}failed {failed_id}: {error}")
        return

    table = Table(
        title=(
            f"Oracle parity ({battle_type}, "
            f"{'dry-run' if dry_run else 'recorded'})"
        ),
        box=box.SIMPLE_HEAVY,
    )
    table.add_column("Battle", style="cyan", no_wrap=True)
    table.add_column("Actual", justify="center")
    table.add_column("Simulated", justify="center")
    table.add_column("Match", justify="center")
    table.add_column("Mismatch", style="yellow")
    table.add_column("ms", justify="right")
    if seeds > 1:
        table.add_column("Sweep", justify="center")
    for comparison in comparisons:
        row = [
            comparison.battle_id,
            _result_label(comparison.actual_win, comparison.actual_stars),
            _result_label(comparison.simulated_win, comparison.simulated_stars),
            "yes" if comparison.matched else "no",
            comparison.mismatch_type,
            f"{comparison.elapsed_seconds * 1000:.0f}",
        ]
        if seeds > 1:
            row.append(
                f"{comparison.sweep_wins}/{comparison.sweep_seeds} "
                f"({comparison.sweep_win_rate * 100:.0f}%)"
            )
        table.add_row(*row)
    _console.print(table)
    rate = (matched / len(comparisons) * 100) if comparisons else 0.0
    match_label = Emojis.SUCCESS if comparisons and matched == len(comparisons) else Emojis.WARNING
    print(
        f"{match_label}Matched {matched}/{len(comparisons)} ({rate:.0f}%) "
        f"with {engine_name}"
    )
    if seeds > 1:
        sweep_rate = (sweep_wins / sweep_total * 100) if sweep_total else 0.0
        print(
            f"Sweep: {sweep_wins}/{sweep_total} wins "
            f"({sweep_rate:.0f}%) across {seeds} seed(s) per battle"
        )
    result_label = Emojis.WARNING if failures else Emojis.SUCCESS
    print(
        f"{result_label}Processed {processed} battle(s): {len(comparisons)} "
        f"succeeded, {len(failures)} failed"
    )
    for failed_id, error in failures:
        print(f"  {Emojis.ERROR}failed {failed_id}: {error}")
    if dry_run:
        print(f"{Emojis.INFO}[dry-run] no simulation rows or comparisons were written")


def run_battle_simulate(
    client: HWClient,
    account_alias: str,
    *,
    battle_type: str = "arena",
    limit: int = 20,
    offset: int = 0,
    battle_id: str | None = None,
    dry_run: bool = False,
    as_json: bool = False,
    recycle_every: int = 100,
    config_getter: str | None = None,
    seeds: int = 1,
    headless: bool = True,
    timeout: float = 30.0,
    oracle: BattleEngine | None = None,
    allow_partial: bool = False,
    no_sync: bool = False,
) -> list[SimulationComparison]:
    """Re-simulate fetched replays with the headless oracle and record parity.

    The raw replay is used as the oracle input (including ``effects`` and
    ``seed``). Recorded runs write a ``source='sim'`` row plus a
    ``battle_comparisons`` row; historical stats/planning ignore sim rows.

    ``seeds > 1`` re-simulates the same battle with the observed seed plus
    additional deterministic seeds; the observed seed is compared with the
    replay, and ``sweep_*`` fields report the statistical win rate.

    ``allow_partial`` keeps going when some battles fail (the default raises
    after reporting). ``no_sync`` suppresses the per-connection Turso sync and
    syncs once at the end.
    """
    if seeds < 1:
        raise BattleLogError("--seeds must be >= 1")
    limit = validate_battle_limit(limit)
    _validate_timeout(timeout)
    effective_getter = _resolve_config_getter(battle_type, config_getter)

    res = client.battle_get_by_type(battle_type, limit=limit, offset=offset)
    parse_errors: list[str] = []
    pairs = parse_battle_replays(
        _payload(res), battle_type, on_error=parse_errors.append
    )
    if battle_id is not None:
        pairs = [
            (raw, parsed)
            for raw, parsed in pairs
            if parsed.source_record_id == str(battle_id)
        ]
        if not pairs:
            # The requested replay may have been fetched but unparseable; in
            # that case ``parse_battle_replays`` reported "<id>: <reason>".
            # Surface that reason instead of the misleading "not found".
            target = str(battle_id)
            reason = next(
                (
                    error.split(":", 1)[1].strip() or error
                    for error in parse_errors
                    if error.startswith(f"{target}:")
                ),
                None,
            )
            if reason is not None:
                raise BattleLogError(
                    f"battle {battle_id!r} could not be parsed: {reason}"
                )
            raise BattleLogError(
                f"battle {battle_id!r} was not found in the fetched replays."
            )
    failures: list[tuple[str, str]] = (
        # With --battle-id, an unparseable *other* replay must not fail the
        # run; the requested id is validated by the parse/not-found checks
        # above.
        [] if battle_id is not None else [("-", error) for error in parse_errors]
    )

    if not as_json:
        print(f"{Emojis.INFO}Config getter: {effective_getter}")
    if (
        oracle is None
        and config_getter is None
        and battle_type in ("arena", "grand")
    ):
        print(
            f"{Emojis.WARNING}using get_pvp for {battle_type} (mapped from the "
            "public HWHelper/PvP corrector; live parity is not verified in this "
            "environment).",
            file=sys.stderr,
        )

    comparisons: list[SimulationComparison] = []
    seeds_used: list[int] = []
    engine_name: str | None = None
    if pairs:
        with _suppress_remote_sync(no_sync and not dry_run):
            if oracle is not None:
                engine = oracle
                engine_name = getattr(engine, "engine_name", type(engine).__name__)[:24]
                comparisons, run_failures, seeds_used = _run_simulations(
                    engine,
                    engine_name,
                    pairs,
                    account_alias=account_alias,
                    battle_type=battle_type,
                    seeds=seeds,
                    dry_run=dry_run,
                )
            else:
                with PersistentPlaywrightBattleEngine(
                    headers=client.get_headers(),
                    headless=headless,
                    timeout=timeout,
                    recycle_every=recycle_every,
                    config_getter=effective_getter,
                ) as engine:
                    engine_name = getattr(
                        engine, "engine_name", type(engine).__name__
                    )[:24]
                    comparisons, run_failures, seeds_used = _run_simulations(
                        engine,
                        engine_name,
                        pairs,
                        account_alias=account_alias,
                        battle_type=battle_type,
                        seeds=seeds,
                        dry_run=dry_run,
                    )
            failures.extend(run_failures)

    _report_parity(
        comparisons,
        failures,
        account_alias=account_alias,
        battle_type=battle_type,
        dry_run=dry_run,
        as_json=as_json,
        engine_name=engine_name,
        config_getter=effective_getter,
        seeds=seeds,
        seeds_used=seeds_used,
    )
    if failures and not allow_partial:
        detail = "; ".join(
            f"{failed_id}: {error}" for failed_id, error in failures
        )
        raise BattleLogError(
            f"{len(failures)} simulation(s) failed: {detail} "
            "(use --allow-partial to keep partial results)"
        )
    return comparisons


def run_battle_prune(
    before: datetime, *, dry_run: bool = False, as_json: bool = False
) -> PruneStats:
    """Delete battle rows (and comparisons) older than ``before``."""
    stats = prune_battles(before, dry_run=dry_run)
    if as_json:
        print(
            json.dumps(
                {
                    "before": stats.before.replace(
                        tzinfo=timezone.utc
                    ).isoformat(),
                    "dry_run": dry_run,
                    "matched": stats.matched,
                    "deleted": stats.deleted,
                    "comparisons": stats.comparisons,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return stats

    count = stats.matched if dry_run else stats.deleted
    prefix = "[dry-run] would delete" if dry_run else "deleted"
    label = Emojis.INFO if dry_run else Emojis.SUCCESS
    print(
        f"{label}{prefix}: {count} battle(s) and {stats.comparisons} "
        f"comparison(s) older than {stats.before.date().isoformat()}"
    )
    return stats


def parse_battle_types(value: str, *, flag: str = "--types") -> tuple[str, ...]:
    """Parse a comma-separated ``--types`` value (``ga`` aliases ``grand``).

    ``flag`` names the CLI option in error messages so ``multi --battle-types``
    does not tell the user to fix a flag it never accepted.
    """
    allowed = {"arena", "grand"}
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise BattleLogError(f"{flag} must list at least one of arena,grand")
    # Normalize before validating and deduping so ``grand,ga`` collapses to one
    # type and every alias is resolved by the same table the engine uses.
    normalized = [normalize_battle_type(item) for item in items]
    invalid = [item for item in normalized if item not in allowed]
    if invalid:
        raise BattleLogError(f"unsupported {flag} value(s): {', '.join(invalid)}")
    return tuple(dict.fromkeys(normalized))


def run_battle_import_hwa(
    account_alias: str,
    source: str,
    *,
    types: tuple[str, ...] = ("arena", "grand"),
    since: datetime | None = None,
    offset: int = 0,
    limit: int | None = None,
    batch_size: int = 500,
    dry_run: bool = False,
    as_json: bool = False,
    no_sync: bool = False,
) -> HwaImportStats:
    """Import an HWAssistant ``*.json.gz`` snapshot.

    ``no_sync`` suppresses the per-connection Turso sync during the batch
    inserts and syncs once when the import finishes (ignored with ``dry_run``).
    """
    path = Path(source).expanduser()
    if not path.exists():
        raise BattleLogError(f"HWA source not found: {path}")

    with _suppress_remote_sync(no_sync and not dry_run):
        stats = import_hwa_file(
            account_alias,
            path,
            types=types,
            since=since,
            offset=offset,
            limit=limit,
            batch_size=batch_size,
            dry_run=dry_run,
        )

    if as_json:
        print(
            json.dumps(
                {
                    "source": str(path),
                    "default_account": account_alias,
                    "dry_run": dry_run,
                    "types": list(types),
                    "since": since.isoformat() if since else None,
                    "offset": offset,
                    "limit": limit,
                    "total": stats.total,
                    "inserted": stats.inserted,
                    "duplicates": stats.duplicates,
                    "upgraded": stats.upgraded,
                    "team_configs_inserted": stats.team_configs_inserted,
                    "filtered": stats.filtered,
                    "skipped": stats.skipped,
                    "errors": stats.errors,
                    "by_account": stats.by_account,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return stats

    prefix = "[dry-run] would import" if dry_run else "imported"
    label = Emojis.INFO if dry_run else Emojis.SUCCESS
    print(
        f"{label}{prefix}: {stats.inserted} HWA battle(s) "
        f"(parsed {stats.total} incl. duplicates/skips, "
        f"filtered {stats.filtered}, duplicates {stats.duplicates}, "
        f"upgraded {stats.upgraded}, "
        f"new team configs {stats.team_configs_inserted}, skipped {stats.skipped})"
    )
    for alias, count in sorted(stats.by_account.items()):
        print(f"  {alias}: {count} processed")
    if since is not None:
        print(f"  cutoff: {since.date().isoformat()}")
    _print_skips(stats.errors)
    return stats


def run_battle_watch(
    client: HWClient,
    account_alias: str,
    *,
    types: tuple[str, ...] = ("arena", "grand"),
    interval: int = 300,
    limit: int = 20,
    offset: int = 0,
    once: bool = False,
    keep_days: int | None = 90,
    prune: bool = False,
    as_json: bool = False,
) -> list[dict]:
    """Poll arena/grand replays and import new battles until interrupted.

    ``once`` performs a single pass (cron/tests). With ``as_json`` each pass is
    printed as one JSON object per line. The returned history is capped at the
    most recent 100 passes so a long-running watcher does not grow unbounded.

    ``prune`` is opt-in: only then does each pass delete rows older than
    ``keep_days``. Pruning is account-independent and touches every
    ``battle_records`` row, so polling alone must never delete history
    (``keep_days`` is ignored unless ``prune`` is true). Replays older than the
    cutoff are skipped before import, so a prune cannot make the next pass
    re-insert them as "new".

    Per-type results report ``fetched`` as the number of parseable replays
    (the runner's Fetched column); replays that failed to parse are counted in
    ``skipped`` and listed in ``errors`` alongside import skips.
    """
    limit = validate_battle_limit(limit)
    max_passes = 100
    passes: list[dict] = []
    pass_number = 0
    sleep = getattr(client, "sleep", None)

    while True:
        cutoff = None
        if prune and keep_days is not None and keep_days > 0:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                days=keep_days
            )
        results: dict[str, dict] = {}
        for battle_type in types:
            try:
                res = client.battle_get_by_type(
                    battle_type, limit=limit, offset=offset
                )
                parse_errors: list[str] = []
                pairs = parse_battle_replays(
                    _payload(res),
                    battle_type=battle_type,
                    on_error=parse_errors.append,
                )
                parsed = [battle for _, battle in pairs]
                # ``fetched`` counts parseable replays (the runner's Fetched
                # column); unparseable ones are reported in ``skipped``.
                fetched = len(parsed)
                filtered = 0
                if cutoff is not None:
                    kept = [
                        battle for battle in parsed if battle.occurred_at >= cutoff
                    ]
                    filtered = fetched - len(kept)
                    parsed = kept
                stats = import_battles(account_alias, parsed)
                if parse_errors:
                    stats.merge(
                        ImportStats(
                            skipped=len(parse_errors), errors=list(parse_errors)
                        )
                    )
                results[battle_type] = {
                    "fetched": fetched,
                    "filtered": filtered,
                    "inserted": stats.inserted,
                    "duplicates": stats.duplicates,
                    "upgraded": stats.upgraded,
                    "skipped": stats.skipped,
                    "errors": stats.errors,
                }
            except HWAuthError:
                # Never swallow an expired session: later passes would retry
                # forever, so let the CLI exit 1 instruct the user to re-auth.
                raise
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                results[battle_type] = {"error": str(exc)}

        # One rate-limit pause per pass, not one per battle type.
        if callable(sleep):
            sleep()

        pass_number += 1
        pruned = None
        prune_error = None
        prune_skipped = None
        if cutoff is not None:
            # Pruning is global (it touches every account's battle_records
            # rows), so a pass where no type fetched successfully must not
            # delete history.
            if not any("error" not in result for result in results.values()):
                prune_skipped = "all battle types failed"
            else:
                try:
                    pruned_stats = prune_battles(cutoff)
                except Exception as exc:
                    prune_error = str(exc)
                    print(
                        f"{Emojis.WARNING}battle prune failed ({exc}); continuing.",
                        file=sys.stderr,
                    )
                else:
                    pruned = {
                        "battles": pruned_stats.deleted,
                        "comparisons": pruned_stats.comparisons,
                    }
        payload = {
            "pass": pass_number,
            "account": account_alias,
            "results": results,
            "pruned": pruned,
        }
        if prune_error is not None:
            payload["prune_error"] = prune_error
        if prune_skipped is not None:
            payload["prune_skipped"] = prune_skipped
        passes.append(payload)
        if len(passes) > max_passes:
            del passes[: len(passes) - max_passes]
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            parts = []
            for battle_type, result in results.items():
                if "error" in result:
                    parts.append(f"{battle_type}: error ({result['error']})")
                else:
                    detail = (
                        f"{battle_type}: parsed {result['fetched']}, "
                        f"new {result['inserted']}, dup {result['duplicates']}"
                    )
                    if result.get("filtered"):
                        detail += f", filtered {result['filtered']}"
                    if result.get("skipped"):
                        detail += f", skipped {result['skipped']}"
                    parts.append(detail)
            if pruned is not None:
                parts.append(f"pruned {pruned['battles']} old battle(s)")
            if prune_skipped is not None:
                parts.append(f"prune skipped ({prune_skipped})")
            has_error = any("error" in result for result in results.values())
            label = Emojis.WARNING if has_error else Emojis.STEP
            print(f"{label}[pass {pass_number}] " + " | ".join(parts))

        if once:
            return passes
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            raise
