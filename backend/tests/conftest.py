import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

# Tests use a throwaway database so they never touch data/app.db.
os.environ.setdefault("DATABASE_URL", f"sqlite:///{BACKEND / 'data' / 'test.db'}")
# Tests never call a real Pi edge worker, even when backend/.env sets PI_WORKER_URL (load_dotenv keeps this
# empty value). Tests that need a worker set a fake URL with monkeypatch.
os.environ["PI_WORKER_URL"] = ""
os.environ["HIL_ORBIT_SITES_DIR"] = ""  # same for the local aerial site folder; tests set their own
# Deterministic tests: real-time clock (the demo default is faster), calm weather, no background dispatch loop.
os.environ.setdefault("SIM_TIME_SCALE", "1")
os.environ.setdefault("SIM_WEATHER", "0")
os.environ.setdefault("AUTO_TICK", "0")
