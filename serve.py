# Copyright 2026 Dao Sy Duy Minh
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""WebSocket entry point: serves harness.solve for each PLE task."""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
