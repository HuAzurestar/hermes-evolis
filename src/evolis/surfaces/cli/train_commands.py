"""Manual merge-train graph, queue, planning and configuration CLI."""

__all__ = ['add_train_parser']


def _leaf(parent, name, help_text, scope, *, write=False):
    leaf = parent.add_parser(name, help=help_text, description=help_text)
    scope(leaf)
    leaf.add_argument('--target', choices=('develop', 'main'), default='develop')
    leaf.add_argument('--output', choices=('text', 'json'), default='text')
    leaf.set_defaults(train_operation=name, train_parser=leaf)
    if write:
        leaf.add_argument('--revision', type=int, required=True, help='Exact revision from a train read')
    return leaf


def _graph(parent, scope):
    actions = parent.add_parser('graph', help='Manage the Run dependency DAG').add_subparsers(required=True)
    _leaf(actions, 'show', 'Show the dependency graph', scope).set_defaults(train_operation='graph')
    for name, description in (
        ('add', 'Add an existing Evolis delivery Run'), ('dep', 'Add a prerequisite edge'),
        ('plan', 'Register a planned DAG node without creating a Run'),
        ('attach', 'Attach an existing delivery Run to a planned node'),
        ('remove', 'Remove an unreferenced car'), ('replace', 'Replace an ejected Run, preserving dependencies'),
    ):
        leaf = _leaf(actions, name, description, scope, write=True)
        leaf.set_defaults(graph_action=name, train_operation='graph-edit')
        leaf.add_argument('run_id', help='32-hex DAG node or Run ID')
        if name in {'add', 'plan'}:
            leaf.add_argument('--priority', type=int, default=0)
            leaf.add_argument('--no-pack', action='store_true')
        elif name == 'dep':
            leaf.add_argument('after', help='Prerequisite Run ID')
        elif name in {'replace', 'attach'}:
            leaf.add_argument('replacement', help='Existing delivery Run ID')


def _fleet(actions, scope):
    group = actions.add_parser('fleet', help='Independent trains in this Profile').add_subparsers(required=True)
    for name in ('show', 'sources', 'apply'):
        leaf = group.add_parser(name)
        scope(leaf)
        leaf.add_argument('--output', choices=('text', 'json'), default='text')
        leaf.set_defaults(train_operation='fleet', fleet_action=name, train_parser=leaf, target='develop')
        if name == 'apply':
            leaf.add_argument('command_json', help='A controlTrainFleet JSON body, including revision and key')
        elif name == 'show':
            for key in ('train-id', 'project', 'profile-id'):
                leaf.add_argument('--' + key, default='')
        else:
            for key in ('project', 'issue', 'keyword', 'cursor'):
                leaf.add_argument('--' + key, default='')
            leaf.add_argument('--limit', type=int, default=25)


def add_train_parser(commands, scope):
    train = commands.add_parser('train', help='Manage the manual release train')
    actions = train.add_subparsers(required=True)
    _graph(actions, scope)
    _fleet(actions, scope)
    for name in ('dag', 'assembly', 'operations'):
        group = actions.add_parser(name, help='Read the local train ' + name).add_subparsers(required=True)
        command = _leaf(group, 'show', 'Read committed local state', scope)
        command.set_defaults(train_operation=name)
        if name == 'assembly':
            _leaf(group, 'tail', 'Read the next batch owner without dispatching', scope)
            selection = _leaf(group, 'selection', 'Read a historical native selection, not approval', scope)
            selection.set_defaults(train_operation='selection')
            selection.add_argument('operation_id')
        if name == 'operations':
            command.add_argument('operation_id')
    _leaf(actions, 'queue', 'Show ready and blocked Runs', scope)
    plan = _leaf(actions, 'plan', 'Preview the batch plan without writing', scope)
    plan.add_argument('--dry-run', action='store_true')
    pack = _leaf(actions, 'pack', 'Prepare one car; multiple cars require native packing', scope, write=True)
    pack.add_argument('run_ids', nargs='+', help='Run IDs in the order printed by train plan')
    dispatch = _leaf(actions, 'dispatch', 'Reserve a prepared pack for native promotion', scope, write=True)
    dispatch.add_argument('pack_id')
    reconcile = _leaf(actions, 'reconcile', 'Review or apply exact external landing evidence for one car',
                      scope, write=True)
    reconcile.add_argument('run_id', help='Exact completed delivery Run ID')
    reconcile.add_argument('--apply', metavar='PLAN_ID', help='Apply only a previously reviewed, unchanged plan')
    release = _leaf(actions, 'release', 'Release an unbound or cancelled unpublished dispatch', scope, write=True)
    release.add_argument('pack_id')
    release.add_argument('--confirm', required=True, choices=('release-unbound', 'release-cancelled'))
    rollback = _leaf(actions, 'rollback', 'Verify a merged rollback and release the dispatch', scope, write=True)
    rollback.add_argument('pack_id')
    rollback.add_argument('--pull-request', required=True)
    rollback.add_argument('--confirm', required=True, choices=('verify-merged-rollback',))
    _leaf(actions, 'pause', 'Pause the release train', scope, write=True).add_argument('--reason', required=True)
    _leaf(actions, 'resume', 'Resume the release train', scope, write=True)
    eject = _leaf(actions, 'eject', 'Eject an unpublished car', scope, write=True)
    eject.add_argument('run_id')
    eject.add_argument('--confirm', required=True, choices=('eject',))
    config = actions.add_parser('config', help='Manage train policy').add_subparsers(required=True)
    _leaf(config, 'show', 'Show train settings', scope).set_defaults(train_operation='config')
    configure = _leaf(config, 'set', 'Set maximum pack size', scope, write=True)
    configure.set_defaults(train_operation='configure')
    configure.add_argument('--max-pack-size', type=int, required=True)
