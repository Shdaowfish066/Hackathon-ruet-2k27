"""Test-wide settings: no journal files and no real LLM keys unless a test opts in."""
import os

os.environ["NIGHTWATCH_JOURNAL"] = "0"
