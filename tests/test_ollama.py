"""The Ollama provider path, against a stand-in server on localhost."""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import app.llm_runtime as llm_runtime
from app import llm_telemetry, prd_extractor


class _Handler(BaseHTTPRequestHandler):
    reply = {"demand_adjustment": 0.1, "sentiment": "positive"}
    seen = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(body)
        out = {"message": {"content": json.dumps(type(self).reply)}, "prompt_eval_count": 50, "eval_count": 20}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class OllamaProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.env = {
            "LLM_PROVIDER": "ollama",
            "OLLAMA_MODEL": "test-model",
            "OLLAMA_URL": f"http://127.0.0.1:{cls.server.server_port}",
            "ENABLE_LLM_AGENTS": "true",
        }

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_agent_call_goes_to_ollama_with_schema(self):
        schema = {"type": "object", "properties": {"demand_adjustment": {"type": "number"}}}
        with patch.dict(os.environ, self.env):
            runner = llm_runtime.JsonAgentRunner()
            token = llm_telemetry.start_run()
            out = runner.run_json_agent(name="customer", instruction="i", prompt="p", output_schema=schema)
            calls = llm_telemetry.end_run(token)
        self.assertEqual(out["demand_adjustment"], 0.1)
        self.assertEqual(_Handler.seen[-1]["format"], schema)
        self.assertEqual(_Handler.seen[-1]["model"], "test-model")
        self.assertEqual(calls[0]["provider"], "ollama")
        self.assertEqual((calls[0]["input_tokens"], calls[0]["output_tokens"]), (50, 20))

    def test_prd_extraction_uses_ollama(self):
        _Handler.reply = {"product_name": "Snackr", "features": ["a"], "price": 99}
        try:
            with patch.dict(os.environ, self.env):
                out = prd_extractor.extract_prd_fields("# Snackr\nPrice: 99")
        finally:
            _Handler.reply = {"demand_adjustment": 0.1, "sentiment": "positive"}
        self.assertEqual(out["extraction_mode"], "ollama")
        self.assertEqual(out["product_name"], "Snackr")

    def test_server_down_falls_back(self):
        env = dict(self.env, OLLAMA_URL="http://127.0.0.1:9")
        with patch.dict(os.environ, env):
            out = prd_extractor.extract_prd_fields("# Snackr\nPrice: 99")
        self.assertEqual(out["extraction_mode"], "heuristic")


if __name__ == "__main__":
    unittest.main()


def test_http_errors_are_classified_by_status_code():
    import io
    import urllib.error

    from app.llm_runtime import _classify_error

    def err(code):
        return urllib.error.HTTPError("http://localhost:11434/api/chat", code, "x", {}, io.BytesIO(b'{"error":"model not found"}'))

    assert _classify_error(err(404)) == "error:http_404"
    assert _classify_error(err(429)) == "rate_limited"
    assert _classify_error(err(503)) == "server_error"


def test_json_is_found_inside_extra_text():
    from app.llm_runtime import _extract_json_text

    assert _extract_json_text('<think>hmm</think> Here: {"demand": 0.6} done') == {"demand": 0.6}
    assert _extract_json_text('{"demand": 0.6, "reasoning": "cut off') is None
