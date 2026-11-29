"""Start the platform:  python run.py            (then open http://127.0.0.1:8000)
Try it with synthetic data:  python run.py --demo   (creates demo@example.com / demo12345 once)"""
import sys

import uvicorn

if __name__ == "__main__":
    if "--demo" in sys.argv:
        from backend.seed_demo import seed
        seed()
    host = "0.0.0.0" if "--public" in sys.argv else "127.0.0.1"
    print(f"\nOpen http://{'127.0.0.1' if host == '127.0.0.1' else 'localhost'}:8000   (Ctrl+C to stop)\n")
    uvicorn.run("backend.app.main:app", host=host, port=8000, log_level="warning")
