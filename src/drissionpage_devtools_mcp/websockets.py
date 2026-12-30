"""Deterministic WebSocket fingerprint grouping with stable original frame IDs."""
from __future__ import annotations


def group_id(index: int) -> str:
    result = ""
    while True:
        result = chr(65 + index % 26) + result
        index = index // 26 - 1
        if index < 0:
            return result


def analyze(frames: list[dict], wsid: int, url: str) -> dict:
    buckets: dict[tuple, dict] = {}
    for frame in frames:
        size = frame["size"]
        category = next((name for boundary, name in ((32, "tiny"), (128, "small"), (512, "medium"), (2048, "large"))
                         if size < boundary), "xlarge")
        key = (frame["direction"], frame["head4B"], category)
        bucket = buckets.setdefault(key, {"direction": key[0], "head4B": key[1], "sizeCategory": key[2],
                                          "indices": [], "minSize": size, "maxSize": size})
        bucket["indices"].append(frame["frameIndex"])
        bucket["minSize"] = min(bucket["minSize"], size)
        bucket["maxSize"] = max(bucket["maxSize"], size)
    groups = []
    for i, bucket in enumerate(sorted(buckets.values(), key=lambda b: -len(b["indices"]))):
        head = bucket["head4B"]
        hint = "Gzip" if head.startswith("1f8b") else "Zstd" if head == "28b52ffd" else "JSON" if head.startswith(("7b", "5b")) else "-"
        if hint == "-" and head.startswith(("08", "0a", "10", "12", "18", "1a", "20", "22")):
            hint = "Protobuf (heuristic)"
        groups.append({**bucket, "id": group_id(i), "count": len(bucket["indices"]),
                       "sampleIndices": bucket["indices"][:3], "hint": hint})
    return {"wsid": wsid, "url": url, "totalFrames": len(frames),
            "sentCount": sum(f["direction"] == "sent" for f in frames),
            "receivedCount": sum(f["direction"] == "received" for f in frames),
            "durationMs": frames[-1]["timestamp"] - frames[0]["timestamp"] if frames else 0,
            "groups": groups}
