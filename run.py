"""Start the agent and the workspace: python run.py [--reset]"""
import socket
import sys
import threading
from pathlib import Path

from followup import agent, clock, config, db, web


def main():
    problems = config.problems()
    if problems:
        raise SystemExit("Fix these in .env first:\n  - " + "\n  - ".join(problems))
    with socket.socket() as probe:      # before --reset, which would delete the other copy's data
        if probe.connect_ex(("127.0.0.1", config.PORT)) == 0:
            raise SystemExit(f"Port {config.PORT} is in use. The agent is probably already running: stop it first, "
                             "or two copies would send every email twice.")
    if "--reset" in sys.argv:
        for suffix in ("", "-wal", "-shm"):
            Path(config.DB_PATH + suffix).unlink(missing_ok=True)
    conn = db.connect()
    db.init(conn)
    clock.init(conn)
    conn.close()
    threading.Thread(target=agent.run_forever, daemon=True).start()
    print(f"Workspace: http://127.0.0.1:{config.PORT}")
    web.app.run(host="127.0.0.1", port=config.PORT, threaded=True)


if __name__ == "__main__":
    main()
