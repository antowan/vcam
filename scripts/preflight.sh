#!/usr/bin/env bash
# Run CI's checks on this machine before pushing or opening a pull request.
#
#   scripts/preflight.sh                 no private information, lint, types and the test suite
#   scripts/preflight.sh --live          ... plus the live RTSP checks (ffmpeg)
#   scripts/preflight.sh --docker        ... plus the image build and smoke tests
#   scripts/preflight.sh --in-docker     run the test suite in the image's test stage
#                                        (Linux, its own ports) instead of on this machine
#   scripts/preflight.sh --all           everything above
#   scripts/preflight.sh --only live     one step: public | lint | types | tests | tests-docker | live | docker
#   scripts/preflight.sh --python 3.12   test with another Python (default: the project's)
#
# CI runs these checks too (ci.yml, on Ubuntu and macOS); running them here
# first finds a failure before a push does. The summary at the end is
# Markdown: paste it into the pull request.
set -uo pipefail

cd "$(dirname "$0")/.." || exit 2

steps=(public lint types tests)
python=""
in_docker=0
while (($#)); do
    case "$1" in
        --live) steps+=(live) ;;
        --docker) steps+=(docker) ;;
        --in-docker) in_docker=1 ;;
        --all) steps=(public lint types tests live docker) ;;
        --only) steps=("${2:?--only needs a step}"); shift ;;
        --python) python="${2:?--python needs a version}"; shift ;;
        -h | --help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

py_args=()
[[ -n "$python" ]] && py_args=(--python "$python")
run() { uv run --frozen --extra control --extra prototype ${py_args[@]+"${py_args[@]}"} "$@"; }

# Tests that start an engine bind RTSP 8554 and the MediaMTX API 9997. Another
# engine left running makes them fail with "listener_unavailable", which looks
# like a regression and is not one: stop here and say who holds the port.
ports_free() {
    local busy=0 port pid
    for port in 8554 9997; do
        pid="$(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1)"
        if [[ -n "$pid" ]]; then
            echo "error: port $port is in use by PID $pid: $(ps -o command= -p "$pid" | cut -c1-160)" >&2
            busy=1
        fi
    done
    ((busy == 0)) || echo "       stop that process (or that engine), or run the tests in a container: --in-docker" >&2
    return "$busy"
}

LIVE_TESTS='relayed_copy or known_streams or control_cli_adds_camera or control_requires_confirmation or inline_control_process or api_v2_writes or shared_sensor or in_one_engine or assets_probe or shared_timeline or scene_replay or sync_transcode or encoder_auto or device_camera or picture_effects'

step() {
    case "$1" in
        public) python3 scripts/check-public.py ;;
        lint) run ruff check . && run ruff format --check . ;;
        types) run mypy ;;
        tests) ports_free && run pytest -q ;;
        tests-docker)
            command -v docker >/dev/null || { echo "error: docker is not installed" >&2; return 1; }
            docker build --target test ${python:+--build-arg "PYTHON_VERSION=$python"} -t vcam:preflight-test . \
                && docker run --rm vcam:preflight-test uv run --frozen --extra prototype --extra control pytest -q
            ;;
        live)
            if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
                echo "error: the live checks need ffmpeg and ffprobe" >&2
                return 1
            fi
            ports_free && run vcam install-server \
                && VCAM_LIVE_TESTS=1 run pytest -q tests/test_live_integration.py tests/test_live_relay.py tests/test_live_streams.py tests/test_live_picture.py tests/test_control_contract.py -k "$LIVE_TESTS"
            ;;
        docker)
            command -v docker >/dev/null || { echo "error: docker is not installed" >&2; return 1; }
            docker build --pull --build-arg "APT_SNAPSHOT=$(date -u +%Y-%m-%d)" -t vcam:preflight . \
                && docker run --rm vcam:preflight --version \
                && docker run --rm --network none -i --entrypoint bash vcam:preflight -s < scripts/smoke-control-container.sh \
                && docker run --rm --network none -i --entrypoint bash vcam:preflight -s < scripts/smoke-render-container.sh \
                && docker run --rm --entrypoint python vcam:preflight -c \
                    "from vcam.synchronized import media_backend; print(media_backend().__version__)"
            ;;
        *) echo "unknown step: $1" >&2; return 2 ;;
    esac
}

if ((in_docker)); then
    for i in "${!steps[@]}"; do [[ "${steps[$i]}" == tests ]] && steps[i]=tests-docker; done
fi

declare -a results
failed=0
for s in "${steps[@]}"; do
    echo "==> $s"
    start=$SECONDS
    if step "$s"; then
        results+=("| $s | passed | $((SECONDS - start)) s |")
    else
        results+=("| $s | **failed** | $((SECONDS - start)) s |")
        failed=1
    fi
done

python_version="$(uv run --frozen ${py_args[@]+"${py_args[@]}"} python -c 'import platform; print(platform.python_version())' 2>/dev/null)"
echo
docker_note=""
((in_docker)) && docker_note=" (tests in Docker, Python $(sed -n 's/^ARG PYTHON_VERSION=//p' Dockerfile | head -1))"
[[ -n "$python" ]] && ((in_docker)) && docker_note=" (tests in Docker, Python $python)"
echo "### Local preflight: \`$(git rev-parse --short HEAD)\`$(git diff --quiet HEAD || echo ' + uncommitted changes'), $(uname -s) $(uname -m), Python ${python_version:-?}$docker_note"
echo
echo "| Step | Result | Time |"
echo "|---|---|---|"
printf '%s\n' "${results[@]}"
exit "$failed"
