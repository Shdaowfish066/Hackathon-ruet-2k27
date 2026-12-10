"""Night Watch service package.

Loads the project's .env file (if present) before any module reads its settings, so keys
can live in .env locally. Real environment variables (e.g. Railway Variables) always win.
"""
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv not installed: rely on the real environment only
    pass
else:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
