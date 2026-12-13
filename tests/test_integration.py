"""End-to-end transport test using loopback fixtures, never a real HA instance."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ha_smart.engine import run
from ha_smart.config import Config
from ha_smart.ha import HomeAssistant
from ha_smart.store import Store
from ha_smart.model import Model

try:
    from websockets.sync.server import serve
except ImportError:
    serve = None


@unittest.skipIf(serve is None, "install requirements.txt for the loopback transport test")
class Integration(unittest.TestCase):
    def test_loopback(self):
        item = {"entity_id": "light.desk", "state": "off", "attributes": {"friendly_name": "台灯"}}
        registry = {
            "config/area_registry/list": [{"area_id": "lab", "name": "体验室"}],
            "config/device_registry/list": [],
            "config/entity_registry/list": [{"entity_id": "light.desk", "area_id": "lab"}],
            "config/entity_registry/get_entries": {
                "light.desk": {"entity_id": "light.desk", "aliases": ["阅读灯"]}},
            "get_states": [item],
        }
        def socket_handler(ws):
            ws.send(json.dumps({"type": "auth_required"}))
            assert json.loads(ws.recv())["type"] == "auth"
            ws.send(json.dumps({"type": "auth_ok"}))
            for message in ws:
                q = json.loads(message)
                ws.send(json.dumps({"id": q["id"], "type": "result", "success": True,
                                    "result": registry[q["type"]]}))

        posts = []

        class API(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, data):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                assert self.path == "/api/states"
                self.answer([item])

            def do_POST(self):
                posts.append(self.path)
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/services/light/turn_on":
                    assert data == {"entity_id": ["light.desk"]}
                    item["state"] = "on"
                    self.answer([item])
                else:
                    assert self.path == "/v1/responses"
                    guide = json.loads(data["input"])["catalog"]
                    code, = guide
                    assert "阅读灯" in guide[code]["aliases"] and "state" not in guide[code]
                    response = {"mode": "control", "actions": [{"op": "on", "ids": [code],
                                                               "number": None, "background": []}],
                                "remember": True}
                    self.answer({"status": "completed", "output": [
                        {"type": "message", "role": "assistant", "content": [
                            {"type": "output_text", "text": json.dumps(response)}]}]})

        host = "127.0.0.1"
        with serve(socket_handler, host, 0) as ws, ThreadingHTTPServer((host, 0), API) as api, \
             tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"NO_PROXY": host}):
            workers = [threading.Thread(target=x.serve_forever, daemon=True) for x in (ws, api)]
            for worker in workers:
                worker.start()
            try:
                url = f"http://{host}:{api.server_port}"
                ha = HomeAssistant(url, "fixture")
                ha._ws_url = f"ws://{host}:{ws.socket.getsockname()[1]}/api/websocket"
                model = Model(url + "/v1", "fixture", "demo")
                db = Store(Path(tmp) / "index.sqlite3")
                cfg = Config(url=url, dry_run=False, areas=("体验室",))
                for i in range(2):
                    item["state"] = "off"
                    result = run(db, cfg, ha, model, "打开阅读灯", "owner")
                    self.assertEqual(result.hit, bool(i))
                    self.assertEqual(item["state"], "on")
                self.assertEqual(posts, ["/v1/responses"] + ["/api/services/light/turn_on"] * 2)
            finally:
                api.shutdown()
                ws.shutdown()
                for worker in workers:
                    worker.join(timeout=3)
