"""Loads the 41 sample replies: [(number, customer, [invoices], text)]"""
import re

from followup import config


def load():
    text = (config.ROOT / "data" / "sample_replies.md").read_text(encoding="utf-8")
    found = re.findall(r"^(\d+)\. \*\*(.+?), (INV-.+?)\*\*\n\s+> (.+)$", text, re.M)
    return [(int(n), customer, invoices.split(", "), body) for n, customer, invoices, body in found]
