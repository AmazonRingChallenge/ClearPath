"""ClearPath AWS stack.

  HTTP API Gateway -> API Lambda (FastAPI)  -> DynamoDB (tokens, dedupe, locks)
                                            -> SQS events queue -> Worker Lambda -> S3 (camera images)
  EventBridge (every 15 minutes) -> Worker Lambda (reminders: bedtime check, weekly summary, family turns)
  EventBridge (daily) -> Refresh Lambda -> SQS, one message per linked account -> Worker Lambda
  Secrets Manager: Ring client id / client secret / HMAC signing key (values set by hand)
  CloudWatch alarms -> SNS -> email (monitoring.py)

What can't be worked out here comes from the command line, as -c name=value:

  baseUrl       the site's public address, without which there are no alerts or reminders
  emailFrom     the address to send from, verified in SES
  alarmEmail    who hears about problems and costs
  supportEmail, operator, policyDate
                for the privacy policy, terms and support pages (legal.py)

A production stack needs all of them.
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

from .monitoring import Monitoring

FROM_OUTSIDE = ("baseUrl", "emailFrom", "alarmEmail", "supportEmail", "operator", "policyDate")

WORKER_SECONDS = 120

BUILD_DIR = Path(__file__).resolve().parents[2] / "backend" / "dist"


class ClearPathStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        is_prod = stage == "prod"
        removal = RemovalPolicy.RETAIN if is_prod else RemovalPolicy.DESTROY

        if not (BUILD_DIR / "clearpath").is_dir():
            raise SystemExit("backend/dist is missing. Run scripts/build_lambda.sh before cdk synth or deploy.")

        given = {name: self.node.try_get_context(name) for name in FROM_OUTSIDE}
        if is_prod and (missing := [name for name, value in given.items() if not value]):
            raise SystemExit(f"A production stack also needs {', '.join(f'-c {name}=...' for name in missing)}")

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
            deletion_protection=is_prod,
            global_secondary_indexes=[
                dynamodb.GlobalSecondaryIndexPropsV2(
                    index_name="StatusIndex",
                    partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
                )
            ],
        )

        # Camera images are sensitive: private, encrypted, and deleted after a week. The rule leaves
        # out reference/, which holds the pictures the resident approved. deletions/ is proof of
        # deletions, kept as long as in the table. No versioning: deleted pictures would stay.
        images = s3.Bucket(
            self,
            "Images",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[
                s3.LifecycleRule(prefix="images/", expiration=Duration.days(7)),
                s3.LifecycleRule(prefix="deletions/", expiration=Duration.days(730)),
            ],
            removal_policy=removal,
            auto_delete_objects=not is_prod,
        )

        dlq = sqs.Queue(
            self,
            "EventsDlq",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        events_queue = sqs.Queue(
            self,
            "EventsQueue",
            visibility_timeout=Duration.seconds(6 * WORKER_SECONDS),  # as AWS advises, so nothing is handled twice at once
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=5, queue=dlq),
        )

        # ── Lambdas ──
        code = lambda_.Code.from_asset(str(BUILD_DIR))
        env = {
            "CLEARPATH_STAGE": stage,
            "CLEARPATH_TABLE": table.table_name,
            "CLEARPATH_EVENTS_QUEUE_URL": events_queue.queue_url,
        }
        if given["baseUrl"]:
            env["CLEARPATH_BASE_URL"] = given["baseUrl"]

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
        worker_fn = fn("Worker", "worker_handler", timeout=WORKER_SECONDS)
        refresh_fn = fn("Refresh", "refresh_handler", timeout=120, memory=256)

        # ── Who may do what: only what the code does. A new kind of call needs a line here. ──
        for f in (api_fn, worker_fn):
            table.grant(
                f,
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
                "dynamodb:Query",
                "dynamodb:BatchWriteItem",
            )
            ring_secret.grant_read(f)
            f.add_environment("RING_SECRET_ARN", ring_secret.secret_arn)
            f.add_environment("CLEARPATH_IMAGES_BUCKET", images.bucket_name)
        # The refresh job only reads the list of accounts and puts work on the queue.
        refresh_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["dynamodb:Query"], resources=[f"{table.table_arn}/index/StatusIndex"])
        )
        for f in (api_fn, worker_fn, refresh_fn):
            events_queue.grant_send_messages(f)

        def on_images(f: lambda_.Function, prefix: str, *actions: str) -> None:
            f.add_to_role_policy(
                iam.PolicyStatement(actions=[f"s3:{a}" for a in actions], resources=[images.arn_for_objects(f"{prefix}/*")])
            )

        on_images(api_fn, "images", "GetObject", "DeleteObject")
        on_images(api_fn, "reference", "GetObject", "PutObject", "DeleteObject")
        on_images(worker_fn, "images", "GetObject", "PutObject", "DeleteObject")
        on_images(worker_fn, "reference", "GetObject", "DeleteObject")
        for f in (api_fn, worker_fn):
            on_images(f, "deletions", "PutObject")
            f.add_to_role_policy(iam.PolicyStatement(actions=["s3:ListBucket"], resources=[images.bucket_arn]))

        for name, value in {
            "CLEARPATH_SUPPORT_EMAIL": given["supportEmail"],
            "CLEARPATH_OPERATOR": given["operator"],
            "CLEARPATH_POLICY_DATE": given["policyDate"],
        }.items():
            if value:
                api_fn.add_environment(name, value)

        if email_from := given["emailFrom"]:
            for f in (api_fn, worker_fn):
                f.add_environment("CLEARPATH_EMAIL_FROM", email_from)
                f.add_to_role_policy(
                    iam.PolicyStatement(
                        actions=["ses:SendEmail"],
                        # In the SES sandbox the recipient's identity is checked too, so allow any
                        # identity in this account, but only when sending from our address.
                        resources=[self.format_arn(service="ses", resource="identity", resource_name="*")],
                        conditions={"StringEquals": {"ses:FromAddress": email_from}},
                    )
                )

        # The AI check, only with -c aiModel=us.anthropic.claude-haiku-5-5. "us." models answer from any of these regions.
        if ai_model := self.node.try_get_context("aiModel"):
            if not ai_model.startswith("us."):
                raise SystemExit("aiModel must start with us., because the privacy policy says pictures stay in the United States")
            for f in (api_fn, worker_fn):
                f.add_environment("CLEARPATH_AI_MODEL", ai_model)
            worker_fn.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["bedrock:InvokeModel"],
                    resources=[
                        self.format_arn(service="bedrock", resource="inference-profile", resource_name=ai_model),
                        *(
                            f"arn:aws:bedrock:{region}::foundation-model/{ai_model.removeprefix('us.')}"
                            for region in ("us-east-1", "us-east-2", "us-west-2")
                        ),
                    ],
                )
            )

        worker_fn.add_event_source(
            # One at a time, so that a slow picture doesn't hold up someone else's.
            sources.SqsEventSource(events_queue, batch_size=1, max_concurrency=10, report_batch_item_failures=True)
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

        # Far above normal use. The app has its own, tighter limits for each visitor (limits.py).
        stage_settings = api.default_stage.node.default_child
        stage_settings.default_route_settings = apigwv2.CfnStage.RouteSettingsProperty(
            throttling_rate_limit=50, throttling_burst_limit=100
        )

        Monitoring(
            self,
            "Monitoring",
            stage=stage,
            email=given["alarmEmail"],
            monthly_budget=float(self.node.try_get_context("monthlyBudget") or 25),
            functions={"Api": api_fn, "Worker": worker_fn, "Refresh": refresh_fn},
            refresh=refresh_fn,
            queue=events_queue,
            dlq=dlq,
            api=api,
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
