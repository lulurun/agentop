"""Sessions started before the hook moved to agentop/core/ still run it from here."""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).parent / "core" / "status" / "signal_hook.py"), run_name="__main__")
