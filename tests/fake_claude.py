"""A scripted stand-in for the Claude API, so the end-to-end test is free and repeatable.

It reads real tool results from the conversation, and invents evidence once to check that twokey refuses it.
"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


def results(messages):
    return [b for m in messages if m["role"] == "user" and isinstance(m["content"], list)
            for b in m["content"] if b["type"] == "tool_result"]


def text(result):
    content = result["content"]
    return content if isinstance(content, str) else content[0]["text"]


def next_calls(messages):
    done = results(messages)
    if not done:
        return [("describe_deployment", {}), ("list_pods", {})]
    if len(done) == 2:
        pods = json.loads(text(done[1]))
        return [("read_logs", {"pod": next(p["pod"] for p in pods if not p["ready"]), "previous": False})]
    proposal = {"cause": "Revision 2 starts without DATABASE_URL and exits.", "action": "rollback", "revision": 1,
                "replicas": 0, "next_step": "Add DATABASE_URL to the release and deploy again."}
    if len(done) == 3:
        return [("propose", {**proposal, "evidence": ["the disk is full on node 4"]})]
    assert done[-1]["is_error"], "invented evidence was accepted"
    line = next(line for line in text(done[2]).splitlines() if "FATAL" in line)
    return [("propose", {**proposal, "evidence": [line]})]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request["messages"]
        body = json.dumps({
            "id": f"msg_{len(messages)}", "type": "message", "role": "assistant", "model": request["model"],
            "content": [{"type": "tool_use", "id": f"toolu_{len(messages)}_{i}", "name": name, "input": arguments}
                        for i, (name, arguments) in enumerate(next_calls(messages))],
            "stop_reason": "tool_use", "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    HTTPServer(("", 8080), Handler).serve_forever()
