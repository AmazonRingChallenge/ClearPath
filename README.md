# ClearPath

An AI-powered home accessibility platform that integrates with Ring cameras to detect persistent walking-path obstructions, notify caregivers, and support safer independent living for older adults. Finalist in the Ring $500K Appstore Challenge.

ClearPath monitors the environment, not the person. It does not use facial recognition or identify anyone, and it is not a medical or fall-prevention device.

## What's here

| Path | What's inside |
|---|---|
| `backend/clearpath/` | FastAPI service: Ring account linking, token exchange, signed webhooks, token refresh, image capture, the resident's pages, obstruction detection |
| `backend/tests/` | pytest suite (Ring is mocked; DynamoDB is mocked with moto) |
| `infra/` | AWS CDK (Python): HTTP API, Lambdas, DynamoDB, SQS, Secrets Manager, daily refresh, alarms |
| `docs/` | `PROGRESS.md`: where things stand. `OPERATIONS.md`: alarms, releasing, going back, restoring a backup |
| `scripts/ring_images.py` | Lists devices and saves the latest image from each camera |
| `scripts/words.py` | Lists texts a language is missing, or starts a new language |
| `scripts/build_lambda.sh`, `scripts/zip_bundle.py` | Build the Lambda bundle into `backend/dist` (no Docker), and zip it |
| `scripts/lock.sh` | Writes the exact versions and checksums of everything we use |
| `scripts/replay_deletions.py` | Deletes accounts again after a backup was restored |

## Architecture

```
Ring ──HTTPS──> API Gateway (HTTP API) ──> Api Lambda (FastAPI)
                                             ├─ DynamoDB: tokens, sign-ins, walking routes, what is new on them, 30 days of history, webhook de-dupe, refresh locks
                                             ├─ S3 (read pictures, keep approved ones)
                                             └─ SQS events ──> Worker Lambda ──> S3 (camera images, 7 days)
EventBridge (daily) ──> Refresh Lambda ──> SQS: one message per account ──> Worker Lambda renews its tokens
EventBridge (15 min) ──> Worker Lambda ──> SQS: one message per account ──> reminders for that home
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
3. **Confirm** (`POST /ring/link`): the form has to come from our own page in the same browser (`forms.py`). We match the HMAC nonce (`Base64URL(HMAC-SHA256(key, "<time>:<account_id>"))`) to a pending token, then `POST` and `PATCH` `/v1/accounts/me/app-integrations` to finish the link, and only then promote the token to *linked*. If Ring fails, the pending token stays so the resident can retry. If only our side failed, the retry doesn't tell Ring a second time. The page then lists the resident's cameras and says what comes next. Opening the same link again in the signed-in browser shows "Already connected".

### Sample home

`POST /sample` gives a connected resident a made-up home to look around in (`sample.py`). Ring's reviewers can see everything there without a camera or something in the way. It's offered after connecting, on the home page until a route is marked, in setup and in Help.

- It's an account of its own, with an id that starts with `sample-` and its own cookie next to the resident's. Every page and button works on it, and each page says that it's a sample.
- It isn't connected to Ring, gets no events, refreshes or reminders, and sends no emails. Its pictures are drawings in `clearpath/sample_pictures/` (made by `scripts/sample_pictures.js`), and nothing of it is saved in the bucket.
- Leaving deletes it. Otherwise it can't be opened after a day, and everything in the table has a TTL.

### Tokens

Access tokens last about 4 hours, refresh tokens about 30 days, and **refresh tokens rotate**. `tokens.get_valid_auth` refreshes 5 minutes before expiry under a per-account DynamoDB lock, and saves the new pair with a conditional write so a stale pair never overwrites a newer one. The daily refresh keeps accounts linked even if nobody uses them for weeks. A rejected refresh token raises `RelinkRequired` and is noted (`refused_at`), so that Home asks the resident to connect again. If Ring rejects an access token early, `tokens.ask_ring` refreshes it and asks once more. When Ring is busy (429), the client waits as long as Ring says, or 1, 2 and 4 seconds, up to 8 seconds in all.

### Webhooks

`POST /webhooks/ring` verifies `X-Signature` (HMAC-SHA256 over the raw body bytes, constant-time compare), checks that the event looks as expected (`envelope.py`), puts it on SQS, only then marks its `meta.request_id` as seen, and answers 200. If enqueueing fails it answers 503 so Ring retries. If it's cut off in between, the event is on the queue twice, so everything the worker does can be done twice without harm. The worker handles `app_integration_removed` by deleting everything stored for that account (see Account deletion). `device_removed` deletes that camera's routes, pictures and sharing, once Ring's own device list confirms that the camera is gone. `motion_detected` starts image capture (below).

### Image capture

**Only cameras the resident chose** (`cameras.py`): one with a walking route on it, or one they pressed "Use this camera" for in the last 7 days, so there are pictures to mark a route on. Motion on any other camera only puts it in the list on `/routes`. The choice is checked before a picture is fetched and again after it's saved.

After `motion_detected`, the worker asks Ring for the latest image since the motion started (`capture.py`). Ring can't take a picture on demand, and an image may not be ready yet, so the worker waits and asks again (3, 7 and 15 seconds), then puts the event back on the queue for 3 minutes, up to 4 tries in all, after which the worker logs that there was no image and moves on.

Images are saved to the private bucket named by `CLEARPATH_IMAGES_BUCKET`, as `images/<account>/<device>/<time taken in ms>.jpg`. A lifecycle rule on the `images/` prefix deletes them after 7 days, and removing ClearPath in the Ring app deletes them straight away. Without the variable, the worker still fetches the image and logs its size and age, but saves nothing. End-to-end encrypted cameras return content that can't be read; it's logged and skipped.

If comparing the picture with the route fails, only that is tried again, from the saved picture. Meanwhile the app says "Not checked yet", never "clear".

### Sign-in

There is no password. Finishing account linking proves which Ring account the resident has, so it also signs them in on that browser (Ring calls this passwordless linking). The cookie is `HttpOnly`, `Secure` and `SameSite=Lax`, lasts 90 days from the last visit to one of the main pages, and only a hash of its token is stored (`sessions.py`). Removing ClearPath in the Ring app signs every browser out.

### Pages

| Address | What it shows |
|---|---|
| `/` | How the route is now and what needs attention. Signed out: what ClearPath is |
| `/setup`, `/setup/done` | Guided setup: a welcome, then `/routes` and `/alerts` with a progress bar above them, then what is on and what is left |
| `/routes` | The walking routes: mark them, see what's on them, manage clear pictures, name cameras or stop using one |
| `/history` | What was flagged each day, when, and when it cleared, with a calendar to pick a day from |
| `/learned` | What ClearPath learned from "This was wrong", and how to undo it |
| `/settings` | Links to the other settings pages, the account, signing out |
| `/display` | Language, text size, light or dark, simple view. No sign-in needed |
| `/privacy`, `/terms`, `/support` | The texts Ring asks for (`legal.py`). They are drafts until `CLEARPATH_POLICY_DATE` is set |
| `/install` | How to add ClearPath to a phone's home screen. No sign-in needed |

They share one look. `pages.py` has the page shell, the navigation and the list on the Settings page; its docstring says how to add a page. What goes inside each page is in `templates/`, and the styles, icons and shared script (`app.js`) are in `static/`. The logo is `logo.svg` (house and name), `mark.svg` (house only, for the browser tab), `touch-icon.png` (phone home screen) and `logo-email.png` (emails, a slightly darker orange for their light background). The font (Figtree, SIL Open Font License) is served from here, so no page contacts another site. `effects.js` adds the light under the cursor and the bubbles on a press; pages work without it, and it stays still for people who ask their device for less motion.

**Back** is at the top of every page except Home, because ClearPath opened from a phone's home screen has no back button of its own. It goes one page up (`PARENTS` in `pages.py`), wherever someone came from. A page made of several steps, such as `/routes`, points it at the step before with `setBack()`. A new page under Settings gets it by being in `SETTINGS`.

**Home** leads with the answer and the camera picture it is about: the newest one, with a box around what may be in the way, or with the route drawn on it when nothing is flagged. Once the pictures are deleted it shows the approved one and says so.

Show camera pictures whole: Ring puts its logo and a label on every one, and they shouldn't be cut off or covered. There are no drawn scenes; pages without a picture start with a `.headline` (icon, title, one line).

**Display choices** (`display.py`) are kept in a cookie on the device. `ViewMiddleware` reads it and `render()` puts them on `<html>`, so every page follows them. Dark is the default. In new styles use the colour variables at the top of `app.css`, which both modes define. Simple view shows one status and one button on the home page and hides the menu.

**Guided setup** (`setup.py`) stores nothing. A cookie says someone is in setup, `render()` then adds the bar to the pages in `SETUP_PAGES`, and opening the home page ends it.

**Live updates**: while the home page is on screen, `live.js` asks `/api/changes` every 20 seconds (every minute after 10 minutes) and reloads the data when the answer differs, unless someone is typing. After 2.5 minutes without an answer a "clear" becomes "Can't get the latest". `sw.js` keeps one page without any personal data for when there is no connection.

**Days clear** counts calendar days since the last finding ended, or since the first route was saved (`first_saved_at`). A finding the resident dismissed doesn't count. It shows only while the newest check is clear. A green dot in the calendar means nothing was flagged that day, not that a picture was checked.

**Before and after** (`compare.js`) shows the approved clear picture next to the newest one. Family members don't get it, because they aren't given the approved pictures.

### Languages

ClearPath speaks English and Spanish: pages, emails and notifications (`i18n.py`). The English text in the code is also the key, so there are no separate names to look up:

- Python and JavaScript: `t("Hello, {name}", name=name)`. For text at the top of a Python module, mark it with `later("…")` and call `t()` when showing it.
- Templates: `[[Hello]]`.
- The other languages are in `static/words-<language>.json`. `words` maps English to the translation. `fixes` holds small corrections made after the blanks are filled in, such as "a las 1:" to "a la 1:".

A text with no translation shows in English. `tests/test_languages.py` fails when one is missing or its `{blanks}` differ.

**Which language**: the one the person picked (a cookie, set from the link at the bottom of each page or on `/display`), else the one their phone or browser asks for, else English. Emails and notifications are written later, with no browser to ask, so each person's language is also stored with their notification settings: on their first visit, and again whenever they pick one. Code that writes to someone wraps it in `with speaking(language)`.

**Stored values stay in English**: object names and made-up route names are translated only when shown. Names people typed are never translated.

**After changing or adding a text**, run `python scripts/words.py` to see what needs translating.

**To add a language**, for example French: add `"fr": "Français"` to `LANGUAGES` in `i18n.py`, run `python scripts/words.py fr` to create the file, fill it in, and have a native speaker read it. This works for languages written left to right with one singular and one plural form. Others need changes in `i18n.py` first.

### Family access

Ring doesn't let shared users connect apps, so people the resident invites sign in without Ring (`family.py`, `family_pages.py`).

1. On `/family` the resident types a name, chooses the cameras (when there is more than one) and whether the person sees pictures, and gets a link. If email is set up and they typed an address, ClearPath also emails it, up to 20 a day per account.
2. The link works once, within 7 days. If the answer to **Join** gets lost, the same browser tab can ask again for a few minutes. Its secret comes after the `#`, which browsers don't send, so it isn't in server logs and a link preview can't use it up. The person presses **Join** and that browser stays signed in for 90 days from the last visit.
3. Another device needs another link from the resident. Making a new link stops the previous unused one.

What keeps the two kinds of sign-in apart:

- Family has its own cookie (`__Host-clearpath-family`) and its own addresses, `/shared` and `/api/shared`. The resident's pages accept only the resident's cookie.
- Family requests name a finding, never an account or camera (and a home only by the id described below). The only picture they can get is the newest one of a current finding, on a camera shared with them, if pictures are on.
- Every request reads the member again, so removing someone or changing what they see works from their next click. Removing ClearPath in Ring signs everyone out.
- Only hashes of links and cookies are stored. The name, and the email address if given, are deleted when the person is removed or leaves.

**Several homes.** Someone can help in up to 20 homes in one browser, such as a caregiver or a home-care agency. Each home invites them separately and can remove them without touching the others. The cookie has one entry per home, and `/shared` lists the homes with those that need a look first. Requests say which home with `?home=`, the person's member id there, which works only if the cookie has an entry for it. An email address confirmed in one home counts for the others.

**Tasks.** Anyone with access can say they're taking care of a finding, or mark it as moved (`TASK#<finding id>`). That never closes the finding: only a picture that shows the route clear does. If a later picture still shows the thing, it's open again. The home page shows the same status to the resident once someone has joined.

**Email alerts for family** are off until the person turns them on at the bottom of `/shared` and confirms their address from an email. Each person has their own limit (daily or weekly) and their own record of what they were told (`alerts.tell_family`). It doesn't depend on whether the resident gets alerts. The emails hold no picture, and their links can only confirm or stop the emails, never sign anyone in.

### Walking routes

`/routes` is where the resident picks a saved picture, confirms it shows the route clear, and marks the route on it (`walking_routes.py`, `routes.js`). Every request needs a sign-in, the account comes only from that sign-in, and pictures pass through the API rather than S3 links.

- The approved picture is copied to `reference/<account>/<camera>/<time taken in ms>.jpg`, which the 7-day rule must not cover. If the bucket's rule would delete it, the Api Lambda logs an error saying so.
- The route is stored as a polygon of 3 to 20 corners. Each corner is a share (0 to 1) of the picture's width and height. The top 12% is off limits because Ring's watermark covers its corners.
- A camera can have several routes, and a home several cameras. Saving a route again replaces it and deletes the picture it used if that changed, unless another route on the camera uses the same one.
- Everything saved for a route is under its key: the camera for the first route, `<camera>#<route id>` for the others (`store.route_key`). Routes from before there could be several keep their key, so upgrading needs no change to the data.
- `places.py` says what a route is called in the app and in emails, such as "Hallway, Bed to bathroom".
- `limits.py` has the only limits: 20 routes, 5 on one camera. To give plans different limits, decide there from the account. A lower limit stops new routes and never removes any.
- When the resident stops using a camera, its pictures and routes are deleted, nobody they invited sees it any more, and the worker fetches nothing from it.
- The resident can approve up to 4 more clear pictures of the same route (`POST /api/clear`), for light that makes the floor look different: a door open, a lamp on, night vision. This also dismisses a false alarm. Approving a blocked picture would hide the thing in it, so the page asks what they see first, and `POST /api/clear/remove` takes an approval back.

### Obstruction detection

After a picture is saved, the worker compares it with the approved ones and remembers what is new on the route. It all runs in the worker with numpy and Pillow: no picture goes to another service, nothing is trained on pictures, and nothing looks for faces or tries to tell who someone is.

**One picture** (`detection.py`). The two pictures are lined up, in case the camera was nudged. Then it looks for hard edges, in brightness or colour, that no approved picture has. Groups of them count if they are at least 12% as wide as the route at that spot. They don't count if the floor's own pattern and colour still show through, which means a shadow or a patch of light. A picture that is too dark, in night vision without an approved night picture, or from a different view isn't compared, and changes nothing.

**Over time** (`obstructions.py`). Pictures only arrive with motion, seconds or hours apart, and often with a person in them. Something becomes a *possible obstruction* when the same spot looks the same in 3 pictures at least a minute apart that span at least 10 minutes. Someone passing by looks different each time. It goes away when the spot looks like an approved picture again. If someone is in front of it, nothing changes.

The findings are kept per route in DynamoDB (`WATCH#<route key>`): the spots and times, no pictures. They start again when the route or its approved pictures change. `/routes` shows them. `route checked`, `possible obstruction found` and `possible obstruction gone` appear in the worker's logs.

**History.** Each possible obstruction is also saved on its own (`FINDING#<id>`, `store.Finding`): the spot and the times it was first seen, flagged, last seen and ended. It ends when a picture shows the route clear, when the resident says nothing was there, or when the route or its clear pictures change. It's deleted 30 days after that (`FINDING_DAYS`), through the table's `ttl`.

Limits to know about:

- Things nearly the same colour as the floor, or in strong glare, can be missed.
- A big change in light can look like something new until a clear picture in that light is approved.
- In a quiet hallway it can take hours to get 3 pictures.
- The name can be wrong or missing; see below.

### When the camera moves

A nudge is lined up by itself (`MAX_SHIFT`). After a bigger move the route isn't checked, because the drawn shape no longer fits the floor. Then:

- The home and route pages say so after 2 pictures in a row. The resident gets a phone notification once it has lasted for 3 pictures over 30 minutes (`reminders.camera_moved`), once per move, at most one a day and not at night. They can turn it off under Phone and reminders.
- **Update the route** asks `GET /api/route/new-view`, which finds the route in a new picture (`new_view.py`). The resident sees it drawn, corrects it if needed, and confirms that the floor is empty. Nothing is saved before that, because a route in the wrong place would mean watching the wrong floor.

`new_view.py` pairs up spots that look alike in the approved picture and the new one, finds the camera movement that explains most of them, and moves the corners the same way. Of the last 6 pictures it uses one from the newest view that is most like the others, so usually one without a person in it. It runs in the Api Lambda with numpy, and no picture leaves the account.

How far it goes, measured on simulated moves only: one real Ring picture turned by computer, and drawn hallways. It hasn't been measured with a real camera that was really moved.

- Turned in place, up to 40 degrees: found in all 64 tries, unless the route itself was out of the picture.
- Carried less than 60 cm: found in 19 of 24. 60 cm to 1 m: 10 of 19. Further: 1 of 21. Nearly always when it wasn't found there is no suggestion, and the resident marks the route by hand. Once it was somewhat off.
- A different room: 48 tries, never a suggestion.

Pictures in night vision aren't suggested for a route approved in daylight. The extra clear pictures of the old view are dropped, so the resident adds new ones.

### Names, mistakes and habits

**Names** (`naming.py`). When something is flagged, the worker also says what it looks like: "Possible obstruction: laundry basket". It uses a small network that Google trained on public pictures (ViT Ti/16, ImageNet-21k, Apache 2.0), cut down by `scripts/build_object_names.py` to `object_names.npz` (9.5 MB) and run in numpy. No picture leaves the account. It adds about 0.3 seconds and 120 MB of memory to a check that flags something. The names, and the words around them, are in `things.py`.

On 1,787 public photos of household things, shrunk to the size things have on a hallway floor, it named about half, and 94% of the names it gave were right. When it isn't sure it says "Possible obstruction", as before. Those weren't pictures from Ring cameras, and it hasn't been measured on those yet. It isn't meant for people or pets, but on 320 photos of them it named a thing 11 times, mostly the shoes someone wore.

Every message says "looks like" or "may be". People the resident invited see the name too, also when they don't get pictures.

**"This was wrong"** (`learning.py`, `learning_pages.py`). The resident can say that nothing was there, that it belongs there, or that it's something else. ClearPath keeps the spot and 192 numbers for how it looked, and stays quiet about that spot while it looks the same. Something that looks different there is still pointed out. In a test with 160 photos, the same thing in other light was recognised 93% of the time, and something new put on the spot was missed 18% of the time (`SAME_LOOK`). After two false alarms in one spot within 90 days, something new there needs 6 pictures over an hour instead of 3 over 10 minutes. `/learned` lists what was learned, and each one can be taken back. Nothing is trained, and one home never changes another.

**Habits**. When the same kind of thing was flagged on 3 separate occasions in 30 days, or an unnamed one in the same spot 4 times, the home page gives a tip: "Shoes have been on your walking route 4 times in the last 30 days. Would a shoe rack or a tray by the door help?" There are at most two at a time, and "Not now" puts one away. Walkers and canes never give a tip.

Lessons (`LESSON#<id>`) are kept until the resident takes them back or deletes the account. Names and looks are stored with the findings and go when those do.

### Email alerts

When something becomes a possible obstruction, the worker emails the resident (`alerts.py`). Sending is in `emails.py`, through Amazon SES, and knows nothing about alerts, so other features can use it. Two variables turn it on, on both the Api and Worker Lambdas; without them the page says email isn't set up:

- `CLEARPATH_EMAIL_FROM`: an address or domain verified in SES
- `CLEARPATH_BASE_URL`: where people open ClearPath, for links

How it behaves:

- **Each thing is reported once**, and at most one alert a day or a week goes out, as the resident chooses. One a day is the most [Ring's design guide](https://developer.amazon.com/docs/ring/ux-design-guide.html) allows. Something found during the wait is reported afterwards if a new picture still shows it.
- **No picture in the email.** It would outlive the 7-day deletion and account deletion. The button opens the home page instead.
- **The address is confirmed with a code** typed into the signed-in browser, so a mistyped address gives a stranger nothing.
- **Signing in on another device:** the button in an alert offers to email a code to the confirmed address (15 minutes, 5 tries). The link alone never shows a picture, because emails get forwarded.
- **Unsubscribing** works without signing in, from the link in the email or the mail app's own button, with "once a week" offered too.

In the SES sandbox, only addresses verified in the SES console can receive email, up to 200 a day. Sending to anyone else needs [production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html).

### Phone notifications and reminders

`/notifications` (and `/shared/notifications` for family) lets each person choose what they get. All of it is off until they turn it on:

| What | When | How |
|---|---|---|
| Possible obstruction | Once for each new thing, right away. Between 9 PM and 8 AM only if they chose that too | Notification (email alerts are separate, at most one a day) |
| Bedtime check | Once a day, at a time they choose from 7 to 10:30 PM | Notification |
| Weekly summary | Sunday evening | Email if they confirmed an address, otherwise a notification |

- **Limits.** Ring's design guide says at most one routine email or text a day, with control over each type, and leaves more for critical alerts. So emails keep the daily limit, and phones hear about each new thing. Things flagged within 10 minutes share one notification. The worker log says when a notification is held back, and why. The weekly summary and an alert never go to the same inbox on the same day; the later one waits.
- **Family turns.** The resident can have family told one at a time, 2, 4 or 8 hours apart, in an order they choose (`turns.py`). It stops when someone says they'll take care of it. Nights don't count. People who haven't turned on alerts are skipped.
- **Wording.** No message says a route is safe or clear. The bedtime check says what the newest usable picture showed, and says so when there is no picture from the last 6 hours. Family isn't told when that picture was taken, because it shows when someone was up.
- **Sending** (`push.py`) uses Web Push, so there is no app store, account or cost per message. Apple, Google, Mozilla and Microsoft deliver the messages but can't read them. Our signing key is made on first use and kept in the table (`APP / PUSH_KEY`). If it's ever lost, everyone has to turn notifications on again.
- **iPhones** only allow this for a site added to the Home Screen (iOS 16.4 or later). That copy may not share Safari's sign-in, so `/device-code` shows a code that works once, for 10 minutes, and `/code` accepts it.

**The timer.** An EventBridge schedule runs the Worker Lambda every 15 minutes with this exact input: `{"clearpath": "reminders"}`. Without it, alerts still go out when a picture is checked, but there is no bedtime check, weekly summary or next turn, and an alert found at night waits for the next picture. `CLEARPATH_BASE_URL` must be set on the Api and Worker Lambdas; without it, notifications are off.

### Limits and logs

Pages without a sign-in, code entry and "Update the route" are limited per network address or account (`limits.py`). The table counts, and keeps only a keyed hash of the address. Ring's events have no limit, because Ring doesn't send one again after a refusal. Requests that are larger than any of ours (64 KB, or 200 KB for Ring's events) are refused.

Logs never hold addresses, keys or picture links: `logs.py` goes over everything that is logged, including errors from libraries. `metrics.py` counts what the alarms in `infra/` watch.

### Account deletion

Ring requires deletion inside the app that covers every copy, a confirmation for the user, and an audit log of requests ([content policy 4.1.3](https://developer.amazon.com/docs/ring/content-policy.html)). There are two ways in, and both run `deletion.py`:

- **In ClearPath**: `/account/delete` lists what goes, and the resident ticks a box and presses Delete. They land on `/account/deleted`, which shows when it finished and a reference such as `CP-1A2B3C4D5E6F`.
- **In the Ring app**: removing ClearPath there sends `app_integration_removed`, and the worker deletes the same things.

What happens, in order: the tokens are deleted, then every picture under `images/<account>/` and `reference/<account>/`, then every DynamoDB item under `ACCOUNT#<account>`. **Anything new that is stored about a person has to live in one of those places**, or be added to `delete_account` in `store.py` or `images.py`. A message goes on the queue before anything is deleted, so if the API is cut off, the worker finishes about a minute later.

- **The resident still has to remove ClearPath in Ring.** With one-way account linking, Ring answers 403 when an app tries to remove itself. We ask Ring to pause the connection, and the confirmation page links to the resident's apps in Ring.
- **Audit log**: `DELETION#<reference>` items in the table, kept for 2 years, with the dates, where the request came from, and a SHA-256 hash of the account id. To check whether an account was deleted, hash its id and look for it.
- **Connecting again**: a removal only deletes what is older than itself. Every item has `saved_at` and every connection `installed_at`, so an event that arrives late can't delete a newer connection.
- **Backups**: production keeps 7 days of point-in-time recovery, so deleted data is gone from backups after a week. The proof of each deletion is also in the bucket under `deletions/`, so after restoring a backup `scripts/replay_deletions.py` can delete those accounts again. Never turn on versioning for the images bucket: deleted pictures would stay as old versions.
- **Logs and failed events** mention account and device ids. Keep every Lambda log group at 30 days or less (the CDK stack does; groups made by the console never expire). The dead-letter queue keeps events for 14 days.

## Local development

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt
pip install --no-deps -e .
pytest -q -n auto
ruff check --config pyproject.toml . ../infra ../scripts
```

Run the API with in-memory storage (pages and webhooks only; Ring can't call back to localhost):

```bash
cp ../.env.example ../.env   # fill in, then export the values
python -m clearpath.local    # http://127.0.0.1:8000
```

Try the walking-route page with your own `.jpg` files, without Ring or AWS:

```bash
CLEARPATH_SAMPLE_PICTURES=path/to/pictures python -m clearpath.local
# then open http://localhost:8000/local/sign-in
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
npm ci
npx cdk bootstrap               # once per account and region
npx cdk deploy -c alarmEmail=you@example.com   # stack ClearPath-staging, us-east-1 by default
```

Then store the Ring credentials in the secret the stack created (never in the repo):

```bash
aws secretsmanager put-secret-value --secret-id clearpath/staging/ring \
  --secret-string '{"client_id":"…","client_secret":"…","hmac_signing_key":"…"}'
```

Copy the four URL outputs into the Ring Developer Portal's **Account linking** form (and the webhook URL into its webhook field), add your Ring account as a test user, and connect ClearPath from the Ring app.

Use `-c stage=prod` for a production stack. In prod the table can't be deleted by accident and point-in-time recovery is on. It also needs `baseUrl`, `emailFrom`, `alarmEmail`, `supportEmail`, `operator` and `policyDate`, each with `-c name=value`, and refuses to be built without them.

The staging that is running was made by hand in the console, with the same names. Don't deploy `ClearPath-staging` into that account and region: the names would clash.

**Versions.** `requirements.txt` has the exact version and checksum of everything in the bundle, and the build refuses anything else. To add something, put it in `requirements.in` and run `scripts/lock.sh`. The checks look for known problems on every pull request and every Monday.

### Checking real images

```bash
export CLEARPATH_TABLE=clearpath-staging RING_SECRET_ARN=clearpath/staging/ring
python scripts/ring_images.py --account-id <ring account id> --hours 6
```

The account id is in the Api Lambda's logs (`account linked`). Images go to `./ring-images/`, which git ignores. Treat them as sensitive and delete them when you're done.

## Known gaps and open questions

- **The privacy policy and terms are drafts.** They need the business name, a contact address and someone's approval, ideally a lawyer's.
- **Camera vs sensor detection** uses "capabilities include `video`". Confirm it against the real device list.
- **Datacenter IPs** can get 406 from Ring until support allowlists the egress IP. Lambda has no fixed egress IP. If Ring needs one, add a VPC with a NAT gateway and an Elastic IP (about $35 a month).
- **Signing in on a second device** needs a code from a device that is signed in, or an emailed code if alerts are on. Without either, the resident has to remove ClearPath and connect again, which deletes their route.
- **Object names haven't been measured on real Ring pictures.** Check them on staging before the listing mentions them.
- **Custom domain**: staging uses the `execute-api` URL. Add a domain before certification so the URLs don't change between stacks.
