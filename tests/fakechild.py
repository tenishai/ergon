"""A stand-in child for supervisor tests: python fakechild.py <mode> [port] [pidfile]."""
import http.server
import os
import signal
import subprocess
import sys
import time

mode = sys.argv[1]
if mode == "serve":
    port = int(sys.argv[2])

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 401)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    print("serving", flush=True)
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
elif mode == "exit78":
    print("loading config", flush=True)
    print("ConfigError: CABAL_MASTER_KEY is unset", flush=True)
    sys.exit(78)
elif mode == "hang":
    time.sleep(3600)
elif mode == "die-soon":
    time.sleep(0.5)
    print("fatal: lost the database", flush=True)
    sys.exit(3)
elif mode == "grandchild":
    # Leaves a SIGTERM-ignoring grandchild in our process group, then exits on SIGTERM itself.
    code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(3600)"
    g = subprocess.Popen([sys.executable, "-c", code])
    with open(sys.argv[3], "w") as f:
        f.write(str(g.pid))
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    time.sleep(3600)
