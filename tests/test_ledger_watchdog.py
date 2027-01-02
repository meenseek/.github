import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("watch", BASE / "scripts/ledger_watchdog.py")
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(v, "ROOT", self.root))
        self.enterContext(mock.patch.object(v, "WATCH", self.root))
        self.enterContext(mock.patch.object(v, "OPS", self.root))
        self.enterContext(mock.patch.object(v, "HOOKS", self.root / "hooks.json"))
        self.post = self.enterContext(mock.patch.object(v, "post", return_value=True))
        self.ctl = self.enterContext(mock.patch.object(v, "ctl", return_value=""))

    def test_disabled_watchdog_is_inert_even_if_invoked_directly(self):
        v.run()
        (self.root / ".state").mkdir()
        (self.root / ".state/ledger-runtime.json").touch()
        runtime = mock.MagicMock(standalone=lambda root: True)
        with mock.patch.dict("sys.modules", ledger_runtime=runtime):
            v.run()
        self.ctl.assert_not_called()
        self.post.assert_not_called()
        self.assertFalse((self.root / "health.json").exists())

    def test_repair_requires_both_reviewed_units_and_positive_readback(self):
        with mock.patch.object(v, "unit_ok", side_effect=[True, False]), \
                mock.patch.object(v, "raw_properties", return_value={}):
            state = {}
            v.check_recovery(state)
            self.assertEqual(set(state["incidents"]), {"timer","service"})
        self.ctl.assert_not_called()
        for after in (False, True):
            with mock.patch.object(v, "timer_ok", side_effect=[False, after]), \
                    mock.patch.object(v, "properties", return_value={"UnitFileState": "disabled","Result":"success"}):
                state = {}
                v.check_recovery(state)
                self.assertEqual("timer" in state["incidents"], not after)
            self.assertEqual(self.ctl.call_args_list[-2:], [mock.call("enable", v.TIMER), mock.call("restart", v.TIMER)])

    def test_service_inspection_uses_one_snapshot_and_never_flaps_timer(self):
        state = {}
        def queried(unit):
            if unit == v.SERVICE:
                raise OSError()
            return dict(ActiveState="active", UnitFileState="enabled", Result="success",
                        LastTriggerUSec="@"+str(int(time.time())))
        with mock.patch.object(v, "raw_properties", side_effect=queried) as show, \
                mock.patch.object(v, "unit_ok", return_value=True):
            for _ in range(4):
                v.check_recovery(state)
                v.deliver(self.root)
            self.assertEqual(show.call_args_list, [mock.call(v.TIMER),mock.call(v.SERVICE)]*4)
        self.assertEqual(set(state["incidents"]), {"service"})
        self.post.assert_called_once()
        self.ctl.assert_not_called()

    def test_frozen_active_timer_and_backlog(self):
        status = {"ActiveState": "active", "UnitFileState": "enabled", "Result": "success",
                  "LastTriggerUSec": "@" + str(int(time.time() - 300))}
        with mock.patch.object(v, "properties", return_value=status):
            self.assertFalse(v.timer_ok())
            status["LastTriggerUSec"] = "@" + str(int(time.time()))
            self.assertTrue(v.timer_ok())
            (self.root / "ledger-retry").mkdir()
            (self.root / "ledger-retry/held.json").touch()
            state = {"waiting": time.time() - 901}
            with mock.patch.object(v, "check_timer", return_value="ok"):
                v.check_recovery(state)
            self.assertIn("backlog", state["incidents"])

    def test_observer_exception_does_not_disable_delivery(self):
        with mock.patch.object(v, "check_recovery"), mock.patch.object(v, "endpoint"), \
                mock.patch.object(v, "observer", side_effect=ImportError("private")), mock.patch.object(v, "check_watch"):
            v.run_enabled()
            v.run_enabled()
        self.post.assert_called_once()
        self.assertNotIn("private", self.post.call_args.args[0])
        self.assertIn("원장 접근 실패", self.post.call_args.args[0])
        health = json.loads((self.root / "health.json").read_bytes())
        self.assertEqual(health["last_ledger_error"]["type"], "ImportError")
        self.assertNotIn("private", json.dumps(health))

    def test_history_and_current_share_recovery_but_a_new_live_failure_escalates_once(self):
        state = {"compatibility": {"historical_failures": ["child"], "signals": {}}}
        for failed in (False, False, True, True):
            if failed:
                state["compatibility"]["signals"]["child"] = {"failed": 1}
            v.observe_problems(state, "compatibility", ["child"])
            v.deliver(self.root)
            state = json.loads(json.dumps(state))
        self.assertEqual(self.post.call_count, 2)
        self.assertIn(v.NOTICES["compatibility-history"], self.post.call_args_list[0].args[0])
        self.assertIn(v.NOTICES["compatibility"], self.post.call_args_list[1].args[0])
        v.observe_problems(state, "compatibility", [])
        self.assertTrue((self.root / "compatibility-ok.pending").exists())
        state["compatibility"]["signals"] = {}
        v.observe_problems(state, "compatibility", ["child"])
        self.assertFalse((self.root / "compatibility-ok.pending").exists())

    def test_probe_exception_does_not_reopen_previously_reported_categories(self):
        state = {}
        state["compatibility"] = {"historical_failures": ["probe"]}
        v.observe_problems(state, "compatibility", ["child", "probe"])
        v.deliver(self.root)
        with mock.patch.dict("sys.modules", {"codex_compatibility": mock.Mock()}) as modules:
            modules["codex_compatibility"].check.side_effect = ValueError("private")
            for _ in range(2):
                problems = v.inspect_compatibility(None, None, state)
                v.observe_problems(state, "compatibility", problems)
                v.deliver(self.root)
        v.observe_problems(state, "compatibility", ["child", "probe"])
        v.deliver(self.root)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(state["compatibility_notified"], ["child", "probe"])

    def test_old_backlog_does_not_restart_a_healthy_recent_recovery(self):
        jobs = self.root / "ledger-retry"
        jobs.mkdir()
        (jobs / "a.json").touch()
        state = {"waiting_since": {"a": 1000}}
        status = dict(ActiveState="inactive", Result="success", ExecMainExitTimestamp="@1980")
        with mock.patch.object(v, "check_timer", return_value="ok"), \
                mock.patch.object(v, "properties", return_value=status), \
                mock.patch.object(v.time, "time", return_value=2000):
            v.check_recovery(state)
            self.ctl.assert_not_called()
            self.assertIn("backlog", state["incidents"])
            status["ExecMainExitTimestamp"] = "@1800"
            v.check_recovery(state)
            self.ctl.assert_called_once_with("start", "--no-block", v.SERVICE)
            status.update(Result="failed", ExecMainExitTimestamp="@1999")
            v.check_recovery(state)
            self.assertEqual(self.ctl.call_count, 2)
            self.assertIn("service", state["incidents"])

    def test_service_exception_is_one_incident_and_does_not_hide_overdue_jobs(self):
        folder = self.root / "ledger-retry"
        folder.mkdir()
        (folder / "first.json").touch()
        state = {}
        with mock.patch.object(v, "check_timer", return_value="ok"), \
                mock.patch.object(v, "properties", side_effect=OSError()) as status, \
                mock.patch.object(v.time, "time", return_value=1000) as clock:
            for at in (1000, 1060, 1120, 1901):
                clock.return_value = at
                v.check_recovery(state)
                v.deliver(self.root)
            self.assertEqual(self.post.call_count, 2)
            self.assertIn(v.NOTICES["service"], self.post.call_args_list[0].args[0])
            self.assertIn(v.NOTICES["backlog"], self.post.call_args_list[1].args[0])
            self.assertEqual(state["incidents"], {"service":1000, "backlog":1901})
            status.side_effect = None
            status.return_value = {"Result":"failed", "ActiveState":"inactive"}
            self.ctl.side_effect = OSError()
            v.check_recovery(state)
            self.assertEqual(state["incidents"], {"service":1000, "backlog":1901})
            self.assertFalse(list(self.root.glob("*.pending")))
            status.return_value = {"Result":"success", "ActiveState":"active"}
            v.check_recovery(state)
            self.assertEqual(set(state["incidents"]), {"backlog"})
            self.assertTrue((self.root / "service-ok.pending").is_file())

    def test_blocked_timer_preserves_distinct_deadlines_without_starting_service(self):
        folder = self.root / "ledger-retry"
        folder.mkdir()
        (folder / "first.json").touch()
        state = {}
        with mock.patch.object(v, "check_timer", side_effect=["blocked", OSError(), "blocked"]), \
                mock.patch.object(v, "properties", return_value={"Result":"success"}), \
                mock.patch.object(v.time, "time", return_value=1000) as clock:
            v.check_recovery(state)
            (folder / "second.json").touch()
            clock.return_value = 1800
            v.check_recovery(state)
            clock.return_value = 1901
            v.check_recovery(state)
        self.assertEqual(state["backlog_notified"], ["first"])
        self.assertEqual(state["waiting_since"], {"first":1000, "second":1800})
        self.ctl.assert_not_called()

    def test_ledger_diagnostic_is_local_and_survives_recovery(self):
        module, store = mock.Mock(), mock.MagicMock()
        module.WorkStore.return_value = store
        probe = mock.Mock(return_value=[])
        error = v.sqlite3.OperationalError("private")
        error.sqlite_errorcode = v.sqlite3.SQLITE_IOERR_READ
        error.sqlite_errorname = "private"
        with (mock.patch.object(v, "observer", return_value=(module, store)) as opening,
              mock.patch.object(v, "verify_hooks", return_value="ok") as hooks,
              mock.patch.object(v, "finish_handoffs", return_value=False) as handoff,
              mock.patch.object(v, "inspect_sources", return_value=False) as sources,
              mock.patch.object(v, "inspect_execution") as execution,
              mock.patch.dict("sys.modules", codex_compatibility=mock.Mock(check=probe)),
              mock.patch.object(v.time, "time", return_value=123)):
            for stage, step in (("observer", opening), ("hooks", hooks), ("write", store.connection),
                                ("handoff", handoff), ("sources", sources), ("execution", execution),
                                ("compatibility", probe)):
                with self.subTest(stage=stage):
                    state = {}
                    step.side_effect = error
                    v.inspect_ledger(state)
                    step.side_effect = None
                    self.assertIn("ledger", state["incidents"])
                    state = json.loads(json.dumps(state))
                    v.inspect_ledger(state)
                    self.assertNotIn("ledger", state["incidents"])
                    self.assertEqual(state["last_ledger_error"], dict(
                        at=123, stage=stage, type="OperationalError", sqlite_errorcode=v.sqlite3.SQLITE_IOERR_READ))
                    self.assertNotIn("private", json.dumps(state))
            opening.side_effect = PermissionError(13, "private", "private")
            v.inspect_ledger(state)
            self.assertEqual(state["last_ledger_error"], dict(at=123, stage="observer", type="PermissionError", errno=13))
            v.deliver(self.root)
            self.assertNotIn("private", self.post.call_args.args[0])

    def test_readonly_rollback_outside_compatibility_is_immediately_reported(self):
        error = v.sqlite3.OperationalError("private")
        error.sqlite_errorcode = v.sqlite3.SQLITE_READONLY_ROLLBACK
        with (mock.patch.object(v, "observer", side_effect=error) as opening,
              mock.patch.object(v.time, "sleep") as pause, mock.patch.object(v, "queue") as notice):
            v.inspect_ledger({})
        opening.assert_called_once()
        pause.assert_not_called()
        notice.assert_called_once_with(self.root, "ledger")

    def test_only_compatibility_readonly_rollback_retries_once_on_a_fresh_snapshot(self):
        def failure(code):
            error = v.sqlite3.OperationalError("private")
            error.sqlite_errorcode = code
            return error

        rollback = v.sqlite3.SQLITE_READONLY_ROLLBACK
        for first, second in ((rollback, None), (rollback, rollback), (rollback, v.sqlite3.SQLITE_IOERR),
                              (v.sqlite3.SQLITE_READONLY, None), (v.sqlite3.SQLITE_IOERR, None)):
            module, original, writer, fresh = mock.Mock(), mock.Mock(), mock.MagicMock(), mock.Mock()
            original.root = self.root
            module.DEFAULT_ROOT = self.root
            module.WorkStore.side_effect = [writer, fresh]
            state = {"compatibility": {"last_tick": 1}}

            def check(owner, snapshot, health, workspace, hooks):
                self.assertEqual(health["compatibility"], {"last_tick": 1})
                health["compatibility"]["last_tick"] = 2
                if snapshot is original:
                    raise failure(first)
                self.assertIs(snapshot, fresh)
                if second:
                    raise failure(second)
                return []

            with (self.subTest(first=first, second=second),
                  mock.patch.object(v, "observer", return_value=(module, original)),
                  mock.patch.object(v, "verify_hooks", return_value="ok"),
                  mock.patch.object(v, "finish_handoffs", return_value=False) as handoff,
                  mock.patch.object(v, "inspect_sources", return_value=False) as sources,
                  mock.patch.object(v, "inspect_execution") as execution,
                  mock.patch.object(v.time, "sleep") as pause, mock.patch.object(v, "queue") as notice,
                  mock.patch.dict("sys.modules", codex_compatibility=mock.Mock(check=check))):
                v.inspect_ledger(state)
                handoff.assert_called_once_with(writer)
                sources.assert_called_once()
                execution.assert_called_once()
                expected = [mock.call(self.root)]
                if first == rollback:
                    expected.append(mock.call(self.root, read_only=True))
                    pause.assert_called_once_with(0.05)
                else:
                    pause.assert_not_called()
                self.assertEqual(module.WorkStore.call_args_list, expected)
                self.assertEqual(state["last_ledger_error"]["stage"], "compatibility")
                self.assertEqual(state["last_ledger_error"]["sqlite_errorcode"], second or first)
                self.assertNotIn("private", json.dumps(state))
                if first == rollback and second is None:
                    notice.assert_not_called()
                    self.assertEqual(state["compatibility"]["last_tick"], 2)
                else:
                    notice.assert_called_once_with(self.root, "ledger")
                    self.assertEqual(state["compatibility"]["last_tick"], 1)

    def test_repeated_notifications_do_not_wake_retry_loop(self):
        self.assertTrue(v.queue(self.root, "review"))
        self.assertFalse(v.queue(self.root, "review"))
        self.assertTrue((self.root / "review.pending").exists())
        v.deliver(self.root)
        self.assertFalse(v.queue(self.root, "review"))
        self.assertFalse((self.root / "review.pending").exists())
        self.assertTrue(v.queue(self.root, "recovered"))

    def test_ack_required_persistent_retry_and_no_spam(self):
        self.post.side_effect = [False, True]
        v.queue(self.root, "hold")
        v.queue(self.root, "hold")
        v.deliver(self.root)
        self.assertTrue((self.root / "slack.failed").exists())
        self.assertTrue((self.root / "hold.pending").exists())
        v.deliver(self.root)
        self.assertIn("전송 지연", self.post.call_args.args[0])
        v.queue(self.root, "hold")
        v.deliver(self.root)
        self.assertEqual(self.post.call_count, 2)
        self.assertFalse((self.root / "slack.failed").exists())
        self.assertFalse(list(self.root.glob("*.pending")))

    def test_warning_precedes_recovery_during_offline_retry(self):
        self.post.side_effect = [False, True]
        v.queue(self.root, "record")
        v.deliver(self.root)
        v.queue(self.root, "recovered")
        v.deliver(self.root)
        message = self.post.call_args.args[0]
        self.assertLess(message.index(v.NOTICES["record"]), message.index(v.NOTICES["recovered"]))
        self.assertFalse(list(self.root.glob("*.pending")))

    def test_new_warning_during_delivery_survives_ack(self):
        v.queue(self.root, "review")
        def changed(_):
            v.queue(self.root, "review", transition=True)
            return True
        self.post.side_effect = changed
        v.deliver(self.root)
        self.assertTrue((self.root / "review.pending").exists())
        self.post.side_effect = None
        v.deliver(self.root)
        self.assertFalse((self.root / "review.pending").exists())

    def test_reopened_offline_batch_never_reports_stale_recovery(self):
        for stamp in (120, 180):
            with self.subTest(stamp=stamp), mock.patch.object(v.time, "time", return_value=100):
                for code, at in (("record", 60), ("recovered", 120), ("record", stamp)):
                    v.queue(self.root, code, transition=True)
                    v.os.utime(self.root / (code + ".pending"), (at, at))
                v.deliver(self.root)
                message = self.post.call_args.args[0]
                self.assertIn(v.NOTICES["record"], message)
                self.assertNotIn(v.NOTICES["recovered"], message)

    def test_reopened_incident_cancels_its_own_undelivered_all_clear(self):
        for code in ("source", "compatibility", "backlog", "assignment"):
            with self.subTest(code=code):
                state = {}
                self.post.side_effect = [True, False, True]
                v.observe_problems(state, code, ["first"])
                v.deliver(self.root)
                v.observe_problems(state, code, [])
                v.deliver(self.root)
                self.assertTrue((self.root / (code + "-ok.pending")).exists())
                v.queue(self.root, "timer-ok")
                v.observe_problems(state, code, ["new"])
                v.deliver(self.root)
                message = self.post.call_args.args[0]
                self.assertIn(v.NOTICES[code], message)
                self.assertIn(v.NOTICES["timer-ok"], message)
                self.assertNotIn(v.NOTICES[code + "-ok"], message)

    def test_parent_grace_holds_failed_all_clear_until_rechecked(self):
        state = {}
        self.post.side_effect = [True, False, True]
        v.observe_problems(state, "source", ["first"])
        v.deliver(self.root)
        v.observe_problems(state, "source", [])
        v.deliver(self.root)
        self.assertTrue((self.root / "source-ok.pending").exists())
        state.update(source_causes={"child": v.PARENT_PENDING}, nested_pending_since={"child": time.time()})
        v.observe_problems(state, "source", ["child"])
        v.deliver(self.root)
        self.assertEqual(self.post.call_count, 2)
        state = json.loads(json.dumps(state))
        state.update(source_causes={}, nested_pending_since={})
        v.observe_problems(state, "source", [])
        v.deliver(self.root)
        self.assertEqual(self.post.call_count, 3)
        self.assertIn(v.NOTICES["source-ok"], self.post.call_args.args[0])
        self.assertFalse(list(self.root.glob("*.pending")))

    def test_unchanged_execution_alerts_are_not_resent_after_restarts(self):
        start = 1_800_000_000
        for code in ("silent", "assignment"):
            with self.subTest(code=code), mock.patch.object(v.time, "time") as clock:
                self.post.reset_mock()
                state = {}
                clock.return_value = start
                v.observe(state, code, True)
                v.deliver(self.root)
                self.post.assert_called_once()
                for elapsed in (60, 3600, 86400):
                    clock.return_value = start + elapsed
                    state = json.loads(json.dumps(state))  # new invocation reloads health state
                    v.observe(state, code, True)
                    v.deliver(self.root)
                self.post.assert_called_once()
                v.observe(state, code, False)
                v.deliver(self.root)
                self.assertIn(v.NOTICES[code + "-ok"], self.post.call_args.args[0])
                clock.return_value += 60
                v.observe(state, code, True)
                v.deliver(self.root)
                self.assertIn(v.NOTICES[code], self.post.call_args.args[0])
                self.assertEqual(self.post.call_count, 3)

    def test_unacked_execution_alert_still_retries(self):
        state = {}
        self.post.side_effect = [False, True]
        v.observe(state, "silent", True)
        v.deliver(self.root)
        self.assertTrue((self.root / "silent.pending").exists())
        v.observe(state, "silent", True)
        v.deliver(self.root)
        self.assertEqual(self.post.call_count, 2)
        self.assertIn(v.NOTICES["silent"], self.post.call_args.args[0])
        self.assertFalse((self.root / "silent.pending").exists())

    def test_critical_ledger_alert_keeps_its_reminder(self):
        with mock.patch.object(v.time, "time") as clock:
            clock.return_value = 1_800_000_000
            state = {}
            v.observe(state, "ledger", True)
            v.deliver(self.root)
            clock.return_value += 3600
            v.observe(state, "ledger", True)
            v.deliver(self.root)
            self.assertEqual(self.post.call_count, 2)

    def test_slack_outage_recurrence_is_last_and_no_stale_success(self):
        state = {}
        v.observe(state, "ledger", True)
        v.observe(state, "ledger", False)
        time.sleep(.01)
        v.observe(state, "ledger", True)
        v.deliver(self.root)
        self.assertIn("원장 접근 실패", self.post.call_args.args[0].splitlines()[-1])

    def test_only_approved_origin_and_no_raw_user_text(self):
        with self.assertRaises(ValueError):
            v.queue(self.root, "raw input")
        directory = self.root / ".state"
        directory.mkdir()
        config = directory / "slack-alert-webhook.curl"
        config.write_text('url = "https://example.org/services/a/b/c"')
        config.chmod(0o600)
        with self.assertRaises(ValueError):
            v.endpoint()
        config.write_text('url = "https://hooks.slack.com/services/a/b/c"')
        self.assertEqual(v.endpoint(), "/services/a/b/c")
        config.chmod(0o644)
        with self.assertRaises(ValueError):
            v.endpoint()

    def test_no_hook_repair_without_reviewed_hash_and_cas(self):
        module = mock.Mock()
        store = mock.MagicMock()
        store.root = self.root
        v.HOOKS.write_bytes(b"{}")
        v.HOOKS.chmod(0o600)
        marker = self.root / "enabled.json"
        marker.write_text(json.dumps(dict(installation_subject="approved", hooks_sha256="exact")))
        module.verify_execution_installation.side_effect = [ValueError(), ValueError(), None]
        module.installation_subject.return_value = ({"hooks": {}}, {"subject_sha256": "other"})
        module.sha.return_value = "exact"
        module.canonical.return_value = '{"hooks":{}}'
        self.assertEqual(v.verify_hooks(module, store), "blocked")
        self.assertEqual(v.HOOKS.read_bytes(), b"{}")
        module.installation_subject.return_value[1]["subject_sha256"] = "approved"
        self.assertEqual(v.verify_hooks(module, store), "repaired")
        with self.assertRaises(ValueError):
            v.write(v.HOOKS, b"overwrite", expected=b"{}")
        self.assertEqual(v.HOOKS.read_bytes(), b'{"hooks":{}}\n')


@unittest.skipUnless((BASE.parent / "operations/llm_work.py").is_file(), "Requires the observer")
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(v, "ROOT", self.root))
        self.enterContext(mock.patch.object(v, "WATCH", self.root))
        spec = importlib.util.spec_from_file_location("observer_hook", BASE / "scripts/completion_hook.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        self.module, self.store = hook.measurement_store(self.root / "ledger")
        self.store.source_roots = [self.root]
        self.state = {"since": time.time() - 900}
        self.path = self.root / "2030/01/01/rollout-test-s.jsonl"
        self.path.parent.mkdir(parents=True)
        usage = dict.fromkeys(self.module.TOKEN_KEYS, 0)
        usage.update(input_tokens=3, total_tokens=3)
        rows = [("session_meta", dict(id="s")), ("event_msg", dict(type="task_started", turn_id="t")),
                ("token_usage_record", dict(session_id="s", response_id="response", turn_id="t",
                                            usage=usage, turn_token_usage=usage))]
        body = "".join(json.dumps(dict(type=k, timestamp="2030-01-01T00:00:00Z", payload=p)) + "\n" for k,p in rows)
        self.path.write_text(body)
        os.utime(self.path, (time.time() - 200,) * 2)

    def test_unseen_source_then_silent_missing_receipt_at_end_of_file(self):
        self.assertFalse(v.inspect_sources(self.module, self.store, self.state))
        with self.store.connection(write=True) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
            db.execute("DELETE FROM receipts")
        self.assertFalse(v.inspect_sources(self.module, self.store, self.state))
        self.assertFalse(v.inspect_sources(self.module, self.store, self.state))
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
        self.assertTrue((self.root / "replay.pending").exists())
        self.assertEqual(len(self.store.pending("s")["unbound"]), 1)

    def test_normal_growth_and_unrelated_bad_header_do_not_block_or_send_replay(self):
        bad = self.path.with_name("rollout-bad-x.jsonl")
        bad.write_bytes(b"broken")
        os.utime(bad, (time.time()-200,)*2)
        self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)
        self.assertFalse((self.root / "replay.pending").exists())
        with self.path.open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp="2030-01-01T00:02:00Z",
                                    payload=dict(type="task_complete", turn_id="t"))) + "\n")
        os.utime(self.path, (time.time()-200,)*2)
        self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
        self.assertFalse((self.root / "replay.pending").exists())

    def source_checks(self):
        failures = {}
        def sync(store, session, path, **kwargs):
            if session in failures:
                raise failures[session]
            return True

        self.enterContext(mock.patch.object(v, "catch_up", side_effect=sync))
        queued = self.enterContext(mock.patch.object(v, "queue"))
        for session in ("u", "v"):
            path = self.path.with_name(f"rollout-test-{session}.jsonl")
            path.write_text(self.path.read_text().replace('"s"', f'"{session}"'))
            os.utime(path, (time.time() - 200,) * 2)

        def check(**errors):
            failures.clear()
            failures.update(errors)
            self.state = json.loads(json.dumps(self.state))
            v.inspect_sources(self.module, self.store, self.state)
            v.observe_problems(self.state, "source", self.state["problems"])
            self.assertNotIn("private", json.dumps(self.state))
            return [call.args[1] for call in queued.call_args_list]
        return check

    def test_nested_failure_groups_only_matching_causes_and_keeps_path_checks(self):
        check = self.source_checks()
        mismatch = self.module.NestedReceiptError("private")
        other = ValueError("private")
        self.assertEqual(check(s=mismatch), ["source"])
        first = self.state["problems"][0]
        self.assertEqual(check(s=mismatch, u=mismatch), ["source"])
        self.assertEqual(len(self.state["problems"]), 2)
        self.assertEqual(check(u=mismatch), ["source"])
        self.assertNotIn(first, self.state["problems"])
        self.assertEqual(check(u=mismatch, v=other), ["source"] * 2)
        self.assertEqual(check(s=other, u=mismatch, v=other), ["source"] * 3)
        self.assertEqual(check(s=other, u=other, v=other), ["source"] * 4)
        self.assertEqual(check(s=mismatch), ["source"] * 5)
        self.assertEqual(check(), ["source"] * 5 + ["source-ok"])
        self.assertEqual(check(u=mismatch), ["source"] * 5 + ["source-ok", "source"])

    def test_pending_parent_waits_for_recheck_without_clearing_an_open_incident(self):
        check = self.source_checks()
        pending = self.module.NestedParentPending("private")
        mismatch = self.module.NestedReceiptError("private")
        start = time.time()
        with mock.patch.object(v.time, "time", return_value=start) as now:
            self.assertEqual(check(s=pending), [])
            self.assertEqual(check(), [])
            self.assertEqual(check(s=mismatch, u=pending), ["source"])
            now.return_value += 179
            self.assertEqual(check(u=pending), ["source"])
            now.return_value += 1
            self.assertEqual(check(u=pending), ["source"] * 2)
            self.assertEqual(check(u=pending, v=pending), ["source"] * 2)
            now.return_value += 180
            self.assertEqual(check(u=pending, v=pending), ["source"] * 2)
            self.assertEqual(len(self.state["problems"]), 2)
            self.assertEqual(check(v=mismatch), ["source"] * 3)
            self.assertEqual(check(), ["source"] * 3 + ["source-ok"])

    def test_existing_path_alert_is_not_resent_when_first_diagnosed(self):
        check = self.source_checks()
        key = v.hashlib.sha256(("append" + str(self.path)).encode()).hexdigest()
        self.state.update(incidents={"source": 123}, problems=[key], source_notified=[key])
        mismatch = self.module.NestedReceiptError("private")
        self.assertEqual(check(s=mismatch, u=mismatch), [])
        self.assertEqual(check(u=mismatch), [])
        self.assertEqual(check(), ["source-ok"])

    def test_pending_source_lost_before_registration_stays_open_until_verified(self):
        check = self.source_checks()
        pending = self.module.NestedParentPending("private")
        with mock.patch.object(v.time, "time", return_value=time.time()) as now:
            self.assertEqual(check(s=pending), [])
            parked = self.path.rename(self.root / "parked")
            now.return_value += 180
            self.assertEqual(check(), ["source"])
            self.assertEqual(len(self.state["problems"]), 1)
            self.assertEqual(check(u=pending), ["source"])
            parked.rename(self.path)
            self.assertEqual(check(u=pending), ["source"])
            now.return_value += 180
            self.assertEqual(check(u=pending), ["source"])
            self.assertEqual(check(), ["source", "source-ok"])
            self.assertFalse(self.state["nested_pending_since"])

    def test_audit_only_skips_a_verified_fragment(self):
        v.catch_up(self.store, "s", self.path)
        with self.store.connection() as db:
            source = dict(db.execute("SELECT * FROM sources WHERE session='s'").fetchone())
        raw = b'{"input":"token_usage_record\n'
        with self.path.open("ab") as stream:
            stream.write(raw)
        gap = dict(offset=source["offset"], sha256=v.hashlib.sha256(raw).hexdigest())
        source.update(offset=self.path.stat().st_size, data=json.dumps(dict(interrupted_tools=[gap])))
        since = v.dt.datetime.fromtimestamp(0, v.dt.timezone.utc)
        self.assertFalse(v.receipt_gap(self.store, source, since, self.module.MAX_SCAN))
        self.path.write_bytes(self.path.read_bytes().replace(raw, b'x' * (len(raw)-1) + b'\n'))
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            v.receipt_gap(self.store, source, since, self.module.MAX_SCAN)

    def test_unresolved_gap_survives_visit_to_an_unrelated_healthy_source(self):
        v.catch_up(self.store, "s", self.path)
        other = self.path.with_name("rollout-test-u.jsonl")
        other.write_text(self.path.read_text().replace('"s"', '"u"'))
        os.utime(other, (time.time() - 200,)*2)
        v.catch_up(self.store, "u", other)
        with mock.patch.object(self.module, "MAX_SCAN", 10), \
             mock.patch.object(v, "receipt_gap", side_effect=[True, False, True, False]) as checked:
            self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
            self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
            self.assertEqual([call.args[1]["session"] for call in checked.call_args_list], ["s","u","s"])
            self.assertFalse(v.inspect_sources(self.module, self.store, self.state))
            self.assertEqual(checked.call_count, 4)

    def test_review_covers_only_the_exact_pending_child_tail(self):
        parent = "p"
        meta = dict(type="session_meta", timestamp="2030-01-01T00:00:00Z",
                    payload=dict(id="s", parent_thread_id=parent))
        start = dict(type="event_msg", timestamp="2030-01-01T00:00:01Z", payload=dict(
            type="task_started", turn_id="child", turn_attribution=dict(turn_id="child", parent_turn_id="prior")))
        prefix = "".join(json.dumps(row) + "\n" for row in (meta, start)).encode()
        self.path.write_bytes(prefix + b"\0" * 17)
        self.store.sync("s", self.path, parent_session=parent)
        def inspect():
            return v.inspect_sources(self.module, self.store, self.state)
        self.assertFalse(inspect())
        self.assertEqual(self.state["reviewable"]["source"], [])
        os.utime(self.path, (time.time()-200,) * 2)
        self.assertTrue(inspect())
        self.assertEqual(len(self.state["reviewable"]["source"]), 1)
        self.state["reviewed"]["source"] = self.state["reviewable"]["source"]
        self.assertFalse(inspect())
        self.assertEqual(self.path.read_bytes(), prefix + b"\0" * 17)
        self.path.write_bytes(prefix + b"\0" * 16 + b"{")
        os.utime(self.path, (time.time()-200,) * 2)
        self.assertTrue(inspect())
        self.assertEqual(self.state["reviewed"]["source"], [])
        self.path.write_bytes(prefix + b"\0" * 17)
        os.utime(self.path, (time.time()-200,) * 2)
        self.assertTrue(inspect())
        self.state["reviewed"]["source"] = self.state["reviewable"]["source"]
        self.assertFalse(inspect())
        self.path.unlink()
        self.assertTrue(inspect())

    def test_missing_tail_waits_for_full_restore_and_announces_once(self):
        prefix = self.path.read_bytes()
        line = json.dumps(dict(type="event_msg", timestamp="2030-01-01T00:02:00Z",
                               payload=dict(type="task_complete", turn_id="t"))).encode() + b"\n"
        self.path.write_bytes(prefix + line[:17])
        self.store.sync("s", self.path)
        parked = self.path.rename(self.root / "parked")

        def inspect():
            v.inspect_sources(self.module, self.store, self.state)
            v.observe_problems(self.state, "source", self.state["problems"])

        with mock.patch.object(v, "queue") as notice:
            inspect()
            parked.rename(self.path)
            for suffix in (b"", line[:5], line[:17]):
                self.path.write_bytes(prefix + suffix)
                os.utime(self.path, (time.time() - 200,) * 2)
                inspect()
                self.assertTrue(self.state["problems"])
            notice.assert_called_once_with(self.root, "source")
            self.path.write_bytes(prefix + line)
            os.utime(self.path, (time.time() - 200,) * 2)
            inspect()
            inspect()
            self.assertFalse(self.state["problems"])
            self.assertEqual([c.args[1] for c in notice.call_args_list], ["source", "source-ok"])

    def check_recent_restore(self, *, replaced):
        prefix = self.path.read_bytes()
        full = prefix + b'{"type":"event_msg","timestamp":"2030-01-01T00:00:05Z","payload":{}}\n'
        tail = full[:len(prefix) + 17]
        self.path.write_bytes(tail)
        self.store.sync("s", self.path)
        if replaced:
            parked = self.path.rename(self.root / "parked")
            self.path.write_bytes(full)
        else:
            self.path.write_bytes(prefix[:-1])
        self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
        if replaced:
            parked.replace(self.path)
        self.path.write_bytes(tail)
        self.assertTrue(v.inspect_sources(self.module, self.store, self.state))
        self.path.write_bytes(full)
        os.utime(self.path, (time.time()-200,) * 2)
        self.assertFalse(v.inspect_sources(self.module, self.store, self.state))

    def test_recent_partial_restore_after_truncation_is_still_pending(self):
        self.check_recent_restore(replaced=False)

    def test_recent_partial_restore_after_replacement_is_still_pending(self):
        self.check_recent_restore(replaced=True)

    def test_previous_source_identity_must_be_preserved(self):
        v.catch_up(self.store, "s", self.path)
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_bytes(b"substitute")
        self.assertTrue(v.inspect_sources(self.module, self.store, self.state))

    def write_cron_rejection(self):
        at = self.module.stamp()
        attr = dict(turn_id="t", root_turn_id="t", turn_trigger="automation_cron_scheduled")
        rows = [("session_meta", dict(id="s", originator="Codex Desktop")),
                ("event_msg", dict(type="task_started", turn_id="t", root_turn_id="t", turn_attribution=attr)),
                ("response_item", dict(type="configuration_update", reasoning={"effort":"high"})),
                ("event_msg", dict(type="task_complete", turn_id="t", root_turn_id="t", last_agent_message=None,
                                   error={"codex_error_info":"usage_limit_exceeded"}))]
        self.path.write_text("".join(json.dumps(dict(type=k,timestamp=at,payload=p)) + "\n" for k,p in rows))
        self.store.sync("s", self.path)

    def test_quota_is_separate_from_verified_and_late_tool_restores_incidents(self):
        self.write_cron_rejection()
        with mock.patch.object(v.time, "time", return_value=time.time() + 1200):
            v.inspect_execution(self.store, self.state)
            self.assertEqual(self.state["quota_rejected"], 1)
            self.assertFalse(self.state.get("incidents"))
            with self.store.connection(write=True) as db:
                db.execute("INSERT INTO tool_events VALUES ('s','t','call','{}')")
            v.inspect_execution(self.store, self.state)
            self.assertEqual(self.state["quota_rejected"], 0)
            self.assertEqual(set(self.state["incidents"]), {"silent","assignment"})

    def test_proven_cron_rejection_survives_source_expiry_until_late_tool(self):
        self.write_cron_rejection()
        with mock.patch.object(v.time, "time", return_value=time.time() + 1200):
            v.inspect_execution(self.store, self.state)
            state = json.loads(json.dumps(self.state))
            self.path.unlink()
            for _ in range(2):
                v.inspect_execution(self.store, state)
                self.assertFalse(state["incidents"])
                self.assertEqual(state["quota_rejected"], 0)
            with self.store.connection(write=True) as db:
                db.execute("INSERT INTO tool_events VALUES ('s','t','call','{}')")
            v.inspect_execution(self.store, state)
            self.assertEqual(set(state["incidents"]), {"silent", "assignment"})
            self.assertFalse(state["quota_rejections"])

    def test_existing_cron_proof_reaches_compatibility_after_restart(self):
        import sys
        with mock.patch.object(sys, "path", [str(BASE.parent / "operations"), *sys.path]):
            import codex_compatibility as probe
        self.write_cron_rejection()
        (self.store.root / "enabled.json").write_text('{"installation_subject":"test"}')
        runtime = dict(since=self.state["since"], fingerprint="test", hooks_verified=9, cli="test", bundle=[])
        with self.store.connection() as db:
            turn = db.execute("SELECT session,id,work_id,data FROM turns WHERE id='t'").fetchone()
            source = db.execute("SELECT * FROM sources WHERE session='s'").fetchone()
            self.state["cron_rejections"] = [v.fingerprint(dict(turn), dict(source))]
        self.path.unlink()
        state = self.state
        with (mock.patch.object(probe, "runtime", return_value=runtime),
              mock.patch.object(v.time, "time", return_value=time.time() + 1200),
              mock.patch.object(v, "queue") as notices):
            for _ in range(2):
                state = json.loads(json.dumps(state))
                v.inspect_execution(self.store, state)
                problems = v.inspect_compatibility(self.module, self.store, state)
                v.observe_problems(state, "compatibility", problems)
                self.assertEqual(state["compatibility"]["signals"]["cron"], {"expired_rejection": 1})
                self.assertFalse(state["incidents"])
                self.assertNotIn("cron_rejections", state)
            notices.assert_not_called()
            with self.store.connection(write=True) as db:
                db.execute("INSERT INTO receipts VALUES ('s','t','late','{}')")
            v.inspect_execution(self.store, state)
            self.assertEqual(v.inspect_compatibility(self.module, self.store, state), ["cron"])
            self.assertFalse(state["quota_rejections"])

    def test_expired_cron_requires_prior_verdict_and_unchanged_evidence(self):
        self.write_cron_rejection()
        with mock.patch.object(v.time, "time", return_value=time.time() + 1200):
            v.inspect_execution(self.store, self.state)
            self.path.unlink()
            unseen = {"since": self.state["since"]}
            v.inspect_execution(self.store, unseen)
            self.assertIn("assignment", unseen["incidents"])
            with self.store.connection(write=True) as db:
                db.execute("UPDATE sources SET inode=inode+1 WHERE session='s'")
            v.inspect_execution(self.store, self.state)
            self.assertIn("assignment", self.state["incidents"])
            self.assertFalse(self.state["quota_rejections"])

    def test_changed_cron_file_invalidates_prior_verdict_even_if_removed_again(self):
        self.write_cron_rejection()
        with mock.patch.object(v.time, "time", return_value=time.time() + 1200):
            v.inspect_execution(self.store, self.state)
            self.path.write_text("changed")
            v.inspect_execution(self.store, self.state)
            self.path.unlink()
            v.inspect_execution(self.store, self.state)
            self.assertIn("assignment", self.state["incidents"])
            self.assertFalse(self.state["quota_rejections"])

    def test_missed_hook_uses_execution_not_idle_time(self):
        v.inspect_execution(self.store, self.state)
        self.assertFalse(self.state["incidents"])
        started = v.dt.datetime.fromtimestamp(time.time() - 360, v.dt.timezone.utc).isoformat()
        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates={"started_at": started})
        v.inspect_execution(self.store, self.state)
        self.assertIn("silent", self.state["incidents"])
        (self.root / (v.hashlib.sha256(b"s").hexdigest() + ".pulse")).touch()
        v.inspect_execution(self.store, self.state)
        self.assertFalse(self.state["incidents"])
        self.assertTrue((self.root / "silent-ok.pending").exists())

    def test_only_completed_turns_expect_a_stop_pulse(self):
        now = time.time()
        pulse = self.root / (v.hashlib.sha256(b"s").hexdigest() + ".pulse")
        pulse.touch()
        for status in ("interrupted", "completed"):
            with self.store.connection(write=True) as db:
                self.store._turn(db, "s", "t", updates={
                    "started_at": v.dt.datetime.fromtimestamp(now - 480, v.dt.timezone.utc).isoformat(),
                    "ended_at": v.dt.datetime.fromtimestamp(now - 360, v.dt.timezone.utc).isoformat(),
                    "status": status})
            v.inspect_execution(self.store, self.state)
            self.assertEqual("silent" in self.state["incidents"], status == "completed")
        pulse.with_suffix(".stop").touch()
        v.inspect_execution(self.store, self.state)
        self.assertFalse(self.state["incidents"])

    def test_scheduled_interrupt_before_and_after_native_abort(self):
        v.catch_up(self.store, "s", self.path)
        now = time.time()
        self.state["since"] = now - 1800
        def stamp(age):
            return v.dt.datetime.fromtimestamp(now - age, v.dt.timezone.utc).isoformat()
        for ended in (None, stamp(1200)):
            with self.store.connection(write=True) as db:
                self.store._turn(db, "s", "t", updates={
                    "started_at": stamp(1400), "ended_at": ended, "status": "interrupted",
                    "native_trigger": "automation_heartbeat_scheduled"})
            v.inspect_execution(self.store, self.state)
            self.assertFalse(self.state["incidents"])
        with self.store.connection(write=True) as db:
            db.execute("DELETE FROM receipts")
        v.inspect_execution(self.store, self.state)
        self.assertEqual(set(self.state["incidents"]), {"silent", "assignment"})

    def test_running_schedule_requires_its_own_receipt_and_no_user_intake(self):
        v.catch_up(self.store, "s", self.path)
        started = v.dt.datetime.fromtimestamp(time.time() - 360, v.dt.timezone.utc).isoformat()
        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates={"started_at": started, "status": "running",
                                                    "native_trigger": "automation_heartbeat_scheduled"})
        v.inspect_execution(self.store, self.state)
        self.assertNotIn("silent", self.state["incidents"])
        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates={"intake_at": started})
        v.inspect_execution(self.store, self.state)
        self.assertIn("silent", self.state["incidents"])
        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates={"intake_at": None})
            db.execute("UPDATE receipts SET turn_id='other'")
        v.inspect_execution(self.store, self.state)
        self.assertIn("silent", self.state["incidents"])

    def test_scheduled_heartbeat_needs_its_receipt_and_stop_not_a_composer_pulse(self):
        now = time.time()
        self.state["since"] = now - 1800
        stamp = lambda age:v.dt.datetime.fromtimestamp(now - age,v.dt.timezone.utc).isoformat()
        v.catch_up(self.store,"s",self.path)
        with self.store.connection(write=True) as db:
            self.store._turn(db,"s","t",updates={"started_at":stamp(1400),"ended_at":stamp(1200),
                "status":"completed","native_trigger":"automation_heartbeat_scheduled"})
        v.inspect_execution(self.store,self.state)
        self.assertIn("silent",self.state["incidents"])
        (self.root/(v.hashlib.sha256(b"s").hexdigest()+".stop")).touch()
        v.inspect_execution(self.store,self.state)
        self.assertFalse(self.state["incidents"])
        with self.store.connection(write=True) as db:
            db.execute("DELETE FROM receipts")
        v.inspect_execution(self.store,self.state)
        self.assertIn("silent",self.state["incidents"])
        self.assertIn("assignment",self.state["incidents"])

    def test_assignment_burst_does_not_hide_a_new_client_or_handoff(self):
        now = time.time()
        state = {"assignment_notified": ["old"], "incidents": {"assignment": now-3600}}
        def observe(seconds, users, other=()):
            with mock.patch.object(v.time, "time", return_value=now+seconds):
                v.observe_problems(state, "assignment", {"old", *users, *other}, batchable=set(users))
        with mock.patch.object(v, "queue") as notice:
            observe(0, ["a"])
            observe(60, ["a", "b"])
            observe(120, ["b", "c"])
            self.assertEqual(notice.call_count, 1)
            self.assertEqual(state["assignment_notified"], ["b", "c", "old"])
            observe(180, ["b", "c", "d"], ["manual"])
            observe(240, ["b", "d"], ["manual", "handoff"])
            self.assertEqual(notice.call_count, 3)
            observe(899, ["b", "d", "e"])
            self.assertEqual(notice.call_count, 3)
            observe(900, ["d", "e", "f"])
            self.assertEqual(notice.call_count, 4)
            observe(901, ["g"])
            self.assertEqual(notice.call_count, 5)
            observe(902, [])
            self.assertNotIn("assignment_batch", state)
            observe(903, ["g"])
            self.assertEqual(notice.call_count, 6)

    def test_assignment_burst_requires_original_client_header_and_both_hooks(self):
        now = time.time()
        self.state["since"] = now-2400
        def add(session, trigger=None, **extra):
            path = self.path.with_name("rollout-test-" + session + ".jsonl")
            events = [json.loads(line) for line in self.path.read_text().splitlines()]
            header = events[0]["payload"]
            events[1]["timestamp"] = v.dt.datetime.fromtimestamp(now-1600, v.dt.timezone.utc).isoformat()
            header.update(id=session, originator="orca_desktop", source="vscode", thread_source="user")
            events[1]["payload"].update(root_turn_id="t", turn_attribution=dict(
                turn_id="t", root_turn_id="t", parent_turn_id=None, turn_trigger=trigger))
            events[2]["payload"].update(session_id=session, response_id=session)
            path.write_text("".join(json.dumps(row)+"\n" for row in events))
            self.store.sync(session, path)
            stamp = lambda n: v.dt.datetime.fromtimestamp(now-n,v.dt.timezone.utc).isoformat()
            data = dict(started_at=events[1]["timestamp"], intake_at=stamp(1599), stop_at=stamp(1501),
                        ended_at=stamp(1500), status="completed", start_kind="unknown")
            with self.store.connection(write=True) as db:
                self.store._turn(db, session, "t", updates={**data, **extra})
            for suffix in (".stop", ".pulse"):
                (self.root / (v.hashlib.sha256(session.encode()).hexdigest()+suffix)).touch()
            return path
        with mock.patch.object(v, "queue") as notice:
            first = add("one")
            v.inspect_execution(self.store, self.state)
            with first.open("ab") as stream:
                stream.write(b'{"type":"in_progress"')
            v.inspect_execution(self.store, self.state)
            add("two")
            v.inspect_execution(self.store, self.state)
            self.assertEqual(notice.call_count, 1)
            self.assertEqual(len(self.state["assignment_notified"]), 2)
            add("three", stop_runtime="other")
            v.inspect_execution(self.store, self.state)
            add("four", stop_at=None)
            v.inspect_execution(self.store, self.state)
            source = add("five")
            source.write_bytes(source.read_bytes().replace(b"orca_desktop", b"fake_desktop"))
            v.inspect_execution(self.store, self.state)
            self.assertEqual(notice.call_count, 4)
            self.assertEqual(len(self.state["assignment_notified"]), 5)
            add("six", trigger="unrecognized")
            v.inspect_execution(self.store, self.state)
            self.assertEqual(notice.call_count, 5)

    def test_new_assignment_gaps_survive_history_and_busy_handoff(self):
        v.catch_up(self.store, "s", self.path)
        self.state["since"] = time.time() - 1800
        at = v.dt.datetime.fromtimestamp(time.time()-1200, v.dt.timezone.utc).isoformat()
        data = dict(started_at=at, ended_at=at, status="completed", start_kind="resume")
        (self.root / (v.hashlib.sha256(b"s").hexdigest()+".stop")).touch()
        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates=data)
        def check(busy=False):
            v.inspect_execution(self.store, self.state, handoff_failed=None if busy else False)
        with mock.patch.object(v, "queue") as notice:
            check()
            self.state["reviewed"]["assignment"] = self.state["reviewable"]["assignment"]
            check(busy=True)
            self.assertIn("assignment", self.state["incidents"])
            self.assertEqual(self.state["assignment_notified"], [])
            with self.store.connection(write=True) as db:
                db.execute("UPDATE receipts SET usage='{}' WHERE turn_id='t'")
            check()
            self.assertEqual(notice.call_count, 2)
            self.state["reviewed"]["assignment"] = self.state["reviewable"]["assignment"]
            check(busy=True)
            with self.store.connection(write=True) as db:
                self.store._turn(db, "s", "new", updates=data)
                db.execute("INSERT INTO receipts VALUES ('s','new','another','{}')")
            check()
            check()
            self.assertEqual([call.args[1] for call in notice.call_args_list], ["assignment"] * 3)
            with self.store.connection(write=True) as db:
                db.execute("UPDATE receipts SET usage='{\"count\":1}' WHERE turn_id='t'")
            check()
            self.assertEqual(self.state["reviewed"]["assignment"], [])
            self.assertEqual(len(self.state["assignment_notified"]), 2)
            self.assertEqual(notice.call_count, 4)

    def test_automatic_starts_keep_assignment_and_receipt_boundaries(self):
        v.catch_up(self.store, "s", self.path)
        now = time.time()
        stamp = lambda age: v.dt.datetime.fromtimestamp(now-age, v.dt.timezone.utc).isoformat()
        self.state = {"since": now-1800}
        (self.root / (v.hashlib.sha256(b"s").hexdigest()+".stop")).touch()
        for kind, intake, issues, expected in (
                ("cron", None, [], set()), ("resume", None, [], {"assignment"}),
                ("app_thread", None, [], {"assignment"}),
                ("app_message", None, [], set()),
                ("app_message", "manual", [], {"silent", "assignment"}),
                ("app_message", None, ["receipt_gap_or_reset"], {"silent", "assignment"}),
                ("goal", None, [], {"assignment"}),
                ("goal", "manual", [], {"silent", "assignment"}),
                ("app_thread", "manual", [], {"silent", "assignment"}),
                ("app_thread", None, ["receipt_gap_or_reset"], {"silent", "assignment"}),
                ("unknown", None, [], {"silent", "assignment"}),
                ("cron", "manual", [], {"silent", "assignment"}),
                ("cron", None, ["receipt_gap_or_reset"], {"silent", "assignment"})):
            with self.store.connection(write=True) as db:
                self.store._turn(db, "s", "t", updates=dict(
                    status="completed", start_kind=kind, intake_at=intake, issues=issues,
                    started_at=stamp(1400), ended_at=stamp(1200)))
            v.inspect_execution(self.store, self.state)
            self.assertEqual(set(self.state["incidents"]), expected)

        with self.store.connection(write=True) as db:
            self.store._turn(db, "s", "t", updates=dict(issues=[]))
            db.execute("INSERT INTO receipts SELECT 'elsewhere',turn_id,response,usage FROM receipts")
        v.inspect_execution(self.store, self.state)
        self.assertEqual(set(self.state["incidents"]), {"silent", "assignment"})

    def test_update_failure_isolated_and_no_private_details_in_alert(self):
        with mock.patch.object(v, "observer", return_value=(self.module,self.store)), \
             mock.patch.object(v, "verify_hooks", return_value="ok"), \
             mock.patch.object(self.module, "WorkStore", return_value=self.store), \
             mock.patch.object(v, "finish_handoffs", return_value=False), \
             mock.patch.object(v, "inspect_sources", return_value=False), \
             mock.patch.object(v, "inspect_execution") as inspect, \
             mock.patch.dict("sys.modules", {"codex_compatibility": mock.Mock()}) as modules:
            modules["codex_compatibility"].check.side_effect = [ValueError("private"), [], ["tool"]]
            for expected in (True, False, True):
                v.inspect_ledger(self.state)
                self.assertEqual("compatibility" in self.state["incidents"], expected)
            self.assertEqual(inspect.call_count, 3)
            self.assertNotIn("private", v.message([("compatibility",0)]))

    def test_component_handoff_is_rechecked_without_inventing_an_owner(self):
        proof=dict(task_id="component",complete=True,scope_sha256="b"*64,session_id="s",
                   binding_path=str(self.root/"s.json"),measurement_turns=["t"])
        self.store.remember_cleanup("component",proof)
        with mock.patch.object(self.store,"finish_cleanup",wraps=self.store.finish_cleanup) as check:
            v.finish_handoffs(self.store)
            check.assert_called_once()
        self.assertEqual(len(self.store.report()["pending_cleanup"]),1)
        self.assertFalse((self.root/"recovered.pending").exists())

    def test_handoff_conflict_does_not_stop_other_handoffs_or_collection(self):
        for task in ("component","later"):
            proof = dict(task_id=task, complete=True, scope_sha256="a"*64, session_id="s",
                         binding_path=str(self.root / "s.json"),measurement_turns=["t"])
            self.store.remember_cleanup(task, proof)
        with (mock.patch.object(v,"observer",return_value=(self.module,self.store)),
              mock.patch.object(self.module,"WorkStore",return_value=self.store),
              mock.patch.object(v,"verify_hooks",return_value="ok"),
              mock.patch.object(self.store,"finish_cleanup",side_effect=[
                  self.module.RepairIncomplete("conflicting owner"),{"recorded":False}]) as attempts,
              mock.patch.object(v,"inspect_sources",return_value=False) as source):
            v.inspect_ledger(self.state)
        self.assertEqual(attempts.call_count,2)
        source.assert_called_once()
        self.assertIn("assignment",self.state["incidents"])
        self.assertNotIn("source",self.state["incidents"])
        self.assertEqual(len(self.store.report()["pending_cleanup"]),2)

    def test_busy_completion_lock_cannot_clear_an_assignment_incident(self):
        incident = time.time()
        self.state["incidents"] = {"assignment": incident}
        with ((self.root / ".lock").open("a") as lock,
              mock.patch.object(v,"observer",return_value=(self.module,self.store)),
              mock.patch.object(self.module,"WorkStore",return_value=self.store),
              mock.patch.object(v,"verify_hooks",return_value="ok"),
              mock.patch.object(v,"finish_handoffs") as attempts,
              mock.patch.object(v,"inspect_sources",return_value=False) as source):
            v.fcntl.flock(lock, v.fcntl.LOCK_EX)
            v.inspect_ledger(self.state)
        attempts.assert_not_called()
        source.assert_called_once()
        self.assertEqual(self.state["incidents"]["assignment"],incident)
        self.assertFalse((self.root/"assignment-ok.pending").exists())

    def test_abandoned_handoff_needs_durable_identity_and_absent_pointer(self):
        self.store.bind("task", "s", "t", dict(objective="synthetic", category="implementation", scope="profile",
                                                criterion="automatic settlement", owner_ref="fixture"))
        path = self.root / "s.json"
        path.write_bytes(b"still retained")
        proof = dict(task_id="task", complete=True, scope_sha256="a"*64, session_id="s",
                     binding_path=str(path), measurement_turns=["t"])
        with self.assertRaises(self.module.RepairIncomplete):
            self.store.remember_cleanup("task", proof)
        self.assertFalse(self.store.report()["pending_cleanup"])
        path.write_text(json.dumps({"task_id": "task"}))
        self.store.remember_cleanup("task", proof)
        v.finish_handoffs(self.store)
        self.assertTrue(self.store.report()["pending_cleanup"])
        path.unlink()
        v.finish_handoffs(self.store)
        self.assertFalse(self.store.report()["pending_cleanup"])
        self.assertFalse((self.root / "recovered.pending").exists())
