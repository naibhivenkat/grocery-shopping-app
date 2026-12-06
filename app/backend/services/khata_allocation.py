"""Reusable paise-level Khata payment allocation and ledger reconciliation helpers."""


def allocate_equal_paise(amount_paise: int, order_dues: list[tuple[str, int]]) -> dict[str, int]:
    """Distribute [amount_paise] equally across [order_dues] = [(order_id, due_paise), ...].

    - Uses integer paise arithmetic with deterministic 1-paise remainder distribution.
    - Caps any order allocation at its [due_paise] and redistributes excess across
      remaining uncapped orders.
    - Raises ValueError if amount_paise <= 0, order_dues is empty, or amount_paise
      exceeds total due across the selected orders.
    """
    if amount_paise <= 0:
        raise ValueError("Payment amount must be positive")
    eligible = [(oid, due) for oid, due in order_dues if due > 0]
    if not eligible:
        raise ValueError("No eligible pending orders selected for allocation")
    total_due = sum(due for _, due in eligible)
    if amount_paise > total_due:
        raise ValueError("Payment exceeds selected orders' outstanding balance")

    allocations = {oid: 0 for oid, _ in eligible}
    caps = {oid: due for oid, due in eligible}
    remaining = amount_paise
    active = [oid for oid, _ in eligible]

    while remaining > 0 and active:
        share = remaining // len(active)
        remainder = remaining % len(active)
        if share == 0:
            # Distribute leftover < len(active) paise deterministically.
            for oid in active:
                if remaining == 0:
                    break
                room = caps[oid] - allocations[oid]
                if room > 0:
                    allocations[oid] += 1
                    remaining -= 1
            break

        next_active = []
        distributed = 0
        for oid in active:
            room = caps[oid] - allocations[oid]
            add = min(share, room)
            allocations[oid] += add
            distributed += add
            if allocations[oid] < caps[oid]:
                next_active.append(oid)
        remaining -= distributed
        active = next_active

    return {oid: amt for oid, amt in allocations.items() if amt > 0}


def allocate_fifo_paise(amount_paise: int, order_dues: list[tuple[str, int]]) -> dict[str, int]:
    """Distribute [amount_paise] sequentially (FIFO: oldest-first) across [order_dues].

    - [order_dues] must be ordered oldest-outstanding-order first: [(order_id, due_paise), ...].
    - Settles each order in sequence until [amount_paise] is exhausted.
    - Raises ValueError if amount_paise <= 0, order_dues has no positive dues, or
      amount_paise exceeds total due across [order_dues].
    """
    if amount_paise <= 0:
        raise ValueError("Payment amount must be positive")
    eligible = [(oid, due) for oid, due in order_dues if due > 0]
    if not eligible:
        raise ValueError("No eligible pending orders selected for allocation")
    total_due = sum(due for _, due in eligible)
    if amount_paise > total_due:
        raise ValueError("Payment exceeds selected orders' outstanding balance")

    allocations: dict[str, int] = {}
    remaining = amount_paise
    for oid, due in eligible:
        if remaining <= 0:
            break
        take = min(remaining, due)
        if take > 0:
            allocations[oid] = take
            remaining -= take
    return allocations


def allocate_fifo_with_excess_paise(
    amount_paise: int,
    order_dues: list[tuple[str, int]],
) -> tuple[dict[str, int], int]:
    """Distribute [amount_paise] sequentially (FIFO: oldest-first) across [order_dues],
    returning `(allocations, excess_paise)` when [amount_paise] exceeds total order dues.

    - Never allocates excess to any order or creates negative order due.
    - Returns `( {}, amount_paise )` if [order_dues] has no positive dues.
    """
    if amount_paise <= 0:
        raise ValueError("Payment amount must be positive")
    allocations: dict[str, int] = {}
    remaining = amount_paise
    for oid, due in order_dues:
        if remaining <= 0:
            break
        if due <= 0:
            continue
        take = min(remaining, due)
        if take > 0:
            allocations[oid] = take
            remaining -= take
    return allocations, remaining


def find_unambiguous_reconciliations(
    unpaid_orders: list[tuple[str, int]],
    unlinked_confirmed_txns: list[tuple[str, int]],
) -> tuple[dict[str, dict[str, int]], dict[str, int], list[str]]:
    """Determine unambiguous legacy payment-to-order allocations without guessing.

    Returns:
      - txn_allocations: {txn_id: {order_id: paise}}
      - order_paid_delta: {order_id: additional_paid_paise}
      - ambiguous_txn_ids: [txn_id, ...] that could not be unambiguously matched.
    """
    if not unpaid_orders or not unlinked_confirmed_txns:
        return {}, {}, [tid for tid, _ in unlinked_confirmed_txns]

    total_order_due = sum(due for _, due in unpaid_orders)
    total_unlinked = sum(amt for _, amt in unlinked_confirmed_txns)

    # Case 1: Single unpaid order and single unlinked payment with exact matching amount,
    # OR total unlinked confirmed payments exactly equal total unpaid order dues.
    if total_unlinked == total_order_due:
        # Deterministically assign unlinked payments across unpaid orders in sequence
        # since every unpaid order is 100% settled by the exact unlinked total.
        txn_allocations: dict[str, dict[str, int]] = {}
        order_paid_delta: dict[str, int] = {}
        order_rem = {oid: due for oid, due in unpaid_orders}
        order_ids = [oid for oid, _ in unpaid_orders]
        o_idx = 0
        for tid, t_amt in unlinked_confirmed_txns:
            rem_txn = t_amt
            t_map: dict[str, int] = {}
            while rem_txn > 0 and o_idx < len(order_ids):
                oid = order_ids[o_idx]
                avail = order_rem[oid]
                if avail <= 0:
                    o_idx += 1
                    continue
                take = min(rem_txn, avail)
                t_map[oid] = t_map.get(oid, 0) + take
                order_paid_delta[oid] = order_paid_delta.get(oid, 0) + take
                order_rem[oid] -= take
                rem_txn -= take
                if order_rem[oid] == 0:
                    o_idx += 1
            if t_map:
                txn_allocations[tid] = t_map
        return txn_allocations, order_paid_delta, []

    # Case 2: Multiple unlinked payments or partial mismatch -> ambiguous; do not guess.
    return {}, {}, [tid for tid, _ in unlinked_confirmed_txns]
