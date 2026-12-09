import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import agent_notify as notify

NOW = 1796780000
RESET = NOW + 4000
RULE = {"id": "guard", "remaining": [10, 3], "actions": ["pushover"]}
SETTINGS = {"rules": [RULE]}
POOL = notify.usage_digest("codex", "account123", "user123")


def sample(used, offset, reset=RESET, source="codex_rollout"):
    return notify.UsageObservation("codex", POOL, "codex", "weekly",
                                   10080, used, reset, NOW + offset, source)


def response(used=98, reset=RESET):
    return {"accountId": "account123", "rateLimitsByLimitId": {
        "codex": {"limitId": "codex", "primary": {
            "usedPercent": used, "windowDurationMins": 10080, "resetsAt": reset}},
        "other": {"limitId": "other", "secondary": {
            "usedPercent": 8, "windowDurationMins": 300, "resetsAt": reset}},
    }}


class AllowanceTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": temp}))
        self.addCleanup(os.umask, os.umask(0o077))
        self.config = self.root / "config.json"
        self.config.write_text('{"usage": {}}')

    def put(self, obs, settings=SETTINGS, now=None):
        with notify.usage_db() as db:
            return notify.record_usage(db, [obs], settings, self.config,
                                       obs.observed_at if now is None else now)

    def state(self):
        with notify.usage_db(readonly=True) as db:
            row = db.execute("SELECT * FROM windows").fetchone()
            jobs = [json.loads(r[0]) for r in db.execute("SELECT event FROM actions ORDER BY id")]
            return row, jobs

    def test_three_percent_reproducer_both_source_orders_and_restart(self):
        self.assertFalse(self.put(sample(81, 1)))
        self.assertFalse(self.put(sample(81, 2, RESET + 1)))
        self.assertTrue(self.put(sample(97, 3)))
        self.assertFalse(self.put(sample(98, 4, RESET + 1, "codex_app_server")))
        self.assertFalse(self.put(sample(99, 2.5)))
        row, jobs = self.state()
        self.assertEqual((row["period"], row["reset"]), (1, RESET))
        self.assertEqual(json.loads(row["snapshot"])["remaining_percent"], 2)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["matches"][0]["remaining"], [10, 3])

    def test_legacy_split_preserves_firings_and_recovers(self):
        scope = notify.usage_digest("codex", POOL, "codex", "weekly")
        obs = sample(91, 2, RESET + 1)
        with notify.usage_db() as db, db:
            db.execute("INSERT INTO windows VALUES(?,?,?,?,?)",
                       (scope, json.dumps(obs.metadata()), obs.observed_at, 6, RESET + 1))
            db.executemany("INSERT INTO resets VALUES(?,?)", [(scope, RESET), (scope, RESET + 1)])
            db.execute("INSERT INTO fired VALUES(?,?,?,?)", (scope, 5, "guard", 10))
        self.assertTrue(self.put(sample(97, 3)))
        self.assertFalse(self.put(sample(97.1, 4, RESET + 1)))
        row, jobs = self.state()
        self.assertEqual((row["period"], row["reset"]), (6, RESET + 1))
        self.assertEqual(jobs[0]["matches"][0]["remaining"], [3])
        self.assertEqual(len(jobs), 1)

    def test_anchored_drift_and_earlier_reset_needs_usage_drop(self):
        self.put(sample(95, 0))
        for i in range(1, 12):
            self.put(sample(95, i, RESET + i))
        self.assertEqual(self.state()[0]["reset"], RESET)
        self.assertFalse(self.put(sample(96, 14, RESET - 2000)))
        self.assertFalse(self.put(sample(2, 15, RESET - 2000)))
        self.assertTrue(self.put(sample(98, 16, RESET - 2000)))
        self.assertFalse(self.put(sample(99, 17, RESET + 1)))
        row, jobs = self.state()
        self.assertEqual((row["period"], row["reset"]), (2, RESET - 2000))
        self.assertEqual(len(jobs), 2)
        later = (RESET - 2000) - NOW + 1
        self.assertTrue(self.put(sample(98, later, RESET + 10000)))
        self.assertEqual(self.state()[0]["period"], 3)

    def test_active_precision_and_out_of_order_observations(self):
        self.assertTrue(self.put(sample(95, 1)))
        self.assertFalse(self.put(sample(97, 3, RESET, "codex_app_server")))
        self.assertFalse(self.put(sample(98, 2)))
        self.assertFalse(self.put(sample(96.4, 4)))
        self.assertTrue(self.put(sample(97.1, 5)))
        self.assertFalse(self.put(sample(97, 6, RESET + 1, "codex_app_server")))
        row, jobs = self.state()
        self.assertEqual(json.loads(row["snapshot"])["source"], "codex_rollout")
        self.assertEqual([x["matches"][0]["remaining"] for x in jobs], [[10], [3]])

    def test_account_bucket_and_windows_match_passive(self):
        active = list(notify.codex_app_usage(response(), "account123", "user123", NOW))
        passive = list(notify.codex_usage(
            {"source": "cli", "creator_account_id": "account123", "creator_user_id": "user123"},
            {"type": "event_msg", "timestamp": "2026-12-09T03:40:33Z",
             "payload": {"type": "token_count", "rate_limits": {"limit_id": "codex",
                         "secondary": {"used_percent": 98, "window_minutes": 10080,
                                       "resets_at": RESET}}}},
        ))
        self.assertEqual((active[0].pool, active[0].bucket, active[0].window),
                         (passive[0].pool, passive[0].bucket, passive[0].window))
        self.assertEqual(active[1].window, "five_hour")
        self.assertNotEqual(active[0].pool, list(notify.codex_app_usage(
            response(), "different", "user123", NOW))[0].pool)
        for value in (None, True, "100", 110, 98.2):
            self.assertEqual([x.bucket for x in notify.codex_app_usage(
                response(value), "account123", "user123", NOW)], ["other"])
        invalid = response()
        invalid["rateLimitsByLimitId"]["codex"]["primary"]["resetsAt"] = "bad-reset"
        self.assertEqual([x.bucket for x in notify.codex_app_usage(
            invalid, "account123", "user123", NOW)], ["other"])
        with self.assertRaises(notify.AllowanceReadError):
            list(notify.codex_app_usage(response(), "account123", None, NOW))

    def test_unknown_identity_does_not_dual_fire(self):
        settings = {**SETTINGS, "active": {"mode": "when_rules"}}
        self.assertFalse(self.put(dataclasses.replace(sample(99, 0), verified_pool=False),
                                  settings))
        self.assertTrue(self.put(sample(99, 1), settings))
        self.assertEqual(len(self.state()[1]), 1)

    def test_modes_and_graceful_background_failures(self):
        self.assertFalse(notify.active_enabled({}))
        self.assertFalse(notify.active_enabled({"active": {"mode": "when_rules"}}))
        self.assertTrue(notify.active_enabled({**SETTINGS, "active": {"mode": "when_rules"}}))
        self.assertTrue(notify.active_enabled({"active": {"mode": "always"}}))
        poller = notify.ActiveAllowance(self.config, self.root)
        with patch.object(notify, "read_codex_allowance", side_effect=notify.AllowanceReadError(
                "account_query_failed")) as read:
            self.assertEqual(poller.poll({}), [])
            read.assert_not_called()
            options = {"active": {"mode": "always"}}
            self.assertEqual(poller.poll(options), [])
            end = time.monotonic() + 3
            while poller.running and time.monotonic() < end:
                poller.poll(options)
                time.sleep(0.01)
            self.assertFalse(poller.running)
            self.assertGreater(poller.next_due - time.monotonic(), 200)
            with notify.usage_db(readonly=True) as db:
                self.assertEqual(db.execute("SELECT error FROM active_reads").fetchone()[0],
                                 "account_query_failed")
            read.assert_called_once()

    def fake_server(self, mode):
        path = self.root / "fixture-codex"
        path.write_text(f"""#!/usr/bin/python3 -I
import json,sys
mode={mode!r}
for line in sys.stdin:
    req=json.loads(line)
    if 'id' not in req: continue
    method=req['method']
    response={{'id':req['id'],'result':{{}}}}
    if method=='account/read':
        response['result']={{'account':{{'type':'chatgpt'}},'userId':'user123',
                            'workspaceRouting':{{'chatgptAccountId':'account123'}}}}
    elif method=='account/rateLimits/read':
        response['result']={response(reset=None)!r}
        if mode=='error':
            response={{'id':req['id'],'error':{{'code':-32601,'message':'unavailable'}}}}
        elif mode=='unauthenticated':
            response={{'id':req['id'],'error':{{'code':-32600,'message':'authentication required'}}}}
        elif mode=='wrong_account': response['result']['accountId']='other'
        elif mode=='exit': raise SystemExit(5)
    elif method!='initialize': raise SystemExit(9)
    print(json.dumps(response),flush=True)
""")
        path.chmod(0o700)
        return str(path)

    def test_rpc_protocol_errors_and_read_only_refresh(self):
        result = notify.read_codex_allowance(self.root, {"codex_path": self.fake_server("ok")})
        self.assertEqual([x.bucket for x in result], ["codex", "other"])
        for mode, reason in (("error", "interface_unavailable"), ("wrong_account", "unverified_account"),
                             ("exit", "subprocess_exited"), ("unauthenticated", "authentication_required")):
            with self.assertRaisesRegex(notify.AllowanceReadError, reason):
                notify.read_codex_allowance(self.root, {"codex_path": self.fake_server(mode)})
        self.config.write_text(json.dumps({"usage": {"active": {
            "codex_path": self.fake_server("ok")}}}))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(notify.usage_refresh(self.config, self.root), 0)
        self.assertEqual(json.loads(output.getvalue())["measurement"], "read-only App Server query")
        self.assertFalse(notify.usage_db_path().exists())
