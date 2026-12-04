# 1. The machine, your worktree, and a job

The rules themselves live in [RULES.md](../solidworks/RULES.md), [cad-workstation.md](https://github.com/jaylamping/roark/blob/main/conventions/cad-workstation.md) and
[cad.md](https://github.com/jaylamping/roark/blob/main/conventions/cad.md). This page is the order to do things in.

## Before the first script

1. **Machine (`joey-vm` primary) & Mandatory VM Lease.** CAD runs on `joey-vm`, a Windows 11 ARM Parallels VM on the
   MacBook (managed from macOS with `cad vm` / `pc/vm.py`; see [cad_daddy.toml](../cad_daddy.toml) for RAM/CPU profiles;
   pipeline jobs live in `C:\code\jobs`, [09-pipeline.md](09-pipeline.md)). `holly-pc` and `Joey-PC` are fallbacks when
   asked (`J:\code\...`, `subst J: C:\joe` if `J:` is missing).

   **Maintaining a tokenized VM lease is mandatory, not optional.** Every model/agent interacting with `joey-vm` must
   acquire a lease carrying its originating `--thread-id` (T3 Code thread ID or harness session ID) in the shared lease
   folder (`~/.cad-daddy/vm-leases/` on macOS = `Z:\.cad-daddy\vm-leases\` inside `joey-vm`). Acquiring returns an
   `owner_token` and `generation`; pass `--lease <id> --token <token>` (or export `CAD_VM_LEASE` and
   `CAD_VM_LEASE_TOKEN`). `cad vm exec`, `cad vm selftest`, and `cad job submit` require both and auto-refresh the
   heartbeat. `cad vm stop` enters a draining barrier and refuses while any other active lease or SolidWorks process
   exists (or if guest tools are unreachable), printing each holder's `thread_id` and `harness` so you can confirm
   whether that thread is still working before shutting down or resizing the VM.

   ```bash
   cad vm status                           # check VM state, host/oMLX RAM budget, and active leases
   cad vm start --profile model \
     --lease <id> --thread-id <t3-thread-id> --harness t3-code --task "<what>"
   export CAD_VM_LEASE=<id> CAD_VM_LEASE_TOKEN=<token-from-start>
   cad job submit --script solidworks/selftest.py --request-id st-1 --wait -- model
   cad vm lease release <id>               # or: cad vm stop --release-lease <id>
   ```
   Ensure keep-awake is running so macOS does not throttle the VM when unattended:
   `zsh pc/keepawake_mac.sh status` on macOS and `python pc/keepawake.py status` inside `joey-vm`.
2. **Workspace / Worktree.** Work in your own branch or worktree, never in a shared main clone:
   ```bash
   git -C C:/code/roark fetch origin
   GIT_LFS_SKIP_SMUDGE=1 git -C C:/code/roark worktree add C:/code/roark-wt/<session> -b <branch> origin/main
   ```
   Inside `joey-vm`, macOS home is mounted at `\\Mac\Home` (`Z:\`).
3. **Look before you launch.**

   ```bash
   python solidworks/sw_instance.py --status     # every SolidWorks process and whether it answers
   python pc/claims.py list                       # who holds what
   ```

   | `--status` shows | Meaning | Do |
   | --- | --- | --- |
   | nothing, or instances that answer | clear | go on |
   | `busy` | another session is meshing, solving or reading a result back; it does not answer meanwhile | go on: `launch()` starts beside it. Without the keeper the new instance can sit at the splash screen until the oldest instance answers, which `launch()` waits out ([RULES.md](../solidworks/RULES.md#launching-beside-a-busy-instance)). Never treat the other instance as hung |
   | `HALF-CLOSED` | a dead instance that stalls every launch on the machine | stop. Run `python solidworks/sw_kill.py --dead` or report the PID. Do not launch |

4. **Memory.** `job()` refuses to start under `machine.min_free_gb` (default 8 GB, configurable in `cad_daddy.toml` or
   `CAD_MIN_FREE_GB`). A dip under the floor is other jobs working, not a reason to drop the task: `job(wait_s=1800)`
   waits for memory as it waits for a busy instance. On `joey-vm` one builder works at a time and its studies run one
   after another ([09-pipeline.md](09-pipeline.md)); remember the VM shares unified memory with local host models
   (`cad vm status` reports both). On `holly-pc` (32 GB) each job stays near 6 GB.
   A `STALE` claim of another session is not yours to clear: leave it, and mention it in your report.
5. **Claim** your worktree when sharing a machine, and add the PID once you have one:
   `python pc/claims.py claim <session> --worktree C:/code/roark-wt/<session> --status "<what>"`.

## A job

```python
import sys
sys.path.insert(0, r"C:\code\cad-daddy\solidworks")
from swkit import *

with job() as j:            # launches your own instance; closes it on the way out, also after an error
    ...
```

- **One script is one job is one instance.** The instance is closed when the script ends. **Why:** an instance's committed
  memory only grows (one reached 26 GB over about 30 rebuilds), and a fresh one costs four seconds on holly-pc.
- **Run it in the foreground or detached, never under `timeout`.** A bare `timeout` kills the python client in the middle
  of a COM call and leaves SolidWorks half-closed, which stalls every other thread's launches (2026-11-11).
- **Never stop a script while SolidWorks is meshing or solving.** Let it finish. If it truly must end, end the instance
  through its own handle (`j.inst.close()`), not the python process.
- **Two scripts of yours must not share a state file or a folder for one instance.** If you use `session(state_file)` to
  keep an instance across scripts, each job has its own state file, and you call `end_session(state_file)` at the end.
- **A job that sits idle writes a stall report.** After 180 s with nothing happening, `job()` and `session()` write
  `stall_<pid>_<time>.txt` beside the log (the line the script stopped at, the instance's open windows) and a `STALLED`
  line in the claims folder's `runs.log`. Read it before anything else. A hidden "continue to load SOLIDWORKS
  Simulation?" prompt is answered Yes for you; if you meet one by hand, press Yes in your own instance and never kill
  it ([RULES.md](../solidworks/RULES.md)). `python pc/sw_watch.py <folder>` lists the kinds of failure new on this PC.
- **Long jobs beat:** `python pc/claims.py beat <session> --status "case 3 of 7"` between cases.
- **Other python work** (post-processing, mesh checks, slicing) runs under the cap:
  `python pc/capped.py --mb 6144 -- python script.py`. Not SolidWorks clients: SolidWorks would land in the same cap.
  **Why:** an uncapped point-in-mesh test reached 61 GB and took holly-pc offline (2026-11-12). Work on meshes in plane
  sections or in chunks, never whole-mesh tests. For "is this point in the solid" use `sheet.inside()`: numpy only,
  20,000 points against 8,000 triangles in five seconds. `trimesh.contains` has no accelerator on this machine and broke
  a 4 GB cap on 5,000 points (2026-11-13).
- **The keeper is not yours.** Where the machine has it switched on (holly-pc does), `--status` shows one idle
  instance marked "keeper". It is the oldest SolidWorks running and takes every new launch's startup call, so a launch
  no longer waits behind another session's mesh or result read-back (22 launches in about 2 s each, 2026-11-13).
  `launch()` starts it when it is missing. Never attach to it, open a document in it or close it. It holds one of
  SolidWorks' two Auto Recover slots, so your instance may start with `no_auto_recover`: save after each step.
- **A dead instance in the way:** `python solidworks/sw_kill.py --list`, then `--dead`. It ends only half-closed or
  abandoned instances and stray solvers, after watching them. Never `--force` on an instance that is not yours.
- **When the clock matters, keep launches few.** With the keeper a launch takes seconds. On a machine without it a
  launch can wait minutes behind another session's solve: `job(wait_s=1800)` keeps asking for that long instead of
  raising `did not answer` (run such a job in the background if your shell tool has its own time limit). Either way,
  put build, checks and studies in one job (at most four studies), and do the thinking, the hand calculations and the
  pictures while it runs.

## When a script hangs or dies

1. Do not start another instance. Run `sw_instance.py --status`.
2. `busy`: it is working. A 400,000-node contact solve takes 7 to 11 minutes; reading back 2.4 M nodes over COM took over an
   hour. Wait.
3. Read `%TEMP%\sw_hidden_<pid>.log`: a hidden modal dialog blocks the instance, and the log names it. No file means
   nothing has been hidden yet, which is normal. A last line
   `#32770 | Simulation` during a solve is the solver asking a question ("Excessive displacements detected"); the
   solver's files beside the model stop changing while it waits. `swfea.static()` answers that one
   ([05-fea.md](05-fea.md), contact rule 8). In your own instance only, you may read such a dialog and press its button.
4. If your own instance is stuck, end it through `end_session(state_file)` or `Instance.close()`, which force-stop your own
   PID and its solver. You may never stop another session's process.
5. If it is `HALF-CLOSED` and not yours, give Joey the `taskkill` line and stop.

## joey-vm: how the machine is set up

Rebuild it this way if it is ever lost; each line cost a slow day to find (joey-vm benchmark, 2026-11-15).

- Parallels Desktop Pro on the MacBook (M5 Max, 128 GB). VM: 16 CPUs, about 80 GB of memory, Windows 11 Pro ARM.
  SolidWorks 2026 with Simulation runs x64 under Windows' own emulation; leave the SLDWORKS.exe emulation settings at
  their defaults.
- **Adaptive Hypervisor off** (VM configuration, CPU and Memory). With it on, macOS cut the VM's CPU whenever nobody
  was at the Mac, and the same solve took from 77 s to 172 s.
- **Keep the Mac awake while SolidWorks works:** `python pc/keepawake.py install` in the VM, and
  `zsh keepawake_mac.sh install` on the Mac ([pc/keepawake.py](../pc/keepawake.py)). The VM writes a beat file into
  the Mac's home folder while SolidWorks or a solver is busy, and the Mac runs `caffeinate` while the beat is fresh.
- Windows core parking off: `powercfg -setacvalueindex scheme_current sub_processor CPMINCORES 100`, then
  `powercfg -setactive scheme_current`.
- Python 3.12 x64 with pywin32, psutil, numpy and scipy; Git for ARM64 with `core.autocrlf` true (`.gitattributes`
  keeps `*.sh` at LF so the Mac script runs).
- Simulation's work folder is `%TEMP%`, shared by every instance: `swfea` meshes one instance at a time for that reason
  ([05-fea.md](05-fea.md)).

## When you finish

Close SolidWorks (leaving the `with` block does it), commit and push what should be kept, then
`python pc/claims.py release <session>`.
