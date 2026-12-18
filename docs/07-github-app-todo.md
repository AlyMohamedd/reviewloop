# 07 To do by hand: GitHub App and login

These are the owner's steps for the GitHub App. **Status:** the worker half is built (ticket M2-GA-1, merged): the worker reads `GITHUB_APP_ID` and the key file, authenticates as the app, and carries the installation ID. The API and login half (M2-GA-2) is built too: the API reads `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `SESSION_SECRET` and `DASHBOARD_ALLOWED_LOGINS` (the api service only). What is left is **yours**: steps 1 to 4 below, and trying it against the real GitHub, which has not been done (the code was only tested against a fake).

## 1. Register the app
GitHub, Settings, Developer settings, GitHub Apps, New GitHub App.
- Homepage URL: the repository's URL.
- Webhook URL: `https://<your public host>/webhooks/github`. Webhook secret: a new value (`openssl rand -hex 32`).
- Callback URL (for dashboard login): `http://127.0.0.1:3000/auth/callback` for local use.

## 2. Permissions and events
| Permission | Level | Why |
|---|---|---|
| Pull requests | Read and write | Read the diff and the comments, post the review |
| Contents | Read-only | Diff access for private repositories |
| Metadata | Read-only | Required by GitHub |

Subscribe to the **Pull request** event only. Install the app only on the repositories to be reviewed.

## 3. Keys
- Generate a private key and keep the `.pem` file **outside the repository**, readable only by you. Never commit it or paste it into chat.
- Generate a client secret for login.

## 4. Environment variables the code will expect
| Variable | Value |
|---|---|
| `GITHUB_APP_ID` | The app's ID. Read by the worker (done) |
| `GITHUB_APP_PRIVATE_KEY_PATH` | Host path of the `.pem` file (forward slashes, also `C:/Users/me/key.pem`). Mounted read-only into the worker at `/run/secrets/github-app.pem` (done); never an environment variable |
| `GITHUB_APP_CLIENT_ID` | For login. Read by the API (done) |
| `GITHUB_APP_CLIENT_SECRET` | For login (done). The API only |
| `DASHBOARD_ALLOWED_LOGINS` | GitHub logins that may sign in, comma separated, case-insensitive; empty means nobody (done) |
| `SESSION_SECRET` | Signs the login session: 16+ characters, for example `openssl rand -hex 32`; empty or `change-me...` turns the login off (done) |
| `WEBHOOK_SECRET` | The secret from step 1 |

With `GITHUB_APP_ID` and the key set, the app is used and `GITHUB_TOKEN` is ignored. Half of it (an ID without a readable key, or a key without an ID) stops the worker at startup with a message in `docker compose logs worker`. Install the app on the repositories, then set `REVIEW_DRY_RUN=false` to post.

## Code changes
- Done (M2-GA-1): installation tokens in place of `GITHUB_TOKEN`, and the installation ID carried in the job.
- Done (M2-GA-1): the duplicate-comment check no longer uses `GET /user`; it recognises the app's own comment by its marker and its author `<slug>[bot]`.
- Done (M2-GA-2): who may sign in to the dashboard: OAuth web flow with the client ID and secret, the allowed logins, a signed `HttpOnly` session cookie of 8 hours. `DASHBOARD_TOKEN` stays as a bearer token for scripts and tests. Open the dashboard at exactly `http://127.0.0.1:3000`, the registered callback's host.
