"""Tests run with a synthetic owner identity, never a real person's."""
from mn import config

config.DEFAULTS.update(my_names=["Arjun", "Arjun Tambe"], my_label="Arjun", my_email="arjun.tambe@example.com",
                       workstreams=["Atlas", "Finance Suite", "Forecast Review", "Entity Resolution"],
                       # Tests patch mn.nova for these services; without nova_base_url nothing reaches the Keychain.
                       integrations={s: {"type": "nova"} for s in ("calendar", "drive", "slack")},
                       # Never index the developer's real Cortex Code chats into test databases.
                       coco_conversations_dir="/nonexistent/mn-tests/conversations",
                       # Never launch a real Cortex Code agent from tests; agent tests opt in with a fake.
                       slackbot_agent=False)
