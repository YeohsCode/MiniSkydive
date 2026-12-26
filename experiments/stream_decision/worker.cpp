// One private, append-only multimodal context. Only the owning Python process
// has a pipe to this worker. No files containing video or attention state.
#include <llama.h>
#include <mtmd.h>
#include <mtmd-helper.h>
#include <chrono>
#include <iostream>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

using Clock = std::chrono::steady_clock;
using std::runtime_error;

template <auto Free, class T>
auto own(T *p) {
    if (!p) throw runtime_error("native init failed");
    return std::unique_ptr<T, decltype(Free)>(p, Free);
}

static double seconds(Clock::time_point start) {
    return std::chrono::duration<double>(Clock::now() - start).count();
}

static std::string read_exact(size_t size) {
    if (size < 1 || size > 4096 * 2160 * 3) throw runtime_error("invalid packet size");
    std::string data(size, 0);
    if (!std::cin.read(data.data(), size)) throw runtime_error("short packet");
    return data;
}

static int loop(const char *path, const char *projector, int capacity) {
    auto mp = llama_model_default_params();
    mp.n_gpu_layers = 999;
    auto model = own<llama_model_free>(llama_model_load_from_file(path, mp));
    auto cp = llama_context_default_params();
    cp.n_ctx = capacity;
    cp.n_batch = 1024;
    cp.n_ubatch = 512;
    cp.n_threads = cp.n_threads_batch = 6;
    auto ctx = own<llama_free>(llama_init_from_model(model.get(), cp));
    auto vp = mtmd_context_params_default();
    vp.n_threads = 6;
    vp.use_gpu = true;
    vp.warmup = false;
    auto vision = own<mtmd_free>(mtmd_init_from_file(projector, model.get(), vp));
    if (!mtmd_support_vision(vision.get())) throw runtime_error("missing projector");
    const auto *vocab = llama_model_get_vocab(model.get());
    auto sampler = own<llama_sampler_free>(llama_sampler_init_greedy());
    auto batch = own<llama_batch_ext_free>(llama_batch_ext_init(ctx.get()));
    int used = 0;
    llama_pos pos = 0;
    bool have_logits = false;
    std::cout << "READY " << llama_n_ctx(ctx.get()) << ' ' << llama_model_is_hybrid(model.get()) << std::endl;
    std::string header;
    while (std::getline(std::cin, header)) {
        auto start = Clock::now();
        std::istringstream in(header);
        std::string op, answer;
        int count = 0, visual = 0;
        double first = 0;
        in >> op;
        if (op == "quit") break;
        if (op == "reset") {
            llama_memory_clear(llama_get_memory(ctx.get()), true);
            llama_sampler_reset(sampler.get());
            used = pos = 0;
            have_logits = false;
        } else if (op == "append" || op == "frame") {
            size_t size;
            if (!(in >> size) || size > 262144) throw runtime_error("invalid text length");
            auto text = read_exact(size);
            if (text.find('\0') != std::string::npos) throw runtime_error("null in text");
            std::unique_ptr<mtmd_bitmap, decltype(&mtmd_bitmap_free)> bitmap(nullptr, mtmd_bitmap_free);
            if (op == "frame") {
                int w, h;
                if (!(in >> w >> h) || w < 32 || h < 32 || w > 4096 || h > 2160)
                    throw runtime_error("invalid video geometry");
                auto rgb = read_exact(size_t(w) * h * 3);
                bitmap.reset(mtmd_bitmap_init(w, h, reinterpret_cast<const unsigned char *>(rgb.data())));
                if (!bitmap) throw runtime_error("bad bitmap");
                text += mtmd_get_marker(vision.get());
                text += "\n";
            }
            auto chunks = own<mtmd_input_chunks_free>(mtmd_input_chunks_init());
            mtmd_input_text input{text.data(), text.size(), false, true};
            const mtmd_bitmap *raw = bitmap.get();
            if (mtmd_tokenize(vision.get(), chunks.get(), &input, raw ? &raw : nullptr, raw ? 1 : 0))
                throw runtime_error("mtmd tokenization failed");
            const auto n = mtmd_helper_get_n_tokens(chunks.get());
            const auto positions = mtmd_helper_get_n_pos(chunks.get());
            if (!n || used + n > size_t(capacity)) throw runtime_error("context exhausted");
            for (size_t i = 0; i < mtmd_input_chunks_size(chunks.get()); i++) {
                const auto *c = mtmd_input_chunks_get(chunks.get(), i);
                if (mtmd_input_chunk_get_type(c) == MTMD_INPUT_CHUNK_TYPE_IMAGE)
                    visual += mtmd_input_chunk_get_n_tokens(c);
            }
            if ((op == "frame") != (visual > 0)) throw runtime_error("unmatched video payload");
            // M-RoPE coordinates are not the number of allocated KV cells.
            llama_pos next = pos;
            have_logits = !raw;
            if (mtmd_helper_eval_chunks(vision.get(), ctx.get(), chunks.get(), pos, 0, cp.n_batch,
                                        have_logits, &next) || next != pos + positions)
                throw runtime_error("media prefill failed");
            pos = next;
            used += n;
            count = n;
        } else if (op == "generate" || op == "constrain") {
            int limit;
            if (!have_logits || !(in >> limit) || limit < 1 || limit > 1024 || used + limit > capacity)
                throw runtime_error("invalid generation");
            // Bind the grammar to one answer. Never carry sampler progress or
            // a previous app's tool scope into the next answer.
            auto chain = own<llama_sampler_free>(llama_sampler_chain_init(llama_sampler_chain_default_params()));
            llama_sampler *active = sampler.get();
            if (op == "constrain") {
                size_t n;
                if (!(in >> n) || n == 0 || n > 16384) throw runtime_error("invalid grammar size");
                const std::string rules = read_exact(n);
                auto grammar = own<llama_sampler_free>(
                    llama_sampler_init_grammar(vocab, rules.c_str(), "root"));
                auto greedy = own<llama_sampler_free>(llama_sampler_init_greedy());
                llama_sampler_chain_add(chain.get(), grammar.release());
                llama_sampler_chain_add(chain.get(), greedy.release());
                active = chain.get();
            }
            have_logits = false;
            std::vector<char> piece(8192);
            for (; count < limit; ++count) {
                llama_token token = llama_sampler_sample(active, ctx.get(), -1);
                if (!count) first = seconds(start);
                if (llama_vocab_is_eog(vocab, token)) break;
                const int n = llama_token_to_piece(vocab, token, piece.data(), piece.size(), 0, true);
                if (n < 0) throw runtime_error("bad token");
                answer.append(piece.data(), n);
                llama_batch_ext_clear(batch.get());
                const int i = llama_batch_ext_add_token(batch.get(), 0, token);
                if (i < 0) throw runtime_error("token batch failed");
                llama_batch_ext_set_pos(batch.get(), i, &pos);
                llama_batch_ext_set_output_logits(batch.get(), i, true);
                if (llama_process(ctx.get(), LLAMA_PROCESS_TYPE_DECODE, batch.get()))
                    throw runtime_error("generation failed");
                ++pos;
                ++used;
            }
        } else {
            throw runtime_error("unknown operation");
        }
        llama_synchronize(ctx.get());
        std::cout << "OK " << used << ' ' << pos << ' ' << count << ' ' << visual << ' '
                  << seconds(start) << ' ' << first << ' ' << answer.size() << '\n'
                  << answer << std::flush;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    llama_backend_init();
    try {
        const int n = std::stoi(argv[3]);
        if (n < 2048 || n > 65536) throw runtime_error("invalid context size");
        loop(argv[1], argv[2], n);
    } catch (const std::exception &ex) {
        std::cerr << ex.what() << '\n';
        return 1;
    }
    llama_backend_free();
    return 0;
}
