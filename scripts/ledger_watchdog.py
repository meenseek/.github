"""One independent user-service pass. Send fixed operator text, never ledger content."""
import datetime as dt
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

HOME = Path.home()
OWNER = HOME / "Desktop/.github"
OPS = OWNER.parent / "operations"
ROOT = OWNER / ".completion"
WATCH = ROOT / "ledger-watch"
UNITS = HOME / ".config/systemd/user"
TIMER = "codex-ledger-recovery.timer"
SERVICE = "codex-ledger-recovery.service"
HOOKS = HOME / ".codex/hooks.json"
# SQLite failures must reach the enclosing ledger stage, even after a
# successful write probe. Do not treat a busy ledger as a bad source.
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, ImportError, subprocess.SubprocessError)
PARENT_PENDING = "nested_parent_pending"
KST = dt.timezone(dt.timedelta(hours=9))
# No diagnostic, path, transcript, work identifier or user text is a message input.
NOTICES = {
    "record": "원장 기록 지연 · 원본을 유지하고 쓰기가 가능해지면 재처리합니다.",
    "hold": "정리 보류 · 원장 인계 전이라 기록을 보존했습니다. 자동으로 재검사합니다.",
    "pending": "정산 대기 · 정리 후 원장 확인이 지연되어 다시 확인합니다.",
    "review": "확인 필요 · 자동 복구가 보류됐습니다. 원본과 업무 연결을 확인해 주세요.",
    "recovered": "복구 완료 · 재시도가 끝났습니다. 실행 기록이 없는 정리는 완료 증빙만 보존합니다.",
    "timer": "복구 타이머 이상 · 자동 정리가 지연됩니다. 서비스 설치 상태를 확인해 주세요.",
    "service": "복구 실행 지연 · 보류 기록이 남아 있습니다. 복구 서비스 상태를 확인해 주세요.",
    "ledger": "원장 접근 실패 · 자동 정산이 지연됩니다. 외장 저장소 연결과 쓰기 상태를 확인해 주세요.",
    "hooks": "훅 설치 확인 필요 · 승인된 원장 설정과 일치하지 않습니다. 설치 및 신뢰 상태를 확인해 주세요.",
    "compatibility": "Codex 호환성 확인 필요 · 앱 또는 실행 신호 점검이 실패했습니다. 로컬 감시 상태를 확인해 주세요.",
    "compatibility-history": "이전 실행 재검사 · 이전 관측 구간에서 확인이 필요한 기록이 발견됐습니다. 감시기의 이전 실행 내역을 확인해 주세요.",
    "silent": "훅 실행 미확인 · 최근 대화 실행과 훅 신호가 일치하지 않습니다. Codex 훅 상태를 확인해 주세요.",
    "source": "원본 대조 필요 · 수집 누락 또는 원본 변경이 확인되어 해당 기록의 자동 처리를 보류했습니다.",
    "assignment": "업무 연결 확인 필요 · 귀속을 확인할 수 없는 실행이 남아 있습니다. 원래 업무를 확인해 주세요.",
    "backlog": "복구 장기 대기 · 15분 이상 지연됐습니다. 원장과 보류 상태를 확인해 주세요.",
    "watch": "감시 지연 · 주기 점검이 제때 실행되지 않았습니다. 사용자 타이머를 확인해 주세요.",
    "slack": "알림 전송 지연 · Slack 전송이 실패했습니다. 보류된 알림을 다시 전달합니다.",
    "replay": "기록 복구 · 훅에서 반영하지 못한 실행 기록을 원본에서 다시 수집했습니다.",
    "test": "설치 검증 · 독립 감시기에서 운영알림까지 전달을 확인합니다. 실제 장애가 아니며 조치는 필요 없습니다.",
}
for _key, _title in {"compatibility": "Codex 호환성 점검", "timer": "복구 타이머", "service": "복구 실행", "hooks": "훅 설치",
                    "ledger": "원장 연결", "silent": "훅 실행", "source": "원본 대조",
                    "assignment": "업무 연결", "backlog": "장기 대기", "watch": "독립 감시",
                    "slack": "Slack 전송"}.items():
    NOTICES[_key + "-ok"] = _title + " 정상화 · 재검사에서 정상 상태를 확인했습니다."


def private(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if (folder.resolve() != folder or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("unsafe control directory")


def write(path, data, expected=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None and (path.is_symlink() or path.read_bytes() != expected):
            raise ValueError("changed control")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def delivery_lock(folder):
    # Serialize pending-file replacement with acknowledgement, never with HTTP.
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def queue(folder, code, *, transition=False):
    """True wakes the relay, False updates pending delivery, None means suppressed."""
    if code not in NOTICES:
        raise ValueError("unsupported notice")
    with delivery_lock(folder) as fd:
        last = folder / (code + ".sent")
        retry_warning = code in {"record", "hold", "review", "pending"}
        recovery_code = "recovered" if retry_warning else code + "-ok"
        if code == "compatibility-history":
            recovery_code = "compatibility-ok"
        recovery = folder / (recovery_code + ".pending")
        # While offline another failure can supersede both the queued warning
        # and its recovery. Never deliver a stale all-clear for an open batch.
        reopened = recovery_code in NOTICES and recovery.exists()
        if (not transition and not reopened and (retry_warning or code == "replay")
                and last.exists() and 0 <= time.time() - last.stat().st_mtime < 300):
            return None
        pending = folder / (code + ".pending")
        fresh = not pending.exists()
        write(pending, b"")
        if reopened:
            recovery.unlink()
        os.fsync(fd)
        return fresh


def endpoint():
    path = OPS / ".state/slack-alert-webhook.curl"
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or path.resolve() != path or info.st_mode & 0o077 or info.st_size > 4096):
        raise ValueError("unsafe operator binding")
    # Only the existing incoming webhook URL, never arbitrary curl directives.
    matches = re.findall(r'^url\s*=\s*"https://hooks\.slack\.com(/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)"\s*$',
                         path.read_text(), re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("operator binding unavailable")
    return matches[0]


def post(text):
    connection = http.client.HTTPSConnection("hooks.slack.com", timeout=6)
    try:
        connection.request("POST", endpoint(), body=json.dumps({"text": text}).encode(),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status == 200 and response.read(64).strip() == b"ok"
    except (*ERRORS, http.client.HTTPException):
        return False
    finally:
        connection.close()


def message(rows):
    lines = ["[하네스] 원장 감시 · 담당 운영자"]
    for code, timestamp in rows:
        when = dt.datetime.fromtimestamp(timestamp, KST).strftime("%m-%d %H:%M KST")
        lines.append(f"• {when} 확인 · {NOTICES[code]}")
    return "\n".join(lines)


def deliver(folder):
    rows = []
    with delivery_lock(folder):
        for name in folder.glob("*.pending"):
            info = name.lstat()
            if name.stem in NOTICES and stat.S_ISREG(info.st_mode) and info.st_size == 0:
                rows.append((name.stem, info.st_mtime_ns, info.st_ino))
    if not rows:
        return
    rows.sort(key=lambda entry: (entry[1], entry[0] == "recovered"))
    failed = folder / "slack.failed"
    if failed.exists() and not any(code == "slack" for code, _, _ in rows):
        rows.insert(0, ("slack", failed.stat().st_mtime_ns, None))
    if not post(message([(code, stamp / 1e9) for code, stamp, _ in rows])):
        if not failed.exists():
            write(failed, b"")
        print("Slack delivery pending", file=sys.stderr)
        return
    with delivery_lock(folder):
        for code, stamp, inode in rows:
            write(folder / (code + ".sent"), b"")
            pending = folder / (code + ".pending")
            if pending.exists():
                info = pending.lstat()
                if (info.st_mtime_ns, info.st_ino) == (stamp, inode):
                    pending.unlink()
    failed.unlink(missing_ok=True)
    write(folder / "accepted", b"ok")


def ctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", "--user", *args],
                                   text=True, stderr=subprocess.DEVNULL, timeout=4).strip()


def raw_properties(unit):
    fields = ("FragmentPath,DropInPaths,ActiveState,UnitFileState,Result,NeedDaemonReload,"
              "LastTriggerUSec,ActiveEnterTimestamp,ExecMainExitTimestamp")
    return dict(line.split("=", 1) for line in ctl("show", "--timestamp=unix", unit, "-p", fields).splitlines() if "=" in line)


def unit_ok(unit, info=None):
    target = UNITS / unit
    if info is None:
        info = raw_properties(unit)
    return (info.get("FragmentPath") == str(target) and not info.get("DropInPaths")
            and info.get("NeedDaemonReload") == "no" and target.resolve() == target
            and target.read_bytes() == (OWNER / "systemd" / unit).read_bytes())


def properties(unit):
    info = raw_properties(unit)
    if not unit_ok(unit, info):
        raise ValueError("Unverified systemd unit")
    return info


def timer_ok():
    status = properties(TIMER)
    heartbeat = max(int(status.get(key, "@0").removeprefix("@") or 0) for key in ("LastTriggerUSec", "ActiveEnterTimestamp"))
    return (status.get("ActiveState") == "active" and status.get("UnitFileState") == "enabled"
            and status.get("Result") == "success" and 0 <= time.time() - heartbeat < 120)


def check_timer():
    return "ok" if timer_ok() else "repair"


def repair_timer():
    if properties(TIMER).get("UnitFileState") == "disabled":
        ctl("enable", TIMER)
    ctl("restart", TIMER)
    return "repaired" if timer_ok() else "blocked"


def check_watch(state):
    unit = "codex-ledger-watchdog.timer"
    if not unit_ok("codex-ledger-watchdog.service"):
        observe(state, "watch", True)
        return
    status = properties(unit)
    if status.get("UnitFileState") == "enabled" and status.get("ActiveState") != "active":
        ctl("start", unit)
        observe(state, "watch", properties(unit).get("ActiveState") != "active", repaired=True)
    else:
        observe(state, "watch", status.get("ActiveState") != "active")


def observe(state, code, failed, *, repaired=False):
    incidents = state.setdefault("incidents", {})
    if failed:
        # These checks report aggregate conditions: elapsed time alone is not a new incident.
        already_open = code in incidents
        repeat_due = (already_open and code not in {"silent", "assignment"}
                      and time.time() - incidents[code] >= 3600)
        if not already_open or repeat_due:
            queue(WATCH, code)
            incidents[code] = time.time()
    elif code in incidents or repaired:
        queue(WATCH, code + "-ok")
        incidents.pop(code, None)

def assignment_alerts(state, batchable, new):
    """Keep every gap. Only group a burst while a notified member is still open."""
    previous = state.pop("assignment_batch", {})
    old = set(previous.get("keys", ()))
    now = time.time()
    arrived = new & batchable
    continuing = old & batchable
    if continuing and 0 <= now - previous["since"] < 900:
        new -= arrived
        state["assignment_batch"] = dict(since=previous["since"], keys=sorted(continuing | arrived))
    elif arrived:
        state["assignment_batch"] = dict(since=now, keys=sorted(arrived))
    return new


def observe_problems(state, code, keys, *, batchable=frozenset()):
    """A shrinking backlog is progress. Only new problems need a new alert."""
    incidents = state.setdefault("incidents", {})
    field = code + "_notified"
    if code == "source":
        causes = state.get("source_causes", {})
        keys = {causes.get(key) or key for key in keys}
        waiting = state.get("nested_pending_since", {})
        if waiting and PARENT_PENDING not in state.get(field, []) and time.time() - min(waiting.values()) < 180:
            keys.discard(PARENT_PENDING)
        if not keys and waiting:
            # A pending parent is neither a confirmed failure nor an all-clear.
            # Keep an unacknowledged recovery due until the last check succeeds.
            with delivery_lock(WATCH) as fd:
                recovery = WATCH / "source-ok.pending"
                if recovery.exists():
                    incidents.setdefault(code, time.time())
                    recovery.unlink()
                    os.fsync(fd)
            state[field] = []
            return
    new = set(keys) - set(state.get(field, keys))
    if code == "assignment":
        new = assignment_alerts(state, batchable, new if code in incidents else set(keys))
    notice = code
    if code == "compatibility":
        check = state.get(code, {})
        history = set(check.get("historical_failures", [])) | set(check.get("awaiting_recheck", []))
        current = (set(keys) - history) | {k for k in keys if check.get("signals", {}).get(k, {}).get("failed")}
        # A new live failure can share its category with an older open case.
        new |= current - set(state.get("compatibility_current", current))
        state["compatibility_current"] = sorted(current)
        if keys and (new or set(keys)).isdisjoint(current):
            notice = "compatibility-history"
    if not keys:
        state.pop(field, None)
        observe(state, code, False)
        return
    if code not in incidents or new:
        queue(WATCH, notice)
        incidents[code] = time.time()
    state[field] = sorted(keys)


def observer():
    # Import independently of the application process and leave a detached mount untouched.
    sys.path.insert(0, str(OPS))
    import ledger_runtime
    runtime = ledger_runtime.activate()
    if runtime is None:
        raise ValueError("Missing reviewed installation")
    import llm_work as module
    store = module.WorkStore(module.DEFAULT_ROOT, read_only=True)
    return module, store


def verify_hooks(module, store):
    try:
        module.verify_execution_installation(store)
        return "ok"
    except ValueError:
        # Only missing owned handlers can be repaired. Both previously reviewed hashes
        # must already match the proposed bytes. Never re-approve a changed runtime.
        info = HOOKS.lstat()
        if (not stat.S_ISREG(info.st_mode) or HOOKS.resolve() != HOOKS or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            return "blocked"
        original = HOOKS.read_bytes()
        with store.checked_location():
            marker = json.loads((store.root / "enabled.json").read_bytes())
        if "owned_hooks_sha256" in marker:
            proposal, subject = module.restore_missing_hooks(original, store)
        else:
            proposal, subject = module.installation_subject(original)
        new = (module.canonical(proposal) + "\n").encode()
        if (subject["subject_sha256"] != marker["installation_subject"] or new == original
                or module.sha(new) != marker["hooks_sha256"]):
            return "blocked"
        write(HOOKS, new, expected=original)
        module.verify_execution_installation(store)
        return "repaired"


def catch_up(store, session, path, *, parent=None, replay=False):
    snapshot = path.lstat()
    if not stat.S_ISREG(snapshot.st_mode) or snapshot.st_nlink != 1:
        raise ValueError("unsafe source")
    result = store.sync(session, path, parent_session=parent, replay=replay)
    if set(result["issues"]) - {"started_at_installation_cutoff"}:
        raise ValueError("source needs review")
    return result["through_byte"] >= snapshot.st_size


def new_source(path, since):
    info = path.lstat()
    if info.st_mtime < since or info.st_size == 0:
        return None
    if path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid source path")
    with path.open("rb") as stream:
        header = json.loads(stream.readline(1024 * 1024))
    meta = header["payload"]
    if header["type"] != "session_meta" or not path.name.endswith("-" + meta["id"] + ".jsonl"):
        raise ValueError("unconfirmed session")
    if time.time() - max(since, dt.datetime.fromisoformat(header["timestamp"]).timestamp()) < 180 and time.time() - info.st_mtime < 90:
        return None
    return meta["id"], path, meta.get("parent_thread_id")


def receipt_gap(store, source, activated, limit):
    """Compare original receipt IDs even when an offset has reached EOF."""
    path = Path(source["path"])
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if ((info.st_dev, info.st_ino, info.st_size) != (source["device"], source["inode"], source["offset"])
                or info.st_nlink != 1 or path.resolve() != path):
            raise ValueError("changed source")
        header = json.loads(stream.readline(1024 * 1024))
        if header["payload"]["id"] != source["session"]:
            raise ValueError("wrong source")
        if info.st_size > limit:
            stream.seek(max(stream.tell(), info.st_size - limit))
            stream.readline()
        expected = set()
        fragments = {g["offset"]: g["sha256"] for g in json.loads(source["data"]).get("interrupted_tools", [])}
        while stream.tell() < info.st_size:
            line = stream.readline(info.st_size - stream.tell())
            fragment = fragments.get(stream.tell() - len(line))
            if fragment:
                if hashlib.sha256(line).hexdigest() != fragment:
                    raise ValueError("Interrupted tool evidence changed")
                continue
            if b'token_usage_record' not in line:
                continue
            row = json.loads(line)
            if row["type"] != "token_usage_record" or dt.datetime.fromisoformat(row["timestamp"]) < activated:
                continue
            payload = row["payload"]
            if (payload.get("thread_id") or payload.get("session_id")) == source["session"]:
                expected.add((payload["turn_id"], payload["response_id"]))
    with store.connection() as db:
        present = set(map(tuple, db.execute("SELECT turn_id,response FROM receipts WHERE session=?", (source["session"],))))
    return bool(expected - present)


def fingerprint(*fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def retain_reviews(state, code, candidates):
    """Only an explicit local review can add an exception. Never revive a retired one."""
    reviewed = state.setdefault("reviewed", {})
    reviewed[code] = sorted(candidates.intersection(reviewed.get(code, [])))
    state.setdefault("reviewable", {})[code] = sorted(candidates.difference(reviewed[code]))


def inspect_sources(module, store, state):
    now = time.time()
    since = state["since"]
    with store.connection() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM sources ORDER BY session")]
        activated = dt.datetime.fromisoformat(json.loads(db.execute(
            "SELECT value FROM metadata WHERE key='activated_at'").fetchone()[0]))
    known = {row["path"]: row for row in rows}
    changed, quiet = [], []
    # A successful visit to B must not resolve A. Keep only opaque identifiers
    # for outstanding errors, independently for append and receipt checks.
    problems = set(state.get("problems", []))
    causes = dict(state.get("source_causes", {}))
    waiting = dict(state.get("nested_pending_since", {}))
    notified = set(state.get("source_notified", []))
    tails = set()

    def mark(path, kind, failed, error=None):
        key = hashlib.sha256((kind + str(path)).encode()).hexdigest()
        cause = None
        if error is not None and isinstance(error, module.NestedParentPending):
            waiting.setdefault(key, now)
            cause = PARENT_PENDING
        else:
            waiting.pop(key, None)
            if error is not None and isinstance(error, module.NestedReceiptError):
                cause = "nested_receipt"
        if failed:
            # Only an already notified, never classified path can transfer its
            # notice. A confirmed change of cause still opens a new incident.
            if cause and key not in causes and key in notified:
                notified.add(cause)
            problems.add(key)
            causes[key] = cause
        else:
            problems.discard(key)
            causes.pop(key, None)

    for row in rows:
        path = Path(row["path"])
        try:
            info = path.lstat()
            if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_dev != row["device"]):
                raise ValueError("source identity changed")
            if info.st_ino != row["inode"]:
                if row["parent_session"] or info.st_size <= row["offset"]:
                    raise ValueError("source identity changed")
                # Let the collector authenticate the old prefix and the new start.
                changed.append((row["session"], path, None))
                continue
            data = json.loads(row["data"])
            if info.st_size < module.observed_size(row, data):
                # The cursor alone cannot prove that the unread tail was restored.
                mark(path, "append", True)
                continue
            if info.st_size > row["offset"]:
                last = data.get("last_scan_at")
                if now - info.st_mtime < 90 and not (last and now - dt.datetime.fromisoformat(last).timestamp() > 180):
                    continue
                if module.child_null_tail(row, data.get("pending_bytes", 0), info, store.source_roots):
                    key = fingerprint(row["session"], row["parent_session"], row["parent_turn"],
                                      row["path"], row["offset"], info.st_dev, info.st_ino,
                                      info.st_size, info.st_ctime_ns)
                    tails.add(key)
                    mark(path, "identity", False)
                    mark(path, "append", key not in state.get("reviewed", {}).get("source", []))
                    continue
                changed.append((row["session"], path, row["parent_session"]))
            else:
                mark(path, "identity", False)
                mark(path, "append", False)
                if now - info.st_mtime >= 90:
                    quiet.append(row)
        except FileNotFoundError:
            if json.loads(row["data"]).get("pending_bytes"):
                mark(path, "append", True)
        except ERRORS:
            mark(path, "identity", True)
    for root in store.source_roots:
        for path in root.glob("????/??/??/rollout-*.jsonl"):
            if str(path) in known:
                continue
            try:
                candidate = new_source(path, since)
                if candidate:
                    changed.append(candidate)
                    mark(path, "identity", False)
            except ERRORS:
                mark(path, "identity", True)
    start = state.get("next", 0) % max(1, len(changed))
    batch = (changed[start:] + changed[:start])[:12]
    state["next"] = start + len(batch)
    for session, path, parent in batch:
        try:
            offset = known.get(str(path), {}).get("offset", 0)
            if catch_up(store, session, path, parent=parent):
                mark(path, "identity", False)
                mark(path, "append", False)
            else:
                with store.connection() as db:
                    current = db.execute("SELECT offset FROM sources WHERE session=?", (session,)).fetchone()
                if not current or current[0] <= offset:
                    mark(path, "append", True)
        except ERRORS as exc:
            mark(path, "append", True, exc)
    audits = []
    if quiet:
        index = state.get("audit", 0) % len(quiet)
        audits.append(quiet[index])
        state["audit"] = index + 1
        # Recheck one prior failure as well, without starving the normal rotation.
        if problems:
            outstanding = [row for row in quiet
                           if hashlib.sha256(("audit" + row["path"]).encode()).hexdigest() in problems]
            if outstanding:
                retry = state.get("audit_retry", 0) % len(outstanding)
                state["audit_retry"] = retry + 1
                if outstanding[retry] is not quiet[index]:
                    audits.append(outstanding[retry])
    for row in audits:
        path = Path(row["path"])
        try:
            gap = receipt_gap(store, row, activated, module.MAX_SCAN)
            if gap and row["offset"] <= module.MAX_SCAN:
                # Never rewind a larger committed cursor into a partially replayed batch.
                catch_up(store, row["session"], path, parent=row["parent_session"], replay=True)
                gap = receipt_gap(store, row, activated, module.MAX_SCAN)
                if not gap:
                    queue(WATCH, "replay")
            mark(path, "audit", gap)
        except ERRORS as exc:
            mark(path, "audit", True, exc)
    retain_reviews(state, "source", tails)
    state["problems"] = sorted(problems)
    state["source_causes"] = causes
    state["nested_pending_since"] = waiting
    if notified:
        state["source_notified"] = sorted(notified)
    # Ordinary tail growth between intake and Stop is normal, even on long turns.
    if batch:
        store.reconcile_attribution()
    return bool(problems)


def batchable_assignment(db, store, row, data):
    """Recognize one verified client signature, without assigning its work."""
    if (data.get("start_kind") != "unknown" or data.get("desktop") or data.get("stop_runtime")
            or not data.get("intake_at") or not data.get("stop_at")):
        return False
    source = db.execute("SELECT * FROM sources WHERE session=?", (row["session"],)).fetchone()
    if not source or source["parent_session"]:
        return False
    try:
        if not (dt.datetime.fromisoformat(data["started_at"]) <= dt.datetime.fromisoformat(data["intake_at"])
                <= dt.datetime.fromisoformat(data["stop_at"]) <= dt.datetime.fromisoformat(data["ended_at"])):
            return False
        path = Path(source["path"])
        if not path.is_file() or path.resolve() != path or not any(path.is_relative_to(root) for root in store.source_roots):
            return False
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < source["offset"]
                    or (info.st_dev, info.st_ino) != (source["device"], source["inode"])):
                return False
            # Only the first native start in the registered prefix is eligible.
            # A later append can neither prove nor invalidate that start.
            limit = min(source["offset"], 1024 * 1024)
            header = json.loads(stream.readline(limit))
            meta = header["payload"]
            if (header["type"] != "session_meta" or meta["id"] != row["session"]
                    or meta.get("originator") != "orca_desktop" or meta.get("source") != "vscode"
                    or meta.get("thread_source") != "user" or meta.get("parent_thread_id")):
                return False
            while stream.tell() < limit:
                raw = stream.readline(limit - stream.tell())
                if not raw.endswith(b"\n"):
                    return False
                event = json.loads(raw)
                start = event["payload"]
                if event["type"] == "event_msg" and start.get("type") == "task_started":
                    attr = start["turn_attribution"]
                    return (event["timestamp"] == data["started_at"] and attr["turn_trigger"] is None
                            and attr["parent_turn_id"] is None
                            and start["turn_id"] == attr["turn_id"] == row["id"]
                            and start["root_turn_id"] == attr["root_turn_id"] == row["id"])
            return False
    except ERRORS:
        return False


def cron_rejection(db, row, verified, previous):
    """Retain a proven pre-response rejection only while the original file is gone."""
    session = row["session"]
    source = db.execute("SELECT * FROM sources WHERE session=?", (session,)).fetchone()
    if not source:
        return None
    proof = fingerprint(dict(row), dict(source))
    if verified:
        return proof
    if proof not in previous:
        return None
    path = Path(source["path"])
    try:
        if path.resolve() != path:
            return None
        path.lstat()
    except FileNotFoundError:
        # The original verdict required an entire single-run session with no activity.
        if not (db.execute("SELECT 1 FROM receipts WHERE session=? LIMIT 1", (session,)).fetchone()
                or db.execute("SELECT 1 FROM tool_events WHERE session=? LIMIT 1", (session,)).fetchone()):
            return proof
    except (OSError, RuntimeError):
        pass
    return None


def inspect_execution(store, state, *, handoff_failed=False):
    # A pulse from another session cannot hide missing lifecycle hooks.
    cutoff = state["since"]
    missing = False
    unbound, candidates, batchable = set(), set(), set()
    notified = set(state.get("assignment_notified", ()))
    active = set(state.get("assignment_batch", {}).get("keys", ()))
    previous = set(state.get("cron_rejections", ()))
    rejections = set()
    terminal = dict(quota_rejected=0, exec_response=0, exec_failed=0)
    with store.connection() as db:
        db.execute("BEGIN")
        ambiguous = store.ambiguous_usage(db)
        for row in db.execute("""SELECT session,id,work_id,data FROM turns WHERE parent_session IS NULL
                AND observed_at >= ? AND json_extract(data,'$.started_at') IS NOT NULL""",
                (dt.datetime.fromtimestamp(cutoff, dt.timezone.utc).isoformat(),)):
            data = json.loads(row["data"])
            started = dt.datetime.fromisoformat(data["started_at"]).timestamp()
            if started < cutoff or time.time() - started < 180:
                continue
            pulse = WATCH / (hashlib.sha256(row["session"].encode()).hexdigest() + ".pulse")
            # Automatic starts have no submit. They still require their own usage and Stop.
            kind = store.start_type(data)
            reason = store.terminal_observation(db, row, data)
            if kind == "cron" and (row["session"], row["id"]) not in ambiguous and (reason or previous):
                proof = cron_rejection(db, row, reason == "quota_rejected", previous)
                if proof:
                    rejections.add(proof)
                    if not reason:
                        continue
            if reason and (row["session"], row["id"]) not in ambiguous:
                terminal[reason] += 1
                continue
            automatic = (kind in ("heartbeat", "cron", "resume", "app_thread", "app_message", "goal") and not data.get("issues")
                         and (row["session"], row["id"]) not in ambiguous
                         and (data.get("status") == "interrupted"
                              or (data.get("status") == "running" and not data.get("ended_at"))
                              or (data.get("status") == "completed" and data.get("ended_at")))
                         and db.execute(
                             "SELECT 1 FROM receipts WHERE session=? AND turn_id=? LIMIT 1",
                             (row["session"], row["id"])).fetchone() is not None)
            if not automatic:
                missing |= not pulse.is_file() or pulse.stat().st_mtime < started - 45
            if data.get("ended_at"):
                ended = dt.datetime.fromisoformat(data["ended_at"]).timestamp()
                if data.get("status") == "completed" and time.time() - ended > 180:
                    stop = pulse.with_suffix(".stop")
                    missing |= not stop.is_file() or stop.stat().st_mtime < ended - 90
                if (time.time() - ended > 900 and not row["work_id"]
                        and not (automatic and kind in ("heartbeat", "cron", "app_message"))):
                    key = fingerprint(row["session"], row["id"])
                    if (kind in ("manual", "resume") and data.get("status") == "completed"
                            and not data.get("issues") and (row["session"], row["id"]) not in ambiguous
                            and not data.get("work_binding") and not data.get("completion_scope")):
                        receipts = list(map(tuple, db.execute(
                            "SELECT response,usage FROM receipts WHERE session=? AND turn_id=? ORDER BY response",
                            (row["session"], row["id"]))))
                        if receipts:
                            proof = fingerprint(key, data, receipts)
                            candidates.add(proof)
                            if proof in state.get("reviewed", {}).get("assignment", []):
                                continue
                            if (key not in notified or key in active) and batchable_assignment(db, store, row, data):
                                batchable.add(key)
                    unbound.add(key)
        dangling, unmeasured = False, 0
        for task, raw in db.execute("""SELECT id,data FROM outbox WHERE json_extract(data,'$.binding_released')=1
                AND json_extract(data,'$.cleanup_observed_at') >= ?""",
                (dt.datetime.fromtimestamp(cutoff, dt.timezone.utc).isoformat(),)):
            proof = json.loads(raw)
            if (proof.get("task_id") == task and proof.get("binding_path") == str(ROOT / (str(proof.get("session_id")) + ".json"))
                    and store.unmeasured_cleanup(db, None, proof)):
                unmeasured += 1
            else:
                dangling = True
    state.update(terminal, cleanup_unmeasured=unmeasured, cron_rejections=sorted(rejections))
    retain_reviews(state, "assignment", candidates)
    observe(state, "silent", missing)
    if dangling:
        unbound.add("outbox")
    if handoff_failed:
        unbound.add("handoff")
    elif handoff_failed is None:
        if "handoff" in state.get("assignment_notified", []):
            unbound.add("handoff")
        if not unbound:
            # The incident must stay open, but a cleared turn may fail again.
            state["assignment_notified"] = []
            state.pop("assignment_batch", None)
            return
    observe_problems(state, "assignment", unbound, batchable=batchable)


def finish_handoffs(store):
    # A process can die between unlinking a reviewed binding and scheduling
    # its callback. Existing outbox proofs are the sole authority for this step.
    with store.connection() as db:
        # A component scope can reference a different work ID. The store checks
        # every explicit turn and its scope before moving such a handoff.
        rows = list(db.execute("""SELECT o.id,o.data FROM outbox o WHERE
            (EXISTS (SELECT 1 FROM work w WHERE w.id=o.id)
             AND coalesce(json_extract(o.data,'$.attribution_pending'),0)=0)
            OR json_array_length(o.data,'$.measurement_turns')>0"""))
    failed = False
    for task, data in rows:
        try:
            finish_one(store, task, json.loads(data))
        except ERRORS:
            # Preserve the conflicting outbox entry. Other owners and collection
            # must progress even when the original work has its own handoff.
            failed = True
    return failed


def finish_one(store, task, proof):
    session = proof.get("session_id")
    if not session or not re.fullmatch(r"[a-zA-Z0-9._-]+", session):
        return
    filename = ROOT / (session + ".json")
    if proof.get("binding_path") != str(filename) or os.path.lexists(filename):
        return
    if proof.get("record_root") and os.path.lexists(proof["record_root"]):
        return
    if not proof.get("scope_sha256") or not (proof.get("complete") or proof.get("stopped")):
        return
    key = hashlib.sha256(json.dumps([session, proof["scope_sha256"]], separators=(",", ":")).encode()).hexdigest()
    if (ROOT / "ledger-retry" / (key + ".json")).exists():
        return
    # A normal outbox handoff can race the foreground callback. Only the
    # retry owner knows whether a warning actually preceded settlement.
    store.finish_cleanup(task, {**proof, "binding_released": True,
                                "cleanup_observation_basis": proof.get("cleanup_observation_basis", "recovered")})


def record_ledger_error(state, stage, exc):
    # Neither the exception text nor names supplied by an imported observer
    # are safe to persist. Keep one local diagnostic, including after recovery.
    known = (*ERRORS, FileNotFoundError, PermissionError, ModuleNotFoundError,
             sqlite3.Error, sqlite3.DatabaseError, sqlite3.OperationalError,
             sqlite3.IntegrityError, sqlite3.ProgrammingError, sqlite3.InterfaceError,
             sqlite3.InternalError, sqlite3.DataError, sqlite3.NotSupportedError)
    kind = next(cls.__name__ for cls in type(exc).__mro__ if cls in known)
    now = time.time()
    detail = {"at": now, "stage": stage, "type": kind}
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(exc, sqlite3.Error) and type(code) is int:
        detail["sqlite_errorcode"] = code
    if isinstance(exc, OSError) and type(exc.errno) is int:
        detail["errno"] = exc.errno
    state["last_ledger_error"] = detail
    return detail


def ledger_error(state, stage, exc):
    detail = record_ledger_error(state, stage, exc)
    code = detail.get("sqlite_errorcode")
    # A momentary writer conflict is not evidence of a detached volume.
    if (isinstance(exc, sqlite3.OperationalError) and code is not None
            and (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
        now = detail["at"]
        if now - state.setdefault("ledger_busy_since", now) < 30:
            return
    else:
        state.pop("ledger_busy_since", None)
    observe(state, "ledger", True)


def inspect_compatibility(module, snapshot, state):
    for attempt in range(2):
        if attempt:
            # Leave journal recovery to the writer. Never repeat collection or handoff.
            time.sleep(0.05)
            snapshot = module.WorkStore(snapshot.root, read_only=True)
        # The probe can reuse and update the previous observation in place.
        probe = {"compatibility": state.get("compatibility", {}).copy()}
        try:
            import codex_compatibility
            problems = codex_compatibility.check(module, snapshot, probe, OWNER.parent, HOOKS)
        except sqlite3.OperationalError as exc:
            if attempt or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            record_ledger_error(state, "compatibility", exc)
            continue
        except ERRORS:
            # Losing one sample does not resolve previously observed failures.
            problems = sorted(set(state.get("compatibility_notified", ())) | {"probe_error"})
            state.setdefault("compatibility", {})["problems"] = problems
            return problems
        state["compatibility"] = probe["compatibility"]
        return problems


def inspect_ledger(state):
    try:
        module, snapshot = observer()
    except (*ERRORS, sqlite3.Error) as exc:
        return ledger_error(state, "observer", exc)
    try:
        hooks = verify_hooks(module, snapshot)
    except sqlite3.Error as exc:
        return ledger_error(state, "hooks", exc)
    except ERRORS:
        hooks = "blocked"
    observe(state, "hooks", hooks == "blocked", repaired=hooks == "repaired")
    if hooks == "blocked":
        return
    try:
        store = module.WorkStore(module.DEFAULT_ROOT)
        with store.connection(write=True):
            pass
    except (*ERRORS, sqlite3.Error) as exc:
        return ledger_error(state, "write", exc)
    # A busy completion lock leaves the handoff check unknown until the next tick.
    handoff_failed = None
    try:
        with (ROOT / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                handoff_failed = finish_handoffs(store)
    except sqlite3.Error as exc:
        return ledger_error(state, "handoff", exc)
    except ERRORS:
        handoff_failed = True
    try:
        failed = inspect_sources(module, store, state)
        observe_problems(state, "source", state["problems"] if failed else [])
    except sqlite3.Error as exc:
        return ledger_error(state, "sources", exc)
    except ERRORS:
        observe_problems(state, "source", [*state.get("source_notified", []), "inspection"])
    try:
        inspect_execution(store, state, handoff_failed=handoff_failed)
    except sqlite3.Error as exc:
        return ledger_error(state, "execution", exc)
    try:
        problems = inspect_compatibility(module, snapshot, state)
    except (*ERRORS, sqlite3.Error) as exc:
        return ledger_error(state, "compatibility", exc)
    observe_problems(state, "compatibility", problems)
    state.pop("ledger_busy_since", None)
    observe(state, "ledger", False)

def check_recovery(state):
    try:
        timer = check_timer()
    except ERRORS:
        timer = "blocked"
    try:
        status = properties(SERVICE)
    except ERRORS:
        status = None
    if timer == "repair":
        try:
            timer = repair_timer() if status is not None else "blocked"
        except ERRORS:
            timer = "blocked"
    observe(state, "timer", timer == "blocked", repaired=timer == "repaired")
    # Request age is independent of systemd health. A blocked unit must not
    # restart the clock, authorize a start, or clear a prior service incident.
    try:
        jobs = list((ROOT / "ledger-retry").glob("*.json"))
        now = time.time()
        if jobs:
            # Carry over the old single timestamp only when migrating the previous state.
            since = state.get("waiting_since")
            waiting = {job.stem: (since.get(job.stem, now) if since is not None else state.get("waiting", now))
                       for job in jobs}
            state["waiting_since"] = waiting
            state["waiting"] = min(waiting.values())
        else:
            state.pop("waiting", None)
            state.pop("waiting_since", None)
        overdue = [key for key, at in state.get("waiting_since", {}).items() if now - at > 900]
        observe_problems(state, "backlog", overdue)
        if timer == "blocked":
            if status is None or status.get("Result") != "success":
                observe(state, "service", True)
            return
        if status is None:
            observe(state, "service", True)
            return
        failed = status.get("Result") != "success"
        # A successful recent pass may deliberately retain an unresolved
        # source. Its age is not evidence that the recovery service stalled.
        last_exit = int(status.get("ExecMainExitTimestamp", "@0").removeprefix("@") or 0)
        stalled = jobs and now - state["waiting"] > 120 and not 0 <= now - last_exit < 120
        if jobs and (failed or stalled) and status["ActiveState"] not in {"active", "activating"}:
            ctl("start", "--no-block", SERVICE)
    except ERRORS:
        failed = True
    observe(state, "service", failed)


def run():
    private(ROOT)
    private(WATCH)
    with (WATCH / "checking.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        settings = WATCH / "health.json"
        try:
            state = json.loads(settings.read_bytes()) if settings.exists() else {"since": time.time()}
        except ValueError:
            queue(WATCH, "watch")
            state = {"since": time.time()}
        try:
            check_recovery(state)
            # Hold the same generation for the observer, source repair and the
            # compatibility fingerprint. Hook processes share this read lock.
            try:
                if (OPS / ".state").is_dir():
                    sys.path.insert(0, str(OPS))
                    import ledger_runtime
                    with ledger_runtime.locked(OPS):
                        inspect_ledger(state)
                else:
                    inspect_ledger(state)
            except (*ERRORS, sqlite3.Error) as exc:
                ledger_error(state, "observer", exc)
            check_watch(state)
        except Exception:
            # A broken observer must not disable the independent transport.
            observe(state, "watch", True)
        try:
            endpoint()
        except ERRORS:
            queue(WATCH, "slack")
        write(settings, json.dumps(state, sort_keys=True).encode())
        deliver(WATCH)


if __name__ == "__main__":
    os.umask(0o077)
    run()
