/**
 * Xbox Texture Swizzle/Unswizzle
 *
 * Xbox textures use a Z-order curve (Morton code) swizzled memory layout
 * instead of the linear row-major layout that D3D11 expects. This provides
 * better 2D locality for texture cache hits on the NV2A GPU.
 *
 * The swizzle interleaves the bits of the X and Y coordinates:
 *   linear (x=3, y=5) = row_pitch * 5 + bpp * 3
 *   swizzled (x=3, y=5) = morton(3, 5) * bpp
 *
 * where morton(x, y) interleaves x bits into even positions and y bits
 * into odd positions:
 *   x = ...x2 x1 x0   y = ...y2 y1 y0
 *   morton = ...y2 x2 y1 x1 y0 x0
 *
 * Non-square textures are handled by masking: the larger dimension uses
 * all bits, the smaller dimension wraps within a square region.
 *
 * DXT/BC compressed formats are NOT swizzled (they use 4x4 block layout).
 * Only uncompressed formats (A8R8G8B8, R5G6B5, A8, L8, etc.) are swizzled.
 *
 * References:
 *   - xemu: hw/xbox/nv2a/pgraph/swizzle.c
 *   - Xbox Dev Wiki: https://xboxdevwiki.net/NV2A/Swizzling
 */

#ifndef D3D8_SWIZZLE_H
#define D3D8_SWIZZLE_H

#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#if defined(_M_X64) || defined(__x86_64__)
#include <emmintrin.h>
#endif

/**
 * Spread bits of v into even bit positions.
 * E.g., 0b1011 -> 0b01_00_01_01
 * This is one half of the Morton code interleave.
 */
static inline uint32_t swizzle_spread(uint32_t v)
{
    v = (v | (v << 8)) & 0x00FF00FF;
    v = (v | (v << 4)) & 0x0F0F0F0F;
    v = (v | (v << 2)) & 0x33333333;
    v = (v | (v << 1)) & 0x55555555;
    return v;
}

/**
 * Compact even-positioned bits of v back to contiguous form.
 * Inverse of swizzle_spread.
 */
static inline uint32_t swizzle_compact(uint32_t v)
{
    v &= 0x55555555;
    v = (v | (v >> 1)) & 0x33333333;
    v = (v | (v >> 2)) & 0x0F0F0F0F;
    v = (v | (v >> 4)) & 0x00FF00FF;
    v = (v | (v >> 8)) & 0x0000FFFF;
    return v;
}

/**
 * Deposit the low bits of `v` into the set bits of `mask`, lowest to lowest.
 *
 * This is the scalar form of BMI2's PDEP, and it is what interleaving a
 * coordinate into a Morton code actually requires. The bit-spreading trick
 * one function below only produces the even positions, so it can fill an X
 * mask and never a Y mask -- see the note on swizzle_offset.
 */
static inline uint32_t swizzle_deposit(uint32_t v, uint32_t mask)
{
    uint32_t result = 0;
    uint32_t bit = 1;

    while (mask) {
        uint32_t low = mask & (~mask + 1u);   /* lowest set bit of mask */
        if (v & bit)
            result |= low;
        mask &= mask - 1u;                    /* clear it */
        bit <<= 1;
    }
    return result;
}

/**
 * Generate interleaved bit masks for X and Y dimensions.
 * Dimensions must be powers of 2.
 * Based on xemu's generate_swizzle_masks algorithm.
 */
static inline void xbox_swizzle_masks(uint32_t width, uint32_t height,
                                       uint32_t *mask_x, uint32_t *mask_y)
{
    uint32_t x = 0, y = 0;
    uint32_t bit = 1, mask_bit = 1;
    while (bit < width || bit < height) {
        if (bit < width)  { x |= mask_bit; mask_bit <<= 1; }
        if (bit < height) { y |= mask_bit; mask_bit <<= 1; }
        bit <<= 1;
    }
    *mask_x = x;
    *mask_y = y;
}

/**
 * Compute the swizzled (Morton code) offset for coordinates (x, y)
 * within a texture of dimensions (width, height).
 *
 * For non-square textures the larger dimension keeps taking bits after the
 * smaller one is exhausted, so the masks are not a simple alternation and the
 * deposit has to be general.
 *
 * This previously spread both coordinates and masked: `(spread(x) & mask_x) |
 * (spread(y) & mask_y)`. Spreading puts a coordinate's bits on even positions
 * only, while mask_y selects odd ones, so the Y term was almost always zero --
 * for 512x512, offset(0,1) came back the same as offset(0,0) and 261,632 of
 * the 262,144 coordinates collided. Nothing called this until a texture
 * sampler did, and then it sampled a column of the image for every row and
 * drew vertical stripes.
 *
 * The masks come from xbox_swizzle_masks, the same generator the row-walking
 * unswizzle uses, so the two cannot disagree about where a texel lives.
 */
static inline uint32_t swizzle_offset(uint32_t x, uint32_t y,
                                       uint32_t width, uint32_t height)
{
    uint32_t mask_x, mask_y;

    xbox_swizzle_masks(width, height, &mask_x, &mask_y);
    return swizzle_deposit(x, mask_x) | swizzle_deposit(y, mask_y);
}


/**
 * Unswizzle a texture from Xbox swizzled (Z-order/Morton) layout
 * to linear row-major layout suitable for D3D11.
 *
 * Uses the masked-increment trick from xemu (Fabian Giesen):
 *   off_x = (off_x - mask_x) & mask_x
 * This increments through only the bits belonging to X's mask,
 * avoiding per-pixel swizzle_offset() recomputation.
 *
 * @param dst       Destination buffer (linear layout).
 * @param src       Source buffer (swizzled layout).
 * @param width     Texture width in pixels (must be power of 2).
 * @param height    Texture height in pixels (must be power of 2).
 * @param bpp       Bytes per pixel (1, 2, or 4).
 */
static inline void xbox_unswizzle_rect(void *dst, const void *src,
                                        uint32_t width, uint32_t height,
                                        uint32_t bpp)
{
    const uint8_t *s = (const uint8_t *)src;
    uint8_t *d = (uint8_t *)dst;
    uint32_t mask_x, mask_y;

    xbox_swizzle_masks(width, height, &mask_x, &mask_y);

    uint32_t off_y = 0;
    for (uint32_t y = 0; y < height; y++) {
        uint32_t off_x = 0;
        uint8_t *dst_row = d + y * width * bpp;
        for (uint32_t x = 0; x < width; x++) {
            uint32_t swiz_off = (off_y + off_x) * bpp;

            switch (bpp) {
            case 1:
                dst_row[x] = s[swiz_off];
                break;
            case 2:
                ((uint16_t *)dst_row)[x] = *(const uint16_t *)(s + swiz_off);
                break;
            case 4:
                ((uint32_t *)dst_row)[x] = *(const uint32_t *)(s + swiz_off);
                break;
            default:
                memcpy(dst_row + x * bpp, s + swiz_off, bpp);
                break;
            }

            off_x = (off_x - mask_x) & mask_x;  /* masked increment */
        }
        off_y = (off_y - mask_y) & mask_y;  /* masked increment */
    }
}

/**
 * Swizzle a texture from linear row-major layout to Xbox swizzled layout.
 * (Inverse of xbox_unswizzle_rect.)
 */
static inline void xbox_swizzle_rect(void *dst, const void *src,
                                      uint32_t width, uint32_t height,
                                      uint32_t bpp)
{
    const uint8_t *s = (const uint8_t *)src;
    uint8_t *d = (uint8_t *)dst;
    uint32_t mask_x, mask_y;

    xbox_swizzle_masks(width, height, &mask_x, &mask_y);

    uint32_t off_y = 0;
    for (uint32_t y = 0; y < height; y++) {
        uint32_t off_x = 0;
        const uint8_t *src_row = s + y * width * bpp;
        for (uint32_t x = 0; x < width; x++) {
            uint32_t swiz_off = (off_y + off_x) * bpp;

            switch (bpp) {
            case 1:
                d[swiz_off] = src_row[x];
                break;
            case 2:
                *(uint16_t *)(d + swiz_off) = ((const uint16_t *)src_row)[x];
                break;
            case 4:
                *(uint32_t *)(d + swiz_off) = ((const uint32_t *)src_row)[x];
                break;
            default:
                memcpy(d + swiz_off, src_row + x * bpp, bpp);
                break;
            }

            off_x = (off_x - mask_x) & mask_x;
        }
        off_y = (off_y - mask_y) & mask_y;
    }
}

/**
 * Compute the Z-order offset for a 3D volume texture coordinate.
 * X, Y and Z consume index bits in a round-robin order until each
 * dimension's extent is exhausted (the natural 3D extension of the
 * 2D Morton layout used for regular textures on NV2A).
 */
static inline uint32_t xbox_swizzle_offset_3d(uint32_t x, uint32_t y, uint32_t z,
                                               uint32_t width, uint32_t height,
                                               uint32_t depth)
{
    uint32_t bit = 1, pos = 0;
    uint32_t w = width, h = height, d = depth;
    while (w > 1 || h > 1 || d > 1) {
        if (w > 1) { if (x & 1) pos |= bit; x >>= 1; bit <<= 1; w >>= 1; }
        if (h > 1) { if (y & 1) pos |= bit; y >>= 1; bit <<= 1; h >>= 1; }
        if (d > 1) { if (z & 1) pos |= bit; z >>= 1; bit <<= 1; d >>= 1; }
    }
    return pos;
}

/**
 * Unswizzle a volume texture (swizzled Z-order layout) into linear,
 * z-slice-major order: dst is (z*slices + linear_2d(y,x)).
 */
static inline void xbox_unswizzle_box(void *dst, const void *src,
                                      uint32_t width, uint32_t height,
                                      uint32_t depth, uint32_t bpp)
{
    const uint8_t *s = (const uint8_t *)src;
    uint8_t *d = (uint8_t *)dst;
    uint32_t x, y, z;
    size_t face_size = (size_t)width * height * bpp;

    for (z = 0; z < depth; z++) {
        for (y = 0; y < height; y++) {
            for (x = 0; x < width; x++) {
                uint32_t swiz = xbox_swizzle_offset_3d(x, y, z, width, height, depth);
                memcpy(d + (size_t)z * face_size + ((size_t)y * width + x) * bpp,
                       s + (size_t)swiz * bpp, bpp);
            }
        }
    }
}

/**
 * Swizzle a volume texture from linear z-slice-major layout to Xbox
 * Z-order layout. (Inverse of xbox_unswizzle_box.)
 */
static inline void xbox_swizzle_box(void *dst, const void *src,
                                    uint32_t width, uint32_t height,
                                    uint32_t depth, uint32_t bpp)
{
    const uint8_t *s = (const uint8_t *)src;
    uint8_t *d = (uint8_t *)dst;
    uint32_t x, y, z;
    size_t face_size = (size_t)width * height * bpp;

    for (z = 0; z < depth; z++) {
        for (y = 0; y < height; y++) {
            for (x = 0; x < width; x++) {
                uint32_t swiz = xbox_swizzle_offset_3d(x, y, z, width, height, depth);
                memcpy(d + (size_t)swiz * bpp,
                       s + (size_t)z * face_size + ((size_t)y * width + x) * bpp, bpp);
            }
        }
    }
}

/* An N-bit colour channel widened to 8 bits: 5 bits of white must come back
 * as 0xFF and not 0xF8, so scale rather than shift. One formula, because a
 * decoded block and the texels beside it have to agree what a 5-bit red is. */
static inline uint32_t d3d8_expand_channel(uint32_t v, uint32_t bits)
{
    return v * 255u / ((1u << bits) - 1u);
}

/**
 * Bytes per 4x4 block for the DXT formats a CPU sampler can decode, or 0 if
 * the format is not one of them.
 *
 * The three listed here are the ones with a decoder (see nv2a_pb_exec.c).
 * d3d8_format_is_swizzled() below also calls DXN, DXT3A, DXT5A and CTX1
 * compressed -- correctly, they are -- but those are different block layouts
 * with no decoder, so they return 0 here and are left unsampled rather than
 * decoded as something they are not.
 */
static inline uint32_t d3d8_format_dxt_block_bytes(uint32_t fmt)
{
    switch (fmt) {
    case 0x0C: return 8;    /* DXT1: colour block only          */
    case 0x0E: return 16;   /* DXT3: explicit alpha + colour    */
    case 0x0F: return 16;   /* DXT5: interpolated alpha + colour */
    default:   return 0;
    }
}

/**
 * Check if an Xbox D3D8 format is swizzled (vs linear/compressed).
 * Xbox formats with "LIN_" prefix are linear; DXT formats are block-compressed.
 * All other uncompressed formats are swizzled by default.
 */
/* DXT palette endpoints use exact floor expansion of RGB565 channels. */
static inline uint32_t d3d8_dxt_rgb565(uint32_t rgb)
{
    uint32_t r = (rgb >> 11) & 0x1Fu;
    uint32_t g = (rgb >> 5) & 0x3Fu;
    uint32_t blue = rgb & 0x1Fu;
    return (((r * 1053u) >> 7) << 16)
         | ((((g * 259u) + 3u) >> 6) << 8)
         | ((blue * 1053u) >> 7);
}

/* Decode the top-left rectangle of a block, with 1 to 4 columns and rows.
 * Texture upload and the CPU sampler use the same palette and selectors. */
static
#if defined(_MSC_VER)
__forceinline
#else
inline
#endif
int d3d8_dxt_decode_block_rect(const uint8_t *block, uint32_t fmt,
                                            void *pixels, size_t pitch,
                                            uint32_t columns, uint32_t rows)
{
    uint32_t block_bytes = d3d8_format_dxt_block_bytes(fmt);
    const uint8_t *b = block;
    uint32_t c[4], a[8] = {0, 0, 0, 0, 0, 0, 0, 0};
    uint32_t c0, c1, i;
    uint64_t alpha_bits = 0;
    if (!block_bytes) return 0;

    /* Alpha comes first in DXT3 and DXT5; the colour block follows it. */
    if (block_bytes == 16) {
        if (fmt == 0x0F) {
            uint32_t a0 = b[0], a1 = b[1];
            for (i = 0; i < 6; i++) alpha_bits |= (uint64_t)b[2 + i] << (8 * i);
            a[0] = a0; a[1] = a1;
            /* Walk each palette from its smaller interpolated value. */
            if (a0 > a1) {
                uint32_t blend = a0 + 6 * a1;
                uint32_t step = a0 - a1;
                for (i = 7; i >= 2; --i, blend += step)
                    a[i] = blend / 7;
            } else {
                /* Selectors 2 through 5 have unequal upper bits. */
                if (((alpha_bits >> 1) ^ (alpha_bits >> 2)) & 0x249249249249ull) {
                    uint32_t blend = 4 * a0 + a1;
                    uint32_t step = a1 - a0;
                    for (i = 2; i < 6; ++i, blend += step)
                        a[i] = blend / 5;
                }
                a[6] = 0; a[7] = 255;
            }
        }
        b += 8;
    }
    c0 = (uint32_t)b[0] | ((uint32_t)b[1] << 8);
    c1 = (uint32_t)b[2] | ((uint32_t)b[3] << 8);
    uint32_t color_bits = (uint32_t)b[4] | ((uint32_t)b[5] << 8)
        | ((uint32_t)b[6] << 16) | ((uint32_t)b[7] << 24);
    /* A full DXT1 block with a single selected endpoint has identical rows. */
    if (block_bytes == 8 && color_bits == 0x55555555u && columns == 4 && rows == 4) {
        uint32_t pixel = 0xFF000000u | d3d8_dxt_rgb565(c1);
        const uint32_t row[4] = {pixel, pixel, pixel, pixel};
        for (uint32_t y = 0; y < 4; y++)
            memcpy((uint8_t *)pixels + y * pitch, row, sizeof row);
        return 1;
    }
    /* DXT1 opacity depends only on the palette entry. */
    uint32_t color_alpha = block_bytes == 8 ? 0xFF000000u : 0;
    c[0] = color_alpha | d3d8_dxt_rgb565(c0);
    c[1] = color_alpha | d3d8_dxt_rgb565(c1);
    /* Only DXT1 uses the three-colour, transparent-selector mode. */
    if (c0 > c1 || block_bytes == 16) {
#if defined(_M_X64) || defined(__x86_64__)
        /* Widen the two BGRA colors and compute both 2:1 blends in parallel.
         * 21846 / 65536 gives exact floor(v / 3) for 0 <= v <= 765. */
        const __m128i endpoints = _mm_unpacklo_epi8(
            _mm_setr_epi32((int)c[0], (int)c[1], 0, 0), _mm_setzero_si128());
        const __m128i swapped = _mm_shuffle_epi32(endpoints, _MM_SHUFFLE(1, 0, 3, 2));
        const __m128i sum = _mm_add_epi16(_mm_add_epi16(endpoints, endpoints), swapped);
        const __m128i thirds = _mm_mulhi_epu16(sum, _mm_set1_epi16(21846));
        const __m128i colors = _mm_packus_epi16(thirds, thirds);
        c[2] = (uint32_t)_mm_cvtsi128_si32(colors);
        c[3] = (uint32_t)_mm_cvtsi128_si32(_mm_srli_si128(colors, 4));
#else
        c[2] = c[3] = color_alpha;
        for (i = 0; i < 3; i++) {
            uint32_t sh = i * 8, m0 = (c[0] >> sh) & 0xFFu, m1 = (c[1] >> sh) & 0xFFu;
            /* 683 / 2048 gives exact floor(v / 3) for 0 <= v <= 765. */
            c[2] |= (((2 * m0 + m1) * 683u) >> 11) << sh;
            c[3] |= (((m0 + 2 * m1) * 683u) >> 11) << sh;
        }
#endif
    } else {
        /* Average each byte independently, dropping each lane's low bit
         * before shifting so it cannot carry into the adjacent colour. */
        c[2] = (c[0] & c[1]) + (((c[0] ^ c[1]) & 0xFEFEFEFEu) >> 1);
        c[3] = 0;
    }
    int varying_dxt5_alpha = fmt == 0x0F;
    if (varying_dxt5_alpha) {
        uint32_t selector = (uint32_t)alpha_bits & 7u;
        if (alpha_bits == selector * 0x249249249249ull) {
            uint32_t alpha = a[selector] << 24;
            for (i = 0; i < 4; ++i)
                c[i] |= alpha;
            varying_dxt5_alpha = 0;
        }
    }
    for (uint32_t y = 0; y < rows; y++) {
        uint8_t *row = (uint8_t *)pixels + y * pitch;
        uint32_t row_colors = color_bits;
        uint64_t row_alpha = alpha_bits;
        for (uint32_t x = 0; x < columns; x++) {
            uint32_t pixel = c[row_colors & 3u];
            row_colors >>= 2;
            if (fmt == 0x0E) {
                uint32_t texel = y * 4 + x;
                uint32_t nib = block[texel >> 1];
                uint32_t alpha = d3d8_expand_channel((texel & 1u) ? (nib >> 4) : (nib & 0x0Fu), 4);
                pixel |= alpha << 24;
            } else if (varying_dxt5_alpha) {
                pixel |= a[row_alpha & 7u] << 24;
                row_alpha >>= 3;
            }
            memcpy(row + x * sizeof pixel, &pixel, sizeof pixel);
        }
        /* Advance a full source row even when the output block is clipped. */
        color_bits >>= 8;
        alpha_bits >>= 12;
    }
    return 1;
}

static inline int d3d8_dxt_decode_block(const uint8_t *block, uint32_t fmt,
                                       uint32_t pixels[16])
{
    return d3d8_dxt_decode_block_rect(block, fmt, pixels, 4 * sizeof *pixels, 4, 4);
}

/* Retain the original texel entry point for the format layer's callers. */
static inline int d3d8_dxt_decode_texel(const uint8_t *base, uint32_t fmt,
                                        uint32_t u, uint32_t v,
                                        uint32_t width, uint32_t *argb)
{
    uint32_t block_bytes = d3d8_format_dxt_block_bytes(fmt), blocks_per_row = (width + 3u) / 4u;
    uint32_t pixels[16];
    if (!block_bytes || !blocks_per_row) return 0;
    const uint8_t *block = base + ((size_t)(v >> 2) * blocks_per_row + (u >> 2)) * block_bytes;
    if (!d3d8_dxt_decode_block(block, fmt, pixels)) return 0;
    *argb = pixels[(v & 3u) * 4u + (u & 3u)];
    return 1;
}

static inline int d3d8_format_is_swizzled(uint32_t fmt)
{
    /* Linear formats (0x10-0x41 range excludes the non-LIN 0x19-0x3C range) */
    switch (fmt) {
    case 0x10: case 0x11: case 0x12: case 0x13:   /* LIN_A1R5G5B5..LIN_L8 */
    case 0x14: case 0x15:                          /* LIN_X8L8V8U8, LIN_V8U8 */
    case 0x16: case 0x17: case 0x18:               /* LIN_R8B8, LIN_G8B8, LIN_L6V5U5 */
    case 0x1B: case 0x1C: case 0x1D: case 0x1E:   /* LIN_AL8..LIN_X8R8G8B8 */
    case 0x1F: case 0x20:                          /* LIN_A8, LIN_A8L8 */
    case 0x2E: case 0x2F: case 0x30: case 0x31:   /* LIN_D24S8..LIN_F16 */
    case 0x35: case 0x36: case 0x37:              /* LIN_L16, LIN_V16U16, LIN_R6G5B5 */
    case 0x3D: case 0x3E: case 0x3F: case 0x40: case 0x41:  /* LIN_R5G5B5A1..LIN_R8G8B8A8 */
    case 0x5B: case 0x5C: case 0x5D: case 0x5E: case 0x5F: case 0x60:  /* LIN_R16F..LIN_A32B32G32R32F */
    case 0x61: case 0x62: case 0x63:              /* LIN_G16R16, LIN_A16L16, LIN_A16B16G16R16 */
    case 0x79: case 0x7A:                          /* LIN_A32B32G32R32, LIN_G32R32 */
    case 0x67: case 0x68:                          /* LIN_L32, LIN_A32L32 */
    case 0x69: case 0x6A: case 0x6B:              /* LIN_V32U32..LIN_Q32W32V32U32 */
    case 0x6C: case 0x6D: case 0x6E: case 0x6F: case 0x70: case 0x71:  /* LIN_A2R10G10B10..LIN_R11G11B10 */
    case 0x72: case 0x73: case 0x74:              /* LIN_D24X8..LIN_D32 */
    case 0x75: case 0x76: case 0x77: case 0x78:   /* LIN_DXN..LIN_CTX1 */
        return 0;
    default:
        break;
    }

    /* Compressed formats (block layout, not swizzled) */
    if (fmt == 0x0C || /* DXT1 */
        fmt == 0x0E || /* DXT3 (DXT2/3) */
        fmt == 0x0F || /* DXT5 (DXT4/5) */
        fmt == 0x57 || /* DXN */
        fmt == 0x59 || /* DXT3A */
        fmt == 0x5A || /* DXT5A */
        fmt == 0x58)   /* CTX1 */
        return 0;

    /* Index/depth formats (not swizzled) */
    if (fmt == 101 || fmt == 102 ||  /* INDEX16/32 */
        fmt == 0x2A || fmt == 0x2B || fmt == 0x2C || fmt == 0x2D ||  /* D24S8/F24S8/D16/F16 */
        fmt == 0x54 || fmt == 0x55 || fmt == 0x56)  /* D24X8/D24FS8/D32 */
        return 0;

    /* YUV is linear (packed in raster order), not swizzled */
    if (fmt == 0x24 || fmt == 0x25)  /* YUY2/UYVY */
        return 0;

    /* All other formats are swizzled */
    return 1;
}

#endif /* D3D8_SWIZZLE_H */
