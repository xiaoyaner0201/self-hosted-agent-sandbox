"""Import shim for tests ported verbatim from a downstream adapter's suite.

Those tests import ``agent_sandbox_core.lean_sync`` (a Sandbox subclass that carried the sync fixes now
in this SDK), ``agent_sandbox_core.exec_output`` and the vendored ``core``. Here the same names point
at this SDK, so the ported ``check()`` cases run unchanged against ``self_hosted_agent_sandbox``.
Sandbox-sync knobs the old tests patch on the module (``PULL_MAX_BYTES``, ``PULL_TIMEOUT``, ...) live on
:mod:`self_hosted_agent_sandbox.core`; ``lean_sync`` below is that module itself.
"""
import os
import sys
import types

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from self_hosted_agent_sandbox import core  # noqa: E402
from self_hosted_agent_sandbox import exec_output  # noqa: E402

lean_sync = core  # PullBackError, PULL_* and task_dir_of are core names now
core.LeanSandbox = core.Sandbox  # the fixes the subclass carried are in Sandbox itself
pkg = types.ModuleType("agent_sandbox_core")
pkg.lean_sync, pkg.exec_output = lean_sync, exec_output
vendor = types.ModuleType("agent_sandbox_core._vendor")
vendor_as = types.ModuleType("agent_sandbox_core._vendor.agent_sandbox")
vendor_as.core = core
for name, mod in (("agent_sandbox_core", pkg), ("agent_sandbox_core.lean_sync", lean_sync),
                  ("agent_sandbox_core.exec_output", exec_output), ("agent_sandbox_core._vendor", vendor),
                  ("agent_sandbox_core._vendor.agent_sandbox", vendor_as),
                  ("agent_sandbox_core._vendor.agent_sandbox.core", core)):
    sys.modules[name] = mod
