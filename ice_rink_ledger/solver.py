"""Constraint enumeration for the ice-rink maintenance ledger.

A possible world is one choice of actual prefix length for every pass.
Only passes whose reported length set has more than one value branch; the
cycle limit of five ambiguous passes keeps the product small (<= 9**5).
"""

from __future__ import annotations

from collections import defaultdict
from itertools import product
from typing import Any, Iterable


class LedgerError(Exception):
    """An expected domain/API error. ``status`` is the HTTP status to use."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerError(
            "VALIDATION_ERROR",
            f"{field} must be an integer number of millimetres",
            details={"field": field, "received": value},
        )
    return value


def normalize_lengths(raw: Any, route_length: int) -> list[int]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        lengths = [raw]
    elif isinstance(raw, list) and raw:
        lengths = []
        for item in raw:
            value = as_int(item, "possible_lengths")
            lengths.append(value)
    else:
        raise LedgerError(
            "VALIDATION_ERROR",
            "provide length (integer) or a non-empty possible_lengths list",
            details={"received": raw},
        )

    normalized = sorted(set(lengths))
    if any(k < 0 or k > route_length for k in normalized):
        raise LedgerError(
            "VALIDATION_ERROR",
            "reported prefix length must be between 0 and the route length",
            details={"route_length": route_length, "lengths": normalized},
        )
    return normalized


def _check_readings(
    anchor_seq: int,
    state: dict[str, int],
    readings_by_anchor: dict[int, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    for reading in readings_by_anchor.get(anchor_seq, []):
        cell_id = reading["cell_id"]
        actual = state.get(cell_id)
        expected = reading["value_mm"]
        if actual != expected:
            return {
                "kind": "reading_mismatch",
                "reading_id": reading["id"],
                "cell_id": cell_id,
                "anchor_seq": anchor_seq,
                "expected_mm": expected,
                "actual_mm": actual,
            }
    return None


def evaluate_cycle(
    cells: dict[str, dict[str, Any]],
    passes: list[dict[str, Any]],
    readings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Enumerate all length assignments and return feasible current ranges."""

    if not cells:
        raise LedgerError("VALIDATION_ERROR", "cycle must contain at least one cell")

    for cell_id, cell in cells.items():
        if cell["initial_mm"] < 0:
            raise LedgerError(
                "INVALID_INITIAL_THICKNESS",
                f"cell {cell_id} initial thickness cannot be negative",
                details={"cell_id": cell_id, "initial_mm": cell["initial_mm"]},
            )
        if cell["open_min_mm"] > cell["open_max_mm"]:
            raise LedgerError(
                "INVALID_OPEN_INTERVAL",
                f"cell {cell_id} open interval is reversed",
                details={
                    "cell_id": cell_id,
                    "open_min_mm": cell["open_min_mm"],
                    "open_max_mm": cell["open_max_mm"],
                },
            )

    ordered_passes = sorted(passes, key=lambda p: p["seq"])
    options = [list(p["lengths"]) for p in ordered_passes]
    total_scenarios = 1
    for lengths in options:
        total_scenarios *= len(lengths)

    active_readings = [r for r in readings if r.get("status", "active") == "active"]
    readings_by_anchor: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for reading in active_readings:
        readings_by_anchor[int(reading["anchor_seq"])].append(reading)

    ranges: dict[str, list[int | None]] = {
        cell_id: [None, None] for cell_id in cells
    }
    feasible_count = 0
    first_conflict: dict[str, Any] | None = None

    for scenario_index, chosen in enumerate(product(*options)):
        state = {cell_id: int(cell["initial_mm"]) for cell_id, cell in cells.items()}
        conflict = _check_readings(0, state, readings_by_anchor)

        if conflict is None:
            for pass_row, prefix_length in zip(ordered_passes, chosen):
                route = pass_row["route"]
                delta = int(pass_row["delta_mm"])
                stopped = False

                for step in range(int(prefix_length)):
                    cell_id = route[step]
                    state[cell_id] = int(state[cell_id]) + delta
                    if state[cell_id] < 0:
                        conflict = {
                            "kind": "negative_thickness",
                            "pass_id": pass_row["id"],
                            "seq": pass_row["seq"],
                            "cell_id": cell_id,
                            "step": step + 1,
                            "delta_mm": delta,
                            "thickness_mm": state[cell_id],
                        }
                        stopped = True
                        break

                if stopped:
                    break

                conflict = _check_readings(
                    int(pass_row["seq"]), state, readings_by_anchor
                )
                if conflict is not None:
                    break

        if conflict is not None:
            if first_conflict is None:
                first_conflict = {
                    "scenario_index": scenario_index,
                    "chosen_lengths": list(chosen),
                    **conflict,
                }
            continue

        feasible_count += 1
        for cell_id, value in state.items():
            current_min, current_max = ranges[cell_id]
            ranges[cell_id][0] = value if current_min is None else min(current_min, value)
            ranges[cell_id][1] = value if current_max is None else max(current_max, value)

    if feasible_count == 0:
        raise LedgerError(
            "INFEASIBLE_SUBMISSION",
            "the submitted data has no complete traversal scenario satisfying "
            "all readings and the non-negative thickness rule",
            status=422,
            details={
                "total_scenarios": total_scenarios,
                "first_conflict": first_conflict,
            },
        )

    return {
        "feasible": True,
        "total_scenarios": total_scenarios,
        "feasible_scenarios": feasible_count,
        "ranges": {
            cell_id: {
                "cell_id": cell_id,
                "min_mm": int(bounds[0]),
                "max_mm": int(bounds[1]),
            }
            for cell_id, bounds in sorted(ranges.items())
        },
    }


def check_group_openable(
    cell_ids: Iterable[str],
    cells: dict[str, dict[str, Any]],
    range_by_cell: dict[str, dict[str, int]],
) -> list[dict[str, Any]]:
    """Return failures for cells that are not safe in every possible world."""

    failures: list[dict[str, Any]] = []
    for cell_id in cell_ids:
        cell = cells[cell_id]
        bounds = range_by_cell[cell_id]
        low = int(cell["open_min_mm"])
        high = int(cell["open_max_mm"])
        actual_low = int(bounds["min_mm"])
        actual_high = int(bounds["max_mm"])
        if actual_low < low:
            failures.append(
                {
                    "cell_id": cell_id,
                    "reason": "possible_min_below_open_min",
                    "possible_min_mm": actual_low,
                    "possible_max_mm": actual_high,
                    "open_min_mm": low,
                    "open_max_mm": high,
                }
            )
        elif actual_high > high:
            failures.append(
                {
                    "cell_id": cell_id,
                    "reason": "possible_max_above_open_max",
                    "possible_min_mm": actual_low,
                    "possible_max_mm": actual_high,
                    "open_min_mm": low,
                    "open_max_mm": high,
                }
            )
    return failures
