from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_checkpoint_gpu import native_gpu
import os,subprocess,pytest
@pytest.mark.parametrize('backend,scale',[(b,s) for b in ('D3D11','D3D12','Vulkan','OpenGL') for s in (1,2,3)])
def test_depth_ram_alias_writeback_resize_and_checkpoint(native_gpu,tmp_path,backend,scale):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'depth-ram-coherence',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':str(scale),'DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[DEPTH RAM]' in result.stderr

@pytest.mark.parametrize('backend',['D3D11','D3D12','Vulkan','OpenGL'])
def test_depth_read_only_and_repeated_dirty_draw_guard(native_gpu,tmp_path,backend):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'depth-write-guards',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':'1','DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[DEPTH GUARD]' in result.stderr


@pytest.mark.parametrize('backend',['D3D11','Vulkan'])
def test_depth_sample_storage(native_gpu,tmp_path,backend):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'depth-sample-storage',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':'3','DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[DEPTH SAMPLE]' in result.stderr


@pytest.mark.parametrize('backend,scale',[(b,s) for b in ('D3D11','Vulkan') for s in (1,2)])
def test_depth_rebuild_keeps_private_owners_and_publishes_shared_pages(native_gpu,tmp_path,backend,scale):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'depth-rebuild-publication',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':str(scale),'LOCALAPPDATA':str(tmp_path),'DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[DEPTH REBUILD]' in result.stderr


@pytest.mark.parametrize('backend,scale',[('D3D11',1),('D3D12',1),('Vulkan',1),('Vulkan',3),('OpenGL',1)])
def test_fresh_color_target_publishes_only_when_sharing_is_possible(native_gpu,tmp_path,backend,scale):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'color-creation-publication',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':str(scale),'LOCALAPPDATA':str(tmp_path),'DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[COLOR CREATION]' in result.stderr


@pytest.mark.parametrize('backend,scale',[(b,s) for b in ('D3D11','Vulkan') for s in (1,2)]+[('Vulkan',3)])
def test_full_depth_stencil_clear_skips_only_overwritten_upload(native_gpu,tmp_path,backend,scale):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'depth-full-clear-upload',str(xbe),str(tmp_path/'gpu.state'),str(tmp_path/'memory.state'),'1'],env={**os.environ,'RECOMP_GPU_BACKEND':backend,'RECOMP_RENDER_SCALE':str(scale),'LOCALAPPDATA':str(tmp_path),'DXVK_LOG_PATH':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=90)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[DEPTH FULL CLEAR] uploads skipped=3 preserved=4' in result.stderr


def test_stencil_upload_is_valid_as_first_gpu_work(native_gpu,tmp_path):
    executable,xbe=native_gpu
    result=subprocess.run([str(executable),'stencil-first-upload'],env={**os.environ,'LOCALAPPDATA':str(tmp_path)},capture_output=True,text=True,errors='replace',timeout=60)
    assert result.returncode==0,result.stdout+result.stderr
    assert '[STENCIL UPLOAD]' in result.stderr
