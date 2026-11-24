#!/usr/bin/env python3
"""Stage 7 realtime correction: MOXI -> onboard SONIC, Protocol V1.

Compatible with the hardware-tested Stage 6A ZMQ publisher and the onboard
SONIC `--input-type zmq` listener. This is NOT a new controller or gait policy.

Improvements:
- direct measured-pose forwarding (no artificial first-frame rate/acceleration lag)
- short, bounded future lookahead without pretending to predict gait
- source age watchdog
- timestamp/sequence diagnostics, horizon disagreement statistics
- per-subscriber PUB socket for multiple G1s on the same LAN
- root yaw, but NO invented X/Y root command: Protocol V1 lacks one

Motion coverage is policy-dependent: do not assume SONIC can walk simply from
these references. A clear fall zone, spotter, and verified stop remain essential.
"""
import argparse
from collections import deque
import json
import math
import queue
import sys
import threading
import time

import numpy as np
import zmq

from moxi_bridge.RobotDemo import RobotData, MxRobotReceiver
from moxi_bridge.MOXIReceiverCfg import MOXIReceiverCfg
# SONIC Protocol V1 and G1 joint ordering
CHANNEL = 1

HEADER_SIZE = 1280

ISAACLAB_INDEX_FOR_MUJOCO_SLOT = (
    0, 3, 6, 9, 13, 17, 1, 4, 7, 10, 14, 18,
    2, 5, 8, 11, 15, 19, 21, 23, 25, 27, 12, 16, 20, 22, 24, 26, 28,
)

MUJOCO_NAMES = (
    'left_hip_pitch_joint', 'left_hip_roll_joint', 'left_hip_yaw_joint',
    'left_knee_joint', 'left_ankle_pitch_joint', 'left_ankle_roll_joint',
    'right_hip_pitch_joint', 'right_hip_roll_joint', 'right_hip_yaw_joint',
    'right_knee_joint', 'right_ankle_pitch_joint', 'right_ankle_roll_joint',
    'waist_yaw_joint', 'waist_roll_joint', 'waist_pitch_joint',
    'left_shoulder_pitch_joint', 'left_shoulder_roll_joint', 'left_shoulder_yaw_joint',
    'left_elbow_joint', 'left_wrist_roll_joint', 'left_wrist_pitch_joint', 'left_wrist_yaw_joint',
    'right_shoulder_pitch_joint', 'right_shoulder_roll_joint', 'right_shoulder_yaw_joint',
    'right_elbow_joint', 'right_wrist_roll_joint', 'right_wrist_pitch_joint', 'right_wrist_yaw_joint',
)


NAMES = list(MUJOCO_NAMES)
if len(NAMES) != 29:
    raise RuntimeError('Expected exactly 29 G1 joints')
IDX = np.asarray(ISAACLAB_INDEX_FOR_MUJOCO_SLOT, dtype=int)
if sorted(IDX.tolist()) != list(range(29)):
    raise RuntimeError('Invalid Isaac Lab joint permutation')
NAME_TO_SLOT = {name: i for i, name in enumerate(NAMES)}
LOWER_SLOTS = np.arange(12, dtype=int)
UPPER_SLOTS = np.arange(12, 29, dtype=int)
RIGHT_SLOTS = np.array([i for i, n in enumerate(NAMES)
                         if n.startswith('right_') and any(
                             token in n for token in ('shoulder', 'elbow', 'wrist'))], dtype=int)
LEFT_ELBOW = NAME_TO_SLOT['left_elbow_joint']
RIGHT_ELBOW = NAME_TO_SLOT['right_elbow_joint']
ELBOW_MIN, ELBOW_MAX = -1.0472, 2.0944  # known right elbow model limits from Stage 6A


def wrap_pi(x):
    return math.atan2(math.sin(x), math.cos(x))


def yaw_quat(yaw):
    return (math.cos(yaw / 2), 0., 0., math.sin(yaw / 2))


def yaw_from_wxyz(q):
    w, x, y, z = q
    return math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z))


def get_heading(data):
    try:
        q = data.GetBaseMotion().quat
        v = np.array([q.w, q.x, q.y, q.z], dtype=float)
        if not np.all(np.isfinite(v)) or np.linalg.norm(v) < 1e-6:
            return None
        return yaw_from_wxyz(v / np.linalg.norm(v))
    except (AttributeError, TypeError, ValueError):
        return None


def encode_packet(start_index, q_mj, dq_mj, heading, horizon):
    """Exact Stage 6A Protocol V1 wire layout; matrices in MuJoCo joint order."""
    if q_mj.shape != (horizon, 29) or dq_mj.shape != (horizon, 29):
        raise ValueError('Bad trajectory dimensions')
    if not np.isfinite(q_mj).all() or not np.isfinite(dq_mj).all():
        raise ValueError('Non-finite joint reference')
    if not math.isfinite(heading):
        raise ValueError('Non-finite heading')
    q = np.ascontiguousarray(q_mj[:, IDX.argsort()], dtype='<f4')
    dq = np.ascontiguousarray(dq_mj[:, IDX.argsort()], dtype='<f4')
    # IDX maps MuJoCo slot -> Isaac slot, hence argsort gives Isaac-order list.
    quat = np.asarray(yaw_quat(heading), dtype='<f4')
    bq = np.broadcast_to(quat, (horizon, 1, 4)).copy()
    frame = np.arange(start_index, start_index + horizon, dtype='<i8')
    items = [('joint_pos', q, 'f32'), ('joint_vel', dq, 'f32'),
             ('body_quat', bq, 'f32'), ('frame_index', frame, 'i64')]
    header = json.dumps({'v': 1, 'endian': 'le', 'count': horizon,
                         'fields': [{'name': n, 'dtype': dt, 'shape': list(v.shape)}
                                    for n, v, dt in items]}, separators=(',', ':')).encode()
    if len(header) > HEADER_SIZE:
        raise ValueError('Protocol V1 header too long')
    return b'pose' + header.ljust(HEADER_SIZE, b'\0') + b''.join(v.tobytes() for _, v, _ in items)


class MotionEstimator:
    """Only accepted *new* receiver frames participate in derivative estimation."""

    def __init__(self, window=12):
        self.history = deque(maxlen=window)
        self.last_seq = None

    def push(self, seq, t, q, dq, heading):
        if seq == self.last_seq:
            return False
        if self.history and t <= self.history[-1][0]:
            return False
        if q.shape != (29,) or dq.shape != (29,):
            return False
        if not np.isfinite(q).all() or not np.isfinite(dq).all():
            return False
        self.history.append((float(t), q.copy(), dq.copy(), heading))
        self.last_seq = seq
        return True

    def estimate(self):
        if not self.history:
            raise ValueError('No motion samples')
        t, measured, sdk_dq, _ = self.history[-1]
        if len(self.history) < 3:
            return measured.copy(), np.clip(sdk_dq, -3., 3.), np.zeros(29), 0.
        samples = list(self.history)[-7:]
        times = np.array([s[0] for s in samples], dtype=float)
        q = np.stack([s[1] for s in samples])
        span = times[-1] - times[0]
        if span < .025:
            return measured.copy(), np.clip(sdk_dq, -3., 3.), np.zeros(29), 0.
        dt = times - times.mean()
        weights = np.linspace(.5, 1.5, len(times))
        den = np.sum(weights * dt * dt)
        vel = np.sum((weights * dt)[:, None] * (q - np.average(q, axis=0, weights=weights)), axis=0) / max(den, 1e-9)
        # We trust measured finite difference more than SDK velocity, which may
        # have different filtering, but still use SDK to reduce short-span noise.
        vel = .8 * vel + .2 * np.clip(sdk_dq, -3., 3.)
        vel = np.clip(vel, -3., 3.)
        # Acceleration from two independently estimated finite differences,
        # clamped hard to limit the effect of noisy sensor derivatives.
        if len(samples) >= 5:
            mid = len(samples) // 2
            first_dt = times[mid] - times[0]
            last_dt = times[-1] - times[mid]
            if first_dt > .01 and last_dt > .01:
                v1 = (q[mid] - q[0]) / first_dt
                v2 = (q[-1] - q[mid]) / last_dt
                acceleration = np.clip((v2 - v1) / max(.5 * span, .025), -8., 8.)
            else:
                acceleration = np.zeros(29)
        else:
            acceleration = np.zeros(29)
        # [0,1] confidence in current trend as samples cover enough real time.
        confidence = float(np.clip((span - .025) / .11, 0, 1))
        return measured.copy(), vel, acceleration, confidence


class TrajectoryGenerator:
    """Direct-reference, short-lookahead ZMQ horizon.

    No recursive acceleration/rate limiter sits between MOXI and SONIC.
    Frame zero is the freshest measured target. Only *future* samples are
    extrapolated with bounded velocity and a decay to stationary reference.
    These bounds limit invented future motion, never measured target changes.
    """
    def __init__(self, hz, horizon, max_rate=2.6, max_accel=12.,
                 prediction_ms=100., max_extrapolation=.20):
        self.hz = hz
        self.horizon = horizon
        self.max_rate = max_rate  # forecast-only, NOT an input motion gate
        self.max_accel = max_accel  # retained CLI compatibility; not used
        self.prediction_seconds = prediction_ms / 1000.
        self.max_extrapolation = max_extrapolation
        self.previous_forecast = None
        self.last_index = None
        self.overlap_peak = 0.
        self.last_pose = None
        self.last_time = None

    def generate(self, target, velocity, acceleration, confidence, now,
                 mode, calibrated, index):
        allowed = np.zeros(29, dtype=bool)
        if mode == 'full':
            allowed[:] = True
        elif mode == 'upper':
            allowed[UPPER_SLOTS] = True
        elif mode == 'right_arm':
            allowed[RIGHT_SLOTS] = True

        current = calibrated.copy()
        current[allowed] = target[allowed]  # DIRECT, never slew-limit measurements

        # Stage 6A compatibility: active measured joints command exact observed
        # pose at the first reference frame. No pose lowpass, no rate limiting.
        t = np.arange(self.horizon, dtype=np.float64) / self.hz
        pos = np.broadcast_to(current, (self.horizon, 29)).copy()
        vel = np.zeros_like(pos)
        v = np.where(allowed, np.clip(velocity, -self.max_rate, self.max_rate), 0.)
        # Confidence is intentionally NOT multiplied into the present pose.
        # Smooth C1 stop of forecast over T: v(t) = v0*(1-t/T)^2.
        T = self.prediction_seconds
        u = np.minimum(t / T, 1.)
        displacement = T * (u - u*u + u*u*u / 3.)
        diff = np.clip(displacement[:, None] * v[None, :],
                       -self.max_extrapolation, self.max_extrapolation)
        pos += diff
        vel[:] = (1. - u[:, None]) ** 2 * v[None, :]
        vel[t >= T] = 0.
        # Ensure velocity is zero where a displacement clamp saturated.
        sat = np.abs(displacement[:, None] * v[None, :]) > self.max_extrapolation
        vel[sat] = 0.
        if allowed[RIGHT_ELBOW]:
            clipped = np.clip(pos[:, RIGHT_ELBOW], ELBOW_MIN, ELBOW_MAX)
            vel[clipped != pos[:, RIGHT_ELBOW], RIGHT_ELBOW] = 0.
            pos[:, RIGHT_ELBOW] = clipped
        self.overlap_peak = 0.
        if self.previous_forecast is not None and self.last_index is not None:
            offset = index - self.last_index
            if 0 < offset < self.horizon:
                self.overlap_peak = float(np.max(np.abs(
                    self.previous_forecast[offset:] - pos[:self.horizon-offset])))
        self.previous_forecast = pos.copy()
        self.last_index = index
        self.last_pose = current.copy()
        self.last_time = now
        return pos, vel


def self_test():
    q = np.linspace(-.15, .15, 29)
    v = np.zeros(29)
    pkt = encode_packet(100, np.tile(q, (46, 1)), np.zeros((46, 29)), .2, 46)
    hdr = json.loads(pkt[4:4+HEADER_SIZE].rstrip(b'\0'))
    assert pkt[:4] == b'pose' and hdr['count'] == 46
    assert [f['name'] for f in hdr['fields']] == ['joint_pos', 'joint_vel', 'body_quat', 'frame_index']
    out = np.frombuffer(pkt, dtype='<f4', count=46*29, offset=4+HEADER_SIZE).reshape(46, 29)
    assert np.allclose(out[0, IDX], q, atol=1e-7), 'Incorrect Isaac Lab mapping'
    gen = TrajectoryGenerator(50, 46, prediction_ms=100)
    t = time.monotonic()
    p0, d0 = gen.generate(q, v, v, 1., t, 'full', q, 0)
    target = q.copy()
    j = NAME_TO_SLOT['left_hip_pitch_joint']
    target[j] += 0.9  # fast large change must NOT be filtered
    vel = np.zeros(29)
    vel[j] = 5.0
    p1, d1 = gen.generate(target, vel, v, 1., t+.02, 'full', q, 1)
    assert p1[0, j] == target[j], 'Current MOXI leg pose was artificially delayed'
    assert np.all(np.isfinite(p1)) and np.all(np.isfinite(d1))
    assert np.max(np.abs(p1 - p1[0])) <= .201
    assert d1[-1, j] == 0.
    p2, d2 = gen.generate(target, vel, v, 1., t+.04, 'stand', q, 2)
    assert np.array_equal(p2[0], q)
    assert np.all(d2 == 0.)
    print('MOXI-TO-SONIC SELF-TEST PASSED: framing, mapping, direct response, bounded forecast, modes')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bind', default='127.0.0.1')
    p.add_argument('--port', type=int, default=5556)
    p.add_argument('--hz', type=float, default=50.)
    p.add_argument('--horizon', type=int, default=46)
    p.add_argument('--prediction-ms', type=float, default=100.)
    p.add_argument('--calibration-seconds', type=float, default=3.)
    p.add_argument('--max-age-ms', type=float, default=100.)
    p.add_argument('--max-rate', type=float, default=2.6, help='forecast-only joint velocity bound (rad/s), NOT measured pose cap')
    p.add_argument('--max-accel', type=float, default=12., help='legacy compatibility only; direct mode does not apply acceleration smoothing')
    p.add_argument('--max-extrapolation', type=float, default=.20, help='max future displacement from present (rad)')
    p.add_argument('--self-test', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--csv', default='', help='optional diagnostics CSV output path')
    args = p.parse_args()
    if args.self_test:
        self_test()
        return
    if args.horizon < 46 or args.horizon > 256:
        p.error('SONIC step5 observation requires horizon >= 46 (max 256)')
    if not 1 <= args.hz <= 100 or not 20 <= args.prediction_ms <= 250:
        p.error('Require 1<=hz<=100 and 20<=prediction-ms<=250')
    if args.calibration_seconds < 1 or not 20 <= args.max_age_ms <= 1000:
        p.error('Invalid calibration or max-age')
    if args.max_rate <= 0 or args.max_accel <= 0 or not .02 <= args.max_extrapolation <= .5:
        p.error('Invalid motion limits')

    robot = RobotData(CHANNEL)
    receiver = MxRobotReceiver(robot, MOXIReceiverCfg(channel=CHANNEL))
    lock = threading.Lock()
    shared = {'sample': None, 'received': 0}
    commands = queue.Queue()
    stop = threading.Event()

    def callback(data):
        if not data.finishSetting or not data.moxiJointDict:
            return
        q = np.full(29, np.nan)
        dq = np.full(29, np.nan)
        for k, name in data.moxiJointDict.items():
            slot = NAME_TO_SLOT.get(name)
            if slot is None:
                continue
            try:
                q[slot] = float(data.GetRotateAngle(k))
                dq[slot] = float(data.GetAngularVelocity(k))
            except (ValueError, TypeError):
                return
        if not np.isfinite(q).all() or not np.isfinite(dq).all():
            return
        heading = get_heading(data)
        if heading is None:
            return
        with lock:
            shared['sample'] = (int(data.GetSequenceId()), time.monotonic(), q, dq, heading)
            shared['received'] += 1

    def keyboard():
        while not stop.is_set():
            line = sys.stdin.readline()
            if not line:
                break
            commands.put(line.strip().lower())

    pub = None
    if not args.dry_run:
        ctx = zmq.Context.instance()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.SNDHWM, 2)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(f'tcp://{args.bind}:{args.port}')
        print(f'ZMQ Protocol V1 PUB tcp://{args.bind}:{args.port}', flush=True)
    receiver.AddOnUpdateListener(callback)
    started = False
    log = None
    try:
        receiver.StartSystem()
        receiver.StartBackgroundUpdate()
        started = True
        threading.Thread(target=keyboard, daemon=True).start()
        print('STAGE 7 REALTIME | mode=stand | stand slightly bent knees, right arm straight at side', flush=True)
        print(f'Hold calibration pose for {args.calibration_seconds:g} s. Commands: stand | right_arm | upper | full | status | quit', flush=True)
        snapshots, heads = [], []
        prev_seq = None
        start_cal = None
        while True:
            while not commands.empty():
                cmd = commands.get_nowait()
                if cmd in ('quit', 'q', 'exit'):
                    return
            with lock:
                sample = shared['sample']
            if sample is None or time.monotonic() - sample[1] > args.max_age_ms/1000:
                time.sleep(.02)
                continue
            seq, t, q, dq, heading = sample
            if seq != prev_seq:
                prev_seq = seq
                if start_cal is None:
                    start_cal = t
                snapshots.append(q.copy())
                heads.append(heading)
            if start_cal is not None and t - start_cal >= args.calibration_seconds:
                if len(snapshots) < 15:
                    print('Calibration insufficient fresh frames; retrying', flush=True)
                    snapshots, heads, start_cal = [], [], None
                    continue
                calibrated = np.median(np.stack(snapshots), axis=0)
                initial_yaw = math.atan2(np.mean(np.sin(heads)), np.mean(np.cos(heads)))
                break
            time.sleep(.01)
        print(f'Captured {len(snapshots)} fresh calibration frames; mode=stand; SONIC may now connect', flush=True)
        estimator = MotionEstimator()
        generator = TrajectoryGenerator(args.hz, args.horizon, args.max_rate,
                                        args.max_accel, args.prediction_ms, args.max_extrapolation)
        mode = 'stand'
        index = sent = skipped = received_unique = 0
        last_seq = None
        next_tick = time.monotonic() + .8
        last_log = next_tick
        if args.csv:
            import csv
            log = open(args.csv, 'w', newline='', buffering=1)
            writer = csv.writer(log)
            writer.writerow(['time_monotonic', 'mode', 'seq', 'source_age_ms',
                             'frame_index', 'overlap_peak_rad', 'max_pred_delta_rad']
                            + ['moxi_' + n for n in NAMES]
                            + ['command_' + n for n in NAMES]
                            + ['relative_yaw_rad'])
        while True:
            while True:
                try:
                    cmd = commands.get_nowait()
                except queue.Empty:
                    break
                if cmd in ('quit', 'q', 'exit'):
                    return
                if cmd in ('stand', 'right_arm', 'upper', 'full'):
                    mode = cmd
                    print(f'Mode={mode}', flush=True)
                elif cmd == 'status':
                    print(f'mode={mode} sent={sent} skipped={skipped} fresh={received_unique} idx={index} overlap={generator.overlap_peak:.4f}rad', flush=True)
                else:
                    print('Commands: stand | right_arm | upper | full | status | quit', flush=True)
            now = time.monotonic()
            if now < next_tick:
                time.sleep(min(next_tick-now, .005))
                continue
            next_tick += 1./args.hz
            if next_tick < now:
                next_tick = now + 1./args.hz
            with lock:
                sample = shared['sample']
            if sample is None or now - sample[1] > args.max_age_ms/1000:
                skipped += 1
                if now - last_log > 1.5:
                    print('STALE MOXI: no new packet; return SONIC to safe reference', flush=True)
                    last_log = now
                continue
            seq, source_t, q, dq, heading = sample
            if seq != last_seq:
                estimator.push(seq, source_t, q, dq, heading)
                received_unique += 1
                last_seq = seq
            target, trend_v, trend_a, confidence = estimator.estimate()
            # Encoder modes in SONIC are separate from the Stage 7 keyboard
            # modes; retain the known-working Stage 6A Protocol V1 G1 path.
            predicted, vel = generator.generate(target, trend_v, trend_a,
                                                 confidence, now, mode,
                                                 calibrated, index)
            try:
                packet = encode_packet(index, predicted, vel,
                                       wrap_pi(heading-initial_yaw), args.horizon)
                if pub is not None:
                    pub.send(packet, zmq.NOBLOCK)
                sent += 1
                if log is not None:
                    writer.writerow([f'{now:.6f}', mode, seq,
                                     f'{(now-source_t)*1000:.2f}', index,
                                     f'{generator.overlap_peak:.5f}',
                                     f'{np.max(abs(predicted-predicted[0])):.5f}']
                                    + [f'{v:.6f}' for v in q]
                                    + [f'{v:.6f}' for v in predicted[0]]
                                    + [f'{wrap_pi(heading-initial_yaw):.6f}'])
                index += 1
            except (ValueError, zmq.Again) as exc:
                skipped += 1
                print(f'Packet rejected: {exc}', flush=True)
            if now - last_log > 2:
                print(f'mode={mode} sent={sent} skipped={skipped} seq={seq} '
                      f'age_ms={(now-source_t)*1000:.1f} '
                      f'overlap_peak_rad={generator.overlap_peak:.3f} '
                      f'confidence={confidence:.2f}', flush=True)
                last_log = now
    except KeyboardInterrupt:
        print('\nStopping Stage 7', flush=True)
    finally:
        stop.set()
        receiver.RemoveOnUpdateListener(callback)
        if started:
            receiver.StopBackgroundUpdate()
        else:
            receiver.Finish()
        if pub is not None:
            pub.close(linger=0)
        if log is not None:
            log.close()


if __name__ == '__main__':
    main()
