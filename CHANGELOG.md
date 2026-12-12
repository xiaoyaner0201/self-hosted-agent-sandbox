# Changelog

## platform 0.5.1 (unreleased)

- `depcache`: a copy interrupted mid-way (any exception) is removed too, not only the ones already staged.
- `owner_helper finish`: the shared-area usage is measured in its own step; a failure measuring env/ or HOME no longer
  leaves it stale, and a failure measuring it is returned as `shared_error`.

## platform 0.5.0 / SDK 0.5.0 — a dependency layer shared across owners; pnpm store

- `owners/depcache.py`: one read-only dependency layer per sandbox host shared by every owner
  (`<data-root>/_depcache/m2`, files 0444, mounted read-only into sandboxes). A caller mounts it read-only and lists it as the last Maven
  tail (`-Dmaven.repo.local.tail=<own tail>,<shared tail>`). `promote_maven` (after a run, in the scheduler) admits a
  file the run downloaded only when its copy in the layer matches the SHA-1 the site mirror publishes anonymously:
  a run cannot plant a forged artifact for other owners, and an artifact only an authenticated per-owner route serves
  (no anonymous checksum) stays in its owner's tail. Never replaces, skips links / SNAPSHOT / resolver bookkeeping;
  `enforce_quota` evicts version directories oldest-admitted first; `state/stats.jsonl` gets one line per run
  (downloaded, promoted, refused by reason). The owner id `_depcache` is reserved.
- `depcache.enforce_versions(keep)`: the layer's eviction rule is by version, not by size: keep the newest `keep`
  versions of every artifact the layer admitted (Maven-like ordering: 1.10 > 1.9, 1.0-RC1 < 1.0, SR8 < SR12), remove
  older version directories, never through a link, never a directory the layer did not admit. `enforce_quota` stays
  as an optional hard cap (off by default).
- `owner_helper.py`: `prepare` with `depcache` answers `depcache_m2`; `finish` with `depcache` promotes, keeps
  `depcache_keep_versions` (default 3) and applies `depcache_quota_bytes` when set (default 0 = no cap). Unset =
  unchanged.
- Per-owner shared area quota: `prepare`/`finish` take `shared_quota_bytes` (default 0 = none, as before).
  `finish` records the shared area's size in `env-state/shared-usage.json` (with a shared data root: in the owner's
  shared `.owner-state/`, so a run on another host sees the same record; a full reset removes both); over quota the
  next `prepare` answers `shared_readonly` (+ reason, also written to `shared/.readonly`) and the caller mounts it
  read-only. Nothing in shared/ is pruned (none of it is rebuildable).
- `agent_env.usage_report(owner_root)` / `finish` → `usage`: per-layer bytes and quota the finishers recorded (env,
  home, shared) plus the owner's Maven/Gradle tails, for a per-owner usage dashboard.
- `agent_env.sandbox_env`: `pnpm_config_store_dir` and `npm_config_store_dir` = `<env>/cache/pnpm-store` (pnpm 11 reads
  only the first, pnpm 10 only the second; Agents often install their own pnpm 10). pnpm otherwise puts its store at the root of
  the mount that holds the project (the run's own directory), so nothing was ever reused across runs.
- `agent_env.sandbox_env`: `YARN_CACHE_FOLDER` = `<env>/cache/yarn`. yarn 1 otherwise caches in `~/.cache/yarn`, which in
  a persistent HOME counts against HOME's small quota and is pruned with it (re-downloaded every run).
- `agent-env`: pnpm commands that write the store (`install`, `add`, `fetch`, ...) hold the cross-sandbox lease
  `pnpm-store`. Measured on gVisor: two sandboxes on one hostPath both get an exclusive flock / fcntl lock on the same
  file, and two runs creating pnpm's SQLite store index at the same moment fail; with the lease they queue.

## platform 0.4.0 / SDK 0.5.0rc6 — shared data root, Pod placement

An owner's HOME and shared area can live on a filesystem every sandbox host mounts (a network filesystem such as
JuiceFS), so the owner can run on any host and still see them; everything rebuildable stays on the host's own disk.

- `owner_helper.py`: `OWNER_SHARED_DATA_ROOT` (unset = unchanged). `prepare` then answers `home` and `shared` under
  `<shared root>/owners/<kind>/<id>/` and `home_caches` ({path inside HOME: host dir}) for the `HOME_CACHE_DIRS`
  entries, kept on this host under `<owner>/home-cache/` and owned by the sandbox uid. `prepare` does not mount them:
  the caller mounts each over the same path inside HOME (a bind sub-mount: many tools write `~/.cache/<tool>` with no
  variable to redirect). An entry whose path inside HOME runs through a link or cannot be created is left out and gets
  no host-local mount; where that cache then goes depends on the path (a plain directory: the shared HOME; a link: its
  target; a file in the way: the tool cannot write it).
  `finish` measures the shared HOME; its usage record stays in the local `env-state/`.
- `owners/agent_env.py`: `ensure_home(owner_root, shared_root=None)`, `ensure_shared`, `home_cache_dirs`,
  `shared_owner_dir`; `home_mount_mode` / `post_home` take the local state root. Never through a planted link.
- `owners/agent_reset.py`: with `OWNER_SHARED_DATA_ROOT` set, `reset` / `--home-only` clear the shared HOME and
  shared area.
- SDK `SandboxSpec.node_selector` / `tolerations`: rendered verbatim into the Pod (validated label syntax, known
  toleration keys only). Which node is the caller's decision; the SDK has no placement policy.
- Several hosts, one owner: a reset on any host and a prepare on any other are serialized through
  `<shared root>/owners/<kind>/<id>/.owner-state/` (never mounted into a sandbox): the reset marker and gate lock are
  published there too, `prepare` registers its run there, and `reset` refuses while a run admitted on any host is in
  flight. A reset of the shared HOME bumps its generation, so a usage record another host made before it is ignored.
- With a shared root, the environment snapshot takes HOME and the shared area from the shared root (env/ stays local),
  `sys_helper fixown` repairs them there, and the end-of-run link sweep covers the shared owner directory too.
- The host-local HOME caches count towards the HOME quota and are pruned with it. Pruning removes by directory
  descriptors opened without following links, so a cache path swapped for a link by a running sandbox is never
  followed (also for the local HOME).
- `reset` uses the owner's canonical `owners/<kind>/<id>` on the shared root also for an Agent still in the legacy
  local layout; it succeeds without a snapshot when there is nothing to clear; it refuses to clear a `home/` that is
  itself a git store (`home/.git`; a repository nested deeper in HOME is cleared with it), and `prepare` with `home` refuses a store named `home`.
- The links `agent-env repo-config` plants in HOME (`/tmp/.sandbox-repo/settings.xml`, `/tmp/.sandbox-repo/npmrc`)
  are kept by the end-of-run link sweep (exact targets only).
- `gc` also retires this host's stale run registrations on the shared root (another host's are left to its own gc;
  hosts are told apart by `OWNER_HOST_ID`, default the machine's name).
- SDK: `node_selector` key prefixes are validated label by label (Kubernetes DNS subdomain rules).
- `.readonly` markers are written by descriptor (created under a fresh name, renamed over), never through a link a
  running sandbox planted. `reset` picks what to clear only after the gate, so a HOME created by a run admitted just
  before the marker is cleared too. `agent-env repo-config` on a read-only HOME leaves the links out instead of failing.
- Not for env volumes, dependency caches, git stores or run directories: on a network filesystem whose every metadata
  write is a database round trip they are orders of magnitude slower (measured: 10k small files 0.5 s -> ~28 min,
  `git clone` of 9.6k files 1.5 s -> ~28 min).

## platform 0.3.0 / SDK 0.5.0rc5 — persistent per-owner HOME

An owner can keep its sandbox HOME across runs, shared live by its concurrent runs, so tools that keep configuration
and login state under `$HOME` (`~/.config/*`, `~/.local/share/*`, `~/.gitconfig`) set up once per owner instead of
once per run. Opt-in per call; without it HOME stays a per-run emptyDir.

- `owners/agent_env.py`: `home/` next to `env/` and `shared/` (`ensure_home`, never through a planted link); own quota
  (`home_mount_mode`, usage recorded in `env-state/home-usage.json`, outside `home/`); `post_home` prunes only
  rebuildable caches (`HOME_CACHE_DIRS`: `.cache`, `.npm`, yarn/pnpm stores), login state stays; `snapshot_dirs` /
  `snapshot_excludes` put `home/` into the same environment snapshot as `env/` + `shared/`.
- `owner_helper.py`: `prepare` with `home=true` (+ `home_quota_bytes`) returns `home`, `home_readonly`; `finish`
  records its usage and snapshots it with the environment. `sys_helper fixown` covers `home/`.
- `owners/agent_reset.py`: `reset` clears `home/` too; `reset <owner> --home-only` snapshots and clears just the HOME
  (the fix for a broken dotfile or tool config a run left behind). Same busy and snapshot refusals.
- `agent-env repo-config`: the registry client files carry the run's key, so they now go to the sandbox's own
  `/tmp/.sandbox-repo/` (0600) and `~/.m2/settings.xml` / `~/.npmrc` become links to them (same link text in every
  sandbox, each resolving to its own file; dangling after the run, tools then use their defaults). A user's own file
  or link is still never replaced.
- SDK: `agent_sandbox_push_gitconfig` (default true, unchanged). A caller whose HOME is a shared persistent directory
  sets it false: otherwise every claim would `rm -f ~/.gitconfig` under the other runs.

## Unreleased (SDK)

- Fix (Python 3.10): a pull-back with deletions but no changed files failed with
  `StreamError('seeking backwards is not allowed')`. The changed-files archive is then only end-of-archive
  blocks, which 3.10's tarfile stream mode cannot open (fixed upstream in 3.11). It is now detected and
  skipped, so the deletions apply. Regression check in `tests/core_unit.py`. Found once CI ran the
  GNU-only sync suites on Python 3.10.
- CI: required check `check` on every PR and on `develop` (Python 3.10 and 3.12, no skipped gates),
  CodeRabbit settings, actions pinned by SHA, release assets include the pinned tarballs.

## platform 0.2.3 — GitLab: project paths without `.git`

GitLab answers a smart-HTTP request for `<project>/info/refs` (no `.git`) with a 301 to the absolute
`https://<host>/<project>.git/info/refs`. A sandbox that can reach only the gateway cannot follow it, so
`git clone https://<forge>/<group>/<project>` failed while the `.git` form worked. In the gitlab dialect the gateway now
sends `<project>.git/...` upstream itself (`git_policy.upstream_path`, applied in `relay` for the `git` route): clone,
fetch and push work with both forms. Policy checks still run on the path the sandbox sent; REST paths, paths with
escapes or traversal, and the default (v1) dialect are forwarded unchanged.

## platform 0.2.2 — GitLab dialect for the Git boundary

`SANDBOX_GIT_FORGE=gitlab` switches `git_policy` to a GitLab forge: smart-HTTP paths with nested groups
(`/<group>/<subgroup>/.../<project>[.git]/…`, 2–8 segments), REST under `/api/v4` with the project as a numeric id or the
URL-encoded full path (`%2F`, the only escape accepted). Allowed writes: open a merge request (fixed key set, no
`merge_when_pipeline_succeeds`), edit its title/description, add a note to a merge request or an issue. Merge, approve,
rebase, tags, releases, file writes, branch API, project settings, admin and user writes are refused. Push rules
(feature branches only, no tags/deletes/protected branches) are shared with the default dialect, which is unchanged.
New gate `platform/tests/test_git_policy.py`.

## platform 0.2.1 — host-side walkers never follow a sandbox-planted symlink; after-run link sweep

A sandbox can create any symlink in the owner directories it mounts read-write. Inside the sandbox a link to another
owner's host path leads nowhere, but it stays on the host after the run, where host-side (root or owner-uid) processes
walk those directories. Audited every one of them and changed the ones that could be led out of the owner:

- `sys_image.merge_gradle`: the metadata store was copied with `copytree(symlinks=False)`, i.e. a planted link was
  copied as its target's content into the owner's read-only Gradle tail; now links are left out. `merge_m2` refuses a
  per-run cache whose path has a linked component (`cc/m2`, `cc/gradle/caches/modules-2`).
- `sys_helper.op_fixown` and `agent_env.make_dirs_writable`: walk by directory file descriptors (`os.fwalk`) and change
  entries relative to them, so a directory swapped for a link during the walk is never followed.
- `owner_git.validate_unit_dir`: the index file is read with `O_NOFOLLOW`; sizes with `lstat`.
- New `owners/link_sweep.py`: after each run, remove the links in the owner directory that lead out of it (relative
  `..` escapes; absolute targets outside the owner and the caller's keep prefixes; `..` through a link), re-checked
  right before unlink so a concurrent run's own links are never removed; one audit line per sweep. Deny mode for
  directories that also hold user files.
- `owner_helper.finish` takes `link_sweep` / `link_keep` (caller's absolute prefixes) and sweeps before the env
  snapshot and the cold store; `cold_store.restore_snapshot(link_root=...)` sweeps a restored copy (restic restores a
  link as the same link text).
- Gate: `platform/tests/test_link_sweep.py` (every link shape toward a second owner; the other owner's fingerprint is
  unchanged after each walker; concurrent run of the same owner keeps its links).

## platform 0.2.0 — per-owner concurrency slots; git store preparation under the owner lock

- New `owners/owner_slots.py`: at most N runs of one owner hold a sandbox at the same time. A run takes a slot before
  it creates its sandbox and waits (it is not failed) while all N are taken; `SlotTimeout` after the caller's timeout.
  Slots are flock()ed files `<owner dir>/slots/slot-<i>.lock`: no service, freed by the kernel when the holder dies,
  never follow a symlink. `limit_for(id, spec)` reads an int or `{"<id>": n, "*": n}`; 0 = no limit.
- `owner_git.prepare` now holds the per-owner flock for the whole preparation. Before, two first runs of one owner
  started together both saw no `.git` and raced `git init` / the first commit; the loser exited 128 (8 parallel
  prepares on a fresh owner: 70 of 80 failed before, 0 after). New `ensure_repo_locked` for an operator that creates
  an owner's store before its first run.

## platform 0.1.1 — public MCP: keep-alive upstream connections

- `/pmcp/` reuses idle keep-alive connections to the upstream (`UpstreamPool`, per scheme/host/port, at most 8 idle
  per upstream, dropped after 20 s idle). Before, every request opened a new TCP + TLS connection; an MCP client's
  startup (initialize, notifications/initialized, GET, tools/list) paid four handshakes to a distant upstream in a
  row. Measured from a home gateway to a public documentation MCP: startup p50 3.7 s → 1.9–2.3 s.
- A connection is pooled only after its response was read to the end and the upstream did not ask to close it. A
  pooled connection the upstream already dropped is retried once on a fresh connection (the request never reached the
  upstream). `proxy_req` for `/pmcp/` gains `reused`.

## platform 0.1.0 — sandbox platform services (new package, own version)

`platform/` joins the repository: the host-side services and in-sandbox tools a self-hosted fleet of agent
sandboxes needs around the SDK, for any caller (agent run, CI job, Temporal activity). Egress gateway core (run
keys, credential stripping, audit, Git boundary, public MCP, read-only private registries, pacing), admission client,
holder lease, host root helper, owner data helper, and per-owner persistence (environment volume, system packages and
per-owner images, restic cold store, a generic per-owner git store whose layout the caller defines, operator reset
CLI). Deployment values come from `SANDBOX_*` / `SYS_*` / `OWNER_*`; see `platform/README.md`.

- Imported as one commit from the private repository where these modules grew (no history).
- `tools/pack.py` builds `shas-sdk-<version>.tar.gz` and `shas-platform-<version>.tar.gz` from one commit,
  byte-identical on a rebuild, for consumers that pin by sha256.
- Offline gates: `platform/tests/test_gateway.py`, `test_owner_git.py`, `test_layering.py` (no caller-specific
  names in code, no private addresses or personal domains anywhere in `platform/`), `tools/test_pack.py`.

## 0.5.0rc4 — prerelease (home use; not published)

Additive; existing Pod JSON (and the golden samples) render unchanged.

- `Mount(path, image=<ref>, sub_path=..., image_pull_policy=...)`: a Kubernetes image volume (`ImageVolume`,
  Kubernetes >= 1.33): mount an OCI image's files read-only into the sandbox without rebuilding the sandbox
  image. Always read-only; `sub_path` picks one directory of the image (relative, no `..`). Pin `image` by
  digest if every run must see exactly the same files. Checked on k3s 1.37 + containerd 2.3 with gVisor (runsc).

## 0.5.0rc3 — prerelease (home use; not published)

- Fix: the detached watchdog double-forks, so it is no longer a descendant of the owner. A supervisor
  that cancels by walking the owner's process tree and SIGKILLing every descendant (agent daemons do)
  used to kill the watchdog in the same sweep and leave the Pod behind. Its pid is reported through the
  launcher; `Sandbox._watchdog_proc` is now a small handle (`pid`, `poll()`, `wait()`). Pipe protocol
  unchanged (`done` disarms, EOF without it deletes).

## 0.5.0rc2 — prerelease (home use; not published)

Additive; every new field is off by default, so 0.5.0rc1 Pod JSON (and the golden samples) render unchanged.

- `SandboxSpec`: `allow_privilege_escalation`, `add_caps` (added back after drop ALL), `seccomp` / `apparmor`
  (profile types), `omit_fs_group`, `readiness_probe` (verbatim); `Mount(config_map=...)`. Enough to run a
  rootless BuildKit (setuid newuidmap) as a pod-driver sandbox.
- `agent_sandbox_shell` (`AGENT_SANDBOX_SHELL`): `bash` (default) or `sh` for the SDK's own sandbox scripts,
  for images without bash. Push-pull sync still needs the GNU tools listed in docs/artifact-pull.md.

## 0.5.0rc1 — prerelease (home use; not published)

New API only; `Sandbox(...)` and `{output, returncode}` are unchanged. See [docs/pod-driver.md](docs/pod-driver.md).

- `pod` driver (`driver="pod"` + `SandboxSpec`/`Mount`): one Pod per Sandbox, rendered per call (image,
  runtimeClass, run-as, read-only root, resources, hostPath/emptyDir mounts, env allowlist with
  secret-looking names refused unless listed, standard owner/run/app/elastic labels, activeDeadline).
  No warm pool. Golden gate: Pod JSON field-equal to an existing scheduler's manifests except labels.
  RBAC example `cluster/rbac-pod-driver.yaml` (with `pods/resize`); `cluster/rbac.yaml` is unchanged.
- `before_acquire(spec)` admission hook (raise `AdmissionTimeout` to refuse); `popen()` streaming,
  `signal()` (by pattern via a /proc scan, works without procps), `resize()` (in-place memory,
  `pods/resize`), `watchdog=True`: a detached process deletes the Pod when its owner dies (also SIGKILL
  of the owner's process group; measured 1.2 s on k3s).
- `lazy=True`: claim on the first command that needs the sandbox; confined host commands and
  `close()` never claim. `suspend()` / `resume()` hibernation for the kubernetes driver (`Queued` when
  not admitted within the budget; lock waits count against it).
- Sync fixes from downstream adapters, now in core: bounded pull-back (disk spool, byte/member/manifest
  budgets, deadline; heap stays ~4.5 MiB for 8–128 MiB transfers, the 0.4.x path held 10×), verified
  envelope kept, staged publish before any deletion, host type conflicts fail closed without ACK;
  ctime selection (`cp -a`/`tar xp`/`rsync -a` edits come back); change-only streaming push with
  repo-gitconfig fail-closed; kubectl's `command terminated with exit code N` trailer stripped;
  a task root `/workspaces/<ws>/<task>` stands for its `workdir`. Opt-in: output note on a failed
  pull-back (`agent_sandbox_pull_note`), keep a sandbox whose final pull-back failed
  (`agent_sandbox_pull_retain_ttl`). Suites ported verbatim in `tests/ported/` (123 checks).
- Fix: checkpoint index copy keeps its mtime (racy-git made `checkpoint_unit` flaky, 1/8 → 0/20).
- CI: `check.yml` (offline gates, every PR; act-compatible), `ci.yml` adds them, `k3s-canary.yml`
  (manual, trusted runner): first live-cluster canary, 7/7 on k3s v1.37 + agent-sandbox v1.0.9.
- Remote requirements: GNU findutils/tar/coreutils/sed (see docs/artifact-pull.md).

## Unreleased (0.4.x line, included above)

- Add opt-in git checkpoints (`agent_sandbox_checkpoint` / `AGENT_SANDBOX_CHECKPOINT`):
  after each command whose edits were received, the host work tree is recorded on
  `refs/sbx/<session>/<seq>` with plumbing only (HEAD, branches, index untouched, no hooks)
  and `execute()` returns `checkpoint`. `Sandbox.fork()`, `Sandbox.checkpoints()`,
  `sbx checkpoints [--prune]` and `sbx fork`. Files only; see [docs/checkpoint.md](docs/checkpoint.md).
  Off by default: results stay `{output, returncode}`. Pull-back never writes `.git/refs/sbx`.
- Add a `docker` driver (`AGENT_SANDBOX_DRIVER=docker`, `AGENT_SANDBOX_DOCKER_IMAGE`) so
  the same `Sandbox`/`sbx` path runs on a local Docker daemon for development and CI: non-root,
  labelled, resource-limited `docker run -d --rm`, `docker exec`, `docker rm -f`, verified
  release by `docker inspect` absence, idle backstop. Default runc is not a security boundary;
  production stays on Kubernetes + gVisor. See [Docker driver](docs/docker-driver.md).
- The kubectl lifecycle moved behind a thin driver seam unchanged (argv, manifests, error
  texts). `Allocation` gains `driver` (default `"kubernetes"`; old ledgers load unchanged).

## 0.4.0

- Stable release of 0.4.0rc1 with no library code changes: published to PyPI
  (`pip install self-hosted-agent-sandbox==0.4.0`). Contracts and verification
  limits are unchanged; see [release notes](docs/releases/0.4.0.md).

## 0.4.0rc1 — prerelease

- Add recoverable `Allocation` snapshots, `on_allocation` acquisition callbacks,
  `ReleaseError`, and opt-in `release_verified()` / `release_allocation()` APIs.
  Verified cleanup persists the current UID-aware inventory before each attempt
  and verifies resource absence; it does not prove remote process death or pull artifacts.
- Reap local streaming process groups on timeout, writer failure and exceptional
  exits while retaining the original exception and recoverable allocation.
- Verify artifact envelopes and checksums, apply locally, then ACK separately.
  Failed receipts remain pending and are retried before another host push.
  `Sandbox.pull()` supports explicit recovery; strict receipt handling is opt-in
  through `agent_sandbox_strict_pull` / `AGENT_SANDBOX_STRICT_PULL`.
- Compatibility: default `close()` / `release()` remain best-effort and execute
  results retain `{output, returncode}`. Strict close preserves the claim on
  receipt failure. Pending receipt failures block the next command in either mode.
  File/directory type conflicts fail closed without ACK: remove the conflicting
  host entry explicitly, then call `pull()` on the same instance. Host trees are
  not recursively deleted to convert types automatically.
- Local gates cover routing, fuzzing, core behavior, lifecycle (31), artifact ACK
  (11), integrity (10), and composed lifecycle/receipt/stream regressions (5).
  Docker transport and local POSIX process groups are real; lifecycle API fixtures
  are fake. The historical v0.3.0 Temporal canary is not acceptance of these new APIs.
- **Not verified:** new-API Kubernetes/gVisor/Temporal live canaries, remote physical
  process death, durable recovery across workers, or production rollout. Verified
  cleanup may require additional observer permissions; RBAC is not silently enlarged.
- Distribution is a GitHub/Gitea prerelease, not a PyPI publication or production
  upgrade. The original private candidate remains archived separately; public
  tag `v0.4.0rc1` and its assets are immutable. See [release notes](docs/releases/0.4.0rc1.md).

## 0.3.0

- **Published on PyPI**: `pip install self-hosted-agent-sandbox`. Releases are built and uploaded
  by `.github/workflows/publish.yml` on a version tag, through a PyPI trusted publisher (no stored token).
- **Import name is now `self_hosted_agent_sandbox`** (was `agent_sandbox`), matching the
  distribution name; another PyPI project already installs a top-level `agent_sandbox`.
  Upgrading: `from self_hosted_agent_sandbox import Sandbox`. Behaviour, the `sbx` command,
  the `AGENT_SANDBOX_*` variables and `agent_sandbox_*` config keys are unchanged.

## 0.2.0

- **Variables are an allowlist now.** Host variables reach the sandbox only when
  `AGENT_SANDBOX_FORWARD_ENV` (adapters: `agent_sandbox_forward_env`) names them, by name or glob;
  the default is empty. `AGENT_SANDBOX_ENV_SKIP` still withholds names the allowlist matches.
  Upgrading: list the variables your builds need, e.g. `MY_BUILD_FLAG,NPM_CONFIG_REGISTRY`; never tokens or keys.
- A variable forwarded earlier in the session and then dropped (from the host or the allowlist)
  is unset in the sandbox.
- Git config is an exact key allowlist: identity and everyday settings from `~/.gitconfig`; for
  each repository's `.git/config` and `config.worktree` in the code dirs also format, branches, remote URLs and fetch
  refspecs. No aliases, `core.sshCommand`, `core.askpass`, hooks paths, helpers, includes,
  `http.*`, `url.*`, nor values with `user:pass@`. A reused sandbox's copy is always replaced.
- Tests: `core_unit.py` and `route_table.py` cover the allowlists with a host API key, credential
  settings in key names and in values (aliases, `sshCommand`), a repository config with a token in
  its remote URL, and unset of a dropped variable.

## 0.1.0 — first release

- Core library `agent_sandbox.Sandbox`, extracted unchanged from the Hermes plugin
  (hermes-sandbox-cluster 0.22.7-1): session-scoped claims with a renewed cluster-side expiry,
  wholesale variable forwarding with a glob skip list, declared file sync, two-way code sync with a
  `.git` allowlist, host-command routing confined to the code dirs.
- `sbx` CLI: `exec` (with `--keep`), `shell`, `release`.
- Cluster scripts moved here from the plugin repo; resource names are neutral (`agent-sandbox`
  service account, `agent-4g` example pool).
- `Sandbox.release(session)` deletes kept claims without claiming one; `stream=` accepts any binary
  file-like object.
- Known limit: the agent host must be Linux or macOS (process groups are used to stop timed-out
  commands).
- Tests: offline routing table, bash-backed fuzzer and core unit checks; `tests/e2e.sh` for the CLI
  on a real cluster.
