from mockyard.mocks import Mock

mock = Mock("catalog")


@mock.get("/api/v2/components/{owner}/{name}")
def component(request, owner: str, name: str):
    # a guess at the shape, not what the client reads (no `component` wrapper, flat fields)
    return {"name": name, "team": "release-eng", "deployable": True}
