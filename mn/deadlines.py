"""Calendar-only TODO deadlines, anchored to source time rather than import time."""
import re
from datetime import date, datetime, timedelta


def validate_due_date(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("due_date must be YYYY-MM-DD or null")
    date.fromisoformat(value)  # Reject impossible dates, including non-leap February 29.
    return value


def source_date(timestamp):
    # The desktop's local timezone is the user's timezone; convert at the source instant.
    return datetime.fromtimestamp(float(timestamp)).date()


DEADLINE_POLICY = """For an explicit deadline, return due_date (YYYY-MM-DD) and deadline_evidence
(the exact source quote containing the deadline); otherwise both are null. Keep the original
wording in details/body. Resolve relative dates against source_date in the user's local timezone,
NEVER today's/import date. 'next week' means source_date + 7 calendar days unless a clearer
weekday is stated. Tomorrow means +1 day. A named weekday means the next occurrence (today
if that weekday is today); 'next week Friday' means Friday in the following Monday-Sunday week.
Do not invent dates for vague conditions, dependencies, 'soon', or 'after approval'.
"""


def extracted_due_date(task, reference, evidence):
    value = validate_due_date(task.get("due_date"))
    quote = task.get("deadline_evidence")
    if not isinstance(quote, str) or not quote.strip() or quote not in evidence:
        return None
    text = quote.lower()
    if re.search(r"\b(after|once|when|pending|soon|eventually)\b", text):
        return None
    explicit = re.search(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", text)
    if explicit:
        return validate_due_date(explicit[0])
    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    weekday = next((i for i, name in enumerate(weekdays) if re.search(r"\b" + name + r"\b", text)), None)
    if weekday is not None:
        offset = (weekday - reference.weekday()) % 7
        if "next week" in text:
            offset = 7 - reference.weekday() + weekday
        elif re.search(r"\bnext\s+" + weekdays[weekday], text):
            offset = offset or 7
        return (reference + timedelta(days=offset)).isoformat()
    if "next week" in text:
        return (reference + timedelta(days=7)).isoformat()
    if re.search(r"\btomorrow\b", text):
        return (reference + timedelta(days=1)).isoformat()
    if re.search(r"\btoday\b", text):
        return reference.isoformat()
    relative = re.search(r"\bin\s+(\d+)\s+(day|week)s?\b", text)
    if relative:
        return (reference + timedelta(days=int(relative[1]) * (7 if relative[2] == "week" else 1))).isoformat()
    # More complex explicit dates (e.g. 'November 5') use the model's validated date.
    if re.search(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b", text):
        return value
    if re.search(r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}\b", text):
        return value
    if re.search(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:january|february|march|april|may|june|july|august|september|october|november|december)\b", text):
        return value
    return None
