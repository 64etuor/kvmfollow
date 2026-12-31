"""Measure queued clipboard payloads using isolated peers and no OS devices."""

import gc
import json
import socket
import tracemalloc

from kvmfollow.hub import Hub, Peer


def measure():
    hub = Hub("test")
    with socket.socket() as sock:
        peer = Peer("slow", sock, True)
        hub.clients[peer.name] = peer
        # No writer: the receiver cannot drain any queued messages.
        tracemalloc.start()
        for _ in range(8):
            hub.broadcast({"type": "clip", "image": "A" * 2_000_000})
        gc.collect()
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return {"queued_bytes": retained, "peak_bytes": peak, "frames": 8, "frame_bytes": 2000000}


if __name__ == "__main__":
    stats = measure()
    print(json.dumps(stats))
    raise SystemExit(int(stats["queued_bytes"] > 2_100_000 or stats["peak_bytes"] > 10_500_000))
