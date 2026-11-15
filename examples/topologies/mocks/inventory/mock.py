from mockyard.mocks import Mock

mock = Mock("inventory")


@mock.get("/items")
async def items(request):
    return {"items": ["apple", "pear"], "version": 1}
