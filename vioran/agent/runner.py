import json
import threading
import time
import uuid

import httpx

from vioran.agent.schema import TOOL_SCHEMAS, SYSTEM_PROMPT
from vioran.agent.tools import READ_ONLY_TOOLS, TMUX_TOOLS, WRITE_TOOLS
from vioran.database import connect_database, ensure_database, json_dumps, json_loads, transaction

_SESSION_TTL = 1800  # 30 minutes


class Session:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.messages: list = []
        self.pending_actions: list = []
        self.updated_at: float = time.time()
        self._base_messages: list = []
        self._base_pending_actions: list = []
        self._persisted = False

    def to_dict(self) -> dict:
        return {
            'session_id': self.session_id,
            'messages': self.messages,
            'pending_actions': self.pending_actions,
            'updated_at': self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> 'Session':
        s = cls(d['session_id'])
        s.messages = d.get('messages', [])
        s.pending_actions = d.get('pending_actions', [])
        s.updated_at = d.get('updated_at', time.time())
        return s


class SessionStore:
    def __init__(self, script_dir: str):
        self._script_dir = script_dir
        self._lock = threading.Lock()
        self._db_path = ensure_database(script_dir)
        self._initialize()
        self._start_cleanup()

    def _initialize(self):
        with connect_database(self._db_path) as conn:
            with transaction(conn):
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS agent_sessions (
                        session_id TEXT PRIMARY KEY,
                        messages_json TEXT NOT NULL DEFAULT '[]',
                        updated_at REAL NOT NULL
                    )
                ''')
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS agent_pending_actions (
                        session_id TEXT NOT NULL,
                        position INTEGER NOT NULL,
                        action_json TEXT NOT NULL,
                        PRIMARY KEY (session_id, position),
                        FOREIGN KEY (session_id) REFERENCES agent_sessions(session_id)
                            ON DELETE CASCADE
                    )
                ''')

    @staticmethod
    def _session_from_rows(row, action_rows) -> Session:
        session = Session(str(row['session_id']))
        session.messages = json_loads(row['messages_json'], default=[])
        session.pending_actions = [
            json_loads(action['action_json'], default={}) for action in action_rows
        ]
        session.updated_at = float(row['updated_at'])
        session._base_messages = json.loads(json.dumps(session.messages))
        session._base_pending_actions = json.loads(json.dumps(session.pending_actions))
        session._persisted = True
        return session

    def _load_session(self, session_id: str) -> Session | None:
        with connect_database(self._db_path) as conn:
            row = conn.execute(
                'SELECT session_id, messages_json, updated_at '
                'FROM agent_sessions WHERE session_id = ?',
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            actions = conn.execute(
                'SELECT action_json FROM agent_pending_actions '
                'WHERE session_id = ? ORDER BY position',
                (session_id,),
            ).fetchall()
        return self._session_from_rows(row, actions)

    def _save_session(self, session: Session):
        with connect_database(self._db_path) as conn:
            with transaction(conn):
                existing = conn.execute(
                    'SELECT session_id, messages_json, updated_at '
                    'FROM agent_sessions WHERE session_id = ?',
                    (session.session_id,),
                ).fetchone()
                if existing is None and session._persisted:
                    # Another worker cleared this session after it was read.
                    # A stale in-flight request must not resurrect it.
                    return
                messages = session.messages
                pending_actions = session.pending_actions
                if existing is not None:
                    current_messages = json_loads(existing['messages_json'], default=[])
                    current_actions = [json_loads(row['action_json'], default={}) for row in
                        conn.execute(
                            'SELECT action_json FROM agent_pending_actions '
                            'WHERE session_id = ? ORDER BY position',
                            (session.session_id,),
                        ).fetchall()]
                    # get() returns a detached snapshot so no transaction is
                    # held while the LLM/network runs. Reconcile append-only
                    # chat changes and action removals if another worker saved
                    # the same session in the meantime.
                    if (current_messages != session._base_messages or
                            current_actions != session._base_pending_actions):
                        appended_messages = session.messages[len(session._base_messages):]
                        messages = current_messages + appended_messages
                        base_ids = {
                            item.get('id') for item in session._base_pending_actions
                            if isinstance(item, dict) and item.get('id')
                        }
                        local_ids = {
                            item.get('id') for item in session.pending_actions
                            if isinstance(item, dict) and item.get('id')
                        }
                        removed_ids = base_ids - local_ids
                        pending_actions = [
                            item for item in current_actions
                            if not isinstance(item, dict) or item.get('id') not in removed_ids
                        ]
                        existing_ids = {
                            item.get('id') for item in pending_actions
                            if isinstance(item, dict) and item.get('id')
                        }
                        for item in session.pending_actions:
                            action_id = item.get('id') if isinstance(item, dict) else None
                            if action_id not in base_ids and action_id not in existing_ids:
                                pending_actions.append(item)
                                if action_id:
                                    existing_ids.add(action_id)
                conn.execute(
                    'INSERT INTO agent_sessions '
                    '(session_id, messages_json, updated_at) VALUES (?, ?, ?) '
                    'ON CONFLICT(session_id) DO UPDATE SET '
                    'messages_json = excluded.messages_json, updated_at = excluded.updated_at',
                    (session.session_id, json_dumps(messages), session.updated_at),
                )
                conn.execute(
                    'DELETE FROM agent_pending_actions WHERE session_id = ?',
                    (session.session_id,),
                )
                conn.executemany(
                    'INSERT INTO agent_pending_actions '
                    '(session_id, position, action_json) VALUES (?, ?, ?)',
                    [(session.session_id, index, json_dumps(action))
                     for index, action in enumerate(pending_actions)],
                )
                session.messages = messages
                session.pending_actions = pending_actions
                session._base_messages = json.loads(json.dumps(messages))
                session._base_pending_actions = json.loads(json.dumps(pending_actions))
                session._persisted = True

    def _start_cleanup(self):
        def _cleanup():
            while True:
                time.sleep(60)
                with self._lock:
                    now = time.time()
                    with connect_database(self._db_path) as conn:
                        with transaction(conn):
                            conn.execute(
                                'DELETE FROM agent_sessions WHERE updated_at < ?',
                                (now - _SESSION_TTL,),
                            )

        t = threading.Thread(target=_cleanup, daemon=True)
        t.start()

    def get(self, session_id: str) -> Session:
        with self._lock:
            # Always refresh from SQLite so separate Web workers observe each
            # other's confirmations and clears.
            return self._load_session(session_id) or Session(session_id)

    def touch(self, session: Session):
        with self._lock:
            session.updated_at = time.time()
            self._save_session(session)

    def clear(self, session_id: str):
        with self._lock:
            with connect_database(self._db_path) as conn:
                with transaction(conn):
                    conn.execute(
                        'DELETE FROM agent_sessions WHERE session_id = ?',
                        (session_id,),
                    )


def _summarize_result(name: str, result: dict) -> str:
    if not result.get('ok'):
        return result.get('error', 'error')
    if name == 'search_processes':
        n = result.get('count', 0)
        return f'找到 {n} 个进程'
    if name == 'service_status':
        out = result.get('stdout', '')
        for line in out.splitlines():
            if 'Active:' in line:
                return line.strip()
        return out[:80]
    if name in ('add_watch_pid', 'remove_watch_pid'):
        return result.get('message', '已暂存')
    if name == 'list_watch_pids':
        return f"{len(result.get('watch_pids', []))} 个 PID 在监控"
    if name == 'gpu_state':
        gpus = result.get('state', {}).get('gpus', [])
        return f'{len(gpus)} 张 GPU'
    if name == 'monitor_settings':
        s = result.get('settings', {})
        return (
            f"阈值 {s.get('mem_threshold_mib')} MiB，"
            f"间隔 {s.get('check_interval')}s，确认 {s.get('confirm_times')} 次；"
            f"释放队列阈值 {s.get('release_command_mem_threshold_mib')} MiB，"
            f"间隔 {s.get('release_command_check_interval')}s，"
            f"确认 {s.get('release_command_confirm_times')} 次，"
            f"启动器 {s.get('release_command_launcher', 'detached')}"
        )
    if name == 'list_release_commands':
        return f"{result.get('count', 0)} 条释放指令"
    if name == 'tmux_list_panes':
        return f"{result.get('count', 0)} 个 tmux pane"
    if name == 'tmux_read_pane':
        out = result.get('output', '')
        return f"{result.get('target', '')}: " + ((out[:80] + '...') if len(out) > 80 else out)
    if name in (
        'set_monitor_settings',
        'add_release_command',
        'remove_release_command',
        'clear_release_commands',
        'requeue_release_command',
        'test_notification',
        'send_notification_message',
        'tmux_run_command',
        'tmux_send_keys',
    ):
        if result.get('staged'):
            return result.get('message', '已暂存')
        if name == 'tmux_run_command':
            out = result.get('output', '')
            rc = result.get('exit_code')
            prefix = f"exit={rc} " if rc is not None else ''
            return prefix + ((out[:90] + '...') if len(out) > 90 else (out or result.get('message', '完成')))
        return result.get('message', '已暂存')
    out = result.get('stdout', result.get('output', ''))
    return (out[:100] + '...') if len(out) > 100 else out


class AgentRunner:
    def __init__(
        self,
        cfg: dict,
        script_dir: str,
        session_store: SessionStore,
        *,
        tool_executor=None,
        write_tool_executor=None,
        pending_context: dict = None,
        system_context: str = '',
    ):
        self._cfg = cfg
        self._script_dir = script_dir
        self._store = session_store
        self._tool_executor = tool_executor
        self._write_tool_executor = write_tool_executor
        self._pending_context = pending_context or {}
        self._system_context = str(system_context or '').strip()

    def _call_tool(self, name: str, args: dict, pending: list, counter: list) -> str:
        # Model-provided arguments are untrusted: never let a bad call escape as an exception
        if not isinstance(args, dict):
            return json.dumps(
                {'ok': False, 'error': '工具参数必须是 JSON 对象'}, ensure_ascii=False,
            )
        try:
            return self._call_tool_unchecked(name, args, pending, counter)
        except Exception as exc:
            return json.dumps(
                {'ok': False, 'error': f'工具 {name} 执行失败：{exc}'}, ensure_ascii=False,
            )

    def _call_tool_unchecked(self, name: str, args: dict, pending: list, counter: list) -> str:
        if name in TMUX_TOOLS and not self._cfg.get('agent_tmux_enabled', False):
            return json.dumps(
                {'ok': False, 'error': '未开启 AI tmux 终端权限，请在「设置 → Agent」中启用'},
                ensure_ascii=False,
            )
        if name in READ_ONLY_TOOLS:
            if self._tool_executor is not None:
                result = self._tool_executor(name, args)
            else:
                fn = READ_ONLY_TOOLS[name]
                if name in ('list_watch_pids', 'gpu_state', 'monitor_settings', 'list_release_commands'):
                    result = fn(self._script_dir)
                else:
                    result = fn(**args)
        elif name in WRITE_TOOLS:
            if self._write_tool_executor is not None:
                result = self._write_tool_executor(name, args)
            else:
                fn = WRITE_TOOLS[name]
                result = fn(**args)
            if result.get('needs_sudo') and not self._cfg.get('agent_tmux_allow_sudo', False):
                return json.dumps(
                    {'ok': False, 'error': '当前配置禁止 AI 执行 sudo 命令，请在「设置 → Agent」中开启允许 sudo'},
                    ensure_ascii=False,
                )
            if result.get('staged'):
                action_id = f'act_{uuid.uuid4().hex[:12]}'
                counter[0] += 1
                pending.append({'id': action_id, **result, **self._pending_context})
                result['action_id'] = action_id
                result.update(self._pending_context)
        else:
            result = {'ok': False, 'error': f'unknown tool: {name}'}
        return json.dumps(result, ensure_ascii=False)

    def chat(self, session_id: str, user_message: str) -> dict:
        session = self._store.get(session_id)
        session.messages.append({'role': 'user', 'content': user_message})

        system_prompt = SYSTEM_PROMPT
        if self._system_context:
            system_prompt += f'\n\n当前操作目标：{self._system_context}。所有查询和操作都只针对该服务器。'
        llm_messages = [{'role': 'system', 'content': system_prompt}] + [
            {k: v for k, v in m.items() if k != 'staged'} for m in session.messages
        ]

        base_url = self._cfg.get('llm_base_url', 'https://api.deepseek.com').rstrip('/')
        api_key = self._cfg.get('llm_api_key', '')
        model = self._cfg.get('llm_model', 'deepseek-v4-flash')
        max_iter = max(1, min(int(self._cfg.get('llm_max_iterations', 8)), 20))
        timeout = max(5, min(int(self._cfg.get('llm_request_timeout', 30)), 120))
        temperature = max(0.0, min(float(self._cfg.get('llm_temperature', 0.2)), 2.0))

        headers = {'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'}
        tool_trace = []
        pending = []
        counter = [len(session.pending_actions)]
        final_reply = ''

        for _ in range(max_iter):
            try:
                resp = httpx.post(
                    f'{base_url}/chat/completions',
                    headers=headers,
                    json={
                        'model': model,
                        'messages': llm_messages,
                        'tools': TOOL_SCHEMAS,
                        'tool_choice': 'auto',
                        'temperature': temperature,
                    },
                    timeout=timeout,
                )
                resp.raise_for_status()
                data = resp.json()
            except httpx.TimeoutException:
                return {'ok': False, 'error': f'LLM 请求超时（>{timeout}s）'}
            except httpx.HTTPStatusError as e:
                return {'ok': False, 'error': f'LLM 返回 HTTP {e.response.status_code}: {e.response.text[:300]}'}
            except Exception as e:
                return {'ok': False, 'error': str(e)}

            try:
                msg = data['choices'][0]['message']
                if not isinstance(msg, dict):
                    raise TypeError('message is not an object')
            except (KeyError, IndexError, TypeError):
                return {'ok': False, 'error': 'LLM 返回格式异常'}
            llm_messages.append(msg)

            if msg.get('tool_calls'):
                for tc in msg['tool_calls']:
                    fn_name = tc['function']['name']
                    try:
                        fn_args = json.loads(tc['function']['arguments'])
                    except (json.JSONDecodeError, KeyError):
                        fn_args = {}

                    result_str = self._call_tool(fn_name, fn_args, pending, counter)
                    try:
                        result_data = json.loads(result_str)
                    except Exception:
                        result_data = {}

                    tool_trace.append({
                        'name': fn_name,
                        'args': fn_args,
                        'ok': result_data.get('ok', True),
                        'summary': _summarize_result(fn_name, result_data),
                    })

                    llm_messages.append({
                        'role': 'tool',
                        'tool_call_id': tc['id'],
                        'content': result_str,
                    })
            else:
                final_reply = msg.get('content', '')
                break
        else:
            final_reply = '（已达到最大工具调用轮次，以上是目前的分析结果）'

        session.messages.append({'role': 'assistant', 'content': final_reply})
        session.pending_actions.extend(pending)
        self._store.touch(session)

        return {
            'ok': True,
            'reply': final_reply,
            'tool_trace': tool_trace,
            'pending_actions': pending,
        }

    def confirm(self, session_id: str, approved: list, rejected: list, exec_fn) -> dict:
        session = self._store.get(session_id)
        approved_set = set(approved)
        rejected_set = set(rejected)
        executed, skipped, remaining = [], [], []

        for action in session.pending_actions:
            aid = action.get('id')
            if aid in approved_set:
                try:
                    result = exec_fn(action)
                    executed.append({'id': aid, 'ok': result.get('ok', False), 'message': result.get('message', '')})
                except Exception as exc:
                    # Already attempted: drop from pending so it is not blindly re-run
                    executed.append({'id': aid, 'ok': False, 'message': f'执行失败：{exc}'})
            elif aid in rejected_set:
                skipped.append(aid)
            else:
                remaining.append(action)

        session.pending_actions = remaining
        self._store.touch(session)
        return {'ok': True, 'executed': executed, 'skipped': skipped}

    def chat_stream(self, session_id: str, user_message: str):
        session = self._store.get(session_id)
        session.messages.append({'role': 'user', 'content': user_message})

        system_prompt = SYSTEM_PROMPT
        if self._system_context:
            system_prompt += f'\n\n当前操作目标：{self._system_context}。所有查询和操作都只针对该服务器。'
        llm_messages = [{'role': 'system', 'content': system_prompt}] + [
            {k: v for k, v in m.items() if k != 'staged'} for m in session.messages
        ]

        base_url = self._cfg.get('llm_base_url', 'https://api.deepseek.com').rstrip('/')
        api_key = self._cfg.get('llm_api_key', '')
        model = self._cfg.get('llm_model', 'deepseek-v4-flash')
        max_iter = max(1, min(int(self._cfg.get('llm_max_iterations', 8)), 20))
        timeout = max(5, min(int(self._cfg.get('llm_request_timeout', 30)), 120))
        temperature = max(0.0, min(float(self._cfg.get('llm_temperature', 0.2)), 2.0))

        headers = {'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'}
        tool_trace = []
        pending = []
        counter = [len(session.pending_actions)]
        final_reply = ''

        for _ in range(max_iter):
            tool_calls_by_idx: dict = {}
            text_content = ''

            try:
                with httpx.stream(
                    'POST',
                    f'{base_url}/chat/completions',
                    headers=headers,
                    json={
                        'model': model,
                        'messages': llm_messages,
                        'tools': TOOL_SCHEMAS,
                        'tool_choice': 'auto',
                        'temperature': temperature,
                        'stream': True,
                    },
                    timeout=timeout,
                ) as resp:
                    resp.raise_for_status()
                    for raw_line in resp.iter_lines():
                        raw_line = raw_line.strip()
                        if not raw_line or not raw_line.startswith('data: '):
                            continue
                        payload = raw_line[6:]
                        if payload == '[DONE]':
                            break
                        try:
                            chunk = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if not chunk.get('choices'):
                            continue
                        delta = chunk['choices'][0].get('delta', {})
                        if delta.get('content'):
                            text_content += delta['content']
                            yield {'type': 'text_delta', 'delta': delta['content']}
                        for tc in delta.get('tool_calls', []):
                            idx = tc.get('index', 0)
                            if idx not in tool_calls_by_idx:
                                tool_calls_by_idx[idx] = {'id': '', 'name': '', 'arguments': ''}
                            if tc.get('id'):
                                tool_calls_by_idx[idx]['id'] = tc['id']
                            fn = tc.get('function', {})
                            if fn.get('name'):
                                tool_calls_by_idx[idx]['name'] += fn['name']
                            if fn.get('arguments'):
                                tool_calls_by_idx[idx]['arguments'] += fn['arguments']
            except httpx.TimeoutException:
                yield {'type': 'error', 'error': f'LLM 请求超时（>{timeout}s）'}
                return
            except httpx.HTTPStatusError as e:
                body = e.response.text[:300] if e.response else ''
                yield {'type': 'error', 'error': f'LLM 返回 HTTP {e.response.status_code}: {body}'}
                return
            except Exception as e:
                yield {'type': 'error', 'error': str(e)}
                return

            if tool_calls_by_idx:
                tc_list = [
                    {
                        'id': tool_calls_by_idx[i]['id'],
                        'type': 'function',
                        'function': {
                            'name': tool_calls_by_idx[i]['name'],
                            'arguments': tool_calls_by_idx[i]['arguments'],
                        },
                    }
                    for i in sorted(tool_calls_by_idx)
                ]
                llm_messages.append({
                    'role': 'assistant',
                    'content': text_content or None,
                    'tool_calls': tc_list,
                })
                for tc in tc_list:
                    fn_name = tc['function']['name']
                    try:
                        fn_args = json.loads(tc['function']['arguments'])
                    except (json.JSONDecodeError, KeyError):
                        fn_args = {}
                    result_str = self._call_tool(fn_name, fn_args, pending, counter)
                    try:
                        result_data = json.loads(result_str)
                    except Exception:
                        result_data = {}
                    t = {
                        'name': fn_name,
                        'args': fn_args,
                        'ok': result_data.get('ok', True),
                        'summary': _summarize_result(fn_name, result_data),
                    }
                    tool_trace.append(t)
                    yield {'type': 'tool_call', 'name': t['name'], 'args': t['args'],
                           'ok': t['ok'], 'summary': t['summary']}
                    llm_messages.append({
                        'role': 'tool',
                        'tool_call_id': tc['id'],
                        'content': result_str,
                    })
            else:
                final_reply = text_content
                break
        else:
            if not final_reply:
                final_reply = '（已达到最大工具调用轮次，以上是目前的分析结果）'
                yield {'type': 'text_delta', 'delta': final_reply}

        session.messages.append({'role': 'assistant', 'content': final_reply})
        session.pending_actions.extend(pending)
        self._store.touch(session)
        yield {'type': 'done', 'reply': final_reply,
               'tool_trace': tool_trace, 'pending_actions': pending}

    def clear_session(self, session_id: str):
        self._store.clear(session_id)
