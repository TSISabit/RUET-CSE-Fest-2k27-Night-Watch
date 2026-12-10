import asyncio
import json
import httpx


async def run_tests(base_url: str = "http://127.0.0.1:8000"):
    async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
        # 1. Health check
        h = await client.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}, f"Health failed: {h.text}"
        print("[PASS] GET /health -> 200 {'status': 'ok'}")

        # 2. Replay Night_Watch_Night_0.json (including concurrent OOO wave)
        with open("Night_Watch_Night_0.json", "r", encoding="utf-8") as f:
            night0 = json.load(f)

        deliveries = night0["deliveries"]
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "ooo":
                # Collect contiguous OOO block and fire concurrently!
                block_id = d.get("block", 0)
                ooo_batch = []
                while (
                    i < len(deliveries)
                    and deliveries[i].get("wave") == "ooo"
                    and deliveries[i].get("block", 0) == block_id
                ):
                    ooo_batch.append(deliveries[i])
                    i += 1

                tasks = [client.post("/decide", json=item["event"]) for item in ooo_batch]
                responses = await asyncio.gather(*tasks)
                for item, resp in zip(ooo_batch, responses):
                    _verify_delivery(item, resp)
            else:
                resp = await client.post("/decide", json=d["event"])
                _verify_delivery(d, resp)
                i += 1

        # 3. Idempotency check (resend seq 6)
        seq6 = deliveries[5]["event"]
        dup_resp = await client.post("/decide", json=seq6)
        _verify_delivery(deliveries[5], dup_resp)
        print("[PASS] Idempotency duplicate delivery verified!")

        # 4. Validation error checks
        bad_json = await client.post("/decide", content="{bad", headers={"Content-Type": "application/json"})
        assert bad_json.status_code == 400 and bad_json.json() == {"error": "MALFORMED_JSON"}
        unknown_sess = await client.post(
            "/decide",
            json={
                "session_id": "NO-SUCH",
                "seq": 2,
                "type": "SESSION_END",
                "ts": "2026-12-10T23:00:00+06:00",
                "received_at": "2026-12-10T23:00:00+06:00",
            },
        )
        assert unknown_sess.status_code == 400 and unknown_sess.json() == {"error": "UNKNOWN_SESSION"}
        print("[PASS] Error responses (400) verified!")


def _verify_delivery(expected_item: dict, resp: httpx.Response):
    seq = expected_item["event"]["seq"]
    exp_status = expected_item["status"]
    exp_body = expected_item["body"]
    assert resp.status_code == exp_status, f"Seq {seq} status {resp.status_code} != {exp_status}: {resp.text}"
    got = resp.json()
    for k, v in exp_body.items():
        if k == "explanation":
            continue
        assert got.get(k) == v, f"Seq {seq} mismatch on '{k}': got {got.get(k)} != expected {v}"
    print(f"[PASS] Seq {seq} ({expected_item['event']['type']}) -> {resp.status_code} {got['decision']}")


if __name__ == "__main__":
    asyncio.run(run_tests())