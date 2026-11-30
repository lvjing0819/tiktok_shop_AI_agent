"""Bounded, frozen time budgets; statistics are hints, never permission grants."""
import hashlib
import json
import logging
import math
import os
import time
from dataclasses import dataclass,replace
from datetime import date
from sqlalchemy import select,delete,text
from app import store
from sandbox.timeout_policy import BOUNDS,CLEANUP_RESERVE,VERSION

KIND='timeout_profile'
WINDOW=128
MAX_PROFILES=256


def settings():
    try:
        enabled=os.getenv('ADAPTIVE_TIMEOUT_ENABLED','1')
        samples=int(os.getenv('ADAPTIVE_TIMEOUT_MIN_SAMPLES','30'))
        alpha=float(os.getenv('ADAPTIVE_TIMEOUT_ALPHA','0.2'))
        beta=float(os.getenv('ADAPTIVE_TIMEOUT_BETA','2'))
        age=int(os.getenv('ADAPTIVE_TIMEOUT_MAX_AGE_SECONDS','86400'))
        if enabled not in ('0','1') or not 10<=samples<=WINDOW or not .01<=alpha<=1 or not 1.25<=beta<=3 or not 60<=age<=604800:raise ValueError()
    except (ValueError,TypeError):raise ValueError('动态超时配置无效；不会扩大执行上限') from None
    return {'enabled':enabled=='1','min_samples':samples,'alpha':alpha,'beta':beta,'max_age':age}


def sha(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
def size_bucket(size):return 'tiny' if size<=16384 else 'small' if size<=262144 else 'medium' if size<=4194304 else 'large'


def descriptor(job,data,*,version='v8',service=None,operation=None):
    result={'job':job,'version':version,'policy':VERSION}
    if job=='network_read_v1':
        def shape(value,depth=0):
            if depth>3:return type(value).__name__
            if isinstance(value,dict):return {str(k):shape(v,depth+1) for k,v in sorted(value.items())[:40]}
            if isinstance(value,list):return ['list',len(value),shape(value[0],depth+1) if value else None]
            return type(value).__name__
        result.update(service=service,operation_hash=sha(operation),shape_hash=sha(shape(data)),size=size_bucket(len(json.dumps(data,ensure_ascii=False).encode())))
        fields=data.get('arguments',data) if isinstance(data,dict) else {}
        try:
            days=(date.fromisoformat(fields['end_date'])-date.fromisoformat(fields['start_date'])).days+1
            result['window']='week' if days<=7 else 'month' if days<=31 else 'long'
        except (KeyError,TypeError,ValueError):pass
    else:
        size=sum(max(0,len(i.get('content_b64',''))*3//4-i.get('content_b64','').count('=')) for i in data.get('inputs',[]))
        result['size']=size_bucket(size)
        if job=='code_execute_v1':result.update(runtime=data['runtime'],source_hash=sha(data['source']))
        if job=='file_command_v1':
            args=data['arguments'];result.update(command=args['command'],count=args.get('count'),lines_bucket='few' if args.get('lines',40)<=10 else 'normal' if args.get('lines',40)<=50 else 'many')
        if job=='file_read_v1':result['page']='short' if data.get('max_chars',12000)<=4000 else 'normal'
    return result


def percentile(values):return sorted(values)[max(0,math.ceil(len(values)*.95)-1)] if values else None


def valid_profile(value,cap):
    if not isinstance(value,dict):return False
    samples=value.get('samples');outcomes=value.get('outcomes')
    return (isinstance(samples,list) and 0<=len(samples)<=WINDOW and all(type(v) in (int,float) and math.isfinite(v) and 0<=v<=cap+1 for v in samples)
            and isinstance(outcomes,list) and len(outcomes)<=WINDOW and all(v in ('success','timeout','failure') for v in outcomes)
            and type(value.get('successes')) is int and value['successes']>=len(samples)
            and type(value.get('ema')) in (int,float) and math.isfinite(value['ema']) and 0<=value['ema']<=cap+1
            and all(type(value.get(k,0)) is int and 0<=value.get(k,0)<=1_000_000_000 for k in ('timeouts','failures'))
            and type(value.get('last_success')) in (int,float) and math.isfinite(value['last_success']) and value['last_success']>=0)


@dataclass(frozen=True)
class Decision:
    workspace:str
    profile_id:str
    descriptor:dict
    seconds:float
    minimum:float
    cap:float
    outer_cap:float
    guard:float
    reserve:float
    mode:str
    sample_count:int
    ema:float|None=None
    p95:float|None=None
    timeout_rate:float=0.

    def clamp(self,remaining):
        available=remaining-self.reserve-self.guard
        if not math.isfinite(remaining) or available<self.minimum:raise TimeoutError('任务剩余预算不足，未启动工具；保留清理时间')
        value=min(self.seconds,available)
        return replace(self,seconds=value,mode=self.mode+('_remaining_budget' if value<self.seconds else ''))

    def public(self):
        return {'policy_version':VERSION,'profile_id':self.profile_id,'mode':self.mode,'execution_seconds':round(self.seconds,6),'minimum_seconds':self.minimum,
                'execution_cap_seconds':self.cap,'outer_cap_seconds':self.outer_cap,'guard_seconds':self.guard,'cleanup_reserve_seconds':self.reserve,
                'successful_samples':self.sample_count,'ema_seconds':self.ema,'p95_seconds':self.p95,'recent_timeout_rate':round(self.timeout_rate,4),'frozen':True}


def choose(workspace,description):
    config=settings();base,minimum,cap,outer,guard=BOUNDS[description['job']]
    key=sha([workspace,description]);profile=None
    try:profile=store.get(key,KIND,workspace)
    except Exception:pass  # Optional statistics may fail; fixed bounds still apply.
    mode='fixed_insufficient_history';samples=[];ema=None;p95=None;rate=0.;value=base
    if not config['enabled']:mode='fixed_disabled'
    elif valid_profile(profile,cap):
        samples=profile['samples'];ema=profile['ema'];p95=percentile(samples)
        recent=profile['outcomes'][-20:];rate=recent.count('timeout')/len(recent) if recent else 0.
        if samples and (time.time()-profile['last_success']>config['max_age'] or profile['last_success']>time.time()+60):mode='fixed_stale_history'
        elif len(recent)>=10 and rate>=.1:mode='fixed_high_timeout_rate'
        elif len(samples)>=config['min_samples']:
            mode='adaptive';value=max(minimum,ema*config['beta'],p95*1.25)
    elif profile is not None:mode='fixed_invalid_history'
    return Decision(workspace,key,description,min(cap,max(minimum,value)),minimum,cap,outer,guard,CLEANUP_RESERVE,mode,len(samples),ema,p95,rate)


def observe(decision,seconds,outcome):
    if outcome not in ('success','timeout','failure'):raise ValueError('Invalid timing outcome')
    if outcome=='success' and (type(seconds) not in (int,float) or not math.isfinite(seconds) or not 0<=seconds<=decision.cap+1):return
    try:
        config=settings()
        with store.db(write=True) as conn:
            if conn.dialect.name=='postgresql':
                lock=int.from_bytes(hashlib.sha256(('timeout-profiles:'+decision.workspace).encode()).digest()[:8],'big',signed=True)
                conn.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':lock})
            value=store.get(decision.profile_id,KIND,decision.workspace,conn)
            if not valid_profile(value,decision.cap):value={'id':decision.profile_id,'samples':[],'outcomes':[],'successes':0,'timeouts':0,'failures':0,'ema':0.,'last_success':0.}
            if value['samples'] and (time.time()-value['last_success']>config['max_age'] or value['last_success']>time.time()+60):
                value.update(samples=[],outcomes=[],successes=0,ema=0.,last_success=0.)
            if outcome=='success':
                value['ema']=round(seconds if not value['samples'] else config['alpha']*seconds+(1-config['alpha'])*value['ema'],6)
                value['samples']=(value['samples']+[round(seconds,6)])[-WINDOW:];value['successes']=min(1_000_000_000,value['successes']+1);value['last_success']=time.time()
            else:value['timeouts' if outcome=='timeout' else 'failures']=min(1_000_000_000,value.get('timeouts' if outcome=='timeout' else 'failures',0)+1)
            value.update(descriptor=decision.descriptor,outcomes=(value['outcomes']+[outcome])[-WINDOW:],updated_at=time.time())
            if not store.get(decision.profile_id,KIND,decision.workspace,conn):
                rows=[json.loads(r[0]) for r in conn.execute(select(store.records.c.payload).where(store.records.c.kind==KIND,store.records.c.shop==decision.workspace))]
                for old in sorted(rows,key=lambda r:r.get('updated_at',0))[:max(0,len(rows)-MAX_PROFILES+1)]:
                    conn.execute(delete(store.records).where(store.records.c.kind==KIND,store.records.c.id==old['id'],store.records.c.shop==decision.workspace))
            store.put(conn,KIND,value,decision.workspace)
    except Exception as exc:
        from app.audit_ledger import AuditError
        if isinstance(exc,AuditError):raise
        logging.getLogger(__name__).warning('超时统计样本未保存；固定上限仍生效')


class MeasuredResult(dict):
    def __init__(self,data,measurement=None):super().__init__(data);self.measurement=measurement


class Measurement:
    def __init__(self,decision,seconds,audit):self.decision=decision;self.seconds=seconds;self.audit=audit;self.done=False
    def finish(self,accepted):
        if self.done:return
        self.done=True
        self.audit(host_validation='accepted' if accepted else 'rejected')
        observe(self.decision,self.seconds,'success' if accepted else 'failure')


def accept(result):
    if isinstance(result,MeasuredResult) and result.measurement:result.measurement.finish(True)


def reject(result):
    if isinstance(result,MeasuredResult) and result.measurement:result.measurement.finish(False)


def validate_timing(value,elapsed,limit):
    if value is None:return None
    fields={'probe_seconds','execution_seconds'}
    if not isinstance(value,dict) or set(value)!=fields or any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in value.values()):raise ValueError('Invalid worker timing')
    if sum(value.values())>elapsed+1 or value['execution_seconds']>limit+1:raise ValueError('Impossible worker timing')
    return value


def status(workspace):
    """Owner-scoped operational statistics; never expose script text or arguments."""
    profiles=[]
    for item in store.list_records(KIND,workspace)[:MAX_PROFILES]:
        desc=item.get('descriptor',{});job=desc.get('job');bounds=BOUNDS.get(job)
        valid=bounds is not None and valid_profile(item,bounds[2])
        summary={'profile_id':item['id'],'job':job,'version':desc.get('version'),'valid':valid}
        if valid:
            summary.update(successful_samples=len(item['samples']),ema_seconds=item['ema'],p95_seconds=percentile(item['samples']),
                           timeouts=item.get('timeouts',0),failures=item.get('failures',0),last_success=item['last_success'])
        profiles.append(summary)
    return {'policy_version':VERSION,'settings':settings(),'bounds':{
        job:{'base_seconds':v[0],'minimum_seconds':v[1],'execution_cap_seconds':v[2],'outer_cap_seconds':v[3]} for job,v in BOUNDS.items()},
        'max_profiles':MAX_PROFILES,'sample_window':WINDOW,'profiles':profiles}
