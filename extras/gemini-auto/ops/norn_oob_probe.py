#!/usr/bin/env python3
import argparse,contextlib as cl,datetime as dt,errno,fcntl,hashlib as hl,json,os,subprocess as sp,sys,time,types
from pathlib import Path
LKG,VP,GA,WDS,SR,IFZ,MJ,ML,AJ,AL,LWF,ISHA,CRT="lkg/norn-main","VERIFY_PENDING","extras/gemini-auto","oob_watchdog_state.json","surgical_repair","integration_freeze","missions.json",".missions.lock","meta_audit_state.json",".meta_audit.lock","last_wake_fingerprint","integrated_sha","current_reset_ts"
WAKE_ANOM,TK,CK=set("mission_stall verify_pending_stall patrol_stale container_drift".split()),"completed_at last_run_at verified_at updated_at last_completed_at created_at".split(),"critic_already_dispatched critic_task_id critic_dispatched_at".split()
BENV=tuple("VERIFY_HARNESS_RUNNING GIT_DIR GIT_WORK GIT_INDEX GIT_OBJ GIT_ALT GIT_COMMON GIT_PREFIX".split())
def _s(v):return "" if v is None else str(v).strip()
def _d(v):return v if isinstance(v,dict)else{}
def _l(v):return v if isinstance(v,list)else[]
def _j(v):return json.dumps(v,separators=(",",":"),ensure_ascii=0)
def _mk(ks,*vs):return dict(zip(ks.split(),vs))
def _act(k,st,**kw):return{"kind":k,"status":st,**kw}
def _ts(raw):
 try:t=_s(raw);return dt.datetime.fromisoformat(t[:-1]+"+00:00" if t.endswith(("Z","z"))else t).timestamp()if t else 0.0
 except ValueError:return 0.0
def _af(v):
 try:return None if isinstance(v,bool)or v is None else float(v)
 except(TypeError,ValueError):return None
def _rj(p,strict=False):
 try:d=json.loads(p.read_text())if p.is_file()else{};return d if isinstance(d,dict)else(None if strict else{})
 except(OSError,ValueError):return None if strict else{}
def _wt(p,txt):
 p.parent.mkdir(parents=1,exist_ok=1);tmp=p.parent/f".{p.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
 with open(tmp,"w")as f:f.write(txt);f.flush();os.fsync(f.fileno())
 os.replace(tmp,p)
def _wj(p,d):_wt(p,_j(d)+"\n")
def _spool(s,rid,cwd,argv):_wj(s/f"spool/inbox/{rid}.json",_mk("id cwd argv timeout_sec",rid,str(cwd),argv,120))
@cl.contextmanager
def _flock(p,to=5.0):
 p.parent.mkdir(parents=1,exist_ok=1);fd,dl,got=os.open(p,os.O_CREAT|os.O_RDWR,0o600),time.monotonic()+min(float(to),5.0),False
 try:
  while True:
   try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);got=True;break
   except OSError as e:
    if e.errno not in(errno.EACCES,errno.EAGAIN)or time.monotonic()>=dl:break
    time.sleep(0.02)
  yield got
 finally:(fcntl.flock(fd,fcntl.LOCK_UN)if got else None);os.close(fd)
def _lm(lp,jp,to,fn):
 with _flock(lp,to)as ok:
  if not ok:return "lock_timeout",None
  if(doc:=_rj(jp,True))is None:return "read_error",None
  res,dirty=fn(doc);(_wj(jp,doc)if dirty else None);return "ok",res
def _lmf(c,lk,jf,fn):return _lm(c.s/lk,c.s/jf,c.to,fn)
def _cenv(cmd):env={k:v for k,v in os.environ.items()if not k.startswith(BENV)};[(env.setdefault(f"GIT_{k}_NAME","Norn"),env.setdefault(f"GIT_{k}_EMAIL","oob@norn"))for k in("AUTHOR","COMMITTER")];(env.__setitem__("ALLOW_HARNESS_CONFIG_EDIT","1")if cmd[:2]in(["git","revert"],["git","commit"])else None);return env
def _run_cmd(cmd,cwd,timeout=10.0):
 try:p=sp.run(cmd,cwd=cwd,capture_output=1,text=1,timeout=timeout,env=_cenv(cmd));return p.returncode,(p.stdout if p.returncode==0 else((p.stdout or "")+"\n"+(p.stderr or "")).strip())
 except(OSError,sp.SubprocessError):return-1,""
def _stages(ms,st,now,lim):
 ages,stl=[],[]
 for m in[x for x in ms if _s(x.get("status"))==st]:t=_ts((m.get(TK[0])or m.get(TK[1])or m.get(TK[5]))if st==VP else(m.get(TK[1])or _d(m.get("quota_start")).get("started_at")or m.get(TK[5])));a=round(max(0.0,(now-t)/60),1)if t else 0.0;ages.append(a);(stl.append(_s(m.get("id")))if a>=lim else None)
 return len(ages),max(ages,default=0.0),sorted(stl)
def _is_run(m,sm,now):st=_s(m.get("status"));return st in("IN_PROGRESS",VP)or(st=="PENDING" and _ts(m.get("run_at"))<=now and all(sm.get(str(d),"DONE")=="DONE" for d in _l(m.get("depends_on"))))
def _mmet(ms,now,cfg):sm={_s(m.get("id")):_s(m.get("status"))for m in ms if m.get("id")};run=sum(1 for m in ms if _is_run(m,sm,now));lt=max([0.0]+[max([_ts(m.get(k))for k in TK]+[_ts(_d(m.get("quota_start")).get("started_at"))])for m in ms]);stl=lambda k,d:run>0 and(lt==0.0 or now-lt>=float(cfg.get(k,d))*60);return _mk("runnable_demand last_transition_age_min verify_pending_count max_verify_pending_age_min stalled_verify_pending in_progress_count max_in_progress_age_min stalled_in_progress",run,round(max(0.0,(now-lt)/60),1)if lt else None,*_stages(ms,VP,now,float(cfg.get("vp_stall_min",30))),*_stages(ms,"IN_PROGRESS",now,float(cfg.get("ip_stall_min",60)))),stl("stall_min",30),stl("repair_stall_min",45)
def sample_patrol(state_dir,now,stale_min):
 pf,ks=state_dir/"patrol_status.json","present age_min stale running_accounts";doc=_rj(pf)if pf.is_file()else None;return _mk(ks,False,None,True,[])if doc is None else _mk(ks,bool(doc),(age:=round(max(0.0,(now-(_ts(doc.get("ts"))or pf.stat().st_mtime))/60),1)),(not doc)or age>stale_min,sorted(_s(a.get("name"))for a in _l(doc.get("accounts"))if _d(a).get("running")and _d(a).get("name")))
def _cr(rems,k,ep,tiso):
 cur=_d(rems.get(k));cnt=int(_af(cur.get("attempts"))or 0)if cur.get("episode")==ep else 0;return(False,cnt)if cnt>=3 else(rems.__setitem__(k,_mk("episode attempts last_ts",ep,cnt+1,tiso)),True,cnt+1)[1:]
def _stsk(doc,c,rems):
 if not isinstance((t:=doc.get("tasks")),dict):return([],set()if t is None else "read_error"),False
 by_a,aids,acts,dirty={},set(),[],False
 for tid,r in[(str(k),v)for k,v in t.items()if _d(v).get("status")=="ACTIVE"]:a=_s(r.get("account"));(by_a.setdefault(a,[]).append((tid,r))if(c.h["docker_ok"]and a and a not in c.run)else aids.add(tid))
 for acct,items in sorted(by_a.items()):
  ok,att=_cr(rems,f"orphan:{acct}","stopped",c.ts);tids=[i for i,_ in items]
  if not ok:acts.append(_act("orphan_lease","retry_capped",account=acct,task_ids=tids,attempts=att));aids.update(tids);continue
  [r.update(_mk("status updated_at released_reason","RELEASED",c.ts,"oob_orphan_stopped_container"))for _,r in items];dirty=True;acts.append(_act("orphan_lease","applied",account=acct,task_ids=tids,attempts=att))
 return(acts,aids),dirty
def _rorph(c,rems):return([],set())if not(c.s/"tasks.json").is_file()else((res if st=="ok" else(([_act("orphan_lease",st)]if c.h["docker_ok"]else[]),st))for st,res in(_lmf(c,".tasks.lock","tasks.json",lambda d:_stsk(d,c,rems)),)).__next__()
def _dead_c(m,svp,aids,hist):
 if not(_s(_d(m).get("id"))in svp and _d(m).get("status")==VP and not _d(m).get("verified")):return False,None
 mid,att,comp=_s(m.get("id")),int(_af(m.get("attempts")or m.get("attempt"))or 1),_s(m.get(TK[0]));key=f"{mid}:{att}:verify_pending:{comp}" if comp else f"{mid}:{att}:verify_pending";raw=_d(hist).get(key);d=_d(raw);htid,hts=_s(d.get("task_id")),d.get("ts");hh=isinstance(raw,dict)and bool(htid or hts)and int(_af(d.get("dispatches"))or 1)<3;return(not(({_s(m.get("critic_task_id")),htid}-{""})&aids),((key,htid,hts)if hh else None))if(any(m.get(k)for k in CK)or hh)else(False,None)
def _rcrit_doc(doc,args,rems,tiso):
 svp,aids,hist=args;acts,ck,dirty=[],[],False
 for m,dk in[(x,k)for x in _l(doc.get("missions"))for dead,k in(_dead_c(x,svp,aids,hist),)if dead]:
  mid=str(m["id"]);ok,att=_cr(rems,f"critic:{mid}",_s(m.get(TK[0])or m.get(TK[1])or mid),tiso)
  if not ok:acts.append(_act("critic_reset","retry_capped",mission_id=mid,attempts=att));continue
  [m.pop(k,None)for k in CK];m["critic_lock_cleared_at"],dirty=tiso,True;acts.append(_act("critic_reset","applied",mission_id=mid,attempts=att));(ck.append(dk)if dk else None)
 return(acts,ck),dirty
def _clear_meta_doc(doc,keys,aids):h=doc.get("critic_history");hits=[k for k,t,ts in keys if isinstance(h,dict)and isinstance(h.get(k),dict)and _s(h[k].get("task_id"))==t and h[k].get("ts")==ts and(not t or t not in aids)];[h.__setitem__(k,{**h[k],"task_id":"","ts":0})for k in hits];return None,bool(hits)
def _rcrit(c,aids,rems):
 if not(c.svp and(c.s/MJ).is_file()):return[]
 if not isinstance(aids,set):return[_act("critic_reset",str(aids or "read_error"))]
 hm=(c.s/AJ).is_file();mst,mdoc=_lmf(c,AL,AJ,lambda d:(d,False))if hm else("ok",{});ch=_d(mdoc).get("critic_history")
 if mst!="ok" or(ch is not None and not isinstance(ch,dict)):return[_act("critic_reset_meta",mst if mst!="ok" else "read_error")]
 st,res=_lmf(c,ML,MJ,lambda d:_rcrit_doc(d,(c.svp,aids,_d(ch)),rems,c.ts));return[_act("critic_reset",st)]if st!="ok" else res[0]+([_act("critic_reset_meta",m2)]if(res[1]and hm and(m2:=_lmf(c,AL,AJ,lambda d:_clear_meta_doc(d,res[1],aids))[0])!="ok")else[])
def _dready(a,c,el,ql):n=_s(_d(a).get("name"));acc=_rj(c.s/f"accounts/{n}/account.json",True)if n else None;m,r=_af(_d(a).get("mins_to_5h_reset")),_af(_d(ql.get(n)).get(CRT));return bool(n and acc is not None and not acc.get("disabled")and n not in c.run and not a.get("running")and(a.get("dormant")or a.get("readiness_reason")=="dormant")and _s(a.get("auth_state")).upper()=="OK" and not a.get("needs_human_action")and((m is not None and m-el<=0)or(r is not None and 0<r<=c.now)))
def _wdorm(c,rems):
 if not c.h["docker_ok"]:return[]
 hc,acts,ql=c.r/GA,[],_d(_rj(c.s/"quota_state.json").get("last_usage"));el=max(0.0,(c.now-_ts(c.pd.get("ts")))/60)if c.pd.get("ts")else 0.0
 for acct in sorted(_s(a.get("name"))for a in _l(c.pd.get("accounts"))if _dready(a,c,el,ql)):
  r=_af(_d(ql.get(acct)).get(CRT));ok,att=_cr(rems,f"dormant:{acct}",f"reset:{int(r)}" if r and r>0 else "dormant_reset",c.ts)
  if not ok:acts.append(_act("dormant_start","retry_capped",account=acct,attempts=att));continue
  rc,_=_run_cmd([str(hc/"gauto"),"start","-a",acct],hc,60);acts.append(_act("dormant_start","applied" if rc==0 else "failed",account=acct,rc=rc,attempts=att))
 return acts
def _atail(s):
 ap,out=s/"missions_archive.jsonl",[]
 for ln in(ap.read_text(errors="replace").splitlines()[-200:]if ap.is_file()else[]):
  with cl.suppress(ValueError):(out.append(d)if isinstance((d:=json.loads(ln)),dict)else None)
 return out
def _has_dl(ms,pd,anom):ew,sup=_d(pd.get("exception_wake")),_d(pd.get("supervised"));return bool({"mission_stall","verify_pending_stall"}&set(anom))or any(_s(m.get("status")).upper()=="DEADLOCKED" for m in ms)or "deadlock" in _j([pd.get("sentinel"),pd.get("health_anomalies"),pd.get("needs_human_action"),ew.get("triggers")if not ew.get("skipped")else[],[w for w in _l(sup.get("wakes_dispatched"))if not _d(w).get("skipped")]]).lower()
def _pdone(c,h):return any(not((i:=_s(_d(r.get("integration")).get(ISHA)or r.get(ISHA)))and h.startswith(i))and(t:=_ts(r.get("archived_at")or r.get(TK[2])or r.get(TK[0])))>=c.cts and t>0 and 0<=c.now-t<=c.lw for r in _atail(c.s)+c.ms if _s(_d(r).get("status")).upper()=="DONE")
def _mlkg(c):h=c.h;ok=h["branch"]=="main" and h["git_clean"]and h["harness_rc"]==0 and h["head_sha"]and h["lkg_sha"]!=h["head_sha"]and not c.dl and _pdone(c,h["head_sha"]);rc=_run_cmd(["git","tag","-f",LKG,h["head_sha"]],c.r,5)[0]if ok else-1;(h.__setitem__("lkg_sha",h["head_sha"])if ok and rc==0 else None);return[_act("lkg_promote","applied" if rc==0 else "failed",tag=LKG,sha=h["head_sha"][:12])]if ok else[]
def _srep(c):h=c.h;gt=str(gp)if(gp:=c.r/f"{GA}/gtask").is_file()else "gtask";rid=f"oob-repair-{(h['head_sha'] or 'main')[:10]}-{int(c.now)}";_spool(c.s,rid,c.r,[gt,"new","--auto","-m","neon","--idle","10m","--auto-release","-t",f"OOB {h['head_sha'][:7]}",f"[OOB 10m] {c.r} {_j([h['head_sha'][:12],h['lkg_sha'][:12],c.rr,h['harness_rc'],c.dg])}"]);return _mk("active id started_ts deadline_ts head_sha lkg_sha reasons",True,rid,c.now,c.now+c.rw,h["head_sha"],h["lkg_sha"],c.rr),[_act(SR,"dispatched",req_id=rid,model="neon",reasons=c.rr)]
def _grev(r,h):
 lkg=h["lkg_sha"];shas=_gs(r,["rev-list",f"{lkg}..HEAD"]).split()if lkg else[];mb=_gs(r,["log","--format=%H %s",f"{lkg}..HEAD"])if shas else ""
 if not(lkg and shas):return bool(lkg),h["head_sha"],shas,mb
 (not h["git_clean"])and _run_cmd(["git","stash","push","-u","-m","oob"],r);rc=_run_cmd(["git","revert","--no-edit",shas[0]],r,60)[0]if len(shas)==1 else(_run_cmd(["git","commit","--no-edit","-m",f"Revert to {LKG}"],r,60)[0]if _run_cmd(["git","revert","--no-edit","--no-commit",f"{lkg}..HEAD"],r,60)[0]==0 else(_run_cmd(["git","revert","--abort"],r),1)[1]);return rc==0,(_gs(r,["rev-parse","HEAD"])if rc==0 else ""),shas,mb
def _rqdoc(doc,off,ev,tiso):
 mid,ms=_s(off.get("id")),[x for x in _l(doc.get("missions"))if isinstance(x,dict)];m=next((x for x in ms if _s(x.get("id"))==mid),None);(m is None)and(m:=dict(off),ms.append(m),doc.__setitem__("missions",ms))
 isinstance(doc.get("done_ids"),list)and doc.__setitem__("done_ids",[x for x in doc["done_ids"]if _s(x)!=mid]);att,rnd=int(_af(m.get("attempts"))or 0),int(_af(_d(m.get("repair_context")).get("round"))or 0)+1;m.update({**_mk("status verified needs_verification updated_at max_attempts","PENDING",False,False,tiso,max(int(_af(m.get("max_attempts"))or 3),att+1)),"repair_context":{**ev,"round":rnd,"max_rounds":max(2,rnd),"recorded_at":tiso}});return mid,True
def _moff(cs,shas,mb):return next((dict(m)for m in cs if(i:=_s(_d(m.get("integration")).get(ISHA)or m.get(ISHA)))and any(s.startswith(i)for s in shas)),None)or next((dict(m)for m in cs if(i:=_s(m.get("id")))and i in mb),None)
def _trev(c,sr):
 h=c.h;ok,rsha,shas,mb=_grev(c.r,h)
 if not ok:return True,{**sr,"outcome":"revert_failed"},[_act("auto_revert","failed",lkg_sha=h["lkg_sha"][:12])]
 off,mid=_moff(list(reversed(_atail(c.s)+c.ms)),shas,mb),""
 if off and(c.s/MJ).is_file():rs=",".join(c.rr);ev=_mk("kind reason reverted_from revert_commit lkg_tag lkg_sha diagnostics instructions","oob_auto_revert",rs,h["head_sha"],rsha,LKG,h["lkg_sha"],c.dg,f"Reverted {h['head_sha'][:7]}->{rsha[:7]} ({rs}): {c.dg}");st,rmid=_lmf(c,ML,MJ,lambda d:_rqdoc(d,off,ev,c.ts));mid=rmid if st=="ok" else ""
 h["head_sha"]=rsha;return False,{**sr,**_mk("active outcome revert_sha offending_mission_id resolved_at",False,"reverted",rsha,mid,c.ts)},[_act("auto_revert","applied",revert_sha=rsha[:12],lkg_sha=h["lkg_sha"][:12],offending_mission_id=mid)]
def _slkg(c,prev):sr,a=_d(prev.get(SR)),bool(_d(prev.get(SR)).get("active"));return(False,({**sr,"active":False,"outcome":"repaired","resolved_at":c.ts}if a else sr),([_act(SR,"resolved",head_sha=c.h["head_sha"][:12])]if a else[])+_mlkg(c))if not c.rr else((True,*_srep(c))if not a else((True,sr,[_act(SR,"waiting",req_id=_s(sr.get("id")),remaining_sec=int(dl-c.now))])if c.now<(dl:=float(_af(sr.get("deadline_ts"))or 0))else _trev(c,sr)))
def _wres(act,em=False,sup=False,wid=""):return _mk("action wake_emitted wake_suppressed wake_id",act,em,sup,wid)
def _rwake(c,prev,base,frz):
 sp_f,pfp=c.s/WDS,prev.get(LWF)
 if frz or not c.rs:nxt={**base,LWF:"","cleared_ts":c.ts}if(not frz and pfp)else base;(_wj(sp_f,nxt)if nxt!=prev else None);return _wres("noop")
 if pfp==c.fp:(_wj(sp_f,base)if base!=prev else None);return _wres("wake_suppressed",False,True,_s(prev.get("last_wake_id")))
 rid=f"oob-wake-{c.fp[:12]}-{int(c.now)}";_spool(c.s,rid,c.r,["gtask","meta-audit","--force"]);_wj(sp_f,{**base,**_mk(f"{LWF} last_wake_id last_wake_ts last_wake_reasons",c.fp,rid,c.ts,c.rs)});return _wres("wake_emitted",True,False,rid)
def _prems(rems,run,svp):[rems.pop(k,None)for k in list(rems)if(k.startswith(("orphan:","dormant:"))and k.split(":",1)[1]in run)or(k.startswith("critic:")and k.split(":",1)[1]not in svp)]
def _actp(c):
 if c.sh:return[],_wres("shadow"),False
 with _flock(c.s/(WDS[:-4]+"lock"),c.to)as ok:
  if not ok:return[_act("watchdog_state","lock_timeout")],_wres("lock_timeout"),False
  if(prev:=_rj(c.s/WDS,True))is None:return[_act("watchdog_state","state_read_error")],_wres("state_read_error"),False
  rems=dict(_d(prev.get("remediations")));_prems(rems,c.run,c.svp);oa,aids=_rorph(c,rems);frz,sr,lacts=_slkg(c,prev);acts=oa+_rcrit(c,aids,rems)+_wdorm(c,rems)+lacts
  base={**prev,**({"remediations":rems}if(rems or prev.get("remediations"))else{}),**({IFZ:frz,"freeze_repo":str(c.r)if frz else "",SR:sr}if(frz or sr or prev.get(IFZ))else{})};return acts,_rwake(c,prev,base,frz),frz
def _vtrunk(r):
 vh,hc=r/"ops/verify-harness.sh",r/GA;evh,ehc=hc/"ops/verify-harness.sh",hc/"ops/harnesscheck.py"
 if vh.is_file():rc,out=_run_cmd(["bash",str(vh)],r,45);(rc,out)=_run_cmd([sys.executable,str(ehc)],hc,15)if(rc==0 and ehc.is_file())else(rc,out);return True,rc,out[-400:]
 rc,out=_run_cmd(["bash",str(evh)],hc,45)if evh.is_file()else _run_cmd([sys.executable,str(ehc)],hc,15);return evh.is_file(),rc,out[-400:]
def _gs(r,args):rc,out=_run_cmd(["git",*args],r,5);return _s(out)if rc==0 else ""
def _hraw(r):(grc,gout),(vsh,hrc,dg),(drc,dout)=_run_cmd(["git","status","--porcelain"],r,5),_vtrunk(r),_run_cmd(["docker","ps","--filter","name=gemini-auto-","--format","{{.Names}}"],r,5);dirty=[ln for ln in gout.splitlines()if ln.strip()];h_ct=_gs(r,["log","-1","--format=%H:%ct","HEAD"]).split(":");return _mk("git_clean git_dirty_count branch head_sha lkg_sha harness_rc docker_ok running_containers",grc==0 and not dirty,len(dirty),_gs(r,["symbolic-ref","--quiet","--short","HEAD"]),h_ct[0]if h_ct else "",_gs(r,["rev-parse","--verify","--quiet",f"refs/tags/{LKG}^{{commit}}"]),hrc,drc==0,sorted(ln.strip()[12:]for ln in dout.splitlines()if ln.strip().startswith("gemini-auto-"))),vsh,(float(_af(h_ct[1])or 0)if len(h_ct)>1 else 0.0),dg
def _anoms(h,pat,ms,svp):return[k for k,hit in(("patrol_stale",pat["stale"]),("container_drift",h["docker_ok"]and h["running_containers"]!=pat["running_accounts"]),("mission_stall",ms),("verify_pending_stall",bool(svp)),("harness_red",h["harness_rc"]!=0),("primary_repo_dirty",not h["git_clean"]))if hit]
def run_probe(repo_root,state_dir,cfg):t0,now,sh=time.monotonic(),float(cfg.get("now")or time.time()),bool(cfg.get("shadow"));tiso,(h,vsh,cts,dg),pd=dt.datetime.fromtimestamp(now,dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),_hraw(repo_root),_rj(state_dir/"patrol_status.json");ms=[m for m in _l(_rj(state_dir/MJ).get("missions"))if isinstance(m,dict)];(mm,m_stl,stl45),pat=_mmet(ms,now,cfg),sample_patrol(state_dir,now,float(cfg.get("stale_patrol_min",15)));svp=set(mm["stalled_verify_pending"]);anom=_anoms(h,pat,m_stl,svp);wr=[a for a in anom if a in WAKE_ANOM];fp=hl.sha256(_j(_mk("r m c p",sorted(wr),sorted([_s(m.get(k))for k in("id","status",*TK[:4])]for m in ms),h["running_containers"],pat["running_accounts"])).encode()).hexdigest()if wr else "";rr=[k for k,ok in(("harness_red",h["harness_rc"]!=0),("mission_stall_45m",stl45))if ok]if(h["branch"]=="main" and(h["lkg_sha"]or vsh))else[];acts,wake,frz=_actp(types.SimpleNamespace(r=repo_root,s=state_dir,run=set(h["running_containers"]),svp=svp,now=now,ts=tiso,sh=sh,to=float(cfg.get("lock_timeout",5)),rs=wr,fp=fp,h=h,cts=cts,dg=dg,ms=ms,mm=mm,pd=pd,dl=_has_dl(ms,pd,anom),lw=float(cfg.get("lkg_prove_min",30))*60,rr=rr,rw=float(cfg.get("repair_window_sec",600))));return _mk("ts mode ok integration_freeze wake_reasons remediations state_fingerprint duration_ms parity_ok anomalies raw patrol",tiso,"shadow" if sh else "active",True,frz,wr,acts,fp,int((time.monotonic()-t0)*1000),not anom,anom,{**h,**mm},pat)|wake
def append_jsonl_bounded(path,record,max_lines=2000,timeout=5.0):
 with _flock(path.with_suffix(".lock"),timeout)as ok:
  if not ok:sys.stderr.write(f"log lock timeout: {path}\n");return False
  lines=(path.read_text(errors="replace").splitlines()if path.is_file()else[])+[_j(record)];_wt(path,"\n".join(lines[-max_lines:])+"\n");return True
def main(argv=None):h,ap=Path.home(),argparse.ArgumentParser();[ap.add_argument(f,default=str(d))for f,d in(("--repo-root",h/"projects/sandbox-devd"),("--state-dir",h/".local/share/gemini-auto"),("--output",""))];[ap.add_argument(f,action="store_true")for f in("--json","--no-write","--shadow")];a=ap.parse_args(argv);s=(E:=lambda x:Path(x).expanduser())(a.state_dir);rec=run_probe(E(a.repo_root),s,{"shadow":a.shadow});ok=True if a.no_write else append_jsonl_bounded(E(a.output)if a.output else s/"oob_watchdog.jsonl",rec);(print(_j(rec))if a.json else None);return 0 if ok else 1
if __name__=="__main__":raise SystemExit(main())
