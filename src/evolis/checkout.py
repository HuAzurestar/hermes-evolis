"""Adjudicate Checkout against the caller's frozen Run definition."""

from hashlib import sha256
from itertools import islice
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
from urllib.parse import urlsplit
from uuid import uuid4

from . import builtin_development as builtin, builtin_pipeline as pipeline
from . import release_promotion as promotion
from .builtin_math_paper import PLAN as MATH_PAPER_PLAN
from . import math_workflow
from .git_experiment import EXPERIMENT_ACCEPTANCE, ExperimentVerifier
from .github_delivery import DELIVERY_ACCEPTANCE, DeliveryVerifier
from . import development_delivery as development
from .multica_intake import METHOD as MULTICA_INTAKE_RECEIPT, verify_receipt as verify_intake_receipt
from .run_store import RunConflictError, normalize_summary
from .session_binding import (ControlDenied, active_block, require_controller, require_current_turn,
                              require_execution, _view)
from .workspace import WorkspaceError, bound_worktree

ACTIONS = ('claim', 'attempt', 'success', 'fail', 'blocked', 'revise')
RECOVERY = ('Read the committed receipt with evolis_list(instance="workflow_run", task_name=…). '
            'Do not resend Checkout automatically, even if the task is still R.')
_METADATA_TYPES = {'string': str, 'integer': int, 'boolean': bool, 'object': dict, 'array': list}
_WINDOWS_DEVICE = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.I)
_INVALID_URL_ESCAPE = re.compile(r'%(?![0-9A-Fa-f]{2})')


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _url(ref):
    if any(c.isspace() or ord(c) < 32 for c in ref) or '\\' in ref:
        raise ValueError('expected an HTTP(S) URL without credentials')
    # urlsplit separates components but does not validate percent escapes.
    if _INVALID_URL_ESCAPE.search(ref):
        raise ValueError('URL has an invalid percent escape (expected % followed by two hexadecimal digits)')
    try:
        url = urlsplit(ref)
        port = url.port  # Check malformed port syntax too.
        if (url.scheme in ('http', 'https') and url.hostname and url.username is None
                and url.password is None and port != 0):
            return ref
    except ValueError:
        pass
    raise ValueError('expected an HTTP(S) URL without credentials')


def _file(root, ref):
    relative = PurePosixPath(ref)
    win = PureWindowsPath(ref)
    if (relative.as_posix() != ref or relative.is_absolute() or win.drive or win.root
            or any(p == '..' or p.endswith(('.', ' ')) or _WINDOWS_DEVICE.fullmatch(p.split('.')[0].rstrip())
                   for p in relative.parts) or re.search(r'[\x00-\x1f\\:<>"|?*]', ref)):
        raise ValueError('expected a portable path relative to the Run evidence directory')
    try:
        candidate = root.joinpath(*relative.parts)
        resolved = candidate.resolve(strict=True)
        if resolved != candidate or not resolved.is_relative_to(root):
            raise ValueError('redirected or outside the Run evidence directory')
        if not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError('not a regular file')
        with resolved.open('rb') as stream:
            stream.read(1)
        return resolved
    except (OSError, RuntimeError) as exc:
        raise ValueError('file has not been staged or is not readable') from exc


def _missing_metadata(rule, action, metadata):
    missing = []
    required_metadata = dict(rule.get('metadata', ()))
    if action == 'attempt' and 'external_question' in metadata:
        required_metadata['external_question'] = 'string'
    for name, kind in required_metadata.items():
        value = metadata.get(name)
        if type(value) is not _METADATA_TYPES[kind] or (kind == 'string' and not _text(value)):
            missing.append(f'metadata.{name}: expected {kind}')
    return missing


def has_success_payload(rule, metadata, verified):
    """Check the shape of already verified references without touching live files or URLs."""
    return (bool(verified) and not _missing_metadata(rule, 'success', metadata)
            and all(verified.get(name, {}).get('kind') == kind for name, kind in rule.get('evidence', ())))


def _file_digests(values, missing):
    """Snapshot file bytes at submission; URL contents are never fetched."""
    digests = {}
    for name, value in values.items():
        if not isinstance(value, Path):
            continue
        digest = sha256()
        try:
            with value.open('rb') as stream:
                for chunk in iter(lambda: stream.read(65536), b''):
                    digest.update(chunk)
        except OSError:
            missing.append(f'evidence.{name}: could not read file for its content digest')
        else:
            digests[name] = digest.hexdigest()
    return digests


def _validate(rule, action, metadata, evidence, root):
    missing, verified, values = _missing_metadata(rule, action, metadata), {}, {}
    required_evidence = dict(rule.get('evidence', ()))
    for name in dict.fromkeys([*required_evidence, *evidence]):
        item = evidence.get(name)
        expected = required_evidence.get(name)
        if (not isinstance(item, dict) or item.keys() != {'kind', 'ref'}
                or item['kind'] not in ('file', 'url') or not _text(item['ref'])
                or (expected and item['kind'] != expected)):
            missing.append(f'evidence.{name}: expected {expected or "file or url"} reference')
            continue
        kind, ref = item['kind'], item['ref']
        try:
            values[name] = _file(root, ref) if kind == 'file' else _url(ref)
        except ValueError as exc:
            missing.append(f'evidence.{name}: {exc}')
            continue
        verified[name] = item
    return missing, verified, values


def _nonzero_exit(_metadata, values):
    """Example failure predicate for a task-produced structured test report."""
    report = values.get('failure_report')
    if isinstance(report, Path):
        with report.open('rb') as stream:
            data = stream.read(65537)
        if len(data) <= 65536:
            try:
                parsed = json.loads(data)
            except (ValueError, RecursionError):
                parsed = None
            code = parsed.get('exit_code') if isinstance(parsed, dict) else None
            if type(code) is int and code > 0:
                return []
    return ['evidence.failure_report: expected a JSON file with a positive integer exit_code']


def _verification_passed(snapshot, _task, _claim, _metadata, values):
    report = values.get('verification_report')
    if isinstance(report, Path):
        try:
            with report.open('rb') as stream:
                data = stream.read(65537)
            raw = json.loads(data) if len(data) <= 65536 else None
        except (OSError, ValueError, RecursionError):
            raw = None
        if isinstance(raw, dict) and _text(raw.get('command')):
            code = raw.get('exit_code')
            if type(code) is int and code == 0:
                if snapshot['definition']['id'] in (builtin.GENERIC, builtin.EVOLIS):
                    return builtin.verify_self_test(snapshot, raw)
                return []
    return ['evidence.verification_report: expected a JSON file with command and integer exit_code 0']


BUILTIN_ACCEPTANCE = {**builtin.ACCEPTANCE, **pipeline.ACCEPTANCE,
                      **{f'evolis.release_{stage.replace("-", "_")}': pipeline.StageVerifier(tool)
                         for tool, stage in promotion.STAGES.items()},
                      'evolis.math_paper_plan': pipeline.StageVerifier(MATH_PAPER_PLAN),
                      **{f'evolis.math_paper_{stage.replace("-", "_")}': pipeline.StageVerifier(tool)
                         for tool, stage in math_workflow.STAGES.items()},
                      'evolis.nonzero_exit': _nonzero_exit, 'evolis.verification_passed': _verification_passed,
                      **EXPERIMENT_ACCEPTANCE,
                      **DELIVERY_ACCEPTANCE, **development.ACCEPTANCE, MULTICA_INTAKE_RECEIPT: verify_intake_receipt}


def _receipt(snapshot, decision, revision):
    return {**decision, 'run_id': snapshot['run_id'], 'revision': revision}


def _decisions(snapshot, *, task_name=None, call_id=None, turn_id=None):
    for revision in range(snapshot['revision'], 0, -1):
        record = snapshot['decisions'][revision - 1]
        if (record.get('kind') == 'checkout'
                and (task_name is None or record['task_name'] == task_name)
                and (call_id is None or record.get('call_id') == call_id)
                and (turn_id is None or record.get('turn_id') == turn_id)):
            yield _receipt(snapshot, record, revision)


def _revision_block(snapshot, caller, task_name, claim, binding_id, before):
    """Authorize abandoning a candidate, not resuming the blocked claim."""
    if not (claim_id := claim.get('claim_id')):
        raise ControlDenied(f'Claim {task_name} before requesting revision.')
    if before != 'B':
        require_execution(snapshot, caller, task_id=task_name, claim_id=claim_id)
        return None
    # Reuse the claim checks without publishing an intermediate R or enabling
    # any forward operation while the block is in force.
    running = {**snapshot, 'task_states': {**snapshot['task_states'], task_name: 'R'}}
    require_execution(running, caller, task_id=task_name, claim_id=claim_id)
    wait = active_block(snapshot, task_name, claim_id, binding_id)
    if not wait:
        raise ControlDenied('Revision requires a recorded blocker for the current claim.')
    block = {key: wait[key] for key in ('kind', 'claim_id', 'binding_id', 'turn_id', 'call_id', 'request_id')
             if key in wait}
    if wait['kind'] == 'checkout':
        if wait.get('action') == 'blocked':
            block['reason'] = wait['metadata']['reason']
        elif wait.get('external_question'):
            block['external_question'] = wait['external_question']
        else:
            raise ControlDenied('Revision requires a recorded blocker for the current claim.')
    return block


class Checkout:
    def __init__(self, binding, acceptance):
        self.binding = binding
        self.acceptance = acceptance

    def record_evidence(self, caller, task_name, metadata, evidence, *, turn_id=None):
        """Commit a candidate success payload, without running a verifier or changing state."""
        snapshot = self.binding.bound_run(caller)
        control = require_controller(snapshot, caller)
        claim_id = control['claims'].get(task_name, {}).get('claim_id')
        if not claim_id:
            raise ControlDenied('An effective claim is required.')
        require_execution(snapshot, caller, task_id=task_name, claim_id=claim_id)
        require_current_turn(self.binding.store, snapshot, turn_id)
        task = next(node['task'] for node in snapshot['definition']['tasks'] if node['id'] == task_name)
        rule = dict(task.get('checkout', ())).get('success', {})
        root = self.binding.profile_root.resolve() / 'evolis' / 'evidence' / snapshot['run_id']
        if not evidence or not all(_text(key) for key in (*metadata, *evidence)):
            raise ValueError('Supply at least one named Evidence reference and nonempty keys.')
        missing, verified, values = _validate(rule, 'success', metadata, evidence, root)
        file_digests = _file_digests(values, missing) if not missing else {}
        if missing:
            return {'recorded': False, 'missing': missing}
        decision = {'kind': 'checkout_evidence', 'task_name': task_name, 'claim_id': claim_id,
                    'binding_id': control['binding']['binding_id'], 'tool_name': 'evolis_record_evidence',
                    'metadata': metadata, 'evidence': verified}
        if turn_id is not None:
            decision['turn_id'] = turn_id
        if file_digests:
            decision['evidence_file_digests'] = file_digests
        committed = self.binding.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                              task_states={}, decision=decision)
        return {'recorded': True, 'run_id': snapshot['run_id'], 'revision': committed['revision'],
                'task_name': task_name}

    def receipt(self, caller, task_name, call_id=None):
        """Read-only recovery; a missing receipt does not prove an in-flight write failed."""
        snapshot = self.binding.bound_run(caller)
        if task_name not in snapshot['task_states']:
            raise ValueError('Task does not exist in the bound Run.')
        receipts = _decisions(snapshot, task_name=task_name, call_id=call_id)
        matches = list(receipts) if call_id else list(islice(receipts, 1))
        return {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                'state': snapshot['task_states'][task_name], 'receipts': matches, 'recovery': RECOVERY}

    def submit(self, caller, task_name, action, metadata=None, evidence=None, *, call_id=None, turn_id=None):
        if not _text(task_name) or action not in ACTIONS:
            raise ValueError('Expected task_name and one of ' + ', '.join(ACTIONS) + '.')
        metadata, evidence = {} if metadata is None else metadata, {} if evidence is None else evidence
        if any(not isinstance(arg, dict) or not all(_text(key) for key in arg) for arg in (metadata, evidence)):
            raise ValueError('metadata and evidence must be JSON objects with nonempty keys.')
        # Detach model input before passing it to any trusted acceptance method.
        metadata, evidence = json.loads(json.dumps([metadata, evidence], allow_nan=False))
        if action == 'claim' and (metadata or evidence):
            raise ValueError('claim does not accept metadata or evidence.')
        if action == 'blocked' and (set(metadata) != {'reason'} or not _text(metadata['reason'])
                                    or len(metadata['reason']) > 1024 or evidence):
            raise ValueError('blocked requires only metadata.reason (a nonempty reason up to 1024 characters).')

        snapshot = self.binding.bound_run(caller)
        control = require_controller(snapshot, caller)
        binding_id = control['binding']['binding_id']
        nodes = snapshot['definition']['tasks']
        node = next((node for node in nodes if node['id'] == task_name), None)
        if node is None:
            raise ValueError('Task does not exist in the bound Run.')
        if control.get('execution_allowed') is not True:
            raise ControlDenied('Run execution is not permitted.')
        require_current_turn(self.binding.store, snapshot, turn_id)
        if call_id and turn_id:
            old = next(_decisions(snapshot, call_id=call_id, turn_id=turn_id), None)
            if old is not None:
                if (old['action'], old['task_name'], old['binding_id']) != (action, task_name, binding_id):
                    raise ControlDenied('This host call already has a different Checkout receipt.')
                return self._result(snapshot, old)

        before = snapshot['task_states'][task_name]
        claim = control['claims'].get(task_name, {})
        missing, verified, error, question = [], {}, None, None
        file_digests = {}
        revision_states = None
        promotion_revision = None
        superseded_block = None
        if action == 'revise':
            # Retain the same Run, issue, worktree and branch. Old claims remain
            # auditable but can never qualify for a later candidate's gates.
            if snapshot['definition']['id'] == math_workflow.paper.WORKFLOW and not evidence:
                require_execution(snapshot, caller, task_id=task_name, claim_id=claim.get('claim_id'))
                if not claim.get('claim_id'):
                    raise ControlDenied('Claim the current Task before requesting revision.')
                math_workflow.confirm_review(self.binding.profile_root, snapshot, task_name, claim['claim_id'],
                                             metadata, 'revision_required')
                revision_states, metadata = math_workflow.revision(snapshot, task_name, claim['claim_id'], metadata)
            elif snapshot['definition']['id'] == promotion.WORKFLOW:
                if (task_name != promotion.STAGES[promotion.LAND] or set(metadata) != {'reason'}
                        or evidence or not _text(metadata['reason']) or len(metadata['reason']) > 1024):
                    raise ControlDenied('Promotion revision requires a current land-promote claim and a reason only.')
                superseded_block = _revision_block(snapshot, caller, task_name, claim, binding_id, before)
                cwd = bound_worktree(snapshot.get('workspace'), None)
                promotion_revision = promotion.revision_candidate(snapshot, cwd)
                revision_states = {promotion.STAGES[promotion.VERIFY]: 'P', task_name: 'C'}
            else:
                if (not pipeline.enabled(snapshot) or task_name not in ('review', 'acceptance', 'landing')
                        or set(metadata) != {'reason'} or evidence
                        or not _text(metadata['reason']) or len(metadata['reason']) > 1024):
                    raise ControlDenied('Revision requires a current review, acceptance or landing claim and a reason only.')
                superseded_block = _revision_block(snapshot, caller, task_name, claim, binding_id, before)
                if task_name == 'landing' and pipeline._reserved(snapshot, pipeline.LAND,
                                                                 'merge:' + pipeline.current_head(snapshot)):
                    raise ControlDenied('Read back the outstanding merge before revising this Run.')
            after = 'C'
            del control['claims'][task_name]
        elif action == 'claim':
            require_execution(snapshot, caller, task_id=task_name)
            claim = {'claim_id': uuid4().hex, 'binding_id': binding_id}
            control['claims'][task_name] = claim
            after = 'R'
        else:
            claim_id = claim.get('claim_id')
            if not claim_id:
                raise ControlDenied('An effective claim is required.')
            require_execution(snapshot, caller, task_id=task_name, claim_id=claim_id)
            task = node['task']
            rule = dict(task.get('checkout', ())).get(action, {})
            methods = [*rule.get('methods', ())]
            if action == 'success':
                methods = list(dict.fromkeys([*task['acceptance'], *methods]))
            root = self.binding.profile_root.resolve() / 'evolis' / 'evidence' / snapshot['run_id']
            missing, verified, values = _validate(rule, action, metadata, evidence, root)
            if action == 'attempt' and not missing and not metadata.get('external_question'):
                file_digests = _file_digests(values, missing)
            if action == 'fail' and not methods:
                missing.append('failure condition: Task does not define a failure verifier')
            if (not missing and action == 'success' and task_name == 'review'
                    and snapshot['definition']['id'] == math_workflow.paper.WORKFLOW):
                try:
                    math_workflow.confirm_review(self.binding.profile_root, snapshot, task_name, claim_id,
                                                 metadata, 'approved')
                except WorkspaceError as exc:
                    missing.append(f'Current human PDF decision: {exc}')
            if not missing:
                for name in methods:
                    try:
                        method = self.acceptance[name]
                        args = (json.loads(json.dumps(metadata)), dict(values))
                        if (isinstance(method, (ExperimentVerifier, DeliveryVerifier, pipeline.StageVerifier))
                                or method in (verify_intake_receipt, _verification_passed, builtin.verify_targeted_test,
                                              pipeline.verify_intake, pipeline.verify_develop)):
                            issues = method(snapshot, task_name, claim_id, *args)
                        else:
                            issues = method(*args)
                        if not isinstance(issues, (tuple, list)) or not all(_text(x) for x in issues):
                            raise ValueError('invalid verifier response')
                        missing.extend(f'{name}: {issue}' for issue in issues)
                    except Exception:
                        error = f'Acceptance method {name} could not run or returned an invalid result.'
                        break
            after = 'R'
            if error:
                after = 'E'
            elif not missing:
                if action == 'blocked':
                    after = 'B'  # Retain the claim; a blockage is not a verdict on the work.
                elif action == 'attempt' and (question := metadata.get('external_question')):
                    after = 'B'
                elif action in ('success', 'fail'):
                    after = 'S' if action == 'success' else 'F'
                    del control['claims'][task_name]

        states = ((revision_states or {'develop': 'P', **{stage: 'C' for stage in ('review', 'acceptance', 'landing', 'report')}})
                  if action == 'revise' else {task_name: after})
        if after == 'S':
            projected = {**snapshot['task_states'], **states}
            for successor in nodes:
                sid = successor['id']
                if projected[sid] == 'C' and all(projected[p] == 'S' for p in successor['rely']):
                    states[sid] = 'P'
        decision = {'kind': 'checkout', 'task_name': task_name, 'action': action,
                    'from': before, 'to': after, 'task_states': states, 'binding_id': binding_id,
                    'claim_id': claim['claim_id'], 'call_id': call_id, 'turn_id': turn_id,
                    'metadata': metadata, 'evidence': verified, 'missing': missing}
        if promotion_revision is not None:
            decision['promotion_revision'] = promotion_revision
        if superseded_block is not None:
            decision['superseded_block'] = superseded_block
        if action == 'attempt' and after == 'R' and not missing and file_digests:
            decision['evidence_file_digests'] = file_digests
        if question is not None:
            decision['external_question'] = question
        if error:
            decision['error'] = error
        summary = None
        if task_name == 'intake' and action == 'success' and after == 'S' and not snapshot.get('summary'):
            content = metadata.get('work_content')
            if isinstance(content, str):
                first_line = next((line for line in content.splitlines() if line.strip()), '')
                summary = normalize_summary(first_line, truncate=True)
        try:
            committed = self.binding.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                                  task_states=states, decision=decision, control=control,
                                                  summary=summary)
        except (RunConflictError, OSError):
            # Never replay the mutation. The caller can correlate by the original host call ID.
            return {'error': 'Checkout commit not confirmed.', 'run_id': snapshot['run_id'],
                    'task_name': task_name, 'call_id': call_id, 'turn_id': turn_id, 'recovery': RECOVERY}
        return self._result(committed, _receipt(committed, committed['decisions'][-1], committed['revision']))

    @staticmethod
    def _result(snapshot, receipt):
        return {'accepted': not (receipt['missing'] or receipt.get('error')),
                'receipt': receipt, 'current': _view(snapshot)}
