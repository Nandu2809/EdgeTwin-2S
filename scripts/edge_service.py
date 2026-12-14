"""Loopback service. Start with uvicorn scripts.edge_service:create_app --factory."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
from threading import RLock
import time

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from scripts.ml.event_store import EventStore
from scripts.ml.predict import MODEL_PATH, REQUIRED_FEATURES, StreamingAssetMonitor, predict_reading


class Sample(BaseModel):
    asset_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=0, strict=True)
    timestamp: datetime
    units: dict[str, str]
    reading: dict[str, float]


class Event(BaseModel):
    event_id: str = Field(min_length=1, max_length=256)
    timestamp: datetime
    payload: dict


def create_app(db=None, ttl=60, clock=time.monotonic, broker_port=None):
    app = FastAPI()
    store = EventStore(Path(db or os.getenv("EDGE_DB", "edge-events.sqlite")))
    port = broker_port or int(os.getenv("EDGE_BROKER_PORT", "1884"))
    monitor = StreamingAssetMonitor()
    assets = {}
    lock = RLock()
    started = clock()
    digest = sha256(MODEL_PATH.read_bytes()).hexdigest()

    def expire():
        for asset, (_, seen) in list(assets.items()):
            if clock() - seen >= ttl:
                monitor.reset_asset_state(asset)
                del assets[asset]

    @app.get("/health")
    def health():
        with lock:
            expire()
            return dict(model_sha256=digest, uptime_seconds=clock()-started,
                        active_asset_states=len(assets), prediction_ttl_seconds=ttl)

    # Only accept quantities already expressed in the model input units.
    canonical_units = dict(zip(REQUIRED_FEATURES, ["rms", "rms", "a", "bar", "c", "c", "v", "kg/h"]))

    @app.post("/predict")
    def predict(sample: Sample):
        if set(sample.units) != set(REQUIRED_FEATURES) or set(sample.reading) != set(REQUIRED_FEATURES):
            raise HTTPException(422, "Supply all eight channels and units")
        for channel, unit in sample.units.items():
            if unit.strip().lower().replace("°", "") != canonical_units[channel]:
                raise HTTPException(422, f"{channel} requires {canonical_units[channel]}")
        with lock:
            expire()
            previous = assets.get(sample.asset_id)
            if previous and sample.sequence != previous[0] + 1:
                raise HTTPException(409, "Sequence must advance by one")
            try:
                result = predict_reading(dict(sample.reading, timestamp=sample.timestamp.isoformat(),
                                               units=sample.units), asset_id=sample.asset_id,
                                         monitor=monitor, reference_timestamp=datetime.now(timezone.utc))
            except ValueError as err:
                raise HTTPException(422, str(err)) from err
            if not result["ml_available"]:
                raise HTTPException(422, result["message"])
            assets[sample.asset_id] = sample.sequence, clock()
            return result

    def deliver(event):
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.sendall(json.dumps(event).encode() + b"\n")
            with sock.makefile("rb") as stream:
                ack = json.loads(stream.readline(4096))
            return ack == {"ack": event["event_id"]}

    @app.post("/events/flush")
    def flush(events: list[Event]):
        for event in events:
            try:
                store.insert_event(event.model_dump(mode="json"))
            except BufferError as err:
                raise HTTPException(503, str(err)) from err
        return store.flush_forward(sink_fn=deliver)
    return app
