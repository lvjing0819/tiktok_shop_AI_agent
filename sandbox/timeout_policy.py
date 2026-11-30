"""Server-owned execution bounds shared with the fixed worker image."""
import math

VERSION='adaptive-timeout-v1'
# baseline execution, minimum execution, execution cap, outer cap, guard seconds
BOUNDS={
 'file_command_v1':(10.,1.,10.,20.,10.),
 'code_execute_v1':(30.,5.,30.,40.,10.),
 'pricing_v1':(110.,2.,110.,120.,10.),
 'pricing_export_v1':(110.,2.,110.,120.,10.),
 'file_read_v1':(110.,2.,110.,120.,10.),
 'network_read_v1':(45.,3.,45.,45.,0.),
}
CLEANUP_RESERVE=5.


def worker_budget(job,limits):
    if job not in BOUNDS or job=='network_read_v1':return None
    base,minimum,cap,outer,guard=BOUNDS[job]
    value=limits.get('execution_seconds',base)
    if type(value) not in (int,float) or not math.isfinite(value) or not minimum<=value<=cap:raise ValueError('Invalid execution budget')
    return float(value)
