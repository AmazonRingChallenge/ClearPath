#!/usr/bin/env python3
import os

import aws_cdk as cdk

from clearpath_infra.stack import ClearPathStack

app = cdk.App()
stage = app.node.try_get_context("stage") or "staging"
ClearPathStack(
    app,
    f"ClearPath-{stage}",
    stage=stage,
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
    ),
)
cdk.Tags.of(app).add("project", "clearpath")
cdk.Tags.of(app).add("stage", stage)
app.synth()
