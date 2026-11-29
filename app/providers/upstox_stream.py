"""Optional live tick feed over the Upstox Market Data Feed V3 WebSocket (UPSTOX_WEBSOCKET_ENABLED=true).

Docs: https://upstox.com/developer/api-documentation/v3/get-market-data-feed
      https://upstox.com/developer/api-documentation/get-market-data-feed-authorize-v3
Flow: GET /v3/feed/market-data-feed/authorize (Bearer token) -> data.authorized_redirect_uri, a single-use
wss:// URL carrying its own one-time code. Connect to it, send a BINARY frame containing JSON
{"guid","method":"sub","data":{"mode","instrumentKeys"}}; frames back are protobuf FeedResponse messages.
Modes: ltpc | option_greeks | full | full_d30 (full_d30 needs Upstox Plus). Limits (normal plan): 2
connections per user; LTPC 5000 keys, Option Greeks 3000, Full 2000 (combined limits lower).

Decoding uses the protobuf module shipped in the official SDK (`pip install upstox-python-sdk`,
module upstox_client.feeder.proto.MarketDataFeedV3_pb2). We deliberately do NOT use the SDK's
MarketDataStreamerV3 connection code: in SDK 2.31.0 it opens the socket with TLS certificate
verification disabled (ssl.CERT_NONE) while sending the Bearer token. This module uses the `websockets`
library with normal certificate verification.

Ticks are display-only (live LTP / OI / IV / greeks in the API). Strategy signals stay on closed 5m
candles from REST, so they remain deterministic between refreshes.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

VALID_MODES = ("ltpc", "option_greeks", "full", "full_d30")


def load_proto():
    try:
        from upstox_client.feeder.proto import MarketDataFeedV3_pb2  # type: ignore
        from google.protobuf import json_format  # type: ignore
        return MarketDataFeedV3_pb2, json_format
    except Exception:
        return None, None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_feed_dict(msg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Flatten a decoded FeedResponse (MessageToDict, camelCase) to {instrument_key: tick}."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, feed in (msg.get("feeds") or {}).items():
        t: Dict[str, Any] = {}
        node = feed.get("ltpc")
        ff = feed.get("fullFeed") or {}
        body = ff.get("marketFF") or ff.get("indexFF") or feed.get("firstLevelWithGreeks") or {}
        node = node or body.get("ltpc") or {}
        if node:
            t["ltp"], t["cp"] = _f(node.get("ltp")), _f(node.get("cp"))
            if node.get("ltt"):
                t["ltt_ms"] = int(node["ltt"])
        for k_src, k_dst in (("oi", "oi"), ("iv", "iv"), ("vtt", "volume"), ("atp", "atp")):
            if body.get(k_src) is not None:
                t[k_dst] = _f(body[k_src])
        g = body.get("optionGreeks")
        if g:
            t["greeks"] = {k: _f(v) for k, v in g.items()}
        fd = body.get("firstDepth")
        if fd:
            t["bid"], t["ask"] = _f(fd.get("bidP")), _f(fd.get("askP"))
        ml = (body.get("marketLevel") or {}).get("bidAskQuote")
        if ml:
            t["bid"], t["ask"] = _f(ml[0].get("bidP")), _f(ml[0].get("askP"))
            t["depth_levels"] = len(ml)
        if t:
            t["mode"] = feed.get("requestMode")
            out[key] = t
    return out


class UpstoxLiveFeed:
    def __init__(self, authorize: Callable[[], str], subscriptions: Dict[str, List[str]],
                 reconnect_seconds: float = 5.0, connect: Optional[Callable] = None):
        """authorize() returns a fresh single-use wss URL; subscriptions maps mode -> instrument keys."""
        self.authorize = authorize
        self.subscriptions = {m: list(dict.fromkeys(k)) for m, k in subscriptions.items() if k and m in VALID_MODES}
        self.reconnect_seconds = reconnect_seconds
        self._connect = connect
        self.ticks: Dict[str, Dict[str, Any]] = {}
        self.market_status: Dict[str, str] = {}
        self.state = "stopped"
        self.last_error: Optional[str] = None
        self.messages = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self.pb, self.json_format = load_proto()

    def available(self) -> Optional[str]:
        if self.pb is None:
            return "protobuf decoder missing: pip install upstox-python-sdk"
        return None

    def start(self):
        why = self.available()
        if why:
            self.state, self.last_error = "unavailable", why
            log.warning("Upstox WebSocket feed disabled: %s", why)
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="upstox-ws", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self.ticks.items()}

    def status(self) -> Dict[str, Any]:
        return {"state": self.state, "last_error": self.last_error, "messages": self.messages,
                "keys": {m: len(k) for m, k in self.subscriptions.items()}, "ticks_cached": len(self.ticks),
                "segment_status": self.market_status}

    def handle_binary(self, data: bytes) -> None:
        msg = self.json_format.MessageToDict(self.pb.FeedResponse.FromString(data))
        self.messages += 1
        if msg.get("type") == "market_info":
            self.market_status = (msg.get("marketInfo") or {}).get("segmentStatus") or {}
            return
        parsed = parse_feed_dict(msg)
        now = time.time()
        with self._lock:
            for k, t in parsed.items():
                t["received_at"] = now
                self.ticks.setdefault(k, {}).update(t)

    def _run(self):
        from websockets.sync.client import connect as ws_connect   # TLS verification on by default
        connect = self._connect or ws_connect
        while not self._stop.is_set():
            try:
                self.state = "connecting"
                url = self.authorize()          # REST call; Bearer token stays in the HTTPS header only
                with connect(url, max_size=None, open_timeout=15) as ws:
                    self.state, self.last_error = "connected", None
                    for mode, keys in self.subscriptions.items():
                        for i in range(0, len(keys), 500):
                            req = {"guid": uuid.uuid4().hex[:20], "method": "sub",
                                   "data": {"mode": mode, "instrumentKeys": keys[i:i + 500]}}
                            ws.send(json.dumps(req).encode())        # docs: binary frame, not text
                    while not self._stop.is_set():
                        try:
                            data = ws.recv(timeout=30)
                        except TimeoutError:
                            continue
                        if isinstance(data, (bytes, bytearray)):
                            self.handle_binary(bytes(data))
            except Exception as exc:
                self.state = "reconnecting"
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                log.warning("Upstox WebSocket: %s; reconnecting in %.0fs", self.last_error, self.reconnect_seconds)
                self._stop.wait(self.reconnect_seconds)
        self.state = "stopped"
