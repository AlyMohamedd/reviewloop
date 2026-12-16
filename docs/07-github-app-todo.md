# 07 To do by hand: GitHub App and login

Nothing here has been built or registered. These are the owner's steps before the ticket M2-GA can start. The variable names below are proposals that the code **will** read; none is read today.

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
| `GITHUB_APP_ID` | The app's ID |
| `GITHUB_APP_PRIVATE_KEY_PATH` | Path of the `.pem` file, mounted read-only into the worker |
| `GITHUB_APP_CLIENT_ID` | For login |
| `GITHUB_APP_CLIENT_SECRET` | For login |
| `WEBHOOK_SECRET` | The secret from step 1 |

## Code changes the ticket will have to cover
- Installation tokens in place of `GITHUB_TOKEN`, and the installation ID carried in the job.
- The duplicate-comment check uses `GET /user`, which an app token cannot call; without a change the check would be off.
- Who may sign in to the dashboard, replacing the single `DASHBOARD_TOKEN`.
