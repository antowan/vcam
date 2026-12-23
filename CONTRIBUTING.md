# Contributing

Thanks for your interest in improving `virtual-rtsp-camera`.

This project is maintained in limited spare time. Contributions are welcome, but we keep scope intentionally narrow to preserve maintainability.

## Before opening a pull request

1. For non-trivial changes, open an issue first and wait for maintainer feedback.
2. Keep changes focused and small.
3. Follow existing project structure and style.

## What is likely to be accepted

- Bug fixes with clear reproduction steps.
- Documentation improvements tied to current behavior.
- Tests that improve confidence without broad refactors.
- Small, scoped enhancements aligned with the project's scope.

## What is likely to be declined

- Large feature drops without prior discussion.
- Breaking API/CLI changes without strong justification.
- Broad refactors not tied to a user-facing issue.
- Changes that significantly increase maintenance cost.

## Development

```bash
uv sync --extra control --extra prototype
uv run --extra control --extra prototype pytest
```

If your change affects behavior, update docs and tests in the same pull request.

### Check locally before you push

Run the checks CI runs, on your machine, before you push or open a pull
request:

```bash
scripts/preflight.sh            # ruff, mypy and the test suite
scripts/preflight.sh --live     # ... plus the live RTSP checks (needs ffmpeg)
scripts/preflight.sh --docker   # ... plus the Docker image and its smoke tests
```

It stops early if another engine holds port 8554 or 9997, which would make
the engine tests fail for reasons unrelated to your change; stop that engine,
or add `--in-docker` to run the test suite in the image's `test` stage, on
Linux with its own ports. It ends with a Markdown summary: paste it into the
pull request.

### What CI runs, and when

| When | What runs |
|---|---|
| Pull request, ready for review (not a draft, not only docs) | lint, mypy, tests on Ubuntu (Python 3.12, 3.14, 3.15) and macOS (3.12), live RTSP checks, Docker build, smoke tests and vulnerability scan |
| Merge to `main` | the same, then the multi-arch `konekuto/vcam:main` image push |
| Tag `vX.Y.Z` (`release.yml`) | tests on Ubuntu and macOS, wheel, Docker smoke tests and scan, multi-arch image push, GitHub Release |

CI can also be started by hand (Actions ▸ CI ▸ Run workflow). Mark a pull
request as a draft while it is not ready: drafts run no CI.

### Python versions

vcam supports Python 3.12 and later. CI tests the versions vcam ships with,
plus the newest one:

| Python | Why | Tested on |
|---|---|---|
| 3.12 | the oldest supported, and the standalone macOS engine's | Ubuntu, macOS |
| 3.14 | the Docker image's | Ubuntu, with the live RTSP checks |
| 3.15 | the newest release | Ubuntu |

A version in between (3.13) is expected to work and is not tested. When a new
Python comes out, it replaces the newest one here. The minimum moves up only
when the standalone macOS engine changes Python.

## Pull request checklist

- Link to the issue (or explain why none is needed).
- Paste the `scripts/preflight.sh` summary.
- Include tests for behavior changes.
- Update documentation when user-facing behavior changes.
- Keep the PR narrowly scoped.

## Review and maintenance policy

- Reviews are best-effort and may take time.
- Maintainer may close or defer items outside the project's scope.
- Inactive PRs/issues may be marked stale and eventually closed.
