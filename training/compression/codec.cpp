// Read one baseline JPEG from stdin and emit one full-frame camera-node JPEG.
#include <array>
#include <cstdio>
#include <cstdlib>
#include <vector>

#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#include "imgpipe.h"
// JPEGDEC.h sets HAS_NEON unconditionally on ARM64. Select the reference scalar
// implementation on every desktop architecture, leaving the library files intact.
#undef HAS_NEON
#include "JPEGDEC.cpp"

namespace {
constexpr size_t max_input_bytes = 16 * 1024 * 1024;
constexpr size_t max_output_bytes = 32768;  // CameraNode.ino IMG_MAX

int read_number(const char *text, int minimum, int maximum) {
    char *end = nullptr;
    long n = std::strtol(text, &end, 10);
    return end != text && *end == '\0' && n >= minimum && n <= maximum ? int(n) : -1;
}

int be16(const uint8_t *p) { return (int(p[0]) << 8) | p[1]; }

struct Header {
    int components = 0;
    std::array<uint8_t, 3> ids{}, quant{};
    std::array<bool, 4> quant_present{};
    std::array<bool, 32> huff_present{};

    bool frame(const uint8_t *p, size_t n) {
        if (components || n < 6 || p[0] != 8) return false;
        int h = be16(p + 1), w = be16(p + 3);
        if (w < 8 || h < 8 || w > 8192 || h > 8192 || w * h > 32000000) return false;
        components = p[5];
        if ((components != 1 && components != 3) || n != size_t(6 + 3 * components)) return false;
        for (int i = 0; i < components; ++i) {
            ids[i] = p[6 + 3 * i];
            int sampling = p[7 + 3 * i];
            quant[i] = p[8 + 3 * i];
            if (quant[i] > 3 || (i && sampling != 0x11)) return false;
            if (sampling != 0x11 && sampling != 0x12 && sampling != 0x21 && sampling != 0x22) return false;
            for (int j = 0; j < i; ++j) if (ids[i] == ids[j]) return false;
        }
        return true;
    }

    bool quantization(const uint8_t *p, size_t n) {
        if (!n || n % 65 || n > 4 * 65) return false;
        for (size_t k = 0; k < n; k += 65) {
            if (p[k] > 3) return false;  // baseline uses 8-bit quantizers
            quant_present[p[k]] = true;
            for (size_t j = k + 1; j < k + 65; ++j) if (!p[j]) return false;
        }
        return true;
    }

    bool huffman(const uint8_t *p, size_t n) {
        // Keep a complete DHT within JPEGDEC's 1 KiB header lookahead.
        if (!n || n > 1000) return false;
        while (n) {
            if (n < 17) return false;
            int table = *p++;
            if (table != 0 && table != 1 && table != 16 && table != 17) return false;
            int symbols = 0, free_codes = 1;
            for (int bits = 0; bits < 16; ++bits) {
                symbols += p[bits];
                free_codes = 2 * free_codes - p[bits];
                if (free_codes < 1) return false;
            }
            p += 16;
            n -= 17;
            if (!symbols || symbols > 256 || size_t(symbols) > n) return false;
            for (int i = 0; i < symbols; ++i) {
                int v = p[i];
                if (table < 16 && v > 11) return false;
                if (table >= 16 && v != 0 && v != 0xf0 && ((v & 15) == 0 || (v & 15) > 10)) return false;
            }
            huff_present[table] = true;
            p += symbols;
            n -= symbols;
        }
        return true;
    }

    bool scan(const uint8_t *p, size_t n) const {
        if (!components || n != size_t(4 + 2 * components) || p[0] != components ||
            p[n - 3] != 0 || p[n - 2] != 63 || p[n - 1] != 0) return false;
        for (int i = 0; i < components; ++i) {
            int selector = p[2 + 2 * i], dc = selector >> 4, ac = selector & 15;
            if (p[1 + 2 * i] != ids[i] || dc > 1 || ac > 1 || !quant_present[quant[i]] ||
                !huff_present[dc] || !huff_present[16 + ac]) return false;
        }
        return true;
    }
};

// Validate marker lengths and the single baseline scan before the embedded decoder
// allocates its frame. JPEGDEC's metadata reader is unnecessary for a raw sensor view.
bool prepare_jpeg(std::vector<uint8_t> &data) {
    if (data.size() < 4 || data[0] != 0xff || data[1] != 0xd8) return false;
    Header header;
    size_t pos = 2;
    while (data.size() - pos >= 4) {
        if (data[pos++] != 0xff) return false;
        int marker = data[pos++];
        size_t length = be16(data.data() + pos);
        if (length < 2 || length > data.size() - pos) return false;
        const uint8_t *p = data.data() + pos + 2;
        size_t n = length - 2;
        if (marker == 0xc0 && !header.frame(p, n)) return false;
        if (marker == 0xc4 && !header.huffman(p, n)) return false;
        if (marker == 0xdb && !header.quantization(p, n)) return false;
        if (marker == 0xdd && n != 2) return false;
        if (marker == 0xe1) data[pos - 1] = 0xef;  // skip EXIF; preserve scan bytes and offsets
        pos += length;
        if (marker == 0xda) {
            if (!header.scan(p, n)) return false;
            const size_t scan_start = pos;
            while (pos + 1 < data.size()) {
                if (data[pos++] != 0xff) continue;
                while (pos + 1 < data.size() && data[pos] == 0xff) ++pos;
                int code = data[pos++];
                if (code == 0xd9 && pos > scan_start + 2) {
                    data.resize(pos);
                    return true;
                }
                if (code != 0 && (code < 0xd0 || code > 0xd7)) return false;
            }
            return false;
        }
        if (marker != 0xc0 && marker != 0xc4 && marker != 0xdb && marker != 0xdd &&
            marker != 0xfe && (marker < 0xe0 || marker > 0xef)) return false;
    }
    return false;
}

int fail(const char *message) {
    std::fprintf(stderr, "seemore-codec: %s\n", message);
    return 1;
}
}  // namespace

int main(int argc, char **argv) {
    img::Request request;
    if (argc != 3 || (request.out = read_number(argv[1], 16, 320)) < 0 ||
        (request.quality = read_number(argv[2], 1, 100)) < 0)
        return fail("usage: seemore-codec LONG_SIDE (16-320) QUALITY (1-100) < source.jpg > frame.jpg");
#ifdef _WIN32
    if (_setmode(_fileno(stdin), _O_BINARY) < 0 || _setmode(_fileno(stdout), _O_BINARY) < 0)
        return fail("could not switch standard streams to binary mode");
#endif
    std::vector<uint8_t> source;
    std::array<uint8_t, 16384> block;
    size_t count;
    while ((count = std::fread(block.data(), 1, block.size(), stdin)) > 0) {
        if (source.size() + count > max_input_bytes) return fail("input exceeds 16 MiB");
        source.insert(source.end(), block.data(), block.data() + count);
    }
    if (std::ferror(stdin)) return fail("input read failed");
    if (!prepare_jpeg(source)) return fail("expected a complete 8-bit baseline gray/YCbCr JPEG, 8-8192 pixels per side, up to 32 MP");
    const size_t length = source.size();
    source.resize(length + 16, 0);  // camera-node FIFO read padding
    std::array<uint8_t, max_output_bytes> output;
    auto result = img::cropToJpeg(source.data(), length, request, output.data(), output.size(), []() -> uint32_t { return 0; });
    if (result.err != img::E_OK) return fail(img::errText(result.err));
    if (std::fwrite(output.data(), 1, result.bytes, stdout) != result.bytes || std::fflush(stdout))
        return fail("output write failed");
    return 0;
}
