static const ArchiveCase *active;
static uint64_t expected_site;
static const char *archive_path;
static int loading;

static void *field_address(RecompContFrame *frame, unsigned index) {
    assert(index < frame->local_count);
    if (frame->relative_locals) {
        const RecompContLocalOffset *field = &frame->locals.relative[index];
        assert(!strcmp(field->name, active->names[index]) && field->size == sizeof(uint32_t));
        return (char *)frame + field->offset;
    }
    const RecompContLocal *field = &frame->locals.absolute[index];
    assert(!strcmp(field->name, active->names[index]) && field->size == sizeof(uint32_t));
    return field->address;
}

static uint32_t marker(unsigned index) {
    return 0xA55A0011u + 0x10101u * index;
}

static void inspect_metadata(RecompContFrame *frame, uint64_t resume) {
    assert(frame->function == active->id && frame->local_count == active->fields);
    /* Call and tail sites have a suspended child. A loop site is itself a leaf. */
    int has_child = (expected_site >> 32) != 2;
    RecompContFrame child;
    if (loading) {
        assert(resume == expected_site);
        for (unsigned i = 0; i < frame->local_count; ++i) {
            uint32_t value;
            memcpy(&value, field_address(frame, i), sizeof value);
            assert(value == marker(i));
        }
        if (has_child) {
            assert(recomp_cont_enter(&child, 0xF0010001u, NULL, 0) == 0x2F0010001ULL);
            recomp_cont_leave(&child);
        }
        return;
    }
    assert(!resume);
    for (unsigned i = 0; i < frame->local_count; ++i) {
        uint32_t value = marker(i);
        memcpy(field_address(frame, i), &value, sizeof value);
    }
    recomp_cont_site(frame, expected_site);
    if (has_child) {
        assert(!recomp_cont_enter(&child, 0xF0010001u, NULL, 0));
        recomp_cont_site(&child, 0x2F0010001ULL);
    }
    FILE *out = fopen(archive_path, "wb");
    assert(out && recomp_cont_snapshot_ready() && recomp_cont_save(out) && !fclose(out));
    if (has_child) recomp_cont_leave(&child);
    recomp_cont_site(frame, 0);
}

static void compare_archives(void) {
    FILE *a = fopen("old.cont", "rb"), *b = fopen("new.cont", "rb");
    assert(a && b);
    int x, y;
    do {
        x = fgetc(a);
        y = fgetc(b);
        assert(x == y);
    } while (x != EOF);
    assert(!ferror(a) && !ferror(b) && !fclose(a) && !fclose(b));
}

int main(void) {
    const char *paths[] = {"old.cont", "new.cont"};
    unsigned checks = 0;
    for (unsigned f = 0; f < sizeof cases / sizeof cases[0]; ++f) {
        active = &cases[f];
        void (*entry[])(void) = {active->old_entry, active->new_entry};
        for (unsigned s = 0; s < active->site_count; ++s) {
            expected_site = active->sites[s];
            loading = 0;
            for (unsigned writer = 0; writer < 2; ++writer) {
                archive_path = paths[writer];
                entry[writer]();
                assert(!recomp_cont_current());
            }
            compare_archives();
            loading = 1;
            for (unsigned writer = 0; writer < 2; ++writer) {
                for (unsigned reader = 0; reader < 2; ++reader) {
                    FILE *in = fopen(paths[writer], "rb");
                    assert(in && recomp_cont_load(in) && !fclose(in));
                    entry[reader]();
                    assert(!recomp_cont_current());
                    ++checks;
                }
            }
        }
    }
    printf("PASS %u actual entry constructor restore checks\n", checks);
    return 0;
}
