"""Keep the test suite away from the live server's data.

The suite is also run inside the live install, where .env points at the real databases.
A test that drives the full alert chain would then load the real users and send them
real push notifications. These paths are set before any app module reads its settings.
"""
import atexit
import os
import shutil
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="plane-alerts-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, ignore_errors=True)

os.environ["V7_SQLITE_PATH"] = os.path.join(_DATA_DIR, "v7.db")
os.environ["SQLITE_PATH"] = os.path.join(_DATA_DIR, "planealerts.db")
os.environ["PREDICTION_LAB_ROOT"] = os.path.join(_DATA_DIR, "prediction_lab")
