#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
whisper=$(brew --prefix whisper-cpp)
ggml=$(brew --prefix ggml)
clang++ -O3 -std=c++17 whisper_worker.cpp -I"$whisper/include" -I"$ggml/include" \
    -L"$whisper/lib" -Wl,-rpath,"$whisper/lib" -lwhisper \
    -L"$ggml/lib" -lggml -lggml-base -o "${1:?Укажи путь к исполняемому файлу}"
