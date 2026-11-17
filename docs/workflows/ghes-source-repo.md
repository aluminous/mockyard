# Seed a GHES repository from a real git repository

Use this when the application under test reads a git repository at runtime (templates,
pipeline libraries) and expects that repository's real branches and tags in the GHES
emulator. Mockyard locks the refs you name, fetches them on the host and seeds the emulator
from them. Reference: `mockyard docs ghes#seeding-from-a-source-repository-source` (rules) and
`mockyard docs fetch#git-sources` (lock, cache, how the fetch works).

You need: a topology with `emulators: {config: <folder>}` and a `ghes.yaml` in that folder;
`git` on this machine, and `git ls-remote <source>` working in your shell (Mockyard uses your
credential helpers and SSH keys as they are and never prompts).

## Steps

1. **Declare the repository** in `ghes.yaml` (the owner must be a user or organization there):

   ```yaml
   repositories:
     - owner: acme
       name: templates
       default_branch: main
       source: git@git.example.com:acme/templates.git   # or a path, relative to this folder
       refs:
         branches: [main, 'release/.*']    # regular expressions, matching the whole name
         tags: ['v\d+\.\d+\.\d+']
         unpinned: ['release/.*']          # optional: these follow the source's tip
   ```

   No password in the URL (it is rejected). Only the matching refs exist in the emulator.

2. **Check it:** `mockyard topology check` (exit 0).
3. **Lock the refs:** `mockyard lock update`. Its output lists
   `git acme/templates: <n> branch(es), <m> tag(s) from <source>`, and the lock file gets a
   `git:` entry with every matched ref and its object id.
4. **Fetch:** `mockyard fetch` (optional: `up` fetches a cold cache itself). It prints
   `git acme/templates: <n> branch(es), <m> tag(s), bundle sha256:... (fetched)`.
5. **Apply:** `mockyard up` (not running yet) or `mockyard config push` (running).

## Changing it later

| Change | Run |
|---|---|
| new tags or moved branches upstream that the environment should get | `mockyard lock update`, `mockyard config push` (a new baseline: the emulator resets) |
| an unpinned branch should take the source's current tip | `mockyard fetch`, `mockyard config push` |
| `source:` or `refs:` edited in `ghes.yaml` | `mockyard lock update`, `mockyard config push` |
| nothing: someone force-pushed a pinned branch upstream | nothing; the environment keeps the locked state (from the cache) |

A force-pushed pinned branch only matters on a machine whose cache lacks the locked state:
there the fetch fails with `refs/heads/<b> is locked at <id>, the source has <id>`; run
`mockyard lock update` to follow the source, or bring a bundle (`mockyard bundle export`)
from a machine that has it.

**Airgapped machines:** `mockyard bundle export` carries the fetched repositories;
`mockyard up --bundle <tar>` seeds from them without the source (`mockyard docs offline`).

**Local test backend or `mockyard serve`:** they read a config folder directly. Write one
with `mockyard config export -o .mockyard/ghes-config` and pass
`--mockyard-config .mockyard/ghes-config` (or `serve all --config ...`); export again after
`lock update` or `fetch`.

## Done when

```sh
mockyard lock verify          # exit 0: the cache holds every locked ref
mockyard status               # exit 0: environment <name>: healthy
```

and from a hub pod (or a test), `git ls-remote http://<ghes hostname>/acme/templates.git`
lists exactly the locked branches and tags, at the ids in the lock file's `git:` entry.
