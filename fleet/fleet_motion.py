#!/usr/bin/env python3
"""Three-G1 SONIC gallery selector, without modifying SONIC.

Controls existing tmux SONIC sessions over SSH. Commands: list, status,
select. Never sends T or starts physical playback. Selection sends N/P and R;
R pauses and resets motion, so select only while robots are idle/paused.
"""
import argparse
import concurrent.futures
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROBOTS = ('G1', 'Zhang', 'Lugan')
LOG = '~/sonic_fleet.log'
SESSION = 'sonic_demo'
GALLERY = '~/sonic-residual-c374bae/gear_sonic_deploy/reference/sync_gallery90'
LOAD_RE = re.compile(r'✓ Loaded (.+?) \((\d+) timesteps\)')
RESET_RE = re.compile(r'Reset motion (\d+) to frame 0 \(paused\)')
INIT_RE = re.compile(r'Started with motion: (.+?) \(paused at frame 0\)')
READER_RE = re.compile(r'Reading motion data from CSV files in:')
MARKER = re.compile(r'(?:^|\n)\s*\[FLEET_SELECTION\]')


def ssh(robot, script, timeout=25):
    p = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', robot,
                        'python3', '-'], input=script, text=True,
                       capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f'{robot}: {p.stderr.strip() or p.stdout.strip()}')
    return p.stdout


def snapshot(robot):
    code = r'''
import os, pathlib, re, subprocess, json
log=pathlib.Path.home()/'sonic_fleet.log'
base=pathlib.Path.home()/'sonic-residual-c374bae/gear_sonic_deploy/reference/sync_gallery90'
if not log.is_file() or not base.is_dir():
    raise SystemExit('missing SONIC log or gallery')
raw=log.read_text(errors='replace')
starts=list(re.finditer('Reading motion data from CSV files in:',raw))
if not starts:
    raise SystemExit('no motion-loading run in log')
block=raw[starts[-1].start():]
loaded=re.findall(r'✓ Loaded (.+?) \((\d+) timesteps\)',block)
folders={p.name for p in base.iterdir() if p.is_dir()}
if not loaded or len(loaded)!=len(folders) or {n for n,_ in loaded}!=folders:
    raise SystemExit(f'incomplete SONIC load map: {len(loaded)} loads, {len(folders)} folders')
if 'Started with motion:' not in block:
    raise SystemExit('SONIC initialization did not finish')
proc=subprocess.run(['pgrep','-af','[g]1_deploy_onnx_ref'],capture_output=True,text=True)
lines=[x for x in proc.stdout.splitlines() if 'reference/sync_gallery90' in x and '--input-type keyboard' in x]
if len(lines)!=1:
    raise SystemExit(f'expected exactly one SONIC keyboard process for full gallery, found {len(lines)}')
if subprocess.run(['tmux','has-session','-t','sonic_demo'],capture_output=True).returncode:
    raise SystemExit('sonic_demo tmux session missing')
resets=list(re.finditer(r'Reset motion (\d+) to frame 0 \(paused\)',block))
# First motion selection is initialized to index zero. Only use it if there have
# been no subsequent key-controlled navigations; the caller will force an R read.
print(json.dumps({'loaded':loaded,'log_bytes':log.stat().st_size,'process':lines[0]}))
'''
    try:
        return json.loads(ssh(robot, code))
    except (ValueError, RuntimeError) as e:
        raise RuntimeError(f'{robot}: {e}') from e


def key_and_confirm(robot, key):
    # The log must capture *new* output, so stale R confirmations cannot pass.
    code = r'''
import pathlib,subprocess,time,re,json
p=pathlib.Path.home()/'sonic_fleet.log'
start=p.stat().st_size
subprocess.run(['tmux','send-keys','-t','sonic_demo','-l',%r],check=True)
if %r != 'R':
    print(json.dumps({'sent':%r}))
else:
    deadline=time.monotonic()+4
    while time.monotonic()<deadline:
        with p.open('rb') as f:
            f.seek(start)
            delta=f.read().decode('utf-8',errors='replace')
        x=re.search(r'Reset motion (\d+) to frame 0 \(paused\)',delta)
        if x:
            print(json.dumps({'index':int(x.group(1))}))
            break
        time.sleep(.05)
    else:
        raise SystemExit('No NEW reset confirmation in SONIC log')
''' % (key, key, key)
    return json.loads(ssh(robot, code, timeout=12))


def read_current(robot, mapping):
    msg = key_and_confirm(robot, 'R')
    index = msg['index']
    if not 0 <= index < len(mapping):
        raise RuntimeError(f'{robot}: out-of-range SONIC index {index}')
    return {'robot':robot, 'index':index,
            'motion':mapping[index][0], 'frames':int(mapping[index][1])}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('list','status','select'))
    ap.add_argument('motion', nargs='?', help='Full or unique partial reference name for select')
    args=ap.parse_args()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        snapshots=list(ex.map(snapshot, ROBOTS))
    maps={r:s['loaded'] for r,s in zip(ROBOTS,snapshots)}
    common=set.intersection(*({x[0] for x in m} for m in maps.values()))
    if any(len(m)!=len(common) for m in maps.values()):
        raise RuntimeError('Motion sets disagree across robots; refusing selection')
    if args.command=='list':
        for name in sorted(common):
            sizes={int(next(fr for n,fr in m if n==name)) for m in maps.values()}
            if len(sizes)!=1:
                raise RuntimeError('frame-count mismatch for '+name)
            print(f'{name}  ({sizes.pop()} frames)')
        print(f'PASS: {len(common)} common loaded references')
        return
    # Sending R resets playback. Only use status/select when robot playback is idle.
    print('WARNING: R resets the selected motion. Run only while all robots are paused.',file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        results=list(ex.map(lambda r: read_current(r,maps[r]),ROBOTS))
    for row in results:
        print(f"{row['robot']}: index {row['index']}: {row['motion']}")
    if args.command=='status':
        names={r['motion'] for r in results}
        if len(names)!=1:
            raise RuntimeError('FAIL: fleet selection differs; playback NOT authorized')
        print('PASS: same SONIC-selected reference on all three robots')
        return
    if not args.motion:
        ap.error('select requires a motion name or unique substring')
    hits=[n for n in common if args.motion.lower() in n.lower()]
    if len(hits)!=1:
        raise RuntimeError(f'Need unique reference match, got {len(hits)}: '+str(sorted(hits)[:15]))
    target=hits[0]
    print('TARGET:',target)
    for row in results:
        robot=row['robot']; motion_map=maps[robot]
        current=row['index']; target_idx=next(i for i,(n,_) in enumerate(motion_map) if n==target)
        total=len(motion_map); forwards=(target_idx-current)%total; backwards=(current-target_idx)%total
        key,steps=('N',forwards) if forwards<=backwards else ('P',backwards)
        print(f'{robot}: {key} x {steps} ({current} -> {target_idx})',flush=True)
        for _ in range(steps):
            key_and_confirm(robot,key)
            time.sleep(.15)
        checked=read_current(robot,motion_map)
        if checked['index']!=target_idx or checked['motion']!=target:
            raise RuntimeError(f'{robot}: selection verification failed: {checked}; refusing fleet authorization')
        print(f"PASS {robot}: {checked['index']} {checked['motion']}",flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        final=list(ex.map(lambda r: read_current(r,maps[r]),ROBOTS))
    if len({r['motion'] for r in final}) != 1 or final[0]['motion']!=target:
        raise RuntimeError('FAIL: final fleet readback mismatch')
    print('PASS: ALL THREE CONFIRMED:',target)
    print('PLAYBACK NOT TRIGGERED. The existing coordinator must enforce same selection before ARM/COMMIT.')

if __name__=='__main__':
    try: main()
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print('ERROR:',exc,file=sys.stderr)
        sys.exit(1)
