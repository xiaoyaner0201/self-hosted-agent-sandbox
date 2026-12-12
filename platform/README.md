# platform/ — sandbox platform services

The SDK (`src/self_hosted_agent_sandbox`) claims, runs and releases one sandbox. `platform/` is the set of host-side
services and in-sandbox tools that a self-hosted fleet of agent sandboxes needs around it, for **any** caller: an
agent run, a CI job, a Temporal activity. Nothing here knows which agent product, orchestrator or memory service is
the caller; whatever a caller needs, it passes in.

Separate version (`platform/VERSION`), shipped as its own tarball (`tools/pack.py`). Standard library only, Python 3.10+.
The modules are plain files next to each other (import them with `platform/` and `platform/owners/` on `sys.path`).

## Modules

| module | what |
|---|---|
| `gateway.py` | Egress gateway core. Sandboxes have no internet; this gateway is the only way out and the only place upstream credentials exist. One ephemeral **run key** per run (REGISTER / REVOKE / ALIAS / CREDS on a 0600 admin Unix socket), inbound credentials stripped, `/<kind>/` routes forwarded with the run's own upstream credential, `proxy_req` / `proxy_deny` audit lines (never headers, bodies or query strings), keep-alive framing, streamed bodies, Git boundary, credential-free public MCP routes (`/pmcp/`), read-only private registries (`/repo/`), web-search route (`/ws/`), start-rate pacing. A caller subclasses `Gateway` and implements `verify_identity` and `dispatch` (optionally `new_run`, `on_revoked`, `admin_extra`, `secret`, `name`, `git_refusal_text`). |
| `git_policy.py` | What a sandbox may do on the Git forge: fetch and feature-branch pushes; no merge, tags, releases, API file writes or pushes to protected branches (`SANDBOX_GIT_PROTECTED` adds patterns, `SANDBOX_GIT_POLICY=off` disables). Refusals come back as `! [remote rejected]` with a reason. With `SANDBOX_GIT_FORGE=gitlab`, project paths without `.git` are sent upstream with it (GitLab would redirect to an absolute URL). |
| `public_mcp.py` | Allowlist of credential-free MCP upstreams (`PUBLIC_MCP_UPSTREAMS`), per-run declared names, per-server denied tools. |
| `repo_proxy.py` | Read-only private package registries (Maven / npm) behind the gateway (`SANDBOX_REPO_UPSTREAMS`); the account stays on the gateway, writes are refused, absolute URLs are rewritten. |
| `admission.py` | Client of a host admission service (`GET /admit?pod=&mem=&ns=`): poll until admitted, fail open after `SANDBOX_ADMIT_FAILOPEN_S`. `admission_hook` is the SDK's `before_acquire`. |
| `lease.py` | Holder lease on a sandbox Pod: created with the annotation `<SANDBOX_LABEL_PREFIX>lease`, renewed every 30 s by the process that holds the Pod; a host reaper deletes Pods whose lease stopped changing. |
| `sys_helper.py` | Host root helper (its own container, unix socket only): capability-less root package installs inside one run's own gVisor sandbox (owner label checked against containerd), per-owner image builds, ownership fix, channel → digest of read-only image volumes. Configured with `SYS_*`. |
| `owner_helper.py` | Owner data helper on the sandbox host, for a caller that runs on another host (they never share a disk): `prepare` / `store-commit` / `sys-install` / `sys-list` / `finish` / `gc` / `admit` / `admin`, one JSON line in, one out, every argument validated. Configured with `OWNER_*`. |

## Per-owner persistence: `owners/`

Everything an owner (`owner=<kind>:<id>`, e.g. `agent:dev1`, `temporal:nightly-build`) keeps across sandboxes, under
`<data>/owners/<kind>/<id>/`.

| module | what |
|---|---|
| `owner.py` | owner keys, directory layout, Pod label `<SANDBOX_LABEL_PREFIX>owner=<kind>.<id>` |
| `agent_env.py` | persistent environment volume + shared area + optional persistent HOME (`home/`, own quota, caches pruned first, same snapshot); 0.4.0: HOME and shared area optionally on a shared data root every sandbox host mounts (`OWNER_SHARED_DATA_ROOT`), HOME caches on local disk as sub-mounts: guard against shadowing image commands, quota and read-only mode, post-run audit and prune, snapshot schedule, Maven/Gradle settings pointing at the dependency cache, `./gradlew` hook (`wrapper_hook/`) |
| `sys_image.py` | per-owner system packages: package list (audit trail), layer on the current image or rebuild from the base, pointer + rollback; merge of per-run Maven/Gradle caches into the owner's read-only tails |
| `depcache.py` | 0.5.0: one dependency layer per sandbox host shared by every owner, read-only in sandboxes (`<data>/_depcache/m2`, the LAST Maven tail after the owner's own). After a run, `promote_maven` copies the released artifacts the run downloaded into it, each only if its copy matches the checksum the site mirror publishes anonymously (`<url>.sha1`), which also keeps per-owner/private artifacts out; quota by admission age; one stats line per run |
| `cold_store.py` | restic per owner to any S3-compatible store |
| `owner_git.py` | per-owner git store: one repository of named units per owner and store, single-unit commits (`prepare` and `ensure_repo_locked` hold the per-owner flock, so first runs started together do not race `git init`), sweep of changes that bypassed the commit path, freeze, cross-sandbox O_EXCL lock. What a unit is (name rule, index file, frontmatter keys, growth cap, sub-directories, commit tag, author domain) is the caller's `Layout`, passed in or registered in `SANDBOX_STORE_LAYOUTS` |
| `link_sweep.py` | after each run: remove the symlinks in the owner dir that lead out of it (relative `..` escapes, absolute targets outside the owner and outside the caller's keep prefixes, `..` through a link); fd-relative walk, never follows, re-checks before unlink, one audit line per sweep. Deny mode for directories that also hold user files (a reused work tree): only links into the caller's denied roots go. Also run after a cold-store restore (`restore_snapshot(link_root=...)`) |
| `owner_slots.py` | per-owner concurrency: at most N runs of one owner hold a sandbox at once; more runs wait before anything is created (flock'ed slot files under the owner dir, freed by the kernel when a holder dies). Limit spec: an int or `{"<id>": n, "*": n}` |
| `agent_reset.py` | operator CLI: reset env/shared/home (keeps git stores; `--home-only` clears just the HOME), `store-rollback` / `store-freeze` / `store-unfreeze`, `sys-image show/rollback/rebuild`, `sys-pkg remove` |
| `owner_migrate.py` | one-off move of legacy `<data>/<id>` directories into the owner layout |
| `agent_env_tool/`, `sys_tool/` | the in-sandbox halves (`agent-env` with package-manager shims, `agent-sys-apply`, a dpkg wrapper), copied into sandbox images |

## Configuration

| variable | default | what |
|---|---|---|
| `SANDBOX_LABEL_PREFIX` | `agent-sandbox/` (same as the SDK) | prefix of the owner label and lease annotation |
| `SANDBOX_PKG_CACHE` | unset | base URL of the dependency cache the sandboxes may reach (`/maven2/`, `/gradle-plugins/`, `/pypi/index/`, `/go`, `/gradle-dist/`, `/github/`); unset = no cache settings are written |
| `SANDBOX_IMAGE_LABEL_NS` | `org.agent-sandbox` | OCI label namespace of per-owner images |
| `SANDBOX_STORE_LAYOUTS` | unset | JSON (or a path to it) of the git-store layouts the operator CLI and the owner helper know; `_aliases` maps older operator command names |
| `SANDBOX_GIT_POLICY`, `SANDBOX_GIT_PROTECTED` | on, built-in list | Git boundary |
| `SANDBOX_GIT_FORGE` | `v1` (owner/repo, `/api/v1`) | `gitlab`: nested groups, `/api/v4` merge requests and notes |
| `SANDBOX_ADMIT_FAILOPEN_S` | 20 | admission fail-open delay |
| `SANDBOX_POD_LEASE`, `SANDBOX_POD_LEASE_EVERY` | on, 30 | holder lease |
| `SANDBOX_SYS_*` | | per-owner image limits and the host root helper socket |
| `SYS_*` | | host root helper (sockets, runsc/containerd paths, allowed namespaces, uid) |
| `OWNER_*` | | owner data helper (data root, root helper socket, admission URL, base image) |
| `PUBLIC_MCP_UPSTREAMS`, `SANDBOX_REPO_UPSTREAMS` | unset | gateway routes |
| `SANDBOX_DEPCACHE_MAVEN_MIRROR` | `SANDBOX_PKG_MAVEN_MIRROR_URL` | where `depcache` fetches checksums (anonymous); empty = nothing is promoted |
| `SANDBOX_DEPCACHE_MAX_FILE`, `_FETCH_TIMEOUT`, `_MAX_CHECKS` | 512 MiB, 10 s, 4000 | per-file cap, checksum fetch timeout, checksum fetches per run |

A deployment may put `owner_helper_compat.py` next to `owner_helper.py` to translate the request names of an older
caller (`request(req) -> (req, tag)`, `response(res, tag) -> res`).

## Tests

`platform/tests/` (offline, in `.github/ci/run_gates.py`): `test_gateway.py` (a minimal non-default adapter on the
core: identity, credential stripping, revoke, alias, audit fields, keep-alive after refusal, streaming, Git boundary;
admission namespace + fail-open), `test_owner_git.py` (layouts as data, refusals, freeze, sweep, lock, registry),
`test_link_sweep.py` (after-run link sweep and the no-follow rule of every host-side walker, against a second owner's
fingerprint), `test_layering.py` (imports only stdlib / platform / SDK; no caller-specific names in code; no private addresses or
personal domains anywhere in `platform/`).
