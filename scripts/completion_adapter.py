"""Advisory Codex adapter; explicit completion can remove reviewed task-only records."""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import subprocess
from subprocess import TimeoutExpired
import sys
import tempfile
import time

# Hook observations must not create repository bytecode artifacts.
sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("completion", Path(__file__).with_name("check_completion.py"))
c = importlib.util.module_from_spec(SPEC)
def _load(spec, module):
    runtime = getattr(sys.modules.get("ledger_runtime"), "ACTIVE", None)
    if runtime:
        runtime.execute(Path(spec.origin), vars(module))
    else:
        spec.loader.exec_module(module)


_load(SPEC, c)
ROOT = Path(__file__).resolve().parents[1] / ".completion"
RECORD_PARENT_ENV = "CODEX_COMPLETION_RECORD_PARENT"
GUIDANCE = ("Desktop 저장소 변경 작업은 별도 정리 요청이 없어도 첫 변경·작업 branch/worktree 생성 전에 "
            "completion_hook.py arm으로 이 session_id를 연결하고 "
            "docs/task-completion.md의 범위 고정·검증·리뷰·실제 적용·자원 정리를 끝까지 수행하세요. "
            "정리에는 commit/main/remote, 실제 최신 사용본, 배포 판단·상태, 산출물, 브랜치/worktree, "
            "임시 파일/프로세스/탭/자식 작업, 중단 작업 재개가 포함됩니다. 명시적인 정리 요청도 같은 계약을 따릅니다. "
            "상태 보고는 실제 남은 조치를 쓰고 파일 손상·유실은 확인된 경우에만 보고하세요. "
            "읽기 전용 조사·리뷰와 단순 질문만 하는 작업은 새 변경 작업으로 추정하지 마세요. "
            "직접 작업의 완료 기록은 arm이 반환한 record_root에 모으고 scope에 고정하세요. "
            "complete/unbind/release 성공 시 검토된 임시 기록 폴더까지 제거하며 완료 receipt 파일을 다시 만들지 마세요. 완료는 현재 관측으로 확인하세요.")


def pointer(root, session):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", session):
        raise c.CompletionError("invalid session identity")
    return c.path(str(root)) / (session + ".json")


def temporary_record_parents():
    return (Path("/tmp"), Path("/var/tmp"), Path("/run"), Path("/dev/shm"), Path(tempfile.gettempdir()))


def new_record_directory():
    parent = c.path(os.environ.get(RECORD_PARENT_ENV, str(c.DIRECT_RECORD_PARENT)))
    if parent.resolve() != parent or any(parent.is_relative_to(p.resolve()) for p in temporary_record_parents()):
        raise c.CompletionError(f"{RECORD_PARENT_ENV} must name a real, non-temporary state directory")
    if c.inside_git_checkout(parent):
        raise c.CompletionError(f"{RECORD_PARENT_ENV} must be outside Git checkouts")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.stat()
    if parent.resolve() != parent or not parent.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise c.CompletionError(f"{RECORD_PARENT_ENV} must be a private directory owned by the current user")
    return c.record_directory(tempfile.mkdtemp(prefix="task-", dir=parent))


def protect_records(state, filename, resources, *, observing=False, admitting_resources=False):
    scope = None
    if state.get("scope"):
        scope = c.filesystem_scope(state["scope"], c.read_control(state["scope"]), state)
    elif "armed_record" in state:
        for resource in resources:
            c.protect_completion_records(resource, [state["armed_record"]["path"]])
    c.protect_bound_records(scope, state, filename, resources, observing=observing)
    if scope is not None and admitting_resources:
        c.protect_retained_files(scope["checks"], resources)


def measurement_store(explicit_root=None):
    """Optional installed observer; completion authority stays in this module."""
    operations = Path(__file__).resolve().parents[2] / "operations"
    if explicit_root is None and (c.standalone_runtime(operations) or not c.has_observation_binding(operations)):
        return None
    module = observation_module()
    if explicit_root is not None:
        return module, module.WorkStore(explicit_root)
    store = module.configured_store()
    return (module, store) if store is not None else None


def observation_module():
    # Importing the observer must remain possible when opening its database fails.
    operations = Path(__file__).resolve().parents[2] / "operations"
    source = operations / "llm_work.py"
    spec = importlib.util.spec_from_file_location("operations_llm_work", source)
    module = importlib.util.module_from_spec(spec)
    previous = sys.path[:]
    try:
        sys.path.insert(0, str(operations))
        _load(spec, module)
    finally:
        sys.path[:] = previous
    return module


LEDGER_ALERTS = {
    "record": ("작업 원장 기록 오류", "원본을 보존하세요. 자동 복구가 설치된 환경에서는 원장 연결 후 다시 읽습니다."),
    "hold": ("원장 저장 실패로 정리 보류", "기록을 보존했습니다. 자동 복구가 설치된 환경에서는 원장 연결 후 정리를 재검사합니다."),
    "pending": ("작업 원장 반영 대기", "정리는 끝났습니다. 원장 연결 후 저장한 정리 정보를 다시 확인합니다."),
    "review": ("작업 원장 복구 확인 필요", "자동 복구를 마치지 못했습니다. Codex에 원본과 보류된 정리 확인을 요청하세요."),
    "recovered": ("작업 원장 복구 완료", "재시도가 끝났습니다. 실행 기록이 없는 정리는 완료 증빙만 보존합니다."),
}


def wake_watchdog():
    try:
        subprocess.run(["/usr/bin/systemctl", "--user", "start", "--no-block", "codex-ledger-watchdog.service"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
    except (OSError, TimeoutExpired):
        pass  # The independent timer also drains durable notices.


def watch_signal(session, event="UserPromptSubmit"):
    """A missed observer cannot synthesize its own successful lifecycle pulse."""
    folder = ROOT / "ledger-watch"
    if not folder.is_dir():
        return None
    try:
        if folder.resolve() != folder or folder.stat().st_mode & 0o077:
            raise ValueError("unsafe control directory")
        suffix = {"UserPromptSubmit": ".pulse", "Stop": ".stop", "SessionStart": ".start"}[event]
        marker = folder / (c.sha(session.encode()) + suffix)
        fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            os.utime(fd)
        finally:
            os.close(fd)
        health = folder / "health.json"
        if not health.exists() or time.time() - health.stat().st_mtime > 240:
            wake_watchdog()
            return "원장 감시기 응답이 지연되어 재시작을 요청했습니다. 감시 상태를 확인하세요."
        if (folder / "slack.failed").exists():
            return "Slack 운영알림 전달이 지연되어 보존한 알림을 재시도하고 있습니다."
    except (OSError, ValueError):
        return "원장 감시기 상태를 확인할 수 없습니다. 사용자 서비스와 알림 상태를 확인하세요."


def notify_ledger(stage, *, transition=False):
    """Pair the aggregate recovery with an accepted warning in this retry batch.

    Call under the retry lock. The empty marker survives restarts and partial
    progress, independently of the delivery cooldown and the review causes.
    """
    directory = ROOT / "ledger-retry"
    marker = directory / ".alerted"
    if stage == "recovered":
        if not marker.exists():
            return True  # A quiet retry needs no transport to finish.
        if not send_ledger_notice(stage):
            return False
        marker.unlink()
        return True
    if not send_ledger_notice(stage, transition=transition):
        return False
    if not marker.exists() and any(directory.glob("*.json")):
        marker.touch(mode=0o600, exist_ok=False)
    return True


def send_ledger_notice(stage, *, transition=False):
    """Use static lock-screen text and a per-login cooldown independent of the ledger."""
    if not sys.platform.startswith("linux") or completion_only_chat():
        return False
    # Explicit cleanup uses the source-side CLI, outside the pinned hook process.
    # A delayed notice must not start the collector or re-enable its recovery timer.
    ops = Path(__file__).resolve().parents[2] / "operations"
    if ROOT == ops.parent / ".github/.completion" and (ops / ".state/ledger-runtime.json").exists():
        try:
            if c.standalone_runtime(ops):
                return False
            module = observation_module()
            with module.ledger_runtime.locked(ops) as path:
                if module.completion_only(module.ledger_runtime.load(ops, path)):
                    return False
        except (ImportError, AttributeError, KeyError, OSError, TypeError, ValueError):
            return False
    folder = ROOT / "ledger-watch"
    if folder.is_dir():
        # The deployed Slack relay owns retries. Hook latency excludes network I/O.
        try:
            if folder.resolve() != folder or folder.stat().st_mode & 0o077 or stage not in LEDGER_ALERTS:
                raise ValueError("invalid alert destination")
            delivery = Path(__file__).with_name("ledger_watchdog.py")
            spec = importlib.util.spec_from_file_location("ledger_alert", delivery)
            relay = importlib.util.module_from_spec(spec)
            _load(spec, relay)
            queued = relay.queue(folder, stage, transition=transition)
            if queued:
                wake_watchdog()
            return queued is not None
        except (OSError, ValueError, ImportError):
            print('{"ledger_alert":"pending"}', file=sys.stderr)
            return False
    title, body = LEDGER_ALERTS[stage]
    try:
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        info = runtime.lstat()
        if (not runtime.is_absolute() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            return
        marker = runtime / ("codex-ledger-" + stage)
        fd = os.open(marker, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or os.pread(fd, 2, 0) not in (b"", b"1")):
                return
            if not transition and stage != "recovered" and info.st_size and 0 <= time.time() - info.st_mtime < 300:
                return
            icon = "dialog-information" if stage == "recovered" else "dialog-warning"
            sent = subprocess.run(
                ["/usr/bin/notify-send", "--app-name=Codex", "--icon=" + icon, "--print-id", title, body],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1)
            if sent.returncode == 0 and sent.stdout.strip().isdigit() and int(sent.stdout) > 0:
                os.write(fd, b"1")
                return True
        finally:
            os.close(fd)
    except (OSError, ValueError, TimeoutExpired):
        # The hook or command result still reports the original failure.
        pass


def closed_turn(store, payload):
    """Only a completed, explicitly attributed turn can explain a released pointer."""
    with store.connection() as db:
        row = db.execute("""
            SELECT w.id, w.metadata, w.outcome, t.data
            FROM turns t JOIN work w ON w.id=t.work_id
            WHERE t.session=? AND t.id=? AND w.state='completed' AND w.cleanup_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM outbox o WHERE o.id=w.id
                  OR (json_extract(o.data,'$.session_id')=t.session
                      AND EXISTS (SELECT 1 FROM json_each(o.data,'$.measurement_turns') WHERE value=t.id))
              )
        """, (payload["session_id"], payload["turn_id"])).fetchone()
    if row is None:
        return False
    if json.loads(row["data"]).get("work_binding") != {"kind": "explicit", "task_id": row["id"]}:
        return False
    cleanup = json.loads(row["outcome"]).get("cleanup")
    return (isinstance(cleanup, dict) and cleanup.get("complete") is True
            and (cleanup.get("binding_released") is True or json.loads(row["metadata"]).get("read_only") is True))


def binding_reminder(payload):
    # Never forward prompt, transcript location or exception details into agent instructions.
    coords = {key: payload.get(key + "_id") for key in ("session", "turn")}
    if not all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,199}", v)
               for v in coords.values()):
        return None
    return ("현재 실행 " + json.dumps(coords, sort_keys=True) +
            "의 업무 연결을 확인하세요. operations/llm_work.py pending --session " + coords["session"] +
            " 결과에서 이 턴만 대조하세요. 원래 요청과 성공 기준이 확인되면 실제 읽은 manifest로 bind하세요. "
            "다른 업무에 추정 연결하지 마세요. 원장 접근이 불가능하면 보류 사유를 알리세요.")


def unbound_intake(store, payload, *, claim=False):
    # Only claim an eligible Desktop reminder, never a link to the open task.
    session, turn = payload["session_id"], payload["turn_id"]
    with store.connection(write=claim) as db:
        row = db.execute("""SELECT * FROM turns WHERE session=? AND id=? AND work_id IS NULL""",
                         (session, turn)).fetchone()
        if not row or row["parent_session"] is not None:
            return False
        data = json.loads(row["data"])
        if (not data.get("intake_at") or not data.get("started_at") or data.get("native_trigger")
                or data.get("work_binding") or data.get("completion_scope") or data.get("issues")):
            return False
        if claim:
            if data.get("binding_reminded"):
                return False
            store._turn(db, session, turn, updates={"binding_reminded": True})
        return True


def retryable_lock(exc):
    return (isinstance(exc, sqlite3.OperationalError)
            and (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def claim_reminder(store, payload, started):
    try:
        return unbound_intake(store, payload, claim=True)
    except sqlite3.OperationalError as exc:
        # Share one retry with event recording. Recheck assignment on a
        # fresh connection without consuming the Stop event again.
        if started is None or not retryable_lock(exc) or time.monotonic() - started > 5:
            raise
        return unbound_intake(store, payload, claim=True)


def record_event(payload, explicit_root, received, started=None):
    bound = measurement_store(explicit_root)
    if not bound:
        return {}
    module, store = bound
    if payload.get("hook_event_name") not in {"SessionStart", "Stop", "SessionEnd"}:
        store.reconcile_cleanup()
    measured = module.consume_hook(payload, store, received)
    if payload.get("hook_event_name") == "Stop" and payload.get("turn_id"):
        # Private observation, consumed here before constructing host output.
        measured["_closed_turn"] = closed_turn(store, payload)
        if not measured["_closed_turn"] and unbound_intake(store, payload):
            measured["_claim_reminder"] = lambda: claim_reminder(store, payload, started)
    return measured


def measurement_event(payload, explicit_root=None):
    event = payload.get("hook_event_name")
    started = time.monotonic()
    received = datetime.now(timezone.utc).isoformat()
    try:
        try:
            return record_event(payload, explicit_root, received, started)
        except sqlite3.OperationalError as exc:
            # Only the live hook can supply the intake and Stop evidence. Give
            # brief contention one new connection before deferring transcript work.
            if (explicit_root is not None or event not in {"SessionStart", "UserPromptSubmit", "Stop"}
                    or not retryable_lock(exc) or time.monotonic() - started > 5):
                raise
            return record_event(payload, explicit_root, received)
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error) as exc:
        print(json.dumps({"measurement": "pending", "error_type": type(exc).__name__}), file=sys.stderr)
        report = event in {"UserPromptSubmit", "Stop"}
        if explicit_root is None and event in {"SessionStart", "UserPromptSubmit", "Stop"}:
            quiet = retryable_lock(exc) and (ROOT / "ledger-watch").is_dir()
            stop = None
            if event == "Stop" and payload.get("turn_id"):
                try:
                    runtime = observation_module().desktop_runtime()
                except RETRY_ERRORS:
                    runtime = None
                stop = {"stop_at":received, "stop_runtime":runtime}
            intake = received if event == "UserPromptSubmit" and payload.get("turn_id") else None
            defer_ledger(payload, source=True, stop=stop, intake=intake,
                         warning="record" if report and not quiet else None)
        # Only the installed observer reports end-of-turn failures to the desktop.
        if event == "UserPromptSubmit" or (event == "Stop" and explicit_root is None):
            # SQLite extended result codes retain the primary code in the low byte.
            readonly = (getattr(exc, "errno", None) == errno.EROFS or
                        (getattr(exc, "sqlite_errorcode", 0) & 0xff) == sqlite3.SQLITE_READONLY)
            reason = ("작업 원장이 읽기 전용입니다. 디스크 연결 상태를 확인하세요."
                      if readonly else "작업 원장 처리에 실패했습니다. 원장 연결과 미반영 기록을 확인하세요.")
            answer = {"systemMessage": reason + " 이번 요청의 사용량과 도구 실행 기록이 누락될 수 있습니다."}
            reminder = binding_reminder(payload)
            if event == "UserPromptSubmit" and reminder:
                answer["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": reminder}
            return answer
    return {}


def released_without_run(store, job):
    if job.get("pointer") is not None or job.get("turns") != [] or job.get("stopped") is not False:
        return False
    with store.connection() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT data FROM outbox WHERE id=?", (job["task"],)).fetchone()
        if not row:
            return False
        proof = json.loads(row[0])
        return (proof.get("binding_path") == str(pointer(ROOT, job["session"]))
                and store.unmeasured_cleanup(db, job, proof))


def measurement_cleanup(state, answer, *, binding_path, preparing=False, scope=None, observer=None):
    """Keep the retry inputs until the installed observer has a durable handoff."""
    bound = None
    try:
        if Path(binding_path).parent != ROOT:
            return
        bound = observer if observer is not None else measurement_store()
        if not bound:
            return
        _, store = bound
        if preparing:
            store.remember_cleanup(state["task_id"], {**answer,
                'session_id':state['session_id'],
                "binding_path": str(binding_path),
                "record_root": scope.get("record_root", {}).get("path")})
            return
        observed = store.finish_cleanup(state["task_id"], answer)
        if observed.get("recorded") is not False:
            if answer.get("stopped") and state.get("scope"):
                defer_ledger(state, answer, existing_only=True)
            return observed
        if state.get("scope") and released_without_run(store, {
                "task": state["task_id"], "session": state["session_id"], "scope": state["scope"]["sha256"],
                "turns": answer.get("measurement_turns", []), "pointer": None, "stopped": answer.get("stopped")}):
            defer_ledger(state, answer, existing_only=True, unmeasured=True)
            return {"task_id":state["task_id"], "recorded":False, "unmeasured":True}
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error) as exc:
        if preparing:
            if bound and isinstance(exc, getattr(bound[0], 'RepairIncomplete', ())):
                raise c.CompletionError(str(exc)) from exc
            defer_ledger(state, answer, preparing=True, warning="hold")
            raise c.CompletionError(
                f"작업 원장에 정리 정보를 저장하지 못해 삭제를 보류했습니다 ({type(exc).__name__}). "
                "자동 복구가 설치된 환경에서는 재시도합니다. 수동 재개 시 현재 pointer SHA와 원래 업무의 "
                "--work-turn을 지정하세요.") from exc
        # Deletion already succeeded. The owner can replay the prepared handoff.
        print(json.dumps({"measurement": "pending", "error_type": type(exc).__name__}), file=sys.stderr)
        observed = {"recorded": False, "metadata_pending": True}
    if state.get("scope"):
        defer_ledger(state, answer, warning="pending")
    else:
        send_ledger_notice("pending")
    return {**observed, "warning": LEDGER_ALERTS["pending"][1]}


@contextmanager
def locked(root):
    root = c.path(str(root))
    if root.exists() and (root.is_symlink() or root.stat().st_mode & 0o077):
        raise c.CompletionError("binding directory must be private and real")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def replace(filename, value, expected):
    if filename.exists() and c.sha(c.raw_file(str(filename))) != expected:
        raise c.CompletionError("pointer changed; reread before mutation")
    if not filename.exists() and expected is not None:
        raise c.CompletionError("pointer disappeared")
    fd, tmp = tempfile.mkstemp(dir=filename.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(c.canonical(value) + b"\n")
            stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, filename)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return {"path": str(filename), "sha256": c.sha(c.raw_file(str(filename)))}


RETRY_ERRORS = (c.CompletionError, OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error)


def defer_ledger(state, answer=None, *, source=False, preparing=False, existing_only=False, warning=None,
                 unmeasured=False, stop=None, intake=None):
    """Store retry coordinates only. Never stage user text, API arguments or ledger rows."""
    try:
        session = c.text(state["session_id"])
        binding = pointer(ROOT, session)
        if source:
            path = state.get("transcript_path")
            job = {"session": session, "source": path, "turns": [state["turn_id"]] if state.get("turn_id") else []}
            if stop is not None:
                job["stops"] = {c.text(state["turn_id"]):stop}
            if intake is not None:
                job["intakes"] = {c.text(state["turn_id"]):intake}
            if path and Path(path).is_file():
                info = Path(path).lstat()
                job["file"] = [info.st_dev, info.st_ino, info.st_size]
            key = [session, "source"]
        else:
            scope = c.digest(state["scope"]["sha256"])
            job = {"session": session, "scope": scope, "task": state["task_id"],
                   "turns": answer.get("measurement_turns", []), "stopped": answer.get("stopped") is True,
                   "pointer": c.sha(c.raw_file(binding)) if preparing else None}
            key = [session, scope]
        directory = ROOT / "ledger-retry"
        if existing_only and not directory.is_dir():
            return
        ROOT.mkdir(mode=0o700, exist_ok=True)
        with locked(directory):
            name = directory / (c.sha(c.canonical(key)) + ".json")
            previous = c.raw_file(name) if name.exists() else None
            if existing_only and not previous:
                return
            if unmeasured:
                # Advance only the same plain pre-release ticket. The normal snapshot
                # check will retry the new generation without consuming other checks.
                old = c.decode(previous)
                pointers = {answer["resource_state"]["sha256"], c.sha(c.canonical(state) + b"\n")}
                if (old.get("pointer") not in pointers
                        or dict(old, pointer=None) != dict(job, generation=old.get("generation"))):
                    return
            elif previous:
                old = c.decode(previous)
                # A session-wide retry must not be narrowed by a later turn-specific event.
                if old.get("session_check") or not old["turns"] or not job["turns"]:
                    job["session_check"] = True
                if not source:
                    # Old cleanup turns are checks, never authorization to reassign them.
                    prior = set(old.get("verify_turns", [])) | set(old["turns"])
                    job["verify_turns"] = sorted(prior - set(job["turns"]))
            if previous and source:
                if old["source"] and path and path != old["source"]:
                    raise ValueError("source changed during outage")
                job["source"] = old["source"] or path
                if "file" in old:
                    current = job.setdefault("file", old["file"])
                    if current[0] != old["file"][0] or current[2] < old["file"][2]:
                        raise ValueError("source moved or truncated during outage")
                    # A repeated check adds no evidence about a new file. Keep the
                    # original ticket restorable even if another file is at its path.
                    if (current[1] != old["file"][1] and not (set(job["turns"]) - set(old["turns"]))
                            and not (stop or intake)):
                        job["file"] = old["file"]
                    previous_files = list(old.get("previous_files", []))
                    if job["file"][1] != old["file"][1]:
                        previous_files.append(old["file"])
                    if previous_files:
                        job["previous_files"] = previous_files
                job["turns"] = list(dict.fromkeys(old["turns"] + job["turns"]))
                if "intakes" in old:
                    for turn, received in retry_receipts(old, "intakes").items():
                        if not isinstance(received, str):
                            raise ValueError("Invalid previous intake")
                        job.setdefault("intakes", {})[turn] = received
                if "stops" in old:
                    stops = job.setdefault("stops", {})
                    for turn, receipt in retry_receipts(old, "stops").items():
                        if (not isinstance(receipt, dict) or set(receipt) != {"stop_at", "stop_runtime"}
                                or not isinstance(receipt["stop_at"], str)):
                            raise ValueError("Invalid previous stop receipt")
                        if turn not in stops or receipt.get("stop_runtime") is not None:
                            stops[turn] = receipt
            job["generation"] = os.urandom(16).hex()
            replace(name, job, c.sha(previous) if previous else None)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            # A durable, file-bound source retry gets one diagnosis from the
            # recovery pass. A transient failure that clears there needs no page.
            if warning and not (source and warning == "record" and job.get("file")):
                notify_ledger(warning)
            return True
    except RETRY_ERRORS:
        # Keep the foreground failure visible even if the retry directory is unavailable.
        print('{"ledger_retry":"not_saved"}', file=sys.stderr)
        send_ledger_notice("review")


class ReplayPending(ValueError):
    """More source bytes are needed before this batch can be judged."""


class UnverifiedTurn(ValueError):
    def __init__(self, turn):
        super().__init__("unverified turn")
        self.turn = turn


def retry_receipts(job, field):
    if field not in job:
        return {}
    receipts = job[field]
    if not isinstance(receipts, dict) or not receipts or set(receipts) - set(job["turns"]):
        raise ValueError(f"Unbound {field} evidence")
    return receipts


class SourceReadError(ValueError):
    """Reading the source failed before individual targets could be checked."""


def read_retry_source(store, job):
    session = job["session"]
    path = job["source"]
    if not path:
        with store.connection() as db:
            row = db.execute("SELECT path FROM sources WHERE session=?", (session,)).fetchone()
        if not row:
            raise ValueError("original source unavailable")
        path = row[0]
    info = Path(path).lstat()
    # Check pins inside the same transaction that authenticates any replacement.
    files = [*job.get("previous_files", []), job["file"]] if "file" in job else []
    result = store.sync(session, path, retry_files=files)
    if set(result["issues"]) - {"started_at_installation_cutoff"}:
        raise ValueError("incomplete transcript replay")
    return result["pending_bytes"] or result["through_byte"] < info.st_size


def replay_source(store, job):
    session = job["session"]
    try:
        pending = read_retry_source(store, job)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SourceReadError(str(exc)) from exc
    if pending:
        raise ReplayPending()
    if "stops" in job or "intakes" in job:
        store.replay_hook_receipts(session, retry_receipts(job, "stops"), retry_receipts(job, "intakes"))
    store.reconcile_attribution()
    exempt = set()
    restart = store.source_restart(session, job["turns"][0]) if job["turns"] else None
    boundary = None
    explicit = []
    automatic_ends = []
    in_flight = set()
    with store.connection() as db:
        db.execute("BEGIN")
        ambiguous = store.ambiguous_usage(db) if job["turns"] else set()
        for turn in job["turns"]:
            row = db.execute("""SELECT data, parent_session, EXISTS(
                    SELECT 1 FROM receipts WHERE session=? AND turn_id=?), work_id,
                    EXISTS(SELECT 1 FROM work WHERE work.id=turns.work_id)
                FROM turns WHERE session=? AND id=?""", (session, turn, session, turn)).fetchone()
            data = json.loads(row[0]) if row else {}
            if not row or data.get("issues") or not (data.get("started_at") or row[2]):
                raise UnverifiedTurn(turn)
            if (job.get("session_check") and row[1] is None and row[2] and row[4]
                    and data.get("work_binding") == {"kind":"explicit","task_id":row[3]}
                    and data.get("intake_at") and data.get("started_at") and data.get("ended_at")
                    and data.get("status") == "completed" and (session, turn) not in ambiguous):
                start, end = map(datetime.fromisoformat, (data["started_at"], data["ended_at"]))
                if start.tzinfo and end.tzinfo and start <= end:
                    explicit.append((start, end))
            # Schedules and app deliveries can lack user work. Their receipts
            # prove collection only, never ownership or cleanup.
            resumed = turn == job["turns"][0] and restart and data.get("started_at") == restart[0]
            if (row[1] is None and row[2] and (session, turn) not in ambiguous
                    and (resumed or store.start_type(data) in ("heartbeat", "cron", "app_message"))
                    and data.get("started_at") and data.get("ended_at")
                    and data.get("status") in {"completed", "interrupted"} and not data.get("intake_at")
                    and not data.get("work_binding") and not data.get("completion_scope")):
                start, end = map(datetime.fromisoformat, (data["started_at"], data["ended_at"]))
                if not start.tzinfo or not end.tzinfo or end < start:
                    raise UnverifiedTurn(turn)
                automatic_ends.append(end)
                exempt.add(turn)
                if resumed and job.get("session_check"):
                    boundary = datetime.fromisoformat(restart[0])
        # Only a fully observed, explicitly owned set of source targets establishes
        # this interval. An unknown start, missing receipt or cleanup keeps the broad check.
        manual = bool(explicit) and len(explicit) == len(job["turns"]) and not restart
        if manual:
            boundary = min(start for start, _ in explicit)
        ends = automatic_ends + [end for _, end in explicit]
        last = max(ends) if job.get("session_check") and ends and len(ends) == len(job["turns"]) else None
        if boundary or last:
            # Keep prior history, including the exact interrupted cursor owner,
            # visible for attribution. This never completes or binds those turns.
            for row in db.execute("""SELECT id,data,EXISTS(SELECT 1 FROM receipts r WHERE
                                     r.session=turns.session AND r.turn_id=turns.id) AS receipt
                                     FROM turns WHERE session=? AND work_id IS NULL AND parent_session IS NULL""",
                                  (session,)):
                data = json.loads(row["data"])
                if (row["id"] in job["turns"] or data.get("issues") or data.get("work_binding")
                        or data.get("completion_scope") or not data.get("started_at")):
                    continue
                started = datetime.fromisoformat(data["started_at"])
                # A schedule can finish normally between recovery batches. It
                # was never a failed hook, so require its own real Stop as well.
                if (last and started.tzinfo and started > last and (session, row["id"]) not in ambiguous
                        and not data.get("child_inventory_conflict") and not data.get("intake_at")
                        and store.start_type(data) in ("heartbeat", "cron")):
                    if (data.get("status") == "running" and not data.get("ended_at")
                            and 0 <= time.time() - started.timestamp() < 180):
                        in_flight.add(row["id"])
                    elif (row["receipt"] and data.get("status") == "completed" and data.get("ended_at")
                          and data.get("stop_at") and started <= datetime.fromisoformat(data["stop_at"])
                          <= datetime.fromisoformat(data["ended_at"])):
                        exempt.add(row["id"])
                    continue
                if not boundary:
                    continue
                if manual:
                    if (not row["receipt"] or (session, row["id"]) in ambiguous
                            or data.get("child_inventory_conflict") or not started.tzinfo):
                        continue
                    if data.get("intake_at"):
                        # A distinct, later prompt still being handled isn't a failed
                        # assignment for the completed collection. Never bind it here.
                        if (started > last and datetime.fromisoformat(data["intake_at"]) > last
                                and data.get("status") == "running" and not data.get("ended_at")
                                and not data.get("stop_at")):
                            exempt.add(row["id"])
                        continue
                if (data.get("status") in {"completed", "interrupted"} and data.get("ended_at")
                        and started <= datetime.fromisoformat(data["ended_at"]) < boundary):
                    exempt.add(row["id"])
                elif (restart and row["id"] == restart[1] and started < boundary and data.get("child_inventory_conflict")
                      and data.get("status") == "running" and not data.get("ended_at") and not data.get("intake_at")):
                    exempt.add(row["id"])
        # Use the same database snapshot as the receipt and trigger checks.
        unbound = {row[0] for row in db.execute(
            "SELECT id FROM turns WHERE session=? AND work_id IS NULL", (session,))}
    return exempt, in_flight, unbound


def retry_cleanup(observer, job):
    _, store = observer
    session = job["session"]
    binding = pointer(ROOT, session)
    observed = {}
    with locked(ROOT):
        # A released direct cleanup has no remaining operation on the session pointer.
        if released_without_run(store, job):
            return
        attached = os.path.lexists(binding)
        if attached:
            state, before = load_state(binding)
            if (before != job["pointer"] or state["task_id"] != job["task"]
                    or state["scope"]["sha256"] != job["scope"] or state["session_id"] != session):
                raise ValueError("different completion binding")
        if attached or job.get("verify_turns"):
            proof = {"task_id": job["task"], "session_id": session, "scope_sha256": job["scope"],
                     "binding_path": str(binding), "measurement_turns": job["turns"]}
            target, component = store._cleanup_work(job["task"], proof, migrate=False)
            with store.connection() as db:
                if not db.execute("SELECT 1 FROM work WHERE id=?", (target,)).fetchone():
                    raise ValueError("unknown work")
                for turn in job.get("verify_turns", []):
                    row = db.execute("SELECT work_id,data FROM turns WHERE session=? AND id=?", (session, turn)).fetchone()
                    if not row or row[0] != target:
                        raise ValueError("unconfirmed earlier cleanup turn")
                    data = json.loads(row[1])
                    if component and (data.get("work_binding") != {"kind":"explicit", "task_id":target}
                                      or not store._completion_matches(data.get("completion_scope"), proof)):
                        raise ValueError("unconfirmed earlier component scope")
                for turn in job["turns"]:
                    row = db.execute("SELECT work_id FROM turns WHERE session=? AND id=?", (session, turn)).fetchone()
                    if row and row[0] not in (None, target):
                        raise ValueError("conflicting assignment")
        if attached:
            with c.stored_controls(state, binding):
                if "cleanup" in state:
                    if (state["cleanup"]["answer"].get("stopped") is True) != job["stopped"]:
                        raise ValueError("changed disposition")
                    result = finish_cleanup(binding, state, before, job["turns"], observer=observer)
                else:
                    scope = c.read_control(state["scope"])
                    answer = c.check_scope(state["scope"], state["result_path"], task_id=job["task"],
                                           request_digest=scope["request_digest"], workspace=scope["environment"]["workspace"],
                                           review_ref=state["review"], stopped=job["stopped"], state_path=str(binding))
                    if not answer["stopped" if job["stopped"] else "complete"]:
                        raise ValueError("cleanup no longer verified")
                    result = close_checked(binding, state, before, scope, answer, job["turns"], observer=observer)
                observed = result.get("work_measurement", {})
        # The foreground or a previous worker may already have released the binding.
        # Reconcile only the matching outbox, never a different task in the same session.
        with store.connection() as db:
            pending = db.execute("""SELECT id,data FROM outbox WHERE json_extract(data,'$.scope_sha256')=?
                                    AND json_extract(data,'$.session_id')=?""", (job["scope"], session)).fetchall()
        for task, raw in pending:
            proof = json.loads(raw)
            records = proof.get("record_root")
            if (proof.get("task_id") != job["task"] or proof.get("binding_path") != str(binding)
                    or os.path.lexists(binding) or (records and os.path.lexists(records))):
                raise ValueError("unconfirmed release")
            observed = store.finish_cleanup(task, {**proof, "binding_released": True,
                                                   "cleanup_observation_basis": proof.get("cleanup_observation_basis", "recovered")})
        with store.connection() as db:
            if db.execute("SELECT 1 FROM outbox WHERE json_extract(data,'$.scope_sha256')=?", (job["scope"],)).fetchone():
                raise ValueError("unsettled handoff")
            confirmed = db.execute("""SELECT 1 FROM work WHERE
                (id=? AND json_extract(outcome,'$.cleanup.scope_sha256')=?
                  AND json_extract(outcome,'$.cleanup.binding_released')=1)
                OR EXISTS (SELECT 1 FROM json_each(work.outcome,'$.scope_cleanup_history') AS entry
                     WHERE json_extract(entry.value,'$.scope_sha256')=? AND json_extract(entry.value,'$.session_id')=?
                     AND json_extract(entry.value,'$.completion_task_id')=?)""",
                (job["task"], job["scope"], job["scope"], session, job["task"])).fetchone()
            # A stopped work row doesn't contain the scope digest. Require the exact
            # post-release ticket (issued only after a durable handoff) and its consumption.
            if not confirmed and job["stopped"] and job["pointer"] is None:
                confirmed = db.execute("""SELECT 1 FROM work WHERE id=? AND state='stopped' AND cleanup_at IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM outbox WHERE id=work.id)""", (job["task"],)).fetchone()
            if not confirmed and not (job["stopped"] and observed.get("recorded") and observed.get("state") == "stopped"):
                raise ValueError("missing exact ledger proof")


def review_incidents(directory, blocked, *, incomplete=(), single_session=False):
    """Called under the retry lock, after validating the entire snapshot."""
    marker = directory / ".review"
    previous = c.raw_file(marker) if marker.exists() else None
    old = c.decode(previous) if previous else {}
    if isinstance(old, list):
        # An old flat list can be attributed to a single pending session only.
        old = dict.fromkeys(old, next(iter(incomplete)) if single_session and incomplete else None)
    blocked = {key: owner for key, owner in old.items() if owner in incomplete} | blocked
    if not blocked:
        marker.unlink(missing_ok=True)
        return
    if blocked == old and previous and not previous.startswith(b"["):
        return
    if blocked.keys() - old.keys() and not notify_ledger("review", transition=True):
        return  # Keep trying until the relay owns the pending notice.
    replace(marker, blocked, c.sha(previous) if previous else None)


def recover_ledger():
    """One bounded pass. The timer and foreground hooks can overlap without losing a new request."""
    if completion_only_chat():
        return
    directory = ROOT / "ledger-retry"
    if not directory.is_dir():
        return
    with locked(directory):
        jobs = sorted(directory.glob("*.json"))
    if not jobs:
        return
    try:
        module, store = measurement_store()
        previous = sys.path[:]
        try:
            sys.path.insert(0, str(Path(module.__file__).parent))
            module.verify_execution_installation(store)
        finally:
            sys.path[:] = previous
        with store.connection(write=True):
            pass
    except RETRY_ERRORS as exc:
        if not (retryable_lock(exc) and (ROOT / "ledger-watch").is_dir()):
            with locked(directory):
                if any(directory.glob("*.json")):
                    notify_ledger("record")
        return
    completed, blocked, batches, snapshot = [], {}, {}, {}
    for name in jobs:
        try:
            raw = c.raw_file(name)
            snapshot[name] = raw
            job = c.decode(raw)
            batches.setdefault(c.text(job["session"]), []).append((name, raw, job))
        except RETRY_ERRORS:
            key = c.sha(name.name.encode())
            blocked[key] = key
    incomplete = set()
    for session, batch in batches.items():
        owner = c.sha(session.encode())
        try:
            exempt, in_flight, unbound = set(), set(), None
            for _, _, job in batch:
                if "source" in job:
                    exempt, in_flight, unbound = replay_source(store, job)
            for _, _, job in batch:
                if "scope" in job:
                    retry_cleanup((module, store), job)
            # Keep unrelated unassigned history visible without indefinitely replaying
            # an already verified turn. Unknown targets retain the session-wide check.
            if len(batch) != 1 or unbound is None or "scope" in batch[0][2]:
                # A cleanup can change ownership. Recheck after the handoff.
                exempt.clear()
                in_flight.clear()
                unbound = {row["turn"] for row in store.pending(session)["unbound"]}
            targets = {turn for _, _, job in batch for turn in job["turns"]
                       if "scope" in job or turn not in exempt}
            broad = any(not job["turns"] or job.get("session_check") for _, _, job in batch)
            # A session-wide check still examines every other unowned turn.
            # The verified source targets themselves need no assignment.
            unresolved = unbound - exempt if broad else unbound & targets
            if unresolved and unresolved <= in_flight:
                incomplete.add(owner)
            elif unresolved:
                for turn in unresolved:
                    blocked[c.sha(c.canonical([session, "attribution", turn]))] = owner
            else:
                completed.extend(batch)
        except RETRY_ERRORS as exc:
            if isinstance(exc, ReplayPending) or (retryable_lock(exc) and (ROOT / "ledger-watch").is_dir()):
                incomplete.add(owner)
                continue
            # An unreadable source blocks every following turn at the same
            # cursor. Keep every target, but page once for that source failure.
            if isinstance(exc, SourceReadError):
                key = [session, "source", job.get("source"), (job.get("file") or [])[:2],
                       type(exc.__cause__).__name__, str(exc)]
                blocked[c.sha(c.canonical(key))] = owner
                continue
            turns = [exc.turn] if isinstance(exc, UnverifiedTurn) else job.get("turns") or [None]
            for turn in turns:
                key = [session, job.get("scope"), turn, type(exc).__name__, str(exc)]
                blocked[c.sha(c.canonical(key))] = owner
    with locked(directory):
        pending = set(directory.glob("*.json"))
        if pending != set(jobs) or any(c.raw_file(name) != raw for name, raw in snapshot.items()):
            return  # A newer trigger arrived while processing this snapshot.
        review_incidents(directory, blocked, incomplete=incomplete, single_session=len(batches) == 1)
        current = [name for name, _, _ in completed]
        if current and (len(current) < len(jobs) or notify_ledger("recovered")):
            for name in current:
                name.unlink()


def load_state(filename):
    raw = c.raw_file(str(filename))
    value = c.decode(raw)
    c.fields(value, c.STATE_FIELDS, c.STATE_OPTIONAL)
    if value["intent"] != "closure": raise c.CompletionError("invalid closure intent")
    if "scope_history" in value or "reservation_resolutions" in value:
        with c.stored_controls(value, filename):
            c.scope_history(value["scope"], value)
            c.reservation_resolutions(c.read_control(value["scope"]) if value["scope"] else None, value)
    return value, c.sha(raw)


def record_path_absent(directory):
    try:
        directory.lstat()
    except FileNotFoundError:
        return not any(parent.is_symlink() for parent in directory.parents)
    return False


def require_absent_record(record):
    old = c.path(record["path"])
    if not record_path_absent(old) or old.parent.stat().st_dev != record["device"]:
        raise c.CompletionError("original record must be absent on its available filesystem")


def arm(filename, args):
    task = c.text(args.task_id)
    before = None
    original = None
    if args.expected_sha256 is None:
        if os.path.lexists(filename):
            raise c.CompletionError("session already armed; reuse its current pointer")
        state = {"task_id": task, "session_id": args.session, "intent": "closure", "scope": None,
                 "review": None, "final_review": None, "result_path": None, "resources": [],
                 "outcome": "working", "execution_owner": "direct"}
    else:
        state, before = load_state(filename)
        if (before, state["task_id"], state["session_id"]) != (c.digest(args.expected_sha256), task, args.session):
            raise c.CompletionError("stale pointer or wrong task/session")
        original = state.get("armed_record")
        if state["scope"] is not None or not original or state.get("execution_owner") != "direct":
            raise c.CompletionError("record reallocation requires a direct task before scope binding")
        require_absent_record(original)
        with c.stored_controls(state, filename):
            for resource in state["resources"]:
                c.control_reference(resource["basis"])

    if before is None and filename.parent != ROOT and RECORD_PARENT_ENV not in os.environ:
        return replace(filename, state, None)
    record = state["armed_record"] = new_record_directory()
    try:
        with c.stored_controls(state, filename):
            protect_records(state, filename, state["resources"])
        if original:
            require_absent_record(original)
        answer = replace(filename, state, before)
    except (OSError, c.CompletionError):
        current = c.sha(c.raw_file(str(filename))) if os.path.lexists(filename) else None
        if current == before:
            Path(record["path"]).rmdir()
        raise
    return {**answer, "record_root": record["path"]}


def task_context(state, filename, session):
    with c.stored_controls(state, filename):
        return _task_context(state, filename, session)


def _task_context(state, filename, session):
    """Read the bound goal, without executing its observations or inferring a new one."""
    if state["session_id"] != session:
        raise c.CompletionError("session binding changed")
    context = {"task_id": state["task_id"], "outcome": state["outcome"], "scope": state["scope"]}
    if "cleanup" in state:
        context.update(request_digest=state["cleanup"]["request_digest"], record_cleanup_pending=True)
        return context
    if state["scope"] is not None:
        scope = c.read_control(state["scope"])
        c.validate_state_identity(scope, state, filename)
        context.update(request=c.control_reference(scope["request"]), request_digest=c.digest(scope["request_digest"]),
                       obligations=[check["id"] for check in scope["checks"]])
        preview = c.control_bytes(scope["request"]["path"], scope["request"]["sha256"]).decode("utf-8", errors="replace")
        context.update(state_path=str(filename), request_preview=preview[:4096], request_preview_truncated=len(preview) > 4096)
    if state["outcome"] in {"waiting", "blocked", "cancelled"}:
        context["status_basis"] = c.control_reference(state["status_basis"])
    return context


def remove_records(record, manifest):
    """Resume exact-file cleanup without following paths out of the owned directory."""
    current = c.record_inventory(record)
    if any(name not in manifest or manifest[name] != value for name, value in current.items()):
        raise c.CompletionError("task records changed or gained unreviewed files")
    if not os.path.lexists(record["path"]):
        return
    root = c.path(record["path"])
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(root_fd)
        if (info.st_dev, info.st_ino) != (record["device"], record["inode"]):
            raise c.CompletionError("record root identity changed")
        for name in sorted(current, key=lambda name: (len(Path(name).parts), name), reverse=True):
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts or str(relative) != name:
                raise c.CompletionError("invalid record manifest path")
            parent_fd = os.dup(root_fd)
            try:
                prefix = Path()
                for part in relative.parts[:-1]:
                    prefix /= part
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    os.close(parent_fd); parent_fd = child
                    info = os.fstat(parent_fd)
                    wanted = manifest[str(prefix)]
                    if (info.st_dev, info.st_ino) != (wanted["device"], wanted["inode"]):
                        raise c.CompletionError("record parent identity changed")
                wanted = manifest[name]
                info = os.stat(relative.name, dir_fd=parent_fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (wanted["device"], wanted["inode"]):
                    raise c.CompletionError("task record identity changed")
                if wanted.get("directory"):
                    os.rmdir(relative.name, dir_fd=parent_fd)
                else:
                    if c.artifact_sha(root / relative) != wanted["sha256"]:
                        raise c.CompletionError("task record bytes changed")
                    os.unlink(relative.name, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
    finally:
        os.close(root_fd)
    if c.record_directory(str(root)) != record:
        raise c.CompletionError("record root identity changed")
    root.rmdir()
    if os.path.lexists(root):
        raise c.CompletionError("record root remains")


def finish_cleanup(filename, state, before, measurement_turns=None, *, observer=None):
    cleanup = state["cleanup"]
    c.fields(cleanup, ("record_root", "manifest", "request_digest", "answer"))
    answer = cleanup["answer"]
    if ((answer.get("complete") is True) == (answer.get("stopped") is True)
            or (answer.get("task_id"), answer.get("scope_sha256")) != (state["task_id"], state["scope"]["sha256"])):
        raise c.CompletionError("cleanup has no successful bound observation")
    if answer.get("stopped"):
        c.reference(state.get("status_basis"))
    if c.sha(c.raw_file(str(filename))) != before:
        raise c.CompletionError("pointer changed")
    protect_records(state, filename, state["resources"], observing=True)
    if measurement_turns:
        answer = {**answer, "measurement_turns": list(dict.fromkeys(
            [*answer.get("measurement_turns", []), *(c.text(t) for t in measurement_turns)]))}
    # Recheck mandatory owner conditions at the common deletion boundary, even
    # when a previous attempt already published its cleanup handoff.
    measurement_cleanup(state, answer, binding_path=filename, preparing=True,
                        scope={"record_root": cleanup["record_root"]}, observer=observer)
    remove_records(cleanup["record_root"], cleanup["manifest"])
    if c.sha(c.raw_file(str(filename))) != before:
        raise c.CompletionError("pointer changed")
    filename.unlink()
    result = {**answer, "binding_released": True, "records_removed": cleanup["record_root"]["path"]}
    observed = measurement_cleanup(state, result, binding_path=filename, observer=observer)
    if observed: result["work_measurement"] = observed
    return result


def close_checked(filename, state, before, scope, answer, measurement_turns=None, *, observer=None):
    with c.stored_controls(state, filename):
        return _close_checked(filename, state, before, scope, answer, measurement_turns, observer=observer)


def _close_checked(filename, state, before, scope, answer, measurement_turns=None, *, observer=None):
    if measurement_turns:answer={**answer,'measurement_turns':list(dict.fromkeys(c.text(t) for t in measurement_turns))}
    if c.sha(c.raw_file(str(filename))) != before:
        raise c.CompletionError("pointer changed")
    if "record_root" not in scope:
        measurement_cleanup(state, answer, binding_path=filename, preparing=True, scope=scope, observer=observer)
        filename.unlink()
        result = {**answer, "binding_released": True}
        observed = measurement_cleanup(state, result, binding_path=filename, observer=observer)
        if observed: result["work_measurement"] = observed
        return result
    scope = c.filesystem_scope(state["scope"], scope, state)
    c.protect_bound_records(scope, state, filename, state["resources"], observing=True)
    record = scope["record_root"]
    if answer.get("stopped") and c.path(state["status_basis"]["path"]).is_relative_to(c.path(record["path"])):
        raise c.CompletionError("stopped disposition must remain in the owner records outside task records")
    for value in (state["scope"]["path"], state["review"]["path"], state["result_path"], state["final_review"]["path"]):
        if not c.path(value).is_relative_to(c.path(record["path"])):
            raise c.CompletionError("completion inputs must be inside the task record root")
    manifest = c.record_inventory(record)
    reviewed = c.read_control(state["final_review"])
    review_name = str(c.path(state["final_review"]["path"]).relative_to(c.path(record["path"])))
    if review_name in manifest and manifest[review_name]["sha256"] != state["final_review"]["sha256"]:
        raise c.CompletionError("final review changed after inspection")
    if c.checked_record_inventory(scope, state, state["final_review"]["path"]) != reviewed["record_inventory_sha256"]:
        raise c.CompletionError("task records changed after final review")
    measurement_cleanup(state, answer, binding_path=filename, preparing=True, scope=scope, observer=observer)
    state["cleanup"] = {"record_root": record, "manifest": manifest,
                        "request_digest": scope["request_digest"], "answer": answer}
    before = replace(filename, state, before)["sha256"]
    return finish_cleanup(filename, state, before, observer=observer)


def desktop_workspace(cwd, desktop):
    if cwd.is_relative_to(desktop):
        return True
    try:
        common = c.git(str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
        return c.path(common).resolve().is_relative_to(desktop)
    except (c.CompletionError, OSError, ValueError):
        return False


def hook(payload, root=ROOT, measurement_root=None):
    filename = pointer(root, c.text(payload.get("session_id")))
    if filename.exists():
        try:
            state, _ = load_state(filename)
            with c.stored_controls(state, filename):
                return _hook(payload, root, measurement_root)
        except (c.CompletionError, OSError, ValueError, TypeError, KeyError):
            # The normal handler emits scoped guidance or the bounded Stop error.
            return _hook(payload, root, measurement_root)
    return _hook(payload, root, measurement_root)


def waiting_observer_recovery(state):
    """Offer one continuation for the classified, now actionable blocker."""
    if (c.GITHUB_OBSERVER_ENV not in os.environ or state["outcome"] != "waiting" or
            not state.get("scope") or "github_observer_recovery" in state or "observer_runtime_recovery" in state):
        return False
    try:
        basis = c.read_control(state["status_basis"])
        scope = c.read_control(state["scope"])
        if not isinstance(basis, dict) or (basis.get("task_id"), basis.get("request_digest")) != (
                state["task_id"], scope["request_digest"]):
            return False
        history = c.scope_history(state["scope"], state)
        if basis.get("scope_sha256") not in {state["scope"]["sha256"], *(step["scope"]["sha256"] for step in history)}:
            return False
        failure = basis.get("reason", basis.get("completion_tool_response"))
        if failure != {"complete": False, "error": "GitHub observer unavailable"}:
            return False
        if not c.github_observation_required([*scope["checks"], *state.get("resources", [])]):
            return False
        c.github_observer_environment(scope["environment"])
    except (c.CompletionError, OSError, ValueError, TypeError, KeyError):
        return False
    return True


def same_work_turn(payload, task, measurement_root):
    turn = payload.get("turn_id")
    if not turn:
        return False
    try:
        measured = measurement_store(measurement_root)
        if measured:
            _, store = measured
            with store.connection() as db:
                row = db.execute("SELECT work_id FROM turns WHERE session=? AND id=?", (payload["session_id"], turn)).fetchone()
            return row is not None and row["work_id"] == task
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error):
        pass
    return False


def waiting_ready_to_close(state, filename, cwd):
    try:
        answer = c.check_scope(state["scope"], state["result_path"], state_path=str(filename),
                               task_id=state["task_id"], workspace=str(cwd), waiting_probe=True)
    except (c.CompletionError, OSError, ValueError, TypeError, KeyError, TimeoutExpired):
        return False
    return not answer["failures"]


def completion_only_chat():
    runtime = sys.modules.get("ledger_runtime")
    active = getattr(runtime, "ACTIVE", None)
    return active is not None and (active.subject.get("observation_mode") == "off" or
        set(active.hooks["hooks"]) == {"SessionStart", "UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse"})


def _hook(payload, root=ROOT, measurement_root=None):
    quiet = root == ROOT and measurement_root is None and completion_only_chat()
    measured = (measurement_event(payload, measurement_root)
                if not quiet and (measurement_root is not None or root == ROOT) else {})
    closed = measured.pop("_closed_turn", False)
    reminder = measured.pop("_binding_reminder", None)
    claim = measured.pop("_claim_reminder", None)
    event = payload.get("hook_event_name")
    if event not in {"SessionStart", "UserPromptSubmit", "Stop"}: return measured
    if root == ROOT and measurement_root is None and not quiet:
        warning = watch_signal(payload["session_id"], event)
        if warning:
            measured["systemMessage"] = (measured.get("systemMessage", "") + " " + warning).strip()
    filename = pointer(root, c.text(payload.get("session_id")))
    cwd = c.path(payload.get("cwd"))
    desktop = Path(__file__).resolve().parents[2]
    # Bound sessions and new worktrees of Desktop repositories keep the same entry.
    if not filename.exists() and not desktop_workspace(cwd, desktop): return measured
    if event != "Stop":
        context = GUIDANCE + " 현재 session_id=" + payload["session_id"]
        context += "\n" + measured.get("hookSpecificOutput", {}).get("additionalContext", "")
        if filename.exists():
            try:
                state, _ = load_state(filename)
                goal = task_context(state, filename, payload["session_id"])
                context += ("\n기존 연결 작업=" + json.dumps(goal, ensure_ascii=False) +
                            "\n이 상태·대기는 위 작업에 한정됩니다. 현재 사용자 지시·우선순위·승인 철회를 따르되, "
                            "독립 작업까지 차단하거나 과거 질문의 답을 이 작업의 산출물로 대신하지 마세요. "
                            "complete/unbind에는 현재 목표의 --task-id와 --request-digest를 명시하세요.")
            except (c.CompletionError, OSError, ValueError, TypeError, KeyError) as exc:
                context += "\n기존 목표 연결 미확인: " + str(exc)[:1000] + ". 이 오류로 다른 독립 작업의 승인 상태를 추정하지 마세요."
        return {**measured, "hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    # A completion pointer can belong to a different task. Preserve its
    # verdict, but never use it to infer this turn's assignment.
    has_pointer = filename.exists()
    # In standalone mode the explicit complete/release command owns the
    # decision. A session pointer cannot establish the purpose of a new turn.
    if quiet or (not has_pointer and closed):
        return measured
    if has_pointer:
        reminder = None  # A bound task's review follows the existing scope.
    if claim is not None:
        reminder = binding_reminder(payload)
    result = stop_result(payload, filename, cwd, measurement_root) if has_pointer or not reminder else {}
    if reminder:
        if payload.get("stop_hook_active"):
            message = "현재 실행의 업무 연결이 확인되지 않았습니다. 자동 반복은 멈춥니다."
            result["systemMessage"] = (result.get("systemMessage", "") + " " + message).strip()
        else:
            try:
                if claim is None or claim():
                    result["decision"] = "block"
                    result["reason"] = (reminder + " " + result.get("reason", "")).strip()
            except (OSError, ValueError, sqlite3.Error):
                message = "현재 실행의 업무 연결 안내를 원장에 기록하지 못했습니다."
                result["systemMessage"] = (result.get("systemMessage", "") + " " + message).strip()
    if measured.get("systemMessage"):
        result["systemMessage"] = (measured["systemMessage"] + " " + result.get("systemMessage", "")).strip()
    return result


def stop_result(payload, filename, cwd, measurement_root):
    if not filename.exists():
        return {"systemMessage": "정리 완료 검증에 연결되지 않은 세션입니다. 정리 의도가 있으면 먼저 arm/bind 하세요. 미연결 상태는 완료 보증이 아닙니다."}
    try:
        state, _ = load_state(filename)
        if state["session_id"] != payload["session_id"]:
            raise c.CompletionError("session binding changed")
        if "cleanup" in state:
            command = "release" if state["cleanup"].get("answer", {}).get("stopped") else "complete/unbind"
            raise c.CompletionError("검사 통과 후 임시 기록 삭제가 미완료입니다. 현재 task/request와 pointer SHA로 " + command + "를 재실행하세요")
        if state["outcome"] in {"waiting", "blocked", "cancelled"}:
            c.control_reference(state.get("status_basis"))
            if measurement_root is None and completion_only_chat():
                return {}
            if not payload.get("stop_hook_active") and waiting_observer_recovery(state):
                reason = "검토할 GitHub 관측기가 준비됐습니다. 같은 작업에 recover-github-observer를 적용하고 남은 정리를 확인하세요."
                if same_work_turn(payload, state["task_id"], measurement_root):
                    return {"decision": "block", "reason": reason}
                return {"systemMessage": reason}
            if (state["outcome"] == "waiting" and not payload.get("stop_hook_active")
                    and state.get("scope") and state.get("result_path") and state.get("final_review")
                    and same_work_turn(payload, state["task_id"], measurement_root)
                    and waiting_ready_to_close(state, filename, cwd)):
                return {"decision": "block", "reason": (
                    "대기 중이던 정리의 기존 검토 결과와 현재 조건이 일치합니다. "
                    "같은 작업을 outcome working으로 재개하고 work-turn을 포함해 complete로 정리하세요.")}
            return {"systemMessage": "정리 미완료: " + state["outcome"] + ". 작업 종료 조건이 남은 상태입니다. 파일 손상 여부를 이 상태만으로 판단하지 마세요. 남은 범위·이유는 상태 근거에 보존되어 있습니다. 완료로 보고하지 마세요."}
        if state["outcome"] != "working" or state["scope"] is None:
            raise c.CompletionError("armed task has no frozen reviewed scope")
        scope = c.read_control(state["scope"])
        c.validate_state_identity(scope, state, filename)
        if not state.get('result_path') or not state.get('final_review'):
            raise c.CompletionError('required work observations and independent final review have not been finalized')
        answer = c.check_scope(state["scope"], state["result_path"], task_id=state["task_id"], workspace=str(cwd), review_ref=state["review"], state_path=str(filename))
        if answer["complete"]: return {"systemMessage": "정리 검사 통과: 고정한 범위의 현재 관측 완료. 사용자 최종 보고에 적용·배포·잔여 자원·예외를 포함하세요."}
        reason = "정리 미완료: " + json.dumps(answer["failures"], ensure_ascii=False)[:3000]
    except (c.CompletionError, OSError, ValueError, TypeError, KeyError) as exc:
        reason = "정리 미완료: " + str(exc)[:1000]
    if payload.get("stop_hook_active"):
        return {"systemMessage": reason + ". 자동 반복은 멈춥니다. 완료라고 보고하지 말고 해결하거나 상태 근거를 남기세요."}
    return {"decision": "block", "reason": reason + ". 승인된 남은 정리를 계속하고 현재 관측을 다시 확인하세요."}


def configuration(original, *, preserve_observer=False):
    def targets_command(handler):
        try:
            args = shlex.split(handler.get("command", ""))
        except ValueError:
            return False
        if args and args[0].startswith(c.GITHUB_OBSERVER_ENV + "="):
            args = args[1:]
        return len(args) >= 3 and args[1] in ("-I", "-B") and args[2] == str(Path(__file__).resolve())

    if not isinstance(original, dict) or not isinstance(original.get("hooks", {}), dict):
        raise c.CompletionError("invalid hooks configuration")
    result = c.decode(c.canonical(original))
    events = result.setdefault("hooks", {})
    command = shlex.quote(str(Path(sys.executable).resolve())) + " -I " + shlex.quote(str(Path(__file__).resolve())) + " hook"
    observer = c.github_observer() if c.GITHUB_OBSERVER_ENV in os.environ else None
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        legacy = {"hooks": [{"type": "command", "command": command, "timeout": 35}]}
        group = ({"hooks": [{"type": "command", "command": f"{c.GITHUB_OBSERVER_ENV}={shlex.quote(observer)} {command}",
                             "timeout": 35}]} if observer else legacy)
        groups = events.setdefault(event, [])
        if not isinstance(groups, list): raise c.CompletionError("invalid hook groups")
        existing = [{**g, "hooks": own} for g in groups
                    if (own := [h for h in g.get("hooks", []) if targets_command(h)])]
        if not existing:
            groups.append(group)
        elif existing != [group]:
            entry = existing[0]
            old_command = entry["hooks"][0].get("command", "")
            parts = shlex.split(old_command)
            owned_prefix = (parts and parts[0].startswith(c.GITHUB_OBSERVER_ENV + "=/") and
                            parts[1:] == shlex.split(command) and
                            entry == {"hooks": [{"type": "command", "command": old_command, "timeout": 35}]})
            if len(existing) != 1 or (entry != legacy and not owned_prefix):
                raise c.CompletionError("changed completion hook requires explicit review")
            if not preserve_observer:
                entry["hooks"][0].update(group["hooks"][0])
    return result


def adopt_session(filename, state, before, args):
    """Explicitly transfer a direct task; never infer work from another session."""
    if args.from_session == args.session or state.get("execution_owner") != "direct":
        raise c.CompletionError("use a distinct session and the registered execution owner's handoff")
    scope = c.read_control(state["scope"])
    if (args.task_id, args.request_digest) != (scope["task_id"], scope["request_digest"]):
        raise c.CompletionError("handoff task/request differs")
    target = pointer(filename.parent, args.session)
    if os.path.lexists(target):
        raise c.CompletionError("target session already has a task")
    basis = c.control_reference({"path": args.basis, "sha256": args.basis_sha256})
    pending = (state.get("handoff", {}).get("from_session") == args.from_session
               and state["session_id"] == args.session)
    if not pending and state["session_id"] != args.from_session:
        raise c.CompletionError("handoff source session differs")
    c.validate_state_identity(scope, {**state, "session_id": args.from_session}, filename)
    proposed = {**state, "session_id": args.session,
                "origin": state.get("origin", {"session_id": scope["session_id"], "state_path": scope["state_path"]}),
                "handoff": {"from_session": args.from_session, "to_session": args.session, "basis": basis}}
    c.capture_controls(proposed, location=target)
    with c.stored_controls(proposed, target):
        protect_records(proposed, target, proposed["resources"])
    # Persist the intent first. An interrupted rename leaves the exact source
    # retryable, without reconstructing its scope or resource inventory.
    replace(filename, proposed, before)
    os.rename(filename, target)
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return {"path": str(target), "sha256": c.sha(c.raw_file(str(target))),
            "task_id": state["task_id"], "origin_preserved": True}


def extend_scope(state, before, filename, args):
    if state["scope"] is None or state["outcome"] != "waiting":
        raise c.CompletionError("scope extension requires the existing waiting binding")
    if any(name in state for name in c.RECOVERY_BINDINGS if name not in {"owner_recovery", "source_preservation"}):
        raise c.CompletionError("resolve the existing recovery boundary before extending scope")
    if "cleanup" in state or "record_manifest" in state:
        raise c.CompletionError("reviewed record cleanup must finish before extending scope")
    c.control_reference(state.get("status_basis"))
    old_scope = c.read_control(state["scope"])
    preservation = state.get("source_preservation")
    preservation_paths = {}
    preserved = (c.carried_source_preservation(state["scope"], old_scope, state,
                                               c.scope_history(state["scope"], state),
                                               observed_paths=preservation_paths)
                 if "source_preservation" in state else {})
    new_ref = c.control_reference({"path": args.scope, "sha256": args.scope_sha256})
    new_scope = c.read_control(new_ref)
    c.additive_scope(old_scope, new_scope)
    c.validate_state_identity(new_scope, state, filename)
    recovery = (c.owner_recovery(state["scope"], old_scope, state["owner_recovery"], state=state)
                if "owner_recovery" in state else None)
    c.validate_source_targets(new_scope["checks"])
    c.validate_scope(new_scope, recovery, resources=state["resources"])
    added_checks = new_scope["checks"][len(old_scope["checks"]):]
    c.protect_retained_files(new_scope["checks"], added_checks)
    c.protect_retained_files(added_checks, [*old_scope["checks"], *state["resources"]])
    normal = c.control_reference({"path": args.review, "sha256": args.review_sha256})
    if c.read_control(normal) != c.scope_review_value(new_ref, state.get("owner_recovery"), preservation):
        raise c.CompletionError("scope review does not cover the extended scope")
    # Capture the old final verdict before invalidating it for the added work.
    c.capture_controls(state, location=filename)
    step = {"scope": state["scope"], "review": state["review"],
            "authorization": c.control_reference({"path": args.authorization, "sha256": args.authorization_sha256}),
            "delta_review": c.control_reference({"path": args.delta_review, "sha256": args.delta_review_sha256}),
            "previous_state_sha256": before,
            "result": ({"path": state["result_path"], "sha256": c.sha(c.control_bytes(state["result_path"]))}
                       if state["result_path"] else None), "final_review": state["final_review"]}
    if "owner_recovery" in state:
        step["owner_recovery"] = state["owner_recovery"]
    if preservation is not None:
        step["source_preservation"] = preservation
    proposed = {**state, "scope": new_ref, "review": normal,
                "scope_history": [*state.get("scope_history", []), step],
                "result_path": None, "final_review": None}
    history = c.scope_history(new_ref, proposed)
    if recovery is not None and c.owner_recovery(new_ref, new_scope, proposed["owner_recovery"], state=proposed) != recovery:
        raise c.CompletionError("owner recovery changed while extending scope")
    c.protect_bound_records(new_scope, proposed, filename, proposed["resources"])
    c.capture_controls(proposed, location=filename)
    if preserved and c.carried_source_preservation(new_ref, new_scope, proposed, history,
                                                   observed_paths=preservation_paths) != preserved:
        raise c.CompletionError("source preservation changed while extending scope")
    return proposed


def resolve_reservation(state, before, args):
    if state["scope"] is None:
        raise c.CompletionError("reservation resolution requires a frozen scope")
    if any(row["id"] == args.id for row in state.get("reservation_resolutions", [])):
        raise c.CompletionError("reservation already resolved; preserve its original history")
    row = {"id": c.text(args.id), "evidence": {"path": args.evidence, "sha256": args.evidence_sha256},
           "review": {"path": args.review, "sha256": args.review_sha256}}
    evidence = c.read_control(row["evidence"])
    if evidence["previous_state_sha256"] != before:
        raise c.CompletionError("resolution is not for the exact previous pointer")
    proposed = {**state, "reservation_resolutions": [*state.get("reservation_resolutions", []), row]}
    c.reservation_resolutions(c.read_control(state["scope"]), proposed)
    return proposed


def process_target(target):
    """Validate a captured handle at admission, without requiring its absence."""
    c.fields(target, ("pid", "identity"))
    if type(target["pid"]) is not int or not 1 <= target["pid"] <= 2**31 - 1:
        raise c.CompletionError("valid positive process PID required")
    identity = c.text(target["identity"])
    if re.match(r"^[A-Za-z]{3} [A-Za-z]{3} [ 0-9]{2} [0-9:]{8} [0-9]{4}\b", identity) is None:
        raise c.CompletionError("observed process start identity required")


def repair_process_record(state, before, args):
    """Supplement only a historical null identity; never replace a process."""
    if state["scope"] is None:
        raise c.CompletionError("process record repair requires the frozen scope")
    proof_ref = c.control_reference({"path": args.evidence, "sha256": args.evidence_sha256})
    review_ref = c.control_reference({"path": args.review, "sha256": args.review_sha256})
    proof = c.read_control(proof_ref)
    c.fields(proof, ("task_id", "session_id", "request_digest", "scope_sha256", "previous_state_sha256",
                     "resource", "identity", "source", "reason", "previous_final_review"))
    scope = c.read_control(state["scope"])
    if ((args.task_id, args.request_digest) != (state["task_id"], scope["request_digest"])
            or (proof["task_id"], proof["session_id"], proof["request_digest"], proof["scope_sha256"],
                proof["previous_state_sha256"], proof["previous_final_review"]) !=
               (state["task_id"], state["session_id"], scope["request_digest"], state["scope"]["sha256"],
                before, state["final_review"])):
        raise c.CompletionError("process repair differs from the exact current goal and pointer")
    found = [item for item in state["resources"] if item["id"] == args.id]
    if len(found) != 1 or c.canonical(found[0]) != c.canonical(proof["resource"]):
        raise c.CompletionError("process repair must preserve the exact original resource")
    original = found[0]
    if original["kind"] != "process_absent":
        raise c.CompletionError("only a historical process record can be supplemented")
    c.fields(original["target"], ("pid", "identity"))
    if original["target"]["identity"] is not None:
        raise c.CompletionError("only a missing null process identity can be supplemented")
    target = {**original["target"], "identity": proof["identity"]}
    process_target(target)
    c.text(proof["reason"])
    source_ref = c.control_reference(proof["source"])
    source = c.read_control(source_ref)
    c.fields(source, ("pid", "identity", "source_tool", "source_call_id"))
    c.text(source["source_tool"]); c.text(source["source_call_id"])
    if c.canonical({key: source[key] for key in target}) != c.canonical(target):
        raise c.CompletionError("process identity differs from the supplied observation")
    c.github_observer_scope(state["scope"], scope, state)
    if c.process_identity(target["pid"]) is not None:
        raise c.CompletionError("historical process repair requires current PID absence")
    expected = {"scope_sha256": state["scope"]["sha256"], "evidence_sha256": proof_ref["sha256"],
                "resource_sha256": c.sha(c.canonical(original)), "previous_state_sha256": before,
                "status": "No Findings"}
    if c.read_control(review_ref) != expected:
        raise c.CompletionError("exact independent process repair review required")
    # Preserve the malformed original, old final review, source, and judgment in
    # existing append-only control history. No state reset or check relaxation.
    for ref in (proof_ref, review_ref, source_ref, state["final_review"]):
        if ref:
            c.remember_control(state, ref, c.control_bytes(ref["path"], ref["sha256"]))
    original["target"] = target
    state["final_review"] = None  # Require a new final review after this correction.
    return state


def publication_admissions(state, accepted, *, final):
    """Validate allowed deltas against the disk CAS state before capturing inputs."""
    c.fields(state, c.STATE_FIELDS, c.STATE_OPTIONAL)
    if state["intent"] != "closure":
        raise c.CompletionError("invalid closure intent")
    if not isinstance(state["resources"], list):
        raise c.CompletionError("expected accumulated resource list")
    if "cleanup" in state or accepted is not None and "cleanup" in accepted:
        raise c.CompletionError("pending record cleanup must use complete/unbind/release")
    if final and (accepted is None or accepted["scope"] is None):
        raise c.CompletionError("final publication requires an existing frozen scope")
    previous_rows = accepted.get("control_records", []) if accepted else []
    rows = state.get("control_records", [])
    if (not isinstance(previous_rows, list) or not isinstance(rows, list)
            or ("control_records" in state) != (accepted is not None and "control_records" in accepted)
            or c.canonical(rows) != c.canonical(previous_rows)):
        raise c.CompletionError("publication must preserve accepted controls before capture")
    if (("record_manifest" in state) != (accepted is not None and "record_manifest" in accepted)
            or c.canonical(state.get("record_manifest")) != c.canonical(accepted.get("record_manifest") if accepted else None)):
        raise c.CompletionError("publication must preserve the prior record manifest before capture")
    if accepted is None:
        # A fresh producer can create an initial state, not import historical authority.
        allowed = set(c.STATE_FIELDS) | {"execution_owner"}
        if (set(state) - allowed or rows or state["outcome"] != "working"
                or state["resources"] or state["result_path"] is not None or state["final_review"] is not None):
            raise c.CompletionError("initial publication cannot claim history or final inputs")
        if (state["scope"] is None) != (state["review"] is None):
            raise c.CompletionError("initial scope and review must be paired")
        if state["scope"] is not None:
            c.fields(state["scope"], ("path", "sha256")); c.fields(state["review"], ("path", "sha256"))
            c.validate_admission_targets(c.read_control(state["scope"])["checks"])
        return state["resources"]
    # Resource updates and reviewed final inputs are the only generic transitions.
    # bind/outcome/adopt/recover and cleanup retain their dedicated owner boundaries.
    allowed = {"resources"} | ({"result_path", "final_review"} if final else set())
    controlled = {"control_records", "record_manifest"}
    changed = {name for name in (state.keys() | accepted.keys()) - controlled
               if name not in state or name not in accepted
               or c.canonical(state[name]) != c.canonical(accepted[name])}
    if changed - allowed:
        raise c.CompletionError("publication must preserve owner state: " + ", ".join(sorted(changed - allowed)))
    if final and c.canonical(accepted["resources"]) != c.canonical(state["resources"]):
        raise c.CompletionError("final publication must preserve the accepted accumulated resources")
    if final and (state["result_path"] is None or state["final_review"] is None):
        raise c.CompletionError("final publication requires the result/review pair")
    for resource in state["resources"]:
        c.fields(resource, ("id", "kind", "target", "basis"))
        c.text(resource["id"])
    previous = {resource["id"]:resource for resource in accepted["resources"]}
    current = {resource["id"]:resource for resource in state["resources"]}
    resolved = {row["id"] for row in accepted.get("reservation_resolutions", [])}
    if len(previous) != len(accepted["resources"]) or len(current) != len(state["resources"]):
        raise c.CompletionError("duplicate accumulated resource identity")
    if list(current)[:len(previous)] != list(previous):
        raise c.CompletionError("publication must preserve accumulated resource order")
    for key, old in previous.items():
        new = current.get(key)
        if c.canonical(new) != c.canonical(old):
            if key in resolved:
                raise c.CompletionError("publication must preserve resolved original reservations")
            attached = (old["kind"] == "reserved" and new and new["kind"] in c.CLEANUP_KINDS
                        and {k:v for k,v in new.items() if k not in {"kind", "target"}}
                        == {k:v for k,v in old.items() if k not in {"kind", "target"}})
            if not attached:
                raise c.CompletionError("publication must preserve accumulated resource obligations")
    if any(resource["kind"] != "reserved" or resource["target"] != {}
           for resource in state["resources"][len(previous):]):
        raise c.CompletionError("publication must reserve new resources before attaching them")
    return state["resources"] if final else [resource for resource in state["resources"]
        if c.canonical(previous.get(resource["id"])) != c.canonical(resource)]


def publish(filename, state, before, *, final=False):
    """Shared publication boundary; the disk state owns authority and history."""
    accepted = None
    if os.path.lexists(filename):
        accepted, digest = load_state(filename)
        if digest != before:
            raise c.CompletionError("pointer changed; reread before publication")
    elif before is not None:
        raise c.CompletionError("pointer disappeared")
    admitted = publication_admissions(state, accepted, final=final)
    with c.stored_controls(state, filename):
        protect_records(state, filename, admitted, observing=final, admitting_resources=not final)
    c.capture_controls(state, final=final, location=filename, observing=final)
    previous_rows = accepted.get("control_records", []) if accepted else []
    if c.canonical(state.get("control_records", [])[:len(previous_rows)]) != c.canonical(previous_rows):
        raise c.CompletionError("capture changed the accepted control prefix")
    with c.stored_controls(state, filename):
        protect_records(state, filename, admitted, observing=final, admitting_resources=not final)
    return replace(filename, state, before)


def recover_final_records(state, scope, payload, review_path, *, allow_stopped=False):
    """Accept only reviewed control bytes for exact paths in an absent record root."""
    root = scope["record_root"]
    directory = c.path(root["path"])
    if not record_path_absent(directory):
        raise c.CompletionError("record recovery requires the original record directory to be absent")
    result = payload["result"]
    c.fields(result, ("scope_sha256", "checks", "exceptions"), ("owner_updates", "exception_groups"))
    checks = result["checks"]
    if result["scope_sha256"] != state["scope"]["sha256"] or not isinstance(checks, dict) or set(checks) != {check["id"] for check in scope["checks"]}:
        raise c.CompletionError("record recovery must cover the original frozen scope")
    review = payload["review"]
    stopped = (allow_stopped and state["outcome"] in {"blocked", "cancelled"}
               and isinstance(review, dict) and review.get("disposition") == "stopped")
    expected_review = c.final_review_fields(state["scope"], scope, state, c.sha(c.canonical(result)),
                                            review_path, stopped=stopped)
    if review != expected_review:
        raise c.CompletionError("record recovery requires independent review of the exact final result")
    rows = payload["records"]
    if not isinstance(rows, list) or not rows:
        raise c.CompletionError("record recovery needs exact record bytes")
    restored = {}
    locations = set()
    for row in rows:
        c.fields(row, ("path", "sha256", "data"))
        ref = (row["path"], c.digest(row["sha256"]))
        if not c.is_task_record(row, root) or ref[0] in locations or not isinstance(row["data"], str):
            raise c.CompletionError("invalid or duplicate recovered record")
        raw = base64.b64decode(row["data"], validate=True)
        if c.sha(raw) != ref[1]:
            raise c.CompletionError("recovered record SHA differs")
        restored[ref] = raw
        locations.add(ref[0])
    allowed = set()
    for check in scope["checks"]:
        if check["kind"] not in {"evidence", "improvement"}:
            continue
        target = check["target"]
        if check["kind"] == "improvement":
            basis = c.read_control(target["plan"])["basis"]
            allowed.add((basis["path"], basis["sha256"]))
        expected = checks[check["id"]]
        if stopped and expected == {}:
            continue
        ref = (target["path"], c.digest(expected["sha256"]))
        allowed.add(ref)
        if check["kind"] == "improvement":
            raw = restored.get(ref)
            record = c.decode(c.control_bytes(*ref) if raw is None else raw)
            for case in record["cases"]:
                after = case["after"]
                allowed.add((after["path"], after["sha256"]))
    if restored.keys() - allowed:
        raise c.CompletionError("recovered records exceed the reviewed evidence paths")
    for (location, digest), raw in restored.items():
        c.remember_control(state, {"path": location, "sha256": digest}, raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings", default=str(ROOT), help="private per-session pointer directory; host installation uses the default")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("hook")
    subs.add_parser("recover-ledger")
    config = subs.add_parser("configure")
    config.add_argument("--existing", required=True); config.add_argument("--output", required=True)
    for name in ("arm", "bind", "extend", "reserve", "attach", "resolve-reservation", "repair-process-record", "finalize", "complete", "outcome", "inspect", "unbind", "release", "recover-owner", "preserve-source", "recover-filesystem", "recover-github-observer", "recover-observer-runtime", "adopt"):
        item = subs.add_parser(name)
        item.add_argument("--session", required=True)
        if name == "arm":
            item.description = ("For direct work, use the returned record_root in the scope seed. "
                                f"{RECORD_PARENT_ENV} selects a private persistent parent outside Git checkouts. "
                                "The default is .completion-records beside the .github checkout.")
            item.add_argument("--task-id", required=True)
            item.add_argument("--expected-sha256", help="Reallocate a missing record root before bind using the current pointer SHA")
        else: item.add_argument("--expected-sha256", required=True, help="current pointer SHA; CAS under a local lock")
        if name in {"complete", "unbind", "release", "adopt", "repair-process-record"}:
            if name != "repair-process-record":
                item.add_argument('--work-turn',action='append',help='Current explicit goal turn(s) to attach to automatic cleanup measurement; never infer them from an old binding')
            item.add_argument("--task-id", required=True, help="current user goal identity, not a task inferred from an old session")
            item.add_argument("--request-digest", required=True, help="current goal's frozen request digest; completion binding does not supply caller intent")
        if name == "adopt": item.add_argument("--from-session", required=True)
        if name in {"bind", "extend"}:
            item.add_argument("--scope", required=True); item.add_argument("--scope-sha256", required=True)
            item.add_argument("--review", required=True); item.add_argument("--review-sha256", required=True)
        if name == "extend":
            item.add_argument("--authorization", required=True); item.add_argument("--authorization-sha256", required=True)
            item.add_argument("--delta-review", required=True); item.add_argument("--delta-review-sha256", required=True)
        if name in {"reserve", "attach", "adopt"}:
            if name != "adopt": item.add_argument("--id", required=True)
            item.add_argument("--basis", required=True); item.add_argument("--basis-sha256", required=True)
        if name == "attach": item.add_argument("--resource", required=True, help="JSON with fixed kind,target; actual tool handle and owner record")
        if name == "resolve-reservation": item.add_argument("--id", required=True)
        if name in {"finalize", "complete"}:
            item.add_argument("--result"); item.add_argument("--review"); item.add_argument("--review-sha256")
            item.add_argument("--inputs", choices=("-",), help=(
                "read {result,review} JSON from stdin. If the original record directory is absent, "
                "optional records [{path,sha256,data}] supply reviewed task control bytes as Base64."))
        if name == "repair-process-record": item.add_argument("--id", required=True)
        if name in {"recover-owner", "preserve-source", "recover-filesystem", "recover-github-observer", "recover-observer-runtime", "resolve-reservation", "repair-process-record"}:
            item.add_argument("--evidence", required=True); item.add_argument("--evidence-sha256", required=True)
            item.add_argument("--review", required=True); item.add_argument("--review-sha256", required=True)
        if name == "recover-filesystem":
            item.add_argument("--owner-recovery", help="Exact reviewed companion {evidence,review} binding when owner bytes also changed")
            item.add_argument("--owner-recovery-sha256")
        if name == "outcome":
            item.add_argument("--status", required=True, choices=("working", "waiting", "blocked", "cancelled"))
            item.add_argument("--basis", required=True); item.add_argument("--basis-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "recover-ledger":
            if Path(args.bindings) != ROOT:
                raise c.CompletionError("recovery requires the installed bindings")
            recover_ledger()
            return 0
        if args.command == "hook":
            answer = hook(c.decode(sys.stdin.buffer.read()), Path(args.bindings))
        elif args.command == "configure":
            answer = c.write_new(args.output, configuration(c.decode(c.raw_file(args.existing))))
        else:
            filename = pointer(Path(args.bindings), args.from_session if args.command == "adopt" else args.session)
            with locked(filename.parent):
                if args.command == "arm":
                    answer = arm(filename, args)
                else:
                    state, before = load_state(filename)
                    if before != c.digest(args.expected_sha256) or (args.command != "adopt" and state["session_id"] != args.session):
                        raise c.CompletionError("stale pointer or wrong session")
                    with c.stored_controls(state, filename):
                        if args.command == "adopt":
                            answer = adopt_session(filename, state, before, args)
                            print(c.canonical(answer).decode()); return 0
                        if "cleanup" in state:
                            if args.command not in {"complete", "unbind", "release"}:
                                raise c.CompletionError("only complete/unbind/release can resume pending record cleanup")
                            if (args.task_id, args.request_digest) != (state["task_id"], state["cleanup"]["request_digest"]):
                                raise c.CompletionError("current task/request differs from pending record cleanup")
                            if (args.command == "release") != (state["cleanup"]["answer"].get("stopped") is True):
                                raise c.CompletionError("cleanup disposition differs from the checked outcome")
                            answer = finish_cleanup(filename, state, before, args.work_turn)
                            print(c.canonical(answer).decode()); return 0
                        if args.command in {"complete", "unbind", "release"}:
                            goal = task_context(state, filename, args.session)
                            if (c.text(args.task_id), c.digest(args.request_digest)) != (goal["task_id"], goal.get("request_digest")):
                                raise c.CompletionError("current task/request differs from the frozen binding; preserve it and review the current goal")
                        if args.command == "extend":
                            state = extend_scope(state, before, filename, args)
                        elif args.command == "bind":
                            if state["scope"] is not None: raise c.CompletionError("scope already frozen; recovery must not replace original obligations")
                            scope_ref = c.control_reference({"path": args.scope, "sha256": args.scope_sha256})
                            review_ref = c.control_reference({"path": args.review, "sha256": args.review_sha256})
                            scope = c.read_control(scope_ref)
                            if armed_record := state.get("armed_record"):
                                if (scope.get("record_root") != armed_record
                                        or c.record_directory(armed_record["path"]) != armed_record):
                                    raise c.CompletionError("use the exact record_root returned by arm")
                            c.validate_admission_targets(scope["checks"], state["resources"])
                            c.validate_scope(scope)
                            c.validate_state_identity(scope, state, filename)
                            if c.read_control(review_ref) != {"scope_sha256": args.scope_sha256, "status": "No Findings"}:
                                raise c.CompletionError("review is not for this exact scope")
                            proposed = {**state, "scope": scope_ref, "review": review_ref}
                            protect_records(proposed, filename, state["resources"])
                            state.update(proposed)
                        elif args.command == "resolve-reservation":
                            state = resolve_reservation(state, before, args)
                        elif args.command == "repair-process-record":
                            state = repair_process_record(state, before, args)
                        elif args.command in {"reserve", "attach"}:
                            basis = c.control_reference({"path": args.basis, "sha256": args.basis_sha256})
                            found = [r for r in state["resources"] if r["id"] == args.id]
                            if args.command == "reserve":
                                if found: raise c.CompletionError("duplicate resource reservation")
                                state["resources"].append({"id": c.text(args.id), "kind": "reserved", "target": {}, "basis": basis})
                            else:
                                if any(row["id"] == args.id for row in state.get("reservation_resolutions", [])):
                                    raise c.CompletionError("resolved reservation cannot later attach a resource")
                                if len(found) != 1 or found[0]["kind"] != "reserved": raise c.CompletionError("resource must be reserved before creation")
                                resource = c.decode(sys.stdin.buffer.read() if args.resource == "-"
                                                    else c.raw_file(args.resource))
                                c.fields(resource, ("kind", "target"))
                                if resource["kind"] not in {"absent", "ref_absent", "remote_ref_absent", "worktree_absent", "process_absent"} or not isinstance(resource["target"], dict):
                                    raise c.CompletionError("pointer covers temporary resources only; retained outputs/runtime need fixed owner scope checks")
                                if resource["kind"] == "process_absent":
                                    process_target(resource["target"])
                                if resource["kind"] in {"ref_absent", "remote_ref_absent"}:
                                    c.validate_ref_observer(resource["kind"], resource["target"].get("ref"))
                                protect_records(state, filename, [resource], admitting_resources=True)
                                if resource["kind"] == "remote_ref_absent":
                                    target = resource["target"]
                                    target["remote_binding"] = c.remote_identity(target["repository"], target["remote"])
                                found[0].update(resource, basis=basis)
                            if state["scope"] is None and "armed_record" in state:
                                c.remember_control(state, basis)
                        elif args.command in {"recover-github-observer", "recover-observer-runtime"}:
                            if args.command == "recover-github-observer":
                                key = "github_observer_recovery"
                                if (state["outcome"] != "waiting" or state["scope"] is None or
                                        key in state or "record_manifest" in state):
                                    raise c.CompletionError("GitHub observer recovery requires a waiting task without prior recovery or cleanup")
                                if not waiting_observer_recovery(state):
                                    raise c.CompletionError("waiting task has no actionable GitHub observer recovery")
                            else:
                                key = "observer_runtime_recovery"
                                if (state["outcome"] not in {"waiting", "blocked"} or state["scope"] is None or
                                        key in state or state["final_review"] is not None or "record_manifest" in state):
                                    raise c.CompletionError("observer runtime recovery requires a waiting or blocked task without prior runtime recovery or final inputs")
                                c.control_reference(state.get("status_basis"))
                            binding = {"evidence": {"path": args.evidence, "sha256": args.evidence_sha256},
                                       "review": {"path": args.review, "sha256": args.review_sha256}}
                            if c.read_control(binding["evidence"])["previous_state_sha256"] != before:
                                raise c.CompletionError("observer recovery is not for the exact previous pointer")
                            proposed = {**state, key: binding}
                            scope = c.filesystem_scope(state["scope"], c.read_control(state["scope"]), proposed)
                            c.validate_state_identity(scope, state, filename)
                            recovery = c.owner_recovery(state["scope"], scope, state["owner_recovery"], state=proposed) if "owner_recovery" in state else None
                            c.validate_scope(scope, recovery, resources=state["resources"])
                            state[key] = binding
                        elif args.command == "recover-filesystem":
                            if state["outcome"] != "waiting" or state["scope"] is None or "filesystem_recovery" in state:
                                raise c.CompletionError("filesystem recovery requires a waiting task without prior filesystem recovery")
                            c.control_reference(state.get("status_basis"))
                            binding = {"evidence": {"path": args.evidence, "sha256": args.evidence_sha256},
                                       "review": {"path": args.review, "sha256": args.review_sha256}}
                            evidence = c.read_control(binding["evidence"])
                            if evidence["previous_state_sha256"] != before:
                                raise c.CompletionError("filesystem recovery is not for the exact previous pointer")
                            proposed = {**state, "filesystem_recovery": binding}
                            if bool(args.owner_recovery) != bool(args.owner_recovery_sha256):
                                raise c.CompletionError("companion owner recovery requires both path and SHA")
                            if args.owner_recovery:
                                companion = c.read_control({"path": args.owner_recovery, "sha256": args.owner_recovery_sha256})
                                c.fields(companion, ("evidence", "review"))
                                if c.read_control(companion["evidence"]).get("previous") != state.get("owner_recovery"):
                                    raise c.CompletionError("companion recovery must preserve the exact previous owner binding")
                                proposed["owner_recovery"] = companion
                            scope = c.filesystem_scope(state["scope"], c.read_control(state["scope"]), proposed)
                            recovery = c.owner_recovery(state["scope"], scope, proposed["owner_recovery"], state=proposed) if "owner_recovery" in proposed else None
                            c.validate_scope(scope, recovery, resources=state["resources"])
                            state["filesystem_recovery"] = binding
                            if args.owner_recovery:
                                state["owner_recovery"] = companion
                        elif args.command == "recover-owner":
                            if state["outcome"] != "waiting" or state["scope"] is None:
                                raise c.CompletionError("owner recovery requires the existing waiting binding")
                            c.control_reference(state.get("status_basis"))
                            binding = {"evidence": {"path": args.evidence, "sha256": args.evidence_sha256},
                                       "review": {"path": args.review, "sha256": args.review_sha256}}
                            evidence = c.read_control(binding["evidence"])
                            if evidence.get("previous") != state.get("owner_recovery"):
                                raise c.CompletionError("owner recovery must preserve the exact previous evidence and review")
                            proposed = {**state, "owner_recovery": binding}
                            scope = c.filesystem_scope(state["scope"], c.read_control(state["scope"]), proposed)
                            c.validate_state_identity(scope, state, filename)
                            recovery = c.owner_recovery(state["scope"], scope, binding, state=proposed)
                            c.validate_scope(scope, recovery, resources=state["resources"])
                            state["owner_recovery"] = binding
                        elif args.command == "preserve-source":
                            if state["outcome"] != "waiting" or state["scope"] is None or "source_preservation" in state:
                                raise c.CompletionError("source preservation requires the existing waiting binding and cannot replace a preservation")
                            c.control_reference(state.get("status_basis"))
                            binding = {"evidence": {"path": args.evidence, "sha256": args.evidence_sha256},
                                       "review": {"path": args.review, "sha256": args.review_sha256}}
                            scope = c.filesystem_scope(state["scope"], c.read_control(state["scope"]), state)
                            c.validate_state_identity(scope, state, filename)
                            if c.read_control(binding["evidence"])["previous_state_sha256"] != before:
                                raise c.CompletionError("source preservation is not for the exact previous pointer")
                            recovery = c.owner_recovery(state["scope"], scope, state["owner_recovery"], state=state) if "owner_recovery" in state else None
                            c.validate_scope(scope, recovery, resources=state["resources"])
                            c.source_preservation(state["scope"], scope, binding)
                            state["source_preservation"] = binding
                        elif args.command in {"finalize", "complete"}:
                            if args.inputs:
                                if any((args.result, args.review, args.review_sha256)):
                                    raise c.CompletionError("use stdin inputs or file inputs, not both")
                                payload = c.decode(sys.stdin.buffer.read())
                                c.fields(payload, ("result", "review"), ("records",))
                                scope = c.read_control(state["scope"])
                                root = c.path(scope["record_root"]["path"])
                                result_raw, review_raw = c.canonical(payload["result"]), c.canonical(payload["review"])
                                result_origin, review_origin = root / ".state-result.json", root / ".state-final-review.json"
                                if os.path.lexists(result_origin) or os.path.lexists(review_origin):
                                    raise c.CompletionError("stdin control origins must not shadow staging files")
                                if "records" in payload:
                                    recover_final_records(state, scope, payload, str(review_origin),
                                                          allow_stopped=args.command == "finalize")
                                state.update(result_path=str(result_origin), final_review={
                                    "path": str(review_origin), "sha256": c.sha(review_raw)})
                                protect_records(state, filename, state["resources"], observing=True)
                                c.remember_control(state, {"path": state["result_path"], "sha256": c.sha(result_raw)}, result_raw)
                                c.remember_control(state, state["final_review"], review_raw)
                                c.capture_controls(state, final=True, result_raw=result_raw, location=filename, observing=True)
                            elif any((args.result, args.review, args.review_sha256)):
                                if not all((args.result, args.review, args.review_sha256)):
                                    raise c.CompletionError("provide all result/review references together")
                                final = {"path": args.review, "sha256": args.review_sha256}
                                changed = (state.get("final_review") != final or state.get("result_path") != args.result
                                           or not any((r["path"], r["sha256"]) == (final["path"], final["sha256"])
                                                      for r in state.get("control_records", [])))
                                state.update(result_path=str(c.path(args.result)), final_review=c.control_reference(final))
                                c.capture_controls(state, final=changed, location=filename, observing=True)
                            elif not state.get("final_review") or not state.get("result_path"):
                                raise c.CompletionError("publish reviewed final inputs before completing")
                            protect_records(state, filename, state["resources"], observing=True)
                            if args.command == "complete":
                                # Preserve reviewed inputs for recovery before observing. A failed
                                # inspection leaves this CAS-updated pointer bound for retry.
                                c.capture_controls(state, location=filename, observing=True)
                                before = replace(filename, state, before)["sha256"]
                                scope = c.read_control(state["scope"])
                                answer = c.check_scope(state["scope"], state["result_path"], task_id=state["task_id"],
                                                       request_digest=args.request_digest, workspace=scope["environment"]["workspace"], review_ref=state["review"], state_path=str(filename), report=True)
                                if answer["complete"]:
                                    answer = close_checked(filename, state, before, scope, answer, args.work_turn)
                                answer["binding_released"] = answer["complete"]
                                print(c.canonical(answer).decode()); return 0 if answer["complete"] else 2
                        elif args.command == "outcome":
                            state.update(outcome=args.status, status_basis=c.control_reference({"path": args.basis, "sha256": args.basis_sha256}))
                            # Status evidence can record why the original scope is unavailable.
                            # Do not require that scope just to preserve this metadata.
                            checks = []
                            if state["scope"]:
                                try:
                                    checks = c.read_control(state["scope"])["checks"]
                                except (c.CompletionError, OSError, ValueError, TypeError):
                                    pass
                            for resource in [*checks, *state["resources"]]:
                                c.protect_completion_records(resource, [state["status_basis"]["path"]])
                        else:
                            scope = c.read_control(state["scope"])
                            answer = c.check_scope(state["scope"], state["result_path"], task_id=state["task_id"], workspace=scope["environment"]["workspace"], review_ref=state["review"], stopped=args.command == "release", state_path=str(filename))
                            if args.command in {"unbind", "release"}:
                                if not (answer["stopped"] if args.command == "release" else answer["complete"]): raise c.CompletionError("unfinished task remains bound")
                                answer = close_checked(filename, state, before, scope, answer, args.work_turn)
                            print(c.canonical(answer).decode()); return 0 if answer["complete"] or answer["stopped"] else 2
                        if args.command == "outcome":
                            c.remember_control(state, state["status_basis"], c.control_bytes(
                                state["status_basis"]["path"], state["status_basis"]["sha256"]))
                        elif args.command != "extend":  # extend_scope captures before its final live recheck.
                            c.capture_controls(state, location=filename, observing=args.command == "finalize")
                        answer = replace(filename, state, before)
        print(c.canonical(answer).decode()); return 0
    except (c.CompletionError, OSError, ValueError, TypeError, KeyError) as exc:
        print(c.canonical({"complete": False, "error": str(exc)}).decode()); return 2


if __name__ == "__main__": sys.exit(main())
