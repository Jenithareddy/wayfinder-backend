import os
import aws_cdk as cdk
from wayfinder_stack import WayfinderStack

app = cdk.App()
deploy_region = (
    app.node.try_get_context("awsRegion")
    or os.getenv("AWS_REGION")
    or os.getenv("CDK_DEFAULT_REGION")
)
WayfinderStack(
    app,
    "SmileTrainWayfinderStack",
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"),
        region=deploy_region,
    ),
)
app.synth()