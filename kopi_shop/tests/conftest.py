import os
import sys
import tempfile
from pathlib import Path

# Make `import app` work no matter where pytest is started from.
SHOP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SHOP_DIR))

# Tests write their logs to a temp file, never to the live shop log.
os.environ["KOPI_LOG_PATH"] = str(Path(tempfile.gettempdir()) / "kopi_shop_pytest.log")
