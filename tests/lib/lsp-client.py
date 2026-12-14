#!/usr/bin/env python3
"""Minimal LSP client that drives vscode-html-languageserver through the requests
an editor makes and checks its responses against the test workspace.

Usage: lsp-client.py WORKSPACE
"""

import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys

TIMEOUT = 60


class Client:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.next_id = 0
        self.diagnostics = {}
        self.waiting_for = "server startup"

    def send(self, msg):
        msg["jsonrpc"] = "2.0"
        body = json.dumps(msg).encode()
        self.writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.writer.flush()

    def read(self):
        length = None
        while True:
            line = self.reader.readline()
            if not line:
                raise RuntimeError("server closed the connection")
            line = line.strip()
            if not line:
                break
            name, _, value = line.decode().partition(":")
            if name.lower() == "content-length":
                length = int(value)
        if length is None:
            raise RuntimeError("missing Content-Length in server response")
        body = self.reader.read(length)
        if len(body) != length:
            raise RuntimeError("server closed the connection mid-message")
        return json.loads(body)

    def handle(self, msg):
        """Handle a server-initiated request or notification."""
        method = msg.get("method")
        if method == "textDocument/publishDiagnostics":
            params = msg["params"]
            self.diagnostics[params["uri"]] = params["diagnostics"]
        if method == "window/logMessage" and msg["params"]["type"] <= 2:
            print(msg["params"]["message"], file=sys.stderr)
        if "id" not in msg:
            return
        result = None
        if method == "workspace/configuration":
            result = [None for _ in msg["params"]["items"]]
        self.send({"id": msg["id"], "result": result})

    def request(self, method, params):
        self.waiting_for = method
        self.next_id += 1
        rid = self.next_id
        self.send({"id": rid, "method": method, "params": params})
        while True:
            msg = self.read()
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError("%s failed: %s" % (method, msg["error"]))
                return msg["result"]
            self.handle(msg)

    def notify(self, method, params):
        self.send({"method": method, "params": params})

    def wait_diagnostics(self, uri):
        self.waiting_for = "diagnostics for " + uri
        while uri not in self.diagnostics:
            self.handle(self.read())
        return self.diagnostics[uri]


def check(cond, msg, *args):
    if not cond:
        raise RuntimeError(msg % args)


def messages(diags):
    return [d["message"] for d in diags]


def run(client, root):
    root_uri = root.as_uri()
    result = client.request(
        "initialize",
        {
            "processId": os.getpid(),
            "rootUri": root_uri,
            "workspaceFolders": [{"uri": root_uri, "name": root.name}],
            # the server only offers formatting when asked to provide a formatter
            "initializationOptions": {"provideFormatter": True},
            "capabilities": {
                "workspace": {"configuration": True},
                "textDocument": {
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "publishDiagnostics": {},
                    "completion": {"completionItem": {"snippetSupport": True}},
                },
            },
        },
    )
    caps = result["capabilities"]
    print("capabilities: %s" % sorted(caps))
    for cap in (
        "hoverProvider",
        "completionProvider",
        "documentSymbolProvider",
        "documentFormattingProvider",
    ):
        check(caps.get(cap), "server does not advertise %s", cap)
    client.notify("initialized", {})

    def open_doc(name):
        path = root / name
        text = path.read_text()
        uri = path.as_uri()
        client.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": "html",
                    "version": 1,
                    "text": text,
                }
            },
        )
        return uri

    # a valid HTML document should have no diagnostics
    valid = open_doc("valid.html")
    diags = client.wait_diagnostics(valid)
    errors = [d for d in diags if d.get("severity") == 1]  # 1 = Error
    check(not errors, "unexpected error diagnostics for valid.html: %s", messages(errors))

    # the embedded script in broken.html is a syntax error, which the
    # JavaScript mode reports as an error diagnostic
    broken = open_doc("broken.html")
    diags = client.wait_diagnostics(broken)
    print("diagnostics for broken.html: %s" % messages(diags))
    check(
        any(d.get("severity") == 1 for d in diags),
        "expected an error diagnostic for broken.html, got %s",
        diags,
    )

    # Hover on the h1 element in valid.html.
    hover = client.request(
        "textDocument/hover",
        {"textDocument": {"uri": valid}, "position": {"line": 6, "character": 5}},
    )
    check(
        hover and "h1" in str(hover["contents"]),
        "unexpected hover result: %s",
        hover,
    )

    # A document-local completion exercises the parser and tag index.
    partial = open_doc("partial.html")
    client.wait_diagnostics(partial)
    result = client.request(
        "textDocument/completion",
        {"textDocument": {"uri": partial}, "position": {"line": 3, "character": 5}},
    )
    items = result["items"] if isinstance(result, dict) else result
    labels = sorted(item["label"] for item in (items or []))
    check("h1" in labels, "expected 'h1' completion, got %s", labels)

    # the outline lists the elements in the document
    symbols = client.request(
        "textDocument/documentSymbol", {"textDocument": {"uri": valid}}
    )
    names = [s["name"] for s in symbols]
    print("symbols: %s" % names)
    check(
        any(name.startswith("h1") for name in names),
        "expected an 'h1' element in document symbols, got %s",
        names,
    )

    # formatting is built into the server, no external formatter is needed
    messy = (root / "ugly.html").read_text()
    ugly = open_doc("ugly.html")
    client.wait_diagnostics(ugly)
    edits = client.request(
        "textDocument/formatting",
        {
            "textDocument": {"uri": ugly},
            "options": {"tabSize": 2, "insertSpaces": True},
        },
    )
    check(edits, "expected formatting edits for ugly.html")
    formatted = apply_edits(messy, edits)
    check(
        "  <h1>Hello</h1>" in formatted,
        "unexpected formatted document: %r",
        formatted,
    )

    client.request("shutdown", None)
    client.notify("exit", None)


def apply_edits(text, edits):
    lines = text.splitlines(keepends=True)

    def offset(pos):
        return sum(len(l) for l in lines[: pos["line"]]) + pos["character"]

    for edit in sorted(edits, key=lambda e: offset(e["range"]["start"]), reverse=True):
        start = offset(edit["range"]["start"])
        end = offset(edit["range"]["end"])
        text = text[:start] + edit["newText"] + text[end:]
    return text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace")
    args = parser.parse_args()

    root = pathlib.Path(args.workspace).resolve()

    with subprocess.Popen(
        ["vscode-html-languageserver", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as server:
        client = Client(server.stdout, server.stdin)

        def timed_out(_signum, _frame):
            raise TimeoutError("timed out waiting for " + client.waiting_for)

        # Bound blocking reads, including a response that stops mid-message.
        signal.signal(signal.SIGALRM, timed_out)
        signal.alarm(TIMEOUT)
        try:
            run(client, root)
            client.waiting_for = "server exit"
            server.wait()
        finally:
            signal.alarm(0)
            if server.poll() is None:
                server.kill()

    print("server exited with %d" % server.returncode)
    return server.returncode


if __name__ == "__main__":
    sys.exit(main())
