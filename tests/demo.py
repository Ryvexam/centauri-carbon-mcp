"""Run the real HTTP server and panel against the simulator, to look at the panel without a printer.

    uv run python tests/demo.py [printing|paused|idle]

Needs ffmpeg. Open http://127.0.0.1:8799/#token=demo-token-demo-token-demo-token-demo
"/host" shows the panel in an iframe through a minimal MCP Apps host, as Claude does.
"""

import asyncio
import base64
import subprocess
import sys

from fake_printer import FakePrinter
from starlette.responses import HTMLResponse

import fake_printer
from centauri_carbon_mcp.printer import Printer
from centauri_carbon_mcp.server import PANEL_HTML, build_server, http_app

TOKEN = "demo-token-demo-token-demo-token-demo"
PORT = 8799

HOST = """<!doctype html><meta charset=utf-8><body style="margin:20px;background:#eee;font:14px sans-serif">
<p id=log>waiting</p><iframe id=f sandbox="allow-scripts" style="width:700px;height:80px;border:1px solid #ccc;border-radius:12px"></iframe>
<script>
const f=document.getElementById("f"), calls=[];
addEventListener("message", async e=>{ if(e.source!==f.contentWindow) return; const m=e.data; let result;
  if(m.method==="ui/initialize") result={protocolVersion:"2026-01-26",hostInfo:{name:"demo",version:"1"},hostCapabilities:{},
    hostContext:{theme:"dark",displayMode:"inline",availableDisplayModes:["inline","pip"],styles:{variables:{"--color-background-primary":"#30302e","--color-text-primary":"#faf9f5"}}}};
  else if(m.method==="ui/notifications/size-changed"){ f.style.height=m.params.height+"px"; return }
  else if(m.method==="ui/request-display-mode") result={mode:m.params.mode};
  else if(m.method==="tools/call"){ calls.push(m.params.name); document.getElementById("log").textContent="ok "+[...new Set(calls)].join(", ");
    const r=await fetch("/mcp",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer %s"},body:JSON.stringify(m)}); f.contentWindow.postMessage(await r.json(),"*"); return }
  if(m.id!==undefined) f.contentWindow.postMessage({jsonrpc:"2.0",id:m.id,result},"*");
});
f.srcdoc=new TextDecoder().decode(Uint8Array.from(atob("%s"),c=>c.charCodeAt(0)));
</script>"""


def test_picture() -> bytes:
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360", "-frames:v", "1", "-f", "mjpeg", "-"]
    return subprocess.run(command, capture_output=True, check=True).stdout


async def main() -> None:
    import uvicorn

    fake_printer.JPEG = test_picture()
    async with FakePrinter().run() as fake:
        state = sys.argv[1] if len(sys.argv) > 1 else "printing"
        if state != "idle":
            fake.print_job({"printing": 13, "paused": 6}[state], "/local/ECC_0.4_Wall Bracket_Elegoo PLA _0.2_1h42m.gcode")
            fake.status |= {"TempOfNozzle": 209.7, "TempTargetNozzle": 210, "TempOfHotbed": 59.8, "TempTargetHotbed": 60}
            fake.status["CurrentFanSpeed"] = {"ModelFan": 100, "AuxiliaryFan": 70, "BoxFan": 30}
        gate = http_app(build_server(Printer(host="127.0.0.1", **fake.ports)), TOKEN)
        page = HOST % (TOKEN, base64.b64encode(PANEL_HTML.encode()).decode())

        async def app(scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/host":
                await HTMLResponse(page)(scope, receive, send)
            else:
                await gate(scope, receive, send)

        await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")).serve()


if __name__ == "__main__":
    asyncio.run(main())
