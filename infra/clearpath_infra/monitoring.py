"""Alarms: what should wake someone up. docs/OPERATIONS.md says what to do about each.

Without an email address the alarms still exist and show in CloudWatch, but nobody is told.
The numbers in the ClearPath namespace come from backend/clearpath/metrics.py.
"""

from __future__ import annotations

from aws_cdk import Duration
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as actions
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct

# How many in 15 minutes are too many.
TOO_MANY = {
    "EventsFailed": (5, "Events from Ring could not be handled"),
    "ChecksFailed": (3, "Pictures were saved but not compared with the route"),
    "AlertsNotSent": (1, "Someone was not told about a possible obstruction"),
    "RemindersFailed": (1, "Reminders for a home stopped with an error"),
    "RefreshFailed": (3, "Ring tokens could not be refreshed"),
    "DeletionsOverdue": (1, "A deletion has not finished after an hour"),
}


class Monitoring(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str,
        email: str | None,
        monthly_budget: float,
        functions: dict[str, lambda_.Function],
        refresh: lambda_.Function,
        queue: sqs.Queue,
        dlq: sqs.Queue,
        api: apigwv2.HttpApi,
    ) -> None:
        super().__init__(scope, construct_id)
        topic = sns.Topic(self, "Alarms", display_name=f"ClearPath {stage}", enforce_ssl=True)
        if email:
            topic.add_subscription(subscriptions.EmailSubscription(email))
        over = cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
        under = cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD

        def alarm(name: str, about: str, metric: cloudwatch.IMetric, threshold: float, *, silent: bool = False) -> None:
            """`silent` turns it round: the alarm is that too little happened, or nothing at all."""
            a = cloudwatch.Alarm(
                self,
                name,
                alarm_name=f"clearpath-{stage}-{name}",
                alarm_description=f"{about}. See docs/OPERATIONS.md.",
                metric=metric,
                threshold=threshold,
                evaluation_periods=1,
                comparison_operator=under if silent else over,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING
                if silent
                else cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            a.add_alarm_action(actions.SnsAction(topic))
            a.add_ok_action(actions.SnsAction(topic))

        soon, hour, day = Duration.minutes(5), Duration.hours(1), Duration.days(1)
        alarm("DeadLetters", "Events were given up on", dlq.metric_approximate_number_of_messages_visible(period=soon), 1)
        alarm(
            "QueueBehind",
            "Events have been waiting for half an hour",
            queue.metric_approximate_age_of_oldest_message(period=soon),
            1800,
        )
        for name, function in functions.items():
            alarm(f"{name}Errors", f"The {name} function crashed or timed out", function.metric_errors(period=soon), 1)
            alarm(f"{name}Throttles", f"The {name} function was held back by AWS", function.metric_throttles(period=soon), 1)
        alarm("ApiFailures", "ClearPath answered with server errors", api.metric_server_error(period=soon, statistic="Sum"), 3)

        def ours(name: str, period: Duration) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace="ClearPath", metric_name=name, dimensions_map={"Stage": stage}, statistic="Sum", period=period
            )

        for name, (count, about) in TOO_MANY.items():
            alarm(name, about, ours(name, Duration.minutes(15)), count)
        alarm("RemindersStopped", "The 15-minute timer has not run for an hour", ours("RemindersRun", hour), 1, silent=True)
        alarm(
            "RefreshStopped", "The daily refresh has not run for a day", refresh.metric_invocations(period=day), 1, silent=True
        )

        if email:
            subscriber = budgets.CfnBudget.SubscriberProperty(address=email, subscription_type="EMAIL")
            budgets.CfnBudget(
                self,
                "Budget",
                budget=budgets.CfnBudget.BudgetDataProperty(
                    budget_name=f"clearpath-{stage}",
                    budget_type="COST",
                    time_unit="MONTHLY",
                    budget_limit=budgets.CfnBudget.SpendProperty(amount=monthly_budget, unit="USD"),
                ),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            comparison_operator="GREATER_THAN", notification_type=kind, threshold=share
                        ),
                        subscribers=[subscriber],
                    )
                    for kind, share in (("ACTUAL", 80), ("FORECASTED", 100))
                ],
            )
