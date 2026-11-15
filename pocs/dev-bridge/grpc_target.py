"""Fake cluster gRPC service (grpc.corp.test:50051 -> local port): unary /demo.Echo/Say, raw bytes."""
import sys
import time
from concurrent import futures

import grpc


def say(req, ctx):
    return b"hello " + req


handler = grpc.method_handlers_generic_handler("demo.Echo", {"Say": grpc.unary_unary_rpc_method_handler(say)})
srv = grpc.server(futures.ThreadPoolExecutor(4))
srv.add_generic_rpc_handlers((handler,))
srv.add_insecure_port(f"127.0.0.1:{sys.argv[1]}")
srv.start()
print("grpc ready", flush=True)
while True:
    time.sleep(3600)
