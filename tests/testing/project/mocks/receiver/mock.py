import hashlib
import hmac

from mockyard.mocks import Mock

SECRET = b"whsec-demo"  # the App's webhook secret in config/ghes.yaml

mock = Mock("receiver")


@mock.post("/hook")
async def hook(request):
    body = await request.body()
    expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("x-hub-signature-256", "")):
        return {"error": "bad signature"}, 401
    return {"ok": True, "event": request.headers.get("x-github-event")}
