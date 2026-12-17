#include "native_block.h"
#include "recomp_gpr_state.h"
#include "xbox_memory_layout.h"

#include <string.h>
#include <Zydis/Zydis.h>

typedef struct {
    uint8_t *output;
    size_t capacity;
    size_t used;
} NativeBlockWriter;

enum {
    NATIVE_JUMP_SEQUENCE_BYTES = 2 + sizeof(uint32_t) + 6 + sizeof(uintptr_t)
};

_Static_assert(sizeof(uintptr_t) == 8, "native block gates require x64");
_Static_assert(offsetof(RecompGprState, r_df) == 32, "native string direction ABI");
_Static_assert(offsetof(Smt9NativeBlockRun, repeat_compare_flags) <= INT8_MAX, "native repeat flag address");
_Static_assert(SMT9_NATIVE_REPEAT_SOURCE == 4 && SMT9_NATIVE_REPEAT_COMPARE == 8 &&
               SMT9_NATIVE_REPEAT_NE == 16 && SMT9_NATIVE_REPEAT_FORMS == 31, "native repeat form ABI");
const uint32_t smt9_native_block_mmio_base = XBOX_NV2A_BASE;

static int emit(NativeBlockWriter *writer, const void *bytes, size_t length)
{
    if (length > writer->capacity - writer->used)
        return 0;
    memcpy(writer->output + writer->used, bytes, length);
    writer->used += length;
    return 1;
}

static int emit_guest_pc(NativeBlockWriter *writer, uint32_t pc)
{
    const uint8_t operation[] = {0x41, 0xbb}; /* mov r11d, immediate */
    return emit(writer, operation, sizeof operation) && emit(writer, &pc, sizeof pc);
}

static int emit_gate(NativeBlockWriter *writer, uintptr_t gate)
{
    const uint8_t operation[] = {0xff, 0x25, 0, 0, 0, 0}; /* jmp [rip] */
    return gate && emit(writer, operation, sizeof operation) && emit(writer, &gate, sizeof gate);
}

static int emit_transfer(NativeBlockWriter *writer, uint32_t pc, uintptr_t gate)
{
    return emit_guest_pc(writer, pc) && emit_gate(writer, gate);
}

static int emit_transfer_word(NativeBlockWriter *writer, uint32_t word)
{
    const uint8_t operation[] = {0x41, 0xbd}; /* mov r13d, immediate */
    return emit(writer, operation, sizeof operation) && emit(writer, &word, sizeof word);
}

static int emit_indirect_target(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                                const ZydisDecodedOperand *operand, Smt9NativeBlockSize *block, uint32_t pc);

static int emit_counter_branch(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                               uint32_t next, uint32_t target, uintptr_t gate)
{
    const int narrow = instruction->address_width == 16;
    /* In Win64, 67 E0..E3 uses ECX. For CX, keep the unaffected high word
     * in a scratch register and restore it on both paths without touching
     * the flags read by LOOPE and LOOPNE. */
    const uint8_t narrow_in[] = {0x41, 0x89, 0xca, 0x0f, 0xb7, 0xc9};
    const uint8_t narrow_out[] = {0x66, 0x41, 0x89, 0xca, 0x44, 0x89, 0xd1};
    const uint8_t branch[] = {0x67, instruction->opcode,
                             NATIVE_JUMP_SEQUENCE_BYTES + (narrow ? sizeof narrow_out : 0)};
    return (!narrow || emit(writer, narrow_in, sizeof narrow_in)) &&
           emit(writer, branch, sizeof branch) &&
           (!narrow || emit(writer, narrow_out, sizeof narrow_out)) &&
           emit_transfer(writer, next, gate) &&
           (!narrow || emit(writer, narrow_out, sizeof narrow_out)) &&
           emit_transfer(writer, target, gate);
}

static int emit_branch(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                       const ZydisDecodedOperand *operand, uint32_t pc, uint32_t next,
                       const Smt9NativeBlockGates *gates, Smt9NativeBlockSize *block)
{
    if (instruction->operand_width == 16 || instruction->meta.branch_type == ZYDIS_BRANCH_TYPE_FAR)
        return 0;
    const int direct = operand->type == ZYDIS_OPERAND_TYPE_IMMEDIATE && operand->imm.is_relative;
    uint64_t absolute = 0;
    if (direct && !ZYAN_SUCCESS(ZydisCalcAbsoluteAddress(instruction, operand, pc, &absolute)))
        return 0;
    uint32_t target = (uint32_t)absolute;
    if (instruction->mnemonic == ZYDIS_MNEMONIC_CALL || instruction->mnemonic == ZYDIS_MNEMONIC_JMP) {
        const int emitted = direct ? emit_guest_pc(writer, target)
            : emit_indirect_target(writer, instruction, operand, block, pc);
        if (!emitted)
            return 0;
        if (instruction->mnemonic == ZYDIS_MNEMONIC_JMP)
            return emit_gate(writer, gates->jump);
        const uint8_t move[] = {0x41, 0xb8}; /* mov r8d, immediate */
        return emit(writer, move, sizeof move) && emit(writer, &pc, sizeof pc) &&
               emit_transfer_word(writer, next) && emit_gate(writer, gates->call);
    }

    if (!direct)
        return 0;
    const uint8_t opcode = instruction->opcode;
    if (instruction->opcode_map == ZYDIS_OPCODE_MAP_DEFAULT && opcode >= 0xe0 && opcode <= 0xe3)
        return emit_counter_branch(writer, instruction, next, target, gates->jump);

    /* Jcc short and near share the low opcode nibble. */
    if (!((instruction->opcode_map == ZYDIS_OPCODE_MAP_DEFAULT && opcode >= 0x70 && opcode <= 0x7f) ||
          (instruction->opcode_map == ZYDIS_OPCODE_MAP_0F && opcode >= 0x80 && opcode <= 0x8f)))
        return 0;
    const uint8_t branch[] = {(uint8_t)(0x70 | (opcode & 0x0f)), NATIVE_JUMP_SEQUENCE_BYTES};
    return emit(writer, branch, sizeof branch) &&
           emit_transfer(writer, next, gates->jump) && emit_transfer(writer, target, gates->jump);
}

static int integer_operation(ZydisMnemonic mnemonic)
{
    switch (mnemonic) {
    case ZYDIS_MNEMONIC_ADC: case ZYDIS_MNEMONIC_ADD: case ZYDIS_MNEMONIC_AND:
    case ZYDIS_MNEMONIC_BSF: case ZYDIS_MNEMONIC_BSR: case ZYDIS_MNEMONIC_BSWAP: case ZYDIS_MNEMONIC_BT:
    case ZYDIS_MNEMONIC_BTC: case ZYDIS_MNEMONIC_BTR: case ZYDIS_MNEMONIC_BTS:
    case ZYDIS_MNEMONIC_CBW: case ZYDIS_MNEMONIC_CDQ: case ZYDIS_MNEMONIC_CWD: case ZYDIS_MNEMONIC_CWDE:
    case ZYDIS_MNEMONIC_CLC: case ZYDIS_MNEMONIC_CMC: case ZYDIS_MNEMONIC_STC:
    case ZYDIS_MNEMONIC_CMOVB: case ZYDIS_MNEMONIC_CMOVBE: case ZYDIS_MNEMONIC_CMOVL: case ZYDIS_MNEMONIC_CMOVLE:
    case ZYDIS_MNEMONIC_CMOVNB: case ZYDIS_MNEMONIC_CMOVNBE: case ZYDIS_MNEMONIC_CMOVNL: case ZYDIS_MNEMONIC_CMOVNLE:
    case ZYDIS_MNEMONIC_CMOVNO: case ZYDIS_MNEMONIC_CMOVNP: case ZYDIS_MNEMONIC_CMOVNS: case ZYDIS_MNEMONIC_CMOVNZ:
    case ZYDIS_MNEMONIC_CMOVO: case ZYDIS_MNEMONIC_CMOVP: case ZYDIS_MNEMONIC_CMOVS: case ZYDIS_MNEMONIC_CMOVZ:
    case ZYDIS_MNEMONIC_CMP: case ZYDIS_MNEMONIC_CMPXCHG: case ZYDIS_MNEMONIC_CMPXCHG8B:
    case ZYDIS_MNEMONIC_DEC: case ZYDIS_MNEMONIC_DIV: case ZYDIS_MNEMONIC_IDIV:
    case ZYDIS_MNEMONIC_IMUL: case ZYDIS_MNEMONIC_INC:
    case ZYDIS_MNEMONIC_LEA:
    case ZYDIS_MNEMONIC_MOV: case ZYDIS_MNEMONIC_MOVSX: case ZYDIS_MNEMONIC_MOVZX:
    case ZYDIS_MNEMONIC_MUL: case ZYDIS_MNEMONIC_NEG: case ZYDIS_MNEMONIC_NOT: case ZYDIS_MNEMONIC_OR:
    case ZYDIS_MNEMONIC_RCL: case ZYDIS_MNEMONIC_RCR: case ZYDIS_MNEMONIC_ROL:
    case ZYDIS_MNEMONIC_ROR: case ZYDIS_MNEMONIC_SAR: case ZYDIS_MNEMONIC_SBB:
    case ZYDIS_MNEMONIC_SETB: case ZYDIS_MNEMONIC_SETBE: case ZYDIS_MNEMONIC_SETL: case ZYDIS_MNEMONIC_SETLE:
    case ZYDIS_MNEMONIC_SETNB: case ZYDIS_MNEMONIC_SETNBE: case ZYDIS_MNEMONIC_SETNL: case ZYDIS_MNEMONIC_SETNLE:
    case ZYDIS_MNEMONIC_SETNO: case ZYDIS_MNEMONIC_SETNP: case ZYDIS_MNEMONIC_SETNS: case ZYDIS_MNEMONIC_SETNZ:
    case ZYDIS_MNEMONIC_SETO: case ZYDIS_MNEMONIC_SETP: case ZYDIS_MNEMONIC_SETS: case ZYDIS_MNEMONIC_SETZ:
    case ZYDIS_MNEMONIC_SHL: case ZYDIS_MNEMONIC_SHLD: case ZYDIS_MNEMONIC_SHR:
    case ZYDIS_MNEMONIC_SHRD: case ZYDIS_MNEMONIC_SUB: case ZYDIS_MNEMONIC_TEST:
    case ZYDIS_MNEMONIC_XADD: case ZYDIS_MNEMONIC_XCHG: case ZYDIS_MNEMONIC_XOR:
        return 1;
    default:
        return 0;
    }
}

static ZydisRegister guest_register(ZydisRegister reg)
{
    if (reg == ZYDIS_REGISTER_SP)
        return ZYDIS_REGISTER_R12W;
    if (reg == ZYDIS_REGISTER_ESP)
        return ZYDIS_REGISTER_R12D;
    return reg;
}

static int emit_request(NativeBlockWriter *writer, const ZydisEncoderRequest *request)
{
    uint8_t encoded[ZYDIS_MAX_INSTRUCTION_LENGTH];
    size_t length = sizeof encoded;
    return ZYAN_SUCCESS(ZydisEncoderEncodeInstruction(request, encoded, &length)) &&
           emit(writer, encoded, length);
}

static int lower_memory_address(NativeBlockWriter *writer, ZydisEncoderOperand *operand, ZydisRegister segment)
{
    const ZydisRegister base = operand->mem.base;
    const ZydisRegister index = operand->mem.index;
    const int32_t displacement = (int32_t)operand->mem.displacement;
    if (segment == ZYDIS_REGISTER_GS)
        return 0;
    const int fs = segment == ZYDIS_REGISTER_FS;
    if (!fs && index == ZYDIS_REGISTER_NONE && base == ZYDIS_REGISTER_NONE && displacement >= 0) {
        operand->mem.base = ZYDIS_REGISTER_R15;
        return 1;
    }
    if (!fs && index == ZYDIS_REGISTER_NONE && base != ZYDIS_REGISTER_NONE && !displacement) {
        operand->mem.base = ZYDIS_REGISTER_R15;
        operand->mem.index = ZydisRegisterGetLargestEnclosing(ZYDIS_MACHINE_MODE_LONG_64, base);
        operand->mem.scale = 1;
        return 1;
    }
    if (base == ZYDIS_REGISTER_NONE && index == ZYDIS_REGISTER_NONE) {
        const uint8_t move[] = {0x41, 0xba}; /* mov r10d, immediate */
        if (!emit(writer, move, sizeof move) || !emit(writer, &displacement, sizeof displacement))
            return 0;
    } else {
        ZydisEncoderRequest address = {
            .machine_mode = ZYDIS_MACHINE_MODE_LONG_64,
            .mnemonic = ZYDIS_MNEMONIC_LEA,
            .address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_32,
            .operand_count = 2,
            .operands = {
                {.type = ZYDIS_OPERAND_TYPE_REGISTER, .reg.value = ZYDIS_REGISTER_R10D},
                *operand
            }
        };
        address.operands[1].mem.size = 4;
        if (!emit_request(writer, &address))
            return 0;
    }
    if (fs) {
        const ZydisEncoderRequest load = {
            .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_MOV,
            .operand_count = 2,
            .operands = {
                {.type = ZYDIS_OPERAND_TYPE_REGISTER, .reg.value = ZYDIS_REGISTER_R8D},
                {.type = ZYDIS_OPERAND_TYPE_MEMORY, .mem.base = ZYDIS_REGISTER_R14, .mem.size = 4,
                 .mem.displacement = offsetof(Smt9NativeBlockRun, regs.fs_base)}
            }
        };
        const ZydisEncoderRequest address = {
            .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_LEA,
            .address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_32, .operand_count = 2,
            .operands = {
                {.type = ZYDIS_OPERAND_TYPE_REGISTER, .reg.value = ZYDIS_REGISTER_R10D},
                {.type = ZYDIS_OPERAND_TYPE_MEMORY, .mem.base = ZYDIS_REGISTER_R10D,
                 .mem.index = ZYDIS_REGISTER_R8D, .mem.scale = 1, .mem.size = 4}
            }
        };
        if (!emit_request(writer, &load) || !emit_request(writer, &address))
            return 0;
    }
    operand->mem.base = ZYDIS_REGISTER_R15;
    operand->mem.index = ZYDIS_REGISTER_R10;
    operand->mem.scale = 1;
    operand->mem.displacement = 0;
    return 1;
}

static int emit_faultable_instruction(NativeBlockWriter *writer, const ZydisEncoderRequest *request,
                                      Smt9NativeBlockSize *block, uint32_t pc, uint8_t kinds)
{
    if (block->fault_count == sizeof block->faults / sizeof *block->faults || writer->used > UINT16_MAX)
        return 0;
    const uint16_t access = (uint16_t)writer->used;
    if (!emit_request(writer, request))
        return 0;
    block->faults[block->fault_count++] = (Smt9NativeBlockFault){
        .guest_pc = pc, .host_offset = access, .kinds = kinds
    };
    return 1;
}

static int is_integer_divide(ZydisMnemonic mnemonic)
{
    return mnemonic == ZYDIS_MNEMONIC_DIV || mnemonic == ZYDIS_MNEMONIC_IDIV;
}

static int emit_memory_access(NativeBlockWriter *writer, ZydisEncoderRequest *request, unsigned memory,
                              ZydisRegister segment, Smt9NativeBlockSize *block, uint32_t pc)
{
    request->prefixes &= ~ZYDIS_ATTRIB_HAS_SEGMENT;
    request->address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_64;
    const uint8_t kinds = SMT9_NATIVE_FAULT_MEMORY |
        (is_integer_divide(request->mnemonic) ? SMT9_NATIVE_FAULT_DIVIDE : 0);
    return lower_memory_address(writer, &request->operands[memory], segment) &&
           emit_faultable_instruction(writer, request, block, pc, kinds);
}

static ZydisEncoderOperand native_register(ZydisRegister reg)
{
    return (ZydisEncoderOperand){.type = ZYDIS_OPERAND_TYPE_REGISTER, .reg.value = reg};
}

static ZydisEncoderOperand stack_slot(ZydisRegister base, unsigned width)
{
    return (ZydisEncoderOperand){.type = ZYDIS_OPERAND_TYPE_MEMORY, .mem.base = base, .mem.size = width};
}

static int emit_stack_pointer(NativeBlockWriter *writer, ZydisRegister destination,
                              ZydisRegister base, int adjustment)
{
    ZydisEncoderRequest address = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_LEA,
        .address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_32, .operand_count = 2,
        .operands = {native_register(destination), stack_slot(base, 4)}
    };
    address.operands[1].mem.displacement = adjustment;
    return emit_request(writer, &address);
}

static int emit_stack_copy(NativeBlockWriter *writer, ZydisEncoderOperand destination,
                           ZydisEncoderOperand source, ZydisRegister segment, Smt9NativeBlockSize *block,
                           uint32_t pc)
{
    ZydisEncoderRequest move = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_MOV, .operand_count = 2,
        .operands = {destination, source}
    };
    if (destination.type == ZYDIS_OPERAND_TYPE_MEMORY)
        return emit_memory_access(writer, &move, 0, segment, block, pc);
    if (source.type == ZYDIS_OPERAND_TYPE_MEMORY)
        return emit_memory_access(writer, &move, 1, segment, block, pc);
    return emit_request(writer, &move);
}

static int stack_operand(const ZydisDecodedInstruction *instruction, const ZydisDecodedOperand *operand,
                         unsigned width, ZydisRegister sp, ZydisEncoderOperand *out)
{
    if (operand->type == ZYDIS_OPERAND_TYPE_REGISTER) {
        const ZydisRegisterClass want = width == 2 ? ZYDIS_REGCLASS_GPR16 : ZYDIS_REGCLASS_GPR32;
        if (ZydisRegisterGetClass(operand->reg.value) != want)
            return 0;
        *out = native_register(guest_register(operand->reg.value));
    } else if (operand->type == ZYDIS_OPERAND_TYPE_IMMEDIATE) {
        const uint64_t value = operand->imm.is_signed ? (uint64_t)operand->imm.value.s : operand->imm.value.u;
        *out = (ZydisEncoderOperand){.type = ZYDIS_OPERAND_TYPE_IMMEDIATE,
                                    .imm.s = width == 2 ? (int16_t)value : (int32_t)value};
    } else if (operand->type == ZYDIS_OPERAND_TYPE_MEMORY) {
        if (instruction->address_width != 32 || operand->mem.type != ZYDIS_MEMOP_TYPE_MEM)
            return 0;
        *out = stack_slot(operand->mem.base == ZYDIS_REGISTER_ESP ? sp : operand->mem.base, width);
        out->mem.index = operand->mem.index;
        out->mem.scale = operand->mem.scale;
        out->mem.displacement = operand->mem.disp.value;
    } else {
        return 0;
    }
    return 1;
}

static int emit_stack_bank(NativeBlockWriter *writer, int push, Smt9NativeBlockSize *block, uint32_t pc)
{
    static const ZydisRegister bank[] = {
        ZYDIS_REGISTER_EAX, ZYDIS_REGISTER_ECX, ZYDIS_REGISTER_EDX, ZYDIS_REGISTER_EBX,
        ZYDIS_REGISTER_R12D, ZYDIS_REGISTER_EBP, ZYDIS_REGISTER_ESI, ZYDIS_REGISTER_EDI
    };
    const ZydisRegister sp = ZYDIS_REGISTER_R12D;
    /* Keep the original ESP live through every faultable access. POPAD
       skips the saved stack pointer without reading that slot. */
    for (int i = 0; i < 8; ++i) {
        const ZydisRegister reg = bank[push ? i : 7 - i];
        if (!push && reg == sp)
            continue;
        const ZydisEncoderOperand value = native_register(reg);
        ZydisEncoderOperand slot = stack_slot(sp, 4);
        slot.mem.displacement = push ? -4 * (i + 1) : 4 * i;
        if (!emit_stack_copy(writer, push ? slot : value, push ? value : slot,
                             ZYDIS_REGISTER_NONE, block, pc))
            return 0;
    }
    return emit_stack_pointer(writer, sp, sp, push ? -32 : 32);
}

static int emit_stack_operation(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                                const ZydisDecodedOperand *operand, Smt9NativeBlockSize *block, uint32_t pc)
{
    if (instruction->operand_width != 16 && instruction->operand_width != 32)
        return 0;
    const unsigned width = instruction->operand_width / 8;
    const ZydisRegister sp = ZYDIS_REGISTER_R12D, next_sp = ZYDIS_REGISTER_R13D;
    const ZydisEncoderOperand scratch = native_register(width == 2 ? ZYDIS_REGISTER_R11W : ZYDIS_REGISTER_R11D);
    ZydisEncoderOperand argument;
    if (instruction->mnemonic == ZYDIS_MNEMONIC_LEAVE) {
        return emit_stack_copy(writer, scratch, stack_slot(ZYDIS_REGISTER_EBP, width), ZYDIS_REGISTER_NONE, block, pc) &&
               emit_stack_pointer(writer, sp, ZYDIS_REGISTER_EBP, width) &&
               emit_stack_copy(writer, native_register(width == 2 ? ZYDIS_REGISTER_BP : ZYDIS_REGISTER_EBP),
                               scratch, ZYDIS_REGISTER_NONE, block, pc);
    }
    const ZydisRegister segment = operand->type == ZYDIS_OPERAND_TYPE_MEMORY
        ? operand->mem.segment : ZYDIS_REGISTER_NONE;
    if (instruction->mnemonic == ZYDIS_MNEMONIC_PUSH) {
        if (!stack_operand(instruction, operand, width, sp, &argument))
            return 0;
        if (argument.type == ZYDIS_OPERAND_TYPE_MEMORY) {
            if (!emit_stack_copy(writer, scratch, argument, segment, block, pc))
                return 0;
            argument = scratch;
        }
        return emit_stack_pointer(writer, next_sp, sp, -(int)width) &&
               emit_stack_copy(writer, stack_slot(next_sp, width), argument, ZYDIS_REGISTER_NONE, block, pc) &&
               emit_stack_copy(writer, native_register(sp), native_register(next_sp), ZYDIS_REGISTER_NONE, block, pc);
    }

    if (!stack_operand(instruction, operand, width, next_sp, &argument) ||
        !emit_stack_copy(writer, scratch, stack_slot(sp, width), ZYDIS_REGISTER_NONE, block, pc) ||
        !emit_stack_pointer(writer, next_sp, sp, width))
        return 0;
    /* The destination address uses the updated ESP. A fault still observes
     * the original ESP, so publish the increment after the store succeeds. */
    if (argument.type == ZYDIS_OPERAND_TYPE_MEMORY)
        return emit_stack_copy(writer, argument, scratch, segment, block, pc) &&
               emit_stack_copy(writer, native_register(sp), native_register(next_sp), ZYDIS_REGISTER_NONE, block, pc);
    return emit_stack_copy(writer, native_register(sp), native_register(next_sp), ZYDIS_REGISTER_NONE, block, pc) &&
           emit_stack_copy(writer, argument, scratch, ZYDIS_REGISTER_NONE, block, pc);
}

static int emit_indirect_target(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                                const ZydisDecodedOperand *operand, Smt9NativeBlockSize *block, uint32_t pc)
{
    if (operand->size != 32 || (operand->type != ZYDIS_OPERAND_TYPE_REGISTER &&
                               operand->type != ZYDIS_OPERAND_TYPE_MEMORY))
        return 0;
    ZydisEncoderRequest source;
    if (!ZYAN_SUCCESS(ZydisEncoderDecodedInstructionToEncoderRequest(instruction, operand, 1, &source)))
        return 0;
    ZydisEncoderRequest target = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64,
        .mnemonic = ZYDIS_MNEMONIC_MOV,
        .operand_count = 2,
        .operands = {
            {.type = ZYDIS_OPERAND_TYPE_REGISTER, .reg.value = ZYDIS_REGISTER_R11D},
            source.operands[0]
        }
    };
    ZydisEncoderOperand *input = target.operands + 1;
    if (input->type == ZYDIS_OPERAND_TYPE_REGISTER) {
        if (ZydisRegisterGetClass(input->reg.value) != ZYDIS_REGCLASS_GPR32)
            return 0;
        input->reg.value = guest_register(input->reg.value);
        return emit_request(writer, &target);
    }
    if (instruction->address_width != 32 || operand->mem.type != ZYDIS_MEMOP_TYPE_MEM)
        return 0;
    input->mem.base = guest_register(input->mem.base);
    input->mem.index = guest_register(input->mem.index);
    return emit_memory_access(writer, &target, 1, operand->mem.segment, block, pc);
}

static int emit_high_byte_memory(NativeBlockWriter *writer, const ZydisEncoderRequest *request, unsigned memory,
                                 ZydisRegister high, ZydisRegister segment, Smt9NativeBlockSize *block, uint32_t pc)
{
    const ZydisRegister low = high == ZYDIS_REGISTER_AH ? ZYDIS_REGISTER_CL : ZYDIS_REGISTER_AL;
    const ZydisRegister scratch = high == ZYDIS_REGISTER_AH ? ZYDIS_REGISTER_ECX : ZYDIS_REGISTER_EAX;
    const int store = request->mnemonic == ZYDIS_MNEMONIC_MOV && memory == 0;
    const ZydisEncoderRequest swap = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_XCHG,
        .operand_count = 2, .operands = {native_register(scratch), native_register(ZYDIS_REGISTER_R13D)}
    };
    ZydisEncoderRequest access = {.machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .operand_count = 2};
    ZydisEncoderRequest operation = *request;
    operation.prefixes &= ~ZYDIS_ATTRIB_HAS_SEGMENT;
    operation.address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_NONE;
    operation.operands[memory] = native_register(low);
    if (store) {
        access.mnemonic = ZYDIS_MNEMONIC_MOV;
        access.operands[0] = request->operands[0];
        access.operands[1] = native_register(ZYDIS_REGISTER_R13B);
        operation.operands[0] = native_register(low);
        operation.operands[1] = native_register(high);
        /* Restore the guest scratch register before the byte can fault. */
        return emit_request(writer, &swap) && emit_request(writer, &operation) &&
               emit_request(writer, &swap) && emit_memory_access(writer, &access, 0, segment, block, pc);
    }

    access.mnemonic = ZYDIS_MNEMONIC_MOVZX;
    access.operands[0] = native_register(ZYDIS_REGISTER_R13D);
    access.operands[1] = request->operands[memory];
    /* A fault here still sees every original guest register and flag. */
    if (!emit_memory_access(writer, &access, 1, segment, block, pc) || !emit_request(writer, &swap))
        return 0;
    const int preserve_af = request->mnemonic == ZYDIS_MNEMONIC_TEST;
    const uint8_t save_flags[] = {0x9c, 0x41, 0x5b}; /* pushfq; pop r11 */
    const uint8_t restore_af[] = {
        0x9c, 0x41, 0x5a,       /* pushfq; pop r10 */
        0x41, 0x83, 0xe2, 0xef, /* and r10d,~0x10 */
        0x41, 0x83, 0xe3, 0x10, /* and r11d,0x10 */
        0x45, 0x09, 0xda,       /* or r10d,r11d */
        0x41, 0x52, 0x9d        /* push r10; popfq */
    };
    return (!preserve_af || emit(writer, save_flags, sizeof save_flags)) &&
           emit_request(writer, &operation) && emit_request(writer, &swap) &&
           (!preserve_af || emit(writer, restore_af, sizeof restore_af));
}

static int bit_test_operation(ZydisMnemonic mnemonic)
{
    return mnemonic == ZYDIS_MNEMONIC_BT || mnemonic == ZYDIS_MNEMONIC_BTS ||
           mnemonic == ZYDIS_MNEMONIC_BTR || mnemonic == ZYDIS_MNEMONIC_BTC;
}

static int lower_register_bit_index(NativeBlockWriter *writer, ZydisEncoderRequest *request,
                                    ZydisRegister segment)
{
    ZydisEncoderOperand *memory = request->operands;
    const unsigned width = memory->mem.size;
    if ((width != 2 && width != 4) || !lower_memory_address(writer, memory, segment))
        return 0;

    /* A signed index selects the word/dword before the host RAM bias is added.
     * Truncate that address to 32 bits, and give BT only the index within it. */
    const ZydisEncoderRequest index = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64,
        .mnemonic = width == 2 ? ZYDIS_MNEMONIC_MOVSX : ZYDIS_MNEMONIC_MOV,
        .operand_count = 2,
        .operands = {native_register(ZYDIS_REGISTER_R13D), request->operands[1]}
    };
    const ZydisRegister base = memory->mem.index == ZYDIS_REGISTER_NONE ? ZYDIS_REGISTER_NONE :
        ZydisRegisterEncode(ZYDIS_REGCLASS_GPR32, ZydisRegisterGetId(memory->mem.index));
    const ZydisEncoderRequest address = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_LEA,
        .address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_32, .operand_count = 2,
        .operands = {native_register(ZYDIS_REGISTER_R10D),
            {.type = ZYDIS_OPERAND_TYPE_MEMORY, .mem.base = base, .mem.index = ZYDIS_REGISTER_R13D,
             .mem.scale = (uint8_t)width, .mem.displacement = memory->mem.displacement, .mem.size = 4}}
    };
    const uint8_t shift[] = {0x41, 0xc1, 0xfd, width == 2 ? 4 : 5}; /* sar r13d, log2(bits) */
    const uint8_t mask_and_restore[] = {
        0x41, 0x83, 0xe5, width == 2 ? 15 : 31, /* and r13d, bits-1 */
        0x41, 0x53, 0x9d                 /* push r11; popfq */
    };
    memory->mem.index = ZYDIS_REGISTER_R10;
    memory->mem.scale = 1;
    memory->mem.displacement = 0;
    request->operands[1].reg.value = width == 2 ? ZYDIS_REGISTER_R13W : ZYDIS_REGISTER_R13D;
    return emit_request(writer, &index) && emit(writer, shift, sizeof shift) &&
           emit_request(writer, &address) && emit_request(writer, &index) &&
           emit(writer, mask_and_restore, sizeof mask_and_restore);
}

static int emit_indexed_bit_test(NativeBlockWriter *writer, ZydisEncoderRequest *request,
                                 ZydisRegister segment, Smt9NativeBlockSize *block, uint32_t pc)
{
    const uint8_t save_flags[] = {0x9c, 0x41, 0x5b}; /* pushfq; pop r11 */
    const uint8_t publish_carry[] = {
        0x41, 0x0f, 0x92, 0xc2, /* setc r10b */
        0x45, 0x0f, 0xb6, 0xd2, /* movzx r10d,r10b */
        0x41, 0x83, 0xe3, 0xfe, /* and r11d,-2 */
        0x45, 0x09, 0xd3,       /* or r11d,r10d */
        0x41, 0x53, 0x9d        /* push r11; popfq */
    };
    request->prefixes &= ~ZYDIS_ATTRIB_HAS_SEGMENT;
    request->address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_64;
    /* Match the static Win64 emitter: CF is the only defined output flag. */
    return emit(writer, save_flags, sizeof save_flags) &&
           lower_register_bit_index(writer, request, segment) &&
           emit_faultable_instruction(writer, request, block, pc, SMT9_NATIVE_FAULT_MEMORY) &&
           emit(writer, publish_carry, sizeof publish_carry);
}

static int emit_direction(NativeBlockWriter *writer, int backward)
{
    const uint8_t direction[] = {
        0x4d, 0x8b, 0x16,                       /* mov r10,[r14] */
        0x41, 0xc7, 0x42, offsetof(RecompGprState, r_df), (uint8_t)backward, 0, 0, 0
    };                                         /* mov dword ptr [r10+df],value */
    return emit(writer, direction, sizeof direction);
}

static int emit_string_access(NativeBlockWriter *writer, Smt9NativeBlockSize *block, uint32_t pc,
                              ZydisMnemonic mnemonic, ZydisRegister reg, const ZydisDecodedOperand *mem,
                              int store)
{
    ZydisRegister base = mem->mem.base;
    if (base == ZYDIS_REGISTER_SI || base == ZYDIS_REGISTER_DI) {
        /* The address-size prefix selects the low half of the x86 index. */
        const ZydisEncoderRequest index = {
            .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_MOVZX,
            .operand_count = 2, .operands = {native_register(ZYDIS_REGISTER_R10D), native_register(base)}
        };
        if (!emit_request(writer, &index))
            return 0;
        base = ZYDIS_REGISTER_R10D;
    }
    const unsigned memory = store ? 0 : 1;
    ZydisEncoderRequest request = {
        .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = mnemonic, .operand_count = 2
    };
    request.operands[memory] = stack_slot(base, mem->size / 8);
    request.operands[1 - memory] = native_register(reg);
    return emit_memory_access(writer, &request, memory, mem->mem.segment, block, pc);
}

static int emit_string_advance(NativeBlockWriter *writer, const ZydisDecodedOperand *mem)
{
    const ZydisRegister index = mem->mem.base;
    const int destination = index == ZYDIS_REGISTER_EDI || index == ZYDIS_REGISTER_DI;
    const int narrow = index == ZYDIS_REGISTER_SI || index == ZYDIS_REGISTER_DI;
    /* lea [e]si,[rsi+r10] or lea [e]di,[rdi+r10], with a width prefix
     * only when the guest instruction must preserve the index's high word. */
    const uint8_t advance[] = {0x66, 0x42, 0x8d, destination ? 0x3c : 0x34, destination ? 0x17 : 0x16};
    const size_t start = narrow ? 0 : 1;
    return emit(writer, advance + start, sizeof advance - start);
}

static int emit_string_operation(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                                 const ZydisDecodedOperand *operands, Smt9NativeBlockSize *block, uint32_t pc)
{
    const ZydisDecodedOperand *source = NULL, *destination = NULL;
    for (unsigned i = 0; i < instruction->operand_count; ++i) {
        const ZydisDecodedOperand *operand = operands + i;
        if (operand->type != ZYDIS_OPERAND_TYPE_MEMORY)
            continue;
        if (operand->mem.base == ZYDIS_REGISTER_ESI || operand->mem.base == ZYDIS_REGISTER_SI)
            source = operand;
        if (operand->mem.base == ZYDIS_REGISTER_EDI || operand->mem.base == ZYDIS_REGISTER_DI)
            destination = operand;
    }
    const unsigned width = (source ? source->size : destination ? destination->size : 0) / 8;
    const ZydisRegister accumulator[] = {ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_AL, ZYDIS_REGISTER_AX,
                                         ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_EAX};
    const ZydisRegister temporary[] = {ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_R13B, ZYDIS_REGISTER_R13W,
                                       ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_R13D};
    if (width >= sizeof accumulator / sizeof *accumulator || !accumulator[width])
        return 0;

    const unsigned opcode = instruction->opcode;
    if (opcode < 0xa4 || opcode > 0xaf || opcode == 0xa8 || opcode == 0xa9)
        return 0;
    const int compares = (opcode >= 0xa6 && opcode <= 0xa7) || opcode >= 0xae;
    const ZydisRegister reg = source && destination ? temporary[width] : accumulator[width];
    const size_t retry_offset = writer->used;
    if (source && !emit_string_access(writer, block, pc, ZYDIS_MNEMONIC_MOV, reg, source, 0))
        return 0;
    const ZydisRegister comparison_value[] = {ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_R11B, ZYDIS_REGISTER_R11W,
                                               ZYDIS_REGISTER_NONE, ZYDIS_REGISTER_R11D};
    /* Keep the memory operand a MOV for the existing MMIO read decoder.
     * The host CMP then computes every flag, including AF and OF. */
    if (destination && !emit_string_access(writer, block, pc, ZYDIS_MNEMONIC_MOV,
                                           compares ? comparison_value[width] : reg, destination, !compares))
        return 0;
    if (source && destination) {
        Smt9NativeBlockFault *site = &block->faults[block->fault_count - 1];
        const size_t distance = site->host_offset - retry_offset;
        if (distance > UINT8_MAX)
            return 0;
        site->retry_distance = (uint8_t)distance;
    }
    if (compares) {
        const ZydisEncoderRequest compare = {
            .machine_mode = ZYDIS_MACHINE_MODE_LONG_64, .mnemonic = ZYDIS_MNEMONIC_CMP,
            .operand_count = 2, .operands = {native_register(reg), native_register(comparison_value[width])}
        };
        if (!emit_request(writer, &compare))
            return 0;
    }
    const uint8_t advance[] = {
        0x9c, 0x41, 0x5b,                              /* pushfq; pop r11 */
        0x41, 0xba, (uint8_t)width, 0, 0, 0,           /* mov r10d,width */
        0x4d, 0x8b, 0x06,                              /* mov r8,[r14] */
        0x41, 0x83, 0x78, offsetof(RecompGprState, r_df), 0, /* cmp dword ptr [r8+df],0 */
        0x74, 0x03, 0x41, 0xf7, 0xda,                 /* je +3; neg r10d */
        0x41, 0x53, 0x9d                               /* push r11; popfq */
    };
    return emit(writer, advance, sizeof advance) &&
           (!source || emit_string_advance(writer, source)) &&
           (!destination || emit_string_advance(writer, destination));
}

static int emit_repeat_operation(NativeBlockWriter *writer, const ZydisDecodedInstruction *instruction,
                                 const ZydisDecodedOperand *operands, Smt9NativeBlockSize *block, uint32_t pc)
{
    const unsigned opcode = instruction->opcode;
    const int compares = opcode == 0xa6 || opcode == 0xa7 || opcode == 0xae || opcode == 0xaf;
    const int uses_source = opcode >= 0xa4 && opcode <= 0xa7;
    const int unequal = (instruction->attributes & ZYDIS_ATTRIB_HAS_REPNE) != 0;
    const uint64_t valid_prefix = compares ? ZYDIS_ATTRIB_HAS_REPE | ZYDIS_ATTRIB_HAS_REPNE : ZYDIS_ATTRIB_HAS_REP;
    /* The hardware chunk has one shared address bound for a flat operand. */
    if (!(instruction->attributes & valid_prefix) || instruction->address_width != 32 ||
        (uses_source && (instruction->attributes & ZYDIS_ATTRIB_HAS_SEGMENT_FS)) ||
        (!compares && !uses_source && opcode != 0xaa && opcode != 0xab))
        return 0;

    const unsigned width = operands[0].size;
    if (width != 8 && width != 16 && width != 32)
        return 0;
    const uint32_t form = (uses_source ? SMT9_NATIVE_REPEAT_SOURCE : 0) |
        (compares ? SMT9_NATIVE_REPEAT_COMPARE : 0) | (unequal ? SMT9_NATIVE_REPEAT_NE : 0) |
        (width == 32 ? 2 : width == 16);

    const uintptr_t helper = (uintptr_t)smt9_native_block_repeat;
    const uint8_t empty[] = {0x67, 0xe3, 0}; /* jecxz end */
    const uint8_t stop[] = {unequal ? 0x74 : 0x75, 0}; /* je/jne end */
    const uint8_t compare_pc[] = {0x41, 0xc7, 0x46, offsetof(Smt9NativeBlockRun, repeat_compare_pc)};
    const uint8_t compare_flags[] = {
        0x9c, 0x41, 0x5a, /* pushfq; pop r10 */
        0x45, 0x89, 0x56, offsetof(Smt9NativeBlockRun, repeat_compare_flags)
    };
    const uint8_t site_reg[] = {0x41, 0xb8}; /* mov r8d,guest pc */
    const uint8_t form_reg[] = {0x41, 0xb9}; /* mov r9d,form */
    const uint8_t target_reg[] = {0x49, 0xba}; /* mov r10,helper */
    const uint8_t call[] = {0x41, 0xff, 0xd2}; /* call r10 */
    const uint8_t step[] = {0x8d, 0x49, 0xff}; /* lea ecx,[rcx-1] */
    const uint8_t loop[] = {0xeb, 0};
    const size_t entry = writer->used;
    const uint32_t clear = 0;

    /* Intel restores the original flags on a fault inside repeated compares.
     * Hardware chunks and device elements are here one guest instruction. */
    if (!emit(writer, empty, sizeof empty) ||
        (compares && (!emit(writer, compare_pc, sizeof compare_pc) || !emit(writer, &pc, sizeof pc) ||
                      !emit(writer, compare_flags, sizeof compare_flags))))
        return 0;
    const size_t iteration = writer->used;
    if (!emit(writer, site_reg, sizeof site_reg) || !emit(writer, &pc, sizeof pc) ||
        !emit(writer, form_reg, sizeof form_reg) || !emit(writer, &form, sizeof form) ||
        !emit(writer, target_reg, sizeof target_reg) || !emit(writer, &helper, sizeof helper) ||
        !emit(writer, call, sizeof call))
        return 0;
    const size_t after_chunk = writer->used;
    /* At an aperture or address wrap, process one element via the normal
     * two-access emitter. Its retry and device decoding rules still apply. */
    if (!emit(writer, empty, sizeof empty) || (compares && !emit(writer, stop, sizeof stop)) ||
        !emit_string_operation(writer, instruction, operands, block, pc) ||
        !emit(writer, step, sizeof step))
        return 0;
    const size_t after_element = writer->used;
    if ((compares && !emit(writer, stop, sizeof stop)) || !emit(writer, empty, sizeof empty) ||
        !emit(writer, loop, sizeof loop))
        return 0;
    const size_t finish = writer->used;
    if (compares && (!emit(writer, compare_pc, sizeof compare_pc) || !emit(writer, &clear, sizeof clear)))
        return 0;
    if (writer->used - entry - sizeof empty > INT8_MAX || finish - iteration > 128)
        return 0;

    writer->output[entry + sizeof empty - 1] = (uint8_t)(writer->used - entry - sizeof empty);
    writer->output[after_chunk + sizeof empty - 1] = (uint8_t)(finish - after_chunk - sizeof empty);
    if (compares) {
        writer->output[after_chunk + sizeof empty + sizeof stop - 1] =
            (uint8_t)(finish - after_chunk - sizeof empty - sizeof stop);
        writer->output[after_element + sizeof stop - 1] = (uint8_t)(finish - after_element - sizeof stop);
    }
    writer->output[finish - sizeof loop - 1] = sizeof loop;
    writer->output[finish - 1] = (uint8_t)(-(int)(finish - iteration));
    return 1;
}

static int emit_integer_operation(NativeBlockWriter *writer,
                                  const ZydisDecodedInstruction *instruction,
                                  const ZydisDecodedOperand *operands,
                                  Smt9NativeBlockSize *block, uint32_t pc)
{
    if (instruction->mnemonic == ZYDIS_MNEMONIC_NOP)
        return 1;
    if (!integer_operation(instruction->mnemonic) ||
        (instruction->mnemonic == ZYDIS_MNEMONIC_BSWAP && instruction->operand_width != 32))
        return 0;
    ZydisEncoderRequest request;
    if (!ZYAN_SUCCESS(ZydisEncoderDecodedInstructionToEncoderRequest(
            instruction, operands, instruction->operand_count_visible, &request)))
        return 0;
    request.machine_mode = ZYDIS_MACHINE_MODE_LONG_64;
    int memory = -1;
    for (uint8_t i = 0; i < request.operand_count; ++i) {
        ZydisEncoderOperand *operand = &request.operands[i];
        if (operand->type == ZYDIS_OPERAND_TYPE_IMMEDIATE)
            continue;
        if (operand->type == ZYDIS_OPERAND_TYPE_MEMORY) {
            if (memory >= 0 || instruction->address_width != 32 ||
                (operands[i].mem.type != ZYDIS_MEMOP_TYPE_MEM && operands[i].mem.type != ZYDIS_MEMOP_TYPE_AGEN))
                return 0;
            operand->mem.base = guest_register(operand->mem.base);
            operand->mem.index = guest_register(operand->mem.index);
            memory = i;
            continue;
        }
        if (operand->type != ZYDIS_OPERAND_TYPE_REGISTER)
            return 0;
        const ZydisRegister guest = operand->reg.value;
        const ZydisRegisterClass kind = ZydisRegisterGetClass(guest);
        if (kind != ZYDIS_REGCLASS_GPR8 && kind != ZYDIS_REGCLASS_GPR16 && kind != ZYDIS_REGCLASS_GPR32)
            return 0;
        operand->reg.value = guest_register(guest);
    }
    if (is_integer_divide(instruction->mnemonic)) {
        const uint8_t save_flags[] = {0x9c, 0x41, 0x5b}; /* pushfq; pop r11 */
        const uint8_t restore_flags[] = {0x41, 0x53, 0x9d}; /* push r11; popfq */
        /* Like the static Win64 path, preserve arithmetic flags across DIV. */
        return emit(writer, save_flags, sizeof save_flags) &&
               (memory < 0 ? emit_faultable_instruction(writer, &request, block, pc, SMT9_NATIVE_FAULT_DIVIDE)
                           : emit_memory_access(writer, &request, (unsigned)memory, operands[memory].mem.segment, block, pc)) &&
               emit(writer, restore_flags, sizeof restore_flags);
    }
    if (memory < 0)
        return emit_request(writer, &request);
    if (instruction->mnemonic == ZYDIS_MNEMONIC_LEA) {
        request.prefixes &= ~ZYDIS_ATTRIB_HAS_SEGMENT;
        request.address_size_hint = ZYDIS_ADDRESS_SIZE_HINT_32;
        return emit_request(writer, &request);
    }

    if (request.operand_count == 2 && request.operands[1 - memory].type == ZYDIS_OPERAND_TYPE_REGISTER) {
        const ZydisRegister reg = request.operands[1 - memory].reg.value;
        if ((reg == ZYDIS_REGISTER_AH || reg == ZYDIS_REGISTER_BH ||
             reg == ZYDIS_REGISTER_CH || reg == ZYDIS_REGISTER_DH) &&
            (request.mnemonic == ZYDIS_MNEMONIC_MOV || request.mnemonic == ZYDIS_MNEMONIC_CMP ||
             request.mnemonic == ZYDIS_MNEMONIC_TEST))
            return emit_high_byte_memory(writer, &request, (unsigned)memory, reg, operands[memory].mem.segment, block, pc);
    }
    if (bit_test_operation(instruction->mnemonic) && operands[1].type == ZYDIS_OPERAND_TYPE_REGISTER)
        return emit_indexed_bit_test(writer, &request, operands[0].mem.segment, block, pc);
    return emit_memory_access(writer, &request, (unsigned)memory, operands[memory].mem.segment, block, pc);
}

int smt9_compile_native_block(uint32_t pc, const uint8_t *guest, size_t readable,
                             const Smt9NativeBlockGates *gates,
                             uint8_t *output, size_t capacity, Smt9NativeBlockSize *size)
{
    *size = (Smt9NativeBlockSize){0};
    ZydisDecoder decoder;
    if (!ZYAN_SUCCESS(ZydisDecoderInit(&decoder, ZYDIS_MACHINE_MODE_LEGACY_32, ZYDIS_STACK_WIDTH_32)))
        return 0;

    NativeBlockWriter writer = {output, capacity, 0};
    Smt9NativeBlockSize block = {0};
    size_t offset = 0;
    int ended = 0;
    for (unsigned count = 0; count < SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS; ++count) {
        ZydisDecodedInstruction instruction;
        ZydisDecodedOperand operands[ZYDIS_MAX_OPERAND_COUNT];
        if (offset >= readable ||
            !ZYAN_SUCCESS(ZydisDecoderDecodeFull(&decoder, guest + offset, readable - offset,
                                                 &instruction, operands)))
            return 0;
        const uint32_t current = pc + (uint32_t)offset;
        const int pushad = instruction.mnemonic == ZYDIS_MNEMONIC_PUSHAD;
        const int popad = instruction.mnemonic == ZYDIS_MNEMONIC_POPAD;
        /* End at an instruction boundary before exhausting the fault map. */
        const unsigned accesses = pushad ? 8 : popad ? 7 : 2;
        if (block.fault_count + accesses > sizeof block.faults / sizeof *block.faults)
            break;
        offset += instruction.length;
        if (pushad || popad) {
            if (instruction.operand_width != 32 || !emit_stack_bank(&writer, pushad, &block, current))
                return 0;
            continue;
        }
        const uint32_t next = pc + (uint32_t)offset;
        if (instruction.mnemonic == ZYDIS_MNEMONIC_PUSH || instruction.mnemonic == ZYDIS_MNEMONIC_POP ||
            instruction.mnemonic == ZYDIS_MNEMONIC_LEAVE) {
            if (!emit_stack_operation(&writer, &instruction, operands, &block, current))
                return 0;
            continue;
        }
        if (instruction.mnemonic == ZYDIS_MNEMONIC_CLD || instruction.mnemonic == ZYDIS_MNEMONIC_STD) {
            if (!emit_direction(&writer, instruction.mnemonic == ZYDIS_MNEMONIC_STD))
                return 0;
            continue;
        }
        switch (instruction.meta.category) {
        case ZYDIS_CATEGORY_STRINGOP: {
            const int repeat = (instruction.attributes &
                (ZYDIS_ATTRIB_HAS_REP | ZYDIS_ATTRIB_HAS_REPE | ZYDIS_ATTRIB_HAS_REPNE)) != 0;
            const int emitted = repeat
                ? emit_repeat_operation(&writer, &instruction, operands, &block, current)
                : emit_string_operation(&writer, &instruction, operands, &block, current);
            if (!emitted)
                return 0;
            continue;
        }
        case ZYDIS_CATEGORY_RET: {
            if (instruction.mnemonic != ZYDIS_MNEMONIC_RET ||
                instruction.meta.branch_type == ZYDIS_BRANCH_TYPE_FAR ||
                instruction.operand_width == 16)
                return 0;
            const uint32_t bytes = 4 + (instruction.operand_count_visible ? (uint16_t)operands[0].imm.value.u : 0);
            ended = emit_transfer_word(&writer, bytes) && emit_transfer(&writer, current, gates->ret);
            break;
        }
        case ZYDIS_CATEGORY_CALL:
        case ZYDIS_CATEGORY_COND_BR:
        case ZYDIS_CATEGORY_UNCOND_BR:
            ended = emit_branch(&writer, &instruction, operands, current, next, gates, &block);
            break;
        default:
            if (!emit_integer_operation(&writer, &instruction, operands, &block, current))
                return 0;
            continue;
        }
        if (!ended)
            return 0;
        break;
    }
    if (!ended && !emit_transfer(&writer, pc + (uint32_t)offset, gates->jump))
        return 0;
    block.guest_bytes = offset;
    block.host_bytes = writer.used;
    *size = block;
    return 1;
}
