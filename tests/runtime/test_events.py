"""事件记录器测试。

append-only 事件日志是权威数据源（D9）：任务详情、轨迹、Token、耗时
全部从事件派生。因此 ``seq`` 必须单调递增且不可变。
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from repopilot.domain.types import EventType, Phase
from repopilot.runtime.events import EventRecorder, InMemoryEventRecorder


class TestSeqMonotonic:
    def test_seq_starts_at_one(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(EventType.TASK_CREATED)
        assert event.seq == 1

    def test_seq_increments_by_one(self) -> None:
        recorder = InMemoryEventRecorder()
        seqs = [
            recorder.record(EventType.LLM_REQUEST).seq,
            recorder.record(EventType.LLM_RESPONSE).seq,
            recorder.record(EventType.TOOL_CALL).seq,
        ]
        assert seqs == [1, 2, 3]

    def test_seq_monotonic_over_many_events(self) -> None:
        recorder = InMemoryEventRecorder()
        seqs = [recorder.record(EventType.LLM_REQUEST).seq for _ in range(50)]
        assert seqs == list(range(1, 51))

    def test_clear_restarts_seq(self) -> None:
        recorder = InMemoryEventRecorder()
        recorder.record(EventType.TASK_CREATED)
        recorder.clear()
        assert recorder.record(EventType.TASK_CREATED).seq == 1


class TestEventContent:
    def test_event_is_frozen(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(EventType.TASK_CREATED)
        with pytest.raises(ValidationError):
            event.seq = 99

    def test_payload_defaults_to_empty_dict(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(EventType.TASK_CREATED)
        assert event.payload == {}

    def test_payload_is_preserved(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(
            EventType.TOOL_CALL,
            payload={"step": 3, "tool": "read_file", "arguments": {"path": "a.py"}},
        )
        assert event.payload["step"] == 3
        assert event.payload["tool"] == "read_file"
        assert event.payload["arguments"]["path"] == "a.py"

    def test_phase_and_iteration_recorded(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(EventType.PHASE_STARTED, phase=Phase.EXPLORE, iteration=2)
        assert event.phase == Phase.EXPLORE
        assert event.iteration == 2

    def test_trace_id_propagated(self) -> None:
        recorder = InMemoryEventRecorder(trace_id="trace-abc")
        event = recorder.record(EventType.LLM_REQUEST)
        assert event.trace_id == "trace-abc"

    def test_task_id_auto_generated_and_stable(self) -> None:
        recorder = InMemoryEventRecorder()
        first = recorder.record(EventType.TASK_CREATED)
        second = recorder.record(EventType.LLM_REQUEST)
        assert first.task_id == second.task_id
        assert recorder.task_id == str(first.task_id)

    def test_explicit_task_id_used(self) -> None:
        task_id = str(uuid4())
        recorder = InMemoryEventRecorder(task_id=task_id)
        event = recorder.record(EventType.TASK_CREATED)
        assert str(event.task_id) == task_id

    def test_created_at_is_timezone_aware(self) -> None:
        recorder = InMemoryEventRecorder()
        event = recorder.record(EventType.TASK_CREATED)
        assert event.created_at.tzinfo is not None


class TestQueries:
    def test_events_returned_in_seq_order(self) -> None:
        recorder = InMemoryEventRecorder()
        for _ in range(5):
            recorder.record(EventType.LLM_REQUEST)
        events = recorder.events()
        assert [e.seq for e in events] == [1, 2, 3, 4, 5]

    def test_events_filtered_by_task_id(self) -> None:
        mine = str(uuid4())
        other = str(uuid4())
        recorder = InMemoryEventRecorder(task_id=mine)
        recorder.record(EventType.TASK_CREATED)
        assert recorder.events(mine)
        assert recorder.events(other) == []

    def test_events_match_hex_task_id_without_dashes(self) -> None:
        """回归：pydantic 会把 UUID 规范成带连字符形式，字符串比较会恒返回空。

        API 层的 task_id 是 ``uuid4().hex``（32 位无连字符），
        按字符串比较会让 ``/events`` 静默返回空列表。
        """
        hex_id = uuid4().hex
        assert "-" not in hex_id
        recorder = InMemoryEventRecorder(task_id=hex_id)
        recorder.record(EventType.TASK_CREATED)

        assert len(recorder.events(hex_id)) == 1
        assert len(recorder.events()) == 1

    def test_events_match_dashed_task_id(self) -> None:
        dashed = str(uuid4())
        recorder = InMemoryEventRecorder(task_id=dashed)
        recorder.record(EventType.TASK_CREATED)
        assert len(recorder.events(dashed)) == 1

    def test_events_match_equivalent_forms(self) -> None:
        """同一 UUID 的 hex 与 dashed 形式必须互相可查。"""
        value = uuid4()
        recorder = InMemoryEventRecorder(task_id=value.hex)
        recorder.record(EventType.TASK_CREATED)

        assert len(recorder.events(str(value))) == 1
        assert len(recorder.events(value.hex)) == 1

    def test_events_with_non_uuid_task_id_raises(self) -> None:
        """不做静默降级——静默返回空列表正是这个 bug 的形态。"""
        recorder = InMemoryEventRecorder()
        recorder.record(EventType.TASK_CREATED)
        with pytest.raises(ValueError):
            recorder.events("not-a-uuid")

    def test_non_uuid_task_id_cannot_be_recorded(self) -> None:
        """写入侧同样要求 UUID——两侧约束一致。"""
        from pydantic import ValidationError

        recorder = InMemoryEventRecorder(task_id="not-a-uuid")
        with pytest.raises(ValidationError):
            recorder.record(EventType.TASK_CREATED)

    def test_events_by_type(self) -> None:
        recorder = InMemoryEventRecorder()
        recorder.record(EventType.LLM_REQUEST)
        recorder.record(EventType.TOOL_CALL)
        recorder.record(EventType.LLM_REQUEST)

        requests = recorder.events_by_type(EventType.LLM_REQUEST)
        assert len(requests) == 2
        assert all(e.event_type == EventType.LLM_REQUEST for e in requests)

    def test_events_by_type_empty(self) -> None:
        recorder = InMemoryEventRecorder()
        assert recorder.events_by_type(EventType.TIER_BREACH) == []

    def test_count(self) -> None:
        recorder = InMemoryEventRecorder()
        assert recorder.count() == 0
        recorder.record(EventType.TASK_CREATED)
        recorder.record(EventType.LLM_REQUEST)
        assert recorder.count() == 2

    def test_clear_empties_events(self) -> None:
        recorder = InMemoryEventRecorder()
        recorder.record(EventType.TASK_CREATED)
        recorder.clear()
        assert recorder.count() == 0
        assert recorder.events() == []


class TestProtocolConformance:
    def test_in_memory_recorder_satisfies_protocol(self) -> None:
        """Phase 3 换数据库实现时接口必须一致——用 runtime_checkable 协议守护。"""
        recorder = InMemoryEventRecorder()
        assert isinstance(recorder, EventRecorder)
