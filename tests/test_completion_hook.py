import base64
import errno
import importlib.util
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import test_check_completion as fixture_module
import test_improvement as improvement_fixture

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/completion_hook.py"
HAS_COLLECTOR = (SCRIPT.parents[2] / "operations" / "llm_work.py").is_file()
spec = importlib.util.spec_from_file_location("hook", SCRIPT)
h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)


class PausedObserverTests(unittest.TestCase):
    def test_standalone_cleanup_uses_no_optional_store_or_retries(self):
        with mock.patch.object(h.c, "standalone_runtime", return_value=True), \
                mock.patch.object(h, "observation_module", side_effect=AssertionError), \
                mock.patch.object(h, "defer_ledger", side_effect=AssertionError):
            for preparing in (True, False):
                self.assertIsNone(h.measurement_cleanup({}, {}, preparing=preparing, binding_path=h.ROOT / "sample.json"))


    def test_paused_recovery_preserves_source_job_without_opening_store_or_sending(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(h, "ROOT", Path(tmp)), \
                mock.patch.object(h, "completion_only_chat", return_value=True), \
                mock.patch.object(h, "measurement_store", side_effect=AssertionError("opened observer")), \
                mock.patch.object(h, "wake_watchdog", side_effect=AssertionError("started collector")):
            directory = Path(tmp) / "ledger-retry"
            directory.mkdir(mode=0o700)
            job = directory / "old.json"
            raw = b'{"session":"example","source":"held"}'
            job.write_bytes(raw)
            job.chmod(0o600)
            h.recover_ledger()
            self.assertEqual(job.read_bytes(), raw)
            self.assertFalse(h.send_ledger_notice("record"))


class LedgerNotificationTests(unittest.TestCase):
    def test_partial_session_does_not_hide_recurrence_in_another_session(self):
        a, b = (h.c.sha(key) for key in (b"a", b"b"))
        with mock.patch.object(h, "notify_ledger", return_value=True) as notify:
            h.review_incidents(self.runtime, {a:a, b:b})
            h.review_incidents(self.runtime, {}, incomplete={b})
            self.assertEqual(json.loads((self.runtime / ".review").read_text()), {b:b})
            h.review_incidents(self.runtime, {a:a}, incomplete={b})
            self.assertEqual(notify.call_count, 2)
            (self.runtime / ".review").write_text(json.dumps([b]))
            h.review_incidents(self.runtime, {}, incomplete={b}, single_session=True)
            h.review_incidents(self.runtime, {b:b})
            self.assertEqual(notify.call_count, 2)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_busy_during_actual_catch_up_is_not_a_source_failure(self):
        spec = importlib.util.spec_from_file_location("relay", SCRIPT.with_name("ledger_watchdog.py"))
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        module, store = h.measurement_store(self.runtime / "db")
        store.source_roots = [self.runtime]
        source = self.runtime / "session.jsonl"
        line = lambda payload: json.dumps(dict(timestamp=module.stamp(), type="event_msg", payload=payload))+"\n"
        source.write_text(json.dumps(dict(timestamp=module.stamp(), type="session_meta", payload={"id":"s"}))+"\n")
        store.sync("s", source)
        with source.open("a") as stream:
            stream.write(line(dict(type="task_started",turn_id="turn")))
        os.utime(source, (0,0))
        busy = h.sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = h.sqlite3.SQLITE_BUSY
        state = {"since":0}
        with mock.patch.object(relay, "ROOT", self.runtime), mock.patch.object(relay, "queue") as notify, \
                mock.patch.object(relay, "verify_hooks", return_value="ok"), \
                mock.patch.object(relay, "observer", return_value=(module,store)), \
                mock.patch.object(module, "WorkStore", return_value=store), \
                mock.patch.dict("sys.modules", codex_compatibility=mock.Mock(check=mock.Mock(return_value=[]))):
            with mock.patch.object(store, "sync", side_effect=busy):
                relay.inspect_ledger(state)
            self.assertIn("ledger_busy_since", state)
            relay.inspect_ledger(state)
            self.assertNotIn("ledger_busy_since", state)
            notify.assert_not_called()

    def test_lock_grace_survives_restarts_but_not_real_storage_errors(self):
        spec = importlib.util.spec_from_file_location("relay", SCRIPT.with_name("ledger_watchdog.py"))
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        busy = h.sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = h.sqlite3.SQLITE_BUSY | 0x100
        io_error = h.sqlite3.OperationalError("disk")
        io_error.sqlite_errorcode = h.sqlite3.SQLITE_IOERR
        state = {}
        with mock.patch.object(relay, "queue") as notify, mock.patch.object(relay.time, "time") as clock, \
                mock.patch.object(relay, "observer", side_effect=busy) as observer:
            for at in [1, 20, 31, 60]:
                clock.return_value = at
                relay.inspect_ledger(state)
                state = json.loads(json.dumps(state))
                self.assertEqual(notify.call_count, int(at >= 31))
            self.assertEqual(notify.call_args.args[1], "ledger")
            observer.side_effect = None
            observer.return_value = mock.MagicMock(), mock.MagicMock()
            with mock.patch.object(relay, "verify_hooks", return_value="ok"), \
                    mock.patch.object(relay, "finish_handoffs"), mock.patch.object(relay, "inspect_sources", return_value=False), \
                    mock.patch.object(relay, "inspect_execution"), mock.patch.object(relay, "ROOT", self.runtime), \
                    mock.patch.dict("sys.modules", codex_compatibility=mock.Mock(check=mock.Mock(return_value=[]))):
                relay.inspect_ledger(state)
            self.assertEqual(notify.call_args.args[1], "ledger-ok")
            self.assertNotIn("ledger_busy_since", state)
            observer.side_effect = busy
            relay.inspect_ledger(state)
            self.assertEqual(notify.call_count, 2)
            observer.side_effect = io_error
            relay.inspect_ledger(state)
            self.assertEqual(notify.call_args.args[1], "ledger")
            self.assertEqual(notify.call_count, 3)

    def test_new_retry_does_not_inherit_another_requests_overdue_alarm(self):
        spec = importlib.util.spec_from_file_location("relay", SCRIPT.with_name("ledger_watchdog.py"))
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        retry = self.runtime / "ledger-retry"
        retry.mkdir()
        first, second = retry / "a.json", retry / "b.json"
        first.touch()
        state = {}
        with mock.patch.object(relay, "ROOT", self.runtime), mock.patch.object(relay, "queue") as queued, \
                mock.patch.object(relay, "check_timer", return_value="ok"), \
                mock.patch.object(relay, "properties", return_value={"ActiveState":"active", "Result":"success"}), \
                mock.patch.object(relay.time, "time") as now:
            for at, action in [(0, None), (901, None), (902, second.touch), (903, second.unlink),
                               (904, second.touch), (1805, None), (1806, first.unlink), (1807, second.unlink)]:
                if action:
                    action()
                now.return_value = at
                relay.check_recovery(state)
                if 901 <= at < 1805:
                    self.assertEqual(queued.call_count, 1)
            self.assertEqual([call.args[1] for call in queued.call_args_list], ["backlog", "backlog", "backlog-ok"])
            self.assertNotIn("waiting_since", state)

    def test_review_transitions_survive_restarts_retry_offline_and_reopen(self):
        folder = self.runtime / "ledger-watch"
        folder.mkdir(mode=0o700)
        spec = importlib.util.spec_from_file_location("relay", SCRIPT.with_name("ledger_watchdog.py"))
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        a, b = (h.c.sha(key) for key in (b"a", b"b"))
        with mock.patch.object(h, "wake_watchdog"), mock.patch.object(relay, "post", return_value=True) as send:
            h.review_incidents(self.runtime, {a:a})
            send.return_value = False
            relay.deliver(folder)
            self.assertTrue((folder / "review.pending").exists())
            send.return_value = True
            relay.deliver(folder)
            self.assertEqual(send.call_count, 2)
            os.utime(folder / "review.sent", (0, 0))
            for problems in ({a}, {a, b}, {b}, set(), {b}):
                h.review_incidents(self.runtime, {key:key for key in problems})
                relay.deliver(folder)
            self.assertEqual(send.call_count, 4)
            self.assertFalse((folder / "review.pending").exists())
            self.assertNotIn(b, send.call_args.args[0])

    def test_stable_backlog_and_source_only_alert_on_new_problems(self):
        spec = importlib.util.spec_from_file_location("relay", SCRIPT.with_name("ledger_watchdog.py"))
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        for code in ("backlog", "source"):
            state = {}
            with mock.patch.object(relay, "queue") as queued, mock.patch.object(relay.time, "time") as now:
                for index, problems in enumerate((["a"], ["a"], ["a", "b"], ["b"], [], ["b"])):
                    now.return_value = 10000 * index
                    state = json.loads(json.dumps(state))
                    relay.observe_problems(state, code, problems)
                self.assertEqual([call.args[1] for call in queued.call_args_list],
                                 [code, code, code + "-ok", code])

    def setUp(self):
        self.runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(h, "ROOT", self.runtime))
        self.enterContext(mock.patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime)))
        self.enterContext(mock.patch.object(h.sys, "platform", "linux"))
        self.send = self.enterContext(mock.patch.object(h.subprocess, "run"))
        self.sent = subprocess.CompletedProcess([], 0, stdout=b"42\n")
        self.send.return_value = self.sent

    def test_only_accepted_notices_start_the_per_stage_cooldown(self):
        self.send.side_effect = [FileNotFoundError(), subprocess.TimeoutExpired("notify-send", 1),
                                 subprocess.CompletedProcess([], 1), self.sent, self.sent, self.sent]
        for _ in range(5):
            h.notify_ledger("record")
        self.assertEqual(self.send.call_count, 4)
        h.notify_ledger("hold")
        self.assertEqual(self.send.call_count, 5)
        os.utime(self.runtime / "codex-ledger-record", (0, 0))
        h.notify_ledger("record")
        self.assertEqual(self.send.call_count, 6)
        for call in self.send.call_args_list:
            self.assertEqual(call.args[0][0], "/usr/bin/notify-send")
            self.assertLessEqual(call.kwargs["timeout"], 1)

    def test_marker_cannot_redirect_writes(self):
        target = self.runtime / "keep"
        target.write_bytes(b"preserve")
        (self.runtime / "codex-ledger-record").symlink_to(target)
        h.notify_ledger("record")
        self.send.assert_not_called()
        self.assertEqual(target.read_bytes(), b"preserve")

    def test_only_new_alerts_wake_the_watchdog(self):
        folder = self.runtime / "ledger-watch"
        folder.mkdir(mode=0o700)
        h.defer_ledger(dict(session_id="s"), source=True)
        with mock.patch.object(h, "wake_watchdog") as wake:
            self.assertTrue(h.notify_ledger("review"))
            self.assertTrue(h.notify_ledger("review"))
            (folder / "review.pending").rename(folder / "review.sent")
            self.assertFalse(h.notify_ledger("review"))
            wake.assert_called_once_with()
            self.assertTrue(h.notify_ledger("recovered"))
            self.assertEqual(wake.call_count, 2)
            self.assertTrue(h.notify_ledger("recovered"))
            self.assertEqual(wake.call_count, 2)

    def test_quiet_episode_does_not_borrow_a_delivered_warning(self):
        self.assertTrue(h.defer_ledger(dict(session_id="s"), source=True, warning="record"))
        self.assertTrue(h.notify_ledger("recovered"))
        self.assertTrue(h.defer_ledger(dict(session_id="s"), source=True, warning="record"))
        self.assertTrue(h.notify_ledger("recovered"))
        self.assertEqual(self.send.call_count, 2)

    def test_start_and_prompt_survive_brief_lock_without_retry_or_failure_message(self):
        busy = h.sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = h.sqlite3.SQLITE_BUSY
        module, store = mock.Mock(), mock.Mock()
        module.consume_hook.return_value = {"hookSpecificOutput": {"additionalContext":"guidance"}}
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            with mock.patch.object(h, "measurement_store", side_effect=[busy, (module,store)]) as open_store, \
                    mock.patch.object(h, "datetime") as clock:
                clock.now.return_value.isoformat.side_effect = ["initial", "late"]
                self.assertEqual(h.measurement_event(dict(session_id="s", hook_event_name=event,
                                 **({"turn_id":"t"} if event == "UserPromptSubmit" else {}))),
                                 module.consume_hook.return_value)
                self.assertEqual(open_store.call_count, 2)
                self.assertEqual(module.consume_hook.call_args.args[2], "initial")
        self.assertFalse((self.runtime / "ledger-retry").exists())
        self.send.assert_not_called()

    def test_retry_without_warning_is_silent_even_if_another_session_is_blocked(self):
        folder = self.runtime / "ledger-watch"
        folder.mkdir(mode=0o700)
        directory = self.runtime / "ledger-retry"
        module, store = mock.Mock(), mock.MagicMock()
        module.__file__ = __file__
        store.pending.return_value = {"unbound":[]}
        with mock.patch.object(h, "wake_watchdog"), mock.patch.object(h, "measurement_store",
                return_value=(module,store)), mock.patch.object(h, "replay_source") as replay:
            replay.return_value = (set(), set(), set())
            error = h.sqlite3.OperationalError("busy")
            error.sqlite_errorcode = h.sqlite3.SQLITE_BUSY
            with mock.patch.object(h, "measurement_store", side_effect=error):
                for event in ("SessionStart", "UserPromptSubmit", "Stop"):
                    h.measurement_event(dict(session_id="quiet", hook_event_name=event))
            self.assertEqual(len(list(directory.glob("*.json"))), 1)
            h.recover_ledger()
            self.assertFalse(list(directory.glob("*.json")))
            self.assertFalse(list(folder.glob("*.pending")))
            h.defer_ledger(dict(session_id="quiet"), source=True)
            h.defer_ledger(dict(session_id="blocked"), source=True)
            replay.side_effect = [ValueError(), (set(),set(),set())]
            h.recover_ledger()
            self.assertEqual(len(list(directory.glob("*.json"))), 1)
            self.assertEqual(list(folder.glob("*.pending")), [folder/"review.pending"])
            replay.side_effect = None
            h.recover_ledger()
            self.assertFalse(list(directory.glob("*.json")))
            self.assertTrue((folder/"recovered.pending").exists())
            self.assertFalse((directory/".alerted").exists())

    def test_recovery_retry_keeps_warning_until_transport_accepts_it(self):
        self.send.side_effect = [self.sent, FileNotFoundError(), self.sent]
        h.defer_ledger(dict(session_id="s"), source=True, warning="record")
        self.assertFalse(h.notify_ledger("recovered"))
        self.assertTrue(h.notify_ledger("recovered"))
        self.assertEqual(self.send.call_count, 3)

    def test_enrolled_alert_is_queued_without_desktop_or_network_call(self):
        folder = self.runtime / "ledger-watch"
        folder.mkdir(mode=0o700)
        self.assertTrue(h.notify_ledger("hold"))
        self.assertEqual((folder / "hold.pending").read_bytes(), b"")
        self.assertEqual(self.send.call_args.args[0][0], "/usr/bin/systemctl")
        self.assertIn("감시기", h.watch_signal("synthetic"))
        (folder / "health.json").write_text("{}")
        (folder / "slack.failed").touch()
        self.assertIn("Slack", h.watch_signal("synthetic"))


class HookTests(unittest.TestCase):
    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_released_unmeasured_cleanup_preserves_proof_and_new_owner(self):
        root = self.f.root / ".github/.completion"
        root.mkdir(mode=0o700, parents=True)
        records = self.f.root / ".completion-records/task-original"
        records.parent.mkdir(exist_ok=True)
        module, store = h.measurement_store(self.f.root / "ledger")
        binding = root / "s.json"
        state = dict(task_id="old", session_id="s", scope=dict(sha256="a"*64))
        proof = dict(task_id="old", session_id="s", scope_sha256="a"*64, binding_path=str(binding),
                     record_root=str(records), records_removed=str(records), complete=True, stopped=False,
                     failures=[], exceptions={}, checked_at=module.stamp(),
                     resource_state=dict(path=str(binding), sha256="b"*64),
                     **{k:dict(path=str(records/k), sha256="c"*64) for k in ("scope_review","result","final_review")})
        with mock.patch.object(h, "ROOT", root), mock.patch.object(h, "measurement_store", return_value=(module,store)), \
                mock.patch.object(module, "verify_execution_installation"):
            store.remember_cleanup("old", proof)
            result = h.measurement_cleanup(state, dict(proof, binding_released=True), binding_path=binding)
            self.assertTrue(result["unmeasured"])
            self.assertFalse(result["recorded"])
            self.assertFalse((root/"ledger-retry").exists())
            def snapshot():
                with store.connection() as db:
                    return db.execute("SELECT data FROM outbox WHERE id='old'").fetchone()[0]
            original = snapshot()
            h.defer_ledger(state, proof)
            name, = (root/"ledger-retry").glob("*.json")
            job = json.loads(name.read_bytes())
            binding.write_text(json.dumps(dict(intent="closure", session_id="s", task_id="new", scope=None)))
            binding.chmod(0o600)
            before = binding.read_bytes()
            for change in (dict(turns=["t"]), dict(pointer="b"*64), dict(stopped=True),
                           dict(scope="d"*64), dict(verify_turns=["t"]), dict(session_check=True)):
                self.assertFalse(h.released_without_run(store, dict(job, **change)))
            records.mkdir()
            self.assertFalse(h.released_without_run(store, job))
            records.rmdir()
            h.recover_ledger()
            self.assertFalse(name.exists())
            self.assertEqual(binding.read_bytes(), before)
            self.assertEqual(original, snapshot())
            self.assertEqual(store.report()["coverage"]["cleanup_unmeasured"], 1)
            # A failed preparation left a pointer-bound ticket before a manual retry.
            h.replace(binding, state, h.c.sha(before))
            with mock.patch.object(store, "remember_cleanup", side_effect=h.sqlite3.OperationalError("busy")):
                with self.assertRaises(h.c.CompletionError):
                    h.measurement_cleanup(state, proof, binding_path=binding, preparing=True,
                                          scope=dict(record_root={"path":str(records)}))
            old = json.loads(name.read_bytes())
            self.assertIsNotNone(old["pointer"])
            binding.unlink()
            result = h.measurement_cleanup(state, dict(proof, binding_released=True), binding_path=binding)
            self.assertTrue(result["unmeasured"])
            updated = json.loads(name.read_bytes())
            self.assertIsNone(updated["pointer"])
            self.assertNotEqual(old["generation"], updated["generation"])
            h.recover_ledger()
            self.assertFalse(name.exists())
            self.assertEqual(original, snapshot())
            with store.connection(write=True) as db:
                store._turn(db, "s", "late")
            self.assertFalse(h.released_without_run(store, job))
            self.assertEqual(len(store.report()["pending_cleanup"]), 1)

    def recovery_fixture(self, component=False):
        module, store = h.measurement_store(self.f.root / "observations")
        store.source_roots = [self.f.root]
        session = self.payload["session_id"]
        store.bind("business" if component else self.f.seed["task_id"], session, "original",
                   dict(objective="synthetic", category="implementation", scope="profile",
                        criterion="verified recovery", owner_ref="fixture"),
                   completion=self.f.ref(self.state) if component else None)
        self.enterContext(mock.patch.object(h, "ROOT", self.root))
        self.enterContext(mock.patch.object(h, "measurement_store", return_value=(module, store)))
        self.enterContext(mock.patch.object(module, "verify_execution_installation"))
        self.notify.return_value = True
        return module, store

    def retries(self):
        return list((self.root / "ledger-retry").glob("*.json"))

    def queue_cleanup(self, *, after=False, component=False):
        self.record_fixture()
        self.arm_bind(finalize=False)
        module, store = self.recovery_fixture(component)
        args = ["--bindings", str(self.root), "complete", "--session", self.payload["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(),
                *self.completion_args(), "--work-turn", "original"]
        with mock.patch.object(store, "finish_cleanup" if after else "remember_cleanup",
                               side_effect=h.sqlite3.OperationalError("private")), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(args), 0 if after else 2)
        self.assertEqual(self.records.exists(), not after)
        self.assertEqual(self.state.exists(), not after)
        self.assertEqual(len(self.retries()), 1)
        self.notify.reset_mock()
        return module, store

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_timer_rechecks_and_releases_only_after_writable_then_notifies_once(self):
        module, store = self.queue_cleanup()
        with mock.patch.object(h, "measurement_store", side_effect=OSError(errno.EROFS, "private")):
            h.recover_ledger()
        self.assertTrue(self.records.exists() and self.state.exists())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        h.recover_ledger()
        h.recover_ledger()
        self.assertFalse(self.state.exists() or self.records.exists() or self.retries())
        self.assertEqual(self.notify.call_args_list.count(mock.call("recovered")), 1)
        self.assertEqual(store.report()["tasks"][0]["state"], "completed")
        self.assertFalse(store.report()["pending_cleanup"])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_replaced_cleanup_keeps_prior_turns_as_checks_only(self):
        _, store = self.queue_cleanup()
        state = json.loads(self.state.read_bytes())
        session = self.payload["session_id"]
        with store.connection(write=True) as db:
            store._turn(db, session, "earlier", updates={"status": "completed"})
        for turn in ("earlier", "original", "original"):
            h.defer_ledger(state, {"measurement_turns":[turn]}, preparing=True)
        h.recover_ledger()
        job = json.loads(self.retries()[0].read_bytes())
        self.assertEqual(job["turns"], ["original"])
        self.assertEqual(job["verify_turns"], ["earlier"])
        self.assertEqual([row["turn"] for row in store.pending(session)["unbound"]], ["earlier"])
        self.assertTrue(self.state.exists() and self.records.exists())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        with store.connection(write=True) as db:
            store._turn(db, session, "earlier", work=state["task_id"], binding="explicit")
        h.recover_ledger()
        self.assertFalse(self.retries() or self.state.exists())

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_component_preflight_does_not_move_handoff_when_previous_turn_is_unconfirmed(self):
        _, store = self.queue_cleanup(component=True)
        state = json.loads(self.state.read_bytes())
        task, session = state["task_id"], state["session_id"]
        with store.connection(write=True) as db:
            store._turn(db, session, "earlier", updates={"status": "completed"})
        store.remember_cleanup(task, dict(task_id=task, session_id=session, binding_path=str(self.state),
            scope_sha256=state["scope"]["sha256"], measurement_turns=["earlier"], complete=True))
        for turn in ("earlier", "original"):
            h.defer_ledger(state, {"measurement_turns":[turn]}, preparing=True)
        def snapshot():
            with store.connection() as db:
                return dict(db.execute("SELECT id,data FROM outbox"))
        before = snapshot()
        self.assertEqual(set(before), {task})
        h.recover_ledger()
        self.assertEqual(snapshot(), before)
        self.assertTrue(self.retries() and self.records.exists() and self.state.exists())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_cleanup_without_turn_retains_broad_check_after_replacement(self):
        _, store = self.queue_cleanup()
        state = json.loads(self.state.read_bytes())
        with store.connection(write=True) as db:
            store._turn(db, self.payload["session_id"], "unrelated", updates={"status": "completed"})
        for turns in ([], ["original"], ["original"]):
            h.defer_ledger(state, {"measurement_turns":turns}, preparing=True)
        h.recover_ledger()
        self.assertTrue(json.loads(self.retries()[0].read_bytes())["session_check"])
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_failed_desktop_delivery_retries_after_exact_outbox_reconciliation(self):
        _, store = self.queue_cleanup(after=True)
        self.notify.return_value = False
        h.recover_ledger()
        self.assertFalse(store.report()["pending_cleanup"])
        self.assertTrue(self.retries())
        self.notify.return_value = True
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual(self.notify.call_args_list, [mock.call("recovered"), mock.call("recovered")])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_recovery_preserves_stale_pointer_and_changed_evidence(self):
        _, store = self.queue_cleanup()
        original = self.state.read_bytes()
        self.state.write_bytes(original + b" ")
        h.recover_ledger()
        self.assertTrue(self.records.exists() and self.retries())
        self.state.write_bytes(original)
        (self.records / "unreviewed").write_bytes(b"preserve")
        h.recover_ledger()
        self.assertTrue(self.records.exists() and self.state.exists() and self.retries())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        self.assertEqual(store.report()["tasks"][0]["state"], "working")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_recovery_never_uses_a_different_installation(self):
        module, store = self.queue_cleanup()
        module.verify_execution_installation.side_effect = ValueError("changed")
        h.recover_ledger()
        self.assertTrue(self.records.exists() and self.state.exists() and self.retries())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)

    def failed_source(self, *, turn="original", manual=True):
        module, store = self.recovery_fixture()
        path = self.f.root / "source.jsonl"
        session = self.payload["session_id"]
        usage = dict.fromkeys(module.TOKEN_KEYS, 0)
        usage.update(input_tokens=13, total_tokens=13)
        receipt = dict(session_id=session, turn_id=turn, response_id="response", usage=usage, turn_token_usage=usage)
        rows = [("session_meta", {"id": session}), ("event_msg", dict(type="task_started", turn_id=turn)),
                ("response_item", dict(type="message", content="private message")),
                ("token_usage_record", receipt), ("event_msg", dict(type="task_complete", turn_id=turn))]
        path.write_text("".join(json.dumps(dict(type=k, timestamp="2030-01-01T00:00:01Z", payload=p)) + "\n"
                                for k, p in rows))
        clock = h.datetime
        with mock.patch.object(h, "measurement_store", side_effect=OSError(errno.EROFS, "private error")), \
                mock.patch.object(h, "observation_module") as observer, mock.patch.object(h, "datetime") as now:
            observer.return_value.desktop_runtime.return_value = [1, 2, 3, 4]
            now.now.return_value = clock.fromisoformat("2030-01-01T00:00:01+00:00")
            for event in (("UserPromptSubmit", "Stop") if manual else ("Stop",)):
                h.measurement_event(dict(self.payload, turn_id=turn, transcript_path=str(path),
                                         hook_event_name=event, prompt="private prompt"))
        self.assertEqual(len(self.retries()), 1)
        self.assertNotIn("private", self.retries()[0].read_text())
        self.notify.reset_mock()
        return path, store

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_source_catch_up_is_idempotent_even_after_successful_foreground_sync(self):
        path, store = self.failed_source()
        with path.open("ab") as stream:
            stream.write(b"{")
        h.recover_ledger()
        self.assertTrue(self.retries())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        with path.open("ab") as stream:
            stream.write(b'"timestamp":"2030-01-01T00:00:02Z"}\n')
        store.sync(self.payload["session_id"], path)
        h.recover_ledger()
        h.recover_ledger()
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT offset FROM sources").fetchone()[0], path.stat().st_size)
            data = json.loads(db.execute("SELECT data FROM turns WHERE id='original'").fetchone()[0])
            self.assertEqual(data["stop_at"], "2030-01-01T00:00:01+00:00")
            self.assertEqual(data["intake_at"], "2030-01-01T00:00:01+00:00")
            self.assertEqual(data["stop_runtime"], [1, 2, 3, 4])
        self.assertFalse(self.retries())
        self.assertEqual(self.notify.call_args_list.count(mock.call("recovered")), 1)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_replay_preserves_initial_intake_and_rejects_mistargeted_receipts(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        ticket, = self.retries()
        original = json.loads(ticket.read_bytes())["intakes"]
        self.assertEqual(original, {"original":"2030-01-01T00:00:01+00:00"})
        h.defer_ledger(dict(self.payload, turn_id="original", transcript_path=str(path)),
                       source=True, intake="2030-01-01T00:00:05+00:00")
        job = json.loads(ticket.read_bytes())
        self.assertEqual(job["intakes"], original)
        for invalid in ({}, {"other":original["original"]}, {"original":False},
                        {"original":"2029-12-31T23:59:59Z"}, {"original":"2030-01-01T00:00:02Z"}):
            with self.assertRaises(ValueError):
                h.replay_source(store, dict(job, intakes=invalid))
        with store.connection() as db:
            data = json.loads(db.execute("SELECT data FROM turns WHERE id='original'").fetchone()[0])
            self.assertNotIn("intake_at", data)
            self.assertNotIn("stop_at", data)
        h.recover_ledger()
        self.assertFalse(self.retries())
        with store.connection() as db:
            data = json.loads(db.execute("SELECT data FROM turns WHERE id='original'").fetchone()[0])
            self.assertEqual(data["intake_at"], original["original"])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_stop_retry_retains_turn_identity_across_other_retries(self):
        path, store = self.failed_source()
        ticket, = self.retries()
        original = json.loads(ticket.read_bytes())["stops"]
        h.defer_ledger(dict(self.payload, turn_id=None, transcript_path=str(path)), source=True)
        job = json.loads(ticket.read_bytes())
        self.assertEqual(job["stops"], original)
        for invalid in ([], {"original":None}, {"original":dict(stop_at=None, stop_runtime=None)}):
            with self.assertRaises(ValueError):
                h.replay_source(store, dict(job, stops=invalid))
        job["stops"]["other"] = original["original"]
        with self.assertRaisesRegex(ValueError, "Unbound stop"):
            h.replay_source(store, job)
        with store.connection() as db:
            self.assertNotIn("stop_at", json.loads(db.execute("SELECT data FROM turns WHERE id='original'").fetchone()[0]))
        h.recover_ledger()
        self.assertFalse(self.retries())

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_recovery_only_checks_requested_turn_and_preserves_unrelated_history(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        with store.connection(write=True) as db:
            store._turn(db, session, "unrelated", updates={"status": "completed"})
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual([r["turn"] for r in store.pending(session)["unbound"]], ["unrelated"])
        self.notify.assert_called_once_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_retry_without_turn_keeps_session_check_across_merged_triggers(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        with store.connection(write=True) as db:
            store._turn(db, session, "unknown", updates={"status": "completed"})
        for turn in (None, "original", "original"):
            h.defer_ledger(dict(self.payload, turn_id=turn, transcript_path=str(path)), source=True)
        h.recover_ledger()
        self.assertTrue(self.retries())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        self.assertEqual([r["turn"] for r in store.pending(session)["unbound"]], ["unknown"])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_retry_crosses_only_verified_generations_with_all_targets(self):
        module, store = self.recovery_fixture()
        path = self.f.root / "restarted.jsonl"
        session = self.payload["session_id"]
        def event(n, kind, **fields):
            return h.c.canonical(dict(ordinal=n, timestamp=f"2030-01-01T00:00:{n:02}Z",
                                      type=kind, payload=fields)) + b"\n"
        def batch(n, turn):
            usage = dict.fromkeys(module.TOKEN_KEYS, 0)
            usage.update(input_tokens=13, total_tokens=13)
            return (event(n, "event_msg", type="task_started", turn_id=turn, root_turn_id=turn,
                          turn_attribution=dict(turn_id=turn, root_turn_id=turn,
                                                turn_trigger="automation_heartbeat_scheduled"))
                    + event(n+1, "token_usage_record", session_id=session, turn_id=turn,
                            response_id=turn, usage=usage, turn_token_usage=usage)
                    + event(n+2, "event_msg", type="task_complete", turn_id=turn))
        def defer(turn):
            h.defer_ledger(dict(self.payload, turn_id=turn, transcript_path=str(path)),
                           source=True, warning="record")
        prefix = event(0, "session_meta", id=session, originator="Codex Desktop") + batch(1, "a")
        path.write_bytes(prefix)
        store.sync(session, path)
        defer("a")
        for n, turn in ((4, "b"), (8, "c")):
            path.rename(path.with_suffix("." + turn))
            prefix += event(n, "event_msg", type="thread_settings_applied", thread_id=session) + batch(n+1, turn)
            path.write_bytes(prefix)
            defer(turn)
            if turn == "b":
                store.sync(session, path)
        ticket = json.loads(self.retries()[0].read_bytes())
        self.assertEqual(ticket["turns"], ["a", "b", "c"])
        self.assertEqual(len(ticket["previous_files"]), 2)
        ticket["previous_files"][0][2] += 1
        with self.assertRaises(ValueError):
            h.read_retry_source(store, ticket)
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 2)
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.notify.assert_called_once_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_replaced_source_and_unattributed_turn_never_announce_completion(self):
        path, store = self.failed_source(turn="unbound")
        old = path.rename(path.with_suffix(".old"))
        path.write_bytes(old.read_bytes())
        h.defer_ledger(dict(self.payload, turn_id="unbound", transcript_path=str(path)), source=True)
        h.recover_ledger()
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 0)
        old.replace(path)
        h.recover_ledger()
        self.assertTrue(self.retries())
        self.assertEqual(len(store.pending(self.payload["session_id"])["unbound"]), 1)
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        self.notify.assert_called_with("review", transition=True)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_review_distinguishes_merged_targets_and_never_realerts_on_shrink(self):
        path, store = self.failed_source(turn="a")
        session = self.payload["session_id"]
        h.recover_ledger()
        h.recover_ledger()
        self.notify.assert_called_once_with("review", transition=True)
        with store.connection(write=True) as db:
            store._turn(db, session, "b", updates={"started_at":"2030-01-01T00:01:00Z"})
        for _ in range(2):
            h.defer_ledger(dict(self.payload, turn_id="b", transcript_path=str(path)), source=True)
            h.recover_ledger()
        self.assertEqual(self.notify.call_count, 2)
        with store.connection(write=True) as db:
            store._turn(db, session, "a", work=self.f.seed["task_id"], binding="explicit")
        h.recover_ledger()
        self.assertEqual(self.notify.call_count, 2)
        h.defer_ledger(dict(self.payload, turn_id=None, transcript_path=str(path)), source=True)
        with store.connection(write=True) as db:
            store._turn(db, session, "other", updates={"status":"completed"})
        h.recover_ledger()
        self.assertEqual(self.notify.call_count, 3)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_source_incident_merges_new_turns_but_not_changed_causes_or_recurrence(self):
        path, store = self.failed_source(manual=False)
        session = self.payload["session_id"]
        original = path.read_bytes()
        path.write_bytes(original + b"not-json\n")
        for turn in ("original", "b", "c"):
            h.defer_ledger(dict(self.payload, turn_id=turn, transcript_path=str(path)),
                           source=True, warning="record")
            h.recover_ledger()
        self.assertEqual(json.loads(self.retries()[0].read_bytes())["turns"], ["original", "b", "c"])
        self.notify.assert_called_once_with("review", transition=True)
        with mock.patch.object(store, "sync", side_effect=ValueError("Transcript source identity changed")):
            h.recover_ledger()
            h.recover_ledger()
        self.assertEqual(self.notify.call_count, 2)
        path.write_bytes(original + b" " * 32 + b"\n")
        h.recover_ledger()
        self.assertEqual(self.notify.call_count, 3)
        with mock.patch.object(h, "replay_source", return_value=(set(), set(), set())):
            h.recover_ledger()
        self.assertFalse(self.retries())
        self.notify.reset_mock()
        h.defer_ledger(dict(self.payload, turn_id="d", transcript_path=str(path)), source=True, warning="record")
        h.recover_ledger()
        self.notify.assert_called_once_with("review", transition=True)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_wrong_session_and_invalid_text_are_distinct_source_incidents(self):
        path, _ = self.failed_source(manual=False)
        session = self.payload["session_id"]
        original = path.read_bytes()
        wrong = original.replace(session.encode(), b"x" * len(session))
        self.assertNotEqual(wrong, original)
        for count, content in enumerate([wrong, original + b"\xff\n"], 1):
            path.write_bytes(content)
            for turn in ("a", "b", "c"):
                h.defer_ledger(dict(self.payload, turn_id=str(count) + turn, transcript_path=str(path)),
                               source=True, warning="record")
                h.recover_ledger()
            self.assertEqual(self.notify.call_count, count)
        self.assertEqual(len(json.loads(self.retries()[0].read_bytes())["turns"]), 7)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_app_delivery_and_schedule_exempt_only_their_exact_targets(self):
        path, store = self.failed_source(turn="delivery", manual=False)
        session = self.payload["session_id"]
        rows = list(map(json.loads, path.read_text().splitlines()))
        more = json.loads(json.dumps(rows[1:]).replace("delivery", "tick").replace('"response"', '"second"'))
        for start, turn, trigger, parent in ((rows[1], "delivery", "app_tool_send_message", "caller"),
                                              (more[0], "tick", "automation_heartbeat_scheduled", None)):
            start["payload"].update(root_turn_id=turn, turn_attribution=dict(
                turn_id=turn, root_turn_id=turn, parent_turn_id=parent, turn_trigger=trigger))
        path.write_text("".join(json.dumps(r) + "\n" for r in rows + more))
        for t in (None, "tick"):
            h.defer_ledger(dict(self.payload, turn_id=t, transcript_path=str(path)), source=True)
        with store.connection(write=True) as db:
            store._turn(db, session, "other", updates={"status": "completed"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "other", work=self.f.seed["task_id"], binding="explicit")
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual({r["turn"] for r in store.pending(session)["unbound"]}, {"delivery", "tick"})

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_later_schedule_needs_own_usage_and_stop_during_mixed_recovery(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        rows = list(map(json.loads, path.read_text().splitlines()))
        for turn, trigger, at in (("delivery", "app_tool_send_message", "02"),
                                  ("later", "automation_heartbeat_scheduled", "03")):
            extra = json.loads(json.dumps(rows[1:5]).replace("original", turn).replace(
                '"response"', '"r-' + turn + '"').replace("00:00:01Z", "00:00:" + at + "Z"))
            extra[0]["payload"].update(root_turn_id=turn, turn_attribution=dict(
                turn_id=turn, root_turn_id=turn, parent_turn_id="caller" if turn == "delivery" else None,
                turn_trigger=trigger))
            rows.extend(extra)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        for t in (None, "delivery"):
            h.defer_ledger(dict(self.payload, turn_id=t, transcript_path=str(path)), source=True)
        store.sync(session, path)
        with store.connection(write=True) as db:
            store._turn(db, session, "original", work=self.f.seed["task_id"], binding="explicit")
            store._turn(db, session, "later", updates={"status":"running", "ended_at": None})
        started = h.datetime.fromisoformat("2030-01-01T00:00:03Z").timestamp()
        with mock.patch.object(h.time, "time", return_value=started + 10), mock.patch.object(
                store, "pending", side_effect=AssertionError("second read can see a newer schedule")):
            h.recover_ledger()
        self.assertTrue(self.retries())
        self.notify.assert_not_called()
        with mock.patch.object(h.time, "time", return_value=started + 181):
            h.recover_ledger()
        self.notify.assert_called_once_with("review", transition=True)
        with store.connection(write=True) as db:
            store._turn(db, session, "later", updates={"status":"completed","ended_at":"2030-01-01T00:00:03Z"})
        h.recover_ledger()
        self.assertTrue(self.retries())  # No Stop for the later schedule.
        with store.connection(write=True) as db:
            store._turn(db, session, "later", updates={"stop_at": "2030-01-01T00:00:03Z"})
            db.execute("INSERT INTO receipts SELECT 'other', turn_id, response, usage FROM receipts WHERE turn_id='later'")
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            db.execute("DELETE FROM receipts WHERE session='other'")
            store._turn(db, session, "later", updates={"intake_at": "2030-01-01T00:00:03Z"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "later", updates={"intake_at": None})
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual({r["turn"] for r in store.pending(session)["unbound"]}, {"delivery", "later"})

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_batch_limit_neither_opens_nor_reopens_an_attribution_alert(self):
        path, store = self.failed_source(turn="unbound")
        module, _ = h.measurement_store()
        h.recover_ledger()
        original = (self.root / "ledger-retry/.review").read_bytes()
        event = json.dumps(dict(type="response_item", timestamp="2030-01-01T00:00:01Z",
                                payload=dict(type="message",content="x"*500)))+"\n"
        with path.open("a") as stream:
            stream.write(event*3)
        with mock.patch.object(module, "MAX_SCAN", len(event)+1):
            h.recover_ledger()
            self.assertEqual((self.root / "ledger-retry/.review").read_bytes(), original)
            h.recover_ledger()
        self.assertEqual(self.notify.call_args_list, [mock.call("review", transition=True)])
        self.assertTrue(self.retries())
        self.assertEqual(len(store.pending(self.payload["session_id"])["unbound"]), 1)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_busy_ledger_keeps_durable_retry_without_parallel_record_and_review(self):
        path, store = self.failed_source()
        (self.root / "ledger-watch").mkdir(exist_ok=True)
        error = h.sqlite3.OperationalError("locked")
        error.sqlite_errorcode = h.sqlite3.SQLITE_LOCKED
        with mock.patch.object(h, "measurement_store", side_effect=error):
            h.measurement_event(dict(self.payload, hook_event_name="Stop", turn_id="original",
                                     transcript_path=str(path)))
            h.recover_ledger()
        with mock.patch.object(store, "sync", side_effect=error):
            h.recover_ledger()
        self.assertEqual(len(self.retries()), 1)
        self.notify.assert_not_called()
        h.recover_ledger()
        self.notify.assert_called_once_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_manual_collection_needs_exact_ownership_receipts_and_separate_later_intake(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        h.defer_ledger(dict(self.payload, turn_id=None, transcript_path=str(path)), source=True)
        store.sync(session, path)
        with store.connection(write=True) as db:
            store._turn(db, session, "past", updates={"started_at":"2029-01-01T00:00:00Z",
                         "ended_at":"2029-01-01T01:00:00Z","status":"completed"})
            store._turn(db, session, "later", updates={"started_at":"2030-01-02T00:00:00Z",
                         "intake_at":"2030-01-02T00:00:01Z","status":"running"})
            db.execute("INSERT INTO receipts SELECT session,'later','rl',usage FROM receipts WHERE turn_id='original'")
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "original", updates={"intake_at":"2030-01-01T00:00:01Z"})
        h.recover_ledger()
        self.assertTrue(self.retries())  # No receipt for the older turn.
        with store.connection(write=True) as db:
            db.execute("INSERT INTO receipts SELECT session,'past','rp',usage FROM receipts WHERE turn_id='original'")
            store._turn(db, session, "later", updates={"stop_at":"2030-01-02T00:01:00Z"})
        h.recover_ledger()
        self.assertTrue(self.retries())  # A stopped request still needs its own owner.
        with store.connection(write=True) as db:
            store._turn(db, session, "later", updates={"stop_at":None})
            db.execute("INSERT INTO receipts SELECT 'other',turn_id,response,usage FROM receipts WHERE turn_id='original'")
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            db.execute("DELETE FROM receipts WHERE session='other'")
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual({item["turn"] for item in store.pending(session)["unbound"]}, {"past", "later"})
        self.notify.assert_called_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_session_restart_does_not_claim_history_or_hide_unresolved_work(self):
        path, store = self.failed_source(turn="resume", manual=False)
        session = self.payload["session_id"]
        rows = path.read_bytes().splitlines(keepends=True)
        start = json.loads(rows[1])
        start["payload"]["turn_attribution"] = {"turn_id":"resume","turn_trigger":"resume_interrupted_task"}
        path.write_bytes(rows[0] + b"\0\0\n" + (json.dumps(start) + "\n").encode() + b"".join(rows[2:]))
        h.defer_ledger(dict(self.payload, turn_id=None, transcript_path=str(path)), source=True)
        store.sync(session, path)
        with store.connection(write=True) as db:
            store._turn(db, session, "history", updates={"started_at":"2029-01-01T00:00:00Z",
                         "ended_at":"2029-01-01T01:00:00Z","status":"interrupted"})
            store._turn(db, session, "newer", updates={"started_at":"2030-01-01T00:01:00Z",
                         "ended_at":"2030-01-01T00:02:00Z","status":"completed"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "newer", work=self.f.seed["task_id"], binding="explicit")
            store._turn(db, session, "resume", updates={"intake_at":"manual"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "resume", updates={"intake_at":None,"ended_at":"2029-12-31T23:59:59Z"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "resume", updates={"ended_at":"2030-01-01T00:01:00Z"})
            db.execute("INSERT INTO receipts SELECT 'other',turn_id,response,usage FROM receipts")
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            db.execute("DELETE FROM receipts WHERE session='other'")
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual({r["turn"] for r in store.pending(session)["unbound"]}, {"history", "resume"})
        self.notify.assert_called_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_retry_uses_verified_store_and_exact_explicit_component(self):
        module, store = self.queue_cleanup(component=True)
        with mock.patch.object(h, "measurement_store", side_effect=[(module, store), None]) as reopen:
            h.recover_ledger()
        self.assertEqual(reopen.call_count, 1)
        self.assertFalse(self.retries() or self.records.exists() or self.state.exists())
        self.assertEqual(store.report()["tasks"][0]["state"], "working")
        self.notify.assert_called_once_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_retry_stopped_callback_preceded_by_hook_and_failed_notice(self):
        self.stopped_record_fixture()
        _, store = self.recovery_fixture()
        args = ["--bindings", str(self.root), "release", "--session", self.payload["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(), "--work-turn", "original"]
        with mock.patch.object(store, "finish_cleanup", side_effect=OSError("offline")), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(args), 0)
        store.reconcile_cleanup()
        self.notify.reset_mock()
        self.notify.side_effect = [False, True]
        h.recover_ledger()
        self.assertTrue(self.retries())
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual(store.report()["tasks"][0]["state"], "stopped")
        self.assertEqual(self.notify.call_args_list, [mock.call("recovered"), mock.call("recovered")])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_multiple_turns_preserve_earlier_gap_and_old_chat_cutoff_is_not_an_error(self):
        path, store = self.failed_source()
        session = self.payload["session_id"]
        old = path.read_text().replace("2030-01", "2020-01", 1)
        path.write_text(old + json.dumps(dict(type="event_msg", timestamp="2030-01-01T00:00:03Z",
                                             payload=dict(type="task_started", turn_id="later"))) + "\n")
        h.defer_ledger(dict(self.payload, turn_id="later", transcript_path=str(path)), source=True)
        with store.connection(write=True) as db:
            store._turn(db, session, "original", updates={"issues": ["receipt_gap_or_reset"]})
            store._turn(db, session, "later", work=self.f.seed["task_id"], binding="explicit")
        h.recover_ledger()
        self.assertTrue(self.retries())
        self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
        with store.connection(write=True) as db:
            store._turn(db, session, "original", updates={"issues": []})
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual(self.notify.call_args_list[-1], mock.call("recovered"))

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_scheduled_retry_accepts_only_proven_source_without_a_user_binding(self):
        path, store = self.failed_source(turn="scheduled", manual=False)
        session = self.payload["session_id"]
        store.sync(session, path)
        with store.connection(write=True) as db:
            store._turn(db, session, "scheduled", updates={
                "native_trigger": "automation_heartbeat_scheduled", "intake_at": "manual"})
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            store._turn(db, session, "scheduled", updates={"intake_at": None})
            db.execute("UPDATE receipts SET turn_id='other'")
        h.recover_ledger()
        self.assertTrue(self.retries())
        with store.connection(write=True) as db:
            db.execute("UPDATE receipts SET turn_id='scheduled'")
        with mock.patch.object(h, "retry_cleanup"):
            h.defer_ledger(dict(session_id=session, scope={"sha256":"a" * 64}, task_id="other"),
                           {"measurement_turns": ["scheduled"]})
            h.recover_ledger()
            self.assertEqual(len(self.retries()), 2)
            self.assertNotIn(mock.call("recovered"), self.notify.call_args_list)
            for ticket in self.retries():
                if "scope" in json.loads(ticket.read_bytes()):
                    ticket.unlink()
        h.recover_ledger()
        self.assertFalse(self.retries())
        self.assertEqual(store.pending(session)["unbound"][0]["turn"], "scheduled")
        self.notify.assert_called_with("recovered")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_cron_retry_does_not_extend_to_resume_or_manual_delivery(self):
        path, store = self.failed_source(turn="cron", manual=False)
        session = self.payload["session_id"]
        store.sync(session, path)
        for kind, intake in (("resume", None), ("cron", "manual"), ("cron", None)):
            with store.connection(write=True) as db:
                store._turn(db, session, "cron", updates={"start_kind": kind, "intake_at": intake})
            h.recover_ledger()
            self.assertEqual(bool(self.retries()), kind == "resume" or bool(intake))
        self.assertEqual(store.pending(session)["unbound"][0]["turn"], "cron")

    def test_failed_submit_keeps_only_binding_coordinates(self):
        payload = dict(self.payload, hook_event_name="UserPromptSubmit", turn_id="restore-turn",
                       prompt="secret-1", transcript_path="/secret-2")
        with mock.patch.object(h, "measurement_store", side_effect=OSError("secret-3")), \
                mock.patch.object(h, "defer_ledger"), redirect_stdout(io.StringIO()):
            result = h.hook(payload, self.root, self.f.root / "observations")
            context = result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("restore-turn", context)
            self.assertIn("bind", context)
            self.assertNotIn("secret", str(result))
            for invalid in [None, "turn with instructions"]:
                result = h.measurement_event(dict(payload, turn_id=invalid))
                self.assertNotIn("hookSpecificOutput", result)

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_stop_resumes_only_unbound_root_intake_once(self):
        _, store = self.recovery_fixture()
        payload = dict(self.payload, turn_id="current", hook_event_name="Stop")
        session = payload["session_id"]
        def stop(**changes):
            return h.hook(dict(payload, **changes), self.root, self.f.root / "observations")
        def update(**fields):
            with store.connection(write=True) as db:
                store._turn(db, session, "current", updates=fields)
        update(started_at="2030-01-01T00:00:00Z")
        self.assertNotIn("decision", stop())
        update(intake_at="2030-01-01T00:00:00Z")
        self.assertNotIn("decision", stop(stop_hook_active=True))
        self.assertNotIn("decision", stop(turn_id="another"))
        with mock.patch.object(h, "desktop_workspace", return_value=False):
            self.assertNotIn("decision", stop())
        update(native_trigger="automation_heartbeat_scheduled")
        self.assertNotIn("decision", stop())
        update(native_trigger=None, issues=["parent_work_conflict"])
        self.assertNotIn("decision", stop())
        update(issues=[])
        result = stop()
        self.assertEqual(result["decision"], "block")
        self.assertIn("current", result["reason"])
        self.assertNotIn("decision", stop())
        with store.connection(write=True) as db:
            store._turn(db, session, "child", parent="parent", updates={
                "intake_at": "2030-01-01T00:00:00Z", "started_at": "2030-01-01T00:00:00Z"})
        self.assertNotIn("decision", stop(turn_id="child"))
        self.arm_bind(finalize=False)
        self.assertIn("work observations", stop()["reason"])

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_stop_preserves_scope_and_reminds_once_per_unassigned_turn(self):
        self.arm_bind(finalize=False)
        _, store = self.recovery_fixture()
        session = self.payload["session_id"]
        observed = self.f.root / "observations"

        def stop(turn, **changes):
            return h.hook(dict(self.payload, turn_id=turn, **changes), self.root, observed)

        with store.connection(write=True) as db:
            for turn in ("during", "held", "waiting", "later"):
                store._turn(db, session, turn, updates={"started_at": "2030-01-01T00:00:00Z",
                                                      "intake_at": "2030-01-01T00:00:00Z"})
        working = stop("during")
        self.assertIn('"turn": "during"', working["reason"])
        self.assertIn("work observations", working["reason"])
        self.assertNotIn('"turn": "during"', stop("during")["reason"])
        for status, turn in (("blocked", "held"), ("waiting", "waiting")):
            if status == "waiting":
                self.call("outcome", "--status", "working", *self.basis())
            self.call("outcome", "--status", status, *self.basis())
            before = self.state.read_bytes()
            result = stop(turn)
            self.assertEqual(result["decision"], "block")
            self.assertIn('"turn": "' + turn + '"', result["reason"])
            self.assertIn(status, result["systemMessage"])
            self.assertNotIn("decision", stop(turn))
            self.assertNotIn("decision", stop(turn, stop_hook_active=True))
            self.assertNotIn("decision", stop("original"))
            self.assertEqual(before, self.state.read_bytes())
        self.assertNotIn("decision", stop("later", stop_hook_active=True))
        self.assertEqual(stop("later")["decision"], "block")
        with store.connection() as db:
            jobs = dict(db.execute("SELECT id,work_id FROM turns WHERE session=?", (session,)))
        self.assertEqual(jobs.pop("original"), self.f.seed["task_id"])
        self.assertEqual(jobs, dict.fromkeys(("during", "held", "waiting", "later")))
        self.send_notice.assert_not_called()

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_stop_rechecks_assignment_before_reminding_for_another_scope(self):
        self.arm_bind(finalize=False)
        self.call("outcome", "--status", "blocked", *self.basis())
        _, store = self.recovery_fixture()
        session = self.payload["session_id"]
        with store.connection(write=True) as db:
            store._turn(db, session, "side", updates={"started_at": "2030-01-01T00:00:00Z",
                                                     "intake_at": "2030-01-01T00:00:00Z"})
        original = h.stop_result

        def concurrent_bind(*args):
            store.bind("unrelated", session, "side", dict(objective="other", category="review",
                       scope="profile", criterion="separate", owner_ref="side", read_only=True))
            return original(*args)

        with mock.patch.object(h, "stop_result", side_effect=concurrent_bind):
            result = h.hook(dict(self.payload, turn_id="side"), self.root, self.f.root / "observations")
        self.assertNotIn("decision", result)
        self.assertIn("blocked", result["systemMessage"])
        with store.connection() as db:
            row = db.execute("SELECT work_id,data FROM turns WHERE session=? AND id='side'", (session,)).fetchone()
        self.assertEqual(row["work_id"], "unrelated")
        self.assertNotIn("binding_reminded", json.loads(row["data"]))

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_stop_retries_only_an_early_reminder_lock_without_replaying_stop(self):
        self.arm_bind(finalize=False)
        self.call("outcome", "--status", "blocked", *self.basis())
        _, store = self.recovery_fixture()
        payload = dict(self.payload, turn_id="side")
        with store.connection(write=True) as db:
            store._turn(db, payload["session_id"], "side", updates={
                "started_at": "2030-01-01T00:00:00Z", "intake_at": "2030-01-01T00:00:00Z"})
        busy = h.sqlite3.OperationalError("private")
        busy.sqlite_errorcode = h.sqlite3.SQLITE_BUSY | 0x100
        io_error = h.sqlite3.OperationalError("private")
        io_error.sqlite_errorcode = h.sqlite3.SQLITE_IOERR
        original = h.unbound_intake
        for errors, calls, success in (([io_error], 1, False), ([busy, busy], 2, False), ([busy], 2, True)):
            def check(*args, **kwargs):
                if kwargs.get("claim") and errors:
                    raise errors.pop(0)
                return original(*args, **kwargs)

            with mock.patch.object(h, "unbound_intake", side_effect=check) as intake:
                result = h.hook(payload, self.root, self.f.root / "observations")
            self.assertEqual(intake.call_count, calls + 1)
            self.assertEqual(result.get("decision") == "block", success)
            self.assertIn("blocked", result["systemMessage"])
            self.assertNotIn("private", json.dumps(result))
            if success:
                self.assertIn('"turn": "side"', result["reason"])
            else:
                self.assertIn("기록하지 못했습니다", result["systemMessage"])
        for started in (None, h.time.monotonic() - 6):
            with mock.patch.object(h, "unbound_intake", side_effect=busy) as intake:
                with self.assertRaises(h.sqlite3.OperationalError):
                    h.claim_reminder(store, payload, started)
                self.assertEqual(intake.call_count, 1)
        self.send_notice.assert_not_called()

    def test_measurement_store_uses_selected_owner_without_archive(self):
        owner = self.f.root / "operations"
        state = owner / ".state"
        state.mkdir(parents=True)
        (state / "observation-location").write_text("local\n")
        (owner / "llm_work.py").write_text(
            "def configured_store(): return 'selected'\n"
            "def WorkStore(root): return root\n"
        )
        with mock.patch.object(h, "__file__", str(self.f.root / ".github/scripts/completion_hook.py")):
            self.assertEqual(h.measurement_store()[1], "selected")
            self.assertEqual(h.measurement_store(self.f.root)[1], self.f.root)
            self.assertFalse((state / "llm-work").exists())
            (state / "observation-location").unlink()
            (state / "local-observation").mkdir()
            event = h.measurement_event({"hook_event_name": "UserPromptSubmit"})
            self.assertIn("systemMessage", event)
            self.send_notice.assert_called_once_with("review")

    def test_actual_stop_contract_names_missing_work_observations_before_paths(self):
        self.arm_bind(finalize=False)
        answer=h.hook(self.payload,root=self.root,measurement_root=self.f.root/'observations')
        self.assertEqual(answer['decision'],'block')
        self.assertIn('work observations',answer['reason'])
        continued=h.hook({**self.payload,'stop_hook_active':True},root=self.root,measurement_root=self.f.root/'observations')
        self.assertNotIn('decision',continued)
    @unittest.skipUnless(HAS_COLLECTOR, 'Requires operations owner repair guard')
    def test_known_unfinished_repair_is_not_swallowed_as_optional_measurement(self):
        module,store=h.measurement_store(self.f.root/'observations')
        state={'task_id':'original','session_id':'session'}
        with mock.patch.object(h,'ROOT',self.root),mock.patch.object(h,'measurement_store',return_value=(module,store)),\
             mock.patch.object(store,'remember_cleanup',side_effect=module.RepairIncomplete('Original repair remains unverified')):
            with self.assertRaisesRegex(h.c.CompletionError,'unverified'):
                h.measurement_cleanup(state,{'complete':True},binding_path=self.root/'session.json',preparing=True,scope={})
    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_measurement_survives_actual_reviewed_record_cleanup(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        module, store = h.measurement_store(self.f.root / 'observations')
        digest = store.manifest({'components': [{'name': 'synthetic', 'sha256': '1'*64}]})
        store.bind(self.f.seed['task_id'], self.f.seed['session_id'], 'measured-turn', {
            'objective': 'Synthetic completion integration', 'category': 'implementation',
            'scope': 'personal', 'criterion': 'Actual records removed after verified closure',
            'owner_ref': 'synthetic-owner', 'harness': digest})
        argv = ['--bindings', str(self.root), 'complete', '--session', self.f.seed['session_id'],
                '--expected-sha256', h.c.sha(self.state.read_bytes()),
                '--work-turn','closing-turn',
                *self.goal_args(), *self.completion_args()]
        with mock.patch.object(h, 'ROOT', self.root), mock.patch.object(h, 'measurement_store', return_value=(module, store)), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(argv), 0)
        self.assertFalse(self.records.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(store.report()['tasks'][0]['state'], 'completed')
        self.assertEqual(store.report()['tasks'][0]['turn_count'],2)
        self.assertTrue(store.report()['tasks'][0]['outcome']['verification']['completion']['complete'])
        self.assertTrue(store.database.is_file())
        with store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)

    def test_measurement_callback_failure_does_not_replace_completion_result(self):
        with mock.patch.object(h, 'measurement_store', side_effect=h.sqlite3.OperationalError('synthetic unavailable')):
            result = h.hook(self.payload, root=self.root, measurement_root=self.f.root/'observations')
        self.assertIn('systemMessage', result)
        self.assertNotIn('decision', result)

    def test_explicit_store_warning_is_safe_and_limited_to_intake(self):
        sqlite_error = h.sqlite3.OperationalError("sensitive")
        sqlite_error.sqlite_errorcode = h.sqlite3.SQLITE_READONLY_DBMOVED
        for error, readonly in [(OSError(errno.EROFS, "sensitive"), True),
                                (sqlite_error, True), (ValueError("sensitive"), False)]:
            with self.subTest(error=error), mock.patch.object(h, "measurement_store", side_effect=error):
                def run(event):
                    return h.hook({**self.payload, "hook_event_name": event}, self.root,
                                  measurement_root=self.f.root / "observations")
                self.assertNotIn("systemMessage", run("SessionStart"))
                result = run("UserPromptSubmit")
                self.assertEqual("읽기 전용" in result["systemMessage"], readonly)
                self.assertNotIn("sensitive", str(result))
                self.assertNotIn("decision", result)
                self.assertIn(h.GUIDANCE, result["hookSpecificOutput"]["additionalContext"])
                self.assertNotIn("사용량", run("Stop").get("systemMessage", ""))
        self.notify.assert_not_called()  # explicit test store

    def test_installed_observer_warns_without_replacing_stop_decision(self):
        self.arm_bind(finalize=False)
        with mock.patch.object(h, "ROOT", self.root), \
             mock.patch.object(h, "measurement_store", side_effect=OSError("private")):
            for event in ("SessionStart", "UserPromptSubmit", "Stop"):
                result = h.hook({**self.payload, "hook_event_name": event}, self.root)
        self.assertEqual(result["decision"], "block")
        self.assertIn("원장", result["systemMessage"])
        self.assertNotIn("private", str(result))
        self.assertEqual(self.notify.call_args_list, [mock.call("record"), mock.call("record")])

    def test_unrecorded_cleanup_preserves_owner_pending_fields_and_warns(self):
        store = mock.Mock()
        store.finish_cleanup.return_value = {"recorded": False, "attribution_pending": True}
        with mock.patch.object(h, "ROOT", self.root), mock.patch.object(h, "send_ledger_notice") as notice, \
                mock.patch.object(h, "measurement_store", return_value=(None, store)):
            result = h.measurement_cleanup({"task_id": "private"}, {}, binding_path=self.state)
        self.assertTrue(result["attribution_pending"])
        self.assertIn("원장", result["warning"])
        notice.assert_called_once_with("pending")

    def test_missing_optional_companion_keeps_observation_nonblocking(self):
        with mock.patch.object(h,'__file__',str(self.f.root/'.github/scripts/completion_hook.py')):
            self.assertIsNone(h.measurement_store())
            self.assertEqual(h.measurement_event(self.payload), {})
            self.assertEqual(h.measurement_event(self.payload,self.f.root/'observations'),{})
            self.notify.assert_not_called()
            with mock.patch.object(h, 'ROOT', self.root):
                self.assertIsNone(h.measurement_cleanup({}, {}, binding_path=self.state, preparing=True))

    def test_unavailable_ledger_keeps_pointer_even_without_record_root_or_work_turn(self):
        self.arm_bind(finalize=False)
        args = ['--bindings', str(self.root), 'complete', '--session', self.f.seed['session_id'],
                '--expected-sha256', h.c.sha(self.state.read_bytes()), *self.goal_args(), *self.completion_args()]
        with mock.patch.object(h, 'ROOT', self.root), \
             mock.patch.object(h, 'measurement_store', side_effect=OSError(errno.EROFS, 'private path')), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(h.main(args), 2)
        self.assertTrue(self.state.exists())
        error = json.loads(output.getvalue())['error']
        self.assertIn('--work-turn', error)
        self.assertNotIn('private path', error)
        self.notify.assert_called_once_with("hold")

    @unittest.skipUnless(HAS_COLLECTOR, "Requires the separately installed operations collector")
    def test_measurement_without_record_root_recovers_after_post_cleanup_callback_fails(self):
        self.arm_bind(finalize=False)
        module,store=h.measurement_store(self.f.root/'observations')
        digest=store.manifest({'components':[{'name':'synthetic','sha256':'1'*64}]})
        store.bind(self.f.seed['task_id'],self.f.seed['session_id'],'turn',{
            'objective':'Synthetic no-record-root cleanup','category':'implementation','scope':'personal',
            'criterion':'Recover retained observation after pointer removal','owner_ref':'synthetic-owner','harness':digest})
        argv=['--bindings',str(self.root),'complete','--session',self.f.seed['session_id'],
              '--expected-sha256',h.c.sha(self.state.read_bytes()),*self.goal_args(),*self.completion_args()]
        with mock.patch.object(h,'ROOT',self.root),mock.patch.object(h,'measurement_store',return_value=(module,store)),\
             mock.patch.object(store,'finish_cleanup',side_effect=OSError('synthetic interrupted observer')),redirect_stdout(io.StringIO()) as output:
            self.assertEqual(h.main(argv),0)
        self.notify.assert_called_once_with("pending")
        self.assertFalse(json.loads(output.getvalue())["work_measurement"]["recorded"])
        self.assertFalse(self.state.exists())
        self.assertEqual(store.report()['tasks'][0]['state'],'working')
        store.reconcile_cleanup()
        self.assertEqual(store.report()['tasks'][0]['state'],'completed')

    def setUp(self):
        self.notify = self.enterContext(mock.patch.object(h, "notify_ledger"))
        # A retry without a session ID calls the transport directly.
        self.send_notice = self.enterContext(mock.patch.object(h, "send_ledger_notice", return_value=True))
        self.fixture = fixture_module.CompletionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f = self.fixture
        self.root = self.f.root / "bindings"
        self.state = h.pointer(self.root, self.f.seed["session_id"])
        self.payload = {"session_id": self.f.seed["session_id"], "cwd": str(Path.cwd()), "hook_event_name": "Stop", "stop_hook_active": False}

    def call(self, command, *args, ok=True):
        argv = [sys.executable, "-I", str(SCRIPT), "--bindings", str(self.root), command, "--session", self.f.seed["session_id"]]
        if command != "arm": argv += ["--expected-sha256", h.c.sha(h.c.raw_file(str(self.state)))]
        if command in {"complete", "unbind", "release"}: argv += self.goal_args()
        done = subprocess.run([*argv, *args], capture_output=True, timeout=35)
        self.assertEqual(done.returncode, 0 if ok else 2, done.stdout)
        return json.loads(done.stdout)

    def arm_bind(self, finalize=True):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()  # reviewed synthetic scope/result stored outside pointer directory
        self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                  "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"])
        if finalize:
            self.call("finalize", "--result", str(self.f.result_path), "--review", str(self.f.final_review_path),
                      "--review-sha256", self.f.ref(self.f.final_review_path)["sha256"])

    def completion_args(self):
        return ["--result", str(self.f.result_path), "--review", str(self.f.final_review_path),
                "--review-sha256", self.f.ref(self.f.final_review_path)["sha256"]]

    def goal_args(self):
        return ["--task-id", self.f.seed["task_id"], "--request-digest", self.f.seed["request_digest"]]

    def record_fixture(self, nested=False, root=None):
        self.records = root or self.f.root / "task-records"
        if root is None:
            self.records.mkdir()
        if nested:
            (self.records / "nested").mkdir()
            (self.records / "nested" / "scratch.txt").write_text("task-only scratch")
        self.f.request = self.records / "request.txt"
        self.f.request.write_text("Synthetic request to finish and remove task-only records.")
        self.f.seed.update(request=self.f.ref(self.f.request), record_root=str(self.records))
        for attribute, name in (("scope_path", "scope.json"), ("review_path", "scope-review.json"),
                                ("result_path", "result.json"), ("final_review_path", "final-review.json")):
            setattr(self.f, attribute, self.records / name)
        original = self.f.final_review
        def final_review():
            original()
            value = json.loads(self.f.final_review_path.read_bytes())
            value["record_inventory_sha256"] = h.c.reviewed_record_inventory(
                h.c.record_directory(str(self.records)), str(self.f.final_review_path))
            self.f.write(self.f.final_review_path, value)
            self.f.state["final_review"] = self.f.ref(self.f.final_review_path)
            self.f.write(self.f.state_path, self.f.state)
        self.f.final_review = final_review

    def test_managed_arm_pins_exact_private_record_root_and_rejects_volatile_parent(self):
        parent = self.f.root / "state-records"
        argv = ["--bindings", str(self.root), "arm", "--session", self.f.seed["session_id"],
                "--task-id", self.f.seed["task_id"]]
        out = io.StringIO()
        with mock.patch.dict(os.environ, {h.RECORD_PARENT_ENV: str(parent)}), redirect_stdout(out):
            self.assertEqual(h.main(argv), 2)
            self.assertFalse(self.state.exists())
            out.seek(0); out.truncate(0)
            with mock.patch.object(h, "temporary_record_parents", return_value=()):
                self.assertEqual(h.main(argv), 0)
        record = Path(json.loads(out.getvalue())["record_root"])
        self.assertEqual(record.parent, parent)
        self.assertEqual(record.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(self.state.read_bytes())["armed_record"], h.c.record_directory(str(record)))
        self.record_fixture()
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        def bind(ok):
            return self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                             "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"], ok=ok)
        self.assertIn("record_root returned by arm", bind(False)["error"])
        self.record_fixture(root=record)
        self.f.freeze()
        bind(True)
        self.assertTrue(self.call("complete", *self.completion_args())["binding_released"])
        self.assertFalse(record.exists())

    def test_default_record_root_is_usable_from_the_shared_workspace(self):
        parent = self.f.root / ".completion-records"
        out = io.StringIO()
        with (mock.patch.object(h, "ROOT", self.root), mock.patch.object(h.c, "DIRECT_RECORD_PARENT", parent),
              mock.patch.object(h, "temporary_record_parents", return_value=()),
              mock.patch.dict(os.environ), redirect_stdout(out)):
            os.environ.pop(h.RECORD_PARENT_ENV, None)
            args = ["arm", "--session", self.f.seed["session_id"], "--task-id", self.f.seed["task_id"]]
            self.assertEqual(h.main(args), 0, out.getvalue())
            record = Path(json.loads(out.getvalue())["record_root"])
            self.assertEqual(record.parent, parent)
            self.record_fixture(root=record)
            self.f.seed.update(state_path=str(self.state), workspace=str(self.f.root))
            scope = h.c.prepare(self.f.seed)
            self.assertEqual(scope["record_root"]["path"], str(record))
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(record.stat().st_mode & 0o777, 0o700)

    def test_shared_workspace_only_admits_the_exact_armed_override(self):
        default = self.f.root / ".completion-records"
        override = self.f.root / "persistent-private"
        args = ["--bindings", str(self.root), "arm", "--session", self.f.seed["session_id"],
                "--task-id", self.f.seed["task_id"]]
        out = io.StringIO()
        with (mock.patch.object(h.c, "DIRECT_RECORD_PARENT", default),
              mock.patch.object(h, "temporary_record_parents", return_value=()), redirect_stdout(out)):
            with mock.patch.dict(os.environ, {h.RECORD_PARENT_ENV: str(self.f.repo / "records")}):
                self.assertEqual(h.main(args), 2)
            self.assertIn("outside Git checkouts", out.getvalue())
            out.seek(0); out.truncate(0)
            with mock.patch.dict(os.environ, {h.RECORD_PARENT_ENV: str(override)}):
                self.assertEqual(h.main(args), 0, out.getvalue())
            record = Path(json.loads(out.getvalue())["record_root"])
            self.assertEqual(record.parent, override)
            self.f.seed.update(state_path=str(self.state), workspace=str(self.f.root))
            self.record_fixture()
            with self.assertRaisesRegex(h.c.CompletionError, "overlaps"):
                h.c.prepare(self.f.seed)
            self.record_fixture(root=record)
            scope = h.c.prepare(self.f.seed)
            self.assertEqual(scope["record_root"]["path"], str(record))
            state = json.loads(self.state.read_bytes())
            original = {**scope["record_root"], "device": scope["record_root"]["device"] + 1}
            frozen = self.f.root / "frozen-scope.json"
            self.f.write(frozen, {**scope, "record_root": original})
            adopted = {**state, "scope": self.f.ref(frozen), "armed_record": original,
                       "session_id": "new-session",
                       "origin": {"session_id": state["session_id"], "state_path": str(self.state)}}
            self.state.unlink()
            with h.c.stored_controls(adopted, self.root / "new-session.json"):
                h.c.validate_record_root(scope)

    def test_reallocate_missing_unbound_records_preserves_resources_and_allows_completion(self):
        parent = self.f.root / "state-records"
        args = ["--bindings", str(self.root), "arm", "--session", self.f.seed["session_id"],
                "--task-id", self.f.seed["task_id"]]

        def arm(extra, code):
            out = io.StringIO()
            with (mock.patch.dict(os.environ, {h.RECORD_PARENT_ENV: str(parent)}),
                  mock.patch.object(h, "temporary_record_parents", return_value=()), redirect_stdout(out)):
                self.assertEqual(h.main([*args, *extra]), code, out.getvalue())
            return json.loads(out.getvalue())

        started = arm([], 0)
        old = Path(started["record_root"])
        basis = old / "reservation.txt"
        basis.write_text("Retain the owned resource identity")
        basis_args = ["--basis", str(basis), "--basis-sha256", self.f.ref(basis)["sha256"]]
        self.call("reserve", "--id", "scratch", *basis_args)
        resource = self.f.root / "scratch-resource.json"
        self.f.write(resource, {"kind": "absent", "target": {"path": str(self.f.root / "scratch")}})
        self.call("attach", "--id", "scratch", "--resource", str(resource), *basis_args)
        before = self.state.read_bytes()
        recover = ["--expected-sha256", h.c.sha(before)]
        self.assertIn("original record must be absent", arm(recover, 2)["error"])
        shutil.rmtree(old)
        self.assertIn("stale pointer", arm(["--expected-sha256", started["sha256"]], 2)["error"])
        self.assertEqual(self.state.read_bytes(), before)

        allocate = h.new_record_directory
        def reappears_during_allocation():
            old.mkdir()
            return allocate()

        with mock.patch.object(h, "new_record_directory", side_effect=reappears_during_allocation):
            self.assertIn("original record must be absent", arm(recover, 2)["error"])
        self.assertEqual(list(parent.iterdir()), [old])
        self.assertEqual(self.state.read_bytes(), before)
        old.rmdir()

        record = Path(arm(recover, 0)["record_root"])
        current = json.loads(self.state.read_bytes())
        self.assertNotEqual(record, old)
        self.assertEqual({**current, "armed_record": json.loads(before)["armed_record"]}, json.loads(before))

        self.record_fixture(root=record)
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                  "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"])
        bound = self.state.read_bytes()
        self.assertIn("before scope binding", arm(["--expected-sha256", h.c.sha(bound)], 2)["error"])
        self.assertEqual(self.state.read_bytes(), bound)
        self.assertTrue(self.call("complete", *self.completion_args())["binding_released"])
        self.assertFalse(record.exists())

    def test_improvement_record_loss_can_resume_using_only_exact_reviewed_controls(self):
        self.check_improvement_record_loss(stopped=False)

    def test_stopped_improvement_record_loss_recovers_only_the_frozen_basis(self):
        self.check_improvement_record_loss(stopped=True)

    def check_improvement_record_loss(self, *, stopped):
        self.record_fixture()
        improvement = improvement_fixture.ImprovementTests()
        improvement.setUp()
        self.addCleanup(improvement.doCleanups)

        def copy(ref):
            source = Path(ref["path"])
            target = self.records / source.name
            shutil.copyfile(source, target)
            return self.f.ref(target)

        improvement.plan.update(task_id=self.f.seed["task_id"], basis=copy(improvement.plan["basis"]))
        for case in improvement.plan["cases"]:
            case.update(input=copy(case["input"]), baseline=copy(case["baseline"]))
        for case in improvement.record["cases"]:
            case["after"] = copy(case["after"])
        improvement.freeze()
        plan, record = copy(improvement.plan_ref), copy(improvement.record_ref)
        self.f.seed["checks"].append({"id": "prevention", "category": "quality", "kind": "improvement",
                                      "target": {"path": record["path"], "plan": plan}})
        self.f.reset_categories()
        self.arm_bind(finalize=False)
        if stopped:
            self.call("outcome", "--status", "cancelled", *self.basis())
        state = json.loads(self.state.read_bytes())
        basis = improvement.plan["basis"]
        self.assertIn(basis["path"], {item["path"] for item in state["control_records"]})
        staged_elsewhere = self.records.with_name("original-records")
        self.records.rename(staged_elsewhere)
        try:
            with h.c.bound_state(str(self.state)):
                scope = h.c.read_control(state["scope"])
                h.c.validate_scope(scope)
        finally:
            staged_elsewhere.rename(self.records)
        reviewed_missing = [basis, record, *(case["after"] for case in improvement.record["cases"])]
        recovered = [{**ref, "data": base64.b64encode(Path(ref["path"]).read_bytes()).decode()}
                     for ref in reviewed_missing]
        # Simulate a legacy bind that had saved the plan and baselines but missed the basis.
        state["control_records"] = [item for item in state["control_records"] if item["path"] != basis["path"]]
        state["record_manifest"] = h.c.record_inventory(h.c.record_directory(str(self.records)))
        self.f.write(self.state, state)
        result = self.f.result
        result["checks"]["prevention"] = {} if stopped else {"sha256": record["sha256"]}
        if stopped:
            args = ["--bindings", str(self.root), "finalize", "--session", self.f.seed["session_id"],
                    "--expected-sha256", h.c.sha(self.state.read_bytes()), "--inputs", "-"]
        else:
            args = self.direct_complete()
            args = args[:args.index("--result")] + ["--inputs", "-"]
        shutil.rmtree(self.records)
        review = {"scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings",
                  "result_sha256": h.c.sha(h.c.canonical(result)),
                  "record_inventory_sha256": h.c.sha(h.c.canonical(state["record_manifest"]))}
        if stopped:
            review["disposition"] = "stopped"
        unchanged_state = self.state.read_bytes()

        def complete(rows, code):
            payload = {"result": result, "review": review, "records": rows}
            stdin = io.TextIOWrapper(io.BytesIO(h.c.canonical(payload)))
            out = io.StringIO()
            with mock.patch.object(h.sys, "stdin", stdin), redirect_stdout(out):
                self.assertEqual(h.main(args), code, out.getvalue())
            return json.loads(out.getvalue())

        valid = recovered[:1] if stopped else recovered
        unreviewed = recovered[1] if stopped else {**recovered[0], "path": str(self.records / "unreviewed.md")}
        self.assertIn("exceed", complete([*valid, unreviewed], 2)["error"])
        mismatched = [{**valid[0], "data": base64.b64encode(b"different basis").decode()}, *valid[1:]]
        self.assertIn("SHA differs", complete(mismatched, 2)["error"])
        lstat = Path.lstat

        def inaccessible(path):
            if path == self.records:
                raise PermissionError("synthetic permission denied for old records")
            return lstat(path)

        with mock.patch.object(Path, "lstat", new=inaccessible):
            self.assertIn("permission denied", complete(valid, 2)["error"])
        self.assertEqual(self.state.read_bytes(), unchanged_state)
        answer = complete(valid, 0)
        if stopped:
            answer = self.call("release")
            self.assertTrue(answer["stopped"])
        self.assertTrue(answer["binding_released"])
        self.assertFalse(self.state.exists())
        self.assertFalse(self.records.exists())

    def test_complete_actual_cli_removes_reviewed_task_records_and_binding(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"])
        self.assertEqual(answer["records_removed"], str(self.records))
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())
        self.assertTrue(self.f.owner.exists()); self.assertTrue(self.f.repo.exists())

    def test_complete_removes_large_reviewed_export_without_a_record_size_cap(self):
        self.record_fixture()
        export = self.records / "export.pdf"
        export.write_bytes(b"%PDF-1.7 synthetic export\n" + b"x" * (2 * h.c.MAX_BYTES))
        self.arm_bind(finalize=False)
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"], answer)
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())
        self.assertTrue(self.f.owner.exists()); self.assertTrue(self.f.repo.exists())

    def test_actual_cli_extends_history_and_still_observes_every_old_resource(self):
        self.arm_bind()
        before = json.loads(self.state.read_bytes())
        history = [{"id":f"history-{index}", "kind":"absent",
                    "target":{"path":str(self.f.root / f"old-resource-{index}")},
                    "basis":self.f.ref(self.f.owner)} for index in range(1100)]
        before["resources"] = history
        self.f.write(self.state, before)
        self.call("reserve", "--id", "next", *self.basis())
        current = json.loads(self.state.read_bytes())
        self.assertEqual(current["resources"][:1100], history)
        self.assertEqual(current["scope"], before["scope"])
        self.assertEqual(current["review"], before["review"])
        self.call("inspect", ok=False)
        resource = self.f.root / "next-resource.json"
        self.f.write(resource, {"kind":"absent", "target":{"path":str(self.f.root / "never-created")}})
        self.call("attach", "--id", "next", "--resource", str(resource), *self.basis())
        self.assertTrue(self.call("inspect")["complete"])
        Path(history[-1]["target"]["path"]).write_text("still owned")
        failure = self.call("inspect", ok=False)
        self.assertIn("resource:history-1099", [item["id"] for item in failure["failures"]])
        self.assertEqual(json.loads(self.state.read_bytes())["resources"][:1100], history)

    def test_large_pointer_is_readable_and_stale_cas_is_atomic(self):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        state, before = h.load_state(self.state)
        state["task_id"] = "x" * (2 * h.c.MAX_BYTES)
        h.replace(self.state, state, before)
        self.assertEqual(h.load_state(self.state)[0]["task_id"], state["task_id"])
        current = self.state.read_bytes()
        with self.assertRaisesRegex(h.c.CompletionError, "pointer changed"):
            h.replace(self.state, state, before)
        self.assertEqual(self.state.read_bytes(), current)

    def test_actual_attach_stdin_accepts_complete_large_json(self):
        self.arm_bind()
        self.call("reserve", "--id", "stdin-resource", *self.basis())
        payload = h.c.canonical({"kind":"absent", "target":{"path":str(self.f.root / "never-created")}})
        argv = [sys.executable,"-I",str(SCRIPT),"--bindings",str(self.root),"attach",
                "--session",self.f.seed["session_id"],"--expected-sha256",h.c.sha(self.state.read_bytes()),
                "--id","stdin-resource","--resource","-",*self.basis()]
        done = subprocess.run(argv,input=payload+b" "*(2*h.c.MAX_BYTES),capture_output=True,timeout=35)
        self.assertEqual(done.returncode,0,done.stdout)
        self.assertTrue(self.call("inspect")["complete"])

    def test_bind_rejects_missing_installed_source_without_changing_pointer(self):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        malformed = json.loads(self.f.scope_path.read_bytes())
        del malformed["checks"][1]["target"]["source"]
        self.f.write(self.f.scope_path, malformed)
        review = {"scope_sha256": self.f.ref(self.f.scope_path)["sha256"], "status": "No Findings"}
        self.f.write(self.f.review_path, review)
        before = self.state.read_bytes()
        self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", review["scope_sha256"],
                  "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"], ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_bind_rejects_invalid_source_definitions_without_changing_pointer(self):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        original = json.loads(self.f.scope_path.read_bytes())
        before = self.state.read_bytes()
        changes = [{key: None} for key in ("repository", "remote", "main", "files", "remote_binding")]
        changes += [{"ref": "refs/heads/main"}, {"main": "bad main"}, {"main": "bad..main"},
                    {"main": "main.lock"}, {"main": "main/"}, {"main": "main//branch"}, {"files": ["../tool.py"]}]
        for change in changes:
            malformed = json.loads(json.dumps(original))
            target = malformed["checks"][0]["target"]
            target.update(change)
            for key, value in change.items():
                if value is None:
                    del target[key]
            self.f.write(self.f.scope_path, malformed)
            review = {"scope_sha256": self.f.ref(self.f.scope_path)["sha256"], "status": "No Findings"}
            self.f.write(self.f.review_path, review)
            with self.subTest(change=change):
                self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", review["scope_sha256"],
                          "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"], ok=False)
                self.assertEqual(self.state.read_bytes(), before)

    def test_initial_publication_rejects_invalid_source_without_creating_pointer(self):
        self.f.seed["checks"][0]["target"]["main"] = "bad main"
        scope = json.loads(self.f.scope_path.read_bytes())
        scope["checks"][0]["target"]["main"] = "bad main"
        self.f.write(self.f.scope_path, scope)
        state = {**self.f.state, "scope": self.f.ref(self.f.scope_path), "result_path": None, "final_review": None}
        with self.assertRaisesRegex(h.c.CompletionError, "invalid named Git"):
            h.publish(self.state, state, None)
        self.assertFalse(self.state.exists())

    def test_extend_rejects_invalid_new_source_without_changing_pointer(self):
        self.arm_bind()
        self.call("outcome", "--status", "waiting", *self.basis())
        scope = json.loads(self.f.scope_path.read_bytes())
        extra = json.loads(json.dumps(scope["checks"][0]))
        extra["id"] = "followup-source"
        extra["target"]["ref"] = "refs/heads/" + extra["target"].pop("main")
        scope["checks"].append(extra)
        scope["categories"]["source"]["checks"].append(extra["id"])
        target = self.f.root / "extended-scope.json"
        self.f.write(target, scope)
        before = self.state.read_bytes()
        with self.assertRaises(h.c.CompletionError):
            h.extend_scope(json.loads(before), h.c.sha(before), self.state,
                           type("Args", (), {"scope": str(target), "scope_sha256": self.f.ref(target)["sha256"]})())
        self.assertEqual(self.state.read_bytes(), before)

    def test_unbind_actual_cli_removes_nested_task_records(self):
        self.record_fixture(nested=True)
        self.arm_bind()
        answer = self.call("unbind")
        self.assertTrue(answer["complete"])
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())

    def test_failed_completion_preserves_task_records_for_retry(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "unresolved", *self.basis())
        before = h.c.record_inventory(h.c.record_directory(str(self.records)))
        answer = self.call("complete", *self.completion_args(), ok=False)
        self.assertFalse(answer["complete"])
        self.assertEqual(h.c.record_inventory(h.c.record_directory(str(self.records))), before)
        self.assertTrue(self.state.exists())

    def test_final_review_rejects_new_record_before_any_deletion(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        (self.records / "unreviewed.txt").write_text("do not delete")
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.f.scope_path.exists())
        self.assertEqual((self.records / "unreviewed.txt").read_text(), "do not delete")
        self.assertNotIn("cleanup", json.loads(self.state.read_bytes()))

    def test_file_added_after_checked_snapshot_is_not_adopted_for_deletion(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        args = self.completion_args()
        argv = ["--bindings", str(self.root), "complete", "--session", self.f.seed["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(), *args]
        checked = False
        original_check, original_inventory = h.c.check_scope, h.c.record_inventory
        extra = self.records / "late-unreviewed.txt"
        def inspect(*args, **kwargs):
            nonlocal checked
            answer = original_check(*args, **kwargs); checked = True
            return answer
        def snapshot(record):
            inventory = original_inventory(record)
            if checked and not extra.exists(): extra.write_text("preserve late addition")
            return inventory
        with mock.patch.object(h.c, "check_scope", side_effect=inspect), mock.patch.object(h.c, "record_inventory", side_effect=snapshot), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(argv), 2)
        self.assertTrue(extra.exists()); self.assertTrue(self.f.scope_path.exists())
        extra.unlink()
        self.assertTrue(self.call("complete", *args)["binding_released"])
        self.assertFalse(self.records.exists())

    def test_partial_cleanup_retry_checks_goal_and_keeps_stop_read_only(self):
        self.record_fixture(nested=True)
        self.arm_bind(finalize=False)
        args = self.completion_args()
        argv = ["--bindings", str(self.root), "complete", "--session", self.f.seed["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(), *args]
        original = h.os.unlink
        def interrupted(name, *positional, **keywords):
            if name == "request.txt":
                raise PermissionError("synthetic interrupted cleanup")
            return original(name, *positional, **keywords)
        with mock.patch.object(h.os, "unlink", side_effect=interrupted), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(argv), 2)
        self.assertFalse(self.f.scope_path.exists())  # ordinary scope-based retry is no longer possible
        self.assertTrue(self.state.exists()); self.assertTrue(self.records.exists())
        before = self.state.read_bytes()
        self.call("complete", *args, "--task-id", "wrong-current-goal", ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        with mock.patch.object(h.c, "check_scope", side_effect=AssertionError("pending cleanup must not inspect deleted inputs")):
            self.assertEqual(h.hook(self.payload, self.root)["decision"], "block")
        self.assertEqual(self.state.read_bytes(), before)
        extra = self.records / "unreviewed.txt"; extra.write_text("preserve new bytes")
        self.call("complete", *args, ok=False)
        self.assertTrue(extra.exists()); self.assertEqual(self.state.read_bytes(), before)
        extra.unlink()
        self.assertTrue(self.call("complete", *args)["binding_released"])
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())

    @unittest.skipUnless(HAS_COLLECTOR, 'Requires operations owner repair guard')
    def test_initial_owner_failure_keeps_cleanup_unstarted_and_inputs_reviewable(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        module, store = h.measurement_store(self.f.root / 'initial-observations')
        digest = store.manifest({'components': [{'name': 'synthetic', 'sha256': '1' * 64}]})
        store.bind(self.f.seed['task_id'], self.f.seed['session_id'], 'original-turn', {
            'objective': 'Synthetic initial owner failure', 'category': 'implementation', 'scope': 'profile',
            'criterion': 'Preserve reviewable inputs before entering deletion',
            'owner_ref': 'synthetic-owner', 'harness': digest})
        def arguments():
            return ['--bindings', str(self.root), 'complete', '--session', self.f.seed['session_id'],
                    '--expected-sha256', h.c.sha(self.state.read_bytes()), '--work-turn', 'closing-turn',
                    *self.goal_args(), *self.completion_args()]
        before = h.c.record_inventory(h.c.record_directory(str(self.records)))
        with mock.patch.object(h, 'ROOT', self.root), \
             mock.patch.object(h, 'measurement_store', return_value=(module, store)):
            for error in (module.RepairIncomplete('Original repair remains unverified'),
                          h.sqlite3.OperationalError('synthetic write error')):
                with self.subTest(error=error), mock.patch.object(store, 'remember_cleanup', side_effect=error), \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(h.main(arguments()), 2)
                    self.assertNotIn('cleanup', json.loads(self.state.read_bytes()))
                    self.assertEqual(h.c.record_inventory(h.c.record_directory(str(self.records))), before)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(h.main(arguments()), 0)
        self.assertFalse(self.state.exists()); self.assertFalse(self.records.exists())
        self.assertEqual(store.report()['tasks'][0]['state'], 'completed')
        self.assertEqual(store.report()['tasks'][0]['turn_count'], 2)
        self.assertEqual(store.report()['pending_cleanup'], [])

    @unittest.skipUnless(HAS_COLLECTOR, 'Requires operations owner repair guard')
    def test_interrupted_cleanup_rechecks_owner_before_deletion_and_binds_retry_turn(self):
        self.record_fixture(nested=True)
        self.arm_bind(finalize=False)
        module, store = h.measurement_store(self.f.root / 'retry-observations')
        digest = store.manifest({'components': [{'name': 'synthetic', 'sha256': '1' * 64}]})
        store.bind(self.f.seed['task_id'], self.f.seed['session_id'], 'original-turn', {
            'objective': 'Synthetic cleanup retry', 'category': 'implementation', 'scope': 'profile',
            'criterion': 'Owner checks precede deletion on every attempt',
            'owner_ref': 'synthetic-owner', 'harness': digest})

        def arguments(turn):
            return ['--bindings', str(self.root), 'complete', '--session', self.f.seed['session_id'],
                    '--expected-sha256', h.c.sha(self.state.read_bytes()), '--work-turn', turn,
                    *self.goal_args(), *self.completion_args()]

        unlink = h.os.unlink
        def interrupted(name, *args, **kwargs):
            if name == 'request.txt':
                raise PermissionError('synthetic interrupted cleanup')
            return unlink(name, *args, **kwargs)

        with mock.patch.object(h, 'ROOT', self.root), \
             mock.patch.object(h, 'measurement_store', return_value=(module, store)):
            with mock.patch.object(h.os, 'unlink', side_effect=interrupted), redirect_stdout(io.StringIO()):
                self.assertEqual(h.main(arguments('first-attempt')), 2)
            self.assertFalse(self.f.scope_path.exists())
            before = self.state.read_bytes()
            remaining = h.c.record_inventory(h.c.record_directory(str(self.records)))
            with mock.patch.object(store, 'remember_cleanup', side_effect=module.RepairIncomplete(
                    'Original repair remains unverified')) as required, redirect_stdout(io.StringIO()):
                self.assertEqual(h.main(arguments('blocked-retry')), 2)
            self.assertEqual(required.call_args.args[1]['measurement_turns'],
                             ['first-attempt', 'blocked-retry'])
            self.assertEqual(self.state.read_bytes(), before)
            self.assertEqual(h.c.record_inventory(h.c.record_directory(str(self.records))), remaining)
            with mock.patch.object(store, 'remember_cleanup', wraps=store.remember_cleanup) as verified, \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(h.main(arguments('successful-retry')), 0)
            self.assertEqual(verified.call_args.args[1]['measurement_turns'],
                             ['first-attempt', 'successful-retry'])
        self.assertFalse(self.state.exists()); self.assertFalse(self.records.exists())
        task = store.report()['tasks'][0]
        self.assertEqual(task['state'], 'completed')
        self.assertEqual(task['turn_count'], 3)

    def test_record_cleanup_refuses_links_and_replaced_root(self):
        import os
        self.record_fixture()
        self.arm_bind(finalize=False)
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind):
                link = self.records / "unsafe"
                if kind == "symlink": link.symlink_to(self.f.owner)
                else: os.link(self.f.owner, link)
                self.call("complete", *self.completion_args(), ok=False)
                self.assertTrue(self.f.owner.exists()); self.assertTrue(self.f.scope_path.exists())
                link.unlink()
        moved = self.records.with_name("moved-records")
        args = self.completion_args()
        self.records.rename(moved); self.records.mkdir()
        self.call("complete", *args, ok=False)
        self.assertTrue((moved / "scope.json").exists()); self.assertTrue(self.records.exists())

    def test_record_root_cannot_overlap_product_source_or_retained_artifacts(self):
        for root in (self.f.repo, self.f.artifacts, self.f.root):
            with self.subTest(root=root):
                seed = {**self.f.seed, "record_root": str(root)}
                with self.assertRaises(h.c.CompletionError): h.c.prepare(seed)

    def test_record_root_cannot_hold_a_symlinked_installed_output(self):
        self.record_fixture()
        output = self.records / "installed-output.py"; output.write_text("keep installed output")
        self.f.installed.unlink(); self.f.installed.symlink_to(output)
        with self.assertRaises(h.c.CompletionError): h.c.prepare(self.f.seed)
        self.assertEqual(output.read_text(), "keep installed output")

    def test_record_root_protects_source_omitted_from_repository_inventory(self):
        request = self.f.repo / "cleanup-request.txt"; request.write_text("keep this source checkout")
        self.f.seed.update(request=self.f.ref(request), record_root=str(self.f.repo), repositories=[])
        self.f.seed["checks"] = [self.f.seed["checks"][0]]  # no installed-file alias to mask this source path
        self.f.reset_categories()
        with self.assertRaisesRegex(h.c.CompletionError, "overlaps"):
            h.c.prepare(self.f.seed)
        self.assertTrue((self.f.repo / "tool.py").exists())

    def test_complete_actual_cli_finalizes_inspects_and_releases_once(self):
        self.arm_bind(finalize=False)
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"]); self.assertTrue(answer["binding_released"])
        self.assertFalse(self.state.exists())
        self.assertTrue(self.f.scope_path.exists()); self.assertTrue(self.f.result_path.exists())
        self.assertEqual(answer["final_review"], self.f.ref(self.f.final_review_path))

    def test_complete_requires_current_goal_before_mutating_old_binding(self):
        # Reproduction: a valid old task must not close a later request merely
        # because the caller reused this session and its old result/review.
        self.arm_bind(finalize=False)
        before = self.state.read_bytes()
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--bindings", str(self.root),
                               "complete", "--session", self.f.seed["session_id"],
                               "--expected-sha256", h.c.sha(before), *self.completion_args()],
                              capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertEqual(self.state.read_bytes(), before)

    def test_new_input_carries_frozen_goal_and_scoped_wait_without_mutation(self):
        self.arm_bind()
        unrelated = self.f.root / "unrelated-approval.txt"
        unrelated.write_text("An older, unrelated question is waiting for approval.")
        self.call("outcome", "--status", "waiting", "--basis", str(unrelated),
                  "--basis-sha256", self.f.ref(unrelated)["sha256"])
        before = self.state.read_bytes()
        with mock.patch.object(h.c, "check_scope", side_effect=AssertionError("input must not run completion observations")):
            answer = h.hook({**self.payload, "hook_event_name": "UserPromptSubmit"}, self.root)
        context = answer["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.f.seed["task_id"], context)
        self.assertIn(self.f.scope_ref["sha256"], context)
        self.assertIn(self.f.seed["request"]["path"], context)
        self.assertIn("waiting", context)
        self.assertNotIn("decision", answer)
        self.assertEqual(self.state.read_bytes(), before)

    def test_wrong_deliverable_and_missing_deliverable_cannot_close_goal(self):
        artifact = self.f.artifacts / "deliverable.txt"
        expected = b"Reviewed UI deliverable."
        artifact.write_bytes(expected)
        self.f.seed["checks"].append({"id": "deliverable", "category": "artifacts", "kind": "file",
                                      "target": {"path": str(artifact)}})
        self.f.reset_categories()
        self.arm_bind(finalize=False)
        self.f.result["checks"]["deliverable"] = self.f.ref(artifact)
        self.f.result["checks"]["deliverable"].pop("path")
        self.f.write(self.f.result_path, self.f.result)
        self.f.final_review()
        self.call("finalize", *self.completion_args())
        artifact.write_text("Answer to an unrelated old policy question.")
        self.assertFalse(self.call("complete", *self.completion_args(), ok=False)["complete"])
        artifact.unlink()
        self.assertFalse(self.call("complete", *self.completion_args(), ok=False)["complete"])
        self.assertTrue(self.state.exists())
        artifact.write_bytes(expected)
        self.assertTrue(self.call("complete", *self.completion_args())["complete"])

    def test_current_goal_mismatch_preserves_reviewed_result_and_binding(self):
        self.arm_bind()
        before = self.state.read_bytes()
        # Evaluation cases differ from the missing-goal reproduction above.
        for command in ("complete", "unbind"):
            for task, digest in (("different-current-task", self.f.seed["request_digest"]),
                                 (self.f.seed["task_id"], "1" * 64)):
                with self.subTest(command=command, task=task, digest=digest):
                    argv = ["--bindings", str(self.root), command, "--session", self.f.seed["session_id"],
                            "--expected-sha256", h.c.sha(before), "--task-id", task, "--request-digest", digest]
                    if command == "complete": argv += self.completion_args()
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(h.main(argv), 2)
                    self.assertIn("current task/request differs", output.getvalue())
                    self.assertEqual(self.state.read_bytes(), before)

    def test_new_input_preserves_real_cancellation_without_global_block(self):
        self.arm_bind()
        self.call("outcome", "--status", "cancelled", *self.basis())
        before = self.state.read_bytes()
        answer = h.hook({**self.payload, "hook_event_name": "UserPromptSubmit"}, self.root)
        self.assertIn("cancelled", answer["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("decision", answer)
        self.assertEqual(self.state.read_bytes(), before)
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.state.exists())

    def test_resumed_work_does_not_revalidate_an_old_wait_basis(self):
        self.arm_bind()
        old_basis = self.f.root / "old-wait.txt"
        old_basis.write_text("An unrelated approval was previously pending.")
        basis = ["--basis", str(old_basis), "--basis-sha256", self.f.ref(old_basis)["sha256"]]
        self.call("outcome", "--status", "waiting", *basis)
        self.call("outcome", "--status", "working", *basis)
        old_basis.unlink()
        answer = h.hook({**self.payload, "hook_event_name": "UserPromptSubmit"}, self.root)
        self.assertIn(self.f.scope_ref["sha256"], answer["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("기존 목표 연결 미확인", answer["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(self.call("complete", *self.completion_args())["complete"])

    def test_complete_actual_cli_releases_reviewed_planned_owner_deletion(self):
        self.f.owner_edit_fixture()
        self.arm_bind(finalize=False)
        original = self.f.scope_path.read_bytes()
        self.f.delete_planned_owner()
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"])
        self.assertTrue(answer["binding_released"])
        self.assertFalse(self.state.exists())
        self.assertEqual(self.f.scope_path.read_bytes(), original)
        self.assertIsNone(self.f.result["owner_updates"][str(self.f.owner)])

    def test_complete_failure_preserves_reviewed_inputs_for_recovery_and_retry(self):
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "unresolved", *self.basis())
        answer = self.call("complete", *self.completion_args(), ok=False)
        self.assertFalse(answer["binding_released"])
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state["result_path"], str(self.f.result_path))
        self.assertEqual(state["final_review"], self.f.ref(self.f.final_review_path))
        resource = self.f.root / "resource.json"
        resource.write_text(json.dumps({"kind":"absent", "target":{"path":str(self.f.root / "never-created")}}))
        self.call("attach", "--id", "unresolved", "--resource", str(resource), *self.basis())
        self.assertTrue(self.call("complete", *self.completion_args())["binding_released"])

    def test_stash_resource_waiting_resume_and_complete_actual_cli(self):
        self.f.seed["checks"].append({"id": "stash", "category": "temporary_resources", "kind": "ref_absent",
                                      "target": {"repository": str(self.f.repo), "ref": "refs/stash"}})
        self.f.reset_categories()
        self.arm_bind(finalize=False)
        self.f.result["checks"]["stash"] = {}
        self.f.write(self.f.result_path, self.f.result)
        self.f.final_review()
        self.call("reserve", "--id", "stash", *self.basis())
        scratch = self.f.repo / "scratch.txt"; scratch.write_text("preserved local work")
        self.f.git("stash", "push", "-u", "-m", "synthetic temporary stash")
        resource = self.f.root / "stash-resource.json"
        resource.write_text(json.dumps({"kind": "ref_absent", "target": {"repository": str(self.f.repo), "ref": "refs/stash"}}))
        self.call("attach", "--id", "stash", "--resource", str(resource), *self.basis())
        answer = self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(any(failure["reason"] == "owned stash remains" for failure in answer["failures"]))
        self.call("outcome", "--status", "waiting", *self.basis())
        self.f.git("stash", "pop")
        self.assertEqual(scratch.read_text(), "preserved local work"); scratch.unlink()
        self.call("outcome", "--status", "working", *self.basis())
        self.assertTrue(self.call("complete", *self.completion_args())["binding_released"])
        self.assertFalse(self.state.exists())

    def test_attach_rejects_unsupported_ref_before_pointer_mutation(self):
        self.arm_bind()
        self.call("reserve", "--id", "invalid", *self.basis())
        before = self.state.read_bytes()
        resource = self.f.root / "invalid-resource.json"
        resource.write_text(json.dumps({"kind": "ref_absent", "target": {"repository": str(self.f.repo), "ref": "refs/tags/example"}}))
        self.call("attach", "--id", "invalid", "--resource", str(resource), *self.basis(), ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_complete_refuses_changed_review_and_stale_pointer(self):
        self.arm_bind(finalize=False)
        argv = ["--bindings", str(self.root), "complete", "--session", self.f.seed["session_id"],
                "--expected-sha256", "1"*64, *self.goal_args(), *self.completion_args()]
        before = self.state.read_bytes()
        with redirect_stdout(io.StringIO()): self.assertEqual(h.main(argv), 2)
        self.assertEqual(self.state.read_bytes(), before)
        self.f.final_review_path.write_text("{}")
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.state.exists())

    def test_complete_reuses_one_inspection_and_retains_mid_inspection_mutation(self):
        self.arm_bind(finalize=False)
        argv = ["--bindings", str(self.root), "complete", "--session", self.f.seed["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(), *self.completion_args()]
        original = h.c.observe
        def drift(check, expected):
            answer = original(check, expected)
            if check["id"] == "installed":
                state = json.loads(self.state.read_bytes())
                state["resources"].append({"id":"late", "kind":"reserved", "target":{}, "basis":self.f.ref(self.f.owner)})
                self.state.write_bytes(h.c.canonical(state) + b"\n")
            return answer
        with mock.patch.object(h.c, "check_scope", wraps=h.c.check_scope) as inspect:
            with mock.patch.object(h.c, "observe", side_effect=drift), redirect_stdout(io.StringIO()):
                self.assertEqual(h.main(argv), 2)
            self.assertEqual(inspect.call_count, 1)
        self.assertTrue(self.state.exists())
        self.assertEqual(json.loads(self.state.read_bytes())["resources"][0]["id"], "late")

    def legacy_resource(self, target, *, kind="absent", basis=None):
        state = json.loads(self.state.read_bytes())
        resource = {"id":"retired-runtime", "kind":kind, "target":{"path":str(target)},
                    "basis":basis or self.f.ref(self.f.owner)}
        if kind == "worktree_absent":
            resource["target"]["repository"] = str(self.f.repo)
        state["resources"].append(resource)
        self.f.write(self.state, state)
        return resource

    def direct_complete(self):
        return ["--bindings", str(self.root), "complete", "--session", self.f.seed["session_id"],
                "--expected-sha256", h.c.sha(self.state.read_bytes()), *self.goal_args(), *self.completion_args()]

    def test_legacy_missing_record_child_completes_without_rewriting_resource_or_scope(self):
        self.record_fixture(nested=True)
        self.arm_bind(finalize=False)
        marker = self.records / "nested" / "retired-runtime.json"
        resource = self.legacy_resource(marker)
        original = json.loads(self.state.read_bytes())
        self.call("finalize", *self.completion_args())
        accepted = json.loads(self.state.read_bytes())
        for name in ("scope", "review", "resources"):
            self.assertEqual(accepted[name], original[name])
        self.assertEqual(accepted["resources"], [resource])
        self.assertNotIn(str(marker), [row["path"] for row in accepted["control_records"]])
        self.assertNotIn("nested/retired-runtime.json", accepted["record_manifest"])
        self.assertTrue(self.call("inspect")["complete"])
        self.assertTrue(self.call("unbind")["binding_released"])
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())

    def test_legacy_record_absence_supports_terminal_release(self):
        self.stopped_record_fixture()
        self.legacy_resource(self.records / "retired-runtime.json")
        answer = self.call("release")
        self.assertTrue(answer["stopped"]); self.assertFalse(answer["complete"])
        self.assertFalse(self.records.exists()); self.assertTrue(self.stop_basis.exists())

    def test_legacy_record_absence_supports_stdin_final_inputs(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        self.legacy_resource(self.records / "retired-runtime.json")
        result = json.loads(self.f.result_path.read_bytes())
        review = {"scope_sha256":self.f.scope_ref["sha256"], "status":"No Findings",
                  "result_sha256":h.c.sha(h.c.canonical(result)),
                  "record_inventory_sha256":h.c.reviewed_record_inventory(
                      h.c.record_directory(str(self.records)), str(self.records / ".state-final-review.json"))}
        stdin = io.TextIOWrapper(io.BytesIO(h.c.canonical({"result":result,"review":review})))
        args = self.direct_complete(); args = args[:args.index("--result")] + ["--inputs","-"]
        with mock.patch.object(h.sys,"stdin",stdin), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(args),0)
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())

    def test_legacy_record_absence_rejects_root_ancestor_and_worktree_kind(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        for target, kind in ((self.records,"absent"), (self.records.parent,"absent"),
                             (self.records / "missing", "worktree_absent")):
            with self.subTest(target=target, kind=kind):
                self.legacy_resource(target, kind=kind)
                before = self.state.read_bytes()
                self.call("complete", *self.completion_args(), ok=False)
                self.assertEqual(self.state.read_bytes(), before)
                value = json.loads(before); value["resources"] = []; self.f.write(self.state, value)
        self.assertTrue(self.f.request.exists())

    def test_legacy_record_absence_rejects_existing_files_directories_and_symlinks_before_capture(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        marker = self.records / "retired-runtime.json"
        self.legacy_resource(marker)
        before = self.state.read_bytes()
        for kind in ("file", "directory", "dangling-symlink", "symlink-loop"):
            with self.subTest(kind=kind):
                if kind == "file": marker.write_text("preserve recreated runtime")
                elif kind == "directory": marker.mkdir()
                elif kind == "dangling-symlink": marker.symlink_to(self.records / "never-created")
                else: marker.symlink_to(marker)
                with mock.patch.object(h.c, "remember_control", side_effect=AssertionError("capture must not begin")), redirect_stdout(io.StringIO()):
                    self.assertEqual(h.main(self.direct_complete()), 2)
                self.assertTrue(h.os.path.lexists(marker)); self.assertEqual(self.state.read_bytes(), before)
                if kind == "directory": marker.rmdir()
                else: marker.unlink()
        alias = self.records / "alias"; alias.symlink_to(self.f.root, target_is_directory=True)
        value = json.loads(before); value["resources"][0]["target"]["path"] = str(alias / "missing")
        self.f.write(self.state, value); before = self.state.read_bytes()
        self.call("complete", *self.completion_args(), ok=False)
        self.assertEqual(self.state.read_bytes(), before); self.assertTrue(alias.is_symlink())

    def test_legacy_record_absence_rejects_changed_root_identity_before_capture(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        self.legacy_resource(self.records / "missing")
        before = self.state.read_bytes(); args = self.direct_complete(); moved = self.records.with_name("old-records")
        self.records.rename(moved); self.records.mkdir()
        with mock.patch.object(h.c, "remember_control", side_effect=AssertionError("capture must not begin")), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(args), 2)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue((moved / "request.txt").exists())

    def test_legacy_record_absence_cannot_overlap_active_basis_or_accepted_controls(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        marker = self.records / "retired-runtime.json"
        for role in ("basis", "accepted", "active-input", "manifest"):
            with self.subTest(role=role):
                start = self.state.read_bytes()
                marker.write_text("previous accepted input")
                ref = self.f.ref(marker)
                self.legacy_resource(marker, basis=ref if role == "basis" else None)
                state = json.loads(self.state.read_bytes())
                if role == "accepted":
                    import base64
                    state["control_records"].append({**ref,"data":base64.b64encode(marker.read_bytes()).decode()})
                elif role == "active-input": state["status_basis"] = ref
                elif role == "manifest": state["record_manifest"] = {marker.name:{"device":marker.stat().st_dev,"inode":marker.stat().st_ino,"sha256":ref["sha256"]}}
                marker.unlink(); self.f.write(self.state,state); before = self.state.read_bytes()
                self.call("complete", *self.completion_args(), ok=False)
                self.assertEqual(self.state.read_bytes(),before); self.assertTrue(self.f.request.exists())
                self.state.write_bytes(start)

    def test_legacy_absence_cannot_become_new_control_or_captured_record(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        marker = self.records / "retired-runtime.json"; self.legacy_resource(marker)
        before = self.state.read_bytes(); original = h.c.record_inventory
        def capture_then_disappear(record):
            marker.write_text("unreviewed transient runtime")
            result = original(record); marker.unlink(); return result
        with mock.patch.object(h.c,"record_inventory",side_effect=capture_then_disappear), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(self.direct_complete()),2)
        self.assertEqual(self.state.read_bytes(),before)
        state = json.loads(before)
        with self.assertRaisesRegex(h.c.CompletionError,"active completion records"):
            h.c.remember_control(state,{"path":str(marker),"sha256":h.c.sha(b"input")},b"input")
        self.assertNotIn(str(marker),[row["path"] for row in state["control_records"]])

    def test_legacy_absence_rechecks_recreation_after_observing_and_before_cleanup(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        marker = self.records / "retired-runtime.json"; self.legacy_resource(marker)
        original = h.c.observe
        def recreate(check, expected, **kwargs):
            answer = original(check,expected,**kwargs)
            if check.get("id") == "retired-runtime": marker.write_text("preserve runtime recreated after observation")
            return answer
        with mock.patch.object(h.c,"observe",side_effect=recreate), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(self.direct_complete()),2)
        self.assertTrue(marker.exists()); self.assertTrue(self.f.request.exists()); marker.unlink()
        original_close = h.close_checked
        def before_cleanup(*args,**kwargs):
            marker.write_text("preserve runtime recreated before cleanup")
            return original_close(*args,**kwargs)
        with mock.patch.object(h,"close_checked",side_effect=before_cleanup), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(self.direct_complete()),2)
        self.assertTrue(marker.exists()); self.assertTrue(self.f.request.exists()); self.assertTrue(self.state.exists())

    def test_legacy_absence_stale_cas_preserves_original_state_and_records(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        self.legacy_resource(self.records / "missing")
        before = self.state.read_bytes(); args = self.direct_complete()
        args[args.index("--expected-sha256")+1] = "0"*64
        with redirect_stdout(io.StringIO()): self.assertEqual(h.main(args),2)
        self.assertEqual(self.state.read_bytes(),before); self.assertTrue(self.f.request.exists())

    def test_final_publication_cannot_admit_a_new_record_child_resource(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        state,before=h.load_state(self.state)
        state['resources'].append({'id':'new-runtime','kind':'absent',
            'target':{'path':str(self.records/'never-registered')},'basis':self.f.ref(self.f.owner)})
        original=self.state.read_bytes()
        with self.assertRaisesRegex(h.c.CompletionError,'preserve the accepted'):
            h.publish(self.state,state,before,final=True)
        self.assertEqual(self.state.read_bytes(),original);self.assertTrue(self.f.request.exists())

    def test_legacy_state_can_reserve_and_attach_unrelated_resources_without_weakening_admission(self):
        self.record_fixture();self.arm_bind(finalize=False)
        legacy=self.legacy_resource(self.records/'legacy-missing')
        self.call('reserve','--id','new-runtime',*self.basis())
        definition=self.f.root/'new-resource.json'
        self.f.write(definition,{'kind':'absent','target':{'path':str(self.records/'new-child')}})
        before=self.state.read_bytes()
        self.call('attach','--id','new-runtime','--resource',str(definition),*self.basis(),ok=False)
        self.assertEqual(self.state.read_bytes(),before)
        runtime=self.f.root/'new-runtime';runtime.write_text('owned unrelated runtime')
        self.f.write(definition,{'kind':'absent','target':{'path':str(runtime)}})
        self.call('attach','--id','new-runtime','--resource',str(definition),*self.basis())
        self.assertEqual(json.loads(self.state.read_bytes())['resources'][0],legacy)
        failure=self.call('complete',*self.completion_args(),ok=False)
        self.assertIn('resource:new-runtime',[item['id'] for item in failure['failures']])
        self.assertTrue(runtime.exists());self.assertTrue(self.f.request.exists())
        runtime.unlink()
        self.assertTrue(self.call('complete',*self.completion_args())['binding_released'])

    def test_shared_publication_preserves_legacy_obligations_and_strictly_admits_only_new_resources(self):
        self.record_fixture();self.arm_bind(finalize=False)
        legacy=self.legacy_resource(self.records/'legacy-missing')
        state,before=h.load_state(self.state)
        state['resources'].append({'id':'new-runtime','kind':'reserved',
            'target':{},'basis':self.f.ref(self.f.owner)})
        h.publish(self.state,state,before)
        state,before=h.load_state(self.state)
        state['resources'][-1].update(kind='absent',target={'path':str(self.f.root/'unrelated-missing')})
        h.publish(self.state,state,before)
        state,before=h.load_state(self.state)
        state['resources'].append({'id':'new-child','kind':'reserved','target':{},'basis':self.f.ref(self.f.owner)})
        h.publish(self.state,state,before)
        state,before=h.load_state(self.state);original=self.state.read_bytes()
        self.assertEqual(state['resources'][0],legacy)
        state['resources'][-1].update(kind='absent',target={'path':str(self.records/'new-child')})
        with self.assertRaisesRegex(h.c.CompletionError,'active completion records'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)
        state,_=h.load_state(self.state);state['resources']=state['resources'][1:]
        with self.assertRaisesRegex(h.c.CompletionError,'preserve accumulated'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)
        state,_=h.load_state(self.state);state['resources'].reverse()
        with self.assertRaisesRegex(h.c.CompletionError,'preserve accumulated'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)
        state,_=h.load_state(self.state)
        state['resources'][-1].update(kind='absent',target={'path':str(self.f.root/'another-missing')})
        h.publish(self.state,state,before)
        self.assertTrue(self.call('complete',*self.completion_args())['binding_released'])

    def test_shared_publication_preserves_accepted_controls_and_manifest_from_disk(self):
        self.record_fixture();self.arm_bind(finalize=False)
        marker=self.records/'historical-input';marker.write_bytes(b'accepted historical input')
        state,before=h.load_state(self.state);h.c.remember_control(state,self.f.ref(marker));marker.unlink()
        state['resources'].append({'id':'legacy','kind':'absent','target':{'path':str(marker)},'basis':self.f.ref(self.f.owner)})
        self.f.write(self.state,state);original=self.state.read_bytes()
        state,before=h.load_state(self.state)
        state.update(result_path=str(self.f.result_path),final_review=self.f.ref(self.f.final_review_path))
        state['control_records']=[row for row in state['control_records'] if row['path']!=str(marker)]
        with self.assertRaisesRegex(h.c.CompletionError,'accepted controls'):
            h.publish(self.state,state,before,final=True)
        self.assertEqual(self.state.read_bytes(),original)
        state,before=h.load_state(self.state);state['resources']=[]
        state['record_manifest']={'historical-input':{'device':1,'inode':2,'sha256':h.c.sha(b'old')}}
        self.f.write(self.state,state);original=self.state.read_bytes()
        for value in (None,{}):
            state,before=h.load_state(self.state)
            if value is None:state.pop('record_manifest')
            else:state['record_manifest']=value
            with self.assertRaisesRegex(h.c.CompletionError,'prior record manifest'):
                h.publish(self.state,state,before)
            self.assertEqual(self.state.read_bytes(),original)

    def test_shared_publication_rejects_owner_field_changes_and_unreserved_append(self):
        self.arm_bind(finalize=False);original=self.state.read_bytes()
        mutations={'task_id':'different-task','session_id':'different-session','intent':'different-intent',
            'execution_owner':'operations','outcome':'waiting','status_basis':self.f.ref(self.f.owner),
            'owner_recovery':None,'filesystem_recovery':None,'source_preservation':None,
            'origin':{},'handoff':{},'review':self.f.ref(self.f.owner),'scope':None,
            'result_path':str(self.f.result_path),'final_review':self.f.ref(self.f.final_review_path)}
        for key,value in mutations.items():
            with self.subTest(field=key):
                state,before=h.load_state(self.state);state[key]=value
                with self.assertRaises(h.c.CompletionError):h.publish(self.state,state,before)
                self.assertEqual(self.state.read_bytes(),original)
        state,before=h.load_state(self.state)
        state['resources'].append({'id':'not-reserved','kind':'absent','target':{'path':str(self.f.root/'missing')},'basis':self.f.ref(self.f.owner)})
        with self.assertRaisesRegex(h.c.CompletionError,'reserve new resources'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)

    def test_shared_publication_only_capture_appends_control_history(self):
        self.record_fixture();self.arm_bind(finalize=False)
        state,before=h.load_state(self.state);original=self.state.read_bytes()
        extra=self.f.root/'unselected-input';extra.write_bytes(b'unselected')
        h.c.remember_control(state,self.f.ref(extra))
        with self.assertRaisesRegex(h.c.CompletionError,'accepted controls'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)
        state,before=h.load_state(self.state)
        with mock.patch.object(h.c,'capture_controls',side_effect=lambda proposed,**kwargs:proposed['control_records'].clear()):
            with self.assertRaisesRegex(h.c.CompletionError,'accepted control prefix'):
                h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original)

    def test_shared_final_capture_retains_different_hashes_at_the_same_control_path(self):
        self.record_fixture();self.arm_bind(finalize=False)
        state,before=h.load_state(self.state)
        state.update(result_path=str(self.f.result_path),final_review=self.f.ref(self.f.final_review_path))
        first_result=self.f.result_path.read_bytes();h.publish(self.state,state,before,final=True)
        accepted=json.loads(self.state.read_bytes());second_result=first_result+b'\n'
        self.f.result_path.write_bytes(second_result)
        review=json.loads(self.f.final_review_path.read_bytes())
        review['result_sha256']=h.c.sha(second_result)
        review['record_inventory_sha256']=h.c.reviewed_record_inventory(h.c.record_directory(str(self.records)),str(self.f.final_review_path))
        self.f.write(self.f.final_review_path,review)
        state,before=h.load_state(self.state);state['final_review']=self.f.ref(self.f.final_review_path)
        h.publish(self.state,state,before,final=True)
        current=json.loads(self.state.read_bytes())
        self.assertEqual(current['control_records'][:len(accepted['control_records'])],accepted['control_records'])
        rows=[row for row in current['control_records'] if row['path']==str(self.f.result_path)]
        self.assertEqual([row['sha256'] for row in rows],[h.c.sha(first_result),h.c.sha(second_result)])
        self.assertTrue(self.call('complete')['binding_released'])

    def test_shared_new_scope_admission_still_rejects_previously_accumulated_record_children(self):
        self.record_fixture();self.call('arm','--task-id',self.f.seed['task_id'])
        self.f.seed['state_path']=str(self.state);self.f.freeze()
        self.legacy_resource(self.records/'old-child')
        state,before=h.load_state(self.state);original=self.state.read_bytes()
        state.update(scope=self.f.scope_ref,review=self.f.ref(self.f.review_path))
        for final in (False,True):
            with self.subTest(final=final), self.assertRaises(h.c.CompletionError):
                h.publish(self.state,state,before,final=final)
            self.assertEqual(self.state.read_bytes(),original)
        fresh=self.root/'uncreated-final.json'
        with self.assertRaisesRegex(h.c.CompletionError,'existing frozen scope'):
            h.publish(fresh,state,None,final=True)
        self.assertFalse(fresh.exists());self.assertEqual(self.state.read_bytes(),original)

    def test_legacy_child_pending_cleanup_resumes_after_root_removal_and_rejects_recreated_roots(self):
        self.record_fixture(nested=True);self.arm_bind(finalize=False)
        legacy=self.legacy_resource(self.records/'legacy-missing')
        replacement=self.f.root/'replacement-root';replacement.mkdir()
        complete=self.direct_complete();unlink=Path.unlink
        def interrupted_pointer(path,*args,**kwargs):
            if path == self.state:raise PermissionError('synthetic post-removal pointer failure')
            return unlink(path,*args,**kwargs)
        with mock.patch.object(Path,'unlink',autospec=True,side_effect=interrupted_pointer), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(complete),2)
        self.assertFalse(self.records.exists());self.assertTrue(self.state.exists())
        pending=json.loads(self.state.read_bytes());self.assertIn('cleanup',pending)
        self.assertEqual(pending['resources'],[legacy]);original=self.state.read_bytes()
        for transition in ('unchanged','removed','changed'):
            proposed=json.loads(original)
            if transition=='removed':proposed.pop('cleanup')
            elif transition=='changed':proposed['cleanup']['answer']['complete']=False
            with self.subTest(transition=transition), self.assertRaisesRegex(h.c.CompletionError,'pending record cleanup'):
                h.publish(self.state,proposed,h.c.sha(original))
            self.assertEqual(self.state.read_bytes(),original);self.assertFalse(self.records.exists())
        args=['--bindings',str(self.root),'complete','--session',self.f.seed['session_id'],
              '--expected-sha256',h.c.sha(original),*self.goal_args()]
        replacement.rename(self.records)
        with redirect_stdout(io.StringIO()):self.assertEqual(h.main(args),2)
        self.assertEqual(self.state.read_bytes(),original);self.assertTrue(self.records.exists())
        self.records.rmdir();self.records.symlink_to(self.f.repo,target_is_directory=True)
        with redirect_stdout(io.StringIO()):self.assertEqual(h.main(args),2)
        self.assertEqual(self.state.read_bytes(),original);self.assertTrue(self.records.is_symlink())
        self.records.unlink()
        with mock.patch.object(h.c,'check_scope',side_effect=AssertionError('cleanup must use the accepted observation')), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(args),0)
        self.assertFalse(self.records.exists());self.assertFalse(self.state.exists())
        self.assertTrue(self.f.owner.exists());self.assertTrue((self.f.repo/'tool.py').exists())

    def test_generic_publication_cannot_create_a_cleanup_certificate(self):
        self.record_fixture();self.arm_bind(finalize=False)
        state,before=h.load_state(self.state);original=self.state.read_bytes()
        state['cleanup']={'record_root':h.c.record_directory(str(self.records)),
            'manifest':h.c.record_inventory(h.c.record_directory(str(self.records))),
            'request_digest':self.f.seed['request_digest'],
            'answer':{'complete':True,'stopped':False,'task_id':self.f.seed['task_id'],'scope_sha256':self.f.scope_ref['sha256']}}
        with self.assertRaisesRegex(h.c.CompletionError,'pending record cleanup'):
            h.publish(self.state,state,before)
        self.assertEqual(self.state.read_bytes(),original);self.assertTrue(self.f.request.exists())

    def test_new_recovery_control_cannot_capture_a_legacy_absence_target(self):
        self.record_fixture(); self.arm_bind(finalize=False)
        marker=self.records/'recovery-basis.json';self.legacy_resource(marker)
        state,before=h.load_state(self.state)
        raw=b'{"reason":"new recovery authorization"}'
        ref={'path':str(marker),'sha256':h.c.sha(raw)}
        state['handoff']={'basis':ref}
        original=self.state.read_bytes()
        control_bytes=h.c.control_bytes
        def selected_bytes(filename,expected=None):
            return raw if filename == str(marker) else control_bytes(filename,expected)
        with mock.patch.object(h.c,'control_bytes',side_effect=selected_bytes):
            with self.assertRaisesRegex(h.c.CompletionError,'active completion records'):
                h.c.capture_controls(state,location=self.state,observing=True)
        self.assertNotIn(str(marker),[row['path'] for row in state['control_records']])
        self.assertEqual(self.state.read_bytes(),original);self.assertTrue(self.f.request.exists())

    def test_cleanup_registration_protects_record_root_and_its_relatives(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        for number, target in enumerate((self.records, self.records.parent, self.records / "nested")):
            self.call("reserve", "--id", f"protected-{number}", *self.basis())
            resource = self.f.root / "resource.json"
            self.f.write(resource, {"kind": "absent", "target": {"path": str(target)}})
            before = self.state.read_bytes()
            result = self.call("attach", "--id", f"protected-{number}", "--resource", str(resource),
                               *self.basis(), ok=False)
            self.assertIn("overlaps active completion records", result["error"])
            self.assertEqual(self.state.read_bytes(), before)

    def declare_retained_file(self):
        retained = self.f.artifacts / "delivery.mp4"
        retained.write_bytes(b"synthetic retained delivery")
        self.f.seed["checks"].append({
            "id": "retained-delivery", "category": "artifacts", "kind": "file",
            "target": {"path": str(retained)},
        })
        self.f.reset_categories()
        return retained

    def test_prepare_and_initial_publish_reject_cleanup_covering_retained_file(self):
        retained = self.declare_retained_file()
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        absence = {"id": "remove-delivery", "category": "temporary_resources", "kind": "absent",
                   "target": {"path": str(retained.parent)}}
        category = {"checks": [absence["id"]], "not_applicable": None}
        seed = {**self.f.seed, "checks": [*self.f.seed["checks"], absence],
                "categories": {**self.f.seed["categories"], "temporary_resources": category}}
        with self.assertRaisesRegex(h.c.CompletionError, "overlaps a retained file"):
            h.c.prepare(seed)

        scope = json.loads(self.f.scope_path.read_bytes())
        scope["checks"].append(absence)
        scope["categories"]["temporary_resources"] = category
        self.f.write(self.f.scope_path, scope)
        scope_ref = self.f.ref(self.f.scope_path)
        self.f.write(self.f.review_path, {"scope_sha256": scope_ref["sha256"], "status": "No Findings"})
        proposed = {**self.f.state, "scope": scope_ref, "review": self.f.ref(self.f.review_path),
                    "result_path": None, "final_review": None}
        with self.assertRaisesRegex(h.c.CompletionError, "overlaps a retained file"):
            h.publish(self.state, proposed, None)
        self.assertFalse(self.state.exists())
        self.assertEqual(retained.read_bytes(), b"synthetic retained delivery")

    def test_bind_rejects_retained_file_conflicting_with_early_cleanup_resource(self):
        retained = self.declare_retained_file()
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        self.call("reserve", "--id", "early", *self.basis())
        resource = self.f.root / "early-resource.json"
        self.f.write(resource, {"kind": "absent", "target": {"path": str(retained.parent)}})
        self.call("attach", "--id", "early", "--resource", str(resource), *self.basis())
        before = self.state.read_bytes()
        answer = self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                           "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"],
                           ok=False)
        self.assertIn("overlaps a retained file", answer["error"])
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(retained.is_file())

    def test_admission_rejects_a_malformed_retained_file_with_a_structured_error(self):
        self.declare_retained_file()
        self.f.seed["checks"][-1]["target"] = {}
        with self.assertRaises(h.c.CompletionError):
            h.c.prepare(self.f.seed)

    def test_extend_rejects_both_directions_of_a_retained_file_conflict(self):
        retained = self.declare_retained_file()
        self.arm_bind(finalize=False)
        scratch = self.f.root / "scratch"
        self.call("reserve", "--id", "old-scratch", *self.basis())
        resource = self.f.root / "scratch-resource.json"
        self.f.write(resource, {"kind": "absent", "target": {"path": str(scratch)}})
        self.call("attach", "--id", "old-scratch", "--resource", str(resource), *self.basis())
        self.call("outcome", "--status", "waiting", *self.basis())
        before = self.state.read_bytes()
        for kind, category, target in (
            ("absent", "temporary_resources", retained.parent),
            ("file", "artifacts", scratch / "retained.mp4"),
        ):
            scope = json.loads(self.f.scope_path.read_bytes())
            scope["checks"].append({"id": "followup", "category": category, "kind": kind,
                                    "target": {"path": str(target)}})
            scope["categories"][category]["checks"].append("followup")
            scope["categories"][category]["not_applicable"] = None
            extended = self.f.root / "extended-scope.json"
            self.f.write(extended, scope)
            args = type("Args", (), {"scope": str(extended), "scope_sha256": self.f.ref(extended)["sha256"]})()
            with self.subTest(kind=kind), self.assertRaisesRegex(h.c.CompletionError, "overlaps a retained file"):
                h.extend_scope(json.loads(before), h.c.sha(before), self.state, args)
            self.assertEqual(self.state.read_bytes(), before)

    def test_resource_admission_rejects_retained_ancestor_alias_and_accepts_scratch(self):
        retained = self.declare_retained_file()
        alias = self.f.root / "archive-alias"
        alias.symlink_to(retained.parent, target_is_directory=True)
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "cleanup", *self.basis())
        before = self.state.read_bytes()
        resource = self.f.root / "resource.json"
        unsafe = {"kind": "worktree_absent", "target": {"repository": str(self.f.repo), "path": str(alias)}}
        self.f.write(resource, unsafe)
        answer = self.call("attach", "--id", "cleanup", "--resource", str(resource), *self.basis(), ok=False)
        self.assertIn("overlaps a retained file", answer["error"])
        self.assertEqual(self.state.read_bytes(), before)

        proposed, digest = h.load_state(self.state)
        proposed["resources"][0].update(unsafe)
        with self.assertRaisesRegex(h.c.CompletionError, "overlaps a retained file"):
            h.publish(self.state, proposed, digest)
        self.assertEqual(self.state.read_bytes(), before)

        scratch = {"kind": "absent", "target": {"path": str(self.f.root / "scratch")}}
        self.f.write(resource, scratch)
        self.call("attach", "--id", "cleanup", "--resource", str(resource), *self.basis())
        self.assertEqual(json.loads(self.state.read_bytes())["resources"][0]["target"], scratch["target"])
        self.assertEqual(retained.read_bytes(), b"synthetic retained delivery")

    def test_existing_retention_conflict_still_uses_the_original_absence_observation(self):
        retained = self.declare_retained_file()
        self.arm_bind(finalize=False)
        self.f.result["checks"]["retained-delivery"] = {"sha256": self.f.ref(retained)["sha256"]}
        self.f.write(self.f.result_path, self.f.result)
        self.f.write(self.f.final_review_path, {
            "scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings",
            "result_sha256": self.f.ref(self.f.result_path)["sha256"],
        })
        self.call("finalize", *self.completion_args())
        legacy = self.legacy_resource(retained.parent)
        before = self.state.read_bytes()
        answer = self.call("inspect", ok=False)
        self.assertIn({"id": "resource:" + legacy["id"], "reason": "owned temporary path remains"}, answer["failures"])
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(retained.is_file())

    def test_worktree_absence_cannot_hide_record_cleanup(self):
        self.record_fixture()
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "protected", *self.basis())
        resource = self.f.root / "resource.json"
        self.f.write(resource, {"kind": "worktree_absent", "target": {
            "repository": str(self.f.repo), "path": str(self.records)}})
        before = self.state.read_bytes()
        self.call("attach", "--id", "protected", "--resource", str(resource), *self.basis(), ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_bind_rejects_previously_attached_legacy_scope_cleanup(self):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.f.seed["state_path"] = str(self.state)
        self.f.freeze()
        self.call("reserve", "--id", "early", *self.basis())
        resource = self.f.root / "resource.json"
        self.f.write(resource, {"kind": "absent", "target": {"path": str(self.f.scope_path)}})
        self.call("attach", "--id", "early", "--resource", str(resource), *self.basis())
        before = self.state.read_bytes()
        self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                  "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"], ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_legacy_request_review_and_pointer_are_protected_but_sibling_scratch_is_valid(self):
        self.arm_bind(finalize=False)
        for number, target in enumerate((self.f.request, self.f.scope_path, self.f.review_path, self.state)):
            self.call("reserve", "--id", f"protected-{number}", *self.basis())
            resource = self.f.root / "resource.json"
            self.f.write(resource, {"kind": "absent", "target": {"path": str(target)}})
            before = self.state.read_bytes()
            self.call("attach", "--id", f"protected-{number}", "--resource", str(resource), *self.basis(), ok=False)
            self.assertEqual(self.state.read_bytes(), before)
        self.call("reserve", "--id", "ordinary", *self.basis())
        self.f.write(resource, {"kind": "absent", "target": {"path": str(self.f.root / "ordinary-scratch")}})
        self.call("attach", "--id", "ordinary", "--resource", str(resource), *self.basis())

    def test_later_activation_of_cleanup_target_as_input_is_rejected_before_cas(self):
        self.arm_bind(finalize=False)
        cases = [("finalize", self.f.result_path), ("complete", self.f.final_review_path),
                 ("outcome", self.f.root / "later-status.json")]
        for number, (command, target) in enumerate(cases):
            if command == "outcome":
                target.write_text("Exact stop evidence")
            self.call("reserve", "--id", f"later-{number}", *self.basis())
            resource = self.f.root / "later-resource.json"
            self.f.write(resource, {"kind": "absent", "target": {"path": str(target)}})
            self.call("attach", "--id", f"later-{number}", "--resource", str(resource), *self.basis())
            before = self.state.read_bytes()
            args = (["--status", "waiting", "--basis", str(target), "--basis-sha256", self.f.ref(target)["sha256"]]
                    if command == "outcome" else self.completion_args())
            self.call(command, *args, ok=False)
            self.assertEqual(self.state.read_bytes(), before)

    def test_fixed_cleanup_cannot_cover_record_children(self):
        self.record_fixture()
        self.f.seed["checks"].append({"id": "unsafe", "category": "temporary_resources", "kind": "absent",
                                     "target": {"path": str(self.records / "scratch")}})
        self.f.reset_categories()
        with self.assertRaisesRegex(h.c.CompletionError, "active completion records"):
            h.c.prepare(self.f.seed)

    def test_outcome_can_preserve_status_when_original_scope_is_unavailable(self):
        self.arm_bind(finalize=False)
        status = self.f.root / "status.json"
        status.write_text("Original scope is unavailable; preserve pending work")
        self.f.scope_path.unlink()
        self.call("outcome", "--status", "waiting", "--basis", str(status),
                  "--basis-sha256", self.f.ref(status)["sha256"])
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state["outcome"], "waiting")
        self.assertEqual(state["scope"], self.f.scope_ref)
        self.assertEqual(state["status_basis"], self.f.ref(status))

    def test_outcome_rejects_activation_of_a_fixed_legacy_cleanup_target(self):
        status = self.f.root / "later-status.json"
        status.write_text("Status evidence must remain available")
        self.f.seed["checks"].append({"id": "later-status", "category": "temporary_resources", "kind": "absent",
                                     "target": {"path": str(status)}})
        self.f.reset_categories()
        self.arm_bind(finalize=False)
        before = self.state.read_bytes()
        self.call("outcome", "--status", "waiting", "--basis", str(status),
                  "--basis-sha256", self.f.ref(status)["sha256"], ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def basis(self):
        return ["--basis", str(self.f.owner), "--basis-sha256", self.f.ref(self.f.owner)["sha256"]]

    def process_repair_fixture(self, identity=None):
        self.record_fixture(); self.arm_bind(finalize=True)
        state = json.loads(self.state.read_bytes())
        resource = {"id": "legacy-process", "kind": "process_absent",
                    "target": {"pid": 99999999, "identity": identity}, "basis": self.f.ref(self.f.owner)}
        # Historical malformed state fixture; never admitted through new attach.
        state["resources"].append(resource); self.f.write(self.state, state)
        observed = "Sun Nov 15 00:00:00 2026     synthetic-test-process"
        source = self.f.root / "process-observation.json"
        self.f.write(source, {"pid": resource["target"]["pid"], "identity": observed,
                             "source_tool": "synthetic-fixture", "source_call_id": "fixture-observation"})
        proof = {"task_id": state["task_id"], "session_id": state["session_id"],
                 "request_digest": self.f.seed["request_digest"], "scope_sha256": state["scope"]["sha256"],
                 "previous_state_sha256": h.c.sha(self.state.read_bytes()), "resource": resource,
                 "identity": observed, "source": self.f.ref(source),
                 "reason": "Controlled historical observation fixture", "previous_final_review": state["final_review"]}
        evidence = self.f.root / "process-repair.json"; review = self.f.root / "process-repair-review.json"
        def write_proof(value):
            self.f.write(evidence, value)
            self.f.write(review, {"scope_sha256": state["scope"]["sha256"],
                "evidence_sha256": self.f.ref(evidence)["sha256"],
                "resource_sha256": h.c.sha(h.c.canonical(resource)),
                "previous_state_sha256": h.c.sha(self.state.read_bytes()), "status": "No Findings"})
        write_proof(proof)
        def arguments():
            return [*self.goal_args(), "--id", resource["id"], "--evidence", str(evidence),
                    "--evidence-sha256", self.f.ref(evidence)["sha256"], "--review", str(review),
                    "--review-sha256", self.f.ref(review)["sha256"]]
        return state, proof, evidence, review, source, write_proof, arguments

    def test_attach_rejects_invalid_process_handles_without_publishing(self):
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "process", *self.basis())
        target = self.f.root / "process.json"
        before = self.state.read_bytes()
        observed = "Sun Nov 15 00:00:00 2026     fixture"
        invalid = [(123, None), (123, ""), (123, "no start identity")]
        invalid.extend((pid, observed) for pid in [True, 0, -1, 2**31])
        for pid, identity in invalid:
            with self.subTest(pid=pid, identity=identity):
                self.f.write(target, {"kind": "process_absent", "target": {"pid": pid, "identity": identity}})
                self.call("attach", "--id", "process", *self.basis(), "--resource", str(target), ok=False)
                self.assertEqual(self.state.read_bytes(), before)

    def test_attach_accepts_a_live_observed_process_without_requiring_absence(self):
        self.arm_bind(finalize=False)
        self.call("reserve", "--id", "process", *self.basis())
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        try:
            identity = h.c.process_identity(child.pid); self.assertIsNotNone(identity)
            target = self.f.root / "process.json"
            self.f.write(target, {"kind": "process_absent", "target": {"pid": child.pid, "identity": identity}})
            self.call("attach", "--id", "process", *self.basis(), "--resource", str(target))
            self.assertIsNone(child.poll())
        finally:
            child.terminate(); child.wait(timeout=3)

    def test_reviewed_null_identity_repair_preserves_history_and_completes_actual_owner(self):
        state, proof, evidence, review, source, _, arguments = self.process_repair_fixture()
        self.call("repair-process-record", *arguments())
        after = json.loads(self.state.read_bytes())
        for key in state.keys() - {"resources", "control_records", "final_review"}:
            self.assertEqual(after[key], state[key])
        self.assertEqual(after["control_records"][:len(state["control_records"])], state["control_records"])
        self.assertEqual(after["resources"][-1], {**state["resources"][-1],
            "target": {**state["resources"][-1]["target"], "identity": proof["identity"]}})
        self.assertIsNone(after["final_review"])
        retained = {(row["path"], row["sha256"]) for row in after["control_records"]}
        for ref in [self.f.ref(evidence), self.f.ref(review), self.f.ref(source), proof["previous_final_review"]]:
            self.assertIn((ref["path"], ref["sha256"]), retained)
        self.call("complete", ok=False)  # New review cannot be omitted.
        fresh = h.c.final_review_fields(after["scope"], json.loads(self.f.scope_path.read_bytes()), after,
            self.f.ref(self.f.result_path)["sha256"], str(self.f.final_review_path), fresh_inventory=True)
        self.f.write(self.f.final_review_path, fresh)
        self.call("complete", *self.completion_args())
        self.assertFalse(self.state.exists()); self.assertFalse(self.records.exists())

    def test_process_repair_rejects_changed_goal_resource_observation_or_review(self):
        state, proof, evidence, review, source, write_proof, arguments = self.process_repair_fixture()
        before = self.state.read_bytes()
        mutations = [lambda p: p.update(scope_sha256="f"*64),
                     lambda p: p.update(previous_state_sha256="0"*64),
                     lambda p: p["resource"]["target"].update(pid=99999998),
                     lambda p: p.update(identity="Sun Nov 15 01:00:00 2026     different-observation")]
        for mutation in mutations:
            value = json.loads(json.dumps(proof)); mutation(value); write_proof(value)
            self.call("repair-process-record", *arguments(), ok=False)
            self.assertEqual(self.state.read_bytes(), before)
        write_proof(proof)
        value = json.loads(review.read_bytes()); value["status"] = "unreviewed"; self.f.write(review, value)
        self.call("repair-process-record", *arguments(), ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        write_proof(proof); source.unlink()
        self.call("repair-process-record", *arguments(), ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_process_repair_cannot_overwrite_a_known_identity(self):
        _, _, _, _, _, _, arguments = self.process_repair_fixture("Sun Nov 15 00:00:00 2026     already-recorded")
        before = self.state.read_bytes()
        self.call("repair-process-record", *arguments(), ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_process_repair_does_not_supplement_a_currently_live_pid(self):
        _, _, _, _, _, _, arguments = self.process_repair_fixture()
        before = self.state.read_bytes()
        with mock.patch.object(h.c, "process_identity", return_value="Sun Nov 15 01:00:00 2026     live-process"), \
                redirect_stdout(io.StringIO()):
            code = h.main(["--bindings", str(self.root), "repair-process-record",
                "--session", self.f.seed["session_id"], "--expected-sha256", h.c.sha(before), *arguments()])
        self.assertEqual(code, 2)
        self.assertEqual(self.state.read_bytes(), before)

    def test_process_repair_rechecks_recovered_observer_before_running_ps(self):
        state, proof, evidence, review, _, write_proof, arguments = self.process_repair_fixture()
        state["observer_runtime_recovery"] = {"evidence": self.f.ref(evidence), "review": self.f.ref(review)}
        self.f.write(self.state, state)
        before = self.state.read_bytes()
        write_proof({**proof, "previous_state_sha256": h.c.sha(before)})
        with (mock.patch.object(h.c, "github_observer_scope", side_effect=h.c.CompletionError("ps digest changed")) as guard,
              mock.patch.object(h.c, "process_identity") as process, redirect_stdout(io.StringIO()) as output):
            code = h.main(["--bindings", str(self.root), "repair-process-record",
                "--session", self.f.seed["session_id"], "--expected-sha256", h.c.sha(before), *arguments()])
        self.assertEqual(code, 2, output.getvalue())
        guard.assert_called_once()
        process.assert_not_called()
        self.assertEqual(self.state.read_bytes(), before)

    def test_installed_cli_does_not_create_local_bytecode(self):
        runtime = self.f.root / "runtime"; runtime.mkdir()
        import shutil
        for name in ("completion_hook.py", "completion_adapter.py", "check_completion.py"):
            shutil.copyfile(SCRIPT.with_name(name), runtime / name)
        done = subprocess.run([sys.executable, "-I", str(runtime / "completion_hook.py"), "--bindings", str(self.root), "hook"],
                              input=json.dumps(self.payload).encode(), capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse((runtime / "__pycache__").exists())

    def test_released_and_read_only_are_quiet_only_for_the_exact_closed_turn(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE work(id,metadata,outcome,state,cleanup_at);
            CREATE TABLE turns(session,id,work_id,data);
            CREATE TABLE outbox(id,data);
        """)
        store = mock.Mock()
        store.connection.return_value = db
        module = mock.Mock()
        module.consume_hook.side_effect = lambda *_: {}
        payload = {**self.payload, "turn_id":"current"}
        db.execute("INSERT INTO turns VALUES (?,?,?,?)", (payload["session_id"], "current", "a",
                   json.dumps({"work_binding":{"kind":"explicit","task_id":"a"}})))
        db.execute("INSERT INTO work VALUES ('a','{}',?,'completed','now')",
                   (json.dumps({"cleanup":{"complete":True,"binding_released":True}}),))
        with mock.patch.object(h, "measurement_store", return_value=(module,store)):
            def stop(**changes):
                return h.hook({**payload,**changes}, self.root, self.f.root/"records")
            self.assertEqual(stop(), {})
            for other in [{"turn_id":None}, {"turn_id":"later"}, {"session_id":"another"}]:
                self.assertIn("systemMessage", stop(**other))
            db.execute("UPDATE work SET outcome=?", (json.dumps({"cleanup":{"complete":True}}),))
            self.assertIn("systemMessage", stop())
            db.execute("UPDATE work SET metadata=?", (json.dumps({"read_only":True}),))
            self.assertEqual(stop(), {})
            db.execute("INSERT INTO outbox VALUES ('a','{}')")
            self.assertIn("systemMessage", stop())
            db.execute("DELETE FROM outbox")
            db.execute("INSERT INTO outbox VALUES ('other',?)",
                       (json.dumps({"session_id":payload["session_id"],"measurement_turns":["current"]}),))
            self.assertIn("systemMessage", stop())
            db.execute("DELETE FROM outbox")
            db.execute("UPDATE work SET state='reopened'")
            self.assertIn("systemMessage", stop())
            db.execute("UPDATE work SET state='completed'")
            db.execute("UPDATE turns SET data='{}'")
            self.assertIn("systemMessage", stop())

    def test_unbound_guidance_and_context_have_no_inspection(self):
        with mock.patch.object(h.c, "check_scope", side_effect=AssertionError("unbound must not inspect")):
            self.assertNotIn("decision", h.hook(self.payload, self.root))
            for event in ("SessionStart", "UserPromptSubmit"):
                answer = h.hook({**self.payload, "hook_event_name": event}, self.root)
                self.assertIn(self.payload["session_id"], answer["hookSpecificOutput"]["additionalContext"])

    def test_fresh_cli_covers_external_worktree_of_desktop_repository(self):
        import shutil
        runtime = self.f.root / ".github" / "scripts"
        runtime.mkdir(parents=True)
        for name in ("completion_hook.py", "completion_adapter.py", "check_completion.py"):
            shutil.copyfile(SCRIPT.with_name(name), runtime / name)
        with tempfile.TemporaryDirectory() as temporary:
            linked = Path(temporary).resolve() / "linked"
            self.f.git("worktree", "add", "--detach", str(linked), "HEAD")
            before = (self.f.git("status", "--porcelain"), self.f.git("worktree", "list", "--porcelain"))
            try:
                for event in ("SessionStart", "UserPromptSubmit", "Stop"):
                    with self.subTest(event=event):
                        payload = {**self.payload, "cwd": str(linked), "hook_event_name": event}
                        done = subprocess.run([sys.executable, "-I", str(runtime / "completion_hook.py"),
                                               "--bindings", str(self.root), "hook"],
                                              input=json.dumps(payload).encode(), capture_output=True, timeout=10)
                        self.assertEqual(done.returncode, 0, done.stdout)
                        answer = json.loads(done.stdout)
                        if event == "Stop":
                            self.assertIn("systemMessage", answer)
                        else:
                            self.assertIn(self.payload["session_id"], answer["hookSpecificOutput"]["additionalContext"])
                        self.assertNotIn("decision", answer)
                self.assertEqual((self.f.git("status", "--porcelain"), self.f.git("worktree", "list", "--porcelain")), before)
                self.assertFalse(self.root.exists())
                self.assertFalse((runtime / "__pycache__").exists())
            finally:
                self.f.git("worktree", "remove", str(linked))

    def test_unbound_foreign_repository_and_unavailable_git_are_not_adopted(self):
        payload = {**self.payload, "cwd": str(self.f.repo)}
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            self.assertEqual(h.hook({**payload, "hook_event_name": event}, self.root), {})
        with mock.patch.object(h.c, "git", side_effect=h.c.CompletionError("synthetic unavailable Git")):
            self.assertEqual(h.hook(payload, self.root), {})
        self.assertFalse(self.root.exists())

    def test_armed_missing_scope_continues_once_then_reports_unfinished(self):
        self.call("arm", "--task-id", self.f.seed["task_id"])
        self.assertEqual(h.hook(self.payload, self.root)["decision"], "block")
        self.assertNotIn("decision", h.hook({**self.payload, "stop_hook_active":True}, self.root))
        self.call("unbind", ok=False)

    def test_actual_cli_reserves_and_attaches_owned_path_until_absent(self):
        self.arm_bind()
        self.call("reserve", "--id", "temporary", *self.basis())
        self.assertEqual(h.hook(self.payload, self.root)["decision"], "block")
        temporary = self.f.root / "owned-temporary.txt"; temporary.write_text("helper")
        resource = self.f.root / "resource.json"
        resource.write_text(json.dumps({"kind":"absent", "target":{"path":str(temporary)}}))
        self.call("attach", "--id", "temporary", "--resource", str(resource), *self.basis())
        self.call("inspect", ok=False)
        temporary.unlink()
        answer = self.call("inspect")
        self.assertTrue(answer["complete"])
        self.assertNotIn("decision", h.hook(self.payload, self.root))
        self.call("unbind")
        self.assertFalse(self.state.exists())

    def test_waiting_never_means_completed_and_scope_cannot_be_replaced(self):
        self.arm_bind()
        self.call("outcome", "--status", "waiting", *self.basis())
        answer = h.hook(self.payload, self.root)
        self.assertIn("미완료", answer["systemMessage"])
        self.call("inspect", ok=False)
        self.call("release", ok=False)
        self.call("bind", "--scope", str(self.f.scope_path), "--scope-sha256", self.f.scope_ref["sha256"],
                  "--review", str(self.f.review_path), "--review-sha256", self.f.ref(self.f.review_path)["sha256"], ok=False)
        self.call("outcome", "--status", "working", *self.basis())
        self.assertTrue(self.call("inspect")["complete"])

    def test_ready_waiting_scope_gets_one_same_task_continuation_without_closing(self):
        self.record_fixture()
        self.arm_bind()
        self.call("outcome", "--status", "waiting", *self.basis())
        before = self.state.read_bytes()
        self.assertNotIn("decision", h.hook(self.payload, self.root))
        with mock.patch.object(h, "same_work_turn", return_value=True):
            answer = h.hook(self.payload, self.root)
            self.assertEqual(answer["decision"], "block")
            self.assertIn("outcome working", answer["reason"])
            self.assertIn("complete", answer["reason"])
            self.assertNotIn("decision", h.hook({**self.payload, "stop_hook_active": True}, self.root))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(self.records.exists())
        self.call("inspect", ok=False)
        self.call("outcome", "--status", "working", *self.basis())
        self.assertTrue(self.call("complete")["binding_released"])
        self.assertFalse(self.records.exists())

    def test_waiting_scope_with_unresolved_resource_does_not_continue(self):
        self.arm_bind()
        self.call("reserve", "--id", "still-owned", *self.basis())
        self.call("outcome", "--status", "waiting", *self.basis())
        before = self.state.read_bytes()
        with mock.patch.object(h, "same_work_turn", return_value=True):
            answer = h.hook(self.payload, self.root)
        self.assertIn("waiting", answer["systemMessage"])
        self.assertNotIn("decision", answer)
        self.assertEqual(self.state.read_bytes(), before)

    def test_gh_override_leaves_local_scope_intact_and_only_offers_one_continuation(self):
        self.arm_bind(finalize=False)
        scope = h.c.read_control(self.f.scope_ref)
        repo = scope["repositories"][0]
        h.c.git(repo, "remote", "add", "github", "https://github.com/fixture/testing.git")
        self.call("reserve", "--id", "remote-branch", *self.basis())
        resource = self.f.root / "remote-branch.json"
        self.f.write(resource, {"kind": "remote_ref_absent", "target": {
            "repository": repo, "remote": "github", "ref": "refs/heads/temporary"}})
        self.call("attach", "--id", "remote-branch", "--resource", str(resource), *self.basis())
        basis = self.f.root / "observer-blocker.json"
        self.f.write(basis, {"reason": {"complete": False, "error": "GitHub observer unavailable"},
                             "task_id": scope["task_id"], "request_digest": scope["request_digest"],
                             "scope_sha256": self.f.scope_ref["sha256"]})
        self.call("outcome", "--status", "waiting", "--basis", str(basis),
                  "--basis-sha256", self.f.ref(basis)["sha256"])
        before = self.state.read_bytes()
        gh = self.f.root / "gh"
        gh.write_text("#!/bin/sh\necho '[]'\n")
        gh.chmod(0o700)
        with mock.patch.dict(os.environ, {h.c.GITHUB_OBSERVER_ENV: str(gh)}):
            self.assertEqual(h.c.scope_environment(scope), scope["environment"])
            answer = h._hook(self.payload, self.root)
            self.assertIn("recover-github-observer", answer["systemMessage"])
            self.assertNotIn("decision", answer)
            with mock.patch.object(h, "same_work_turn", return_value=True):
                self.assertEqual(h._hook(self.payload, self.root)["decision"], "block")
                self.assertNotIn("decision", h._hook({**self.payload, "stop_hook_active": True}, self.root))
            evidence = self.f.root / "gh-recovery.json"
            review = self.f.root / "gh-review.json"
            self.f.write(evidence, {"scope_sha256": self.f.scope_ref["sha256"], "task_id": scope["task_id"],
                                    "request_digest": scope["request_digest"], "previous_state_sha256": h.c.sha(before),
                                    "authorization": self.f.ref(basis), "observer": self.f.ref(gh)})
            self.f.write(review, {"scope_sha256": self.f.scope_ref["sha256"],
                                  "github_observer_recovery_sha256": self.f.ref(evidence)["sha256"],
                                  "status": "No Findings"})
            args = ("--evidence", str(evidence), "--evidence-sha256", self.f.ref(evidence)["sha256"],
                    "--review", str(review), "--review-sha256", self.f.ref(review)["sha256"])
            self.assertEqual(self.state.read_bytes(), before)
            gh.write_text("#!/bin/sh\nexit 2\n")
            self.call("recover-github-observer", *args, ok=False)
            self.assertEqual(self.state.read_bytes(), before)
            gh.write_text("#!/bin/sh\necho '[]'\n")
            self.call("recover-github-observer", *args)
            state, _ = h.load_state(self.state)
            self.assertEqual(state["outcome"], "waiting")
            self.assertEqual(h.c.filesystem_scope(self.f.scope_ref, scope, state)["environment"]["binaries"]["gh"], str(gh))
            self.assertEqual(h.c.read_control(self.f.scope_ref), scope)
            self.exercise_observer_runtime_recovery(scope)

    def test_observer_runtime_recovery_accepts_frozen_github_observer_without_prior_recovery(self):
        gh = self.f.root / "gh"
        gh.write_text("#!/bin/sh\necho '[]'\n")
        gh.chmod(0o700)
        with mock.patch.dict(os.environ, {h.c.GITHUB_OBSERVER_ENV: str(gh)}):
            self.arm_bind(finalize=False)
            scope = h.c.read_control(self.f.scope_ref)
            self.exercise_observer_runtime_recovery(scope, local_only=True)
            repo = scope["repositories"][0]
            h.c.git(repo, "remote", "add", "github", "https://github.com/fixture/testing.git")
            self.call("reserve", "--id", "remote-branch", *self.basis())
            resource = self.f.root / "remote-branch.json"
            self.f.write(resource, {"kind": "remote_ref_absent", "target": {
                "repository": repo, "remote": "github", "ref": "refs/heads/temporary"}})
            self.call("attach", "--id", "remote-branch", "--resource", str(resource), *self.basis())
            self.exercise_observer_runtime_recovery(scope)

    def exercise_observer_runtime_recovery(self, scope, *, local_only=False):
        self.call("outcome", "--status", "blocked", *self.basis())
        original, before = h.load_state(self.state)
        frozen = scope["environment"]
        evidence = self.f.root / "runtime-evidence.json"
        review = self.f.root / "runtime-review.json"
        changes = {"git": {"path": frozen["binaries"]["git"],
                           "previous_sha256": frozen["binary_sha256"]["git"], "sha256": h.c.sha(b"new git")}}
        real = h.c.environment(frozen["workspace"])
        current = {**real, "binary_sha256": {**real["binary_sha256"], "git": changes["git"]["sha256"]}}
        ca = frozen["https_ca"]
        if ca:
            changes["https_ca"] = {"path": ca["path"], "previous_sha256": ca["sha256"], "sha256": h.c.sha(b"new CA")}
            current["https_ca"] = {"path": ca["path"], "sha256": changes["https_ca"]["sha256"]}
        proof = {"scope_sha256": self.f.scope_ref["sha256"], "task_id": scope["task_id"],
                 "request_digest": scope["request_digest"], "previous_state_sha256": before,
                 "authorization": original["status_basis"], "changes": changes}

        def run(command, *args, ok=True, pointer_sha=None):
            output = io.StringIO()
            with redirect_stdout(output):
                code = h.main(["--bindings", str(self.root), command, "--session", scope["session_id"],
                               "--expected-sha256", pointer_sha or h.c.sha(self.state.read_bytes()), *args])
            self.assertEqual(code, 0 if ok else 2, output.getvalue())

        def recover(*, claimed=proof, observed=current, valid_review=True, pointer_sha=None, ok=False):
            self.f.write(evidence, claimed)
            self.f.write(review, {"scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings",
                                  "observer_runtime_recovery_sha256": self.f.ref(evidence)["sha256"] if valid_review else "0" * 64})
            with mock.patch.object(h.c, "environment", return_value=observed):
                run("recover-observer-runtime", "--evidence", str(evidence), "--evidence-sha256", self.f.ref(evidence)["sha256"],
                    "--review", str(review), "--review-sha256", self.f.ref(review)["sha256"], ok=ok, pointer_sha=pointer_sha)
            if not ok:
                self.assertEqual(h.c.sha(self.state.read_bytes()), before)

        if local_only:
            recover()
            return
        recover(pointer_sha="0" * 64)
        recover(claimed={**proof, "previous_state_sha256": "0" * 64})
        recover(claimed={**proof, "authorization": {**proof["authorization"], "sha256": "0" * 64}})
        recover(valid_review=False)
        recover(observed=real)
        for name, value in (("settings_sha256", "0" * 64), ("workspace", str(self.f.root)),
                            ("python", str(self.f.root / "python"))):
            with self.subTest(extra_change=name):
                recover(observed={**current, name: value})
        for name in ("git", "gh", "ps"):
            with self.subTest(changed_path=name):
                recover(observed={**current, "binaries": {**current["binaries"], name: str(self.f.root / ("new-" + name))}})
        for name in ("gh", "ps"):
            with self.subTest(extra_digest=name):
                recover(observed={**current, "binary_sha256": {**current["binary_sha256"], name: "0" * 64}})
        if ca:
            recover(observed={**current, "https_ca": {**current["https_ca"], "path": str(self.f.root / "ca.pem")}})
            recover(claimed={**proof, "changes": {"git": changes["git"]}})
        recover(ok=True)

        recovered, _ = h.load_state(self.state)
        for name, value in original.items():
            if name != "control_records":
                self.assertEqual(recovered[name], value, name)
        self.assertEqual(recovered["control_records"][:len(original["control_records"])], original["control_records"])
        self.assertEqual(h.c.read_control(self.f.scope_ref), scope)
        evidence.unlink()
        review.unlink()
        late_resource = self.f.root / "late-remote-resource.json"
        self.f.write(late_resource, {"kind": "remote_ref_absent", "target": {
            "repository": scope["repositories"][0], "remote": "github", "ref": "refs/heads/late-temporary"}})
        with mock.patch.object(h.c, "environment", return_value=current):
            run("reserve", "--id", "late-remote", *self.basis())
        _, after = h.load_state(self.state)
        with mock.patch.object(h.c, "environment", return_value=real), mock.patch.object(h.c, "remote_identity") as remote:
            run("reserve", "--id", "after-recovery", *self.basis(), ok=False)
            run("attach", "--id", "late-remote", "--resource", str(late_resource), *self.basis(), ok=False)
            remote.assert_not_called()
        self.assertEqual(h.c.sha(self.state.read_bytes()), after)
        with mock.patch.object(h.c, "environment", return_value=current):
            run("attach", "--id", "late-remote", "--resource", str(late_resource), *self.basis())
            run("reserve", "--id", "after-recovery", *self.basis())
            resource = self.f.root / "absent-resource.json"
            self.f.write(resource, {"kind": "absent", "target": {"path": str(self.f.root / "already-absent")}})
            run("attach", "--id", "after-recovery", "--resource", str(resource), *self.basis())
            run("outcome", "--status", "working", *self.basis())
            final_review = h.c.final_review_fields(self.f.scope_ref, scope, recovered, self.f.ref(self.f.result_path)["sha256"],
                                                  str(self.f.final_review_path))
            for name in ("observer_runtime_recovery", "github_observer_recovery"):
                if name in recovered:
                    self.assertEqual(final_review[name + "_sha256"], recovered[name]["evidence"]["sha256"])
            self.f.write(self.f.final_review_path, final_review)
            run("complete", *self.goal_args(), *self.completion_args())
        self.assertFalse(self.state.exists())

    def test_configuration_rotates_owned_observer_path(self):
        paths = [self.f.root / prefix / "gh" for prefix in ("old folder", "new folder")]
        for gh in paths:
            gh.parent.mkdir()
            gh.touch(mode=0o700)
        with mock.patch.dict(os.environ, {h.c.GITHUB_OBSERVER_ENV: str(paths[0])}):
            original = h.configuration({})
        with mock.patch.dict(os.environ, {h.c.GITHUB_OBSERVER_ENV: str(paths[1])}):
            updated = h.configuration(original)
            self.assertEqual(h.configuration(updated), updated)
        self.assertIn(str(paths[1]), updated["hooks"]["Stop"][0]["hooks"][0]["command"])

    def test_terminal_release_preserves_unfinished_goal_and_allows_session_reuse(self):
        self.arm_bind()
        self.call("outcome", "--status", "cancelled", *self.basis())
        self.call("release", ok=False)  # completed review cannot authorize stopped release
        reviewed = json.loads(self.f.final_review_path.read_text()); reviewed["disposition"] = "stopped"
        self.f.final_review_path.write_text(json.dumps(reviewed))
        self.call("finalize", "--result", str(self.f.result_path), "--review", str(self.f.final_review_path),
                  "--review-sha256", self.f.ref(self.f.final_review_path)["sha256"])
        answer = self.call("release")
        self.assertFalse(answer["complete"]); self.assertTrue(answer["stopped"])
        self.assertTrue(self.f.scope_path.exists()); self.assertTrue(self.f.result_path.exists())
        self.call("arm", "--task-id", "new-synthetic-task")

    def test_stopped_release_does_not_require_unproduced_goal_evidence(self):
        report = self.f.root / "unproduced-quality.json"
        self.f.seed["checks"].append({"id": "quality", "category": "quality", "kind": "evidence",
            "target": {"path": str(report), "assertions": [{"path": ["passed"], "equals": True}]}})
        self.f.reset_categories()
        self.arm_bind(finalize=False)
        self.f.result["checks"]["quality"] = {}
        self.f.write(self.f.result_path, self.f.result); self.f.final_review()
        before = self.state.read_bytes()
        self.call("finalize", *self.completion_args(), ok=False)  # a completion review still needs the evidence bytes
        self.assertEqual(self.state.read_bytes(), before)
        self.call("outcome", "--status", "cancelled", *self.basis())
        reviewed = json.loads(self.f.final_review_path.read_bytes()); reviewed["disposition"] = "stopped"
        self.f.write(self.f.final_review_path, reviewed)
        self.call("finalize", *self.completion_args())
        self.call("outcome", "--status", "working", *self.basis())
        self.assertIn("final review", self.call("complete", *self.completion_args(), ok=False)["error"])
        self.call("outcome", "--status", "waiting", *self.basis())
        self.call("finalize", *self.completion_args())  # waiting-only owner rechecks reach the same capture
        self.call("outcome", "--status", "cancelled", *self.basis())
        answer = self.call("release")
        self.assertFalse(answer["complete"]); self.assertTrue(answer["stopped"])
        self.assertTrue(answer["observed"]["quality"]["unfulfilled"]); self.assertFalse(self.state.exists())

    def stopped_record_fixture(self):
        self.record_fixture(nested=True)
        self.arm_bind()
        self.retained = self.f.root / "owner-records"
        self.retained.mkdir()
        for source in (self.f.scope_path, self.f.result_path):
            (self.retained / source.name).write_bytes(source.read_bytes())
        self.stop_basis = self.retained / "disposition.json"
        self.f.write(self.stop_basis, {"reason": "Owner retired a superseded experiment after accepting its output",
            "scope": self.f.ref(self.retained / self.f.scope_path.name),
            "result": self.f.ref(self.retained / self.f.result_path.name)})
        self.call("outcome", "--status", "cancelled", "--basis", str(self.stop_basis),
                  "--basis-sha256", self.f.ref(self.stop_basis)["sha256"])
        reviewed = json.loads(self.f.final_review_path.read_bytes())
        reviewed["disposition"] = "stopped"
        self.f.write(self.f.final_review_path, reviewed)
        self.call("finalize", *self.completion_args())

    def test_terminal_release_removes_reviewed_records_without_claiming_goal_success(self):
        self.stopped_record_fixture()
        scope = (self.retained / "scope.json").read_bytes()
        result = (self.retained / "result.json").read_bytes()
        before = self.state.read_bytes()
        self.call("release", "--task-id", "different-goal", ok=False)
        self.call("release", "--request-digest", "f" * 64, ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        answer = self.call("release")
        self.assertFalse(answer["complete"]); self.assertTrue(answer["stopped"])
        self.assertTrue(answer["binding_released"])
        self.assertFalse(self.state.exists()); self.assertFalse(self.records.exists())
        self.assertEqual((self.retained / "scope.json").read_bytes(), scope)
        self.assertEqual((self.retained / "result.json").read_bytes(), result)
        context = h.hook({**self.payload, "hook_event_name": "UserPromptSubmit"}, self.root)
        self.assertNotIn("기존 연결 작업", str(context))

    def test_terminal_release_can_leave_malformed_source_unfulfilled_but_checks_resources(self):
        source = self.f.seed['checks'][0]['target']
        source['ref'] = 'refs/heads/' + source.pop('main')
        def previously_bound(finalize=True):
            self.call('arm', '--task-id', self.f.seed['task_id'])
            self.f.seed['state_path'] = str(self.state)
            # Construct an already frozen input; new admission must never accept it.
            with mock.patch.object(fixture_module.c, 'validate_git_source_target'), \
                    mock.patch.object(fixture_module.c, 'validate_source_targets'):
                self.f.freeze()
            state, before = h.load_state(self.state)
            state.update(scope=self.f.scope_ref, review=self.f.ref(self.f.review_path))
            h.replace(self.state, state, before)
            if finalize:
                self.call('finalize', *self.completion_args())
        with mock.patch.object(self, 'arm_bind', side_effect=previously_bound):
            self.stopped_record_fixture()
        scope = json.loads(self.f.scope_path.read_bytes())
        # Successful completion still rejects the malformed source definition.
        with self.assertRaises(h.c.CompletionError):
            h.c.observe(scope['checks'][0], self.f.result['checks']['source'])
        remaining = self.f.root / 'unfinished-resource'
        remaining.write_text('synthetic task-owned resource')
        self.call('reserve', '--id', 'unfinished', *self.basis())
        resource = self.f.root / 'resource.json'
        self.f.write(resource, {'kind': 'absent', 'target': {'path': str(remaining)}})
        self.call('attach', '--id', 'unfinished', '--resource', str(resource), *self.basis())
        self.call('release', ok=False)
        self.assertTrue(self.state.exists()); self.assertTrue(self.records.exists())
        remaining.unlink()
        argv = ['--bindings', str(self.root), 'release', '--session', self.f.seed['session_id'],
                '--expected-sha256', h.c.sha(self.state.read_bytes()), *self.goal_args()]
        with mock.patch.object(h.c, 'canonical_main_refs', side_effect=AssertionError(
                'Stopped source is unfulfilled, not a main publication')), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(h.main(argv), 0)
        answer = json.loads(output.getvalue())
        self.assertTrue(answer['stopped']); self.assertFalse(answer['complete'])
        self.assertFalse(self.state.exists()); self.assertFalse(self.records.exists())

    def test_terminal_release_requires_disposition_outside_disposable_records(self):
        self.stopped_record_fixture()
        self.call("outcome", "--status", "cancelled", "--basis", str(self.f.request),
                  "--basis-sha256", self.f.ref(self.f.request)["sha256"])
        before = self.state.read_bytes()
        self.call("release", ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertTrue(self.records.exists())

    def test_partial_terminal_cleanup_preserves_outcome_and_owner_evidence(self):
        self.stopped_record_fixture()
        args = self.completion_args()
        argv = ["--bindings", str(self.root), "release", "--session", self.f.seed["session_id"],
                "--expected-sha256", self.f.ref(self.state)["sha256"], *self.goal_args()]
        original = h.os.unlink
        def interrupted(name, *positional, **keywords):
            if name == "request.txt": raise PermissionError("synthetic interrupted terminal cleanup")
            return original(name, *positional, **keywords)
        with mock.patch.object(h.os, "unlink", side_effect=interrupted), redirect_stdout(io.StringIO()):
            self.assertEqual(h.main(argv), 2)
        self.assertFalse(self.f.scope_path.exists()); self.assertTrue(self.records.exists())
        notice = h.hook(self.payload, self.root)
        self.assertIn("release를 재실행", notice["reason"])
        self.assertNotIn("complete/unbind", notice["reason"])
        before = self.state.read_bytes()
        self.call("complete", *args, ok=False)
        self.call("release", "--task-id", "different-goal", ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        basis = self.stop_basis.read_bytes()
        self.stop_basis.write_text("changed owner disposition")
        self.call("release", ok=False)
        self.stop_basis.write_bytes(basis)
        added = self.records / "unreviewed.txt"; added.write_text("late unreviewed file")
        self.call("release", ok=False); self.assertTrue(added.exists())
        added.unlink()
        answer = self.call("release")
        self.assertTrue(answer["stopped"]); self.assertFalse(answer["complete"])
        self.assertFalse(self.records.exists()); self.assertFalse(self.state.exists())

    def preserved_device_fixture(self, remote=False):
        self.f.preserved_source_fixture()
        self.root, self.state = self.f.root, self.f.state_path
        scope = json.loads(self.f.scope_path.read_bytes())
        state = json.loads(self.state.read_bytes())
        if remote:
            state["resources"].append({"id": "review-remote", "kind": "remote_ref_absent", "basis": self.f.ref(self.f.request),
                "target": {"repository": str(self.f.repo), "remote": "origin", "ref": "refs/heads/retired-review",
                           "remote_binding": h.c.remote_identity(str(self.f.repo), "origin")}})
        slots = [o["original"]["identity"] for o in scope["owners"] if "original" in o]
        slots += [b["identity"] for b in scope["baseline"]["repositories"].values()]
        for check in [*scope["checks"], *state["resources"]]:
            remote_binding = check["target"].get("remote_binding", {})
            slots.extend(remote_binding[k] for k in ("local", "destination") if k in remote_binding)
        rows = {}
        for slot in slots:
            after = {k: slot[k] for k in ("device", "inode")}
            slot["device"] += 100
            location = slot["common_dir"]
            rows[location] = {"path": location, "before": {k: slot[k] for k in ("device", "inode")}, "after": after}
        self.f.write(self.f.scope_path, scope); self.f.scope_ref = self.f.ref(self.f.scope_path)
        self.f.preservation["scope_sha256"] = self.f.scope_ref["sha256"]; self.f.write_preservation()
        state.update(scope=self.f.scope_ref, outcome="waiting", status_basis=self.f.ref(self.f.request),
                     source_preservation={"evidence": self.f.ref(self.f.preservation_path), "review": self.f.ref(self.f.preservation_review)})
        self.f.write(self.f.review_path, {"scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings"})
        state["review"] = self.f.ref(self.f.review_path); self.f.write(self.state, state)
        self.device_evidence = self.f.root / "device-evidence.json"
        self.device_review = self.f.root / "device-review.json"
        self.f.write(self.device_evidence, {"scope_sha256": self.f.scope_ref["sha256"], "task_id": scope["task_id"],
            "session_id": scope["session_id"], "previous_state_sha256": self.f.ref(self.state)["sha256"],
            "authorization": self.f.ref(self.f.request), "identities": list(rows.values())})
        self.review_device_evidence()
        return ["--evidence", str(self.device_evidence), "--evidence-sha256", self.f.ref(self.device_evidence)["sha256"],
                "--review", str(self.device_review), "--review-sha256", self.f.ref(self.device_review)["sha256"]]

    def review_device_evidence(self):
        self.f.write(self.device_review, {"scope_sha256": self.f.scope_ref["sha256"],
            "filesystem_recovery_sha256": self.f.ref(self.device_evidence)["sha256"], "status": "No Findings"})

    def assert_preserved_device_recovery(self, remote):
        args = self.preserved_device_fixture(remote)
        scope = self.f.scope_path.read_bytes()
        before = json.loads(self.state.read_bytes())
        self.call("recover-filesystem", *args)
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state["source_preservation"], before["source_preservation"])
        self.assertEqual(state["resources"], before["resources"])
        self.assertEqual(self.f.scope_path.read_bytes(), scope)
        self.call("recover-filesystem", *args, ok=False)
        self.f.result["scope_sha256"] = self.f.scope_ref["sha256"]
        self.f.write(self.f.result_path, self.f.result)
        self.f.write(self.f.final_review_path, {"scope_sha256": self.f.scope_ref["sha256"],
            "result_sha256": self.f.ref(self.f.result_path)["sha256"], "status": "No Findings",
            "source_preservation_sha256": state["source_preservation"]["evidence"]["sha256"],
            "filesystem_recovery_sha256": state["filesystem_recovery"]["evidence"]["sha256"]})
        self.call("outcome", "--status", "working", *self.basis())
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"]); self.assertFalse(self.state.exists())
        self.assertEqual(self.f.scope_path.read_bytes(), scope)

    def test_device_recovery_composes_preserved_source(self):
        self.assert_preserved_device_recovery(False)

    def test_device_recovery_projects_accumulated_remote_resources(self):
        self.assert_preserved_device_recovery(True)

    def test_device_recovery_still_rejects_replaced_inode(self):
        self.preserved_device_fixture(remote=True)
        value = json.loads(self.device_evidence.read_bytes())
        value["identities"][0]["after"]["inode"] += 1
        self.f.write(self.device_evidence, value); self.review_device_evidence()
        args = ["--evidence", str(self.device_evidence), "--evidence-sha256", self.f.ref(self.device_evidence)["sha256"],
                "--review", str(self.device_review), "--review-sha256", self.f.ref(self.device_review)["sha256"]]
        before = self.state.read_bytes()
        self.call("recover-filesystem", *args, ok=False)
        self.assertEqual(self.state.read_bytes(), before)

    def test_device_and_owner_recovery_are_atomic_and_keep_original_obligations(self):
        self.preserved_device_fixture(remote=True)
        owner = self.f.root / "concurrent-owner.md"
        original = self.f.root / "owner-original.md"; current = self.f.root / "owner-current.md"
        original.write_text("Original concurrent owner contract\n")
        current.write_text("Reviewed changed concurrent owner contract\n")
        owner.write_bytes(current.read_bytes())
        scope = json.loads(self.f.scope_path.read_bytes())
        scope["owners"].append({"path": str(owner), "sha256": self.f.ref(original)["sha256"]})
        self.f.write(self.f.scope_path, scope); self.f.scope_ref = self.f.ref(self.f.scope_path)
        self.f.preservation["scope_sha256"] = self.f.scope_ref["sha256"]; self.f.write_preservation()
        self.f.write(self.f.review_path, {"scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings"})
        state = json.loads(self.state.read_bytes())
        state.update(scope=self.f.scope_ref, review=self.f.ref(self.f.review_path),
                     source_preservation={"evidence": self.f.ref(self.f.preservation_path), "review": self.f.ref(self.f.preservation_review)})
        self.f.write(self.state, state)
        device = json.loads(self.device_evidence.read_bytes())
        device.update(scope_sha256=self.f.scope_ref["sha256"], previous_state_sha256=self.f.ref(self.state)["sha256"])
        self.f.write(self.device_evidence, device); self.review_device_evidence()
        recovery = self.f.root / "owner-recovery.json"; review = self.f.root / "owner-review.json"; companion = self.f.root / "companion.json"
        self.f.write(recovery, {"scope_sha256": self.f.scope_ref["sha256"], "task_id": scope["task_id"], "session_id": scope["session_id"],
            "authorization": self.f.ref(self.f.request), "owners": [{"owner_path": str(owner),
                "snapshots": {"original": self.f.ref(original), "current": self.f.ref(current)}}]})
        self.f.write(review, {"scope_sha256": self.f.scope_ref["sha256"], "recovery_sha256": self.f.ref(recovery)["sha256"], "status": "No Findings"})
        self.f.write(companion, {"evidence": self.f.ref(recovery), "review": self.f.ref(review)})
        args = ["--evidence", str(self.device_evidence), "--evidence-sha256", self.f.ref(self.device_evidence)["sha256"],
                "--review", str(self.device_review), "--review-sha256", self.f.ref(self.device_review)["sha256"]]
        before = self.state.read_bytes(); frozen = self.f.scope_path.read_bytes()
        for extra in ([], ["--owner-recovery", str(companion)],
                      ["--owner-recovery", str(companion), "--owner-recovery-sha256", "0" * 64]):
            self.call("recover-filesystem", *args, *extra, ok=False)
            self.assertEqual(self.state.read_bytes(), before)
        owner.write_text("Unreviewed concurrent drift")
        extra = ["--owner-recovery", str(companion), "--owner-recovery-sha256", self.f.ref(companion)["sha256"]]
        self.call("recover-filesystem", *args, *extra, ok=False)
        self.assertEqual(self.state.read_bytes(), before)
        owner.write_bytes(current.read_bytes())
        self.call("recover-filesystem", *args, *extra)
        after = json.loads(self.state.read_bytes())
        self.assertEqual(after["owner_recovery"], json.loads(companion.read_bytes()))
        self.assertEqual(after["resources"], state["resources"])
        self.assertEqual(self.f.scope_path.read_bytes(), frozen)
        self.assertEqual(after["source_preservation"], state["source_preservation"])
        self.call("inspect", ok=False)  # Old final review cannot cover newly combined bindings.

    def retained_checkout_fixture(self):
        self.arm_bind()
        self.f.git("switch", "-c", "feature-foreign-owner")
        self.foreign_basis = self.f.root / "foreign-checkout.json"
        self.foreign_basis.write_text("Independent owner uses this shared checkout; task main source is retained.\n")
        self.retained = {"name": "feature-foreign-owner", "owner": "independent task",
                         "basis": self.f.ref(self.foreign_basis)}
        self.f.result["checks"]["source"]["retained_branch"] = self.retained
        key = "git:" + str(self.f.repo) + ":ref:refs/heads/feature-foreign-owner"
        self.f.result["exceptions"][key] = {"owner": "independent task", "reason": "Preserve its shared checkout",
            "scope": key, "removal_condition": "That owner ends its task", "basis": [self.f.ref(self.foreign_basis)]}
        self.review_retained_result()

    def review_retained_result(self):
        self.f.write(self.f.result_path, self.f.result); self.f.final_review()

    def test_retained_foreign_checkout_completes_without_switching_or_deleting_it(self):
        self.retained_checkout_fixture()
        before = self.f.git("rev-parse", "HEAD")
        answer = self.call("complete", *self.completion_args())
        self.assertTrue(answer["complete"])
        self.assertEqual(answer["observed"]["source"]["retained_branch"], self.retained["name"])
        self.assertEqual(self.f.git("branch", "--show-current"), self.retained["name"])
        self.assertEqual(self.f.git("rev-parse", "HEAD"), before)

    def test_retained_foreign_checkout_requires_exact_reviewed_owner_and_name(self):
        self.retained_checkout_fixture()
        original = json.loads(json.dumps(self.f.result))
        for value in (None, {}, {**self.retained, "owner": ""}, {**self.retained, "basis": None},
                      {**self.retained, "name": "main"}, {**self.retained, "name": "another-branch"}):
            with self.subTest(value=value):
                self.f.result = json.loads(json.dumps(original))
                self.f.result["checks"]["source"]["retained_branch"] = value
                self.review_retained_result(); self.call("complete", *self.completion_args(), ok=False)
                self.assertTrue(self.state.exists())
        self.f.result = original; del self.f.result["checks"]["source"]["retained_branch"]
        self.review_retained_result(); self.call("complete", *self.completion_args(), ok=False)
        self.assertEqual(self.f.git("branch", "--show-current"), self.retained["name"])

    def test_retained_foreign_checkout_rejects_changed_basis(self):
        self.retained_checkout_fixture(); self.foreign_basis.write_text("Unreviewed owner change")
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.state.exists())

    def test_retained_foreign_checkout_rejects_divergent_head(self):
        self.retained_checkout_fixture()
        (self.f.repo / "foreign.txt").write_text("Other owner's new commit")
        self.f.git("add", "foreign.txt"); self.f.git("commit", "-m", "test: unrelated branch advance")
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.state.exists())

    def test_retained_foreign_checkout_still_checks_working_source_and_owned_resources(self):
        self.retained_checkout_fixture()
        source = self.f.repo / "tool.py"; original = source.read_bytes(); source.write_text("Unreviewed working source")
        self.call("complete", *self.completion_args(), ok=False); source.write_bytes(original)
        self.call("reserve", "--id", "still-owned-branch", *self.basis())
        resource = self.f.root / "branch-resource.json"
        self.f.write(resource, {"kind": "ref_absent", "target": {"repository": str(self.f.repo),
            "ref": "refs/heads/" + self.retained["name"]}})
        self.call("attach", "--id", "still-owned-branch", *self.basis(), "--resource", str(resource))
        self.call("complete", *self.completion_args(), ok=False)
        self.assertTrue(self.state.exists())

    def test_exact_owner_recovery_actual_cli_preserves_binding_and_unbinds(self):
        self.f.seed["state_path"] = str(self.state)
        frozen = self.f.recovery_fixture(two_owners=True)
        self.root.mkdir(mode=0o700)
        waiting = dict(self.f.state); waiting.pop("owner_recovery")
        waiting.update(outcome="waiting", status_basis=self.f.ref(self.f.request))
        self.f.write(self.state, waiting)
        args = ["--evidence", str(self.f.recovery_path), "--evidence-sha256", self.f.ref(self.f.recovery_path)["sha256"],
                "--review", str(self.f.recovery_review_path), "--review-sha256", self.f.ref(self.f.recovery_review_path)["sha256"]]
        before = self.state.read_bytes()
        bad = subprocess.run([sys.executable, "-I", str(SCRIPT), "--bindings", str(self.root), "recover-owner",
                              "--session", self.f.seed["session_id"], "--expected-sha256", "0" * 64, *args], capture_output=True)
        self.assertEqual(bad.returncode, 2); self.assertEqual(self.state.read_bytes(), before)
        self.call("recover-owner", *args)
        recovered = json.loads(self.state.read_bytes())
        self.assertEqual(recovered["outcome"], "waiting"); self.assertEqual(recovered["scope"], waiting["scope"])
        self.assertEqual(recovered["resources"], waiting["resources"]); self.assertEqual(recovered["status_basis"], waiting["status_basis"])
        preserved=self.state.read_bytes()
        for mutation in ('drop','replace-review'):
            proposed=json.loads(preserved)
            if mutation=='drop':proposed.pop('owner_recovery')
            else:proposed['owner_recovery']['review']=self.f.ref(self.f.owner)
            with self.subTest(mutation=mutation), self.assertRaisesRegex(h.c.CompletionError,'preserve owner state'):
                h.publish(self.state,proposed,h.c.sha(preserved))
            self.assertEqual(self.state.read_bytes(),preserved)
        self.call("recover-owner", *args, ok=False)
        self.call("outcome", "--status", "working", "--basis", str(self.f.request), "--basis-sha256", self.f.ref(self.f.request)["sha256"])
        self.assertTrue(self.call("inspect")["complete"])
        self.assertTrue(self.call("unbind")["complete"]); self.assertFalse(self.state.exists())
        self.assertEqual(self.f.scope_path.read_bytes(), frozen)

    def test_configuration_preserves_all_handlers_and_is_idempotent(self):
        original = {"description":"Existing owner", "hooks":{"Stop":[{"hooks":[{"type":"command", "command":"owner-command", "timeout":5}]}],
                                                        "Interrupt":[{"hooks":[{"type":"command", "command":"interrupt-owner"}]}]}}
        answer = h.configuration(original)
        self.assertEqual(answer["hooks"]["Stop"][0], original["hooks"]["Stop"][0])
        self.assertEqual(answer["hooks"]["Interrupt"], original["hooks"]["Interrupt"])
        self.assertEqual(h.configuration(answer), answer)
        self.assertEqual(len(original["hooks"]["Stop"]), 1)

    def filesystem_owner_fixture(self, external=False):
        self.f.seed["state_path"] = str(self.state)
        self.f.recovery_fixture()
        scope = json.loads(self.f.scope_path.read_bytes())
        if external:
            scope["repositories"] = []
            scope["baseline"]["repositories"] = {}
            scope["checks"] = [check for check in scope["checks"] if check["id"] != "source"]
            scope["categories"]["source"] = {"checks": [], "not_applicable": {
                "reason": "Synthetic app operation owns no Git changes; the contract owner is external.",
                "basis": [{"path": o["path"], "sha256": o["sha256"]} for o in scope["owners"]]}}
            self.f.result["checks"].pop("source")
        rows = {}
        slots = [x["identity"] for x in scope["baseline"]["repositories"].values()]
        for check in scope["checks"]:
            remote = check["target"].get("remote_binding", {})
            slots.extend(remote[k] for k in ("local", "destination") if k in remote)
        for slot in slots:
            location = slot["common_dir"]
            after = {k: slot[k] for k in ("device", "inode")}
            slot["device"] += 100
            rows[location] = {"path": location, "before": {k: slot[k] for k in ("device", "inode")}, "after": after}
        for slot in h.c.owner_identity_slots(self.f.recovery):
            location = slot["common_dir"]
            after = {k: slot[k] for k in ("device", "inode")}
            slot["device"] += 100
            rows[location] = {"path": location, "before": {k: slot[k] for k in ("device", "inode")}, "after": after}
        self.f.write(self.f.scope_path, scope); self.f.scope_ref = self.f.ref(self.f.scope_path)
        self.f.recovery["scope_sha256"] = self.f.scope_ref["sha256"]
        self.f.write(self.f.recovery_path, self.f.recovery)
        frozen_owner = self.f.recovery_path.read_bytes()
        self.f.write(self.f.recovery_review_path, {"scope_sha256": self.f.scope_ref["sha256"],
                    "recovery_sha256": self.f.ref(self.f.recovery_path)["sha256"], "status": "No Findings"})
        binding = {"evidence": self.f.ref(self.f.recovery_path), "review": self.f.ref(self.f.recovery_review_path)}
        self.f.write(self.f.review_path, {"scope_sha256": self.f.scope_ref["sha256"], "status": "No Findings"})
        waiting = {**self.f.state, "scope": self.f.scope_ref, "review": self.f.ref(self.f.review_path),
                   "owner_recovery": binding, "outcome": "waiting", "status_basis": self.f.ref(self.f.request)}
        self.root.mkdir(mode=0o700); self.f.write(self.state, waiting)
        evidence = self.f.root / "filesystem-evidence.json"; review = self.f.root / "filesystem-review.json"
        self.f.write(evidence, {"scope_sha256": self.f.scope_ref["sha256"], "task_id": scope["task_id"], "session_id": scope["session_id"],
             "previous_state_sha256": self.f.ref(self.state)["sha256"], "authorization": self.f.ref(self.f.request), "identities": list(rows.values())})
        self.f.write(review, {"scope_sha256": self.f.scope_ref["sha256"], "filesystem_recovery_sha256": self.f.ref(evidence)["sha256"], "status": "No Findings"})
        self.call("recover-filesystem", "--evidence", str(evidence), "--evidence-sha256", self.f.ref(evidence)["sha256"],
                  "--review", str(review), "--review-sha256", self.f.ref(review)["sha256"])
        final = json.loads(self.state.read_bytes())
        self.assertEqual(final["owner_recovery"], binding)
        self.assertIn("filesystem_recovery", final)
        self.assertEqual(self.f.recovery_path.read_bytes(), frozen_owner)
        self.f.result["scope_sha256"] = self.f.scope_ref["sha256"]
        self.f.write(self.f.result_path, self.f.result)
        self.f.write(self.f.final_review_path, {"scope_sha256": self.f.scope_ref["sha256"],
            "result_sha256": self.f.ref(self.f.result_path)["sha256"], "status": "No Findings",
            "owner_recovery_sha256": binding["evidence"]["sha256"],
            "filesystem_recovery_sha256": final["filesystem_recovery"]["evidence"]["sha256"]})
        self.call("outcome", "--status", "working", "--basis", str(self.f.request), "--basis-sha256", self.f.ref(self.f.request)["sha256"])
        self.call("finalize", "--result", str(self.f.result_path), "--review", str(self.f.final_review_path),
                  "--review-sha256", self.f.ref(self.f.final_review_path)["sha256"])
        self.assertTrue(self.call("inspect")["complete"])
        return binding, frozen_owner

    def test_filesystem_recovery_preserves_existing_owner_recovery(self):
        self.filesystem_owner_fixture()

    def test_device_then_owner_change_preserves_external_owner_identity_history(self):
        previous, frozen_owner = self.filesystem_owner_fixture(external=True)
        self.call("outcome", "--status", "waiting", "--basis", str(self.f.request), "--basis-sha256", self.f.ref(self.f.request)["sha256"])
        self.f.owner.write_text("Synthetic additional owner change after device review.\n")
        self.f.git("add", "README.md"); self.f.git("commit", "-m", "test: change external owner after device review")
        self.f.git("push", "origin", "main")
        revision = self.f.git("rev-parse", "HEAD")
        latest = json.loads(json.dumps(self.f.recovery))
        latest["previous"] = previous
        for owner in latest["owners"]:
            owner["identity"] = h.c.repo_identity(owner["repository"])
            owner["current"].update(revision=revision, sha256=self.f.ref(self.f.owner)["sha256"])
            target = owner["source"]["definition"]["target"]
            target["remote_binding"] = h.c.remote_identity(target["repository"], target["remote"])
            owner["source"]["expected"].update(local_revision=revision, remote_revision=revision)
            owner["source"]["expected"]["files"]["README.md"] = self.f.ref(self.f.owner)["sha256"]
        evidence = self.f.root / "next-owner.json"; review = self.f.root / "next-owner-review.json"
        self.f.write(evidence, latest)
        self.f.write(review, {"scope_sha256": self.f.scope_ref["sha256"], "recovery_sha256": self.f.ref(evidence)["sha256"], "status": "No Findings"})
        self.call("recover-owner", "--evidence", str(evidence), "--evidence-sha256", self.f.ref(evidence)["sha256"],
                  "--review", str(review), "--review-sha256", self.f.ref(review)["sha256"])
        state = json.loads(self.state.read_bytes())
        self.f.write(self.f.final_review_path, {"scope_sha256": self.f.scope_ref["sha256"],
            "result_sha256": self.f.ref(self.f.result_path)["sha256"], "status": "No Findings",
            "owner_recovery_sha256": self.f.ref(evidence)["sha256"],
            "filesystem_recovery_sha256": state["filesystem_recovery"]["evidence"]["sha256"]})
        self.call("outcome", "--status", "working", "--basis", str(self.f.request), "--basis-sha256", self.f.ref(self.f.request)["sha256"])
        self.call("finalize", "--result", str(self.f.result_path), "--review", str(self.f.final_review_path),
                  "--review-sha256", self.f.ref(self.f.final_review_path)["sha256"])
        self.assertTrue(self.call("inspect")["complete"])
        self.assertEqual(self.f.recovery_path.read_bytes(), frozen_owner)

    def test_stale_cas_and_changed_accepted_scope_refuse_completion(self):
        self.arm_bind()
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--bindings", str(self.root), "reserve", "--session", self.f.seed["session_id"],
                               "--expected-sha256", "1"*64, "--id", "bad", *self.basis()], capture_output=True)
        self.assertEqual(done.returncode, 2)
        self.f.scope_path.write_text("{}")
        self.assertNotIn("decision", h.hook(self.payload, self.root))
        state = json.loads(self.state.read_bytes())
        for row in state['control_records']:
            if row['path'] == str(self.f.scope_path):
                row['data'] = 'corrupt'
        self.state.write_text(json.dumps(state))
        self.assertEqual(h.hook(self.payload, self.root)["decision"], "block")


if __name__ == "__main__": unittest.main()
