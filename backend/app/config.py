import os

# Where JSON data lives.
# Local default: ./data
# On Render: we set DATA_DIR=/data (mounted disk)
DATA_DIR = os.getenv(
    "DATA_DIR",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data"))
)

# Which website(s) can call your API (CORS)
# Read from the environment; fallback to "*" in dev.
# Accepts a single URL or comma-separated URLs.
_raw = os.getenv("ALLOWED_ORIGINS", "*")
ALLOWED_ORIGINS = [o.strip() for o in _raw.split(",") if o.strip()] or ["*"]
