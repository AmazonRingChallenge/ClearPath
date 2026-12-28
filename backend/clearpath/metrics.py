"""Numbers CloudWatch can raise an alarm on (infra/ sets the alarms, docs/OPERATIONS.md explains them).

A line of JSON in this format becomes a metric without another request or permission. Never put
an account id in one: only what happened, and how often.
"""

from __future__ import annotations

import json
import os
import time

NAMESPACE = "ClearPath"


def count(name: str, number: int = 1) -> None:
    if not os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return
    stage = os.environ.get("CLEARPATH_STAGE", "local")
    about = {"Namespace": NAMESPACE, "Dimensions": [["Stage"]], "Metrics": [{"Name": name, "Unit": "Count"}]}
    line = {"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [about]}, "Stage": stage, name: number}
    print(json.dumps(line), flush=True)
