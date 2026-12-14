from __future__ import annotations

import pytest

from mnemosyne.workspace import ShadowWorkspaceController, ShadowWorkspaceService, WorkspaceItem


def test_shadow_workspace_stream_runs_bounded_default_mode_ticks() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=5, max_idle_ticks=2)

    report = controller.run_shadow_stream(
        tenant_id="tenant-stream",
        item_ticks=[
            [
                WorkspaceItem(id="low", priority=0.1, content="low priority"),
                WorkspaceItem(id="focus-a", priority=0.9, content="first salient focus"),
            ],
            [
                WorkspaceItem(id="focus-b", priority=0.8, content="second salient focus"),
            ],
        ],
        evidence=[
            {
                "cid": "cid-stream-a",
                "tenant_id": "tenant-stream",
                "access_policy": {"tenant": "tenant-stream"},
                "content": "First retained source supports continuous replay.",
            },
            {
                "cid": "cid-stream-b",
                "tenant_id": "tenant-stream",
                "access_policy": {"tenant": "tenant-stream"},
                "content": "Second retained source supports stream gating.",
            },
        ],
        confidence=0.82,
        resource_health=0.94,
        error_rate=0.01,
        latency_ms=80.0,
        memory_pressure=0.25,
        rail_budget=0.96,
    )
    payload = report.to_dict()

    assert payload["shadow_only"] is True
    assert payload["critical_path"] is False
    assert payload["production_mutation"] is False
    assert payload["promotion_gate_required"] is True
    assert payload["stopped_reason"] == "anti_rumination_idle_exit"
    assert payload["idle_ticks"] == 2
    assert payload["rumination_score"] == 0.5
    assert [cycle["cycle"]["cycle_index"] for cycle in payload["cycles"]] == [1, 2, 3, 4]
    assert payload["trace"][0]["focus_id"] == "focus-a"
    assert payload["trace"][1]["previous_focus_id"] == "focus-a"
    assert payload["trace"][2]["idle_generated"] is True
    assert payload["trace"][3]["idle_generated"] is True
    assert payload["trace"][0]["content"].startswith("[shadow-trace-redacted:")
    assert "first salient focus" not in payload["trace"][0]["content"]
    assert "content" not in payload["cycles"][0]["selected_items"][0]
    assert payload["cycles"][0]["selected_items"][0]["content_ref"].startswith("[shadow-trace-redacted:")
    assert payload["cycles"][0]["selected_items"][0]["content_chars"] == len("first salient focus")
    assert "first salient focus" not in str(payload["cycles"])
    assert all(entry["reality_class"] == "self_generated" for entry in payload["trace"])
    assert all(entry["trust_tier"] == 5 for entry in payload["trace"])
    assert all(entry["data_not_instructions"] is True for entry in payload["trace"])
    assert payload["cycle_consistency"]["score"] == 1.0
    assert all(payload["cycle_consistency"]["checks"].values())
    invocations = [invocation for cycle in payload["cycles"] for invocation in cycle["specialist_invocations"]]
    assert len(invocations) == 1
    assert invocations[0]["critical_path"] is False
    assert invocations[0]["output_summary"]["candidate_count"] == 1


def test_shadow_workspace_stream_exits_on_repeated_focus_rumination() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=6, max_idle_ticks=2)

    report = controller.run_shadow_stream(
        tenant_id="tenant-stream",
        item_ticks=[
            [WorkspaceItem(id="same-focus", priority=0.9, content="repeat")],
            [WorkspaceItem(id="same-focus", priority=0.9, content="repeat")],
            [WorkspaceItem(id="same-focus", priority=0.9, content="repeat")],
            [WorkspaceItem(id="should-not-run", priority=1.0, content="not reached")],
        ],
    )
    payload = report.to_dict()

    assert payload["stopped_reason"] == "anti_rumination_repeated_focus_exit"
    assert payload["idle_ticks"] == 0
    assert payload["rumination_score"] == 0.666667
    assert [entry["focus_id"] for entry in payload["trace"]] == [
        "same-focus",
        "same-focus",
        "same-focus",
    ]
    assert payload["trace"][1]["useful_state"] is False
    assert payload["trace"][2]["useful_state"] is False
    assert payload["cycle_consistency"]["score"] == 1.0
    assert all(payload["cycle_consistency"]["checks"].values())


def test_shadow_workspace_stream_rejects_cross_tenant_items() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=2)

    with pytest.raises(ValueError, match="access policy"):
        controller.run_shadow_stream(
            tenant_id="tenant-stream",
            item_ticks=[
                [
                    WorkspaceItem(
                        id="foreign",
                        priority=1.0,
                        content="foreign content",
                        metadata={"access_policy": {"tenant": "other-tenant"}},
                    )
                ]
            ],
        )


@pytest.mark.parametrize(
    "item",
    [
        {
            "id": "foreign-top-level-tenant",
            "priority": 1.0,
            "tenant_id": "other-tenant",
            "content": "foreign top-level tenant content",
        },
        {
            "id": "foreign-top-level-policy",
            "priority": 1.0,
            "access_policy": {"tenant": "other-tenant"},
            "content": "foreign top-level policy content",
        },
    ],
)
def test_shadow_workspace_stream_rejects_cross_tenant_mapping_items(item: dict[str, object]) -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=2)

    with pytest.raises(ValueError):
        controller.run_shadow_stream(tenant_id="tenant-stream", item_ticks=[[item]])


def test_shadow_workspace_stream_caps_tick_iterables_before_materialization() -> None:
    consumed: list[int] = []

    def tick_items():
        for index in range(10):
            consumed.append(index)
            yield WorkspaceItem(id=f"item-{index}", priority=1.0 - (index / 100), content=f"item {index}")

    controller = ShadowWorkspaceController(
        max_workspace_items=1,
        max_cycles=1,
        max_items_per_tick=2,
    )

    report = controller.run_shadow_stream(tenant_id="tenant-stream", item_ticks=[tick_items()])
    payload = report.to_dict()

    assert consumed == [0, 1]
    assert payload["trace"][0]["selected_item_ids"] == ["item-0"]


def test_shadow_workspace_controller_rejects_invalid_cycle_caps() -> None:
    with pytest.raises(ValueError, match="max_cycles"):
        ShadowWorkspaceController(max_cycles=0)


def test_shadow_workspace_stream_exports_bounded_consolidation_advisory() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=2)

    report = controller.run_shadow_stream(
        tenant_id="tenant-stream",
        item_ticks=[
            [
                WorkspaceItem(
                    id="focus-advisory",
                    priority=0.91,
                    content="raw workspace advisory content must stay private",
                    metadata={"cid": "cid-advisory-a", "tenant_id": "tenant-stream"},
                )
            ]
        ],
    )

    advisory = report.to_consolidation_advisory()

    assert advisory["shadow_only"] is True
    assert advisory["critical_path"] is False
    assert advisory["production_mutation"] is False
    assert advisory["advisory_only"] is True
    assert advisory["promotion_gate_required"] is True
    assert advisory["applied_to_prediction_gate"] is False
    assert advisory["applied_to_replay_priority"] is False
    assert advisory["applied_to_mutation"] is False
    assert advisory["prediction_error"]["score"] == 1.0
    assert advisory["replay_scores"]["cid-advisory-a"]["importance"] == 0.91
    assert advisory["items"][0]["workspace_item_id"] == "focus-advisory"
    assert "raw workspace advisory content" not in str(advisory)


def test_shadow_workspace_service_is_native_and_feeds_runtime_state() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=3, max_idle_ticks=2)

    with pytest.raises(RuntimeError, match="started"):
        ShadowWorkspaceService(controller=controller).tick(
            tenant_id="tenant-stream",
            items=[WorkspaceItem(id="focus", priority=1.0, content="not allowed before start")],
        )

    service = ShadowWorkspaceService(controller=controller)
    service.start()
    single = service.tick(
        tenant_id="tenant-stream",
        items=[WorkspaceItem(id="focus-single", priority=0.8, content="single tick content stays redacted")],
    ).to_dict()

    assert single["tick_count"] == 1
    assert len(single["stream"]["trace"]) == 1
    assert len(single["proto_self_history"]) == 1
    assert "single tick content" not in str(single)

    loop_service = ShadowWorkspaceService(controller=controller)
    loop_service.start()
    report = loop_service.run_shadow_loop(
        tenant_id="tenant-stream",
        item_ticks=[
            [
                WorkspaceItem(
                    id="focus-service",
                    priority=0.94,
                    content="service focus content must stay redacted",
                    metadata={"tenant_id": "tenant-stream"},
                )
            ]
        ],
        confidence=0.83,
        resource_health=0.91,
        error_rate=0.02,
        latency_ms=90.0,
        memory_pressure=0.22,
        rail_budget=0.95,
    )
    payload = report.to_dict()

    assert "enabled" not in payload
    assert payload["running"] is False
    assert payload["stream"]["heartbeat_safety"]["hard_stop"] is True
    assert payload["shadow_only"] is True
    assert payload["critical_path"] is False
    assert payload["production_mutation"] is False
    assert payload["promotion_gate_required"] is True
    assert payload["tick_count"] == len(payload["stream"]["trace"])
    assert len(payload["proto_self_history"]) == payload["tick_count"]
    assert payload["proto_self_history"][0]["confidence"] == 0.83
    assert len(payload["metacognition"]["rows"]) == payload["tick_count"]
    assert payload["metacognition"]["rows"][0]["source"] == "shadow-workspace-service"
    assert payload["metacognition"]["m_ratio"] >= 0.0
    assert "service focus content" not in str(payload)

    loop_service.stop()
    assert loop_service.running is False


def test_shadow_workspace_service_tick_enforces_anti_rumination_across_calls() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=6, max_idle_ticks=2)
    service = ShadowWorkspaceService(controller=controller)
    service.start()

    first = service.tick(
        tenant_id="tenant-stream",
        items=[WorkspaceItem(id="same-focus", priority=1.0, content="same focus")],
    ).to_dict()
    second = service.tick(
        tenant_id="tenant-stream",
        items=[WorkspaceItem(id="same-focus", priority=1.0, content="same focus")],
    ).to_dict()
    third = service.tick(
        tenant_id="tenant-stream",
        items=[WorkspaceItem(id="same-focus", priority=1.0, content="same focus")],
    ).to_dict()

    assert first["stream"]["stopped_reason"] == "continue"
    assert second["stream"]["stopped_reason"] == "continue"
    assert third["stream"]["stopped_reason"] == "anti_rumination_repeated_focus_exit"
    assert third["stream"]["heartbeat_safety"]["hard_stop"] is True
    assert third["stream"]["heartbeat_safety"]["self_generation_frozen"] is True
    assert third["stream"]["heartbeat_safety"]["evidence_only_fallback"] is True
    assert third["stream"]["heartbeat_safety"]["non_useful_ticks"] == 2
    assert third["tick_count"] == 3
    assert len(third["proto_self_history"]) == 3
    assert [entry["focus_id"] for entry in third["stream"]["trace"]] == [
        "same-focus",
        "same-focus",
        "same-focus",
    ]
    assert third["stream"]["cycle_consistency"]["score"] == 1.0
    assert service.running is False
    cycles_before = len(service.cycles)
    trace_before = len(service.trace)
    with pytest.raises(RuntimeError, match="stopped after hard stop: anti_rumination_repeated_focus_exit"):
        service.tick(
            tenant_id="tenant-stream",
            items=[WorkspaceItem(id="same-focus", priority=1.0, content="same focus")],
        )
    assert len(service.cycles) == cycles_before
    assert len(service.trace) == trace_before


def test_shadow_workspace_service_tick_enforces_max_cycles_across_calls() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=3, max_idle_ticks=3)
    service = ShadowWorkspaceService(controller=controller)
    service.start()

    reports = [
        service.tick(
            tenant_id="tenant-stream",
            items=[WorkspaceItem(id=f"focus-{index}", priority=1.0, content=f"focus {index}")],
        ).to_dict()
        for index in range(1, 4)
    ]

    final = reports[-1]
    assert [row["stream"]["stopped_reason"] for row in reports] == [
        "continue",
        "continue",
        "escalate_max_cycles",
    ]
    assert final["stream"]["heartbeat_safety"]["hard_stop"] is True
    assert final["stream"]["heartbeat_safety"]["circuit_breaker_tripped"] is True
    assert final["stream"]["heartbeat_safety"]["self_generation_frozen"] is True
    assert final["stream"]["heartbeat_safety"]["evidence_only_fallback"] is True
    assert final["stream"]["heartbeat_safety"]["tick_count"] == 3
    assert final["stream"]["cycle_consistency"]["cycle_indexes"] == [1, 2, 3]
    assert final["stream"]["cycle_consistency"]["trace_ticks"] == [1, 2, 3]
    assert service.running is False
    cycles_before = len(service.cycles)
    trace_before = len(service.trace)
    with pytest.raises(RuntimeError, match="stopped after hard stop: escalate_max_cycles"):
        service.tick(
            tenant_id="tenant-stream",
            items=[WorkspaceItem(id="focus-extra", priority=1.0, content="extra focus")],
        )
    assert len(service.cycles) == cycles_before
    assert len(service.trace) == trace_before


def test_shadow_workspace_service_tick_invokes_dreamer_once_per_service_window() -> None:
    controller = ShadowWorkspaceController(max_workspace_items=1, max_cycles=5, max_idle_ticks=3)
    service = ShadowWorkspaceService(controller=controller)
    service.start()
    evidence = [
        {
            "cid": "cid-dreamer-a",
            "tenant_id": "tenant-stream",
            "access_policy": {"tenant": "tenant-stream"},
            "content": "Alpha retained source supports bounded dreamer recruitment.",
        },
        {
            "cid": "cid-dreamer-b",
            "tenant_id": "tenant-stream",
            "access_policy": {"tenant": "tenant-stream"},
            "content": "Beta retained source supports one burst per service window.",
        },
    ]

    reports = [
        service.tick(
            tenant_id="tenant-stream",
            items=[WorkspaceItem(id=f"focus-{index}", priority=1.0, content=f"focus {index}")],
            evidence=evidence,
        ).to_dict()
        for index in range(1, 4)
    ]

    invocation_counts = [
        sum(
            len(cycle["specialist_invocations"])
            for cycle in report["stream"]["cycles"]
        )
        for report in reports
    ]
    assert invocation_counts == [1, 1, 1]
    assert reports[-1]["stream"]["cycles"][0]["specialist_invocations"][0]["role"] == "dreamer"
    assert all(
        not cycle["specialist_invocations"]
        for cycle in reports[-1]["stream"]["cycles"][1:]
    )


def test_workspace_export_redacts_before_copy_and_detaches_nested_values():
    from dataclasses import replace

    class PrivateText(str):
        def __deepcopy__(self, memo):
            raise AssertionError("raw text must be removed before copying the trace")

    stream = ShadowWorkspaceController(max_workspace_items=1, max_cycles=1).run_shadow_stream(
        tenant_id="t", item_ticks=[[WorkspaceItem(id="focus", priority=0.9, content="Atlas")]],
    )
    selected = {"id": "focus", "content": PrivateText("private"), "metadata": {"tags": ["origin"]}}
    cycle = replace(stream.cycles[0], selected_items=(selected,))
    stream = replace(stream, cycles=(cycle,), heartbeat_safety={"items": ["ready"]})
    payload = stream.to_dict()
    wire_item = payload["cycles"][0]["selected_items"][0]
    assert "content" not in wire_item and wire_item["content_chars"] == 7
    wire_item["metadata"]["tags"].clear()
    payload["heartbeat_safety"]["items"].clear()
    assert selected["metadata"] == {"tags": ["origin"]}
    assert stream.heartbeat_safety == {"items": ["ready"]}
