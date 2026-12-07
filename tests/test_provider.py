# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import logging
import re
from typing import Any

import grpc
import httpx
import pytest
from nemo_gym.sandbox.providers.base import SandboxSpec, SandboxStatus
from nemo_gym.sandbox.providers.registry import get_provider_class

from gym_substrate import SubstrateProvider
from gym_substrate import provider as substrate_provider
from gym_substrate._ateapi import ateapi_pb2


IMAGE = "docker://registry.example/swebench:latest"
TEMPLATE_NAMESPACE = "ate-swebench"


def _park_label(rpc: str, request: Any) -> str:
    """SuspendActor as "pause" (asynchronous) or "suspend" (synchronous); any other RPC by name."""
    if rpc != "SuspendActor":
        return rpc
    if request.options.mode == ateapi_pb2.DurabilityMode.DURABILITY_MODE_ASYNCHRONOUS:
        return "pause"
    return "suspend"


class _Recorder:
    """Stand-in for the ateapi control plane and the atenet router.

    Replacing ``_control`` and ``_http`` on the instance keeps the test off the
    network: neither a gRPC channel nor the kubeconfig/token path is exercised.
    """

    def __init__(
        self,
        *,
        get_actor_state: int | None = None,
        exec_body: dict[str, Any] | None = None,
        exec_status: int = 200,
        probe_status: int = 200,
        probe_body: str = "",
        create_error: Exception | None = None,
        exec_delay_s: float = 0.0,
        pause_delay_s: float = 0.0,
    ) -> None:
        self.control_calls: list[tuple[str, Any]] = []
        self.http_paths: list[str] = []
        self._get_actor_state = get_actor_state
        self._exec_body = exec_body if exec_body is not None else {"stdout": "ok", "stderr": "", "exit_code": 0}
        self._exec_status = exec_status
        self._probe_status = probe_status
        self._probe_body = probe_body
        self._create_error = create_error
        self._exec_delay_s = exec_delay_s
        self._pause_delay_s = pause_delay_s
        # Interleaved control and HTTP activity, in completion order.
        self.events: list[tuple[str, str]] = []
        # The fake control plane parks on SuspendActor (either mode) and the
        # fake router resumes on the next request, like the real ones.
        self._parked = False

    async def control(self, rpc: str, request: Any) -> Any:
        self.control_calls.append((rpc, request))
        if _park_label(rpc, request) == "pause" and self._pause_delay_s:
            await asyncio.sleep(self._pause_delay_s)
        self.events.append(("control", _park_label(rpc, request)))
        if rpc == "CreateActor" and self._create_error is not None:
            raise self._create_error
        if rpc == "SuspendActor":
            self._parked = True
        if rpc == "GetActor":
            state = self._get_actor_state
            if state is None:
                state = (
                    ateapi_pb2.ActorState.ACTOR_STATE_SUSPENDED
                    if self._parked
                    else ateapi_pb2.ActorState.ACTOR_STATE_RUNNING
                )
            return ateapi_pb2.Actor(status=ateapi_pb2.ActorStatus(state=state))
        return None

    async def http(
        self,
        method: str,
        actor: Any,
        path: str,
        *,
        timeout_s: Any = None,
        json: Any = None,
        content: Any = None,
        params: Any = None,
        limited: bool = True,
        retry: bool = True,
    ) -> httpx.Response:
        self.http_paths.append(path)
        self.events.append(("http", path))
        self._parked = False
        if path == "/exec":
            if self._exec_delay_s:
                await asyncio.sleep(self._exec_delay_s)
            return httpx.Response(self._exec_status, json=self._exec_body)
        if path == "/upload":
            return httpx.Response(204)
        if path == "/download":
            return httpx.Response(200, content=b"payload")
        # readiness probe and everything else
        return httpx.Response(self._probe_status, text=self._probe_body)

    def rpcs(self) -> list[str]:
        """The control calls in order; a SuspendActor is "pause" or "suspend" by its mode."""
        return [_park_label(rpc, request) for rpc, request in self.control_calls]


def _make_provider(
    recorder: _Recorder,
    *,
    suspend_policy: str = "never",
    idle_before_suspend_s: float = 0.0,
    exec_config: dict[str, Any] | None = None,
    create_config: dict[str, Any] | None = None,
) -> Any:
    provider = substrate_provider.SubstrateProvider(
        connection={"atespace": "swebench", "template_namespace": TEMPLATE_NAMESPACE},
        create={
            "suspend_policy": suspend_policy,
            "idle_before_suspend_s": idle_before_suspend_s,
            # A short, delay-free probe keeps the test fast.
            "ready_timeout_s": 5.0,
            **(create_config or {}),
        },
        exec={"capacity_retry_delay_s": 0.0, **(exec_config or {})},
        probe={"stable_delay_s": 0.0},
    )
    provider._control = recorder.control  # type: ignore[method-assign]
    provider._http = recorder.http  # type: ignore[method-assign]
    return provider


def _grpc_error(code: grpc.StatusCode, details: str) -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), details=details)


def _provider_log(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == substrate_provider.LOGGER.name and r.levelno == level]


def _capacity_retries(message: str) -> int:
    """The retry count a capacity WARNING reports."""
    match = re.search(r"after (\d+) capacity retries", message)
    assert match is not None, message
    return int(match.group(1))


def test_template_name_is_deterministic_and_scheme_stripped() -> None:
    name = substrate_provider.template_name_for_image("registry.example/swebench:latest")
    assert name.startswith(substrate_provider.TEMPLATE_NAME_PREFIX)
    assert name == substrate_provider.template_name_for_image(substrate_provider.normalize_image(IMAGE))
    assert substrate_provider.normalize_image(IMAGE) == "registry.example/swebench:latest"
    assert (
        substrate_provider.normalize_image("docker://docker.io/library/python:3.12-slim") == "library/python:3.12-slim"
    )


def test_template_name_pins_the_swebench_derivation() -> None:
    # The string mini_swe_agent_2 asks for (docker.io/, lowercased) and the one
    # an operator passes to Substrate's demos/sandbox/gym-templates.sh must map
    # to the same template. The generator strips docker.io/ the same way; if
    # either derivation changes, this constant changes with it.
    gym_image = "docker.io/swebench/sweb.eval.x86_64.scikit-learn_1776_scikit-learn-14141:latest"
    operator_image = "swebench/sweb.eval.x86_64.scikit-learn_1776_scikit-learn-14141:latest"
    expected = "swb-2616df737f5e10cb"
    assert substrate_provider.template_name_for_image(substrate_provider.normalize_image(gym_image)) == expected
    assert substrate_provider.template_name_for_image(substrate_provider.normalize_image(operator_image)) == expected


def test_registry_resolves_substrate() -> None:
    assert get_provider_class("substrate") is SubstrateProvider


async def test_create_references_template_by_objectref_then_probes_and_uploads() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)

    handle = await provider.create(SandboxSpec(image=IMAGE, files={"/work/seed.txt": "hi"}))

    assert handle.provider_name == "substrate"
    assert handle.sandbox_id.startswith("gym-")

    (rpc, request) = recorder.control_calls[0]
    assert rpc == "CreateActor"
    template = substrate_provider.template_name_for_image(substrate_provider.normalize_image(IMAGE))
    assert request.actor.actor_template.atespace == TEMPLATE_NAMESPACE
    assert request.actor.actor_template.name == template
    assert request.actor.metadata.atespace == "swebench"

    # Readiness is verified before any file lands, and the seed file is uploaded.
    assert recorder.http_paths[0] == "/readyz"
    assert "/upload" in recorder.http_paths
    assert "pause" not in recorder.rpcs()


async def test_create_parks_the_actor_until_its_first_command() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, suspend_policy="pause_after_exec")

    handle = await provider.create(SandboxSpec(image=IMAGE, files={"/work/seed.txt": "hi"}))

    # Ready and seeded first, then parked: the worker is free during the first think time.
    assert recorder.rpcs().count("pause") == 1
    assert recorder.events.index(("http", "/upload")) < recorder.events.index(("control", "pause"))

    await provider.exec(handle, "echo hi")
    # The router resumes the actor for the first exec; the exec parks it again.
    assert recorder.rpcs().count("pause") == 2


async def test_create_raises_when_template_missing() -> None:
    recorder = _Recorder(create_error=_grpc_error(grpc.StatusCode.NOT_FOUND, "no template"))
    provider = _make_provider(recorder)

    with pytest.raises(substrate_provider.SubstrateCreateError):
        await provider.create(SandboxSpec(image=IMAGE))


async def test_exec_parses_result_and_suspends_after_exec() -> None:
    recorder = _Recorder(exec_body={"stdout": "done", "stderr": "e", "exit_code": 3})
    provider = _make_provider(recorder, suspend_policy="after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "echo done")

    assert (result.stdout, result.stderr, result.return_code) == ("done", "e", 3)
    # The defining behavior: the actor is suspended once the exec returns (and once after create).
    assert recorder.rpcs().count("suspend") == 2


async def test_exec_never_policy_leaves_actor_running() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, suspend_policy="never")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "echo hi")

    assert "suspend" not in recorder.rpcs()


async def test_exec_router_5xx_is_reported_as_sandbox_failure() -> None:
    recorder = _Recorder(exec_status=503, exec_body={})
    provider = _make_provider(recorder, suspend_policy="after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))
    suspends_after_create = recorder.rpcs().count("suspend")

    result = await provider.exec(handle, "true")

    assert result.error_type == "sandbox"
    assert result.return_code == substrate_provider.SANDBOX_RUNTIME_RETURN_CODE
    # A sandbox failure is not a suspend point; the actor is left as-is.
    assert recorder.rpcs().count("suspend") == suspends_after_create


async def test_exec_pause_policy_pauses_after_exec() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, suspend_policy="pause_after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "echo hi")

    assert recorder.rpcs().count("pause") == 2  # after create, after the exec
    assert "suspend" not in recorder.rpcs()


async def test_exec_never_pauses_while_another_exec_is_in_flight() -> None:
    recorder = _Recorder(exec_delay_s=0.01)
    provider = _make_provider(recorder, suspend_policy="pause_after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    pauses_after_create = recorder.rpcs().count("pause")

    await asyncio.gather(provider.exec(handle, "sleep 1"), provider.exec(handle, "sleep 1"))

    # Only the exec that found the actor idle pauses it.
    assert recorder.rpcs().count("pause") == pauses_after_create + 1


async def test_idle_delay_defers_the_pause_and_a_new_exec_cancels_it() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, suspend_policy="pause_after_exec", idle_before_suspend_s=0.05)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "step 1")
    assert "pause" not in recorder.rpcs()
    await provider.exec(handle, "step 2")
    await asyncio.sleep(0.1)

    # Two back-to-back steps, one pause, after the idle delay.
    assert recorder.rpcs().count("pause") == 1


async def test_exec_waits_for_a_pause_already_in_flight() -> None:
    recorder = _Recorder(pause_delay_s=0.05)
    provider = _make_provider(recorder, suspend_policy="pause_after_exec", idle_before_suspend_s=0.01)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "step 1")
    await asyncio.sleep(0.02)  # the idle delay has elapsed; the pause is now in flight
    await provider.exec(handle, "step 2")

    # The second exec went out only after the pause completed, so the router
    # saw a SUSPENDED actor to resume, never a SUSPENDING one.
    execs = [i for i, event in enumerate(recorder.events) if event == ("http", "/exec")]
    pause = recorder.events.index(("control", "pause"))
    assert execs[0] < pause < execs[1]


async def test_exec_retries_while_the_actor_is_mid_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_TRANSITION_RETRY_DELAY_S", 0.0)
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        if execs == 1:
            return httpx.Response(
                503,
                text="actor nemo-gym/gym-x unavailable: AssignWorker prerequisite not met for Actor: "
                "nemo-gym/gym-x (got: ACTOR_STATE_SUSPENDING, want ACTOR_STATE_SUSPENDED)",
            )
        return httpx.Response(200, json={"stdout": "ok", "stderr": "", "exit_code": 0})

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=5)

    assert (result.return_code, result.error_type, execs) == (0, None, 2)


@pytest.mark.parametrize(
    "body",
    [
        "actor nemo-gym/gym-x unavailable: AssignWorker prerequisite not met for Actor: nemo-gym/gym-x "
        "(got: ACTOR_STATE_CRASHED, want ACTOR_STATE_SUSPENDED)",
        "actor nemo-gym/gym-x unavailable: AssignWorker prerequisite not met for Actor: nemo-gym/gym-x "
        "(got: ACTOR_STATE_DELETING, want ACTOR_STATE_SUSPENDED)",
    ],
)
async def test_exec_fails_fast_when_the_actor_is_gone(body: str) -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        return httpx.Response(503, text=body)

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=30)

    assert (result.error_type, result.return_code, execs) == (
        "sandbox",
        substrate_provider.SANDBOX_RUNTIME_RETURN_CODE,
        1,
    )


async def test_exec_gives_up_on_a_503_it_cannot_explain() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        return httpx.Response(503, text="actor nemo-gym/gym-x unavailable: regenerate the golden snapshot")

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=30)

    assert (result.error_type, execs) == ("sandbox", 1)


async def test_transient_503_retries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_TRANSITION_RETRY_DELAY_S", 0.01)
    monkeypatch.setattr(substrate_provider, "_TRANSIENT_RETRY_BUDGET_S", 0.05)
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        return httpx.Response(
            503,
            text="actor nemo-gym/gym-x unavailable: AssignWorker prerequisite not met (got: ACTOR_STATE_SUSPENDING, want ...)",
        )

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=30)

    # A stranded actor costs a few retries, not the whole request budget.
    assert result.error_type == "sandbox" and 2 <= execs <= 8


async def test_eviction_clears_after_the_suspend_it_caused() -> None:
    recorder = _Recorder(exec_body={"stdout": "", "stderr": "", "exit_code": 0, "evicting": True})
    provider = _make_provider(recorder, suspend_policy="never")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "true")
    assert recorder.rpcs().count("suspend") == 1 and not handle.raw.evicting

    recorder._exec_body = {"stdout": "", "stderr": "", "exit_code": 0}
    await provider.exec(handle, "true")
    # Restored elsewhere with no new notice: the never policy applies again.
    assert recorder.rpcs().count("suspend") == 1


async def test_download_parks_the_actor_afterwards(tmp_path) -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, suspend_policy="pause_after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    pauses_after_create = recorder.rpcs().count("pause")

    await provider.download_file(handle, "/work/out.txt", tmp_path / "out.txt")

    assert recorder.rpcs().count("pause") == pauses_after_create + 1


async def test_exec_retries_an_aborted_conflict_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_TRANSITION_RETRY_DELAY_S", 0.0)
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        if execs == 1:
            return httpx.Response(
                503, text="actor nemo-gym/gym-x unavailable: concurrent update conflict, please retry"
            )
        return httpx.Response(200, json={"stdout": "ok", "stderr": "", "exit_code": 0})

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=5)

    assert (result.return_code, execs) == (0, 2)


async def test_pause_waits_for_in_flight_requests() -> None:
    recorder = _Recorder(exec_delay_s=0.05)
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    exec_task = asyncio.create_task(provider.exec(handle, "sleep"))
    await asyncio.sleep(0.01)
    await provider.pause(handle)
    await exec_task

    execs = [i for i, event in enumerate(recorder.events) if event == ("http", "/exec")]
    assert execs[0] < recorder.events.index(("control", "pause"))


async def test_close_waits_for_a_pause_in_flight() -> None:
    recorder = _Recorder(pause_delay_s=0.05)
    provider = _make_provider(recorder, suspend_policy="pause_after_exec", idle_before_suspend_s=0.01)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.exec(handle, "step")
    await asyncio.sleep(0.02)  # the pause is now in flight
    await provider.close(handle)

    assert recorder.events.index(("control", "pause")) < recorder.events.index(("control", "DeleteActor"))


async def test_eviction_notice_turns_the_next_idle_park_into_a_suspend() -> None:
    recorder = _Recorder(exec_body={"stdout": "", "stderr": "", "exit_code": 0, "evicting": True})
    provider = _make_provider(recorder, suspend_policy="pause_after_exec")
    handle = await provider.create(SandboxSpec(image=IMAGE))
    pauses_after_create = recorder.rpcs().count("pause")

    await provider.exec(handle, "true")

    assert "suspend" in recorder.rpcs() and recorder.rpcs().count("pause") == pauses_after_create


async def test_exec_retries_a_capacity_503_until_the_router_has_room() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    seen: list[httpx.Request] = []

    def router(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/exec" and sum(r.url.path == "/exec" for r in seen) <= 2:
            return httpx.Response(503, text='actor "swebench/gym-x" unavailable: no worker has room for the actor')
        if request.url.path == "/exec":
            return httpx.Response(200, json={"stdout": "ok", "stderr": "", "exit_code": 0})
        return httpx.Response(200)

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)  # real path, fake transport
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=5)

    assert result.return_code == 0 and result.error_type is None
    assert sum(r.url.path == "/exec" for r in seen) == 3
    assert seen[0].headers[substrate_provider.TARGET_ACTOR_HEADER] == f"swebench/{handle.sandbox_id}"


async def test_pause_waits_for_parked_state_and_resume_probes_through_the_router() -> None:
    recorder = _Recorder(get_actor_state=ateapi_pb2.ActorState.ACTOR_STATE_SUSPENDED)
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))
    probes_before = recorder.http_paths.count("/readyz")

    await provider.pause(handle)
    await provider.resume(handle)

    assert recorder.rpcs().count("pause") == 1
    assert recorder.http_paths.count("/readyz") == probes_before + 1


async def test_control_retries_aborted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_CONTROL_BACKOFF_S", 0.0)
    provider = substrate_provider.SubstrateProvider(connection={"atespace": "swebench", "token": "t"})
    attempts = 0

    class _Stub:
        async def SuspendActor(self, request: Any, *, metadata: Any, timeout: Any) -> Any:  # noqa: N802
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise _grpc_error(grpc.StatusCode.ABORTED, "concurrent update conflict, please retry")
            return ateapi_pb2.SuspendActorResponse()

    provider._stub = _Stub()
    await provider._control("SuspendActor", ateapi_pb2.SuspendActorRequest())

    assert attempts == 3


async def test_control_retries_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_CONTROL_BACKOFF_S", 0.0)
    provider = substrate_provider.SubstrateProvider(connection={"atespace": "swebench", "token": "t"})
    attempts = 0

    class _Stub:
        async def CreateActor(self, request: Any, *, metadata: Any, timeout: Any) -> Any:  # noqa: N802
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise _grpc_error(grpc.StatusCode.INTERNAL, "failed to acquire a connection: too many clients")
            return ateapi_pb2.Actor()

    provider._stub = _Stub()
    await provider._control("CreateActor", ateapi_pb2.CreateActorRequest())

    assert attempts == 2


async def test_control_does_not_retry_not_found() -> None:
    provider = substrate_provider.SubstrateProvider(connection={"atespace": "swebench", "token": "t"})

    class _Stub:
        async def GetActor(self, request: Any, *, metadata: Any, timeout: Any) -> Any:  # noqa: N802
            raise _grpc_error(grpc.StatusCode.NOT_FOUND, "actor not found")

    provider._stub = _Stub()
    with pytest.raises(grpc.aio.AioRpcError):
        await provider._control("GetActor", ateapi_pb2.GetActorRequest())


async def test_pause_outliving_its_deadline_waits_for_the_parked_state() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))
    inner = recorder.control

    async def control(rpc: str, request: Any) -> Any:
        if rpc == "SuspendActor":
            # The server finishes the pause after the client's deadline passed.
            recorder.control_calls.append((rpc, request))
            recorder._parked = True
            raise _grpc_error(grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded")
        return await inner(rpc, request)

    provider._control = control  # type: ignore[method-assign]
    await provider.pause(handle)

    assert recorder.rpcs().count("pause") == 1
    assert "GetActor" in recorder.rpcs()


async def test_close_deletes_without_a_final_snapshot() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    await provider.close(handle)

    deletes = [request for rpc, request in recorder.control_calls if rpc == "DeleteActor"]
    assert len(deletes) == 1
    assert "suspend" not in recorder.rpcs()


@pytest.mark.parametrize(
    "code, details, overruns, deletes",
    [
        (grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", 1, 2),
        (grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", 5, 5),
        # ateapi reached the deadline first and reset the stream.
        (grpc.StatusCode.CANCELLED, "Stream removed (RST_STREAM (Received RST_STREAM with error code 8))", 1, 2),
    ],
)
async def test_close_sends_a_delete_again_when_it_outruns_its_deadline(
    code: grpc.StatusCode, details: str, overruns: int, deletes: int
) -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))
    inner = recorder.control
    sent = 0

    async def control(rpc: str, request: Any) -> Any:
        nonlocal sent
        if rpc == "DeleteActor":
            sent += 1
            if sent <= overruns:
                # ateapi ended the delete with the caller: the actor is still there.
                raise _grpc_error(code, details)
        return await inner(rpc, request)

    provider._control = control  # type: ignore[method-assign]
    if overruns < deletes:
        await provider.close(handle)
    else:
        with pytest.raises(RuntimeError, match="outran its 120s deadline 5 times"):
            await provider.close(handle)

    assert sent == deletes
    assert provider.delete_retries == deletes - 1


def test_router_target_is_atespace_slash_actor() -> None:
    actor = substrate_provider._SubstrateActor(atespace="swebench", name="gym-abc", template="t", image="i")
    assert substrate_provider.TARGET_ACTOR_HEADER == "ate-target-actor"
    assert actor.target == "swebench/gym-abc"


@pytest.mark.parametrize(
    "state, expected",
    [
        (ateapi_pb2.ActorState.ACTOR_STATE_RUNNING, SandboxStatus.RUNNING),
        (ateapi_pb2.ActorState.ACTOR_STATE_RESUMING, SandboxStatus.STARTING),
        (ateapi_pb2.ActorState.ACTOR_STATE_SUSPENDED, SandboxStatus.PAUSED),
        (ateapi_pb2.ActorState.ACTOR_STATE_CRASHED, SandboxStatus.ERROR),
        (ateapi_pb2.ActorState.ACTOR_STATE_DELETING, SandboxStatus.STOPPED),
        (ateapi_pb2.ActorState.ACTOR_STATE_UNSPECIFIED, SandboxStatus.UNKNOWN),
    ],
)
async def test_status_maps_actor_state(state: int, expected: SandboxStatus) -> None:
    recorder = _Recorder(get_actor_state=state)
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    assert await provider.status(handle) == expected


async def test_status_not_found_is_stopped() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    handle = await provider.create(SandboxSpec(image=IMAGE))

    async def not_found(rpc: str, request: Any) -> Any:
        raise _grpc_error(grpc.StatusCode.NOT_FOUND, "gone")

    provider._control = not_found  # type: ignore[method-assign]
    assert await provider.status(handle) == SandboxStatus.STOPPED


# What a request gets when its resume outlasted the router's wait.
_STILL_RESUMING = [(504, ""), (503, "actor swebench/gym-x is still resuming, retry")]


@pytest.mark.parametrize("status, body", _STILL_RESUMING)
async def test_ready_wait_does_not_charge_time_queued_for_a_slot(status: int, body: str) -> None:
    recorder = _Recorder()
    provider = substrate_provider.SubstrateProvider(
        connection={"atespace": "swebench", "template_namespace": TEMPLATE_NAMESPACE},
        create={"ready_timeout_s": 0.05, "idle_before_suspend_s": 0.0},
        probe={"stable_delay_s": 0.02},
    )
    provider._control = recorder.control  # type: ignore[method-assign]
    probes = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal probes
        if request.url.path != "/readyz":
            return httpx.Response(204)
        probes += 1
        # The resume outlasted the router's wait ten times: 0.2 s queued
        # against a 0.05 s ready budget.
        return httpx.Response(status, text=body) if probes <= 10 else httpx.Response(200)

    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")

    await provider.create(SandboxSpec(image=IMAGE))

    assert probes == 11
    assert "DeleteActor" not in recorder.rpcs()


async def test_ready_wait_still_ends_when_the_queue_budget_is_spent() -> None:
    recorder = _Recorder(probe_status=504)
    provider = substrate_provider.SubstrateProvider(
        connection={"atespace": "swebench", "template_namespace": TEMPLATE_NAMESPACE},
        create={"ready_timeout_s": 5.0, "ready_queue_timeout_s": 0.03, "idle_before_suspend_s": 0.0},
        probe={"stable_delay_s": 0.01},
    )
    provider._control = recorder.control  # type: ignore[method-assign]
    provider._http = recorder.http  # type: ignore[method-assign]

    with pytest.raises(substrate_provider.SubstrateCreateVerificationError, match="queued for a worker slot"):
        await provider.create(SandboxSpec(image=IMAGE))

    assert recorder.rpcs().count("DeleteActor") == 1


@pytest.mark.parametrize("status, body", _STILL_RESUMING)
async def test_exec_retries_a_resume_the_router_stopped_waiting_for(status: int, body: str) -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        return (
            httpx.Response(status, text=body)
            if execs <= 2
            else httpx.Response(200, json={"stdout": "", "stderr": "", "exit_code": 0})
        )

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)  # real path, fake transport
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    result = await provider.exec(handle, "true", timeout_s=5)

    assert result.return_code == 0 and result.error_type is None
    assert execs == 3


async def test_time_parked_at_the_router_is_not_the_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_EXEC_REPLY_GRACE_S", 0.0)
    recorder = _Recorder()
    provider = _make_provider(recorder)
    execs = 0

    async def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        if execs <= 3:
            await asyncio.sleep(0.1)  # parked at the router, then refused
            return httpx.Response(503, text='actor "swebench/gym-x" unavailable: no worker has room for the actor')
        return httpx.Response(200, json={"stdout": "ok", "stderr": "", "exit_code": 0})

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    # 0.3 s parked against a 0.1 s command budget.
    result = await provider.exec(handle, "true", timeout_s=0.1)

    assert (result.return_code, execs) == (0, 4)


async def test_parked_time_is_bounded_by_the_queue_budget(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(substrate_provider, "_EXEC_REPLY_GRACE_S", 0.0)
    recorder = _Recorder()
    provider = _make_provider(recorder, create_config={"ready_queue_timeout_s": 0.15})
    execs = 0

    async def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        await asyncio.sleep(0.1)
        return httpx.Response(503, text='actor "swebench/gym-x" unavailable: router at capacity')

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    with caplog.at_level(logging.WARNING, logger=substrate_provider.LOGGER.name):
        result = await provider.exec(handle, "true", timeout_s=5)

    assert (result.return_code, result.error_type, execs) == (
        substrate_provider.SANDBOX_RUNTIME_RETURN_CODE,
        "sandbox",
        2,
    )
    warnings = _provider_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "gave up" in warnings[0] and "parked" in warnings[0]


async def test_capacity_retries_warn_at_the_threshold_then_at_each_doubling(caplog: pytest.LogCaptureFixture) -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder, exec_config={"capacity_warn_after_retries": 2})
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        if execs <= 9:
            return httpx.Response(503, text='actor "swebench/gym-x" unavailable: router at capacity')
        return httpx.Response(200, json={"stdout": "ok", "stderr": "", "exit_code": 0})

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    with caplog.at_level(logging.INFO, logger=substrate_provider.LOGGER.name):
        result = await provider.exec(handle, "true", timeout_s=5)

    assert (result.return_code, execs) == (0, 10)
    # Nine retries, each still an INFO line; a WARNING at the second, fourth
    # and eighth that names the actor, and none for giving up.
    assert sum("not routable yet" in m for m in _provider_log(caplog, logging.INFO)) == 9
    warnings = _provider_log(caplog, logging.WARNING)
    assert [_capacity_retries(m) for m in warnings] == [2, 4, 8]
    assert all(handle.sandbox_id in m and "gave up" not in m for m in warnings)


@pytest.mark.parametrize(
    "last_answer, delay_s, timeout_s",
    [
        # The router keeps answering 503 until the budget has no room for another retry.
        ("capacity 503", 0.05, 0.1),
        # The router is still holding the parked request when the client's budget runs out.
        ("client timeout", 0.0, 5.0),
    ],
)
async def test_exec_warns_when_it_gives_up_after_capacity_retries(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    last_answer: str,
    delay_s: float,
    timeout_s: float,
) -> None:
    monkeypatch.setattr(substrate_provider, "_EXEC_REPLY_GRACE_S", 0.0)
    recorder = _Recorder()
    provider = _make_provider(recorder, exec_config={"capacity_retry_delay_s": delay_s})
    execs = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal execs
        if request.url.path != "/exec":
            return httpx.Response(200)
        execs += 1
        if last_answer == "client timeout" and execs == 3:
            raise httpx.ReadTimeout("parked past the budget", request=request)
        return httpx.Response(503, text='actor "swebench/gym-x" unavailable: router at capacity')

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")
    handle = await provider.create(SandboxSpec(image=IMAGE))

    with caplog.at_level(logging.WARNING, logger=substrate_provider.LOGGER.name):
        result = await provider.exec(handle, "true", timeout_s=timeout_s)

    assert (result.return_code, result.stdout) == (substrate_provider.SANDBOX_RUNTIME_RETURN_CODE, None)
    assert result.error_type == ("timeout" if last_answer == "client timeout" else "sandbox")
    warnings = _provider_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "gave up" in warnings[0] and handle.sandbox_id in warnings[0]
    # The first attempt, plus one per retry the line counts.
    assert execs == _capacity_retries(warnings[0]) + 1 >= 2


async def test_create_probes_again_after_an_upstream_reset() -> None:
    recorder = _Recorder()
    provider = _make_provider(recorder)
    probes = 0

    def router(request: httpx.Request) -> httpx.Response:
        nonlocal probes
        if request.url.path != "/readyz":
            return httpx.Response(204)
        probes += 1
        if probes == 1:
            return httpx.Response(
                503,
                text="upstream connect error or disconnect/reset before headers. reset reason: connection termination",
            )
        return httpx.Response(200)

    provider._http = substrate_provider.SubstrateProvider._http.__get__(provider)
    provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(router), base_url="http://router")

    await provider.create(SandboxSpec(image=IMAGE))

    assert probes == 2 and "DeleteActor" not in recorder.rpcs()


async def test_create_fails_at_once_when_the_actor_crashed() -> None:
    # The router's 503 names a reason that will not clear; the create must not wait out its budget.
    recorder = _Recorder(probe_status=503, probe_body="actor swebench/gym-x unavailable: actor state is CRASHED")
    provider = substrate_provider.SubstrateProvider(
        connection={"atespace": "swebench", "template_namespace": TEMPLATE_NAMESPACE},
        create={"ready_timeout_s": 30.0, "ready_queue_timeout_s": 30.0, "idle_before_suspend_s": 0.0},
        probe={"stable_delay_s": 0.0},
    )
    provider._control = recorder.control  # type: ignore[method-assign]
    provider._http = recorder.http  # type: ignore[method-assign]
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(substrate_provider.SubstrateCreateVerificationError, match="cannot become ready"):
        await provider.create(SandboxSpec(image=IMAGE))
    assert asyncio.get_running_loop().time() - t0 < 5.0
    assert recorder.rpcs().count("DeleteActor") == 1


async def test_failed_create_cleanup_keeps_deleting_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(substrate_provider, "_FAILED_CREATE_CLEANUP_RETRY_S", 0.01)
    recorder = _Recorder(probe_status=404)
    deletes = 0

    async def control(rpc: str, request: Any) -> Any:
        nonlocal deletes
        if rpc == "DeleteActor":
            deletes += 1
            if deletes <= 3:
                # The parked probe's resume flight still holds the lease.
                raise _grpc_error(grpc.StatusCode.ABORTED, "another operation is in progress for this actor")
        return await recorder.control(rpc, request)

    provider = substrate_provider.SubstrateProvider(
        connection={"atespace": "swebench", "template_namespace": TEMPLATE_NAMESPACE},
        create={"ready_timeout_s": 0.02, "idle_before_suspend_s": 0.0},
        probe={"stable_delay_s": 0.0},
    )
    provider._control = control  # type: ignore[method-assign]
    provider._http = recorder.http  # type: ignore[method-assign]

    with pytest.raises(substrate_provider.SubstrateCreateVerificationError):
        await provider.create(SandboxSpec(image=IMAGE))
    assert deletes == 1

    await provider.aclose()

    assert deletes == 4


class _FakePodCertificateRequests:
    """CustomObjectsApi for one PodCertificateRequest that the signer issues or denies."""

    def __init__(self, outcome: str, chain: str) -> None:
        self.outcome, self.chain, self.created, self.deleted = outcome, chain, None, []

    def create_namespaced_custom_object(self, group, version, namespace, plural, body):
        assert (group, version, plural) == ("certificates.k8s.io", "v1", "podcertificaterequests")
        self.created = body
        return {"metadata": {"name": body["metadata"]["generateName"] + "x7"}}

    def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        if self.outcome == "Issued":
            return {"status": {"conditions": [{"type": "Issued", "status": "True"}], "certificateChain": self.chain}}
        return {"status": {"conditions": [{"type": "Denied", "status": "True", "reason": "Policy", "message": "no"}]}}

    def delete_namespaced_custom_object(self, group, version, namespace, plural, name):
        self.deleted.append(name)


class _FakeK8s:
    def __init__(self, api) -> None:
        self._api = api

    def CustomObjectsApi(self):  # noqa: N802 - the kubernetes client's name
        return self._api


def test_router_credentials_are_shared_through_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    monkeypatch.setenv("ROUTER_CERT_DIR", str(tmp_path))
    mints = 0

    def fake_request(k8s_client, namespace, service_account):
        nonlocal mints
        mints += 1
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "t")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - datetime.timedelta(hours=(mints - 1) * 20))  # the second one is past half life
            .not_valid_after(now + datetime.timedelta(hours=24 - (mints - 1) * 20))
            .sign(key, hashes.SHA256())
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        return key_pem, cert.public_bytes(serialization.Encoding.PEM)

    monkeypatch.setattr(substrate_provider, "_request_router_certificate", fake_request)
    provider = substrate_provider.SubstrateProvider(connection={"atespace": "a", "template_namespace": "a"})
    provider._kube_client = lambda: None  # type: ignore[method-assign]

    path = provider._router_credentials(b"ca 1")
    assert mints == 1 and path.read_bytes().startswith(b"-----BEGIN PRIVATE KEY-----")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    # a second provider (another process in practice) reuses the file
    assert (
        substrate_provider.SubstrateProvider(
            connection={"atespace": "a", "template_namespace": "a"}
        )._router_credentials(b"ca 1")
        == path
    )
    assert mints == 1
    # a cluster with another CA gets its own file
    assert provider._router_credentials(b"ca 2") != path
    assert mints == 2
    # a stale file is minted again
    path.write_bytes(fake_request(None, "ns", "sa")[0] + b"")
    assert not substrate_provider._cert_pem_usable(path.read_bytes())
    provider._router_credentials(b"ca 1")
    assert mints == 4


@pytest.mark.parametrize("outcome", ["Issued", "Denied"])
def test_router_certificate_comes_from_a_podcertificaterequest(outcome: str) -> None:
    import base64

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    api = _FakePodCertificateRequests(outcome, "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")

    if outcome == "Denied":
        with pytest.raises(RuntimeError, match="Denied: Policy: no"):
            substrate_provider._request_router_certificate(_FakeK8s(api), "ate-system", "atenet-client")
    else:
        key_pem, chain = substrate_provider._request_router_certificate(_FakeK8s(api), "ate-system", "atenet-client")
        assert chain == api.chain.encode()
        spec = api.created["spec"]
        assert (spec["signerName"], spec["serviceAccountName"], spec["maxExpirationSeconds"]) == (
            "podidentity.podcert.ate.dev/identity",
            "atenet-client",
            24 * 3600,
        )
        csr = x509.load_der_x509_csr(base64.b64decode(spec["stubPKCS10Request"]))
        key = serialization.load_pem_private_key(key_pem, password=None)
        assert csr.public_key().public_numbers() == key.public_key().public_numbers()
    assert api.deleted == ["gym-substrate-x7"] and api.created["metadata"]["namespace"] == "ate-system"
