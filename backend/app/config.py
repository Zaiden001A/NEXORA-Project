import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[2]


def env(name, default=""):
    """An empty value in .env (for example 'DATABASE_URL=') means 'not set', so the default is used."""
    v = os.getenv(name)
    return v if v not in (None, "") else default


_default_data_dir = "/tmp/nexora_data" if os.getenv("VERCEL") else str(ROOT / "data")
DATA_DIR = Path(env("DATA_DIR", _default_data_dir))
CLOUD_PERSISTENCE = env("CLOUD_PERSISTENCE", "1" if os.getenv("VERCEL") else "0") == "1"
CRON_SECRET = env("CRON_SECRET")
DATABASE_URL = env("DATABASE_URL", f"sqlite:///{DATA_DIR / 'app.db'}")
AUTH_SECRET = env("AUTH_SECRET", "dev-only-change-me-" + "x" * 24)
APP_ENV = env("APP_ENV", "development")
FRONTEND_ORIGIN = env("FRONTEND_ORIGIN", "http://localhost:8000")
LLM_PROVIDER = env("LLM_PROVIDER", "none").lower()          # gemini | none
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-flash-latest")       # check Google AI Studio for current model names and quotas
TAVILY_API_KEY = env("TAVILY_API_KEY")
TOKEN_HOURS = int(env("TOKEN_HOURS", "12"))
MAX_ROWS = int(env("MAX_ROWS", "5000"))
QUERY_TIMEOUT_S = float(env("QUERY_TIMEOUT_S", "8"))
RUN_SCHEDULER = env("RUN_SCHEDULER", "0") == "1"
MONITOR_INTERVAL_MINUTES = int(env("MONITOR_INTERVAL_MINUTES", "15"))
if MONITOR_INTERVAL_MINUTES < 1:
    raise RuntimeError("MONITOR_INTERVAL_MINUTES must be at least 1.")
SMTP_URL = env("SMTP_URL")                                   # optional email alerts, e.g. smtp://user:pass@host:587
ALERT_EMAIL_FROM = env("ALERT_EMAIL_FROM", "alerts@example.com")
API_RATE_LIMIT_RPM = int(env("API_RATE_LIMIT_RPM", "120"))
CLAMAV_HOST = env("CLAMAV_HOST")
CLAMAV_PORT = int(env("CLAMAV_PORT", "3310"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
