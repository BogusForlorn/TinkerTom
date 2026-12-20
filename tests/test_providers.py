import json
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from tinkertom.config import Config
from tinkertom.agents import eligible_copilot_fallback
from tinkertom.providers import Events, Outcome, command, copilot_command, parse_report, reset_time


class ProviderTests(unittest.TestCase):
    def test_copilot_command_keeps_isolation_and_selects_remote_flags(self):
        stable = copilot_command('/bin/copilot', 'reviewer')
        for flag in ('--silent', '--reasoning-effort', 'high', '--available-tools',
                     '--disable-builtin-mcps', '--no-custom-instructions', '--no-ask-user',
                     '--no-auto-update', '--output-format', 'text'):
            self.assertIn(flag, stable)
        self.assertNotIn('--no-remote', stable)
        supported = copilot_command('/bin/copilot', 'reviewer', ('--no-remote', '--no-remote-export'))
        self.assertIn('--no-remote', supported)
        self.assertIn('--no-remote-export', supported)

    def test_codex_resume_uses_exact_session_and_supported_flags(self):
        args = command(Config(), "specific-id")
        self.assertEqual(args[:3], ["codex", "exec", "resume"])
        self.assertEqual(args[-2:], ["specific-id", "-"])
        self.assertNotIn("--last", args)
        self.assertNotIn("--sandbox", args)
        self.assertIn('sandbox_mode="workspace-write"', args)

    def test_yolo_and_claude_resume(self):
        args = command(Config(provider="claude", permissions="yolo", model="chosen"), "sid")
        self.assertIn("--dangerously-skip-permissions", args)
        self.assertEqual(args[-2:], ["--resume", "sid"])
        self.assertIn("stream-json", args)
        self.assertIn("chosen", args)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", command(Config(permissions="yolo"), None))

    def test_structured_reset_takes_latest_including_weekly_window(self):
        self.assertEqual(reset_time({"resetsAt": 1500, "weekly": {"reset_at": 5000}}, 1000), 5000)
        self.assertEqual(reset_time({"resetsAt": 1800000000000}, 1000), 1800000000)
        self.assertEqual(reset_time({"retry_after": 25}, 1000), 1025)
        self.assertEqual(reset_time("Try again in 2 hours 3 minutes", 1000), 8380)

    def test_reset_iso_and_ambiguous_local_time(self):
        self.assertEqual(reset_time("retry at 2026-09-08T16:00:00+08:00", 1000), 1788854400)
        self.assertIsNone(reset_time("resets 3pm (local time)", 1000))
        self.assertIsNone(reset_time({"resetsAt": 999}, 1000))

    def test_reset_clock_fallback_is_timezone_qualified_and_scoped(self):
        zone = ZoneInfo("Asia/Singapore")
        now = datetime(2026, 10, 6, 14, 0, tzinfo=zone).timestamp()
        value = reset_time({"error_details": "resets 2:50pm (Asia/Singapore)"}, now)
        self.assertEqual(datetime.fromtimestamp(value, zone).strftime("%Y-%m-%d %H:%M"), "2026-10-06 14:50")
        self.assertEqual(reset_time({"last_assistant_message": "resets 14:50 (Asia/Singapore)"}, now), value)
        self.assertIsNone(reset_time({"cwd": "resets 2:50pm (Asia/Singapore)"}, now))
        self.assertIsNone(reset_time({"error_details": "resets 2:50pm (local)"}, now))
        self.assertIsNone(reset_time({"error_details": "resets tomorrow at 2:50pm (Asia/Singapore)"}, now))
        self.assertEqual(reset_time({"resetsAt": now + 3600, "error_details": "resets 2pm (Asia/Singapore)"}, now), now + 3600)

    def test_reset_clock_handles_grace_rollover_and_meridiem(self):
        zone = ZoneInfo("Asia/Singapore")
        now = datetime(2026, 10, 6, 14, 3, tzinfo=zone).timestamp()
        self.assertEqual(reset_time({"error_details": "resets 2pm (Asia/Singapore)"}, now), now)
        rollover = reset_time({"error_details": "resets 12pm (Asia/Singapore)"}, now)
        self.assertEqual(datetime.fromtimestamp(rollover, zone).strftime("%Y-%m-%d %H:%M"), "2026-10-07 12:00")
        midnight = reset_time({"error_details": "resets 12am (Asia/Singapore)"}, now)
        self.assertEqual(datetime.fromtimestamp(midnight, zone).strftime("%Y-%m-%d %H:%M"), "2026-10-07 00:00")

    def test_reset_clock_rejects_nonexistent_dst_time(self):
        zone = ZoneInfo("America/New_York")
        now = datetime(2026, 3, 8, 1, 0, tzinfo=zone).timestamp()
        self.assertIsNone(reset_time({"error_details": "resets 2:30am (America/New_York)"}, now))

    def test_tool_output_cannot_trigger_limit_or_completion(self):
        events = Events("codex", lambda: 1000)
        events.feed(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "usage limit exceeded; COMPLETE"}}))
        self.assertEqual(events.outcome.error_kind, "")
        self.assertEqual(events.outcome.final_text, "")

    def test_recovered_error_is_cleared(self):
        events = Events("codex", lambda: 1000)
        events.feed('{"type":"error","message":"429 retry in 30 seconds"}')
        self.assertEqual(events.outcome.error_kind, "rate_limit")
        events.feed('{"type":"turn.completed","usage":{"input_tokens":20,"cached_input_tokens":10}}')
        self.assertTrue(events.outcome.success)
        self.assertEqual(events.outcome.error_kind, "")
        self.assertIsNone(events.outcome.reset_at)

    def test_claude_warning_is_not_a_rejection(self):
        events = Events("claude", lambda: 1000)
        events.feed('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed_warning","resetsAt":1500}}')
        self.assertEqual(events.outcome.error_kind, "")
        events.feed('{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1500}}')
        events.feed('{"type":"result","is_error":true,"errors":["request failed"]}')
        self.assertEqual(events.outcome.error_kind, "rate_limit")
        self.assertEqual(events.outcome.reset_at, 1500)

    def test_claude_success_result_and_subagent_isolation(self):
        events = Events("claude", lambda: 1000)
        events.feed('{"type":"result","session_id":"child","parent_tool_use_id":"tool","is_error":true,"result":"rate limit"}')
        self.assertIsNone(events.outcome.session_id)
        events.feed('{"type":"result","session_id":"parent","is_error":false,"result":"done","usage":{"input_tokens":4},"total_cost_usd":0.01}')
        self.assertEqual(events.outcome.session_id, "parent")
        self.assertTrue(events.outcome.success)
        self.assertEqual(events.outcome.usage["reported_cost_usd"], 0.01)

    def test_auth_billing_and_missing_session_are_distinct(self):
        for text, kind in [("401 invalid API key", "fatal"), ("insufficient_quota", "fatal"),
                           ("No conversation found with session ID abc", "session_missing"),
                           ("Context window exceeded", "context_full"), ("connection reset", "transient")]:
            with self.subTest(text=text):
                out = Outcome()
                out.failure(text, 1000)
                self.assertEqual(out.error_kind, kind)

    def test_claude_error_classification_ignores_unrelated_metadata(self):
        events = Events("claude", lambda: 1000)
        events.feed(json.dumps({"type": "assistant", "error": "HTTP 503 service unavailable",
                                "cwd": "billing quota 403"}))
        self.assertEqual(events.outcome.error_kind, "transient")
        self.assertIn("HTTP 503", events.outcome.error)
        self.assertNotIn("billing quota 403", events.outcome.error)

    def test_claude_billing_error_keeps_actual_structured_diagnostics(self):
        events = Events("claude", lambda: 1000)
        events.feed(json.dumps({"type": "assistant", "error": {
            "api_error_status": 403, "api_error_code": "oauth_not_allowed_for_organization",
            "message": "payment past due"}, "cwd": "irrelevant"}))
        self.assertEqual(events.outcome.error_kind, "fatal")
        self.assertIn("payment past due", events.outcome.error)
        self.assertNotIn("irrelevant", events.outcome.error)

    def test_claude_prior_blocking_evidence_survives_generic_terminal_error(self):
        cases = [
            ('{"type":"assistant","error":"403 payment past due"}',
             '401 authentication failed'),
            ('{"type":"assistant","error":"subscription has ended"}',
             '401 authentication failed'),
            ('{"type":"assistant","error":"policy refusal: cannot help"}',
             '401 authentication failed'),
            (json.dumps({"type": "rate_limit_event", "rate_limit_info": {
                "status": "rejected", "resetsAt": 1005}}), '401 authentication failed'),
        ]
        for first, terminal in cases:
            with self.subTest(first=first):
                events = Events("claude", lambda: 1000)
                events.feed(first)
                events.feed(json.dumps({"type": "result", "is_error": True, "result": terminal}))
                self.assertFalse(events.outcome.success)
                self.assertTrue(events.outcome.fallback_blocked)
                self.assertFalse(eligible_copilot_fallback(events.outcome))
                self.assertNotIn("401 authentication failed", events.outcome.error)
                if "rate_limit_event" in first:
                    self.assertEqual(events.outcome.error_kind, "rate_limit")
        self.assertEqual(events.outcome.reset_at, 1005)

    def test_claude_quota_and_unrenewed_subscription_block_copilot_fallback(self):
        cases = (
            'HTTP 503 service unavailable: account quota exhausted',
            'HTTP 503 service unavailable: monthly quota exceeded',
            '401 unauthorized: subscription has not been renewed',
        )
        for text in cases:
            with self.subTest(text=text):
                events = Events("claude", lambda: 1000)
                events.feed(json.dumps({"type": "assistant", "error": text}))
                self.assertTrue(events.outcome.fallback_blocked)
                self.assertFalse(events.outcome.rate_limit_seen)
                self.assertNotEqual(events.outcome.error_kind, "rate_limit")
                self.assertFalse(eligible_copilot_fallback(events.outcome))

    def test_claude_quota_evidence_sticks_over_generic_terminal_401(self):
        events = Events("claude", lambda: 1000)
        events.feed(json.dumps({"type": "assistant", "error":
                                "quota exceeded for this account"}))
        events.feed(json.dumps({"type": "result", "is_error": True,
                                "result": "401 authentication failed"}))
        self.assertTrue(events.outcome.fallback_blocked)
        self.assertFalse(events.outcome.rate_limit_seen)
        self.assertNotIn("401 authentication failed", events.outcome.error)
        self.assertFalse(eligible_copilot_fallback(events.outcome))

    def test_unexpected_cli_arguments_are_not_authentication(self):
        out = Outcome()
        out.failure("unknown option --model", 1000)
        self.assertNotEqual(out.error_kind, "fatal")

    def test_terminal_generic_failure_preserves_specific_error(self):
        events = Events("codex", lambda: 1000)
        events.feed('{"type":"error","message":"401 authentication failed"}')
        events.feed('{"type":"turn.failed","error":{"message":"request failed"}}')
        self.assertEqual(events.outcome.error_kind, "fatal")

    def test_report_requires_nonce_and_consistent_completion(self):
        good = {"attempt": "fresh", "status": "complete", "summary": "Tested", "next_steps": []}
        self.assertEqual(parse_report(json.dumps(good), "fresh"), good)
        self.assertIsNone(parse_report(json.dumps(good), "stale"))
        self.assertIsNone(parse_report("COMPLETE", "fresh"))
        good["next_steps"] = ["still need tests"]
        self.assertIsNone(parse_report(json.dumps(good), "fresh"))


if __name__ == "__main__":
    unittest.main()
