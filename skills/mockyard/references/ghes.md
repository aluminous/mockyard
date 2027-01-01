# GHES 3.16 emulator (`mockyard_emulators.ghes`)

A GitHub Enterprise Server 3.16 stand-in for tests: the REST API under `/api/v3` (a subset,
validated against GitHub's published description), git smart HTTP backed by the real
`git http-backend`, raw file URLs, pull requests and issue comments, GitHub Apps (JWT,
installation tokens) and App webhooks. Everything observable is reported to the runtime journal
(`docs/runtime.md`); typed domain events feed the webhook dispatcher.

## URL layout

| Path | What |
|---|---|
| `/api/v3/...` | REST (`servers[0].url` of the description is `{protocol}://{hostname}/api/v3`) |
| `/<owner>/<repo>.git/info/refs`, `/git-upload-pack`, `/git-receive-pack` (also without `.git`) | git smart HTTP (protocol v0 and v2); branches, tags and read-only pull-request refs `refs/pull/<n>/{head,merge}` |
| `/raw/<owner>/<repo>/<ref>/<path>` and `/<owner>/<repo>/raw/<ref>/<path>` | raw file content (`<ref>` may contain `/`; the longest existing ref wins) |
| `/__ghes/healthz`, `POST /__ghes/reset`, `POST /__ghes/baseline`, `GET /__ghes/repos`, `POST /__ghes/reconcile`, `GET /__ghes/operations`, `/__ghes/faults`, `GET /__ghes/calls` | admin |

URLs in responses (`url`, `html_url`, `clone_url`, `download_url`, `Link`) are built from the
request's scheme and `Host` (plus the mount prefix), so they work from wherever the client
reached the emulator; `external_url` in the config overrides that.

**HTTPS.** `mockyard serve` also serves the emulator over TLS (locally on 7401; docs/serve.md,
docs/tls.md): REST, raw files and git. A call over HTTPS gets `https://` URLs back, and git
clones and pushes over it with the environment CA (`GIT_SSL_CAINFO=<ca.pem>`; git ignores
`SSL_CERT_FILE`). URLs built without a request (webhook payloads, URLs in domain events) still
use `external_url`, else `http://<enterprise.hostname>`: set `external_url: https://...` to
change them once the receivers trust the CA.

### Subdomain isolation

A GHES instance with subdomain isolation serves some content on subdomains of its hostname.
The emulator answers every such name, with or without `enterprise.subdomain_isolation`, so an
application configured for them stays inside the environment: `mockyard serve` routes them to
the emulator on its ports and on the proxy port, a cluster environment gives each a CoreDNS
alias in the hub and in targets (so `mockyard dev` resolves them through the bridge), and the
HTTPS listener mints a leaf for whichever name the client asks for.

| Host | Answer |
|---|---|
| `api.<hostname>` | REST without the `/api/v3` prefix (`http://api.ghes.acme.test/repos/acme/app`); `/api/v3/...` there is 404, as on a real instance |
| `raw.<hostname>` | raw files at `/<owner>/<repo>/<ref>/<path>` (same lookup, auth and `?token=` as `/raw/...`) |
| `assets`, `avatars`, `codeload`, `containers`, `docker`, `gist`, `gist-assets`, `gist-raw`, `maven`, `media`, `notebooks`, `npm`, `nuget`, `pages`, `render`, `reply`, `rubygems`, `uploads`, `viewscreen` | `501` with a JSON `message` naming the host and what a real instance serves there; journalled as `ghes.subdomain.unserved` |

`/__ghes/...` answers on all of them. The hostname itself is unchanged: `/api/v3` keeps
working beside `api.<hostname>`, and `/raw/...` stays served with the setting on (a real
instance may answer 404 there). The first label decides, whatever follows it
(`api.localhost:7301` works against a local emulator), except that `enterprise.hostname` and
the host of `external_url` are always the instance itself. A name under the hostname that is
not in the table is not claimed.

`enterprise.subdomain_isolation` (default `false`) decides only which URLs responses and
webhook payloads carry:

| URL | `false` | `true` |
|---|---|---|
| `download_url` (contents) | `http://<host>/raw/<owner>/<repo>/<ref>/<path>` | `http://raw.<host>/<owner>/<repo>/<ref>/<path>` |
| `avatar_url` | `http://<host>/avatars/u/<id>` | `http://avatars.<host>/u/<id>` |
| API URLs (`url`, `*_url` templates, `Link`) | the form the request used: `http://<host>/api/v3/...`, or `http://api.<host>/...` for a request to `api.<host>` | the same |
| `html_url`, `clone_url`, `raw_url` of a diff entry (`/<owner>/<repo>/raw/...`), `upload_url` (`/api/uploads/...`) | on `<host>` | on `<host>` |

A fault's `path` matches the path as sent, so on `api.<hostname>` it has no `/api/v3`.

## Configuration (`config/ghes.yaml`, component `ghes`)

```yaml
enterprise: {slug: acme, hostname: ghes.acme.test}
#            subdomain_isolation: false  # true: raw and avatar URLs on raw.<hostname>, avatars.<hostname>
version: 3.16.0                # installed_version and X-GitHub-Enterprise-Version
external_url: null             # e.g. http://ghes.acme.test; default: from each request
default_user: null             # identity for unknown credentials; default: first user
rate_limit: {enabled: true, limit: 5000}   # anonymous callers get 60
users:
  - login: admin
    id: 1                      # optional; default: next free id (users first, then orgs)
    name: Site Admin
    email: null                # default <login>@users.noreply.<hostname>
    site_admin: true
    tokens: [ghp_admin_token]  # or [{value: ..., scopes: [repo, workflow]}]
organizations:
  - login: acme
    name: Acme Corp
    description: The Acme organization
    members: [admin]           # null: every authenticated user sees private repos
    default_branch: main       # for repositories created through the API
    admins: [admin]            # org owners: admins of every org repository (protection bypass,
                               # org webhooks); default none
    hooks:                     # organization webhooks (see "Organization and repository webhooks")
      - {url: http://jenkins/generic-webhook-trigger/invoke?token=t, events: [push],
         content_type: json, secret: s3cret, active: true, id: null, insecure_ssl: "0"}
repositories:
  - owner: acme                # a user or organization login
    name: app
    private: false             # or visibility: public | private | internal
    default_branch: main
    description: The application
    seed: repos/acme/app       # directory under config/ghes/: the initial commit
    seed_message: Initial commit
    branches: [develop]        # extra branches at the seed commit
    admins: []                 # users with admin permission on this repository
    protection:                # branch -> classic branch protection (the PUT .../protection body)
      main:
        required_status_checks: {strict: true, contexts: [ci]}   # or checks: [{context, app_id}]
        required_pull_request_reviews: {required_approving_review_count: 1}
        enforce_admins: false
    hooks: []                  # repository webhooks, same keys as organization hooks
  - owner: acme
    name: service
    default_branch: main       # must be one of the bundle's branches
    seed_bundle: bundles/service.bundle   # a `git bundle` under config/ghes/: real history
  - owner: acme
    name: templates
    default_branch: main       # must be matched by a refs.branches pattern
    source: git@git.example.com:acme/templates.git   # or a local path (relative: to this folder)
    refs:                      # regular expressions, each matching the whole short name
      branches: [main, 'release/.*']
      tags: ['v\d+\.\d+\.\d+']
      unpinned: ['release/.*']   # optional: branches that follow the source's tip
auth: {strict: false}          # true: verify App JWTs (RS256) against each app's public_key
pulls: {mergeable_null_first: false,    # true: first GET after a change says mergeable: null
        update_branch_delay: 0}         # seconds between update-branch's 202 and its merge
labels: {defaults: true}       # every repository starts with GitHub's default labels
webhook_timeout: 10            # seconds per delivery attempt
apps: []                       # see "GitHub Apps" below
```

The model is strict (`extra="forbid"`). It is registered with
`mockyard_emulators.core.config.ConfigRegistry` under component `ghes` as two sections, `ghes`
(`ghes.yaml`) and `ghes-seeds` (`ghes/`); a change to either re-seeds everything (new baseline)
and re-emits the repository entities. A change under `ghes/` is whatever the seed import would
read differently: any file's bytes or executable bit, a file added or removed, hidden names
included (`.github/workflows/ci.yml`, `.gitignore`, `.DS_Store`, a repository folder named
`.github`), a symlink's target; only `.git` folders are skipped, as in the import. A rejected config keeps the last good one (accounts,
Apps and their keys included: an App `public_key` file that is missing or not a PEM public key
rejects the config, naming the file); the status is the entity `config-status/ghes`.
`POST /__ghes/reconcile` applies changes.

Seeding is deterministic: author and committer `Mockyard Seed <seed@mockyard.invalid>`, the
repository's `created_at` (default `2026-01-01T00:00:00Z`) as date, modes from the files'
executable bit (kept by the cluster's config mirror too), symlinks kept, sorted paths, no
user/system git config. `GhesAdmin.create_repo`/`commit_files` (and `yard.github`) write a
directory's executable files as 100755, and `GitFile(content, mode="100755")` as a mapping
value sets the mode explicitly (plain `str`/`bytes` are 100644). The same config gives
the same SHAs on every machine. Repository ids are 1.. in config order; ids for repositories
created later continue from there. `node_id`s use GitHub's legacy encoding
(`base64("010:Repository1")`).

### Seeding from a bundle (`seed_bundle`)

`seed_bundle: <path>` (relative to `config/ghes/`, the same path rules as `seed`) seeds a
repository from a file made by `git bundle create`. Every branch (`refs/heads/*`) and tag
(`refs/tags/*`) in the bundle is created with its real object ids and full history; annotated
tags stay tag objects. Anything else in the bundle (`HEAD`, `refs/remotes/*`, notes,
`refs/pull/*`, ...) is ignored. Make one from any clone:

```sh
git bundle create config/ghes/bundles/service.bundle --all        # every ref of the clone
git bundle create config/ghes/bundles/service.bundle main release/1.x v1.2.0   # named refs
git bundle list-heads config/ghes/bundles/service.bundle          # what it carries
```

Rules (a violation rejects the config, which keeps the last good one; the message is in
`config-status/ghes`):

* `seed` and `seed_bundle` are mutually exclusive; `seed_message` and `branches` cannot be
  combined with `seed_bundle` (the bundle defines commits and refs).
* `default_branch` (default `main`) must be one of the bundle's branches; the error lists them.
* The file must exist and be a complete v2 or v3 bundle with SHA-1 objects: an incremental
  bundle (one with prerequisite commits, e.g. from `git bundle create x.bundle main~5..main`),
  a filtered one (`--filter`) or one whose pack fails to import is rejected, naming the file.
* The bundle is a seed like a seed folder: any change to the file is a new baseline.

The import is a `git fetch` from the bundle file into an empty bare repository, with the same
isolated environment as every other git process of the emulator (no user or system config, no
hooks); a bundle carries no config or hooks of its own. Afterwards the repository behaves like
any other: REST at any ref, raw URLs, clone and fetch (protocol v0/v2, shallow), push, pull
requests between seeded branches, the repository entity, webhooks on later pushes.

`mockyard_emulators.ghes.repos.seed_from_bundle(binary, git_dir, bundle, *, default_branch)` is the same
import for any bundle path and an empty bare repository; `read_bundle_header(path)` and
`check_bundle(path, default_branch)` validate without running git.

### Seeding from a source repository (`source`)

`source: <git repository>` with `refs:` seeds a repository with named branches and tags of a
real repository, with their real object ids and the history reachable from them. Use it when
the application under test reads a real repository at runtime (templates, pipeline
libraries) and expects its branches and tags. The host does the git work, the emulator only
reads a bundle:

1. `mockyard lock update -f <topology>` resolves the patterns against the source (`git
   ls-remote`) and writes the result into the lock (`git:` section, docs/fetch.md "Git
   sources"): each matching branch and tag with its object id (an annotated tag with its tag
   object and the commit it peels to), and which branches are unpinned.
2. `mockyard fetch -f <topology>`, or `up` / `wire` / `config push` when the cache does not
   hold that state yet, fetches exactly the locked objects with the host's own `git` into the
   fetch cache and builds a bundle with exactly the locked refs.
3. Where Mockyard prepares the emulator config (the mirror of `emulators.config` into
   `share/config`), it writes the bundle as the generated file
   `ghes/source-bundles/<owner>/<name>.bundle`, and the emulator seeds the repository from it
   as from a `seed_bundle` (same import, same checks, same reset protocol).

Rules (a violation is a config error that names the repository):

* `source` is exclusive with `seed` and `seed_bundle`; `seed_message` and `branches` cannot be
  used with it; `refs` needs `source`, and `source` needs `refs` with at least one branch
  pattern.
* Patterns are Python regular expressions applied with a full match to the short name (`main`,
  `release/1.x`, `v1.2.0`; no `refs/heads/` or `refs/tags/`): `release` does not match
  `release/1.x`, `release/.*` does. An invalid expression is an error naming it.
  `default_branch` must be matched by a branch pattern, and `lock update` fails if the source
  has no such branch.
* `source` is a URL (`https://`, `ssh://`, `file://`), git's `[user@]host:path` form, or a
  local path. A relative local path is relative to the folder holding `ghes.yaml` (the
  `emulators.config` folder). A URL with an embedded password (`https://user:secret@...`) is
  rejected: credentials belong to git's credential helpers, SSH keys or `insteadOf` rules.
  A user name alone (`git@host:...`, `https://user@host/...`) is fine. Mockyard passes no
  credentials, stores none and sets `GIT_TERMINAL_PROMPT=0` (and SSH `BatchMode=yes` unless an
  SSH command is configured), so a missing credential fails instead of waiting for input.
* Only refs that match exist in the emulator, and only history reachable from them is
  fetched. Other branches, tags, notes and remotes of the source do not exist there.
* The set of refs changes only on `lock update`: a tag created upstream later appears after
  the next `lock update` (and `config push`), not before.
* **Pinned refs never move by themselves.** If a locked object cannot be fetched any more (a
  pinned branch was force-pushed and the server no longer serves the old commit), the fetch
  fails, naming the repository, the ref, the locked id and the id the source has now, and
  points to `mockyard lock update`; nothing is substituted. A ref that moved but whose locked
  commit the server still serves (it is reachable from another ref) is fetched by its id.
  With a warm cache or an offline bundle no fetch is needed: the environment comes up from
  what was fetched before.
* **Unpinned branches** (`refs.unpinned`, also matched by `refs.branches`) take the source's
  current tip each time `mockyard fetch -f` runs; the lock keeps the id seen at `lock update`
  for information, and a difference is reported, not an error. `up`, `wire` and `config push`
  use the cached state when there is one (they fetch only for a cold cache), so an unpinned
  branch moves when you run `mockyard fetch` and then `config push`. Offline, the cached
  state is used.
* The generated path must not exist in the consumer's config folder (an error names it). A
  `source:` repository whose bundle is missing from the emulator's config folder rejects the
  config with a message saying what to run.
* Nothing from the source repository is executed: the fetch transfers objects into a bare
  repository of the cache (no hooks, `core.hooksPath=/dev/null`; no checkout, so no LFS
  smudge or filters; no submodule recursion; no automatic gc).

A new lock state gives a new bundle and therefore a new baseline (the seeds change detection
sees the generated file change); the same lock state reuses the cached bundle byte for byte,
so `up` or `config push` on an unchanged lock does not reset the emulator.

**`mockyard serve` and the local test backend** read a config folder directly and have no
lock or cache of their own. Write a folder for them with
`mockyard config export -f <topology> -o <folder>` (the config folder plus the generated
bundles; Spinnaker's generated accounts are left out) and pass it as `--config <folder>` or
`--mockyard-config <folder>`. Run the export again after `lock update` or `fetch`.

### Which seed to use

| Seed | What the repository gets | Use it for |
|---|---|---|
| `seed: <folder>` | one commit of the folder's files at fixed SHAs, plus `branches` at the same commit | fixtures you write and edit in the consumer repository; local edits show up on the next `config push` |
| `seed_bundle: <file>` | every branch and tag of a bundle file you made (`git bundle create`), with history | a frozen copy of real history that you commit (or generate) yourself |
| `source:` + `refs:` | named branches and tags of a real repository, locked, fetched by the host | the application reads a real repository whose branches and tags it expects; follow it with `lock update` |

## Reset protocol

`GhesEmulator.reset()` (or `POST /__ghes/reset?baseline=0`) restores exactly the seeded state:
repositories (API-created ones disappear, deleted or renamed seeded ones come back), refs,
`HEAD`, description and config, ids, pull-request and check state, the unimplemented-operation
counter and rate-limit windows. `publish_baseline()` (or `POST /__ghes/baseline`) then emits one
snapshot per repository plus `config-status/ghes`, as `docs/runtime.md` requires after the epoch
bump. `POST /__ghes/reset` without `baseline=0` does both.

Work in flight when a reset (or a new baseline) starts: every git smart-HTTP request and every
write that takes a repository's lock (ref updates, API commits, merges, repository create,
update and delete) is counted. The reset stops admitting new ones (they wait until it has
finished, then run against the restored state), waits up to 5 s (`RESET_DRAIN_TIMEOUT` in
`mockyard_emulators.ghes.service`) for those in flight, then kills the `git http-backend` children still
running together with their process group (`receive-pack`, `upload-pack`, hooks), waits up to
2 s more, and goes on. Whatever was admitted before the reset reports nothing afterwards: a
push that completes during the wait emits no `ghes.push`, no `ghes.git.request` and no webhook
(its commits are gone), and an API write cut off this way answers 503.

Every other git child (plumbing for the REST API, `git init`, a seed import) is killed after
120 s (`GIT_TIMEOUT` in `mockyard_emulators.ghes.gitexec`, overridable per call) and when its caller is
cancelled; the request fails with a `GitError` saying it timed out. `git http-backend` streams
and has no such limit.

Repositories share a read-only object store per baseline instead of being copied:

```text
<data>/pristine/baseline-<random>/
    store/<owner>/<name>.git     the seeded bare repository: objects (one pack + commit-graph),
                                 packed refs; config: no hooks, no housekeeping,
                                 extensions.preciousObjects
    live/<owner>/<name>.git      skeleton of the live repository: HEAD, config, empty
                                 description, packed-refs, refs/, objects/info/alternates
<data>/repos/<owner>/<name>.git  live repository: the skeleton plus whatever was written after
                                 the baseline (pushes, API commits, merges)
```

`objects/info/alternates` holds a relative path from the live repository's `objects/` to the
store's, so git reads every seeded object from the store and writes only new objects locally
(rename keeps the depth, so the path stays valid).

* **New baseline** (start, or a changed `ghes.yaml` or seed folder or bundle): every seed is
  checked and the repositories are seeded into a new `baseline-*` directory first; if anything
  fails, that directory is removed and the config is rejected with nothing else changed. Then
  the live repositories are recreated from the new skeletons and every other directory under
  `<data>/pristine/` (the previous baseline, leftovers of an earlier process) is removed.
* **Reset**: delete `<data>/repos/` (live repositories hold only post-baseline objects), then
  copy each seeded repository's skeleton back and re-register it with its configured metadata
  and id. No object is copied: the cost grows with the number of repositories and refs, not
  with history. Objects pushed before the reset are gone (also for `allowAnySHA1InWant`
  fetches); the store is never written after it is built.
* **Housekeeping is off in live repositories** (`gc.auto=0`, `gc.autoDetach=false`,
  `receive.autogc=false`, `maintenance.auto=false`): nothing accumulates between resets, and a
  detached `gc --auto` could otherwise race the reset deleting the directory. A manual `git gc`,
  `repack -a -d` or `prune` inside a live repository is still safe: git only deletes objects in
  the repository's own object directory, never in an alternate, and the next reset discards the
  result anyway. In the store, `extensions.preciousObjects` makes git refuse `prune` and
  `repack -d`, so even a manual command there cannot delete objects that live repositories
  borrow.

## Authentication and identity

* Any credentials are accepted: `Authorization: token X`, `Bearer X`, or Basic.
* Login: a token (or Basic password) equal to a configured token selects its user; otherwise a
  Basic username that is a configured login selects that user (any password); otherwise
  `default_user`. No `Authorization` header: anonymous.
* Anonymous callers can read public repositories (REST, clone, raw). Private and internal
  repositories answer 404 to callers who may not see them (anonymous; non-members when the
  owning org lists `members`). Writes need an identity (401 `Requires authentication`).
* git: a receive-pack request without credentials gets `401` with
  `WWW-Authenticate: Basic realm="GitHub"`, so git asks its credential helper and the pusher is
  known; any credentials are then accepted. A private repository challenges anonymous fetches
  the same way.
* Raw URLs also accept `?token=`.
* Apps: `Authorization: Bearer <JWT>` authenticates as the app for the `/app...` endpoints
  and the `*/installation` lookups (elsewhere it is treated like an anonymous caller,
  assumed); installation tokens (`ghs_...`, as `token`,
  `Bearer`, or Basic `x-access-token:<token>` for git) authenticate as `<slug>[bot]` (a `Bot`
  account). An unknown, expired (1 hour) or revoked `ghs_` token, or a bad JWT, answers
  `401` (git: a Basic challenge). See "GitHub Apps".
* `Identity` (`mockyard_emulators.ghes.identity`) carries `kind` (`anonymous`, `user`, `app`,
  `installation`, `invalid`), `login`, `scheme`, `matched` (`token`/`login`/`default`/`jwt`/
  `installation`), the token, scopes, and for installations `app_id`, `installation_id`,
  `permissions` and the token's `repository_ids` (when narrowed). Every request event records
  `identity.to_event()`; its `token` key is redacted by the journal, and configured and minted
  tokens and webhook secrets are registered as secrets.

## GitHub Apps

```yaml
apps:
  - id: 101
    slug: ci-bot                 # bot login ci-bot[bot]
    name: CI Bot
    owner: acme                  # an organization, or the enterprise slug (enterprise-owned)
    client_id: null              # default Iv1.<16 hex digits of id>; JWT `iss` may be either
    hook_id: null                # X-GitHub-Hook-ID; default 10000 + id
    webhook: {url: http://receiver/hook, secret: s3cret, content_type: json, active: true,
              insecure_ssl: "0"}  # content_type json | form
    events: [push, create, delete, pull_request, issue_comment]   # installation: on demand;
    # any GitHub event name is accepted (pull_request_review_comment, ...); those the emulator never
    # sends are reported as "declared, never sent" (config status, `mockyard status`)
    permissions: {metadata: read, contents: write, pull_requests: write, issues: write}
    public_key: null             # PEM text or a path under config/ghes/ (auth.strict)
    installations:
      - id: 201
        account: acme            # org or user login, or the enterprise slug
        repository_selection: all            # or selected, with:
        repositories: []         # names (account's own) or owner/name
```

The 3.16 description has no enterprise-specific App endpoints. It models enterprise ownership
only through `integration.owner` (oneOf `simple-user`, `enterprise`) and
`installation.account` (anyOf `simple-user`, `enterprise`); the emulator does the same: an
app or installation whose owner/account is the enterprise slug renders the `enterprise` object
there and `target_type: Enterprise`, and an enterprise installation covers every repository
(`all`) or the listed ones.

JWTs: any signature is accepted unless `auth.strict: true`, which verifies RS256 against the
app's `public_key` with a dependency-free PKCS#1 v1.5 check (`mockyard_emulators.ghes.jwt`). Claims are
always checked: `iss` is the app id or client id; `iat` at most 60 s in the future; `exp` in
the future and at most 10 minutes (+60 s) after `iat`.

Installation tokens (`POST /app/installations/{id}/access_tokens`): `ghs_` + 36 characters,
`expires_at` one hour ahead, optional `repositories`/`repository_ids` (must be covered by the
installation, else 422) and `permissions` (at most what the app was granted, else 422). A token
reads public repositories anywhere, reads covered private repositories, and writes covered
repositories when it holds the needed permission (`contents` for git push, contents, refs, git
data and merges; `pull_requests` for PR create/update; `issues` or `pull_requests` for
comments): otherwise 403 `Resource not accessible by integration` (private repositories it
does not cover: 404). `DELETE /installation/token` revokes it.

Worked example (non-strict; the JWT needs no real signature):

```sh
B64() { printf '%s' "$1" | base64 | tr '+/' '-_' | tr -d '=\n'; }
NOW=$(date +%s)
JWT="$(B64 '{"alg":"RS256","typ":"JWT"}').$(B64 "{\"iat\":$((NOW-30)),\"exp\":$((NOW+540)),\"iss\":\"101\"}").sig"
H=http://127.0.0.1:8088/api/v3
curl -s $H/app -H "Authorization: Bearer $JWT"                       # the app
curl -s $H/repos/acme/app/installation -H "Authorization: Bearer $JWT" # its installation
TOKEN=$(curl -s -X POST $H/app/installations/201/access_tokens \
  -H "Authorization: Bearer $JWT" -d '{"repositories":["app"]}' | jq -r .token)
curl -s $H/installation/repositories -H "Authorization: token $TOKEN"
git clone http://x-access-token:$TOKEN@127.0.0.1:8088/acme/app.git     # git as ci-bot[bot]
curl -s -X PATCH $H/app/hook/config -H "Authorization: Bearer $JWT" \
  -d '{"url":"http://127.0.0.1:9000/hook"}'                             # point the webhook
curl -s $H/app/hook/deliveries -H "Authorization: Bearer $JWT"
```

## Pull requests and comments

Head and base are branches of the same repository (`head` as `branch` or `owner:branch`).
Numbers are per repository and shared with issues (there are no plain issues; `issues/get` of a
PR number gives its issue view). An open PR tracks pushes: a push to its head branch (git or
REST) moves `head.sha` and raises `synchronize`; a push to its base moves `base.sha`; deleting
the head branch leaves the PR open with its last sha (it cannot be reopened once closed).
Mergeability comes from `git merge-tree --write-tree` (git >= 2.38) for the current pair of
SHAs: `mergeable` true/false, `mergeable_state` `clean`/`dirty`; it is computed when the API
reads the PR, so webhook payloads carry `mergeable: null` (`unknown`) as GitHub's do while its
background job runs; `pulls.mergeable_null_first` also makes the first API read after a change
`null`. Closed PRs report `mergeable: null`, `unknown`. Merge (`PUT .../merge`): `merge`
(two-parent commit `Merge pull request #N from owner/branch`, body = PR title) or `squash` (one
parent, `<title> (#N)`, body = `* <commit message>` per commit); author = the merger,
committer `GitHub Enterprise <noreply@<hostname>>`; the base moves by compare-and-swap (a
concurrent change answers 409); `sha` must match the head (409); not open or conflicting: 405
`Pull Request is not mergeable`; `rebase`: 405 (not supported). The head branch is not deleted.
Opening a PR between branches with no common ancestor answers 422; an open PR whose head or base
is force-pushed to an unrelated history stays open and is not mergeable (`dirty`).
Stats (`commits`, `additions`, `deletions`, `changed_files`) are frozen when the PR closes.
Issue comments: list (per PR and per repository), create, get, update, delete; reviews: see
"Reviews"; review comments answer the standard 501. Into a protected base branch the merge is
refused with 405 and the rule's message ("Branch protection").

### Commit to pull requests (`commits/{commit_sha}/pulls`)

`commit_sha` is a SHA or anything that names a commit (a branch name, as the description
allows). What the emulator knows per PR: its head and base SHAs (for a merged PR, as they were
at the merge) and, once merged, the merge or squash commit. A PR *contains* the commits in
`base..head`; a merged PR *introduced* its merge commit (method `merge`: the two-parent
commit; `squash`: the squash commit) and, for a `merge` merge, the commits it contained (they
reach the base with the merge commit). `rebase` merges are not emulated (405), so there are no
rebased copies to associate.

* A commit on the default branch: the merged PRs that introduced it (any base branch).
* Any other commit: the open PRs that contain it and the merged PRs that contained or
  introduced it (a squash-merged PR's original commits stay on its head branch only, and
  still list that PR). Closed unmerged PRs are not listed.

Sorted by PR number, paginated (`per_page`, `page`, `Link`), `pull-request-simple` objects.
An unknown commit answers 422 `No commit found for SHA: <x>`, an empty repository 409.

### Update branch (`PUT pulls/{n}/update-branch`)

Merges the base's tip into the head branch: a commit with parents (head, base), message
`Merge branch '<base>' into <head>`, author the caller, committer `GitHub Enterprise
<noreply@<hostname>>`. The head branch moves through the same path as a REST ref update, so it
has every consequence of a real push: `push` webhook, `synchronize`, `refs/pull/<n>/head`,
check suites for Apps with `checks`, a new test merge. Answers 202 `{"message": "Updating pull
request branch.", "url": <PR html_url>}`; 422 for a closed PR, `expected_head_sha` not the
head (`expected head sha didn't match current head ref.`), nothing to merge (`There are no new
commits on the base branch.`) and conflicts (`merge conflict between base and head`); 404
for an unknown PR; installations need `contents: write`.

Timing: GitHub merges in a background job after the 202. With
`pulls.update_branch_delay: 0` (default) the emulator merges before answering, so the next
read sees the new head; with a delay of N seconds it answers 202 at once and merges N seconds
later, re-checking first (head moved, conflict, nothing to merge: skipped, recorded in the PR
timeline as `branch_update_failed` with the reason). A reset cancels pending merges. The PR
timeline records `branch_updated` (`before`, `after`, `base`).

`mergeable_state: behind` comes from branch protection (`strict` required status checks and a
head that does not contain the base; "Branch protection"), so tools that call update-branch
only when they see `behind` reach it there. Into a protected head branch, update-branch is a
push and is refused like one.

## Labels

Every repository has labels; with `labels.defaults: true` (default) it starts with GitHub's
nine defaults (`bug`, `documentation`, `duplicate`, `enhancement`, `good first issue`, `help
wanted`, `invalid`, `question`, `wontfix`, with GitHub's colours and descriptions, `default:
true`), created on first use; `false` starts empty. Operations: list (sorted by name), create
(`name`; `color` six hex digits without `#`, default `ededed`; `description` at most 100
characters), get, update (`new_name`, `color`, `description`), delete; per issue number (a PR):
list, add, set (replace), remove all, remove one. Names compare case-insensitively everywhere
(a duplicate in another case is 422 `already_exists`); names with spaces or other reserved
characters are URL-encoded in paths and in each label's `url` (`/labels/good%20first%20issue`);
a name containing `/` cannot be addressed by the `{name}` paths. Add and set take
`{"labels": [...]}`, a bare array, names or `{"name": ...}` objects (set also one string); a
name the repository lacks is created (`ededed`, no description). Removing a label that is not
on the issue answers 404 `Label does not exist`.

A PR's labels are references: renaming or recolouring a label shows on every PR, deleting it
removes it from them (without webhooks). They appear in every PR and issue representation
(`pulls/get`, `pulls/list`, `commits/{sha}/pulls`, `issues/get`, the `pull_request` and
`issue_comment` webhook payloads), sorted by name. Each label added to or removed from a PR
raises `pull_request` `labeled` / `unlabeled` with `label` (one delivery per label), a PR
timeline entry and a new `updated_at`. Writes need an identity (installations: `issues` or
`pull_requests` write).

## Releases

Operations: list (newest first; drafts only for callers with push access), get by id (drafts
likewise), get latest, get by tag (published releases only), create, update, delete,
generate notes. Release assets are not emulated: `assets` is always `[]`, and the asset
operations answer 501.

* **Tags.** A release names a tag (`tag_name`, a valid ref name; one release per tag, else 422
  `already_exists`). Publishing a release whose tag does not exist (create without `draft`, or
  an update that publishes a draft or renames the tag) creates a lightweight tag at
  `target_commitish` (a branch or SHA; default the default branch; unresolvable: 422 on
  `target_commitish`), through the REST ref path (`create` and `push` webhooks). A draft
  creates no tag. An existing tag, lightweight or annotated, is used as it is and
  `target_commitish` is stored but ignored. Deleting a release keeps its tag.
* **Fields.** `created_at` is the date of the release's commit (as the description says),
  `published_at` when it was published (`null` for a draft), `updated_at` the last change;
  `html_url` `<web>/<owner>/<repo>/releases/tag/<tag>`; `tarball_url`/`zipball_url` (null for
  drafts; archives themselves are not served); `upload_url`
  `<web>/api/uploads/repos/<owner>/<repo>/releases/<id>/assets{?name,label}` (the GHES upload
  origin of the description; not served); `immutable: false`.
* **Latest.** A published full release with `make_latest: "true"` (the default) becomes the
  latest; `"false"` leaves the latest as it is; `"legacy"`, or losing the latest (deleted,
  unpublished, made a pre-release), picks the published full release with the newest
  `created_at`, then the higher version number in the tag. Drafts and pre-releases are never
  latest. `GET releases/latest` without one: 404.
* **Webhooks** (`release`, to Apps subscribed to it): create a draft `created`; create
  published `created`, `published`, `released` (pre-release: `prereleased`); publish a draft
  `published`, `released`/`prereleased`; full to pre-release `prereleased`, back `released`;
  back to draft `unpublished`; name, body, tag name or `make_latest` changed `edited` with
  `changes` (sent first); delete `deleted`.
* **Generated notes** (`POST releases/generate-notes`, and `generate_release_notes: true` on
  create, which uses the generated name unless `name` is given and appends the notes to
  `body`): the PRs whose merge or squash commit is between the previous release and the
  target (`previous_tag_name`, or else the newest published release whose tag is an ancestor
  of the target), oldest merge first, in GitHub's default layout:

  ```text
  ## What's Changed
  * <title> by @<author> in <web>/<owner>/<repo>/pull/<n>

  ## New Contributors
  * @<author> made their first contribution in <web>/<owner>/<repo>/pull/<n>

  **Full Changelog**: <web>/<owner>/<repo>/compare/<previous>...<tag>
  ```

  (`**Full Changelog**: .../commits/<tag>` without a previous release; only that line when no
  PR was merged). `name` is the tag. The target is the tag's commit, else
  `target_commitish` (default the default branch); an unknown target or `previous_tag_name`
  answers 404. `.github/release.yml` (categories, exclusions) is not read.

### Pull-request refs (`refs/pull/<n>/head`, `refs/pull/<n>/merge`)

Every PR has refs in its base repository (where fork PRs would put them too):

* **`refs/pull/<n>/head`** is the PR's `head.sha`. It is created when the PR opens, moves with
  every push to the head branch (git or REST, force pushes included) while the PR is open, is
  set again on reopen, and stays at the last head after close, merge or deletion of the head
  branch. A head branch deleted and pushed again while the PR is open moves it (and raises
  `synchronize`); a closed PR does not follow its branch.
* **`refs/pull/<n>/merge`** is the test merge commit of an open PR: parents (base, head),
  tree from `git merge-tree`, message `Merge <head sha> into <base sha>`, author the PR's
  author, committer `GitHub Enterprise <noreply@<hostname>>`. `merge_commit_sha` reports it
  while the PR is open. It is computed lazily, once per (head, base) pair: when the API reads
  the PR (get, list, create, update, commits, files) and before every upload-pack request
  (clone, fetch, `ls-remote`), so a fetch always sees the test merge of the current tips. A
  REST ref read alone (`git/ref`, `git/matching-refs`) does not compute it (GHES documents that
  reading the PR triggers it). While the PR conflicts the ref does not exist and
  `merge_commit_sha` is `null`. When the PR is closed or merged the ref stays at its last
  test merge and is not updated any more; `merge_commit_sha` is then the real merge or squash
  commit (merged) or the last test merge (closed unmerged).
* Advertised by upload-pack (protocol v0, v1 and v2 `ls-refs`): `git ls-remote` lists them,
  `git fetch origin pull/1/head` and
  `git fetch origin '+refs/pull/*/head:refs/remotes/origin/pr/*'` work, and a default clone does not fetch them (its refspec is `refs/heads/*`).
  `GET git/ref/pull/<n>/head` (and `/merge`) and `git/matching-refs/pull/` return them.
* **Read-only.** receive-pack runs with `receive.hideRefs=refs/pull`: a push to or delete of a
  pull ref is rejected per ref with `! [remote rejected] HEAD -> refs/pull/1/head (deny
  updating a hidden ref)` (`deny deleting a hidden ref`), the rest of the push goes through.
  REST create, update and delete of a `refs/pull/...` ref answer 422 `Reference update failed`.
* Reporting: pull refs are not in the repository entity's `refs` (they are derivable from the
  PR entities: `head.sha`, and `merge_commit_sha` while open), are not treated as existing
  commits when a push lists its new commits, and changing them emits no `ghes.push`, domain
  event or webhook.
* Reset, seeding, deletion: pull refs exist only in the live repository, never in the
  baseline store, so a reset removes all of them (no seed has PRs); `refs/pull/*` in a seed
  bundle (or a `source:` repository) is ignored like every ref outside `refs/heads` and
  `refs/tags`, and numbering starts at 1. Deleting a repository removes its PRs and refs; a
  repository created again under the name starts empty. PR numbers are shared with issues,
  which do not exist, so every number has pull refs.

Jenkins: a Pipeline `checkout scmGit(branches: [[name: '<head sha>']], userRemoteConfigs:
[[url: ..., refspec: '+refs/pull/<n>/head:refs/remotes/origin/pr/<n>']])` builds a PR head
(and the same with `refs/pull/<n>/merge` the test merge). A multibranch project with the plain
Git branch source scans and builds the branches. With the "Discover other refs" trait
(`pull/*/head`, name mapping `pr-@{1}`) it finds the PR heads (job `pr-1`), but with the pinned
git plugin 5.7.0 their builds fail (`Couldn't find any revision to build`: the plugin looks
for `origin/pr-1` and, in its cache, `refs/pull/1/head`, while the trait fetches into
`refs/remotes/origin/pull/*/head`). Adding the "Specify ref specs" trait with
`+refs/heads/*:refs/remotes/@{remote}/*`, `+refs/pull/*/head:refs/pull/*/head` and
`+refs/pull/*/head:refs/remotes/@{remote}/pr-*` makes them build at the PR head. All three
are exercised by `tests/live/test_live_jenkins_pull_refs.py` (Jenkins 2.479.1).

## Checks and commit statuses

Model: a check suite belongs to one (head sha, App). Suites are created (`check_suite
requested`) when a branch is pushed to a repository where an installed App has the `checks`
permission, unless the repository's preference (`PATCH .../check-suites/preferences`,
`auto_trigger_checks`) turns that App off; by `POST .../check-suites` (200 when it exists,
201 when created); and implicitly by an App's first check run on a sha. A suite's `status` is
`queued`/`in_progress`/`completed` and its `conclusion` is derived from its latest runs (first
of action_required, failure, timed_out, cancelled, neutral, success, skipped; assumed);
re-requesting a run or a suite resets the suite to `queued` with no conclusion (the run itself
is unchanged, as the description says) until its App updates a run again.

Check runs: `status` `queued` (default), `in_progress`, `completed` (`waiting`, `requested`,
`pending` are refused: "Only GitHub Actions can set" them); a `conclusion` sets `completed`;
`completed` (or `completed_at`) needs a conclusion; `started_at` defaults to the creation time,
`completed_at` to the completion time; `output` (`title` and `summary` on create, `summary` on
update, `text`, `images`), annotations at most 50 per request and appended across updates
(`GET .../annotations`), `actions` at most 3 (label 20, description 40, identifier 20
characters), `details_url` (default: the App's page), `external_id`; `pull_requests` lists
open PRs whose head is the run's sha. Listing (`commits/{ref}/check-runs`,
`check-suites/{id}/check-runs`): newest first, `filter=latest` (default: the newest run per App
and name) or `all`, `check_name`, `status`, `app_id`.

Permissions (the description: "To create a check run, you must use a GitHub App. OAuth apps
and authenticated users are not able to"): creating or updating runs and creating or
re-requesting suites needs an App installation token whose app has `checks: write` covering
the repository. A user token answers 403 `You must authenticate via a GitHub App.`; an app
without the permission 403 `Resource not accessible by integration`; updating another App's
run 403 `Invalid app_id ... - check run can only be modified by the GitHub App that created
it.`; re-requesting another App's run 403 (the description's 403); re-requesting a run that is
not completed 422 (status texts assumed). Reads need read access only (users included).
Preferences need repository admin (users with write access; installations with
`administration: write`).

Commit statuses: `POST /statuses/{sha}` needs push access (installations: `statuses: write`);
states `error`, `failure`, `pending`, `success`; `context` (default `default`) compared
case-insensitively; at most 1000 statuses per sha and context (422), as the description says.
`GET .../commits/{ref}/statuses` lists newest first; `GET .../commits/{ref}/status` combines
the latest status per context: `failure` if any is error/failure, `pending` if there are none
or one is pending, else `success` (the description's rules).

Pull requests: `mergeable_state` is `unstable` when the PR is mergeable, meets its branch
protection, and a latest check run of its head has a failing conclusion (failure, timed_out,
cancelled, action_required) or a latest status is error/failure (assumed); `blocked` and
`behind` come from branch protection (next section).

## Branch protection

Classic branch protection, per **exact branch name**: `PUT /repos/{o}/{r}/branches/{branch}/protection`
(the description's body: the four keys `required_status_checks`, `enforce_admins`,
`required_pull_request_reviews`, `restrictions` are required and may be `null`), `GET`,
`DELETE`, and the sub-resources `required_status_checks` (GET/PATCH/DELETE, `contexts`
GET/POST/PUT/DELETE), `required_pull_request_reviews` (GET/PATCH/DELETE), `enforce_admins`
(GET/POST/DELETE), `required_signatures` (GET/POST/DELETE), `restrictions` (GET/DELETE,
`users` and `apps` GET/POST/PUT/DELETE). Wildcard rules (`release/*`) exist in GitHub only
through GraphQL and the UI and are not emulated; rulesets (`/rulesets`, `/rules/branches/{b}`)
answer 501 with "Rulesets are not emulated; classic branch protection is".

Ways to set it: the REST API (a repository admin or a site admin; installations need
`administration: write`), `repositories[].protection` in `ghes.yaml` (restored by every reset),
or one line in a test: `yard.github.protect_branch("acme/app", required_checks=["ci"],
required_reviews=1, strict=True)` (`GhesAdmin.protect_branch(owner, name, branch, ...)`, through
`PUT /__ghes/repos/{o}/{r}/branches/{branch}/protection`, no admin identity needed; any other
key of the PUT body as a keyword; `unprotect_branch`). `GET /branches/{b}` and the branch list
report `protected`, and `protection.required_status_checks` with `enforcement_level`
(`off`, `non_admins`, `everyone` when `enforce_admins`), which is how tools read the required
checks without admin access.

**Who bypasses.** Repository admins, unless `enforce_admins`. Admins are: the owner of a
user-owned repository, the organization's `admins` (owners), the repository's `admins`, and an
installation whose token holds `administration: write`. Site admins are not repository admins
by that alone (they may manage protection, not bypass it). `bypass_pull_request_allowances`
(users, app slugs) skips the review requirement only.

**Merging** (`PUT /pulls/{n}/merge`), after the 409 head check and the conflict check, answers
405 with the first unmet rule, in this order:

| Rule | Message |
|---|---|
| `lock_branch` | `Cannot change this locked branch` |
| `restrictions` (actor not listed) | `You're not authorized to push to this branch. Visit ... for more information.` |
| `required_linear_history` and `merge_method: merge` | `Merge commits are not allowed on this protected branch.` |
| a latest `CHANGES_REQUESTED` review | `Changes have been requested.` |
| too few approvals | `At least 1 approving review is required by reviewers with write access.` (`At least 2 approving reviews are ...`) |
| a required check missing / pending / failing / from another App | `Required status check "ci" is expected.` / `... is in progress.` / `... is failing.` / `... was not set by the expected GitHub App.`; several missing: `2 of 3 required status checks are expected.` |
| `strict` and the head is behind the base | `Head branch is not up to date with the base branch.` |

A required context is met by the latest check run(s) of that name (latest per App and name)
and by the latest commit status of that context (case-insensitive); when both exist both must
pass; `success`, `neutral` and `skipped` pass. With `app_id` only that App's runs, and statuses
created by that App's bot, count. `mergeable_state` is `blocked` (lock, reviews, required
checks), else `behind` (strict, out of date), else `unstable`/`clean`; it does not depend on
who reads the PR.

**Pushes** to a protected branch are refused per ref for a pusher who does not bypass: through
git (an `update` hook; `remote: error: GH006: Protected branch update failed for
refs/heads/main.` then the reason, the ref `[remote rejected] (hook declined)`, other refs of
the push go through), the git refs API (422) and the contents API (409, message `Protected
branch update failed for refs/heads/main. <reason>`). Reasons: lock, restrictions, deletion
without `allow_deletions` (`Cannot delete this protected branch`; git itself refuses deleting
the default branch first), a non-fast-forward without `allow_force_pushes` (`Cannot force-push
to this protected branch`), `required_pull_request_reviews` set (`Changes must be made through a
pull request.`), required checks of the pushed commit not green (the texts above; a commit
whose required checks are green may be pushed), merge commits under `required_linear_history`
(`This branch must not contain merge commits.`). The merges the emulator performs for the merge
endpoint are not pushes; `update-branch` (a merge into the head branch) is one: refused 422 with
the same message when the head branch is protected, and a delayed one records
`branch_update_failed` on the PR timeline. Every text and its basis is in `MESSAGES`
(`mockyard_emulators.ghes.protection`) and docs/FIDELITY.md.

Stored and returned, not enforced: `required_conversation_resolution` (no review threads),
`require_code_owner_reviews`, `require_last_push_approval`, `required_signatures`,
`block_creations`, `allow_fork_syncing`, `dismissal_restrictions`. Teams are refused (422: the
emulator has none).

The repository entity gets `protection` (branch -> the settings that differ from the defaults)
when a branch is protected; changes emit `ghes.branch_protection.updated` / `.deleted`.

## Reviews

`GET/POST /pulls/{n}/reviews`, `GET/PUT/DELETE .../reviews/{id}` (PUT edits the body, DELETE
removes a pending review), `POST .../reviews/{id}/events` (submit), `PUT
.../reviews/{id}/dismissals`. `event` `APPROVE`, `REQUEST_CHANGES` (body required), `COMMENT`
(body required), or none (a pending review, listed for its author only, one per user). The PR
author can neither approve nor request changes (422 `Can not approve your own pull request`).
Review comments (`comments`, `/pulls/{n}/comments`) are not emulated. For protection, per user
the latest APPROVED / CHANGES_REQUESTED / DISMISSED review decides; reviews by Apps do not
count. `dismiss_stale_reviews` dismisses approvals when the head moves. Webhook
`pull_request_review` `submitted` and `dismissed`; the PR state file gets `reviews` and timeline
entries `reviewed`, `review_pending`, `review_dismissed`. `yard.github.review_pr(repo, n,
"APPROVE", token=...)`.

## Organization and repository webhooks

`/orgs/{org}/hooks` and `/repos/{o}/{r}/hooks`: list, create, get, update, delete, `config`
GET/PATCH, `pings`, `deliveries` (list with `cursor`, get) and `deliveries/{id}/attempts`
(redeliver, 202). Org hooks need an org owner (`admins`) or a site admin, repository hooks a
repository admin or a site admin; installations `organization_hooks` / `repository_hooks`;
others get 404. Declared hooks (`organizations[].hooks`, `repositories[].hooks`) come back on
every reset; API-created ones go. Ids: declared `id`, else 1, 2, ... (the next free one).
`yard.github.create_hook("acme", url=..., events=["push"])` (or `"acme/app"`) creates one
through `POST /__ghes/hooks` without a permission check.

Delivery uses the App machinery (queue per hook, one attempt, `webhook_timeout`, delivery
entities, redelivery with the same GUID): `X-GitHub-Hook-ID` is the hook id,
`X-GitHub-Hook-Installation-Target-Type` `organization` or `repository` with the org or
repository id as target id, `X-Hub-Signature-256` (and `X-Hub-Signature`) with the hook's
secret, `content_type` `json` or `form` (default `form`, as the description says),
`insecure_ssl` stored only. Payloads are the App payloads without `installation`. `events`
selects (`*`: all; default `["push"]`); `check_run` reaches hooks only as `created` and
`completed`, `check_suite` only as `completed`; `active: false` sends nothing. A `ping` goes
out when a hook is created through the API (and on `POST .../pings`). The hook's
`last_response` reflects the latest attempt. Entities: `ghes/hooks/<id>` (secret masked);
deliveries carry `hook_id` and `target_type`; `GET /__ghes/deliveries?hook_id=` filters.

Admin and client: `POST /__ghes/repos/{owner}/{repo}/check-runs/{id}/requested-action`
(`{"identifier": ..., "sender": login}`) simulates the UI button. `GhesAdmin.check_runs`,
`check_run`, `wait_for_check`, `request_check_action`, `statuses`, `combined_status`,
`create_status`; the same on `yard.github`. `reset()` clears suites, runs, statuses and
preferences.

## Webhooks

| Event | Actions | Raised when |
|---|---|---|
| `push` | | every ref change: git push (per ref), contents API, refs API, merges |
| `create` / `delete` | | a branch or tag is created / deleted (with its `push`) |
| `pull_request` | `opened`, `edited` (title, body, base; with `changes`), `closed` (`merged` true or false), `reopened`, `synchronize` (with `before`/`after`), `labeled` / `unlabeled` (with `label`) | PR API calls; pushes to the head branch (also by update-branch); label changes |
| `issue_comment` | `created`, `edited` (with `changes`), `deleted` | comment API calls on PRs |
| `installation` | `created`, `deleted` | on demand: `POST /__ghes/apps/{id}/installations/{iid}/event` |
| `ping` | | on demand: `POST /__ghes/apps/{id}/ping` |
| `check_suite` | `requested`, `rerequested`, `completed` | a branch push (per App with the `checks` permission and auto-trigger on); re-request; all of the suite's latest runs completed. Only to the suite's App |
| `check_run` | `created`, `completed`, `rerequested`, `requested_action` (with `requested_action.identifier`) | run created (a run created already completed also sends `completed`); run completed; re-request; a user clicking an action button (simulated: `POST /__ghes/repos/{o}/{r}/check-runs/{id}/requested-action`). Only to the run's App |
| `status` | | a commit status is created (to every installed App subscribed to `status`) |
| `pull_request_review` | `submitted`, `dismissed` | a review is submitted (created with an event, or a pending one submitted); dismissed (API or `dismiss_stale_reviews`) |
| `release` | `created`, `published`, `released`, `prereleased`, `edited` (with `changes`), `unpublished`, `deleted` | release API calls (see "Releases") |

Organization and repository webhooks get the same events (see "Organization and repository
webhooks" for their selection and headers).

A delivery goes to every App whose installation covers the repository, which subscribes to the
event and has an active webhook URL. Payloads carry `repository`, `organization` (org-owned
repositories), `enterprise`, `sender`, `installation {id, node_id}` and the event's own fields,
and are validated in the tests against the description's `x-webhooks` schemas (push payloads
use its integer timestamps and `organization` login form of `repository`). Headers:
`X-GitHub-Event`, `X-GitHub-Delivery` (UUID4), `X-GitHub-Hook-ID`,
`X-GitHub-Hook-Installation-Target-ID` (app id), `X-GitHub-Hook-Installation-Target-Type:
integration`, `X-Hub-Signature` (HMAC-SHA1) and `X-Hub-Signature-256` when a secret is set,
`X-GitHub-Enterprise-Host`, `X-GitHub-Enterprise-Version`, `User-Agent:
GitHub-Hookshot/mockyard`, `Content-Type` (`application/json`, or
`application/x-www-form-urlencoded` with `payload=<json>` for `content_type: form`).

Delivery is asynchronous: payloads are built and queued while the change is reported (so the
order per app is the order of the domain events, e.g. `push` before the `synchronize` it
causes), then one worker task per app sends them, one attempt each, with `webhook_timeout`
(10 s) and no automatic retry. Neither the API nor `git push` waits for a receiver. Every
attempt is an immutable entity `ghes/deliveries/<n>-<event>` (request headers and payload,
response status, headers and body or the error, duration, `redelivery`) plus a
`ghes.webhook.delivery` journal event whose correlation is the delivery GUID. Status strings:
`OK`, `Invalid HTTP Response: <code>`, `timed out`, `failed to connect to host`. Redelivery
(`POST /app/hook/deliveries/{id}/attempts`, or `POST /__ghes/deliveries/{n}/redeliver`) sends
the same payload with the same GUID as a new attempt marked `redelivery: true`.

Admin: `GET /__ghes/deliveries?event=&action=&app_id=&status=success|failure&after=<id>`,
`GET /__ghes/deliveries/{n}`, `POST /__ghes/deliveries/{n}/redeliver`,
`POST /__ghes/webhooks/drain?timeout=` (wait until queues are empty),
`POST /__ghes/apps/{id}/ping`, `POST /__ghes/apps/{id}/installations/{iid}/event`
(`{"action": "created"|"deleted"}`), `POST /__ghes/apps/{id}/installations/{iid}/token` (mint
without a JWT, for strict mode). `GhesAdmin` wraps them (`wait_for_delivery`, `redeliver`,
`ping`, `installation_event`, `drain_webhooks`) plus `open_pr`, `merge_pr`, `close_pr`,
`comment`, `installation_token`, `set_app_webhook`, `as_app`, `update_branch`,
`commit_pulls`, `create_label`, `add_labels`, `remove_label`, `create_release`,
`release_by_tag` (on `yard.github` the same with `"owner/name"`: `add_labels(repo, n,
*labels)`, `release(repo, tag)`), `create_hook`, `protect_branch`,
`unprotect_branch` and `review_pr`. `GET /__ghes/deliveries` also takes `hook_id=`;
`POST /__ghes/hooks` and `PUT|DELETE /__ghes/repos/{o}/{r}/branches/{b}/protection`,
`GET /__ghes/repos/{o}/{r}/protection` are the admin side of hooks and protection.

## Push detection

For every `git-receive-pack` request the CGI bridge passes `MOCKYARD_GHES_PUSH_FILE` (a fresh
name under `<data>/tmp/`), `MOCKYARD_GHES_REQUEST_ID` and `MOCKYARD_GHES_PUSHER` to
`git http-backend`; the environment flows to `receive-pack` and its hooks. A `post-receive` hook,
shared by all repositories through `core.hooksPath` (`<data>/hooks/`, set in each bare repo's
config), copies its stdin (`<old> <new> <ref>` lines, exactly what git applied) to that file.
`receive-pack` runs the hook before it exits, so when the backend process has exited the bridge
reads and deletes the file. The bridge holds back the final chunk of the HTTP response until the
updates are processed, so `git push` returns only after the journal event, the entity and the
domain events exist (and webhook deliveries are queued; they are sent afterwards and never
delay the push). No sockets, no polling; concurrent pushes each get their own file.
REST writes (contents, refs) move refs with compare-and-swap `update-ref` under a per-repository
lock and report through the same code path.

## Faults and the call journal

GHES takes the faults every service shares (docs/runtime.md, "Service capabilities"; keys in
docs/mocks.md, "Faults"): `PUT /__ghes/faults`, `yard.ghes.fault(...)`, `mockyard fault add
ghes ...`. Paths are the request paths (`/api/v3/repos/{owner}/{repo}/pulls`, smart HTTP and
raw paths). An injected `status` without `body` answers like the emulator's own errors: under
`/api/v3` the error JSON (`message`, `documentation_url`, `status`) with `Server`,
`X-GitHub-*` and, when enabled, rate-limit headers; elsewhere `<status>: <phrase>` as text.
Presets:

| Preset | Answer |
|---|---|
| `bad_credentials`, `expired_token` | 401 `Bad credentials`: what an unknown installation token, an expired or revoked one gets |
| `rate_limited` | 403 `API rate limit exceeded for <login>.` with `X-RateLimit-Remaining: 0`, `Used` = `Limit` |

`GET /__ghes/calls?method=&path=&status=&after=` (`yard.ghes.calls()`, `mockyard calls
ghes`) lists the newest 500 requests since the reset with headers (credentials redacted),
bodies up to 64 KiB, status and the fault that applied; `ghes.api.request` events stay as
they are, and each injected fault adds a `ghes.fault.injected` event. A reset clears both.

## Reporting

Journal events (source `ghes`):

| Kind | Entity | Data |
|---|---|---|
| `ghes.api.request` | | method, path, status, operation_id, identity, request_id, duration_ms |
| `ghes.api.unimplemented` | `ghes/unimplemented/<n>` (one per distinct operation, with `count`) | method, path, operation_id |
| `ghes.git.request` | | method, path, service, repo, status, protocol (`v0`/`v2`), identity, bytes_in/out, ref_updates |
| `ghes.push` | `ghes/repos/<owner>/<repo>` | origin (`git`/`rest`), pusher, request_id, updates: ref, before, after, created, deleted, forced, commits |
| `ghes.repo.created` / `.updated` / `.deleted` / `.renamed` / `.baseline` | `ghes/repos/<owner>/<repo>` | |
| `ghes.pull_request.<action>` (`opened`, `edited`, `synchronize`, `closed`, `reopened`, `commented`, `comment_edited`, `comment_deleted`, `labeled`, `unlabeled`, `branch_updated`, `branch_update_failed`, `delivery`) | `ghes/repos/<owner>/<repo>/pulls/<n>` | number, actor, changes/before/after, comment_id, delivery |
| `ghes.label.created` / `.updated` / `.deleted` | `ghes/repos/<owner>/<repo>/labels` | id, name, actor |
| `ghes.release.<first action>` (`created`, `edited`, `published`, `released`, `prereleased`, `unpublished`, `updated`), `ghes.release.deleted` | `ghes/repos/<owner>/<repo>/releases/<id>` | id, tag, actions (the webhook actions raised), actor |
| `ghes.issue_comment.created` / `.edited` / `.deleted` | `ghes/repos/<owner>/<repo>/comments/<id>` | number, id, actor |
| `ghes.webhook.delivery` (correlation: delivery GUID) | `ghes/deliveries/<n>-<event>` (immutable) | id, event, action, app_id, status, status_code, redelivery, duration |
| `ghes.app.token_created`, `ghes.app.token_revoked` | | installation, expiry, narrowing (token redacted) |
| `ghes.branch_protection.updated` / `.deleted` | `ghes/repos/<owner>/<repo>` (its `protection`) | branch, actor |
| `ghes.hook.configured` / `.created` / `.updated` / `.deleted` | `ghes/hooks/<id>` | id, scope, owner, actor |
| `ghes.raw.request`, `ghes.reset`, `ghes.config.baseline` | | |
| `ghes.subdomain.unserved` | | subdomain, host, method, path, status (501) |

The repository entity holds the metadata, `refs` (name -> sha), `branches` (name -> sha and the
head commit's subject) and `tags` (name -> object sha and peeled commit).

### State files

* `ghes/repos/<owner>/<repo>.yaml`: the repository (above).
* `ghes/repos/<owner>/<repo>/pulls/<n>.yaml`: one pull request, self-contained for a reader.
  Re-emitted on every change, comment and webhook delivery attempt. Keys, in order: `number`,
  `title`, `state`, `merged`, `draft`, `user`, `head`/`base` (`ref`, `sha`), `mergeable`,
  `mergeable_state` (as last computed by an API read; `null`/`unknown` before that and once
  closed), `merged_by`, `merge_commit_sha`, `comments_count`, timestamps, `id`, `labels`
  (names); then the bulky ones: `body`, `comments` (live comments in order: `id`, `user`, `created_at`, `updated_at`,
  `body`), `timeline` (every change in order, each with `event`, `actor`, `at`: `opened` with
  `head`/`base`, `edited` with `fields`, `synchronize` with `before`/`after`, `commented`,
  `comment_edited`, `comment_deleted` with `comment_id`, `closed`, `reopened`, `merged` with
  `method` and `merge_commit_sha`, `labeled`/`unlabeled` with `label`, `branch_updated` with
  `before`/`after`/`base`, `branch_update_failed` with `reason`) and `deliveries` (paths of the `ghes/deliveries/<n>-<event>`
  entities raised for this PR, in attempt order). A deleted comment leaves `comments` but stays
  in `timeline`.
* The PR file also has `checks` (after `body`) for the PR's head sha: `check_runs` (latest
  run per app and name: `id`, `name`, `app`, `status`, `conclusion`, `started_at`,
  `completed_at`, `title`, `details_url`), `statuses` (latest per context: `context`,
  `state`, `description`) and `combined_status`; it is re-emitted whenever a run or status of
  that sha changes, and `timeline` gets a `check_completed` entry (`name`, `app`,
  `conclusion`, `check_run_id`) when a run completes.
* `ghes/repos/<owner>/<repo>/check-runs/<id>.yaml`: one check run (output, annotations,
  actions); `ghes/repos/<owner>/<repo>/check-suites/<id>.yaml`: one suite with its runs;
  `ghes/repos/<owner>/<repo>/statuses/<sha>.yaml`: the combined status of a commit.
* `ghes/repos/<owner>/<repo>/comments/<id>.yaml`: one issue comment (removed when deleted).
* `ghes/repos/<owner>/<repo>/labels.yaml`: the repository's labels (`id`, `name`, `color`,
  `description`, `default`), re-emitted on every label create, update or delete (including one
  created by adding its name to a PR); absent while the repository has only its untouched
  defaults.
* `ghes/repos/<owner>/<repo>/releases/<id>.yaml`: one release (`tag_name`, `name`, `draft`,
  `prerelease`, `latest`, `target_commitish`, `author`, timestamps, `body`), removed when
  deleted.
* `ghes/hooks/<id>.yaml`: one organization or repository webhook (`scope`, `target`, `active`,
  `events`, `config` with the secret masked); the PR file has `reviews` once a review exists,
  the repository file `protection` once a branch is protected.
* `ghes/deliveries/<n>-<event>.yaml`: one delivery attempt, never rewritten.
* `ghes/unimplemented/<n>.yaml`, `config-status/ghes.yaml`.

The projector writes files behind the journal (about 200 ms debounce): to read a file right
after an action, wait until `state/.watermark` (or `GET /__admin/watermark` `projected`)
reaches the journal `last_seq` seen after the action.

## Domain events

`emulator.events` is a `DomainEventBus`: `subscribe(handler, kinds=None)` (sync or async
handlers; returns an unsubscribe function). Events are frozen dataclasses with `repo`
(`RepoRef(id, owner, name)`), `actor` (`Identity`), `origin` (`git`, `rest`, `seed`, `admin`) and
`request_id`:

* `Push`: `ref`, `before`, `after` (exact SHAs, 40 zeros when absent), `created`, `deleted`,
  `forced`, `commits` (new commits oldest first, each with sha, tree, message, author,
  committer, added/removed/modified paths; at most 2048, `commits_truncated`), `head_commit`.
* `RefCreated`, `RefDeleted` (`ref`, `sha`), `RepositoryCreated`, `RepositoryDeleted`,
  `RepositoryUpdated` (`changes`).
* `PullRequestChanged` (`action`, `number`, `pull` snapshot, `changes`, `before`/`after`);
  its subclass `mockyard_emulators.ghes.labels.PullRequestLabeled` (`labeled`/`unlabeled`, `label`
  snapshot).
* `mockyard_emulators.ghes.releases.ReleaseChanged` (`action`, `release` snapshot, `changes`; kind
  `release`).
*
  `IssueCommentChanged` (`action`, `number`, `comment` and `pull` snapshots, `changes`).

The webhook dispatcher is subscribed first and the PR tracker (which turns head pushes into
`synchronize`) second, so a push is queued before the `synchronize` it causes.

Per repository, events are published in the order changes were applied (under the repository
lock); for a push, per ref, `RefCreated`/`RefDeleted` comes before `Push`. A failing handler is
logged and counted (`domain_event_failures` in `/__ghes/healthz`), never propagated.

## Implemented operations

Generated from the route registry by `scripts/ghes_openapi_subset.py`; a test fails when the
committed subset is out of date with the registry. Any other operation of the description
answers `501` with a GitHub-shaped body naming its operationId, and is recorded as
`ghes/unimplemented/<n>`. Paths that are no operation of the description answer `404`.

<!-- operations:begin -->
| operationId | Method | Path (under `/api/v3`) |
|---|---|---|
| [`meta/root`](https://docs.github.com/enterprise-server@3.16/rest/meta/meta#github-api-root) | GET | `/` |
| [`apps/get-authenticated`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-the-authenticated-app) | GET | `/app` |
| [`apps/get-webhook-config-for-app`](https://docs.github.com/enterprise-server@3.16/rest/apps/webhooks#get-a-webhook-configuration-for-an-app) | GET | `/app/hook/config` |
| [`apps/update-webhook-config-for-app`](https://docs.github.com/enterprise-server@3.16/rest/apps/webhooks#update-a-webhook-configuration-for-an-app) | PATCH | `/app/hook/config` |
| [`apps/list-webhook-deliveries`](https://docs.github.com/enterprise-server@3.16/rest/apps/webhooks#list-deliveries-for-an-app-webhook) | GET | `/app/hook/deliveries` |
| [`apps/get-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/apps/webhooks#get-a-delivery-for-an-app-webhook) | GET | `/app/hook/deliveries/{delivery_id}` |
| [`apps/redeliver-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/apps/webhooks#redeliver-a-delivery-for-an-app-webhook) | POST | `/app/hook/deliveries/{delivery_id}/attempts` |
| [`apps/list-installations`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#list-installations-for-the-authenticated-app) | GET | `/app/installations` |
| [`apps/get-installation`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-an-installation-for-the-authenticated-app) | GET | `/app/installations/{installation_id}` |
| [`apps/create-installation-access-token`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#create-an-installation-access-token-for-an-app) | POST | `/app/installations/{installation_id}/access_tokens` |
| [`apps/get-by-slug`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-an-app) | GET | `/apps/{app_slug}` |
| [`apps/list-repos-accessible-to-installation`](https://docs.github.com/enterprise-server@3.16/rest/apps/installations#list-repositories-accessible-to-the-app-installation) | GET | `/installation/repositories` |
| [`apps/revoke-installation-access-token`](https://docs.github.com/enterprise-server@3.16/rest/apps/installations#revoke-an-installation-access-token) | DELETE | `/installation/token` |
| [`meta/get`](https://docs.github.com/enterprise-server@3.16/rest/meta/meta#get-apiname-meta-information) | GET | `/meta` |
| [`orgs/get`](https://docs.github.com/enterprise-server@3.16/rest/orgs/orgs#get-an-organization) | GET | `/orgs/{org}` |
| [`orgs/list-webhooks`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#list-organization-webhooks) | GET | `/orgs/{org}/hooks` |
| [`orgs/create-webhook`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#create-an-organization-webhook) | POST | `/orgs/{org}/hooks` |
| [`orgs/delete-webhook`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#delete-an-organization-webhook) | DELETE | `/orgs/{org}/hooks/{hook_id}` |
| [`orgs/get-webhook`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#get-an-organization-webhook) | GET | `/orgs/{org}/hooks/{hook_id}` |
| [`orgs/update-webhook`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#update-an-organization-webhook) | PATCH | `/orgs/{org}/hooks/{hook_id}` |
| [`orgs/get-webhook-config-for-org`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#get-a-webhook-configuration-for-an-organization) | GET | `/orgs/{org}/hooks/{hook_id}/config` |
| [`orgs/update-webhook-config-for-org`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#update-a-webhook-configuration-for-an-organization) | PATCH | `/orgs/{org}/hooks/{hook_id}/config` |
| [`orgs/list-webhook-deliveries`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#list-deliveries-for-an-organization-webhook) | GET | `/orgs/{org}/hooks/{hook_id}/deliveries` |
| [`orgs/get-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#get-a-webhook-delivery-for-an-organization-webhook) | GET | `/orgs/{org}/hooks/{hook_id}/deliveries/{delivery_id}` |
| [`orgs/redeliver-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#redeliver-a-delivery-for-an-organization-webhook) | POST | `/orgs/{org}/hooks/{hook_id}/deliveries/{delivery_id}/attempts` |
| [`orgs/ping-webhook`](https://docs.github.com/enterprise-server@3.16/rest/orgs/webhooks#ping-an-organization-webhook) | POST | `/orgs/{org}/hooks/{hook_id}/pings` |
| [`apps/get-org-installation`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-an-organization-installation-for-the-authenticated-app) | GET | `/orgs/{org}/installation` |
| [`repos/list-for-org`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#list-organization-repositories) | GET | `/orgs/{org}/repos` |
| [`repos/create-in-org`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#create-an-organization-repository) | POST | `/orgs/{org}/repos` |
| [`rate-limit/get`](https://docs.github.com/enterprise-server@3.16/rest/rate-limit/rate-limit#get-rate-limit-status-for-the-authenticated-user) | GET | `/rate_limit` |
| [`repos/delete`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#delete-a-repository) | DELETE | `/repos/{owner}/{repo}` |
| [`repos/get`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#get-a-repository) | GET | `/repos/{owner}/{repo}` |
| [`repos/update`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#update-a-repository) | PATCH | `/repos/{owner}/{repo}` |
| [`repos/list-branches`](https://docs.github.com/enterprise-server@3.16/rest/branches/branches#list-branches) | GET | `/repos/{owner}/{repo}/branches` |
| [`repos/get-branch`](https://docs.github.com/enterprise-server@3.16/rest/branches/branches#get-a-branch) | GET | `/repos/{owner}/{repo}/branches/{branch}` |
| [`repos/delete-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#delete-branch-protection) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection` |
| [`repos/get-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-branch-protection) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection` |
| [`repos/update-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#update-branch-protection) | PUT | `/repos/{owner}/{repo}/branches/{branch}/protection` |
| [`repos/delete-admin-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#delete-admin-branch-protection) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/enforce_admins` |
| [`repos/get-admin-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-admin-branch-protection) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/enforce_admins` |
| [`repos/set-admin-branch-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#set-admin-branch-protection) | POST | `/repos/{owner}/{repo}/branches/{branch}/protection/enforce_admins` |
| [`repos/delete-pull-request-review-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#delete-pull-request-review-protection) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/required_pull_request_reviews` |
| [`repos/get-pull-request-review-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-pull-request-review-protection) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/required_pull_request_reviews` |
| [`repos/update-pull-request-review-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#update-pull-request-review-protection) | PATCH | `/repos/{owner}/{repo}/branches/{branch}/protection/required_pull_request_reviews` |
| [`repos/delete-commit-signature-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#delete-commit-signature-protection) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/required_signatures` |
| [`repos/get-commit-signature-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-commit-signature-protection) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/required_signatures` |
| [`repos/create-commit-signature-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#create-commit-signature-protection) | POST | `/repos/{owner}/{repo}/branches/{branch}/protection/required_signatures` |
| [`repos/remove-status-check-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#remove-status-check-protection) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks` |
| [`repos/get-status-checks-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-status-checks-protection) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks` |
| [`repos/update-status-check-protection`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#update-status-check-protection) | PATCH | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks` |
| [`repos/remove-status-check-contexts`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#remove-status-check-contexts) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks/contexts` |
| [`repos/get-all-status-check-contexts`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-all-status-check-contexts) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks/contexts` |
| [`repos/add-status-check-contexts`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#add-status-check-contexts) | POST | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks/contexts` |
| [`repos/set-status-check-contexts`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#set-status-check-contexts) | PUT | `/repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks/contexts` |
| [`repos/delete-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#delete-access-restrictions) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions` |
| [`repos/get-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-access-restrictions) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions` |
| [`repos/remove-app-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#remove-app-access-restrictions) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/apps` |
| [`repos/get-apps-with-access-to-protected-branch`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-apps-with-access-to-the-protected-branch) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/apps` |
| [`repos/add-app-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#add-app-access-restrictions) | POST | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/apps` |
| [`repos/set-app-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#set-app-access-restrictions) | PUT | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/apps` |
| [`repos/remove-user-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#remove-user-access-restrictions) | DELETE | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/users` |
| [`repos/get-users-with-access-to-protected-branch`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#get-users-with-access-to-the-protected-branch) | GET | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/users` |
| [`repos/add-user-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#add-user-access-restrictions) | POST | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/users` |
| [`repos/set-user-access-restrictions`](https://docs.github.com/enterprise-server@3.16/rest/branches/branch-protection#set-user-access-restrictions) | PUT | `/repos/{owner}/{repo}/branches/{branch}/protection/restrictions/users` |
| [`checks/create`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#create-a-check-run) | POST | `/repos/{owner}/{repo}/check-runs` |
| [`checks/get`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#get-a-check-run) | GET | `/repos/{owner}/{repo}/check-runs/{check_run_id}` |
| [`checks/update`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#update-a-check-run) | PATCH | `/repos/{owner}/{repo}/check-runs/{check_run_id}` |
| [`checks/list-annotations`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#list-check-run-annotations) | GET | `/repos/{owner}/{repo}/check-runs/{check_run_id}/annotations` |
| [`checks/rerequest-run`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#rerequest-a-check-run) | POST | `/repos/{owner}/{repo}/check-runs/{check_run_id}/rerequest` |
| [`checks/create-suite`](https://docs.github.com/enterprise-server@3.16/rest/checks/suites#create-a-check-suite) | POST | `/repos/{owner}/{repo}/check-suites` |
| [`checks/set-suites-preferences`](https://docs.github.com/enterprise-server@3.16/rest/checks/suites#update-repository-preferences-for-check-suites) | PATCH | `/repos/{owner}/{repo}/check-suites/preferences` |
| [`checks/get-suite`](https://docs.github.com/enterprise-server@3.16/rest/checks/suites#get-a-check-suite) | GET | `/repos/{owner}/{repo}/check-suites/{check_suite_id}` |
| [`checks/list-for-suite`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#list-check-runs-in-a-check-suite) | GET | `/repos/{owner}/{repo}/check-suites/{check_suite_id}/check-runs` |
| [`checks/rerequest-suite`](https://docs.github.com/enterprise-server@3.16/rest/checks/suites#rerequest-a-check-suite) | POST | `/repos/{owner}/{repo}/check-suites/{check_suite_id}/rerequest` |
| [`repos/list-commits`](https://docs.github.com/enterprise-server@3.16/rest/commits/commits#list-commits) | GET | `/repos/{owner}/{repo}/commits` |
| [`repos/list-pull-requests-associated-with-commit`](https://docs.github.com/enterprise-server@3.16/rest/commits/commits#list-pull-requests-associated-with-a-commit) | GET | `/repos/{owner}/{repo}/commits/{commit_sha}/pulls` |
| [`repos/get-commit`](https://docs.github.com/enterprise-server@3.16/rest/commits/commits#get-a-commit) | GET | `/repos/{owner}/{repo}/commits/{ref}` |
| [`checks/list-for-ref`](https://docs.github.com/enterprise-server@3.16/rest/checks/runs#list-check-runs-for-a-git-reference) | GET | `/repos/{owner}/{repo}/commits/{ref}/check-runs` |
| [`checks/list-suites-for-ref`](https://docs.github.com/enterprise-server@3.16/rest/checks/suites#list-check-suites-for-a-git-reference) | GET | `/repos/{owner}/{repo}/commits/{ref}/check-suites` |
| [`repos/get-combined-status-for-ref`](https://docs.github.com/enterprise-server@3.16/rest/commits/statuses#get-the-combined-status-for-a-specific-reference) | GET | `/repos/{owner}/{repo}/commits/{ref}/status` |
| [`repos/list-commit-statuses-for-ref`](https://docs.github.com/enterprise-server@3.16/rest/commits/statuses#list-commit-statuses-for-a-reference) | GET | `/repos/{owner}/{repo}/commits/{ref}/statuses` |
| [`repos/compare-commits`](https://docs.github.com/enterprise-server@3.16/rest/commits/commits#compare-two-commits) | GET | `/repos/{owner}/{repo}/compare/{basehead}` |
| [`repos/delete-file`](https://docs.github.com/enterprise-server@3.16/rest/repos/contents#delete-a-file) | DELETE | `/repos/{owner}/{repo}/contents/{path}` |
| [`repos/get-content`](https://docs.github.com/enterprise-server@3.16/rest/repos/contents#get-repository-content) | GET | `/repos/{owner}/{repo}/contents/{path}` |
| [`repos/create-or-update-file-contents`](https://docs.github.com/enterprise-server@3.16/rest/repos/contents#create-or-update-file-contents) | PUT | `/repos/{owner}/{repo}/contents/{path}` |
| [`git/create-blob`](https://docs.github.com/enterprise-server@3.16/rest/git/blobs#create-a-blob) | POST | `/repos/{owner}/{repo}/git/blobs` |
| [`git/get-blob`](https://docs.github.com/enterprise-server@3.16/rest/git/blobs#get-a-blob) | GET | `/repos/{owner}/{repo}/git/blobs/{file_sha}` |
| [`git/create-commit`](https://docs.github.com/enterprise-server@3.16/rest/git/commits#create-a-commit) | POST | `/repos/{owner}/{repo}/git/commits` |
| [`git/get-commit`](https://docs.github.com/enterprise-server@3.16/rest/git/commits#get-a-commit-object) | GET | `/repos/{owner}/{repo}/git/commits/{commit_sha}` |
| [`git/list-matching-refs`](https://docs.github.com/enterprise-server@3.16/rest/git/refs#list-matching-references) | GET | `/repos/{owner}/{repo}/git/matching-refs/{ref}` |
| [`git/get-ref`](https://docs.github.com/enterprise-server@3.16/rest/git/refs#get-a-reference) | GET | `/repos/{owner}/{repo}/git/ref/{ref}` |
| [`git/create-ref`](https://docs.github.com/enterprise-server@3.16/rest/git/refs#create-a-reference) | POST | `/repos/{owner}/{repo}/git/refs` |
| [`git/delete-ref`](https://docs.github.com/enterprise-server@3.16/rest/git/refs#delete-a-reference) | DELETE | `/repos/{owner}/{repo}/git/refs/{ref}` |
| [`git/update-ref`](https://docs.github.com/enterprise-server@3.16/rest/git/refs#update-a-reference) | PATCH | `/repos/{owner}/{repo}/git/refs/{ref}` |
| [`git/get-tag`](https://docs.github.com/enterprise-server@3.16/rest/git/tags#get-a-tag) | GET | `/repos/{owner}/{repo}/git/tags/{tag_sha}` |
| [`git/create-tree`](https://docs.github.com/enterprise-server@3.16/rest/git/trees#create-a-tree) | POST | `/repos/{owner}/{repo}/git/trees` |
| [`git/get-tree`](https://docs.github.com/enterprise-server@3.16/rest/git/trees#get-a-tree) | GET | `/repos/{owner}/{repo}/git/trees/{tree_sha}` |
| [`repos/list-webhooks`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#list-repository-webhooks) | GET | `/repos/{owner}/{repo}/hooks` |
| [`repos/create-webhook`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#create-a-repository-webhook) | POST | `/repos/{owner}/{repo}/hooks` |
| [`repos/delete-webhook`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#delete-a-repository-webhook) | DELETE | `/repos/{owner}/{repo}/hooks/{hook_id}` |
| [`repos/get-webhook`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#get-a-repository-webhook) | GET | `/repos/{owner}/{repo}/hooks/{hook_id}` |
| [`repos/update-webhook`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#update-a-repository-webhook) | PATCH | `/repos/{owner}/{repo}/hooks/{hook_id}` |
| [`repos/get-webhook-config-for-repo`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#get-a-webhook-configuration-for-a-repository) | GET | `/repos/{owner}/{repo}/hooks/{hook_id}/config` |
| [`repos/update-webhook-config-for-repo`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#update-a-webhook-configuration-for-a-repository) | PATCH | `/repos/{owner}/{repo}/hooks/{hook_id}/config` |
| [`repos/list-webhook-deliveries`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#list-deliveries-for-a-repository-webhook) | GET | `/repos/{owner}/{repo}/hooks/{hook_id}/deliveries` |
| [`repos/get-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#get-a-delivery-for-a-repository-webhook) | GET | `/repos/{owner}/{repo}/hooks/{hook_id}/deliveries/{delivery_id}` |
| [`repos/redeliver-webhook-delivery`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#redeliver-a-delivery-for-a-repository-webhook) | POST | `/repos/{owner}/{repo}/hooks/{hook_id}/deliveries/{delivery_id}/attempts` |
| [`repos/ping-webhook`](https://docs.github.com/enterprise-server@3.16/rest/repos/webhooks#ping-a-repository-webhook) | POST | `/repos/{owner}/{repo}/hooks/{hook_id}/pings` |
| [`apps/get-repo-installation`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-a-repository-installation-for-the-authenticated-app) | GET | `/repos/{owner}/{repo}/installation` |
| [`issues/list-comments-for-repo`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#list-issue-comments-for-a-repository) | GET | `/repos/{owner}/{repo}/issues/comments` |
| [`issues/delete-comment`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#delete-an-issue-comment) | DELETE | `/repos/{owner}/{repo}/issues/comments/{comment_id}` |
| [`issues/get-comment`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#get-an-issue-comment) | GET | `/repos/{owner}/{repo}/issues/comments/{comment_id}` |
| [`issues/update-comment`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#update-an-issue-comment) | PATCH | `/repos/{owner}/{repo}/issues/comments/{comment_id}` |
| [`issues/get`](https://docs.github.com/enterprise-server@3.16/rest/issues/issues#get-an-issue) | GET | `/repos/{owner}/{repo}/issues/{issue_number}` |
| [`issues/list-comments`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#list-issue-comments) | GET | `/repos/{owner}/{repo}/issues/{issue_number}/comments` |
| [`issues/create-comment`](https://docs.github.com/enterprise-server@3.16/rest/issues/comments#create-an-issue-comment) | POST | `/repos/{owner}/{repo}/issues/{issue_number}/comments` |
| [`issues/remove-all-labels`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#remove-all-labels-from-an-issue) | DELETE | `/repos/{owner}/{repo}/issues/{issue_number}/labels` |
| [`issues/list-labels-on-issue`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#list-labels-for-an-issue) | GET | `/repos/{owner}/{repo}/issues/{issue_number}/labels` |
| [`issues/add-labels`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#add-labels-to-an-issue) | POST | `/repos/{owner}/{repo}/issues/{issue_number}/labels` |
| [`issues/set-labels`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#set-labels-for-an-issue) | PUT | `/repos/{owner}/{repo}/issues/{issue_number}/labels` |
| [`issues/remove-label`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#remove-a-label-from-an-issue) | DELETE | `/repos/{owner}/{repo}/issues/{issue_number}/labels/{name}` |
| [`issues/list-labels-for-repo`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#list-labels-for-a-repository) | GET | `/repos/{owner}/{repo}/labels` |
| [`issues/create-label`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#create-a-label) | POST | `/repos/{owner}/{repo}/labels` |
| [`issues/delete-label`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#delete-a-label) | DELETE | `/repos/{owner}/{repo}/labels/{name}` |
| [`issues/get-label`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#get-a-label) | GET | `/repos/{owner}/{repo}/labels/{name}` |
| [`issues/update-label`](https://docs.github.com/enterprise-server@3.16/rest/issues/labels#update-a-label) | PATCH | `/repos/{owner}/{repo}/labels/{name}` |
| [`pulls/list`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#list-pull-requests) | GET | `/repos/{owner}/{repo}/pulls` |
| [`pulls/create`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#create-a-pull-request) | POST | `/repos/{owner}/{repo}/pulls` |
| [`pulls/get`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#get-a-pull-request) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}` |
| [`pulls/update`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#update-a-pull-request) | PATCH | `/repos/{owner}/{repo}/pulls/{pull_number}` |
| [`pulls/list-commits`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#list-commits-on-a-pull-request) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}/commits` |
| [`pulls/list-files`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#list-pull-requests-files) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}/files` |
| [`pulls/check-if-merged`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#check-if-a-pull-request-has-been-merged) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}/merge` |
| [`pulls/merge`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#merge-a-pull-request) | PUT | `/repos/{owner}/{repo}/pulls/{pull_number}/merge` |
| [`pulls/list-reviews`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#list-reviews-for-a-pull-request) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews` |
| [`pulls/create-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#create-a-review-for-a-pull-request) | POST | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews` |
| [`pulls/delete-pending-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#delete-a-pending-review-for-a-pull-request) | DELETE | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}` |
| [`pulls/get-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#get-a-review-for-a-pull-request) | GET | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}` |
| [`pulls/update-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#update-a-review-for-a-pull-request) | PUT | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}` |
| [`pulls/dismiss-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#dismiss-a-review-for-a-pull-request) | PUT | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}/dismissals` |
| [`pulls/submit-review`](https://docs.github.com/enterprise-server@3.16/rest/pulls/reviews#submit-a-review-for-a-pull-request) | POST | `/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}/events` |
| [`pulls/update-branch`](https://docs.github.com/enterprise-server@3.16/rest/pulls/pulls#update-a-pull-request-branch) | PUT | `/repos/{owner}/{repo}/pulls/{pull_number}/update-branch` |
| [`repos/get-readme`](https://docs.github.com/enterprise-server@3.16/rest/repos/contents#get-a-repository-readme) | GET | `/repos/{owner}/{repo}/readme` |
| [`repos/list-releases`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#list-releases) | GET | `/repos/{owner}/{repo}/releases` |
| [`repos/create-release`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#create-a-release) | POST | `/repos/{owner}/{repo}/releases` |
| [`repos/generate-release-notes`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#generate-release-notes-content-for-a-release) | POST | `/repos/{owner}/{repo}/releases/generate-notes` |
| [`repos/get-latest-release`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#get-the-latest-release) | GET | `/repos/{owner}/{repo}/releases/latest` |
| [`repos/get-release-by-tag`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#get-a-release-by-tag-name) | GET | `/repos/{owner}/{repo}/releases/tags/{tag}` |
| [`repos/delete-release`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#delete-a-release) | DELETE | `/repos/{owner}/{repo}/releases/{release_id}` |
| [`repos/get-release`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#get-a-release) | GET | `/repos/{owner}/{repo}/releases/{release_id}` |
| [`repos/update-release`](https://docs.github.com/enterprise-server@3.16/rest/releases/releases#update-a-release) | PATCH | `/repos/{owner}/{repo}/releases/{release_id}` |
| [`repos/create-commit-status`](https://docs.github.com/enterprise-server@3.16/rest/commits/statuses#create-a-commit-status) | POST | `/repos/{owner}/{repo}/statuses/{sha}` |
| [`repos/list-tags`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#list-repository-tags) | GET | `/repos/{owner}/{repo}/tags` |
| [`users/get-authenticated`](https://docs.github.com/enterprise-server@3.16/rest/users/users#get-the-authenticated-user) | GET | `/user` |
| [`repos/create-for-authenticated-user`](https://docs.github.com/enterprise-server@3.16/rest/repos/repos#create-a-repository-for-the-authenticated-user) | POST | `/user/repos` |
| [`users/get-by-username`](https://docs.github.com/enterprise-server@3.16/rest/users/users#get-a-user) | GET | `/users/{username}` |
| [`apps/get-user-installation`](https://docs.github.com/enterprise-server@3.16/rest/apps/apps#get-a-user-installation-for-the-authenticated-app) | GET | `/users/{username}/installation` |
<!-- operations:end -->

Common behaviour: `X-GitHub-Enterprise-Version`, `X-GitHub-Request-Id`, `X-GitHub-Media-Type`,
`X-GitHub-Api-Version-Selected`, `X-RateLimit-*`, `X-OAuth-Scopes`; pagination with
`per_page` (default 30, max 100) and `page`, `Link` with `prev`, `next`, `last`, `first`;
errors `{"message", "errors"?, "documentation_url", "status"}` (the documentation URL is the
operation's page); weak `ETag` on every 200 GET and `304` for a matching `If-None-Match`;
`HEAD` for every GET; contents media types `application/vnd.github.raw(+json)`, `.object`,
default JSON with base64 content (60-character lines); a symlink to a regular file answers
with that file, other symlinks are described (`type: symlink`, `target`); submodules are typed
`file` in directory listings; files over 1 MB: default JSON is 403 `too_large`, `.object` gives
`encoding: none` and empty content, raw works; `application/vnd.github.sha`, `.diff` and
`.patch` on get-commit (files paginated by 300, at most 3,000); `.diff`/`.patch` on compare
(250 commits without paging parameters, paginated commits and first-page-only files with
them); create-ref on an empty repository is 409 `Git Repository is empty.`.

## Running locally

```sh
mockyard ghes serve --config fixtures/ghes/config \
    --data .mockyard/ghes-data --port 8088 --state .mockyard/ghes-state

git clone http://alice:ghp_alice_token_0002@127.0.0.1:8088/acme/app.git
curl -s http://127.0.0.1:8088/api/v3/repos/acme/app -H 'Authorization: token ghp_alice_token_0002'
curl -s http://127.0.0.1:8088/raw/acme/app/main/README.md
curl -s 'http://127.0.0.1:8088/__admin/entities?prefix=ghes/repos'    # journal view
curl -s -X POST http://127.0.0.1:8088/__ghes/reset                    # back to the seed
GH_HOST=127.0.0.1:8088 GH_ENTERPRISE_TOKEN=ghp_alice_token_0002 \
    gh api http://127.0.0.1:8088/api/v3/repos/acme/app/branches
```

This is `mockyard serve all` for one emulator, everything on `--port` (docs/serve.md): HTTPS
is on `--port` + 100, the proxy port on + 99, and a changed config is applied. `--data` holds the
bare repositories (`ghes/`, wiped on start) and the HTTPS CA (`ca/`, kept). Without `--state` the
journal is in memory; `--journal FILE` keeps it on disk. `mockyard-emulators ghes serve`
(`python -m mockyard_emulators ghes serve`) takes the same options and needs only the emulators'
package; it serves plain HTTP, without the HTTPS and proxy ports.

In Python: `GhesEmulator(data_dir=..., sink=runtime.sink("ghes"), config_dir=...)`; its `app`
is a plain ASGI application (handles its own lifespan and also starts lazily on the first
request when mounted). `mockyard_emulators.ghes.client.GhesAdmin` creates repositories from a directory
tree or mapping, commits files and creates branches through the public REST API (git database
endpoints), and wraps the admin surface.

## `gh` over plain HTTP

`gh` 2.103 builds REST URLs for an enterprise host as `https://<host>/api/v3/` (observed with
`GH_DEBUG=api`; only the special host `github.localhost` gets `http://api.github.localhost/`,
which is a different URL layout on port 80). So `gh api repos/acme/app` with
`GH_HOST=127.0.0.1:8088` fails against a plain-HTTP emulator. What works: **absolute URLs**,
`gh api http://127.0.0.1:8088/api/v3/repos/acme/app`: gh sends the request as given and, when
`GH_HOST` names the same `host:port`, attaches `GH_ENTERPRISE_TOKEN`; `--paginate` follows the
emulator's absolute `Link` URLs. Tests cover this (skipped without `gh`).

Over HTTPS `gh api repos/acme/app` works as on a real instance: `GH_HOST=localhost:7401` under
`mockyard serve all`, with `SSL_CERT_FILE` set to the environment CA (measured with gh 2.89 on
Linux; gh is a Go program, see the client table in docs/tls.md for macOS). Commands built on
GraphQL (`gh repo view`, `gh pr list`, `gh repo clone`) work over neither: the emulator does not
implement it.

## Known gaps

* Not implemented: plain issues, review comments, requested reviewers,
  assignees/milestones, draft conversion, rebase merges, forks and cross-repository PRs,
  installation suspension, user-to-server tokens, app manifests, GraphQL, SSH git, LFS,
  archives, release assets, rulesets and rule suites (501 naming classic protection), wildcard
  branch-protection rules (GraphQL/UI only in GitHub), tag protection, check run `deployment`,
  GitHub Actions statuses (`waiting`, `pending`, `requested`), the 1000-runs-per-name pruning,
  collaborators/teams, `POST /repos/{o}/{r}/hooks/{id}/tests`, global (`/admin/hooks`) hooks.
* Branch protection: stored but not enforced: `required_conversation_resolution`,
  `require_code_owner_reviews`, `require_last_push_approval`, `required_signatures`,
  `block_creations`, `allow_fork_syncing`, `dismissal_restrictions` (anyone with write access
  may dismiss); `app_id: null` means "any source" (GitHub binds to the App that recently
  provided the check); required checks on the test merge commit and the seven-day window are
  not modelled; a refused git push shows `(hook declined)` where GitHub shows `(protected branch
  hook declined)`; most refusal texts are assumed (`MESSAGES` in `mockyard_emulators.ghes.protection`).
  Apps' approving reviews do not count. The REST statuses for refused ref writes (422 refs API,
  409 contents API) are assumed.
* Pull-request refs: fork (cross-repository) PRs are out of scope (`head` naming another owner
  answers 422), so there are no pull refs for fork heads; the design keeps the refs in the
  base repository, where they would go. The test merge is computed on PR reads and fetches,
  not in the background: REST reads at `pull/<n>/merge` (contents, commits, raw URLs) and
  `git/ref` see it as of the last such trigger. Its message, author and committer are
  assumed. A repository whose branches were all deleted but which still has pull refs is
  not "empty" for the git database API.
* Visibility is coarse: org `members` or "any authenticated user" for users; installations by
  coverage and permission. User tokens are never checked unless they look like `ghs_`/JWT.
* Webhooks: no `X-Hub-Signature` when no secret is set (as the description shows only
  `X-Hub-Signature-256` among the header parameters, sending SHA-1 at all is assumed);
  `insecure_ssl` is stored, not used (no TLS); events other than the table above are not
  raised (`repository`, `pull_request_review_comment`, `check_suite` for manually created
  suites, ...); `commits` in push payloads is not capped at 20. Organization and repository
  hooks: no `username`/`password` config, `last_response` status words other than `unused`
  assumed.
* Installation tokens use the classic 40-character `ghs_` form; the description mentions a
  newer `ghs_APPID_JWT` format rolling out from April 2026, not emulated.
* Contents: `application/vnd.github.html+json` is answered as plain JSON (no markup
  rendering); directory listings stop at 1,000 entries silently.
* Push: deleting the default branch is allowed (GitHub refuses it, unverified); push options
  are accepted and ignored; `commits` lists every new commit (up to 2048); merge commits list no
  added/removed/modified paths.
* Repository rename does not redirect the old name (GitHub answers 301).
* Labels: no `label` webhook event (created/edited/deleted) and no `issues` events (there are
  no plain issues; GitHub sends `pull_request` `labeled` for PRs); deleting a label removes it
  from PRs without `unlabeled` deliveries (assumed); labels cannot be set when creating a PR
  (`pulls/create` has no `labels`) and `issues/update` is 501; default labels are GitHub's
  set, not an organization's configured defaults; a name containing `/` cannot be addressed.
* Releases: assets (upload on the `/api/uploads` origin, list, get, delete, download) are not
  emulated; `.github/release.yml` is not read by generated notes; `discussion_url`,
  `body_html`/`body_text`, `mentions_count` and reactions are not rendered; drafts get the
  same `html_url` as published releases (GitHub uses an `untagged-...` name); `immutable`
  releases are not modelled.
* Commit to PRs: the association is computed from the PRs' recorded head/base SHAs and merge
  commits, not from an index of every commit ever pushed to a PR; rebase merges do not exist.
* Seed bundles: the baseline store is written without a reachability bitmap, so a full clone
  of a very large seeded repository counts objects instead of reading a bitmap; SHA-256
  repositories are not supported. Change detection reads files under 1 MiB in full on every
  config poll; a larger file (a bundle) is hashed once and re-read only when its size,
  modification time, inode or device changes (config sync replaces files by rename, which
  always gives a new inode).
* Source repositories (`source:`): no shallow or depth-limited history, no commits that no
  named ref reaches, no LFS content, no submodules; test pushes are never promoted to the
  baseline (a reset restores the locked state). The emulator does not fetch: the host does,
  and `mockyard serve` / the local test backend need a folder from `mockyard config export`.
* Rate limiting is emulated per identity and hour. GHES appliances can have it disabled; the
  description lists 404 for `rate-limit/get`, which is what `rate_limit.enabled: false` gives
  (message text assumed).
* Header values marked `assumed` in `docs/FIDELITY.md` (ETag format, request-id format, media
  type strings) follow github.com conventions and have not been checked against a real 3.16
  appliance.

## Evidence

The REST behaviour is checked against `github/rest-api-description` at commit
`e4d3628fe92ed2f26be5dd782f82701ae914c2bd`, file `descriptions/ghes-3.16/ghes-3.16.json` (sha256 `83834cc4…f6c38e301`, OpenAPI 3.0.3).
`scripts/ghes_openapi_subset.py` pins it, extracts `fixtures/ghes/3.16/openapi-subset.json`
(implemented operations, the delivered `x-webhooks` entries with their header parameters, and
every component they reference; committed) and the packaged operation index
`packages/emulators/src/mockyard_emulators/ghes/data/operations-3.16.json` (all 981 operations: used to name unimplemented
ones). Every behaviour is listed with its evidence in `docs/FIDELITY.md` (GHES table).
