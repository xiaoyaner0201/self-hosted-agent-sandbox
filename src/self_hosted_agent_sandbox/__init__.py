"""self-hosted-agent-sandbox: disposable gVisor sandboxes for AI coding agents on your own k3s."""
from .core import Allocation, PullBackError, Queued, ReleaseError, Sandbox
from .spec import AdmissionTimeout, Mount, SandboxSpec

__all__ = ["AdmissionTimeout", "Allocation", "Mount", "PullBackError", "Queued", "ReleaseError", "Sandbox",
           "SandboxSpec", "__version__"]
__version__ = "0.5.0rc2"
