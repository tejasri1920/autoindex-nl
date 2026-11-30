"""Settings, read from environment variables (or a .env file)."""
import os
from pathlib import Path

# Load .env from the project root if present (no extra dependency needed).
_env = Path(__file__).resolve().parent.parent / ".env"
if _env.exists():
    for line in _env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/outages")

# LLM: "openai" or "anthropic"
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "openai").lower()
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")  # Claude 3.5 Sonnet is retired

TABLE = "county_outage_events"

# Bottleneck thresholds from the proposal
COST_THRESHOLD = float(os.environ.get("COST_THRESHOLD", 5000))      # planner cost units
TIME_THRESHOLD_MS = float(os.environ.get("TIME_THRESHOLD_MS", 150))  # milliseconds
MIN_REDUCTION = float(os.environ.get("MIN_REDUCTION", 0.50))         # build only if cost drops > 50%

# Safety limit on any user query
STATEMENT_TIMEOUT_MS = int(os.environ.get("STATEMENT_TIMEOUT_MS", 120000))
MAX_RESULT_ROWS = int(os.environ.get("MAX_RESULT_ROWS", 1000))
