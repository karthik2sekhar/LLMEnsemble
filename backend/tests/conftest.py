"""Test-wide setup. Runs before any test module imports the app."""

import os

# Overwrite, not setdefault: tests must never spend a developer's real key.
# A key is also required to import the app, as openai>=3 rejects an empty one.
os.environ["OPENAI_API_KEY"] = "sk-test-not-real"
