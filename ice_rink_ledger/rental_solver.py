"""Exact arrangement solver for group skate reservations.

A planning problem assigns one distinct shoe to every member slot of every
retained (not yet picked up) order.  A shoe may serve several orders whose
half-open integer intervals ``[start, end)`` do not overlap; fixed blocks
represent shoes already out on concrete loans (``[start, end)`` scheduled
occupation, or an infinite block for an overdue shoe that has not been
returned).

The search is a deterministic backtracking CSP with MRV slot selection and
sorted shoe candidates, which keeps the canonical answer stable across
restarts and replays ("同等可行的具体鞋号任选" - any equally feasible
shoe number is acceptable).
"""

from __future__ import annotations

from typing import Any

from solver import LedgerError

# Larger than any realistic reservation endpoint; used for overdue blocks.
INF_TIME = 10**18

MAX_SEARCH_NODES = 1_000_000


def normalize_size(value: Any) -> str:
    """Sizes are stored as canonical strings; int 42 and "42" match."""
    if isinstance(value, bool):
        raise LedgerError("VALIDATION_ERROR", "size must be an integer or a non-empty string")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise LedgerError("VALIDATION_ERROR", "size must not be empty")
        return text
    raise LedgerError(
        "VALIDATION_ERROR", "size must be an integer or a non-empty string",
        details={"received": value},
    )


def normalize_style(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LedgerError("VALIDATION_ERROR", "style must be a non-empty string")
    style = value.strip()
    if len(style) > 40:
        raise LedgerError("VALIDATION_ERROR", "style must be at most 40 characters")
    return style


def size_sort_key(size: str) -> tuple[int, int | str]:
    try:
        return (0, int(size))
    except ValueError:
        return (1, size)


def normalize_options(raw_options: Any) -> list[dict[str, str]]:
    """Normalize a member's acceptable size/style combinations.

    Accepted shapes::

        [{"size": 42, "style": "figure"}, {"size": "43", "style": "hockey"}]
    """
    if not isinstance(raw_options, list) or not raw_options:
        raise LedgerError(
            "VALIDATION_ERROR",
            "each member needs a non-empty options list of {size, style} combinations",
        )
    normalized: set[tuple[str, str]] = set()
    for option in raw_options:
        if not isinstance(option, dict):
            raise LedgerError("VALIDATION_ERROR", "each option must be an object {size, style}")
        size = normalize_size(option.get("size"))
        style = normalize_style(option.get("style"))
        normalized.add((size, style))
    return [
        {"size": size, "style": style}
        for size, style in sorted(normalized, key=lambda item: (size_sort_key(item[0]), item[1]))
    ]


def options_keys(options: list[dict[str, str]] | set[tuple[str, str]]) -> set[tuple[str, str]]:
    if isinstance(options, set):
        return options
    return {(item["size"], item["style"]) for item in options}


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Half-open intervals overlap iff ``max(starts) < min(ends)``."""
    return a_start < b_end and b_start < a_end


class _Search:
    def __init__(
        self,
        slots: list[dict[str, Any]],
        shoes: list[dict[str, Any]],
        fixed_blocks: dict[str, list[tuple[int, int]]],
    ) -> None:
        self.slots = slots
        self.shoes = sorted(
            shoes,
            key=lambda shoe: (
                size_sort_key(str(shoe["size"])),
                str(shoe["style"]),
                str(shoe["id"]),
            ),
        )
        self.shoe_by_id = {str(shoe["id"]): shoe for shoe in self.shoes}
        # Per-shoe occupied intervals; fixed blocks are preloaded.
        self.busy: dict[str, list[tuple[int, int]]] = {
            str(shoe["id"]): list(fixed_blocks.get(str(shoe["id"]), ()))
            for shoe in self.shoes
        }
        self.assignment: list[str | None] = [None] * len(slots)
        self.nodes = 0
        self.solution: dict[str, dict[str, str]] | None = None

    def compatible_shoes(self, slot: dict[str, Any]) -> list[str]:
        wanted = slot["option_keys"]
        result: list[str] = []
        start, end = slot["start"], slot["end"]
        for shoe in self.shoes:
            shoe_id = str(shoe["id"])
            if (str(shoe["size"]), str(shoe["style"])) not in wanted:
                continue
            if any(intervals_overlap(start, end, b_start, b_end)
                   for b_start, b_end in self.busy[shoe_id]):
                continue
            result.append(shoe_id)
        return result

    def search(self) -> dict[str, dict[str, str]] | None:
        self._dfs()
        return self.solution

    def _dfs(self) -> bool:
        self.nodes += 1
        if self.nodes > MAX_SEARCH_NODES:
            raise LedgerError(
                "PLAN_SEARCH_LIMIT",
                "the reservation arrangement is too large to solve exactly in this "
                "local ledger; reduce the concurrent group count or shoe pool",
                status=422,
                details={"node_limit": MAX_SEARCH_NODES},
            )

        unassigned = [i for i, shoe_id in enumerate(self.assignment) if shoe_id is None]
        if not unassigned:
            plan: dict[str, dict[str, str]] = {}
            for slot, shoe_id in zip(self.slots, self.assignment):
                plan.setdefault(slot["order_id"], {})[slot["member_id"]] = shoe_id  # type: ignore[index]
            self.solution = plan
            return True

        # MRV: branch on the slot with the fewest feasible shoes.
        best_index = -1
        best_candidates: list[str] | None = None
        for slot_index in unassigned:
            candidates = self.compatible_shoes(self.slots[slot_index])
            if not candidates:
                return False
            if best_candidates is None or len(candidates) < len(best_candidates):
                best_index = slot_index
                best_candidates = candidates
                if len(candidates) == 1:
                    break

        slot = self.slots[best_index]
        assert best_candidates is not None
        for shoe_id in best_candidates:
            self.assignment[best_index] = shoe_id
            self.busy[shoe_id].append((slot["start"], slot["end"]))
            if self._dfs():
                return True
            self.busy[shoe_id].pop()
            self.assignment[best_index] = None
        return False


def solve_arrangement(
    orders: list[dict[str, Any]],
    shoes: list[dict[str, Any]],
    fixed_blocks: dict[str, list[tuple[int, int]]] | None = None,
) -> dict[str, dict[str, str]] | None:
    """Find a complete feasible assignment.

    ``orders`` entries need ``id``, integer ``start``/``end`` and
    ``members`` with ``id`` and normalized ``options`` (list of
    ``{"size", "style"}`` or a set of ``(size, style)`` tuples).
    ``shoes`` entries need ``id``, ``size`` and ``style``; callers pass
    only shoes currently in ``available`` status.

    Returns ``{order_id: {member_id: shoe_id}}`` or ``None`` when no
    arrangement exists.  Empty input returns ``{}``.
    """
    if not orders:
        return {}
    blocks = fixed_blocks or {}
    slots: list[dict[str, Any]] = []
    for order in orders:
        start = int(order["start"])
        end = int(order["end"])
        if not (start < end):
            raise LedgerError(
                "VALIDATION_ERROR",
                f"order {order.get('id')!r} must have start < end",
            )
        for member in order["members"]:
            options = member["options"]
            option_keys = options_keys(options)
            if not option_keys:
                raise LedgerError(
                    "VALIDATION_ERROR",
                    f"member {member.get('id')!r} has no acceptable size/style combination",
                )
            slots.append(
                {
                    "order_id": str(order["id"]),
                    "member_id": str(member["id"]),
                    "start": start,
                    "end": end,
                    "option_keys": option_keys,
                }
            )
    search = _Search(slots, shoes, blocks)
    return search.search()


def assignment_is_feasible(
    order: dict[str, Any],
    assignment: dict[str, str],
    shoes_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Structural preference/uniqueness check for a concrete pickup choice.

    Returns a list of failure details (empty when the choice itself matches
    member preferences and uses distinct known shoes).  Temporal/physical
    occupancy checks are performed by the service against loan lines.
    """
    failures: list[dict[str, Any]] = []
    seen_shoes: set[str] = set()
    for member in order["members"]:
        member_id = str(member["id"])
        shoe_id = assignment.get(member_id)
        if shoe_id is None:
            failures.append({"member_id": member_id, "reason": "missing_assignment"})
            continue
        if shoe_id in seen_shoes:
            failures.append(
                {"member_id": member_id, "shoe_id": shoe_id,
                 "reason": "shoe_assigned_to_multiple_members"}
            )
        seen_shoes.add(shoe_id)
        shoe = shoes_by_id.get(str(shoe_id))
        if shoe is None:
            failures.append(
                {"member_id": member_id, "shoe_id": shoe_id, "reason": "shoe_not_found"}
            )
            continue
        wanted = options_keys(member["options"])
        if (str(shoe["size"]), str(shoe["style"])) not in wanted:
            failures.append(
                {
                    "member_id": member_id,
                    "shoe_id": shoe_id,
                    "shoe": {"size": shoe["size"], "style": shoe["style"]},
                    "reason": "option_not_accepted_by_member",
                }
            )
    assigned_members = set(assignment)
    expected_members = {str(member["id"]) for member in order["members"]}
    for member_id in assigned_members - expected_members:
        failures.append({"member_id": member_id, "reason": "unknown_member"})
    for member_id in expected_members - assigned_members:
        if not any(f.get("member_id") == member_id and f.get("reason") == "missing_assignment"
                   for f in failures):
            failures.append({"member_id": member_id, "reason": "missing_assignment"})
    return failures
