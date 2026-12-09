"""The real wait wrapper must accept a completed final timeout interval."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture(scope='module')
def wait_timeout_probe(tmp_path_factory):
    root = Path(__file__).resolve().parents[2]
    source = (root / 'src/kernel/kernel_sync.c').read_text(encoding='utf-8')
    body = source[source.index('static DWORD checkpoint_wait('):source.index('NTSTATUS __stdcall xbox_NtSignalAndWaitForSingleObjectEx(')]
    program = r'''
#include <windows.h>
#include <mmsystem.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <assert.h>
static int simulated=1,tracked=1,pause_once;
static DWORD calls,last_slice,forced_result=WAIT_TIMEOUT,restored=INFINITE;
static unsigned tick_reads,checkpoint_boundaries,apc_calls,timeouts_before_result;
static ULONGLONG wall,waited;
static ULONGLONG observed_tick(void) {++tick_reads;return simulated?wall/16*16:GetTickCount64();}
static DWORD observed_sleep(DWORD ms,BOOL alertable) {
    ++calls;last_slice=ms;
    if(!simulated)return SleepEx(ms,alertable);
    assert(ms!=INFINITE && calls<1000);wall+=ms;waited+=ms;
    if(timeouts_before_result){--timeouts_before_result;return 0;}
    return forced_result==WAIT_TIMEOUT?0:forced_result;
}
static DWORD observed_objects(DWORD count,const HANDLE *objects,BOOL all,DWORD ms,BOOL alertable) {
    assert(count && objects && all==(count==2));
    DWORD result=observed_sleep(ms,alertable);
    return result?result:WAIT_TIMEOUT;
}
static DWORD observed_object(HANDLE object,DWORD ms,BOOL alertable) {
    return observed_objects(1,&object,FALSE,ms,alertable);
}
typedef int KPROCESSOR_MODE;
#define UserMode 1
#define XBOX_WAIT_USER_APC 0x10000u
int xbox_ThreadApcsEnabled(void) {return 0;}
uint32_t xbox_QueueThreadWaitBegin(void) {return 0;}
void xbox_QueueThreadWaitEnd(uint32_t queue) {(void)queue;}
int xbox_DeliverThreadApcs(BOOLEAN user) {(void)user;++apc_calls;return 0;}
typedef LONG NTSTATUS;
NTSTATUS xbox_kernel_wait_acquire(ULONG count,const HANDLE *source,HANDLE *owned,uint32_t *tokens) {
    for(ULONG i=0;i<count;i++){owned[i]=source[i];tokens[i]=i;}return 0;
}
void xbox_kernel_wait_release_objects(ULONG count,const uint32_t *tokens) {(void)count;(void)tokens;}
int xbox_kernel_wait_release_cpu(void) {return 0;}
NTSTATUS xbox_kernel_reject_timer_signal(HANDLE h) {(void)h;return 0;}
int xbox_kernel_wait_signal_done(void) {return 0;}
void xbox_kernel_wait_mark_signalled(void) {}
void xbox_kernel_wait_apc_begin(uint32_t remaining) {(void)remaining;}
void xbox_kernel_wait_apc_end(void) {}
NTSTATUS NTAPI NtSignalAndWaitForSingleObject(HANDLE signal,HANDLE wait,BOOLEAN alertable,PLARGE_INTEGER due) {
    (void)signal;(void)wait;(void)alertable;(void)due;abort();return 0;
}
void guest_cpu_join(void) {}
int xbox_kernel_wait_tracked(void) {return tracked;}
uint32_t xbox_kernel_wait_begin(uint32_t ms) {return restored==INFINITE?ms:restored;}
void xbox_kernel_wait_boundary(uint32_t remaining) {
    (void)remaining;
    ++checkpoint_boundaries;
    if(pause_once){wall+=1600;pause_once=0;}
}
#define GetTickCount64 observed_tick
#define SleepEx observed_sleep
#define WaitForSingleObjectEx observed_object
#define WaitForMultipleObjectsEx observed_objects
''' + body + r'''
#undef GetTickCount64
#undef SleepEx
#undef WaitForSingleObjectEx
#undef WaitForMultipleObjectsEx
int main(int argc,char **argv) {
    assert(argc==2);
    if(!strcmp(argv[1],"native")) {
        simulated=0;LARGE_INTEGER frequency,begin,end;QueryPerformanceFrequency(&frequency);
        for(int period=0;period<2;period++) {
            if(period)assert(timeBeginPeriod(1)==TIMERR_NOERROR);
            for(tracked=0;tracked<2;tracked++) {
                calls=0;QueryPerformanceCounter(&begin);
                for(int i=0;i<20;i++)assert(xbox_checkpoint_wait(0,NULL,FALSE,UserMode,FALSE,2)==WAIT_TIMEOUT);
                QueryPerformanceCounter(&end);
                printf("period=%d tracked=%d calls=%lu elapsed_ms=%.6f\n",period,tracked,calls,(double)(end.QuadPart-begin.QuadPart)*1000/frequency.QuadPart);
            }
            if(period)assert(timeEndPeriod(1)==TIMERR_NOERROR);
        }
        return 0;
    }
    DWORD count=(DWORD)atoi(argv[1]);assert(count<=2);HANDLE objects[2]={(HANDLE)1,(HANDLE)2};
    if(strstr(argv[1],"-infinite")) {
        pause_once=1;timeouts_before_result=1;forced_result=WAIT_IO_COMPLETION;
        DWORD result=xbox_checkpoint_wait(count,objects,count==2,UserMode,TRUE,INFINITE);
        fprintf(stderr,"infinite wait: ticks=%u boundaries=%u apc=%u calls=%lu\n",
                tick_reads,checkpoint_boundaries,apc_calls,calls);
        assert(result==WAIT_IO_COMPLETION && calls==2 && last_slice==10);
        assert(waited==20 && wall==1620 && checkpoint_boundaries==2 && apc_calls==2);
        assert(tick_reads==0);
        return 0;
    }
    for(DWORD ms=0;ms<=10;ms++) {
        for(int pause=0;pause<2;pause++) {
            calls=0;wall=waited=0;pause_once=pause;
            DWORD result=xbox_checkpoint_wait(count,objects,count==2,UserMode,FALSE,ms);
            fprintf(stderr,"count=%lu request=%lu pause=%d calls=%lu waited=%llu result=%lu\n",count,ms,pause,calls,waited,result);
            assert(result==WAIT_TIMEOUT && calls==1 && waited==ms);
        }
    }
    calls=0;wall=waited=0;restored=2;
    assert(xbox_checkpoint_wait(count,objects,count==2,UserMode,FALSE,1000)==WAIT_TIMEOUT);
    assert(calls==1 && waited==2);
    calls=0;wall=waited=0;tick_reads=0;
    assert(xbox_checkpoint_wait(count,objects,count==2,UserMode,FALSE,INFINITE)==WAIT_TIMEOUT);
    assert(calls==1 && waited==2 && tick_reads>0);restored=INFINITE;
    calls=0;wall=waited=0;forced_result=WAIT_IO_COMPLETION;
    assert(xbox_checkpoint_wait(count,objects,count==2,UserMode,TRUE,INFINITE)==WAIT_IO_COMPLETION);
    assert(calls==1 && last_slice==10);
    calls=0;wall=waited=0;forced_result=WAIT_FAILED;
    assert(xbox_checkpoint_wait(count,objects,count==2,UserMode,FALSE,1000)==WAIT_FAILED);
    assert(calls==1 && last_slice==10);
    return 0;
}
'''
    work=tmp_path_factory.mktemp('checkpoint_wait_timeout')
    (work/'probe.c').write_text(program,encoding='utf-8')
    compiler=shutil.which('cl');assert compiler
    result=subprocess.run([compiler,'/nologo','/O2','/UNDEBUG','probe.c','/Fe:probe.exe','/link','winmm.lib'],cwd=work,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    return work/'probe.exe'


@pytest.mark.parametrize('count',[0,1,2])
def test_completed_final_timeout_is_not_repeated(wait_timeout_probe,count):
    result=subprocess.run([str(wait_timeout_probe),str(count)],capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stdout+result.stderr


@pytest.mark.parametrize('count',[0,1,2])
def test_infinite_wait_keeps_polling_without_timeout_clock(wait_timeout_probe,count):
    result=subprocess.run([str(wait_timeout_probe),f'{count}-infinite'],capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stdout+result.stderr


def test_native_short_wait_observation(wait_timeout_probe):
    result=subprocess.run([str(wait_timeout_probe),'native'],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stdout+result.stderr
    print(result.stdout)
