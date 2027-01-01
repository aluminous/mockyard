# mockyard-emulators

Emulators of Spinnaker 1.25 (Gate's API) and GitHub Enterprise Server 3.16 (REST, git over HTTP,
webhooks) for tests. They run without the rest of [Mockyard](../../README.md), which uses this
package for its own environments. It is not published yet: it ships inside the `mockyard` wheel.

```bash
cd packages/emulators
uv run mockyard-emulators ghes serve --config ../../fixtures/ghes/config --port 8088
uv run mockyard-emulators spinnaker serve --port 8084
```

Both serve plain HTTP; `mockyard ghes serve` and `mockyard spinnaker serve` add HTTPS and a proxy
port. Each has its own admin API (`/__ghes`, `/__spinnaker`: reset, faults, calls and more) and
the events and entities at `/__admin`.

| Folder | Holds |
|---|---|
| `src/mockyard_emulators/core` | what both share: events, state files, faults, configuration, serving |
| `src/mockyard_emulators/ghes`, `spinnaker` | one emulator each |
| `parity/` | the parity suite: [docs/parity.md](../../docs/parity.md) |
| `tests/` | the emulators' own tests; those that need Mockyard are in the repository's `tests/emulators/` |

What they do: [docs/ghes.md](../../docs/ghes.md), [docs/spinnaker.md](../../docs/spinnaker.md),
[docs/runtime.md](../../docs/runtime.md). How sure each behaviour is:
[docs/FIDELITY.md](../../docs/FIDELITY.md).

```bash
uv run pytest                                # this package's tests
uv run python -m parity run                  # the parity suite alone
```

Nothing here may import `mockyard`; a test checks it.
