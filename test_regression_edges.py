import asyncio
import unittest
from unittest.mock import patch

import httpx

from app.compiler import CompilationError, compile_rule_deterministic
from app.main import app
from night_watch_regression import ACK, login, rule, ruleset, start, transfer


class RegressionEdgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False
        )
        self.addAsyncCleanup(self.client.aclose)

    async def post(self, session_id, event):
        response = await self.client.post("/decide", json={"session_id": session_id, **event})
        return response.status_code, response.json()

    async def test_failed_start_uses_configured_default(self):
        session_id = "S-FORCED-COMPILATION-FAILURE"
        rules = ruleset(rule("the amount is at least 100"), default="HOLD", reason="MULE_ACTIVITY")
        initial = start(1000, rules=rules)
        failure = (422, {"error": "COMPILATION_FAILED"})

        with patch("app.engine.compile_ruleset", side_effect=CompilationError("forced test failure")):
            self.assertEqual(await self.post(session_id, initial), failure)
        self.assertEqual(await self.post(session_id, initial), failure)

        status, body = await self.post(session_id, transfer(2, 50))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "HOLD")
        self.assertEqual(body["reason_codes"], ["MULE_ACTIVITY"])
        self.assertEqual(body["matched_rules"], [])
        self.assertEqual(body["balance_after"], 950)

    async def test_invalid_buffered_timestamp_leaves_sequence_available(self):
        session_id = "S-BUFFERED-TIMESTAMP"
        self.assertEqual(await self.post(session_id, start(1000)), (200, ACK))
        invalid = login(3, 9)

        async with asyncio.TaskGroup() as tasks:
            buffered = tasks.create_task(self.post(session_id, invalid))
            duplicate = tasks.create_task(self.post(session_id, invalid))
            later = tasks.create_task(self.post(session_id, login(4, 12)))
            await asyncio.sleep(0)

            self.assertEqual(await self.post(session_id, login(2, 10)), (200, ACK))
            invalid_field = (400, {"error": "INVALID_FIELD"})
            self.assertEqual(await asyncio.wait_for(buffered, 1), invalid_field)
            self.assertEqual(await asyncio.wait_for(duplicate, 1), invalid_field)
            self.assertFalse(later.done())
            self.assertEqual(await self.post(session_id, login(3, 11)), (200, ACK))
            self.assertEqual(await asyncio.wait_for(later, 1), (200, ACK))


class CompilerEdgeTests(unittest.TestCase):
    def test_failed_login_elapsed_time_and_count_use_different_keywords(self):
        elapsed = compile_rule_deterministic(rule("the customer last failed to log in 35 minutes ago or less"))
        supported = compile_rule_deterministic(rule(
            "the number of earlier failed logins by the same customer in the 45 minutes before this event is at least 2"
        ))
        unsupported = compile_rule_deterministic(rule(
            "the number of earlier failed logins by the same customer in the 35 minutes before this event is missing or null"
        ))
        self.assertEqual(elapsed["when"], {"fact": "f.mins_since_fail", "op": "lte", "value": 35})
        self.assertEqual(supported["when"], {"fact": "f.failed_logins_45m", "op": "gte", "value": 2})
        self.assertEqual(unsupported["when"], {"fact": "unknown.undefined_fact", "op": "is_missing", "value": None})


if __name__ == "__main__":
    unittest.main()
