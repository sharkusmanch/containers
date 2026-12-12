"""Request helpers shared by the API and contract tests."""

W = lambda n, untitled=(): [{"key": str(i), "title": "" if i in untitled else f"Game {i}", "kind": "game", "fields": {"appid": i}} for i in range(n)]
def put(client, sid, hdr, generation, entries, **kw):
    body = {"generation": generation, "attempt_at": kw.pop("attempt_at", generation),
            "completeness": kw.pop("completeness", {"proof": "ids", "expected": len(entries)}), "entries": entries, **kw}
    return client.put(f"/v1/sources/{sid}/snapshot", json=body, headers=hdr)
