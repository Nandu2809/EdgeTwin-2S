import json
import socketserver
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import socket
import time
from contextlib import contextmanager
import httpx
import uvicorn


@contextmanager
def live_client(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            for _ in range(500):
                if server.started:
                    break
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", trust_env=False) as api:
                yield api
        finally:
            server.should_exit = True
            thread.join(5)

from scripts.edge_service import create_app
from scripts.ml.event_store import EventStore
from scripts.ml.predict import REQUIRED_FEATURES


def sample():
    return dict(asset_id="pump", sequence=0, timestamp=datetime.now(timezone.utc).isoformat(),
                reading=dict(zip(REQUIRED_FEATURES, [.1, .2, 2, 1, 75, 30, 220, 110])),
                units=dict(zip(REQUIRED_FEATURES, ["rms", "rms", "A", "bar", "C", "C", "V", "kg/h"])))


def test_predict_health_watchdog_and_restart(tmp_path):
    now = [0]
    def client():
        return live_client(create_app(tmp_path / "events.db", ttl=5, clock=lambda: now[0]))
    with client() as api:
        body = sample()
        assert api.post("/predict", json=body).status_code == 200
        assert api.post("/predict", json=body).status_code == 409
        assert api.get("/health").json()["active_asset_states"] == 1
        with client() as restarted:
            assert restarted.get("/health").json()["active_asset_states"] == 0
        now[0] = 5
        assert api.get("/health").json()["active_asset_states"] == 0
        for key, value in [("units", dict(body["units"], Pressure="volt")),
                           ("timestamp", "2020-01-01T00:00:00Z"),
                           ("reading", dict(body["reading"], Pressure=-1))]:
            assert api.post("/predict", json={**body, key: value}).status_code == 422


def test_atomic_concurrent_flush(tmp_path):
    db = tmp_path / "events.db"
    workers = [EventStore(db) for _ in range(4)]
    for i in range(30):
        workers[0].insert_event(dict(event_id=str(i), timestamp=i))
    delivered = []
    def sink(evt):
        delivered.append(evt["event_id"])
        return True
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda worker: worker.flush_forward(sink_fn=sink), workers))
    assert sorted(delivered) == sorted(str(i) for i in range(30))


def test_loopback_outage_and_idempotent_drain(tmp_path):
    received = []
    class Broker(socketserver.StreamRequestHandler):
        def handle(self):
            eid = json.loads(self.rfile.readline())["event_id"]
            received.append(eid)
            self.wfile.write(json.dumps({"ack": eid}).encode() + b"\n")
    with socketserver.TCPServer(("127.0.0.1", 0), Broker, bind_and_activate=False) as broker:
        broker.server_bind()
        with live_client(create_app(tmp_path / "events.db", broker_port=broker.server_address[1])) as api:
            events = [dict(event_id="one", timestamp=sample()["timestamp"], payload={})]
            assert api.post("/events/flush", json=events).json()["forwarded_count"] == 0
            broker.server_activate()
            thread = threading.Thread(target=broker.handle_request, daemon=True)
            thread.start()
            assert api.post("/events/flush", json=events).json()["forwarded_count"] == 1
            thread.join(2)
            assert api.post("/events/flush", json=events).json()["forwarded_count"] == 0
            assert received == ["one"]


def test_full_queue_protects_unacknowledged_event(tmp_path):
    import pytest
    store = EventStore(tmp_path / "events.db", max_pending=1)
    with store._get_connection() as connection:
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert store.insert_event({"event_id": "first"})
    assert not store.insert_event({"event_id": "first"})
    with pytest.raises(BufferError):
        store.insert_event({"event_id": "second"})
    assert store.get_event_state("first") == "PENDING"
