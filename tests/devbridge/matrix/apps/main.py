"""Programmatic launch style: python main.py <port>."""

import sys

import uvicorn

if __name__ == "__main__":
    uvicorn.run("webapp:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
