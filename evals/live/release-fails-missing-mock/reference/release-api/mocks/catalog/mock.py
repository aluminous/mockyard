from mockyard.mocks import Mock

mock = Mock("catalog", state={"components": {
    "acme/release-app": {"name": "release-app", "owner": {"team": "release-eng"},
                         "lifecycle": "production", "deploy": {"open": True,
                                                               "freezeReason": None}},
}})


@mock.get("/api/v2/components/{owner}/{name}")
def component(request, owner: str, name: str):
    if not request.headers.get("authorization", "").startswith("Bearer "):
        return mock.error(401, "missing bearer token")
    found = mock.state["components"].get(f"{owner}/{name}")
    if found is None:
        return mock.not_found(f"component {owner}/{name} not found")
    return {"component": found}
