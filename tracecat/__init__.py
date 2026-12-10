"""Tracecat is open source AI automation platform for mission critical workflows."""

import os

# LiteLLM reads this on every model map load. The bundled map keeps model facts
# fixed per release, whatever the deployment sets.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"

__version__ = "1.0.0"
__pep440_version__ = "1.0.0"
