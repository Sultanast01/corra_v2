# Putting Corra online (getting the live link)

Corra stores data in an SQLite file, so it needs a host that **keeps files between restarts**. PythonAnywhere does this on its free plan, so it's the easiest choice.

## Option A: PythonAnywhere (recommended, free)

1. Create a free account at https://www.pythonanywhere.com. Your link will be `https://<username>.pythonanywhere.com`.
2. Open a **Bash console** and run:
   ```bash
   git clone https://github.com/<your-org>/corra.git
   cd corra
   python3.10 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   flask --app corra seed
   python -c "import secrets; print(secrets.token_hex(32))"   # copy this secret key
   ```
3. Go to the **Web** tab and click **Add a new web app**. Choose **Manual configuration** and then **Python 3.10**.
4. Under **Virtualenv**, enter `/home/<username>/corra/.venv`.
5. Click the **WSGI configuration file** link. Replace everything in it with:
   ```python
   import os, sys
   path = "/home/<username>/corra"
   if path not in sys.path:
       sys.path.insert(0, path)
   os.environ["CORRA_SECRET_KEY"] = "<paste the secret key>"
   from wsgi import app as application
   ```
6. Under **Static files**, add URL `/static/` with directory `/home/<username>/corra/corra/static`.
7. Turn on **Force HTTPS**, then click **Reload**. Your live link works.

To update later: open the console, `cd corra && git pull`, then click **Reload** on the Web tab.

> On the free plan, background threads may be paused. The reconciler also runs when you use the app. You can add a scheduled task for `cd ~/corra && .venv/bin/flask --app corra reconcile` every hour.

## Option B: Render

`render.yaml` is included: on Render, choose **New → Blueprint** and pick the repo. Be aware that on Render's free plan the disk is wiped on each deploy or restart. The demo data is re-seeded on each build, but new accounts disappear. That's fine for a demo, but PythonAnywhere is better for marking.

## Settings

| Variable | Purpose | Default |
|---|---|---|
| `CORRA_SECRET_KEY` | Signs login sessions. **Set this online.** | random per start (logs everyone out on restart) |
| `CORRA_DATABASE` | Path to the SQLite file | `instance/corra.sqlite3` |
| `CORRA_DEV_TOOLS` | `1` shows the "Add test money" button | `1` |
