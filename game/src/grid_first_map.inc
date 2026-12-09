extern const unsigned char gsp_mem_000F5182[];
extern const unsigned char gsp_mem_000F5185[];
extern const unsigned char gsp_mem_000F518B[];
extern const unsigned char gsp_mem_000F518F[];
extern const unsigned char gsp_mem_000F519D[];
extern const unsigned char gsp_mem_000F51A1[];
extern const unsigned char gsp_mem_000F51A4[];
extern const unsigned char gsp_mem_000F51AA[];
extern const unsigned char gsp_mem_000F51B0[];
extern const unsigned char gsp_mem_000F51B6[];
extern const unsigned char gsp_mem_000F51C0[];
extern const unsigned char gsp_mem_000F51C3[];
extern const unsigned char gsp_mem_000F51C6[];
extern const unsigned char gsp_mem_000F51C9[];
extern const unsigned char gsp_mem_000F51CC[];
extern const unsigned char gsp_mem_000F51D2[];
extern const unsigned char gsp_mem_000F51D5[];
extern const unsigned char gsp_mem_000F51D8[];
extern const unsigned char gsp_mem_000F51E2[];
extern const unsigned char gsp_mem_000F51E6[];
extern const unsigned char gsp_mem_000F51EC[];
extern const unsigned char gsp_mem_000F51F0[];
extern const unsigned char gsp_mem_000F51F4[];
extern const unsigned char gsp_mem_000F51F8[];
extern const unsigned char gsp_mem_000F51FE[];
extern const unsigned char gsp_mem_000F5204[];
extern const unsigned char gsp_mem_000F520A[];
extern const unsigned char gsp_mem_000F5211[];
extern const unsigned char gsp_mem_000F5218[];
extern const unsigned char gsp_mem_000F521C[];
extern const unsigned char gsp_mem_000F521F[];
extern const unsigned char gsp_mem_000F5223[];
extern const unsigned char gsp_mem_000F5226[];
extern const unsigned char gsp_mem_000F522C[];
extern const unsigned char gsp_mem_000F5230[];
extern const unsigned char gsp_mem_000F5234[];
extern const unsigned char gsp_mem_000F5238[];
extern const unsigned char gsp_mem_000F523C[];
extern const unsigned char gsp_mem_000F523F[];
extern const unsigned char gsp_mem_000F5244[];
extern const unsigned char gsp_mem_000F524A[];
extern const unsigned char gsp_mem_000F5250[];
extern const unsigned char gsp_mem_000F5255[];
extern const unsigned char gsp_mem_000F5262[];
extern const unsigned char gsp_mem_000F526B[];
extern const unsigned char gsp_mem_000F5273[];
#define GRID_FIRST_KNOWN(p) (((p)==(uintptr_t)gsp_mem_000F5182) || ((p)==(uintptr_t)gsp_mem_000F5185) || ((p)==(uintptr_t)gsp_mem_000F518B) || ((p)==(uintptr_t)gsp_mem_000F518F) || ((p)==(uintptr_t)gsp_mem_000F519D) || ((p)==(uintptr_t)gsp_mem_000F51A1) || ((p)==(uintptr_t)gsp_mem_000F51A4) || ((p)==(uintptr_t)gsp_mem_000F51AA) || ((p)==(uintptr_t)gsp_mem_000F51B0) || ((p)==(uintptr_t)gsp_mem_000F51B6) || ((p)==(uintptr_t)gsp_mem_000F51C0) || ((p)==(uintptr_t)gsp_mem_000F51C3) || ((p)==(uintptr_t)gsp_mem_000F51C6) || ((p)==(uintptr_t)gsp_mem_000F51C9) || ((p)==(uintptr_t)gsp_mem_000F51CC) || ((p)==(uintptr_t)gsp_mem_000F51D2) || ((p)==(uintptr_t)gsp_mem_000F51D5) || ((p)==(uintptr_t)gsp_mem_000F51D8) || ((p)==(uintptr_t)gsp_mem_000F51E2) || ((p)==(uintptr_t)gsp_mem_000F51E6) || ((p)==(uintptr_t)gsp_mem_000F51EC) || ((p)==(uintptr_t)gsp_mem_000F51F0) || ((p)==(uintptr_t)gsp_mem_000F51F4) || ((p)==(uintptr_t)gsp_mem_000F51F8) || ((p)==(uintptr_t)gsp_mem_000F51FE) || ((p)==(uintptr_t)gsp_mem_000F5204) || ((p)==(uintptr_t)gsp_mem_000F520A) || ((p)==(uintptr_t)gsp_mem_000F5211) || ((p)==(uintptr_t)gsp_mem_000F5218) || ((p)==(uintptr_t)gsp_mem_000F521C) || ((p)==(uintptr_t)gsp_mem_000F521F) || ((p)==(uintptr_t)gsp_mem_000F5223) || ((p)==(uintptr_t)gsp_mem_000F5226) || ((p)==(uintptr_t)gsp_mem_000F522C) || ((p)==(uintptr_t)gsp_mem_000F5230) || ((p)==(uintptr_t)gsp_mem_000F5234) || ((p)==(uintptr_t)gsp_mem_000F5238) || ((p)==(uintptr_t)gsp_mem_000F523C) || ((p)==(uintptr_t)gsp_mem_000F523F) || ((p)==(uintptr_t)gsp_mem_000F5244) || ((p)==(uintptr_t)gsp_mem_000F524A) || ((p)==(uintptr_t)gsp_mem_000F5250) || ((p)==(uintptr_t)gsp_mem_000F5255) || ((p)==(uintptr_t)gsp_mem_000F5262) || ((p)==(uintptr_t)gsp_mem_000F526B) || ((p)==(uintptr_t)gsp_mem_000F5273))
#define GRID_FIRST_RESOLVE() do {\
if(c->Rip==(uintptr_t)gsp_mem_000F5182){pc=0xF5182;fip=entry.instruction_pointer;fdp=entry.data_pointer;fop=entry.opcode;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5185){pc=0xF5185;fip=0xF5182;fdp=(uint32_t)(28+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F518B){pc=0xF518B;fip=0xF5185;fdp=(uint32_t)(3263132);fop=0x35;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F518F){pc=0xF518F;fip=0xF5185;fdp=(uint32_t)(3263132);fop=0x35;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F519D){pc=0xF519D;fip=0xF5185;fdp=(uint32_t)(3263132);fop=0x35;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51A1){pc=0xF51A1;fip=0xF519D;fdp=(uint32_t)(28+g.esp);fop=0x15C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51A4){pc=0xF51A4;fip=0xF51A1;fdp=(uint32_t)(32+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51AA){pc=0xF51AA;fip=0xF51A4;fdp=(uint32_t)(3264092);fop=0x35;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51B6){pc=0xF51B6;fip=0xF51B0;fdp=(uint32_t)(16+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51C6){pc=0xF51C6;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51C9){pc=0xF51C9;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51CC){pc=0xF51CC;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51D2){pc=0xF51D2;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51D5){pc=0xF51D5;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51D8){pc=0xF51D8;fip=0xF51C3;fdp=(uint32_t)(20+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51F0){pc=0xF51F0;fip=0xF51EC;fdp=(uint32_t)(32+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51F4){pc=0xF51F4;fip=0xF51F0;fdp=(uint32_t)(32+g.esp);fop=0x15C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51F8){pc=0xF51F8;fip=0xF51F4;fdp=(uint32_t)(32+g.esp);fop=0x144;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F51FE){pc=0xF51FE;fip=0xF51FC;fdp=(uint32_t)(28+g.esp);fop=0x6C1;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5204){pc=0xF5204;fip=0xF51FE;fdp=(uint32_t)(64+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5211){pc=0xF5211;fip=0xF520A;fdp=(uint32_t)(32+g.esp);fop=0x15C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5218){pc=0xF5218;fip=0xF5211;fdp=(uint32_t)(32+g.esp);fop=0x74;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F521C){pc=0xF521C;fip=0xF5211;fdp=(uint32_t)(32+g.esp);fop=0x74;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F521F){pc=0xF521F;fip=0xF521C;fdp=(uint32_t)(8+g.ecx);fop=0x159;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5223){pc=0xF5223;fip=0xF521F;fdp=(uint32_t)(32+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5226){pc=0xF5226;fip=0xF521F;fdp=(uint32_t)(32+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F522C){pc=0xF522C;fip=0xF521F;fdp=(uint32_t)(32+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5230){pc=0xF5230;fip=0xF522C;fdp=(uint32_t)(32+g.esp);fop=0x15C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5234){pc=0xF5234;fip=0xF5230;fdp=(uint32_t)(32+g.esp);fop=0x144;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5238){pc=0xF5238;fip=0xF5234;fdp=(uint32_t)(20+g.esp);fop=0x44;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F523C){pc=0xF523C;fip=0xF5238;fdp=(uint32_t)(36+g.esp);fop=0x4C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F523F){pc=0xF523F;fip=0xF523C;fdp=(uint32_t)(24+g.ebp);fop=0x145;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5244){pc=0xF5244;fip=0xF5242;fdp=(uint32_t)(20+g.eax);fop=0x6C1;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F524A){pc=0xF524A;fip=0xF5244;fdp=(uint32_t)(68+g.esp);fop=0x344;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5255){pc=0xF5255;fip=0xF5250;fdp=(uint32_t)(32+g.esp);fop=0x15C;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5262){pc=0xF5262;fip=0xF5255;fdp=(uint32_t)(32+g.esp);fop=0x74;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F526B){pc=0xF526B;fip=0xF5262;fdp=(uint32_t)(-16+g.ecx);fop=0x159;goto resolved;}\
if(c->Rip==(uintptr_t)gsp_mem_000F5273){pc=0xF5273;fip=0xF5262;fdp=(uint32_t)(-16+g.ecx);fop=0x159;goto resolved;}\
} while(0)
