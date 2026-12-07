# Architecture: the seam between NeMo Gym and Substrate

What the two sides must agree on, how one rollout flows through them, and what the
provider does when something fails. Gym's own servers and Substrate's own components are
described in their repositories; this document covers only the pieces in this one: the
provider (`gym_substrate/`), the in-actor agent (`cmd/sandbox-agent`) and the template
generator (`hack/gym-templates.sh`). Diagrams are Mermaid; GitHub renders them inline.

## The idea

A coding-agent rollout spends most of its wall-clock waiting for the policy model. A
plain container sandbox holds its CPU and memory the whole time. Substrate runs each
sandbox as an *actor* that can be checkpointed and restored, and multiplexes many actors
onto a smaller set of ready *workers* (pods running gVisor). The provider turns every Gym
sandbox into an actor, pauses it once it has been idle for a second after a command, and
lets Substrate's router resume it on the next command. An idle sandbox then holds no
worker, so a pool carries more sandboxes than it has slots.

## System context

```mermaid
flowchart LR
  agent[Gym agent server, one Ray task per rollout]
  sapi[Gym sandbox API + SubstrateProvider]
  policy[Policy model]
  subgraph sub [Substrate control plane]
    ateapi[ateapi: Control gRPC]
    router[atenet router: HTTP ingress]
  end
  subgraph data [Substrate data plane]
    workers[WorkerPool: gVisor workers, each hosting several actors]
    store[(Object store: golden and suspend snapshots)]
  end

  agent -->|chat completions| policy
  agent -->|create, exec, upload, download, close| sapi
  sapi -->|CreateActor, SuspendActor, GetActor, DeleteActor| ateapi
  sapi -->|/readyz, /exec, /upload, /download with ate-target-actor| router
  router -->|resume if parked, then forward| workers
  ateapi -->|schedule, checkpoint, restore| workers
  workers --> store
```

Two paths leave the provider. Control operations go to `ateapi` over gRPC with a
Kubernetes ServiceAccount token. Data operations (commands and files) go over HTTP to the
router, which reads the `ate-target-actor` header, resumes the actor if it is parked, and
forwards the request to the agent running inside the actor. The provider never calls
`ResumeActor` itself: the router does, and parks the request while no worker has room.

## The plugin seam

| Contract | Provider (`gym_substrate/provider.py`) | Cluster side |
|---|---|---|
| Template name | `template_name_for_image`: `swb-` + sha256(image without `docker://`, `oci://`, `docker.io/`)[:16]; pinned by a unit test for a SWE-bench image | `hack/gym-templates.sh` computes the same name with `shasum -a 256` and creates the `ActorTemplate` |
| Actor name | `gym-` + 12 hex of a UUID, one actor per Gym sandbox, in `connection.atespace` | any name is accepted |
| Routing | header `ate-target-actor: <atespace>/<actor>` on every request; the URL path selects the operation | the router reads the header; the agent serves on `PORT` 80 |
| Readiness | `GET /readyz` answers 200, `probe.stable_count` times in a row | `handleReadyz` answers as soon as the agent is up; the template's `wakeupProbe` uses the same path |
| Exec | `POST /exec` `{command, cwd, env, user, timeout_s}`; reply `{stdout, stderr, exit_code, error_type, evicting}`; exit code 125 with an `error_type` means the sandbox failed, not the command | `handleExec`: `bash -c` (else `sh`; `SANDBOX_SHELL` overrides), own process group killed whole on timeout, 8 MiB per stream, `user` must be `root`, `0` or unset (`docs/contract.md`) |
| Files | `POST /upload?path=` with the raw body; `GET /download?path=`; one whole file per request | `handleUpload`, `handleDownload` |
| Eviction | `evicting: true` on a reply marks the actor; the next idle park suspends to storage instead of pausing, then clears the mark | the agent records the worker's SIGTERM, keeps serving, reports it once |
| Status | `_STATUS_MAP` from `ActorState` to Gym's `SandboxStatus` (below) | the `ActorState` enum in `ateapi.proto` |
| Router 503 and 504 | `_classify_unavailable`: *capacity* (`no worker has room`, `router at capacity`, `is still resuming`, or a 504 with an empty body) retried every `capacity_retry_delay_s` until the request budget; *transient* (`got: ACTOR_STATE_SUSPENDING`, `RESUMING`, `REVERTING`, `please retry`, `another operation is in progress`, or a bare `actor <id> unavailable`) retried every second for at most 60 s; anything else fails the step | the router answers `actor <id> unavailable[: <reason>]` before forwarding, and `actor <id> is still resuming, retry` when it stops waiting for a resume |
| Control RPCs | `CreateActor`, `GetActor`, `SuspendActor` (asynchronous for a pause, synchronous for a suspend), `DeleteActor` (a delete that outruns its deadline is sent again, five times at most, and `delete_retries` counts the extra calls); `ABORTED`, `UNAVAILABLE` and `INTERNAL` get five attempts with exponential backoff and jitter | the `Control` service of `ateapi` |
| Stubs | `gym_substrate/_ateapi/`, generated by `scripts/generate_ateapi_stubs.sh`; `SUBSTRATE_COMMIT` records the proto's commit | `api/ateapi/v1/ateapi.proto` |

Declined rather than faked: `spec.resources` (actors are sized by the template),
`spec.ttl_s` (a paused actor costs almost nothing), `spec.entrypoint` (the container
command runs the agent), and any `user` other than `root`, `0` or unset.

### What the router does with a request

For every request the router parses `ate-target-actor` and calls `ResumeActor` through a
per-actor *flight* that concurrent requests for the same actor join; a `RUNNING` actor
costs one lease-less read. If no worker has room, the request is *parked*: the flight
retries `ResumeActor` with backoff for `--parked-request-budget`, then answers 503 `no
worker has room for the actor`. A request that arrives when `--parked-request-max` are
already parked gets 503 `router at capacity` at once. A request that waits the budget plus
4 s for a resume gets 503 `is still resuming, retry` while the flight goes on. Once the actor runs, Envoy forwards the request to the worker pod
over mTLS and the worker's ingress proxy hands it to the agent on the actor's address.
Details: Substrate's [docs/concepts/request-parking.md](https://github.com/agent-substrate/substrate/blob/main/docs/concepts/request-parking.md).

## Sequences

### Template and golden snapshot

`hack/gym-templates.sh` runs once per image before a run and returns as soon as the
template exists. The reconciler inside `ateapi` then builds the golden snapshot on its
own; `kubectl ate get actor-template -a nemo-gym` shows the golden tag when it is done.

```mermaid
sequenceDiagram
  autonumber
  participant Op as gym-templates.sh
  participant Reg as Registry
  participant A as ateapi
  participant TR as Template reconciler (in ateapi)
  participant W as atelet + worker
  participant O as Object store

  Op->>Reg: ko build cmd/sandbox-agent, digest-pinned
  Op->>Reg: crane digest of the workload image
  Op->>A: CreateActorTemplate swb-<hash>: image, agent volume, command, wakeup probe, limits
  TR->>A: CreateActor ate-golden/<templateUID>
  TR->>A: ResumeActor, a cold boot
  A->>W: pull both images, build the bundle, runsc create and start
  W->>W: wakeup probe GET /readyz until 200
  TR->>A: SuspendActor with MEMORY fidelity
  A->>W: checkpoint
  W->>O: upload the snapshot
  TR->>A: CreateTag ate-golden/<templateUID>, delete the golden actor
  Note over A,O: a Gym sandbox's CreateActor borrows this snapshot, so its first resume is a restore
```

### One rollout, end to end

Within a policy turn the one to four commands arrive back to back, so the idle delay
keeps the actor warm between them and the pause lands once per turn.

```mermaid
sequenceDiagram
  autonumber
  participant G as Gym agent
  participant M as Policy model
  participant P as SubstrateProvider
  participant A as ateapi
  participant R as atenet router
  participant S as sandbox-agent (in the actor)

  G->>P: create(spec.image)
  P->>P: template = swb-sha256(image)[:16], actor = gym-<12 hex>
  P->>A: CreateActor(actor, template)
  A-->>P: OK, actor SUSPENDED on the golden snapshot
  loop readiness probe, until ready_timeout_s (time queued for a slot counts against ready_queue_timeout_s)
    P->>R: GET /readyz with ate-target-actor
    R->>A: resume the actor, parked while no worker has room
    A->>S: restore the golden snapshot on a worker
    S-->>P: 200 through the router
  end
  P->>S: POST /upload per spec.files entry
  P-->>G: SandboxHandle
  P->>A: SuspendActor (async) once idle for idle_before_suspend_s (no slot held during the first think time)

  loop one turn: one policy call, then 1 to 4 commands
    G->>M: chat completion
    M-->>G: assistant message with bash tool calls
    G->>P: exec(command, cwd, timeout_s)
    P->>R: POST /exec with ate-target-actor
    R->>A: resume the locally paused actor
    A->>S: restore the node-local snapshot
    R->>S: POST /exec
    S-->>P: {stdout, stderr, exit_code}
    P-->>G: SandboxExecResult
    P->>A: SuspendActor (async) once idle
  end

  G->>P: exec(eval script)
  P-->>G: test output
  G->>P: close(), then aclose()
  P->>A: DeleteActor
```

The pause after a step is a background task: the exec reply reaches the agent first, and
the checkpoint happens while the policy model is thinking. `create()` ends with the same
park, so a new sandbox holds no worker through the policy's first think time and its
first command is a resume like any later one.

### One command against a paused actor

```mermaid
sequenceDiagram
  participant P as SubstrateProvider
  participant R as atenet router
  participant A as ateapi
  participant S as sandbox-agent

  P->>R: POST /exec, header ate-target-actor
  R->>A: ResumeActor, one flight per actor
  alt actor locally paused and a worker has room
    A-->>R: RUNNING after the restore
    R->>S: forward
    S-->>P: 200 JSON
  else no worker has room
    R->>R: park the request, up to --parked-request-budget
    alt a slot frees in time
      R->>S: forward
      S-->>P: 200 JSON
    else budget spent, or the router stopped waiting for the resume
      R-->>P: 503 no worker has room for the actor, or 503 is still resuming
      P->>P: capacity: wait capacity_retry_delay_s, send again until the request budget
    end
  else parking lot full
    R-->>P: 503 router at capacity, at once
    P->>P: capacity: same retry
  else actor mid-transition or lease held
    R-->>P: 503 got: ACTOR_STATE_SUSPENDING, or another operation is in progress
    P->>P: transient: retry every second, give up after 60 s
  else actor CRASHED, deleted, or an unknown reason
    R-->>P: 503 with another reason
    P-->>P: fail the step: return code 125, error_type sandbox
  end
```

A 503 or 504 the router produced never reached the actor, so sending the request again is
safe. The exception is a reason that names a terminal state: nothing will make that actor
routable again, so the step fails at once. The request budget is the command timeout plus
30 s, so a command that times out inside the sandbox reports its own partial output
instead of the client giving up first.

### Pause after a step

```mermaid
sequenceDiagram
  participant G as Gym agent
  participant P as SubstrateProvider
  participant T as Idle task (asyncio)
  participant A as ateapi

  G->>P: exec 1
  P->>P: cancel a pending idle task, inflight = 1, parked = false
  P-->>G: result 1
  P->>T: create _suspend_after(pause, idle_before_suspend_s) as a separate task
  alt exec 2 arrives within the delay
    G->>P: exec 2
    P->>T: cancel (no RPC sent yet)
    Note over P: back-to-back steps pay no checkpoint and no restore
  else the actor stays idle
    T->>T: acquire actor.lock
    T->>A: SuspendActor (async)
    A-->>T: OK (or DEADLINE_EXCEEDED: ateapi keeps working, wait up to grpc_timeout_s)
    loop GetActor every 0.25 s, at most 30 s (grpc_timeout_s after a deadline overrun)
      A-->>T: SUSPENDING, then SUSPENDED
    end
    T->>T: parked = true, release actor.lock
    G->>P: exec 2 arrives while the pause is under way
    P->>P: wait on actor.lock until the pause settles
    P->>A: the router then resumes the actor and forwards exec 2
  end
```

Rules the code enforces:

- An actor is never paused while a request to it is in flight.
- A pause that has not reached the control plane is cancelled by a new request; one that
  has is left to finish, and the new request waits for it, because the router cannot
  resume an actor that is still `SUSPENDING`.
- The pause runs in its own task and a cancelled caller cannot cancel the RPC. A
  park RPC cancelled client-side leaves the actor stranded `SUSPENDING` on a Substrate
  without [#2558](https://github.com/agent-substrate/substrate/pull/2558). A `SuspendActor`
  that outruns the client deadline is waited out through `GetActor` instead of being
  failed or re-sent.
- A failed pause costs density, not correctness: the actor stays running and the next
  command still works. A park still mid-transition after 30 s is left to the control
  plane with a warning, and the next park retries.
- `aclose()` waits for every idle task and every background cleanup before closing the
  gRPC channel.

### Eviction of a worker

```mermaid
sequenceDiagram
  participant K as Kubernetes (pool rollout or drain)
  participant W as Worker pod
  participant S as sandbox-agent
  participant P as SubstrateProvider
  participant A as ateapi

  K->>W: pod terminating
  W->>S: SIGTERM to the actor's main process, then a grace period
  S->>S: evicting = true, keep serving
  P->>S: POST /exec (the next step)
  S-->>P: reply carries evicting: true, reported once
  P->>A: SuspendActor (sync) once idle, instead of async
  A-->>P: SUSPENDED, the snapshot is in object storage
  Note over S,A: a locally paused actor has no process to signal and its snapshot lives on the node
```

The agent keeps serving after SIGTERM because a process that exits cannot be suspended,
and only the client can ask for the suspend. The gap is the actor that is already paused
when the node goes: Substrate does not move it, so suspend every actor (`kubectl ate
suspend`) before a pool rollout or a node drain.

### pause() and resume() from Gym core

The provider implements `SupportsSandboxPauseResume`, so a training loop can park a
sandbox between turns without waiting for the idle timer.

```mermaid
sequenceDiagram
  participant C as Gym core
  participant P as SubstrateProvider
  participant A as ateapi
  participant R as atenet router

  C->>P: pause(handle)
  P->>P: cancel a pending idle task, wait until no request is in flight (at most grpc_timeout_s)
  P->>A: SuspendActor async, or sync if the worker is being evicted
  loop GetActor every 0.25 s, at most 30 s
    A-->>P: SUSPENDING, then SUSPENDED
  end
  P-->>C: returns once parked, raises if the actor is not parked
  C->>P: resume(handle)
  P->>R: GET /readyz with ate-target-actor, retried until ready_timeout_s
  R->>A: resume the actor, park the probe while no worker has room
  R-->>P: 200
  P-->>C: returns
  C->>P: status(handle)
  P->>A: GetActor
  P-->>C: SandboxStatus
```

## Actor states as the provider sees them

Every transition is a workflow in `ateapi` that holds the actor's lease; the provider
drives pause, suspend and delete, the router drives resume.

Both pause and suspend leave the actor `SUSPENDED`. A pause has a latest snapshot
with `locality` and no `durable_snapshot`; a suspend has a durable snapshot. Both
operations use `SUSPENDING` while in progress. Gym reports either as `SandboxStatus.PAUSED`.

```mermaid
stateDiagram-v2
  [*] --> SUSPENDED: CreateActor, borrowing the golden snapshot
  SUSPENDED --> RESUMING: router ResumeActor, node-pinned for local snapshots
  RESUMING --> RUNNING: restore done, wakeup probe passed
  RESUMING --> CRASHED: probe timeout, atelet error
  RUNNING --> SUSPENDING: SuspendActor (async) from the provider once idle
  RUNNING --> SUSPENDING: SuspendActor on eviction, after_exec policy, or close with delete_on_close false
  SUSPENDED --> SUSPENDING: SuspendActor uploads a local-only checkpoint
  SUSPENDING --> SUSPENDED: checkpoint local for pause, uploaded for suspend
  RUNNING --> CRASHED: worker pod gone, ateworker restarted
  RUNNING --> DELETING: DeleteActor
  SUSPENDED --> DELETING: DeleteActor
  CRASHED --> DELETING: DeleteActor
  DELETING --> [*]
```

| ActorState | SandboxStatus | Why |
|---|---|---|
| RUNNING | RUNNING | |
| RESUMING, REVERTING | STARTING | a restore is under way |
| SUSPENDED, SUSPENDING | PAUSED | alive and one request away; the router resumes it |
| CRASHED | ERROR | |
| DELETING, or `GetActor` NOT_FOUND | STOPPED | |
| anything else, or `GetActor` failed | UNKNOWN | |

## Failure handling

| Failure | Where it shows | What happens |
|---|---|---|
| No template for the image | `CreateActor` NOT_FOUND | `SubstrateCreateError` naming the template and image |
| Pool full at create | probe parked, then 503 capacity or `is still resuming` | the probe loop goes on; time queued counts against `ready_queue_timeout_s`, time probing against `ready_timeout_s`; then `SubstrateCreateVerificationError` and the actor is deleted |
| Delete after a failed create refused | `DeleteActor` ABORTED while the parked probe's resume flight holds the lease | retried in the background every 15 s for up to 15 min; `aclose()` waits for it |
| Pool full at a step | 503 `no worker has room` after the park, `router at capacity` at once, or `is still resuming` after the router's wait | retried every `capacity_retry_delay_s` until the request budget (command timeout plus 30 s), then return code 125; a WARNING once one request has been retried `exec.capacity_warn_after_retries` times, at each doubling, and when it gives up |
| Actor mid-transition or lease held | 503 `got: ACTOR_STATE_SUSPENDING`, `another operation is in progress`, `please retry` | retried every second for 60 s, then return code 125 |
| Actor crashed or deleted | 503 with a terminal reason | the step fails at once: return code 125, `error_type` `sandbox` |
| Envoy breaker | 503 `overflow`, no actor reason | the step fails at once; raise `--extproc-max-requests` or desynchronize steps |
| Command timeout | the agent kills the process group | exit code 125, `error_type` `timeout`, partial output kept |
| Client-side HTTP timeout | httpx exception | return code 125, `error_type` `timeout` |
| `ateapi` restart, lease conflict, PostgreSQL out of connections | gRPC UNAVAILABLE, ABORTED, INTERNAL | five attempts with exponential backoff and jitter |
| Pause fails | `SuspendActor` error | warning; the actor stays running; the next step works |
| Pause outruns the client deadline | `SuspendActor` DEADLINE_EXCEEDED | the state is polled for up to `grpc_timeout_s`; the pause is not re-sent |
| Delete outruns the client deadline | `DeleteActor` DEADLINE_EXCEEDED, or CANCELLED when `ateapi` reaches the deadline first and resets the stream | `ateapi` ends the delete with its caller and the actor stays `DELETING` on its worker, so `close()` sends the delete again, five times at most; each extra call logs a warning and counts in `delete_retries`, which the burn driver prints and the ladder summary sums |
| Worker evicted while running | `evicting: true` on a reply | suspend to storage when idle, or in `pause()` |
| Worker evicted while paused | nothing: no process to signal | the snapshot goes with the node; suspend before rollouts |
| Agent process dies mid-rollout | nothing: Substrate has no TTL | the actors stay parked until deleted (`scripts/delete_actors.py`) |
| Command longer than the router's route timeout | 504 from Envoy with the command still running | set `--route-timeout` above the longest exec |

## Trust

`ateapi` rejects unauthenticated calls; the provider mints a ServiceAccount token and
reads the serving CA from the cluster (`docs/provider.md`, Authentication and trust). The
router's ingress takes mTLS and lets in the SPIFFE IDs on its allow-list, and the agent
runs whatever it is sent, as root: a client with a listed identity that knows
`<atespace>/<actor>` can run commands in that sandbox. Keep the router unexposed.

## Glossary

| Term | Meaning |
|---|---|
| Actor | One Substrate-managed application instance, here one Gym sandbox |
| Worker | A pod from a WorkerPool that hosts actors inside gVisor; capacity is the sum of its actors' template limits |
| Slot | Room on a worker for one actor of a given template size |
| Atespace | Substrate's namespace for actors and templates |
| ActorTemplate | Immutable spec an actor is created from: image, command, volumes, probe, limits, snapshot location |
| Golden snapshot | A snapshot of a template booted once and probed ready; a new actor starts from it, so its first start is a restore |
| Pause | Node-local checkpoint; frees the slot; the actor must resume on the same node |
| Suspend | Checkpoint uploaded to object storage; any node can resume it |
| Park | The router holding a request while no worker has room, up to `--parked-request-budget` |
| Flight | The router's one in-progress `ResumeActor` per actor that concurrent requests join |
| Lease | The row that serializes workflows on one actor; a second caller gets ABORTED |
| Step | One Gym `exec`; a policy turn produces one to four of them |
