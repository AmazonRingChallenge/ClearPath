# Running ClearPath

What to look at when something goes wrong, and how to release, go back and restore. Names below use staging. In production, `staging` becomes `prod`.

## When an alarm arrives

The CDK stack makes these alarms and sends them to `alarmEmail` (`infra/clearpath_infra/monitoring.py`). The staging that was built by hand has none until you add them, see [Alarms by hand](#alarms-by-hand).

In **CloudWatch > Logs Insights**, pick the function's log group and run:

```
fields @timestamp, @message
| filter @message like /ERROR|WARNING|Task timed out/
| sort @timestamp desc
| limit 50
```

| Alarm | What it means | What to do |
|---|---|---|
| `DeadLetters` | An event failed 5 times and was put aside for 14 days | Find the error in the worker's log and fix it. Then SQS > the `-dlq` queue > **Start DLQ redrive**. If it's an account deletion, do this first of all: Ring requires it |
| `DeletionsOverdue` | A deletion hasn't finished after an hour | Search the worker's log for `a deletion has not finished` to get the reference, then for that reference. Redrive the dead-letter queue. Nothing about the person may stay |
| `QueueBehind` | Events wait more than 30 minutes | Look for `WorkerErrors` or `WorkerThrottles`. After Ring was down this clears by itself |
| `ApiErrors`, `ApiFailures` | Pages or Ring's calls fail | Open `<base>/readyz`. It says whether the table and the pictures can be reached. Then look at the api's log. If it began with a release, go back |
| `WorkerErrors`, `RefreshErrors` | A function crashed or ran out of time or memory | Its log. `Task timed out` or `Runtime exited` means time or memory |
| `...Throttles` | AWS held functions back | Service Quotas > Lambda > Concurrent executions. New AWS accounts can have a limit of 10. Ask for more |
| `EventsFailed` | Several events could not be handled | The worker's log, `event processing failed`. They are tried again, so this comes before `DeadLetters` |
| `ChecksFailed` | Pictures arrive but aren't compared, so nothing new is flagged. The app says "Not checked yet" | The worker's log, `route check failed` |
| `AlertsNotSent` | Someone wasn't told about a possible obstruction | The worker's log. SES > Account dashboard shows if sending is paused. The next picture tries again |
| `AiChecksFailed` (a number, no alarm) | The AI model gave no answer, so alerts went out without a second look | The worker's log, `no second opinion`. `AccessDenied` means the permission or the model access is missing |
| `RemindersFailed`, `RemindersStopped` | No bedtime checks, summaries or next family turns | EventBridge: is the 15-minute schedule enabled, with exactly the input `{"clearpath": "reminders"}`? |
| `RefreshFailed`, `RefreshStopped` | Ring's keys aren't being renewed. After about 30 days people would have to connect again | EventBridge: is the daily rule enabled? Is Ring down? Were the Ring credentials changed? |
| Budget email | Costs are above 80% of the monthly budget | Billing > Bills shows which service |

`/healthz` says only that the API runs. `/readyz` also checks the table and the bucket. For a warning when the whole site is unreachable, point any uptime service at `<base>/readyz`.

## Releasing

1. Merge into `main` once the checks are green.
2. Take the bundle from the checks: the pull request or commit > **Checks** > **infra** > **Artifacts** > `clearpath-lambda`. Its checksum is in the run's summary. To build it yourself: `scripts/build_lambda.sh`, then `python scripts/zip_bundle.py`. The same code gives the same file.
3. Upload the zip to all three functions, right after each other: **worker**, **refresh**, then **api**.
4. Compare **Code SHA-256** on each function's Code tab with the checksum.
5. Open `<base>/readyz`, sign in, walk past the camera, and look for `route checked` in the worker's log.

With the CDK stack, steps 3 and 4 are `npx cdk deploy`.

## Going back

Upload the earlier zip to all three functions. The bundle of every change to `main` stays under **Artifacts** for 30 days, and an older one can be built again from its commit. New fields in the table are ignored by older code. There is one exception: code from before December 28, 2026 forgets when an account was connected each time it renews Ring's keys. That only matters if someone removes ClearPath and connects again within seconds.

## Restoring a backup

Only production has backups of the table (point-in-time recovery, 7 days). Pictures have none on purpose.

1. DynamoDB > Tables > `clearpath-prod` > **Backups > Restore**, to a new name such as `clearpath-prod-restored`, with all indexes. Then turn on TTL (`ttl`), point-in-time recovery and deletion protection for it. A restore doesn't copy those.
2. **Delete again whoever deleted their account after that time.** Don't skip this:
   ```bash
   export CLEARPATH_TABLE=clearpath-prod-restored CLEARPATH_IMAGES_BUCKET=<images bucket>
   python scripts/replay_deletions.py            # shows them
   python scripts/replay_deletions.py --delete
   ```
3. Give the functions' role access to the new table, then set `CLEARPATH_TABLE` on all three.
4. Ring's keys are replaced every few hours, so the restored ones may no longer work. Those residents see "Please connect ClearPath again in the Ring app".

Practise this once before launch, with made-up accounts.

## Someone asks us to delete their data

They can do it themselves under Settings > Delete account, or by removing ClearPath in the Ring app. If they can do neither, check that the account is theirs. Ring support can confirm a removal, which sends us the same event. Don't delete items by hand: pictures, invited people and sign-ins are in several places. Afterwards, the proof is in the table under `DELETION#<reference>` and in the bucket under `deletions/`.

## If data may have been exposed

1. Stop it: rotate the Ring client secret and signing key in the Ring portal and in Secrets Manager, and turn off the function that leaks (Lambda > Configuration > Concurrency > 0).
2. Write down what, whose, since when, and how you know. Keep the logs: they disappear after 30 days.
3. Tell Ring, and the people it concerns as the law requires. Many US states set a deadline. Ask a lawyer before you write.

## Alarms by hand

For the staging that was made in the console. CloudWatch > Alarms > **Create alarm**, each with a new SNS topic that emails you. The three that matter most:

| Metric | Alarm when |
|---|---|
| SQS > `clearpath-staging-events-dlq` > `ApproximateNumberOfMessagesVisible`, Maximum, 5 minutes | 1 or more |
| ClearPath > Stage > `RemindersRun`, Sum, 1 hour | Lower than 1, with missing data treated as bad |
| Lambda > `clearpath-staging-worker` > `Errors`, Sum, 5 minutes | 1 or more |

Billing > Budgets > **Create budget** > Monthly cost budget sends an email about costs.
