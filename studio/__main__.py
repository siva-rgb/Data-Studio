import argparse

import uvicorn

from .server import create_app

parser = argparse.ArgumentParser(description="Data Studio: ask questions about your own tables.")
parser.add_argument("--port", type=int, default=8000)
args = parser.parse_args()
print(f"Data Studio: http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")
