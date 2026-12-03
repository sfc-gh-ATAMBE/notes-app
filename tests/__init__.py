"""Tests run with a synthetic owner identity, never a real person's."""
from mn import config

config.DEFAULTS.update(my_names=["Arjun", "Arjun Tambe"], my_label="Arjun", my_email="arjun.tambe@example.com",
                       workstreams=["Atlas", "Finance Suite", "Forecast Review", "Entity Resolution"])
