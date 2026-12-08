/* Benign standalone ABI/streaming probe for the reviewed zstd 1.6.0 source.
 * Exercises the decoder APIs used by curl 8.23.0, not libcurl or TLS itself.
 * Build only against a separately verified static archive and header. */
#define ZSTD_STATIC_LINKING_ONLY
#include <zstd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void *alloc(void *opaque, size_t size)
{
    (void)opaque;
    return malloc(size);
}

static void release(void *opaque, void *ptr)
{
    (void)opaque;
    free(ptr);
}

static int roundtrip(ZSTD_DStream *stream)
{
    unsigned char input[4096], compressed[8192], decoded[4096];
    size_t i, length, offset = 0, produced = 0, remaining = 1;
    for(i = 0; i < sizeof(input); ++i)
        input[i] = (unsigned char)(i * 17 + i / 13);
    length = ZSTD_compress(compressed, sizeof(compressed), input, sizeof(input), 3);
    if(ZSTD_isError(length) || !length || !stream)
        return 0;
    /* Deliberately fragment input and output, including final frame bytes. */
    while(offset < length || remaining != 0) {
        size_t available = length - offset;
        ZSTD_inBuffer in = {compressed + offset, available < 13 ? available : 13, 0};
        unsigned char piece[97];
        ZSTD_outBuffer out = {piece, sizeof(piece), 0};
        remaining = ZSTD_decompressStream(stream, &out, &in);
        if(ZSTD_isError(remaining) || (!in.pos && !out.pos && remaining)
           || produced + out.pos > sizeof(decoded))
            return 0;
        memcpy(decoded + produced, piece, out.pos);
        produced += out.pos;
        offset += in.pos;
    }
    return offset == length && produced == sizeof(input)
        && memcmp(decoded, input, sizeof(input)) == 0;
}

int main(void)
{
    ZSTD_DStream *ordinary, *custom;
    int ok;
    if(ZSTD_VERSION_NUMBER != 10600 || ZSTD_versionNumber() != 10600)
        return 1;
    ordinary = ZSTD_createDStream();
    custom = ZSTD_createDStream_advanced((ZSTD_customMem){alloc, release, NULL});
    ok = roundtrip(ordinary) && roundtrip(custom);
    ZSTD_freeDStream(ordinary);
    ZSTD_freeDStream(custom);
    if(!ok)
        return 2;
    puts("zstd 1.6.0: ordinary and custom-allocator fragmented streaming round trips passed");
    return 0;
}
