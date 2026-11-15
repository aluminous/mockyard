"""The worked example of docs/testing.md (copied as test_worked_example.py by the tests)."""

APP_ID = 301  # config/ghes.yaml: subscribed to pull_request, installed on org acme


def test_pull_request_webhook_reaches_the_receiver(yard):
    gh = yard.github
    repo = f"acme/{yard.unique_name('demo')}"
    gh.create_repo(repo, {"README.md": "# demo\n", "app/main.py": "print('hi')\n"})
    gh.set_app_webhook(APP_ID, yard.mocks.url("receiver", "/hook"))

    gh.create_branch(repo, "feature")
    gh.commit(repo, {"app/main.py": "print('hello')\n"}, branch="feature", message="Say hello")
    pr = gh.open_pr(repo, head="feature", title="Say hello")

    delivery = gh.wait_for_delivery(event="pull_request", action="opened", app_id=APP_ID)
    assert delivery["status_code"] == 200

    [call] = yard.wait_until(
        lambda: yard.mocks.service("receiver").requests(method="POST", path="/hook"),
        description="the pull_request webhook at the receiver mock",
    )
    assert call.headers["x-github-event"] == "pull_request"
    assert call.body["action"] == "opened" and call.body["number"] == pr["number"]
    assert call.status == 200 and call.response_body == {"ok": True, "event": "pull_request"}

    owner, name = repo.split("/")
    pull = yard.state.read("ghes", "repos", owner, name, "pulls", pr["number"])
    assert pull["title"] == "Say hello" and pull["state"] == "open"
    assert pull["deliveries"]  # the delivery attempt is linked from the PR's state file

    opened = yard.events.wait_for(kind="ghes.pull_request.opened", where={"number": pr["number"]})
    assert opened.test == yard.test_id
