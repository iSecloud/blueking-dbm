# -*- coding: utf-8 -*-
"""
TencentBlueKing is pleased to support the open source community by making 蓝鲸智云-DB管理系统(BlueKing-BK-DBM) available.
Copyright (C) 2017-2023 THL A29 Limited, a Tencent company. All rights reserved.
Licensed under the MIT License (the "License"); you may not use this file except in compliance with the License.
You may obtain a copy of the License at https://opensource.org/licenses/MIT
Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on
an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the License for the
specific language governing permissions and limitations under the License.
"""
import random
from dataclasses import dataclass
from typing import Dict, List, Set

import pytest
from django.db.models import Q

from backend.db_meta.api.cluster_state import (
    ClusterStateSchema,
    ClusterStateService,
    CommonClusterStateSchema,
    register_state_schema,
    registry,
)
from backend.db_meta.api.cluster_state.checks import check_cluster_state_schemas
from backend.db_meta.api.cluster_state.fields import CapacityField, PhaseField
from backend.db_meta.api.cluster_state.fields.base import NativeStateField, StateField, StoredStateField
from backend.db_meta.api.cluster_state.filters import filter_by_states
from backend.db_meta.api.cluster_state.schemas.mysql import MySQLHAStateSchema
from backend.db_meta.enums import ClusterType, DrillDownType, StateValueType
from backend.db_meta.exceptions import ClusterStateException
from backend.db_meta.models import Cluster, ClusterState, Machine
from backend.exceptions import ValidationError
from backend.tests.db_meta.api.cluster_state.base import StateFieldTestCase, create_cluster

pytestmark = pytest.mark.django_db


@dataclass
class DemoExtra:
    reason: str
    count: int = 0


class DemoSwitchField(StoredStateField):
    name = "demo switch"
    value_type = StateValueType.BOOL.value
    default_value = False
    filterable = True
    writable = True
    extra_class = DemoExtra


class DemoLevelField(StoredStateField):
    name = "demo level"
    value_type = StateValueType.ENUM.value
    choices = [("low", "低"), ("high", "高")]


class DemoUsageField(StoredStateField):
    name = "demo usage"
    value_type = StateValueType.NUMBER.value
    filterable = True


class DemoNoteField(StoredStateField):
    name = "demo note"
    value_type = StateValueType.STR.value
    filterable = True


class DemoSchema(CommonClusterStateSchema):
    switch = DemoSwitchField()
    level = DemoLevelField()
    usage = DemoUsageField()
    note = DemoNoteField()
    running_ticket = None


@pytest.fixture
def demo_schema(monkeypatch):
    schemas = {**registry.get_registered_schemas(), ClusterType.TenDBHA.value: DemoSchema}
    monkeypatch.setattr(registry, "_schema_registry", schemas)
    monkeypatch.setattr(registry, "_schema_conflicts", [])
    return DemoSchema


@pytest.fixture
def bk_biz_id():
    return random.randint(100000, 200000)


@pytest.fixture
def clusters(demo_schema, bk_biz_id):
    return [create_cluster(ClusterType.TenDBHA.value, bk_biz_id) for _ in range(3)]


class TestSchema:
    def test_inherit_and_remove_fields(self):
        assert set(DemoSchema.get_fields()) == {"phase", "status", "switch", "level", "usage", "note"}
        assert DemoSchema.get_field("switch").key == "switch"
        assert "running_ticket" in CommonClusterStateSchema.get_fields()

    def test_fields_as_class_attributes(self):
        assert DemoSchema.switch is DemoSchema.get_field("switch")
        assert CommonClusterStateSchema.phase.key == "phase"
        # 继承来的字段与父类是同一个实例，移除的字段为 None
        assert DemoSchema.phase is CommonClusterStateSchema.phase
        assert DemoSchema.running_ticket is None

    def test_declared_key(self):
        assert CommonClusterStateSchema.phase.key == PhaseField.key == "phase"
        assert MySQLHAStateSchema.capacity.key == CapacityField.key

        with pytest.raises(TypeError, match="declares key 'capacity'"):

            class WrongKeySchema(ClusterStateSchema):
                cap = CapacityField()

        with pytest.raises(TypeError, match="key"):
            DemoSwitchField(key="other")

    def test_field_name_shadowing_method(self):
        with pytest.raises(TypeError, match="get_fields"):

            class BadSchema(ClusterStateSchema):
                get_fields = DemoSwitchField()


class TestStoredField(StateFieldTestCase):
    cluster_type = ClusterType.TenDBHA.value

    def test_mark_is_sparse(self, clusters):
        cluster = clusters[0]
        ClusterStateService.mark(cluster.id, "switch", True, operator="admin")
        record = ClusterState.objects.get(cluster_id=cluster.id, state_key="switch")
        assert (record.state_value_type, record.state_int_value, record.state_str_value) == ("int", 1, None)
        assert self.get_state(cluster, "switch").value is True

        ClusterStateService.mark(cluster.id, "switch", False, operator="admin")
        assert not ClusterState.objects.filter(cluster_id=cluster.id, state_key="switch").exists()
        assert self.get_state(cluster, "switch").value is False

        ClusterStateService.mark(cluster.id, "switch", True)
        ClusterStateService.unmark(cluster.id, "switch")
        assert not ClusterState.objects.filter(cluster_id=cluster.id).exists()

    def test_mark_audit_fields(self, clusters):
        cluster = clusters[0]
        ClusterStateService.mark(cluster.id, "level", "low", operator="alice")
        ClusterStateService.mark(cluster.id, "level", "high", operator="bob")
        record = ClusterState.objects.get(cluster_id=cluster.id, state_key="level")
        assert (record.creator, record.updater, record.state_str_value) == ("alice", "bob", "high")
        assert ClusterState.objects.filter(cluster_id=cluster.id, state_key="level").count() == 1

    def test_extra_dataclass(self, clusters):
        cluster = clusters[0]
        ClusterStateService.mark(cluster.id, "switch", True, extra={"reason": "maintain"})
        state = self.get_state(cluster, "switch")
        assert state.detail == DemoExtra(reason="maintain", count=0)

        ClusterStateService.mark(cluster.id, "switch", True, extra=DemoExtra(reason="drill", count=2))
        assert self.get_state(cluster, "switch").detail == DemoExtra(reason="drill", count=2)

        ClusterState.objects.filter(cluster_id=cluster.id).update(extra={"reason": "old", "removed_key": 1})
        assert self.get_state(cluster, "switch").detail == DemoExtra(reason="old")

    def test_invalid_extra(self, clusters):
        cluster = clusters[0]
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(cluster.id, "switch", True, extra={"count": 1})
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(cluster.id, "level", "low", extra={"reason": "x"})
        assert not ClusterState.objects.filter(cluster_id=cluster.id).exists()

    def test_invalid_mark(self, clusters):
        cluster = clusters[0]
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(cluster.id, "level", "unknown")
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(cluster.id, "not_declared", 1)
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(cluster.id, "phase", "offline")
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(-1, "switch", True)
        assert not ClusterState.objects.filter(cluster_id=cluster.id).exists()

    def test_filter_bool_with_default(self, clusters):
        ClusterStateService.mark(clusters[0].id, "switch", True)
        ids = [cluster.id for cluster in clusters]
        assert self.filter_cluster_ids("state__switch", "true", clusters) == {ids[0]}
        assert self.filter_cluster_ids("state__switch", "false", clusters) == {ids[1], ids[2]}
        assert self.filter_cluster_ids("state__switch", "true,false", clusters) == set(ids)

        # 值等于默认值但带 extra 时会保留行，也要按默认值命中
        ClusterStateService.mark(clusters[1].id, "switch", False, extra={"reason": "keep"})
        assert ClusterState.objects.filter(cluster_id=ids[1], state_key="switch").exists()
        assert self.filter_cluster_ids("state__switch", "false", clusters) == {ids[1], ids[2]}
        assert self.filter_cluster_ids("state__switch", "true", clusters) == {ids[0]}

    def test_filter_number_range(self, clusters):
        ClusterStateService.mark(clusters[0].id, "usage", 50)
        ClusterStateService.mark(clusters[1].id, "usage", 90)
        ids = [cluster.id for cluster in clusters]
        assert self.filter_cluster_ids("state__usage__gte", "60", clusters) == {ids[1]}
        # 没有默认值时没有行表示未采集，范围过滤不命中
        assert self.filter_cluster_ids("state__usage__lte", "60", clusters) == {ids[0]}
        assert self.filter_cluster_ids("state__usage", "50,90", clusters) == {ids[0], ids[1]}
        assert self.get_state(clusters[2], "usage").value is None

    def test_str_value(self, clusters):
        ClusterStateService.mark(clusters[0].id, "note", "a" * 256)
        ClusterStateService.mark(clusters[1].id, "note", "maintain")
        record = ClusterState.objects.get(cluster_id=clusters[1].id, state_key="note")
        assert (record.state_value_type, record.state_str_value, record.state_int_value) == ("str", "maintain", None)
        assert self.get_state(clusters[1], "note").display == "maintain"
        assert self.filter_cluster_ids("state__note", "maintain", clusters) == {clusters[1].id}
        with pytest.raises(ClusterStateException):
            ClusterStateService.mark(clusters[2].id, "note", "a" * 257)

    def test_filter_invalid_params(self, clusters):
        for param, raw in [
            ("state__not_declared", "1"),
            ("state__level", "low"),
            ("state__switch__gte", "1"),
            ("state__switch", "maybe"),
            ("state__usage__gte", "1,2"),
            ("state__note__gte", "a"),
        ]:
            with pytest.raises(ValidationError):
                self.filter_cluster_ids(param, raw, clusters)

    def test_clear(self, clusters):
        ClusterStateService.mark(clusters[0].id, "switch", True)
        ClusterStateService.mark(clusters[1].id, "switch", True)
        ClusterStateService.clear(clusters[0].id)
        assert not ClusterState.objects.filter(cluster_id=clusters[0].id).exists()
        assert ClusterState.objects.filter(cluster_id=clusters[1].id).exists()

    def test_clear_orphans(self, clusters):
        ClusterStateService.mark(clusters[0].id, "switch", True)
        ClusterState.objects.create(cluster_id=-100, state_key="switch", state_value_type="int", state_int_value=1)
        assert ClusterStateService.clear_orphans() == 1
        assert not ClusterState.objects.filter(cluster_id=-100).exists()
        assert ClusterState.objects.filter(cluster_id=clusters[0].id).exists()

    def test_batch_get_skips_unregistered_cluster_type(self, clusters, bk_biz_id):
        redis_cluster = create_cluster(ClusterType.TendisPredixyTendisplusCluster.value, bk_biz_id)
        cluster_infos = [self.cluster_info(clusters[0]), self.cluster_info(redis_cluster)]
        ClusterStateService.fill_states(cluster_infos)
        assert set(cluster_infos[0]["states"]) == {"phase", "status", "switch", "level", "usage", "note"}
        assert "states" not in cluster_infos[1]


def raise_read_error(self, cluster_ids):
    raise RuntimeError("read failed")


class TestServiceRead:
    def test_get(self, clusters):
        cluster = clusters[0]
        assert ClusterStateService.get(cluster.id, "switch").value is False
        ClusterStateService.mark(cluster.id, "usage", 60)
        assert ClusterStateService.get(cluster.id, "usage").value == 60
        assert ClusterStateService.get(clusters[1].id, "usage").value is None

    def test_get_strict_errors(self, clusters, monkeypatch):
        with pytest.raises(ClusterStateException):
            ClusterStateService.get(-1, "switch")
        with pytest.raises(ClusterStateException):
            ClusterStateService.get(clusters[0].id, "not_declared")
        monkeypatch.setattr(DemoUsageField, "batch_get", raise_read_error)
        with pytest.raises(RuntimeError):
            ClusterStateService.get(clusters[0].id, "usage")

    def test_get_states(self, clusters, bk_biz_id):
        cluster = clusters[0]
        ClusterStateService.mark(cluster.id, "switch", True)
        states = ClusterStateService.get_states(cluster.id)
        assert set(states) == {"phase", "status", "switch", "level", "usage", "note"}
        assert states["switch"].value is True

        states = ClusterStateService.get_states(cluster.id, keys=["switch", "not_declared"])
        assert set(states) == {"switch"}

        redis_cluster = create_cluster(ClusterType.TendisPredixyTendisplusCluster.value, bk_biz_id)
        assert ClusterStateService.get_states(redis_cluster.id) == {}
        with pytest.raises(ClusterStateException):
            ClusterStateService.get_states(-1)

    def test_get_states_raises_on_read_error(self, clusters, monkeypatch):
        monkeypatch.setattr(DemoUsageField, "batch_get", raise_read_error)
        with pytest.raises(RuntimeError):
            ClusterStateService.get_states(clusters[0].id)
        assert set(ClusterStateService.get_states(clusters[0].id, keys=["switch"])) == {"switch"}

    def test_batch_get_strict(self, clusters, monkeypatch):
        ids = [cluster.id for cluster in clusters]
        monkeypatch.setattr(DemoUsageField, "batch_get", raise_read_error)
        states = ClusterStateService.batch_get(ids)
        assert set(states) == set(ids)
        assert all("usage" not in item and "switch" in item for item in states.values())
        # batch_get 惰性执行，取结果时才读取
        with pytest.raises(RuntimeError):
            dict(ClusterStateService.batch_get(ids, strict=True))


def filter_ids(clusters, cluster_types=None, **lookups) -> Set[int]:
    cluster_ids = [cluster.id for cluster in clusters]
    return set(ClusterStateService.batch_get(cluster_ids, cluster_types=cluster_types).filter(**lookups).cluster_ids())


class TestServiceFilter:
    def test_filter_accepts_typed_and_raw_values(self, clusters):
        ClusterStateService.mark(clusters[0].id, "switch", True)
        ClusterStateService.mark(clusters[1].id, "usage", 90)
        for value in [True, "true"]:
            assert filter_ids(clusters, switch=value) == {clusters[0].id}
        for value in [80, "80"]:
            assert filter_ids(clusters, usage__gte=value) == {clusters[1].id}
        assert filter_ids(clusters, switch__in=[True, False]) == {cluster.id for cluster in clusters}

    def test_filter_across_cluster_types(self, clusters, bk_biz_id):
        single = create_cluster(ClusterType.TenDBSingle.value, bk_biz_id)
        all_clusters = [*clusters, single]
        # TenDBSingle 未声明 switch，不命中
        assert filter_ids(all_clusters, switch=False) == {c.id for c in clusters}
        assert filter_ids(all_clusters, phase="online") == {c.id for c in all_clusters}
        # 范围内只有 TenDBSingle 时：按传入的 cluster_types 解释字段则不命中，按范围内的集群类型解释则报错
        cluster_types = [ClusterType.TenDBHA.value, ClusterType.TenDBSingle.value]
        assert filter_ids([single], cluster_types=cluster_types, switch=True) == set()
        with pytest.raises(ClusterStateException):
            filter_ids([single], switch=True)

    def test_filter_invalid(self, clusters):
        for lookups in [
            {"not_declared": 1},
            {"level": "low"},
            {"switch__gte": 1},
            {"switch": "maybe"},
            {"switch__in": []},
            {"usage__gte": [1, 2]},
        ]:
            with pytest.raises(ClusterStateException):
                filter_ids(clusters, **lookups)

    def test_chain_filter_and_read(self, clusters):
        ClusterStateService.mark(clusters[0].id, "switch", True)
        ClusterStateService.mark(clusters[1].id, "switch", True)
        ClusterStateService.mark(clusters[0].id, "usage", 90)
        ids = [cluster.id for cluster in clusters]

        states = ClusterStateService.batch_get(ids, keys=["switch"]).filter(switch=True).filter(usage__gte=80)
        assert set(states) == {clusters[0].id}
        assert set(states[clusters[0].id]) == {"switch"}
        # filter 返回新对象，不影响原对象
        base = ClusterStateService.batch_get(ids)
        assert set(base.filter(switch=True).cluster_ids()) == {clusters[0].id, clusters[1].id}
        assert set(base) == set(ids)

        queryset = ClusterStateService.batch_get(Cluster.objects.filter(id__in=ids)).filter(switch=False).queryset()
        assert set(queryset.values_list("id", flat=True)) == {clusters[2].id}

    def test_filter_empty_scope(self, clusters):
        assert ClusterStateService.batch_get([]).filter(switch=True).cluster_ids() == []
        assert dict(ClusterStateService.batch_get([])) == {}

    def test_batch_get_rejects_non_cluster_queryset(self, clusters):
        with pytest.raises(ClusterStateException, match="Machine"):
            ClusterStateService.batch_get(Machine.objects.all())

    def test_same_conditions_merged_into_one_branch(self, clusters, bk_biz_id):
        single = create_cluster(ClusterType.TenDBSingle.value, bk_biz_id, phase="offline")
        scope = Cluster.objects.filter(bk_biz_id=bk_biz_id)
        one = ClusterStateService.batch_get(scope).filter(phase__in=["online", "offline"]).queryset()
        three = ClusterStateService.batch_get(scope).filter(phase="offline", status="normal", phase__in=["offline"])
        # TenDBHA 与 TenDBSingle 共用 CommonClusterStateSchema 的字段实例，条件相同时合并为一个分支，没有 OR
        for queryset in [one, three.queryset()]:
            sql = str(queryset.query)
            assert " OR " not in sql and sql.count("`bk_biz_id` =") == 1
        assert set(one.values_list("id", flat=True)) == {*[c.id for c in clusters], single.id}
        assert three.cluster_ids() == [single.id]

    def test_different_fields_or_once(self, clusters, bk_biz_id, monkeypatch):
        class SingleSchema(CommonClusterStateSchema):
            phase = PhaseField()

        monkeypatch.setitem(registry._schema_registry, ClusterType.TenDBSingle.value, SingleSchema)
        single = create_cluster(ClusterType.TenDBSingle.value, bk_biz_id, phase="offline")
        states = ClusterStateService.batch_get(Cluster.objects.filter(bk_biz_id=bk_biz_id))
        two = states.filter(phase__in=["online", "offline"], status="normal")
        # 字段实例不同时各自一个分支，最后 OR 合并一次，范围条件按分支数出现，不随条件数翻倍
        assert str(two.queryset().query).count("`bk_biz_id` =") == 2
        assert set(two.cluster_ids()) == {*[c.id for c in clusters], single.id}

    def test_filter_must_not_join(self, clusters, monkeypatch):
        class JoinPhaseField(PhaseField):
            def filter(self, queryset, op, values):
                return queryset.filter(storageinstance__status="running")

        class SubqueryPhaseField(PhaseField):
            def filter(self, queryset, op, values):
                return queryset.filter(id__in=Cluster.objects.filter(storageinstance__status="running").values("id"))

        for field, ok in [(JoinPhaseField(), False), (SubqueryPhaseField(), True)]:
            schema = type("JoinSchema", (DemoSchema,), {"phase": field})
            monkeypatch.setitem(registry._schema_registry, ClusterType.TenDBHA.value, schema)
            if ok:
                assert filter_ids(clusters, phase="online") == set()
            else:
                with pytest.raises(ClusterStateException, match="id__in"):
                    filter_ids(clusters, phase="online")

    def test_filter_must_return_cluster_queryset(self, clusters, monkeypatch):
        class ReturnsQField(PhaseField):
            def filter(self, queryset, op, values):
                return Q(phase__in=values)

        class BadSchema(DemoSchema):
            phase = ReturnsQField()

        monkeypatch.setitem(registry._schema_registry, ClusterType.TenDBHA.value, BadSchema)
        with pytest.raises(ClusterStateException, match="phase"):
            filter_ids(clusters, phase="online")


class DemoScoreField(NativeStateField):
    """不覆盖 filter 的 Native 字段，在内存中过滤；取值来自 scores，未登记的集群为未采集"""

    name = "demo score"
    value_type = StateValueType.NUMBER.value
    filterable = True
    memory_filter = True

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.scores: Dict[int, int] = {}
        self.read_calls: List[List[int]] = []

    def batch_get(self, cluster_ids):
        self.read_calls.append(sorted(cluster_ids))
        return {cluster_id: self.make_state(self.scores.get(cluster_id)) for cluster_id in cluster_ids}


class DemoTagsField(NativeStateField):
    """在内存中过滤的 MULTI 字段"""

    name = "demo tags"
    value_type = StateValueType.MULTI.value
    default_value = []
    choices = [("a", "a"), ("b", "b"), ("c", "c")]
    filterable = True
    memory_filter = True

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.tags: Dict[int, List[str]] = {}

    def batch_get(self, cluster_ids):
        return {cluster_id: self.make_state(self.tags.get(cluster_id, [])) for cluster_id in cluster_ids}


class MemorySchema(DemoSchema):
    score = DemoScoreField()
    tags = DemoTagsField()


@pytest.fixture
def memory_clusters(monkeypatch, bk_biz_id):
    schemas = {**registry.get_registered_schemas(), ClusterType.TenDBHA.value: MemorySchema}
    monkeypatch.setattr(registry, "_schema_registry", schemas)
    monkeypatch.setattr(registry, "_schema_conflicts", [])
    MemorySchema.score.scores, MemorySchema.score.read_calls, MemorySchema.tags.tags = {}, [], {}
    return [create_cluster(ClusterType.TenDBHA.value, bk_biz_id) for _ in range(3)]


class TestMemoryFilter:
    def test_memory_filter_flag(self):
        assert MemorySchema.score.memory_filter and MemorySchema.score.check() == []
        # Stored 字段固定为 False，SQL 过滤的 Native 字段显式声明 False
        assert not DemoSchema.switch.memory_filter
        assert not DemoSchema.phase.memory_filter
        assert MemorySchema.score.to_schema()["memory_filter"] is True
        assert DemoSchema.switch.to_schema()["memory_filter"] is False
        # 不可过滤的字段不对外声明内存过滤
        assert DemoSchema.level.to_schema()["memory_filter"] is False

    def test_memory_filter_must_be_declared(self):
        class Undeclared(NativeStateField):
            value_type = StateValueType.BOOL.value
            filterable = True

        class SQLFilter(Undeclared):
            def filter(self, queryset, op, values):
                return queryset.filter(phase__in=values)

        # 可过滤却未声明、声明 False 却使用默认的内存过滤，实例化（Schema 定义）时报错
        for field_cls, kwargs, keyword in [
            (Undeclared, {}, "must declare memory_filter"),
            (SQLFilter, {}, "must declare memory_filter"),
            (Undeclared, {"memory_filter": False}, "requires overriding filter"),
            (NativeStateField, {"filterable": True}, "must declare memory_filter"),
        ]:
            with pytest.raises(TypeError, match=keyword):
                field_cls(**kwargs)
        assert Undeclared(memory_filter=True).memory_filter is True
        assert SQLFilter(memory_filter=False).memory_filter is False
        # 不可过滤的字段不需要声明
        assert Undeclared(filterable=False).memory_filter is None

    def test_number(self, memory_clusters):
        c0, c1, c2 = memory_clusters
        MemorySchema.score.scores = {c0.id: 50, c1.id: 90}
        assert filter_ids(memory_clusters, score__gte=60) == {c1.id}
        assert filter_ids(memory_clusters, score__lte="60") == {c0.id}
        assert filter_ids(memory_clusters, score=90) == {c1.id}
        # 未采集（None）不命中任何条件
        assert filter_ids(memory_clusters, score__in=[50, 90]) == {c0.id, c1.id}

    def test_multi(self, memory_clusters):
        c0, c1, c2 = memory_clusters
        MemorySchema.tags.tags = {c0.id: ["a", "b"], c1.id: ["c"]}
        assert filter_ids(memory_clusters, tags="a") == {c0.id}
        assert filter_ids(memory_clusters, tags__in=["b", "c"]) == {c0.id, c1.id}
        with pytest.raises(ClusterStateException):
            filter_ids(memory_clusters, tags="x")

    def test_memory_filter_runs_after_sql(self, memory_clusters):
        c0, c1, c2 = memory_clusters
        ClusterStateService.mark(c0.id, "switch", True)
        ClusterStateService.mark(c1.id, "switch", True)
        MemorySchema.score.scores = {cluster.id: 90 for cluster in memory_clusters}
        # 内存过滤的条件写在前面，也在 SQL 条件之后执行，只读取 SQL 过滤后剩下的集群
        assert filter_ids(memory_clusters, score__gte=60, switch=True) == {c0.id, c1.id}
        assert MemorySchema.score.read_calls == [sorted([c0.id, c1.id])]

    def test_lazy_and_cached(self, memory_clusters):
        MemorySchema.score.scores = {memory_clusters[0].id: 90}
        states = ClusterStateService.batch_get([cluster.id for cluster in memory_clusters]).filter(score__gte=60)
        assert MemorySchema.score.read_calls == []
        assert states.cluster_ids() == [memory_clusters[0].id]
        assert states.cluster_ids() == [memory_clusters[0].id]
        assert len(MemorySchema.score.read_calls) == 1

    def test_validate_before_reading(self, memory_clusters):
        with pytest.raises(ClusterStateException):
            filter_ids(memory_clusters, score__gte=60, switch="maybe")
        assert MemorySchema.score.read_calls == []

    def test_list_filter(self, memory_clusters):
        c0, c1, c2 = memory_clusters
        MemorySchema.score.scores = {c0.id: 50, c1.id: 90}
        queryset = Cluster.objects.filter(id__in=[cluster.id for cluster in memory_clusters])
        filtered = filter_by_states(queryset, [ClusterType.TenDBHA.value], {"state__score__gte": "60"})
        assert set(filtered.values_list("id", flat=True)) == {c1.id}
        with pytest.raises(ValidationError):
            filter_by_states(queryset, [ClusterType.TenDBHA.value], {"state__score__gte": "60,70"})


class TestChecks:
    def test_registered_schemas_pass(self):
        assert check_cluster_state_schemas() == []

    def test_field_declaration_errors(self):
        class MultiStored(StoredStateField):
            value_type = StateValueType.MULTI.value
            choices = [("a", "a")]

        class TooLongChoice(StoredStateField):
            value_type = StateValueType.ENUM.value
            choices = [("a" * 257, "a")]

        class NativeWithoutBatchGet(NativeStateField):
            value_type = StateValueType.BOOL.value

        class NotDataclassExtra(StoredStateField):
            value_type = StateValueType.BOOL.value
            extra_class = dict

        class EnumWithoutChoices(StoredStateField):
            value_type = StateValueType.ENUM.value

        class FilterableWithoutFilter(StateField):
            value_type = StateValueType.BOOL.value
            filterable = True

        class BadDrillDown(NativeStateField):
            value_type = StateValueType.BOOL.value
            drilldown_type = "UNKNOWN"

        class DrillDownWithoutDetail(NativeStateField):
            value_type = StateValueType.BOOL.value
            drilldown_type = DrillDownType.TICKET_LIST.value

        for field_cls, keyword in [
            (MultiStored, "multi"),
            (TooLongChoice, "exceed"),
            (NativeWithoutBatchGet, "batch_get"),
            (NotDataclassExtra, "dataclass"),
            (EnumWithoutChoices, "choices"),
            (FilterableWithoutFilter, "must implement filter"),
            (BadDrillDown, "invalid drilldown_type"),
            (DrillDownWithoutDetail, "get_detail"),
        ]:
            state_field = field_cls()
            state_field.key = "demo"
            assert any(keyword in error for error in state_field.check()), field_cls.__name__

    def test_duplicated_registration(self, monkeypatch):
        monkeypatch.setattr(registry, "_schema_registry", {})
        monkeypatch.setattr(registry, "_schema_conflicts", [])
        monkeypatch.setattr(registry, "_discovered", True)

        @register_state_schema(cluster_types=["demo_type"])
        class FirstSchema(ClusterStateSchema):
            pass

        @register_state_schema(cluster_types=["demo_type"])
        class SecondSchema(ClusterStateSchema):
            pass

        errors = check_cluster_state_schemas()
        assert [error.id for error in errors] == ["cluster_state.E001"]
        assert registry.get_schema("demo_type") is FirstSchema
