"""Explicit local Dashboard requests for the uv-managed updater."""

import os
from html import escape
from http import HTTPStatus
from secrets import compare_digest, token_urlsafe
from threading import Lock, Thread, Timer
from time import monotonic
from urllib.parse import parse_qs

from ...adapters.hermes import updates

_MAX_FORM_BYTES = 1024


class ReleaseCheck:
    def __init__(self, version, shutdown):
        self.lock = Lock()
        self.version = version
        self.token = token_urlsafe(32)
        self.pending = None
        self.result = None
        self.include_test = False
        self.retry_after = 0.0
        self.receipt = None
        self.finished = False
        self.exit_requested = False
        self.shutdown = shutdown

    def check(self, include_test):
        with self.lock:
            if (not self.pending and not self.finished
                    and (include_test != self.include_test or monotonic() >= self.retry_after)):
                self.include_test = include_test
                self.pending = '正在检查…'
                self.receipt = None
                Thread(target=self._query, args=(include_test,), daemon=True).start()

    def _query(self, include_test):
        try:
            result = updates.check_releases(include_test=include_test)
        except (updates.UpdateError, ModuleNotFoundError):
            result = '无法检查发布版本或验证 develop；请检查网络、仓库访问及 CLI 安装。'
        with self.lock:
            self.result = result
            self.pending = None
            self.retry_after = monotonic() + 20

    def start_install(self, channel, tag, commit, token):
        if not token.isascii() or not compare_digest(token, self.token):
            return HTTPStatus.FORBIDDEN
        return self.install_checked_release(channel, tag, commit)

    def install_checked_release(self, channel, tag, commit):
        """Admit an exact release after the transport has authorized the operator."""
        with self.lock:
            release = self.result.get(channel) if isinstance(self.result, dict) else None
            if (self.pending or self.finished or release is None or (release.tag, release.commit) != (tag, commit)
                    or not release.newer_than(self.version)):
                return HTTPStatus.CONFLICT
            self.pending = '正在更新…'
            self.receipt = None
            Thread(target=self._install, args=(channel, release), daemon=True).start()
            return HTTPStatus.OK

    def _install(self, channel, release):
        try:
            updates.assert_managed_tool()
            current = updates.check_releases(include_test=channel == 'test').get(channel)
            if current != release or not release.newer_than(updates.package_version()):
                raise updates.UpdateError('版本或当前安装已变化，请重新检查。')
            if channel != 'test' and updates.remote_version(release.commit) != release.version:
                raise updates.UpdateError('固定标签的包版本与预期不符，未安装。')
            log = updates.apply_release(release)
        except updates.UpdateError as exc:
            with self.lock:
                self.receipt = str(exc)
                self.pending = None
                self.retry_after = 0.0
            return
        with self.lock:
            self.receipt = ('已更新 CLI；重新启动 Dashboard 才会加载新代码。' if log is None else
                            f'Windows 更新已排队。Dashboard 将关闭，后台随后替换程序，结果见日志：{log}')
            self.pending = None
            self.finished = True
            self.exit_requested = log is not None
        if log is not None:
            # Let the browser fetch the receipt, but finish even if the tab closes.
            fallback = Timer(5, self.close_if_queued)
            fallback.daemon = True
            fallback.start()

    def render(self, *, check_path='/updates'):
        with self.lock:
            result, pending = self.result, self.pending
            include_test, receipt, finished = self.include_test, self.receipt, self.finished
        checked = ' checked' if include_test else ''
        body = f'<p>当前运行版本：<code>{escape(self.version)}</code></p>'
        body += (f'<form method="get" action="{escape(check_path)}">'
                 f'<label><input type="checkbox" name="test" value="1"{checked}>包含热测版</label> '
                 '<button name="check" value="1">检查最新版本</button></form>')
        can_install = False
        if pending:
            body += f'<p role="status">{pending}</p>'
        elif isinstance(result, dict):
            for channel, label in (('stable', '稳定'), ('preview', '预览'), ('test', '热测')):
                if channel == 'test' and not include_test:
                    continue
                release = result.get(channel)
                if release is None:
                    message = '没有高于当前 develop 的已发布热测版。' if channel == 'test' else f'暂无已发布的{label}版。'
                    body += f'<p>{message}</p>'
                    continue
                body += f'<p>最新{label}：<code>{escape(str(release.version))}</code></p>'
                if not finished and release.newer_than(self.version):
                    can_install = True
                    fields = {'token': self.token, 'channel': channel, 'tag': release.tag, 'commit': release.commit}
                    hidden = ''.join(f'<input type="hidden" name="{k}" value="{escape(v)}">' for k, v in fields.items())
                    action = f'更新到{label}版' + ('并关闭 Dashboard' if os.name == 'nt' else '')
                    body += f'<form method="post" action="/updates/install">{hidden}<button>{action}</button></form>'
        elif isinstance(result, str):
            body += f'<p role="status">{escape(result)}</p>'
        if not can_install:
            reason = ('已提交更新。' if finished else '请等待。' if pending else
                      '没有比当前运行版本更新的可用版本。' if isinstance(result, dict) else
                      '请先检查可用版本。')
            body += f'<p><button type="button" disabled>更新 CLI</button> {reason}</p>'
        if receipt:
            body += f'<p role="status">{escape(receipt)}</p>'
        body += '<p>仅更新当前 uv 管理的 CLI，不改动 Hermes Profile。网页不会降级。</p>'
        if os.name == 'nt' and not finished:
            body += '<p>Windows 仅在点击更新后关闭此 Dashboard；后台写入结果日志，请确认成功后重新启动。</p>'
        return body, bool(pending), finished

    def close_if_queued(self):
        with self.lock:
            requested = self.exit_requested
            self.exit_requested = False
        if requested:
            Thread(target=self.shutdown, daemon=True).start()


def install_request(service, *, headers, origin, query, data):
    if (headers.get_all('Origin') != [origin]
            or headers.get('Sec-Fetch-Site') not in (None, 'same-origin')):
        return HTTPStatus.FORBIDDEN
    if (query or len(data) > _MAX_FORM_BYTES
            or headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']):
        return HTTPStatus.BAD_REQUEST
    try:
        fields = parse_qs(data.decode('ascii'), strict_parsing=True, max_num_fields=4)
    except (UnicodeError, ValueError):
        return HTTPStatus.BAD_REQUEST
    if fields.keys() != {'channel', 'tag', 'commit', 'token'} or any(len(v) != 1 for v in fields.values()):
        return HTTPStatus.BAD_REQUEST
    return service.start_install(**{key: values[0] for key, values in fields.items()})
