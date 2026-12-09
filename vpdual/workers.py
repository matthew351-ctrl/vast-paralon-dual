"""Paralon's own containers in dual mode, judged one by one (v0.11.0).

Until 0.10.0 every Paralon container other than the agent and a rental was a
TENANT: it unlisted Vast, stopped the host's idle job and held the relist for
a 5-minute settle after it left. Paralon's agent keeps an INFERENCE worker
(`paralon-inference-*`) up for hours on a node waiting for requests, so a
dual machine spent most of its day off Vast for a worker doing nothing.

Each running Paralon container is now one of:

  relaxed  an inference worker that is IDLE (its own GPU use under
           `worker_busy_pct`, past its `worker_warm_s` warm-up) while the
           card keeps `worker_free_vram_mib` free -- less
           `idle_job_reserve_mib` when the host's idle job is not running and
           would take that much on its start. It is no tenant: Vast stays
           listed, the idle job may run beside it, no settle follows. Why the
           margin: Vast's own bandwidth test (run on a listed machine every
           few minutes) fails with cudaMalloc on a nearly full card, and the
           machine is then delisted. A model download / network sidecar
           beside a relaxed worker is relaxed too.
  loading  a worker younger than `worker_warm_s` that does not serve, or a
           pre-worker sidecar (`paralon-hf-download-*`, `paralon-netprobe-*`,
           `paralon-netguard-*`) younger than that: the idle job is held,
           Vast is NOT unlisted, and a hold that was only a warm-up leaves no
           settle behind it.
  serving  a worker whose own GPU use reached `worker_busy_pct`, until it has
           been under it for `worker_release_s`: Paralon's renter is using
           the card -- Vast is unlisted (the owner's ruling: protect
           Paralon's requests) and the idle job is held.
  render   a Paralon render (`blender-render`): the idle job is held; Vast
           is not unlisted (`render_unlists_vast` false), and a Vast renter
           arriving still wins the card (rule 1 kills it).
  tenant   anything else, and any of the above whose reading is missing (an
           unread GPU, a card with more than one GPU, an unread start time):
           0.10.0's tenant rule, unchanged.

A worker's own GPU use is read per process: `nvidia-smi pmon -c 1 -s u`,
its process ids matched to the worker container's (`docker top`) -- the
card's total use is the idle job's 100 % and says nothing about the worker.

Everything here is pure: the machine read brings the readings (agent.py),
the engine applies the verdicts.
"""

from dataclasses import dataclass, field

WORKER_PREFIX = "paralon-inference-"
SIDECAR_PREFIXES = ("paralon-hf-download-", "paralon-netprobe-", "paralon-netguard-")
RENDER_MARK = "blender-render"

RELAXED, LOADING, SERVING, RENDER, TENANT = "relaxed", "loading", "serving", "render", "tenant"


def is_worker(c):
    return c.name.lower().startswith(WORKER_PREFIX)


def is_sidecar(c):
    return c.name.lower().startswith(SIDECAR_PREFIXES)


def is_render(c):
    return RENDER_MARK in c.image_ref or RENDER_MARK in c.name.lower()


@dataclass
class WorkerRead:
    """The machine read's worker section. `now`: the machine's own clock
    (epoch s), so ages never depend on this host's clock. `started`: {full
    container id: epoch s it started}. `pids`: {container id: [host pid]}
    for each inference worker. `pmon`: {pid: SM %} or None (not read, or
    unreadable). `free_mib`: free memory per GPU, [] when unread."""
    now: object = None
    started: dict = field(default_factory=dict)
    pids: dict = field(default_factory=dict)
    pmon: object = None
    free_mib: list = field(default_factory=list)

    def age(self, cid):
        t = self.started.get(cid)
        if t is None or self.now is None:
            return None
        return max(0.0, self.now - t)

    @property
    def free_one_gpu(self):
        """Free MiB when the machine has exactly ONE GPU, else None: the
        margin is a per-card rule and a worker's card is not known."""
        return self.free_mib[0] if len(self.free_mib) == 1 else None


def parse_pmon(text):
    """`nvidia-smi pmon -s u` -> {pid: SM %} ('-' reads 0). None when there is
    no header (unread). Columns are found by the header's names: drivers add
    columns (jpg, ofa) over time."""
    cols = None
    out = {}
    for line in (text or "").splitlines():
        t = line.strip()
        if t.startswith("#"):
            names = t.lstrip("#").split()
            if cols is None and "pid" in names and "sm" in names:
                cols = names
            continue
        if cols is None or not t:
            continue
        f = t.split()
        try:
            pid = int(f[cols.index("pid")])
        except (ValueError, IndexError):
            continue
        i = cols.index("sm")
        try:
            sm = float(f[i]) if i < len(f) else 0.0
        except ValueError:
            sm = 0.0
        out[pid] = max(out.get(pid, 0.0), sm)
    return out if cols is not None else None


def worker_utils(read, workers):
    """{worker name: its own processes' highest SM % (0.0 with none on the
    GPU)}; None for a worker when pmon was not read, or its processes were
    not."""
    out = {}
    for c in workers:
        pids = read.pids.get(c.id) if read is not None else None
        if read is None or read.pmon is None or pids is None:
            out[c.name] = None
            continue
        out[c.name] = max([read.pmon[p] for p in pids if p in read.pmon] or [0.0])
    return out


@dataclass
class Judgement:
    """One machine's Paralon containers, by verdict (names). `states`: per
    container {"state", "util", "age_s", "why"} for the status page; `vram`:
    {"free_mib", "need_mib", "ok"} or None when not judged."""
    relaxed: list = field(default_factory=list)
    loading: list = field(default_factory=list)
    serving: list = field(default_factory=list)
    renders: list = field(default_factory=list)
    tenants: list = field(default_factory=list)
    states: dict = field(default_factory=dict)
    vram: object = None

    @property
    def unlists(self):
        """Take Vast off for these (0.10.0's tenant rule, and serving)."""
        return self.tenants + self.serving

    @property
    def holds_idle_job(self):
        """The host's idle job may not run beside these."""
        return self.tenants + self.serving + self.loading + self.renders


def judge(containers, read, settings, *, now, last_busy, idle_running, unread_ok=False):
    """Judge the running Paralon containers `containers` (the agent's
    leftovers: never the agent, a rental or a Vast container).

    `settings`: the Config (worker_relax, worker_free_vram_mib,
    idle_job_reserve_mib, worker_warm_s, worker_busy_pct, worker_release_s,
    render_unlists_vast). `read`: the machine's WorkerRead, or None. `now`:
    this host's clock, for `last_busy` ({worker name: when its own use was
    last at or over worker_busy_pct}, this host's clock; the caller keeps it
    up to date with worker_utils). `idle_running`: the host's idle job runs
    now (its memory is already counted in the free reading).
    `unread_ok`: an unread GPU reading on a worker judged relaxed last pass
    keeps it so (the caller limits how many passes in a row)."""
    j = Judgement()
    relax = bool(getattr(settings, "worker_relax", False))
    warm = settings.worker_warm_s if relax else 0
    workers = [c for c in containers if is_worker(c)]
    utils = worker_utils(read, workers) if relax else {}
    free = read.free_one_gpu if read is not None else None
    reserve = 0 if idle_running else settings.idle_job_reserve_mib
    need = settings.worker_free_vram_mib + reserve
    if relax and workers:
        j.vram = {"free_mib": free, "need_mib": need,
                  "ok": None if free is None else free >= need}

    def put(c, state, why="", util=None, age=None):
        getattr(j, {RELAXED: "relaxed", LOADING: "loading", SERVING: "serving",
                    RENDER: "renders", TENANT: "tenants"}[state]).append(c.name)
        j.states[c.name] = {"state": state, "util": util,
                            "age_s": None if age is None else int(age), "why": why}

    later = []
    for c in containers:
        age = read.age(c.id) if read is not None else None
        if is_render(c):
            if getattr(settings, "render_unlists_vast", False):
                put(c, TENANT, "a render (render_unlists_vast)", age=age)
            else:
                put(c, RENDER, "a render: the idle job is held, Vast stays listed",
                    age=age)
            continue
        if not relax or not (is_worker(c) or is_sidecar(c)):
            put(c, TENANT, "a Paralon container (the tenant rule)", age=age)
            continue
        if is_sidecar(c):
            later.append((c, age))
            continue
        u = utils.get(c.name)
        lb = last_busy.get(c.name)
        if u is not None and u >= settings.worker_busy_pct:
            put(c, SERVING, f"its own GPU use {u:g}% >= {settings.worker_busy_pct}%", u, age)
        elif lb is not None and 0 <= now - lb < settings.worker_release_s:
            put(c, SERVING, f"served {int(now - lb)} s ago (released after "
                f"{settings.worker_release_s} s under {settings.worker_busy_pct}%)", u, age)
        elif age is None:
            put(c, TENANT, "its start time is unread", u, age)
        elif age < warm:
            put(c, LOADING, f"loading ({int(age)} s old, warm at {warm} s)", u, age)
        elif u is None:
            if unread_ok:
                put(c, RELAXED, "its GPU use is unread this pass (relaxed last pass)",
                    u, age)
            else:
                put(c, TENANT, "its own GPU use is unread", u, age)
        elif free is None:
            put(c, TENANT, "free GPU memory is unread (or more than one GPU)", u, age)
        elif free < need:
            put(c, TENANT, f"free GPU memory {free} MiB < {need} MiB"
                + ("" if idle_running else f" ({reserve} MiB kept for the idle job)"),
                u, age)
        else:
            put(c, RELAXED, f"idle ({u:g}%), {free} MiB free", u, age)
    for c, age in later:
        if age is not None and age < warm:
            put(c, LOADING, f"a sidecar before a worker ({int(age)} s old)", age=age)
        elif j.relaxed:
            put(c, RELAXED, "a sidecar beside a relaxed worker", age=age)
        elif j.loading:
            put(c, LOADING, "a sidecar beside a loading worker", age=age)
        else:
            put(c, TENANT, "a sidecar with no worker, or past its "
                f"{warm} s" if age is not None else "a sidecar, start time unread",
                age=age)
    return j
