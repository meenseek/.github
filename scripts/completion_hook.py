"""Stable hook command. Standalone completion also works without operations."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
_adapter = Path(__file__).resolve().with_name("completion_adapter.py")
_ops = _adapter.parents[2] / "operations"
_state = _ops / ".state"
_installed = any((_state / name).exists() for name in (
    "ledger-runtime.json", "llm-work/enabled.json", "local-observation/llm-work/enabled.json",
    "observation-location"))
if __name__ == "__main__" and sys.argv[1:2] in (["hook"], ["recover-ledger"]) and _installed:
    sys.path.insert(0, str(_ops))
    import ledger_runtime
    ledger_runtime.dispatch(globals(), _adapter.name, installed=True)
else:
    exec(compile(_adapter.read_bytes(), str(_adapter), "exec"), globals())
