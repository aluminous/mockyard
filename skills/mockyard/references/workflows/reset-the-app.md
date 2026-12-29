# Reset the application between tests

Use this when tests see what an earlier test left in the application under test: rows in its
database, cached values, configuration it read at start. `yard.reset()` puts Jenkins, the
emulators and the mocks back to baseline before every test; your application's own state it
cannot know. You write a **reset hook**: a Python function Mockyard calls with the `yard`
object on every reset. A hook is the normal way; an application that already has a reset
endpoint can use `app.reset` instead (`mockyard docs topology#the-application-under-test`).

You need: the manifests that deploy the application and its datastores (`hub_setup`), and a
way to run the tests (`mockyard docs testing#a-worked-example`).

## Steps

1. **Find the state.** Read the application's manifests, configuration and code, or ask:
   - Which **datastores** does it write (Postgres, MySQL, Redis, an object store, files on a
     volume), in which namespace and workload, with which credentials? Which tables hold test
     data and which hold migrations or reference data that must stay?
   - Which **caches** does the process keep in memory? Is there a way to clear them (an admin
     call, a signal), or does only a restart do it?
   - Which **configuration** does it read at start (ConfigMaps, Secrets, feature flags) that
     a test may change?
   - How long does a **restart** take until the health check answers? Under about 3 s, a
     restart is the simplest reset of caches and configuration (the database still needs its
     truncate); otherwise clear them in place and restart only when nothing else reaches them.

2. **Write the hook** in the project, for example `tests/reset_app.py`. It gets the same
   `yard` a test gets, after the emulators are at baseline:

   ```python
   """Called by Mockyard on every yard reset (mockyard.yaml: reset_hook)."""

   TABLES = "orders, order_items, deployments, audit_log"   # not schema_migrations, regions

   def reset_app(yard):
       hub = yard.cluster("hub")
       hub.kubectl("exec", "-n", "shop", "deploy/postgres", "--", "psql", "-U", "shop",
                   "-d", "shop", "-v", "ON_ERROR_STOP=1", "-c",
                   f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")      # the database
       hub.kubectl("exec", "-n", "shop", "deploy/redis", "--", "redis-cli", "FLUSHALL")
       yard.app.post("/internal/cache/clear").raise_for_status()      # in-memory caches
   ```

   Patterns, fastest first:

   | State | Reset |
   |---|---|
   | SQL tables | one `TRUNCATE a, b, c RESTART IDENTITY CASCADE` through `kubectl exec` into the database Pod (`psql`, `mysql`); list the tables, keep migrations and reference data |
   | Seed data the tests expect | `hub.kubectl("exec", "-i", ..., "--", "psql", ..., input=Path("tests/seed.sql").read_text())` after the truncate; or re-run the application's own seed command in its Pod |
   | Redis, memcached | `redis-cli FLUSHALL` through `kubectl exec` |
   | In-memory caches | the application's own admin call through `yard.app`; else a restart |
   | A ConfigMap or Secret a test edits | `hub.apply(Path("k8s/config.yaml"))` (the original), then a restart if the application reads it only at start |
   | Everything, when a restart is fast | `hub.kubectl("rollout", "restart", "-n", "shop", "deployment/shop")`, `hub.wait_deployment("shop", namespace="shop")`, `yard.app.wait_healthy()` |
   | A schema a test may break | drop and re-create it, then the migration command in the application's Pod |

   `yard.cluster(key).kubectl(*args, input=, timeout=)` returns stdout and raises when the
   command fails. Images the hook starts (a Job running migrations) must be under `images:`.

3. **Name it** in `mockyard.yaml`, relative to that file (the cluster backend runs it):

   ```yaml
   reset_hook: tests/reset_app.py:reset_app
   # or: reset_hook: {path: tests/reset_app.py, function: reset_app, timeout: 120}
   ```

   Tests on the local or attach backend (no topology) put the same code in `conftest.py`
   instead: `def pytest_mockyard_reset(yard): ...`. Both forms may exist; the topology's
   hook runs first.

4. **Check the setting:** `mockyard topology check` exits 0 and its summary has a `reset
   hook` line. A missing file or function is reported here, before any cluster exists.

5. **Prove it resets.** Write two tests: the first creates state through the application (an
   order), the second asserts the application is empty. Run the file, then the second alone:

   ```sh
   pytest tests/test_reset.py --mockyard-timings
   ```

## Rules for the hook

- **It runs before every test** and on every `yard.reset()` in a test: keep it under a second
  or two. `--mockyard-timings` prints the mean reset; `yard.timings.resets[-1]["reset_hook"]`
  is the hook's share. Prefer one `kubectl exec` with one SQL statement over several.
- **Idempotent, and correct on an empty application**: the first reset of a session runs it
  before any test wrote anything. No `DROP` without `IF EXISTS`, no failure on zero rows.
- **Let failures raise.** An exception fails the reset and the test errors with the hook's
  file, function and traceback; a swallowed error gives tests that fail for no visible reason.
- **Finish before returning**: wait for a restart to be healthy (`wait_deployment`, then
  `yard.app.wait_healthy()`); the test body starts as soon as the hook returns.
- **Time limit**: 60 s by default (`reset_hook.timeout`); a hook still running then fails the
  reset, and the message shows the line it is at.
- **Do not reset Mockyard's parts** (no `yard.reset()` in the hook, no deleting of emulator
  repositories): that already happened. Calls the hook makes to mocks are not counted against
  the test.
- The file is imported once per session, by path. Keep it self-contained or import from a
  package the tests can import.
- A reset started without `yard` (`curl -X POST .../__admin/reset`) resets the emulators only:
  it does not run the hook.

## Done when

`mockyard topology check` exits 0; the two tests of step 5 pass together and alone; and
the mean reset time printed by `--mockyard-timings` is one you would accept before every test
(say what it is in your report).
