"""Remove model budget metadata without stripping ordinary meeting content."""
import re

BUDGET = re.compile(r"</?budget:token_budget\b[^>]*>(?:\s*\d+\s*</budget:token_budget\s*>)?", re.I)


def clean_summary(text):
    return BUDGET.sub("", text).rstrip()
