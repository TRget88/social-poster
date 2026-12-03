# Poster

A small tool that publishes the posts you approved from the weekly drafts CSV. It is one Python file with nothing to install.

It handles X, your LinkedIn profile, Bluesky, Mastodon and Discord. It does not handle Instagram, TikTok, YouTube, the LinkedIn company page, Threads, Facebook or Reddit. Rows for those show as `manual`, so the whole week still sits in one list, and you post them by hand or through Buffer.

It was built for [Nurbly](https://nurbly.com), version control for CAD. The config in this repo is the one Nurbly uses, so change the account names to your own.

## Layout

The tool expects to sit beside the folders it works on.

```text
your-project/
  poster/    this repo
  posts/     the weekly CSV files, and the tool's own records
  media/     the images and clips the CSV names
```

To keep the CSV files somewhere else, change `posts_dir` in `poster.config.json`. Media paths are looked up from the folder that holds `posts`.

## Where things stand

- The unit tests pass. They use a fake network, so they prove the logic (approval, timing, once only, the shape of each request) and nothing about the real services.
- No live call has been made to any platform. Each publisher was written from that platform's documentation and has never met the real thing. Media uploads are the least certain part.
- Treat the first live post on each platform as a test. Run it by hand and look at the result before you put anything on a timer.

## How it keeps you safe

1. Nothing goes out unless you approved that exact row. The approval is tied to the date, time, platform, account, text, media and link. Change any of them and the row needs a new approval.
2. `run` is a dry run. It only publishes when you add `--live`.
3. Each row goes out once. The tool writes a note before it sends, so a crash in the middle can't cause a second post.
4. A failed post is never tried again on its own. You look at it and decide.
5. A post more than 12 hours late is skipped. A PC that was off all weekend won't dump a week of posts on Monday.
6. A row can't be approved while it still has a `[placeholder]`, runs over the platform's length limit, or names a media file that isn't there.
7. Your keys stay in the `.env` file on your machine. The tool never prints them or writes them to the log.

Approving is your step. Don't hand it to an agent, a script or a timer.

## What it can post

| Platform | Text limit it enforces | One image | Video |
| --- | --- | --- | --- |
| X | 280, with every link counted as 23 | Yes, up to 5 MB | Not built, post those by hand |
| LinkedIn profile | 3,000 | Yes | Yes |
| Bluesky | 300 | Yes, up to 1 MB | Not built |
| Mastodon | 500 | Yes | Yes |
| Discord | 2,000 | Yes, up to 10 MB | Yes, up to 10 MB |

It posts one message per row. It does not thread, reply, repost, pin or add a first comment. When a LinkedIn row has a value in the `link` column, the tool reminds you to add it as the first comment.

## Set up

You need Python 3.9 or newer. Open a terminal in this folder for every command below.

Copy `.env.example` to `.env`, then fill in only the platforms you want. Start with Discord or Bluesky, since each takes a few minutes and costs nothing.

The menu names below are from memory and each site moves them around. If one is missing, search that site's settings for the word.

### Discord

1. Open the server, then Server Settings, Integrations, Webhooks.
2. Make one webhook for each channel the tool should post in (`welcome`, `announcements`, `show-your-work`, `questions`).
3. Copy each webhook address into the matching line of `.env`.

Anyone who has a webhook address can post in that channel, so treat it like a password.

For a first test, make a private channel that only you can see, add a webhook for it and put the address in `DISCORD_TEST_WEBHOOK`. A row whose account is `test` goes there.

### Bluesky

1. Open Settings, Privacy and Security, App Passwords, and add one.
2. Put it in `BLUESKY_NURBLY_APP_PASSWORD`. Never use the account password here.

### Mastodon

1. Open Preferences, Development, New application.
2. Tick the scopes `write:statuses`, `write:media` and `read:accounts`.
3. Copy the access token into `MASTODON_TOKEN` and the server address into `MASTODON_INSTANCE`.

### LinkedIn

1. Create an app at `https://www.linkedin.com/developers/apps`. It asks for a company page to tie the app to.
2. On the app's Products tab, add Share on LinkedIn and Sign In with LinkedIn using OpenID Connect.
3. Open the token generator at `https://www.linkedin.com/developers/tools/oauth/token-generator`, pick the app, tick `openid`, `profile` and `w_member_social`, and sign in as yourself.
4. Put the token in `LINKEDIN_FOUNDER_TOKEN` and the day it runs out in `LINKEDIN_FOUNDER_TOKEN_EXPIRES`.

The token lasts about 60 days, then you repeat steps 3 and 4. This posts to your profile only. Posting as the company page needs a LinkedIn review that a one person company is unlikely to pass, so that stays manual.

### X

X charges for each post made through its API. Check the current price in the developer console before you turn this on.

1. Sign in to the developer console at `https://developer.x.com` and create an app.
2. In the app's user authentication settings, set the permissions to read and write and the callback address to `http://127.0.0.1:8721/callback`.
3. Copy the OAuth 2.0 client ID into `X_CLIENT_ID`. If the app type gave you a client secret, put it in `X_CLIENT_SECRET`.
4. Sign in to X in your browser as your personal account, then run the first command below and open the address it prints.
5. Sign in to X as the brand account, then run the second command.

```powershell
python poster.py auth x founder
```

```powershell
python poster.py auth x nurbly
```

Each run ends by naming the account it was approved for. If it names the wrong one, switch accounts in the browser and run it again. The sign-in is kept in `.tokens.json` in this folder and renews itself. Treat that file like a password.

### Check it

```powershell
python poster.py check
```

This signs in to every account and reports who it reached. It posts nothing. A line that starts with `not set` is an account you have not filled in yet, and `not ok` is one that failed.

## The CSV

The tool reads every `.csv` file in the `posts` folder. The header is `date,time,platform,account,text,media,link`.

| Column | What goes in it |
| --- | --- |
| date | `2026-12-14` |
| time | `09:15`, on the clock of the machine that runs the tool |
| platform | `x`, `linkedin`, `bluesky`, `mastodon` or `discord`. Anything else is shown as manual. |
| account | A name from the table below |
| text | The post, exactly as it should appear |
| media | Empty, or a file path from the project folder such as `media/truck-render.png` |
| link | Optional. For LinkedIn, the link to add as the first comment. |

| Platform | Account names it knows | Posts as |
| --- | --- | --- |
| x | `founder`, `personal`, `owner` | Your own X account |
| x | `nurbly`, `nurbly_platform`, `brand` | The Nurbly X account |
| linkedin | `founder`, `personal`, `owner` | Your LinkedIn profile |
| bluesky | `nurbly`, `nurbly.bsky.social` | The Nurbly Bluesky account |
| mastodon | `founder`, `nurbly`, `nurbly_platform` | Whichever account the token belongs to |
| discord | `welcome`, `announcements`, `show-your-work`, `questions`, `test` | That channel's webhook |

To add or rename an account, edit `poster.config.json`. Each entry has a platform, the names a row may use, and the prefix of its lines in `.env`.

## Each week

```powershell
python poster.py list
```

Shows every row in the newest CSV with its state.

```powershell
python poster.py review
```

Shows each post in full and asks whether to approve it. Fix the text in the CSV first, because any later edit removes the approval.

```powershell
python poster.py run
```

A dry run. It prints what would go out right now and sends nothing.

```powershell
python poster.py run --live
```

Publishes every approved row whose time has come.

## All commands

| Command | What it does |
| --- | --- |
| `list [file] [--all]` | Show rows and their states |
| `review [file]` | Approve or skip posts one at a time |
| `approve [file] --ids 1,2` | Approve rows by number without reading them |
| `approve [file] --all` | Approve every row that is ready |
| `unapprove [file] --ids 1,2` | Take approvals back (`--all` for the whole file) |
| `run` | Dry run |
| `run --live` | Publish what is approved and due |
| `retry [file] --ids 3` | Clear a failed row so the next live run sends it |
| `mark-posted [file] --ids 3` | Record a row you posted by hand |
| `check` | Test every account without posting |
| `auth x <account>` | One time sign in for an X account |

Add `--now 2026-12-14T09:20` before the command to see what the tool would do at another time, for example `python poster.py --now 2026-12-14T09:20 run`.

## Row states

| State | Meaning |
| --- | --- |
| manual | Not a platform or account the tool handles. Post it by hand. |
| blocked | Something must be fixed first. `list` says what. |
| unapproved | Ready for you to review |
| waiting | Approved, and its time has not come |
| due | Approved and ready. The next live run sends it. |
| posted | Done |
| failed | The platform refused it. Nothing more happens until you act. |
| unknown | A send started and never finished. Look at the account before doing anything. |
| missed | Approved, and more than 12 hours late. Post it by hand or give it a new time. |

## Running it on a timer

Do this only after one live post has worked on each platform you use.

### On this PC

Run these lines in PowerShell from this folder. They add a task that starts a live run every 15 minutes while you are signed in. Only approved rows go out, and the PC has to be on at the time.

```powershell
$python = (Get-Command pythonw).Source
$folder = (Get-Location).Path
$action = New-ScheduledTaskAction -Execute $python -Argument "poster.py run --live" -WorkingDirectory $folder
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName "Social poster" -Action $action -Trigger $trigger
```

To remove it again.

```powershell
Unregister-ScheduledTask -TaskName "Social poster" -Confirm:$false
```

### On a Linux machine that stays on

A machine that is always on suits a timer better. Copy the `poster`, `posts` and `media` folders there, keep them in step with your PC, and approve on the copy that the timer reads. Then add this line with `crontab -e`, with the real path in place of the example.

```bash
*/15 * * * * cd /home/you/project/poster && /usr/bin/python3 poster.py run --live >> ../posts/cron.log 2>&1
```

Two things to know first. Times in the CSV are read on the clock of the machine that runs the tool, so check that it is set to your time zone. And the X sign-in can live on one machine only, because X replaces it at every renewal.

## When something goes wrong

- A row is `failed`. Run `list` to read the reason. Look at the account to make sure nothing went out, fix the cause, then run `retry --ids` with the row number.
- A row is `unknown`. The tool stopped in the middle of a send. Look at the account. If the post is there, run `mark-posted`. If not, run `retry`.
- A row is `missed`. Post it by hand and run `mark-posted`, or change its time in the CSV and approve it again.
- X says the authorization has expired. Run `auth x` for that account again.
- LinkedIn answers 401. The token ran out. Make a new one.

Every send and every failure is written to `posts/poster.log`.

## Files it writes

| File | What it holds |
| --- | --- |
| `posts/approvals.json` | The rows you approved |
| `posts/posted.json` | What was sent, what failed, and where each post is |
| `posts/poster.log` | A line for each approval, send and failure |
| `.tokens.json` in this folder | The X sign-ins and your LinkedIn member id. Keep it private. |

The `.gitignore` keeps `.env` and `.tokens.json` out of the repo. Never commit either one.

## Tests

```powershell
python -m unittest
```

## Licence

MIT. See [LICENSE](LICENSE).
