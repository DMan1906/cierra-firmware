"""Root ASGI entrypoint for Dokploy / Nixpacks (uvicorn main:app) and local launch (python main.py)."""

import os
import sys
from pathlib import Path

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

from webapp.server import app  # noqa: E402, F401

if __name__ == "__main__":
    import uvicorn
    import cierra_bridge  # noqa: E402

    host = os.environ.get("CIERRA_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("CIERRA_PORT", "8000")))
    lan_ip = cierra_bridge.get_lan_ip()
    print("\n========================================================")
    print("  Cierra Smart Speaker — Mobile WebApp Server")
    print(f"  Deschide pe telefon (același Wi-Fi): http://{lan_ip}:{port}")
    print(f"  Local pe PC:                         http://127.0.0.1:{port}")
    print("========================================================\n")
    uvicorn.run(app, host=host, port=port)
