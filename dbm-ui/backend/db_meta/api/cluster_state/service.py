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
import logging
from collections import defaultdict
from collections.abc import Mapping
from functools import reduce
from operator import or_
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from django.db import transaction
from django.db.models import QuerySet
from django.db.models.sql.datastructures import Join
from django.utils.translation import gettext as _

from backend.db_meta.api.cluster_state.fields.base import StateField
from backend.db_meta.api.cluster_state.registry import get_schema
from backend.db_meta.api.cluster_state.values import StateDetail, StateValue
from backend.db_meta.enums import StateFilterOperator
from backend.db_meta.exceptions import ClusterStateException
from backend.db_meta.models import Cluster, ClusterState

logger = logging.getLogger("root")

# 过滤条件：(key, op, values)
StateFilter = Tuple[str, str, List[Any]]


def split_lookup(lookup: str) -> Tuple[str, str]:
    """{key} / {key}__in / {key}__gte / {key}__lte -> (key, op)，不带后缀为等值过滤，按 IN 处理"""
    for op in StateFilterOperator.get_values():
        suffix = f"__{op}"
        if lookup.endswith(suffix):
            return lookup[: -len(suffix)], op
    return lookup, StateFilterOperator.IN.value


def to_filter_values(value: Any) -> List[Any]:
    """lookup 的值转为取值列表：列表、元组、集合逐个展开，其余视为单个取值"""
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


class ClusterStateSet(Mapping):
    """
    ClusterStateService.batch_get 的返回值：{cluster_id: {key: StateValue}} 的惰性映射，用法参考 QuerySet。
    - filter(**lookups)：追加过滤条件，返回新对象，不查询。lookup 写法同 ORM：dbha=False、capacity__gte=80、
      running_ticket__in=[1, 2]；多个条件之间、多次 filter 之间为 AND
    - queryset() / cluster_ids()：只执行过滤，不读取状态；列表分页用 queryset()，分页后再读取当前页
    - 按映射取值（[]、get、items、遍历、len）：执行过滤后读取 keys 指定的字段，结果缓存
    过滤条件和读取都在第一次取结果时执行，字段未声明、取值不合法等错误也在此时抛出。
    能写成 SQL 的条件合并为一次查询，在内存中过滤的条件排在其后，只读取 SQL 过滤后剩下的集群
    """

    def __init__(
        self,
        scope: QuerySet[Cluster],
        keys: Optional[Iterable[str]] = None,
        strict: bool = False,
        cluster_types: Optional[Iterable[str]] = None,
        filters: Tuple[StateFilter, ...] = (),
    ) -> None:
        self._scope = scope
        self._keys = list(keys) if keys is not None else None
        self._strict = strict
        self._cluster_types = list(cluster_types) if cluster_types is not None else None
        self._filters = filters
        self._filtered: Optional[QuerySet[Cluster]] = None
        self._result: Optional[Dict[int, Dict[str, StateValue]]] = None

    def filter(self, **lookups: Any) -> "ClusterStateSet":
        """
        追加状态过滤条件，返回新对象，不查询、不影响原对象
        @param lookups: {key}[__in|__gte|__lte]=过滤值，key 为状态字段 key（不是 Cluster 模型字段）。
            不带后缀为等值过滤，按 in 处理：dbha=False、running_ticket__in=[1, 2]、capacity__gte=80；
            过滤值可以是原始值（True / 80）或接口参数里的字符串（"true" / "80"），多个条件之间为 AND
        """
        filters = tuple((*split_lookup(lookup), to_filter_values(value)) for lookup, value in lookups.items())
        return ClusterStateSet(
            self._scope,
            keys=self._keys,
            strict=self._strict,
            cluster_types=self._cluster_types,
            filters=self._filters + filters,
        )

    def queryset(self) -> QuerySet[Cluster]:
        """过滤后的 Cluster queryset，不读取状态"""
        if self._filtered is None:
            self._filtered = ClusterStateService._apply_filters(self._scope, self._filters, self._cluster_types)
        return self._filtered

    def cluster_ids(self) -> List[int]:
        """过滤后的集群 ID，不读取状态"""
        return list(self.queryset().order_by().values_list("id", flat=True).distinct())

    def _fetch(self) -> Dict[int, Dict[str, StateValue]]:
        if self._result is None:
            cluster_types = dict(self.queryset().order_by().values_list("id", "cluster_type").distinct())
            self._result = ClusterStateService._batch_get_by_type(cluster_types, self._keys, strict=self._strict)
        return self._result

    def __getitem__(self, cluster_id: int) -> Dict[str, StateValue]:
        return self._fetch()[cluster_id]

    def __iter__(self) -> Iterator[int]:
        return iter(self._fetch())

    def __len__(self) -> int:
        return len(self._fetch())

    def __repr__(self) -> str:
        return f"<ClusterStateSet filters={list(self._filters)} keys={self._keys}>"


class ClusterStateService:
    """
    集群状态的统一入口，业务代码读、写、过滤集群状态都通过本类，不需要关心状态存在哪里。
    Service 按集群的 cluster_type 找到 Schema 中声明的字段再交给字段执行，并负责：
    校验该集群类型声明了这个字段、多种集群类型按类型分组、过滤取值的校验与归一化、批量写的事务。

    读取与过滤（返回 StateValue，判断用 .value，不要用 .display）：
    - batch_get(clusters, keys=None, strict=False)：一批集群（ID 列表或 Cluster queryset），返回惰性的
      ClusterStateSet，可链式过滤：batch_get(ids).filter(dbha=False).filter(capacity__gte=80)；
      查询次数与集群数无关。默认单个字段读取失败只记日志（列表展示用），用于业务判断时传 strict=True。
      在内存中过滤的字段（schema 中 memory_filter 为 true）会读取范围内全部集群，调用方需限定范围
    - get(cluster_id, key)：单个集群单个字段
    - get_states(cluster_id, keys=None)：单个集群的多个或全部字段
    写入：
    - mark / unmark：单个集群；bulk_mark / bulk_unmark：同一字段批量写入，任一失败整体回滚
    生命周期：
    - clear：集群下架时调用；clear_orphans：周期任务兜底清理

    多个集群请用 batch_get / bulk_mark 一次处理，不要在循环里逐个调用 get / mark。
    异常统一为 ClusterStateException：集群不存在、集群类型未声明字段、取值或 extra 不合法、字段不支持写入等。
    """

    @classmethod
    def get_field(cls, cluster_type: str, key: str) -> StateField:
        """
        获取集群类型下声明的字段，未声明时抛出 ClusterStateException
        @param cluster_type: 集群类型，ClusterType 的值
        @param key: 状态字段 key，用字段类常量，如 CapacityField.key
        """
        schema = get_schema(cluster_type)
        state_field = schema.get_field(key) if schema else None
        if state_field is None:
            raise ClusterStateException(message=_("集群类型 {} 未声明状态字段 {}").format(cluster_type, key))
        return state_field

    @classmethod
    def get_fields(cls, cluster_type: str) -> Dict[str, StateField]:
        """
        获取集群类型下声明的全部字段，未注册 Schema 时返回空
        @param cluster_type: 集群类型，ClusterType 的值
        @return: {key: StateField}
        """
        schema = get_schema(cluster_type)
        return schema.get_fields() if schema else {}

    @classmethod
    def mark(cls, cluster_id: int, key: str, value: Any, extra: Any = None, operator: str = "") -> None:
        """
        写入单个集群的状态，幂等；取值等于默认值时等同 unmark
        @param cluster_id: 集群 ID
        @param key: 状态字段 key，用字段类常量，如 CapacityField.key
        @param value: 取值，按字段的 value_type 校验，"true" / "80" 这样的字符串也可以
        @param extra: 随取值写入的附带信息，结构由字段约定；Stored 字段为 extra_class 实例或同结构的 dict
        @param operator: 操作人，用于审计
        """
        cluster = cls._get_cluster(cluster_id)
        cls.get_field(cluster.cluster_type, key).mark(cluster, value, extra=extra, operator=operator)

    @classmethod
    def unmark(cls, cluster_id: int, key: str, operator: str = "") -> None:
        """
        清除单个集群的状态，恢复为默认值（没有默认值时为未采集）
        @param cluster_id: 集群 ID
        @param key: 状态字段 key
        @param operator: 操作人，用于审计
        """
        cluster = cls._get_cluster(cluster_id)
        cls.get_field(cluster.cluster_type, key).unmark(cluster, operator=operator)

    @classmethod
    @transaction.atomic
    def bulk_mark(cls, key: str, values: Dict[int, Tuple[Any, Any]], operator: str = "") -> None:
        """
        批量写入同一个字段，任一失败整体回滚。按集群类型分组后交给字段的 bulk_mark，Stored 字段每组只有固定几条 SQL
        @param key: 状态字段 key
        @param values: {cluster_id: (value, extra)}，value / extra 的含义同 mark，没有 extra 时传 None
        @param operator: 操作人，用于审计
        """
        for state_field, clusters in cls._group_by_field(key, values.keys()):
            state_field.bulk_mark(clusters, values, operator=operator)

    @classmethod
    @transaction.atomic
    def bulk_unmark(cls, key: str, cluster_ids: Iterable[int], operator: str = "") -> None:
        """
        批量清除同一个字段，任一失败整体回滚
        @param key: 状态字段 key
        @param cluster_ids: 要清除的集群 ID
        @param operator: 操作人，用于审计
        """
        for state_field, clusters in cls._group_by_field(key, cluster_ids):
            state_field.bulk_unmark(clusters, operator=operator)

    @classmethod
    def get(cls, cluster_id: int, key: str) -> StateValue:
        """
        读取单个集群的单个字段；集群不存在、字段未声明或读取失败时抛出异常
        @param cluster_id: 集群 ID
        @param key: 状态字段 key
        """
        cluster = cls._get_cluster(cluster_id)
        return cls.get_field(cluster.cluster_type, key).batch_get([cluster.id])[cluster.id]

    @classmethod
    def get_states(cls, cluster_id: int, keys: Optional[Iterable[str]] = None) -> Dict[str, StateValue]:
        """
        读取单个集群的状态合集；字段读取失败时抛出异常
        @param cluster_id: 集群 ID
        @param keys: 要读取的字段 key，为空时读取该集群类型声明的全部字段；每个字段至少一次查询，
            只关心少数字段时请传入，未声明的 key 不返回
        @return: {key: StateValue}
        """
        cluster = cls._get_cluster(cluster_id)
        return cls._batch_get_by_type({cluster.id: cluster.cluster_type}, keys, strict=True).get(cluster.id, {})

    @classmethod
    def batch_get(
        cls,
        clusters: Union[Iterable[int], QuerySet[Cluster]],
        keys: Optional[Iterable[str]] = None,
        strict: bool = False,
        cluster_types: Optional[Iterable[str]] = None,
    ) -> ClusterStateSet:
        """
        批量读取集群状态，返回惰性的 ClusterStateSet：按 {cluster_id: {key: StateValue}} 取值，或继续 filter 过滤。
        查询次数与集群数无关，读取和过滤都在第一次取结果时执行
        @param clusters: 集群范围，集群 ID 列表或 Cluster queryset（其他模型的 queryset 直接报错）。
            有在内存中过滤的条件时会读取范围内的全部集群，调用方需限定范围
        @param keys: 取值时读取的字段 key，为空时读取全部字段；只影响读取，不影响过滤
        @param strict: 为 False 时单个字段读取失败只记日志、结果中缺少该 key（列表展示用）；
            用于业务判断时传 True，读取失败直接抛出异常。过滤时读取失败总是抛出异常
        @param cluster_types: 过滤时按哪些集群类型解释字段，不传时从 clusters 中读取。列表接口传入页面的集群类型，
            范围内暂时没有某类集群时，过滤参数的校验结果也保持一致
        """
        if isinstance(clusters, QuerySet):
            if not issubclass(clusters.model, Cluster):
                raise ClusterStateException(
                    message=_("batch_get 只接受 Cluster 的 queryset，当前为 {}").format(clusters.model.__name__)
                )
            scope = clusters
        else:
            scope = Cluster.objects.filter(id__in=list(clusters))
        return ClusterStateSet(scope, keys=keys, strict=strict, cluster_types=cluster_types)

    @classmethod
    def fill_states(cls, clusters: List[Dict[str, Any]]) -> None:
        """
        为列表接口的每一行集群挂载 states 字段，供前端直接渲染状态列，只包含取值，不包含下钻内容。
        @param clusters: 列表接口序列化后的集群信息（当前页），取其中的 id、cluster_type，原地写入 states；
            未注册 Schema 的集群不挂载
        """
        cluster_map = {cluster["id"]: cluster for cluster in clusters}
        cluster_types = {cluster["id"]: cluster["cluster_type"] for cluster in clusters}
        for cluster_id, states in cls._batch_get_by_type(cluster_types).items():
            cluster_map[cluster_id]["states"] = {key: state.to_dict() for key, state in states.items()}

    @classmethod
    def get_detail(cls, cluster: Cluster, key: str) -> Optional[StateDetail]:
        """
        单个集群单个字段的下钻内容，前端点击单元格时调用
        @param cluster: 被点击的集群
        @param key: 状态字段 key
        @return: 下钻内容，字段不提供详情时为 None
        """
        state_field = cls.get_field(cluster.cluster_type, key)
        state = state_field.batch_get([cluster.id])[cluster.id]
        return state_field.get_detail(cluster, state)

    @classmethod
    def clear(cls, cluster_id: int) -> None:
        """
        集群下架时删除其在 ClusterState 中的全部状态行；Native 字段的原表数据由各自的下架逻辑处理
        @param cluster_id: 下架的集群 ID
        """
        ClusterState.objects.filter(cluster_id=cluster_id).delete()

    @classmethod
    def clear_orphans(cls, batch_size: int = 1000) -> int:
        """
        删除集群已不存在的状态行，由周期任务调用
        @param batch_size: 每批删除的集群数
        @return: 删除的集群数
        """
        state_cluster_ids = set(ClusterState.objects.values_list("cluster_id", flat=True).distinct())
        orphan_ids = sorted(state_cluster_ids - set(Cluster.objects.values_list("id", flat=True)))
        for index in range(0, len(orphan_ids), batch_size):
            ClusterState.objects.filter(cluster_id__in=orphan_ids[index : index + batch_size]).delete()
        return len(orphan_ids)

    @classmethod
    def _batch_get_by_type(
        cls, cluster_types: Dict[int, str], keys: Optional[Iterable[str]] = None, strict: bool = False
    ) -> Dict[int, Dict[str, StateValue]]:
        """
        按集群类型分组，每个字段对同类型的一组集群调用一次 batch_get。
        cluster_types 为 {cluster_id: cluster_type}，返回 {cluster_id: {key: StateValue}}；strict 含义见 batch_get
        """
        keys = set(keys) if keys is not None else None
        ids_by_type: Dict[str, List[int]] = defaultdict(list)
        for cluster_id, cluster_type in cluster_types.items():
            ids_by_type[cluster_type].append(cluster_id)

        result: Dict[int, Dict[str, StateValue]] = {}
        for cluster_type, cluster_ids in ids_by_type.items():
            state_fields = cls.get_fields(cluster_type)
            if not state_fields:
                continue
            for cluster_id in cluster_ids:
                result[cluster_id] = {}
            for key, state_field in state_fields.items():
                if keys is not None and key not in keys:
                    continue
                try:
                    states = state_field.batch_get(cluster_ids)
                except Exception:  # pylint: disable=broad-except
                    if strict:
                        raise
                    # 单个字段读取失败不影响集群列表，只缺少该字段
                    logger.exception("cluster state %s batch get failed, cluster_type=%s", key, cluster_type)
                    continue
                for cluster_id, state in states.items():
                    result[cluster_id][key] = state
        return result

    @classmethod
    def _apply_filters(
        cls,
        scope: QuerySet[Cluster],
        filters: Tuple[StateFilter, ...],
        cluster_types: Optional[Iterable[str]] = None,
    ) -> QuerySet[Cluster]:
        """
        在 scope 上按过滤条件筛选，返回过滤后的 queryset。
        每种集群类型各自链式执行：key 由该类型声明的字段解释，字段在上一个条件过滤后的 queryset 上继续过滤，
        SQL 条件在前只叠加不查询，内存过滤的条件在后，只读取剩下的集群；未声明某个 key 的集群类型不命中。
        条件全部相同（同一批字段实例、同样的取值）且不含内存过滤的集群类型合并为一个分支，用 cluster_type IN 过滤；
        最后把各分支 OR 合并一次。常见情况下只有一个分支，没有 OR，MySQL 可以对 IN 子查询做 semijoin
        """
        if not filters:
            return scope
        if cluster_types is None:
            cluster_types = scope.order_by().values_list("cluster_type", flat=True).distinct()
        cluster_types = list(dict.fromkeys(cluster_types))
        if not cluster_types:
            return scope.none()

        results = []
        for branch_types, plans in cls._merge_branches(cls._plan_filters(cluster_types, filters)):
            queryset = scope.filter(cluster_type__in=branch_types)
            for state_field, op, cleaned_values in plans:
                queryset = cls._call_filter(state_field, queryset, op, cleaned_values)
            results.append(queryset)
        return reduce(or_, results) if results else scope.none()

    @classmethod
    def _merge_branches(
        cls, type_plans: Dict[str, List[Tuple[StateField, str, List[Any]]]]
    ) -> List[Tuple[List[str], List[Tuple[StateField, str, List[Any]]]]]:
        """
        条件全部相同的集群类型合并为一个分支，返回 [(cluster_types, plans)]。
        继承同一个 Schema 父类的集群类型共用字段实例，过滤条件相同时合并；含内存过滤的不合并，
        因为字段的 batch_get 约定每次只读取同一集群类型
        """
        branches: Dict[Tuple[Any, ...], Tuple[List[str], List[Tuple[StateField, str, List[Any]]]]] = {}
        for cluster_type, plans in type_plans.items():
            if any(state_field.memory_filter for state_field, _op, _values in plans):
                signature: Tuple[Any, ...] = (cluster_type,)
            else:
                signature = tuple((id(state_field), op, tuple(values)) for state_field, op, values in plans)
            branches.setdefault(signature, ([], plans))[0].append(cluster_type)
        return list(branches.values())

    @classmethod
    def _call_filter(
        cls, state_field: StateField, queryset: QuerySet[Cluster], op: str, values: List[Any]
    ) -> QuerySet[Cluster]:
        """调用字段的 filter 并校验返回值：必须是在 queryset 上过滤的 Cluster queryset，且不能新增 join"""
        joins = cls._count_joins(queryset)
        filtered = state_field.filter(queryset, op, values)
        if not isinstance(filtered, QuerySet) or not issubclass(filtered.model, Cluster):
            raise ClusterStateException(
                message=_("状态字段 {} 的 filter 必须返回在 queryset 上过滤后的 Cluster queryset").format(state_field.key)
            )
        if cls._count_joins(filtered) > joins:
            raise ClusterStateException(
                message=_(
                    "状态字段 {} 的 filter 关联了其他表，join 会放大行数、产生重复集群，"
                    '请改写为 queryset.filter(id__in=XXX.objects.filter(...).values("cluster_id"))'
                ).format(state_field.key)
            )
        return filtered

    @staticmethod
    def _count_joins(queryset: QuerySet[Cluster]) -> int:
        """queryset 中 join 的表数，子查询内部的 join 不计入"""
        return sum(isinstance(alias, Join) for alias in queryset.query.alias_map.values())

    @classmethod
    def _plan_filters(
        cls, cluster_types: List[str], filters: Tuple[StateFilter, ...]
    ) -> Dict[str, List[Tuple[StateField, str, List[Any]]]]:
        """
        校验全部过滤条件并按集群类型排好执行顺序，返回 {cluster_type: [(state_field, op, cleaned_values)]}，
        未声明其中某个 key 的集群类型不出现在结果中。先校验完再执行，避免内存过滤读到一半才发现参数错误；
        内存过滤的条件排在 SQL 条件之后。所有集群类型都未声明、字段不可过滤或取值不合法时抛出 ClusterStateException
        """
        type_plans: Dict[str, Optional[List[Tuple[StateField, str, List[Any]]]]] = {
            cluster_type: [] for cluster_type in cluster_types
        }
        for key, op, values in filters:
            declared = False
            for cluster_type in cluster_types:
                schema = get_schema(cluster_type)
                state_field = schema.get_field(key) if schema else None
                if state_field is None:
                    type_plans[cluster_type] = None
                    continue
                if not state_field.filterable:
                    raise ClusterStateException(message=_("状态字段 {} 不支持过滤").format(key))
                cleaned_values = state_field.clean_filter_values(op, values)
                declared = True
                if type_plans[cluster_type] is not None:
                    type_plans[cluster_type].append((state_field, op, cleaned_values))
            if not declared:
                raise ClusterStateException(message=_("集群类型 {} 未声明状态字段 {}").format(cluster_types, key))
        return {
            cluster_type: sorted(plans, key=lambda plan: plan[0].memory_filter)
            for cluster_type, plans in type_plans.items()
            if plans is not None
        }

    @classmethod
    def _group_by_field(cls, key: str, cluster_ids: Iterable[int]) -> List[Tuple[StateField, List[Cluster]]]:
        """按集群类型分组并取出各自声明的字段；集群不存在或类型未声明该字段时抛出 ClusterStateException"""
        cluster_ids = set(cluster_ids)
        clusters = list(Cluster.objects.filter(id__in=cluster_ids))
        missing = cluster_ids - {cluster.id for cluster in clusters}
        if missing:
            raise ClusterStateException(message=_("集群 {} 不存在").format(sorted(missing)))

        clusters_by_type: Dict[str, List[Cluster]] = defaultdict(list)
        for cluster in clusters:
            clusters_by_type[cluster.cluster_type].append(cluster)
        return [
            (cls.get_field(cluster_type, key), type_clusters)
            for cluster_type, type_clusters in clusters_by_type.items()
        ]

    @classmethod
    def _get_cluster(cls, cluster_id: int) -> Cluster:
        """获取集群，不存在时抛出 ClusterStateException"""
        try:
            return Cluster.objects.get(id=cluster_id)
        except Cluster.DoesNotExist:
            raise ClusterStateException(message=_("集群 {} 不存在").format(cluster_id))
