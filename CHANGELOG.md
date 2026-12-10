# Changelog

Newest first. A release's section is its tag's notes. "Paralon API" in
each section names the responses that release's tests were written
against: the tool reads `GET /nodes` and writes `PATCH /nodes/{id}`
(`available`) and `POST /nodes/{id}/reclaim`, on
`https://paraloncloud.com/api/v1`.

## 0.11.1 — 2026-12-10

A fix to 0.11.0's two spot-node pauses. Paralon confirmed (2026-12-10)
that `PATCH /nodes/{id}` `available=false` only stops NEW rentals: its
worker keeps running. The real pause, the one the Paralon dashboard's
Pause button sends, is `POST /nodes/{id}/reclaim`: it stops new rentals
AND the worker. (Paralon's docs said PATCH before; they have fixed them.)
The resume is still `PATCH` `available=true`. No config or state-file
change.

- **A Vast renter on a spot node:** after the usual `available=false`,
  the tool now sends `reclaim` before its wait for Paralon's workers to
  exit, only while no Paralon rental runs (a running spot rental is
  reclaimed by rule 1, as before). Wait, deadline and the kill of what is
  left are unchanged; a reclaim that fails kills at once.
- **The grown-worker reset** pauses with `reclaim` instead of
  `available=false`, then waits and resumes with `available=true` as
  before. A reclaim ends an active spot rental (~2 min renter notice), so
  the reset also never runs while a worker serves or renders, and the
  machine is re-read just before the reclaim: a Paralon rental container
  found there skips it. A reclaim that fails leaves the resume owed to the
  next pass.
- **Known limit:** while Paralon's worker is generating, the card is
  nearly full and Vast's bandwidth test on a listed machine can fail.
  Paralon plans to release idle memory in its worker.

Paralon API: unchanged responses; the `reclaim` call is the one the tool
already used for rule 1.

## 0.11.0 — 2026-12-09

Paralon's own workers in dual mode, judged one by one. An idle inference
worker no longer takes the machine off Vast, a serving one gets the card
within about half a second, and on a spot node Paralon's own pause frees
the card for a Vast renter before anything is killed. No change to the
config format beyond new optional keys (all defaulted); the state file
gains `grown_reset_at`; `GET /api/status` only gains `machine.workers` and
`machine.vram`.

Upgrade notes:
- **Dual mode now keeps Vast listed beside an idle Paralon inference
  worker** (`worker_relax`, default on) while the card keeps 3000 MiB free.
  Set `"worker_relax": false` to keep 0.10.0's behaviour.
- **A serving worker stops your idle job** (`docker kill`; a Vast default
  job also through `vastai stop instance`) and unlists Vast; the job is
  started again after the release. If your idle job is tuned (clocks, power limit), set
  `serve_revert_command` / `serve_restore_command`; this tool does not know
  your tune.
- **Use a spot node.** On-demand nodes keep 0.10.0's immediate kill under a
  Vast renter, and get no grown-worker reset.

- **An idle Paralon inference worker is no tenant** (dual mode,
  `worker_relax`, on by default). A `paralon-inference-*` container whose
  own GPU use (read per process with `nvidia-smi pmon -c 1 -s u`, matched to
  the worker's processes) is under `worker_busy_pct` (10 %) once past its
  `worker_warm_s` (180 s) warm-up leaves Vast listed and lets the host's
  idle job run beside it -- while the card keeps `worker_free_vram_mib`
  (3000 MiB) free, plus `idle_job_reserve_mib` (512 MiB) while the idle job
  is not running. Under the margin it is a tenant as in 0.10.0: Vast's own
  bandwidth test fails with cudaMalloc on a nearly full card and the
  machine is delisted. Ported from the fleet's idle relax (W-488 / W-497).
  - A worker still loading, and a pre-worker sidecar
    (`paralon-hf-download-*`, `paralon-netprobe-*`, `paralon-netguard-*`)
    for its first 180 s, hold the idle job but never unlist Vast; a hold
    that was only a warm-up leaves no 5-minute settle behind it.
  - Any unread reading (the GPU, a start time, a machine with more than one
    GPU) keeps 0.10.0's tenant rule; a worker relaxed last pass rides out 4
    unread passes in a row first, so one failed read never flaps the listing.
  - The machine read gains one section: the Paralon containers' start times
    (the machine's own clock), each worker's process ids, `pmon` (only while
    a worker runs) and each GPU's free memory. It never fails the read.

- **A serving worker gets the card.** When a worker's own GPU use reaches
  `worker_busy_pct`, the host's idle job is held (`serve_hold`, "stop" by
  default: `docker kill`, its start owed in the `idle_job` list; a Vast
  default job is also stopped through `vastai stop instance` so Vast's
  daemon does not start it again beside the worker) and
  `serve_revert_command` runs right after it (put the idle job's clock /
  power tune back to stock), and Vast is unlisted (owner ruling: serving
  unlists Vast to protect Paralon's requests). A serve watch -- one shell
  per machine, started while an idle worker runs beside the idle job, ended
  when no worker is left -- reads the workers' use about once a second and
  holds within ~0.5 s of the reading; each pass is the fallback. Released
  (the idle job started again, as after any hold) once every worker has
  been under the threshold for `worker_release_s` (180 s); that window is
  the serving's settle, no 5-minute one follows. Never beside a Vast
  renter, running or stored. `serve_hold` "pause" (opt-in) uses `docker
  pause` / `unpause` (+ `serve_restore_command`) for a plain Docker idle
  job only: **Vast destroys a default-job container left paused**, so a
  `C.<id>` job is stopped as above whatever the setting. A paused idle job
  left by a restart is released by the next pass. "off" leaves it
  running.

- **A Paralon render does not unlist Vast.** A `blender-render` container
  (Paralon stops the worker, renders a frame, restarts it) holds the host's
  idle job but leaves Vast listed and stamps no settle; a Vast renter
  arriving still wins the card (rule 1 kills the render). Ported from the
  fleet's W-493 ("let Vast win during renders"). `render_unlists_vast: true`
  keeps 0.10.0's tenant rule for it.

- **On a spot node, Paralon's own pause frees the card for a Vast renter.**
  Live-confirmed 2026-12-09: on a SPOT node, `PATCH /nodes/{id}`
  `available=false` makes Paralon's agent stop its own workers (~1.7 s); on
  an ON-DEMAND node it does not. When a Vast renter arrives on a spot node,
  the pause (already sent first by rule 1) is now given
  `spot_pause_wait_docker_s` (20 s; `spot_pause_wait_vm_s`, 5 s, while no
  `C.<id>` container shows -- a VM rental) to empty the card, the machine
  read every 0.5 s; only what is left at the deadline is killed, and the
  decision log names the path that freed the card. The agent is stopped
  after the wait (it is what stops the workers). On-demand nodes, a
  Paralon rental, an unread API and `0` keep 0.10.0's immediate kill. A
  worker started while the node was on-demand ignores a pause until it is
  restarted after the switch to spot: the deadline's kill covers it. The
  wait runs inside the pass (other machines wait up to that long).

- **A grown worker is reset on a spot node.** After serving, Paralon's
  image worker keeps nearly the whole card (live: 87 MiB free of 24 GB), so
  it never reads idle within the margin again and Vast stays off. On a SPOT
  node, a worker idle for `grown_worker_reset_min` (10) minutes with free
  memory under the margin is reset: the node is paused (its agent stops the
  worker), the tool waits up to `grown_worker_wait_s` (60 s) for it to
  exit, then resumes the node, and Paralon reloads the worker at its normal
  size. At most once per node per `grown_worker_reset_every_s` (4 h); the
  state file gains `grown_reset_at`; the took-off flag is saved before the
  pause, so a crash in between is resumed by the next pass. A worker that
  ignores the pause is left (nothing killed) and the node resumed. `0`
  turns it off; never on an on-demand node, under a rental or a Vast
  renter.

- **The agent running is not the node online.** When the Paralon agent
  runs but the node reads offline for `agent_offline_warn_s` (600 s), one
  warning goes out a spell; it names "Invalid agent image" when the
  agent's log tail (`docker logs --tail 50`, read once at the warning)
  shows it -- Paralon refuses an agent image it no longer approves and the
  container keeps running. With more than one agent container on the
  machine the warning names the running one and the newest; only the
  newest is ever started by this tool. `0` turns it off.

## 0.10.0 — 2026-12-07

Renter safety in dual mode. A Paralon tenant now takes the machine off
Vast for the length of its rental, nothing of ours runs beside it, and
the Paralon agent stays off under a Vast renter even while an API read
fails. No change to the config format; `GET /api/status` only gains
fields (`paralon.online`, `paralon.read_at`, `paralon_read_slow_s`,
`paralon_read_stale_s`), none removed or renamed.

Upgrade notes:
- **Dual mode now unlists Vast while a Paralon tenant is on the machine**
  (a Paralon rental, or any Paralon container such as inference) and
  relists it 300 s after the tenant leaves. Earlier releases only held
  back a relist and left an already-listed machine on Vast, where a Vast
  renter could land beside the Paralon workload. A machine with a running
  or stored Vast instance is never unlisted.
- **This reverses 0.5.0's "ignore Paralon leftovers" choice.** A
  leftover Paralon container held VRAM on a dual-listed machine, Vast's
  bandwidth test failed with cudaMalloc, and the machine was delisted.
  The relist now waits for the machine to be clear, whatever the API
  says, with a 180 s cap on a hold seen only from a rental container.
- **Your idle job is stopped beside a Paralon tenant** and restarted
  after the same settle. A failed stop backs off (30 s up to 10 min) and
  warns once a spell.


- **The host's idle job is stopped beside a Paralon tenant.** Until now a
  Paralon container other than the agent and a rental only held the idle
  job's restart; one already running beside it kept running. It is now
  stopped through the same path as under a Paralon rental (a Vast default
  job through `vastai stop instance`, a plain container with `docker
  stop`; saved to the `idle_job` list first) and started again once the
  tenant is gone and its 5-minute settle is over. Ported from the fleet's
  W-459 STOP_OURS (owner ruling).
  - Never under a Vast renter, running or stored, nor for a tenant rule 1
    killed earlier in the same pass; nothing but the idle job is touched.
  - A stop that does not take (the job still reads running, or the stop
    fails) backs off 30 s doubling to 10 min between attempts and warns
    ONCE a spell, after 4 attempts (the fleet's W-459 r3); the spell ends
    once the job reads stopped or no tenant remains. Under a Paralon
    rental the stop is still retried every pass.
- **A Paralon tenant unlists Vast.** In dual mode, while a Paralon
  container other than the agent and a rental (an inference worker, model
  download or benchmark) runs on the machine and Paralon shows no rental,
  a listed Vast machine is unlisted through the usual path (took-off flag
  and listing terms saved first) and relisted on those terms once the
  container is gone and its 5-minute settle is over. Ported from the
  fleet's W-459 VAST_OFF (owner ruling).
  - Whatever `on_paralon_rental` says: unlike a rental, such a container
    cannot be reclaimed through Paralon's API with notice, and the fleet
    unlists for it under its keep-listed rule too.
  - Never under a Vast renter, running or stored (rule 1 kills those
    containers instead), never on an unreadable machine, never in mode
    `vast`. While Paralon is rented (the API or a rental container), the
    rental's own `on_paralon_rental` rule decides.
  - Only while one runs, as in the fleet: the settle after it holds the
    relist but never unlists a Vast machine still listed.
  - The agent itself is never a tenant, also once its image's tag has
    moved and `docker ps` shows a bare `sha256:` id: the machine read
    resolves such a row's `Config.Image` (one `docker inspect`, at most 8
    rows, only when a row shows a bare id), and a bare-id container named
    `paralon-agent` is the agent too. It is still stopped under a Vast
    renter as the agent. A bare-id idle job or Paralon container is named
    by the same reading.
  - The 10-minute "Vast relist held" warning goes out only while a relist
    is owed and the node is not available on Paralon: a tenant on an
    available node is Paralon's own work, however long.
- **Fix: rule 1's machine half runs when an API read fails.** A gap older
  than this release (it predates the Paralon-state work above): a pass
  that could not read Vast, could not read Paralon, or could not find the
  Paralon node returned before rule 1, so the Paralon agent and the
  containers it started kept running beside a Vast renter for as long as
  the outage lasted. Now, on each of those passes, a machine with
  `paralon_agent` that reads a running Vast renter (a `C.<id>` container on
  the machine, or Vast's running count when Vast was readable) still gets
  the agent stopped and its containers killed -- no API needed. The
  Paralon pause and the reclaim still wait for the API.
  - A Paralon rental container alone (the API read and showing no rental)
    keeps the agent up beside a running Vast renter for 3 minutes at most,
    counted only over passes that read the API: then it is taken as an
    orphan, the agent is stopped and one warning is sent. While Paralon's
    API cannot be read, a rental container counts as rented and the 3
    minutes do not run. The verdict belongs to that container (by id): a
    different rental container starts a fresh 3 minutes. The container
    itself is never touched.
  - When Vast cannot be read, Paralon's reading is still used: this pass's
    `GET /nodes` if Vast lacked only this machine, or the client's cached
    reading if it is within the slow read cadence
    (`paralon_min_get_interval_s` + `poll_interval_s`; no extra call).
    Otherwise the API counts as unknown.
  - If the API then reads the node rented beside the Vast renter, the
    rental's container runs on the machine and this tool had stopped the
    agent, the agent is started ONCE for that rental (after the reclaim is
    sent) so it can run the reclaim -- never on the API's word alone, which
    with the agent stopped can be a stale reading; its other
    containers are still killed every pass, and it is stopped again once
    the rental ends. One warning if that start fails, or if the rental is
    still on the API 5 minutes later.
- **The Paralon agent starts after a Vast rental only once the machine
  has stayed free for 2 minutes, and a failed start backs off.** The agent
  can reach a renter's GPU and containers, so a hand-over from one Vast
  renter to the next must not start it in the gap.
  - The start waits until the machine reads no Vast renter and the GPU free
    on consecutive passes for 120 s and at least 3 passes, each pass with
    its own Vast read. A
    renter, a busy GPU, an unreadable machine, an unreadable Vast or
    Paralon read, an idle gap of over 30 s between the end of one pass and
    the start of the next (3 x `fast_poll_s` if that is more) or a restart
    starts the count again. A slow pass (an ssh hanging on another machine)
    does not. The log names when the wait ends: `hold: ... starting the
    Paralon agent once both stay so on every pass until <time>`, and
    `status` / the web UI show the service's own wait.
  - A start still not made 10 minutes after the renter left (the GPU never
    reads free, or the 2-minute run keeps restarting) warns once.
  - A failed start -- `docker start` / `systemctl --user start` erroring,
    or the agent down again within 10 minutes of a start, even after a read
    showed it running -- is retried after 10 minutes, doubling to 6 hours,
    with ONE warning notification until the agent has run 10 minutes (it
    was one a pass, rate-limited to one per 10 minutes). No `fast_poll_s`
    passes while it backs off. A stop of ours under a new renter is not a
    failed start; a stop by hand within 10 minutes of a start is (the agent
    is started again after the back-off).
  - **A stored Vast instance is a renter for the agent**: it is stopped
    (and the containers it started killed) while an instance is stored,
    and started only once none is (it could resume onto the GPU at any
    moment). No `fast_poll_s` passes while one is stored. Beside a live
    Paralon rental (the API's, or its container before the API shows it) a
    stored instance kills nothing and the agent stays up: no renter's
    process is on the GPU yet, and the rental's sidecars are Paralon
    containers too.
  - Under a running Vast renter, the agent's other containers (inference
    worker, download, benchmark) are killed whatever the API says: while a
    Paralon rental runs (the API, or its container before the API shows it)
    only the agent itself stays up to run the reclaim, and with
    `agent_control: none` they are killed too (the agent is left alone).
  - An unreadable machine under a Vast renter already notified (`cannot
    read the machine`, at once, then at most every 10 minutes); now tested.
  - Ported from the fleet's W-460 rules (120 s settle, 600 s doubling
    back-off, one notice a spell, any stored instance a renter, only a
    real Paralon rental keeps the agent up).
- **A Paralon container on the machine holds Vast's relist, whatever
  Paralon's API says.** This reverses v0.5.0's choice to ignore Paralon's
  leftovers (the agent's inference workers, model downloads and benchmarks)
  in the hand-back after a Paralon rental. Why: on a fleet machine Vast was
  relisted under a running `paralon-inference-*` container (22.8 GB of GPU
  memory) while Paralon's API read the node available; Vast's bandwidth test
  then ran out of GPU memory and Vast hid the machine.
  - While one runs, a Vast relist this tool owes and the host's idle job
    start both hold: `hold: not relisting Vast yet -- a Paralon container
    runs on the machine (<name>): a tenant whatever Paralon's API says`.
    The relist after the node disappears from `GET /nodes` holds like the
    hand-back after a rental: a rental container, a Paralon tenant, a busy
    GPU or an unreadable machine; its "relisting" warning comes only when
    it relists.
  - And for 5 minutes after the last one is gone (`settling until <time>`):
    Paralon's download and its next inference worker follow each other.
    The time one was last seen is saved to the state file
    (`tenant_seen_at`) at most once a minute while one runs, and the exact
    last sighting on the first pass with none, so the settle runs its full
    5 minutes and a restart or a mode change does not cut it short (a
    restart while one runs may count from up to a minute early); a clock
    stepped back settles from now. A saved time that is not a finite number is ignored.
  - A relist held this way for 10 minutes warns once per hold (the
    node-missing relist too).
  - An unreadable machine holds as before. The hold runs at the normal pass
    interval, not `fast_poll_s` (it can last hours).
  - Unchanged: a Vast renter arriving still kills those containers at once
    (rule 1). (Since the bullet above, a running one also unlists a listed
    Vast machine.)
- **Web UI: the Paralon state says only what is true now.**
  - "This tool paused it and owes the un-pause" (and "Owes: Paralon
    un-pause") shows only while the node reads paused: online, closed to
    new rentals, not rented. An offline node is off for another reason
    (its agent stopped under a Vast renter, say), whatever the took-off
    flag says; the flag itself, and what the service does with it, are
    unchanged. "Offline" is now the engine's own test (`online: false` or
    state `offline`), sent as `paralon.online` in `GET /api/status`.
  - A machine in mode `vast` reads "Vast only, not on Paralon", neutral,
    instead of a warning such as "offline"; amber ("Vast only: listed on
    both") only when Paralon reads its node online and available. The mode
    switch stays, and the table no longer flags an on-demand node there.
  - Each Paralon state shows the age of its node reading, e.g. "paused ·
    read 45 s ago": the time since the client's last good `GET /nodes`
    (`paralon.read_at`, epoch s; no extra call). Dim within the slow read
    cadence (`paralon_min_get_interval_s` + `poll_interval_s`, 180 s by
    default), amber past it, red past that plus the client's longest
    back-off (10 min), when the reads are failing and the service holds.
    `GET /api/status` sends both limits (`paralon_read_slow_s`,
    `paralon_read_stale_s`).
- **README split:** README.md is now a one-page summary; the full reference moved to [docs/REFERENCE.md](docs/REFERENCE.md).
- **`doctor`: the state-file check really writes.** It creates (and
  removes) a temp file in the state directory and opens an existing state
  file for append (nothing written), instead of asking `os.access`, which
  says yes to root on a read-only mount or a full disk. A failure is a FAIL
  with the OS error in its fix line. A missing state directory under a
  regular file is a FAIL too.
- **README: a Discord webhook example** for `notify_command`. `python3`
  builds the JSON body, so a message with quotes or line breaks arrives
  intact (a plain `"$(cat)"` inside the JSON breaks on both).
- **README: `doctor` and `arm` have their own headings** under Commands:
  what each does, the exit codes (`doctor` 0 / 1 on a FAIL; `arm` 0, or 2
  when it refuses on a blocking `doctor` FAIL) and example output; the
  quick start links to both.

## 0.9.0 — 2026-11-08

Web UI: one way to show values, clearer states, a phone layout for
the table, core vs advanced settings and a tiered change flow. No
change to the config format, the HTTP API or what the service does.

- **One cell formatter** on the web page: a missing value (null, NaN)
  reads "—" everywhere, true / false read yes / no, and a value spelled
  `None`, `True`, `False`, `nan` reads the same; the settings diff shows an
  absent key as "— (not set)". The bare "-" placeholders are gone.
- **Offer ends** on each card and in the table, worded "11-21 19:12 ·
  14 d left · rolling 7 d": the date, what is left, then the term
  (rolling N d, or fixed end), from the listing Vast already reports.
  Red under 7 days left on a fixed end, or under 1 day on a rolling one;
  an unlisted machine reads "unlisted".
- **Short coloured states with the whole sentence as a tip**, on the cards
  and in the table. Vast: rented (N), listed, unlisted, unreadable.
  Paralon: rented, available, off: on Vast (paused while a Vast renter has
  the GPU), offline (warn), paused, not found. Tap, hover or focus the word
  for what it means and whether this tool owes the relist / un-pause. A
  rental says only that it is rented, never who rents. The table is one
  column list: Machine, Mode, Status, Vast, Vast price ("$0.40 · bid
  $0.29"), Offer ends, Paralon (an on-demand node flagged in warn),
  Paralon price, Next pass. Prices show at least two decimals.
- **The Table view on a phone** (640 px wide or less) is one card per
  machine instead of a table that scrolls sideways: the name, its status
  and the mode switch on top; Vast, Vast price, Paralon and Paralon price
  in two columns, label over value; Offer ends and Next pass under "More"
  (kept open across refreshes). Same columns and cells as the table.
- **Settings: core vs "Advanced (n)"**. Each settings card shows the
  settings most people change (armed, on_paralon_rental, poll_interval_s,
  idle_job_images, notify_command, vastai_bin, and the listing fallbacks'
  price_gpu and price_min_bid); the rest sit under a closed "Advanced (n)"
  that this browser remembers per card. A setting with a problem opens its
  section. Every setting is still there and saved the same way.
- **Confirm flow**: a change is previewed, then applied with ONE primary
  button that names its target and has the focus, so Enter applies and Esc
  closes. The mode switch dialog's button reads "Apply to <machine>"; the
  settings diff's reads "Apply to config.json" ("Check only" in a dry run),
  and Enter in a settings field opens the diff (Review changes). Results
  come as toasts at the bottom right: a saved change goes by itself after
  8 s, a warning (dry run) or a failure stays until dismissed. The same
  `POST /api/mode` and `/api/config` as before.
- **Typed confirm for arming**: a settings save that turns `armed` on waits
  for "yes" typed in the diff dialog before its Apply button enables (Enter
  in the field applies once it reads yes). Disarming and every other change
  keep the one-button confirm; a dry run never asks.

Paralon API: as 0.8.0 (no new call; the page reads the same `/api/status`).

## 0.8.0

Public-readiness release.

- **`doctor`**: checks the install, one PASS / WARN / FAIL row each with a
  one-line fix: Python, `vastai` (found, version, logged in), the Paralon
  key and one `GET /nodes`, the config, every machine id and node id, Docker
  on each `paralon_agent`, a relist price per machine, the state file and
  its lock, and the systemd unit. Exit 1 on any FAIL. `run` makes the same
  checks at start-up and refuses to start (exit 2) on a FAIL in the first
  five groups; `run --skip-doctor` bypasses it. `init` prints the table at
  its end.
- **Armed switch** (`"armed"` in the config). Unarmed, `run` makes every
  decision and logs it as `NOT ARMED: would ...`, but makes none of the
  writes (Vast list/unlist, Paralon available/paused and reclaim, agent and
  idle-job start/stop, the Jupyter pin); `status` and the web UI say so (an
  amber banner). `init` writes `"armed": false`. Arm with `arm` or the
  Settings tab, both of which run `doctor`.
- **`notify_command`**: a shell command run for warnings and confirmed side
  changes, the message on stdin and `VPDUAL_MACHINE` / `VPDUAL_LEVEL` /
  `VPDUAL_EVENT` in its environment; rate-limited per machine and event.
  README examples: ntfy, Telegram, mail.
- **Packaging and CI**: `pyproject.toml` (no runtime dependencies,
  `requires-python >= 3.8`, console script `vast-paralon-dual`), so
  `pipx install git+https://github.com/matthew351-ctrl/vast-paralon-dual.git`
  works; `python -m vpdual`; `service` writes a unit for a pipx install too.
  GitHub Actions: pytest on Python 3.8, 3.10 and 3.12, `ruff check`
  (E, F, W; line length 100). The code is ruff-clean.
- **`status --json`**, the bug-report attachment: versions, the `doctor`
  summary, the last 10 decisions per machine; ssh targets and the key
  redacted. README: "Reporting a problem" (community-maintained, not
  supported by Paralon or Vast).
- **`agent_control`** per machine: `docker` (default, as before),
  `systemd` (`systemctl --user stop|start` of `paralon_agent_unit` over the
  same local / ssh path) or `none` (the agent is never touched). The engine
  reaches the agent through one AgentControl interface; the decisions are
  unchanged.
- README: a risk statement at the top, pipx install first, the staged quick start (install,
  key, init, doctor, run unarmed, check, arm), more known limits; the
  "What's new" sections moved here.

Paralon API: unchanged since 0.6.0 -- the `GET /nodes` shape in
`tests/fixture_paralon_nodes.json` (captured 2026-11-04); not re-checked
against the live API for this release.

**Migrating from 0.7.x:** nothing to do. A config without `"armed"` is
armed, so an existing install keeps acting exactly as before. Only a config
written by the new `init` starts unarmed. The service now runs `doctor` at
start: if it refuses to start, `journalctl -u vast-paralon-dual` shows the
FAIL rows and their fixes (or add `--skip-doctor` to the unit's `run`).

## 0.7.0

- **The page no longer reads both sides itself.** The `run` service writes
  a status snapshot after every pass (`status.json` beside the state file)
  and `ui` serves it: an open page costs no `vastai`, Paralon or SSH call.
  Only when the service has not written one lately does the page read live,
  and it says which ("from the service, N s ago" or "live read").
- **An optional login for the web UI.** Set `VPDUAL_UI_PASSWORD` and the
  page asks for it. `ui --host` on a non-loopback address now refuses to
  start without it, unless you pass `--no-login`.
- **Relist backoff.** A machine Vast will not relist (unverified, de-listed)
  is tried 5 times, then every 10 minutes, with one warning, instead of
  every pass forever.
- The web UI keeps its connection open between refreshes (HTTP/1.1).

Paralon API: as 0.6.0 (no new call).

## 0.6.1

- **`init` suggests the pairs.** Where a Paralon node's name matches a Vast
  machine's hostname (ignoring case, spaces and dashes; exact, then prefix,
  then a close match), that node is offered as the default: Enter takes it,
  `-` skips, a number picks another. Nothing is paired without your answer,
  and `--pair` works as before.
- **Add a machine from a list.** The Settings tab's "Add a machine" offers
  your Vast machines and Paralon nodes that the config does not have yet,
  from the read the page already makes (no extra calls), with the node
  pre-selected by the same name match. You still review the change and
  save it; "Type the ids instead" adds one by hand.

Paralon API: as 0.6.0.

## 0.6.0

- **A web page: `ui`.** `python3 vast_paralon_dual.py ui` serves a local
  page (standard library only, nothing loaded from the internet) with each
  machine's Vast and Paralon side, what the next pass would do and the last
  decisions, as a grid of cards or a table. It is the same data as `status`.
  See [Web UI](docs/REFERENCE.md#web-ui).
- **Machine names.** An optional `name` per machine in the config; without
  one, the hostname Vast reports for your machine is shown, else its id.
  `status` shows them too.
- **Mode switch from the page.** vast / paralon / dual per machine, after a
  confirm. It is saved to the state file only; the running service applies
  it on its next pass, so it stays the only process acting on Vast and
  Paralon.
- **Settings tab.** Edit the config from the page: every setting with its
  unit and default, and your machines. Changes are checked by the same
  validator the tool uses, shown as a diff before saving, backed up, and
  written atomically with mode 600. It refuses to remove a machine the tool
  still owes a relist. The API key is never shown.
- **Light and dark.** Follows your system, or an Auto / Light / Dark switch.
- **Help on every term.** An (i) beside each label explains it, on hover,
  keyboard focus or tap, and always opens fully on screen.
- **Safe by default.** It listens on 127.0.0.1 only; a LAN address prints a
  warning. Every change needs a per-run token from the page and is refused
  from other web sites and from unexpected host names.

**Set `paralon_agent` for every machine.** It is how the tool runs `docker`
on the machine (`local`, or `user@host` over ssh), and the protections need
it: seeing a renter from the machine's own containers, acting on
`docker events` within seconds, stopping Paralon's agent and its leftovers
during a Vast rental, stopping your idle job during a Paralon rental, and
waiting for the GPU to be free before handing it to the other side. Without
it the tool has only Vast's running count and Paralon's API, read on a 60 s
pass.

**While Vast rents a machine, its Paralon agent is switched off.** A paused
Paralon node's agent keeps starting inference workers, model downloads and
GPU benchmarks by itself. Beside a Vast renter they take the renter's GPU
memory, and when one is killed Paralon re-benchmarks the node, which can mark
it failed. With the agent stopped nothing can start them; when the Vast
renter leaves, the agent is started again.

**Paralon's Jupyter image is kept on the machine.** Paralon rents a node only
while `ghcr.io/paraloncloud/jupyter` is present ("not ready: no jupyter image
present" otherwise), and Vast's daemon deletes images that no container uses
within minutes once images pass 10% of the disk. Every pass, the tool keeps a
created-but-never-started container on that image, which makes the delete
refuse.

Earlier releases (0.1 to 0.5.x): see the git history.

Paralon API: `GET /nodes` as in `tests/fixture_paralon_nodes.json`,
as committed with this release (2026-11-04).

