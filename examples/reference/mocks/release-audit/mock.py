from mockyard.mocks import Mock

mock = Mock("release-audit")


@mock.post("/v1/releases")
async def release(request):
    body = await request.json()
    return {"accepted": True, "release": body.get("release")}
