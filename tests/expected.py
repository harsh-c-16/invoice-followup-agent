"""What each sample reply should become when received on Tue 22 Dec 2026.

number: {invoice: (type, [(promised date, amount)], needs a flag)}
"""
P, D, S, O = "promise", "dispute", "paid", "other"
EXPECTED = {
    1: {"INV-101": (P, [("2026-12-30", 75090)], False)},
    2: {"INV-102": (P, [("2026-12-30", 99040)], False)},
    3: {"INV-103": (D, [], False)},
    4: {"INV-103": (S, [], False)},
    5: {"INV-104": (S, [], False)},
    6: {"INV-105": (O, [], True)},
    7: {"INV-106": (D, [], False)},
    8: {"INV-107": (P, [("2026-12-25", 20000), ("2027-01-15", 18470)], False)},
    9: {"INV-108": (O, [], False)},
    10: {"INV-108": (O, [], False)},
    11: {"INV-109": (P, [("2027-01-05", 449460)], False), "INV-110": (P, [("2027-01-05", 126100)], False),
         "INV-111": (P, [("2027-01-05", 379770)], False)},
    12: {"INV-112": (S, [], False)},
    13: {"INV-113": (D, [], False)},
    14: {"INV-114": (P, [("2026-12-23", 505760)], False)},
    15: {"INV-115": (O, [], True)},
    16: {"INV-116": (D, [], False)},
    17: {"INV-117": (P, [("2026-12-31", 492020)], False)},
    18: {"INV-118": (O, [], False)},
    19: {"INV-119": (S, [], False)},
    20: {"INV-120": (O, [], False)},
    21: {"INV-121": (S, [("2026-12-31", 170900)], False)},
    22: {"INV-122": (O, [], True)},
    23: {"INV-123": (D, [], False)},
    24: {"INV-124": (S, [], False)},
    25: {"INV-125": (O, [], True)},
    26: {"INV-126": (O, [], False)},
    27: {"INV-127": (O, [], False)},
    28: {"INV-128": (S, [], False)},
    29: {"INV-129": (O, [], True)},
    30: {"INV-130": (S, [], False)},
    31: {"INV-131": (P, [("2027-01-02", 279770)], False)},
    32: {"INV-132": (P, [("2027-01-31", 584590)], False), "INV-133": (S, [], False), "INV-134": (S, [], False)},
    33: {"INV-135": (D, [], False)},
    34: {"INV-136": (O, [], False)},
    35: {"INV-137": (O, [], False)},
    36: {"INV-138": (P, [("2026-12-24", 106300)], False)},
    37: {"INV-139": (D, [], False)},
    38: {"INV-140": (P, [("2026-12-27", 293330)], False)},
    39: {"INV-141": (S, [], False)},
    40: {"INV-142": (O, [], True)},
    41: {"INV-143": (P, [("2026-12-28", 50000), ("2027-01-10", 36610)], False)},
}
PAID_AMOUNTS = {19: 40670, 21: 200000}


def as_llm_output(n):
    """The same answers in the shape the LLM returns, so tests can run without it."""
    items = [{"invoice_no": no, "type": kind, "promises": [{"date": d, "amount": a} for d, a in dates],
              "paid_amount": PAID_AMOUNTS.get(n), "reason": f"sample {n}", "flag": "look at this" if flag else None}
             for no, (kind, dates, flag) in EXPECTED[n].items()]
    if n == 32:     # one amount for three invoices: working out the split is the code's job
        for item in items:
            item.update(type="paid", paid_amount=None, promises=[{"date": "2027-01-31", "amount": None}])
        return {"items": items, "lump_sum_paid": 167610}
    return {"items": items, "lump_sum_paid": None}
