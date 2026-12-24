#!/bin/sh
# 仅手动执行。依赖安装和 GitHub 源文件下载需要网络，不读取项目配置或调用模型。
set -eu
cd "$(dirname "$0")/../.."
here="$PWD/tests/memory_baseline"
work=$(mktemp -d "${TMPDIR:-/tmp}/campus-memory.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
python=$(uv python find 3.13)
uv export --locked --extra desktop --no-emit-project --no-annotate --no-hashes > "$work/project.txt"

# 按文件校验上游源码，拒绝运行错误页面或变更过的内容。
fetch() {
    curl -fsSL --retry 2 --max-time 45 "https://raw.githubusercontent.com/$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | shasum -a 256 -c -
}

check() (
    set -eu
    echo "== $1 =="
    case "$1" in
        deerflow|letta|mem0|reme|openviking) ;;
        *) echo "未知组件 $1" >&2; exit 2 ;;
    esac
    mkdir "$work/$1"
    cd "$work/$1"
    case "$1" in
        deerflow)
            base=bytedance/deer-flow/86e0427604daef8e6b55294729a285aa522bf201/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core
            mkdir -p src/deermem
            fetch "$base/paths.py" src/deermem/paths.py 56424e0c0f8b5f8f7271cfb26da272852842cafa95287fbe40b9d626a7a3919f
            fetch "$base/relevance.py" src/deermem/relevance.py 1ee62b48d12c1e369e618e65186ae1d156853b77ead6da3d46ce30cc9f4ab8a4
            fetch "$base/retrieval.py" src/deermem/retrieval.py 36d9b4da5aa9913decaa46033014fc3a2b225167c85616816dc940610b2f3fc3
            ;;
        letta)
            fetch letta-ai/letta-code/60363f7d9977e62ea963f8188efa354aafd00b40/src/agent/memory-format.ts memory-format.ts d06c0d5eb4a206ac35a2f673910782ef3c846155405aa443d315dbaf3ef77a47
            exec env -i PATH="$PATH" HOME="$PWD" node --experimental-strip-types "$here/letta.mjs"
            ;;
        mem0) package='mem0ai==2.2.1' ;;
        reme) package='reme-ai[as]==0.4.2.3' ;;
        openviking) package='openviking-sdk==0.1.25' ;;
    esac
    if [ "$1" != deerflow ]; then
        uv venv --quiet --python "$python" env
        python="$PWD/env/bin/python"
        uv pip install --quiet --python "$python" -r "$work/project.txt" "$package"
        uv pip check --python "$python"
    fi
    exec env -i PATH="$PATH" HOME="$PWD" TMPDIR="$PWD" MEM0_TELEMETRY=False \
        "$python" -I "$here/probe.py" "$1"
)

if [ "$#" -eq 0 ]; then
    set -- deerflow letta mem0 reme openviking
fi
for name in "$@"; do
    check "$name"
    echo "PASS $name"
done
