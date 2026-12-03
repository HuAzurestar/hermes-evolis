"""Load v1 workflow templates without starting a Run or loading providers."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re

from ruamel.yaml import YAML
from ruamel.yaml.constructor import ConstructorError, SafeConstructor
from ruamel.yaml.error import YAMLError


SCHEMA_V1 = 'evolis.workflow/v1'


class WorkflowLoadError(ValueError):
    """An invalid workflow or task card, with its source and field in the message."""


class WorkflowNotFoundError(WorkflowLoadError):
    """The requested entry file is absent (not a broken Task reference)."""


@dataclass(frozen=True)
class CapabilityRegistry:
    """Already-registered callables, separated by capability kind."""

    tools: Mapping[str, Callable]
    acceptance: Mapping[str, Callable]
    # Optional runtime policy: Workflow ID, node ID, tool ref, workspace kind.
    tool_preflight: Callable[[str, str, str, str | None], str | None] | None = None


@dataclass(frozen=True)
class TaskDefinition:
    title: str
    guide: str
    tools: tuple[str, ...]
    acceptance: tuple[str, ...]
    checkout: tuple[tuple[str, 'CheckoutRule'], ...] = ()


@dataclass(frozen=True)
class CheckoutRule:
    metadata: tuple[tuple[str, str], ...]
    evidence: tuple[tuple[str, str], ...]
    methods: tuple[str, ...]


@dataclass(frozen=True)
class WorkflowNode:
    id: str
    uses: str
    rely: tuple[str, ...]
    task: TaskDefinition
    prompt: str | None
    hint: str | None

    def build_model_context(self) -> str:
        """Assemble only this node's instructions; never expose acceptance rules."""
        parts = [f'# {self.task.title}', self.task.guide]
        if self.prompt is not None:
            parts.append(f'## 节点目标\n{self.prompt}')
        if self.hint is not None:
            parts.append(f'## 执行建议\n{self.hint}')
        return '\n\n'.join(parts)


@dataclass(frozen=True)
class WorkflowDefinition:
    schema: str
    id: str
    tasks: tuple[WorkflowNode, ...]
    workspace: str | None = None


@dataclass(frozen=True)
class _NodeSpec:
    id: str
    uses: str
    rely: tuple[str, ...]
    prompt: str | None
    hint: str | None


class _StrictConstructor(SafeConstructor):
    def flatten_mapping(self, node):
        # Treat YAML merge as a literal field so it goes through v1 field validation.
        for key, _ in node.value:
            if key.tag == 'tag:yaml.org,2002:merge':
                key.tag = 'tag:yaml.org,2002:str'
        super().flatten_mapping(node)

    def construct_timestamp(self, node):
        try:
            return super().construct_yaml_timestamp(node)
        except (ValueError, OverflowError) as exc:
            raise ConstructorError(None, None, str(exc), node.start_mark) from exc


_StrictConstructor.add_constructor('tag:yaml.org,2002:timestamp', _StrictConstructor.construct_timestamp)


def _error(source, field, reason):
    return WorkflowLoadError(f'{source} → {field}：{reason}')


def _read_yaml(root, path, source, field):
    yaml = YAML(typ='safe', pure=True)
    yaml.Constructor = _StrictConstructor
    try:
        return yaml.load((root / path).read_text(encoding='utf-8-sig'))
    except FileNotFoundError as exc:
        if field == 'YAML':
            raise WorkflowNotFoundError(f'{source} → {field}：文件不存在') from exc
        raise _error(source, field, '文件不存在') from exc
    except (OSError, UnicodeError, YAMLError, RecursionError) as exc:
        raise _error(source, field, f'无法读取 YAML：{exc}') from exc


def _fields(value, source, path, required, optional=()):
    if not isinstance(value, dict):
        raise _error(source, path or 'YAML', '应为映射')
    prefix = f'{path}.' if path else ''
    for key in value:
        if key not in required and key not in optional:
            raise _error(source, f'{prefix}{key}', '不支持的字段')
    for key in required:
        if key not in value:
            raise _error(source, f'{prefix}{key}', '缺少必填字段')


def _text(value, source, field):
    if not isinstance(value, str) or not value.strip():
        raise _error(source, field, '应为非空字符串')
    return value


def _file_id(value, source, field):
    value = _text(value, source, field)
    if (not re.fullmatch(r'[\w.-]+', value) or value.startswith('.')
            or value.endswith('.') or '..' in value
            or re.fullmatch(r'CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]',
                            value.split('.')[0], re.IGNORECASE)):
        raise _error(source, field, '应为可移植的文件名标识，不得含路径或保留名称')
    return value


def _list(value, source, field):
    if not isinstance(value, list):
        raise _error(source, field, '应为列表')
    return value


def _parse_nodes(raw, source):
    nodes = {}
    for i, entry in enumerate(_list(raw, source, 'tasks')):
        path = f'tasks[{i}]'
        if isinstance(entry, dict) and isinstance(entry.get('id'), str):
            path = f'节点 {entry["id"]} → {path}'
        _fields(entry, source, path, ('id', 'uses', 'rely'), ('prompt', 'hint'))
        node_id = _text(entry['id'], source, f'{path}.id')
        if node_id in nodes:
            raise _error(source, f'{path}.id', '节点重名')
        rely = tuple(
            _text(ref, source, f'{path}.rely[{j}]')
            for j, ref in enumerate(_list(entry['rely'], source, f'{path}.rely'))
        )
        if len(set(rely)) != len(rely):
            raise _error(source, f'{path}.rely', '重复的前驱引用')
        nodes[node_id] = _NodeSpec(
            node_id, _file_id(entry['uses'], source, f'{path}.uses'), rely,
            _text(entry['prompt'], source, f'{path}.prompt') if 'prompt' in entry else None,
            _text(entry['hint'], source, f'{path}.hint') if 'hint' in entry else None,
        )
    if not nodes:
        raise _error(source, 'tasks', '流程不能为空')
    return nodes


def _serial_order(nodes, source):
    for node in nodes.values():
        for i, predecessor in enumerate(node.rely):
            if predecessor not in nodes:
                raise _error(source, f'节点 {node.id} → rely[{i}]', f'前驱节点 {predecessor} 不存在')
    try:
        order = tuple(TopologicalSorter({n.id: n.rely for n in nodes.values()}).static_order())
    except CycleError as exc:
        cycle = exc.args[1]
        raise _error(source, f'节点 {cycle[0]} → rely', '依赖成环：' + ' → '.join(cycle)) from exc

    roots = []
    successors = {}
    for node in nodes.values():
        if len(node.rely) > 1:
            raise _error(source, f'节点 {node.id} → rely',
                         f'不支持汇合：多个前驱 {", ".join(node.rely)}')
        if not node.rely:
            roots.append(node.id)
            continue
        predecessor = node.rely[0]
        if predecessor in successors:
            raise _error(source, f'节点 {predecessor} → tasks',
                         f'不支持分叉：多个后继 {successors[predecessor]}, {node.id}')
        successors[predecessor] = node.id
    if len(roots) != 1:
        raise _error(source, 'tasks', f'节点未连成单条串行链：多个起点 {", ".join(roots)}')
    return order


def _references(raw, source, field, key, expected, other, kind):
    refs = []
    for i, entry in enumerate(_list(raw, source, field)):
        path = f'{field}[{i}]'
        _fields(entry, source, path, (key,))
        ref = _text(entry[key], source, f'{path}.{key}')
        if expected is None or (ref in expected and callable(expected[ref])):
            refs.append(ref)
        else:
            reason = '类型不符' if ref in expected or ref in other else '未注册'
            raise _error(source, f'{path}.{key}', f'{ref} {reason}（需要{kind}）')
    return tuple(refs)


def _requirements(raw, source, field, kinds):
    if not isinstance(raw, dict):
        raise _error(source, field, '应为映射')
    result = []
    for name, kind in raw.items():
        _text(name, source, field)
        if kind not in kinds:
            raise _error(source, f'{field}.{name}', f'支持类型：{", ".join(kinds)}')
        result.append((name, kind))
    return tuple(result)


def _checkout_rules(raw, source, registry):
    _fields(raw, source, 'checkout', (), ('attempt', 'success', 'fail'))
    rules = []
    for action, rule in raw.items():
        field = f'checkout.{action}'
        _fields(rule, source, field, (), ('metadata', 'evidence', 'methods'))
        metadata = _requirements(rule.get('metadata', {}), source, f'{field}.metadata',
                                 ('string', 'integer', 'boolean', 'object', 'array'))
        if action == 'attempt' and dict(metadata).get('external_question', 'string') != 'string':
            raise _error(source, f'{field}.metadata.external_question', '必须为 string')
        evidence = _requirements(rule.get('evidence', {}), source, f'{field}.evidence', ('file', 'url'))
        methods = _references(rule.get('methods', []), source, f'{field}.methods', 'method',
                              registry.acceptance if registry else None, registry.tools if registry else None, '验收器')
        rules.append((action, CheckoutRule(metadata, evidence, methods)))
    return tuple(rules)


def _task_source(workflow_id, node):
    return f'{workflow_id} → 节点 {node.id} → task/{node.uses}.yaml'


def _load_task(root, workflow_id, node, registry):
    path = f'task/{node.uses}.yaml'
    source = _task_source(workflow_id, node)
    return _parse_task(_read_yaml(root, path, source, 'uses'), source, registry)


def _parse_task(raw, source, registry):
    _fields(raw, source, '', ('title', 'guide', 'tools', 'acceptance'), ('checkout',))
    return TaskDefinition(
        _text(raw['title'], source, 'title'),
        _text(raw['guide'], source, 'guide'),
        _references(raw['tools'], source, 'tools', 'ref', registry.tools if registry else None, registry.acceptance if registry else None, '工具'),
        _references(raw['acceptance'], source, 'acceptance', 'method',
                    registry.acceptance if registry else None, registry.tools if registry else None, '验收器'),
        _checkout_rules(raw.get('checkout', {}), source, registry),
    )


def load_workflow(profile_root: str | Path, workflow_id: str,
                  registry: CapabilityRegistry, *, paper_landing=None, paper_only=False) -> WorkflowDefinition:
    """Validate both YAML layers and require registered runtime capabilities."""
    if not isinstance(registry, CapabilityRegistry):
        raise TypeError('workflow execution requires a CapabilityRegistry')
    return _load_workflow(profile_root, workflow_id, registry, paper_landing=paper_landing, paper_only=paper_only)


def read_workflow_definition(profile_root: str | Path, workflow_id: str) -> WorkflowDefinition:
    """Validate the authored structure without resolving runtime capabilities."""
    return _load_workflow(profile_root, workflow_id, None)


def read_task_definition(profile_root: str | Path, task_id: str) -> TaskDefinition:
    """Read a reusable card even when no Workflow references it."""
    task_id = _file_id(task_id, 'task', 'task_id')
    path = f'task/{task_id}.yaml'
    return _parse_task(_read_yaml(Path(profile_root), path, path, 'YAML'), path, None)


def list_workflow_ids(profile_root: str | Path) -> list[str]:
    return _list_definition_ids(profile_root, 'workflow', 'workflow_name')


def list_task_ids(profile_root: str | Path) -> list[str]:
    return _list_definition_ids(profile_root, 'task', 'task_id')


def _list_definition_ids(profile_root, kind, field):
    directory = Path(profile_root) / kind
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    ids = []
    for path in entries:
        if path.suffix != '.yaml' or not path.is_file():
            continue
        try:
            ids.append(_file_id(path.stem, kind, field))
        except WorkflowLoadError:
            continue
    return sorted(ids)


def _load_workflow(profile_root, workflow_id, registry, *, paper_landing=None, paper_only=False):
    workflow_id = _file_id(workflow_id, 'workflow', 'workflow_id')
    root = Path(profile_root)
    path = f'workflow/{workflow_id}.yaml'
    source = f'{workflow_id} → {path}'
    raw = _read_yaml(root, path, source, 'YAML')
    if not isinstance(raw, dict) or 'schema' not in raw:
        raise _error(source, 'schema', f'缺少入口格式标识 {SCHEMA_V1}')
    if raw['schema'] != SCHEMA_V1:
        raise _error(source, 'schema', f'不支持的格式 {raw["schema"]!r}，仅支持 {SCHEMA_V1}')
    _fields(raw, source, '', ('schema', 'id', 'tasks'), ('workspace',))
    if 'workspace' in raw and raw['workspace'] != 'git':
        raise _error(source, 'workspace', '仅支持 git')
    if raw['id'] != workflow_id:
        raise _error(source, 'id', f'必须与入口文件名一致：{workflow_id}')

    nodes = _parse_nodes(raw['tasks'], source)
    if paper_only:
        from dataclasses import replace

        lean, writer = nodes.get('lean'), nodes.get('writer')
        if (workflow_id != 'math-paper' or lean is None or writer is None
                or lean.rely != ('plan',) or writer.rely != ('lean',)):
            raise _error(source, 'tasks', 'paper_only requires the bundled plan → Lean → Writer chain.')
        del nodes['lean']
        nodes['writer'] = replace(writer, rely=('plan',))
    if paper_landing is True:
        if workflow_id != 'math-paper' or 'review' not in nodes:
            raise _error(source, 'tasks', 'Protected paper landing requires the math-paper review chain.')
        nodes.setdefault('paper-landing', _NodeSpec('paper-landing', 'math-paper-landing', ('review',), None, None))
    elif paper_landing is False and workflow_id == 'math-paper':
        nodes.pop('paper-landing', None)
    ordered = _serial_order(nodes, source)
    workspace = raw.get('workspace')
    cards = {}
    tasks = []
    for node_id in ordered:
        node = nodes[node_id]
        if node.uses not in cards:
            cards[node.uses] = _load_task(root, workflow_id, node, registry)
        card = cards[node.uses]
        # A shared card can be valid in one node but not another.
        if registry is not None and registry.tool_preflight is not None:
            for i, ref in enumerate(card.tools):
                if reason := registry.tool_preflight(workflow_id, node.id, ref, workspace):
                    raise _error(_task_source(workflow_id, node), f'tools[{i}].ref', f'{ref}：{reason}')
        tasks.append(WorkflowNode(node.id, node.uses, node.rely, card, node.prompt, node.hint))
    return WorkflowDefinition(SCHEMA_V1, workflow_id, tuple(tasks), workspace)
