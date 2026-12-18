// One model per client. stdin: uint32 byte count + mono PCM16 at 16 kHz.
// stdout: uint32 byte count + UTF-8. Both processes run on the same Mac.
#include <ggml-backend.h>
#include <whisper.h>
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>

static bool reply(const std::string &text) {
    const uint32_t size = text.size();
    return fwrite(&size, sizeof(size), 1, stdout) == 1 &&
           fwrite(text.data(), 1, size, stdout) == size && fflush(stdout) == 0;
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    ggml_backend_load_all();
    auto gpu = ggml_backend_dev_by_type(GGML_BACKEND_DEVICE_TYPE_GPU);
    if (!gpu) return 2;
    const std::string backend = ggml_backend_dev_name(gpu);
    if (backend.find("Metal") != 0 && backend.find("MTL") != 0) return 2;

    auto options = whisper_context_default_params();
    options.use_gpu = true;
    options.flash_attn = true;
    auto ctx = whisper_init_from_file_with_params(argv[1], options);
    if (!ctx) return 3;
    auto params = whisper_full_default_params(WHISPER_SAMPLING_GREEDY);
    params.language = "ru";
    params.no_context = true;
    params.print_progress = params.print_realtime = params.print_timestamps = false;
    params.greedy.best_of = 1;
    params.temperature_inc = 0;
    params.suppress_nst = true;
    if (!reply(backend)) return 4;

    uint32_t size;
    while (fread(&size, sizeof(size), 1, stdin) == 1) {
        if (!size || size % 2 || size > 16000u * 2 * 3600) return 5;
        std::vector<int16_t> pcm(size / 2);
        if (fread(pcm.data(), 1, size, stdin) != size) return 5;
        // Pad short utterances to avoid whisper.cpp skipping the last frames.
        std::vector<float> samples(std::max<size_t>(pcm.size(), WHISPER_SAMPLE_RATE));
        std::transform(pcm.begin(), pcm.end(), samples.begin(),
                       [](int16_t v) { return v / 32768.0f; });
        if (whisper_full(ctx, params, samples.data(), samples.size()) != 0) return 6;
        std::string text;
        for (int i = 0; i < whisper_full_n_segments(ctx); ++i)
            text += whisper_full_get_segment_text(ctx, i);
        if (!reply(text)) break;
    }
    whisper_free(ctx);
}
