"""A small Meko client: MCP tools for data, REST for decision traces. Standard library only."""
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request


class MekoError(RuntimeError):
    pass


def _token():
    token = os.environ.get("MEKO_TOKEN")
    if token:
        return token
    if shutil.which("meko"):
        out = subprocess.run(["meko", "token"], capture_output=True, text=True)
        if out.returncode == 0:
            return out.stdout.strip()
        raise MekoError(f"`meko token` failed: {out.stderr.strip()[-300:]}. In an agent's sandbox, allow this "
                        "command to run outside it, or set MEKO_TOKEN.")
    raise MekoError("No Meko token. Set MEKO_TOKEN, or install Meko so `meko token` works.")


class Meko:
    def __init__(self, datapack, base=None, token=None):
        self.base = (base or os.environ.get("MEKO_URL") or "http://127.0.0.1:7777").rstrip("/")
        self.token = token or _token()
        self.datapack_name = datapack
        self._datapack_id = None

    # transport -----------------------------------------------------------
    def _send(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                raw = res.read()
        except urllib.error.HTTPError as err:
            raise MekoError(f"{method} {path}: HTTP {err.code} {err.read().decode(errors='replace')[:300]}")
        except urllib.error.URLError as err:
            raise MekoError(f"Can't reach Meko at {self.base}: {err.reason}. Is it running (`meko start`)?")
        return json.loads(raw) if raw else None

    def tool(self, name, /, **args):
        """Call one MCP tool. Meko reports expected failures in-band, so check for them here."""
        reply = self._send("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {k: v for k, v in args.items() if v is not None}},
        })
        if "error" in reply:
            raise MekoError(f"{name}: {reply['error'].get('message')}")
        text = reply["result"]["content"][0]["text"]
        if reply["result"].get("isError"):
            raise MekoError(f"{name}: {text}")
        try:
            data = json.loads(text)
        except ValueError:
            raise MekoError(f"{name}: {text}")
        if isinstance(data, dict) and data.get("error"):
            raise MekoError(f"{name}: {data['error']} {data.get('detail', '')}".strip())
        return data

    def rest(self, path, **query):
        qs = "?" + urllib.parse.urlencode(query) if query else ""
        reply = self._send("GET", "/api/v1" + path + qs)
        if reply.get("error"):
            raise MekoError(f"GET {path}: {reply['error']}")
        return reply["data"]

    # datapack ------------------------------------------------------------
    @property
    def datapack(self):
        if not self._datapack_id:
            packs = self.rest("/datapacks")
            for pack in packs if isinstance(packs, list) else packs["datapacks"]:
                if self.datapack_name in (pack.get("datapack_name"), pack.get("name"), pack.get("datapack_id"), pack.get("id")):
                    self._datapack_id = pack.get("datapack_id") or pack["id"]
                    break
            else:
                raise MekoError(f"No datapack named {self.datapack_name!r}.")
        return self._datapack_id

    def delete_promoted(self, memory_id):
        query = urllib.parse.urlencode({"datapack_id": self.datapack})
        self._send("DELETE", f"/api/v1/promoted-memories/{urllib.parse.quote(memory_id, safe='')}?{query}")

    def create_datapack(self, description=""):
        reply = self._send("POST", "/api/v1/datapacks", {"name": self.datapack_name, "description": description})
        if reply.get("error"):
            raise MekoError(f"create datapack: {reply['error']}")
        return self.datapack
