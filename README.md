# G1Motion

**Distributed Multi-Humanoid Teleoperation and Motion Orchestration**

[Mopel Kitele](mailto:mopel@gatech.edu) and [Jaehwi Jang](mailto:jjang318@gatech.edu) · Georgia Tech LIDAR Lab

We built G1Motion to make it practical to collect demonstrations on physical humanoids. Egocentric video records how a person performs a task. A teleoperated robot also reveals how its joint limits, balance and onboard controller shape the movement it can execute. Our system translates wearable human input into motion references, distributes them to the fleet and keeps whole-body control on each robot.

With a single MOXI suit, we teleoperated a physical Unitree G1 without a gantry, commanded it to walk and turn, and extended whole-body teleoperation to two G1s at once. The MOXI bridge can serve all three robots. For the three-robot demonstration, we chose PICO as a second operator interface and used one headset and two handheld controllers to teleoperate Zhao, Lugan and Zhang. We also scheduled prerecorded motions across all three G1s and demonstrated sustained visible synchronization during dance sequences.

![Three Unitree G1 humanoids turning on one supporting foot](docs/figures/dance-on-hardware.jpg)

*Zhao, Lugan and Zhang execute a coordinated turn under independent onboard SONIC control.*

[Project Website](https://proximafortuna.github.io/G1Motion-Publication/) · [Technical report (PDF)](https://proximafortuna.github.io/G1Motion-Publication/assets/documents/G1Motion_Technical_Report.pdf)

## Human motion retargeting

The MOXI SDK supplies a robot-model pose, joint velocities and base orientation. Our bridge aligns the wearer's heading during a neutral hold, applies the selected joint mask and maps all 29 joint coordinates into SONIC's wire order. A fresh suit sample describes the present pose, while SONIC requires future references. We estimate velocity from recent measurements, taper it over 100 ms and hold the predicted configuration for the rest of the horizon. Each ZeroMQ message carries 46 samples spanning 900 ms. The next measurement updates the overlapping targets. [MOXI-to-SONIC bridge](teleoperation/moxi/moxi_to_sonic.py)

## Multi-humanoid teleoperation

The MOXI bridge publishes a shared whole-body reference over ZeroMQ. Each participating G1 subscribes to that stream. For PICO, we integrated the existing headset interface with our fleet deployment and monitoring tools. With either input, each robot runs SONIC on its own Jetson Orin NX and computes motor commands from the operator reference and its local state. [Fleet dashboard and controller management](fleet/app/)

## Distributed motion synchronization

A motion index can refer to different files on different controllers. During PREPARE, each agent confirms the current SONIC selection and reports its name, frame count and content digest. The coordinator verifies agreement, estimates the clock offsets and issues a common deadline with ARM. COMMIT authorizes the agents to start their controllers against robot-local monotonic clocks. In the instrumented playback trial, the controllers shared 51 motion names, verified the selected 639-frame reference and entered it at frame zero. [Motion selection](fleet/fleet_motion.py) · [Coordinator and robot agent](fleet/fleet_sync.py)

## Experimental characterization

| Measurement | Recorded result | Interpretation |
| --- | --- | --- |
| MOXI reference generation | 89,360 logged updates across three traces. The median interval was 20 ms and the sustained rate was 39.9–40.0 updates/s. | Longer gaps reduced the average update rate below the 50 Hz target. |
| Reference reception | Zhao decoded 7,750 packets in 155 s and Lugan decoded 1,400 in 28 s. | Each monitor decoded the wire format at about 50 packets/s in a separate receiver test. |
| Onboard processing | Median observation-to-command time was 4.249 ms on Zhao, 4.274 ms on Lugan and 4.292 ms on Zhang. | This stage took about 21% of the nominal 20 ms controller period. |
| Fleet communication | Across 5,400 ICMP replies, median RTT was 3.585 ms for Zhao and 3.795 ms for Zhang over Wi-Fi, and 1.660 ms for Lugan over Ethernet. | Wireless RTT reached 110–111 ms at the extremes. Scheduling in advance keeps network delivery off the time-critical trigger path. |

## Engineering contributions

**Mopel Kitele** developed the MOXI calibration, retargeting, forecasting, serialization and streaming implementation. He built the distributed deployment and motion scheduling infrastructure, integrated the network, extended the operator tooling and conducted hardware experiments and timing measurements.

**Jaehwi Jang** contributed to the development of G1Motion through the design and implementation of the fleet management dashboard, controller management interfaces, gait selection and hold-to-move controls, motion-library curation and validation, and physical humanoid hardware experimentation.

Unitree supplied the G1 hardware, NVIDIA supplied SONIC and the Jetson platform, and MOXI and PICO supplied the input technologies.

## Installation and operation

**MOXI.** Install the MOXI Player and Receiver for Robot SDK on the acquisition workstation. The bridge expects the SDK’s `moxi_bridge` package, robot-model output on channel 1, and NumPy and PyZMQ in `/usr/bin/python3`. On Ubuntu, install `python3-numpy` and `python3-zmq`. Set `MOXI_SDK_ROOT` to the directory containing `moxi_bridge/`. From the repository root:

```sh
teleoperation/moxi/run.sh --self-test
teleoperation/moxi/run.sh --dry-run
```

The self-test checks packet framing, joint permutation, extrapolation bounds and mode selection without opening a receiver. The dry run uses the suit but does not transmit. For hardware, set `PUBLISHER_IP` to the workstation’s fleet-facing IPv4 address and run `teleoperation/moxi/run.sh --bind "$PUBLISHER_IP"`. Hold the calibration pose until the bridge reports readiness. The publisher starts in `stand`; the console accepts `right_arm`, `upper`, `full` and `quit`. Configure each participating SONIC process with `--input-type zmq --zmq-host "$PUBLISHER_IP" --zmq-port 5556 --zmq-topic pose`. Each subscriber uses the same publisher and runs its own G1 policy. Install the compatible SONIC binary, models, TensorRT runtime and Unitree DDS interface on each Jetson. [NVIDIA SONIC deployment](https://nvlabs.github.io/GR00T-WholeBodyControl/)

**Fleet dashboard and PICO.** The FastAPI monitor and controller endpoints are in [`fleet/app/`](fleet/app/), with the browser interface in [`static/`](fleet/app/static/). Copy the example configuration, substitute your addresses and verify each robot’s SSH user, key, launch command, DDS interface and reference directory. The native launcher expects the key path on the workstation. The Compose service mounts its key at `/keys/id_rsa`. For a native Python 3.10+ installation:

```sh
cd fleet
cp robots.yaml robots.local.yaml
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./run_dashboard.sh
```

Open `http://127.0.0.1:8080` to monitor the fleet or `/control` to manage its controllers. `control.dry_run` defaults to true in the example. Use a trusted, isolated robot network and keep a physical emergency stop within reach during live operation. The dashboard stop acts through the running software. Docker Compose also provides the workstation chrony service; [`timesync/`](fleet/timesync/) contains the robot-side setup. For PICO, pair and calibrate the headset and controllers using the vendor interface, then configure each robot’s local SONIC deployment to receive the common input. [PICO setup](https://nvlabs.github.io/GR00T-WholeBodyControl/getting_started/vr_teleop_setup.html) · [SONIC streaming inputs](https://nvlabs.github.io/GR00T-WholeBodyControl/tutorials/zmq.html)

**Scheduled playback.** Obtain compatible SONIC references directly from their providers. Place identical motion directories under `~/sonic-residual-c374bae/gear_sonic_deploy/reference/sync_gallery90` on each robot. Keep the coordinator’s library under `reference/sync_gallery90/` in this checkout or set `G1MOTION_GALLERY`. Configure the selector’s SSH aliases `G1` (Zhao), `Lugan` and `Zhang` locally. Set `G1MOTION_ZHAO_IPV4`, `G1MOTION_LUGAN_IPV4` and `G1MOTION_ZHANG_IPV4` to their numeric fleet addresses on the coordinator. The checked-in addresses are reserved examples.

Start keyboard-mode SONIC in the `sonic_demo` tmux session on each robot, capturing its startup and controller output in `~/sonic_fleet.log` from the beginning of library loading. Deploy [`fleet_sync.py`](fleet/fleet_sync.py) to each robot and run `python3 fleet_sync.py agent --name NAME` there, using its selector identifier for `NAME`. The agents use UDP port 19041. From the repository root on the workstation, list common motions with `python3 fleet/fleet_motion.py list`. With all three robots safely paused, use `python3 fleet/fleet_motion.py select "$MOTION"` to select a unique motion name. Once the operators have confirmed clearance, `python3 fleet/fleet_sync.py play "$MOTION" --execute` initiates the scheduled transaction.

**Motion sources.** The optional [offline converter](tools/motion/g1moves_to_sonic.py) uses NumPy and SciPy to resample a trusted G1 Moves retarget PKL and export joint and root reference CSVs for inspection. The robot agents validate the complete installed playback references. We adapted G1 Moves by Mitch Chaiet / Experiential Technologies, with performances by Mitch Chaiet and Jasmine Coro. Obtain data directly under the applicable terms. [G1 Moves](https://huggingface.co/datasets/exptech/g1-moves) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · [Motion Data by Bones Studio](https://bones.studio/) · [BONES-SEED terms](https://bones.studio/info/seed-license)
