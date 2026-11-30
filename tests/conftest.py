import os
import sys
import tempfile
from pathlib import Path

# Izolăm datele utilizatorului ÎNAINTE ca pachetul să fie importat.
os.environ["TVTESTER_HOME"] = tempfile.mkdtemp(prefix="tvtester-test-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
