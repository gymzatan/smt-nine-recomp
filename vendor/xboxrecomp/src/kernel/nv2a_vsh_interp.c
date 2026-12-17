/**
 * NV2A vertex program interpreter. See nv2a_vsh_interp.h for why it exists.
 *
 * Encoding. An instruction is four dwords; dword 0 is unused. Fields, as
 * (dword, lowest bit, width):
 *
 *   ILU op        1 25 3      MAC op        1 21 4
 *   const index   1 13 8      input index   1  9 4   (shared by A, B, C)
 *   A negate      1  8 1      A swizzle     1  0 8   (x y z w, 2 bits each,
 *   A temp        2 28 4      A mux         2 26 2    x highest)
 *   B negate      2 25 1      B swizzle     2 17 8
 *   B temp        2 13 4      B mux         2 11 2
 *   C negate      2 10 1      C swizzle     2  2 8
 *   C temp        2 0 2 (high) : 3 30 2 (low)          C mux 3 28 2
 *   MAC temp mask 3 24 4      temp dest     3 20 4
 *   ILU temp mask 3 16 4      out mask      3 12 4
 *   out to o[]    3 11 1      out address   3  3 8   (0: to c[])
 *   out from ILU  3  2 1      a0.x relative 3  1 1   final 3 0 1
 *
 * Masks are x=8 y=4 z=2 w=1. A source mux of 1 reads a temp, 2 an input,
 * 3 a constant. Temp 12 is oPos. When an instruction carries both a MAC and
 * an ILU op, the ILU's temp write goes to R1 whatever the temp field says,
 * and both units read their sources before either writes.
 *
 * The layout is checked against real programs rather than taken on trust:
 * RECOMP_VSH_DUMP disassembles each program the title uploads, and an Xbox
 * D3D program is recognisable -- DP4s against the matrix constants, ending in
 * the runtime's screen-space epilogue (RCC of R12.w, then a MAD into oPos).
 */
#include "nv2a_vsh_interp.h"
#include "../nv2a/nv2a_state.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_M_X64) || defined(__x86_64__)
#include <emmintrin.h>
#endif

static uint32_t s_program[NV2A_VSH_SLOTS][4];
static float    s_const[NV2A_VSH_CONSTANTS][4];
static uint32_t s_load_slot, s_load_word, s_start_slot;
static uint32_t s_const_load, s_const_word;
static uint32_t s_cxt_write;

static Nv2aVshInstruction s_decoded[NV2A_VSH_SLOTS];
static uint8_t s_decoded_dirty[NV2A_VSH_SLOTS];
static uint32_t s_decoded_first=NV2A_VSH_SLOTS, s_decoded_limit;
typedef struct {
    uint32_t inputs, hash;
    int length, writes_constants, hash_valid;
    uint32_t words[NV2A_VSH_SLOTS][4];
} VshProgram;
static VshProgram s_recent[2];
static unsigned s_active;
static struct {
    uint32_t start;
    int valid;
    uint64_t revision;
} s_program_info;
typedef struct VshCheckpoint {
    uint32_t program[NV2A_VSH_SLOTS][4];float constants[NV2A_VSH_CONSTANTS][4];
    uint32_t load_slot,load_word,start_slot,const_load,const_word,cxt_write;
} VshCheckpoint;
extern int xbox_CheckpointFrozen(void);
int nv2a_vsh_save_checkpoint(FILE *out) {
    if(!out || !xbox_CheckpointFrozen()) return 0;
    VshCheckpoint saved;memcpy(saved.program,s_program,sizeof s_program);memcpy(saved.constants,s_const,sizeof s_const);
    saved.load_slot=s_load_slot;saved.load_word=s_load_word;saved.start_slot=s_start_slot;
    saved.const_load=s_const_load;saved.const_word=s_const_word;saved.cxt_write=s_cxt_write;
    return fwrite("XBVSHC",6,1,out)==1 && fwrite(&saved,sizeof saved,1,out)==1;
}
void *nv2a_vsh_prepare_checkpoint(FILE *in) {
    if(!in || !xbox_CheckpointFrozen()) return NULL;
    char magic[6];VshCheckpoint *saved=malloc(sizeof *saved);if(!saved) return NULL;
    int ok=fread(magic,6,1,in)==1 && !memcmp(magic,"XBVSHC",6) && fread(saved,sizeof *saved,1,in)==1 &&
        saved->load_word<4 && saved->const_word<4;
    if(!ok){free(saved);return NULL;}return saved;
}
void nv2a_vsh_apply_checkpoint(const void *prepared) {
    const VshCheckpoint *saved=prepared;memcpy(s_program,saved->program,sizeof s_program);memcpy(s_const,saved->constants,sizeof s_const);
    for(unsigned i=0;i<NV2A_VSH_SLOTS;i++) nv2a_vsh_decode_instruction(s_program[i],&s_decoded[i]);
    memset(s_decoded_dirty,0,sizeof s_decoded_dirty);
    s_decoded_first=NV2A_VSH_SLOTS;s_decoded_limit=0;
    s_program_info.valid=0;
    s_load_slot=saved->load_slot;s_load_word=saved->load_word;s_start_slot=saved->start_slot;
    s_const_load=saved->const_load;s_const_word=saved->const_word;s_cxt_write=saved->cxt_write;
}


static uint32_t field(const uint32_t *ins, int dw, int lo, int width)
{
    return (ins[dw] >> lo) & ((1u << width) - 1u);
}

static uint32_t instruction_inputs(const Nv2aVshInstruction *ins)
{
    /* All three operands share the input index. */
    const unsigned inputs = (ins->source[0].mux == 2) |
                            ((ins->source[1].mux == 2) << 1) |
                            ((ins->source[2].mux == 2) << 2);
    return (ins->sources_used & inputs) ? 1u << ins->input : 0;
}
static inline void decode_program_fields(const uint32_t ins[4], Nv2aVshInstruction *d)
{
    d->mac = (uint8_t)field(ins, 1, 21, 4);
    d->ilu = (uint8_t)field(ins, 1, 25, 3);
    d->input = (uint8_t)field(ins, 1, 9, 4);
    d->out_mask = (uint8_t)field(ins, 3, 12, 4);
    d->out_address = (uint8_t)field(ins, 3, 3, 8);
    d->out_to_register = (uint8_t)field(ins, 3, 11, 1);
    d->final = (uint8_t)field(ins, 3, 0, 1);
    d->source[0].mux = (uint8_t)field(ins, 2, 26, 2);
    d->source[1].mux = (uint8_t)field(ins, 2, 11, 2);
    d->source[2].mux = (uint8_t)field(ins, 3, 28, 2);
    /* Bits 0, 1, 2 select A, B, C. ARL and reserved MACs read only A. */
    static const uint8_t mac_sources[16] = {
        0, 1, 3, 5, 7, 3, 3, 3, 3, 3, 3, 3, 3, 1, 1, 1
    };
    d->sources_used = mac_sources[d->mac] | (d->ilu ? 4u : 0u);
    d->inputs_read = instruction_inputs(d);
}

void nv2a_vsh_decode_instruction(const uint32_t ins[4], Nv2aVshInstruction *d)
{
    decode_program_fields(ins,d);
    d->constant = (uint8_t)field(ins, 1, 13, 8);
    d->relative = (uint8_t)field(ins, 3, 1, 1);
    d->mac_mask = (uint8_t)field(ins, 3, 24, 4);
    d->ilu_mask = (uint8_t)field(ins, 3, 16, 4);
    d->temp = (uint8_t)field(ins, 3, 20, 4);
    d->out_from_ilu = (uint8_t)field(ins, 3, 2, 1);
    for (int which = 0; which < 3; ++which) {
        Nv2aVshSource *src = &d->source[which];
        uint32_t swz;
        if (which == 0) {
            src->neg = (uint8_t)field(ins, 1, 8, 1); swz = field(ins, 1, 0, 8);
            src->reg = (uint8_t)field(ins, 2, 28, 4);
        } else if (which == 1) {
            src->neg = (uint8_t)field(ins, 2, 25, 1); swz = field(ins, 2, 17, 8);
            src->reg = (uint8_t)field(ins, 2, 13, 4);
        } else {
            src->neg = (uint8_t)field(ins, 2, 10, 1); swz = field(ins, 2, 2, 8);
            src->reg = (uint8_t)((field(ins, 2, 0, 2) << 2) | field(ins, 3, 30, 2));
        }
        for (int i = 0; i < 4; ++i)
            src->swizzle[i] = (uint8_t)((swz >> (6 - 2 * i)) & 3);
    }
}

/* The interpreter and disassembler need fully decoded instructions.
 * Coalesce word uploads until one of them observes the program. */
static void update_decoded(void)
{
    if(s_decoded_first>=s_decoded_limit)return;
    for (uint32_t slot=s_decoded_first;slot<s_decoded_limit;slot++) {
        if (!s_decoded_dirty[slot]) continue;
        nv2a_vsh_decode_instruction(s_program[slot],&s_decoded[slot]);
        s_decoded_dirty[slot]=0;
    }
    s_decoded_first=NV2A_VSH_SLOTS;s_decoded_limit=0;
}


uint32_t nv2a_vsh_hash(const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    uint32_t h = 0x811c9dc5;
    size_t i;
    for (i = 0; i < len; i++) {
        h ^= p[i];
        h *= 0x01000193;
    }
    return h;
}

static VshProgram *update_program_info(void)
{
    if(s_program_info.valid && s_program_info.start==s_start_slot)return &s_recent[s_active];
    s_program_info.start=s_start_slot;
    ++s_program_info.revision;
    s_program_info.valid=1;

    /* A complete match includes FINAL, so the stored length is authoritative.
     * Ignore trailing slots, but never compare past the end of program RAM. */
    uint32_t available=s_start_slot<NV2A_VSH_SLOTS ? NV2A_VSH_SLOTS-s_start_slot : 0;
    for(unsigned i=0;i<2;++i) {
        VshProgram *entry=&s_recent[s_active ^ i];
        if(entry->length && (uint32_t)entry->length<=available &&
           !memcmp(entry->words,s_program[s_start_slot],(size_t)entry->length*sizeof *s_program)) {
            s_active^=i;
            return entry;
        }
    }

    uint32_t inputs=0;
    int length=0,writes_constants=0;
    for(uint32_t slot=s_start_slot;slot<NV2A_VSH_SLOTS;++slot) {
        /* The hardware path consumes the original words. Only extract the
         * fields needed to describe that program to the renderer. */
        Nv2aVshInstruction fields;
        decode_program_fields(s_program[slot],&fields);
        inputs|=fields.inputs_read;
        writes_constants|=fields.out_mask && !fields.out_to_register && fields.out_address<NV2A_VSH_CONSTANTS;
        if(fields.final) {
            length=(int)(slot-s_start_slot+1);
            break;
        }
    }
    s_active^=1;
    VshProgram *entry=&s_recent[s_active];
    entry->inputs=inputs;
    entry->length=length;
    entry->writes_constants=writes_constants;
    entry->hash_valid=0;
    if(length)memcpy(entry->words,s_program[s_start_slot],(size_t)length*sizeof *s_program);
    return entry;
}

uint32_t nv2a_vsh_inputs_used(void)
{
    return update_program_info()->inputs;
}

const uint32_t *nv2a_vsh_program(int *length, uint32_t *inputs, uint64_t *revision, uint32_t *hash)
{
    VshProgram *entry=update_program_info();
    if(!entry->length || (s_cxt_write && entry->writes_constants))return NULL;
    *length=entry->length;
    if(inputs)*inputs=entry->inputs;
    if(revision)*revision=s_program_info.revision;
    if(hash) {
        if(!entry->hash_valid) {
            entry->hash=nv2a_vsh_hash(entry->words,(size_t)entry->length*sizeof *s_program);
            entry->hash_valid=1;
        }
        *hash=entry->hash;
    }
    return s_program[s_start_slot];
}

/* ---- uploads ------------------------------------------------------------ */

void nv2a_vsh_set_load_slot(uint32_t slot)
{
    s_load_slot = slot;
    s_load_word = 0;
}

static inline void mark_program_slot_dirty(uint32_t slot)
{
    s_decoded_dirty[slot] = 1;
    s_program_info.valid = 0;
    if (slot < s_decoded_first) s_decoded_first = slot;
    if (slot >= s_decoded_limit) s_decoded_limit = slot + 1;
}

void nv2a_vsh_program_word(uint32_t word)
{
    if (s_load_slot < NV2A_VSH_SLOTS &&
        s_program[s_load_slot][s_load_word] != word) {
        s_program[s_load_slot][s_load_word] = word;
        mark_program_slot_dirty(s_load_slot);
    }
    if (++s_load_word == 4) {
        s_load_word = 0;
        s_load_slot++;
    }
}

/* Native resources share the exact scalar storage, dirty tracking and cursor. */
void nv2a_vsh_program_words(const uint32_t *words, uint32_t count)
{
    while (count && s_load_word) {
        nv2a_vsh_program_word(*words++);
        --count;
    }
    /* Keep the existing bulk comparison on hosts without x64 SSE2. */
#if !defined(_M_X64) && !defined(__x86_64__)
    if (s_load_slot < NV2A_VSH_SLOTS) {
        uint32_t equal_words = count & ~3u;
        uint32_t available_words = (NV2A_VSH_SLOTS - s_load_slot) * 4;
        if (equal_words > available_words) equal_words = available_words;
        if (equal_words >= 8 &&
            !memcmp(s_program[s_load_slot], words, (size_t)equal_words * sizeof *words)) {
            s_load_slot += equal_words / 4;
            words += equal_words;
            count -= equal_words;
        }
    }
#endif
    if (count >= 4 && s_load_slot < NV2A_VSH_SLOTS) {
        const uint32_t available = NV2A_VSH_SLOTS - s_load_slot;
        const uint32_t slots = count / 4 < available ? count / 4 : available;
        uint32_t (*dst)[4] = &s_program[s_load_slot];
        uint32_t (*const limit)[4] = dst + slots;
#if defined(_M_X64) || defined(__x86_64__)
        /* Both cursors advance by one instruction. Only a source immediately
         * behind the destination can read a word just written in this row. */
        const int forward_overlap = (uintptr_t)dst - (uintptr_t)words < sizeof *dst;
#endif
        count -= slots * 4;
        for (; dst != limit; ++dst, ++s_load_slot, words += 4) {
            uint32_t *instruction = *dst;
#if defined(_M_X64) || defined(__x86_64__)
            const __m128i old_words = _mm_loadu_si128((const __m128i *)instruction);
            const __m128i new_words = _mm_loadu_si128((const __m128i *)words);
            if (_mm_movemask_epi8(_mm_cmpeq_epi32(old_words, new_words)) == 0xFFFF)
                continue;
            if (forward_overlap) {
                for (unsigned i = 0; i < 4; i++)
                    if (instruction[i] != words[i]) instruction[i] = words[i];
            } else {
                _mm_storeu_si128((__m128i *)instruction, new_words);
            }
            mark_program_slot_dirty(s_load_slot);
#else
            int changed = 0;
            for (unsigned i = 0; i < 4; i++) {
                if (instruction[i] != words[i]) {
                    instruction[i] = words[i];
                    changed = 1;
                }
            }
            if (changed) mark_program_slot_dirty(s_load_slot);
#endif
        }
    }
    for (uint32_t i = 0; i < count; ++i) nv2a_vsh_program_word(words[i]);
}

void nv2a_vsh_set_start_slot(uint32_t slot) { s_start_slot = slot; }
void nv2a_vsh_set_cxt_write(uint32_t enable) { s_cxt_write = enable; }
uint32_t nv2a_vsh_cxt_write(void) { return s_cxt_write; }

void nv2a_vsh_set_constant_load(uint32_t index)
{
    s_const_load = index;
    s_const_word = 0;
}

void nv2a_vsh_constant_word(uint32_t word)
{
    if (s_const_load < NV2A_VSH_CONSTANTS)
        memcpy(&s_const[s_const_load][s_const_word], &word, 4);
    if (++s_const_word == 4) {
        s_const_word = 0;
        s_const_load++;
    }
}

/* The load method aligns the cursor before a complete native packet. */
void nv2a_vsh_constant_vectors(const uint32_t *words, uint32_t vectors)
{
    for (; vectors; --vectors, words += 4, ++s_const_load) {
        if (s_const_load < NV2A_VSH_CONSTANTS)
            memcpy(s_const[s_const_load], words, sizeof s_const[0]);
    }
}

void nv2a_vsh_set_constant(uint32_t index, const float v[4])
{
    if (index < NV2A_VSH_CONSTANTS)
        memcpy(s_const[index], v, sizeof s_const[index]);
}

void nv2a_vsh_set_instruction(uint32_t slot, const uint32_t words[4])
{
    if (slot < NV2A_VSH_SLOTS) {
        memcpy(s_program[slot], words, sizeof s_program[slot]);
        nv2a_vsh_decode_instruction(s_program[slot], &s_decoded[slot]);
        s_decoded_dirty[slot]=0;
        s_program_info.valid=0;
    }
}

/* ---- disassembly (RECOMP_VSH_DUMP) --------------------------------------- */

static const char *const k_mac[16] = {
    "nop", "mov", "mul", "add", "mad", "dp3", "dph", "dp4",
    "dst", "min", "max", "slt", "sge", "arl", "mac14", "mac15"
};
static const char *const k_ilu[8] = {
    "nop", "mov", "rcp", "rcc", "rsq", "exp", "log", "lit"
};

static void dis_src(char *b, size_t n, const Nv2aVshInstruction *ins, int which)
{
    static const char sw[] = "xyzw";
    const Nv2aVshSource *src = &ins->source[which];
    if (src->mux == 1)
        snprintf(b, n, "%sR%u", src->neg ? "-" : "", src->reg);
    else if (src->mux == 2)
        snprintf(b, n, "%sv%u", src->neg ? "-" : "", ins->input);
    else
        snprintf(b, n, "%sc[%s%u]", src->neg ? "-" : "",
                 ins->relative ? "a0.x+" : "", ins->constant);
    {
        size_t l = strlen(b);
        if (l + 6 < n)
            snprintf(b + l, n - l, ".%c%c%c%c", sw[src->swizzle[0]],
                     sw[src->swizzle[1]], sw[src->swizzle[2]], sw[src->swizzle[3]]);
    }
}

static void dump_program(uint32_t start)
{
    update_decoded();
    uint32_t s;
    fprintf(stderr, "  [VSH] program at slot %u:\n", start);
    for (s = start; s < NV2A_VSH_SLOTS; s++) {
        const Nv2aVshInstruction *ins = &s_decoded[s];
        char a[40], bb[40], c[40];
        dis_src(a, sizeof a, ins, 0);
        dis_src(bb, sizeof bb, ins, 1);
        dis_src(c, sizeof c, ins, 2);
        fprintf(stderr, "  [VSH] %3u %-4s %-4s A=%s B=%s C=%s  R%u mac%X ilu%X"
                " out%s%u m%X%s%s\n", s,
                k_mac[ins->mac], k_ilu[ins->ilu],
                a, bb, c, ins->temp, ins->mac_mask,
                ins->ilu_mask, ins->out_to_register ? "o" : "c",
                ins->out_address, ins->out_mask,
                ins->out_from_ilu ? " ilu" : " mac",
                ins->final ? " FINAL" : "");
        fprintf(stderr, "  [VSH] words %08X %08X %08X %08X\n",
                s_program[s][0], s_program[s][1], s_program[s][2], s_program[s][3]);
        if (ins->final)
            break;
    }
    fflush(stderr);
}

const float *nv2a_vsh_constant(uint32_t index)
{
    return s_const[index < NV2A_VSH_CONSTANTS ? index : 0];
}

void nv2a_vsh_constant_component(uint32_t index, uint32_t comp, uint32_t word)
{
    if (index < NV2A_VSH_CONSTANTS && comp < 4)
        memcpy(&s_const[index][comp], &word, 4);
}

/* ---- execution ----------------------------------------------------------- */

typedef struct { float v[4]; } vec4;

static vec4 read_src(const Nv2aVshInstruction *ins, int which,
                     const float in[NV2A_VSH_INPUTS][4],
                     const vec4 *temp, const vec4 *opos, int a0)
{
    const Nv2aVshSource *src = &ins->source[which];
    const float *s;
    vec4 r;
    if (src->mux == 1)
        s = src->reg == 12 ? opos->v : (src->reg < 12 ? temp[src->reg].v : temp[0].v);
    else if (src->mux == 2)
        s = in[ins->input];
    else {
        int ci = (int)ins->constant;
        if (ins->relative) ci += a0;
        if (ci < 0 || ci >= NV2A_VSH_CONSTANTS) ci = 0;
        s = s_const[ci];
    }
    r.v[0] = s[src->swizzle[0]]; r.v[1] = s[src->swizzle[1]];
    r.v[2] = s[src->swizzle[2]]; r.v[3] = s[src->swizzle[3]];
    if (src->neg) {
        r.v[0] = -r.v[0]; r.v[1] = -r.v[1];
        r.v[2] = -r.v[2]; r.v[3] = -r.v[3];
    }
    return r;
}

static void write_masked(float *dst, const vec4 *src, uint32_t mask)
{
    if (mask & 8) dst[0] = src->v[0];
    if (mask & 4) dst[1] = src->v[1];
    if (mask & 2) dst[2] = src->v[2];
    if (mask & 1) dst[3] = src->v[3];
}

static vec4 splat(float f)
{
    vec4 r;
    r.v[0] = r.v[1] = r.v[2] = r.v[3] = f;
    return r;
}

static vec4 run_mac(uint32_t op, vec4 a, vec4 b, vec4 c, int *a0)
{
    vec4 r = a;
    int i;

    switch (op) {
    case 1: break;                                            /* mov */
    case 2: for (i = 0; i < 4; i++) r.v[i] = a.v[i] * b.v[i]; break;
    case 3: for (i = 0; i < 4; i++) r.v[i] = a.v[i] + c.v[i]; break;
    case 4: for (i = 0; i < 4; i++) r.v[i] = a.v[i] * b.v[i] + c.v[i]; break;
    case 5: r = splat(a.v[0]*b.v[0] + a.v[1]*b.v[1] + a.v[2]*b.v[2]); break;
    case 6: r = splat(a.v[0]*b.v[0] + a.v[1]*b.v[1] + a.v[2]*b.v[2]
                      + b.v[3]); break;                        /* dph */
    case 7: r = splat(a.v[0]*b.v[0] + a.v[1]*b.v[1] + a.v[2]*b.v[2]
                      + a.v[3]*b.v[3]); break;
    case 8: r.v[0] = 1.0f; r.v[1] = a.v[1] * b.v[1];            /* dst */
            r.v[2] = a.v[2]; r.v[3] = b.v[3]; break;
    case 9: for (i = 0; i < 4; i++) r.v[i] = a.v[i] < b.v[i] ? a.v[i] : b.v[i]; break;
    case 10: for (i = 0; i < 4; i++) r.v[i] = a.v[i] >= b.v[i] ? a.v[i] : b.v[i]; break;
    case 11: for (i = 0; i < 4; i++) r.v[i] = a.v[i] < b.v[i] ? 1.0f : 0.0f; break;
    case 12: for (i = 0; i < 4; i++) r.v[i] = a.v[i] >= b.v[i] ? 1.0f : 0.0f; break;
    case 13: *a0 = (int)floorf(a.v[0] + 0.001f); break;         /* arl */
    default: break;
    }
    return r;
}

/* NV2A bounds reciprocal-clamped instructions and the final output W to
 * signed [2^-64, 2^64]. Keep RCP itself unbounded; raster interpolation
 * consumes the hardware-bounded output rather than a substituted input W. */
static float clamp_away_zero_inf(float value)
{
    const float lower = 5.42101086242752217e-20f;
    const float upper = 18446744073709551616.0f;
    float magnitude = fabsf(value);
    if (magnitude < lower) return copysignf(lower, value);
    if (magnitude > upper) return copysignf(upper, value);
    return value;
}

static vec4 run_ilu(uint32_t op, vec4 c)
{
    float x = c.v[0];
    vec4 r = c;

    switch (op) {
    case 1: break;                                            /* mov */
    case 2: r = splat(1.0f / x); break;                        /* rcp */
    case 3: {                                                  /* rcc */
        r = splat(clamp_away_zero_inf(1.0f / x));
        break;
    }
    case 4: r = splat(1.0f / sqrtf(fabsf(x))); break;           /* rsq */
    case 5: {                                                  /* exp */
        float fl = floorf(x);
        r.v[0] = exp2f(fl); r.v[1] = x - fl; r.v[2] = exp2f(x); r.v[3] = 1.0f;
        break;
    }
    case 6: {                                                  /* log */
        float ax = fabsf(x);
        if (ax == 0.0f) {
            r.v[0] = r.v[2] = -INFINITY; r.v[1] = 1.0f;
        } else {
            float e = floorf(log2f(ax));
            r.v[0] = e; r.v[1] = ax / exp2f(e); r.v[2] = log2f(ax);
        }
        r.v[3] = 1.0f;
        break;
    }
    case 7: {                                                  /* lit */
        float nl = c.v[0] > 0.0f ? c.v[0] : 0.0f;
        float nh = c.v[1] > 0.0f ? c.v[1] : 0.0f;
        float p = c.v[3] < -127.9961f ? -127.9961f
                : (c.v[3] > 127.9961f ? 127.9961f : c.v[3]);
        r.v[0] = 1.0f; r.v[1] = nl;
        r.v[2] = c.v[0] > 0.0f ? powf(nh, p) : 0.0f; r.v[3] = 1.0f;
        break;
    }
    default: break;
    }
    return r;
}

int nv2a_vsh_run(const float in[NV2A_VSH_INPUTS][4], Nv2aVshOutput *out)
{
    update_decoded();
    static int dump = -1;
    static uint32_t dumped[16];
    static int ndumped;
    vec4 temp[12], opos;
    float outregs[13][4];
    int a0 = 0;
    uint32_t s;

    if (dump < 0)
        dump = getenv("RECOMP_VSH_DUMP") != NULL;
    if (dump && ndumped < 16) {
        /* By content: titles reload different programs into the same slot. */
        uint32_t h = 2166136261u, t;
        int i, seen = 0;
        for (t = s_start_slot; t < NV2A_VSH_SLOTS; t++) {
            for (i = 0; i < 4; i++)
                h = (h ^ s_program[t][i]) * 16777619u;
            if (s_decoded[t].final)
                break;
        }
        for (i = 0; i < ndumped; i++)
            if (dumped[i] == h) seen = 1;
        if (!seen) {
            dumped[ndumped++] = h;
            dump_program(s_start_slot);
        }
    }

    memset(temp, 0, sizeof temp);
    memset(&opos, 0, sizeof opos);
    memset(outregs, 0, sizeof outregs);
    outregs[3][3] = outregs[4][3] = 1.0f;      /* colours default opaque */
    /* Unwritten texture coordinates are (0,0,0,1), as xemu initialises them:
     * a projective stage divides by q, and q = 0 would put every texel of an
     * unwritten stage at infinity. */
    outregs[9][3] = outregs[10][3] = outregs[11][3] = outregs[12][3] = 1.0f;

    for (s = s_start_slot; s < NV2A_VSH_SLOTS; s++) {
        const Nv2aVshInstruction *ins = &s_decoded[s];
        uint32_t mac = ins->mac, ilu = ins->ilu;
        uint32_t mac_mask = ins->mac_mask, ilu_mask = ins->ilu_mask;
        uint32_t tdst = ins->temp;
        uint32_t omask = ins->out_mask, oaddr = ins->out_address;
        vec4 a = {{0}}, b = {{0}}, c = {{0}};
        if (ins->sources_used & 1) a = read_src(ins, 0, in, temp, &opos, a0);
        if (ins->sources_used & 2) b = read_src(ins, 1, in, temp, &opos, a0);
        if (ins->sources_used & 4) c = read_src(ins, 2, in, temp, &opos, a0);
        vec4 mres = {{0, 0, 0, 0}}, ires = {{0, 0, 0, 0}};

        if (mac)
            mres = run_mac(mac, a, b, c, &a0);
        if (ilu)
            ires = run_ilu(ilu, c);

        if (mac && mac != 13 && mac_mask) {
            float *d = tdst == 12 ? opos.v : (tdst < 12 ? temp[tdst].v : NULL);
            if (d) write_masked(d, &mres, mac_mask);
        }
        if (ilu && ilu_mask) {
            /* Paired with any MAC op, the ILU can only write R1 -- even when
             * the MAC half writes no temp at all. The D3D epilogue is exactly
             * that: `mul o[0].xyz` beside `rcc R1.x`, then `mad` with R1.x.
             * Sending the rcc to the temp field (R7 there) left R1.x at 0 and
             * put every vertex of every 3D batch at c[59]. */
            uint32_t it = mac ? 1u : tdst;
            float *d = it == 12 ? opos.v : (it < 12 ? temp[it].v : NULL);
            if (d) write_masked(d, &ires, ilu_mask);
        }
        if (omask) {
            const vec4 *src = ins->out_from_ilu ? &ires : &mres;
            if (!ins->out_to_register) {                  /* to c[] */
                if (s_cxt_write && oaddr < NV2A_VSH_CONSTANTS)
                    write_masked(s_const[oaddr], src, omask);
            } else if (oaddr == 0) {
                write_masked(opos.v, src, omask);
            } else if (oaddr < 13) {
                write_masked(outregs[oaddr], src, omask);
            }
        }
        if (ins->final) {
            memcpy(out->pos, opos.v, sizeof out->pos);
            out->pos[3] = clamp_away_zero_inf(out->pos[3]);
            memcpy(out->d0, outregs[3], sizeof out->d0);
            memcpy(out->d1, outregs[4], sizeof out->d1);
            memcpy(out->b0, outregs[7], sizeof out->b0);
            memcpy(out->b1, outregs[8], sizeof out->b1);
            memcpy(out->fog, outregs[5], sizeof out->fog);
            out->point_size=outregs[6][0];
            memcpy(out->tex[0], outregs[9], sizeof out->tex[0]);
            memcpy(out->tex[1], outregs[10], sizeof out->tex[1]);
            memcpy(out->tex[2], outregs[11], sizeof out->tex[2]);
            memcpy(out->tex[3], outregs[12], sizeof out->tex[3]);
            return 1;
        }
    }
    return 0;
}


/* Fixed inputs use the same uploaded XF/LT authority as the native fixed
 * consumer. This feeds the original software output/raster path. */
static float fixed_dot3(const float *a,const float *b) { return a[0]*b[0]+a[1]*b[1]+a[2]*b[2]; }
static void fixed_normalize(float *v) {
    float length=sqrtf(fixed_dot3(v,v));
    if(length)for(unsigned c=0;c<3;c++)v[c]/=length;
}
static void fixed_transform(const float *p,unsigned base,float *result) {
    for(unsigned c=0;c<4;c++)result[c]=p[0]*s_const[base+c][0]+p[1]*s_const[base+c][1]+p[2]*s_const[base+c][2]+p[3]*s_const[base+c][3];
}
static float fixed_saturate(float value) { return fminf(1,fmaxf(0,value)); }
static float fixed_rational(float x,const float *k,float ceiling) {
    if(x<=-k[0])return 0;
    float denominator=k[1]*x+k[2];
    if(denominator==0)return ceiling;
    if(denominator<0)return 0;
    return fminf(ceiling,fmaxf(0,(x+k[0])/denominator));
}
static void fixed_lt(const uint32_t *source,float *result) { memcpy(result,source,16); }
static const float *fixed_source(unsigned binding,const float *material,const float in[NV2A_VSH_INPUTS][4]) {
    return binding==0?material:in[binding==1?3:4];
}
int nv2a_vsh_fixed_run(const float in[NV2A_VSH_INPUTS][4],const struct PGRAPHState *pg,Nv2aVshOutput *out) {
    uint32_t control=pg->regs[NV_PGRAPH_CSV0_C],mode=pg->regs[NV_PGRAPH_CSV0_D];
    unsigned skin=(mode&NV_PGRAPH_CSV0_D_SKIN)>>26;
    float eye[4],normal[4],normal_input[4]={in[2][0],in[2][1],in[2][2],0};
    if(skin>6)return 0;
    memset(out,0,sizeof *out);
    fixed_transform(in[0],8,eye);fixed_transform(normal_input,12,normal);
    if(skin) {
        unsigned count=(skin+3)/2;float remaining=1;
        memset(eye,0,sizeof eye);memset(normal,0,sizeof normal);
        for(unsigned bone=0;bone<count;bone++) {
            float weight=(skin&1) && bone==count-1?remaining:in[1][bone],position[4],n[4];remaining-=weight;
            fixed_transform(in[0],8+bone*8,position);fixed_transform(normal_input,12+bone*8,n);
            for(unsigned c=0;c<4;c++){eye[c]+=position[c]*weight;normal[c]+=n[c]*weight;}
        }
    }
    if(control&NV_PGRAPH_CSV0_C_NORMALIZATION_ENABLE)fixed_normalize(normal);
    memcpy(out->d0,in[3],16);memcpy(out->d1,in[4],16);memcpy(out->b0,in[7],16);memcpy(out->b1,in[8],16);
    int lighting=(control&NV_PGRAPH_CSV0_C_LIGHTING)!=0,two_side=(control&NV_PGRAPH_CSV0_C_LIGHT_TWO_SIDE_ENABLE)!=0;
    if(lighting) {
        float to_eye[3]={0};
        if(control&NV_PGRAPH_CSV0_C_LOCALEYE) {
            for(unsigned c=0;c<3;c++)to_eye[c]=s_const[56][c]/s_const[56][3]-eye[c]/eye[3];
            fixed_normalize(to_eye);
        }
        for(unsigned face=0;face<(two_side?2u:1u);face++) {
            unsigned src[4];float scene[4],emission[4],n[3],*diffuse=face?out->b0:out->d0,*specular=face?out->b1:out->d1;
            for(unsigned c=0;c<4;c++)src[c]=face?(pg->back_material_sources>>(c*2))&3u:(control>>(25-c*2))&3u;
            fixed_lt(pg->ltctxa[face?NV_IGRAPH_XF_LTCTXA_BR_AMB:NV_IGRAPH_XF_LTCTXA_FR_AMB],scene);
            fixed_lt(pg->ltctxa[face?NV_IGRAPH_XF_LTCTXA_BCM_COL:NV_IGRAPH_XF_LTCTXA_CM_COL],emission);
            const float *emissive=fixed_source(src[0],scene,in),*ambient=fixed_source(src[1],scene,in);
            for(unsigned c=0;c<3;c++) {
                n[c]=face?-normal[c]:normal[c];
                diffuse[c]=src[0]==0 || src[1]==0 ? scene[c] : emissive[c]+ambient[c]*emission[c];
                if(src[0]==0 && src[1]!=0)diffuse[c]+=ambient[c]*emission[c];
                else if(src[0]!=0 && src[1]==0)diffuse[c]+=emissive[c]*emission[c];
                specular[c]=0;
            }
            diffuse[3]=src[2]==0?(face?pg->back_material_alpha:pg->material_alpha):in[src[2]==1?3:4][3];specular[3]=in[4][3];
            for(unsigned light=0;light<8;light++) {
                unsigned type=(mode>>(light*2))&3u;if(!type)continue;
                float vp[3],half[3],ndh,attenuation=1;
                if(type==1) {
                    memcpy(vp,pg->light_infinite_direction[light],12);fixed_normalize(vp);
                    if(control&NV_PGRAPH_CSV0_C_LOCALEYE) {for(unsigned c=0;c<3;c++)half[c]=vp[c]+to_eye[c];}
                    else memcpy(half,pg->light_infinite_half_vector[light],12);
                } else {
                    for(unsigned c=0;c<3;c++)vp[c]=pg->light_local_position[light][c]-eye[c]/eye[3];
                    float distance=sqrtf(fixed_dot3(vp,vp)),range;memcpy(&range,pg->ltc1[NV_IGRAPH_XF_LTC1_r0+light],4);
                    if(distance>range)continue;
                    fixed_normalize(vp);const float *a=pg->light_local_attenuation[light];attenuation=1/(a[0]+a[1]*distance+a[2]*distance*distance);
                    for(unsigned c=0;c<3;c++)half[c]=vp[c]+to_eye[c];
                }
                if(type==3) {
                    float direction[4],falloff[4];fixed_lt(pg->ltctxa[NV_IGRAPH_XF_LTCTXA_L0_SPT+light*2],direction);fixed_lt(pg->ltctxa[NV_IGRAPH_XF_LTCTXA_L0_K+light*2],falloff);
                    float spot=fixed_dot3(direction,vp)+direction[3];attenuation*=spot<=0?0:spot>=1?1:fixed_rational(spot,falloff,1);
                }
                float ndv=fmaxf(0,fixed_dot3(n,vp));ndh=fmaxf(0,fixed_dot3(n,half));
                const float *coeff=face?pg->back_specular_params:pg->specular_params;float pf=0;
                if(ndv>0) {
                    if(type==1 && !(control&NV_PGRAPH_CSV0_C_LOCALEYE))pf=fixed_rational(ndh,coeff,10000);
                    else {
                        float raw=fixed_dot3(n,half),ss=raw*raw,hd=fixed_dot3(half,half);
                        float numerator=ss+hd*coeff[3],denominator=ss*coeff[4]+hd*coeff[5];
                        if(raw>=0 && numerator>0)pf=denominator==0?10000:denominator<0?0:fminf(10000,numerator/denominator);
                    }
                }
                float amb[4],dif[4],spec[4],one[4]={1,1,1,1};unsigned base=(face?NV_IGRAPH_XF_LTCTXB_L0_BAMB:NV_IGRAPH_XF_LTCTXB_L0_AMB)+light*6;
                fixed_lt(pg->ltctxb[base],amb);fixed_lt(pg->ltctxb[base+1],dif);fixed_lt(pg->ltctxb[base+2],spec);
                const float *a=fixed_source(src[1],one,in),*d=fixed_source(src[2],one,in),*s=fixed_source(src[3],one,in);
                for(unsigned c=0;c<3;c++){diffuse[c]+=a[c]*amb[c]*attenuation+d[c]*dif[c]*attenuation*ndv;specular[c]+=s[c]*spec[c]*attenuation*pf;}
            }
        }
    }
    if(!(control&NV_PGRAPH_CSV0_C_SPECULAR_ENABLE)) {
        memset(out->d1,0,16);memset(out->b1,0,16);out->d1[3]=out->b1[3]=1;
    } else {
        if(!(control&NV_PGRAPH_CSV0_C_SEPARATE_SPECULAR)) {
            if(lighting)for(unsigned c=0;c<3;c++){out->d0[c]+=out->d1[c];out->b0[c]+=out->b1[c];}
            memcpy(out->d1,in[4],16);memcpy(out->b1,in[lighting?4:8],16);
        }
        if(!(control&NV_PGRAPH_CSV0_C_ALPHA_FROM_MATERIAL_SPECULAR))out->d1[3]=out->b1[3]=1;
    }
    if(!lighting && two_side){memset(out->b0,0,16);memset(out->b1,0,16);out->b0[3]=out->b1[3]=1;}
    for(unsigned c=0;c<4;c++){out->d0[c]=fixed_saturate(out->d0[c]);out->d1[c]=fixed_saturate(out->d1[c]);out->b0[c]=fixed_saturate(out->b0[c]);out->b1[c]=fixed_saturate(out->b1[c]);}
    float p[4];fixed_transform(skin?eye:in[0],0,p);p[3]=clamp_away_zero_inf(p[3]);
    out->pos[0]=p[0]/p[3]+s_const[59][0];out->pos[1]=p[1]/p[3]+s_const[59][1];out->pos[2]=p[2]/p[3];out->pos[3]=p[3];
    out->point_size=fmaxf(1,pg->regs[NV_PGRAPH_POINTSIZE]/8.0f);
    if(mode&NV_PGRAPH_CSV0_D_POINTPARAMSENABLE) {
        float distance=sqrtf(fixed_dot3(eye,eye));const float *params=pg->point_params;
        float minimum=fminf(params[7],63.875f),maximum=fminf(params[3]+minimum,63.875f);
        float size=(1/sqrtf(params[0]+params[1]*distance+params[2]*distance*distance)+params[6])*params[3]+params[7];
        out->point_size=fminf(fmaxf(size,minimum),maximum);
    }
    unsigned fog=(mode&NV_PGRAPH_CSV0_D_FOGGENMODE)>>22;out->fog[0]=in[5][0];
    if(fog==0)out->fog[0]=fixed_saturate(in[4][3]);
    else if(fog==1)out->fog[0]=sqrtf(fixed_dot3(eye,eye));
    else if(fog==2 || fog==3){out->fog[0]=fixed_dot3(s_const[57],eye)+s_const[57][3];if(fog==3)out->fog[0]=fabsf(out->fog[0]);}
    else if(fog!=NV_PGRAPH_CSV0_D_FOGGENMODE_FOG_X)return 0;
    float texgen_reflection[3],texgen_sphere_denominator=0;
    int texgen_reflection_ready=0,texgen_sphere_ready=0;
    for(unsigned stage=0;stage<4;stage++) {
        float tex[4];memcpy(tex,in[9+stage],16);uint32_t state=pg->regs[stage<2?NV_PGRAPH_CSV1_A:NV_PGRAPH_CSV1_B];
        for(unsigned c=0;c<4;c++) {
            unsigned gen=(state>>(4+c*3+(stage%2)*16))&7u;
            if(gen==4 && c<3) {tex[c]=normal[c];continue;}
            if((gen==5 && c<3) || (gen==3 && c<2)) {
                if(!texgen_reflection_ready) {
                    float u[4]={0,0,1,0};
                    if(!(mode&NV_PGRAPH_CSV0_D_TEXGEN_REF)){memcpy(u,eye,12);fixed_normalize(u);}
                    float dot=fixed_dot3(u,normal);
                    for(unsigned j=0;j<3;j++)texgen_reflection[j]=u[j]-2*dot*normal[j];
                    texgen_reflection_ready=1;
                }
                tex[c]=texgen_reflection[c];
                if(gen==3) {
                    if(!texgen_sphere_ready) {
                        float shifted[3]={texgen_reflection[0],texgen_reflection[1],texgen_reflection[2]+1};
                        texgen_sphere_denominator=2*sqrtf(fixed_dot3(shifted,shifted));
                        texgen_sphere_ready=1;
                    }
                    tex[c]=tex[c]/texgen_sphere_denominator+.5f;
                }
                continue;
            }
            if(gen>2)return 0;
            if(gen) {const float *input=gen==1?eye:in[0],*plane=s_const[64+stage*8+c];tex[c]=input[0]*plane[0]+input[1]*plane[1]+input[2]*plane[2]+input[3]*plane[3];}
        }
        if(pg->texture_matrix_enable[stage])fixed_transform(tex,68+stage*8,out->tex[stage]);else memcpy(out->tex[stage],tex,16);
    }
    return 1;
}
