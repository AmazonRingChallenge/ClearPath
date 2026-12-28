"""ClearPath AWS stack.

  HTTP API Gateway -> API Lambda (FastAPI)  -> DynamoDB (tokens, dedupe, locks)
                                            -> SQS events queue -> Worker Lambda -> S3 (camera images)
  EventBridge (every 15 minutes) -> Worker Lambda (reminders: bedtime check, weekly summary, family turns)
  EventBridge (daily) -> Refresh Lambda (keeps every linked account's tokens fresh)
  Secrets Manager: Ring client id / client secret / HMAC signing key (values set by hand)
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sqs as sqs
from constructs import Construct

BUILD_DIR = Path(__file__).resolve().parents[2] / "backend" / "dist"


class ClearPathStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        is_prod = stage == "prod"
        removal = RemovalPolicy.RETAIN if is_prod else RemovalPolicy.DESTROY

        if not (BUILD_DIR / "clearpath").is_dir():
            raise SystemExit("backend/dist is missing. Run scripts/build_lambda.sh before cdk synth or deploy.")

        # ── Secrets: created empty; set the real values once with the AWS CLI ──
        ring_secret = secretsmanager.Secret(
            self,
            "RingSecret",
            secret_name=f"clearpath/{stage}/ring",
            description="Ring app credentials: JSON with client_id, client_secret, hmac_signing_key",
            removal_policy=RemovalPolicy.RETAIN,  # the client secret can't be regenerated
        )

        # ── Data ──
        table = dynamodb.TableV2(
            self,
            "Table",
            table_name=f"clearpath-{stage}",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=is_prod,
                # Deleted accounts stay in the backup until it rolls over, so keep it short.
                recovery_period_in_days=7 if is_prod else None,
            ),
            encryption=dynamodb.TableEncryptionV2.aws_managed_key(),
            removal_policy=removal,
            global_secondary_indexes=[
                dynamodb.GlobalSecondaryIndexPropsV2(
                    index_name="StatusIndex",
                    partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
                )
            ],
        )

        # Camera images are sensitive: private, encrypted, and deleted after a week. The rule leaves
        # out reference/, which holds the pictures the resident approved.
        images = s3.Bucket(
            self,
            "Images",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(prefix="images/", expiration=Duration.days(7))],
            removal_policy=removal,
            auto_delete_objects=not is_prod,
        )

        dlq = sqs.Queue(
            self, "EventsDlq", retention_period=Duration.days(14), encryption=sqs.QueueEncryption.SQS_MANAGED
        )
        events_queue = sqs.Queue(
            self,
            "EventsQueue",
            visibility_timeout=Duration.seconds(180),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=5, queue=dlq),
        )

        # ── Lambdas ──
        code = lambda_.Code.from_asset(str(BUILD_DIR))
        env = {
            "CLEARPATH_STAGE": stage,
            "CLEARPATH_TABLE": table.table_name,
            "CLEARPATH_EVENTS_QUEUE_URL": events_queue.queue_url,
            "RING_SECRET_ARN": ring_secret.secret_arn,
        }

        def fn(name: str, handler: str, timeout: int, memory: int = 512) -> lambda_.Function:
            # Logs hold Ring account and device ids, so keep retention short.
            log_group = logs.LogGroup(
                self,
                f"{name}Logs",
                log_group_name=f"/clearpath/{stage}/{name.lower()}",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=RemovalPolicy.DESTROY,
            )
            return lambda_.Function(
                self,
                name,
                function_name=f"clearpath-{stage}-{name.lower()}",
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.X86_64,
                handler=f"clearpath.handlers.{handler}",
                code=code,
                timeout=Duration.seconds(timeout),
                memory_size=memory,
                environment=env,
                log_group=log_group,
                logging_format=lambda_.LoggingFormat.JSON,
            )

        api_fn = fn("Api", "api_handler", timeout=29, memory=1024)
        worker_fn = fn("Worker", "worker_handler", timeout=120)
        refresh_fn = fn("Refresh", "refresh_handler", timeout=300)

        for f in (api_fn, worker_fn, refresh_fn):
            table.grant_read_write_data(f)
            ring_secret.grant_read(f)
        events_queue.grant_send_messages(api_fn)
        for f in (api_fn, worker_fn):
            images.grant_read_write(f)
            f.add_environment("CLEARPATH_IMAGES_BUCKET", images.bucket_name)

        # Email needs an address verified in SES and the site's public address. Neither can be worked out
        # here: npx aws-cdk@2 deploy -c emailFrom=hello@example.com -c baseUrl=https://example.com
        email_from, base_url = self.node.try_get_context("emailFrom"), self.node.try_get_context("baseUrl")
        if email_from and base_url:
            for f in (api_fn, worker_fn):
                f.add_environment("CLEARPATH_EMAIL_FROM", email_from)
                f.add_environment("CLEARPATH_BASE_URL", base_url)
                f.add_to_role_policy(
                    iam.PolicyStatement(
                        actions=["ses:SendEmail"],
                        # In the SES sandbox the recipient's identity is checked too, so allow any
                        # identity in this account, but only when sending from our address.
                        resources=[self.format_arn(service="ses", resource="identity", resource_name="*")],
                        conditions={"StringEquals": {"ses:FromAddress": email_from}},
                    )
                )

        worker_fn.add_event_source(
            sources.SqsEventSource(events_queue, batch_size=10, report_batch_item_failures=True)
        )
        events.Rule(
            self,
            "DailyTokenRefresh",
            schedule=events.Schedule.rate(Duration.hours(24)),
            targets=[targets.LambdaFunction(refresh_fn)],
        )

        # Turns, bedtime checks and weekly summaries depend on the clock, not on a picture (reminders.py).
        events.Rule(
            self,
            "Reminders",
            schedule=events.Schedule.cron(minute="0/15"),
            targets=[
                targets.LambdaFunction(
                    worker_fn, event=events.RuleTargetInput.from_object({"clearpath": "reminders"}), retry_attempts=0
                )
            ],
        )

        # ── HTTP API ──
        api = apigwv2.HttpApi(
            self,
            "HttpApi",
            api_name=f"clearpath-{stage}",
            default_integration=integrations.HttpLambdaIntegration("ApiIntegration", api_fn),
        )

        # The four values for the Ring Developer Portal's Account linking form.
        base = api.api_endpoint
        CfnOutput(self, "AppHomepageUrl", value=f"{base}/", description="Ring portal: App Homepage URL")
        CfnOutput(self, "AccountLinkUrl", value=f"{base}/ring/link", description="Ring portal: Account Link URL")
        CfnOutput(self, "TokenExchangeUrl", value=f"{base}/oauth/token", description="Ring portal: Token Exchange URL")
        CfnOutput(self, "WebhookUrl", value=f"{base}/webhooks/ring", description="Ring portal: Webhook URL")
        CfnOutput(self, "RingSecretName", value=ring_secret.secret_name)
        CfnOutput(self, "ImagesBucketName", value=images.bucket_name)
        CfnOutput(self, "TableName", value=table.table_name)
