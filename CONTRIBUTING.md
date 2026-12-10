# Contributing

## Branches

- `main`: released code. Every commit on `main` is a version that was or will be tagged.
- `develop`: the next release. Feature and fix pull requests target `develop`.
- `feat/<topic>`, `fix/<topic>`, `docs/<topic>`, `ci/<topic>`: short-lived, deleted after merge.
- `release/<version>`: optional stabilisation branch when `develop` must keep moving during a release.

Both `main` and `develop` are protected: changes land through pull requests only, the required check
`check` must pass on the latest commit, no force pushes, no deletion.

## Pull request flow

1. Branch from `develop`, open a pull request back to `develop`.
2. GitHub Actions runs:
   - `check` (required): the offline gates in `.github/ci/run_gates.py` on Python 3.10 and 3.12, plus a
     reproducibility check of the two tarballs from `tools/pack.py`. No Docker daemon or cluster needed.
   - `CI / source-and-wheel` (advisory): Docker transport gates and an installed-wheel check.
3. CodeRabbit reviews the pull request (settings in `.coderabbit.yaml`). Answer or resolve each finding;
   its check run is informational, the merge gate is `check`.
4. Merge with a merge commit. The branch is deleted automatically.

A new offline test file must be added to `.github/ci/run_gates.py`, otherwise CI never runs it.

## Release

1. Pull request `develop` -> `main` titled `release: vX.Y.Z`, with the version in `pyproject.toml`
   (and `platform/VERSION` when the platform changed), `CHANGELOG.md` and `docs/releases/X.Y.Z.md`.
2. After it merges, tag the merge commit on `main`: `git tag vX.Y.Z && git push origin vX.Y.Z`.
3. `publish.yml` checks that the tag equals the package version and sits on `main`, runs the gates,
   builds the wheel, sdist and the two pinned tarballs, and creates the GitHub release with all of them.
   Tags with a suffix (`v0.5.0rc5`) become GitHub prereleases only.
4. Stable `vX.Y.Z` tags then wait for approval of the `pypi` environment and publish to PyPI through
   trusted publishing (OIDC, no stored token).

## Live cluster canary

`k3s-canary.yml` is manual only and runs on a trusted self-hosted runner labelled `k3s-canary` with an
admin kubeconfig for a disposable namespace (`shas-canary*`). It is never triggered by pull requests.
