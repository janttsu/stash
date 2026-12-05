"""stash-linkcheck.py and the model: the default model and context, thinking off, a model that cannot think.

  .venv/bin/python tests/linkcheck_model.py

A fake Ollama on a free local port answers /api/chat; no model and no Stash are needed.
"""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "stash-linkcheck.py"
spec = importlib.util.spec_from_file_location("linkcheck", SCRIPT)
lc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lc)

VERDICT = {"verdict": "exists", "reason": "the page is there", "tags": []}


class Fake(BaseHTTPRequestHandler):
    refuse_think = False
    bodies: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.bodies.append(body)
        if Fake.refuse_think and "think" in body:
            out = json.dumps({"error": f'"{body["model"]}" does not support thinking'}).encode()
            self.send_response(400)
        else:
            out = json.dumps({"message": {"role": "assistant", "content": json.dumps(VERDICT)}}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def run(refuse_think: bool) -> list:
    Fake.refuse_think, Fake.bodies = refuse_think, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        a = SimpleNamespace(model=lc.MODEL, num_ctx=65536, tags=False, tag_language=None,
                            ollama=f"http://127.0.0.1:{server.server_port}")
        answer = lc.judge(a, {"title": "Example", "tags": []}, {"status": 200, "title": "Example"}, [])
    finally:
        server.shutdown()
    assert answer["verdict"] == "exists", answer
    return Fake.bodies


def main() -> None:
    assert lc.MODEL == "qwen4:35b-a3b-64k", lc.MODEL

    bodies = run(refuse_think=False)
    assert len(bodies) == 1, bodies
    assert bodies[0]["model"] == "qwen4:35b-a3b-64k"
    assert bodies[0]["think"] is False, "thinking is off: a verdict needs no hidden thoughts"
    print("ok  default model qwen4:35b-a3b-64k, thinking off")

    bodies = run(refuse_think=True)
    assert len(bodies) == 2 and "think" in bodies[0] and "think" not in bodies[1], bodies
    print("ok  a model that cannot think is asked again without think")

    src = SCRIPT.read_text()
    assert "default=65536" in src, "--num-ctx must default to the tag's 64k, or Ollama reloads at a smaller context"
    print("ok  --num-ctx defaults to 65536")


if __name__ == "__main__":
    main()
