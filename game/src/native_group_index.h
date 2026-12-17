#pragma once

#include <stdint.h>
#include <stdlib.h>

typedef struct {
    uint64_t key;
    size_t value;
} NativeGroupIndexSlot;

typedef struct {
    NativeGroupIndexSlot *slots;
    size_t mask;
} NativeGroupIndex;

/* Zero is the empty key and the missing value. Build before guest threads
 * start, then keep the table read-only for exception and resume handlers. */
static inline int native_group_index_allocate(NativeGroupIndex *index, size_t count)
{
    size_t capacity = 16;
    while (count > capacity - capacity / 3) {
        if (capacity > SIZE_MAX / 2)
            return 0;
        capacity *= 2;
    }
    index->slots = calloc(capacity, sizeof *index->slots);
    index->mask = capacity - 1;
    return index->slots != NULL;
}

static inline NativeGroupIndexSlot *native_group_index_slot(const NativeGroupIndex *index, uint64_t key)
{
    /* Mix the owner and the guest address with one multiply. Take the
     * high word so low alignment bits do not dictate the initial slot. */
    const uint64_t mixed = key * UINT64_C(0x9e3779b97f4a7c15);
    size_t slot = (size_t)(mixed >> 32) & index->mask;
    /* With a power-of-two capacity, successive increments 1, 2, 3, ...
     * visit every slot once before repeating a slot. */
    size_t step = 1;
    while (index->slots[slot].key && index->slots[slot].key != key)
        slot = (slot + step++) & index->mask;
    return index->slots + slot;
}

static inline void native_group_index_add(NativeGroupIndex *index, uint64_t key, size_t value)
{
    if (!key)
        return;
    NativeGroupIndexSlot *slot = native_group_index_slot(index, key);
    if (!slot->key)
        *slot = (NativeGroupIndexSlot){key, value};
}

static inline size_t native_group_index_find(const NativeGroupIndex *index, uint64_t key)
{
    return key ? native_group_index_slot(index, key)->value : 0;
}
