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
    uint64_t mixed = key;
    mixed ^= mixed >> 33;
    mixed *= UINT64_C(0xff51afd7ed558ccd);
    mixed ^= mixed >> 33;
    size_t slot = (size_t)mixed & index->mask;
    while (index->slots[slot].key && index->slots[slot].key != key)
        slot = (slot + 1) & index->mask;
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
