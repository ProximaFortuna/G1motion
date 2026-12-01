#!/usr/bin/env python3
"""Schedule a common SONIC reference on three robot-local agents.

PREPARE pauses and resets the selection. ARM checks agreement and the deadline;
COMMIT authorizes a single playback trigger. Keep a physical stop within reach.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import sys
import time

VERSION = 1
ROBOTS = {
    'G1': os.environ.get('G1MOTION_ZHAO_IPV4', '192.0.2.11'),
    'Zhang': os.environ.get('G1MOTION_ZHANG_IPV4', '192.0.2.13'),
    'Lugan': os.environ.get('G1MOTION_LUGAN_IPV4', '192.0.2.12'),
}
PORT = 19041
BASE = Path.home()/'sonic-residual-c374bae'/'gear_sonic_deploy'
GALLERY = BASE/'reference'/'sync_gallery90'
LOG = Path.home()/'sonic_fleet.log'
TMUX = 'sonic_demo'
LOAD = re.compile(r'✓ Loaded (.+?) \((\d+) timesteps\)')
RESET = re.compile(r'Reset motion (\d+) to frame 0 \(paused\)')
PLAY = re.compile(r'Playing motion (\d+) from frame (\d+) to end \((\d+) total frames\)')


def send(sock, addr, msg):
    sock.sendto(json.dumps({'v':VERSION,**msg},separators=(',',':')).encode(),addr)


def receive(sock, timeout):
    ready,_,_ = select.select([sock],[],[],max(0,timeout))
    if not ready: return None,None
    try:
        obj,addr = sock.recvfrom(16384)
        msg=json.loads(obj)
        if not isinstance(msg,dict) or msg.get('v')!=VERSION:return None,addr
        return msg,addr
    except (ValueError,UnicodeDecodeError):return None,None


def running_sonic():
    found=[]
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():continue
        try:
            argv=[x.decode(errors='replace') for x in (proc/'cmdline').read_bytes().split(b'\0') if x]
            if len(argv)>3 and Path(argv[0]).name=='g1_deploy_onnx_ref':
                found.append((proc.name,argv,(proc/'cwd').resolve()))
        except (OSError,PermissionError):pass
    valid=[]
    for pid,argv,cwd in found:
        try:
            i=argv.index('--input-type')
            if argv[i+1]=='keyboard' and (cwd/argv[3]).resolve()==GALLERY.resolve():
                valid.append((pid,argv,cwd))
        except (ValueError,IndexError):pass
    if len(valid)!=1:raise RuntimeError(f'Expected 1 keyboard SONIC full-gallery process; found {len(valid)}; other SONIC count={len(found)}')
    if len(found)!=1:raise RuntimeError(f'Expected exactly one SONIC process; found {len(found)}')
    if subprocess.run(['tmux','has-session','-t',TMUX],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        raise RuntimeError('SONIC tmux session not running')
    pane=subprocess.check_output(['tmux','display-message','-p','-t',TMUX,'#{pane_tty}'],text=True).strip()
    # Confirm SONIC process belongs to the target tmux pane.
    if not pane.startswith('/dev/pts/'):
        raise RuntimeError('Invalid SONIC pane terminal')
    stat=(Path('/proc')/valid[0][0]/'stat').read_text().rsplit(')',1)[1].split()
    tty_num=int(stat[4])
    if tty_num!=os.stat(pane).st_rdev:
        raise RuntimeError('SONIC process is not attached to expected tmux pane')
    return valid[0][0]


def log_map():
    if not GALLERY.is_dir() or not LOG.is_file():
        raise RuntimeError('Missing gallery or persistent SONIC log')
    txt=LOG.read_text(errors='replace')
    starts=list(re.finditer(r'Reading motion data from CSV files in:',txt))
    if not starts:raise RuntimeError('No SONIC gallery load in log')
    section=txt[starts[-1].start():]
    names=LOAD.findall(section)
    folders={p.name for p in GALLERY.iterdir() if p.is_dir()}
    if not names or len(names)!=len(folders) or {name for name,_ in names}!=folders:
        raise RuntimeError(f'Incomplete SONIC load map ({len(names)} loaded / {len(folders)} directories)')
    if 'Started with motion:' not in section:
        raise RuntimeError('SONIC startup not completed')
    if len(set(name for name,_ in names))!=len(names):
        raise RuntimeError('Duplicate SONIC load entries')
    return [(name,int(frames)) for name,frames in names]


def fresh_key_confirmation(key,pat,timeout=3.0):
    before=LOG.stat().st_size
    subprocess.run(['tmux','send-keys','-t',TMUX,'-l',key],check=True,timeout=1.0)
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        with LOG.open('rb') as f:
            f.seek(before)
            block=f.read().decode(errors='replace')
        match=pat.search(block)
        if match:return match
        time.sleep(.02)
    raise RuntimeError(f'No NEW SONIC confirmation for key {key}')


def manifest(folder):
    h=hashlib.sha256()
    files=sorted(p for p in folder.rglob('*') if p.is_file())
    if not files:raise RuntimeError('Empty motion directory')
    for p in files:
        h.update(str(p.relative_to(folder)).encode()+b'\0')
        with p.open('rb') as f:
            for chunk in iter(lambda:f.read(1024*1024),b''):
                h.update(chunk)
    return h.hexdigest()


class Agent:
    def __init__(self,name,bind):
        self.name=name
        self.sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        self.sock.bind((bind,PORT));self.sock.setblocking(False)
        self.session=None;self.coord=None;self.state='IDLE';self.motion=None;self.index=None
        self.digest=None;self.frames=None;self.t0=None;self.t0mono=None;self.last_hb=0
        self.play_log_pos=0;self.confirmed=False;self.start_sent_mono=None

    def reply(self,addr,msg,kind,**extra):
        send(self.sock,addr,{'type':kind,'session':msg.get('session'),'robot':self.name,
                             'state':self.state,**extra})

    def prepare(self,req,addr):
        if self.state not in ('IDLE','FINISHED','ABORTED') and req['session']!=self.session:
            raise RuntimeError('agent busy')
        target=req.get('motion')
        if not isinstance(target,str) or not target or '/' in target:
            raise RuntimeError('invalid motion name')
        running_sonic()
        mapping=log_map()
        # Only reset/verify when operator has explicitly requested fleet playback.
        match=fresh_key_confirmation('R',RESET)
        idx=int(match.group(1))
        if idx<0 or idx>=len(mapping):raise RuntimeError(f'invalid selected SONIC index {idx}')
        name,frames=mapping[idx]
        if name!=target:raise RuntimeError(f'SONIC selected {name} at {idx}, requested {target}')
        digest=manifest(GALLERY/name)
        if self.state not in ('IDLE','FINISHED','ABORTED'):
            raise RuntimeError('agent already occupied')
        self.session=req['session'];self.coord=addr;self.state='PREPARED'
        self.motion=name;self.index=idx;self.frames=frames;self.digest=digest
        self.t0=None;self.t0mono=None;self.confirmed=False
        self.reply(addr,req,'READY',motion=name,index=idx,frames=frames,digest=digest,
                   local_unix_s=time.time())
        print(f'[{self.name}] VERIFIED {idx}: {name}, {frames} frames, sha256={digest[:12]}',flush=True)

    def handle(self,msg,addr):
        typ=msg.get('type');session=msg.get('session')
        try:
            if typ=='CLOCK':
                self.reply(addr,msg,'CLOCK_REPLY',unix_s=time.time());return
            if typ=='PREPARE':
                if not isinstance(session,str) or len(session)<16:raise RuntimeError('bad session')
                # Idempotent retransmission. Never R again for same prepared session.
                if session==self.session and addr==self.coord and self.state=='PREPARED':
                    self.reply(addr,msg,'READY',motion=self.motion,index=self.index,
                               frames=self.frames,digest=self.digest,local_unix_s=time.time())
                    return
                self.prepare(msg,addr);return
            if session!=self.session or addr!=self.coord:return
            if typ=='ARM' and self.state in ('PREPARED','ARMED'):
                t0=msg.get('t0')
                if not isinstance(t0,(int,float)) or not 2.0<=t0-time.time()<=30.0:
                    raise RuntimeError('T0 not 2..30 s ahead')
                if self.state=='PREPARED':
                    running_sonic()
                    self.t0=float(t0);self.t0mono=time.monotonic()+self.t0-time.time()
                    self.state='ARMED';self.last_hb=time.monotonic()
                elif abs(self.t0-t0)>0.000001:raise RuntimeError('inconsistent T0')
                self.reply(addr,msg,'ARMED_ACK',t0=self.t0);return
            if typ=='COMMIT' and self.state in ('ARMED','COMMITTED'):
                self.state='COMMITTED';self.last_hb=time.monotonic()
                self.reply(addr,msg,'COMMITTED_ACK');return
            if typ=='HEARTBEAT' and self.state in ('ARMED','COMMITTED','PLAYING'):
                self.last_hb=time.monotonic()
                self.reply(addr,msg,'STATUS',motion=self.motion,index=self.index,
                           frames=self.frames,confirmed=self.confirmed);return
            if typ=='ABORT' and self.state in ('PREPARED','ARMED','COMMITTED'):
                self.state='ABORTED';self.reply(addr,msg,'ABORTED_ACK');return
        except (RuntimeError,OSError,subprocess.SubprocessError) as e:
            self.reply(addr,msg,'REJECT',reason=str(e));print(f'[{self.name}] REJECT {typ}: {e}',flush=True)

    def tick(self):
        if (self.state=='PLAYING' and self.start_sent_mono is not None
                and self.frames is not None
                and time.monotonic()-self.start_sent_mono > self.frames/50.0 + 3.0):
            self.state='FINISHED'
            print(f'[{self.name}] Agent playback window ended (not a physical stop)',flush=True)
        if self.state in ('ARMED','COMMITTED'):
            if time.monotonic()-self.last_hb>1.5:
                self.state='ABORTED';print(f'[{self.name}] ABORT heartbeat missing before T0',flush=True)
            elif self.t0mono is not None and time.monotonic()>=self.t0mono:
                if self.state!='COMMITTED':
                    self.state='ABORTED';return
                try:
                    running_sonic()
                    self.play_log_pos=LOG.stat().st_size
                    subprocess.run(['tmux','send-keys','-t',TMUX,'-l','T'],check=True,timeout=1.0)
                    self.state='PLAYING';self.start_sent_mono=time.monotonic()
                    print(f'[{self.name}] T SENT at unix={time.time():.6f}; selection={self.motion}',flush=True)
                except (OSError,RuntimeError,subprocess.SubprocessError) as e:
                    self.state='ABORTED';print(f'[{self.name}] FAILED TO SEND T: {e}',flush=True)
        elif self.state=='PLAYING' and not self.confirmed:
            try:
                with LOG.open('rb') as f:
                    f.seek(self.play_log_pos)
                    out=f.read().decode(errors='replace')
                match=PLAY.search(out)
                if match:
                    idx,frame,frames=map(int,match.groups())
                    if idx!=self.index or frame!=0 or frames!=self.frames:
                        print(f'[{self.name}] WARNING SONIC playback differs: {match.group(0)}',flush=True)
                    else: print(f'[{self.name}] CONFIRMED SONIC playback: {match.group(0)}',flush=True)
                    self.confirmed=(idx==self.index and frame==0 and frames==self.frames)
                if self.t0mono and time.monotonic()-self.t0mono>4.0:
                    if not self.confirmed:print(f'[{self.name}] WARNING NO VERIFIED SONIC T CONFIRMATION',flush=True)
                    self.confirmed=True # stop polling, not a claim of successful playback
            except OSError:pass

    def run(self):
        print(f'[{self.name}] agent listening UDP:{PORT}',flush=True)
        while True:
            msg,addr=receive(self.sock,.005)
            if msg:self.handle(msg,addr)
            self.tick()


def round_trip(sock, addr, typ, session, timeout, **extra):
    deadline=time.monotonic()+timeout;next_send=0
    while time.monotonic()<deadline:
        now=time.monotonic()
        if now>=next_send:
            tx=time.time();send(sock,addr,{'type':typ,'session':session,**extra})
            next_send=now+.2
        msg,source=receive(sock,.04)
        if msg and source==addr and msg.get('session')==session:
            if msg.get('type')=='REJECT':raise RuntimeError(f'{addr}: {msg.get("reason")}')
            expect={'PREPARE':'READY','ARM':'ARMED_ACK','COMMIT':'COMMITTED_ACK'}[typ]
            if msg.get('type')==expect:return msg
    raise RuntimeError(f'{addr}: timeout waiting for {typ} acknowledgement')


def fleet_play(query,execute,lead,duration):
    if not execute:raise RuntimeError('No motion started. Add --execute after confirming all robots are paused and have safe clearance.')
    if lead<6 or lead>30:raise RuntimeError('--lead must be 6..30')
    src=Path(os.environ.get('G1MOTION_GALLERY', Path(__file__).resolve().parents[1]/'reference'/'sync_gallery90'))
    if not src.is_dir():raise RuntimeError(f'Missing workstation motion library {src}')
    choices=[p.name for p in src.iterdir() if p.is_dir() and query.lower() in p.name.lower()]
    if len(choices)!=1:raise RuntimeError(f'Expected one matching motion, found {len(choices)}: {choices[:10]}')
    motion=choices[0];print('TARGET:',motion,flush=True)
    sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    sock.bind(('0.0.0.0',0));sock.setblocking(False)
    session=secrets.token_hex(16)
    prepared=[];committed=False
    try:
        ready={}
        for name,ip in ROBOTS.items():
            addr=(ip,PORT)
            resp=round_trip(sock,addr,'PREPARE',session,5,motion=motion)
            ready[name]=resp;prepared.append(addr)
            print(f'READY {name}: index {resp["index"]}, {resp["motion"]}, {resp["frames"]} frames, sha={resp["digest"][:12]}',flush=True)
        if len({(r['motion'],r['frames'],r['digest']) for r in ready.values()})!=1:
            raise RuntimeError('MOTION NAME / FRAMES / SHA256 DIFFER: blocked')
        # Estimate robot-vs-coordinator wall-clock offset from multiple UDP probes.
        # This is a guardrail, not a replacement for chrony/PTP discipline.
        for name,ip in ROBOTS.items():
            measurements=[]
            for _ in range(6):
                t1=time.time()
                send(sock,(ip,PORT),{'type':'CLOCK','session':session})
                deadline=time.monotonic()+.35
                while time.monotonic()<deadline:
                    msg,addr=receive(sock,.02)
                    if addr==(ip,PORT) and msg and msg.get('type')=='CLOCK_REPLY' and msg.get('session')==session:
                        t4=time.time()
                        measurements.append((t4-t1,msg['unix_s']-(t1+t4)/2))
                        break
            if not measurements:raise RuntimeError(f'{name}: no clock samples')
            rtt,offset=min(measurements,key=lambda x:x[0])
            print(f'CLOCK {name}: approximate offset={offset*1000:.1f} ms, RTT={rtt*1000:.1f} ms',flush=True)
            if rtt>.08 or abs(offset)>.025:
                raise RuntimeError(f'{name}: time sync not adequate for scheduled playback')
        print('PASS: 3/3 agents verified same SONIC-selected motion and content digest',flush=True)
        t0=time.time()+lead
        for name,ip in ROBOTS.items():
            round_trip(sock,(ip,PORT),'ARM',session,3,t0=t0)
            print(f'ARMED {name}',flush=True)
        for name,ip in ROBOTS.items():
            round_trip(sock,(ip,PORT),'COMMIT',session,2)
            print(f'COMMITTED {name}',flush=True)
        committed=True
        print(f'COMMITTED ALL, scheduled T at unix {t0:.6f}',flush=True)
        while time.time()<t0+duration:
            for addr in prepared:send(sock,addr,{'type':'HEARTBEAT','session':session})
            deadline=time.monotonic()+.2
            while time.monotonic()<deadline:
                msg,src=receive(sock,.03)
                if msg and msg.get('session')==session and msg.get('type')=='STATUS':
                    pass
        print('FINISHED monitoring. SONIC motion may still be active; use physical safety controls if needed.',flush=True)
    except Exception:
        if not committed:
            for _ in range(3):
                for addr in prepared:send(sock,addr,{'type':'ABORT','session':session})
                time.sleep(.05)
        raise
    finally:sock.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='cmd',required=True)
    a=sub.add_parser('agent');a.add_argument('--name',required=True,choices=tuple(ROBOTS));a.add_argument('--bind',default='0.0.0.0')
    c=sub.add_parser('play');c.add_argument('motion');c.add_argument('--execute',action='store_true');c.add_argument('--lead',type=float,default=10);c.add_argument('--duration',type=float,default=35)
    args=p.parse_args()
    if args.cmd=='agent':Agent(args.name,args.bind).run()
    else:fleet_play(args.motion,args.execute,args.lead,args.duration)

if __name__=='__main__':
    try:main()
    except (RuntimeError,OSError,subprocess.SubprocessError) as e:
        print('ERROR:',e,file=sys.stderr);sys.exit(1)
