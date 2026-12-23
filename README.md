# ClearPath

An AI-powered home accessibility platform that integrates with Ring cameras to detect persistent walking-path obstructions, notify caregivers, and support safer independent living for older adults. Finalist in the Ring $500K Appstore Challenge.

ClearPath monitors the environment, not the person. It does not use facial recognition or identify anyone, and it is not a medical or fall-prevention device.

## What's here

| Path | What's inside |
|---|---|
| `backend/clearpath/` | FastAPI service: Ring account linking, token exchange, signed webhooks, token refresh |
| `backend/tests/` | pytest suite (Ring is mocked; DynamoDB is mocked with moto) |
| `infra/` | AWS CDK (Python): HTTP API, Lambdas, DynamoDB, SQS, Secrets Manager, daily refresh |
| `scripts/ring_images.py` | Lists devices and saves the latest image from each camera |
| `scripts/build_lambda.sh` | Builds the Lambda bundle into `backend/dist` (no Docker) |

## Architecture

```
Ring ──HTTPS──> API Gateway (HTTP API) ──> Api Lambda (FastAPI)
                                             ├─ DynamoDB: tokens, webhook de-dupe, refresh locks
                                             └─ SQS events ──> Worker Lambda ──> S3 (camera images, 7 days)
EventBridge (daily) ──> Refresh Lambda (keeps refresh tokens from expiring)
Secrets Manager: clearpath/<stage>/ring  {client_id, client_secret, hmac_signing_key}
```

### Ring endpoints

| Ring Developer Portal field | Path | CDK output |
|---|---|---|
| App Homepage URL | `/` | `AppHomepageUrl` |
| Account Link URL | `/ring/link` | `AccountLinkUrl` |
| Token Exchange URL | `/oauth/token` | `TokenExchangeUrl` |
| Webhook URL | `/webhooks/ring` | `WebhookUrl` |

The token exchange and webhook URLs also answer `GET` with 200, because the portal probes them when you save.

### Account linking

1. **Token exchange** (`POST /oauth/token`): Ring posts a single-use code that lasts about 60 seconds. We exchange it, call `GET /v1/users/me` for the account id, and store the tokens as *pending* (15 minute TTL). We only answer 200 once they're stored. Only a masked email (`j***e@example.com`) is kept, as the label Ring shows the resident.
2. **Account link** (`GET /ring/link?nonce&time`): Ring sends the resident here. We check that `time` is under 10 minutes old and show a consent page. Nothing is linked until they press **Connect** (affirmative opt-in).
3. **Confirm** (`POST /ring/link`): we match the HMAC nonce (`Base64URL(HMAC-SHA256(key, "<time>:<account_id>"))`) to a pending token, then `POST` and `PATCH` `/v1/accounts/me/app-integrations` to finish the link, and only then promote the token to *linked*. If Ring fails, the pending token stays so the resident can retry.

### Tokens

Access tokens last about 4 hours, refresh tokens about 30 days, and **refresh tokens rotate**. `tokens.get_valid_auth` refreshes 5 minutes before expiry under a per-account DynamoDB lock, and saves the new pair with a conditional write so a stale pair never overwrites a newer one. The daily Refresh Lambda keeps accounts linked even if nobody uses them for weeks. A rejected refresh token raises `RelinkRequired`.

### Webhooks

`POST /webhooks/ring` verifies `X-Signature` (HMAC-SHA256 over the raw body bytes, constant-time compare), de-duplicates on `meta.request_id` with a conditional write, puts the event on SQS and answers 200. If enqueueing fails it clears the de-dupe marker and answers 503 so Ring retries. The worker handles `app_integration_removed` by deleting everything stored for that account. `motion_detected` starts image capture (below).

### Image capture

After `motion_detected`, the worker asks Ring for the latest image since the motion started (`capture.py`). Ring can't take a picture on demand, and an image may not be ready yet, so the worker waits and asks again (3, 7 and 15 seconds), then leaves the event on the queue. SQS brings it back about 3 minutes later, up to 4 deliveries in all, after which the worker logs that there was no image and moves on.

Images are saved to the private bucket named by `CLEARPATH_IMAGES_BUCKET`, as `images/<account>/<device>/<time taken in ms>.jpg`. A lifecycle rule deletes them after 7 days, and removing ClearPath in the Ring app deletes them straight away. Without the variable, the worker still fetches the image and logs its size and age, but saves nothing. End-to-end encrypted cameras return content that can't be read; it's logged and skipped.

## Local development

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
```

Run the API with in-memory storage (pages and webhooks only; Ring can't call back to localhost):

```bash
cp ../.env.example ../.env   # fill in, then export the values
python -m clearpath.local    # http://127.0.0.1:8000
```

## Deploying (staging)

You need AWS credentials for the target account, Python 3.12+, and Node.js 22 (for the CDK CLI).

Run these from the repo root in a terminal (Git Bash on Windows):

```bash
python -m venv .venv
source .venv/bin/activate        # Windows Git Bash: source .venv/Scripts/activate
pip install -r infra/requirements.txt
scripts/build_lambda.sh
cd infra
npx aws-cdk@2 bootstrap         # once per account and region
npx aws-cdk@2 deploy            # stack ClearPath-staging, us-east-1 by default
```

Then store the Ring credentials in the secret the stack created (never in the repo):

```bash
aws secretsmanager put-secret-value --secret-id clearpath/staging/ring \
  --secret-string '{"client_id":"…","client_secret":"…","hmac_signing_key":"…"}'
```

Copy the four URL outputs into the Ring Developer Portal's **Account linking** form (and the webhook URL into its webhook field), add your Ring account as a test user, and connect ClearPath from the Ring app.

Use `-c stage=prod` for a production stack. In prod the table is retained on delete and point-in-time recovery is on.

### Checking real images

```bash
export CLEARPATH_TABLE=clearpath-staging RING_SECRET_ARN=clearpath/staging/ring
python scripts/ring_images.py --account-id <ring account id> --hours 6
```

The account id is in the Api Lambda's logs (`account linked`). Images go to `./ring-images/`, which git ignores. Treat them as sensitive and delete them when you're done.

## Known gaps and open questions

- **Image request body** follows the community `ringpartner` client and the release notes. The official Image Snapshots section couldn't be read while this was written, so confirm it on the first real call.
- **Routes aren't checked before capturing.** Every motion event on a linked account saves an image, while the consent page promises images only for the routes the resident marks. That's fine for staging with our own camera. Capture only for cameras with a marked route before anyone else links an account.
- **Camera vs sensor detection** uses "capabilities include `video`". Confirm it against the real device list.
- **Datacenter IPs** can get 406 from Ring until support allowlists the egress IP. Lambda has no fixed egress IP. If Ring needs one, add a VPC with a NAT gateway and an Elastic IP (about $35 a month).
- **No resident or caregiver sign-in yet.** The homepage is static. Routes, reference images, caregivers and in-app account deletion come next.
- **Custom domain**: staging uses the `execute-api` URL. Add a domain before certification so the URLs don't change between stacks.
