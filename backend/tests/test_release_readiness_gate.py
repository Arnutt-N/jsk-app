import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / ".github"
    / "scripts"
    / "check_readiness.py"
)
_spec = importlib.util.spec_from_file_location("check_readiness", _SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

READY_PATH = "/api/v1/health/ready"
HEALTHY_BODY = {"status": "healthy", "database": True, "redis": True}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        config = self.server.config
        status = config["status"]
        if config.get("statuses"):
            status = config["statuses"].pop(0)
        if self.path != config["path"]:
            self.send_error(404)
            return
        if config.get("delay"):
            time.sleep(config["delay"])
        body = config["body"]
        self.send_response(status)
        for header, value in config.get("headers", {}).items():
            self.send_header(header, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        pass


@pytest.fixture
def readiness_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.config = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run(server, attempts=1, **config):
    config.setdefault("status", 200)
    config.setdefault("path", READY_PATH)
    if isinstance(config.get("body"), dict):
        config["body"] = json.dumps(config["body"]).encode()
    server.config = config
    host, port = server.server_address[:2]
    return gate.main(
        [
            "--url",
            f"http://{host}:{port}{config['path']}",
            "--attempts",
            str(attempts),
            "--interval",
            "0",
            "--timeout",
            "0.5",
        ]
    )


def test_healthy_readiness_passes(readiness_server, capsys):
    code = _run(readiness_server, body=HEALTHY_BODY)

    assert code == 0, capsys.readouterr().out


def test_degraded_body_on_200_fails(readiness_server, capsys):
    code = _run(readiness_server, body={**HEALTHY_BODY, "redis": False})

    assert code == 1
    assert "redis" in capsys.readouterr().out


def test_non_json_body_fails(readiness_server, capsys):
    code = _run(readiness_server, body=b"<html>ok</html>")

    assert code == 1
    assert "not JSON" in capsys.readouterr().out


def test_missing_field_fails(readiness_server, capsys):
    code = _run(readiness_server, body={"status": "healthy", "database": True})

    assert code == 1
    assert "missing field" in capsys.readouterr().out


def test_non_success_status_fails(readiness_server, capsys):
    code = _run(readiness_server, status=503, body={**HEALTHY_BODY, "status": "unhealthy"})

    assert code == 1
    assert "503" in capsys.readouterr().out


def test_redirect_to_a_healthy_route_fails(readiness_server, capsys):
    code = _run(
        readiness_server,
        status=302,
        body=b"",
        headers={"Location": READY_PATH},
    )

    assert code == 1
    assert "redirect" in capsys.readouterr().out


def test_timeout_fails(readiness_server, capsys):
    code = _run(readiness_server, body=HEALTHY_BODY, delay=2.0)

    assert code == 1
    assert "within 0.5s" in capsys.readouterr().out


def test_liveness_path_is_refused(readiness_server, capsys):
    code = _run(readiness_server, path="/api/v1/health", body=HEALTHY_BODY)

    assert code == 1
    assert "health/ready" in capsys.readouterr().out


def test_retry_recovers_once_the_dependency_answers(readiness_server):
    code = _run(readiness_server, attempts=2, statuses=[503, 200], body=HEALTHY_BODY)

    assert code == 0
