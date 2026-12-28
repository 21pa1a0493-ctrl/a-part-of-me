"""Pocket Tarun: Amma and Nanna's private internal server."""
import os
from http.server import ThreadingHTTPServer

os.environ["POCKET_AUDIO_PREFIX"] = "F"
from companion_core import Handler, setting

class FamilyHandler(Handler):
    def do_GET(self):
        if self.path == "/":
            return self.send_json(200, {"status": "ok"})
        if self.path == "/family/health" or self.path.startswith("/audio/"):
            return super().do_GET()
        return self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path == "/family/chat":
            return super().do_POST()
        return self.send_json(404, {"error": "Not found"})

if __name__ == "__main__":
    port = int(setting("INTERNAL_PORT", "8002"))
    print("Family server ready on private port", port,
          "| API key configured:", bool(setting("GROQ_API_KEY")), flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), FamilyHandler).serve_forever()
