"""
The server's own diagnostics: /api/threads (CPU per thread) and the slow-request log line.
Run from the project root:   python -m pytest tests/test_routes_diag.py -q
"""
import os
import sys
import threading
import time
from pathlib import Path

import flask

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import routes  # noqa: E402


def _app():
    app = flask.Flask(__name__)
    routes.register(app)
    return app


def test_threads_reports_each_named_thread_and_its_cpu():
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(range(1000))

    t = threading.Thread(target=spin, name="spinner", daemon=True)
    t.start()
    try:
        time.sleep(0.3)
        j = _app().test_client().get("/api/threads").get_json()
    finally:
        stop.set()
        t.join()
    me = [x for x in j["threads"] if x["name"] == "spinner"]
    assert len(me) == 1 and me[0]["id"] == t.native_id
    assert j["process_cpu"] > 0 and j["t"] > 0
    if os.name == "nt":
        assert me[0]["cpu"] >= 0.05, "a thread busy for 0.3 s shows its CPU"


def test_slow_requests_are_logged_fast_ones_not(capsys):
    app = _app()

    @app.route("/slow-test")
    def slow():
        time.sleep(routes.SLOW_REQUEST_SEC + 0.05)
        return "ok"

    @app.route("/fast-test")
    def fast():
        return "ok"

    c = app.test_client()
    c.get("/fast-test")
    c.get("/slow-test?x=1")
    out = capsys.readouterr().out
    assert "[slow request] /slow-test?x=1" in out
    assert "fast-test" not in out
