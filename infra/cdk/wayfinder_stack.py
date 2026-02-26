import os
from constructs import Construct
from aws_cdk import (
    Stack,
    Duration,
    RemovalPolicy,
    aws_lambda as _lambda,
    aws_apigateway as apigw,
    aws_dynamodb as ddb,
    aws_iam as iam,
)

class WayfinderStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        aws_region = (
            self.node.try_get_context("awsRegion")
            or os.getenv("AWS_REGION")
            or os.getenv("CDK_DEFAULT_REGION")
            or "us-west-2"
        )
        bedrock_region = (
            self.node.try_get_context("bedrockRegion")
            or os.getenv("BEDROCK_REGION")
            or aws_region
        )
        bedrock_model_id = (
            self.node.try_get_context("bedrockModelId")
            or os.getenv("BEDROCK_MODEL_ID")
        )
        if not bedrock_model_id:
            raise ValueError(
                "Missing Bedrock model ID. Pass -c bedrockModelId=... or set BEDROCK_MODEL_ID."
            )

        # ---- DynamoDB tables ----
        chat_table = ddb.Table(
            self, "WayfinderChats",
            table_name="WayfinderChats",
            partition_key=ddb.Attribute(name="session_id", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="ts", type=ddb.AttributeType.NUMBER),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        summary_table = ddb.Table(
            self, "WayfinderSummaries",
            table_name="WayfinderSummaries",
            partition_key=ddb.Attribute(name="session_id", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        state_table = ddb.Table(
            self, "WayfinderSessionState",
            table_name="WayfinderSessionState",
            partition_key=ddb.Attribute(name="session_id", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        faq_table = ddb.Table(
            self, "WayfinderFAQCounts",
            table_name="WayfinderFAQCounts",
            partition_key=ddb.Attribute(name="faq_key", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        analytics_table = ddb.Table(
            self, "WayfinderLocationProcedureCounts",
            table_name="WayfinderLocationProcedureCounts",
            partition_key=ddb.Attribute(name="pk", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="sk", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ---- Lambda ----
        fn = _lambda.Function(
            self, "WayfinderHandler",
            function_name="smiletrain-wayfinder",
            runtime=_lambda.Runtime.PYTHON_3_11,
            handler="app.lambda_handler",     # app.py -> lambda_handler
            code=_lambda.Code.from_asset("../../backend/lambda"),
            timeout=Duration.seconds(20),
            memory_size=512,
            environment={
                "CHAT_TABLE": chat_table.table_name,
                "SUMMARY_TABLE": summary_table.table_name,
                "STATE_TABLE": state_table.table_name,
                "FAQ_TABLE": faq_table.table_name,
                "ANALYTICS_TABLE": analytics_table.table_name,
                "DDB_REGION": aws_region,

                "BEDROCK_REGION": bedrock_region,
                "BEDROCK_MODEL_ID": bedrock_model_id,

                "PARTNERS_URL": "https://smiletrainexpress.org/static-files/json/STX_Active_Partners.json",
                "PARTNERS_CACHE_TTL_SECONDS": "21600",
            },
        )

        # DDB permissions
        chat_table.grant_read_write_data(fn)
        summary_table.grant_read_write_data(fn)
        state_table.grant_read_write_data(fn)
        faq_table.grant_read_write_data(fn)
        analytics_table.grant_read_write_data(fn)

        # Bedrock invoke permission (broad). Tighten if you know the exact model ARN(s).
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=["*"],
        ))

        # ---- API Gateway ----
        api = apigw.RestApi(
            self, "WayfinderApi",
            rest_api_name="WayfinderApi",
            default_cors_preflight_options=apigw.CorsOptions(
                allow_origins=apigw.Cors.ALL_ORIGINS,
                allow_methods=["OPTIONS", "POST"],
                allow_headers=["*"],
            ),
        )

        chat = api.root.add_resource("chat")
        chat.add_method("POST", apigw.LambdaIntegration(fn))