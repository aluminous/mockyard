"""usage: python py_client.py urllib|requests|httpx URL  (only environment variables configure it)"""
import sys

lib, url = sys.argv[1], sys.argv[2]
if lib == "urllib":
    import urllib.request

    r = urllib.request.urlopen(url, timeout=10)
    print(r.status)
    print(r.read().decode())
elif lib == "requests":
    import requests

    r = requests.get(url, timeout=10)
    print(r.status_code)
    print(r.text)
elif lib == "httpx":
    import httpx

    r = httpx.get(url, timeout=10)
    print(r.status_code)
    print(r.text)
