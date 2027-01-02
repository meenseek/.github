"""Read-only task completion observations; Python 3.11+, no model or daemon.

The host freezes the scope SHA and original request identity. Hashes establish
identity, not permission, scope adequacy, reviewer independence or quality.
Those judgments belong to the existing owner and independent review boundary.
No command from an input document is executed. Unsupported observations fail.
"""

import argparse
import base64
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from types import SimpleNamespace
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import ssl
import subprocess
import sys
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler, HTTPSHandler


CATEGORIES = ("source", "usage", "deployment", "quality", "artifacts",
              "git_resources", "temporary_resources", "recovery")
MAX_BYTES = 1024 * 1024
TIMEOUT = 5
CLEANUP_KINDS = {"absent", "ref_absent", "remote_ref_absent", "worktree_absent", "process_absent"}
KINDS = {"git_source", "installed_file", "file", "absent", "ref_absent", "remote_ref_absent",
         "worktree_absent", "process_absent", "http_json", "evidence", "improvement"}
STATE_FIELDS = ("task_id", "session_id", "intent", "scope", "review", "final_review", "result_path", "resources", "outcome")
RECOVERY_BINDINGS = ("owner_recovery", "source_preservation", "filesystem_recovery",
                     "github_observer_recovery", "observer_runtime_recovery")
STATE_OPTIONAL = (*RECOVERY_BINDINGS, "status_basis", "cleanup",
                  "control_records", "record_manifest", "origin", "handoff", "execution_owner", "scope_history",
                  "reservation_resolutions", "armed_record")
GITHUB_OBSERVER_ENV = "CODEX_COMPLETION_GH"
DIRECT_RECORD_PARENT = Path(__file__).resolve().parents[2] / ".completion-records"
_CONTROL = ContextVar("completion_control", default=None)


class CompletionError(ValueError):
    pass


def load_observer(spec, module):
    runtime = getattr(sys.modules.get("ledger_runtime"), "ACTIVE", None)
    if runtime:
        runtime.execute(Path(spec.origin), vars(module))
    else:
        spec.loader.exec_module(module)


def improvement_observer():
    spec = importlib.util.spec_from_file_location("completion_improvement", Path(__file__).with_name("check_improvement.py"))
    module = importlib.util.module_from_spec(spec)
    load_observer(spec, module)
    module.c = SimpleNamespace(**globals())
    return module


def standalone_runtime(operations):
    """A reviewed standalone installation has no observer or marker dependency."""
    if not (operations / ".state/ledger-runtime.json").is_file():
        return None
    loader = getattr(sys.modules.get("ledger_runtime"), "ACTIVE", None)
    if loader is not None and loader.root == operations:
        runtime = sys.modules["ledger_runtime"]
    else:
        spec = importlib.util.spec_from_file_location("completion_runtime", operations / "ledger_runtime.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
    return runtime if getattr(runtime, "standalone", lambda root: False)(operations) else None


def has_observation_binding(operations):
    """Avoid loading a sibling checkout unless the user has enabled observation."""
    state = operations / ".state"
    if (state / "ledger-runtime.json").is_file():
        return True
    try:
        (state / "observation-location").lstat()
    except FileNotFoundError:
        if os.path.lexists(state / "local-observation"):
            raise ValueError("Missing selection for transferred observation store")
        return (state / "llm-work/enabled.json").is_file()
    # The owner validates the selection, including an unavailable local store.
    return True


def verify_product_scope(scope):
    # Only explicit Factory declarations select this check. Do not infer the
    # producer from a session, a previous outcome or a directory search.
    relevant = {"factory_review", "factory_retrospective", "episode_id"}
    if not any(item["path"][0] in relevant for check in scope["checks"] if check["kind"] == "evidence"
               for item in check["target"].get("assertions", []) if item["path"]):
        return
    operations = Path(__file__).resolve().parents[2] / "operations"
    if standalone_runtime(operations) is None:
        return
    spec = importlib.util.spec_from_file_location("factory_checks", operations / "ledger_observer.py")
    module = importlib.util.module_from_spec(spec)
    module._FACTORY_ONLY = True
    previous = sys.path[:]
    try:
        sys.path.insert(0, str(operations))
        spec.loader.exec_module(module)
        module.verify_factory_scope(scope)
    finally:
        sys.path[:] = previous


def observe_installation_update(checks, expectations, repositories, preserved):
    """Recheck observation installation when this task changed its completion scripts."""
    completion = Path(__file__).resolve().parents[1]
    operations = completion.parent / "operations"
    sources = {"scripts/check_completion.py", "scripts/completion_hook.py", "scripts/completion_adapter.py",
               "scripts/check_improvement.py", "scripts/ledger_watchdog.py"}
    affected = {}
    for key, check in checks.items():
        if check["kind"] != "git_source":
            continue
        target = check["target"]
        scoped_paths = {str(Path(filename)): filename for filename in target["files"]}
        files = sources.intersection(scoped_paths)
        if not files:
            continue
        repo = target["repository"]
        baseline = repositories.get(repo, {})
        checkout = path(repo).resolve()
        common = baseline.get("identity", {}).get("common_dir")
        if checkout != completion and common != repo_identity(str(completion))["common_dir"]:
            continue
        before = baseline.get("refs", {}).get("refs/heads/" + target["main"])
        expected = expectations[key]
        after = expected["local_revision"]
        if before == after:
            continue
        if not isinstance(before, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", before):
            raise CompletionError("LLM work installation check needs the captured source baseline")
        raw = git(repo, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                  "--no-renames", "--name-only", "-z", before, after, "--", *sorted(files))
        if raw and not affected and not has_observation_binding(operations):
            return None
        for name in filter(None, raw.split(b"\0")):
            filename = os.fsdecode(name)
            source = str(completion / filename)
            scoped_name = scoped_paths[filename]
            wanted = expected["files"][scoped_name]
            proof = preserved.get(key, {}).get(scoped_name)
            if proof:
                published = git(repo, "show", "--no-ext-diff", "--no-textconv", after + ":" + filename)
                wanted = sha(preserved_source_bytes(published, proof["working"]))
            if wanted is None or working_source_sha(source) != wanted:
                raise CompletionError("Integrate the reviewed completion sources into the observation checkout before refreshing the installation")
            affected[source] = wanted
    if not affected:
        return None

    runtime = standalone_runtime(operations)
    if runtime is not None:
        runtime.verify_standalone(operations)
        verify_active_sources(affected)
        return {"affected_sources": sorted(affected), "installation_current": True}
    spec = importlib.util.spec_from_file_location("completion_observation_owner", operations / "llm_work.py")
    module = importlib.util.module_from_spec(spec)
    saved_path = sys.path[:]
    try:
        sys.path.insert(0, str(operations))
        load_observer(spec, module)
        # The installer imports its sibling helpers during verification.
        store = module.WorkStore(module.DEFAULT_ROOT, read_only=True)
        module.verify_execution_installation(store)
    finally:
        sys.path[:] = saved_path
    verify_active_sources(affected)
    for source, expected in affected.items():
        if working_source_sha(source) != expected:
            raise CompletionError("Completion sources changed while checking the observation installation")
    return {"affected_sources": sorted(affected), "installation_current": True}


def verify_active_sources(affected):
    runtime = getattr(sys.modules.get("ledger_runtime"), "ACTIVE", None)
    if runtime:
        for source, expected in affected.items():
            text = runtime.files.get(Path(source))
            if text is None or sha(text.encode()) != expected:
                raise CompletionError("Install the reviewed completion sources before cleanup")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise CompletionError("unexpected or missing fields")


def validate_assertions(assertions):
    if not isinstance(assertions, list) or not assertions:
        raise CompletionError("expected nonempty frozen assertions")
    seen = set()
    for assertion in assertions:
        fields(assertion, ("path", "equals"))
        steps = assertion["path"]
        if not isinstance(steps, list) or not steps:
            raise CompletionError("expected nonempty assertion path")
        key = tuple(text(part) for part in steps)
        if key in seen:
            raise CompletionError("duplicate assertion path")
        seen.add(key)
        canonical(assertion["equals"])


def matches(result, assertions):
    validate_assertions(assertions)
    for assertion in assertions:
        current = result
        for key in assertion["path"]:
            if not isinstance(current, dict) or key not in current:
                return False
            current = current[key]
        if canonical(current) != canonical(assertion["equals"]):
            return False
    return True


def text(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise CompletionError("expected nonempty text without NUL")
    return value


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise CompletionError("expected SHA-256")
    return value


def validate_ref_observer(kind, value):
    ref = text(value)
    if kind == "ref_absent" and ref == "refs/stash":
        return ref
    if not ref.startswith("refs/heads/"):
        raise CompletionError("only exact branch refs and local refs/stash are supported")
    if kind == "remote_ref_absent":
        name = ref.removeprefix("refs/heads/")
        if (not re.fullmatch(r"[^\W_][\w./-]*", name) or ".." in name or name.endswith(".")
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))):
            raise CompletionError("invalid exact branch ref")
    return ref


def path(value):
    value = Path(text(value))
    if not value.is_absolute() or ".." in value.parts or str(value).startswith("//"):
        raise CompletionError("paths must be absolute and normalized")
    return value


def raw_file(value, links=False):
    value = path(str(value))
    if not links:
        for part in (value, *value.parents):
            if part.is_symlink():
                raise CompletionError("symlink input refused")
    flags = os.O_RDONLY | os.O_NONBLOCK | (0 if links else os.O_NOFOLLOW)
    fd = os.open(value, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (not links and info.st_nlink != 1):
            raise CompletionError("input must be a regular file with one link")
        raw = stream.read()
    return raw


def artifact_sha(value):
    """Hash a regular artifact in chunks, without a metadata-size ceiling."""
    value = path(str(value))
    for part in (value, *value.parents):
        if part.is_symlink():
            raise CompletionError("symlink input refused")
    fd = os.open(value, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CompletionError("artifact must be a regular file with one link")
        return source_stream_sha(stream)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CompletionError("duplicate JSON key")
        result[key] = value
    return result


def decode(raw):
    try:
        return json.loads(raw, object_pairs_hook=unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(CompletionError("non-finite JSON")))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CompletionError("invalid UTF-8 JSON") from exc


def reference(ref):
    fields(ref, ("path", "sha256"))
    if sha(raw_file(ref["path"])) != digest(ref["sha256"]):
        raise CompletionError("source bytes changed: " + ref["path"])
    return ref


def read_reference(ref):
    """Parse exactly the one raw buffer whose digest was verified."""
    fields(ref, ("path", "sha256"))
    raw = raw_file(ref["path"])
    if sha(raw) != digest(ref["sha256"]):
        raise CompletionError("source bytes changed: " + ref["path"])
    return decode(raw)


@contextmanager
def stored_controls(state, location=None):
    """Only historical control readers use this task-local snapshot context."""
    rows = state.get("control_records", [])
    if not isinstance(rows, list):
        raise CompletionError("expected control records list")
    seen = set()
    for row in rows:
        fields(row, ("path", "sha256", "data"))
        key = (str(path(row["path"])), digest(row["sha256"]))
        if key in seen or not isinstance(row["data"], str):
            raise CompletionError("duplicate or malformed control record")
        seen.add(key)
        try:
            raw = base64.b64decode(row["data"], validate=True)
        except (ValueError, TypeError) as exc:
            raise CompletionError("invalid control record bytes") from exc
        if sha(raw) != row["sha256"]:
            raise CompletionError("control record digest differs")
    token = _CONTROL.set((state, str(location) if location else None))
    try:
        yield state
    finally:
        _CONTROL.reset(token)


def control_bytes(filename, expected=None):
    filename = str(path(str(filename)))
    current = _CONTROL.get()
    if current:
        for row in reversed(current[0].get("control_records", [])):
            if row["path"] == filename and (expected is None or row["sha256"] == expected):
                raw = base64.b64decode(row["data"], validate=True)
                if sha(raw) != row["sha256"]:
                    raise CompletionError("control record digest differs")
                return raw
    return raw_file(filename)


def control_reference(ref):
    fields(ref, ("path", "sha256"))
    if sha(control_bytes(ref["path"], digest(ref["sha256"]))) != ref["sha256"]:
        raise CompletionError("source bytes changed: " + ref["path"])
    return ref


def is_task_record(ref, record_root):
    if record_root is None:
        return False
    root = path(record_root["path"])
    location = path(ref["path"])
    return location != root and location.is_relative_to(root)


def read_control(ref):
    fields(ref, ("path", "sha256"))
    raw = control_bytes(ref["path"], digest(ref["sha256"]))
    if sha(raw) != ref["sha256"]:
        raise CompletionError("source bytes changed: " + ref["path"])
    return decode(raw)


def remember_control(state, ref, raw=None):
    """Called only for the explicitly selected control roles, never source files."""
    fields(ref, ("path", "sha256"))
    rows = state.setdefault("control_records", [])
    if any((r["path"], r["sha256"]) == (ref["path"], ref["sha256"]) for r in rows):
        return
    for resource in state["resources"]:
        protect_completion_records(resource, [ref["path"]])
    raw = raw_file(ref["path"]) if raw is None else raw
    if sha(raw) != digest(ref["sha256"]):
        raise CompletionError("control bytes changed before publication")
    rows.append({**ref, "data": base64.b64encode(raw).decode("ascii")})


def capture_controls(state, *, final=False, result_raw=None, location=None, observing=False):
    """Save the exact accepted inputs in the same CAS as their references."""
    if not state.get("scope"):
        return
    with stored_controls(state, location):
        def keep(ref):
            if ref:
                remember_control(state, ref, control_bytes(ref["path"], ref["sha256"]))
        scope = read_control(state["scope"])
        scope = filesystem_scope(state["scope"], scope, state)
        def guard():
            if final or observing:
                protect_bound_records(scope, state, location, state["resources"], observing=observing)
            else:
                protect_control_records(scope, state, location, state["resources"])
        guard()
        keep(state["scope"]); keep(state["review"])
        for step in state.get("scope_history", []):
            for name in ("scope", "review", "authorization", "delta_review", "result", "final_review"):
                keep(step.get(name))
        keep(scope["request"])
        for owner in scope["owners"]:
            keep(owner.get("original", {}).get("snapshot"))
        for resource in state["resources"]:
            keep(resource["basis"])
        for resolution in state.get("reservation_resolutions", []):
            keep(resolution["evidence"]); keep(resolution["review"])
            keep(read_control(resolution["evidence"])["source"])
        keep(state.get("status_basis"))
        keep(state.get("handoff", {}).get("basis"))
        for name in RECOVERY_BINDINGS:
            binding = state.get(name)
            seen = set()
            while binding:
                fields(binding, ("evidence", "review"))
                evidence = read_control(binding["evidence"])
                identity = digest(binding["evidence"]["sha256"])
                if identity in seen:
                    raise CompletionError("cyclic recovery history")
                seen.add(identity)
                keep(binding["evidence"]); keep(binding["review"])
                keep(evidence.get("authorization"))
                for owner in evidence.get("owners", []):
                    for ref in owner.get("snapshots", {}).values():
                        keep(ref)
                for item in evidence.get("files", []):
                    for ref in item.get("basis", []):
                        keep(ref)
                binding = evidence.get("previous")
        for check in scope["checks"]:
            if check["kind"] == "improvement":
                keep(check["target"]["plan"])
                plan = read_control(check["target"]["plan"])
                if is_task_record(plan["basis"], scope.get("record_root")):
                    keep(plan["basis"])
                for case in plan["cases"]:
                    keep(case["input"]); keep(case["baseline"])
        if state.get("final_review"):
            keep(state["final_review"])
            filename = state["result_path"]
            raw = result_raw if result_raw is not None else raw_file(filename) if final else control_bytes(filename)
            remember_control(state, {"path": filename, "sha256": sha(raw)}, raw)
            result = decode(raw)
            fields(result, ("scope_sha256", "checks", "exceptions"), ("owner_updates", "exception_groups"))
            if not isinstance(result["checks"], dict) or not isinstance(result["exceptions"], dict):
                raise CompletionError("result checks and exceptions must be objects")
            exception_view(result)
            for classification in [*result["exceptions"].values(),
                                   *(g["classification"] for g in result.get("exception_groups", []))]:
                for ref in classification["basis"]:
                    keep(ref)
            reviewed = read_control(state["final_review"])
            stopped = isinstance(reviewed, dict) and reviewed.get("disposition") == "stopped"
            for check in scope["checks"]:
                expected = result["checks"][check["id"]]
                retained = expected.get("retained_branch")
                if retained:
                    keep(retained["basis"])
                # A reviewed stopped close never claims goal evidence, so it may leave unproduced evidence empty.
                if check["kind"] in {"evidence", "improvement"} and not (stopped and expected == {}):
                    ref = {"path": check["target"]["path"], "sha256": expected["sha256"]}
                    keep(ref)
                    if check["kind"] == "improvement":
                        for case in read_control(ref)["cases"]:
                            keep(case["after"])
            if (final and "record_root" in scope and
                    ("record_manifest" not in state or os.path.lexists(scope["record_root"]["path"]))):
                state["record_manifest"] = record_inventory(scope["record_root"])
        guard()


def state_location(scope):
    current = _CONTROL.get()
    return current[1] if current and current[1] else scope["state_path"]


def validate_state_identity(scope, state, location):
    original = state.get("origin", {"session_id": state["session_id"], "state_path": str(location)})
    fields(original, ("session_id", "state_path"))
    if (original["session_id"], original["state_path"]) != (scope["session_id"], scope["state_path"]):
        raise CompletionError("original task identity changed")
    if (scope["task_id"] != state["task_id"]
            or ("origin" in state and path(str(location)) != path(original["state_path"]).parent / (state["session_id"] + ".json"))
            or path(str(location)).parent != path(original["state_path"]).parent):
        raise CompletionError("current session identity changed")


@contextmanager
def bound_state(location):
    raw = raw_file(location)
    state = decode(raw)
    fields(state, STATE_FIELDS, STATE_OPTIONAL)
    with stored_controls(state, location):
        if state["intent"] != "closure":
            raise CompletionError("invalid closure intent")
        if state["scope"] is not None:
            validate_state_identity(read_control(state["scope"]), state, location)
        yield state


def contextual_map(pool, function, values):
    return pool.map(lambda pair: pair[0].run(function, pair[1]),
                    [(copy_context(), value) for value in values])


def refs(values):
    if not isinstance(values, list) or not values:
        raise CompletionError("expected nonempty source references")
    for ref in values:
        reference(ref)
    return values


def control_refs(values):
    if not isinstance(values, list) or not values:
        raise CompletionError("expected nonempty control references")
    for ref in values:
        control_reference(ref)
    return values


def observer_env():
    # Git config/SSH/proxy injection and the caller's PATH are not inherited.
    return {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": os.environ.get("HOME", ""),
            "LANG": "C", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1",
            "GH_PAGER": "cat"}


def github_observer():
    configured = os.environ.get(GITHUB_OBSERVER_ENV)
    if configured is None:
        return shutil.which("gh", path=observer_env()["PATH"])
    candidate = path(configured).resolve(strict=True)
    if candidate.name != "gh" or not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise CompletionError(f"{GITHUB_OBSERVER_ENV} must resolve to an executable gh file")
    return str(candidate)


def github_observation_required(checks):
    return any(check["target"].get("remote_binding", {}).get("kind") == "github" for check in checks)


def run(argv, cwd=None, timeout=TIMEOUT):
    # Spool process output separately from pipes; parse the complete observation.
    import tempfile
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        try:
            done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=error,
                                  timeout=timeout, env=observer_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CompletionError("observation unavailable or timed out") from exc
        output.seek(0)
        raw = output.read()
        if done.returncode:
            raise CompletionError("observation failed")
        return raw


def git(repo, *args):
    return run([shutil.which("git", path=observer_env()["PATH"]), "--no-pager",
                "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                "-C", str(path(repo)), *args])


def source_stream_sha(stream):
    """Hash source bytes in chunks; source files have no metadata size cap."""
    hasher = hashlib.sha256()
    while chunk := stream.read(64 * 1024):
        hasher.update(chunk)
    return hasher.hexdigest()


def git_source_sha(repo, revision, filename):
    import tempfile
    argv = [shutil.which("git", path=observer_env()["PATH"]), "--no-pager",
            "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            "-C", str(path(repo)), "show", "--no-ext-diff", "--no-textconv",
            revision + ":" + filename]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=output,
                                  stderr=error, timeout=TIMEOUT, env=observer_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CompletionError("source observation unavailable or timed out") from exc
        if done.returncode:
            raise CompletionError("source observation failed")
        output.seek(0)
        return source_stream_sha(output)


def working_source_sha(value):
    # Preserve git_source's existing links=True working-tree semantics.
    fd = os.open(path(str(value)), os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise CompletionError("working source must be a regular file")
        return source_stream_sha(stream)


def git_source_present(repo, revision, filename):
    # A successful lookup in a valid revision distinguishes deletion from Git errors.
    return bool(git(repo, "--literal-pathspecs", "ls-tree", "-z", revision, "--", filename))


def repo_identity(repo):
    root = path(repo)
    if root.resolve() != root:
        raise CompletionError("repository path must be canonical")
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).resolve()
    info = common.stat()
    return {"common_dir": str(common), "device": info.st_dev, "inode": info.st_ino}


def remote_identity(repo, remote):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text(remote)):
        raise CompletionError("invalid named remote")
    location = git(repo, "remote", "get-url", remote).decode().strip()
    # No Git network transport is executed: no helpers, SSH/credential commands,
    # ext transport or insteadOf rewrites can become an observer command.
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", location)
    if match:
        return {"url": location, "kind": "github", "repository": match[1] + "/" + match[2], "local": repo_identity(repo)}
    candidate = Path(location)
    if candidate.is_absolute() and candidate.resolve() == candidate:
        return {"url": location, "kind": "local", "local": repo_identity(repo), "destination": repo_identity(location)}
    raise CompletionError("unsupported remote: only canonical local Git or GitHub HTTPS/SSH identity is observed")


def github_ref_read(executable, endpoint):
    return decode(run([executable, "api", "--hostname", "github.com", "--method", "GET", endpoint]))


def github_read_batch():
    """Reuse one exact GitHub request, including its failure, within a single phase."""
    pending = {}
    lock = Lock()

    def read(executable, endpoint):
        key = (executable, endpoint)
        with lock:
            result = pending.get(key)
            first = result is None
            if first:
                result = pending[key] = Future()
        if first:
            try:
                result.set_result(github_ref_read(executable, endpoint))
            except BaseException as error:
                result.set_exception(error)
        return result.result()

    return read


def remote_ref(repo, remote, ref, binding, *, github_reader=github_ref_read):
    if remote_identity(repo, remote) != binding:
        raise CompletionError("approved repository or remote identity changed")
    validate_ref_observer("remote_ref_absent", ref)
    if binding["kind"] == "local":
        values = git(binding["url"], "for-each-ref", "--format=%(refname) %(objectname)", ref).decode().splitlines()
        return next((line.split()[1] for line in values if line.split()[0] == ref), None)
    # gh api is a fixed authenticated read, not an input-selected command or URL.
    executable = github_observer()
    if not executable:
        raise CompletionError("GitHub observer unavailable")
    endpoint = "repos/" + binding["repository"] + "/git/matching-refs/heads/" + quote(ref.removeprefix("refs/heads/"))
    values = github_reader(executable, endpoint)
    if not isinstance(values, list):
        raise CompletionError("GitHub ref observation malformed")
    return next((item["object"]["sha"] for item in values if item.get("ref") == ref), None)


def environment(workspace, *, github=True):
    binaries = {name: shutil.which(name, path=observer_env()["PATH"]) for name in ("git", "ps")}
    binaries["gh"] = github_observer() if github else shutil.which("gh", path=observer_env()["PATH"])
    ca = ssl.get_default_verify_paths().openssl_cafile
    return {"https_ca": {"path": ca, "sha256": working_source_sha(ca)} if ca and Path(ca).is_file() else None,
            "workspace": str(path(workspace)), "python": str(Path(sys.executable).resolve()),
            "python_version": sys.version, "binaries": binaries,
            "binary_sha256": {k: working_source_sha(v) if v else None for k,v in binaries.items()},
            "settings_sha256": sha(canonical(observer_env()))}


def scope_environment(scope, resources=()):
    frozen = scope["environment"]
    if github_observation_required([*scope["checks"], *resources]):
        if not frozen["binaries"]["gh"]:
            raise CompletionError("GitHub observer unavailable")
    elif frozen["binaries"]["gh"] == shutil.which("gh", path=observer_env()["PATH"]):
        return environment(frozen["workspace"], github=False)
    return environment(frozen["workspace"])


def github_observer_environment(frozen):
    """Allow a reviewed gh-only change to an existing observer environment."""
    if GITHUB_OBSERVER_ENV not in os.environ:
        raise CompletionError(f"set {GITHUB_OBSERVER_ENV} to the reviewed gh executable")
    current = environment(frozen["workspace"])
    expected = {**frozen,
                "binaries": {**frozen["binaries"], "gh": current["binaries"]["gh"]},
                "binary_sha256": {**frozen["binary_sha256"], "gh": current["binary_sha256"]["gh"]}}
    if current != expected or current == frozen:
        raise CompletionError("only an actual gh executable change can be recovered here")
    return current


def observer_runtime_scope(scope_ref, scope, state):
    binding = state["observer_runtime_recovery"]
    fields(binding, ("evidence", "review"))
    evidence = read_control(binding["evidence"])
    fields(evidence, ("scope_sha256", "task_id", "request_digest", "previous_state_sha256",
                      "authorization", "changes"))
    if (state.get("scope") != scope_ref or
            (evidence["scope_sha256"], evidence["task_id"], evidence["request_digest"]) !=
            (scope_ref["sha256"], scope["task_id"], scope["request_digest"]) or
            not github_observation_required([*scope["checks"], *state["resources"]])):
        raise CompletionError("observer runtime recovery belongs to another scope or goal")
    digest(evidence["previous_state_sha256"])
    control_reference(evidence["authorization"])
    if read_control(binding["review"]) != {"scope_sha256": scope_ref["sha256"],
                                          "observer_runtime_recovery_sha256": binding["evidence"]["sha256"],
                                          "status": "No Findings"}:
        raise CompletionError("observer runtime recovery needs exact independent review")

    frozen = scope["environment"]
    changes = evidence["changes"]
    fields(changes, (), ("git", "https_ca"))
    if not changes:
        raise CompletionError("observer runtime recovery requires a Git or trust certificate digest change")
    original_git = {"path": frozen["binaries"]["git"], "sha256": frozen["binary_sha256"]["git"]}
    projected = {**frozen, "binary_sha256": dict(frozen["binary_sha256"])}
    for name, change in changes.items():
        fields(change, ("path", "previous_sha256", "sha256"))
        previous_sha, new_sha = digest(change["previous_sha256"]), digest(change["sha256"])
        original = original_git if name == "git" else frozen["https_ca"]
        if (original != {"path": change["path"], "sha256": previous_sha}
                or previous_sha == new_sha):
            raise CompletionError("observer runtime recovery requires new bytes at the exact frozen path")
        if name == "git":
            projected["binary_sha256"]["git"] = new_sha
        else:
            projected["https_ca"] = {"path": original["path"], "sha256": new_sha}
    return {**scope, "environment": projected}


def github_observer_scope(scope_ref, scope, state):
    if "observer_runtime_recovery" in state:
        scope = observer_runtime_scope(scope_ref, scope, state)
        if ("github_observer_recovery" not in state
                and scope["environment"] != scope_environment(scope, state["resources"])):
            raise CompletionError("observer runtime differs from the exact reviewed environment")
    if "github_observer_recovery" not in state:
        return scope
    binding = state["github_observer_recovery"]
    fields(binding, ("evidence", "review"))
    evidence = read_control(binding["evidence"])
    fields(evidence, ("scope_sha256", "task_id", "request_digest", "previous_state_sha256", "authorization", "observer"))
    if (state.get("scope") != scope_ref or
            (evidence["scope_sha256"], evidence["task_id"], evidence["request_digest"]) !=
            (scope_ref["sha256"], scope["task_id"], scope["request_digest"]) or
            not github_observation_required([*scope["checks"], *state["resources"]])):
        raise CompletionError("GitHub observer recovery belongs to another scope or goal")
    digest(evidence["previous_state_sha256"])
    control_reference(evidence["authorization"])
    current = github_observer_environment(scope["environment"])
    if evidence["observer"] != {"path": current["binaries"]["gh"], "sha256": current["binary_sha256"]["gh"]}:
        raise CompletionError("GitHub observer no longer matches the reviewed executable")
    if read_control(binding["review"]) != {"scope_sha256": scope_ref["sha256"],
                                          "github_observer_recovery_sha256": binding["evidence"]["sha256"],
                                          "status": "No Findings"}:
        raise CompletionError("GitHub observer recovery needs exact independent review")
    return {**scope, "environment": current}


def inventory(repo):
    dirty_files = set(git(repo, "ls-files", "-z", "--modified", "--others", "--exclude-standard").decode().split("\0"))
    dirty_files.update(git(repo, "diff", "--cached", "--name-only", "-z", "--no-ext-diff", "--no-textconv").decode().split("\0"))
    dirty_files = sorted(dirty_files - {""})
    index = {}
    for start in range(0, len(dirty_files), 32):
        records = git(repo, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", *dirty_files[start:start + 32])
        for record in records.decode().split("\0"):
            if record:
                metadata, filename = record.split("\t", 1)
                index.setdefault(filename, []).append(metadata)
    dirty_bytes = {}
    for filename in dirty_files:
        entry = path(repo) / filename
        dirty_bytes[filename] = {"worktree": file_identity(entry) if os.path.lexists(entry) else None,
                                 "index": index.get(filename, [])}
    references, symbolic = {}, {}
    for line in git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                    "refs/heads", "refs/remotes").decode().splitlines():
        name, _, value = line.partition(" ")
        oid, _, target = value.partition(" ")
        references[name] = oid
        if target:
            symbolic[name] = target
    return {
        "identity": repo_identity(repo),
        "refs": references,
        "symbolic_refs": symbolic,
        "worktrees": git(repo, "worktree", "list", "--porcelain").decode().split("\n\n"),
        "dirty": git(repo, "status", "--ignore-submodules=all", "--porcelain=v1", "-z", "--untracked-files=all").decode().split("\0"),
        "dirty_bytes": dirty_bytes,
        "stash": git(repo, "stash", "list", "--format=%H").decode().splitlines(),
    }


def canonical_main_refs(repo, before, after, checks):
    """Only proven, pre-existing canonical aliases accompany main publication."""
    mains = set()
    for check in checks:
        target = check["target"]
        if check["kind"] != "git_source" or target["repository"] != repo:
            continue
        local = "refs/heads/" + target["main"]
        remote = "refs/remotes/" + target["remote"] + "/" + target["main"]
        mains.update((local, remote))
        alias = "refs/remotes/" + target["remote"] + "/HEAD"
        if (before.get("symbolic_refs", {}).get(alias) == remote
                and after.get("symbolic_refs", {}).get(alias) == remote
                and before["refs"].get(remote) is not None
                and after["refs"].get(remote) is not None
                and before["refs"].get(alias) == before["refs"][remote]
                and after["refs"].get(alias) == after["refs"][remote]):
            mains.add(alias)
    return mains


def file_identity(entry):
    if entry.is_symlink():
        return {"symlink": os.readlink(entry)}
    return {"sha256": artifact_sha(entry)}


def tree(root):
    root = path(root)
    if not os.path.lexists(root):
        return {}
    if root.resolve() != root or root.is_symlink() or not root.is_dir():
        raise CompletionError("artifact root must be a real directory")
    files = {str(root): {"directory": True}}
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in (*dirs, *names):
            entry = Path(directory) / name
            if entry.is_symlink() or entry.is_file():
                files[str(entry)] = file_identity(entry)
            elif entry.is_dir():
                files[str(entry)] = {"directory": True}
            else:
                raise CompletionError("unsupported filesystem resource type")
    return dict(sorted(files.items()))


def owner_refs(values, recovery=None):
    """Read live contracts or the preserved original of a planned edit."""
    if not isinstance(values, list) or not values:
        raise CompletionError("expected nonempty owner references")
    for ref in values:
        fields(ref, ("path", "sha256"), ("original",))
        if "original" not in ref:
            current = recovery.get(ref["path"]) if recovery else None
            reference({"path": ref["path"], "sha256": current} if current else ref)
            continue
        original = ref["original"]
        fields(original, ("repository", "file", "identity"), ("revision", "snapshot"))
        if ("revision" in original) == ("snapshot" in original):
            raise CompletionError("owner original requires exactly one Git revision or snapshot")
        relative = Path(text(original["file"]))
        if relative.is_absolute() or ".." in relative.parts or str(relative).startswith(":"):
            raise CompletionError("invalid owner source path")
        if path(ref["path"]) != path(original["repository"]) / relative:
            raise CompletionError("owner source identity differs")
        if repo_identity(original["repository"]) != original["identity"]:
            raise CompletionError("owner repository identity changed")
        if "snapshot" in original:
            snapshot = control_reference(original["snapshot"])
            if path(snapshot["path"]).is_relative_to(path(original["repository"])):
                raise CompletionError("owner snapshot must be preserved outside its source repository")
            if snapshot["sha256"] != digest(ref["sha256"]):
                raise CompletionError("owner snapshot differs from the frozen original bytes")
        else:
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text(original["revision"])):
                raise CompletionError("owner original requires a full Git revision")
            raw = git(original["repository"], "show", "--no-ext-diff", "--no-textconv", original["revision"] + ":" + original["file"])
            if sha(raw) != digest(ref["sha256"]):
                raise CompletionError("owner original bytes changed")
    return values


def current_owners(owners, updates, recovery=None):
    if not isinstance(updates, dict):
        raise CompletionError("owner updates must be exact path/digest expectations")
    editable = {ref["path"] for ref in owners if "original" in ref}
    if updates.keys() - editable:
        raise CompletionError("owner update was not declared in the frozen source obligations")
    owner_refs(owners, recovery)
    for ref in owners:
        default = recovery.get(ref["path"], ref["sha256"]) if recovery else ref["sha256"]
        wanted = updates.get(ref["path"], default)
        if wanted is None:
            if os.path.lexists(path(ref["path"])):
                raise CompletionError("reviewed deleted owner reappeared")
        else:
            reference({"path": ref["path"], "sha256": wanted})


def owner_identity_slots(evidence):
    slots = []
    for owner in evidence["owners"]:
        if "identity" not in owner:
            continue
        slots.append(owner["identity"])
        remote = owner["source"]["definition"]["target"].get("remote_binding", {})
        slots.extend(remote[k] for k in ("local", "destination") if k in remote)
    return slots


def owner_history_identity_slots(binding):
    slots, seen = [], set()
    while binding:
        fields(binding, ("evidence", "review"))
        evidence = read_control(binding["evidence"])
        identity = digest(binding["evidence"]["sha256"])
        if identity in seen:
            raise CompletionError("cyclic owner recovery history")
        seen.add(identity)
        slots.extend(owner_identity_slots(evidence))
        binding = evidence.get("previous")
    return slots


class RecoveredOwners(dict):
    """Current owner digests plus the original proofs verified by recovery."""

    def __init__(self):
        super().__init__()
        self.originals = {}

    def verify_original(self, basis):
        original = self.originals.get(basis["path"])
        if original is None or original["sha256"] != basis["sha256"]:
            return False
        if "snapshot" in original:
            if original["snapshot"]["sha256"] != basis["sha256"]:
                return False
            control_reference(original["snapshot"])
        else:
            owner_refs([original])
        return True


def owner_recovery(scope_ref, scope, binding, *, historical=False, seen=(), state=None):
    """Validate the complete reviewed chain without a call-stack depth limit."""
    contexts = {scope_ref["sha256"]: (scope_ref, scope)}
    history = scope_history(scope_ref, state) if state and state.get("scope") == scope_ref else []
    for step in history:
        contexts[step["scope"]["sha256"]] = (step["scope"], read_control(step["scope"]))
    chain, identities = [], set(seen)
    while True:
        raw = read_control(binding["evidence"])
        selected = contexts.get(raw.get("scope_sha256"))
        if selected is None:
            raise CompletionError("owner recovery scope is not a verified ancestor")
        node_ref, node_scope = selected
        evidence = owner_recovery_header(node_ref, node_scope, binding)
        identity = digest(binding["evidence"]["sha256"])
        if identity in identities:
            raise CompletionError("cyclic owner recovery history")
        identities.add(identity)
        chain.append((binding, evidence, node_ref, node_scope))
        if "previous" not in evidence:
            break
        binding = evidence["previous"]
    bindings = {canonical(node[0]) for node in chain}
    if any("owner_recovery" in step and canonical(step["owner_recovery"]) not in bindings for step in history):
        raise CompletionError("owner recovery omitted an extension's original recovery binding")
    previous = {}
    for index, (binding, evidence, node_ref, node_scope) in enumerate(reversed(chain)):
        recovered = owner_recovery_step(node_ref, node_scope, evidence,
                historical=historical or index < len(chain) - 1, state=state, active_scope_ref=scope_ref)
        if previous.keys() - recovered.keys() or (previous and previous == recovered):
            raise CompletionError("owner recovery omitted earlier owners or repeated unchanged bytes")
        previous = recovered
    return previous


def owner_recovery_header(scope_ref, scope, binding):
    """Validate one exact reviewed control before traversing its predecessor."""
    fields(binding, ("evidence", "review"))
    evidence = read_control(binding["evidence"])
    fields(evidence, ("scope_sha256", "task_id", "session_id", "authorization", "owners"), ("previous",))
    if (evidence["scope_sha256"], evidence["task_id"], evidence["session_id"]) != (scope_ref["sha256"], scope["task_id"], scope["session_id"]):
        raise CompletionError("owner recovery belongs to another frozen task")
    control_reference(evidence["authorization"])
    reviewed = read_control(binding["review"])
    if reviewed != {"scope_sha256": scope_ref["sha256"], "recovery_sha256": binding["evidence"]["sha256"], "status": "No Findings"}:
        raise CompletionError("independent recovery review does not cover these exact bytes")
    if not isinstance(evidence["owners"], list) or not 1 <= len(evidence["owners"]) <= len(scope["owners"]):
        raise CompletionError("recovery requires a nonempty subset of frozen owners")
    return evidence


def owner_recovery_step(scope_ref, scope, evidence, *, historical, state, active_scope_ref=None):
    """Validate an existing history node; live source checks belong to its head."""
    if not historical and state and "filesystem_recovery" in state:
        # The explicit device review covers both frozen scope and owner-source
        # identities. Only this in-memory view changes; evidence bytes survive.
        active = active_scope_ref or scope_ref
        filesystem_scope(active, read_control(active), state)
        rows = {row["path"]: row for row in read_control(state["filesystem_recovery"]["evidence"])["identities"]}
        for slot in owner_identity_slots(evidence):
            row = rows.get(slot["common_dir"])
            if row and {k: slot[k] for k in ("device", "inode")} == row["before"]:
                slot.update(row["after"])
    recovered = RecoveredOwners()
    for owner in evidence["owners"]:
        fields(owner, ("owner_path",), ("repository", "identity", "original", "current", "source", "snapshots"))
        selected = [ref for ref in scope["owners"] if ref["path"] == owner["owner_path"]]
        if len(selected) != 1 or "original" in selected[0] or owner["owner_path"] in recovered:
            raise CompletionError("recovery requires unique unchanged frozen owners; planned edits use owner_updates")
        if "snapshots" in owner:
            fields(owner, ("owner_path", "snapshots"))
            snapshots = owner["snapshots"]
            fields(snapshots, ("original", "current"))
            for snapshot in snapshots.values():
                control_reference(snapshot)
                if path(snapshot["path"]) == path(owner["owner_path"]):
                    raise CompletionError("owner recovery snapshots must retain separate source files")
            if snapshots["original"]["sha256"] != selected[0]["sha256"]:
                raise CompletionError("owner recovery snapshot differs from the frozen original")
            current = snapshots["current"]["sha256"]
            if not historical:
                reference({"path": owner["owner_path"], "sha256": current})
            recovered[owner["owner_path"]] = current
            recovered.originals[owner["owner_path"]] = {
                "sha256": selected[0]["sha256"], "snapshot": snapshots["original"]}
            continue
        fields(owner, ("owner_path", "repository", "identity", "original", "current", "source"))
        actual_identity = repo_identity(owner["repository"])
        compared = ("common_dir", "inode") if historical else ("common_dir", "device", "inode")
        if any(actual_identity.get(k) != owner["identity"].get(k) for k in compared):
            raise CompletionError("recovery owner repository identity changed")
        for key in ("original", "current"):
            value = owner[key]
            fields(value, ("revision", "file", "sha256"))
            owner_refs([{"path": owner["owner_path"], "sha256": value["sha256"], "original": {
                "repository": owner["repository"], "revision": value["revision"], "file": value["file"], "identity": actual_identity}}])
        if owner["original"]["sha256"] != selected[0]["sha256"] or owner["original"]["file"] != owner["current"]["file"]:
            raise CompletionError("recovery changed the original owner contract identity")
        source = owner["source"]
        fields(source, ("definition", "expected"))
        fields(source["definition"], ("id", "category", "kind", "target"))
        target = source["definition"]["target"]
        if (source["definition"]["kind"] != "git_source" or source["definition"]["category"] != "source"
                or target.get("repository") != owner["repository"] or owner["current"]["file"] not in target.get("files", [])):
            raise CompletionError("recovery requires the reviewed current owner in canonical source")
        if source["expected"].get("files", {}).get(owner["current"]["file"]) != owner["current"]["sha256"]:
            raise CompletionError("recovery source bytes differ from the reviewed owner")
        if historical:
            for filename, wanted in source["expected"]["files"].items():
                if git_source_sha(owner["repository"], source["expected"]["local_revision"], filename) != wanted:
                    raise CompletionError("historical recovery source bytes changed")
        else:
            # The policy bytes stay pinned when unrelated published code advances.
            expected = source["expected"]
            current = git(owner["repository"], "rev-parse", "refs/heads/" + text(target["main"])).decode().strip()
            if current != expected.get("local_revision"):
                previous = text(expected.get("local_revision"))
                if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", previous)
                        or expected.get("remote_revision") != previous):
                    raise CompletionError("invalid reviewed owner source revision")
                git(owner["repository"], "merge-base", "--is-ancestor", "--", previous, current)
                expected = {**expected, "local_revision": current, "remote_revision": current}
            observe(source["definition"], expected)
            reference({"path": owner["owner_path"], "sha256": owner["current"]["sha256"]})
        recovered[owner["owner_path"]] = owner["current"]["sha256"]
        recovered.originals[owner["owner_path"]] = {**selected[0], "original": {
            "repository": owner["repository"], "file": owner["original"]["file"],
            "identity": actual_identity, "revision": owner["original"]["revision"]}}
    return recovered


def source_preservation(scope_ref, scope, binding, *, observed_paths=None):
    """Bind exact pre-existing foreign regions without replacing source obligations."""
    if observed_paths is None:
        observed_paths = {}

    def preserved_bytes(ref):
        # Missing records can use durable controls. Verify surviving files on disk.
        fields(ref, ("path", "sha256"))
        filename, expected = path(ref["path"]), digest(ref["sha256"])
        present = os.path.lexists(filename)
        if observed_paths.setdefault(filename, present) != present:
            raise CompletionError("source preservation file presence changed: " + str(filename))
        raw = raw_file(filename) if present else control_bytes(filename, expected)
        if sha(raw) != expected:
            raise CompletionError("source preservation bytes changed: " + str(filename))
        return raw

    fields(binding, ("evidence", "review"))
    evidence = decode(preserved_bytes(binding["evidence"]))
    fields(evidence, ("scope_sha256", "task_id", "session_id", "previous_state_sha256", "authorization", "reason", "files"))
    if (evidence["scope_sha256"], evidence["task_id"], evidence["session_id"]) != (scope_ref["sha256"], scope["task_id"], scope["session_id"]):
        raise CompletionError("source preservation differs from the frozen scope/task/session")
    digest(evidence["previous_state_sha256"]); preserved_bytes(evidence["authorization"]); text(evidence["reason"])
    if decode(preserved_bytes(binding["review"])) != {"scope_sha256": scope_ref["sha256"],
            "source_preservation_sha256": binding["evidence"]["sha256"], "status": "No Findings"}:
        raise CompletionError("source preservation requires review of the exact scope and evidence")
    files = evidence["files"]
    if not isinstance(files, list) or not files:
        raise CompletionError("expected nonempty preserved source files")
    preserved = {}
    for entry in files:
        fields(entry, ("check_id", "file", "owner", "basis", "ranges"))
        text(entry["owner"])
        for ref in control_refs(entry["basis"]):
            preserved_bytes(ref)
        selected = [check for check in scope["checks"] if check["id"] == entry["check_id"] and check["kind"] == "git_source"]
        if len(selected) != 1 or selected[0]["category"] != "source":
            raise CompletionError("preservation requires an existing source obligation")
        target = selected[0]["target"]
        repo, filename = target["repository"], text(entry["file"])
        if filename not in target["files"] or filename in preserved.get(entry["check_id"], {}):
            raise CompletionError("preservation changed file coverage or repeated a file")
        owners = [owner for owner in scope["owners"] if owner.get("original", {}).get("repository") == repo
                  and owner["original"]["file"] == filename and "snapshot" in owner["original"]]
        if len(owners) != 1:
            raise CompletionError("preservation requires the existing original owner snapshot")
        owner = owners[0]
        owner_refs([owner])
        before = scope["baseline"]["repositories"].get(repo, {})
        if before.get("dirty_bytes", {}).get(filename, {}).get("worktree") != {"sha256": owner["sha256"]}:
            raise CompletionError("preserved owner was not the captured starting dirty file")
        mode, indexed = index_source_bytes(repo, before["dirty_bytes"][filename]["index"])
        revision = before["refs"].get("refs/heads/" + target["main"])
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            raise CompletionError("preservation requires the captured main revision")
        base = git(repo, "show", "--no-ext-diff", "--no-textconv", revision + ":" + filename)
        original = preserved_bytes(owner["original"]["snapshot"])
        if sha(original) != owner["sha256"]:
            raise CompletionError("preserved original owner bytes changed")
        ranges = entry["ranges"]
        if not isinstance(ranges, list) or not ranges:
            raise CompletionError("expected nonempty exact preserved byte ranges")
        pairs, staged, ends = [], [], {"base": 0, "snapshot": 0}
        for region in ranges:
            fields(region, ("base", "snapshot"))
            fragments = []
            for name, raw in (("base", base), ("snapshot", original)):
                interval = region[name]
                if (not isinstance(interval, list) or len(interval) != 2 or any(type(i) is not int for i in interval)
                        or not ends[name] <= interval[0] < interval[1] <= len(raw)):
                    raise CompletionError("preserved ranges must be ordered, nonempty and disjoint")
                fragment = raw[interval[0]:interval[1]]
                if raw.find(fragment) != interval[0] or raw.rfind(fragment) != interval[0]:
                    raise CompletionError("preserved range requires unique exact context")
                fragments.append(fragment); ends[name] = interval[1]
            if fragments[0] == fragments[1]:
                raise CompletionError("preserved range must identify an existing difference")
            pairs.append(tuple(fragments))
            old, new = fragments
            old_at, new_at = indexed.find(old), indexed.find(new)
            if new_at >= 0 and new_at == indexed.rfind(new):
                if old_at >= 0 and not (new_at <= old_at and indexed.rfind(old) + len(old) <= new_at + len(new)):
                    raise CompletionError("captured index has ambiguous preserved context")
                staged.append((old, new))
            elif old_at < 0 or old_at != indexed.rfind(old) or new_at >= 0:
                raise CompletionError("captured index has partial or ambiguous preserved staging")
        if preserved_source_bytes(base, staged) != indexed:
            raise CompletionError("starting index has undeclared changes outside preserved regions")
        preserved.setdefault(entry["check_id"], {})[filename] = {"working": pairs, "index": staged, "mode": mode}
    return preserved


def carried_source_preservation(scope_ref, scope, state, history, *, observed_paths=None):
    if "source_preservation" not in state:
        return {}
    binding = state["source_preservation"]
    origin = next((step["scope"] for step in history if "source_preservation" in step), None)
    if origin is None:
        return source_preservation(scope_ref, scope, binding, observed_paths=observed_paths)
    original = read_control(origin)
    # History has verified these prefixes. Use the active observation's device
    # identities if a reviewed filesystem recovery was applied after extension.
    original = {**scope, "checks": scope["checks"][:len(original["checks"])],
                "owners": scope["owners"][:len(original["owners"])]}
    return source_preservation(origin, original, binding, observed_paths=observed_paths)


def index_source_bytes(repo, entries):
    if not isinstance(entries, list) or len(entries) != 1:
        raise CompletionError("preservation requires one stage-zero index entry")
    metadata = re.fullmatch(r"(100644|100755) ([0-9a-f]{40}|[0-9a-f]{64}) 0", text(entries[0]))
    if metadata is None:
        raise CompletionError("preservation requires a regular stage-zero index entry")
    return metadata[1], git(repo, "cat-file", "blob", metadata[2])


def preserved_source_bytes(published, pairs):
    """Apply only exact, unique regions; never infer ownership or use fuzzy patches."""
    result, end = bytearray(), 0
    for before, after in pairs:
        start = published.find(before)
        if start < end or published.rfind(before) != start:
            raise CompletionError("preserved source region is absent, ambiguous or overlapping")
        result.extend(published[end:start]); result.extend(after)
        end = start + len(before)
    result.extend(published[end:])
    return bytes(result)


def filesystem_scope(scope_ref, scope, state):
    return filesystem_view(scope_ref, scope, state)[0]


def filesystem_view(scope_ref, scope, state):
    """Project reviewed device-only changes; never rewrite the frozen scope."""
    scope = github_observer_scope(scope_ref, scope, state)
    resources = decode(canonical(state.get("resources", [])))
    if "filesystem_recovery" not in state:
        return scope, resources
    binding = state["filesystem_recovery"]
    fields(binding, ("evidence", "review"))
    evidence = read_control(binding["evidence"])
    fields(evidence, ("scope_sha256", "task_id", "session_id", "previous_state_sha256", "authorization", "identities"))
    if (evidence["scope_sha256"], evidence["task_id"], evidence["session_id"]) != (scope_ref["sha256"], scope["task_id"], scope["session_id"]):
        raise CompletionError("filesystem recovery belongs to another task")
    if (state.get("task_id"), state.get("scope")) != (scope["task_id"], scope_ref):
        raise CompletionError("filesystem recovery binding differs")
    validate_state_identity(scope, state, state_location(scope))
    digest(evidence["previous_state_sha256"])
    control_reference(evidence["authorization"])
    if read_control(binding["review"]) != {"scope_sha256": scope_ref["sha256"], "filesystem_recovery_sha256": binding["evidence"]["sha256"], "status": "No Findings"}:
        raise CompletionError("filesystem recovery needs exact independent review")
    projected = decode(canonical(scope))
    slots = []
    for owner in projected["owners"]:
        if "original" in owner:
            slots.append(owner["original"]["identity"])
    slots.extend(item["identity"] for item in projected["baseline"]["repositories"].values())
    for check in [*projected["checks"], *resources]:
        remote = check["target"].get("remote_binding", {})
        for key in ("local", "destination"):
            if key in remote:
                slots.append(remote[key])
    if "record_root" in projected:
        slots.append(projected["record_root"])
    if "owner_recovery" in state:
        slots.extend(owner_history_identity_slots(state["owner_recovery"]))
    identities = evidence["identities"]
    if not isinstance(identities, list) or not identities:
        raise CompletionError("filesystem recovery needs nonempty exact identities")
    replacements = {}
    for row in identities:
        fields(row, ("path", "before", "after"))
        location = str(path(row["path"]))
        if location in replacements:
            raise CompletionError("duplicate filesystem recovery path")
        for value in (row["before"], row["after"]):
            fields(value, ("device", "inode"))
            if any(type(value[k]) is not int or value[k] < 0 for k in value):
                raise CompletionError("invalid filesystem identity")
        if row["before"]["inode"] != row["after"]["inode"] or row["before"]["device"] == row["after"]["device"]:
            raise CompletionError("only a device change with the same inode is recoverable")
        replacements[location] = row
    changed, seen = set(), {}
    for slot in slots:
        location = slot.get("common_dir", slot.get("path"))
        original = {k: slot[k] for k in ("device", "inode")}
        if location in seen and seen[location] != original:
            row = replacements.get(location)
            if row is None or seen[location] not in (row["before"], row["after"]) or original not in (row["before"], row["after"]):
                raise CompletionError("inconsistent frozen filesystem identities")
        seen[location] = original
        missing_records = (_CONTROL.get() and location == projected.get("record_root", {}).get("path")
                           and not os.path.lexists(location))
        if missing_records:
            current = replacements.get(location, {}).get("after", original)
        else:
            current = record_directory(location)
            current = {k: current[k] for k in ("device", "inode")}
        if current != original:
            row = replacements.get(location)
            if row is None or row["before"] != original or row["after"] != current:
                raise CompletionError("filesystem recovery differs from frozen/current identity")
            changed.add(location)
            slot.update(current)
    if changed != set(replacements):
        raise CompletionError("filesystem recovery omitted changes or added unrelated paths")
    control_reference(scope_ref)
    control_reference(binding["evidence"]); control_reference(binding["review"])
    control_reference(evidence["authorization"])
    return projected, resources


def record_directory(value):
    """A dedicated, identity-bound directory; never a source or installed output."""
    root = path(value)
    if root.resolve() != root or not root.is_dir():
        raise CompletionError("record root must be a real directory")
    info = root.stat()
    return {"path": str(root), "device": info.st_dev, "inode": info.st_ino}


def inside_git_checkout(location):
    for directory in (location, *location.parents):
        git_marker = directory / ".git"
        if git_marker.is_file() or (git_marker / "HEAD").is_file():
            return True
    return False


def matches_armed_record(scope):
    location = scope["state_path"]
    current = _CONTROL.get()
    origin = {"session_id": scope["session_id"], "state_path": location}
    try:
        if current and current[1] and (current[1] == location or current[0].get("origin") == origin):
            state, location = current
        else:
            state = decode(raw_file(location))
    except FileNotFoundError:
        return False
    if not isinstance(state, dict) or state.get("execution_owner") != "direct" or not state.get("armed_record"):
        return False
    validate_state_identity(scope, state, location)
    armed = state["armed_record"]
    if armed == scope["record_root"]:
        return True
    if not state.get("scope"):
        return False
    frozen = read_control(state["scope"])
    record = scope["record_root"]
    # Filesystem recovery may project a reviewed device change; allocation still owns the same path and inode.
    return (frozen.get("record_root") == armed
            and (armed["path"], armed["inode"]) == (record["path"], record["inode"]))


def record_inventory(record):
    """Inventory task-only records without accepting filesystem links."""
    if not os.path.lexists(record["path"]):
        return {}
    if record_directory(record["path"]) != record:
        raise CompletionError("record root identity changed")
    root = path(record["path"])
    result = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in sorted([*dirs, *names]):
            entry = Path(directory) / name
            info = entry.lstat()
            value = {"device": info.st_dev, "inode": info.st_ino}
            if stat.S_ISDIR(info.st_mode):
                value["directory"] = True
            else:
                value["sha256"] = artifact_sha(entry)
            result[str(entry.relative_to(root))] = value
    return result


def reviewed_record_inventory(record, final_review, *, inventory=None):
    inventory = record_inventory(record) if inventory is None else dict(inventory)
    try:
        name = str(path(final_review).relative_to(path(record["path"])))
    except ValueError as exc:
        raise CompletionError("final review must be inside the task record root") from exc
    inventory.pop(name, None)  # its own bytes are bound separately by the caller's review SHA
    return sha(canonical(inventory))


def checked_record_inventory(scope, state, final_review):
    """Validate surviving staging files separately from accepted control bytes."""
    record = scope["record_root"]
    current = record_inventory(record)
    reviewed = state.get("record_manifest")
    if reviewed is None:
        return reviewed_record_inventory(record, final_review, inventory=current)
    if not isinstance(reviewed, dict) or any(name not in reviewed or reviewed[name] != value
                                            for name, value in current.items()):
        raise CompletionError("task records changed or gained unreviewed files")
    return reviewed_record_inventory(record, final_review, inventory=reviewed)


def protect_completion_records(check, protected, *, label="active completion records"):
    """Absence checks must not require removal of their own verification inputs."""
    if check["kind"] not in {"absent", "worktree_absent"}:
        return
    target = path(check["target"]["path"])
    for value in protected:
        record = path(value)
        try:
            resolved = target.resolve(), record.resolve()
        except (OSError, RuntimeError) as exc:
            raise CompletionError("cleanup target has invalid symlink resolution") from exc
        for candidate, protected_path in ((target, record), resolved):
            if candidate.is_relative_to(protected_path) or protected_path.is_relative_to(candidate):
                raise CompletionError(f"cleanup target overlaps {label}")


def protect_retained_files(checks, cleanup_checks):
    """Keep new cleanup obligations from covering a declared retained file."""
    retained = []
    for check in checks:
        if check["kind"] == "file":
            target = check["target"]
            fields(target, ("path",), ("source",))
            retained.append(str(path(target["path"])))
    if retained:
        for check in cleanup_checks:
            protect_completion_records(check, retained, label="a retained file")


def protect_control_records(scope, state, location, resources):
    """Metadata capture must never turn an absence target into a control input."""
    protected = [str(location)] if location is not None else []
    for name in ("scope", "review", "final_review", "status_basis"):
        if state.get(name):
            protected.append(state[name]["path"])
    if state.get("result_path"):
        protected.append(state["result_path"])
    protected.extend(row["path"] for row in state.get("control_records", []))
    protected.extend(resource["basis"]["path"] for resource in state["resources"])
    for resolution in state.get("reservation_resolutions", []):
        protected.extend(resolution[name]["path"] for name in ("evidence", "review"))
        protected.append(read_control(resolution["evidence"])["source"]["path"])
    checks = scope["checks"] if scope else []
    if scope:
        protected.append(scope["request"]["path"])
    protected = list(dict.fromkeys(protected))
    for check in [*checks, *resources]:
        protect_completion_records(check, protected)


def protect_bound_records(scope, state, location, resources, *, observing=False):
    """Keep admission strict; only observe already absent accumulated children."""
    protect_control_records(scope, state, location, resources)
    if not scope or "record_root" not in scope:
        return
    record = scope["record_root"]
    root = path(record["path"])
    for check in scope["checks"]:
        protect_completion_records(check, [str(root)])
    for resource in resources:
        if (observing and resource["kind"] == "absent"
                and (target := path(resource["target"]["path"])) != root and target.is_relative_to(root)):
            # This is an observation, never authorization to delete the target.
            if any(part.is_symlink() for part in (target, *target.parents)):
                raise CompletionError("record absence target has a symlink component")
            if os.path.lexists(root) and record_directory(str(root)) != record:
                raise CompletionError("record root identity changed")
            if os.path.lexists(target):
                raise CompletionError("record absence target remains")
            for manifest in (state.get("record_manifest", {}), state.get("cleanup", {}).get("manifest", {})):
                if not isinstance(manifest, dict):
                    raise CompletionError("expected record manifest")
                if any((entry := root / name) == target or entry.is_relative_to(target) for name in manifest):
                    raise CompletionError("record absence target overlaps captured record manifest")
        else:
            protect_completion_records(resource, [str(root)])


def validate_record_root(scope):
    record = scope["record_root"]
    fields(record, ("path", "device", "inode"))
    if not (_CONTROL.get() and not os.path.lexists(record["path"])):
        if record_directory(record["path"]) != record:
            raise CompletionError("record root identity changed")
    root = path(record["path"])
    workspace = path(scope["environment"]["workspace"]).resolve()
    protected = [*scope["repositories"], *scope["artifact_roots"], scope["state_path"],
                 *(owner["path"] for owner in scope["owners"])]
    shared_workspace = (workspace == DIRECT_RECORD_PARENT.parent and root != workspace
                        and root.is_relative_to(workspace) and not inside_git_checkout(root)
                        and matches_armed_record(scope))
    if not shared_workspace:
        protected.append(str(workspace))
    for check in scope["checks"]:
        if check["kind"] == "git_source":
            protected.append(check["target"]["repository"])
        if check["kind"] in {"file", "installed_file"}:
            protected.append(check["target"]["path"])
            if "source" in check["target"]:
                protected.append(check["target"]["source"])
    for value in protected:
        other = path(value).resolve()
        if root.is_relative_to(other) or other.is_relative_to(root):
            raise CompletionError("record root overlaps a source, output, workspace or resource inventory")
    if not path(scope["request"]["path"]).is_relative_to(root):
        raise CompletionError("task request must be inside its record root")
    for check in scope["checks"]:
        protect_completion_records(check, [str(root)])


def additive_scope(previous, current):
    """A follow-up can add obligations, never replace their original meaning."""
    mutable = {"owners", "checks", "repositories", "artifact_roots", "baseline", "categories"}
    if set(previous) != set(current) or any(
            canonical(previous[k]) != canonical(current[k]) for k in previous.keys() - mutable):
        raise CompletionError("scope extension changed the original identity, request or environment")
    for name in ("owners", "checks", "repositories", "artifact_roots"):
        if canonical(current[name][:len(previous[name])]) != canonical(previous[name]):
            raise CompletionError("scope extension must preserve the original " + name)
    for name in ("repositories", "artifact_roots"):
        if any(canonical(current["baseline"][name].get(k)) != canonical(v)
               for k, v in previous["baseline"][name].items()):
            raise CompletionError("scope extension changed the starting inventory")
    for name, category in previous["categories"].items():
        if not category["checks"] and not current["categories"][name]["checks"]:
            if canonical(current["categories"][name]) != canonical(category):
                raise CompletionError("scope extension changed an existing N/A decision")
    if len(current["checks"]) <= len(previous["checks"]):
        raise CompletionError("scope extension adds no obligations")
    if len({owner["path"] for owner in current["owners"]}) != len(current["owners"]):
        raise CompletionError("scope extension duplicated an owner")


def scope_review_value(scope_ref, recovery=None, preservation=None):
    value = {"scope_sha256": scope_ref["sha256"], "status": "No Findings"}
    if recovery is not None:
        value["owner_recovery_sha256"] = digest(recovery["evidence"]["sha256"])
    if preservation is not None:
        value["source_preservation_sha256"] = digest(preservation["evidence"]["sha256"])
    return value


def scope_history(scope_ref, state):
    history = state.get("scope_history", [])
    if not isinstance(history, list):
        raise CompletionError("expected scope history list")
    contexts = {}
    preservation = None
    for index, step in enumerate(history):
        fields(step, ("scope", "review", "authorization", "delta_review", "previous_state_sha256",
                      "result", "final_review"), ("owner_recovery", "source_preservation"))
        digest(step["previous_state_sha256"])
        prior = read_control(step["scope"])
        contexts[step["scope"]["sha256"]] = (step["scope"], prior)
        normal = read_control(step["review"])
        carried = history[index - 1].get("owner_recovery") if index else None
        if normal != scope_review_value(step["scope"], carried, preservation):
            raise CompletionError("scope history lost its original independent review")
        control_reference(step["authorization"])
        for key in ("result", "final_review"):
            if step[key] is not None:
                control_reference(step[key])
        next_ref = history[index + 1]["scope"] if index + 1 < len(history) else scope_ref
        # Lineage describes frozen bytes; filesystem recovery projections are
        # applied separately to current observations, never to one history edge.
        next_scope = read_control(next_ref)
        additive_scope(prior, next_scope)
        expected = {"previous_scope_sha256": step["scope"]["sha256"],
                    "scope_sha256": next_ref["sha256"],
                    "authorization_sha256": step["authorization"]["sha256"],
                    "previous_state_sha256": step["previous_state_sha256"], "status": "No Findings"}
        if "owner_recovery" in step:
            binding = step["owner_recovery"]
            fields(binding, ("evidence", "review"))
            evidence = read_control(binding["evidence"])
            context = contexts.get(evidence.get("scope_sha256"))
            if context is None:
                raise CompletionError("extension recovery belongs to an unverified ancestor")
            owner_recovery_header(*context, binding)
            expected["owner_recovery_sha256"] = binding["evidence"]["sha256"]
        if "source_preservation" in step:
            binding = step["source_preservation"]
            fields(binding, ("evidence", "review"))
            if preservation is None:
                evidence = read_control(binding["evidence"])
                if evidence.get("scope_sha256") != step["scope"]["sha256"]:
                    raise CompletionError("source preservation belongs to a different scope history step")
            elif binding != preservation:
                raise CompletionError("scope extension changed its source preservation binding")
            preservation = binding
            expected["source_preservation_sha256"] = binding["evidence"]["sha256"]
        elif preservation is not None:
            raise CompletionError("scope extension lost its source preservation binding")
        if read_control(step["delta_review"]) != expected:
            raise CompletionError("scope extension review differs from the exact authorized delta")
    if any("owner_recovery" in step for step in history) and "owner_recovery" not in state:
        raise CompletionError("scope extension lost its owner recovery binding")
    if preservation is not None and preservation != state.get("source_preservation"):
        raise CompletionError("active source preservation differs from the scope history binding")
    return history


def validate_git_source_target(target):
    fields(target, ("repository", "remote", "main", "files"), ("remote_binding",))
    path(target["repository"])
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", text(target["main"])) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text(target["remote"])):
        raise CompletionError("invalid named Git main or remote")
    git(target["repository"], "check-ref-format", "refs/heads/" + target["main"])
    if not isinstance(target["files"], list) or not target["files"]:
        raise CompletionError("expected nonempty source file list")
    for filename in target["files"]:
        relative = Path(text(filename))
        if relative.is_absolute() or ".." in relative.parts or filename.startswith(":"):
            raise CompletionError("invalid repository-relative source path")
    if len(target["files"]) != len(set(target["files"])):
        raise CompletionError("duplicate source file")


def validate_source_targets(checks):
    """Admit new source obligations without observing their eventual results."""
    for check in checks:
        fields(check, ("id", "category", "kind", "target"))
        if check["kind"] == "git_source":
            fields(check["target"], ("repository", "remote", "main", "files", "remote_binding"))
            validate_git_source_target(check["target"])


def validate_admission_targets(checks, resources=()):
    validate_source_targets(checks)
    protect_retained_files(checks, [*checks, *resources])


def validate_scope(scope, recovery=None, *, resources=()):
    fields(scope, ("task_id", "session_id", "request", "request_digest", "owners", "categories", "checks",
                   "repositories", "artifact_roots", "state_path", "baseline", "environment"), ("record_root",))
    text(scope["task_id"]); text(scope["session_id"])
    control_reference(scope["request"]); digest(scope["request_digest"])
    owners = owner_refs(scope["owners"], recovery)
    fields(scope["categories"], CATEGORIES)
    if not isinstance(scope["checks"], list):
        raise CompletionError("expected checks list")
    checks = {}
    for check in scope["checks"]:
        fields(check, ("id", "category", "kind", "target"))
        key = text(check["id"])
        if key in checks or check["category"] not in CATEGORIES or check["kind"] not in KINDS:
            raise CompletionError("duplicate or unsupported check")
        if not isinstance(check["target"], dict):
            raise CompletionError("check target must be an object")
        if check["kind"] == "installed_file":
            fields(check["target"], ("path", "source"))
            path(check["target"]["path"]); path(check["target"]["source"])
        if check["kind"] == "evidence":
            fields(check["target"], ("path",), ("assertions",))
            path(check["target"]["path"])
            if "assertions" in check["target"]:
                validate_assertions(check["target"]["assertions"])
        if check["kind"] in {"ref_absent", "remote_ref_absent"}:
            validate_ref_observer(check["kind"], check["target"].get("ref"))
        if check["kind"] == "improvement":
            fields(check["target"], ("path", "plan"))
            path(check["target"]["path"])
            if check["category"] != "quality":
                raise CompletionError("improvement observations belong to quality")
            improvement_observer().validate_plan(check["target"]["plan"], scope["task_id"], owners=owners,
                                                 recovery=recovery, record_root=scope.get("record_root"))
        checks[key] = check
    for owner in owners:
        if "original" in owner and not any(
            check["kind"] == "git_source" and check["target"].get("repository") == owner["original"]["repository"]
            and owner["original"]["file"] in check["target"].get("files", []) for check in checks.values()
        ):
            raise CompletionError("owner edit is outside the frozen source obligations")
    for name, category in scope["categories"].items():
        fields(category, ("checks", "not_applicable"))
        expected = [key for key, check in checks.items() if check["category"] == name]
        if category["checks"] != expected:
            raise CompletionError("category coverage differs from fixed obligations")
        if expected:
            if category["not_applicable"] is not None:
                raise CompletionError("applicable category cannot be marked N/A")
        else:
            fields(category["not_applicable"], ("reason", "basis"))
            text(category["not_applicable"]["reason"])
            basis = category["not_applicable"]["basis"]
            if not isinstance(basis, list) or not basis:
                raise CompletionError("expected nonempty N/A owner references")
            for ref in basis:
                fields(ref, ("path", "sha256"))
                if not any(ref == {"path": owner["path"], "sha256": owner["sha256"]} for owner in owners):
                    raise CompletionError("N/A requires a bound owner contract")
    for key in ("repositories", "artifact_roots"):
        if not isinstance(scope[key], list) or len(scope[key]) != len(set(scope[key])):
            raise CompletionError("expected unique path list")
        for value in scope[key]:
            path(value)
    path(scope["state_path"])
    if not isinstance(scope["environment"], dict) or scope["environment"] != scope_environment(scope, resources):
        raise CompletionError("observer environment changed")
    fields(scope["baseline"], ("repositories", "artifact_roots"))
    if set(scope["baseline"]["repositories"]) != set(scope["repositories"]) or set(scope["baseline"]["artifact_roots"]) != set(scope["artifact_roots"]):
        raise CompletionError("starting inventory coverage differs")
    for before in scope["baseline"]["repositories"].values():
        fields(before, ("identity", "refs", "worktrees", "dirty", "dirty_bytes", "stash"), ("symbolic_refs",))
        if not isinstance(before["refs"], dict):
            raise CompletionError("invalid starting refs")
        if (not isinstance(before.get("symbolic_refs", {}), dict)
                or any(name not in before["refs"] or not text(target).startswith("refs/")
                       for name, target in before.get("symbolic_refs", {}).items())):
            raise CompletionError("invalid starting symbolic refs")
        for name in ("worktrees", "dirty", "stash"):
            if not isinstance(before[name], list) or not all(isinstance(value, str) for value in before[name]):
                raise CompletionError("invalid starting Git inventory")
    for before in scope["baseline"]["artifact_roots"].values():
        if not isinstance(before, dict):
            raise CompletionError("invalid starting artifact inventory")
    if "record_root" in scope:
        validate_record_root(scope)
    for check in scope["checks"]:
        protect_completion_records(check, [scope["request"]["path"], scope["state_path"]])
    # A checkout used to observe source cannot also be required to disappear.
    # Child worktrees remain valid cleanup targets when the observer survives.
    observers = [path(repo) for repo in scope["repositories"]]
    observers.extend(path(check["target"]["repository"]) for check in checks.values()
                     if check["kind"] == "git_source")
    for check in checks.values():
        if check["kind"] not in {"absent", "worktree_absent"}:
            continue
        target = path(check["target"]["path"])
        for observer in observers:
            for candidate, source in ((target, observer), (target.resolve(), observer.resolve())):
                if source.is_relative_to(candidate):
                    raise CompletionError("cleanup target contains a live source observer; use a surviving checkout")
    return checks


def prepare(seed):
    """Capture starting observations. The caller reviews/fixes these exact bytes."""
    fields(seed, ("task_id", "session_id", "request", "request_digest", "owners", "categories", "checks",
                  "repositories", "artifact_roots", "state_path", "workspace"), ("owner_snapshots", "record_root"))
    seed = decode(canonical(seed))
    for check in seed["checks"]:
        if check["kind"] == "git_source":
            validate_git_source_target(check["target"])
    if "record_root" in seed:
        seed["record_root"] = record_directory(seed["record_root"])
    refs(seed["owners"])
    snapshots = seed.pop("owner_snapshots", {})
    if not isinstance(snapshots, dict) or snapshots.keys() - {owner["path"] for owner in seed["owners"]}:
        raise CompletionError("owner snapshots must name exact bound owners")
    used_snapshots = set()
    for owner in seed["owners"]:
        for check in seed["checks"]:
            if check["kind"] != "git_source":
                continue
            target = check["target"]
            repo = target["repository"]
            for filename in target["files"]:
                if path(owner["path"]) != path(repo) / filename:
                    continue
                original = {"repository": repo, "file": filename, "identity": repo_identity(repo)}
                if owner["path"] in snapshots:
                    original["snapshot"] = snapshots[owner["path"]]
                    used_snapshots.add(owner["path"])
                else:
                    revision = git(repo, "rev-parse", "HEAD").decode().strip()
                    raw = git(repo, "show", "--no-ext-diff", "--no-textconv", revision + ":" + filename)
                    if sha(raw) != owner["sha256"]:
                        raise CompletionError("planned owner edit requires committed original bytes or an explicit owner snapshot")
                    original["revision"] = revision
                owner["original"] = original
    if snapshots.keys() != used_snapshots:
        raise CompletionError("owner snapshot edit is outside the frozen source obligations")
    for check in seed["checks"]:
        if check["kind"] in {"git_source", "remote_ref_absent"}:
            target = check["target"]
            target["remote_binding"] = remote_identity(target["repository"], target["remote"])
    needs_github = github_observation_required(seed["checks"])
    execution = environment(seed.pop("workspace"))
    if needs_github and not execution["binaries"]["gh"]:
        raise CompletionError(f"GitHub observer unavailable; set {GITHUB_OBSERVER_ENV} before freezing scope")
    scope = {**seed, "baseline": {
        "repositories": {repo: inventory(repo) for repo in seed["repositories"]},
        "artifact_roots": {root: tree(root) for root in seed["artifact_roots"]}}, "environment": execution}
    validate_scope(scope)
    validate_admission_targets(scope["checks"])
    return scope


def process_identity(pid):
    if type(pid) is not int or not 1 <= pid <= 2**31 - 1:
        raise CompletionError("invalid process ID")
    done = subprocess.run([shutil.which("ps", path=observer_env()["PATH"]), "-p", str(pid), "-o", "lstart=", "-o", "command="],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT, env=observer_env())
    if done.returncode == 1 and not done.stdout:
        return None
    if done.returncode:
        raise CompletionError("process observation unavailable")
    return done.stdout.decode().strip()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise CompletionError("HTTP redirects are not a current owner observation")


def http_expectation(expected):
    fields(expected, ("revision", "health"))
    text(expected["revision"])
    if expected["health"] is not True and (not isinstance(expected["health"], str) or not expected["health"].strip()):
        raise CompletionError("healthy expectation must be present and affirmative")
    return expected


def draft_result(scope_ref, expectations=None, *, state_path=None):
    if state_path is not None:
        with bound_state(state_path):
            return _draft_result(scope_ref, expectations)
    return _draft_result(scope_ref, expectations)


def _draft_result(scope_ref, expectations=None):
    """Collect a candidate, never acceptance or an independently reviewed result.

    HTTP expectations must come from the owner, not the running endpoint. Source
    file digests come from committed main, so dirty working bytes cannot silently
    become the intended source. Exceptions remain empty for explicit review.
    """
    scope = read_control(scope_ref)
    recovery = None
    state_raw = raw_file(state_location(scope)) if path(state_location(scope)).is_file() else None
    state = decode(state_raw) if state_raw is not None else {}
    bound_history = state.keys() & {"owner_recovery", "source_preservation", "scope_history"}
    if bound_history:
        if (state.get("task_id"), state.get("intent"), state.get("scope")) != (scope["task_id"], "closure", scope_ref):
            raise CompletionError("current resource pointer differs from frozen task")
    scope = filesystem_scope(scope_ref, scope, state)
    if "owner_recovery" in state:
        recovery = owner_recovery(scope_ref, scope, state["owner_recovery"], state=state)
    checks = validate_scope(scope, recovery, resources=state.get("resources", ()))
    preservation_paths = {}
    carried_source_preservation(scope_ref, scope, state, scope_history(scope_ref, state),
                                observed_paths=preservation_paths)
    planned = {(ref["original"]["repository"], ref["original"]["file"])
               for ref in scope["owners"] if "original" in ref}
    expectations = {} if expectations is None else decode(canonical(expectations))
    required = {key for key, check in checks.items() if check["kind"] == "http_json"}
    fields(expectations, required)
    for expected in expectations.values():
        http_expectation(expected)

    github_reader = github_read_batch()

    def collect(item):
        key, check = item
        kind, target = check["kind"], check["target"]
        if kind == "http_json":
            return key, expectations[key]
        if kind in CLEANUP_KINDS:
            return key, {}  # Absence is still checked after independent review.
        if kind in {"file", "evidence", "installed_file", "improvement"}:
            if kind == "improvement":
                fields(target, ("path", "plan"))
                return key, {"sha256": sha(control_bytes(target["path"]))}
            fields(target, ("path",), ("assertions",) if kind == "evidence" else ("source",))
            if kind == "file":
                return key, {"sha256": artifact_sha(target["path"])}
            if kind == "evidence":
                return key, {"sha256": sha(control_bytes(target["path"]))}
            return key, {"sha256": working_source_sha(target["path"])}
        if kind == "git_source":
            validate_source_targets([check])
            repo = target["repository"]
            local = git(repo, "rev-parse", "refs/heads/" + text(target["main"])).decode().strip()
            remote = remote_ref(repo, target["remote"], "refs/heads/" + target["main"], target["remote_binding"],
                                github_reader=github_reader)
            if remote is None:
                raise CompletionError("remote main could not be observed")
            files = {}
            for filename in target["files"]:
                files[filename] = (None if (repo, filename) in planned
                                   and not git_source_present(repo, local, filename)
                                   else git_source_sha(repo, local, filename))
            return key, {"local_revision": local, "remote_revision": remote, "files": files}
        raise CompletionError("unsupported candidate observation")

    with ThreadPoolExecutor(max_workers=4) as pool:
        values = dict(contextual_map(pool, collect, checks.items()))
    updates = {ref["path"]: (sha(raw_file(ref["path"])) if os.path.lexists(path(ref["path"])) else None)
               for ref in scope["owners"] if "original" in ref}
    updates = {name: value for name, value in updates.items()
               if value != next(ref["sha256"] for ref in scope["owners"] if ref["path"] == name)}
    control_reference(scope_ref); control_reference(scope["request"])
    if recovery:
        owner_recovery(scope_ref, scope, state["owner_recovery"], state=state)
    if bound_history:
        carried_source_preservation(scope_ref, scope, state, scope_history(scope_ref, state),
                                    observed_paths=preservation_paths)
        if raw_file(state_location(scope)) != state_raw:
            raise CompletionError("scope or recovery binding changed during candidate collection")
    current_owners(scope["owners"], updates, recovery)
    result = {"scope_sha256": scope_ref["sha256"], "checks": values, "exceptions": {}}
    if updates:
        result["owner_updates"] = updates
    return result


def observe(check, expected, *, preserved=None, owners=(), recovery=None, record_root=None, github_reader=github_ref_read):
    kind, target = check["kind"], check["target"]
    if kind == "improvement":
        fields(target, ("path", "plan")); fields(expected, ("sha256",))
        return improvement_observer().inspect(target["plan"], {"path": target["path"], "sha256": digest(expected["sha256"])},
                                              owners=owners, recovery=recovery, record_root=record_root)
    if kind in ("file", "evidence", "installed_file"):
        fields(target, ("path",), ("assertions",) if kind == "evidence" else ("source",))
        fields(expected, ("sha256",))
        actual = (artifact_sha(target["path"]) if kind == "file" else
                  sha(control_bytes(target["path"], expected["sha256"])) if kind == "evidence" else
                  working_source_sha(target["path"]))
        if actual != digest(expected["sha256"]):
            raise CompletionError("file differs from reviewed bytes")
        if kind == "evidence" and "assertions" in target:
            if not matches(decode(control_bytes(target["path"], expected["sha256"])), target["assertions"]):
                raise CompletionError("owner evidence failed a frozen work assertion")
            return {"sha256": actual, "assertions_checked": len(target["assertions"]),
                    "observation": "frozen predicates; actual execution and semantic quality remain owner checks"}
        if kind == "installed_file":
            if "source" not in target or working_source_sha(target["source"]) != actual:
                raise CompletionError("installed and owner source bytes differ")
        return {"sha256": actual, "observation": "bytes only; invocation/quality remain owner checks"}
    if kind == "absent":
        fields(target, ("path",)); fields(expected, ())
        if os.path.lexists(path(target["path"])):
            raise CompletionError("owned temporary path remains")
        return {"absent": True}
    if kind in ("ref_absent", "remote_ref_absent", "worktree_absent"):
        required = ("repository", "ref") if kind != "worktree_absent" else ("repository", "path")
        fields(target, required, ("remote", "remote_binding") if kind == "remote_ref_absent" else ()); fields(expected, ())
        if kind != "worktree_absent":
            ref = validate_ref_observer(kind, target["ref"])
            if kind == "remote_ref_absent":
                remote = text(target.get("remote"))
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", remote):
                    raise CompletionError("invalid named remote")
                if remote_ref(target["repository"], remote, ref, target.get("remote_binding"), github_reader=github_reader):
                    raise CompletionError("owned remote branch remains")
            elif ref == "refs/stash":
                current = git(target["repository"], "for-each-ref", "--format=%(refname)", ref).decode().splitlines()
                if ref in current:
                    raise CompletionError("owned stash remains")
            elif ref in inventory(target["repository"])["refs"]:
                raise CompletionError("owned branch remains")
        else:
            current = inventory(target["repository"])["worktrees"]
            if any(item.startswith("worktree " + str(path(target["path"])) + "\n") for item in current) or os.path.lexists(target["path"]):
                raise CompletionError("owned worktree remains")
        return {"absent": True}
    if kind == "process_absent":
        fields(target, ("pid", "identity")); fields(expected, ())
        text(target["identity"])
        actual = process_identity(target["pid"])
        if actual is not None:
            pattern = r"^[A-Za-z]{3} [A-Za-z]{3} [ 0-9]{2} [0-9:]{8} [0-9]{4}\b"
            previous, current = re.match(pattern, target["identity"]), re.match(pattern, actual)
            if previous is None or current is None:
                raise CompletionError("process start identity is unverified")
            if previous[0] == current[0]:
                # exec can change argv while the same owned process is alive.
                raise CompletionError("owned process remains or changed executable; PID reuse not established")
        return {"absent": True, "pid_reused": actual is not None}
    if kind == "http_json":
        fields(target, ("url", "revision_field", "health_field"))
        http_expectation(expected)
        url = urlsplit(text(target["url"]))
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.fragment:
            raise CompletionError("expected an owner-bound HTTP endpoint without credentials")
        request = Request(target["url"], headers={"Cache-Control": "no-cache", "Accept": "application/json"}, method="GET")
        handlers = [NoRedirect, ProxyHandler({})]
        if url.scheme == "https":
            ca = ssl.get_default_verify_paths().openssl_cafile
            if not ca or not Path(ca).is_file(): raise CompletionError("fixed HTTPS trust source unavailable")
            handlers.append(HTTPSHandler(context=ssl.create_default_context(cafile=ca)))
        with build_opener(*handlers).open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise CompletionError("HTTP observation exceeded limit")
        value = decode(raw)
        if not isinstance(value, dict):
            raise CompletionError("HTTP observation must be an object")
        revision_key, health_key = text(target["revision_field"]), text(target["health_field"])
        if revision_key not in value or health_key not in value:
            raise CompletionError("running revision or health field missing")
        actual = {"revision": value[revision_key], "health": value[health_key]}
        if actual != expected or type(actual["health"]) is not type(expected["health"]):
            raise CompletionError("running revision or health differs")
        return actual
    if kind == "git_source":
        validate_source_targets([check])
        fields(expected, ("local_revision", "remote_revision", "files"), ("retained_branch",))
        main, remote = text(target["main"]), text(target["remote"])
        repo = target["repository"]
        local = git(repo, "rev-parse", "refs/heads/" + main).decode().strip()
        retained = expected.get("retained_branch")
        if "retained_branch" in expected:
            fields(retained, ("name", "owner", "basis"))

        def checkout():
            branch = git(repo, "symbolic-ref", "--short", "HEAD").decode().strip()
            if retained is None:
                if branch != main:
                    raise CompletionError("working path has not returned to main")
            else:
                fields(retained, ("name", "owner", "basis"))
                name = text(retained["name"]); text(retained["owner"]); control_reference(retained["basis"])
                validate_ref_observer("ref_absent", "refs/heads/" + name)
                if name == main or branch != name or git(repo, "rev-parse", "HEAD").decode().strip() != local:
                    raise CompletionError("retained foreign checkout must name the current non-main branch at reviewed main")

        checkout()
        remote_oid = remote_ref(repo, remote, "refs/heads/" + main, target["remote_binding"], github_reader=github_reader)
        if remote_oid is None:
            raise CompletionError("remote main could not be observed")
        if (local, remote_oid) != (expected["local_revision"], expected["remote_revision"]):
            raise CompletionError("main revision changed or was not integrated")
        if not target["files"] or set(target["files"]) != set(expected["files"]):
            raise CompletionError("reviewed file coverage differs")
        for filename, wanted in expected["files"].items():
            if wanted is None:
                if preserved and filename in preserved:
                    raise CompletionError("cannot delete a file with preserved foreign regions")
                for revision in (local, remote_oid):
                    if git_source_present(repo, revision, filename):
                        raise CompletionError("reviewed source deletion is not preserved in both main revisions")
                if os.path.lexists(path(repo) / filename):
                    raise CompletionError("reviewed deleted source reappeared")
                continue
            wanted = digest(wanted)
            for revision in (local, remote_oid):
                if git_source_sha(repo, revision, filename) != wanted:
                    raise CompletionError("reviewed source bytes are not preserved in both main revisions")
            working = wanted
            if preserved and filename in preserved:
                proof = preserved[filename]
                published = git(repo, "show", "--no-ext-diff", "--no-textconv", local + ":" + filename)
                working = sha(preserved_source_bytes(published, proof["working"]))
                rows = git(repo, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", filename).decode().split("\0")
                mode, indexed = index_source_bytes(repo, [row.split("\t", 1)[0] for row in rows if row])
                if mode != proof["mode"] or sha(indexed) != sha(preserved_source_bytes(published, proof["index"])):
                    raise CompletionError("preserved source index differs from publication and retained staging")
            if working_source_sha(path(repo) / filename) != working:
                raise CompletionError("working source bytes differ from integrated source")
        checkout()
        return {"local_revision": local, "remote_revision": remote_oid, **({"retained_branch": retained["name"]} if retained else {})}
    raise CompletionError("unsupported observer")


def exception_view(result):
    """Share classifications while retaining exact, independently reviewed keys."""
    inline = result["exceptions"]
    if not isinstance(inline, dict):
        raise CompletionError("exceptions must be an object")

    def classification(value):
        fields(value, ("owner", "reason", "scope", "removal_condition", "basis"))
        for key in ("owner", "reason", "scope", "removal_condition"):
            text(value[key])
        control_refs(value["basis"])

    for value in inline.values():
        classification(value)
    groups = result.get("exception_groups", [])
    if not isinstance(groups, list):
        raise CompletionError("exception groups must be a list")
    merged = dict(inline)
    for group in groups:
        fields(group, ("items", "classification"))
        items = group["items"]
        if not isinstance(items, list) or not items:
            raise CompletionError("exception group needs nonempty explicit resource keys")
        classification(group["classification"])
        for key in items:
            text(key)
            if key in merged:
                raise CompletionError("duplicate exception key")
            merged[key] = group["classification"]
    return merged


def reservation_resolutions(scope, state):
    """Reviewed pre-dispatch denials do not erase or invent resource handles."""
    if "reservation_resolutions" not in state:
        return {}
    rows = state["reservation_resolutions"]
    if not scope or not isinstance(rows, list) or not rows:
        raise CompletionError("reservation resolutions require a frozen scope and nonempty history")
    resources = {resource["id"]: resource for resource in state["resources"]}
    if len(resources) != len(state["resources"]):
        raise CompletionError("duplicate accumulated resource identity")
    scope_digests = {state["scope"]["sha256"],
                     *(step["scope"]["sha256"] for step in state.get("scope_history", []))}
    resolved = {}
    for row in rows:
        fields(row, ("id", "evidence", "review"))
        key = text(row["id"])
        resource = resources.get(key)
        if key in resolved or resource is None or resource["kind"] != "reserved" or resource["target"] != {}:
            raise CompletionError("resolution must retain one unique original reservation")
        fields(resource, ("id", "kind", "target", "basis"))
        evidence = read_control(row["evidence"])
        fields(evidence, ("task_id", "session_id", "request_digest", "scope_sha256", "resource",
                          "previous_state_sha256", "disposition", "dispatch_status", "created",
                          "source_tool", "source_call_id", "source", "reason"))
        if ((evidence["task_id"], evidence["session_id"], evidence["request_digest"])
                != (scope["task_id"], scope["session_id"], scope["request_digest"])
                or evidence["scope_sha256"] not in scope_digests
                or canonical(evidence["resource"]) != canonical(resource)):
            raise CompletionError("resolution differs from the original task or reservation")
        if (evidence["disposition"] != "not_created"
                or evidence["dispatch_status"] != "rejected_before_dispatch" or evidence["created"] is not False):
            raise CompletionError("only proven pre-dispatch rejection can resolve a reservation")
        for name in ("source_tool", "source_call_id", "reason"):
            text(evidence[name])
        digest(evidence["previous_state_sha256"])
        control_reference(evidence["source"])
        control_reference(resource["basis"])
        expected = {"scope_sha256": evidence["scope_sha256"],
                    "evidence_sha256": row["evidence"]["sha256"],
                    "resource_sha256": sha(canonical(resource)),
                    "previous_state_sha256": evidence["previous_state_sha256"], "status": "No Findings"}
        if read_control(row["review"]) != expected:
            raise CompletionError("resolution requires review of the exact reservation and denial")
        resolved[key] = {"disposition": "not_created", "evidence_sha256": row["evidence"]["sha256"],
                         "source_sha256": evidence["source"]["sha256"]}
    return resolved


def final_review_fields(scope_ref, scope, state, result_sha, review_path, *, fresh_inventory=False, stopped=False):
    expected = {"scope_sha256": scope_ref["sha256"], "result_sha256": result_sha, "status": "No Findings"}
    if "scope_history" in state:
        expected["scope_history_sha256"] = sha(canonical(scope_history(scope_ref, state)))
    if "reservation_resolutions" in state:
        reservation_resolutions(scope, state)
        expected["reservation_resolutions_sha256"] = sha(canonical(state["reservation_resolutions"]))
    for name in RECOVERY_BINDINGS:
        if name in state:
            expected[name + "_sha256"] = state[name]["evidence"]["sha256"]
    if "record_root" in scope:
        expected["record_inventory_sha256"] = (reviewed_record_inventory(scope["record_root"], review_path)
            if fresh_inventory else checked_record_inventory(scope, state, review_path))
    if stopped:
        expected["disposition"] = "stopped"
    return expected


def check_scope(scope_ref, result_path, *, state_path=None, **options):
    if state_path is not None:
        with bound_state(state_path):
            return _check_scope(scope_ref, result_path, **options)
    return _check_scope(scope_ref, result_path, **options)


def _check_scope(scope_ref, result_path, *, task_id=None, request_digest=None, review_ref=None, final_review_ref=None,
                 workspace=None, stopped=False, report=False, waiting_probe=False):
    started = time.monotonic()
    scope = read_control(scope_ref)
    location = state_location(scope)
    state_raw = raw_file(location)
    state = decode(state_raw)
    fields(state, STATE_FIELDS, STATE_OPTIONAL)
    validate_state_identity(scope, state, location)
    if (state["task_id"], state["intent"], state["scope"]) != (scope["task_id"], "closure", scope_ref):
        raise CompletionError("current resource pointer differs from frozen task")
    scope, resources = filesystem_view(scope_ref, scope, state)
    history = scope_history(scope_ref, state)
    resolved = reservation_resolutions(scope, state)
    protect_bound_records(scope, state, location, resources, observing=True)
    recovery = owner_recovery(scope_ref, scope, state["owner_recovery"], state=state) if "owner_recovery" in state else None
    checks = validate_scope(scope, recovery, resources=resources)
    preservation_paths = {}
    preserved = carried_source_preservation(scope_ref, scope, state, history, observed_paths=preservation_paths)
    if workspace is not None and scope["environment"]["workspace"] != str(path(workspace)):
        raise CompletionError("observer workspace differs from host")
    if task_id is not None and scope["task_id"] != task_id:
        raise CompletionError("task identity differs from host")
    if request_digest is not None and scope["request_digest"] != request_digest:
        raise CompletionError("original request differs from host")
    result_raw = control_bytes(result_path)
    result = decode(result_raw)
    fields(result, ("scope_sha256", "checks", "exceptions"), ("owner_updates", "exception_groups"))
    if not isinstance(result["checks"], dict) or result["scope_sha256"] != scope_ref["sha256"] or set(result["checks"]) != set(checks):
        raise CompletionError("final result changed or omitted fixed obligations")
    planned = {(ref["original"]["repository"], ref["original"]["file"])
               for ref in scope["owners"] if "original" in ref}
    for key, definition in checks.items():
        if definition["kind"] == "git_source":
            expected = result["checks"][key]
            fields(expected, ("local_revision", "remote_revision", "files"), ("retained_branch",))
            if not isinstance(expected["files"], dict):
                raise CompletionError("source files must be exact path expectations")
            if any(wanted is None and (definition["target"]["repository"], filename) not in planned
                   for filename, wanted in expected["files"].items()):
                raise CompletionError("source deletion was not declared as a planned owner edit")
    current_owners(scope["owners"], result.get("owner_updates", {}), recovery)
    if waiting_probe:
        if stopped or state["outcome"] != "waiting":
            raise CompletionError("read-only readiness probe requires a waiting task")
    elif stopped:
        if state["outcome"] not in {"blocked", "cancelled"}:
            raise CompletionError("terminal release requires blocked/cancelled, not waiting/completed")
        reference(state.get("status_basis"))
    elif state["outcome"] != "working":
        raise CompletionError("task is waiting or stopped, not completed")
    selected_review = control_reference(review_ref if review_ref is not None else state["review"])
    reviewed = read_control(selected_review)
    last_step = history[-1] if history else {}
    if reviewed != scope_review_value(scope_ref, last_step.get("owner_recovery"),
                                      last_step.get("source_preservation")):
        raise CompletionError("scope review does not cover these exact scope bytes")
    selected_final = control_reference(final_review_ref if final_review_ref is not None else state["final_review"])
    reviewed_final = read_control(selected_final)
    expected_review = final_review_fields(scope_ref, scope, state, sha(result_raw), selected_final["path"], stopped=stopped)
    if reviewed_final != expected_review:
        raise CompletionError("final review does not cover these exact expectations and exceptions")
    failures, observed = [], {}
    github_reader = github_read_batch()

    def inspect(item):
        key, definition, wanted = item
        if stopped and definition["kind"] not in CLEANUP_KINDS:
            return key, {"unfulfilled": True, "reason": "terminal stop; original goal is not claimed complete"}, None
        try:
            options = ({"owners": scope["owners"], "recovery": recovery, "record_root": scope.get("record_root")}
                       if definition["kind"] == "improvement" else {})
            if definition["kind"] == "git_source" and definition["target"]["remote_binding"]["kind"] == "github":
                options["github_reader"] = github_reader
            if key in preserved:
                options["preserved"] = preserved[key]
            return key, observe(definition, wanted, **options), None
        except (CompletionError, OSError, ValueError, URLError, subprocess.TimeoutExpired) as exc:
            return key, None, str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for key, observation, failure in contextual_map(pool, inspect, [(key, value, result["checks"][key]) for key, value in checks.items()]):
            if failure:
                failures.append({"id": key, "reason": failure})
            else:
                observed[key] = observation
    if not isinstance(resources, list):
        raise CompletionError("expected accumulated resource list")
    if len({resource.get("id") for resource in resources if isinstance(resource, dict)}) != len(resources):
        raise CompletionError("duplicate accumulated resource identity")
    for resource in resources:
        fields(resource, ("id", "kind", "target", "basis"))
        try:
            control_reference(resource["basis"])
            if resource["id"] in resolved:
                observed["resource:" + resource["id"]] = resolved[resource["id"]]
                continue
            if resource["kind"] not in CLEANUP_KINDS:
                raise CompletionError("unresolved reservation or unsupported host resource observation")
            observe(resource, {})
        except (CompletionError, OSError, subprocess.TimeoutExpired) as exc:
            failures.append({"id": "resource:" + resource["id"], "reason": str(exc)})
    exceptions = exception_view(result)
    unclassified = []
    for repo, before in scope["baseline"]["repositories"].items():
        after = inventory(repo)
        mains = set() if stopped else canonical_main_refs(repo, before, after, checks.values())
        if after["identity"] != before["identity"]:
            raise CompletionError("repository identity changed during task")
        for name in before["refs"].keys() | after["refs"].keys():
            symbolic_changed = ("symbolic_refs" in before
                                and before["symbolic_refs"].get(name) != after["symbolic_refs"].get(name))
            if name not in mains and (before["refs"].get(name) != after["refs"].get(name) or symbolic_changed):
                unclassified.append("git:" + repo + ":ref:" + name)
        for name in ("worktrees", "dirty", "stash"):
            values = (lambda v: {line.splitlines()[0] for line in v if line.startswith("worktree ")}) if name == "worktrees" else set
            for item in values(after[name]) ^ values(before[name]):
                if item:
                    unclassified.append("git:" + repo + ":" + name + ":" + item)
        for filename in before["dirty_bytes"].keys() | after["dirty_bytes"].keys():
            if before["dirty_bytes"].get(filename) != after["dirty_bytes"].get(filename):
                unclassified.append("git:" + repo + ":content:" + filename)
    for root, before in scope["baseline"]["artifact_roots"].items():
        after = tree(root)
        for item in before.keys() | after.keys():
            if before.get(item) != after.get(item):
                unclassified.append("path:" + item)
    # Re-observe source after all other checks: main/remote changes seen inside
    # this inspection are never hidden by the expected main inventory exception.
    github_reader = github_read_batch()
    for key, definition in checks.items():
        if (definition["kind"] in {"git_source", "improvement"}
                or definition["kind"] == "evidence" and "assertions" in definition["target"]) and not stopped:
            _, _, failure = inspect((key, definition, result["checks"][key]))
            if failure:
                label = "source" if definition["kind"] == "git_source" else definition["kind"]
                failures.append({"id": key, "reason": "final " + label + " observation: " + failure})
    if not stopped and not failures:
        try:
            verify_product_scope(scope)
        except (OSError, ValueError, ImportError, KeyError, TypeError) as exc:
            failures.append({"id": "product", "reason": str(exc)})
        try:
            installation = observe_installation_update(checks, result["checks"], scope["baseline"]["repositories"], preserved)
            if installation is not None:
                observed["installation:llm-work"] = installation
        except (CompletionError, OSError, ValueError, ImportError) as exc:
            failures.append({"id": "installation:llm-work", "reason": str(exc)})
    for item in unclassified:
        if item not in exceptions:
            failures.append({"id": item, "reason": "new remaining resource has no current owner classification"})
    # Recheck immutable inputs and accumulated handles after observations.
    protect_bound_records(scope, state, location, resources, observing=True)
    filesystem_scope(scope_ref, read_control(scope_ref), state)
    control_reference(scope_ref); control_reference(scope["request"])
    if recovery: owner_recovery(scope_ref, scope, state["owner_recovery"], state=state)
    if preserved:
        carried_source_preservation(scope_ref, scope, state, scope_history(scope_ref, state),
                                    observed_paths=preservation_paths)
    current_owners(scope["owners"], result.get("owner_updates", {}), recovery); control_reference(selected_review)
    control_reference(selected_final)
    if "record_root" in scope and expected_review["record_inventory_sha256"] != checked_record_inventory(scope, state, selected_final["path"]):
        raise CompletionError("task records changed during inspection")
    exception_view(result)
    if scope["environment"] != scope_environment(scope, resources):
        raise CompletionError("observer environment changed during inspection")
    if control_bytes(result_path) != result_raw or raw_file(location) != state_raw:
        raise CompletionError("completion input or accumulated resources changed during inspection")
    if stopped: reference(state["status_basis"])
    answer = {"complete": not failures and not stopped and not waiting_probe, "stopped": stopped and not failures,
            "task_id": scope["task_id"], "scope_sha256": scope_ref["sha256"],
            "checked_at": datetime.now(timezone.utc).isoformat(), "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            "observed": observed, "failures": failures, "exceptions": result["exceptions"],
            "resource_state": {"path": location, "sha256": sha(state_raw)},
            "owner_paths": [ref["path"] for ref in scope["owners"]],
            "assurance": "mechanical observations; scope, consent, quality and reviewer independence remain owner judgments"}
    if "exception_groups" in result:
        answer["exception_groups"] = result["exception_groups"]
    if report:
        answer.update(categories=scope["categories"], expectations=result["checks"],
                      result={"path": str(path(result_path)), "sha256": sha(result_raw)},
                      scope_review=selected_review, final_review=selected_final)
    if preserved: answer["source_preservation_sha256"] = state["source_preservation"]["evidence"]["sha256"]
    return answer


def write_new(filename, value):
    filename = path(filename)
    with filename.open("xb") as stream:
        os.chmod(filename, 0o600)
        stream.write(canonical(value) + b"\n")
    return {"path": str(filename), "sha256": sha(raw_file(str(filename)))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    begin = sub.add_parser("prepare", help="capture beginning observations before implementation; independent review freezes the output")
    begin.add_argument("--seed", required=True); begin.add_argument("--output", required=True)
    draft = sub.add_parser("draft", help="collect candidate expectations; independent final review is still required")
    draft.add_argument("--scope"); draft.add_argument("--sha256"); draft.add_argument("--state")
    draft.add_argument("--output", required=True)
    draft.add_argument("--expectations", help="JSON with exactly the owner-selected HTTP check IDs and revision/health expectations")
    check = sub.add_parser("check", help="observe exact fixed obligations without executing input commands")
    check.add_argument("--scope"); check.add_argument("--sha256"); check.add_argument("--state")
    check.add_argument("--result", required=True)
    check.add_argument("--stopped", action="store_true", help="verify terminal resource release; never marks the goal complete")
    check.add_argument("--task-id"); check.add_argument("--request-digest"); check.add_argument("--workspace")
    check.add_argument("--review"); check.add_argument("--review-sha256")
    check.add_argument("--final-review"); check.add_argument("--final-review-sha256")
    args = parser.parse_args(argv)
    try:
        if args.command != "prepare":
            if args.state:
                with bound_state(args.state) as state:
                    if args.scope and {"path": args.scope, "sha256": args.sha256} != state["scope"]:
                        raise CompletionError("explicit scope differs from the bound task")
                    args.scope, args.sha256 = state["scope"]["path"], state["scope"]["sha256"]
            elif not args.scope or not args.sha256:
                raise CompletionError("provide --state or exact --scope/--sha256")
        if args.command == "prepare":
            answer = write_new(args.output, prepare(decode(raw_file(args.seed))))
        elif args.command == "draft":
            value = draft_result({"path": args.scope, "sha256": args.sha256},
                                 decode(raw_file(args.expectations)) if args.expectations else None, state_path=args.state)
            answer = {**write_new(args.output, value), "review_required": True}
        else:
            answer = check_scope({"path": args.scope, "sha256": args.sha256}, args.result,
                                 state_path=args.state, task_id=args.task_id, request_digest=args.request_digest, workspace=args.workspace, stopped=args.stopped,
                                 review_ref={"path": args.review, "sha256": args.review_sha256} if args.review else None,
                                 final_review_ref={"path": args.final_review, "sha256": args.final_review_sha256} if args.final_review else None)
        print(canonical(answer).decode())
        return 0 if answer.get("complete", True) or answer.get("stopped") else 2
    except (CompletionError, OSError, ValueError, URLError, subprocess.TimeoutExpired) as exc:
        print(canonical({"complete": False, "error": str(exc)}).decode())
        return 2


if __name__ == "__main__":
    sys.exit(main())
