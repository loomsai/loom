"""Loom server: the control plane over ClickHouse."""

import os

__version__ = "1.4.1"

# ONNX Runtime reports usage to its vendor unless this is set before it loads
# (docs/architecture/security.md, "Outbound hosts").
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
