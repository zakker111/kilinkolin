"""Calibration helpers for attendance estimates.

Only a source that publishes realized attendance can produce a backtest error. The
Tampere city calendar publishes ``maxParticipants``, which is a capacity cap, not an
observed crowd; it is reported separately as coverage and never treated as ground truth.

The fit here is deliberately one parameter: a single fill factor for Liiga hockey. More
parameters on a twenty-game sample would look precise without being reliable.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict


def absolute_percentage_error(actual, predicted):
    if not isinstance(actual, (int, float)) or actual <= 0:
        return None
    return abs(predicted - actual) / actual


def fit_single_factor(samples, predict, prior, low=0.15, high=1.0, step=0.005):
    """Find the fill factor with the lowest mean absolute percentage error.

    ``samples`` are dicts with an ``actual`` value. ``predict(sample, factor)`` returns
    the model's mid estimate for that sample at the candidate factor. Ties go to the
    factor closer to the prior, so an unchanged model is preferred when the data cannot
    distinguish two candidates.
    """
    best = None
    factor = low
    while factor <= high + 1e-9:
        errors = [absolute_percentage_error(s["actual"], predict(s, factor)) for s in samples]
        errors = [e for e in errors if e is not None]
        if errors:
            score = sum(errors) / len(errors)
            candidate = (round(factor, 3), score)
            if best is None or score < best[1] - 1e-12 or (
                abs(score - best[1]) <= 1e-12
                and abs(candidate[0] - prior) < abs(best[0] - prior)
            ):
                best = candidate
        factor += step
    return best


def opponent_draw(games, shrink=4.0, min_appearances=8, low=0.8, high=1.3):
    """How much an away team lifts a crowd above its arena's usual attendance.

    ``games`` are completed games anywhere in the league with ``rink``, ``away`` and
    positive ``spectators``. Each away team's crowds are expressed as ratios to the
    mean attendance of the arena that hosted them, averaged geometrically, then
    shrunk toward 1.0 (no effect) by ``shrink`` pseudo-games: a team seen a handful of
    times cannot swing the estimate. Teams with fewer than ``min_appearances`` away
    games keep no factor (the caller treats a missing team as 1.0), and the result is
    clamped to ``low``–``high`` so one odd arena cannot dominate.

    This is a real published-attendance signal — the same game list the Liiga
    calibration already reads — not a hand-written team ranking.
    """
    by_rink = defaultdict(list)
    for g in games or []:
        rink, away, spectators = g.get("rink"), g.get("away"), g.get("spectators")
        if not rink or not away or not isinstance(spectators, (int, float)) or spectators <= 0:
            continue
        by_rink[rink].append(spectators)
    if not by_rink:
        return None
    means = {rink: sum(vals) / len(vals) for rink, vals in by_rink.items()}
    logs, used = defaultdict(list), 0
    for g in games or []:
        rink, away, spectators = g.get("rink"), g.get("away"), g.get("spectators")
        if not rink or not away or not isinstance(spectators, (int, float)) or spectators <= 0:
            continue
        if means.get(rink, 0) <= 0:
            continue
        logs[away].append(math.log(spectators / means[rink]))
        used += 1
    factors, appearances = {}, {}
    for team, vals in logs.items():
        appearances[team] = len(vals)
        if len(vals) < min_appearances:
            continue
        factor = math.exp(sum(vals) / (len(vals) + shrink))
        factors[team] = round(min(high, max(low, factor)), 3)
    return {"factors": factors, "appearances": appearances, "games": used,
            "shrink": shrink, "min_appearances": min_appearances}


def derby_factor(games, shrink=2.0, min_derbies=12, low=1.0, high=2.0):
    """How much a Tampere derby draws above the same team's other home games.

    ``games`` are Tampere home games at the current arena, each with ``season``,
    ``home``, ``away``, positive ``spectators`` and a ``derby`` flag (both teams are
    Tampere's). Each derby is expressed against its home team's non-derby home mean in
    the same season, so a season's overall level and arena size cancel; the ratios are
    averaged geometrically, shrunk toward 1.0 (no derby effect) by ``shrink``
    pseudo-games, and clamped. This is measured on complete earlier seasons, never on
    the two derbies the current build happens to contain.
    """
    non_derby = defaultdict(lambda: defaultdict(list))
    derbies = []
    for g in games or []:
        spectators = g.get("spectators")
        if not g.get("home") or not isinstance(spectators, (int, float)) or spectators <= 0:
            continue
        if g.get("derby"):
            derbies.append(g)
        else:
            non_derby[g.get("season")][g["home"]].append(spectators)
    ratios, seasons = [], set()
    for g in derbies:
        base = non_derby.get(g.get("season"), {}).get(g["home"]) or []
        if len(base) < 5:
            continue  # too few ordinary home games to know that season's level
        ratios.append(math.log(g["spectators"] / (sum(base) / len(base))))
        seasons.add(g.get("season"))
    if len(ratios) < min_derbies:
        return None
    factor = math.exp(sum(ratios) / (len(ratios) + shrink))
    if factor <= 1.0:
        return None  # no measured derby uplift: keep the plain estimate rather than claim one
    return {"factor": round(min(high, max(low, factor)), 3),
            "sample": len(ratios), "seasons": sorted(s for s in seasons if s is not None),
            "shrink": shrink, "min_derbies": min_derbies}


def summarise(actuals, predictions):
    """Aggregate backtest errors and bias for one set of observations."""
    errors, signed = [], []
    for actual, predicted in zip(actuals, predictions):
        err = absolute_percentage_error(actual, predicted)
        if err is None:
            continue
        errors.append(err)
        signed.append((predicted - actual) / actual)
    if not errors:
        return None
    return {
        "sample": len(errors),
        "mape": round(sum(errors) / len(errors), 3),
        "median_ape": round(statistics.median(errors), 3),
        "bias": round(sum(signed) / len(signed), 3),
        "within_20pct": round(sum(e <= 0.20 for e in errors) / len(errors), 3),
    }


def leave_one_out(samples, predict, prior):
    """Fit on all but one observation, predict the held-out game, then aggregate.

    This is an honest in-sample-free error for a one-parameter model. It is still only
    as representative as the games in the sample, which is why the sample size and date
    range are published with the error.
    """
    if len(samples) < 3:
        return None
    actuals, predictions = [], []
    for i, held_out in enumerate(samples):
        train = samples[:i] + samples[i + 1:]
        fit = fit_single_factor(train, predict, prior)
        if not fit:
            continue
        actuals.append(held_out["actual"])
        predictions.append(predict(held_out, fit[0]))
    return summarise(actuals, predictions)
