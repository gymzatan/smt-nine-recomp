#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <xmmintrin.h>
#include "recomp_types.h"

extern unsigned smt9_pose_f32_compare(double,double);

__declspec(noinline) static unsigned original_compare(double left,double right)
{
    int code=recomp_fcmp(left,right);
    return RECOMP_FCMP_CC(code) | (unsigned)(uint8_t)code;
}

typedef struct {
    unsigned result, status, exception;
} Observation;

__declspec(noinline) static Observation evaluate(uint32_t left, uint32_t right,
                                                 unsigned csr, int native)
{
    float a,b;
    memcpy(&a,&left,sizeof(a));
    memcpy(&b,&right,sizeof(b));
    Observation result={0};
    const unsigned saved=_mm_getcsr();
    __try {
        _mm_setcsr(csr);
        /* The game's first operand is widened on FLD, then its other memory
           operand is widened at FCOMP. Retain both conversion boundaries. */
        volatile double lhs=(double)a;
        volatile double rhs=(double)b;
        result.result=native ? smt9_pose_f32_compare(lhs,rhs) : original_compare(lhs,rhs);
        result.status=_mm_getcsr() & 0x3f;
    } __except(EXCEPTION_EXECUTE_HANDLER) {
        result.exception=GetExceptionCode();
    }
    _mm_setcsr(saved);
    return result;
}

int main(void)
{
    static const uint32_t inputs[]={
        0,0x80000000,1,0x80000001,0x007fffff,0x00800000,0x80800000,
        0x3f800000,0xbf800000,0x3f800001,0x7f7fffff,0xff7fffff,
        0x7f800000,0xff800000,0x7fc00000,0xffc01234,0x7f800001,0xff800001
    };
    unsigned checks=0,exceptions=0;
    for(unsigned rc=0;rc<4;rc++)
    for(unsigned denorm=0;denorm<4;denorm++)
    for(unsigned enabled=0;enabled<4;enabled++) {
        unsigned csr=(0x1f80u | (rc<<13) | ((denorm&1)<<6) | ((denorm>>1)<<15)) & ~(enabled<<7);
        for(unsigned i=0;i<sizeof(inputs)/sizeof(*inputs);i++)
        for(unsigned j=0;j<sizeof(inputs)/sizeof(*inputs);j++) {
            Observation before=evaluate(inputs[i],inputs[j],csr,0);
            Observation after=evaluate(inputs[i],inputs[j],csr,1);
            if(before.result!=after.result || before.status!=after.status || before.exception!=after.exception) {
                printf("Mismatch operands %08x %08x, MXCSR %04x: %04x/%02x/%08x vs %04x/%02x/%08x\n",
                       inputs[i],inputs[j],csr,before.result,before.status,before.exception,after.result,after.status,after.exception);
                return 1;
            }
            checks++;
            exceptions+=(before.exception!=0);
        }
    }
    printf("%u comparison cases matched; %u raised matching exceptions\n",checks,exceptions);
    return 0;
}
