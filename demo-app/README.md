# Posit FastAPI demo

Use this small app to check Python 3.11, FastAPI and URL routing on Workbench or Connect.
It has no database or sign-in. To run Data Mover itself, follow the
[Data Mover deployment guide](../docs/deploy.md).

## Set up the demo

Start in Bash at the repository root. For Workbench, use the terminal in your Workbench
session. Keep the same terminal open in `demo-app/` for the remaining steps.

```bash
cd demo-app
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## 1. Start it locally

```bash
python start.py
```

Open <http://127.0.0.1:8000>. A successful check has all of these results:

- the page says **The FastAPI demo is running**;
- **Call the JSON endpoint** returns a payload with `"status": "ok"`;
- **About this check** opens and its return link works; and
- <http://127.0.0.1:8000/health> returns `{"status":"ok"}`.

Stop the server with `Ctrl+C`.

## Run the tests

The test suite exercises every route, simulated Connect and Workbench prefixes, unsafe-prefix
fallback, `rserver-url` parsing and errors, and the arguments passed to Uvicorn:

```bash
python -m pip install -r requirements-dev.txt
pytest
```

The repository-level `make check` command also runs this suite in CI.

## 2. Start it in Posit Workbench

After [setup](#set-up-the-demo), start the server from `demo-app/`.

```bash
python start.py
```

Open the demo on port 8000 in **Proxied Servers** or use the printed HTTPS link. If the
terminal shows only a path, open it under your Workbench origin. The launcher uses
`UVICORN_ROOT_PATH` when available on port 8000. Otherwise, it uses `rserver-url`
when `RS_SERVER_URL` is set. The path changes with the session and port.

To switch ports, stop the process with **Ctrl+C** and run the following command.

```bash
DEMO_PORT=8050 python start.py
```

Repeat the [local checks](#1-start-it-locally) using the Workbench URL, including its prefix.
The home page should show the session path.

## 3. Deploy it to Posit Connect

After [setup](#set-up-the-demo), install the publishing CLI in the active environment.

```bash
python -m pip install --upgrade rsconnect-python
```

Register your Connect server once. Replace the server URL and paste your Connect API key
at the hidden prompt. Skip this block if `my-connect` already points to the intended server.

```bash
(
  read -rsp 'Connect API key: ' CONNECT_API_KEY
  printf '\n'
  export CONNECT_API_KEY
  rsconnect add --server https://connect.example.com/ --name my-connect
)
```

Publish from **`demo-app/`**. Running this command in the parent directory would bundle
the wrong application.

```bash
rsconnect deploy fastapi \
  --name my-connect \
  --title "FastAPI deployment check" \
  --entrypoint app:app \
  --exclude tests \
  --exclude requirements-dev.txt \
  ./
```

Connect prints the content URL after a successful deployment. Open it and repeat the four checks
from the local section. The home page's detected base path should show the Connect content path,
and the JSON button should still work.

The Connect process imports `app:app` directly. It does not run `start.py`; Connect owns the ASGI
server and supplies the application base URL at request time.

## What success tells us

| Result | What it verifies |
|---|---|
| Home page loads | Python, dependency restore, ASGI import, and HTML responses work |
| JSON button works | Browser requests retain the Connect/Workbench URL prefix |
| About and return links work | Server-generated navigation retains the prefix |
| `/health` works | Direct route access works through the proxy |

For PostgreSQL, authentication, email and real transfers, continue with the
[full deployment guide](../docs/deploy.md).

## Troubleshooting

### Workbench says `rserver-url` is missing

The normal binary is `/usr/lib/rstudio-server/bin/rserver-url`. If your installation puts it
elsewhere, point the launcher to it:

```bash
RSERVER_URL_BIN=/custom/path/rserver-url python start.py
```

If the utility is unavailable, ask the Workbench administrator whether local web-server proxying
is enabled and where `rserver-url` is installed.

### The Workbench page loads but links or the JSON button return 404

Confirm that you used `python start.py`, not plain `uvicorn app:app`. The launcher supplies the
dynamic Workbench root path to Uvicorn. Restart it and use the newly printed URL.

### Connect cannot find `app`

Run the deployment command from inside `demo-app` and retain `--entrypoint app:app`. The first
`app` is `app.py`; the second is the FastAPI object inside it.

### Connect cannot install a package or match Python

Check the deployment log and confirm that Connect exposes a Python 3.11 runtime and can reach its
configured Python package repository. This demo declares Python `>=3.11,<3.12` and lists only
FastAPI and Uvicorn as runtime dependencies.

### Connect deploys successfully but access is denied

Open the content settings in Connect and grant yourself or the intended viewers access. This is a
content permission issue rather than an application startup issue.

## Official references

- [Posit Connect: FastAPI](https://docs.posit.co/connect/user/fastapi/)
- [Posit Connect: publishing from the command line](https://docs.posit.co/connect/user/publishing-cli/)
- [Posit Workbench: proxying web servers](https://docs.posit.co/ide/server-pro/user/vs-code/guide/proxying-web-servers.html)
