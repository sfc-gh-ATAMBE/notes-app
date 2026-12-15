"""Relay mode: the Slack bot without a Slack app, over the owner's Nova Slack connection.

Trigger: a message from the owner that starts with `!notes` (self-DM, any DM, channel or thread).
Replies are posted in the thread as the owner, prefixed with a robot marker. Only the owner's own
`!notes` messages are acted on, so nobody else can drive it. Polls Slack search every POLL seconds.
"""
import logging
import re
import time

from . import db, integrations, slack_bot

log = logging.getLogger("mn.slackrelay")
TRIGGER = re.compile(r"^\s*!notes\b[:,]?\s*", re.I)
POLL = 20
OVERLAP = 300  # search indexing lag; dedup makes overlap safe


def owner_requests(messages, uid):
    for m in messages:
        if m["user"] == uid and TRIGGER.match(m["text"] or ""):
            yield m, TRIGGER.sub("", m["text"], count=1).strip()


def context_lines(message):
    lines = []
    for block in re.split(r"\n- From: ", message.get("context") or "")[1:]:
        who = re.match(r"(.*?)\s*\(", block)
        body = re.split(r"Message_ts:\s*\d+\.\d+\s*\n", block, maxsplit=1)
        if who and len(body) == 2:
            lines.append(f"{who[1]}: {body[1].strip()[:400]}")
    return lines


class Relay:
    def __init__(self, session=None):
        from . import nova
        slack_bot.setup()
        self.session = session or integrations.session("slack")
        from .slack_todos import profile
        self.uid = profile(self.session.call("slack_read_user_profile", {}))["id"]
        self.since = time.time() - 60

    def send(self, channel, thread_ts, text):
        # Narrow exception to the read-only Nova policy: replies only to the owner's own `!notes` requests.
        res = self.session.rpc("tools/call", {"name": "slack_send_message", "arguments": {
            "channel_id": channel, "thread_ts": thread_ts, "message": text[:39000]}})
        if res.get("isError"):
            raise RuntimeError("".join(c.get("text", "") for c in res.get("content", []))[:300])

    def tick(self, now=None):
        from .slack_todos import search_page
        now = now or time.time()
        args = {"after": str(int(self.since - OVERLAP)), "before": str(int(now + 60)), "keywords": ["!notes"],
                "filters": f"from:<@{self.uid}>", "sort": "timestamp", "sort_dir": "asc", "limit": 20,
                "response_format": "detailed", "include_context": True, "natural_language_query": ""}
        messages, _ = search_page(self.session.call("slack_search_public_and_private", args))
        handled = 0
        for message, request in owner_requests(messages, self.uid):
            if not slack_bot.claim_event("relay:" + message["key"]):
                continue
            handled += 1
            try:
                reply = slack_bot.handle_request(request, message["key"], context_lines(message))
                if isinstance(reply, dict):  # needs Send/Pick buttons, which only the Slack app can show
                    reply = reply['text'] + " (open the @arjunnotes bot DM to confirm the recipient)"
            except Exception as exc:
                log.exception("request failed")
                reply = f"Something went wrong: {exc}"
            self.send(message["channel"], message["ts"], ":robot_face: " + reply)
        self.since = now
        return handled


def run():
    slack_bot.setup()
    relay = Relay()
    log.info("Slack relay running for %s; trigger with !notes", relay.uid)
    while True:
        try:
            relay.tick()
        except Exception:
            log.exception("relay tick failed")
        time.sleep(POLL)
