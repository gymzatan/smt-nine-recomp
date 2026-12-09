#ifndef RECOMP_FPU_STATE_H
#define RECOMP_FPU_STATE_H
#include <stdint.h>
#include <string.h>
#include <math.h>
typedef struct RecompFpMetadata {
    uint32_t instruction_pointer;
    uint16_t opcode, code_selector;
    uint32_t data_pointer;
    uint16_t data_selector;
} RecompFpMetadata;
#define g_fp_instruction_pointer (g_fp_metadata.instruction_pointer)
#define g_fp_opcode (g_fp_metadata.opcode)
#define g_fp_code_selector (g_fp_metadata.code_selector)
#define g_fp_data_pointer (g_fp_metadata.data_pointer)
#define g_fp_data_selector (g_fp_metadata.data_selector)
/* Encode the existing double-backed x87 value as an architectural 80-bit
 * register. Byte copies permit the unaligned save buffers used by the CRT. */
static inline void recomp_fp80_store(void *destination, double value) {
    uint64_t bits, significand; uint16_t exponent;
    unsigned raw_exp; int shift=0;
    memcpy(&bits,&value,8); raw_exp=(unsigned)((bits>>52)&0x7ffu);
    significand=bits&UINT64_C(0xfffffffffffff);
    if(raw_exp==0x7ffu) {
        exponent=0x7fffu; significand=(significand<<11)|UINT64_C(0x8000000000000000);
    } else if(raw_exp) {
        exponent=(uint16_t)(raw_exp+15360u);
        significand=(significand|UINT64_C(0x10000000000000))<<11;
    } else if(significand) {
        while(!(significand&UINT64_C(0x10000000000000))) {significand<<=1; ++shift;}
        exponent=(uint16_t)(15361-shift); significand<<=11;
    } else exponent=0;
    exponent|=(uint16_t)((bits>>48)&0x8000u);
    memcpy(destination,&significand,8); memcpy((uint8_t*)destination+8,&exponent,2);
}
/* Synchronizing aliases must not change architectural tags (FLDENV/FNINIT). */
static inline void recomp_fp_sync_slots(uint8_t *dirty,const double stack[8],uint8_t raw[8][10],
                                       uint64_t *const mm[8],unsigned mask) {
    unsigned pending=*dirty & mask;
    for(unsigned i=0;pending;i++,pending>>=1)if(pending&1u) {
        recomp_fp80_store(raw[i],stack[i]);memcpy(mm[i],raw[i],8);
        *dirty&=(uint8_t)~(1u<<i);
    }
}
static __forceinline uint64_t recomp_fp80_special_bits(uint64_t significand,uint16_t exponent) {
    uint64_t bits=UINT64_C(0x7ff0000000000000)|((significand&UINT64_C(0x7fffffffffffffff))>>11);
    if(((significand&UINT64_C(0x7fffffffffffffff))-UINT64_C(1))<UINT64_C(2047))bits|=1;
    bits|=(uint64_t)(exponent&0x8000u)<<48;
    return bits;
}
static __forceinline double recomp_fp80_special(uint64_t significand,uint16_t exponent) {
    const uint64_t bits = recomp_fp80_special_bits(significand, exponent);
    double value;
    memcpy(&value, &bits, sizeof value);
    return value;
}
/* State encoders compare binary64 bits without moving exact values through an FP register. */
static __forceinline uint64_t recomp_fp80_bits(const void *source) {
    uint64_t significand; uint16_t exponent;
    memcpy(&significand,source,8);memcpy(&exponent,(const uint8_t*)source+8,2);
    const unsigned raw_exponent = exponent & 0x7fffu;
    if (raw_exponent == 0x7fffu)
        return recomp_fp80_special_bits(significand, exponent);

    const unsigned binary64_exponent = raw_exponent - 15360u;
    if (binary64_exponent - 1u < 0x7feu &&
        (significand & UINT64_C(0x80000000000007ff)) == UINT64_C(0x8000000000000000)) {
        /* These finite normal values are already exactly representable in
         * binary64. Exponent scaling cannot round or raise an FP exception. */
        return ((uint64_t)(exponent & 0x8000u) << 48) |
               ((uint64_t)binary64_exponent << 52) |
               ((significand & UINT64_C(0x7fffffffffffffff)) >> 11);
    }
    if (!raw_exponent && !significand)
        return (uint64_t)(exponent & 0x8000u) << 48;

    double value = ldexp((double)significand, (raw_exponent ? (int)raw_exponent : 1) - 16383 - 63);
    if (exponent & 0x8000u)
        value = -value;
    uint64_t bits;
    memcpy(&bits, &value, sizeof bits);
    return bits;
}
static inline double recomp_fp80_load(const void *source) {
    const uint64_t bits = recomp_fp80_bits(source);
    double value;
    memcpy(&value, &bits, sizeof value);
    return value;
}

/* A value view of the one runtime state, used by guest save instructions and
 * kernel exception CONTEXT serialization. Stack indices are physical. */
typedef struct RecompFpuState {
    double stack[8];
    uint64_t mm[8];uint8_t raw[8][10];
    uint16_t control,status,tag,opcode,code_selector,data_selector;
    uint32_t instruction_pointer,data_pointer,mxcsr;
    uint8_t xmm[8][16];
} RecompFpuState;
static __forceinline unsigned recomp_fp_tag(double value) {
    uint64_t bits;memcpy(&bits,&value,8);
    if(!(bits&UINT64_C(0x7fffffffffffffff)))return 1;
    if((bits&UINT64_C(0x7ff0000000000000))==UINT64_C(0x7ff0000000000000))return 2;
    /* Double denormals normalize when loaded into the extended register. */
    return 0;
}
/* Tags describe physical x87 slots independently of the double/raw aliases.
 * Values 0..3 are architectural tags; 4 defers classification until observed. */
#if defined(_MSC_VER)
#  define RECOMP_FP_TAG_TLS __declspec(thread)
#elif defined(__GNUC__) || defined(__clang__)
#  define RECOMP_FP_TAG_TLS __thread
#else
#  define RECOMP_FP_TAG_TLS _Thread_local
#endif
extern RECOMP_FP_TAG_TLS double g_fp_stack[8];
extern RECOMP_FP_TAG_TLS uint8_t recomp_fp_live_tags[8];
#undef RECOMP_FP_TAG_TLS

static __forceinline void recomp_fp_set_tag(unsigned slot, unsigned tag) {
    recomp_fp_live_tags[slot & 7u] = (uint8_t)tag;
}
static __forceinline unsigned recomp_fp_tags_peek(unsigned slot) {
    return recomp_fp_live_tags[slot & 7u];
}
static __forceinline int recomp_fp_tag_is_empty(unsigned slot) {
    return recomp_fp_live_tags[slot & 7u] == 3u;
}
static __forceinline unsigned recomp_fp_tag_slot(unsigned slot) {
    slot &= 7u;
    unsigned tag = recomp_fp_live_tags[slot];
    if (tag == 4u) {
        tag = recomp_fp_tag(g_fp_stack[slot]);
        recomp_fp_live_tags[slot] = (uint8_t)tag;
    }
    return tag;
}
static __forceinline uint16_t recomp_fp_tags_get_word(void) {
    unsigned word = 0;
    for (unsigned slot = 0; slot < 8; ++slot)
        word |= recomp_fp_tag_slot(slot) << (slot * 2);
    return (uint16_t)word;
}
static __forceinline void recomp_fp_tags_set_word(uint16_t word) {
    for (unsigned slot = 0; slot < 8; ++slot)
        recomp_fp_live_tags[slot] = (uint8_t)((word >> (slot * 2)) & 3u);
}

static inline unsigned recomp_fp_raw_tag(const void *value) {
    const uint8_t *p=(const uint8_t*)value;uint64_t significand;uint16_t exponent;
    memcpy(&significand,p,8);memcpy(&exponent,p+8,2);exponent&=0x7fffu;
    if(!exponent && !significand)return 1;
    return !exponent || exponent==0x7fffu || !(significand>>63)?2:0;
}
static inline int recomp_fp_value_changed(const RecompFpuState *s,unsigned slot) {
    uint64_t bits;
    memcpy(&bits, &s->stack[slot], sizeof bits);
    return recomp_fp80_bits(s->raw[slot]) != bits;
}
static inline uint16_t recomp_fp_tags(const RecompFpuState *s) {
    uint16_t tag=s->tag;
    for(unsigned i=0;i<8;i++)if(((tag>>(2*i))&3u)!=3 && recomp_fp_value_changed(s,i))
        tag=(uint16_t)((tag&~(3u<<(2*i)))|(recomp_fp_tag(s->stack[i])<<(2*i)));
    return tag;
}
static inline void recomp_fp_put16(uint8_t *p,uint16_t v) {memcpy(p,&v,2);}
static inline void recomp_fp_put32(uint8_t *p,uint32_t v) {memcpy(p,&v,4);}
static inline uint16_t recomp_fp_get16(const uint8_t *p) {uint16_t v;memcpy(&v,p,2);return v;}
static inline uint32_t recomp_fp_get32(const uint8_t *p) {uint32_t v;memcpy(&v,p,4);return v;}
/* The x87 exposes bit 6 set and reserved bits 7 and 13..15 clear,
 * including when a checkpoint contains the raw word given to FLDCW. */
static inline uint16_t recomp_fp_control_readout(uint16_t raw) {
    return (uint16_t)((raw & 0x1f3fu) | 0x0040u);
}
static inline void recomp_fp_write_environment(void *destination,const RecompFpuState *s,int narrow,uint16_t tags) {
    uint8_t *p=(uint8_t*)destination;
    memset(p,0,narrow?14:28);
    recomp_fp_put16(p,recomp_fp_control_readout(s->control));recomp_fp_put16(p+(narrow?2:4),s->status);
    recomp_fp_put16(p+(narrow?4:8),tags);
    if(narrow) {
        recomp_fp_put16(p+6,(uint16_t)s->instruction_pointer);recomp_fp_put16(p+8,s->code_selector);
        recomp_fp_put16(p+10,(uint16_t)s->data_pointer);recomp_fp_put16(p+12,s->data_selector);
    } else {
        recomp_fp_put32(p+12,s->instruction_pointer);recomp_fp_put16(p+16,s->code_selector);
        recomp_fp_put16(p+18,s->opcode&0x7ffu);recomp_fp_put32(p+20,s->data_pointer);recomp_fp_put16(p+24,s->data_selector);
    }
}
static inline void recomp_fp_save_environment(void *destination,const RecompFpuState *s,int narrow) {
    recomp_fp_write_environment(destination,s,narrow,recomp_fp_tags(s));
}
static inline void recomp_fp_load_environment(const void *source,RecompFpuState *s,int narrow) {
    const uint8_t *p=(const uint8_t*)source;
    s->control=recomp_fp_get16(p);s->status=recomp_fp_get16(p+(narrow?2:4));s->tag=recomp_fp_get16(p+(narrow?4:8));
    if(narrow) {
        s->instruction_pointer=recomp_fp_get16(p+6);s->code_selector=recomp_fp_get16(p+8);
        s->data_pointer=recomp_fp_get16(p+10);s->data_selector=recomp_fp_get16(p+12);
    } else {
        s->instruction_pointer=recomp_fp_get32(p+12);s->code_selector=recomp_fp_get16(p+16);
        s->opcode=recomp_fp_get16(p+18)&0x7ffu;s->data_pointer=recomp_fp_get32(p+20);s->data_selector=recomp_fp_get16(p+24);
    }
}
static inline int recomp_fp_register_store(void *p,const RecompFpuState *s,unsigned slot) {
    const int changed=recomp_fp_value_changed(s,slot);
    if(changed)recomp_fp80_store(p,s->stack[slot]);
    else memcpy(p,s->raw[slot],10);
    return changed;
}
static inline void recomp_fp_register_load(const void *p,RecompFpuState *s,unsigned slot) {
    memcpy(s->raw[slot],p,10);s->stack[slot]=recomp_fp80_load(p);memcpy(&s->mm[slot],p,8);
}
static inline void recomp_fp_save_legacy(void *destination,const RecompFpuState *s,int narrow) {
    uint8_t *p=(uint8_t*)destination;unsigned top=(s->status>>11)&7u;
    recomp_fp_save_environment(p,s,narrow);p+=narrow?14:28;
    for(unsigned i=0;i<8;i++)recomp_fp_register_store(p+10*i,s,(top+i)&7u);
}
static inline void recomp_fp_load_legacy(const void *source,RecompFpuState *s,int narrow) {
    const uint8_t *p=(const uint8_t*)source;recomp_fp_load_environment(p,s,narrow);
    unsigned top=(s->status>>11)&7u;p+=narrow?14:28;
    for(unsigned i=0;i<8;i++)recomp_fp_register_load(p+10*i,s,(top+i)&7u);
}
static inline void recomp_fp_write_extended_header(uint8_t *p,const RecompFpuState *s,uint16_t control) {
    recomp_fp_put16(p,control);recomp_fp_put16(p+2,s->status);p[5]=0;
    recomp_fp_put16(p+6,s->opcode&0x7ffu);recomp_fp_put32(p+8,s->instruction_pointer);
    recomp_fp_put32(p+12,s->code_selector);recomp_fp_put32(p+16,s->data_pointer);recomp_fp_put32(p+20,s->data_selector);
    recomp_fp_put32(p+24,s->mxcsr);recomp_fp_put32(p+28,0xffbfu);
}
static inline void recomp_fp_save_extended_images(void *destination,void *environment,const RecompFpuState *s) {
    uint8_t *p=(uint8_t*)destination;
    const unsigned top=(s->status>>11)&7u;
    const uint16_t control=recomp_fp_control_readout(s->control);
    uint16_t tags=s->tag;
    memset(p,0,512);
    recomp_fp_write_extended_header(p,s,environment ? (uint16_t)(control|0x3fu) : control);
    /* FXSAVE needs one occupied bit per physical slot, independent of TOP. */
    unsigned occupied = ~(tags & (tags >> 1)) & 0x5555u;
    occupied = (occupied | (occupied >> 1)) & 0x3333u;
    occupied = (occupied | (occupied >> 2)) & 0x0f0fu;
    p[4] = (uint8_t)(occupied | (occupied >> 4));
    for(unsigned i=0;i<8;i++) {
        const unsigned slot=(top+i)&7u;
        const unsigned shift=2*slot;
        const int changed=recomp_fp_register_store(p+32+16*i,s,slot);
        if(environment && changed && ((s->tag>>shift)&3u)!=3u)
            tags=(uint16_t)((tags&~(3u<<shift))|(recomp_fp_tag(s->stack[slot])<<shift));
    }
    memcpy(p+160,s->xmm,sizeof s->xmm);
    if(environment)recomp_fp_write_environment(environment,s,0,tags);
}
static inline void recomp_fp_save_extended(void *destination,const RecompFpuState *s) {
    recomp_fp_save_extended_images(destination,0,s);
}
static inline unsigned recomp_fp_extended_slot_tag(const uint8_t *p,unsigned logical,unsigned physical) {
    return (p[4]&(1u<<physical)) ? recomp_fp_raw_tag(p+32+16*logical) : 3u;
}
static inline void recomp_fp_load_extended(const void *source,RecompFpuState *s) {
    const uint8_t *p=(const uint8_t*)source;
    s->control=recomp_fp_get16(p);s->status=recomp_fp_get16(p+2);s->opcode=recomp_fp_get16(p+6)&0x7ffu;
    s->instruction_pointer=recomp_fp_get32(p+8);s->code_selector=recomp_fp_get16(p+12);
    s->data_pointer=recomp_fp_get32(p+16);s->data_selector=recomp_fp_get16(p+20);s->mxcsr=recomp_fp_get32(p+24);
    unsigned top=(s->status>>11)&7u;s->tag=0;
    for(unsigned i=0;i<8;i++) {
        unsigned physical=(top+i)&7u;recomp_fp_register_load(p+32+16*i,s,physical);
        s->tag|=(uint16_t)(recomp_fp_extended_slot_tag(p,i,physical)<<(2*physical));
    }
    memcpy(s->xmm,p+160,sizeof s->xmm);
}
#endif
