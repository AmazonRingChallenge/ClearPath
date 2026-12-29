# ClearPath progress log

_Last updated: December 28, 2026_

## Where things stand

The backend code is built, tested and merged to `main`. Staging is live in **us-east-2 (Ohio)**: a Ring account is linked, and pictures from the real camera are saved after motion.

Obstruction detection is on: on December 25 it noticed the bed sitting in the walking route.

The new look, history, email alerts and family access have been on staging since December 26.

Everything from December 27 (Steps 15 and 16) has been on staging since that evening, and phone notifications work on Jason's phone.

An outside audit on December 28 listed 28 problems to solve before launch. All are fixed in code except the Apple/Google app (not needed for the Ring Appstore) and what only Jason can do, see [After the audit](#after-the-audit).

The code went through Ring's certification pre-check on December 28. It found no blockers, and the gaps in the code are fixed. A sample home lets Ring's reviewers see everything without a camera.

**Next step: Step 21**, one upload to all three functions, then one more clear picture.

Deadlines: fully working by **Feb 1, 2027** (internal target). Certified and live in the Ring Appstore by **Mar 1, 2027**, and still live on May 1, 2027.

## Staging deploy checklist

Deployed by hand in the AWS console, all in **us-east-2 (Ohio)**. CloudShell is unavailable until AWS finishes verifying the new account (up to 2 days).

| Step | What | AWS names and settings | Status |
|---|---|---|---|
| 1 | Ring credentials (Secrets Manager) | `clearpath/staging/ring` with keys `client_id`, `client_secret`, `hmac_signing_key` | Done |
| 2 | Database (DynamoDB) | `clearpath-staging`: keys `PK`/`SK` (String), on-demand, index `StatusIndex` on `status`, TTL on `ttl` | Done |
| 3 | Event queues (SQS) | `clearpath-staging-events` (3 min visibility, dead-letter after 5 tries) and `clearpath-staging-events-dlq` (14 days) | Done |
| 4 | Permissions (IAM) | Role `clearpath-staging-lambda`: `AWSLambdaBasicExecutionRole` + inline `clearpath-staging-access` (table, secret, queue only) | Done |
| 5a | Main function (Lambda) | `clearpath-staging-api`: Python 3.12, x86_64, handler `clearpath.handlers.api_handler`, 1024 MB, 29 s | Done |
| 5b | Worker + refresh functions (Lambda) | `clearpath-staging-worker`: `clearpath.handlers.worker_handler`, 512 MB, 2 min, SQS trigger on `clearpath-staging-events`, batch 10, report batch item failures. `clearpath-staging-refresh`: `clearpath.handlers.refresh_handler`, 512 MB, 5 min | Done |
| 6 | Public API (API Gateway) | HTTP API `clearpath-staging` pointing at `clearpath-staging-api` | Done |
| 7 | Daily token refresh (EventBridge) | Daily rule that runs `clearpath-staging-refresh` | Done |
| 8 | Ring portal + test | Paste the 4 URLs, connect from the Ring app, check `/healthz` | Done |
| 9 | Image capture | S3 bucket `clearpath-staging-images-<AWS account id>` (public access blocked, objects expire after 7 days), inline policy `clearpath-staging-images` on the role, `CLEARPATH_IMAGES_BUCKET` on the worker, new code zip on the worker | Done |
| 10 | Walking-route page | Limit the bucket's lifecycle rule to the prefix `images/`. New code zip on `clearpath-staging-api` and `clearpath-staging-worker`. `CLEARPATH_IMAGES_BUCKET` on `clearpath-staging-api`. Then remove and reconnect ClearPath in Ring once, to sign in | Done |
| 11 | Obstruction detection | New code zip on `clearpath-staging-worker` and `clearpath-staging-api`. No new settings or permissions. The zip is about 25 MB, so the upload takes longer than before | Done |
| 12 | New look, home and history | New code zip on `clearpath-staging-worker` and `clearpath-staging-api`. No new settings or permissions. History starts from this upload | Done |
| 13 | Email alerts | In SES (us-east-2), verify the address to send from and, in the sandbox, each address to send to. Inline policy `clearpath-staging-email` on the role: `ses:SendEmail`. New code zip, `CLEARPATH_EMAIL_FROM` and `CLEARPATH_BASE_URL` on `clearpath-staging-api` and `clearpath-staging-worker`. Then open `/alerts` | Done |
| 14 | Family access and tasks | New code zip on `clearpath-staging-worker` and `clearpath-staging-api`. No new settings or permissions. Emailed invitations and family alerts need step 13; without it, invitations are links the resident sends | Done |
| 15 | Everything from December 27, with Spanish and the orange logo | New code zip on `clearpath-staging-worker` and `clearpath-staging-api`. No new settings or permissions. The zip is about 42 MB, under the 50 MB limit for a direct upload | Done |
| 16 | Reminder timer (EventBridge) | Schedule `cron(0/15 * * * ? *)` that runs `clearpath-staging-worker` with the input `{"clearpath": "reminders"}`. Without it there is no bedtime check, weekly summary or next family turn. Do step 15 first | Done |
| 17 | New home page, Back buttons and following a moved camera | New code zip on `clearpath-staging-api` and `clearpath-staging-worker`, right after each other. No new settings or permissions | Done or part of step 18 |
| 18 | Everything from the audit | New code zip on **all three** functions, right after each other: `clearpath-staging-worker`, `clearpath-staging-refresh`, `clearpath-staging-api`. No new settings or permissions. Then open `<base>/readyz` and expect `{"status":"ok"}` | Done |
| 19 | Alarms | Three alarms and a budget, see "Alarms by hand" in [OPERATIONS.md](OPERATIONS.md) | Before launch |
| 20 | Fixes from Ring's certification pre-check, and the sample home | New code zip on **all three** functions, right after each other: `clearpath-staging-worker`, `clearpath-staging-refresh`, `clearpath-staging-api`. No new settings or permissions. Then open `<base>/readyz` and expect `{"status":"ok"}` | Done |
| 21 | No more false alarms on bare floor | New code zip on **all three** functions, right after each other: `clearpath-staging-worker`, `clearpath-staging-refresh`, `clearpath-staging-api`. No new settings or permissions. Then, with the door closed and the floor clear, add that picture under Clear pictures on the Route page | Done |
| 22 | AI check | See "The AI check" below | Next |

Every function uses the same code zip (built with `scripts/build_lambda.sh`, then zipped from `backend/dist`), the role `clearpath-staging-lambda`, and these environment variables:

| Key | Value |
|---|---|
| `CLEARPATH_STAGE` | `staging` |
| `CLEARPATH_TABLE` | `clearpath-staging` |
| `CLEARPATH_EVENTS_QUEUE_URL` | the URL of the `clearpath-staging-events` queue |
| `RING_SECRET_ARN` | `clearpath/staging/ring` |

Ring portal fields, once the API exists (`<base>` is the API's invoke URL):

| Ring portal field | URL |
|---|---|
| App Homepage URL | `<base>/` |
| Account Link URL | `<base>/ring/link` |
| Token Exchange URL | `<base>/oauth/token` |
| Webhook URL | `<base>/webhooks/ring` |

## The AI check

A second look by Claude Haiku 5.5 on Amazon Bedrock before an alert. Off for every home until the resident turns it on under Settings, AI check. Without step 3 the page isn't there and nothing is sent.

1. Bedrock console, us-east-2 > Model catalog > Claude Haiku 5.5 > open it in the playground and send any message. The first message turns the model on for the AWS account.
2. IAM > Roles > `clearpath-staging-lambda` > inline policy `clearpath-staging-ai`: `bedrock:InvokeModel` on `arn:aws:bedrock:us-east-2:<account>:inference-profile/us.anthropic.claude-haiku-5-5` and on `arn:aws:bedrock:<region>::foundation-model/anthropic.claude-haiku-5-5` for us-east-1, us-east-2 and us-west-2.
3. New code zip on all three functions, then `CLEARPATH_AI_MODEL` = `us.anthropic.claude-haiku-5-5` on `clearpath-staging-worker` and `clearpath-staging-api`. The worker's timeout must be at least 60 seconds, or it won't ask.
4. Open `<base>/ai` and turn it on. After something has stayed on the route for 10 minutes, the page says whether an answer came.

It sends the part of the pictures around the spot, at most 60 times a day for each home. The privacy policy describes this, so approve that text with the rest. Certification: this is a new use of pictures, so it has to be in before the submission.

## After the audit

What only Jason can do. None of it blocks step 18.

- [ ] Read `<base>/privacy`, `/terms` and `/support`. Give the business name and a contact address, and have the texts approved. Then set `CLEARPATH_OPERATOR`, `CLEARPATH_SUPPORT_EMAIL` and `CLEARPATH_POLICY_DATE` (such as `2027-01-15`) on `clearpath-staging-api`. Until then the pages say "draft".
- [ ] Protect `main` in GitHub, so nothing gets in without a pull request and green checks.
- [ ] Before launch: a production stack made with `infra/`, not by hand. It has narrower permissions, all alarms and backups. Practise restoring a backup once.

## Code

| Piece | Status |
|---|---|
| Account linking: token exchange, consent page, HMAC nonce check, app-integrations POST + PATCH | Built and tested |
| Webhook receiver: signature check, duplicate skip, queue hand-off under 5 s | Built and tested |
| Rotating refresh tokens with a per-account lock, plus a daily refresh job | Built and tested |
| Delete all account data when the resident removes ClearPath in the Ring app | Built and tested |
| Delete the account inside ClearPath, with confirmation and an audit log (Ring requires this) | On staging |
| `scripts/ring_images.py`: list devices, save the latest camera images | Built, not yet run on a real camera |
| Image capture after motion, saved to S3 for 7 days | Working on the real camera |
| Sign-in, approving a clear picture, marking the walking route | Working on the real camera |
| Obstruction detection: compare new pictures with the approved ones, flag what stays put, show it on the route page | Working on the real camera |
| New look, home page, 30-day history, safer wording for "nothing is in the way" | On staging |
| Email alerts with a daily or weekly limit, sign-in with an emailed code | On staging |
| Family access: invite by link, choose what each person sees, remove at any time | On staging |
| Guided setup, before and after pictures, calendar, clear streak, live home page, simple view, light mode, text size, home-screen app | Built and tested, not yet on staging |
| Tasks: say who is taking care of a possible obstruction, or mark it as moved | On staging |
| Phone notifications, bedtime check, weekly summary, family told one at a time, sign-in codes for another device | Built and tested, not yet on staging or a real phone |
| Several routes per camera, named cameras, turning a camera off | Built and tested, not yet on staging |
| Object names, "This was wrong", habit tips | Built and tested, not yet on staging or on the real camera |
| AI check: a second look by an AI model before an alert, off until the resident turns it on | Built and tested with a stand-in, not yet with the real model |
| Several homes in one view for a helper | Built and tested, not yet on staging |
| After the camera moves: phone notification, and the route found again in a new picture for the resident to confirm | Built and tested on simulated moves, not yet on staging or with a camera that was really moved |
| Spanish for the pages, emails and notifications, ready for more languages | Built and tested, not yet on staging. Not yet read by a native speaker |

## Ring developer app

- Created: "ClearPath", Public, scope Cameras and Doorbells only. Ring camera and sensor are set up on the development account.
- Done: General and Compatibility listing fields (Customer: Home, Device: Camera, Indoor).
- Done: staging account-linking URLs and the webhook URL.
- Still needed: media assets. The privacy policy, support and terms pages are part of the app now (`<base>/privacy`, `/support`, `/terms`), as drafts.
- Portal text fields reject the bullet character and straight apostrophes. Use hyphens.

## Open questions

- [x] Confirm the image download request format. Checked against Ring's Image Snapshots docs on Dec 23, 2026; it matches.
- [ ] Confirm how cameras and sensors differ in the real device list.
- [ ] Check whether Ring answers 406 to Lambda's IP addresses. If Ring support needs a fixed IP, that means a NAT gateway with an Elastic IP (about $35 a month).
- [ ] Before launch, for email: a domain to send from, SES production access (AWS first answers within 96 hours), and a line in the privacy policy about the stored address and Amazon SES.
- [x] Decide what "persistent" means: the same spot looks the same in 3 pictures that span at least 10 minutes. Adjust once we see it on the real camera (`obstructions.py`).

## Log

Newest first.

| Date | What happened |
|---|---|
| 2026-12-29 | AI check built: a resident can let an AI model on AWS take a second look before an alert. It also looks for things the color of the floor when the light has changed. Tested with a stand-in, not yet with the real model. |
| 2026-12-29 | Real camera: the PS5 box was found, but bare floor was flagged too. The clear picture was taken with the door open, and its glare hid the floorboards. Detection now recognizes bare floor when that glare is gone, and the page asks for a clear picture in the new light. |
| 2026-12-28 | Went through Ring's certification checklist and fixed the gaps: a clearer page after connecting, each camera's status, a message when the connection to Ring is lost, patience when Ring is busy, everything of a camera deleted when it is taken away in Ring, and more help. Added a sample home, kept apart from real ones, for Ring's reviewers and anyone who has just connected. |
| 2026-12-28 | Fixed the findings of the production readiness audit: only chosen cameras are saved, nothing is lost or sent twice when something fails, old "clear" answers no longer look new, limits and checks on every entrance, alarms, locked versions, draft privacy policy and terms. |
| 2026-12-27 | When the camera moves, ClearPath notifies the resident and finds the route in the new view for them to confirm. |
| 2026-12-27 | Spanish added everywhere, and all December features put together for one pull request and one upload. |
| 2026-12-27 | Object names, "This was wrong" and habit tips built, on one branch with the other December features. |
| 2026-12-27 | Phone notifications, bedtime check, weekly summary and family turns built. |
| 2026-12-27 | Guided setup and the polish list built: two-column layout, before and after slider, home-screen app, calendar, streak, live updates, simple view, light mode and text size. |
| 2026-12-27 | Several routes, cameras and homes built. Existing routes, pictures and history carry over unchanged. |
| 2026-12-27 | Jason's ClearPath logo, redrawn as a vector in the app's orange, added to the pages, browser tab, phone home-screen icon and emails. |
| 2026-12-26 | New look, home page and history built, then changed to a dark smart-home style with hover and press effects. |
| 2026-12-26 | Account deletion inside ClearPath built. |
| 2026-12-26 | Email alerts built. |
| 2026-12-26 | Family access and tasks built. |
| 2026-12-25 | Obstruction detection on staging. It flagged the bed when it sat in the route. |
| 2026-12-24 | Obstruction detection built. |
| 2026-12-24 | Walking-route page on staging. First route saved on the real camera. |
| 2026-12-24 | Walking-route page built: sign-in through Ring, approve a clear picture, mark the route. |
| 2026-12-24 | Image capture turned on in staging. First pictures saved from the real camera. |
| 2026-12-23 | Image capture after motion built. Worker logs now show event types. |
| 2026-12-23 | Staging deploy finished, Ring account linked, first motion events received from the real camera. |
| 2026-12-11 | Staging deploy Steps 1 to 5a done in the AWS console (us-east-2). Paused before Step 5b. |
| 2026-12-11 | [PR 2](https://github.com/AmazonRingChallenge/ClearPath/pull/2) merged: deploy steps work in Git Bash on Windows. |
| 2026-12-11 | [PR 1](https://github.com/AmazonRingChallenge/ClearPath/pull/1) merged: backend scaffold, 20 tests, AWS CDK stack. |
| 2026-12-11 | Ring developer app created; Ring camera and sensor set up. |
