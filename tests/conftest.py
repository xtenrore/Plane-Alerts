"""Keep the test suite away from the live server's data.

The suite is also run inside the live install, where .env points at the real databases.
A test that drives the full alert chain would then load the real users and send them
real push notifications. These paths are set before any app module reads its settings.
"""
import sys
import atexit
import os
import shutil
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="plane-alerts-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, ignore_errors=True)

os.environ["V7_SQLITE_PATH"] = os.path.join(_DATA_DIR, "v7.db")
os.environ["SQLITE_PATH"] = os.path.join(_DATA_DIR, "planealerts.db")
os.environ["PREDICTION_LAB_ROOT"] = os.path.join(_DATA_DIR, "prediction_lab")

# The app finds the owner's mail key on the computer by itself. The result must be the same where there is none.
os.environ["RESEND_API_KEY"] = ""
os.environ["RESEND_API_KEY_FILE"] = os.path.join(_DATA_DIR, "no-such-key")

# No test reaches a real service, not even from the processes that some tests start: whatever is not mocked
# ends at a proxy that does not exist.
for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ[_name] = os.environ[_name.lower()] = "http://127.0.0.1:9"
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost,::1,testserver"


import httpx  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def no_flight_lookups(monkeypatch):
    """No test asks the public tracker where a flight is."""
    from app.intelligence.flight_positions import flight_positions

    monkeypatch.setattr(flight_positions, "_transport", httpx.MockTransport(lambda _request: httpx.Response(200, json={"ac": []})))


@pytest.fixture(autouse=True)
def _no_picture_of_the_world_from_another_test():
    """OpenSky's picture is one for the whole server, so a test that takes one would answer the next test's questions."""
    yield
    from app.worker.world import World, world

    for name, value in vars(World()).items():
        setattr(world, name, value)
    engine = sys.modules.get("app.intelligence.next60_engine_v61")
    if engine is not None:
        engine._said_before.clear()
        engine._listed.clear()
