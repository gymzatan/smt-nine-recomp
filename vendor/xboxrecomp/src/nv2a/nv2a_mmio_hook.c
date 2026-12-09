/*
 * NV2A MMIO Hook - VEH instruction decoder for GPU register access
 *
 * Decodes x86-64 MOV instructions that access NV2A MMIO registers,
 * routes them through the NV2A register handlers, and advances RIP.
 */

#include "nv2a_mmio_hook.h"
#include "nv2a_state.h"
#include "kernel/xbox_memory_layout.h"
#include <stdio.h>
#include <string.h>

/* NV2A MMIO base in Xbox VA space */
#define NV2A_MMIO_BASE  0xFD000000u
#define NV2A_MMIO_SIZE  0x01000000u  /* 16MB */
#define NV2A_VRAM_BASE  0xF0000000u
#define NV2A_VRAM_SIZE  (64 * 1024 * 1024)  /* 64MB Xbox VRAM */
#define NV2A_RAMIN_SIZE (1 * 1024 * 1024)   /* 1MB RAMIN */

/* Some original driver paths address USER registers and ordinary RAM through
 * the same pointer. Preserve that address-space selection, using the existing
 * handler for NV2A and the original volatile access for mapped memory. */
uint8_t nv2a_guest_read8(uint32_t address)
{
    if (address-NV2A_MMIO_BASE < NV2A_MMIO_SIZE)
        return (uint8_t)nv2a_mmio_read(nv2a_get_state(),address-NV2A_MMIO_BASE,1);
    return *(volatile uint8_t *)((uintptr_t)address+xbox_GetMemoryOffset());
}
void nv2a_guest_write8(uint32_t address,uint8_t value)
{
    if (address-NV2A_MMIO_BASE < NV2A_MMIO_SIZE) {
        nv2a_mmio_write(nv2a_get_state(),address-NV2A_MMIO_BASE,value,1);
        return;
    }
    *(volatile uint8_t *)((uintptr_t)address+xbox_GetMemoryOffset())=value;
}
uint32_t nv2a_guest_read32(uint32_t address)
{
    if (address-NV2A_MMIO_BASE < NV2A_MMIO_SIZE)
        return (uint32_t)nv2a_mmio_read(nv2a_get_state(),address-NV2A_MMIO_BASE,4);
    return *(volatile uint32_t *)((uintptr_t)address+xbox_GetMemoryOffset());
}
void nv2a_guest_write32(uint32_t address,uint32_t value)
{
    if (address-NV2A_MMIO_BASE < NV2A_MMIO_SIZE) {
        nv2a_mmio_write(nv2a_get_state(),address-NV2A_MMIO_BASE,value,4);
        return;
    }
    *(volatile uint32_t *)((uintptr_t)address+xbox_GetMemoryOffset())=value;
}

static ptrdiff_t g_mem_offset = 0;
static uint8_t *g_nv2a_vram = NULL;

/* Statistics */
static int g_mmio_read_count = 0;
static int g_mmio_write_count = 0;
static int g_mmio_decode_fail = 0;

/* Global APU state pointer is declared in apu.h and referenced from main.c
 * (regardless of whether the MMIO hook is active). Keep its definition
 * outside the Win32 guard. */

#if defined(_WIN32)

/* ============================================================
 * x86-64 register access helpers
 * ============================================================ */

/* Map ModRM reg field (+ REX.R) to CONTEXT register pointer */
static uint64_t *ctx_reg64(PCONTEXT ctx, int reg)
{
    switch (reg & 0xF) {
    case 0:  return (uint64_t*)&ctx->Rax;
    case 1:  return (uint64_t*)&ctx->Rcx;
    case 2:  return (uint64_t*)&ctx->Rdx;
    case 3:  return (uint64_t*)&ctx->Rbx;
    case 4:  return (uint64_t*)&ctx->Rsp;
    case 5:  return (uint64_t*)&ctx->Rbp;
    case 6:  return (uint64_t*)&ctx->Rsi;
    case 7:  return (uint64_t*)&ctx->Rdi;
    case 8:  return (uint64_t*)&ctx->R8;
    case 9:  return (uint64_t*)&ctx->R9;
    case 10: return (uint64_t*)&ctx->R10;
    case 11: return (uint64_t*)&ctx->R11;
    case 12: return (uint64_t*)&ctx->R12;
    case 13: return (uint64_t*)&ctx->R13;
    case 14: return (uint64_t*)&ctx->R14;
    case 15: return (uint64_t*)&ctx->R15;
    default: return NULL;
    }
}

/* ============================================================
 * x86-64 instruction decoder (focused on MOV patterns)
 *
 * We only need to handle the patterns MSVC generates for
 * volatile memory access (MEM8/MEM16/MEM32 macros):
 *
 * Writes:
 *   89 /r      MOV r/m32, r32       (32-bit reg → memory)
 *   88 /r      MOV r/m8, r8         (8-bit reg → memory)
 *   66 89 /r   MOV r/m16, r16       (16-bit reg → memory)
 *   C7 /0 id   MOV r/m32, imm32     (32-bit immediate → memory)
 *   C6 /0 ib   MOV r/m8, imm8       (8-bit immediate → memory)
 *
 * Reads:
 *   8B /r      MOV r32, r/m32       (memory → 32-bit reg)
 *   8A /r      MOV r8, r/m8         (memory → 8-bit reg)
 *   66 8B /r   MOV r16, r/m16       (memory → 16-bit reg)
 *   0F B6 /r   MOVZX r32, r/m8      (zero-extend byte → 32-bit)
 *   0F B7 /r   MOVZX r32, r/m16     (zero-extend word → 32-bit)
 *
 * With REX prefixes for 64-bit register extension.
 * ============================================================ */

/* Decode ModRM + optional SIB + displacement, return instruction length */
static int decode_modrm_len(const uint8_t *ip)
{
    uint8_t modrm = *ip;
    int mod = (modrm >> 6) & 3;
    int rm = modrm & 7;
    int len = 1; /* modrm byte */

    if (mod == 3) {
        /* Register-direct, no memory access - shouldn't happen for MMIO */
        return len;
    }

    /* Check for SIB byte */
    if (rm == 4) {
        len++; /* SIB byte */
        rm = ip[1] & 7;
    }

    /* Displacement */
    if (mod == 0) {
        if (rm == 5) len += 4; /* disp32 (RIP-relative or no base) */
    } else if (mod == 1) {
        len += 1; /* disp8 */
    } else if (mod == 2) {
        len += 4; /* disp32 */
    }

    return len;
}

static uint32_t mmio_result_flags(uint64_t result, uint64_t sign)
{
    unsigned low = (uint8_t)result;
    low ^= low >> 4;
    uint32_t flags = ((0x9669u >> (low & 0xFu)) & 1u) << 2;
    if (!result) flags |= 0x40u;
    if (result & sign) flags |= 0x80u;
    return flags;
}

/*
 * Try to decode and handle the faulting instruction.
 * Returns true if successfully handled, false if unrecognized.
 */
bool xbox_mmio_decode(PCONTEXT ctx, uint32_t mmio_offset, int is_write,
                      void *device, xbox_mmio_read_fn read, xbox_mmio_write_fn write)
{
    const uint8_t *ip = (const uint8_t *)ctx->Rip;
    if (!device || !read || !write) return false;

    int prefix_len = 0;
    int has_66 = 0;     /* operand size override */
    int rex = 0;        /* REX prefix byte */
    int has_rex = 0;

    /* Parse prefixes */
    while (1) {
        uint8_t b = ip[prefix_len];
        if (b == 0x66) {
            has_66 = 1;
            prefix_len++;
        } else if (b == 0xF2 || b == 0xF3) {
            /* REP/REPNE prefix - skip */
            prefix_len++;
        } else if (b >= 0x40 && b <= 0x4F) {
            /* REX prefix */
            rex = b;
            has_rex = 1;
            prefix_len++;
        } else {
            break;
        }
    }

    int rex_w = has_rex && (rex & 0x08); /* 64-bit operand */
    int rex_r = has_rex && (rex & 0x04); /* extends ModRM reg */

    const uint8_t *opcode = ip + prefix_len;
    int access_size = 4; /* default 32-bit */
    if (has_66) access_size = 2;
    if (rex_w) access_size = 8;

    /* ── MOV r/m, r (write: 88/89) ── */
    if (opcode[0] == 0x89 || opcode[0] == 0x88) {
        if (opcode[0] == 0x88) access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        int reg = ((opcode[1] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t val = *ctx_reg64(ctx, reg);

        /* Mask to access size */
        if (access_size == 1) val &= 0xFF;
        else if (access_size == 2) val &= 0xFFFF;
        else if (access_size == 4) val &= 0xFFFFFFFF;

        write(device, mmio_offset, val, access_size);
        ctx->Rip += prefix_len + 1 + modrm_len;
        g_mmio_write_count++;
        return true;
    }

    /* ── MOV r, r/m (read: 8A/8B) ── */
    if (opcode[0] == 0x8B || opcode[0] == 0x8A) {
        if (opcode[0] == 0x8A) access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        int reg = ((opcode[1] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t val = read(device, mmio_offset, access_size);

        uint64_t *dest = ctx_reg64(ctx, reg);
        if (access_size == 1) {
            *dest = (*dest & ~0xFFULL) | (val & 0xFF);
        } else if (access_size == 2) {
            *dest = (*dest & ~0xFFFFULL) | (val & 0xFFFF);
        } else if (access_size == 4) {
            *dest = val & 0xFFFFFFFF; /* 32-bit write zero-extends */
        } else {
            *dest = val;
        }

        ctx->Rip += prefix_len + 1 + modrm_len;
        g_mmio_read_count++;
        return true;
    }

    /* ── MOV r/m32, imm32 (C7 /0) ── */
    if (opcode[0] == 0xC7) {
        int modrm_len = decode_modrm_len(opcode + 1);
        /* immediate follows modrm+sib+disp */
        const uint8_t *imm_ptr = opcode + 1 + modrm_len;
        int imm_len = has_66 ? 2 : 4;
        uint64_t imm = has_66 ? *(const uint16_t *)imm_ptr : *(const uint32_t *)imm_ptr;
        if (rex_w) imm = (uint64_t)(int64_t)(int32_t)imm;

        write(device, mmio_offset, imm, access_size);
        ctx->Rip += prefix_len + 1 + modrm_len + imm_len;
        g_mmio_write_count++;
        return true;
    }

    /* ── MOV r/m8, imm8 (C6 /0) ── */
    if (opcode[0] == 0xC6) {
        access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        uint8_t imm = *(opcode + 1 + modrm_len);

        write(device, mmio_offset, imm, 1);
        ctx->Rip += prefix_len + 1 + modrm_len + 1;
        g_mmio_write_count++;
        return true;
    }

    /* MOVZX/MOVSX from the same original byte register read. */
    if (opcode[0] == 0x0F && (opcode[1] == 0xB6 || opcode[1] == 0xBE)) {
        int modrm_len = decode_modrm_len(opcode + 2);
        int reg = ((opcode[2] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t val = read(device, mmio_offset, 1) & 0xFF;

        uint64_t *dest = ctx_reg64(ctx, reg);
        if(opcode[1]==0xBE) {
            val=(uint64_t)(int64_t)(int8_t)val;
            if(rex_w)*dest=val;
            else if(has_66)*dest=(*dest & ~0xFFFFULL) | (val & 0xFFFF);
            else *dest=(uint32_t)val;
        } else *dest = val;

        ctx->Rip += prefix_len + 2 + modrm_len;
        g_mmio_read_count++;
        return true;
    }

    /* ── MOVZX r32, r/m16 (0F B7) ── */
    if (opcode[0] == 0x0F && opcode[1] == 0xB7) {
        int modrm_len = decode_modrm_len(opcode + 2);
        int reg = ((opcode[2] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t val = read(device, mmio_offset, 2) & 0xFFFF;

        uint64_t *dest = ctx_reg64(ctx, reg);
        *dest = val;

        ctx->Rip += prefix_len + 2 + modrm_len;
        g_mmio_read_count++;
        return true;
    }

    /* The native driver also tests device registers against immediates. */
    const uint8_t op = opcode[0];
    bool test_imm = (op == 0xF6 || op == 0xF7) && (opcode[1] & 0x38) == 0;
    bool cmp_imm = (op == 0x80 || op == 0x81 || op == 0x83) &&
                   (opcode[1] & 0x38) == 0x38;
    bool test_reg = op == 0x84 || op == 0x85;
    bool cmp_reg = op >= 0x38 && op <= 0x3B;
    if ((test_imm || cmp_imm || test_reg || cmp_reg) &&
        !is_write && (opcode[1] & 0xC0) != 0xC0) {
        if (op == 0xF6 || op == 0x80 || op == 0x84 || op == 0x38 || op == 0x3A)
            access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        int imm_len = 0;
        uint64_t operand = 0;
        if (test_imm || cmp_imm) {
            const uint8_t *immediate = opcode + 1 + modrm_len;
            imm_len = op == 0x83 ? 1 : (access_size < 4 ? access_size : 4);
            memcpy(&operand, immediate, (size_t)imm_len);
            if (op == 0x83) operand = (uint64_t)(int64_t)(int8_t)operand;
            else if (access_size == 8) operand = (uint64_t)(int64_t)(int32_t)operand;
        } else {
            int reg = ((opcode[1] >> 3) & 7) | (rex_r ? 8 : 0);
            if (access_size == 1 && !has_rex && reg >= 4)
                operand = *ctx_reg64(ctx, reg - 4) >> 8; /* AH through BH */
            else
                operand = *ctx_reg64(ctx, reg);
        }

        uint64_t sign = 1ULL << (access_size * 8 - 1);
        uint64_t mask = sign | (sign - 1);
        uint64_t value = read(device, mmio_offset, access_size) & mask;
        if (test_imm || test_reg) {
            /* AF is undefined after TEST. Leave its previous value intact. */
            ctx->EFlags = (ctx->EFlags & ~0x8C5u) | mmio_result_flags(value & operand, sign);
        } else {
            bool reversed = cmp_reg && (op & 2);
            uint64_t left = reversed ? operand & mask : value;
            uint64_t right = reversed ? value : operand & mask;
            uint64_t diff = (left - right) & mask;
            uint32_t flags = mmio_result_flags(diff, sign);
            if (left < right) flags |= 0x1u;
            if ((left ^ right ^ diff) & 0x10u) flags |= 0x10u;
            if ((left ^ right) & (left ^ diff) & sign) flags |= 0x800u;
            ctx->EFlags = (ctx->EFlags & ~0x8D5u) | flags;
        }
        ctx->Rip += prefix_len + 1 + modrm_len + imm_len;
        g_mmio_read_count++;
        return true;
    }

    /* ── OR r/m, r (08/09) - read-modify-write ── */
    if (opcode[0] == 0x09 || opcode[0] == 0x08) {
        if (opcode[0] == 0x08) access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        int reg = ((opcode[1] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t mem_val = read(device, mmio_offset, access_size);
        uint64_t reg_val = *ctx_reg64(ctx, reg);
        uint64_t result = mem_val | reg_val;

        write(device, mmio_offset, result, access_size);
        ctx->Rip += prefix_len + 1 + modrm_len;
        g_mmio_write_count++;
        return true;
    }

    /* ── AND r/m, r (20/21) ── */
    if (opcode[0] == 0x21 || opcode[0] == 0x20) {
        if (opcode[0] == 0x20) access_size = 1;
        int modrm_len = decode_modrm_len(opcode + 1);
        int reg = ((opcode[1] >> 3) & 7) | (rex_r ? 8 : 0);
        uint64_t mem_val = read(device, mmio_offset, access_size);
        uint64_t reg_val = *ctx_reg64(ctx, reg);
        uint64_t result = mem_val & reg_val;

        write(device, mmio_offset, result, access_size);
        ctx->Rip += prefix_len + 1 + modrm_len;
        g_mmio_write_count++;
        return true;
    }

    /* Unrecognized instruction */
    g_mmio_decode_fail++;
    if (g_mmio_decode_fail <= 20) {
        fprintf(stderr, "[MMIO] decode fail at RIP=%p: %02X %02X %02X %02X %02X %02X\n",
                (void*)ctx->Rip, ip[0], ip[1], ip[2], ip[3], ip[4], ip[5]);
        fflush(stderr);
    }
    return false;
}

/* ============================================================
 * Public API
 * ============================================================ */

void nv2a_hook_init(ptrdiff_t xbox_mem_offset)
{
    g_mem_offset = xbox_mem_offset;

    /* Allocate NV2A VRAM (64MB) */
    g_nv2a_vram = (uint8_t *)VirtualAlloc(NULL, NV2A_VRAM_SIZE + NV2A_RAMIN_SIZE,
                                            MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!g_nv2a_vram) {
        fprintf(stderr, "[NV2A] Failed to allocate %u MB for VRAM!\n",
                (NV2A_VRAM_SIZE + NV2A_RAMIN_SIZE) / (1024*1024));
        return;
    }

    uint8_t *ramin_ptr = g_nv2a_vram + NV2A_VRAM_SIZE;

    /* Initialize NV2A state machine */
    nv2a_init_standalone(g_nv2a_vram, NV2A_VRAM_SIZE,
                         ramin_ptr, NV2A_RAMIN_SIZE);

    fprintf(stderr, "[NV2A] MMIO hook initialized: VRAM=%p RAMIN=%p\n",
            (void*)g_nv2a_vram, (void*)ramin_ptr);
}

static uint64_t nv2a_read_adapter(void *device, uint32_t offset, unsigned size)
{ return nv2a_mmio_read(device, offset, size); }

static void nv2a_write_adapter(void *device, uint32_t offset, uint64_t value, unsigned size)
{ nv2a_mmio_write(device, offset, value, size); }

bool nv2a_hook_handle_mmio(PCONTEXT ctx, uintptr_t fault_addr,
                           uint32_t fault_xbox_va, int is_write)
{
    /* Compute MMIO offset within NV2A register space */
    uint32_t mmio_offset = fault_xbox_va - NV2A_MMIO_BASE;

    return xbox_mmio_decode(ctx, mmio_offset, is_write, nv2a_get_state(),
                             nv2a_read_adapter, nv2a_write_adapter);
}

bool nv2a_hook_handle_vram(uintptr_t fault_addr, uint32_t fault_xbox_va)
{
    /* For VRAM range (0xF0000000-0xF3FFFFFF), allocate pages as before.
     * In the future, we can map these to NV2A VRAM for push buffer DMA.
     * For now, just allocate writable pages. */
    uintptr_t alloc_base = fault_addr & ~(uintptr_t)0xFFFF;
    LPVOID result = VirtualAlloc((LPVOID)alloc_base, 0x10000,
                                 MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!result) {
        result = VirtualAlloc((LPVOID)alloc_base, 0x10000,
                              MEM_COMMIT, PAGE_READWRITE);
    }
    if (result) {
        memset(result, 0, 0x10000);
        return true;
    }
    return false;
}

#else /* !_WIN32 -- SIGSEGV-based MMIO trapping deferred to main.c port */

void nv2a_hook_init(ptrdiff_t xbox_mem_offset)
{ (void)xbox_mem_offset; }

bool nv2a_hook_handle_mmio(PCONTEXT ctx, uintptr_t fault_addr,
                           uint32_t fault_xbox_va, int is_write)
{ (void)ctx; (void)fault_addr; (void)fault_xbox_va; (void)is_write; return false; }

bool nv2a_hook_handle_vram(uintptr_t fault_addr, uint32_t fault_xbox_va)
{ (void)fault_addr; (void)fault_xbox_va; return false; }

#endif /* _WIN32 */
