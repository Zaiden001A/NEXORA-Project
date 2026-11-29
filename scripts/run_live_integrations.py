"""Opt-in live checks for Gemini, Tavily, and PostgreSQL; never prints credentials."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

if os.getenv("RUN_LIVE_INTEGRATION_TESTS") != "1":
    print("Live calls disabled. Set RUN_LIVE_INTEGRATION_TESTS=1 to run them explicitly.")
    raise SystemExit(2)

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from sqlalchemy import text

from backend.app import config, research
from backend.app.db import Base, create_database_engine
from backend.app.llm import get_llm


def check_gemini():
    llm = get_llm()
    if not llm or llm.provider != "gemini":
        raise RuntimeError("Set LLM_PROVIDER=gemini and GEMINI_API_KEY in the local environment.")
    reply = llm.generate("Reply with only the word OK.", "Connection test.", max_tokens=12)
    if "OK" not in reply.upper():
        raise RuntimeError("Gemini responded, but did not return the expected test response.")
    return f"Gemini ({llm.model})"


def check_tavily():
    sources = research.search("Tavily API connection test", max_results=1)
    return f"Tavily (request succeeded; {len(sources)} valid source(s))"


def check_postgres():
    engine = create_database_engine(config.DATABASE_URL, pool_pre_ping=True)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        raise RuntimeError("Set DATABASE_URL to a PostgreSQL database.")
    try:
        Base.metadata.create_all(engine)
        with engine.connect() as connection:
            if connection.execute(text("SELECT 1")).scalar_one() != 1:
                raise RuntimeError("PostgreSQL returned an unexpected result.")
    finally:
        engine.dispose()
    return "PostgreSQL (SELECT 1 succeeded)"


def main():
    if sys.argv[1:] == ["--postgres-only"]:
        checks = (("PostgreSQL", check_postgres),)
    elif len(sys.argv) > 1:
        print("Usage: python scripts/run_live_integrations.py [--postgres-only]")
        return 2
    else:
        checks = (("Gemini", check_gemini), ("Tavily", check_tavily), ("PostgreSQL", check_postgres))
    failures = 0
    for label, check in checks:
        try:
            print("PASS " + check())
        except Exception as exc:
            failures += 1
            if label in ("Gemini", "Tavily"):
                message = str(exc) or type(exc).__name__
            elif isinstance(exc, RuntimeError):
                message = str(exc)
            else:
                message = "Check DATABASE_URL, server availability, and database credentials."
            print(f"FAIL {label}: {message or type(exc).__name__}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
